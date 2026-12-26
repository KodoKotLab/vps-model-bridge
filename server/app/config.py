"""Read local policy once. No path, command or transport setting comes from HTTP."""
from dataclasses import dataclass, field
import os
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
MIN_KEY_LENGTH = 32
LEVELS = ("low", "medium", "high", "xhigh", "max")
ALIASES = ("sonnet", "opus", "haiku", "fable")


def levels(name):
    default = "" if name == "FABLE" else ",".join(LEVELS)
    return os.environ.get(f"CCI_CODEX_{name}_EFFORTS", default)


def chat_models():
    raw = os.environ.get("CCI_CHAT_MODELS", "sonnet,opus,haiku")
    models = tuple(dict.fromkeys(item.strip() for item in raw.split(",") if item.strip()))
    if not models or not all(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}", m) for m in models):
        raise ValueError("Check CCI_CHAT_MODELS")
    return models


@dataclass
class Settings:
    api_key: str = field(repr=False, default="")
    workdir: Path = ROOT / ".local"
    cli: str = field(default_factory=lambda: os.environ.get("CCI_CLAUDE_BIN", "claude"))
    timeout: float = 600
    codex_sonnet_efforts: str = field(default_factory=lambda: levels("SONNET"))
    codex_opus_efforts: str = field(default_factory=lambda: levels("OPUS"))
    codex_haiku_efforts: str = field(default_factory=lambda: levels("HAIKU"))
    codex_fable_efforts: str = field(default_factory=lambda: levels("FABLE"))
    chat_models: tuple[str, ...] = field(default_factory=chat_models)

    def verify(self):
        token = self.api_key
        if (not isinstance(token, str) or len(token) < MIN_KEY_LENGTH
                or not token.isascii() or not token.isprintable() or " " in token):
            raise ValueError(f"Set CCI_API_KEY to a random gateway key of at least {MIN_KEY_LENGTH} printable ASCII "
                             "characters without spaces.")
        self.workdir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.workdir.is_symlink():
            raise ValueError("Refusing a linked work directory.")
