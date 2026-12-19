import json
import re
import unittest
from unittest.mock import patch

import httpx

from flexgate.config import ApiKey, GatewayConfig, ProviderConfig, RouteConfig
from flexgate.responses import (StreamTranslator, TranslationContext, TranslationError,
                                responses_request_to_anthropic)
from flexgate.server import create_app
from flexgate.usage import _usage_minimax


class DispatchTranslationTests(unittest.IsolatedAsyncioTestCase):
    async def test_routed_model_sets_upstream_budget_and_effort(self):
        provider = ProviderConfig("up", "https://mock.invalid", [ApiKey("test")])
        cfg = GatewayConfig(providers={"up": provider}, routes=[
            RouteConfig(re.compile("^worker$"), "up", "MiniMax-M4"),
        ])
        sent = []

        def upstream(request):
            sent.append(json.loads(request.content))
            return httpx.Response(200, json={
                "type": "message", "content": [{"type": "text", "text": "ok"}],
                "stop_reason": "end_turn",
            })

        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as proxy:
            with patch("flexgate.server.httpx.AsyncClient", return_value=proxy):
                app = create_app(cfg)
            app.state.client, app.state.config = proxy, cfg
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="http://local") as client:
                for extra in ({}, {"max_output_tokens": 2048}):
                    res = await client.post("/v1/responses", json={
                        "model": "worker", "input": "test", "reasoning": {"effort": "low"}, **extra,
                    })
                    self.assertEqual(res.json()["status"], "completed")
            self.assertEqual([r["model"] for r in sent], ["MiniMax-M4"] * 2)
            self.assertEqual([r["max_tokens"] for r in sent], [65536, 2048])
            self.assertEqual([r["output_config"]["effort"] for r in sent], ["low", "low"])

    async def test_openai_native_responses_falls_back_to_second_key(self):
        route = RouteConfig(re.compile("^gpt-"), "openai", preserve_model=True)
        provider = ProviderConfig(
            "openai",
            "https://api.openai.com/v1",
            [
                ApiKey("sk-first-key-1111"),
                ApiKey("sk-second-key-2222", admin_key="sk-admin-not-for-inference"),
            ],
            available_models=["gpt-6.3-astra"],
            wire="responses",
        )
        cfg = GatewayConfig(providers={"openai": provider}, routes=[route])
        attempts = []

        def upstream(request):
            attempts.append(request)
            if len(attempts) == 1:
                return httpx.Response(429, json={"error": {"message": "rate limited"}})
            return httpx.Response(200, json={
                "id": "resp_1",
                "object": "response",
                "status": "completed",
                "model": "gpt-6.2-sol",
                "output": [],
            })

        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as proxy:
            with patch("flexgate.server.httpx.AsyncClient", return_value=proxy):
                app = create_app(cfg)
            app.state.client, app.state.config = proxy, cfg
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="http://local") as client:
                res = await client.post("/v1/responses", json={
                    "model": "gpt-6.2-sol", "input": "test",
                })

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["id"], "resp_1")
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0].headers["authorization"], "Bearer sk-first-key-1111")
        self.assertEqual(attempts[1].headers["authorization"], "Bearer sk-second-key-2222")
        self.assertTrue(all(r.url.path == "/v1/responses" for r in attempts))
        self.assertTrue(all(json.loads(r.content)["model"] == "gpt-6.2-sol" for r in attempts))
        self.assertEqual(route.key_index, 1)

    def test_defaults_are_model_specific(self):
        for model, limit in [("MiniMax-M4", 65536), ("deepseek-flash", 65536),
                             ("DeepSeek-Flash", 65536),
                             ("glm-5.4", 32768),
                             ("glm-5.3", 32768), ("glm-5.3-flash", 32768),
                             ("MiniMax-M3.1-Flash", 8192), ("other", 8192)]:
            with self.subTest(model=model):
                req, _ = responses_request_to_anthropic({"model": model, "input": "test"})
                self.assertEqual(req["max_tokens"], limit)
                self.assertNotIn("output_config", req)
        for model in ("MiniMax-M3", "MiniMax-M3.1-Flash", "other"):
            req, _ = responses_request_to_anthropic({
                "model": model, "input": "test", "reasoning": {"effort": "xhigh"},
            })
            self.assertNotIn("output_config", req)

    def test_deepseek_flash_forwards_reasoning_effort(self):
        # DeepSeek-Flash is served by MiniMax and by the official DeepSeek API;
        # both accept output_config.effort, in either spelling of the name.
        for model in ("deepseek-flash", "DeepSeek-Flash"):
            for effort in ("minimal", "low", "medium", "high", "xhigh", "max"):
                with self.subTest(model=model, effort=effort):
                    req, _ = responses_request_to_anthropic({
                        "model": model, "input": "test", "reasoning": {"effort": effort},
                    })
                    self.assertEqual(
                        req["output_config"]["effort"],
                        "low" if effort == "minimal" else effort,
                    )
        with self.assertRaises(TranslationError):
            responses_request_to_anthropic({
                "model": "deepseek-flash", "input": "test", "reasoning": {"effort": "none"},
            })

    def test_caller_controls(self):
        for effort in ("minimal", "low", "medium", "high", "xhigh", "max"):
            body = {"model": "MiniMax-M4", "input": "test",
                    "reasoning": {"effort": effort}, "max_output_tokens": 777}
            req, _ = responses_request_to_anthropic(body)
            self.assertEqual(req["output_config"]["effort"], "low" if effort == "minimal" else effort)
            self.assertEqual(req["max_tokens"], 777)
        for extra in ({"max_output_tokens": 0}, {"max_output_tokens": True},
                      {"max_output_tokens": "2048"}, {"reasoning": {"effort": "none"}}):
            with self.subTest(extra=extra), self.assertRaises(TranslationError):
                responses_request_to_anthropic({"model": "MiniMax-M4", "input": "test", **extra})

    async def test_only_real_token_stop_becomes_incomplete(self):
        for stop, terminal in [("end_turn", "response.completed"),
                               ("max_tokens", "response.incomplete")]:
            async def chunks():
                for event in [{"type": "message_start", "message": {"id": "msg_1"}},
                              {"type": "message_delta", "delta": {"stop_reason": stop}},
                              {"type": "message_stop"}]:
                    yield ("data: " + json.dumps(event) + "\n\n").encode()
            stream = StreamTranslator(TranslationContext(model="MiniMax-M4"))
            frames = [json.loads(x.decode().split("data: ", 1)[1])
                      async for x in stream.translate(chunks())]
            self.assertEqual(frames[-1]["type"], terminal)
            if stop == "max_tokens":
                self.assertEqual(frames[-1]["response"]["incomplete_details"]["reason"],
                                 "max_output_tokens")

    async def test_minimax_remaining_counts_and_percentages(self):
        provider = ProviderConfig("up", "https://mock.invalid", [ApiKey("test")])
        for name, total, remaining, pct, expected in [
            ("general", 100, 90, None, 90), ("MiniMax-M*", 1500, 1444, None, 1444 / 15),
            ("general", 0, 0, 0, 0), ("general", 0, 0, 86, 86),
            ("general", 100, 60, 55, 55),
        ]:
            with self.subTest(name=name, remaining=remaining, pct=pct):
                row = {"model_name": name, "current_interval_total_count": total,
                       "current_interval_usage_count": remaining, "current_interval_remaining_percent": pct,
                       "current_weekly_total_count": 100, "current_weekly_usage_count": 25}
                video = {"model_name": "video", "current_interval_remaining_percent": 100}
                async with httpx.AsyncClient(transport=httpx.MockTransport(
                    lambda req: httpx.Response(200, json={"model_remains": [row, video] + (
                        [{"model_name": "MiniMax-M*", "current_interval_remaining_percent": 99}]
                        if name == "general" else [])}),
                )) as client:
                    _, quota, err = await _usage_minimax(client, provider, provider.api_keys[0], 3)
                self.assertIsNone(err)
                self.assertAlmostEqual(quota.five_hour.remaining_percent, expected)
                self.assertEqual(quota.weekly.remaining_percent, 25)
                self.assertEqual(quota.weekly.used_text, "75/100")
