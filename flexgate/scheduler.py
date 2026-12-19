"""Quota-aware load balancing, overwrite prefix affinity, and 5h adaptive pacing.

Enabled per provider via ``providers.<name>.scheduling.enabled: true``.
State lives on the FastAPI/Starlette app (keyed by ``(base_url, key_fp)``) so
config hot-reloads keep live quota snapshots, rate estimates, and prefix cache.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from typing import Any, Callable

import httpx

from flexgate.config import (
    ApiKey,
    ProviderConfig,
    RouteConfig,
    SchedulingConfig,
    is_placeholder_key,
)
from flexgate.usage import QuotaInfo, check_key_usage

logger = logging.getLogger("flexgate.scheduler")

# Minimum input size (tokens) before a zero cache-read hit on a sticky turn is
# counted toward cache expiration. Two consecutive misses are required so
# transient multi-replica flaps (e.g. MiniMax) do not prematurely evict entries.
MIN_CACHE_CHECK_INPUT_TOKENS = 1024
CONSECUTIVE_MISSES_TO_EVICT = 2

# Window over which consecutive new requests receive a mild spread penalty on
# the key that just served a new request, distributing fresh sessions across keys.
_NEW_DISPATCH_SPREAD_WINDOW_S = 60.0
_WEEK_SECONDS = 7.0 * 86400.0
_MIN_WEEKLY_LEFT_SECONDS = 6.0 * 3600.0
_WEEKLY_TAPER_WINDOW_S = 3600.0  # taper weekly urgency during the final hour before reset
_FIVE_H_WINDOW_SECONDS = 5.0 * 3600.0
_FIVE_H_GUARD_THRESHOLD = 40.0
_LOG3 = math.log(3.0)


def _key_fp(base_url: str, key: str) -> str:
    return hashlib.sha256(f"{base_url.rstrip('/')}|{key}".encode()).hexdigest()[:16]


def _mask_key(key: str) -> str:
    if len(key) <= 8:
        return "***"
    return key[:4] + "***" + key[-4:]


def _strip_volatile_fields(obj: Any) -> Any:
    """Normalize prompt structures so transient cache_control markers don't break prefix matching."""
    if isinstance(obj, dict):
        return {
            k: _strip_volatile_fields(v)
            for k, v in sorted(obj.items())
            if k != "cache_control"
        }
    if isinstance(obj, list):
        return [_strip_volatile_fields(v) for v in obj]
    return obj


