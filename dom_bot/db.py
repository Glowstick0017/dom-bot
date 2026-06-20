from __future__ import annotations

import json
import calendar
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import aiosqlite

DEFAULT_TIMEZONE = "America/Phoenix"


def utc_now() -> datetime:
    return datetime.now(UTC)


def iso_now() -> str:
    return utc_now().isoformat()


def parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value)


def parse_time_of_day(value: str | None) -> time | None:
    if not value:
        return None
    match = re.match(r"^\s*(\d{1,2})(?::(\d{2}))?\s*([ap]m)?\s*$", value.strip().lower())
    if not match:
        return None
    hour = int(match.group(1))
    minute = int(match.group(2) or 0)
    suffix = match.group(3)
    if suffix:
        if hour == 12:
            hour = 0
        if suffix == "pm":
            hour += 12
    if hour > 23 or minute > 59:
        return None
    return time(hour=hour, minute=minute)


def timezone_for(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name or DEFAULT_TIMEZONE)
    except ZoneInfoNotFoundError:
        return ZoneInfo(DEFAULT_TIMEZONE)


def _last_day_of_month(year: int, month: int) -> int:
    return calendar.monthrange(year, month)[1]


def _add_month(year: int, month: int) -> tuple[int, int]:
    if month == 12:
        return year + 1, 1
    return year, month + 1


def normalize_schedule_kind(value: str | None) -> str:
    lowered = (value or "interval").strip().lower()
    if lowered in {"daily", "weekly", "monthly"}:
        return lowered
    return "interval"


def normalize_time_of_day(value: str | None) -> str:
    parsed = parse_time_of_day(value)
    if parsed is None:
        return ""
    return f"{parsed.hour:02d}:{parsed.minute:02d}"


def compute_next_due_at(
    *,
    interval_minutes: float,
    schedule_kind: str,
    timezone: str,
    time_of_day: str = "",
    weekday: int | None = None,
    day_of_month: int | None = None,
    after: datetime | None = None,
) -> datetime:
    after_utc = (after or utc_now()).astimezone(UTC)
    kind = normalize_schedule_kind(schedule_kind)
    if kind == "interval" or not time_of_day:
        return after_utc + timedelta(minutes=interval_minutes)

    tz = timezone_for(timezone)
    local_after = after_utc.astimezone(tz)
    due_time = parse_time_of_day(time_of_day) or time(hour=9)

    if kind == "daily":
        candidate = datetime.combine(local_after.date(), due_time, tzinfo=tz)
        if candidate <= local_after:
            candidate += timedelta(days=1)
        return candidate.astimezone(UTC)

    if kind == "weekly":
        target_weekday = 0 if weekday is None else max(0, min(6, int(weekday)))
        days_ahead = (target_weekday - local_after.weekday()) % 7
        candidate_date = local_after.date() + timedelta(days=days_ahead)
        candidate = datetime.combine(candidate_date, due_time, tzinfo=tz)
        if candidate <= local_after:
            candidate += timedelta(days=7)
        return candidate.astimezone(UTC)

    target_day = 1 if day_of_month is None else max(1, min(31, int(day_of_month)))
    year = local_after.year
    month = local_after.month
    day = min(target_day, _last_day_of_month(year, month))
    candidate = datetime(year, month, day, due_time.hour, due_time.minute, tzinfo=tz)
    if candidate <= local_after:
        year, month = _add_month(year, month)
        day = min(target_day, _last_day_of_month(year, month))
        candidate = datetime(year, month, day, due_time.hour, due_time.minute, tzinfo=tz)
    return candidate.astimezone(UTC)


def next_due_at_for_rule(rule: "CheckinRule", *, after: datetime | None = None) -> datetime:
    return compute_next_due_at(
        interval_minutes=rule.effective_interval_minutes,
        schedule_kind=rule.schedule_kind,
        timezone=rule.timezone,
        time_of_day=rule.time_of_day,
        weekday=rule.weekday,
        day_of_month=rule.day_of_month,
        after=after,
    )


@dataclass(frozen=True)
class ManagedChannel:
    channel_id: int
    guild_id: int
    name: str
    profile: str
    purpose: str
    ai_enabled: bool
    respond_to_all: bool


@dataclass(frozen=True)
class StoredMessage:
    message_id: int
    guild_id: int
    channel_id: int
    channel_name: str
    author_id: int
    author_name: str
    is_bot: bool
    content: str
    attachments_json: str
    created_at: datetime
    edited_at: datetime | None


@dataclass(frozen=True)
class StoredAttachment:
    attachment_id: int
    message_id: int
    guild_id: int
    channel_id: int
    channel_name: str
    author_id: int
    filename: str
    content_type: str
    size: int
    url: str
    local_path: str
    created_at: datetime
    ingested_at: datetime

    @property
    def is_pdf(self) -> bool:
        return self.content_type == "application/pdf" or self.filename.lower().endswith(".pdf")

    @property
    def is_image(self) -> bool:
        if self.content_type.startswith("image/"):
            return True
        return self.filename.lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".gif"))

    @property
    def supported_for_ai(self) -> bool:
        return self.is_pdf or self.is_image


@dataclass(frozen=True)
class StoredAttachmentChunk:
    id: int
    attachment_id: int
    guild_id: int
    channel_id: int
    filename: str
    page_number: int
    chunk_index: int
    text: str
    created_at: datetime


