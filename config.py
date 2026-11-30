"""Load and validate PhonePilot settings from the .env file.

Every other module gets its settings from the `Config` object returned by
`load_config()`, never from os.environ directly, so all validation lives here.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

# Folder that contains this file (the project root).
BASE_DIR: Path = Path(__file__).resolve().parent
ENV_FILE: Path = BASE_DIR / ".env"
LOG_DIR: Path = BASE_DIR / "logs"

SUPPORTED_AI_PROVIDERS: tuple[str, ...] = ("gemini", "ollama")


class ConfigError(Exception):
    """Raised when .env is missing or contains an invalid value."""


@dataclass(frozen=True)
class Config:
    """All settings PhonePilot needs, already validated."""

    telegram_bot_token: str
    allowed_user_id: int
    gemini_api_key: str
    gemini_model: str
    ai_provider: str
    ollama_model: str
    ollama_host: str
    max_steps: int
    live_enabled: bool = True
    live_port: int = 8765
    live_public_url: str = ""  # your own https:// address; empty = Cloudflare quick tunnel


def _read(name: str, default: str = "") -> str:
    """Return an environment variable with surrounding whitespace removed."""
    return os.getenv(name, default).strip()


def _require(name: str) -> str:
    """Return a required variable or raise a friendly ConfigError."""
    value = _read(name)
    if not value:
        raise ConfigError(
            f"{name} is empty. Open {ENV_FILE} and fill it in "
            f"(see README.md for where to get it)."
        )
    return value


def _parse_int(name: str, raw: str, minimum: int) -> int:
    """Convert a variable to int and check it is at least `minimum`."""
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a whole number, got {raw!r}.") from exc
    if value < minimum:
        raise ConfigError(f"{name} must be at least {minimum}, got {value}.")
    return value


def load_config() -> Config:
    """Read .env and return a validated Config.

    Only the Telegram settings are required right now. The AI settings are
    read here but checked by the AI client when it is first used, so Phase 1
    works without a Gemini key.
    """
    if not ENV_FILE.exists():
        raise ConfigError(
            f"No .env file found at {ENV_FILE}. "
            f"Copy .env.example to .env and fill it in."
        )
    load_dotenv(ENV_FILE, override=True)

    token = _require("TELEGRAM_BOT_TOKEN")
    if ":" not in token:
        raise ConfigError(
            "TELEGRAM_BOT_TOKEN does not look like a bot token "
            "(it should look like 123456789:ABCdef...)."
        )

    allowed_user_id = _parse_int("ALLOWED_USER_ID", _require("ALLOWED_USER_ID"), 1)

    ai_provider = _read("AI_PROVIDER", "gemini").lower()
    if ai_provider not in SUPPORTED_AI_PROVIDERS:
        raise ConfigError(
            f"AI_PROVIDER must be one of {', '.join(SUPPORTED_AI_PROVIDERS)}, "
            f"got {ai_provider!r}."
        )

    return Config(
        telegram_bot_token=token,
        allowed_user_id=allowed_user_id,
        gemini_api_key=_read("GEMINI_API_KEY"),
        gemini_model=_read("GEMINI_MODEL", "gemini-3.5-flash-lite") or "gemini-3.5-flash-lite",
        ai_provider=ai_provider,
        ollama_model=_read("OLLAMA_MODEL"),
        ollama_host=_read("OLLAMA_HOST", "http://localhost:11434") or "http://localhost:11434",
        max_steps=_parse_int("MAX_STEPS", _read("MAX_STEPS", "15") or "15", 1),
        live_enabled=_read("LIVE_SCREEN", "on").lower() not in ("off", "0", "false", "no"),
        live_port=_parse_int("LIVE_PORT", _read("LIVE_PORT", "8765") or "8765", 1024),
        live_public_url=_read("LIVE_PUBLIC_URL").rstrip("/"),
    )
