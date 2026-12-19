import asyncio
import json
import os
import re
import tempfile
import unittest
from unittest.mock import patch

import httpx

from flexgate.cli import _apply_key_profile_field, _apply_scheduling_field, _print_usage_summary
from flexgate.config import (
    ApiKey,
    GatewayConfig,
    ProviderConfig,
    RouteConfig,
    RouteTarget,
    SchedulingConfig,
    load_config,
    save_config,
)
from flexgate.migrate import CURRENT_CONFIG_VERSION, migrate_data
from flexgate.proxy import _model_supports_multimodal, map_effort_for_model
from flexgate.router import resolve
from flexgate.scheduler import (
    PrefixAffinityCache,
    QuotaScheduler,
    UsageObservation,
    extract_prefix_hashes,
)
from flexgate.server import create_app
from flexgate.usage import QuotaInfo, UsageResult, WindowQuota, _usage_minimax, result_to_dict


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, delta: float) -> None:
        self.t += delta


class ModelPassthroughTests(unittest.TestCase):
    def test_preserve_model_and_available_models_passthrough(self):
        prov = ProviderConfig(
            "minimax",
            "https://api.minimaxi.com/anthropic",
            [ApiKey("sk-real-key-1234567890")],
            available_models=["MiniMax-M4", "MiniMax-M3.1-Flash"],
        )
        cfg = GatewayConfig(
            providers={"minimax": prov},
            routes=[
                RouteConfig(re.compile("^claude-sonnet"), "minimax", model=None),
                RouteConfig(re.compile("^MiniMax"), "minimax", model=None, preserve_model=True),
            ],
        )
        # Known available model preserved verbatim
        _, model1, _, _ = resolve(cfg, "MiniMax-M3.1-Flash")
        self.assertEqual(model1, "MiniMax-M3.1-Flash")
        # Future MiniMax model preserved via preserve_model=True
        _, model2, _, _ = resolve(cfg, "MiniMax-M5-Preview")
        self.assertEqual(model2, "MiniMax-M5-Preview")
        # Claude tier alias still falls back to available_models[0]
        _, model3, _, _ = resolve(cfg, "claude-sonnet-4-6")
        self.assertEqual(model3, "MiniMax-M4")

    def test_multimodal_allowlist_includes_m4_m31_flash_k31_and_deepseek_flash(self):
        self.assertTrue(_model_supports_multimodal("MiniMax-M4"))
        self.assertTrue(_model_supports_multimodal("MiniMax-M3.1-Flash"))
        self.assertTrue(_model_supports_multimodal("MiniMax-M3"))
        self.assertTrue(_model_supports_multimodal("k3.1-pro"))
        self.assertTrue(_model_supports_multimodal("kimi-for-coding"))
        self.assertTrue(_model_supports_multimodal("deepseek-flash"))
        self.assertTrue(_model_supports_multimodal("glm-5.4"))
        self.assertTrue(_model_supports_multimodal("glm-5.3-flash"))
        self.assertFalse(_model_supports_multimodal("glm-5.3"))

    def test_multimodal_allowlist_is_case_insensitive(self):
        # MiniMax lists the model as "DeepSeek-Flash"; the official API answers
        # to "deepseek-flash". Both spellings must keep images.
        for model in ("deepseek-flash", "DeepSeek-Flash", "DEEPSEEK-FLASH"):
            with self.subTest(model=model):
                self.assertTrue(_model_supports_multimodal(model))
        self.assertFalse(_model_supports_multimodal("deepseek-v4-pro"))

    def test_available_models_match_is_case_insensitive(self):
        prov = ProviderConfig(
            "minimax",
            "https://api.minimaxi.com/anthropic",
            [ApiKey("sk-real-key-1234567890")],
            available_models=["MiniMax-M4", "deepseek-flash"],
        )
        cfg = GatewayConfig(
            providers={"minimax": prov},
            # Route patterns stay case-sensitive; (?i) opts this one in.
            routes=[RouteConfig(re.compile("(?i)^deepseek"), "minimax", model=None)],
        )
        # Incoming casing differs from the configured entry: the provider's
        # spelling wins instead of silently falling back to available_models[0].
        _, model1, _, _ = resolve(cfg, "DeepSeek-Flash")
        self.assertEqual(model1, "deepseek-flash")
        _, model2, _, _ = resolve(cfg, "deepseek-flash")
        self.assertEqual(model2, "deepseek-flash")
        # Unknown name still falls back to the first available model.
        _, model3, _, _ = resolve(cfg, "deepseek-v4-pro")
        self.assertEqual(model3, "MiniMax-M4")

    def test_five_level_effort_mapping_per_model(self):
        # 3-tier models (low / high / max): medium -> high, xhigh -> max
        for model in ("k3.1-pro", "glm-5.4", "deepseek-flash"):
            self.assertEqual(map_effort_for_model(model, "minimal"), "low")
            self.assertEqual(map_effort_for_model(model, "low"), "low")
            self.assertEqual(map_effort_for_model(model, "medium"), "high")
            self.assertEqual(map_effort_for_model(model, "high"), "high")
            self.assertEqual(map_effort_for_model(model, "xhigh"), "max")
            self.assertEqual(map_effort_for_model(model, "max"), "max")
        # 5-tier models pass all 5 levels through verbatim
        for model in ("MiniMax-M4", "MiniMax-M3.1-Flash"):
            for lvl in ("low", "medium", "high", "xhigh", "max"):
                self.assertEqual(map_effort_for_model(model, lvl), lvl)


