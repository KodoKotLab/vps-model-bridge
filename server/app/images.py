"""Inline images only. Keep binary data out of prompts, paths and diagnostics."""
import base64
import io
import warnings

import anyio
from PIL import Image

from app.errors import OpenAIError

FORMATS = {"image/png": "PNG", "image/jpeg": "JPEG", "image/webp": "WEBP"}
MAX_IMAGES = 20
MAX_BYTES = 5_000_000
MAX_SIDE = 8000
MAX_PIXELS = 12_000_000
MAX_TOTAL_PIXELS = 36_000_000


def invalid():
    return OpenAIError("Expected an inline PNG, JPEG or WebP image", code="invalid_image")


def too_large():
    return OpenAIError("Image limit exceeded", code="image_too_large", status_code=413)


def image_part(url, detail=None):
    if not isinstance(url, str) or detail not in (None, "auto", "low", "high", "original"):
        raise invalid()
    prefix, _, data = url.partition(",")
    if len(prefix) > 24 or not data:
        raise invalid()
    mime = next((t for t in FORMATS if prefix.lower() == f"data:{t};base64"), None)
    if mime is None:
        raise invalid()
    if len(data) > 4 * ((MAX_BYTES + 2) // 3):
        raise too_large()
    return {"type": "image", "source": {"type": "base64", "media_type": mime, "data": data}}


def chat_parts(parts):
    """Keep the text-only representation stable for existing transcripts."""
    if not isinstance(parts, list):
        return parts
    values = []
    for part in parts:
        if not isinstance(part, dict):
            raise ValueError("Invalid content")
        if part.get("type") == "text" and isinstance(part.get("text"), str):
            values.append({"type": "text", "text": part["text"]})
        elif part.get("type") == "image_url":
            image = part.get("image_url")
            if not isinstance(image, dict) or set(image) - {"url", "detail"}:
                raise invalid()
            values.append(image_part(image.get("url"), image.get("detail")))
        else:
            raise ValueError("Unsupported content part")
    if all(v["type"] == "text" for v in values):
        return "\n".join(v["text"] for v in values)
    return values


def _check(source, remaining):
    data = source["data"]
    try:
        raw = base64.b64decode(data, validate=True)
    except ValueError:
        raise invalid() from None
    if len(raw) > MAX_BYTES:
        raise too_large()
    if not raw or base64.b64encode(raw).decode("ascii") != data:
        raise invalid()
    fmt = FORMATS[source["media_type"]]
    if fmt == "PNG" and not raw.endswith(b"\0\0\0\0IEND\xaeB\x60\x82"):
        raise invalid()
    if fmt == "JPEG" and not raw.endswith(b"\xff\xd9"):
        raise invalid()
    if fmt == "WEBP" and int.from_bytes(raw[4:8], "little") + 8 != len(raw):
        raise invalid()
    # Restrict decoder selection before opening, then verify the container and
    # force a full decode. A matching file signature alone is not sufficient.
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw), formats=[fmt]) as im:
                pixels = im.width * im.height
                if max(im.size) > MAX_SIDE or pixels > min(remaining, MAX_PIXELS):
                    raise too_large()
                if im.format != fmt or getattr(im, "n_frames", 1) != 1:
                    raise invalid()
                im.verify()
            with Image.open(io.BytesIO(raw), formats=[fmt]) as im:
                im.load()
    except OpenAIError:
        raise
    except (Image.DecompressionBombWarning, Image.DecompressionBombError):
        raise too_large() from None
    except Exception:
        # Decoders may include file contents in their diagnostics.
        raise invalid() from None
    return pixels


def _validate(sources):
    remaining = MAX_TOTAL_PIXELS
    for source in sources:
        remaining -= _check(source, remaining)


async def validate_images(req, limiter):
    sources = [part["source"] for row in req.messages if isinstance(row.content, list)
               for part in row.content if part["type"] == "image"]
    if len(sources) > MAX_IMAGES:
        raise too_large()
    if sources:
        # Avoid blocking the ASGI loop or decoding several large frames at once.
        async with limiter:
            await anyio.to_thread.run_sync(_validate, sources)
