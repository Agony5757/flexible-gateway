import contextlib
import io
import unittest
from unittest.mock import patch

import httpx

from flexgate.cli import _pct_col, _print_usage_summary
from flexgate.config import ApiKey, ProviderConfig
from flexgate.usage import (
    QuotaInfo,
    UsageResult,
    WindowQuota,
    _usage_kimi,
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
