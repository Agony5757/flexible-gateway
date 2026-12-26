import json
import os
import re
import tempfile
import unittest
from unittest.mock import patch

import httpx
import yaml
from starlette.applications import Starlette

from flexgate.config import ApiKey, ProviderConfig, RouteConfig
from flexgate.configui import (
    _expand_model_variants,
    _mask,
    _set_context_suffix,
    _tier_wants_1m,
    configui_routes,
)
from flexgate.proxy import _strip_1m_suffix, _with_1m_beta, handle_request

SECRET_KEY = "test-secret-key-1234567890"


def _write_config(directory: str) -> str:
    path = os.path.join(directory, "config.yaml")
    data = {
        "config_version": 9,
        "server": {"host": "127.0.0.1", "port": 8765},
        "providers": {
            "demo": {
                "base_url": "https://api.example.com/anthropic",
                "api_keys": [{"key": SECRET_KEY, "note": "main"}],
                "available_models": ["model-a", "model-a[1M]"],
            }
        },
        "claude_settings": {
            "default_opus_model": "claude-opus-4-7",
            "default_sonnet_model": "claude-sonnet-4-6",
            "default_haiku_model": "claude-haiku-4-5",
            "api_timeout_ms": 3000000,
        },
        "routes": [
            {"pattern": r"(?i)^(claude-)?fable", "provider": "demo", "model": "model-a"},
            {"pattern": "(?i)^claude-opus", "provider": "demo", "model": "model-a"},
            {"pattern": "(?i)^claude-sonnet", "provider": "demo", "model": "model-a"},
            {"pattern": "(?i)^claude-haiku", "provider": "demo", "model": "model-a"},
            {"pattern": ".*", "provider": "demo", "model": "model-a"},
        ],
    }
    with open(path, "w", encoding="utf-8") as f:
        yaml.safe_dump(data, f, allow_unicode=True, sort_keys=False)
    return path


def _ui_payload(state: dict) -> dict:
    return {
        "providers": [
            {
                "name": p["name"],
                "base_url": p["base_url"],
                "wire": p["wire"],
                "use_proxy": p["use_proxy"],
                "available_models": p["available_models"],
                "api_keys": [{"value": k["masked"], "note": k["note"]} for k in p["api_keys"]],
            }
            for p in state["providers"]
        ],
        "routes": [
            {
                "pattern": r["pattern"],
                "provider": r["provider"],
                "model": r["model"],
                "preserve_model": r["preserve_model"],
            }
            for r in state["routes"]
        ],
        "claude_settings": state["claude_settings"],
    }


class ConfigUiApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.path = _write_config(self._tmp.name)
        self._env_patch = patch.dict(
            os.environ, {"USERPROFILE": self._tmp.name, "HOME": self._tmp.name}
        )
        self._env_patch.start()
        app = Starlette(routes=configui_routes(self.path))
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local"
        )

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        self._env_patch.stop()
        self._tmp.cleanup()

    async def test_page_served(self) -> None:
        resp = await self.client.get("/config")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Flexgate", resp.text)
        self.assertIn("data-i18n", resp.text)

    async def test_state_masks_keys(self) -> None:
        resp = await self.client.get("/config/api/state")
        data = resp.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["providers"][0]["api_keys"][0]["masked"], _mask(SECRET_KEY))
        self.assertNotIn(SECRET_KEY, resp.text)

    async def test_save_roundtrip_keeps_masked_key_and_backs_up(self) -> None:
        state = (await self.client.get("/config/api/state")).json()
        payload = _ui_payload(state)
        payload["routes"][0]["model"] = "model-a[1M]"
        resp = await self.client.post("/config/api/save", json=payload)
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["ok"])
        self.assertTrue(os.path.exists(body["backup"]))
        with open(self.path, encoding="utf-8") as f:
            saved = yaml.safe_load(f)
        self.assertEqual(saved["providers"]["demo"]["api_keys"][0]["key"], SECRET_KEY)
        self.assertEqual(saved["routes"][0]["model"], "model-a[1M]")

    async def test_invalid_regex_rejected_without_touching_config(self) -> None:
        with open(self.path, encoding="utf-8") as f:
            before = f.read()
        resp = await self.client.post(
            "/config/api/save",
            headers={"accept-language": "en"},
            json={"routes": [{"pattern": "[", "provider": "demo", "model": "model-a"}]},
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("Config validation failed", resp.json()["error"])
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(f.read(), before)

    async def test_errors_are_localized(self) -> None:
        zh = await self.client.post(
            "/config/api/save", headers={"accept-language": "zh-CN"}, json={"routes": "nope"}
        )
        self.assertEqual(zh.status_code, 400)
        self.assertEqual(zh.json()["error"], "routes 必须是数组")
        en = await self.client.post(
            "/config/api/save", headers={"accept-language": "en"}, json={"routes": "nope"}
        )
        self.assertEqual(en.json()["error"], "routes must be an array")

    async def test_unknown_provider_for_model_fetch(self) -> None:
        resp = await self.client.post(
            "/config/api/fetch-models",
            headers={"accept-language": "en"},
            json={"provider_name": "missing"},
        )
        self.assertEqual(resp.status_code, 404)
        self.assertIn("Unknown provider", resp.json()["error"])


class ClaudeContextSyncTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.path = _write_config(self._tmp.name)
        home = self._tmp.name
        os.makedirs(os.path.join(home, ".claude"), exist_ok=True)
        self.settings_path = os.path.join(home, ".claude", "settings.json")
        self.settings = {
            "env": {
                "ANTHROPIC_BASE_URL": "http://127.0.0.1:8765",
                "ANTHROPIC_DEFAULT_FABLE_MODEL": "claude-fable-5-1",
                "ANTHROPIC_DEFAULT_OPUS_MODEL": "claude-opus-4-7",
                "ANTHROPIC_DEFAULT_SONNET_MODEL": "claude-sonnet-4-6[1m]",
                "ANTHROPIC_DEFAULT_HAIKU_MODEL": "claude-haiku-4-5",
                "CLAUDE_CODE_SUBAGENT_MODEL": "claude-fable-5-1",
            },
            "model": "fable",
        }
        with open(self.settings_path, "w", encoding="utf-8") as f:
            json.dump(self.settings, f)
        self._env_patch = patch.dict(
            os.environ, {"USERPROFILE": home, "HOME": home}
        )
        self._env_patch.start()
        app = Starlette(routes=configui_routes(self.path))
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local"
        )

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        self._env_patch.stop()
        self._tmp.cleanup()

    def _read_settings(self) -> dict:
        with open(self.settings_path, encoding="utf-8") as f:
            return json.load(f)

    async def test_save_syncs_claude_1m_markers_from_tier_routes(self) -> None:
        state = (await self.client.get("/config/api/state")).json()
        payload = _ui_payload(state)
        payload["routes"][0]["model"] = "model-a[1M]"  # fable
        payload["routes"][1]["model"] = "model-a[1M]"  # opus
        payload["routes"][2]["model"] = "model-a"      # sonnet (plain)
        payload["routes"][3]["model"] = "model-a[1M]"  # haiku
        resp = await self.client.post("/config/api/save", json=payload)
        self.assertEqual(resp.status_code, 200)
        sync = resp.json()["claude_sync"]
        self.assertTrue(sync["changed"])
        env = self._read_settings()["env"]
        self.assertEqual(env["ANTHROPIC_DEFAULT_FABLE_MODEL"], "claude-fable-5-1[1m]")
        self.assertEqual(env["ANTHROPIC_DEFAULT_OPUS_MODEL"], "claude-opus-4-7[1m]")
        self.assertEqual(env["ANTHROPIC_DEFAULT_SONNET_MODEL"], "claude-sonnet-4-6")
        self.assertEqual(env["ANTHROPIC_DEFAULT_HAIKU_MODEL"], "claude-haiku-4-5[1m]")
        self.assertEqual(env["CLAUDE_CODE_SUBAGENT_MODEL"], "claude-fable-5-1[1m]")
        self.assertTrue(os.path.exists(sync["backup"]))
        with open(self.path, encoding="utf-8") as f:
            saved = yaml.safe_load(f)
        cs = saved["claude_settings"]
        self.assertTrue(cs["default_opus_model"].endswith("[1m]"))
        self.assertFalse(cs["default_sonnet_model"].endswith("[1m]"))
        self.assertTrue(cs["default_haiku_model"].endswith("[1m]"))

    async def test_save_without_1m_suffixes_removes_markers(self) -> None:
        state = (await self.client.get("/config/api/state")).json()
        payload = _ui_payload(state)
        for route in payload["routes"]:
            route["model"] = "model-a"
        resp = await self.client.post("/config/api/save", json=payload)
        self.assertEqual(resp.status_code, 200)
        env = self._read_settings()["env"]
        self.assertEqual(env["ANTHROPIC_DEFAULT_SONNET_MODEL"], "claude-sonnet-4-6")
        self.assertEqual(env["ANTHROPIC_DEFAULT_FABLE_MODEL"], "claude-fable-5-1")
        self.assertEqual(env["CLAUDE_CODE_SUBAGENT_MODEL"], "claude-fable-5-1")

    async def test_state_reports_subagent_model(self) -> None:
        state = (await self.client.get("/config/api/state")).json()
        self.assertEqual(state["claude_file"]["subagent"], "claude-fable-5-1")
        self.assertFalse(state["claude_file"]["subagent_force"])

    async def test_save_sets_and_removes_subagent_model(self) -> None:
        state = (await self.client.get("/config/api/state")).json()
        payload = _ui_payload(state)
        payload["routes"][3]["model"] = "model-a[1M]"  # haiku 1M
        payload["subagent_model"] = "claude-haiku-4-5[1m]"
        resp = await self.client.post("/config/api/save", json=payload)
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["subagent_sync"]["changed"])
        env = self._read_settings()["env"]
        self.assertEqual(env["CLAUDE_CODE_SUBAGENT_MODEL"], "claude-haiku-4-5[1m]")
        self.assertEqual(env["CLAUDE_CODE_SUBAGENT_MODEL_FORCE"], "1")

        state2 = (await self.client.get("/config/api/state")).json()
        self.assertEqual(state2["claude_file"]["subagent"], "claude-haiku-4-5[1m]")
        self.assertTrue(state2["claude_file"]["subagent_force"])
        payload2 = _ui_payload(state2)
        payload2["subagent_model"] = ""
        resp2 = await self.client.post("/config/api/save", json=payload2)
        self.assertEqual(resp2.status_code, 200)
        self.assertTrue(resp2.json()["subagent_sync"]["changed"])
        env2 = self._read_settings()["env"]
        self.assertNotIn("CLAUDE_CODE_SUBAGENT_MODEL", env2)
        self.assertNotIn("CLAUDE_CODE_SUBAGENT_MODEL_FORCE", env2)


