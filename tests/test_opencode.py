"""Offline checks for the generated OpenCode profile fragment and its two plugins."""
import json
import os
from pathlib import Path
import secrets
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "opencode"))
import prepare

BASE = "https://gateway.test:8443/api/v1"


class OpenCodeTests(unittest.TestCase):
    def test_exact_bundle_and_no_private_config(self):
        dummy = secrets.token_urlsafe(27)
        with patch.dict(os.environ, {"CLAUDE_VPS_API_KEY": dummy}):
            output = prepare.render(BASE + "/")
        self.assertEqual(set(output), {
            "claude-vps.jsonc",
            "plugins/claude-vps-windows.js",
            "plugins/claude-vps-limits/index.js",
            "plugins/claude-vps-limits/init.js",
            "plugins/claude-vps-limits/plugin.toml",
        })
        for content in output.values():
            self.assertNotIn(dummy, content)
            self.assertNotIn(prepare.SAMPLE, content)
        self.assertIn(BASE + "/usage", output["plugins/claude-vps-limits/index.js"])
        self.assertIn(BASE + "/chat/completions", output["plugins/claude-vps-windows.js"])
        self.assertNotIn("CLAUDE_VPS_API_KEY", output["plugins/claude-vps-limits/init.js"])
        manifest = tomllib.loads(output["plugins/claude-vps-limits/plugin.toml"])
        self.assertEqual(manifest["id"], "claude-vps-limits")
        self.assertEqual(manifest["name"], "VPS Model Bridge · Остаток лимитов")
        self.assertEqual(manifest["capabilities"], ["server-rpc"])
        self.assertEqual(manifest["entry"], "init.js")

    def test_provider_and_variants(self):
        config = json.loads(prepare.render(BASE)["claude-vps.jsonc"])
        self.assertEqual(list(config), ["providers"])
        self.assertEqual(list(config["providers"]), ["claude-vps"])
        provider = config["providers"]["claude-vps"]
        self.assertEqual(provider["name"], "VPS Model Bridge")
        self.assertEqual(provider["settings"], {"baseURL": BASE})
        self.assertEqual(provider["env"], ["CLAUDE_VPS_API_KEY"])
        self.assertEqual(set(provider["models"]), {"sonnet", "opus", "haiku"})
        for model in provider["models"].values():
            self.assertEqual(model["capabilities"]["input"], ["text", "image", "pdf"])
            self.assertEqual(model["capabilities"]["output"], ["text"])
            self.assertTrue(model["capabilities"]["tools"])
            self.assertEqual(model["variants"], [
                {"id": value, "body": {"reasoning_effort": value}}
                for value in ("low", "medium", "high", "xhigh", "max")
            ])

    def test_invalid_destinations(self):
        for url in (None, "", prepare.SAMPLE, "http://host/v1", "https://user@host/v1",
                    BASE + "?token", BASE + "#other", BASE + "/chat/completions",
                    "https://host/../v1", "https://host:99999/v1", 'https://host/"/v1'):
            with self.subTest(url=url), self.assertRaises(prepare.GatewayError):
                prepare.render(url)

    def test_second_run_preserves_previous_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name in prepare.FILES:
                dest = root / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes((prepare.ROOT / name).read_bytes())
            with patch.object(prepare, "ROOT", root):
                first = prepare.build("https://Gateway.test:443/v1")
                second = prepare.build(BASE)
                self.assertNotEqual(first, second)
                self.assertEqual(first.parent, root / ".local")
                self.assertIn("https://gateway.test/v1", (first / "claude-vps.jsonc").read_text())
                self.assertIn(BASE, (second / "claude-vps.jsonc").read_text())


if __name__ == "__main__":
    unittest.main()