class PrefixCacheTests(unittest.TestCase):
    def test_overwrite_semantics_and_shorter_prefix_matching(self):
        cache = PrefixAffinityCache()
        ttl = 3 * 24 * 3600.0

        req_a = {"model": "MiniMax-M4", "system": "sys", "messages": [{"role": "user", "content": "A"}]}
        req_ab = {
            "model": "MiniMax-M4",
            "system": "sys",
            "messages": [
                {"role": "user", "content": "A"},
                {"role": "assistant", "content": "ok"},
                {"role": "user", "content": "B"},
            ],
        }
        req_abc = {
            "model": "MiniMax-M4",
            "system": "sys",
            "messages": req_ab["messages"] + [{"role": "assistant", "content": "ok2"}, {"role": "user", "content": "C"}],
        }
        req_other = {"model": "MiniMax-M4", "system": "sys", "messages": [{"role": "user", "content": "OTHER"}]}

        ha = extract_prefix_hashes(req_a)
        hab = extract_prefix_hashes(req_ab)
        habc = extract_prefix_hashes(req_abc)
        hother = extract_prefix_hashes(req_other)

        # Shared system prompt with different first message never collides
        self.assertNotEqual(ha[0], hother[0])

        # Record A -> key 0
        cache.record("minimax", ha, key_index=0, now=100.0, ttl=ttl, max_entries=64)
        self.assertEqual(cache.size("minimax"), 1)

        # AB matches A and overwrites it -> still only 1 entry in memory
        hit = cache.lookup("minimax", hab, now=110.0, ttl=ttl)
        self.assertIsNotNone(hit)
        self.assertEqual(hit[1].key_index, 0)
        cache.record("minimax", hab, key_index=0, now=110.0, ttl=ttl, max_entries=64, matched_entry_id=hit[0])
        self.assertEqual(cache.size("minimax"), 1)

        # Lookup works for both longer (ABC) and shorter (A / AB) prefixes
        self.assertEqual(cache.lookup("minimax", habc, now=120.0, ttl=ttl)[1].key_index, 0)
        self.assertEqual(cache.lookup("minimax", hab, now=120.0, ttl=ttl)[1].key_index, 0)
        self.assertEqual(cache.lookup("minimax", ha, now=120.0, ttl=ttl)[1].key_index, 0)
        self.assertIsNone(cache.lookup("minimax", hother, now=120.0, ttl=ttl))

        # Forced switch from key 0 to key 1 overwrites old binding completely (no dual result)
        hit_abc = cache.lookup("minimax", habc, now=130.0, ttl=ttl)
        cache.record(
            "minimax", habc, key_index=1, now=130.0, ttl=ttl, max_entries=64,
            matched_entry_id=hit_abc[0], replaced_old_key=0,
        )
        self.assertEqual(cache.size("minimax"), 1)
        self.assertEqual(cache.lookup("minimax", habc, now=140.0, ttl=ttl)[1].key_index, 1)
        self.assertEqual(cache.lookup("minimax", ha, now=140.0, ttl=ttl)[1].key_index, 1)

    def test_three_day_expiration_frees_memory(self):
        cache = PrefixAffinityCache()
        ttl = 3 * 24 * 3600.0
        h = extract_prefix_hashes({"model": "MiniMax-M4", "messages": [{"role": "user", "content": "hi"}]})
        cache.record("minimax", h, key_index=0, now=10.0, ttl=ttl, max_entries=64)
        self.assertIsNotNone(cache.lookup("minimax", h, now=10.0 + ttl - 1, ttl=ttl))
        # Past 3 days: expired and removed from memory
        self.assertIsNone(cache.lookup("minimax", h, now=10.0 + ttl + 1, ttl=ttl))
        self.assertEqual(cache.size("minimax"), 0)


