"""Offline unit tests. Do not start Desktop, read an account or contact a gateway."""
from contextlib import closing
from decimal import Decimal
import getpass
import io
import json
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "desktop"))
import gateway
import launch_desktop as launcher

BASE = "https://gateway.test:8443/api/v1"
CATALOG = {"models": [{"slug": "sonnet", "visibility": "list", "supported_in_api": True,
                       "supported_reasoning_levels": [{"effort": "high"}, {"effort": "max"}]}]}


class GatewayTests(unittest.TestCase):
    def test_explicit_origin(self):
        self.assertEqual(gateway.endpoint(BASE + "/"), BASE)
        for value in (None, "", gateway.SAMPLE, "http://host/v1", "https://user@host/v1",
                      BASE + "#frag", BASE + "?x", BASE + "\n", BASE + "/../v1",
                      "https://host:99999/v1", "https://host\\other/v1", "https://host/api"):
            with self.subTest(value=value), self.assertRaises(gateway.GatewayError):
                gateway.endpoint(value)

    def test_invalid_key(self):
        for key in ("", None, "x", "x" * 31, "\n", "two words", "a\r\nb", "🔑",
                    "x" * 32 + "\n", "x" * 32 + " ", "é" * 32):
            with self.assertRaises(gateway.GatewayError):
                gateway.validate_key(key)

    @patch("gateway.http.client.HTTPSConnection")
    def test_short_key_stops_before_request(self, https):
        key = secrets.token_urlsafe(24)
        self.assertEqual(len(key), 32)
        self.assertEqual(gateway.validate_key(key), key)
        with self.assertRaisesRegex(gateway.GatewayError, "32") as error:
            gateway.fetch(BASE, key[:31], gateway.CATALOG)
        self.assertNotIn(key[:31], str(error.exception))
        https.assert_not_called()

    def test_missing_key_without_console_stops_before_launch(self):
        with open(os.devnull, encoding="utf-8") as null, \
                patch.dict(os.environ, {gateway.URL_VAR: BASE}, clear=True), \
                patch("getpass.getpass", return_value="") as prompt, \
                patch.object(launcher, "app_alias") as alias, \
                patch.object(launcher, "environment") as environment:
            for stream in (null, None):
                with patch.object(sys, "stdin", stream), patch.object(sys, "__stdin__", stream):
                    with self.assertRaisesRegex(gateway.GatewayError, gateway.KEY_VAR):
                        launcher.start()
            prompt.assert_not_called()
            alias.assert_not_called()
            environment.assert_not_called()

    @unittest.skipUnless(sys.platform == "win32", "Windows command wrapper")
    def test_cmd_failure_does_not_wait_on_an_open_pipe(self):
        # A missing interpreter takes the same error path as a rejected key.
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "VPS Model Bridge.cmd"
            script.write_bytes((launcher.ROOT / script.name).read_bytes())
            root = os.environ["SystemRoot"]
            command = [str(Path(root) / "System32/cmd.exe"), "/d", "/c", script.name]
            with subprocess.Popen(command, cwd=tmp, env={"SystemRoot": root}, stdin=subprocess.PIPE,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as child:
                try:
                    self.assertEqual(child.wait(timeout=5), 1)
                finally:
                    child.stdin.close()

    @patch("launch_desktop.can_prompt", return_value=True)
    def test_interactive_launcher_keeps_hidden_input(self, can_prompt):
        key = secrets.token_urlsafe(24)
        with patch.dict(os.environ, {gateway.URL_VAR: BASE}, clear=True), \
                patch("getpass.getpass", return_value=key) as prompt, \
                patch.object(sys, "stdout"), \
                patch.object(launcher, "app_alias"), \
                patch.object(launcher, "environment", side_effect=gateway.GatewayError("stop")) as env:
            with self.assertRaisesRegex(gateway.GatewayError, "stop"):
                launcher.start()
        can_prompt.assert_called_once()
        prompt.assert_called_once()
        message = prompt.call_args.args[0]
        self.assertIn(BASE, message)
        self.assertLess(message.index(BASE), message.index("Gateway key"))
        self.assertNotIn(key, message)
        env.assert_called_once_with(launcher.STATE, BASE, key)

    def test_interactive_launcher_never_accepts_echoed_input(self):
        stream = io.StringIO(secrets.token_urlsafe(24) + "\n")
        with patch.dict(os.environ, {gateway.URL_VAR: BASE}, clear=True), \
                patch.object(sys, "stdin", stream), \
                patch.object(launcher, "can_prompt", return_value=True), \
                patch("getpass.getpass", getpass.fallback_getpass), \
                patch.object(launcher, "app_alias") as alias, \
                patch.object(launcher, "environment", side_effect=AssertionError):
            with self.assertRaisesRegex(gateway.GatewayError, gateway.KEY_VAR):
                launcher.start()
        alias.assert_not_called()
        self.assertEqual(stream.tell(), 0)

    def test_catalog(self):
        self.assertTrue(gateway.supported(CATALOG, "sonnet", "max"))
        self.assertFalse(gateway.supported(CATALOG, "sonnet", "low"))
        self.assertFalse(gateway.supported(CATALOG, "opus", "max"))
        self.assertFalse(gateway.supported({}, "sonnet", "high"))
        no_effort = {"models": [dict(CATALOG["models"][0], supported_reasoning_levels=[])]}
        self.assertTrue(gateway.supported(no_effort, "sonnet", "none"))
        self.assertFalse(gateway.supported(no_effort, "sonnet", "low"))

    @patch("gateway.http.client.HTTPSConnection")
    def test_get_only_configured_path(self, https):
        conn = https.return_value
        response = conn.getresponse.return_value
        response.status = 200
        response.read.return_value = json.dumps(CATALOG).encode()
        key = secrets.token_urlsafe(32)
        self.assertEqual(gateway.fetch(BASE, key, gateway.CATALOG), CATALOG)
        https.assert_called_once_with("gateway.test", port=8443, timeout=10)
        self.assertEqual(conn.request.call_args.args, ("GET", "/api/v1/codex/models"))
        self.assertTrue(conn.request.call_args.kwargs["headers"]["Authorization"].endswith(key))
        conn.close.assert_called_once()

    @patch("gateway.http.client.HTTPSConnection")
    def test_redirect_is_rejected(self, https):
        key = secrets.token_urlsafe(32)
        conn = https.return_value
        conn.getresponse.return_value.status = 302
        with self.assertRaisesRegex(gateway.GatewayError, "^HTTP 302$"):
            gateway.fetch(BASE, key, gateway.USAGE)
        self.assertEqual(conn.request.call_count, 1)
        conn.close.assert_called_once()

    @patch("gateway.http.client.HTTPSConnection")
    def test_bound_snapshot_size(self, https):
        response = https.return_value.getresponse.return_value
        response.status = 200
        response.read.return_value = b" " * 65537
        with self.assertRaises(gateway.GatewayError):
            gateway.fetch(BASE, secrets.token_urlsafe(32), gateway.USAGE)

    @patch("launch_desktop.fetch", return_value=CATALOG)
    def test_private_profile(self, fetch):
        key = secrets.token_urlsafe(32)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"CODEX_HOME": "foreign"}):
            state = Path(tmp).resolve() / ".local"
            env = launcher.environment(state, BASE, key)
            self.assertEqual(env["CODEX_HOME"], str(state / "profile"))
            self.assertEqual(env["CODEX_ELECTRON_USER_DATA_PATH"], str(state / "user-data"))
            self.assertEqual(os.environ["CODEX_HOME"], "foreign")
            self.assertTrue(env[gateway.KEY_VAR] == key)
            config = state / "profile/config.toml"
            text = config.read_text(encoding="utf-8")
            self.assertFalse(key in text)
            self.assertIn(BASE + gateway.CATALOG, text)
            self.assertIn('"max"', text)
            config.write_text(text.replace('effort = "high"', 'effort = "max"'), encoding="utf-8")
            launcher.environment(state, BASE, key)
            self.assertIn('effort = "max"', config.read_text(encoding="utf-8"))
            config.write_text(text.replace("gateway.test", "other.test"), encoding="utf-8")
            fetch.reset_mock()
            with self.assertRaises(gateway.GatewayError):
                launcher.environment(state, BASE, key)
            fetch.assert_not_called()

    @patch("launch_desktop.fetch", return_value=CATALOG)
    def test_shell_policy_checked_before_catalog_access(self, fetch):
        key = secrets.token_urlsafe(32)
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp).resolve()
            (state / "profile").mkdir()
            launcher.config(state, BASE)
            path = state / "profile/config.toml"
            prefix, marker, _ = path.read_text(encoding="utf-8").partition("[shell_environment_policy]")
            self.assertTrue(marker)
            section = marker + "\n"
            for policy in (
                "", section + 'exclude = false',
                section + 'exclude = []',
                section + 'exclude = "CLAUDE_VPS_API_KEY"',
                section + 'exclude = ["OTHER"]',
                section + 'exclude = ["CLAUDE_VPS_API_KEY", 1]',
                section + 'exclude = ["CLAUDE_VPS_API_KEY"]\nset = "invalid"',
                section + 'exclude = ["CLAUDE_VPS_API_KEY"]\nset.claude_vps_api_key = "override"',
                section + 'filters = ["CLAUDE_VPS_API_KEY"]',
                section + 'filters.CLAUDE_VPS_API_KEY = "include"',
                section + 'filters.CLAUDE_VPS_API_KEY = "exclude"\nfilters.claude_vps_api_key = "include"',
                section + 'filters.CLAUDE_VPS_API_KEY = "exclude"\nset.CLAUDE_VPS_API_KEY = "override"',
                section + 'filters.CLAUDE_VPS_API_KEY = "exclude"\ninclude_only = ["PATH"]',
                section + 'exclude = ["CLAUDE_VPS_API_KEY"]\nfilters.OTHER = "include"',
            ):
                with self.subTest(policy=policy):
                    path.write_text(prefix + policy, encoding="utf-8")
                    with self.assertRaisesRegex(gateway.GatewayError, "shell_environment_policy") as error:
                        launcher.environment(state, BASE, key)
                    self.assertNotIn(key, str(error.exception))
                    fetch.assert_not_called()
                    self.assertEqual(path.read_text(encoding="utf-8"), prefix + policy)

    def test_additional_shell_exclusions_are_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp).resolve()
            (state / "profile").mkdir()
            launcher.config(state, BASE)
            path = state / "profile/config.toml"
            prefix = path.read_text(encoding="utf-8").split("[shell_environment_policy]")[0]
            for policy in ('exclude = ["OTHER", "CLAUDE_VPS_API_KEY"]',
                           'filters.CLAUDE_VPS_API_KEY = "exclude"\nfilters.OTHER = "exclude"'):
                with self.subTest(policy=policy):
                    text = prefix + "[shell_environment_policy]\n" + policy + '\nset.LANG = "C"\n'
                    path.write_text(text, encoding="utf-8")
                    launcher.config(state, BASE)
                    self.assertEqual(path.read_text(encoding="utf-8"), text)


