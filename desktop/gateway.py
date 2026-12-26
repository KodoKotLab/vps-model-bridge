"""Network boundary shared by the Windows launcher and the quota meter."""
from decimal import Decimal
import http.client
import json
import os
import re
from urllib.parse import urlsplit

KEY_VAR = "CLAUDE_VPS_API_KEY"
MIN_KEY_LENGTH = 32
URL_VAR = "CLAUDE_VPS_URL"
SAMPLE = "https://gateway.example.invalid/api/v1"
CATALOG = "/codex/models"
USAGE = "/usage"


class GatewayError(Exception):
    """Only non-sensitive descriptions may be shown to the user."""


def endpoint(value):
    """Use only the explicitly configured HTTPS origin. Never read it from a project."""
    error = GatewayError("Set CLAUDE_VPS_URL to your HTTPS gateway base URL ending in /v1.")
    if not value or not re.fullmatch(r"https://[A-Za-z0-9.-]+(?::\d{1,5})?(?:/[A-Za-z0-9_-]+)*/v1/?", value, re.ASCII):
        raise error
    parts = urlsplit(value)
    try:
        port = parts.port
    except ValueError:
        raise error from None
    host = parts.hostname
    if (not host or port == 0 or len(host) > 253
            or host.endswith(".invalid") or host == "invalid"
            or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                   for label in host.split("."))):
        raise error
    return value.rstrip("/")


def validate_key(key):
    if (not isinstance(key, str) or len(key) < MIN_KEY_LENGTH
            or not key.isascii() or not key.isprintable() or " " in key):
        raise GatewayError(f"Enter a gateway key or set {KEY_VAR}. Use at least {MIN_KEY_LENGTH} "
                           "printable ASCII characters without spaces or a Bearer prefix.")
    return key


def fetch(base, key, route):
    limit = {CATALOG: 1_048_576, USAGE: 65_536}[route]
    url = urlsplit(endpoint(base))
    key = validate_key(key)
    conn = http.client.HTTPSConnection(url.hostname, port=url.port, timeout=10)
    try:
        conn.request("GET", url.path + route, headers={
            "Authorization": "Bearer " + key,
            "Accept": "application/json", "Cache-Control": "no-cache",
        })
        response = conn.getresponse()
        if response.status != 200:  # Includes redirects. Never forward a key to another origin.
            raise GatewayError(f"HTTP {response.status}")
        body = response.read(limit + 1)
        if len(body) > limit:
            raise GatewayError("Gateway response is too large.")
        return json.loads(body, parse_float=Decimal)
    finally:
        conn.close()


def read_snapshot():
    return fetch(os.environ.get(URL_VAR), os.environ.get(KEY_VAR), USAGE)


def supported(catalog, model, effort):
    if model not in ("sonnet", "opus", "haiku", "fable"):
        return False
    if not isinstance(catalog, dict) or not isinstance(catalog.get("models"), list):
        return False
    for entry in catalog["models"]:
        if (not isinstance(entry, dict) or entry.get("slug") != model
                or entry.get("visibility") != "list" or entry.get("supported_in_api") is not True):
            continue
        levels = entry.get("supported_reasoning_levels")
        if not isinstance(levels, list):
            return False
        if not levels:
            return effort in (None, "none")
        return effort in ("low", "medium", "high", "xhigh", "max") and any(
            isinstance(level, dict) and level.get("effort") == effort for level in levels
        )
    return False