def _digest(prev: str, payload: Any) -> str:
    encoded = json.dumps(_strip_volatile_fields(payload), ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(f"{prev}|{encoded}".encode()).hexdigest()[:16]


def extract_prefix_hashes(body_json: dict, wire: str = "anthropic") -> tuple[str, ...]:
    """Build an incremental hash chain starting at the first message/input item.

    Shared system/tools alone are never returned as a matchable prefix: two
    unrelated sessions share the same system prompt and tools, so matching only
    begins once the first user message/input item is included (``h_0``).
    """
    model = str(body_json.get("model") or "")
    if wire == "responses":
        header = {
            "w": "responses",
            "model": model,
            "instructions": body_json.get("instructions"),
            "tools": body_json.get("tools"),
        }
        raw_items = body_json.get("input")
        if isinstance(raw_items, str):
            items: list[Any] = [{"role": "user", "content": raw_items}]
        elif isinstance(raw_items, list):
            items = raw_items
        else:
            items = []
    else:
        header = {
            "w": "anthropic",
            "model": model,
            "system": body_json.get("system"),
            "tools": body_json.get("tools"),
        }
        raw_msgs = body_json.get("messages")
        items = raw_msgs if isinstance(raw_msgs, list) else []

    if not items:
        return ()

    acc = _digest("root", header)
    chain: list[str] = []
    for item in items:
        acc = _digest(acc, item)
        chain.append(acc)
    return tuple(chain)


def _lcp_len(a: tuple[str, ...], b: tuple[str, ...]) -> int:
    n = min(len(a), len(b))
    i = 0
    while i < n and a[i] == b[i]:
        i += 1
    return i


@dataclass
class PrefixEntry:
    entry_id: int
    hashes: tuple[str, ...]
    key_index: int
    updated_at: float
    provider_name: str = ""
    model: str = ""
    consecutive_misses: int = 0


class PrefixAffinityCache:
    """Overwrite-style prefix cache per scope (provider name or pool route).

    Instead of retaining separate entries for ``A``, ``AB``, and ``ABC``, an
    extending request ``AB`` overwrites ``A`` in place so each session keeps a
    single compressed entry whose ``hashes`` tuple matches both ``A`` and ``AB``.
    Switching keys/targets overwrites any matching / same-root stale entries so
    never two conflicting bindings remain. Entries expire after ``ttl``
    (default 3 days) or after consecutive upstream cache misses.
    """

    def __init__(self) -> None:
        self._by_provider: dict[str, OrderedDict[int, PrefixEntry]] = {}
        self._next_id: int = 1

    def _store(self, provider_name: str) -> OrderedDict[int, PrefixEntry]:
        return self._by_provider.setdefault(provider_name, OrderedDict())

    def prune_expired(self, provider_name: str, now: float, ttl: float) -> int:
        store = self._by_provider.get(provider_name)
        if not store:
            return 0
        expired = [eid for eid, entry in store.items() if now - entry.updated_at > ttl]
        for eid in expired:
            del store[eid]
        return len(expired)

    def size(self, provider_name: str) -> int:
        store = self._by_provider.get(provider_name)
        return len(store) if store else 0

    def lookup(
        self,
        provider_name: str,
        hashes: tuple[str, ...],
        now: float,
        ttl: float,
    ) -> tuple[int, PrefixEntry, int] | None:
        """Find the single best entry sharing a prefix with ``hashes`` (at least ``h_0``).

        Returns ``(entry_id, entry, matched_prefix_len)`` or None.
        """
        if not hashes:
            return None
        self.prune_expired(provider_name, now, ttl)
        store = self._by_provider.get(provider_name)
        if not store:
            return None
        root = hashes[0]
        best: tuple[int, float, int, PrefixEntry] | None = None
        for eid, entry in store.items():
            if not entry.hashes or entry.hashes[0] != root:
                continue
            lcp = _lcp_len(entry.hashes, hashes)
            if lcp <= 0:
                continue
            cand = (lcp, entry.updated_at, eid, entry)
            if best is None or (cand[0], cand[1]) > (best[0], best[1]):
                best = cand
        if best is None:
            return None
        lcp, _, eid, entry = best
        store.move_to_end(eid)
        return eid, entry, lcp

    def record(
        self,
        provider_name: str,
        hashes: tuple[str, ...],
        key_index: int,
        now: float,
        ttl: float,
        max_entries: int,
        *,
        matched_entry_id: int | None = None,
        replaced_old_key: int | None = None,
        target_provider: str = "",
        target_model: str = "",
        replaced_old_target: tuple[str, str, int] | None = None,
        consecutive_misses: int = 0,
    ) -> int | None:
        """Insert or overwrite the prefix entry for ``hashes``."""
        if not hashes:
            return None
        self.prune_expired(provider_name, now, ttl)
        store = self._store(provider_name)
        root = hashes[0]
        new_binding = (target_provider, target_model, key_index)

        to_remove: list[int] = []
        for eid, entry in store.items():
            if eid == matched_entry_id:
                to_remove.append(eid)
                continue
            if not entry.hashes or entry.hashes[0] != root:
                continue
            lcp = _lcp_len(entry.hashes, hashes)
            entry_binding = (entry.provider_name, entry.model, entry.key_index)
            if lcp == len(entry.hashes):
                # Old entry is a prefix of new hashes (e.g. A covered by AB) -> overwrite.
                to_remove.append(eid)
            elif replaced_old_target is not None and entry_binding == replaced_old_target:
                to_remove.append(eid)
            elif replaced_old_key is not None and entry.key_index == replaced_old_key and not target_provider:
                # Old key exhausted/switched: clear any stale binding under the same root.
                to_remove.append(eid)
            elif lcp == len(hashes) and entry_binding != new_binding:
                # Same prefix now served by a new key/target -> overwrite old binding.
                to_remove.append(eid)

        for eid in to_remove:
            store.pop(eid, None)

        eid = self._next_id
        self._next_id += 1
        store[eid] = PrefixEntry(
            entry_id=eid,
            hashes=hashes,
            key_index=key_index,
            updated_at=now,
            provider_name=target_provider,
            model=target_model,
            consecutive_misses=consecutive_misses,
        )
        store.move_to_end(eid)
        while len(store) > max_entries:
            store.popitem(last=False)
        return eid

    def record_miss(self, provider_name: str, entry_id: int) -> int:
        """Increment miss counter for an entry. Returns new miss count (0 if missing)."""
        store = self._by_provider.get(provider_name)
        if not store or entry_id not in store:
            return 0
        entry = store[entry_id]
        entry.consecutive_misses += 1
        return entry.consecutive_misses

    def invalidate(
        self,
        provider_name: str,
        *,
        entry_id: int | None = None,
        hashes: tuple[str, ...] = (),
    ) -> int:
        """Remove an invalidated entry (e.g. when upstream reports cache miss)."""
        store = self._by_provider.get(provider_name)
        if not store:
            return 0
        removed = 0
        if entry_id is not None and entry_id in store:
            del store[entry_id]
            removed += 1
        if removed == 0 and hashes:
            root = hashes[0]
            dead = [
                eid for eid, entry in store.items()
                if entry.hashes and entry.hashes[0] == root and _lcp_len(entry.hashes, hashes) > 0
            ]
            for eid in dead:
                del store[eid]
                removed += 1
        return removed


@dataclass
class KeyRuntimeState:
    quota: QuotaInfo | None = None
    last_poll_mono: float = 0.0
    in_flight: int = 0
    last_new_dispatch_mono: float = 0.0
    cooldown_until_mono: float = 0.0
    samples_5h: deque[tuple[float, float]] = field(default_factory=lambda: deque(maxlen=24))
    ema_burn_pct_per_sec: float = 0.0
    requests_since_drop: int = 0
    avg_pct_per_req: float = 1.0
    next_slot_mono: float = 0.0
    poll_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    pacing_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass
class DispatchPlan:
    candidate_indices: list[int]
    prefix_hashes: tuple[str, ...]
    matched_entry_id: int | None
    matched_key_index: int | None
    is_new_prefix: bool
    reason: str


@dataclass
class PoolCandidate:
    provider: ProviderConfig
    model: str
    key_index: int
    entry: ApiKey
    weight: float = 1.0

    @property
    def binding(self) -> tuple[str, str, int]:
        return (self.provider.name, self.model, self.key_index)

    @property
    def label(self) -> str:
        note = f"[{self.entry.note}]" if self.entry.note else ""
        return f"{self.provider.name}/{self.model}#{self.key_index + 1}{note}"


@dataclass
class PoolDispatchPlan:
    scope: str
    candidates: list[PoolCandidate]
    prefix_hashes: tuple[str, ...]
    matched_entry_id: int | None
    matched_binding: tuple[str, str, int] | None
    is_new_prefix: bool
    reason: str


@dataclass
class UsageObservation:
    input_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    seen: bool = False


class StreamUsageSniffer:
    """Zero-copy passive SSE usage sniffer for Anthropic and OpenAI Responses streams.

    Reads only ``message_start`` / ``message_delta`` / ``response.completed``
    events from forwarded bytes without altering the byte stream.
    """

    def __init__(self) -> None:
        self._buf = ""
        self.obs = UsageObservation()

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        try:
            text = chunk.decode("utf-8", errors="ignore")
        except Exception:
            return
        self._buf += text
        # Cap buffer to protect memory if upstream sends huge single lines.
        if len(self._buf) > 65536 and "\n" not in self._buf:
            self._buf = self._buf[-8192:]
            return
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            line = line.strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            if "usage" not in payload:
                continue
            try:
                data = json.loads(payload)
            except ValueError:
                continue
            self._extract(data)

    def _extract(self, data: Any) -> None:
        if not isinstance(data, dict):
            return
        usage = None
        if isinstance(data.get("usage"), dict):
            usage = data["usage"]
        elif isinstance(data.get("message"), dict) and isinstance(data["message"].get("usage"), dict):
            usage = data["message"]["usage"]
        elif isinstance(data.get("response"), dict) and isinstance(data["response"].get("usage"), dict):
            usage = data["response"]["usage"]
        if not isinstance(usage, dict):
            return
        inp = usage.get("input_tokens")
        if isinstance(inp, (int, float)):
            self.obs.input_tokens = max(self.obs.input_tokens, int(inp))
            self.obs.seen = True
        cr = usage.get("cache_read_input_tokens")
        if isinstance(cr, (int, float)):
            self.obs.cache_read_tokens = max(self.obs.cache_read_tokens, int(cr))
            self.obs.seen = True
        cc = usage.get("cache_creation_input_tokens")
        if isinstance(cc, (int, float)):
            self.obs.cache_creation_tokens = max(self.obs.cache_creation_tokens, int(cc))
            self.obs.seen = True
        details = usage.get("input_tokens_details")
        if isinstance(details, dict):
            cached = details.get("cached_tokens")
            if isinstance(cached, (int, float)):
                self.obs.cache_read_tokens = max(self.obs.cache_read_tokens, int(cached))
                self.obs.seen = True


def extract_json_usage(data: Any) -> UsageObservation:
    obs = UsageObservation()
    if not isinstance(data, dict):
        return obs
    sniffer = StreamUsageSniffer()
    sniffer._extract(data)
    return sniffer.obs


class QuotaScheduler:
    """Manages quota tracking, prefix affinity, key scoring, and 5h pacing."""

    def __init__(
        self,
        *,
        clock_mono: Callable[[], float] = time.monotonic,
        clock_wall: Callable[[], float] = time.time,
        usage_fetcher=check_key_usage,
    ) -> None:
        self._mono = clock_mono
        self._wall = clock_wall
        self._usage_fetcher = usage_fetcher
        self._states: dict[str, KeyRuntimeState] = {}
        self.prefix_cache = PrefixAffinityCache()
        self._bg_tasks: set[asyncio.Task] = set()

    def state_for(self, provider: ProviderConfig, entry: ApiKey) -> KeyRuntimeState:
        fp = _key_fp(provider.base_url, entry.key)
        state = self._states.get(fp)
        if state is None:
            state = KeyRuntimeState()
            self._states[fp] = state
        return state

    def _update_quota_sample(self, state: KeyRuntimeState, quota: QuotaInfo, wall_now: float) -> None:
        state.quota = quota
        five = quota.five_hour
        if five is None or five.remaining_percent is None:
            return
        rem = float(five.remaining_percent)
        if state.samples_5h:
            prev_t, prev_rem = state.samples_5h[-1]
            # Window reset (remaining jumped up significantly): reset burn history.
            if rem > prev_rem + 5.0:
                state.samples_5h.clear()
                state.ema_burn_pct_per_sec = 0.0
                state.requests_since_drop = 0
            elif rem < prev_rem and wall_now > prev_t:
                drop = prev_rem - rem
                dt = max(1.0, wall_now - prev_t)
                inst_rate = drop / dt
                if state.ema_burn_pct_per_sec <= 0.0:
                    state.ema_burn_pct_per_sec = inst_rate
                else:
                    state.ema_burn_pct_per_sec = 0.5 * inst_rate + 0.5 * state.ema_burn_pct_per_sec
                if state.requests_since_drop > 0:
                    per_req = drop / state.requests_since_drop
                    state.avg_pct_per_req = max(0.05, min(20.0, 0.5 * per_req + 0.5 * state.avg_pct_per_req))
                    state.requests_since_drop = 0
            elif rem == prev_rem and wall_now - prev_t >= 60.0:
                # Idle / low consumption decay so stale spikes don't pace forever.
                state.ema_burn_pct_per_sec *= 0.7
        state.samples_5h.append((wall_now, rem))

    async def _poll_one(
        self,
        client: httpx.AsyncClient,
        provider: ProviderConfig,
        entry: ApiKey,
        index: int,
        timeout: float = 5.0,
        poll_interval_override: float | None = None,
    ) -> None:
        if is_placeholder_key(entry.key):
            return
        state = self.state_for(provider, entry)
        async with state.poll_lock:
            now_mono = self._mono()
            cfg = provider.scheduling
            poll_interval = (
                poll_interval_override
                if poll_interval_override is not None
                else (cfg.poll_interval_seconds if cfg else 60.0)
            )
            if state.last_poll_mono > 0 and now_mono - state.last_poll_mono < min(poll_interval, 10.0):
                return
            try:
                res = await self._usage_fetcher(client, provider, entry, index, timeout)
            except Exception:
                logger.debug("Quota poll failed for %s key #%d", provider.name, index + 1, exc_info=True)
                state.last_poll_mono = self._mono()
                return
            state.last_poll_mono = self._mono()
            if res.ok and res.quota is not None:
                self._update_quota_sample(state, res.quota, self._wall())

    async def ensure_quotas(
        self,
        client: httpx.AsyncClient,
        provider: ProviderConfig,
        *,
        force_sync: bool = False,
        sched_cfg: SchedulingConfig | None = None,
    ) -> None:
        cfg = sched_cfg or provider.scheduling
        if cfg is None or not cfg.enabled:
            return
        now_mono = self._mono()
        initial_tasks = []
        refresh_tasks = []
        for idx, entry in enumerate(provider.api_keys):
            if is_placeholder_key(entry.key):
                continue
            state = self.state_for(provider, entry)
            five_rem = self._five_hour_remaining(state.quota)
            five_reset = state.quota.five_hour.reset_epoch if (state.quota and state.quota.five_hour) else None
            wk_reset = state.quota.weekly.reset_epoch if (state.quota and state.quota.weekly) else None
            wall_now = self._wall()
            reset_passed = (
                (five_rem is not None and five_rem <= 0.0 and five_reset is not None and wall_now >= five_reset)
                or (
                    not self._is_weekly_unlimited(entry, state.quota)
                    and self._weekly_remaining(state.quota) is not None
                    and self._weekly_remaining(state.quota) <= 0.0
                    and wk_reset is not None
                    and wall_now >= wk_reset
                )
            )
            low_water = max(20.0, cfg.five_hour_switch_threshold_percent * 2.0)
            active_burst = state.requests_since_drop >= 5
            eff_interval = (
                min(cfg.poll_interval_seconds, 15.0)
                if ((five_rem is not None and five_rem < low_water) or active_burst)
                else cfg.poll_interval_seconds
            )
            if state.last_poll_mono == 0.0 or reset_passed:
                initial_tasks.append(
                    self._poll_one(client, provider, entry, idx, timeout=4.0, poll_interval_override=eff_interval)
                )
            elif force_sync or (now_mono - state.last_poll_mono >= eff_interval):
                refresh_tasks.append(
                    self._poll_one(client, provider, entry, idx, timeout=5.0, poll_interval_override=eff_interval)
                )

        if initial_tasks:
            # Cold start: wait briefly once so we don't blindly route into an already-0% key.
            await asyncio.gather(*initial_tasks, return_exceptions=True)
        if refresh_tasks:
            if force_sync:
                await asyncio.gather(*refresh_tasks, return_exceptions=True)
            else:
                for coro in refresh_tasks:
                    task = asyncio.create_task(coro)
                    self._bg_tasks.add(task)
                    task.add_done_callback(self._bg_tasks.discard)

    async def ensure_pool_quotas(
        self,
        client: httpx.AsyncClient,
        targets: list[tuple[ProviderConfig, str, float]],
        sched_cfg: SchedulingConfig,
        *,
        force_sync: bool = False,
    ) -> None:
        if not sched_cfg.enabled:
            return
        seen: set[str] = set()
        providers: list[ProviderConfig] = []
        for prov, _, _ in targets:
            if prov.name not in seen:
                seen.add(prov.name)
                providers.append(prov)
        await asyncio.gather(*(
            self.ensure_quotas(client, prov, force_sync=force_sync, sched_cfg=sched_cfg)
            for prov in providers
        ), return_exceptions=True)

    def _is_weekly_unlimited(self, entry: ApiKey, quota: QuotaInfo | None) -> bool:
        if entry.unlimited_weekly is True:
            return True
        if entry.unlimited_weekly is False:
            return False
        if quota is not None and quota.weekly is not None and quota.weekly.unlimited:
            return True
        return False

    def _five_hour_remaining(self, quota: QuotaInfo | None) -> float | None:
        if quota is None or quota.five_hour is None:
            return None
        return quota.five_hour.remaining_percent

    def _weekly_remaining(self, quota: QuotaInfo | None) -> float | None:
        if quota is None or quota.weekly is None:
            return None
        return quota.weekly.remaining_percent

    def compute_target_interval(
        self,
        provider: ProviderConfig,
        entry: ApiKey,
        state: KeyRuntimeState,
        sched_cfg: SchedulingConfig | None = None,
    ) -> tuple[float, str]:
        """Compute required pacing interval (seconds) for this key's 5h window."""
        cfg = sched_cfg or provider.scheduling
        if cfg is None or not cfg.enabled or cfg.max_delay_seconds <= 0:
            return 0.0, ""
        quota = state.quota
        if quota is None or quota.five_hour is None:
            return 0.0, ""
        rem = quota.five_hour.remaining_percent
        reset_epoch = quota.five_hour.reset_epoch
        if rem is None or reset_epoch is None:
            return 0.0, ""

        used_pct = 100.0 - rem
        weight = max(0.05, entry.five_hour_weight)
        effective_start_used = (
            max(10.0, cfg.five_hour_pace_start_used * weight)
            if weight < 1.0
            else cfg.five_hour_pace_start_used
        )
        if used_pct < effective_start_used:
            return 0.0, ""

        wall_now = self._wall()
        time_left = max(60.0, reset_epoch - wall_now)
        avail = max(0.0, rem - cfg.five_hour_reserve_percent)

        # Near-empty guard: protect the last few percent of the 5h window.
        if avail <= 0.0:
            interval = min(cfg.max_delay_seconds, max(5.0, time_left / 30.0))
            return interval, f"5h near-empty ({rem:.0f}% rem, reset {int(time_left)}s)"

        v_target = avail / time_left  # allowed %/s
        v_actual = state.ema_burn_pct_per_sec
        # Always compare against the window's implied average burn rate once
        # past the start threshold: if cumulative usage is already ahead of the
        # 5h timeline (e.g. 25% used in the first 30m), pace immediately even
        # if EMA has not warmed up or decayed during a brief pause.
        window_secs = (quota.five_hour.window_hours or 5.0) * 3600.0
        elapsed = window_secs - time_left
        if elapsed >= 120.0:
            v_implied = used_pct / elapsed
            if v_implied > v_actual:
                v_actual = v_implied
        if v_actual <= 0.0:
            return 0.0, ""

        ratio = v_actual / v_target
        if ratio <= 1.0:
            return 0.0, ""

        # Target spacing to bring consumption back below v_target (do not
        # discount below 1.0x ideal_interval when already over-burning).
        ideal_interval = state.avg_pct_per_req / v_target
        excess = min(ratio - 1.0, 2.0)
        interval = min(cfg.max_delay_seconds, ideal_interval * (1.0 + 0.5 * excess))
        if interval < 0.25:
            return 0.0, ""
        return interval, f"5h rem {rem:.0f}% (reset {int(time_left)}s), burn {ratio:.2f}x"

    def estimate_wait_seconds(
        self,
        provider: ProviderConfig,
        entry: ApiKey,
        state: KeyRuntimeState,
        sched_cfg: SchedulingConfig | None = None,
    ) -> float:
        cfg = sched_cfg or provider.scheduling
        if cfg is None or not cfg.enabled:
            return 0.0
        interval, _ = self.compute_target_interval(provider, entry, state, sched_cfg=cfg)
        now_mono = self._mono()
        queued = max(0.0, state.next_slot_mono - now_mono)
        if interval <= 0.0:
            return min(cfg.max_delay_seconds, queued)
        return min(cfg.max_delay_seconds, max(queued, interval))

    def _score_key(
        self,
        provider: ProviderConfig,
        entry: ApiKey,
        state: KeyRuntimeState,
        cfg: SchedulingConfig,
    ) -> tuple[bool, int, float, float]:
        """Return ``(available, in_flight, score, est_wait)`` for sorting candidates.

        Weekly-drain-first policy:
        1. Maximize utilization of finite weekly quotas before they reset and
           expire — keys with high ``remaining_weekly / remaining_week_time``
           (``U_w > 1``) always rank ahead of leisurely or unlimited keys.
        2. Unlimited-weekly keys (e.g. MiniMax ``main``) anchor at the pace line
           (``U_w = 1.0 -> score 1.0``), so they automatically step in to absorb
           load once finite weekly quotas become tight (``U_w < 1``).
        3. The 5h window acts purely as a safety guardrail: healthy keys
           (``5h >= 30%``, or ``>= 60%`` for small-5h-bucket keys) suffer zero
           penalty so 5h differences never override weekly drain priority.
        """
        now_mono = self._mono()
        wall_now = self._wall()
        quota = state.quota

        cooling = now_mono < state.cooldown_until_mono
        five_rem = self._five_hour_remaining(quota)
        weekly_unlimited = self._is_weekly_unlimited(entry, quota)
        weekly_rem = self._weekly_remaining(quota)

        exhausted = (
            (five_rem is not None and five_rem <= 0.0)
            or (not weekly_unlimited and weekly_rem is not None and weekly_rem <= 0.0)
        )
        available = (not cooling) and (not exhausted)

        # 1. Primary score: weekly drain urgency (higher = more likely to waste before reset).
        if weekly_unlimited:
            # Anchor at U_w = 1.0: drain expiring finite weekly pools first, then
            # let unlimited keys absorb traffic once finite keys drop below pace.
            weekly_score = 1.0
        elif weekly_rem is None:
            weekly_score = 0.8
        else:
            w_frac = max(0.0, min(1.0, weekly_rem / 100.0))
            reset_epoch = quota.weekly.reset_epoch if (quota and quota.weekly) else None
            raw_left_s = (reset_epoch - wall_now) if (reset_epoch is not None and reset_epoch > wall_now) else None
            if raw_left_s is not None:
                time_left_s = max(_MIN_WEEKLY_LEFT_SECONDS, min(_WEEK_SECONDS, raw_left_s))
                time_left_frac = time_left_s / _WEEK_SECONDS
            else:
                time_left_frac = 0.5
            drain_ratio = w_frac / time_left_frac  # U_w: >1 behind pace (drain first), <1 tight
            weekly_score = math.log1p(2.0 * drain_ratio) / _LOG3
            # In the final hour before weekly reset, remaining weekly quota can
            # no longer be meaningfully drained without crushing the 5h window —
            # drop excess weekly urgency (> 1.0) so keys with ample 5h share load.
            if raw_left_s is not None and raw_left_s < _WEEKLY_TAPER_WINDOW_S and weekly_score > 1.0:
                weekly_score = 1.0

        # 2. Secondary guardrail: 5h window only dampens when nearing exhaustion.
        weight = max(0.05, entry.five_hour_weight)
        guard_threshold = (
            min(80.0, max(_FIVE_H_GUARD_THRESHOLD, _FIVE_H_GUARD_THRESHOLD / math.sqrt(weight)))
            if weight < 1.0
            else _FIVE_H_GUARD_THRESHOLD
        )
        if five_rem is None or five_rem >= guard_threshold:
            five_h_guard = 1.0
        else:
            five_h_guard = 0.25 + 0.75 * max(0.0, five_rem / guard_threshold)

        # 3. Active 5h pacing delay penalty (steer new traffic to unpaced peers).
        est_wait = self.estimate_wait_seconds(provider, entry, state, sched_cfg=cfg)
        delay_factor = 1.0 / (1.0 + est_wait / 10.0)

        # 4. Mild spread penalty to rotate fresh requests among similarly urgent keys.
        spread_factor = 1.0
        if cfg.spread_new_requests and state.last_new_dispatch_mono > 0.0:
            age = max(0.0, now_mono - state.last_new_dispatch_mono)
            if age < _NEW_DISPATCH_SPREAD_WINDOW_S:
                spread_factor = 0.85 + 0.15 * (age / _NEW_DISPATCH_SPREAD_WINDOW_S)

        score = weekly_score * five_h_guard * delay_factor * spread_factor
        return available, state.in_flight, score, est_wait

    def _is_below_switch_threshold(self, state: KeyRuntimeState, cfg: SchedulingConfig) -> bool:
        """True when this key's 5h remaining% fell below the auto-switch threshold."""
        if cfg.five_hour_switch_threshold_percent <= 0.0:
            return False
        five_rem = self._five_hour_remaining(state.quota)
        return five_rem is not None and five_rem < cfg.five_hour_switch_threshold_percent

    def _is_quota_exhausted(self, entry: ApiKey, state: KeyRuntimeState) -> bool:
        quota = state.quota
        five_rem = self._five_hour_remaining(quota)
        weekly_unlimited = self._is_weekly_unlimited(entry, quota)
        weekly_rem = self._weekly_remaining(quota)
        return (
            (five_rem is not None and five_rem <= 0.0)
            or (not weekly_unlimited and weekly_rem is not None and weekly_rem <= 0.0)
        )

    def should_recheck_exhausted(self, pairs: list[tuple[ProviderConfig, ApiKey]], min_age_s: float = 15.0) -> bool:
        now_mono = self._mono()
        wall_now = self._wall()
        for prov, entry in pairs:
            if is_placeholder_key(entry.key):
                continue
            st = self.state_for(prov, entry)
            if st.last_poll_mono == 0.0 or (now_mono - st.last_poll_mono >= min_age_s):
                return True
            q = st.quota
            if q and q.five_hour and q.five_hour.reset_epoch and wall_now >= q.five_hour.reset_epoch:
                return True
            if q and q.weekly and q.weekly.reset_epoch and wall_now >= q.weekly.reset_epoch:
                return True
        return False

    def exhaustion_message(self, label: str, pairs: list[tuple[ProviderConfig, ApiKey]]) -> str:
        wall_now = self._wall()
        earliest_secs: list[float] = []
        for prov, entry in pairs:
            st = self.state_for(prov, entry)
            q = st.quota
            if q is None:
                continue
            five_rem = self._five_hour_remaining(q)
            weekly_unlim = self._is_weekly_unlimited(entry, q)
            weekly_rem = self._weekly_remaining(q)
            if five_rem is not None and five_rem <= 0.0 and q.five_hour and q.five_hour.reset_epoch:
                earliest_secs.append(max(0.0, q.five_hour.reset_epoch - wall_now))
            elif not weekly_unlim and weekly_rem is not None and weekly_rem <= 0.0 and q.weekly and q.weekly.reset_epoch:
                earliest_secs.append(max(0.0, q.weekly.reset_epoch - wall_now))
        suffix = ""
        if earliest_secs:
            secs = int(min(earliest_secs))
            if secs < 60:
                eta = f"{secs}s"
            elif secs < 3600:
                eta = f"{secs // 60}m"
            else:
                eta = f"{secs // 3600}h {(secs % 3600) // 60}m"
            suffix = f"; earliest reset in {eta}"
        return f"{label} quota exhausted on all {len(pairs)} key(s) (5h/weekly limit reached{suffix})"

    def plan_candidates(
        self,
        provider: ProviderConfig,
        body_json: dict,
        route: RouteConfig,
    ) -> DispatchPlan:
        """Return ordered candidate key indices and prefix match metadata.

        Exhausted keys (5h <= 0% or non-unlimited weekly <= 0%) are excluded
        from retry altogether so requests fail fast with HTTP 429 instead of
        burning pacing delays against empty quotas. Remaining keys are ordered:
        1. Ready keys: available and 5h >= ``five_hour_switch_threshold_percent``
        2. Low-5h reserve keys: available and 0% < 5h < threshold
        3. Cooling keys: non-exhausted keys in transient 429 cooldown
        """
        cfg = provider.scheduling
        n = len(provider.api_keys)
        if cfg is None or not cfg.enabled:
            start = route.key_index % n
            return DispatchPlan(
                candidate_indices=[(start + step) % n for step in range(n)],
                prefix_hashes=(),
                matched_entry_id=None,
                matched_key_index=None,
                is_new_prefix=False,
                reason="static",
            )

        now_mono = self._mono()
        hashes = (
            extract_prefix_hashes(body_json, provider.wire)
            if cfg.prefix_sticky != "off"
            else ()
        )
        match = (
            self.prefix_cache.lookup(provider.name, hashes, now_mono, cfg.prefix_cache_ttl_seconds)
            if hashes
            else None
        )
        matched_entry_id = match[0] if match else None
        matched_key_index = match[1].key_index if (match and 0 <= match[1].key_index < n) else None

        # Score every key; exhausted keys (5h/weekly == 0%) are excluded completely.
        scored: list[tuple[bool, bool, bool, int, float, float, int]] = []
        by_idx: dict[int, tuple[bool, bool, bool, int, float, float]] = {}
        for idx, entry in enumerate(provider.api_keys):
            state = self.state_for(provider, entry)
            avail, inflight, score, est_wait = self._score_key(provider, entry, state, cfg)
            exhausted = self._is_quota_exhausted(entry, state)
            low_5h = avail and self._is_below_switch_threshold(state, cfg)
            scored.append((avail, low_5h, exhausted, inflight, score, est_wait, idx))
            by_idx[idx] = (avail, low_5h, exhausted, inflight, score, est_wait)

        ready_sorted = sorted(
            [item for item in scored if item[0] and not item[1]],
            key=lambda x: (x[3], -x[4], x[6]),
        )
        low5h_sorted = sorted(
            [item for item in scored if item[0] and item[1]],
            key=lambda x: (x[3], -x[4], x[6]),
        )
        # Only non-exhausted keys in transient cooldown stay as tail fallback.
        cooling_sorted = sorted(
            [item for item in scored if not item[0] and not item[2]],
            key=lambda x: (-x[4], x[6]),
        )
        ranked = (
            [item[6] for item in ready_sorted]
            + [item[6] for item in low5h_sorted]
            + [item[6] for item in cooling_sorted]
        )

        if not ranked:
            return DispatchPlan(
                candidate_indices=[],
                prefix_hashes=hashes,
                matched_entry_id=matched_entry_id,
                matched_key_index=matched_key_index,
                is_new_prefix=matched_key_index is None,
                reason="all-exhausted",
            )

        if matched_key_index is not None and cfg.prefix_sticky != "off":
            m_avail, m_low5h, m_exhausted, _, _, m_wait = by_idx[matched_key_index]
            if cfg.prefix_sticky == "strict":
                if m_avail:
                    ranked = [matched_key_index] + [i for i in ranked if i != matched_key_index]
                    return DispatchPlan(
                        candidate_indices=ranked,
                        prefix_hashes=hashes,
                        matched_entry_id=matched_entry_id,
                        matched_key_index=matched_key_index,
                        is_new_prefix=False,
                        reason=f"prefix-strict(key#{matched_key_index + 1})",
                    )
                return DispatchPlan(
                    candidate_indices=ranked,
                    prefix_hashes=hashes,
                    matched_entry_id=matched_entry_id,
                    matched_key_index=matched_key_index,
                    is_new_prefix=False,
                    reason=f"prefix-strict-bypass(key#{matched_key_index + 1}-{'exhausted' if m_exhausted else 'cooling'})",
                )

            has_ready_peer = any(item[6] != matched_key_index for item in ready_sorted)
            should_yield = (not m_avail) or (m_low5h and has_ready_peer)
            if not should_yield or ranked[0] == matched_key_index:
                ranked = [matched_key_index] + [i for i in ranked if i != matched_key_index]
                return DispatchPlan(
                    candidate_indices=ranked,
                    prefix_hashes=hashes,
                    matched_entry_id=matched_entry_id,
                    matched_key_index=matched_key_index,
                    is_new_prefix=False,
                    reason=f"prefix-weak(key#{matched_key_index + 1})",
                )
            why = "low5h" if (m_avail and m_low5h) else ("exhausted" if m_exhausted else "cooling")
            return DispatchPlan(
                candidate_indices=ranked,
                prefix_hashes=hashes,
                matched_entry_id=matched_entry_id,
                matched_key_index=matched_key_index,
                is_new_prefix=False,
                reason=f"prefix-weak-yield(key#{matched_key_index + 1}-{why}->key#{ranked[0] + 1})",
            )

        skipped_note = (
            f", skipped-low5h:{','.join(f'#{item[6] + 1}' for item in low5h_sorted)}"
            if (ready_sorted and low5h_sorted)
            else ""
        )
        return DispatchPlan(
            candidate_indices=ranked,
            prefix_hashes=hashes,
            matched_entry_id=None,
            matched_key_index=None,
            is_new_prefix=True,
            reason=f"balanced(key#{ranked[0] + 1}{skipped_note})",
        )

    def plan_pool_candidates(
        self,
        scope: str,
        targets: list[tuple[ProviderConfig, str, float]],
        body_json: dict,
        sched_cfg: SchedulingConfig,
        *,
        wire: str = "anthropic",
        prefer_multimodal_models: set[str] | None = None,
    ) -> PoolDispatchPlan:
        """Rank all non-exhausted ``(provider, model, key)`` candidates across a pool.

        Keys with exhausted 5h/weekly quota (<= 0%) are excluded instead of retried.
        """
        now_mono = self._mono()
        all_candidates: list[PoolCandidate] = []
        seen_keys: set[tuple[str, str, str]] = set()
        for prov, model, weight in targets:
            for idx, entry in enumerate(prov.api_keys):
                dedup = (prov.base_url, model, entry.key)
                if dedup in seen_keys:
                    continue
                seen_keys.add(dedup)
                all_candidates.append(PoolCandidate(prov, model, idx, entry, weight))

        hashes = (
            extract_prefix_hashes(body_json, wire)
            if sched_cfg.prefix_sticky != "off"
            else ()
        )
        match = (
            self.prefix_cache.lookup(scope, hashes, now_mono, sched_cfg.prefix_cache_ttl_seconds)
            if hashes
            else None
        )
        matched_entry_id = match[0] if match else None
        matched_binding = (
            (match[1].provider_name, match[1].model, match[1].key_index)
            if (match and match[1].provider_name)
            else None
        )

        mm_models = (
            {m.casefold() for m in prefer_multimodal_models}
            if prefer_multimodal_models is not None
            else None
        )

        scored: list[tuple[bool, bool, bool, int, float, float, int, PoolCandidate]] = []
        by_binding: dict[tuple[str, str, int], tuple[bool, bool, bool, int, float, float, PoolCandidate]] = {}
        for pos, cand in enumerate(all_candidates):
            state = self.state_for(cand.provider, cand.entry)
            avail, inflight, base_score, est_wait = self._score_key(
                cand.provider, cand.entry, state, sched_cfg
            )
            exhausted = self._is_quota_exhausted(cand.entry, state)
            low_5h = avail and self._is_below_switch_threshold(state, sched_cfg)
            mm_bonus = 1.0
            if mm_models is not None:
                mm_bonus = 1.25 if cand.model.casefold() in mm_models else 0.75
            score = base_score * cand.weight * mm_bonus
            scored.append((avail, low_5h, exhausted, inflight, score, est_wait, pos, cand))
            by_binding[cand.binding] = (avail, low_5h, exhausted, inflight, score, est_wait, cand)

        ready_sorted = sorted(
            [item for item in scored if item[0] and not item[1]],
            key=lambda x: (x[3], -x[4], x[6]),
        )
        low5h_sorted = sorted(
            [item for item in scored if item[0] and item[1]],
            key=lambda x: (x[3], -x[4], x[6]),
        )
        cooling_sorted = sorted(
            [item for item in scored if not item[0] and not item[2]],
            key=lambda x: (-x[4], x[6]),
        )
        active_sorted = ready_sorted + low5h_sorted
        ranked_all = [item[7] for item in active_sorted] + [item[7] for item in cooling_sorted]

        if not ranked_all:
            return PoolDispatchPlan(
                scope=scope,
                candidates=[],
                prefix_hashes=hashes,
                matched_entry_id=matched_entry_id,
                matched_binding=matched_binding,
                is_new_prefix=matched_binding is None,
                reason="pool-all-exhausted",
            )

        if matched_binding is not None and matched_binding in by_binding and sched_cfg.prefix_sticky != "off":
            m_avail, m_low5h, m_exhausted, _, _, m_wait, m_cand = by_binding[matched_binding]
            same_model_ready = [
                item[7] for item in ready_sorted
                if item[7].model == m_cand.model and item[7].binding != matched_binding
            ]
            other_ready = [
                item[7] for item in ready_sorted
                if item[7].model != m_cand.model
            ]
            same_model_low5h = [
                item[7] for item in low5h_sorted
                if item[7].model == m_cand.model and item[7].binding != matched_binding
            ]
            other_low5h = [
                item[7] for item in low5h_sorted
                if item[7].model != m_cand.model
            ]
            tail_cooling = [
                item[7] for item in cooling_sorted
                if item[7].binding != matched_binding
            ]

            if sched_cfg.prefix_sticky == "strict":
                if m_avail:
                    ordered = [m_cand] + same_model_ready + other_ready + same_model_low5h + other_low5h + tail_cooling
                    return PoolDispatchPlan(
                        scope=scope,
                        candidates=ordered,
                        prefix_hashes=hashes,
                        matched_entry_id=matched_entry_id,
                        matched_binding=matched_binding,
                        is_new_prefix=False,
                        reason=f"pool-strict({m_cand.label})",
                    )
                ordered = same_model_ready + other_ready + same_model_low5h + other_low5h + tail_cooling
                if not m_exhausted and m_cand.binding not in {c.binding for c in ordered}:
                    ordered.append(m_cand)
                return PoolDispatchPlan(
                    scope=scope,
                    candidates=ordered,
                    prefix_hashes=hashes,
                    matched_entry_id=matched_entry_id,
                    matched_binding=matched_binding,
                    is_new_prefix=False,
                    reason=f"pool-strict-bypass({m_cand.label}->{ordered[0].label})",
                )

            has_ready_peer = any(item[7].binding != matched_binding for item in ready_sorted)
            should_yield = (not m_avail) or (m_low5h and has_ready_peer)
            if not should_yield:
                ordered = [m_cand] + same_model_ready + other_ready + same_model_low5h + other_low5h + tail_cooling
                return PoolDispatchPlan(
                    scope=scope,
                    candidates=ordered,
                    prefix_hashes=hashes,
                    matched_entry_id=matched_entry_id,
                    matched_binding=matched_binding,
                    is_new_prefix=False,
                    reason=f"pool-weak({m_cand.label})",
                )
            if same_model_ready:
                chosen_set = {x.binding for x in same_model_ready}
                ordered = same_model_ready + [c for c in ranked_all if c.binding not in chosen_set]
            else:
                ordered = ranked_all
            if ordered[0].binding == matched_binding:
                return PoolDispatchPlan(
                    scope=scope,
                    candidates=ordered,
                    prefix_hashes=hashes,
                    matched_entry_id=matched_entry_id,
                    matched_binding=matched_binding,
                    is_new_prefix=False,
                    reason=f"pool-weak({m_cand.label})",
                )
            why = "low5h" if (m_avail and m_low5h) else ("exhausted" if m_exhausted else "cooling")
            return PoolDispatchPlan(
                scope=scope,
                candidates=ordered,
                prefix_hashes=hashes,
                matched_entry_id=matched_entry_id,
                matched_binding=matched_binding,
                is_new_prefix=False,
                reason=f"pool-weak-yield({m_cand.label}-{why}->{ordered[0].label})",
            )

        skipped_note = (
            f", skipped-low5h:{len(low5h_sorted)}"
            if (ready_sorted and low5h_sorted)
            else ""
        )
        return PoolDispatchPlan(
            scope=scope,
            candidates=ranked_all,
            prefix_hashes=hashes,
            matched_entry_id=None,
            matched_binding=None,
            is_new_prefix=True,
            reason=f"pool-balanced({ranked_all[0].label}{skipped_note})",
        )

    async def acquire_pacing_slot(
        self,
        provider: ProviderConfig,
        entry: ApiKey,
        index: int,
        request=None,
        sched_cfg: SchedulingConfig | None = None,
        max_budget: float | None = None,
    ) -> tuple[float, bool]:
        """Reserve a slot and sleep BEFORE this request if 5h burn rate is too fast.

        Returns ``(slept_seconds, client_disconnected)``.
        """
        cfg = sched_cfg or provider.scheduling
        if cfg is None or not cfg.enabled or cfg.max_delay_seconds <= 0:
            return 0.0, False
        cap = cfg.max_delay_seconds if max_budget is None else min(cfg.max_delay_seconds, max(0.0, max_budget))
        if cap <= 0.0:
            return 0.0, False
        state = self.state_for(provider, entry)

        async with state.pacing_lock:
            interval, reason = self.compute_target_interval(provider, entry, state, sched_cfg=cfg)
            now = self._mono()
            if interval <= 0.0 and state.next_slot_mono <= now:
                return 0.0, False
            # Apply the pacing interval directly BEFORE this request (instead of
            # letting the first request after idle slip through at 0s), while
            # stacking concurrent arrivals onto the existing queue.
            base = max(now, state.next_slot_mono)
            reserved_step = interval if interval > 0.0 else 0.0
            scheduled = base + reserved_step
            delay = min(cap, max(0.0, scheduled - now))
            state.next_slot_mono = now + delay

        if delay <= 0.0:
            return 0.0, False

        logger.info(
            "Pacing %s key #%d (%s%s): delay %.2fs (%s)",
            provider.name,
            index + 1,
            _mask_key(entry.key),
            f" [{entry.note}]" if entry.note else "",
            delay,
            reason or "queued",
        )

        slept = 0.0
        try:
            deadline = self._mono() + delay
            while True:
                remaining = deadline - self._mono()
                if remaining <= 0:
                    break
                if request is not None:
                    try:
                        if await request.is_disconnected():
                            await self._release_slot(state, reserved_step)
                            return slept, True
                    except Exception:
                        pass
                step = min(0.25, remaining)
                await asyncio.sleep(step)
                slept += step
            return slept, False
        except asyncio.CancelledError:
            await self._release_slot(state, reserved_step)
            raise

    async def _release_slot(self, state: KeyRuntimeState, step: float) -> None:
        if step <= 0.0:
            return
        async with state.pacing_lock:
            now = self._mono()
            state.next_slot_mono = max(now, state.next_slot_mono - step)

    def mark_inflight_start(self, provider: ProviderConfig, entry: ApiKey, *, is_new_prefix: bool) -> None:
        state = self.state_for(provider, entry)
        state.in_flight += 1
        state.requests_since_drop += 1
        if is_new_prefix:
            state.last_new_dispatch_mono = self._mono()

    def mark_inflight_end(self, provider: ProviderConfig, entry: ApiKey) -> None:
        state = self.state_for(provider, entry)
        state.in_flight = max(0, state.in_flight - 1)

    def record_failure(
        self,
        client: httpx.AsyncClient,
        provider: ProviderConfig,
        entry: ApiKey,
        index: int,
        status_code: int | None,
        sched_cfg: SchedulingConfig | None = None,
    ) -> None:
        cfg = sched_cfg or provider.scheduling
        if cfg is None or not cfg.enabled:
            return
        state = self.state_for(provider, entry)
        if status_code == 429:
            state.cooldown_until_mono = max(state.cooldown_until_mono, self._mono() + cfg.cooldown_429_seconds)
            logger.warning(
                "Scheduler %s key #%d (%s%s) hit 429; cooling down for %.0fs",
                provider.name,
                index + 1,
                _mask_key(entry.key),
                f" [{entry.note}]" if entry.note else "",
                cfg.cooldown_429_seconds,
            )
            # Trigger a background quota refresh to see updated 5h/weekly numbers.
            state.last_poll_mono = 0.0
            try:
                task = asyncio.create_task(
                    self._poll_one(client, provider, entry, index, timeout=5.0, poll_interval_override=cfg.poll_interval_seconds)
                )
                self._bg_tasks.add(task)
                task.add_done_callback(self._bg_tasks.discard)
            except RuntimeError:
                pass
        elif status_code in (401, 402, 403):
            state.cooldown_until_mono = max(state.cooldown_until_mono, self._mono() + cfg.cooldown_429_seconds * 2)

    def _is_cache_miss_observation(self, usage: UsageObservation | None) -> bool:
        if usage is None or not usage.seen:
            return False
        total_in = usage.input_tokens + usage.cache_read_tokens + usage.cache_creation_tokens
        return (
            total_in >= MIN_CACHE_CHECK_INPUT_TOKENS
            and usage.cache_read_tokens == 0
            and usage.cache_creation_tokens == 0
        )

    def record_success(
        self,
        provider: ProviderConfig,
        plan: DispatchPlan,
        used_key_index: int,
        usage: UsageObservation | None = None,
    ) -> None:
        """Update overwrite prefix cache after a successful upstream call.

        Requires ``CONSECUTIVE_MISSES_TO_EVICT`` (2) consecutive long-prefix
        zero-cache-read turns before freeing the entry, preventing single-request
        multi-replica flaps from prematurely evicting active sessions.
        """
        cfg = provider.scheduling
        if cfg is None or not cfg.enabled or cfg.prefix_sticky == "off":
            return
        if not plan.prefix_hashes:
            return

        now_mono = self._mono()
        switched = (
            plan.matched_key_index is not None
            and plan.matched_key_index != used_key_index
        )

        next_misses = 0
        if plan.matched_entry_id is not None and not switched and self._is_cache_miss_observation(usage):
            misses = self.prefix_cache.record_miss(provider.name, plan.matched_entry_id)
            if misses >= CONSECUTIVE_MISSES_TO_EVICT:
                removed = self.prefix_cache.invalidate(
                    provider.name,
                    entry_id=plan.matched_entry_id,
                    hashes=plan.prefix_hashes,
                )
                if removed:
                    logger.info(
                        "Scheduler %s: %d consecutive upstream cache misses on sticky prefix; freed %d entry",
                        provider.name, misses, removed,
                    )
                return
            next_misses = misses

        if switched:
            self.state_for(provider, provider.api_keys[used_key_index]).last_new_dispatch_mono = now_mono

        self.prefix_cache.record(
            provider.name,
            plan.prefix_hashes,
            used_key_index,
            now_mono,
            cfg.prefix_cache_ttl_seconds,
            cfg.prefix_cache_max_entries,
            matched_entry_id=plan.matched_entry_id,
            replaced_old_key=plan.matched_key_index if switched else None,
            consecutive_misses=next_misses,
        )

    def record_pool_success(
        self,
        sched_cfg: SchedulingConfig,
        plan: PoolDispatchPlan,
        used: PoolCandidate,
        usage: UsageObservation | None = None,
    ) -> None:
        """Update overwrite prefix cache for a multi-target pool route."""
        if not sched_cfg.enabled or sched_cfg.prefix_sticky == "off":
            return
        if not plan.prefix_hashes:
            return

        now_mono = self._mono()
        switched = (
            plan.matched_binding is not None
            and plan.matched_binding != used.binding
        )

        next_misses = 0
        if plan.matched_entry_id is not None and not switched and self._is_cache_miss_observation(usage):
            misses = self.prefix_cache.record_miss(plan.scope, plan.matched_entry_id)
            if misses >= CONSECUTIVE_MISSES_TO_EVICT:
                removed = self.prefix_cache.invalidate(
                    plan.scope,
                    entry_id=plan.matched_entry_id,
                    hashes=plan.prefix_hashes,
                )
                if removed:
                    logger.info(
                        "Scheduler %s: %d consecutive upstream cache misses on sticky prefix; freed %d entry",
                        plan.scope, misses, removed,
                    )
                return
            next_misses = misses

        if switched:
            self.state_for(used.provider, used.entry).last_new_dispatch_mono = now_mono

        self.prefix_cache.record(
            plan.scope,
            plan.prefix_hashes,
            used.key_index,
            now_mono,
            sched_cfg.prefix_cache_ttl_seconds,
            sched_cfg.prefix_cache_max_entries,
            matched_entry_id=plan.matched_entry_id,
            target_provider=used.provider.name,
            target_model=used.model,
            replaced_old_target=plan.matched_binding if switched else None,
            consecutive_misses=next_misses,
        )
