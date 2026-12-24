import argparse
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, call, patch

import httpx

from flexgate.cli import (
    _parse_every,
    _pct_col,
    _print_usage_summary,
    cmd_usage,
    main,
)
from flexgate.config import (
    ApiKey,
    GatewayConfig,
    ProviderConfig,
    _parse_api_keys,
    _serialize_key,
)
from flexgate.upstream_proxy import (
    close_upstream_proxy_clients,
    get_upstream_client,
    selected_upstream_proxy,
)
from flexgate.usage import (
    QuotaInfo,
    UsageResult,
    WindowQuota,
    _usage_kimi,
    _usage_openai,
    check_all_usage,
    check_key_usage,
    duplicate_providers,
    no_api_providers,
    result_to_dict,
)


class KimiAdapterTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    async def _run(body):
        provider = ProviderConfig("kimi", "https://api.kimi.com/coding", [ApiKey("test")])
        seen_urls = []

        def handler(req):
            seen_urls.append(str(req.url))
            return httpx.Response(200, json=body)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            lines, quota, err = await _usage_kimi(client, provider, provider.api_keys[0], 3)
        assert seen_urls == ["https://api.kimi.com/coding/v1/usages"]
        return lines, quota, err

    async def test_used_text_is_used_not_remaining(self):
        body = {
            "user": {"membership": {"level": "LEVEL_ADVANCED"}},
            "usage": {"remaining": 63, "limit": 100, "resetTime": "2026-12-13T22:17:00+00:00"},
            "limits": [{
                "window": {"timeUnit": "TIME_UNIT_MINUTE", "duration": 300},
                "detail": {"remaining": 74, "limit": 100, "resetTime": "2026-12-06T22:17:00+00:00"},
            }],
            "parallel": {"limit": 30},
        }
        lines, quota, err = await self._run(body)
        self.assertIsNone(err)
        self.assertAlmostEqual(quota.weekly.remaining_percent, 63.0)
        self.assertIsNone(quota.weekly.label)
        self.assertEqual(quota.weekly.used_text, "37/100")
        self.assertAlmostEqual(quota.five_hour.remaining_percent, 74.0)
        self.assertEqual(quota.five_hour.used_text, "26/100")

    async def test_new_payload_maps_monthly_and_ignores_legacy_usage(self):
        body = {
            "usage": {
                "limit": "100",
                "remaining": "100",
                "resetTime": "2026-12-25T14:17:42.782898Z",
            },
            "limits": [{
                "window": {"duration": 300, "timeUnit": "TIME_UNIT_MINUTE"},
                "detail": {
                    "limit": "100",
                    "used": "57",
                    "remaining": "43",
                    "resetTime": "2026-12-24T04:17:42.782898Z",
                },
            }],
            "usages": {
                "limit_5h": {
                    "used_ratio": 0.5658,
                    "reset_time": "2026-12-24T04:17:42Z",
                },
                "limit_month_total": {
                    "used_ratio": 0.7193,
                    "reset_time": "2027-01-17T14:17:55Z",
                },
                "limit_month_code": {
                    "used_ratio": 0.7073,
                    "reset_time": "2027-01-17T14:17:55Z",
                },
            },
        }
        lines, quota, err = await self._run(body)
        self.assertIsNone(err)
        self.assertAlmostEqual(quota.five_hour.remaining_percent, 100.0 * (1 - 0.5658))
        self.assertEqual(quota.five_hour.used_text, "57/100")
        from datetime import datetime
        self.assertAlmostEqual(
            quota.five_hour.reset_epoch,
            datetime.fromisoformat("2026-12-24T04:17:42+00:00").timestamp(),
        )

        # Long cycle is monthly; tighter of code (70.73%) and total (71.93%) is total.
        self.assertEqual(quota.weekly.label, "monthly")
        self.assertAlmostEqual(quota.weekly.remaining_percent, 100.0 * (1 - 0.7193))
        self.assertAlmostEqual(
            quota.weekly.reset_epoch,
            datetime.fromisoformat("2027-01-17T14:17:55+00:00").timestamp(),
        )
        self.assertTrue(any("monthly (code)" in line for line in lines))
        self.assertTrue(any("monthly (total)" in line for line in lines))
        self.assertFalse(any("weekly" in line for line in lines))

        payload = result_to_dict(UsageResult("kimi", "k", "m", True, quota=quota))
        self.assertEqual(payload["weekly"]["label"], "monthly")
        self.assertEqual(payload["monthly"], payload["weekly"])
        self.assertAlmostEqual(payload["monthly"]["remaining_percent"], 28.1)

        buf = io.StringIO()
        with patch("flexgate.ui._TTY", False), contextlib.redirect_stdout(buf):
            _print_usage_summary({"kimi": [UsageResult(
                "kimi", "key #1 (k)", "m", True, quota=quota, index=0, masked_key="sk-***test"
            )]}, "dhm", order=["kimi"])
        out = buf.getvalue()
        self.assertIn("monthly remaining", out)
        self.assertNotIn("weekly remaining", out)

    async def test_new_payload_tighter_code_cap_wins_and_exhaustion(self):
        body = {
            "usage": {"limit": "100", "remaining": "100", "resetTime": "2026-12-25T14:17:42Z"},
            "usages": {
                "limit_5h": {"used_ratio": 0.2, "reset_time": "2026-12-24T04:17:42Z"},
                "limit_month_total": {"used_ratio": 0.5, "reset_time": "2027-01-17T14:17:55Z"},
                "limit_month_code": {"used_ratio": 1.0, "reset_time": "2027-01-17T14:17:55Z"},
            },
        }
        _, quota, err = await self._run(body)
        self.assertIsNone(err)
        self.assertEqual(quota.weekly.remaining_percent, 0.0)
        self.assertEqual(quota.weekly.label, "monthly")
        payload = result_to_dict(UsageResult("kimi", "k", "m", True, quota=quota))
        self.assertEqual(payload["monthly"]["used_percent"], 100.0)

    async def test_new_payload_five_hour_falls_back_to_limits_when_ratio_missing(self):
        body = {
            "usage": {"limit": "100", "remaining": "100", "resetTime": "2026-12-25T14:17:42Z"},
            "limits": [{
                "window": {"timeUnit": "TIME_UNIT_MINUTE", "duration": 300},
                "detail": {"remaining": 80, "limit": 100, "resetTime": "2026-12-24T04:17:42Z"},
            }],
            "usages": {
                "limit_month_total": {"used_ratio": 0.25, "reset_time": "2027-01-17T14:17:55Z"},
            },
        }
        _, quota, err = await self._run(body)
        self.assertIsNone(err)
        self.assertAlmostEqual(quota.five_hour.remaining_percent, 80.0)
        self.assertEqual(quota.five_hour.used_text, "20/100")
        self.assertAlmostEqual(quota.weekly.remaining_percent, 75.0)
        self.assertEqual(quota.weekly.label, "monthly")


class OpenAIAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_admin_key_reads_monthly_spend_and_remaining_limit(self):
        provider = ProviderConfig(
            "openai",
            "https://api.openai.com/v1",
            [ApiKey("sk-inference-secret", admin_key="sk-admin-secret")],
            available_models=["gpt-6.3-astra"],
            wire="responses",
        )
        requests = []

        def upstream(request):
            requests.append(request)
            if request.url.path == "/v1/organization/costs":
                self.assertEqual(request.url.params["bucket_width"], "1d")
                self.assertEqual(request.url.params["limit"], "31")
                self.assertIn("start_time", request.url.params)
                return httpx.Response(200, json={"data": [
                    {"results": [{"amount": {"value": 12.34, "currency": "usd"}}]},
                    {"results": [{"amount": {"value": 7.66, "currency": "usd"}}]},
                ]})
            self.assertEqual(request.url.path, "/v1/organization/spend_limit")
            return httpx.Response(200, json={
                "currency": "USD",
                "threshold_amount": 10000,
                "enforcement": {"status": "enforcing"},
            })

        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            lines, quota, err = await _usage_openai(client, provider, provider.api_keys[0], 3)

        self.assertIsNone(err)
        self.assertEqual(len(requests), 2)
        self.assertTrue(all(r.headers["authorization"] == "Bearer sk-admin-secret" for r in requests))
        self.assertIn("organization month-to-date spend: 20.00 USD", lines)
        self.assertIn("remaining before hard limit: 80.00 USD", lines)
        self.assertEqual(quota.summary, "org monthly spend 20.00 USD · hard-limit remaining 80.00 USD")
        payload = result_to_dict(UsageResult("openai", "k", "m", True, quota=quota))
        self.assertEqual(payload["summary"], quota.summary)
        self.assertIsNone(payload["balance"])

    async def test_regular_key_uses_native_responses_probe(self):
        provider = ProviderConfig(
            "openai",
            "https://api.openai.com/v1",
            [ApiKey("sk-inference-secret")],
            available_models=["gpt-6.3-astra"],
            wire="responses",
            use_proxy=True,
        )
        requests = []

        def upstream(request):
            requests.append(request)
            return httpx.Response(200, json={
                "status": "completed",
                "usage": {"input_tokens": 2, "output_tokens": 3},
            })

        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            with (
                patch("flexgate.usage.get_upstream_client", new=AsyncMock(return_value=client)),
                patch("flexgate.usage.selected_upstream_proxy", return_value="http://127.0.0.1:7890"),
            ):
                result = await check_key_usage(client, provider, provider.api_keys[0], 0, 3)

        self.assertTrue(result.ok)
        self.assertIsNone(result.adapter_error)
        self.assertIn("minimal responses probe", result.method)
        self.assertIn("via http://127.0.0.1:7890", result.method)
        self.assertEqual(len(requests), 1)
        request = requests[0]
        self.assertEqual(request.url.path, "/v1/responses")
        self.assertEqual(request.headers["authorization"], "Bearer sk-inference-secret")
        body = json.loads(request.content)
        self.assertEqual(body["model"], "gpt-6.3-astra")
        self.assertEqual(body["input"], "hi")
        self.assertEqual(body["max_output_tokens"], 128)
        self.assertNotIn("messages", body)


