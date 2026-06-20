from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parents[1]


KEY_ALIASES = {
    "discord_token": "DISCORD_TOKEN",
    "discord token": "DISCORD_TOKEN",
    "server_id": "DISCORD_GUILD_ID",
    "server id": "DISCORD_GUILD_ID",
    "guild_id": "DISCORD_GUILD_ID",
    "guild id": "DISCORD_GUILD_ID",
    "azure open ai link": "AZURE_OPENAI_ENDPOINT",
    "azure openai link": "AZURE_OPENAI_ENDPOINT",
    "azure_openai_endpoint": "AZURE_OPENAI_ENDPOINT",
    "azure open ai endpoint": "AZURE_OPENAI_ENDPOINT",
    "azure open ai token": "AZURE_OPENAI_API_KEY",
    "azure openai token": "AZURE_OPENAI_API_KEY",
    "azure_openai_api_key": "AZURE_OPENAI_API_KEY",
    "azure open ai key": "AZURE_OPENAI_API_KEY",
    "model": "AZURE_OPENAI_DEPLOYMENT",
    "deployment": "AZURE_OPENAI_DEPLOYMENT",
    "azure_openai_deployment": "AZURE_OPENAI_DEPLOYMENT",
    "fast model": "FILE_AI_DEPLOYMENT",
    "fast_model": "FILE_AI_DEPLOYMENT",
    "file model": "FILE_AI_DEPLOYMENT",
    "file_model": "FILE_AI_DEPLOYMENT",
    "pdf model": "FILE_AI_DEPLOYMENT",
    "pdf_model": "FILE_AI_DEPLOYMENT",
}


KNOWN_PREFIXES = sorted(KEY_ALIASES, key=len, reverse=True)


@dataclass(frozen=True)
class Settings:
    discord_token: str
    guild_id: int
    azure_openai_endpoint: str
    azure_openai_api_key: str
    azure_openai_deployment: str
    file_ai_deployment: str
    database_path: Path
    command_prefix: str = "!"
    category_name: str = "Health Ops"
    reasoning_effort: str = "low"
    verbosity: str = "low"
    file_reasoning_effort: str = "minimal"
    file_verbosity: str = "low"
    message_content_intent: bool = True
    attachment_store_dir: Path | None = None
    max_attachment_bytes: int = 300 * 1024 * 1024
    default_timezone: str = "America/Phoenix"

    @property
    def azure_base_url(self) -> str:
        return normalize_azure_base_url(self.azure_openai_endpoint)


def normalize_key(raw_key: str) -> str:
    key = re.sub(r"[_-]+", " ", raw_key.strip().lower())
    key = re.sub(r"\s+", " ", key)
    return KEY_ALIASES.get(key, raw_key.strip().upper())


def normalize_azure_base_url(endpoint: str) -> str:
    endpoint = endpoint.strip().strip("\"'")
    if not endpoint:
        return endpoint
    endpoint = endpoint.rstrip("/")
    if endpoint.endswith("/openai/v1"):
        return f"{endpoint}/"
    if endpoint.endswith("/openai"):
        return f"{endpoint}/v1/"
    return f"{endpoint}/openai/v1/"


def parse_bool(value: str | bool | None, *, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def parse_key_file(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}

    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue

        key: str | None = None
        value: str | None = None
        lowered = re.sub(r"\s+", " ", stripped.lower())
        for prefix in KNOWN_PREFIXES:
            if lowered.startswith(prefix):
                next_char = stripped[len(prefix) : len(prefix) + 1]
                if next_char in {"", " ", "\t", ":", "="}:
                    key = prefix
                    value = stripped[len(prefix) :]
                    break

        if key is None or value is None:
            if "=" in stripped:
                key, value = stripped.split("=", 1)
            elif ":" in stripped:
                key, value = stripped.split(":", 1)

        if key is None or value is None:
            continue

        normalized = normalize_key(key)
        cleaned = value.strip().strip(":=").strip().strip("\"'")
        if cleaned:
            values[normalized] = cleaned

    return values


def _merged_environment(root: Path) -> dict[str, str]:
    load_dotenv(root / ".env")
    merged = parse_key_file(root / "keys.txt")
    merged.update({k: v for k, v in os.environ.items() if v})
    return merged


def load_settings(root: Path = ROOT) -> Settings:
    env = _merged_environment(root)

    missing = [
        name
        for name in (
            "DISCORD_TOKEN",
            "DISCORD_GUILD_ID",
            "AZURE_OPENAI_ENDPOINT",
            "AZURE_OPENAI_API_KEY",
            "AZURE_OPENAI_DEPLOYMENT",
        )
        if not env.get(name)
    ]
    if missing:
        joined = ", ".join(missing)
        raise RuntimeError(f"Missing required configuration: {joined}")

    return Settings(
        discord_token=env["DISCORD_TOKEN"],
        guild_id=int(env["DISCORD_GUILD_ID"]),
        azure_openai_endpoint=env["AZURE_OPENAI_ENDPOINT"],
        azure_openai_api_key=env["AZURE_OPENAI_API_KEY"],
        azure_openai_deployment=env["AZURE_OPENAI_DEPLOYMENT"],
        file_ai_deployment=(
            env.get("FILE_AI_DEPLOYMENT")
            or env.get("FAST_MODEL_DEPLOYMENT")
            or env["AZURE_OPENAI_DEPLOYMENT"]
        ),
        database_path=(root / env.get("DATABASE_PATH", "dom_bot.sqlite3")).resolve(),
        command_prefix=env.get("COMMAND_PREFIX", "!"),
        category_name=env.get("BOT_CATEGORY_NAME", "Health Ops"),
        reasoning_effort=env.get("OPENAI_REASONING_EFFORT", "low"),
        verbosity=env.get("OPENAI_VERBOSITY", "low"),
        file_reasoning_effort=env.get("FILE_REASONING_EFFORT", "minimal"),
        file_verbosity=env.get("FILE_VERBOSITY", "low"),
        message_content_intent=parse_bool(env.get("DISCORD_MESSAGE_CONTENT_INTENT"), default=True),
        attachment_store_dir=(root / env.get("ATTACHMENT_STORE_DIR", "attachments")).resolve(),
        max_attachment_bytes=int(env.get("MAX_ATTACHMENT_BYTES", str(300 * 1024 * 1024))),
        default_timezone=env.get("DEFAULT_TIMEZONE", "America/Phoenix"),
    )
