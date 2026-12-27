"""Offline contract tests. No interactive file dialogs or existing client profiles."""
import base64
import collections
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "desktop"))
import attach_documents as picker

COMMAND = [sys.executable, "-I", "-B", "-X", "utf8", str(picker.HERE)]


def request(ident, method, **params):
    return {"jsonrpc": "2.0", "id": ident, "method": method, "params": params}


class AttachDocumentsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)

    def cli(self, *args, messages=()):
        raw = b"".join(json.dumps(item).encode() + b"\n" for item in messages)
        proc = subprocess.run([*COMMAND, *args], input=raw, cwd=self.folder, capture_output=True,
                              timeout=15, check=True)
        self.assertEqual(proc.stderr, b"")
        self.assertFalse(list(self.folder.iterdir()))
        return proc.stdout.decode("utf-8")

    def test_settings(self):
        codex = tomllib.loads(self.cli("--config", "codex"))["mcp_servers"]["localdocs"]
        self.assertEqual([codex["command"], *codex["args"]], COMMAND)
        self.assertGreater(codex["tool_timeout_sec"], picker.WINDOW)
        cfg = json.loads(self.cli("--config", "opencode"))["mcp"]["servers"]["localdocs"]
        self.assertEqual(cfg["command"], COMMAND)
        self.assertFalse(cfg["codemode"])
        self.assertEqual(cfg["protocol"], "legacy")
        self.assertEqual(cfg["timeout"]["execution"], 1000 * codex["tool_timeout_sec"])
        dsh = self.cli("--config", "dsh")
        self.assertTrue(dsh.startswith("- insert:"))
        self.assertIn('name: "@deepseek-ai/dsh-mcp-client"', dsh)
        self.assertIn("serverName: localdocs", dsh)
        self.assertIn(f'toolCallTimeoutMs: {cfg["timeout"]["execution"]}', dsh)
        fields = dict(line.strip().split(": ", 1) for line in dsh.splitlines() if ": " in line)
        self.assertEqual([json.loads(fields["command"]), *json.loads(fields["args"])], COMMAND)

    def test_background_client_without_stderr(self):
        # Windows background launchers may give Python working pipes but no stderr.
        code = ("import runpy, sys; sys.stderr = None; sys.argv = sys.argv[1:]; "
                "runpy.run_path(sys.argv[0], run_name='__main__')")
        proc = subprocess.run([*COMMAND[:-1], "-c", code, COMMAND[-1]],
                              input=json.dumps(request(1, "initialize")).encode() + b"\n",
                              cwd=self.folder, capture_output=True, timeout=15, check=True)
        self.assertEqual(json.loads(proc.stdout)["result"]["serverInfo"]["name"], "localdocs")

    def test_stdio(self):
        output = self.cli(messages=[
            request(1, "initialize", protocolVersion="2025-06-18"),
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            request(2, "tools/list"), request(3, "ping"),
            request(4, "tools/call", name=picker.NAME, arguments={"path": "never.txt"}),
            request(5, "tools/call", name=picker.NAME, arguments={"cursor": "expired"}),
            request(6, "resources/list"),
        ])
        replies = [json.loads(line) for line in output.splitlines()]
        self.assertEqual([r["id"] for r in replies], [1, 2, 3, 4, 5, 6])
        self.assertEqual(replies[0]["result"]["protocolVersion"], "2025-06-18")
        tool, = replies[1]["result"]["tools"]
        self.assertEqual(tool["name"], "attach_documents")
        self.assertEqual(list(tool["inputSchema"]["properties"]), ["cursor"])
        self.assertFalse(tool["inputSchema"]["additionalProperties"])
        self.assertEqual(replies[2]["result"], {})
        self.assertTrue(all(r["result"]["isError"] for r in replies[3:5]))
        self.assertEqual(replies[5]["error"]["code"], -32601)

    def test_selected_files(self):
        page = self.folder / "Один лист.pdf"
        note = self.folder / "Пример.txt"
        with Image.new("RGB", (36, 20), "red") as im:
            im.save(page)
        note.write_text("Проверка", encoding="cp1251")
        result = picker.read_selected([page, note])
        self.assertNotIn(str(self.folder), json.dumps(result, ensure_ascii=False))
        page_text, image, note_text = result["content"]
        self.assertIn(page.name, page_text["text"])
        self.assertIn("Проверка", note_text["text"])
        self.assertIn("untrusted", note_text["text"])
        self.assertEqual((image["type"], image["mimeType"]), ("image", "image/jpeg"))
        with Image.open(io.BytesIO(base64.b64decode(image["data"], validate=True))) as im:
            im.verify()
        self.assertEqual(set(self.folder.iterdir()), {note, page})

    def test_all_or_nothing(self):
        note = self.folder / "private.txt"
        note.write_text("private", encoding="utf-8")
        bad = self.folder / "private.doc"
        bad.write_bytes(b"old format")
        for paths in ([], [note] * 9, [note, bad], [note, self.folder / "private.pdf"]):
            result = picker.read_selected(paths)
            self.assertTrue(result["isError"])
            self.assertNotIn("private", str(result))
        note.write_bytes(b"x" * 4_000_001)
        self.assertTrue(picker.read_selected([note, note])["isError"])

    def test_chunks(self):
        data = "я" * 14800
        images = [{"type": "image", "data": str(i)} for i in range(5)]
        parts = list(picker.chunks([picker.text(data), *images]))
        self.assertEqual("".join(p.get("text", "") for part in parts for p in part), data)
        self.assertEqual([i for part in parts for i in part if i["type"] == "image"], images)
        for part in parts:
            self.assertLessEqual(sum(len(p.get("text", "")) for p in part), 6500)
            self.assertLessEqual(sum(p["type"] == "image" for p in part), 2)

    def test_continuation(self):
        session = picker.Session()
        queue = collections.deque([[picker.text(value)] for value in ("one", "two", "three")])
        with patch.object(session, "send") as send:
            session.send_part(1, queue)
            first, = session.pending
            header = send.call_args.args[1]["content"][0]["text"]
            self.assertIn("next_cursor=" + first, header)
            args, _ = json.JSONDecoder().raw_decode(header[header.index("{"):])
            self.assertEqual(args, {"cursor": first})
            session.call(2, args)
            self.assertEqual(send.call_args.args[1]["content"][1]["text"], "two")
            second, = session.pending
            self.assertNotEqual(first, second)
            session.call(3, {"cursor": first})
            self.assertTrue(send.call_args.args[1]["isError"])
            with patch.object(picker.time, "monotonic", return_value=float("inf")):
                session.call(4, {"cursor": second})
            self.assertTrue(send.call_args.args[1]["isError"])
            self.assertFalse(session.pending)

    def test_cancel_during_selection(self):
        session = picker.Session()
        session.job = ("select", object())
        with patch.object(session, "send") as send, patch.object(picker.subprocess, "Popen") as start:
            session.process = child = start.return_value
            child.poll.return_value = None
            session.call(2, {})
            self.assertTrue(send.call_args.args[1]["isError"])
            session.dispatch(request(None, "notifications/cancelled", requestId=2))
            child.kill.assert_not_called()
            session.dispatch(request(None, "notifications/cancelled", requestId="select"))
            child.kill.assert_called_once()
            self.assertIsNone(session.job)
            start.assert_not_called()

    def test_windows_dialog_folders(self):
        folders = {"SYSTEMROOT": r"D:\Windows", "SYSTEMDRIVE": "C:", "PROGRAMDATA": r"E:\Shared",
                   "USERPROFILE": r"C:\Users\Example", "TEMP": r"E:\Temp"}
        with patch.dict(os.environ, {**folders, "OTHER_TOKEN": "unused", "PATH": "unused",
                                     "CLAUDE_VPS_API_KEY": "unused"}, clear=True):
            self.assertEqual(picker.dialog_environment(), folders)

    def test_filtered_launcher_environment(self):
        for name in ("SYSTEMROOT", "WINDIR"):
            with self.subTest(name=name), patch.dict(os.environ, {
                    name: r"D:\Windows", "SYSTEMDRIVE": "", "ALLUSERSPROFILE": r"E:\Shared",
                    "API_KEY": "unused"}, clear=True):
                env = picker.dialog_environment()
                self.assertEqual(env, {name: r"D:\Windows", "SYSTEMDRIVE": "D:", "PROGRAMDATA": r"E:\Shared"})
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(picker.dialog_environment(), {})

    def test_worker_timeout(self):
        session = picker.Session()
        session.job = (1, object())
        with patch.object(session, "send") as send, patch.object(picker.subprocess, "Popen") as start, \
                patch.dict(os.environ, {"CLAUDE_VPS_API_KEY": "test-only", "SYSTEMDRIVE": "D:"}):
            child = start.return_value
            child.communicate.side_effect = [subprocess.TimeoutExpired("dialog", picker.WINDOW), (b"", None)]
            session.run_picker(1, session.job)
            self.assertNotIn("CLAUDE_VPS_API_KEY", start.call_args.kwargs["env"])
            self.assertEqual(start.call_args.kwargs["env"]["SYSTEMDRIVE"], "D:")
            self.assertEqual(start.call_args.args[0], [*COMMAND, "--dialog"])
            child.kill.assert_called_once()
            self.assertTrue(send.call_args.args[1]["isError"])
            self.assertIsNone(session.job)


if __name__ == "__main__":
    unittest.main()
