from dom_bot.bot import (
    DomBot,
    clean_channel_name,
    format_file_size,
    is_file_inventory_request,
    safe_attachment_filename,
    split_discord_message,
)


def test_clean_channel_name() -> None:
    assert clean_channel_name("Blood Work & Labs") == "blood-work-labs"


def test_split_discord_message() -> None:
    chunks = split_discord_message("a" * 4500, limit=2000)
    assert len(chunks) == 3
    assert all(len(chunk) <= 2000 for chunk in chunks)


def test_interval_minutes_from_parts() -> None:
    assert DomBot._interval_minutes_from_parts(months=1) == 43200
    assert DomBot._interval_minutes_from_parts(days=1, hours=2, minutes=30) == 1590
    assert DomBot._format_interval(43200) == "1 month"


def test_file_inventory_request_detection() -> None:
    assert is_file_inventory_request("what files do you have in memory?")
    assert is_file_inventory_request("list the PDFs stored here")
    assert is_file_inventory_request("show uploaded cookbooks")
    assert not is_file_inventory_request("use the cookbook to suggest a dinner recipe")
    assert not is_file_inventory_request("read the attached PDF and summarize it")


def test_format_file_size() -> None:
    assert format_file_size(42) == "42 bytes"
    assert format_file_size(1536) == "1.5 KB"
    assert format_file_size(38_316_749) == "36.5 MB"


def test_safe_attachment_filename() -> None:
    assert safe_attachment_filename("Fit Men Cook: 100+ Meals.pdf") == "Fit_Men_Cook_100_Meals.pdf"
