"""Offline checks for the generated OpenCode profile fragment and its two plugins."""
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "opencode"))
import prepare
import update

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


class UpdateTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        root = Path(work.name).resolve()
        self.plugins = root / "profile" / "plugins"
        self.source = root / "source"
        for name in prepare.FILES:
            target = self.source / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((prepare.ROOT / name).read_bytes())
        self.enterContext(patch.object(prepare, "ROOT", self.source))
        self.bundle = prepare.render(BASE)
        for name, data in self.bundle.items():
            if name.startswith("plugins/"):
                path = self.plugins.parent / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data.encode())
        self.auth = self.plugins / "claude-vps-windows.js"
        self.limits = self.plugins / "claude-vps-limits"
        self.index = self.limits / "index.js"
        self.init = self.limits / "init.js"
        self.manifest = self.limits / "plugin.toml"
        self.local = self.source / ".local"

    def previous(self):
        for path in (self.auth, self.index, self.init, self.manifest):
            old = path.read_text(encoding="utf-8").replace("VPS Model Bridge", "Claude VPS")
            if path == self.manifest:
                old = old.replace("1.0.6", "1.0.5").replace("лимитов Claude за", "за")
                old = old.replace("выбором модели.", "выбором модели Claude VPS.")
            elif path == self.init:
                old = (old.replace("Ключ шлюза должен содержать минимум", "Для ключа Claude VPS нужны минимум")
                       .replace("Ключ шлюза не найден", "Ключ Claude VPS не найден")
                       .replace("Проверьте ключ шлюза", "Проверьте ключ Claude VPS")
                       .replace("Остаток лимитов Claude за", "Остаток Claude VPS за")
                       .replace('Остаток лимитов Claude"', 'Остаток лимитов Claude VPS"')
                       .replace("Лимиты Claude", "Лимиты Claude VPS"))
            path.write_bytes(old.replace("\n", "\r\n").encode("utf-8-sig"))

    def test_check_backup_update_and_repeat(self):
        self.previous()
        config = self.plugins.parent / "opencode.jsonc"
        config.write_bytes(b"keep this custom file")
        extra = self.limits / "notes.txt"
        extra.write_bytes(b"custom notes")
        originals = {p.relative_to(self.plugins).as_posix(): p.read_bytes()
                     for p in (self.auth, self.index, self.init, self.manifest)}
        self.assertEqual(set(update.plan(self.plugins, BASE)), set(originals))
        self.assertFalse(self.local.exists())
        backup = update.apply(self.plugins, "https://GATEWAY.test:8443/api/v1/")
        self.assertEqual(backup.parent, self.local)
        for name, raw in originals.items():
            self.assertEqual((backup / name).read_bytes(), raw)
            self.assertEqual((self.plugins / name).read_bytes(), self.bundle["plugins/" + name].encode())
        self.assertIsNone(update.apply(self.plugins, BASE))
        self.assertEqual(list(self.local.iterdir()), [backup])
        self.assertEqual(config.read_bytes(), b"keep this custom file")
        self.assertEqual(extra.read_bytes(), b"custom notes")

    def test_custom_plugin_or_different_gateway_stops_before_writing(self):
        self.previous()
        original = self.auth.read_bytes()
        with self.assertRaises(ValueError):
            update.apply(self.plugins, "https://other.test/v1")
        self.manifest.write_bytes(b"edited")
        with self.assertRaises(ValueError):
            update.apply(self.plugins, BASE)
        self.assertEqual(self.auth.read_bytes(), original)
        self.assertEqual(self.manifest.read_bytes(), b"edited")
        self.assertFalse(self.local.exists())

    def test_single_install_and_incomplete_directory(self):
        self.previous()
        self.auth.unlink()
        self.assertIsNotNone(update.apply(self.plugins, BASE))
        self.assertFalse(self.auth.exists())
        self.index.unlink()
        with self.assertRaises(OSError):
            update.apply(self.plugins, BASE)
        self.limits.rename(self.plugins.parent / "disabled")
        with self.assertRaises(ValueError):
            update.apply(self.plugins, BASE)

    def test_refuse_linked_target(self):
        try:
            os.link(self.index, self.plugins.parent / "alias")
        except OSError:
            self.skipTest("Hard links unavailable")
        with self.assertRaises(ValueError):
            update.apply(self.plugins, BASE)

    def test_cli_with_redirected_output_and_unicode_path(self):
        self.previous()
        folder = self.source.parent / "Обновление 电脑" / "opencode"
        folder.mkdir(parents=True)
        for name in prepare.FILES:
            dest = folder / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes((self.source / name).read_bytes())
        for script in ("prepare.py", "update.py", "../desktop/gateway.py"):
            src = Path(prepare.__file__).parent / script
            dest = folder / script
            dest.parent.mkdir(exist_ok=True)
            dest.write_bytes(src.read_bytes())

        def cli(script, *args):
            return subprocess.run([sys.executable, "-I", "-B", str(folder / script), "--url", BASE, *args],
                                  cwd=folder, capture_output=True, timeout=15, encoding="utf-8")

        bundle = cli("prepare.py")
        self.assertEqual(bundle.returncode, 0, bundle.stderr)
        self.assertEqual(Path(bundle.stdout.strip()).parent, folder / ".local")
        args = ["--plugins", str(self.plugins)]
        self.assertEqual(cli("update.py", *args).returncode, 1)
        originals = {p: p.read_bytes() for p in self.plugins.rglob("*") if p.is_file()}
        for flag in ("--a", "--app", "--appl"):
            self.assertEqual(cli("update.py", *args, flag).returncode, 2)
            self.assertEqual({p: p.read_bytes() for p in originals}, originals)
            self.assertFalse(list((folder / ".local").glob("previous-*")))
        result = cli("update.py", *args, "--apply")
        self.assertEqual(result.returncode, 0, result.stderr)
        backup = Path(result.stdout.strip().removeprefix("Updated. Backup: "))
        self.assertEqual(backup.parent, folder / ".local")
        self.assertEqual(len([p for p in backup.rglob("*") if p.is_file()]), 4)
        self.assertEqual(cli("update.py", *args).returncode, 0)
        self.auth.write_bytes(b"edited")
        self.assertEqual(cli("update.py", *args).returncode, 2)

    def test_only_one_writer_per_plugin_directory(self):
        self.previous()
        updating = update.replace
        checks = []

        def overlap(path, before, after):
            if path == self.index:
                # A second updater cannot start on the intermediate version.
                with self.assertRaises((ValueError, OSError)):
                    update.apply(self.plugins, BASE)
                checks.append(path)
            updating(path, before, after)

        with patch.object(update, "replace", side_effect=overlap):
            backup = update.apply(self.plugins, BASE)
        self.assertEqual(checks, [self.index])
        self.assertEqual(list(self.local.iterdir()), [backup])
        self.assertIsNone(update.apply(self.plugins, BASE))
        self.assertFalse(list(self.plugins.glob("*.lock")))

    def test_ctrl_c_before_and_after_rename(self):
        self.previous()
        original = {p: p.read_bytes() for p in self.plugins.rglob("*") if p.is_file()}
        replace = update.replace
        for after_rename in (False, True):
            def interrupt(path, before, after):
                if path == self.index and before == original[path]:
                    if after_rename:
                        replace(path, before, after)
                    raise KeyboardInterrupt
                replace(path, before, after)

            with self.subTest(after_rename=after_rename), patch.object(update, "replace", side_effect=interrupt):
                with self.assertRaisesRegex(ValueError, "Update stopped"):
                    update.apply(self.plugins, BASE)
                self.assertEqual({p: p.read_bytes() for p in original}, original)
                self.assertFalse(list(self.plugins.rglob("*.tmp")))

    def test_component_removed_before_verification(self):
        self.previous()
        originals = {p: p.read_bytes() for p in (self.index, self.init, self.manifest)}
        auth = self.auth.read_bytes()
        replace = update.replace

        def remove_component(path, before, after):
            replace(path, before, after)
            if path == self.manifest and before == originals[path]:
                self.auth.rename(self.plugins.parent / "moved")

        with patch.object(update, "replace", side_effect=remove_component):
            with self.assertRaisesRegex(ValueError, "claude-vps-windows.js"):
                update.apply(self.plugins, BASE)
        self.assertFalse(self.auth.exists())
        self.assertEqual({p: p.read_bytes() for p in originals}, originals)
        backup, = self.local.iterdir()
        self.assertEqual((backup / self.auth.name).read_bytes(), auth)

    def test_read_only_file_stops_update(self):
        self.previous()
        installed = {p: p.read_bytes() for p in self.plugins.rglob("*") if p.is_file()}
        self.manifest.chmod(0o444)
        try:
            with self.assertRaises((ValueError, PermissionError)):
                update.apply(self.plugins, BASE)
            self.assertEqual({p: p.read_bytes() for p in installed}, installed)
            self.assertFalse(list(self.plugins.rglob(".vps-update-*")))
        finally:
            self.manifest.chmod(0o644)

    def test_manual_edit_just_before_rename_is_preserved(self):
        self.previous()
        original = self.auth.read_bytes()
        rename = Path.rename
        edited = b"saved in another program"

        def edit(path, dest):
            if path == self.index:
                path.write_bytes(edited)
            return rename(path, dest)

        with patch.object(Path, "rename", edit), self.assertRaises(ValueError):
            update.apply(self.plugins, BASE)
        self.assertEqual(self.auth.read_bytes(), original)
        self.assertEqual(self.index.read_bytes(), edited)
        self.assertFalse(list(self.plugins.rglob(".vps-update-*")))

    def test_another_writer_creating_a_file_during_publish_wins(self):
        self.previous()
        original = self.auth.read_bytes()
        publish = update.publish

        def create(source, dest):
            if dest == self.index and source.name == "incoming":
                dest.write_bytes(b"saved while publishing")
            publish(source, dest)

        with patch.object(update, "publish", side_effect=create), self.assertRaises(ValueError):
            update.apply(self.plugins, BASE)
        self.assertEqual(self.index.read_bytes(), b"saved while publishing")
        self.assertEqual(self.auth.read_bytes(), original)
        self.assertFalse(list(self.plugins.rglob(".vps-update-*")))

    def test_interrupted_update_and_concurrent_edit(self):
        self.previous()
        original = self.auth.read_bytes()
        replace = update.replace

        def edit(path, before, after):
            if path == self.index:
                path.write_bytes(b"local edit")
            replace(path, before, after)

        with patch.object(update, "replace", side_effect=edit), self.assertRaises(ValueError):
            update.apply(self.plugins, BASE)
        self.assertEqual(self.auth.read_bytes(), original)
        self.assertEqual(self.index.read_bytes(), b"local edit")
        self.assertFalse(list(self.plugins.rglob("*.tmp")))


if __name__ == "__main__":
    unittest.main()