class ModelVariantTests(unittest.TestCase):
    def test_tier_wants_1m_reads_tier_routes(self) -> None:
        wants = _tier_wants_1m({"routes": [
            {"pattern": "(?i)^claude-opus", "provider": "p", "model": "M[1M]"},
            {"pattern": "(?i)^claude-haiku", "provider": "p", "model": "H"},
        ]})
        self.assertTrue(wants["opus"])
        self.assertFalse(wants["haiku"])
        self.assertFalse(wants["sonnet"])

    def test_set_context_suffix_adds_and_removes(self) -> None:
        self.assertEqual(_set_context_suffix("claude-opus-4-7", True), "claude-opus-4-7[1m]")
        self.assertEqual(_set_context_suffix("claude-opus-4-7[1m]",False), "claude-opus-4-7")
        self.assertEqual(_set_context_suffix("", True), "")

    def test_expand_model_variants_adds_1m_and_dedupes(self) -> None:
        self.assertEqual(
            _expand_model_variants(["Foo", "Bar[1M]", "Foo", "baz[1m]"]),
            ["Foo", "Foo[1M]", "Bar", "Bar[1M]", "baz", "baz[1M]"],
        )

    def test_strip_1m_suffix(self) -> None:
        self.assertEqual(_strip_1m_suffix("MiniMax-M4[1M]"), ("MiniMax-M4", True))
        self.assertEqual(_strip_1m_suffix("MiniMax-M4"), ("MiniMax-M4", False))

    def test_with_1m_beta_header_appends_once(self) -> None:
        headers = _with_1m_beta({"anthropic-beta": "other-beta"})
        self.assertEqual(headers["anthropic-beta"], "other-beta,context-1m-2025-08-07")
        again = _with_1m_beta({"anthropic-beta": "context-1m-2025-08-07"})
        self.assertEqual(again["anthropic-beta"], "context-1m-2025-08-07")


class OneMSuffixProxyTests(unittest.IsolatedAsyncioTestCase):
    async def test_handle_request_strips_suffix_and_adds_beta(self) -> None:
        captured = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["url"] = str(request.url)
            captured["body"] = json.loads(request.content)
            captured["beta"] = request.headers.get("anthropic-beta", "")
            return httpx.Response(
                200,
                json={
                    "id": "msg",
                    "type": "message",
                    "role": "assistant",
                    "model": "MiniMax-M4",
                    "content": [],
                    "usage": {"input_tokens": 1, "output_tokens": 1},
                },
            )

        provider = ProviderConfig(
            name="demo",
            base_url="https://api.example.com/anthropic",
            api_keys=[ApiKey(key="k")],
            available_models=["MiniMax-M4"],
        )
        route = RouteConfig(pattern=re.compile(".*"), provider_name="demo", model="MiniMax-M4[1M]")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            resp = await handle_request(
                client,
                b"{}",
                {"model": "claude-opus-4-7", "messages": []},
                {"anthropic-version": "2023-06-01", "anthropic-beta": "other-beta"},
                provider,
                "MiniMax-M4[1M]",
                route,
            )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(captured["url"], "https://api.example.com/anthropic/v1/messages")
        self.assertEqual(captured["body"]["model"], "MiniMax-M4")
        self.assertIn("other-beta", captured["beta"])
        self.assertIn("context-1m-2025-08-07", captured["beta"])
