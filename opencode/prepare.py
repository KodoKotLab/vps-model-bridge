"""Render a portable OpenCode bundle without reading a key or touching the user profile."""
import argparse
import os
from pathlib import Path
import sys
import tempfile
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent / "desktop"))
from gateway import GatewayError, SAMPLE, URL_VAR, endpoint

# Keep this explicit. Never copy a profile, a previous build or a backup.
FILES = (
    "claude-vps.example.jsonc",
    "plugins/claude-vps-windows.js",
    "plugins/claude-vps-limits/index.js",
    "plugins/claude-vps-limits/init.js",
    "plugins/claude-vps-limits/plugin.toml",
)


def render(url):
    # Match the canonical origin used by the native Request.url comparison.
    parts = urlsplit(endpoint(url))
    port = "" if parts.port in (None, 443) else f":{parts.port}"
    base = f"https://{parts.hostname}{port}{parts.path}"
    result = {}
    for name in FILES:
        text = (ROOT / name).read_text(encoding="utf-8")
        if name in FILES[:3]:
            if text.count(SAMPLE) != 1:
                raise ValueError(f"Missing or ambiguous URL placeholder in {name}")
            text = text.replace(SAMPLE, base)
        result[name.replace(".example.jsonc", ".jsonc")] = text
    return result


def build(url):
    bundle = render(url)
    local = ROOT / ".local"
    if local.resolve() != local:
        raise ValueError("Refusing a linked output directory.")
    local.mkdir(mode=0o700, exist_ok=True)
    target = Path(tempfile.mkdtemp(prefix="opencode-", dir=local))
    for name, text in bundle.items():
        dest = target / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text, encoding="utf-8", newline="\n")
    return target


if __name__ == "__main__":
    # Captured Windows output can otherwise use a legacy code page for paths.
    if sys.stdout is not None:
        sys.stdout.reconfigure(encoding="utf-8")
    if sys.stderr is not None:
        sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=os.environ.get(URL_VAR),
                        help="Trusted HTTPS gateway base URL ending in /v1 (default CLAUDE_VPS_URL)")
    try:
        print(build(parser.parse_args().url))
    except GatewayError:
        parser.error("Provide your HTTPS gateway address ending in /v1 via --url or CLAUDE_VPS_URL.")
