import json
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import httpx
import yaml
from starlette.applications import Starlette

from flexgate.ccswitch import load_ccswitch_source
from flexgate.configui import configui_routes

SECRET_A = "cc-switch-secret-key-a-1234567890"
SECRET_B = "cc-switch-secret-key-b-0987654321"


def _provider_payload(
    name: str,
    base_url: str,
    token: str,
    *,
    models: dict | None = None,
    api_format: str = "anthropic",
    extra_env: dict | None = None,
) -> dict:
    env = {"ANTHROPIC_BASE_URL": base_url, "ANTHROPIC_AUTH_TOKEN": token}
    for key, value in (models or {}).items():
        env[key] = value
    env.update(extra_env or {})
    return {
        "settings_config": json.dumps({"env": env}),
        "meta": json.dumps({"apiFormat": api_format}),
    }


def _make_ccswitch_db(directory: str, providers: list[dict], *, old_schema: bool = False) -> str:
    path = os.path.join(directory, "cc-switch.db")
    conn = sqlite3.connect(path)
    try:
        if old_schema:
            # Minimal pre-v3.7-style schema: no meta/sort_index/provider_type columns.
            conn.execute(
                "CREATE TABLE providers (id TEXT PRIMARY KEY, app_type TEXT, name TEXT, settings_config TEXT)"
            )
            for i, p in enumerate(providers):
                conn.execute(
                    "INSERT INTO providers (id, app_type, name, settings_config) VALUES (?, ?, ?, ?)",
                    (p.get("id", f"p-{i}"), p.get("app_type", "claude"), p["name"], p["settings_config"]),
                )
            conn.execute("PRAGMA user_version = 9")
        else:
            conn.execute(
                """CREATE TABLE providers (
                    id TEXT PRIMARY KEY, app_type TEXT, name TEXT, settings_config TEXT,
                    website_url TEXT, category TEXT, created_at TEXT, sort_index INTEGER,
                    notes TEXT, icon TEXT, icon_color TEXT, meta TEXT, is_current INTEGER,
                    in_failover_queue INTEGER, provider_type TEXT
                )"""
            )
            conn.execute(
                "CREATE TABLE provider_endpoints (id INTEGER PRIMARY KEY, provider_id TEXT, app_type TEXT, url TEXT)"
            )
            for i, p in enumerate(providers):
                conn.execute(
                    """INSERT INTO providers
                    (id, app_type, name, settings_config, category, sort_index, notes, meta, is_current, provider_type)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        p.get("id", f"p-{i}"),
                        p.get("app_type", "claude"),
                        p["name"],
                        p["settings_config"],
                        p.get("category"),
                        p.get("sort_index", i),
                        p.get("notes"),
                        p.get("meta", "{}"),
                        p.get("is_current", 0),
                        p.get("provider_type"),
                    ),
                )
                for endpoint in p.get("endpoints", []):
                    conn.execute(
                        "INSERT INTO provider_endpoints (provider_id, app_type, url) VALUES (?, ?, ?)",
                        (p.get("id", f"p-{i}"), p.get("app_type", "claude"), endpoint),
                    )
            conn.execute("PRAGMA user_version = 16")
        conn.commit()
    finally:
        conn.close()
    return path


def _write_config(directory: str) -> str:
    path = os.path.join(directory, "config.yaml")
    data = {
        "config_version": 9,
        "server": {"host": "127.0.0.1", "port": 8765},
        "providers": {
            "demo": {
                "base_url": "https://api.example.com/anthropic",
                "api_keys": [{"key": "my-local-secret-key-123456", "note": "main"}],
                "available_models": ["model-a", "model-a[1M]"],
            },
            "ccs-conflict": {
                "base_url": "https://manual.example.com/anthropic",
                "api_keys": ["manual-key-abcdefghijklmnop"],
                "available_models": ["manual-model"],
            },
        },
        "claude_settings": {
            "default_opus_model": "claude-opus-4-7",
            "default_sonnet_model": "claude-sonnet-4-6",
            "default_haiku_model": "claude-haiku-4-5",
            "api_timeout_ms": 3000000,
        },
        "routes": [
            {"pattern": ".*", "provider": "demo", "model": "model-a"},
        ],
    }
    with open(path, "w", encoding="utf-8") as f:
        yaml.safe_dump(data, f, allow_unicode=True, sort_keys=False)
    return path


class CcSwitchImportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name
        self.config_path = _write_config(self.dir)
        self.db_path = _make_ccswitch_db(
            self.dir,
            [
                {
                    "id": "dd-1",
                    "name": "DeepSeek",
                    "category": "cn_official",
                    **_provider_payload(
                        "DeepSeek",
                        "https://api.deepseek.com/anthropic",
                        SECRET_A,
                        models={
                            "ANTHROPIC_MODEL": "deepseek-chat",
                            "ANTHROPIC_DEFAULT_OPUS_MODEL": "deepseek-reasoner[1M]",
                            "ANTHROPIC_DEFAULT_HAIKU_MODEL": "deepseek-chat",
                        },
                    ),
                    "endpoints": ["https://api.deepseek.com/anthropic", "https://backup.deepseek.test/anthropic"],
                    "is_current": 1,
                },
                {
                    "id": "pl-1",
                    "name": "Plain Chat",
                    "app_type": "claude",
                    **{
                        "settings_config": json.dumps({
                            "env": {
                                "ANTHROPIC_BASE_URL": "https://chat.example.com/v1",
                                "ANTHROPIC_API_KEY": SECRET_B,
                            }
                        }),
                        "meta": json.dumps({"apiFormat": "openai_chat"}),
                    },
                },
                {
                    "id": "empty-1",
                    "name": "No Key",
                    "settings_config": json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://oauth.example.com"}}),
                    "meta": json.dumps({"apiFormat": "anthropic", "requiresOAuth": True}),
                },
                {
                    "id": "conf-1",
                    "name": "Conflict",
                    "settings_config": json.dumps({
                        "env": {
                            "ANTHROPIC_BASE_URL": "https://ccs-conflict.example.com",
                            "ANTHROPIC_AUTH_TOKEN": "ccswitch-conflict-key-123",
                        }
                    }),
                    "meta": json.dumps({"apiFormat": "anthropic"}),
                },
                {
                    "id": "nomodel-1",
                    "name": "Model-Less",
                    "settings_config": json.dumps({
                        "env": {
                            "ANTHROPIC_BASE_URL": "https://packy.example.com",
                            "ANTHROPIC_AUTH_TOKEN": "packy-secret-key-123",
                        }
                    }),
                    "meta": json.dumps({"apiFormat": "anthropic"}),
                },
                {
                    "id": "codex-1",
                    "name": "Codex Only",
                    "app_type": "codex",
                    "settings_config": json.dumps({"auth": {"OPENAI_API_KEY": "codex-key-123"}}),
                },
            ],
        )
        self._env_patch = patch.dict(
            os.environ,
            {
                "USERPROFILE": self.dir,
                "HOME": self.dir,
                "FLEXGATE_CCSWITCH_DB": self.db_path,
            },
        )
        self._env_patch.start()
        app = Starlette(routes=configui_routes(self.config_path))
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local"
        )

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        self._env_patch.stop()
        self._tmp.cleanup()

    def _config(self) -> dict:
        with open(self.config_path, encoding="utf-8") as f:
            return yaml.safe_load(f)

    async def test_preview_masks_keys_and_classifies_providers(self) -> None:
        page = await self.client.get("/config")
        self.assertIn('id="ccs-open-btn"', page.text)
        self.assertIn('id="ccs-modal-backdrop"', page.text)
        self.assertIn('id="ccs-history"', page.text)
        self.assertIn('ccs_history_kind_pre-import', page.text)
        resp = await self.client.get("/config/api/ccswitch/preview")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["source"]["format"], "sqlite")
        self.assertEqual(data["source"]["schema_version"], 16)
        self.assertNotIn(SECRET_A, resp.text)
        self.assertNotIn(SECRET_B, resp.text)

        items = {item["id"]: item for item in data["items"]}
        self.assertNotIn("codex-1", items)
        self.assertEqual(items["dd-1"]["target_name"], "ccs-deepseek")
        self.assertEqual(items["dd-1"]["status"], "new")
        self.assertTrue(items["dd-1"]["importable"])
        self.assertIn("deepseek-reasoner", items["dd-1"]["models"])
        self.assertIn("deepseek-reasoner[1M]", items["dd-1"]["models"])
        self.assertEqual(items["dd-1"]["api_keys_masked"], ["cc-s***7890"])
        self.assertEqual(len(items["dd-1"]["endpoints"]), 2)
        self.assertEqual(items["pl-1"]["status"], "unsupported")
        self.assertEqual(items["pl-1"]["reason_code"], "unsupported_api_format")
        self.assertEqual(items["pl-1"]["reason_detail"], "openai_chat")
        self.assertFalse(items["pl-1"]["importable"])
        self.assertEqual(items["empty-1"]["status"], "invalid")
        self.assertEqual(items["empty-1"]["reason_code"], "no_api_key")
        self.assertFalse(items["empty-1"]["importable"])
        self.assertEqual(items["conf-1"]["target_name"], "ccs-conflict")
        self.assertEqual(items["conf-1"]["status"], "conflict")
        self.assertEqual(items["conf-1"]["reason_code"], "conflict_manual_provider")
        self.assertFalse(items["conf-1"]["importable"])
        self.assertEqual(items["nomodel-1"]["status"], "new")
        self.assertEqual(items["nomodel-1"]["models"], [])
        self.assertIn("no_model_hints", items["nomodel-1"]["warnings"])

    async def test_import_adds_providers_preserves_manual_and_snapshots_history(self) -> None:
        before = self._config()
        resp = await self.client.post(
            "/config/api/ccswitch/import", json={"ids": ["dd-1", "conf-1", "nomodel-1"]}
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["ok"])
        self.assertIn("ccs-deepseek", body["summary"]["added"])
        self.assertIn("ccs-model-less", body["summary"]["added"])
        skipped_ids = [item["id"] for item in body["summary"]["skipped"]]
        self.assertIn("conf-1", skipped_ids)
        self.assertNotIn(SECRET_A, resp.text)

        cfg = self._config()
        self.assertEqual(cfg["providers"]["demo"], before["providers"]["demo"])
        self.assertEqual(cfg["providers"]["ccs-conflict"], before["providers"]["ccs-conflict"])
        imported = cfg["providers"]["ccs-deepseek"]
        self.assertEqual(imported["base_url"], "https://api.deepseek.com/anthropic")
        self.assertEqual(imported["api_keys"], [SECRET_A])
        self.assertIn("deepseek-reasoner[1M]", imported["available_models"])
        self.assertNotIn("wire", imported)  # anthropic is the default
        self.assertEqual(cfg["providers"]["ccs-model-less"]["available_models"], [])
        self.assertEqual(cfg["routes"], before["routes"])
        self.assertTrue(os.path.exists(body["backup"]))

        index_path = os.path.join(self.dir, "ccswitch-history", "index.json")
        with open(index_path, encoding="utf-8") as f:
            index = json.load(f)
        kinds = [snap["kind"] for snap in index["snapshots"]]
        self.assertEqual(kinds, ["baseline", "import"])
        self.assertEqual(index["current_id"], body["snapshot"]["id"])
        self.assertIn("ccs-deepseek", index["managed"])

        state = (await self.client.get("/config/api/state")).json()
        history = state["ccswitch"]["history"]
        self.assertEqual(history["active_snapshot_id"], body["snapshot"]["id"])
        self.assertEqual(history["snapshots"][0]["kind"], "import")
        self.assertEqual(history["snapshots"][1]["kind"], "baseline")
        self.assertIn("ccs-deepseek", history["snapshots"][0]["providers"])
        self.assertEqual(history["snapshots"][0]["source"]["schema_version"], 16)
        self.assertTrue(os.path.exists(
            os.path.join(self.dir, "ccswitch-history", index["snapshots"][-1]["config_file"])
        ))

        # Preview now reports the imported provider as identical (not re-importable).
        preview = (await self.client.get("/config/api/ccswitch/preview")).json()
        items = {item["id"]: item for item in preview["items"]}
        self.assertEqual(items["dd-1"]["status"], "same")
        self.assertFalse(items["dd-1"]["importable"])

    async def test_protects_locally_modified_and_conflicting_providers(self) -> None:
        await self.client.post("/config/api/ccswitch/import", json={"ids": ["dd-1"]})

        # User edits the imported provider in Flexgate.
        cfg = self._config()
        cfg["providers"]["ccs-deepseek"]["available_models"] = ["locally-edited-model"]
        with open(self.config_path, "w", encoding="utf-8") as f:
            yaml.safe_dump(cfg, f, allow_unicode=True, sort_keys=False)

        # And cc-switch later changes its source record.
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "UPDATE providers SET settings_config = ? WHERE id = 'dd-1'",
                (
                    json.dumps({
                        "env": {
                            "ANTHROPIC_BASE_URL": "https://api.deepseek.com/anthropic",
                            "ANTHROPIC_AUTH_TOKEN": SECRET_A,
                            "ANTHROPIC_MODEL": "deepseek-chat-v2",
                        }
                    }),
                ),
            )
            conn.commit()
        finally:
            conn.close()

        preview = (await self.client.get("/config/api/ccswitch/preview")).json()
        items = {item["id"]: item for item in preview["items"]}
        self.assertEqual(items["dd-1"]["status"], "modified")
        self.assertEqual(items["dd-1"]["reason_code"], "modified_in_flexgate")
        self.assertFalse(items["dd-1"]["importable"])
        self.assertEqual(items["conf-1"]["status"], "conflict")

        resp = await self.client.post(
            "/config/api/ccswitch/import", json={"ids": ["dd-1", "conf-1"]}
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self._config()["providers"]["ccs-deepseek"]["available_models"], ["locally-edited-model"])

    async def test_source_change_updates_unmodified_imported_provider(self) -> None:
        await self.client.post("/config/api/ccswitch/import", json={"ids": ["dd-1"]})
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "UPDATE providers SET settings_config = ? WHERE id = 'dd-1'",
                (
                    json.dumps({
                        "env": {
                            "ANTHROPIC_BASE_URL": "https://api.deepseek.com/anthropic",
                            "ANTHROPIC_AUTH_TOKEN": SECRET_A,
                            "ANTHROPIC_MODEL": "deepseek-chat-v2",
                        }
                    }),
                ),
            )
            conn.commit()
        finally:
            conn.close()

        preview = (await self.client.get("/config/api/ccswitch/preview")).json()
        items = {item["id"]: item for item in preview["items"]}
        self.assertEqual(items["dd-1"]["status"], "update")
        self.assertTrue(items["dd-1"]["importable"])

        resp = await self.client.post("/config/api/ccswitch/import", json={"ids": ["dd-1"]})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("ccs-deepseek", resp.json()["summary"]["updated"])
        cfg = self._config()
        self.assertIn("deepseek-chat-v2[1M]", cfg["providers"]["ccs-deepseek"]["available_models"])

    async def test_restore_switch_and_rollback_history(self) -> None:
        initial_cfg = self._config()
        first = await self.client.post("/config/api/ccswitch/import", json={"ids": ["dd-1"]})
        self.assertEqual(first.status_code, 200)
        first_snapshot = first.json()["snapshot"]["id"]
        first_cfg = self._config()

        second = await self.client.post("/config/api/ccswitch/import", json={"ids": ["nomodel-1"]})
        self.assertEqual(second.status_code, 200)
        second_snapshot = second.json()["snapshot"]["id"]
        self.assertIn("ccs-model-less", self._config()["providers"])

        # Switch back to the first import snapshot.
        resp = await self.client.post(
            "/config/api/ccswitch/restore", json={"snapshot_id": first_snapshot}
        )
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.json()["noop"])
        cfg = self._config()
        self.assertEqual(cfg, first_cfg)
        history = resp.json()["history"]
        self.assertEqual(history["active_snapshot_id"], first_snapshot)
        self.assertIn(second_snapshot, [s["id"] for s in history["snapshots"]])

        # Manually edit after the restore; restoring baseline must preserve this edit as a snapshot.
        cfg["providers"]["ccs-deepseek"]["available_models"] = ["manual-edit-after-restore"]
        with open(self.config_path, "w", encoding="utf-8") as f:
            yaml.safe_dump(cfg, f, allow_unicode=True, sort_keys=False)
        baseline_alias = first_snapshot
        with open(os.path.join(self.dir, "ccswitch-history", "index.json"), encoding="utf-8") as f:
            index = json.load(f)
        baseline_id = next(s["id"] for s in index["snapshots"] if s["kind"] == "baseline")
        self.assertNotEqual(baseline_alias, baseline_id)

        resp = await self.client.post(
            "/config/api/ccswitch/restore", json={"snapshot_id": baseline_id}
        )
        self.assertEqual(resp.status_code, 200)
        restored = self._config()
        self.assertEqual(restored["providers"], initial_cfg["providers"])
        self.assertEqual(restored["routes"], initial_cfg["routes"])
        history = resp.json()["history"]
        kinds = [s["kind"] for s in history["snapshots"]]
        self.assertIn("pre-restore", kinds)
        self.assertEqual(history["active_snapshot_id"], baseline_id)

        # The pre-restore snapshot captured the manual edit and can be restored too.
        pre_restore = next(s for s in history["snapshots"] if s["kind"] == "pre-restore")
        resp = await self.client.post(
            "/config/api/ccswitch/restore", json={"snapshot_id": pre_restore["id"]}
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            self._config()["providers"]["ccs-deepseek"]["available_models"],
            ["manual-edit-after-restore"],
        )

    async def test_imported_provider_without_models_can_still_be_saved(self) -> None:
        await self.client.post("/config/api/ccswitch/import", json={"ids": ["nomodel-1"]})
        state = (await self.client.get("/config/api/state")).json()
        payload = {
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
            "routes": state["routes"],
            "claude_settings": state["claude_settings"],
        }
        resp = await self.client.post("/config/api/save", json=payload)
        self.assertEqual(resp.status_code, 200)
        cfg = self._config()
        self.assertEqual(cfg["providers"]["ccs-model-less"]["available_models"], [])
        # Manual saves do not overwrite the import snapshot; history reports it as unmatched.
        history = (await self.client.get("/config/api/state")).json()["ccswitch"]["history"]
        self.assertIsNone(history["active_snapshot_id"])
        self.assertEqual(history["snapshots"][0]["kind"], "import")

    async def test_restore_unknown_snapshot_is_localized_404(self) -> None:
        resp = await self.client.post(
            "/config/api/ccswitch/restore",
            headers={"accept-language": "en"},
            json={"snapshot_id": "missing-id"},
        )
        self.assertEqual(resp.status_code, 404)
        self.assertIn("Unknown snapshot", resp.json()["error"])

    async def test_import_with_no_selection_is_localized_400(self) -> None:
        zh = await self.client.post(
            "/config/api/ccswitch/import",
            headers={"accept-language": "zh-CN"},
            json={"ids": []},
        )
        self.assertEqual(zh.status_code, 400)
        self.assertIn("请选择", zh.json()["error"])
        en = await self.client.post(
            "/config/api/ccswitch/import",
            headers={"accept-language": "en"},
            json={"ids": []},
        )
        self.assertEqual(en.status_code, 400)
        self.assertIn("Select at least one", en.json()["error"])

    async def test_missing_database_yields_empty_preview(self) -> None:
        missing = os.path.join(self.dir, "does-not-exist.db")
        with patch.dict(os.environ, {"FLEXGATE_CCSWITCH_DB": missing}):
            resp = await self.client.get("/config/api/ccswitch/preview")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["ok"])
        self.assertFalse(data["source"]["exists"])
        self.assertIn("db_not_found", data["source"]["warnings"])
        self.assertEqual(data["items"], [])


class CcSwitchVersionCompatibilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_old_sqlite_schema_without_meta_columns(self) -> None:
        db = _make_ccswitch_db(
            self.dir,
            [
                {
                    "id": "old-1",
                    "name": "Old Prov",
                    "settings_config": json.dumps({
                        "env": {
                            "ANTHROPIC_BASE_URL": "https://old.example.com",
                            "ANTHROPIC_AUTH_TOKEN": "old-secret-key-123",
                            "ANTHROPIC_MODEL": "old-model",
                        }
                    }),
                }
            ],
            old_schema=True,
        )
        source = load_ccswitch_source(db)
        self.assertIsNone(source["meta"]["error"])
        self.assertEqual(source["meta"]["format"], "sqlite")
        self.assertEqual(source["meta"]["schema_version"], 9)
        self.assertEqual(len(source["providers"]), 1)
        rec = source["providers"][0]
        self.assertEqual(rec["base_url"], "https://old.example.com")
        self.assertEqual(rec["api_keys"], ["old-secret-key-123"])
        self.assertIn("old-model[1M]", rec["models"])
        self.assertEqual(rec["wire"], "anthropic")

    def test_legacy_config_json_fallback(self) -> None:
        cc_dir = os.path.join(self.dir, ".cc-switch")
        os.makedirs(cc_dir)
        legacy = {
            "version": 2,
            "providers": {
                "claude": {
                    "current": "legacy-1",
                    "providers": {
                        "legacy-1": {
                            "name": "Legacy",
                            "settingsConfig": {
                                "env": {
                                    "ANTHROPIC_BASE_URL": "https://legacy.example.com",
                                    "ANTHROPIC_AUTH_TOKEN": "legacy-secret-key-456",
                                    "ANTHROPIC_DEFAULT_SONNET_MODEL": "legacy-model",
                                }
                            },
                        }
                    },
                }
            },
        }
        with open(os.path.join(cc_dir, "config.json"), "w", encoding="utf-8") as f:
            json.dump(legacy, f)
        with patch.dict(os.environ, {"USERPROFILE": self.dir, "HOME": self.dir}):
            os.environ.pop("FLEXGATE_CCSWITCH_DB", None)
            source = load_ccswitch_source()
        self.assertEqual(source["meta"]["format"], "json")
        self.assertEqual(source["meta"]["provider_count"], 1)
        self.assertIn("legacy_json", source["meta"]["warnings"])
        rec = source["providers"][0]
        self.assertEqual(rec["name"], "Legacy")
        self.assertTrue(rec["is_current"])
        self.assertIn("legacy-model[1M]", rec["models"])

    def test_unsupported_schema_reports_error_instead_of_raising(self) -> None:
        path = os.path.join(self.dir, "empty.db")
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE unrelated (id INTEGER)")
        conn.commit()
        conn.close()
        source = load_ccswitch_source(path)
        self.assertEqual(source["providers"], [])
        self.assertIn("providers table not found", source["meta"]["error"] or "")