class OpenAIKeyConfigTests(unittest.TestCase):
    def test_admin_key_roundtrip(self):
        entry = _parse_api_keys("openai", {"api_keys": [{
            "key": "sk-inference-secret",
            "admin_key": "sk-admin-secret",
        }]})[0]
        self.assertEqual(entry.admin_key, "sk-admin-secret")
        serialized = _serialize_key(entry)
        self.assertEqual(serialized["key"], "sk-inference-secret")
        self.assertEqual(serialized["admin_key"], "sk-admin-secret")


class UpstreamProxyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.base_client = httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={})
        ))
        self.provider = ProviderConfig(
            "openai",
            "https://api.openai.com/v1",
            [ApiKey("sk-inference-secret")],
            available_models=["gpt-6.3-astra"],
            wire="responses",
            use_proxy=True,
        )

    async def asyncTearDown(self):
        await close_upstream_proxy_clients()
        await self.base_client.aclose()

    async def test_disabled_provider_uses_base_client(self):
        self.provider.use_proxy = False
        with patch("flexgate.upstream_proxy._candidate_proxies") as candidates:
            client = await get_upstream_client(self.base_client, self.provider)
        self.assertIs(client, self.base_client)
        candidates.assert_not_called()

    async def test_selects_working_candidate_and_reuses_client(self):
        candidates = ["http://127.0.0.1:7890", "socks5h://127.0.0.1:10808"]
        calls = []

        async def probe(proxy_url, provider, timeout):
            calls.append(proxy_url)
            return proxy_url == candidates[1]

        with (
            patch("flexgate.upstream_proxy._candidate_proxies", return_value=candidates),
            patch("flexgate.upstream_proxy._probe_candidate", new=probe),
        ):
            selected = await get_upstream_client(self.base_client, self.provider)
            again = await get_upstream_client(self.base_client, self.provider)

        self.assertIsNot(selected, self.base_client)
        self.assertIs(selected, again)
        self.assertEqual(calls, candidates)
        self.assertEqual(selected_upstream_proxy(self.provider), candidates[1])

    async def test_failed_detection_uses_direct_and_negative_cache(self):
        candidates = ["http://127.0.0.1:7890", "http://127.0.0.1:10808"]
        calls = []

        async def probe(proxy_url, provider, timeout):
            calls.append(proxy_url)
            return False

        with (
            patch("flexgate.upstream_proxy._candidate_proxies", return_value=candidates),
            patch("flexgate.upstream_proxy._probe_candidate", new=probe),
        ):
            first = await get_upstream_client(self.base_client, self.provider)
            second = await get_upstream_client(self.base_client, self.provider)

        self.assertIs(first, self.base_client)
        self.assertIs(second, self.base_client)
        self.assertEqual(calls, candidates)
        self.assertIsNone(selected_upstream_proxy(self.provider))


