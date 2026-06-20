#!/usr/bin/env python3
from __future__ import annotations

import asyncio

from dom_bot.config import load_settings
from dom_bot.db import Database
from dom_bot.pdf_index import attachment_local_path, iter_pdf_text_chunks


PDF_INDEX_BATCH_CHUNKS = 25


async def main() -> None:
    settings = load_settings()
    db = Database(settings.database_path)
    await db.init()
    attachments = await db.recent_attachments(
        guild_id=settings.guild_id,
        limit=1000,
        supported_only=True,
    )
    indexed = 0
    skipped = 0
    for attachment in reversed(attachments):
        if not attachment.is_pdf:
            skipped += 1
            continue
        if await db.count_attachment_chunks(attachment.attachment_id):
            skipped += 1
            continue
        if attachment_local_path(attachment) is None:
            skipped += 1
            print(f"skipped {attachment.filename}: local PDF file is unavailable")
            continue
        await db.delete_attachment_chunks(attachment.attachment_id)
        count = 0
        batch: list[tuple[int, int, str]] = []
        for chunk in iter_pdf_text_chunks(attachment):
            batch.append(chunk)
            if len(batch) >= PDF_INDEX_BATCH_CHUNKS:
                await db.upsert_attachment_chunks(attachment, batch)
                count += len(batch)
                batch = []
        if batch:
            await db.upsert_attachment_chunks(attachment, batch)
            count += len(batch)
        if count == 0:
            await db.upsert_attachment_chunks(
                attachment,
                [(0, 0, "No extractable text was found in this PDF.")],
            )
            count = 1
        indexed += 1
        print(f"indexed {attachment.filename}: {count} chunks")
    print(f"done: indexed={indexed} skipped={skipped}")


if __name__ == "__main__":
    asyncio.run(main())