@dataclass(frozen=True)
class CheckinRule:
    id: int
    guild_id: int
    channel_id: int
    name: str
    interval_hours: float
    interval_minutes: float
    prompt: str
    ping_everyone: bool
    dynamic_response: bool
    schedule_kind: str
    timezone: str
    time_of_day: str
    weekday: int | None
    day_of_month: int | None
    next_due_at: datetime | None
    snoozed_until: datetime | None
    enabled: bool
    last_completed_at: datetime | None
    last_prompted_at: datetime | None
    ends_at: datetime | None
    created_at: datetime

    @property
    def effective_interval_minutes(self) -> float:
        if self.interval_minutes > 0:
            return self.interval_minutes
        return self.interval_hours * 60

    def is_expired(self, now: datetime) -> bool:
        return bool(self.ends_at and now > self.ends_at)

    def has_pending_due_before_expiry(self, now: datetime) -> bool:
        if not self.ends_at or not self.next_due_at:
            return False
        if self.next_due_at > self.ends_at or now < self.next_due_at:
            return False
        if self.last_completed_at and self.last_completed_at >= self.next_due_at:
            return False
        return True

    def is_due(self, now: datetime, cooldown_minutes: int = 60) -> bool:
        if not self.enabled:
            return False
        if self.is_expired(now) and not self.has_pending_due_before_expiry(now):
            return False
        if self.snoozed_until and now < self.snoozed_until:
            return False
        if self.next_due_at:
            if now < self.next_due_at:
                return False
            if self.last_prompted_at is None:
                return True
            return (now - self.last_prompted_at).total_seconds() >= cooldown_minutes * 60
        interval_minutes = self.effective_interval_minutes
        if interval_minutes <= 0:
            return False
        baseline = self.last_completed_at or self.created_at
        if (now - baseline).total_seconds() < interval_minutes * 60:
            return False
        if self.last_prompted_at is None:
            return True
        reminder_cooldown = min(cooldown_minutes, max(1, interval_minutes))
        return (now - self.last_prompted_at).total_seconds() >= reminder_cooldown * 60


