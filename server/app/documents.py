"""Validate inline files, then expand them in one bounded subprocess per request."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import defusedxml

from app.errors import OpenAIError

MAX_FILES = 8
MAX_SIZE = 8_000_000
OFFICE = "application/vnd.openxmlformats-officedocument."
MIME = {
    "pdf": "application/pdf",
    "docx": OFFICE + "wordprocessingml.document",
    "xlsx": OFFICE + "spreadsheetml.sheet",
    "pptx": OFFICE + "presentationml.presentation",
    "txt": "text/plain", "md": "text/markdown", "csv": "text/csv", "tsv": "text/tab-separated-values",
    "json": "application/json", "xml": "application/xml", "sql": "application/sql",
    "yaml": "application/yaml", "yml": "application/yaml", "js": "application/javascript",
    "ts": "application/typescript", "py": "text/x-python", "html": "text/html", "css": "text/css",
}
TEXT = frozenset("txt md csv tsv json xml log yaml yml ini sql py js ts css html bsl".split())


def invalid():
    return OpenAIError("Expected an inline PDF, DOCX, XLSX, PPTX or text file", code="invalid_file")


def too_large():
    return OpenAIError("Document limit exceeded", code="file_too_large", status_code=413)


def file_part(value):
    if not isinstance(value, dict) or set(value) - {"filename", "file_data"}:
        raise invalid()
    name, data = value.get("filename"), value.get("file_data")
    if not isinstance(data, str) or not data:
        raise invalid()
    mime = None
    if data[:5].lower() == "data:":
        label, _, data = data.partition(",")
        if len(label) > 160 or not label.lower().endswith(";base64"):
            raise invalid()
        mime = label[5:-7].lower()
        if mime.endswith(";charset=utf-8"):
            mime = mime[:-14]
        if name is None:
            ext = next((e for e, v in MIME.items() if v == mime), None)
            if ext:
                name = "document." + ext
    if not isinstance(name, str) or not re.fullmatch(r'[^/\\:\x00-\x1f\x7f]{1,200}', name):
        raise invalid()
    stem, _, ext = name.rpartition(".")
    ext = ext.lower()
    if not stem or (ext not in MIME and ext not in TEXT):
        raise invalid()
    if mime not in (None, "application/octet-stream", MIME.get(ext)):
        if ext not in TEXT or not (mime.startswith("text/") or mime in (
                "application/javascript", "application/yaml", "application/x-yaml", "application/x-sql")):
            raise invalid()
    if len(data) > 4 * ((MAX_SIZE + 2) // 3):
        raise too_large()
    return {"type": "file", "filename": name, "ext": ext, "data": data}


def expand(files):
    if not files:
        return []
    if len(files) > MAX_FILES:
        raise too_large()
    fingerprints = []
    total = 0
    for part in files:
        try:
            raw = base64.b64decode(part["data"], validate=True)
        except ValueError:
            raise invalid() from None
        total += len(raw)
        if total > MAX_SIZE:
            raise too_large()
        if not raw or base64.b64encode(raw).decode() != part["data"]:
            raise invalid()
        fingerprints.append(hashlib.sha256(raw).hexdigest())
        del raw

    worker = Path(__file__).with_name("convert.py").resolve()
    # Resolve the dependency directory from a trusted installed module. Never
    # pass the caller's import paths, service keys or home directory through.
    packages = Path(defusedxml.__file__).resolve().parents[1]
    command = [sys.executable, "-I", "-B", "-c",
               "import sys,runpy;sys.path.insert(0,sys.argv[1]);runpy.run_path(sys.argv[2],run_name='__main__')",
               str(packages), str(worker)]
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR") if k in os.environ}
    payload = json.dumps([(p["ext"], p["data"]) for p in files]).encode()
    try:
        process = subprocess.run(command, input=payload, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, env=env, cwd=worker.parent, timeout=12)
    except subprocess.TimeoutExpired:
        raise too_large() from None
    except OSError:
        raise OpenAIError("Document worker unavailable", status_code=503, code="file_processor_error") from None
    if process.returncode in (3, -9, -24):
        raise too_large()
    if process.returncode:
        raise invalid()
    try:
        outputs = json.loads(process.stdout)
        return [[{"type": "document", "filename": part["filename"], "sha256": fingerprint,
                  "text": text, "image_count": len(images)}, *images]
                for part, fingerprint, (text, images) in zip(files, fingerprints, outputs, strict=True)]
    except (ValueError, TypeError):
        raise invalid() from None