class ResultDictTests(unittest.TestCase):
    def test_used_percent_mirrors_remaining(self):
        quota = QuotaInfo(
            plan="pro",
            five_hour=WindowQuota(remaining_percent=88.0, used_text="264/35000 credits"),
        )
        payload = result_to_dict(
            UsageResult("zai", "key #1 (k)", "m", True, quota=quota, index=0, masked_key="k")
        )
        five = payload["five_hour"]
        self.assertEqual(five["remaining_percent"], 88.0)
        self.assertEqual(five["used_percent"], 12.0)
        self.assertEqual(five["used"], "264/35000 credits")

    def test_unknown_remaining_is_zero_used_is_full(self):
        quota = QuotaInfo(weekly=WindowQuota())
        payload = result_to_dict(UsageResult("x", "k", "m", True, quota=quota))
        self.assertEqual(payload["weekly"]["remaining_percent"], 0.0)
        self.assertEqual(payload["weekly"]["used_percent"], 100.0)


class SummaryViewTests(unittest.TestCase):
    @staticmethod
    def _usage():
        quota = QuotaInfo(
            plan="pro",
            five_hour=WindowQuota(remaining_percent=88.0),
            weekly=WindowQuota(remaining_percent=81.0),
        )
        return {"zai": [UsageResult("zai", "key #1 (k)", "m", True, quota=quota,
                                    index=0, masked_key="cbc4***sL7n", note="main")]}

    def _render(self, **kwargs):
        buf = io.StringIO()
        with patch("flexgate.ui._TTY", False), contextlib.redirect_stdout(buf):
            _print_usage_summary(self._usage(), "dhm", order=["zai"], **kwargs)
        return buf.getvalue()

    def test_percent_columns_labeled_remaining_by_default(self):
        out = self._render()
        self.assertIn("5h remaining 88%", out)
        self.assertIn("weekly remaining 81%", out)
        self.assertNotIn("used", out)

    def test_used_view_flips_and_labels(self):
        out = self._render(quota_view="used")
        self.assertIn("5h used 12%", out)
        self.assertIn("weekly used 19%", out)
        self.assertNotIn("remaining", out)

    def test_pct_col_views(self):
        wq = WindowQuota(remaining_percent=88.0)
        with patch("flexgate.ui._TTY", False):
            self.assertEqual(_pct_col(wq), "88%")
            self.assertEqual(_pct_col(wq, "remain"), "88%")
            self.assertEqual(_pct_col(wq, "used"), "12%")
            unknown = WindowQuota()
            self.assertEqual(_pct_col(unknown), "0%")
            self.assertEqual(_pct_col(unknown, "used"), "100%")


def _selection_config() -> GatewayConfig:
    return GatewayConfig(providers={
        "zhipu": ProviderConfig(
            "zhipu", "https://open.bigmodel.cn/api/coding/paas/v4",
            [ApiKey("sk-glm-main-123456", note="main"), ApiKey("sk-glm-team-123456", note="team")],
        ),
        "zai-resp": ProviderConfig(
            "zai-resp", "https://api.z.ai/api/coding/paas/v4",
            [ApiKey("sk-glm-main-123456", note="main")],
            wire="responses",
        ),
        "mimo": ProviderConfig(
            "mimo", "https://token-plan-cn.xiaomimimo.com/v1",
            [ApiKey("sk-mimo-key-123456", note="mimo")],
            available_models=["mimo-v2.6-pro"],
        ),
        "openai": ProviderConfig(
            "openai", "https://api.openai.com/v1",
            [
                ApiKey("sk-openai-reg-123456", note="reg"),
                ApiKey("sk-openai-admin-123456", note="admin", admin_key="sk-admin-123456"),
            ],
            available_models=["gpt-4o"],
            wire="responses",
        ),
    })


