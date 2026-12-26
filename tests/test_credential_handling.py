"""Offline checks for credential handling. No live credentials or upstreams."""
import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import runpy
import secrets
import tempfile
import unittest
from unittest.mock import patch

import httpx

import test_multimodal
import test_multimodal_gateway
from flexgate import settings, sync
from flexgate.cli import cmd_config_init
from flexgate.config import ApiKey, GatewayConfig, ProviderConfig, load_config, save_config
from flexgate.migrate import migrate_config_file


class CredentialTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.config = self.home / "config.yaml"
        self.secret = secrets.token_hex(20)
        self.admin = secrets.token_hex(20)
        self.provider = ProviderConfig("xiaomi", "https://example.invalid",
                                       [ApiKey(self.secret, admin_key=self.admin)])
        self.cfg = GatewayConfig(providers={"xiaomi": self.provider})

    def assert_private(self, path):
        if os.name == "posix":
            self.assertEqual(Path(path).stat().st_mode & 0o777, 0o600)

    async def test_probe_uses_only_one_request_and_keeps_credentials_out_of_body_and_output(self):
        save_config(self.cfg, self.config)
        calls = []

        def respond(request):
            calls.append(request)
            return httpx.Response(401, text=self.secret)

        output = io.StringIO()
        with patch.dict(os.environ, FLEXGATE_CONFIG=str(self.config)), contextlib.redirect_stdout(output):
            providers = test_multimodal._load_providers()
            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                await test_multimodal.probe_provider(client, *providers[0], "synthetic")
        self.assertEqual(len(calls), 1)
        request = calls[0]
        self.assertEqual(request.headers["x-api-key"], self.secret)
        self.assertNotIn(self.admin, str(dict(request.headers)))
        self.assertNotIn(self.secret.encode(), request.content)
        self.assertNotIn(self.admin.encode(), request.content)
        self.assertIn("messages", json.loads(request.content))
        self.assertIn("401", output.getvalue())
        self.assertNotIn(self.secret, output.getvalue())

    async def test_gateway_probe_does_not_echo_upstream_error(self):
        def respond(request):
            return httpx.Response(403, json={"error": self.secret})

        output = io.StringIO()
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with contextlib.redirect_stdout(output):
                await test_multimodal_gateway.probe_gateway(client, "mock", "local")
        self.assertIn("403", output.getvalue())
        self.assertNotIn(self.secret, output.getvalue())

    def test_mock_capture_filters_credentials_and_query(self):
        module = runpy.run_path(str(Path(__file__).parents[1] / ".test-mock" / "mock_upstream.py"))
        capture = module["_capture"]
        path = self.home / "capture.json"
        with patch.dict(capture.__globals__, CAPTURE_FILE=str(path)):
            capture("/v1/messages?token=" + self.secret,
                    {"X-API-Key": self.secret, "Authorization": self.secret,
                     "Cookie": self.secret, "Content-Type": "application/json"},
                    {"messages": [{"api_key": self.secret}], "model": "mock"})
        self.assertNotIn(self.secret, path.read_text())
        record = json.loads(path.read_text())
        self.assertEqual(record["headers"]["content-type"], "application/json")
        self.assertEqual(record["body"]["model"], "mock")
        self.assert_private(path)

    def test_settings_report_only_includes_managed_fields(self):
        save_config(self.cfg, self.config)
        path = self.home / "settings.json"
        existing = {"env": {"UNRELATED": self.admin, "ANTHROPIC_AUTH_TOKEN": self.secret}}
        path.write_text(json.dumps(existing))
        path.chmod(0o644)
        with patch.object(settings, "CLAUDE_DIR", str(self.home)):
            for dry_run in (True, False):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    report = settings.settings_apply(str(self.config), dry_run=dry_run, as_json=True)
                self.assertEqual(set(report["env"]), set(settings._MANAGED_ENV_KEYS))
                for value in (self.admin, self.secret):
                    self.assertNotIn(value, output.getvalue())
                    self.assertNotIn(value, repr(report))
                self.assertEqual(json.loads(path.read_text())["env"]["UNRELATED"], self.admin)
                if dry_run:
                    self.assertIsNone(report["backup"])
                    self.assertEqual(json.loads(path.read_text()), existing)
                else:
                    self.assert_private(path)
                    self.assert_private(report["backup"])
                    self.assertEqual(json.loads(Path(report["backup"]).read_text()), existing)

    def test_config_init_save_and_migration(self):
        with contextlib.redirect_stdout(io.StringIO()):
            cmd_config_init(argparse.Namespace(config=str(self.config), json=False))
        self.assert_private(self.config)
        self.config.chmod(0o644)
        save_config(self.cfg, self.config)
        self.assert_private(self.config)
        self.assertEqual(load_config(self.config).providers["xiaomi"].api_key, self.secret)
        self.assertNotIn(self.secret, repr(self.cfg))
        self.assertNotIn(self.admin, repr(self.cfg))
        self.config.write_text("config_version: 1\nproviders: {}\n")
        self.config.chmod(0o644)
        result = migrate_config_file(str(self.config))
        self.assert_private(result.backup_path)
        self.assert_private(self.config)

    def test_validation_error_identifies_key_by_index(self):
        self.provider.api_keys[0].organization = "missing-project"
        save_config(self.cfg, self.config)
        with self.assertRaisesRegex(ValueError, "api_keys entry #1") as caught:
            load_config(self.config)
        self.assertNotIn(self.secret[:4] + "***", str(caught.exception))

    def test_config_pull_and_backup_collision(self):
        with patch.object(sync, "ensure_home_dir"):
            sync._bootstrap_pull(None, "test", str(self.config), self.secret, as_json=True)
        self.assert_private(self.config)
        self.config.chmod(0o644)
        with patch.object(sync.time, "strftime", return_value="fixed"):
            first = sync._full_pull(None, "test", str(self.config), "next", as_json=True)
            second = sync._full_pull(None, "test", str(self.config), "last", as_json=True)
        self.assertNotEqual(first["backup"], second["backup"])
        self.assertEqual(Path(first["backup"]).read_text(), self.secret)
        self.assertEqual(Path(second["backup"]).read_text(), "next")
        for path in (self.config, first["backup"], second["backup"]):
            self.assert_private(path)