class SchedulerPolicyTests(unittest.IsolatedAsyncioTestCase):
    def _make_provider(self, *, prefix_sticky="weak", spread=True):
        return ProviderConfig(
            "minimax",
            "https://api.minimaxi.com/anthropic",
            [
                ApiKey("sk-key-main-11111111", note="main", unlimited_weekly=True, five_hour_weight=0.25),
                ApiKey("sk-key-tmy-22222222", note="tmy"),
                ApiKey("sk-key-ywj-33333333", note="ywj"),
            ],
            available_models=["MiniMax-M4", "MiniMax-M3.1-Flash"],
            scheduling=SchedulingConfig(
                enabled=True,
                prefix_sticky=prefix_sticky,
                spread_new_requests=spread,
                weak_sticky_switch_delay_seconds=5.0,
                max_delay_seconds=30.0,
            ),
        )

    def test_weekly_drain_first_and_five_hour_guardrail(self):
        mono = FakeClock(1000.0)
        wall = FakeClock(1_800_000_000.0)
        sched = QuotaScheduler(clock_mono=mono, clock_wall=wall)
        prov = self._make_provider(spread=False)
        route = RouteConfig(re.compile("^MiniMax"), "minimax", preserve_model=True)

        # main (#0): 5h=100%, weekly=unlimited (anchor U_w=1.0 -> score 1.0)
        # tmy  (#1): 5h=55% (still >= 30% guardrail!), weekly=84% resetting in 6h (huge U_w)
        # ywj  (#2): 5h=0% (exhausted), weekly=84%
        sched._update_quota_sample(
            sched.state_for(prov, prov.api_keys[0]),
            QuotaInfo(five_hour=WindowQuota(100.0, wall() + 7200, 5.0), weekly=WindowQuota(100.0, wall() + 86400, unlimited=True)),
            wall(),
        )
        sched._update_quota_sample(
            sched.state_for(prov, prov.api_keys[1]),
            QuotaInfo(five_hour=WindowQuota(55.0, wall() + 7200, 5.0), weekly=WindowQuota(84.0, wall() + 6 * 3600)),
            wall(),
        )
        sched._update_quota_sample(
            sched.state_for(prov, prov.api_keys[2]),
            QuotaInfo(five_hour=WindowQuota(0.0, wall() + 7200, 5.0), weekly=WindowQuota(84.0, wall() + 6 * 3600)),
            wall(),
        )

        body = {"model": "MiniMax-M4", "messages": [{"role": "user", "content": "fresh1"}]}
        plan = sched.plan_candidates(prov, body, route)
        # Even though tmy has lower 5h (55% vs main's 100%), draining its expiring finite weekly
        # quota wins decisively; exhausted ywj (#2, 5h=0%) is excluded completely.
        self.assertEqual(plan.candidate_indices, [1, 0])

        # Once tmy's weekly quota becomes tight (e.g. 20% left with 5 days to go -> U_w < 1.0),
        # unlimited-weekly main (#0, anchor 1.0) steps in to protect finite weekly quota!
        wall.advance(60)
        sched._update_quota_sample(
            sched.state_for(prov, prov.api_keys[1]),
            QuotaInfo(five_hour=WindowQuota(95.0, wall() + 7140, 5.0), weekly=WindowQuota(20.0, wall() + 5 * 86400)),
            wall(),
        )
        plan2 = sched.plan_candidates(prov, body, route)
        self.assertEqual(plan2.candidate_indices[0], 0)

        # If main's small 5h bucket drops dangerously low (e.g. 15% < 60% guard threshold) while
        # tmy has 95% 5h, guardrail steps in so main doesn't crash into 5h=0%.
        sched._update_quota_sample(
            sched.state_for(prov, prov.api_keys[0]),
            QuotaInfo(five_hour=WindowQuota(15.0, wall() + 7140, 5.0), weekly=WindowQuota(100.0, wall() + 86340, unlimited=True)),
            wall(),
        )
        sched._update_quota_sample(
            sched.state_for(prov, prov.api_keys[1]),
            QuotaInfo(five_hour=WindowQuota(95.0, wall() + 7140, 5.0), weekly=WindowQuota(50.0, wall() + 5 * 86400)),
            wall(),
        )
        plan3 = sched.plan_candidates(prov, body, route)
        self.assertEqual(plan3.candidate_indices[0], 1)

    def test_weekly_reset_urgency_beats_higher_5h_and_higher_raw_weekly(self):
        mono = FakeClock(1000.0)
        wall = FakeClock(1_800_000_000.0)
        sched = QuotaScheduler(clock_mono=mono, clock_wall=wall)
        prov = ProviderConfig(
            "pool",
            "https://example.invalid",
            [
                ApiKey("sk-key-leisurely-1111", note="5d-left"),
                ApiKey("sk-key-expiring-2222", note="6h-left"),
            ],
            available_models=["m"],
            scheduling=SchedulingConfig(enabled=True, spread_new_requests=False),
        )
        route = RouteConfig(re.compile(".*"), "pool", "m")
        # Key 0: 5h=100%, weekly=95% but 5 days left (U_w = 1.33)
        # Key 1: 5h=60%,  weekly=40% with only 6 hours left (U_w = 11.2)
        sched._update_quota_sample(
            sched.state_for(prov, prov.api_keys[0]),
            QuotaInfo(five_hour=WindowQuota(100.0, wall() + 7200, 5.0), weekly=WindowQuota(95.0, wall() + 5 * 86400)),
            wall(),
        )
        sched._update_quota_sample(
            sched.state_for(prov, prov.api_keys[1]),
            QuotaInfo(five_hour=WindowQuota(60.0, wall() + 7200, 5.0), weekly=WindowQuota(40.0, wall() + 6 * 3600)),
            wall(),
        )
        plan = sched.plan_candidates(prov, {"model": "m", "messages": [{"role": "user", "content": "hi"}]}, route)
        self.assertEqual(plan.candidate_indices, [1, 0])

    def test_low_5h_threshold_switches_key_instead_of_starting_new_session(self):
        mono = FakeClock(1000.0)
        wall = FakeClock(1_800_000_000.0)
        sched = QuotaScheduler(clock_mono=mono, clock_wall=wall)
        prov = self._make_provider(prefix_sticky="weak", spread=False)
        prov.scheduling.five_hour_switch_threshold_percent = 10.0
        route = RouteConfig(re.compile("^MiniMax"), "minimax", preserve_model=True)

        # ywj (#2): highest weekly urgency (84% resetting in 2h), BUT 5h dropped to 8% (< 10% threshold!)
        # tmy (#1): 5h=80% (>= 10%), weekly=80% resetting in 3d
        # main (#0): 5h=90% (>= 10%), weekly=unlimited
        sched._update_quota_sample(
            sched.state_for(prov, prov.api_keys[2]),
            QuotaInfo(five_hour=WindowQuota(8.0, wall() + 3600, 5.0), weekly=WindowQuota(84.0, wall() + 2 * 3600)),
            wall(),
        )
        sched._update_quota_sample(
            sched.state_for(prov, prov.api_keys[1]),
            QuotaInfo(five_hour=WindowQuota(80.0, wall() + 3600, 5.0), weekly=WindowQuota(80.0, wall() + 3 * 86400)),
            wall(),
        )
        sched._update_quota_sample(
            sched.state_for(prov, prov.api_keys[0]),
            QuotaInfo(five_hour=WindowQuota(90.0, wall() + 3600, 5.0), weekly=WindowQuota(100.0, wall() + 86400, unlimited=True)),
            wall(),
        )

        # 1. Fresh request must NOT start on ywj (#2); it must switch to Ready key tmy (#1) first,
        # placing low-5h ywj (#2) behind all Ready keys (#1, #0).
        body = {"model": "MiniMax-M4", "messages": [{"role": "user", "content": "brand new task"}]}
        plan = sched.plan_candidates(prov, body, route)
        self.assertEqual(plan.candidate_indices, [1, 0, 2])
        self.assertIn("skipped-low5h:#3", plan.reason)

        # 2. Sticky session previously on ywj (#2): in weak mode, once ywj drops below 10%,
        # yields to Ready key tmy (#1).
        turn1 = {"model": "MiniMax-M4", "messages": [{"role": "user", "content": "existing conv"}]}
        h1 = extract_prefix_hashes(turn1)
        sched.prefix_cache.record("minimax", h1, key_index=2, now=mono(), ttl=3600.0, max_entries=64)
        plan_weak = sched.plan_candidates(prov, turn1, route)
        self.assertEqual(plan_weak.candidate_indices[0], 1)
        self.assertIn("low5h", plan_weak.reason)

        # 3. In strict mode, existing sticky conversation stays on ywj (#2), while brand new task still switches to tmy (#1).
        prov.scheduling.prefix_sticky = "strict"
        plan_strict_old = sched.plan_candidates(prov, turn1, route)
        self.assertEqual(plan_strict_old.candidate_indices[0], 2)
        plan_strict_new = sched.plan_candidates(prov, body, route)
        self.assertEqual(plan_strict_new.candidate_indices[0], 1)

        # 4. If ALL keys drop below 10% (none Ready), gracefully fall back to Tier-2 keys (never error out).
        prov.scheduling.prefix_sticky = "weak"
        for idx, rem5 in [(0, 6.0), (1, 7.0), (2, 8.0)]:
            sched._update_quota_sample(
                sched.state_for(prov, prov.api_keys[idx]),
                QuotaInfo(five_hour=WindowQuota(rem5, wall() + 3600, 5.0), weekly=WindowQuota(80.0, wall() + 3 * 86400, unlimited=(idx == 0))),
                wall(),
            )
        plan_all_low = sched.plan_candidates(prov, body, route)
        self.assertEqual(len(plan_all_low.candidate_indices), 3)
        self.assertIn(plan_all_low.candidate_indices[0], (0, 1, 2))

    def test_pacing_does_not_ping_pong_sticky_key_and_final_hour_tapers_weekly_urgency(self):
        mono = FakeClock(1000.0)
        wall = FakeClock(1_800_000_000.0)
        sched = QuotaScheduler(clock_mono=mono, clock_wall=wall)
        prov = self._make_provider(prefix_sticky="weak", spread=False)
        route = RouteConfig(re.compile("^MiniMax"), "minimax", preserve_model=True)

        # Scenario 1: Bound key #2 (tmy) is actively pacing (burn 5x, next_slot +15s),
        # but still above 5h switch threshold (45% >= 10%). Weak sticky must NOT yield
        # to another key just to bypass pacing.
        st_tmy = sched.state_for(prov, prov.api_keys[1])
        st_ywj = sched.state_for(prov, prov.api_keys[2])
        st_main = sched.state_for(prov, prov.api_keys[0])
        sched._update_quota_sample(
            st_tmy, QuotaInfo(five_hour=WindowQuota(45.0, wall() + 3600, 5.0), weekly=WindowQuota(80.0, wall() + 48 * 3600)), wall()
        )
        st_tmy.ema_burn_pct_per_sec = 0.05  # heavy burn -> est_wait > 5s
        st_tmy.next_slot_mono = mono() + 15.0
        sched._update_quota_sample(
            st_ywj, QuotaInfo(five_hour=WindowQuota(90.0, wall() + 3600, 5.0), weekly=WindowQuota(80.0, wall() + 48 * 3600)), wall()
        )
        sched._update_quota_sample(
            st_main, QuotaInfo(five_hour=WindowQuota(90.0, wall() + 3600, 5.0), weekly=WindowQuota(100.0, wall() + 48 * 3600, unlimited=True)), wall()
        )

        conv = {"model": "MiniMax-M4", "messages": [{"role": "user", "content": "paced session"}]}
        sched.prefix_cache.record("minimax", extract_prefix_hashes(conv), key_index=1, now=mono(), ttl=3600.0, max_entries=64)
        plan = sched.plan_candidates(prov, conv, route)
        self.assertEqual(plan.candidate_indices[0], 1)
        self.assertEqual(plan.reason, "prefix-weak(key#2)")

        # Scenario 2: Final hour before weekly reset (30 min left): ywj (5h=17%, wk=79%)
        # and tmy (5h=30%, wk=79%) taper their weekly urgency so ample-5h main (5h=88%,
        # unlimited weekly) takes over new requests instead of draining 5h dry.
        sched2 = QuotaScheduler(clock_mono=mono, clock_wall=wall)
        sched2._update_quota_sample(
            sched2.state_for(prov, prov.api_keys[0]),
            QuotaInfo(five_hour=WindowQuota(88.0, wall() + 1800, 5.0), weekly=WindowQuota(100.0, wall() + 1800, unlimited=True)),
            wall(),
        )
        sched2._update_quota_sample(
            sched2.state_for(prov, prov.api_keys[1]),
            QuotaInfo(five_hour=WindowQuota(30.0, wall() + 1800, 5.0), weekly=WindowQuota(79.0, wall() + 1800)),
            wall(),
        )
        sched2._update_quota_sample(
            sched2.state_for(prov, prov.api_keys[2]),
            QuotaInfo(five_hour=WindowQuota(17.0, wall() + 1800, 5.0), weekly=WindowQuota(79.0, wall() + 1800)),
            wall(),
        )
        fresh = {"model": "MiniMax-M4", "messages": [{"role": "user", "content": "final hour fresh"}]}
        plan2 = sched2.plan_candidates(prov, fresh, route)
        self.assertEqual(plan2.candidate_indices[0], 0)

        # Scenario 3: Cold start after restart (no ema_burn yet) on a heavily drained key
        # (5h=12%, 2400s left -> implied burn 0.0056%/s > target 0.0029%/s) immediately paces.
        sched2._update_quota_sample(
            sched2.state_for(prov, prov.api_keys[2]),
            QuotaInfo(five_hour=WindowQuota(12.0, wall() + 2400, 5.0), weekly=WindowQuota(79.0, wall() + 2400)),
            wall(),
        )
        iv, reason = sched2.compute_target_interval(prov, prov.api_keys[2], sched2.state_for(prov, prov.api_keys[2]))
        self.assertGreater(iv, 0.0)
        self.assertIn("burn", reason)

        # Scenario 4: Early-window overshoot (20% used in first 30m, 80% remaining)
        # paces immediately via v_implied even with no prior EMA samples;
        # on-pace usage (35% used after 2.5h) stays at 0s delay.
        sched3 = QuotaScheduler(clock_mono=mono, clock_wall=wall)
        prov3 = self._make_provider(prefix_sticky="weak", spread=False)
        prov3.scheduling.five_hour_pace_start_used = 10.0
        prov3.scheduling.five_hour_reserve_percent = 10.0
        prov3.scheduling.max_delay_seconds = 60.0
        st_early = sched3.state_for(prov3, prov3.api_keys[1])
        sched3._update_quota_sample(
            st_early,
            QuotaInfo(five_hour=WindowQuota(80.0, wall() + 4.5 * 3600, 5.0)),
            wall(),
        )
        iv_early, _ = sched3.compute_target_interval(prov3, prov3.api_keys[1], st_early)
        self.assertGreater(iv_early, 0.0)

        st_ok = sched3.state_for(prov3, prov3.api_keys[2])
        sched3._update_quota_sample(
            st_ok,
            QuotaInfo(five_hour=WindowQuota(65.0, wall() + 2.5 * 3600, 5.0)),
            wall(),
        )
        iv_ok, _ = sched3.compute_target_interval(prov3, prov3.api_keys[2], st_ok)
        self.assertEqual(iv_ok, 0.0)

    async def test_all_5h_exhausted_fails_fast_with_429_without_retrying_upstream(self):
        prov = self._make_provider(prefix_sticky="weak", spread=False)
        prov.scheduling.poll_interval_seconds = 60.0
        prov.scheduling.max_delay_seconds = 45.0
        cfg = GatewayConfig(
            providers={"minimax": prov},
            routes=[RouteConfig(re.compile("^MiniMax"), "minimax", preserve_model=True)],
        )

        upstream_calls = []
        poll_state = {"rem5": 0.0}

        def upstream(request: httpx.Request) -> httpx.Response:
            upstream_calls.append(request.headers.get("x-api-key"))
            return httpx.Response(200, json={
                "type": "message",
                "content": [{"type": "text", "text": "ok"}],
                "usage": {"input_tokens": 10, "output_tokens": 2},
            })

        mono = FakeClock(1000.0)
        wall = FakeClock(1_800_000_000.0)

        async def fake_usage(client, provider, entry, index, timeout):
            q = QuotaInfo(
                five_hour=WindowQuota(poll_state["rem5"], wall() + 1800.0, 5.0),
                weekly=WindowQuota(80.0, wall() + 3 * 86400.0, unlimited=(index == 0)),
            )
            return UsageResult(provider.name, f"key #{index + 1}", "mock", True, quota=q, index=index)

        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as proxy_client:
            with patch("flexgate.server.httpx.AsyncClient", return_value=proxy_client):
                app = create_app(cfg)
            app.state.client = proxy_client
            app.state.config = cfg
            app.state.scheduler = QuotaScheduler(clock_mono=mono, clock_wall=wall, usage_fetcher=fake_usage)

            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
                # All 3 keys at 5h=0% -> fail fast with HTTP 429, ZERO upstream calls, ZERO pacing sleep
                r1 = await client.post("/v1/messages", json={
                    "model": "MiniMax-M4",
                    "messages": [{"role": "user", "content": "hi"}],
                })
                self.assertEqual(r1.status_code, 429)
                body1 = r1.json()
                self.assertEqual(body1["error"]["type"], "rate_limit_error")
                self.assertIn("quota exhausted", body1["error"]["message"])
                self.assertIn("30m", body1["error"]["message"])
                self.assertEqual(upstream_calls, [])

                # After window reset passes, scheduler re-checks and resumes serving immediately
                poll_state["rem5"] = 100.0
                wall.advance(1805.0)
                mono.advance(1805.0)
                r2 = await client.post("/v1/messages", json={
                    "model": "MiniMax-M4",
                    "messages": [{"role": "user", "content": "after reset"}],
                })
                self.assertEqual(r2.status_code, 200)
                self.assertEqual(len(upstream_calls), 1)

    def test_spread_new_requests_and_inflight_concurrency(self):
        mono = FakeClock(1000.0)
        wall = FakeClock(1_800_000_000.0)
        sched = QuotaScheduler(clock_mono=mono, clock_wall=wall)
        prov = self._make_provider(spread=True)
        route = RouteConfig(re.compile("^MiniMax"), "minimax", preserve_model=True)

        for idx, w_rem in [(0, 100.0), (1, 90.0), (2, 85.0)]:
            sched._update_quota_sample(
                sched.state_for(prov, prov.api_keys[idx]),
                QuotaInfo(five_hour=WindowQuota(100.0, wall() + 7200, 5.0), weekly=WindowQuota(w_rem, wall() + 300000)),
                wall(),
            )

        # Consecutive new requests spread across distinct keys
        b1 = {"model": "MiniMax-M4", "messages": [{"role": "user", "content": "task 1"}]}
        p1 = sched.plan_candidates(prov, b1, route)
        first = p1.candidate_indices[0]
        sched.mark_inflight_start(prov, prov.api_keys[first], is_new_prefix=True)

        b2 = {"model": "MiniMax-M4", "messages": [{"role": "user", "content": "task 2"}]}
        p2 = sched.plan_candidates(prov, b2, route)
        second = p2.candidate_indices[0]
        self.assertNotEqual(first, second)
        sched.mark_inflight_end(prov, prov.api_keys[first])

        # Even with 0 concurrency, recent spread penalty moves next fresh request away from `first`
        b3 = {"model": "MiniMax-M4", "messages": [{"role": "user", "content": "task 3"}]}
        p3 = sched.plan_candidates(prov, b3, route)
        self.assertNotEqual(p3.candidate_indices[0], first)

    async def test_gcra_pacing_delays_when_5h_overburning_and_caps_max_delay(self):
        mono = FakeClock(1000.0)
        wall = FakeClock(1_800_000_000.0)
        sched = QuotaScheduler(clock_mono=mono, clock_wall=wall)
        prov = self._make_provider()
        prov.scheduling.max_delay_seconds = 12.0
        entry = prov.api_keys[1]
        state = sched.state_for(prov, entry)

        # Below start threshold (10% used < 20%): zero delay
        sched._update_quota_sample(
            state, QuotaInfo(five_hour=WindowQuota(90.0, wall() + 10000, 5.0)), wall()
        )
        interval, _ = sched.compute_target_interval(prov, entry, state)
        self.assertEqual(interval, 0.0)

        # Fast burn: dropped from 90% -> 50% in 60s with 10000s left -> big burn ratio
        wall.advance(60.0)
        state.requests_since_drop = 20
        sched._update_quota_sample(
            state, QuotaInfo(five_hour=WindowQuota(50.0, wall() + 9940, 5.0)), wall()
        )
        interval, reason = sched.compute_target_interval(prov, entry, state)
        self.assertGreater(interval, 0.0)
        self.assertLessEqual(interval, 12.0)
        self.assertIn("burn", reason)

        # First acquire applies pacing directly BEFORE the request (no free 0s first shot),
        # and caps wait time at max_delay_seconds.
        orig_sleep = asyncio.sleep
        recorded_sleeps = []

        async def fake_sleep(dt):
            recorded_sleeps.append(dt)
            mono.advance(dt)
            await orig_sleep(0)

        with patch("flexgate.scheduler.asyncio.sleep", side_effect=fake_sleep):
            slept1, disc1 = await sched.acquire_pacing_slot(prov, entry, 1)
        self.assertGreater(slept1, 0.0)
        self.assertLessEqual(slept1, 12.0)
        self.assertFalse(disc1)

        # Verify client disconnect aborts pacing and releases reserved slot
        class DisconnectedReq:
            async def is_disconnected(self):
                return True

        before_slot = state.next_slot_mono
        _, disc2 = await sched.acquire_pacing_slot(prov, entry, 1, request=DisconnectedReq())
        self.assertTrue(disc2)
        self.assertAlmostEqual(state.next_slot_mono, before_slot, places=3)

    def test_upstream_cache_miss_frees_prefix_entry(self):
        mono = FakeClock(1000.0)
        sched = QuotaScheduler(clock_mono=mono)
        prov = self._make_provider(prefix_sticky="weak")
        route = RouteConfig(re.compile("^MiniMax"), "minimax", preserve_model=True)

        turn1 = {"model": "MiniMax-M4", "messages": [{"role": "user", "content": "long prompt"}]}
        p1 = sched.plan_candidates(prov, turn1, route)
        sched.record_success(prov, p1, 0, UsageObservation(input_tokens=2000, cache_read_tokens=0, seen=True))
        self.assertEqual(sched.prefix_cache.size("minimax"), 1)

        # Turn 2: 1st upstream cache miss (e.g. MiniMax replica flap) -> kept, miss count = 1
        turn2 = {
            "model": "MiniMax-M4",
            "messages": turn1["messages"] + [{"role": "assistant", "content": "ok"}, {"role": "user", "content": "next"}],
        }
        p2 = sched.plan_candidates(prov, turn2, route)
        self.assertEqual(p2.matched_key_index, 0)
        sched.record_success(prov, p2, 0, UsageObservation(input_tokens=2500, cache_read_tokens=0, cache_creation_tokens=0, seen=True))
        self.assertEqual(sched.prefix_cache.size("minimax"), 1)

        # Turn 3: 2nd consecutive upstream cache miss -> expired -> freed
        turn3 = {
            "model": "MiniMax-M4",
            "messages": turn2["messages"] + [{"role": "assistant", "content": "ok2"}, {"role": "user", "content": "next2"}],
        }
        p3 = sched.plan_candidates(prov, turn3, route)
        self.assertEqual(p3.matched_key_index, 0)
        sched.record_success(prov, p3, 0, UsageObservation(input_tokens=3000, cache_read_tokens=0, cache_creation_tokens=0, seen=True))
        self.assertEqual(sched.prefix_cache.size("minimax"), 0)

    async def test_end_to_end_proxy_429_switch_overwrites_prefix_and_stream_sniffer(self):
        prov = self._make_provider(prefix_sticky="strict", spread=False)
        prov.scheduling.poll_interval_seconds = 3600.0
        cfg = GatewayConfig(
            providers={"minimax": prov},
            routes=[RouteConfig(re.compile("^MiniMax"), "minimax", preserve_model=True)],
        )

        used_keys = []
        fail_first_key_on_turn2 = {"armed": False}

        def upstream(request: httpx.Request) -> httpx.Response:
            k = request.headers.get("x-api-key")
            body = json.loads(request.content)
            used_keys.append((k, body["model"]))
            if fail_first_key_on_turn2["armed"] and k == prov.api_keys[0].key:
                return httpx.Response(429, json={"type": "error", "error": {"type": "rate_limit_error", "message": "limit"}})
            if body.get("stream"):
                events = [
                    {"type": "message_start", "message": {"id": "m1", "usage": {"input_tokens": 2000, "cache_read_input_tokens": 1800}}},
                    {"type": "message_stop"},
                ]
                sse = "".join(f"data: {json.dumps(e)}\n\n" for e in events).encode()
                return httpx.Response(200, content=sse, headers={"content-type": "text/event-stream"})
            return httpx.Response(
                200,
                json={
                    "type": "message",
                    "content": [{"type": "text", "text": "ok"}],
                    "usage": {"input_tokens": 50, "cache_read_input_tokens": 1500, "output_tokens": 5},
                },
            )

        async def fake_usage(client, provider, entry, index, timeout):
            # main=100/unlimited, tmy=100/90, ywj=0/84
            rem5 = 0.0 if index == 2 else 100.0
            q = QuotaInfo(
                five_hour=WindowQuota(rem5, 2_000_000_000.0, 5.0),
                weekly=WindowQuota(100.0 if index == 0 else 90.0, 2_000_500_000.0, unlimited=(index == 0)),
            )
            return UsageResult(provider.name, f"key #{index + 1}", "mock", True, quota=q, index=index)

        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as proxy_client:
            with patch("flexgate.server.httpx.AsyncClient", return_value=proxy_client):
                app = create_app(cfg)
            app.state.client = proxy_client
            app.state.config = cfg
            app.state.scheduler = QuotaScheduler(usage_fetcher=fake_usage)

            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
                # Turn 1 (MiniMax-M3.1-Flash preserved verbatim) -> picks main (key 0)
                r1 = await client.post("/v1/messages", json={
                    "model": "MiniMax-M3.1-Flash",
                    "messages": [{"role": "user", "content": "hello"}],
                })
                self.assertEqual(r1.status_code, 200)
                self.assertEqual(used_keys[-1], (prov.api_keys[0].key, "MiniMax-M3.1-Flash"))

                # Turn 2: key 0 returns 429 -> falls back to tmy (key 1), skipping exhausted ywj (key 2)
                fail_first_key_on_turn2["armed"] = True
                r2 = await client.post("/v1/messages", json={
                    "model": "MiniMax-M3.1-Flash",
                    "stream": True,
                    "messages": [
                        {"role": "user", "content": "hello"},
                        {"role": "assistant", "content": "ok"},
                        {"role": "user", "content": "step 2"},
                    ],
                })
                self.assertEqual(r2.status_code, 200)
                self.assertIn("message_stop", r2.text)
                self.assertEqual(used_keys[-1][0], prov.api_keys[1].key)

                # Turn 3 (even rolling back to shorter Turn 1 prefix) must stick to key 1 (old key 0 overwritten)
                fail_first_key_on_turn2["armed"] = False
                r3 = await client.post("/v1/messages", json={
                    "model": "MiniMax-M3.1-Flash",
                    "messages": [{"role": "user", "content": "hello"}],
                })
                self.assertEqual(r3.status_code, 200)
                self.assertEqual(used_keys[-1][0], prov.api_keys[1].key)
                self.assertEqual(app.state.scheduler.prefix_cache.size("minimax"), 1)


