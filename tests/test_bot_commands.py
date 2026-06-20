from pathlib import Path

from dom_bot.bot import DomBot
from dom_bot.config import Settings


def test_app_commands_register_with_current_signatures(tmp_path: Path) -> None:
    settings = Settings(
        discord_token="token",
        guild_id=123,
        azure_openai_endpoint="https://example.invalid",
        azure_openai_api_key="key",
        azure_openai_deployment="model",
        file_ai_deployment="fast-model",
        database_path=tmp_path / "bot.sqlite3",
    )
    bot = DomBot(settings)

    bot._register_app_commands()

    assert bot._commands_registered