class Database:
    def __init__(self, path: Path):
        self.path = path

    async def connect(self) -> aiosqlite.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = await aiosqlite.connect(self.path)
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA foreign_keys = ON")
        return db

    @asynccontextmanager
    async def connection(self):
        db = await self.connect()
        try:
            yield db
        finally:
            await db.close()

    async def init(self) -> None:
        async with self.connection() as db:
            await db.executescript(
                """
                CREATE TABLE IF NOT EXISTS managed_channels (
                    channel_id INTEGER PRIMARY KEY,
                    guild_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    profile TEXT NOT NULL,
                    purpose TEXT NOT NULL,
                    ai_enabled INTEGER NOT NULL DEFAULT 1,
                    respond_to_all INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS checkin_rules (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    interval_hours REAL NOT NULL,
                    interval_minutes REAL NOT NULL DEFAULT 0,
                    prompt TEXT NOT NULL,
                    ping_everyone INTEGER NOT NULL DEFAULT 1,
                    dynamic_response INTEGER NOT NULL DEFAULT 0,
                    schedule_kind TEXT NOT NULL DEFAULT 'interval',
                    timezone TEXT NOT NULL DEFAULT 'America/Phoenix',
                    time_of_day TEXT NOT NULL DEFAULT '',
                    weekday INTEGER,
                    day_of_month INTEGER,
                    next_due_at TEXT,
                    snoozed_until TEXT,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    last_completed_at TEXT,
                    last_prompted_at TEXT,
                    ends_at TEXT,
                    created_by INTEGER,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS checkin_completions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    rule_id INTEGER NOT NULL REFERENCES checkin_rules(id) ON DELETE CASCADE,
                    user_id INTEGER NOT NULL,
                    note TEXT NOT NULL DEFAULT '',
                    completed_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS records (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    title TEXT NOT NULL,
                    value TEXT NOT NULL DEFAULT '',
                    unit TEXT NOT NULL DEFAULT '',
                    notes TEXT NOT NULL DEFAULT '',
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS grocery_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    item TEXT NOT NULL,
                    quantity TEXT NOT NULL DEFAULT '',
                    checked INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS conversations (
                    channel_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    previous_response_id TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (channel_id, user_id)
                );

                CREATE TABLE IF NOT EXISTS channel_messages (
                    message_id INTEGER PRIMARY KEY,
                    guild_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    channel_name TEXT NOT NULL,
                    author_id INTEGER NOT NULL,
                    author_name TEXT NOT NULL,
                    is_bot INTEGER NOT NULL DEFAULT 0,
                    content TEXT NOT NULL DEFAULT '',
                    attachments_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL,
                    edited_at TEXT,
                    ingested_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_channel_messages_guild_channel_created
                    ON channel_messages (guild_id, channel_id, created_at);

                CREATE INDEX IF NOT EXISTS idx_channel_messages_guild_created
                    ON channel_messages (guild_id, created_at);

                CREATE TABLE IF NOT EXISTS history_backfills (
                    channel_id INTEGER PRIMARY KEY,
                    guild_id INTEGER NOT NULL,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    message_count INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL,
                    error TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS attachments (
                    attachment_id INTEGER PRIMARY KEY,
                    message_id INTEGER NOT NULL,
                    guild_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    channel_name TEXT NOT NULL,
                    author_id INTEGER NOT NULL,
                    filename TEXT NOT NULL,
                    content_type TEXT NOT NULL DEFAULT '',
                    size INTEGER NOT NULL DEFAULT 0,
                    url TEXT NOT NULL DEFAULT '',
                    local_path TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    ingested_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_attachments_guild_channel_created
                    ON attachments (guild_id, channel_id, created_at);

                CREATE INDEX IF NOT EXISTS idx_attachments_guild_created
                    ON attachments (guild_id, created_at);

                CREATE TABLE IF NOT EXISTS attachment_chunks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    attachment_id INTEGER NOT NULL,
                    guild_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    filename TEXT NOT NULL,
                    page_number INTEGER NOT NULL,
                    chunk_index INTEGER NOT NULL,
                    text TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(attachment_id, page_number, chunk_index)
                );

                CREATE INDEX IF NOT EXISTS idx_attachment_chunks_attachment
                    ON attachment_chunks (attachment_id, page_number, chunk_index);

                CREATE INDEX IF NOT EXISTS idx_attachment_chunks_guild_channel
                    ON attachment_chunks (guild_id, channel_id);

                CREATE TABLE IF NOT EXISTS generated_checkins (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    rule_id INTEGER NOT NULL REFERENCES checkin_rules(id) ON DELETE CASCADE,
                    guild_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    prompt TEXT NOT NULL,
                    response TEXT NOT NULL,
                    generated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_generated_checkins_rule_generated
                    ON generated_checkins (rule_id, generated_at);
                """
            )
            await self._migrate_checkin_rules(db)
            await db.commit()

    async def _migrate_checkin_rules(self, db: aiosqlite.Connection) -> None:
        rows = await db.execute_fetchall("PRAGMA table_info(checkin_rules)")
        columns = {row["name"] for row in rows}
        if "interval_minutes" not in columns:
            await db.execute("ALTER TABLE checkin_rules ADD COLUMN interval_minutes REAL")
        if "ends_at" not in columns:
            await db.execute("ALTER TABLE checkin_rules ADD COLUMN ends_at TEXT")
        if "dynamic_response" not in columns:
            await db.execute(
                "ALTER TABLE checkin_rules ADD COLUMN dynamic_response INTEGER NOT NULL DEFAULT 0"
            )
        if "schedule_kind" not in columns:
            await db.execute(
                "ALTER TABLE checkin_rules ADD COLUMN schedule_kind TEXT NOT NULL DEFAULT 'interval'"
            )
        if "timezone" not in columns:
            await db.execute(
                f"ALTER TABLE checkin_rules ADD COLUMN timezone TEXT NOT NULL DEFAULT '{DEFAULT_TIMEZONE}'"
            )
        if "time_of_day" not in columns:
            await db.execute(
                "ALTER TABLE checkin_rules ADD COLUMN time_of_day TEXT NOT NULL DEFAULT ''"
            )
        if "weekday" not in columns:
            await db.execute("ALTER TABLE checkin_rules ADD COLUMN weekday INTEGER")
        if "day_of_month" not in columns:
            await db.execute("ALTER TABLE checkin_rules ADD COLUMN day_of_month INTEGER")
        if "next_due_at" not in columns:
            await db.execute("ALTER TABLE checkin_rules ADD COLUMN next_due_at TEXT")
        if "snoozed_until" not in columns:
            await db.execute("ALTER TABLE checkin_rules ADD COLUMN snoozed_until TEXT")
        await db.execute(
            """
            UPDATE checkin_rules
            SET interval_minutes = interval_hours * 60
            WHERE interval_minutes IS NULL OR interval_minutes <= 0
            """
        )

    async def upsert_channel(
        self,
        *,
        guild_id: int,
        channel_id: int,
        name: str,
        profile: str,
        purpose: str,
        ai_enabled: bool = True,
        respond_to_all: bool = True,
    ) -> None:
        now = iso_now()
        async with self.connection() as db:
            await db.execute(
                """
                INSERT INTO managed_channels
                    (channel_id, guild_id, name, profile, purpose, ai_enabled, respond_to_all, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(channel_id) DO UPDATE SET
                    guild_id=excluded.guild_id,
                    name=excluded.name,
                    profile=excluded.profile,
                    purpose=excluded.purpose,
                    ai_enabled=excluded.ai_enabled,
                    respond_to_all=excluded.respond_to_all,
                    updated_at=excluded.updated_at
                """,
                (
                    channel_id,
                    guild_id,
                    name,
                    profile,
                    purpose,
                    int(ai_enabled),
                    int(respond_to_all),
                    now,
                    now,
                ),
            )
            await db.commit()

    async def get_channel(self, channel_id: int) -> ManagedChannel | None:
        async with self.connection() as db:
            cursor = await db.execute(
                "SELECT * FROM managed_channels WHERE channel_id = ?", (channel_id,)
            )
            row = await cursor.fetchone()
        if row is None:
            return None
        return ManagedChannel(
            channel_id=row["channel_id"],
            guild_id=row["guild_id"],
            name=row["name"],
            profile=row["profile"],
            purpose=row["purpose"],
            ai_enabled=bool(row["ai_enabled"]),
            respond_to_all=bool(row["respond_to_all"]),
        )

    async def list_channels(self, guild_id: int) -> list[ManagedChannel]:
        async with self.connection() as db:
            rows = await db.execute_fetchall(
                "SELECT * FROM managed_channels WHERE guild_id = ? ORDER BY name", (guild_id,)
            )
        return [
            ManagedChannel(
                channel_id=row["channel_id"],
                guild_id=row["guild_id"],
                name=row["name"],
                profile=row["profile"],
                purpose=row["purpose"],
                ai_enabled=bool(row["ai_enabled"]),
                respond_to_all=bool(row["respond_to_all"]),
            )
            for row in rows
        ]

    async def add_record(
        self,
        *,
        guild_id: int,
        channel_id: int,
        user_id: int,
        kind: str,
        title: str,
        value: str = "",
        unit: str = "",
        notes: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> int:
        async with self.connection() as db:
            cursor = await db.execute(
                """
                INSERT INTO records
                    (guild_id, channel_id, user_id, kind, title, value, unit, notes, metadata_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    guild_id,
                    channel_id,
                    user_id,
                    kind,
                    title,
                    value,
                    unit,
                    notes,
                    json.dumps(metadata or {}, sort_keys=True),
                    iso_now(),
                ),
            )
            await db.commit()
            return int(cursor.lastrowid)

    async def recent_records(
        self, *, guild_id: int, channel_id: int, limit: int = 10
    ) -> list[aiosqlite.Row]:
        async with self.connection() as db:
            return await db.execute_fetchall(
                """
                SELECT * FROM records
                WHERE guild_id = ? AND channel_id = ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (guild_id, channel_id, limit),
            )

    async def records_since(
        self,
        *,
        guild_id: int,
        since: datetime,
        channel_id: int | None = None,
        limit: int = 250,
    ) -> list[aiosqlite.Row]:
        clauses = ["guild_id = ?", "created_at >= ?"]
        params: list[Any] = [guild_id, since.astimezone(UTC).isoformat()]
        if channel_id is not None:
            clauses.append("channel_id = ?")
            params.append(channel_id)
        query = f"""
            SELECT * FROM records
            WHERE {' AND '.join(clauses)}
            ORDER BY created_at DESC
            LIMIT ?
        """
        async with self.connection() as db:
            rows = await db.execute_fetchall(query, [*params, limit])
        return list(reversed(rows))

    async def upsert_message(
        self,
        *,
        message_id: int,
        guild_id: int,
        channel_id: int,
        channel_name: str,
        author_id: int,
        author_name: str,
        is_bot: bool,
        content: str,
        attachments: list[dict[str, Any]] | None,
        created_at: datetime,
        edited_at: datetime | None = None,
    ) -> None:
        async with self.connection() as db:
            await db.execute(
                """
                INSERT INTO channel_messages
                    (
                        message_id, guild_id, channel_id, channel_name, author_id,
                        author_name, is_bot, content, attachments_json, created_at,
                        edited_at, ingested_at
                    )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(message_id) DO UPDATE SET
                    guild_id=excluded.guild_id,
                    channel_id=excluded.channel_id,
                    channel_name=excluded.channel_name,
                    author_id=excluded.author_id,
                    author_name=excluded.author_name,
                    is_bot=excluded.is_bot,
                    content=excluded.content,
                    attachments_json=excluded.attachments_json,
                    created_at=excluded.created_at,
                    edited_at=excluded.edited_at,
                    ingested_at=excluded.ingested_at
                """,
                (
                    message_id,
                    guild_id,
                    channel_id,
                    channel_name,
                    author_id,
                    author_name,
                    int(is_bot),
                    content,
                    json.dumps(attachments or [], sort_keys=True),
                    created_at.astimezone(UTC).isoformat(),
                    edited_at.astimezone(UTC).isoformat() if edited_at else None,
                    iso_now(),
                ),
            )
            await db.commit()

    async def upsert_attachment(
        self,
        *,
        attachment_id: int,
        message_id: int,
        guild_id: int,
        channel_id: int,
        channel_name: str,
        author_id: int,
        filename: str,
        content_type: str,
        size: int,
        url: str,
        local_path: str = "",
        created_at: datetime,
    ) -> None:
        async with self.connection() as db:
            await db.execute(
                """
                INSERT INTO attachments
                    (
                        attachment_id, message_id, guild_id, channel_id, channel_name,
                        author_id, filename, content_type, size, url, local_path,
                        created_at, ingested_at
                    )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(attachment_id) DO UPDATE SET
                    message_id=excluded.message_id,
                    guild_id=excluded.guild_id,
                    channel_id=excluded.channel_id,
                    channel_name=excluded.channel_name,
                    author_id=excluded.author_id,
                    filename=excluded.filename,
                    content_type=excluded.content_type,
                    size=excluded.size,
                    url=excluded.url,
                    local_path=excluded.local_path,
                    created_at=excluded.created_at,
                    ingested_at=excluded.ingested_at
                """,
                (
                    attachment_id,
                    message_id,
                    guild_id,
                    channel_id,
                    channel_name,
                    author_id,
                    filename,
                    content_type,
                    size,
                    url,
                    local_path,
                    created_at.astimezone(UTC).isoformat(),
                    iso_now(),
                ),
            )
            await db.commit()

    async def recent_attachments(
        self,
        *,
        guild_id: int,
        channel_id: int | None = None,
        limit: int = 5,
        supported_only: bool = True,
    ) -> list[StoredAttachment]:
        clauses = ["guild_id = ?"]
        params: list[Any] = [guild_id]
        if channel_id is not None:
            clauses.append("channel_id = ?")
            params.append(channel_id)
        if supported_only:
            clauses.append(
                """
                (
                    lower(content_type) = 'application/pdf'
                    OR lower(content_type) LIKE 'image/%'
                    OR lower(filename) LIKE '%.pdf'
                    OR lower(filename) LIKE '%.png'
                    OR lower(filename) LIKE '%.jpg'
                    OR lower(filename) LIKE '%.jpeg'
                    OR lower(filename) LIKE '%.webp'
                    OR lower(filename) LIKE '%.gif'
                )
                """
            )
        query = f"""
            SELECT * FROM attachments
            WHERE {' AND '.join(clauses)}
            ORDER BY created_at DESC
            LIMIT ?
        """
        async with self.connection() as db:
            rows = await db.execute_fetchall(query, [*params, limit])
        return [self._row_to_attachment(row) for row in rows]

    async def get_attachments_for_message(self, message_id: int) -> list[StoredAttachment]:
        async with self.connection() as db:
            rows = await db.execute_fetchall(
                "SELECT * FROM attachments WHERE message_id = ? ORDER BY attachment_id",
                (message_id,),
            )
        return [self._row_to_attachment(row) for row in rows]

    async def set_attachment_local_path(self, attachment_id: int, local_path: str) -> None:
        async with self.connection() as db:
            await db.execute(
                """
                UPDATE attachments
                SET local_path = ?, ingested_at = ?
                WHERE attachment_id = ?
                """,
                (local_path, iso_now(), attachment_id),
            )
            await db.commit()

    async def count_attachment_chunks(self, attachment_id: int) -> int:
        async with self.connection() as db:
            row = await db.execute_fetchall(
                "SELECT COUNT(*) AS count FROM attachment_chunks WHERE attachment_id = ?",
                (attachment_id,),
            )
        return int(row[0]["count"])

    async def first_attachment_chunk_text(self, attachment_id: int) -> str | None:
        async with self.connection() as db:
            rows = await db.execute_fetchall(
                """
                SELECT text
                FROM attachment_chunks
                WHERE attachment_id = ?
                ORDER BY page_number ASC, chunk_index ASC
                LIMIT 1
                """,
                (attachment_id,),
            )
        if not rows:
            return None
        return str(rows[0]["text"])

    async def delete_attachment_chunks(self, attachment_id: int) -> None:
        async with self.connection() as db:
            await db.execute(
                "DELETE FROM attachment_chunks WHERE attachment_id = ?",
                (attachment_id,),
            )
            await db.commit()

    async def upsert_attachment_chunks(
        self,
        attachment: StoredAttachment,
        chunks: list[tuple[int, int, str]],
    ) -> None:
        if not chunks:
            return
        now = iso_now()
        async with self.connection() as db:
            await db.executemany(
                """
                INSERT INTO attachment_chunks
                    (
                        attachment_id, guild_id, channel_id, filename,
                        page_number, chunk_index, text, created_at
                    )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(attachment_id, page_number, chunk_index) DO UPDATE SET
                    guild_id=excluded.guild_id,
                    channel_id=excluded.channel_id,
                    filename=excluded.filename,
                    text=excluded.text,
                    created_at=excluded.created_at
                """,
                [
                    (
                        attachment.attachment_id,
                        attachment.guild_id,
                        attachment.channel_id,
                        attachment.filename,
                        page_number,
                        chunk_index,
                        text,
                        now,
                    )
                    for page_number, chunk_index, text in chunks
                    if text.strip()
                ],
            )
            await db.commit()

    async def replace_attachment_chunks(
        self,
        attachment: StoredAttachment,
        chunks: list[tuple[int, int, str]],
    ) -> None:
        await self.delete_attachment_chunks(attachment.attachment_id)
        await self.upsert_attachment_chunks(attachment, chunks)

    async def search_attachment_chunks(
        self,
        *,
        guild_id: int,
        channel_id: int,
        query: str,
        attachment_ids: list[int] | None = None,
        limit: int = 8,
    ) -> list[StoredAttachmentChunk]:
        if attachment_ids == []:
            return []
        terms = self._search_terms(query)
        clauses = ["guild_id = ?", "channel_id = ?"]
        params: list[Any] = [guild_id, channel_id]
        if attachment_ids is not None:
            placeholders = ", ".join("?" for _ in attachment_ids)
            clauses.append(f"attachment_id IN ({placeholders})")
            params.extend(attachment_ids)

        if terms:
            term_clauses = []
            for term in terms:
                term_clauses.append("lower(text) LIKE ?")
                params.append(f"%{term}%")
                term_clauses.append("lower(filename) LIKE ?")
                params.append(f"%{term}%")
            clauses.append(f"({' OR '.join(term_clauses)})")

        query_sql = f"""
            SELECT * FROM attachment_chunks
            WHERE {' AND '.join(clauses)}
            ORDER BY attachment_id DESC, page_number ASC, chunk_index ASC
            LIMIT ?
        """
        async with self.connection() as db:
            rows = await db.execute_fetchall(query_sql, [*params, 250 if terms else limit])

        chunks = [self._row_to_attachment_chunk(row) for row in rows]
        if not terms:
            return chunks[:limit]
        scored = []
        for chunk in chunks:
            text = chunk.text.lower()
            filename = chunk.filename.lower()
            score = sum(text.count(term) * 4 + filename.count(term) for term in terms)
            if score:
                scored.append((score, chunk))
        scored.sort(key=lambda item: (-item[0], item[1].page_number, item[1].chunk_index))
        return [chunk for _, chunk in scored[:limit]]

    async def recent_messages(
        self, *, guild_id: int, channel_id: int, limit: int = 30
    ) -> list[StoredMessage]:
        async with self.connection() as db:
            rows = await db.execute_fetchall(
                """
                SELECT * FROM channel_messages
                WHERE guild_id = ? AND channel_id = ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (guild_id, channel_id, limit),
            )
        return [self._row_to_message(row) for row in reversed(rows)]

    async def messages_since(
        self,
        *,
        guild_id: int,
        since: datetime,
        channel_id: int | None = None,
        limit: int = 250,
    ) -> list[StoredMessage]:
        clauses = ["guild_id = ?", "created_at >= ?"]
        params: list[Any] = [guild_id, since.astimezone(UTC).isoformat()]
        if channel_id is not None:
            clauses.append("channel_id = ?")
            params.append(channel_id)
        query = f"""
            SELECT * FROM channel_messages
            WHERE {' AND '.join(clauses)}
            ORDER BY created_at DESC
            LIMIT ?
        """
        async with self.connection() as db:
            rows = await db.execute_fetchall(query, [*params, limit])
        return [self._row_to_message(row) for row in reversed(rows)]

    async def relevant_messages(
        self,
        *,
        guild_id: int,
        channel_id: int,
        query: str,
        same_channel_limit: int = 25,
        cross_channel_limit: int = 20,
    ) -> tuple[list[StoredMessage], list[StoredMessage]]:
        terms = self._search_terms(query)
        if not terms:
            return (
                await self.recent_messages(
                    guild_id=guild_id, channel_id=channel_id, limit=same_channel_limit
                ),
                [],
            )

        where = " OR ".join("lower(content) LIKE ?" for _ in terms)
        like_params = [f"%{term}%" for term in terms]

        async with self.connection() as db:
            same_rows = await db.execute_fetchall(
                f"""
                SELECT * FROM channel_messages
                WHERE guild_id = ? AND channel_id = ? AND ({where})
                ORDER BY created_at DESC
                LIMIT ?
                """,
                [guild_id, channel_id, *like_params, same_channel_limit],
            )
            cross_rows = await db.execute_fetchall(
                f"""
                SELECT * FROM channel_messages
                WHERE guild_id = ? AND channel_id != ? AND ({where})
                ORDER BY created_at DESC
                LIMIT ?
                """,
                [guild_id, channel_id, *like_params, cross_channel_limit],
            )
        return (
            [self._row_to_message(row) for row in reversed(same_rows)],
            [self._row_to_message(row) for row in reversed(cross_rows)],
        )

    async def count_messages(self, *, guild_id: int, channel_id: int | None = None) -> int:
        if channel_id is None:
            async with self.connection() as db:
                row = await db.execute_fetchall(
                    "SELECT COUNT(*) AS count FROM channel_messages WHERE guild_id = ?",
                    (guild_id,),
                )
        else:
            async with self.connection() as db:
                row = await db.execute_fetchall(
                    """
                    SELECT COUNT(*) AS count FROM channel_messages
                    WHERE guild_id = ? AND channel_id = ?
                    """,
                    (guild_id, channel_id),
                )
        return int(row[0]["count"])

    async def count_attachments(self, *, guild_id: int) -> int:
        async with self.connection() as db:
            row = await db.execute_fetchall(
                "SELECT COUNT(*) AS count FROM attachments WHERE guild_id = ?",
                (guild_id,),
            )
        return int(row[0]["count"])

    async def add_generated_checkin(
        self,
        *,
        rule_id: int,
        guild_id: int,
        channel_id: int,
        prompt: str,
        response: str,
    ) -> int:
        async with self.connection() as db:
            cursor = await db.execute(
                """
                INSERT INTO generated_checkins
                    (rule_id, guild_id, channel_id, prompt, response, generated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (rule_id, guild_id, channel_id, prompt, response, iso_now()),
            )
            await db.commit()
            return int(cursor.lastrowid)

    async def recent_generated_checkins(self, *, rule_id: int, limit: int = 10) -> list[aiosqlite.Row]:
        async with self.connection() as db:
            return await db.execute_fetchall(
                """
                SELECT * FROM generated_checkins
                WHERE rule_id = ?
                ORDER BY generated_at DESC
                LIMIT ?
                """,
                (rule_id, limit),
            )

    async def mark_backfill_started(self, *, guild_id: int, channel_id: int) -> None:
        now = iso_now()
        async with self.connection() as db:
            await db.execute(
                """
                INSERT INTO history_backfills
                    (channel_id, guild_id, started_at, finished_at, message_count, status, error)
                VALUES (?, ?, ?, NULL, 0, 'running', '')
                ON CONFLICT(channel_id) DO UPDATE SET
                    guild_id=excluded.guild_id,
                    started_at=excluded.started_at,
                    finished_at=NULL,
                    message_count=0,
                    status='running',
                    error=''
                """,
                (channel_id, guild_id, now),
            )
            await db.commit()

    async def mark_backfill_finished(
        self, *, guild_id: int, channel_id: int, message_count: int, error: str = ""
    ) -> None:
        status = "failed" if error else "complete"
        async with self.connection() as db:
            await db.execute(
                """
                UPDATE history_backfills
                SET guild_id = ?, finished_at = ?, message_count = ?, status = ?, error = ?
                WHERE channel_id = ?
                """,
                (guild_id, iso_now(), message_count, status, error[:1000], channel_id),
            )
            await db.commit()

    async def list_backfills(self, guild_id: int) -> list[aiosqlite.Row]:
        async with self.connection() as db:
            return await db.execute_fetchall(
                """
                SELECT * FROM history_backfills
                WHERE guild_id = ?
                ORDER BY started_at DESC
                """,
                (guild_id,),
            )

    async def add_grocery_item(
        self,
        *,
        guild_id: int,
        channel_id: int,
        user_id: int,
        item: str,
        quantity: str = "",
    ) -> int:
        async with self.connection() as db:
            cursor = await db.execute(
                """
                INSERT INTO grocery_items (guild_id, channel_id, user_id, item, quantity, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (guild_id, channel_id, user_id, item, quantity, iso_now()),
            )
            await db.commit()
            return int(cursor.lastrowid)

    async def list_grocery_items(self, guild_id: int, checked: bool = False) -> list[aiosqlite.Row]:
        async with self.connection() as db:
            return await db.execute_fetchall(
                """
                SELECT * FROM grocery_items
                WHERE guild_id = ? AND checked = ?
                ORDER BY created_at ASC
                """,
                (guild_id, int(checked)),
            )

    async def clear_grocery_items(self, guild_id: int) -> int:
        async with self.connection() as db:
            cursor = await db.execute(
                "UPDATE grocery_items SET checked = 1 WHERE guild_id = ? AND checked = 0",
                (guild_id,),
            )
            await db.commit()
            return cursor.rowcount

    async def create_checkin_rule(
        self,
        *,
        guild_id: int,
        channel_id: int,
        name: str,
        prompt: str,
        ping_everyone: bool,
        created_by: int,
        interval_hours: float | None = None,
        interval_minutes: float | None = None,
        duration_minutes: float | None = None,
        dynamic_response: bool = False,
        schedule_kind: str = "interval",
        timezone: str = DEFAULT_TIMEZONE,
        time_of_day: str = "",
        weekday: int | None = None,
        day_of_month: int | None = None,
    ) -> int:
        effective_minutes = float(interval_minutes or 0)
        if effective_minutes <= 0 and interval_hours:
            effective_minutes = float(interval_hours) * 60
        if effective_minutes <= 0:
            raise ValueError("Check-in interval must be greater than zero.")
        schedule_kind = normalize_schedule_kind(schedule_kind)
        if schedule_kind == "weekly" and weekday is None:
            raise ValueError("Weekly check-ins require a weekday.")
        if schedule_kind == "monthly" and day_of_month is None:
            raise ValueError("Monthly check-ins require a day of month.")
        normalized_time = normalize_time_of_day(time_of_day)
        now_dt = utc_now()
        now = now_dt.isoformat()
        ends_at = None
        if duration_minutes and duration_minutes > 0:
            ends_at = (now_dt + timedelta(minutes=float(duration_minutes))).isoformat()
        interval_hours_value = effective_minutes / 60
        next_due_at = compute_next_due_at(
            interval_minutes=effective_minutes,
            schedule_kind=schedule_kind,
            timezone=timezone,
            time_of_day=normalized_time,
            weekday=weekday,
            day_of_month=day_of_month,
            after=now_dt,
        )
        async with self.connection() as db:
            cursor = await db.execute(
                """
                INSERT INTO checkin_rules
                    (
                        guild_id, channel_id, name, interval_hours, interval_minutes, prompt,
                        ping_everyone, dynamic_response, schedule_kind, timezone, time_of_day,
                        weekday, day_of_month, next_due_at, ends_at, created_by, created_at, updated_at
                    )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    guild_id,
                    channel_id,
                    name,
                    interval_hours_value,
                    effective_minutes,
                    prompt,
                    int(ping_everyone),
                    int(dynamic_response),
                    schedule_kind,
                    timezone,
                    normalized_time,
                    weekday,
                    day_of_month,
                    next_due_at.isoformat(),
                    ends_at,
                    created_by,
                    now,
                    now,
                ),
            )
            await db.commit()
            return int(cursor.lastrowid)

    async def list_checkin_rules(
        self, guild_id: int, *, channel_id: int | None = None, enabled_only: bool = False
    ) -> list[CheckinRule]:
        clauses = ["guild_id = ?"]
        params: list[Any] = [guild_id]
        if channel_id is not None:
            clauses.append("channel_id = ?")
            params.append(channel_id)
        if enabled_only:
            clauses.append("enabled = 1")
        query = f"SELECT * FROM checkin_rules WHERE {' AND '.join(clauses)} ORDER BY id"
        async with self.connection() as db:
            rows = await db.execute_fetchall(query, params)
        return [self._row_to_checkin(row) for row in rows]

    async def get_checkin_rule(self, rule_id: int) -> CheckinRule | None:
        async with self.connection() as db:
            cursor = await db.execute("SELECT * FROM checkin_rules WHERE id = ?", (rule_id,))
            row = await cursor.fetchone()
        return self._row_to_checkin(row) if row else None

    async def mark_checkin_prompted(self, rule_id: int) -> None:
        async with self.connection() as db:
            await db.execute(
                "UPDATE checkin_rules SET last_prompted_at = ?, updated_at = ? WHERE id = ?",
                (iso_now(), iso_now(), rule_id),
            )
            await db.commit()

    async def advance_checkin_rule(self, rule_id: int) -> None:
        rule = await self.get_checkin_rule(rule_id)
        now_dt = utc_now()
        now = now_dt.isoformat()
        next_due_at = (
            next_due_at_for_rule(rule, after=now_dt).isoformat() if rule is not None else None
        )
        async with self.connection() as db:
            await db.execute(
                """
                UPDATE checkin_rules
                SET last_completed_at = ?, last_prompted_at = NULL, next_due_at = ?,
                    snoozed_until = NULL, updated_at = ?
                WHERE id = ?
                """,
                (now, next_due_at, now, rule_id),
            )
            await db.commit()

    async def complete_checkin(self, *, rule_id: int, user_id: int, note: str = "") -> None:
        rule = await self.get_checkin_rule(rule_id)
        now_dt = utc_now()
        now = now_dt.isoformat()
        next_due_at = (
            next_due_at_for_rule(rule, after=now_dt).isoformat() if rule is not None else None
        )
        async with self.connection() as db:
            await db.execute(
                """
                INSERT INTO checkin_completions (rule_id, user_id, note, completed_at)
                VALUES (?, ?, ?, ?)
                """,
                (rule_id, user_id, note, now),
            )
            await db.execute(
                """
                UPDATE checkin_rules
                SET last_completed_at = ?, last_prompted_at = NULL, next_due_at = ?,
                    snoozed_until = NULL, updated_at = ?
                WHERE id = ?
                """,
                (now, next_due_at, now, rule_id),
            )
            await db.commit()

    async def snooze_checkin_rule(self, *, guild_id: int, rule_id: int, minutes: float) -> bool:
        snoozed_until = (utc_now() + timedelta(minutes=minutes)).isoformat()
        async with self.connection() as db:
            cursor = await db.execute(
                """
                UPDATE checkin_rules
                SET snoozed_until = ?, last_prompted_at = NULL, updated_at = ?
                WHERE guild_id = ? AND id = ?
                """,
                (snoozed_until, iso_now(), guild_id, rule_id),
            )
            await db.commit()
            return cursor.rowcount > 0

    async def disable_checkin_rule(self, *, guild_id: int, rule_id: int) -> bool:
        async with self.connection() as db:
            cursor = await db.execute(
                """
                UPDATE checkin_rules
                SET enabled = 0, updated_at = ?
                WHERE guild_id = ? AND id = ?
                """,
                (iso_now(), guild_id, rule_id),
            )
            await db.commit()
            return cursor.rowcount > 0

    async def delete_checkin_rule(self, *, guild_id: int, rule_id: int) -> bool:
        async with self.connection() as db:
            cursor = await db.execute(
                "DELETE FROM checkin_rules WHERE guild_id = ? AND id = ?",
                (guild_id, rule_id),
            )
            await db.commit()
            return cursor.rowcount > 0

    async def update_checkin_rule(
        self,
        *,
        guild_id: int,
        rule_id: int,
        name: str | None = None,
        prompt: str | None = None,
        channel_id: int | None = None,
        interval_minutes: float | None = None,
        schedule_kind: str | None = None,
        timezone: str | None = None,
        time_of_day: str | None = None,
        weekday: int | None = None,
        day_of_month: int | None = None,
        dynamic_response: bool | None = None,
        ping_everyone: bool | None = None,
        enabled: bool | None = None,
    ) -> bool:
        rule = await self.get_checkin_rule(rule_id)
        if rule is None or rule.guild_id != guild_id:
            return False

        next_interval = interval_minutes if interval_minutes and interval_minutes > 0 else None
        effective_minutes = next_interval or rule.effective_interval_minutes
        next_kind = normalize_schedule_kind(schedule_kind or rule.schedule_kind)
        next_timezone = timezone or rule.timezone or DEFAULT_TIMEZONE
        next_time = normalize_time_of_day(time_of_day) if time_of_day is not None else rule.time_of_day
        next_weekday = weekday if weekday is not None else rule.weekday
        next_day_of_month = day_of_month if day_of_month is not None else rule.day_of_month
        next_due_at = compute_next_due_at(
            interval_minutes=effective_minutes,
            schedule_kind=next_kind,
            timezone=next_timezone,
            time_of_day=next_time,
            weekday=next_weekday,
            day_of_month=next_day_of_month,
            after=utc_now(),
        )

        updates: dict[str, Any] = {
            "interval_minutes": effective_minutes,
            "interval_hours": effective_minutes / 60,
            "schedule_kind": next_kind,
            "timezone": next_timezone,
            "time_of_day": next_time,
            "weekday": next_weekday,
            "day_of_month": next_day_of_month,
            "next_due_at": next_due_at.isoformat(),
            "snoozed_until": None,
            "last_prompted_at": None,
            "updated_at": iso_now(),
        }
        if name is not None and name.strip():
            updates["name"] = name.strip()
        if prompt is not None and prompt.strip():
            updates["prompt"] = prompt.strip()
        if channel_id is not None:
            updates["channel_id"] = channel_id
        if dynamic_response is not None:
            updates["dynamic_response"] = int(dynamic_response)
        if ping_everyone is not None:
            updates["ping_everyone"] = int(ping_everyone)
        if enabled is not None:
            updates["enabled"] = int(enabled)

        assignments = ", ".join(f"{key} = ?" for key in updates)
        async with self.connection() as db:
            cursor = await db.execute(
                f"UPDATE checkin_rules SET {assignments} WHERE guild_id = ? AND id = ?",
                [*updates.values(), guild_id, rule_id],
            )
            await db.commit()
            return cursor.rowcount > 0

    async def disable_expired_checkin_rule(self, *, rule_id: int) -> None:
        async with self.connection() as db:
            await db.execute(
                """
                UPDATE checkin_rules
                SET enabled = 0, updated_at = ?
                WHERE id = ? AND enabled = 1
                """,
                (iso_now(), rule_id),
            )
            await db.commit()

    async def set_previous_response(
        self, *, channel_id: int, user_id: int, response_id: str
    ) -> None:
        now = iso_now()
        async with self.connection() as db:
            await db.execute(
                """
                INSERT INTO conversations (channel_id, user_id, previous_response_id, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(channel_id, user_id) DO UPDATE SET
                    previous_response_id=excluded.previous_response_id,
                    updated_at=excluded.updated_at
                """,
                (channel_id, user_id, response_id, now),
            )
            await db.commit()

    async def get_previous_response(self, *, channel_id: int, user_id: int) -> str | None:
        async with self.connection() as db:
            cursor = await db.execute(
                """
                SELECT previous_response_id FROM conversations
                WHERE channel_id = ? AND user_id = ?
                """,
                (channel_id, user_id),
            )
            row = await cursor.fetchone()
        return row["previous_response_id"] if row else None

    @staticmethod
    def _search_terms(query: str) -> list[str]:
        stop_words = {
            "about",
            "after",
            "again",
            "also",
            "and",
            "anything",
            "check",
            "channel",
            "could",
            "from",
            "have",
            "history",
            "into",
            "just",
            "last",
            "message",
            "more",
            "that",
            "the",
            "this",
            "what",
            "when",
            "where",
            "with",
            "would",
        }
        terms = []
        for term in re.findall(r"[a-zA-Z0-9_]{3,}", query.lower()):
            if term not in stop_words and term not in terms:
                terms.append(term)
        return terms[:8]

    @staticmethod
    def _row_to_message(row: aiosqlite.Row) -> StoredMessage:
        return StoredMessage(
            message_id=row["message_id"],
            guild_id=row["guild_id"],
            channel_id=row["channel_id"],
            channel_name=row["channel_name"],
            author_id=row["author_id"],
            author_name=row["author_name"],
            is_bot=bool(row["is_bot"]),
            content=row["content"],
            attachments_json=row["attachments_json"],
            created_at=parse_dt(row["created_at"]) or utc_now(),
            edited_at=parse_dt(row["edited_at"]),
        )

    @staticmethod
    def _row_to_attachment(row: aiosqlite.Row) -> StoredAttachment:
        return StoredAttachment(
            attachment_id=row["attachment_id"],
            message_id=row["message_id"],
            guild_id=row["guild_id"],
            channel_id=row["channel_id"],
            channel_name=row["channel_name"],
            author_id=row["author_id"],
            filename=row["filename"],
            content_type=row["content_type"],
            size=row["size"],
            url=row["url"],
            local_path=row["local_path"],
            created_at=parse_dt(row["created_at"]) or utc_now(),
            ingested_at=parse_dt(row["ingested_at"]) or utc_now(),
        )

    @staticmethod
    def _row_to_attachment_chunk(row: aiosqlite.Row) -> StoredAttachmentChunk:
        return StoredAttachmentChunk(
            id=row["id"],
            attachment_id=row["attachment_id"],
            guild_id=row["guild_id"],
            channel_id=row["channel_id"],
            filename=row["filename"],
            page_number=row["page_number"],
            chunk_index=row["chunk_index"],
            text=row["text"],
            created_at=parse_dt(row["created_at"]) or utc_now(),
        )

    @staticmethod
    def _row_to_checkin(row: aiosqlite.Row) -> CheckinRule:
        columns = set(row.keys())
        interval_minutes = (
            row["interval_minutes"] if "interval_minutes" in columns else row["interval_hours"] * 60
        )
        return CheckinRule(
            id=row["id"],
            guild_id=row["guild_id"],
            channel_id=row["channel_id"],
            name=row["name"],
            interval_hours=row["interval_hours"],
            interval_minutes=interval_minutes or 0,
            prompt=row["prompt"],
            ping_everyone=bool(row["ping_everyone"]),
            dynamic_response=bool(row["dynamic_response"] if "dynamic_response" in columns else 0),
            schedule_kind=row["schedule_kind"] if "schedule_kind" in columns else "interval",
            timezone=row["timezone"] if "timezone" in columns else DEFAULT_TIMEZONE,
            time_of_day=row["time_of_day"] if "time_of_day" in columns else "",
            weekday=row["weekday"] if "weekday" in columns else None,
            day_of_month=row["day_of_month"] if "day_of_month" in columns else None,
            next_due_at=parse_dt(row["next_due_at"] if "next_due_at" in columns else None),
            snoozed_until=parse_dt(row["snoozed_until"] if "snoozed_until" in columns else None),
            enabled=bool(row["enabled"]),
            last_completed_at=parse_dt(row["last_completed_at"]),
            last_prompted_at=parse_dt(row["last_prompted_at"]),
            ends_at=parse_dt(row["ends_at"] if "ends_at" in columns else None),
            created_at=parse_dt(row["created_at"]) or utc_now(),
        )
