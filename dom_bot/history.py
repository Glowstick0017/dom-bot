from __future__ import annotations

import logging
import re
from pathlib import Path

import discord

from .db import Database


LOG = logging.getLogger(__name__)
SUPPORTED_ATTACHMENT_EXTENSIONS = {".pdf", ".png", ".jpg", ".jpeg", ".webp", ".gif"}


def _safe_filename(filename: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "_", filename).strip("._")
    return cleaned[:120] or "attachment"


def _supported_attachment(attachment: discord.Attachment) -> bool:
    content_type = (attachment.content_type or "").lower()
    suffix = Path(attachment.filename).suffix.lower()
    return content_type == "application/pdf" or content_type.startswith("image/") or suffix in SUPPORTED_ATTACHMENT_EXTENSIONS


def _attachment_payload(message: discord.Message) -> list[dict[str, object]]:
    return [
        {
            "id": attachment.id,
            "filename": attachment.filename,
            "url": attachment.url,
            "content_type": attachment.content_type,
            "size": attachment.size,
        }
        for attachment in message.attachments
    ]


async def store_discord_message(
    db: Database,
    message: discord.Message,
    *,
    attachment_store_dir: Path | None = None,
    max_attachment_bytes: int | None = None,
) -> None:
    if message.guild is None:
        return
    await db.upsert_message(
        message_id=message.id,
        guild_id=message.guild.id,
        channel_id=message.channel.id,
        channel_name=getattr(message.channel, "name", "unknown"),
        author_id=message.author.id,
        author_name=message.author.display_name,
        is_bot=message.author.bot,
        content=message.content or "",
        attachments=_attachment_payload(message),
        created_at=message.created_at,
        edited_at=message.edited_at,
    )
    await store_message_attachments(
        db,
        message,
        attachment_store_dir=attachment_store_dir,
        max_attachment_bytes=max_attachment_bytes,
    )


async def store_message_attachments(
    db: Database,
    message: discord.Message,
    *,
    attachment_store_dir: Path | None,
    max_attachment_bytes: int | None,
) -> None:
    if message.guild is None or not message.attachments:
        return

    channel_name = getattr(message.channel, "name", "unknown")
    for attachment in message.attachments:
        local_path = ""
        if (
            attachment_store_dir is not None
            and _supported_attachment(attachment)
            and (max_attachment_bytes is None or attachment.size <= max_attachment_bytes)
        ):
            target_dir = attachment_store_dir / str(message.guild.id) / str(message.channel.id)
            target_dir.mkdir(parents=True, exist_ok=True)
            target_path = target_dir / f"{attachment.id}-{_safe_filename(attachment.filename)}"
            try:
                if not target_path.exists():
                    await attachment.save(target_path)
                local_path = str(target_path)
            except (discord.HTTPException, OSError) as exc:
                LOG.warning("Failed to save attachment %s: %s", attachment.id, exc)

        await db.upsert_attachment(
            attachment_id=attachment.id,
            message_id=message.id,
            guild_id=message.guild.id,
            channel_id=message.channel.id,
            channel_name=channel_name,
            author_id=message.author.id,
            filename=attachment.filename,
            content_type=attachment.content_type or "",
            size=attachment.size,
            url=attachment.url,
            local_path=local_path,
            created_at=message.created_at,
        )


async def backfill_text_channel(
    db: Database,
    channel: discord.TextChannel,
    *,
    attachment_store_dir: Path | None = None,
    max_attachment_bytes: int | None = None,
) -> tuple[int, str]:
    await db.mark_backfill_started(guild_id=channel.guild.id, channel_id=channel.id)
    count = 0
    error = ""
    try:
        async for message in channel.history(limit=None, oldest_first=True):
            await store_discord_message(
                db,
                message,
                attachment_store_dir=attachment_store_dir,
                max_attachment_bytes=max_attachment_bytes,
            )
            count += 1
    except (discord.Forbidden, discord.HTTPException) as exc:
        error = f"{exc.__class__.__name__}: {exc}"
        LOG.warning("Failed to backfill #%s: %s", channel.name, error)
    await db.mark_backfill_finished(
        guild_id=channel.guild.id,
        channel_id=channel.id,
        message_count=count,
        error=error,
    )
    return count, error