@unittest.skipUnless(sys.platform == "win32", "Windows quota meter")
class QuotaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import limits
        cls.meter = limits

    def test_replacement_at_same_path_with_identical_markers(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(self.meter, "PROFILE", Path(tmp)):
            path = Path(tmp) / "turn_metadata_1.sqlite"
            replacement = Path(tmp) / "new.sqlite"
            for db in (path, replacement):
                with closing(sqlite3.connect(db)) as conn:
                    conn.execute("CREATE TABLE turns (id INTEGER PRIMARY KEY, final_agent_ordinal INTEGER)")
                    conn.execute("INSERT INTO turns VALUES (1, 1)")
                    conn.commit()
            watcher = self.meter.Watcher()
            self.assertFalse(watcher.changed())
            stamp = path.stat().st_mtime_ns
            os.utime(replacement, ns=(stamp, stamp))
            self.assertNotEqual(path.stat().st_ino, replacement.stat().st_ino)
            self.assertEqual(self.meter.completed_turns(path), self.meter.completed_turns(replacement))
            replacement.replace(path)
            self.assertTrue(watcher.changed())
            self.assertFalse(watcher.changed())

    def test_locked_history_is_baselined_once_after_unlock(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(self.meter, "PROFILE", Path(tmp)):
            db = Path(tmp) / "turn_metadata_1.sqlite"
            watcher = self.meter.Watcher()
            with closing(sqlite3.connect(db)) as conn:
                conn.execute("CREATE TABLE turns (id INTEGER PRIMARY KEY, final_agent_ordinal INTEGER)")
                conn.execute("INSERT INTO turns VALUES (1, 1)")
                conn.commit()
                conn.execute("BEGIN EXCLUSIVE")
                self.assertFalse(watcher.changed())
                conn.rollback()
                self.assertFalse(watcher.changed())
                conn.execute("INSERT INTO turns VALUES (2, 1)")
                conn.commit()
            stamp = db.stat().st_mtime + 2
            os.utime(db, (stamp, stamp))
            self.assertTrue(watcher.changed())
            self.assertFalse(watcher.changed())

    def test_invalid_times_do_not_break_meter(self):
        self.assertEqual(self.meter.now_msk(1800000000), "15.01.2027 11:00:00")
        for value in (None, 0, -1, True, 253402289001, 10**40):
            self.assertEqual(self.meter.now_msk(value), self.meter.DASH)
        # Some Windows runtimes reject a timestamp inside the wire protocol range.
        with patch.object(self.meter.dt, "datetime") as clock:
            for error in (OSError, ValueError, OverflowError):
                clock.fromtimestamp.side_effect = error
                self.assertEqual(self.meter.now_msk(253402289000), self.meter.DASH)
                self.assertIsNone(self.meter.valid_ts(253402289000))

    def test_first_turn_in_new_database_and_existing_history(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(self.meter, "PROFILE", Path(tmp)):
            watcher = self.meter.Watcher()
            self.assertFalse(watcher.changed())
            db = Path(tmp) / "turn_metadata_1.sqlite"
            db.touch()
            before_table = self.meter.Watcher()
            self.assertFalse(before_table.changed())
            with closing(sqlite3.connect(db)) as conn:
                conn.execute("CREATE TABLE turns (id INTEGER PRIMARY KEY, final_agent_ordinal INTEGER)")
                conn.execute("INSERT INTO turns VALUES (1, 1)")
                conn.commit()
            self.assertTrue(before_table.changed())
            self.assertFalse(before_table.changed())
            self.assertTrue(watcher.changed())
            self.assertFalse(watcher.changed())
            existing = self.meter.Watcher()
            self.assertFalse(existing.changed())
            with closing(sqlite3.connect(db)) as conn:
                conn.execute("INSERT INTO turns VALUES (2, 1)")
                conn.commit()
            # Ensure distinct timestamps even on filesystems with coarse time resolution.
            stamp = db.stat().st_mtime + 2
            os.utime(db, (stamp, stamp))
            self.assertTrue(existing.changed())
            self.assertTrue(watcher.changed())
            self.assertFalse(watcher.changed())

    def test_new_database_without_completed_turn(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(self.meter, "PROFILE", Path(tmp)):
            watcher = self.meter.Watcher()
            self.assertFalse(watcher.changed())
            db = Path(tmp) / "turn_metadata_1.sqlite"
            with closing(sqlite3.connect(db)) as conn:
                conn.execute("CREATE TABLE turns (id INTEGER PRIMARY KEY, final_agent_ordinal INTEGER)")
                conn.execute("INSERT INTO turns VALUES (1, NULL)")
                conn.commit()
            self.assertFalse(watcher.changed())

    def test_new_database_while_old_history_remains(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(self.meter, "PROFILE", Path(tmp)):
            old = Path(tmp) / "turn_metadata_1.sqlite"
            new = Path(tmp) / "turn_metadata_2.sqlite"
            schema = "CREATE TABLE turns (id INTEGER PRIMARY KEY, final_agent_ordinal INTEGER)"
            with closing(sqlite3.connect(old)) as conn:
                conn.execute(schema)
                conn.execute("INSERT INTO turns VALUES (1, 1)")
                conn.commit()
            watcher = self.meter.Watcher()
            self.assertFalse(watcher.changed())
            with closing(sqlite3.connect(new)) as conn:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute(schema)
                # The first completed turn can have the same numeric marker as the older file.
                conn.execute("INSERT INTO turns VALUES (1, 1)")
                conn.commit()
                self.assertTrue(watcher.changed())
                self.assertFalse(watcher.changed())
                conn.execute("INSERT INTO turns VALUES (2, 1)")
                conn.commit()
                self.assertTrue(watcher.changed())
            self.assertFalse(watcher.changed())
            old.unlink()
            self.assertFalse(watcher.changed())

    def test_remaining(self):
        self.assertEqual(self.meter.QUOTA_TITLE, "Лимиты Claude")
        data = self.meter.normalize({"updated_at": 1000, "five_hour": {"used_percentage": 12.5},
                                    "seven_day": {"used_percentage": 85.09, "resets_at": 3000}})
        state, rows = self.meter.display_info(data, 1010)
        self.assertEqual(state, "")
        self.assertEqual([self.meter.percent(row[3]) for row in rows], ["87,5%", "14,91%"])
        self.assertEqual([row[-1] for row in rows], ["green", "red"])

    def test_stale_expired_and_missing(self):
        data = self.meter.normalize({"updated_at": 1000, "five_hour": {"used_percentage": 0, "resets_at": 1100}})
        self.assertEqual(self.meter.display_info(data, 1010)[1][0][3], Decimal("100"))
        state, rows = self.meter.display_info(data, 1950)
        self.assertTrue(state)
        self.assertEqual([row[3] for row in rows], [None, None])
        self.assertEqual(self.meter.percent(None), "—")

    def test_invalid_percentages(self):
        for value in (True, -1, 101, "20", None, Decimal("NaN")):
            data = self.meter.normalize({"five_hour": {"used_percentage": value}})
            self.assertIsNone(data["five_hour"][0])


if __name__ == "__main__":
    unittest.main()