class EveryParserTests(unittest.TestCase):
    def test_valid_intervals(self):
        cases = {
            "30s": 30.0,
            "0.5m": 30.0,
            "30m": 1800.0,
            "1h30m": 5400.0,
            "2H15M": 8100.0,
            "1d": 86400.0,
            "90": 90.0,
            " 45s ": 45.0,
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(_parse_every(text), expected)

    def test_invalid_or_below_minimum(self):
        for text in ("29s", "0s", "0", "10", "abc", "", "1h30", "1h 30m", "-30s", "1x"):
            with self.subTest(text=text):
                with self.assertRaises(argparse.ArgumentTypeError):
                    _parse_every(text)

    def test_cli_parses_usage_flags(self):
        argv = [
            "flexgate", "usage", "--provider", "zhipu", "--key", "team",
            "--every", "1h30m", "--force",
        ]
        with patch.object(sys, "argv", argv), patch("flexgate.cli.cmd_usage") as mocked:
            main()
        args = mocked.call_args.args[0]
        self.assertEqual(args.provider, "zhipu")
        self.assertEqual(args.key, "team")
        self.assertEqual(args.every, 5400.0)
        self.assertTrue(args.force)

    def test_cli_rejects_every_below_30s(self):
        for value in ("5s", "29s", "0m"):
            with self.subTest(value=value):
                stderr = io.StringIO()
                with (
                    patch.object(sys, "argv", ["flexgate", "usage", "--every", value]),
                    contextlib.redirect_stderr(stderr),
                    self.assertRaises(SystemExit) as cm,
                ):
                    main()
                self.assertEqual(cm.exception.code, 2)
                self.assertIn("30s", stderr.getvalue())


class UsageSelectionTests(unittest.IsolatedAsyncioTestCase):
    async def _run(self, **kwargs):
        calls = []

        async def fake_check(client, provider, entry, index, timeout):
            calls.append((provider.name, entry.note, index))
            return UsageResult(
                provider.name, f"key #{index + 1}", "mock", True,
                index=index, masked_key="sk-***mock", note=entry.note,
            )

        with (
            patch("flexgate.usage.check_key_usage", new=fake_check),
            patch("flexgate.usage._load_fail_cache", return_value={}),
            patch("flexgate.usage._save_fail_cache"),
            patch("flexgate.usage.close_upstream_proxy_clients", new=AsyncMock()),
        ):
            result = await check_all_usage(_selection_config(), **kwargs)
        return result, calls

    async def test_default_run_keeps_library_probe_behavior(self):
        result, calls = await self._run()
        self.assertIn("mimo", result)
        self.assertIn(("openai", "reg", 0), calls)
        self.assertIn(("openai", "admin", 1), calls)

    async def test_include_probe_false_skips_keys_without_usage_api(self):
        result, calls = await self._run(include_probe=False)
        self.assertEqual(set(result), {"zhipu", "openai"})
        self.assertNotIn("mimo", result)
        self.assertEqual(calls, [
            ("zhipu", "main", 0),
            ("zhipu", "team", 1),
            ("openai", "admin", 1),
        ])
        self.assertEqual(
            no_api_providers(_selection_config(), include_probe=False),
            ["mimo"],
        )
        self.assertEqual(no_api_providers(_selection_config(), include_probe=True), [])

    async def test_provider_and_key_note_filter_scope_dedup(self):
        result, calls = await self._run(
            include_probe=False, provider="zhipu", key_note="team"
        )
        self.assertEqual(list(result), ["zhipu"])
        self.assertEqual([r.note for r in result["zhipu"]], ["team"])
        self.assertEqual(result["zhipu"][0].index, 1)
        self.assertEqual(calls, [("zhipu", "team", 1)])

        result, calls = await self._run(include_probe=False, provider="zai-resp")
        self.assertEqual(list(result), ["zai-resp"])
        self.assertEqual(calls, [("zai-resp", "main", 0)])
        self.assertEqual(duplicate_providers(_selection_config(), provider="zai-resp"), {})

    async def test_all_filtered_out_returns_empty_without_queries(self):
        result, calls = await self._run(include_probe=False, provider="mimo")
        self.assertEqual(result, {})
        self.assertEqual(calls, [])
        self.assertEqual(
            no_api_providers(_selection_config(), provider="mimo", include_probe=False),
            ["mimo"],
        )


class UsageCommandTests(unittest.TestCase):
    def setUp(self):
        self.config = _selection_config()
        tmp = tempfile.NamedTemporaryFile(suffix=".yaml", delete=False)
        tmp.close()
        self.addCleanup(os.unlink, tmp.name)
        self.config_path = tmp.name

    def _args(self, **overrides) -> argparse.Namespace:
        base = dict(
            config=self.config_path,
            usage_timeout=15.0,
            force=False,
            verbose=False,
            time_format="dhm",
            quota_view=None,
            provider=None,
            key=None,
            every=None,
            json=False,
        )
        base.update(overrides)
        return argparse.Namespace(**base)

    @contextlib.contextmanager
    def _patched_usage(self, usage=None):
        if usage is None:
            usage = {
                "zhipu": [
                    UsageResult(
                        "zhipu", "key #1", "m", True,
                        quota=QuotaInfo(plan="pro", five_hour=WindowQuota(remaining_percent=80.0)),
                        index=0, masked_key="sk-g***3456", note="main",
                    )
                ]
            }
        with (
            patch("flexgate.cli.load_config", return_value=self.config),
            patch("flexgate.usage.run_usage_check", return_value=usage) as run_mock,
            patch("flexgate.ui._TTY", False),
        ):
            yield run_mock

    def test_passes_filters_and_include_probe_to_check(self):
        with self._patched_usage() as run_mock:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                cmd_usage(self._args(provider="zhipu", key="main"))
            self.assertEqual(run_mock.call_count, 1)
            self.assertEqual(run_mock.call_args.kwargs["provider"], "zhipu")
            self.assertEqual(run_mock.call_args.kwargs["key_note"], "main")
            self.assertFalse(run_mock.call_args.kwargs["include_probe"])

        with self._patched_usage() as run_mock:
            with contextlib.redirect_stdout(io.StringIO()):
                cmd_usage(self._args(provider="zhipu", force=True))
            self.assertEqual(run_mock.call_count, 1)
            self.assertTrue(run_mock.call_args.kwargs["include_probe"])

    def test_human_output_notes_no_api_skips_without_force(self):
        with self._patched_usage(usage={}) as run_mock:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                cmd_usage(self._args(provider="mimo"))
            self.assertIn("mimo", out.getvalue())
            self.assertIn("without usage API skipped", out.getvalue())

        with self._patched_usage(usage={}):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                cmd_usage(self._args(provider="mimo", force=True))
            self.assertNotIn("without usage API skipped", out.getvalue())

    def test_json_payload_includes_no_api_providers(self):
        with self._patched_usage(usage={}):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                cmd_usage(self._args(provider="mimo", json=True))
            payload = json.loads(out.getvalue())
            self.assertEqual(payload["no_api_providers"], ["mimo"])
            self.assertEqual(payload["providers"], [])

    def test_filter_validation_errors_make_no_queries(self):
        cases = [
            (self._args(provider="missing"), "Unknown provider 'missing'"),
            (self._args(key="main"), "--key requires --provider"),
            (self._args(provider="zhipu", key="nope"), "no key with note 'nope'"),
        ]
        for args, expected in cases:
            with self.subTest(expected=expected):
                with self._patched_usage() as run_mock:
                    stderr, stdout = io.StringIO(), io.StringIO()
                    with (
                        contextlib.redirect_stderr(stderr),
                        contextlib.redirect_stdout(stdout),
                        self.assertRaises(SystemExit) as cm,
                    ):
                        cmd_usage(args)
                    self.assertEqual(cm.exception.code, 1)
                    self.assertIn(expected, stderr.getvalue())
                    run_mock.assert_not_called()

    def test_filter_validation_json_error(self):
        with self._patched_usage() as run_mock:
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout), self.assertRaises(SystemExit) as cm:
                cmd_usage(self._args(provider="zhipu", key="nope", json=True))
            self.assertEqual(cm.exception.code, 1)
            payload = json.loads(stdout.getvalue())
            self.assertFalse(payload["ok"])
            self.assertIn("no key with note 'nope'", payload["error"])
            run_mock.assert_not_called()

    def test_every_loops_until_keyboard_interrupt(self):
        with self._patched_usage() as run_mock:
            out = io.StringIO()
            with (
                patch("flexgate.cli.time.sleep", side_effect=[None, KeyboardInterrupt()]) as sleep_mock,
                contextlib.redirect_stdout(out),
            ):
                cmd_usage(self._args(every=30.0))
            self.assertEqual(run_mock.call_count, 2)
            self.assertEqual(sleep_mock.call_args_list, [call(30.0)] * 2)
            self.assertEqual(out.getvalue().count("Usage (timeout"), 2)

    def test_every_with_json_streams_ndjson(self):
        with self._patched_usage() as run_mock:
            out = io.StringIO()
            with (
                patch("flexgate.cli.time.sleep", side_effect=[None, KeyboardInterrupt()]),
                contextlib.redirect_stdout(out),
            ):
                cmd_usage(self._args(every=60.0, json=True, provider="zhipu"))
            self.assertEqual(run_mock.call_count, 2)
            lines = [line for line in out.getvalue().splitlines() if line.strip()]
            self.assertEqual(len(lines), 2)
            for line in lines:
                payload = json.loads(line)
                self.assertTrue(payload["ok"])
                self.assertEqual(payload["every"], 60.0)


if __name__ == "__main__":
    unittest.main()