class ConfigUsageAndEditHelpersTests(unittest.IsolatedAsyncioTestCase):
    async def test_minimax_weekly_status_3_marks_unlimited(self):
        prov = ProviderConfig("minimax", "https://api.minimaxi.com/anthropic", [ApiKey("sk-test-main-1234", note="main")])
        row = {
            "model_name": "general",
            "current_interval_remaining_percent": 100,
            "current_interval_status": 1,
            "current_weekly_remaining_percent": 100,
            "current_weekly_status": 3,
            "end_time": 1797163200000,
            "weekly_end_time": 1797177600000,
        }
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json={"model_remains": [row]})
        )) as client:
            lines, quota, err = await _usage_minimax(client, prov, prov.api_keys[0], 3)
        self.assertIsNone(err)
        self.assertTrue(quota.weekly.unlimited)
        self.assertIn("weekly unlimited", lines[0])
        payload = result_to_dict(UsageResult("minimax", "k", "m", True, quota=quota))
        self.assertTrue(payload["weekly"]["unlimited"])

    def test_config_roundtrip_migration_and_edit_helpers(self):
        migrated, applied = migrate_data({"config_version": 5, "providers": {}, "routes": []})
        self.assertEqual(migrated["config_version"], CURRENT_CONFIG_VERSION)
        self.assertEqual(len(applied), 4)

        cfg = GatewayConfig(
            providers={
                "minimax": ProviderConfig(
                    "minimax",
                    "https://api.minimaxi.com/anthropic",
                    [ApiKey("sk-real-key-1111", note="main", unlimited_weekly=True, five_hour_weight=0.25)],
                    available_models=["MiniMax-M4", "MiniMax-M3.1-Flash"],
                    scheduling=SchedulingConfig(enabled=True, prefix_sticky="weak", max_delay_seconds=25.0),
                    use_proxy=True,
                )
            },
            routes=[RouteConfig(re.compile("^MiniMax"), "minimax", preserve_model=True)],
        )
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "config.yaml")
            save_config(cfg, path)
            loaded = load_config(path)
        self.assertTrue(loaded.routes[0].preserve_model)
        self.assertTrue(loaded.providers["minimax"].scheduling.enabled)
        self.assertEqual(loaded.providers["minimax"].scheduling.prefix_sticky, "weak")
        self.assertEqual(loaded.providers["minimax"].scheduling.max_delay_seconds, 25.0)
        self.assertTrue(loaded.providers["minimax"].api_keys[0].unlimited_weekly)
        self.assertEqual(loaded.providers["minimax"].api_keys[0].five_hour_weight, 0.25)
        self.assertTrue(loaded.providers["minimax"].use_proxy)

        sched = loaded.providers["minimax"].scheduling
        ok, _ = _apply_scheduling_field(sched, "max_delay_seconds", "15")
        self.assertTrue(ok)
        self.assertEqual(sched.max_delay_seconds, 15.0)
        ok_sw, _ = _apply_scheduling_field(sched, "five_hour_switch_threshold_percent", "15")
        self.assertTrue(ok_sw)
        self.assertEqual(sched.five_hour_switch_threshold_percent, 15.0)
        bad, _ = _apply_scheduling_field(sched, "five_hour_reserve_percent", "150")
        self.assertFalse(bad)

        entry = loaded.providers["minimax"].api_keys[0]
        ok_k, _ = _apply_key_profile_field(entry, "five_hour_weight", "0.3")
        self.assertTrue(ok_k)
        self.assertEqual(entry.five_hour_weight, 0.3)
        ok_u, _ = _apply_key_profile_field(entry, "unlimited_weekly", "auto")
        self.assertTrue(ok_u)
        self.assertIsNone(entry.unlimited_weekly)


