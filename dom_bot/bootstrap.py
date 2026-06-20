from __future__ import annotations

import argparse
import asyncio
import logging

import discord

from .config import load_settings
from .db import Database
from .domain import DEFAULT_PROFILES, instructions_message
from .history import backfill_text_channel, store_discord_message


LOG = logging.getLogger(__name__)


def clean_channel_name(name: str) -> str:
    return "".join(ch.lower() if ch.isalnum() else "-" for ch in name).strip("-")[:90]


async def bootstrap(*, apply: bool, delete_defaults: bool, backfill_history: bool) -> None:
    settings = load_settings()
    db = Database(settings.database_path)
    await db.init()

    intents = discord.Intents.default()
    intents.message_content = settings.message_content_intent
    client = discord.Client(intents=intents)

    @client.event
    async def on_ready() -> None:
        try:
            guild = client.get_guild(settings.guild_id)
            if guild is None:
                raise RuntimeError(f"Bot is not connected to guild {settings.guild_id}.")

            operations: list[str] = []
            category = discord.utils.get(guild.categories, name=settings.category_name)
            if category is None:
                operations.append(f"Create category: {settings.category_name}")
                if apply:
                    category = await guild.create_category(settings.category_name)

            if delete_defaults:
                for channel in list(guild.channels):
                    if channel.name.lower() == "general":
                        operations.append(f"Delete default channel: {channel.name}")
                        if apply:
                            await channel.delete(reason="Dom Bot bootstrap replacing default channels")

            created_channels: dict[str, discord.TextChannel] = {}
            for profile in DEFAULT_PROFILES:
                channel_name = clean_channel_name(profile.discord_name)
                existing = discord.utils.get(guild.text_channels, name=channel_name)
                if existing:
                    channel = existing
                    operations.append(f"Reuse text channel: #{channel.name}")
                else:
                    operations.append(f"Create text channel: #{channel_name}")
                    if not apply:
                        continue
                    channel = await guild.create_text_channel(
                        channel_name,
                        category=category,
                        topic=profile.purpose[:1024],
                    )

                if apply:
                    created_channels[profile.name] = channel
                    await db.upsert_channel(
                        guild_id=guild.id,
                        channel_id=channel.id,
                        name=channel.name,
                        profile=profile.name,
                        purpose=profile.purpose,
                        ai_enabled=profile.ai_enabled,
                        respond_to_all=profile.respond_to_all,
                    )

            instructions_channel = created_channels.get("instructions")
            if apply and instructions_channel:
                sent = await instructions_channel.send(instructions_message(settings.command_prefix))
                await store_discord_message(
                    db,
                    sent,
                    attachment_store_dir=settings.attachment_store_dir,
                    max_attachment_bytes=settings.max_attachment_bytes,
                )
                operations.append("Posted instructions message.")

            if apply and backfill_history:
                for channel in guild.text_channels:
                    count, error = await backfill_text_channel(
                        db,
                        channel,
                        attachment_store_dir=settings.attachment_store_dir,
                        max_attachment_bytes=settings.max_attachment_bytes,
                    )
                    if error:
                        operations.append(f"Backfill #{channel.name}: failed after {count} messages")
                    else:
                        operations.append(f"Backfill #{channel.name}: stored {count} messages")

            mode = "APPLIED" if apply else "DRY RUN"
            print(f"{mode}:")
            for operation in operations:
                print(f"- {operation}")
        finally:
            await client.close()

    await client.start(settings.discord_token)


def main() -> None:
    parser = argparse.ArgumentParser(description="Bootstrap Dom Bot Discord channels.")
    parser.add_argument("--apply", action="store_true", help="Apply channel changes.")
    parser.add_argument(
        "--delete-defaults",
        action="store_true",
        help="Delete existing channels named general before creating managed channels.",
    )
    parser.add_argument(
        "--backfill-history",
        action="store_true",
        help="After applying, store all available text-channel history in SQLite.",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(
        bootstrap(
            apply=args.apply,
            delete_defaults=args.delete_defaults,
            backfill_history=args.backfill_history,
        )
    )


if __name__ == "__main__":
    main()
