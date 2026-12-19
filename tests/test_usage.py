import contextlib
import io
import json
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from flexgate.cli import _pct_col, _print_usage_summary
from flexgate.config import ApiKey, ProviderConfig, _parse_api_keys, _serialize_key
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
    check_key_usage,
    result_to_dict,
)


class KimiAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_used_text_is_used_not_remaining(self):
        provider = ProviderConfig("kimi", "https://api.kimi.com/v1", [ApiKey("test")])
        body = {
            "user": {"membership": {"level": "LEVEL_ADVANCED"}},
            "usage": {"remaining": 63, "limit": 100, "resetTime": "2026-12-13T22:17:00+00:00"},
            "limits": [{
                "window": {"timeUnit": "TIME_UNIT_MINUTE", "duration": 300},
                "detail": {"remaining": 74, "limit": 100, "resetTime": "2026-12-06T22:17:00+00:00"},
            }],
            "parallel": {"limit": 30},
        }
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json=body)
        )) as client:
            lines, quota, err = await _usage_kimi(client, provider, provider.api_keys[0], 3)
        self.assertIsNone(err)
        self.assertAlmostEqual(quota.weekly.remaining_percent, 63.0)
        self.assertEqual(quota.weekly.used_text, "37/100")
        self.assertAlmostEqual(quota.five_hour.remaining_percent, 74.0)
        self.assertEqual(quota.five_hour.used_text, "26/100")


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


if __name__ == "__main__":
    unittest.main()