class PoolRoutingTests(unittest.IsolatedAsyncioTestCase):
    def _build_pool_config(self):
        kimi = ProviderConfig(
            "kimi",
            "https://api.kimi.com/coding",
            [ApiKey("sk-kimi-11111111", note="ywj"), ApiKey("sk-kimi-22222222", note="gsj")],
            available_models=["k3.1-pro"],
        )
        zhipu = ProviderConfig(
            "zhipu",
            "https://open.bigmodel.cn/api/anthropic",
            [ApiKey("sk-zhipu-11111111", note="gsj")],
            available_models=["glm-5.4"],
        )
        zhipu_team = ProviderConfig(
            "zhipu-team",
            "https://open.bigmodel.cn/api/anthropic",
            [ApiKey("sk-team-11111111", note="yang"), ApiKey("sk-team-22222222", note="zhou")],
            available_models=["glm-5.4"],
        )
        minimax = ProviderConfig(
            "minimax",
            "https://api.minimaxi.com/anthropic",
            [
                ApiKey("sk-mm-11111111", note="main", unlimited_weekly=True, five_hour_weight=0.25),
                ApiKey("sk-mm-22222222", note="tmy"),
                ApiKey("sk-mm-33333333", note="ywj"),
            ],
            available_models=["deepseek-flash", "MiniMax-M4"],
        )
        pool_route = RouteConfig(
            pattern=re.compile("^pro-model$"),
            provider_name="kimi",
            model="k3.1-pro",
            targets=[
                RouteTarget("kimi", "k3.1-pro"),
                RouteTarget("zhipu", "glm-5.4"),
                RouteTarget("zhipu-team", "glm-5.4"),
                RouteTarget("minimax", "deepseek-flash"),
            ],
            scheduling=SchedulingConfig(enabled=True, prefix_sticky="weak", poll_interval_seconds=3600.0),
        )
        return GatewayConfig(
            providers={"kimi": kimi, "zhipu": zhipu, "zhipu-team": zhipu_team, "minimax": minimax},
            routes=[pool_route],
        )

    def test_pool_config_roundtrip(self):
        cfg = self._build_pool_config()
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "config.yaml")
            save_config(cfg, path)
            loaded = load_config(path)
        r = loaded.routes[0]
        self.assertTrue(r.is_pool)
        self.assertEqual([(t.provider_name, t.model) for t in r.targets], [
            ("kimi", "k3.1-pro"),
            ("zhipu", "glm-5.4"),
            ("zhipu-team", "glm-5.4"),
            ("minimax", "deepseek-flash"),
        ])
        self.assertTrue(r.scheduling.enabled)

    async def test_pool_unified_scheduling_same_model_fallback_then_cross_model(self):
        cfg = self._build_pool_config()
        calls: list[tuple[str, str, str]] = []
        fail_keys: set[str] = set()

        def upstream(request: httpx.Request) -> httpx.Response:
            k = request.headers.get("x-api-key", "")
            body = json.loads(request.content)
            calls.append((request.url.host, body["model"], k))
            if k in fail_keys:
                return httpx.Response(429, json={"type": "error", "error": {"type": "rate_limit_error", "message": "429"}})
            return httpx.Response(
                200,
                json={
                    "type": "message",
                    "content": [{"type": "text", "text": "ok"}],
                    "usage": {"input_tokens": 20, "cache_read_input_tokens": 1200, "output_tokens": 5},
                },
            )

        async def fake_usage(client, provider, entry, index, timeout):
            # Give zhipu-team/yang highest quota, zhipu/gsj 2nd, kimi/gsj 3rd;
            # zhipu-team/zhou weekly=0%, minimax/ywj 5h=0%, minimax/main 5h=70% (low weight)
            table = {
                "sk-team-11111111": (98.0, 96.0, False),
                "sk-team-22222222": (100.0, 0.0, False),
                "sk-zhipu-11111111": (95.0, 88.0, False),
                "sk-kimi-22222222": (95.0, 85.0, False),
                "sk-kimi-11111111": (90.0, 80.0, False),
                "sk-mm-11111111": (70.0, 100.0, True),
                "sk-mm-22222222": (90.0, 75.0, False),
                "sk-mm-33333333": (0.0, 84.0, False),
            }
            import time as _time
            now = _time.time()
            f5, wk, unlim = table[entry.key]
            q = QuotaInfo(
                five_hour=WindowQuota(f5, now + 3 * 3600.0, 5.0),
                weekly=WindowQuota(wk, now + 3 * 86400.0, unlimited=unlim),
            )
            return UsageResult(provider.name, f"key #{index + 1}", "mock", True, quota=q, index=index)

        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as proxy_client:
            with patch("flexgate.server.httpx.AsyncClient", return_value=proxy_client):
                app = create_app(cfg)
            app.state.client = proxy_client
            app.state.config = cfg
            app.state.scheduler = QuotaScheduler(usage_fetcher=fake_usage)

            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
                # Session A turn 1: picks highest-quota healthy target -> zhipu-team / glm-5.4
                r1 = await client.post("/v1/messages", json={
                    "model": "pro-model",
                    "messages": [{"role": "user", "content": "session A"}],
                })
                self.assertEqual(r1.status_code, 200)
                self.assertEqual(calls[-1][1:], ("glm-5.4", "sk-team-11111111"))

                # Session A turn 2: original key hits 429 -> must prefer same model (zhipu/glm-5.4) before crossing models!
                fail_keys.add("sk-team-11111111")
                r2 = await client.post("/v1/messages", json={
                    "model": "pro-model",
                    "messages": [
                        {"role": "user", "content": "session A"},
                        {"role": "assistant", "content": "ok"},
                        {"role": "user", "content": "step 2"},
                    ],
                })
                self.assertEqual(r2.status_code, 200)
                self.assertEqual(calls[-1][1:], ("glm-5.4", "sk-zhipu-11111111"))

                # Session A turn 3: now zhipu/glm-5.4 also hits 429 -> seamlessly crosses to kimi/k3.1-pro!
                fail_keys.add("sk-zhipu-11111111")
                r3 = await client.post("/v1/messages", json={
                    "model": "pro-model",
                    "messages": [
                        {"role": "user", "content": "session A"},
                        {"role": "assistant", "content": "ok"},
                        {"role": "user", "content": "step 2"},
                        {"role": "assistant", "content": "ok"},
                        {"role": "user", "content": "step 3"},
                    ],
                })
                self.assertEqual(r3.status_code, 200)
                self.assertEqual(calls[-1][1:], ("k3.1-pro", "sk-kimi-22222222"))

                # Session A turn 4 (rolling back to shorter prefix): overwritten to kimi/k3.1-pro!
                r4 = await client.post("/v1/messages", json={
                    "model": "pro-model",
                    "messages": [{"role": "user", "content": "session A"}],
                })
                self.assertEqual(r4.status_code, 200)
                self.assertEqual(calls[-1][1:], ("k3.1-pro", "sk-kimi-22222222"))
                self.assertEqual(app.state.scheduler.prefix_cache.size("pool:^pro-model$"), 1)

                # Fresh Session B with medium/xhigh effort: mapped per target model's supported tiers
                sent_efforts = []
                orig_r5 = await client.post("/v1/messages", json={
                    "model": "pro-model",
                    "output_config": {"effort": "xhigh"},
                    "messages": [{"role": "user", "content": "session B fresh"}],
                })
                self.assertEqual(orig_r5.status_code, 200)
                self.assertNotEqual(calls[-1][2], "sk-kimi-22222222")
                self.assertNotIn(calls[-1][2], ("sk-team-22222222", "sk-mm-33333333"))

                # Verify effort mapping inside pool request body for both /v1/messages and /v1/responses
                captured_bodies = []

                def cap_upstream(request: httpx.Request) -> httpx.Response:
                    captured_bodies.append(json.loads(request.content))
                    return httpx.Response(200, json={
                        "type": "message",
                        "content": [{"type": "text", "text": "ok"}],
                        "stop_reason": "end_turn",
                        "usage": {"input_tokens": 10, "output_tokens": 2},
                    })

                async with httpx.AsyncClient(transport=httpx.MockTransport(cap_upstream)) as cap_client:
                    app.state.client = cap_client
                    r_med = await client.post("/v1/messages", json={
                        "model": "pro-model",
                        "output_config": {"effort": "medium"},
                        "messages": [{"role": "user", "content": "effort med"}],
                    })
                    self.assertEqual(r_med.status_code, 200)
                    self.assertEqual(captured_bodies[-1]["output_config"]["effort"], "high")

                    r_xh = await client.post("/v1/responses", json={
                        "model": "pro-model",
                        "reasoning": {"effort": "xhigh"},
                        "input": "effort xhigh via responses",
                    })
                    self.assertEqual(r_xh.status_code, 200)
                    self.assertEqual(captured_bodies[-1]["output_config"]["effort"], "max")

    def test_pool_low_5h_switches_to_ready_same_model_key_first(self):
        cfg = self._build_pool_config()
        route = cfg.routes[0]
        route.scheduling.five_hour_switch_threshold_percent = 12.0
        route.scheduling.spread_new_requests = False
        mono = FakeClock(1000.0)
        wall = FakeClock(1_800_000_000.0)
        sched = QuotaScheduler(clock_mono=mono, clock_wall=wall)
        targets = [(cfg.providers[t.provider_name], t.model, t.weight) for t in route.targets]

        # Give minimax #3 (ywj) urgent weekly (84% in 2h) but 5h=9% (< 12% switch threshold),
        # while minimax #2 (tmy) has 5h=80% (>= 12%), weekly=80% in 3d.
        mm = cfg.providers["minimax"]
        sched._update_quota_sample(
            sched.state_for(mm, mm.api_keys[2]),
            QuotaInfo(five_hour=WindowQuota(9.0, wall() + 3600, 5.0), weekly=WindowQuota(84.0, wall() + 2 * 3600)),
            wall(),
        )
        sched._update_quota_sample(
            sched.state_for(mm, mm.api_keys[1]),
            QuotaInfo(five_hour=WindowQuota(80.0, wall() + 3600, 5.0), weekly=WindowQuota(80.0, wall() + 3 * 86400)),
            wall(),
        )
        for prov_name in ("kimi", "zhipu", "zhipu-team"):
            for k in cfg.providers[prov_name].api_keys:
                sched._update_quota_sample(
                    sched.state_for(cfg.providers[prov_name], k),
                    QuotaInfo(five_hour=WindowQuota(90.0, wall() + 3600, 5.0), weekly=WindowQuota(40.0, wall() + 5 * 86400)),
                    wall(),
                )
        sched._update_quota_sample(
            sched.state_for(mm, mm.api_keys[0]),
            QuotaInfo(five_hour=WindowQuota(90.0, wall() + 3600, 5.0), weekly=WindowQuota(100.0, wall() + 86400, unlimited=True)),
            wall(),
        )

        # New session skips low-5h minimax#3 and picks Ready minimax#2
        body = {"model": "pro-model", "messages": [{"role": "user", "content": "fresh pool"}]}
        plan = sched.plan_pool_candidates("pool:^pro-model$", targets, body, route.scheduling)
        self.assertEqual(plan.candidates[0].binding, ("minimax", "deepseek-flash", 1))
        self.assertIn("skipped-low5h:1", plan.reason)

        # Sticky weak session previously on minimax#3 yields to Ready same-model minimax#2
        h = extract_prefix_hashes(body)
        sched.prefix_cache.record(
            "pool:^pro-model$", h, key_index=2, now=mono(), ttl=3600.0, max_entries=64,
            target_provider="minimax", target_model="deepseek-flash",
        )
        plan2 = sched.plan_pool_candidates("pool:^pro-model$", targets, body, route.scheduling)
        self.assertEqual(plan2.candidates[0].binding, ("minimax", "deepseek-flash", 1))
        self.assertIn("low5h", plan2.reason)


if __name__ == "__main__":
    unittest.main()
