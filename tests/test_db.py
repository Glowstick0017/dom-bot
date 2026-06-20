from pathlib import Path
from datetime import UTC, datetime, timedelta

from dom_bot.db import Database, compute_next_due_at, utc_now


async def test_checkin_rule_due_logic(tmp_path: Path) -> None:
    db = Database(tmp_path / "bot.sqlite3")
    await db.init()

    rule_id = await db.create_checkin_rule(
        guild_id=1,
        channel_id=2,
        name="hydration",
        interval_hours=1,
        prompt="Drink water.",
        ping_everyone=True,
        created_by=3,
    )
    rule = await db.get_checkin_rule(rule_id)

    assert rule is not None
    assert not rule.is_due(utc_now())


async def test_short_finite_checkin_rule_due_logic(tmp_path: Path) -> None:
    db = Database(tmp_path / "bot.sqlite3")
    await db.init()

    rule_id = await db.create_checkin_rule(
        guild_id=1,
        channel_id=2,
        name="workout",
        interval_minutes=5,
        duration_minutes=15,
        prompt="Workout check.",
        ping_everyone=True,
        created_by=3,
    )
    now = utc_now()
    created_at = (now - timedelta(minutes=6)).isoformat()
    async with db.connection() as conn:
        await conn.execute(
            """
            UPDATE checkin_rules
            SET created_at = ?, next_due_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (created_at, created_at, created_at, rule_id),
        )
        await conn.commit()

    rule = await db.get_checkin_rule(rule_id)
    assert rule is not None
    assert rule.effective_interval_minutes == 5
    assert rule.ends_at is not None
    assert rule.is_due(now, cooldown_minutes=60)

    await db.complete_checkin(rule_id=rule_id, user_id=3)
    completed = await db.get_checkin_rule(rule_id)
    assert completed is not None
    assert not completed.is_due(utc_now(), cooldown_minutes=60)


async def test_finite_checkin_due_at_end_is_not_dropped(tmp_path: Path) -> None:
    db = Database(tmp_path / "bot.sqlite3")
    await db.init()

    rule_id = await db.create_checkin_rule(
        guild_id=1,
        channel_id=2,
        name="workout",
        interval_minutes=5,
        duration_minutes=15,
        prompt="Workout check.",
        ping_everyone=True,
        created_by=3,
    )
    due_at = datetime(2026, 6, 20, 20, 12, tzinfo=UTC)
    completed_at = due_at - timedelta(minutes=5)
    async with db.connection() as conn:
        await conn.execute(
            """
            UPDATE checkin_rules
            SET next_due_at = ?, ends_at = ?, last_completed_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                due_at.isoformat(),
                due_at.isoformat(),
                completed_at.isoformat(),
                completed_at.isoformat(),
                rule_id,
            ),
        )
        await conn.commit()

    rule = await db.get_checkin_rule(rule_id)

    assert rule is not None
    assert rule.is_expired(due_at + timedelta(minutes=2))
    assert rule.is_due(due_at + timedelta(minutes=2), cooldown_minutes=60)


async def test_delete_checkin_rule(tmp_path: Path) -> None:
    db = Database(tmp_path / "bot.sqlite3")
    await db.init()

    rule_id = await db.create_checkin_rule(
        guild_id=1,
        channel_id=2,
        name="monthly ms",
        interval_minutes=43200,
        prompt="MS progress check.",
        ping_everyone=True,
        created_by=3,
    )

    assert await db.delete_checkin_rule(guild_id=1, rule_id=rule_id)
    assert await db.get_checkin_rule(rule_id) is None


async def test_dynamic_checkin_rule_advances_without_completion(tmp_path: Path) -> None:
    db = Database(tmp_path / "bot.sqlite3")
    await db.init()

    rule_id = await db.create_checkin_rule(
        guild_id=1,
        channel_id=2,
        name="dinner idea",
        interval_minutes=1440,
        prompt="Send a dinner idea.",
        ping_everyone=False,
        created_by=3,
        dynamic_response=True,
    )
    rule = await db.get_checkin_rule(rule_id)
    assert rule is not None
    assert rule.dynamic_response
    assert rule.last_completed_at is None

    await db.advance_checkin_rule(rule_id)
    advanced = await db.get_checkin_rule(rule_id)
    assert advanced is not None
    assert advanced.last_completed_at is not None
    assert advanced.next_due_at is not None


def test_scheduled_next_due_daily_time() -> None:
    next_due = compute_next_due_at(
        interval_minutes=1440,
        schedule_kind="daily",
        timezone="America/Phoenix",
        time_of_day="18:00",
        after=datetime(2026, 6, 20, 20, 0, tzinfo=UTC),
    )

    assert next_due.hour == 1
    assert next_due.minute == 0


async def test_grocery_lifecycle(tmp_path: Path) -> None:
    db = Database(tmp_path / "bot.sqlite3")
    await db.init()

    await db.add_grocery_item(guild_id=1, channel_id=2, user_id=3, item="eggs", quantity="12")
    items = await db.list_grocery_items(1)

    assert len(items) == 1
    assert items[0]["item"] == "eggs"
    assert await db.clear_grocery_items(1) == 1
    assert await db.list_grocery_items(1) == []


async def test_attachment_chunk_search(tmp_path: Path) -> None:
    db = Database(tmp_path / "bot.sqlite3")
    await db.init()
    created_at = utc_now()
    await db.upsert_attachment(
        attachment_id=10,
        message_id=11,
        guild_id=1,
        channel_id=2,
        channel_name="diet-log",
        author_id=3,
        filename="cookbook.pdf",
        content_type="application/pdf",
        size=100,
        url="",
        local_path="",
        created_at=created_at,
    )
    attachment = (await db.get_attachments_for_message(11))[0]

    await db.set_attachment_local_path(attachment.attachment_id, "/tmp/cookbook.pdf")
    attachment = (await db.get_attachments_for_message(11))[0]
    assert attachment.local_path == "/tmp/cookbook.pdf"

    await db.replace_attachment_chunks(
        attachment,
        [
            (1, 0, "Chicken rice bowl with high protein dinner macros."),
            (2, 0, "Chocolate dessert with whipped topping."),
        ],
    )
    assert await db.first_attachment_chunk_text(attachment.attachment_id) == (
        "Chicken rice bowl with high protein dinner macros."
    )
    chunks = await db.search_attachment_chunks(
        guild_id=1,
        channel_id=2,
        query="chicken dinner",
        attachment_ids=[10],
        limit=1,
    )

    assert len(chunks) == 1
    assert chunks[0].page_number == 1
    assert "Chicken rice" in chunks[0].text
