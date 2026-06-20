from pathlib import Path

from dom_bot.config import normalize_azure_base_url, parse_key_file


def test_parse_key_file_supports_current_labels(tmp_path: Path) -> None:
    keys = tmp_path / "keys.txt"
    keys.write_text(
        "\n".join(
            [
                "discord_token=discord-secret",
                "server_id=1234567890123456789",
                "azure open ai link https://example.openai.azure.com",
                "azure open ai token azure-secret",
                "model=gpt-5.5",
                "pdf model=gpt-fast",
            ]
        ),
        encoding="utf-8",
    )

    parsed = parse_key_file(keys)

    assert parsed["DISCORD_TOKEN"] == "discord-secret"
    assert parsed["DISCORD_GUILD_ID"] == "1234567890123456789"
    assert parsed["AZURE_OPENAI_ENDPOINT"] == "https://example.openai.azure.com"
    assert parsed["AZURE_OPENAI_API_KEY"] == "azure-secret"
    assert parsed["AZURE_OPENAI_DEPLOYMENT"] == "gpt-5.5"
    assert parsed["FILE_AI_DEPLOYMENT"] == "gpt-fast"


def test_normalize_azure_base_url() -> None:
    assert (
        normalize_azure_base_url("https://example.openai.azure.com")
        == "https://example.openai.azure.com/openai/v1/"
    )
    assert (
        normalize_azure_base_url("https://example.openai.azure.com/openai/v1/")
        == "https://example.openai.azure.com/openai/v1/"
    )
