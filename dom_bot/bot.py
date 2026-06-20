from __future__ import annotations

import asyncio
import logging
import queue
import re
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import discord
from discord import app_commands
from discord.ext import commands, tasks

from .ai import AIClient, AITurn, PlannedAction, format_messages, should_include_recent_files
from .config import Settings, load_settings
from .db import (
    CheckinRule,
    Database,
    StoredAttachment,
    normalize_schedule_kind,
    normalize_time_of_day,
)
from .domain import (
    DEFAULT_PROFILES,
    PROFILE_BY_DISCORD_NAME,
    instructions_message,
)
from .history import backfill_text_channel, store_discord_message
from .pdf_index import attachment_local_path, iter_pdf_text_chunks


LOG = logging.getLogger(__name__)
DISCORD_MESSAGE_LIMIT = 2000
DEFAULT_CHECKIN_COOLDOWN_MINUTES = 60
MESSAGE_AI_TIMEOUT_SECONDS = 120
DYNAMIC_CHECKIN_TIMEOUT_SECONDS = 45
PDF_INDEX_BATCH_CHUNKS = 25
PDF_INDEX_DOWNLOAD_LIMIT_BYTES = 300 * 1024 * 1024
PDF_DOWNLOAD_CHUNK_BYTES = 1024 * 1024
LOG_KINDS = [
    "diet",
    "workout",
    "ms_progress",
    "peptides",
    "blood_work",
    "supplements",
    "progress",
    "general",
]
WEEKDAY_BY_NAME = {
    "monday": 0,
    "mon": 0,
    "tuesday": 1,
    "tue": 1,
    "wednesday": 2,
    "wed": 2,
    "thursday": 3,
    "thu": 3,
    "friday": 4,
    "fri": 4,
    "saturday": 5,
    "sat": 5,
    "sunday": 6,
    "sun": 6,
}
FILE_INVENTORY_NOUNS = {
    "attachment",
    "attachments",
    "book",
    "books",
    "cookbook",
    "cookbooks",
    "document",
    "documents",
    "file",
    "files",
    "image",
    "images",
    "pdf",
    "pdfs",
}
FILE_INVENTORY_INTENTS = {
    "available",
    "have",
    "list",
    "memory",
    "remember",
    "show",
    "stored",
    "uploaded",
    "what",
    "which",
}
FILE_CONTENT_TERMS = {
    "breakfast",
    "cook",
    "dinner",
    "extract",
    "idea",
    "ideas",
    "ingredient",
    "ingredients",
    "lunch",
    "meal",
    "read",
    "recipe",
    "recipes",
    "summarize",
    "summary",
}


def clean_channel_name(name: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "-", name.strip().lower())
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip("-_")
    return cleaned[:90] or "new-channel"


def split_discord_message(text: str, limit: int = DISCORD_MESSAGE_LIMIT) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining)
            break
        split_at = remaining.rfind("\n", 0, limit)
        if split_at < limit // 2:
            split_at = limit
        chunks.append(remaining[:split_at].strip())
        remaining = remaining[split_at:].strip()
    return chunks


def is_file_inventory_request(message: str) -> bool:
    lowered = message.lower()
    explicit_phrases = (
        "file list",
        "files are stored",
        "files do you have",
        "files has in memory",
        "files in memory",
        "list attachments",
        "list cookbooks",
        "list files",
        "list pdfs",
        "show attachments",
        "show cookbooks",
        "show files",
        "show pdfs",
        "stored files",
        "uploaded files",
        "what attachments",
        "what cookbooks",
        "what files",
        "what pdfs",
        "which attachments",
        "which cookbooks",
        "which files",
        "which pdfs",
    )
    if any(phrase in lowered for phrase in explicit_phrases):
        return True

    terms = set(re.findall(r"[a-zA-Z0-9_]+", lowered))
    if not terms.intersection(FILE_INVENTORY_NOUNS):
        return False
    if not terms.intersection(FILE_INVENTORY_INTENTS):
        return False
    return not terms.intersection(FILE_CONTENT_TERMS)


def format_file_size(size: int) -> str:
    value = float(size)
    for unit in ("bytes", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            if unit == "bytes":
                return f"{int(value)} bytes"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} bytes"


def safe_attachment_filename(filename: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "_", filename).strip("._")
    return cleaned[:120] or "attachment"


def format_attachment_inventory_line(attachment: StoredAttachment) -> str:
    kind = "PDF" if attachment.is_pdf else "image" if attachment.is_image else "file"
    created = attachment.created_at.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
    return f"- `{attachment.filename}` ({kind}, {format_file_size(attachment.size)}, uploaded {created})"


class AttachmentDownloadError(RuntimeError):
    pass


class CheckinEditModal(discord.ui.Modal, title="Edit Reminder"):
    def __init__(self, bot: "DomBot", rule: CheckinRule):
        super().__init__(timeout=300)
        self.bot = bot
        self.rule = rule
        self.name_input = discord.ui.TextInput(
            label="Name",
            default=rule.name[:100],
            max_length=100,
            required=True,
        )
        self.prompt_input = discord.ui.TextInput(
            label="Prompt",
            default=rule.prompt[:1000],
            style=discord.TextStyle.paragraph,
            max_length=1000,
            required=True,
        )
        self.interval_input = discord.ui.TextInput(
            label="Interval minutes",
            default=f"{rule.effective_interval_minutes:g}",
            max_length=20,
            required=True,
        )
        self.time_input = discord.ui.TextInput(
            label="Time of day, optional",
            default=rule.time_of_day,
            placeholder="18:00",
            max_length=10,
            required=False,
        )
        self.add_item(self.name_input)
        self.add_item(self.prompt_input)
        self.add_item(self.interval_input)
        self.add_item(self.time_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            interval_minutes = float(str(self.interval_input.value).strip())
        except ValueError:
            await interaction.response.send_message("Interval minutes must be a number.", ephemeral=True)
            return
        if interval_minutes <= 0:
            await interaction.response.send_message("Interval minutes must be positive.", ephemeral=True)
            return
        time_of_day = str(self.time_input.value).strip()
        if time_of_day and not normalize_time_of_day(time_of_day):
            await interaction.response.send_message(
                "Time of day must look like `18:00` or `6pm`.", ephemeral=True
            )
            return
        ok = await self.bot.db.update_checkin_rule(
            guild_id=interaction.guild_id or self.bot.settings.guild_id,
            rule_id=self.rule.id,
            name=str(self.name_input.value).strip(),
            prompt=str(self.prompt_input.value).strip(),
            interval_minutes=interval_minutes,
            time_of_day=time_of_day,
            enabled=True,
        )
        await interaction.response.send_message(
            f"Updated reminder #{self.rule.id}." if ok else "Unknown reminder.",
            ephemeral=True,
        )


class CheckinActionView(discord.ui.View):
    def __init__(self, bot: "DomBot"):
        super().__init__(timeout=None)
        self.bot = bot

    @staticmethod
    def _rule_id_from_interaction(interaction: discord.Interaction) -> int | None:
        content = interaction.message.content if interaction.message else ""
        match = re.search(r"Rule #(\d+)", content)
        return int(match.group(1)) if match else None

    async def _rule_for_interaction(self, interaction: discord.Interaction) -> CheckinRule | None:
        rule_id = self._rule_id_from_interaction(interaction)
        if rule_id is None:
            return None
        rule = await self.bot.db.get_checkin_rule(rule_id)
        if rule is None or rule.guild_id != (interaction.guild_id or self.bot.settings.guild_id):
            return None
        return rule

    @discord.ui.button(label="Done", style=discord.ButtonStyle.success, custom_id="dombot:checkin:done")
    async def done(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        rule = await self._rule_for_interaction(interaction)
        if rule is None:
            await interaction.response.send_message("Unknown reminder.", ephemeral=True)
            return
        if rule.dynamic_response:
            await interaction.response.send_message(f"Acknowledged: {rule.name}", ephemeral=True)
            return
        else:
            await self.bot.db.complete_checkin(
                rule_id=rule.id, user_id=interaction.user.id, note="Completed from button."
            )
        await interaction.response.send_message(f"Marked done: {rule.name}", ephemeral=True)

    @discord.ui.button(
        label="Snooze", style=discord.ButtonStyle.secondary, custom_id="dombot:checkin:snooze"
    )
    async def snooze(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        rule = await self._rule_for_interaction(interaction)
        if rule is None:
            await interaction.response.send_message("Unknown reminder.", ephemeral=True)
            return
        await self.bot.db.snooze_checkin_rule(
            guild_id=rule.guild_id, rule_id=rule.id, minutes=60
        )
        await interaction.response.send_message(f"Snoozed for 1 hour: {rule.name}", ephemeral=True)

    @discord.ui.button(label="Stop", style=discord.ButtonStyle.danger, custom_id="dombot:checkin:stop")
    async def stop(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        rule = await self._rule_for_interaction(interaction)
        if rule is None:
            await interaction.response.send_message("Unknown reminder.", ephemeral=True)
            return
        await self.bot.db.disable_checkin_rule(guild_id=rule.guild_id, rule_id=rule.id)
        await interaction.response.send_message(f"Stopped reminder: {rule.name}", ephemeral=True)

    @discord.ui.button(label="Edit", style=discord.ButtonStyle.primary, custom_id="dombot:checkin:edit")
    async def edit(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        rule = await self._rule_for_interaction(interaction)
        if rule is None:
            await interaction.response.send_message("Unknown reminder.", ephemeral=True)
            return
        await interaction.response.send_modal(CheckinEditModal(self.bot, rule))

    @discord.ui.button(
        label="Details", style=discord.ButtonStyle.secondary, custom_id="dombot:checkin:details"
    )
    async def details(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        rule = await self._rule_for_interaction(interaction)
        if rule is None:
            await interaction.response.send_message("Unknown reminder.", ephemeral=True)
            return
        await interaction.response.send_message(self.bot._format_rule(rule), ephemeral=True)


class DomBot(commands.Bot):
    def __init__(self, settings: Settings):
        intents = discord.Intents.default()
        intents.message_content = settings.message_content_intent
        super().__init__(
            command_prefix=settings.command_prefix,
            intents=intents,
            help_command=None,
            allowed_mentions=discord.AllowedMentions(
                everyone=False, users=True, roles=False, replied_user=False
            ),
        )
        self.settings = settings
        self.db = Database(settings.database_path)
        self.ai = AIClient(settings, self.db)
        self.guild_object = discord.Object(id=settings.guild_id)
        self._commands_registered = False
        self._pdf_indexing: set[int] = set()

    async def setup_hook(self) -> None:
        await self.db.init()
        self.add_view(CheckinActionView(self))
        self._register_app_commands()
        self.tree.copy_global_to(guild=self.guild_object)
        synced = await self.tree.sync(guild=self.guild_object)
        LOG.info("Synced %s slash commands to guild %s.", len(synced), self.settings.guild_id)
        self.checkin_loop.start()

    async def close(self) -> None:
        if self.checkin_loop.is_running():
            self.checkin_loop.cancel()
        await super().close()

    async def on_ready(self) -> None:
        LOG.info("Logged in as %s (%s).", self.user, self.user.id if self.user else "unknown")

    async def store_message(self, message: discord.Message) -> None:
        await store_discord_message(
            self.db,
            message,
            attachment_store_dir=self.settings.attachment_store_dir,
            max_attachment_bytes=self.settings.max_attachment_bytes,
        )

    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None:
            return
        if message.guild.id != self.settings.guild_id:
            return
        await self.store_message(message)
        if message.author.bot:
            return

        if message.content.startswith(self.settings.command_prefix):
            await self.process_commands(message)
            return

        managed = await self.db.get_channel(message.channel.id)
        mentioned = self.user in message.mentions if self.user else False
        if managed is None or not managed.ai_enabled:
            if not mentioned:
                return
            await message.channel.send("Use `/setup_server` first so I know how to handle this channel.")
            return
        if not managed.respond_to_all and not mentioned:
            return

        content = message.content
        if mentioned and self.user:
            content = content.replace(self.user.mention, "").strip()
        current_attachments = await self.db.get_attachments_for_message(message.id)
        indexing = await self._schedule_pdf_indexing(
            current_attachments, notify_channel=message.channel
        )
        if not content:
            if current_attachments:
                files = ", ".join(attachment.filename for attachment in current_attachments[:5])
                indexing_note = " I am indexing PDF text now." if indexing else ""
                sent = await message.channel.send(
                    f"Stored attachment context: {files}.{indexing_note} "
                    "Ask me what to do with it when ready."
                )
                await self.store_message(sent)
            return
        if is_file_inventory_request(content):
            await self._send_file_inventory(
                message.channel,
                guild_id=message.guild.id,
                channel_id=message.channel.id,
            )
            return
        prompt_attachments = await self._attachments_for_file_prompt(
            guild_id=message.guild.id,
            channel_id=message.channel.id,
            channel_profile=managed.profile,
            message=content,
            current_attachments=current_attachments,
        )
        indexing = await self._schedule_pdf_indexing(
            prompt_attachments, notify_channel=message.channel
        )
        if indexing:
            await self._send_pdf_indexing_message(message.channel, indexing)
            return

        async with message.channel.typing():
            try:
                turn = await asyncio.wait_for(
                    self.ai.plan_turn(
                        guild_id=message.guild.id,
                        channel=managed,
                        user_id=message.author.id,
                        user_display_name=message.author.display_name,
                        message=content,
                        allow_actions=True,
                        attachments=current_attachments,
                    ),
                    timeout=MESSAGE_AI_TIMEOUT_SECONDS,
                )
                action_results = await self.execute_actions(
                    guild=message.guild,
                    source_channel=message.channel,
                    user=message.author,
                    managed_profile=managed.profile,
                    actions=turn.actions,
                )
            except TimeoutError:
                LOG.warning(
                    "Timed out handling message prompt in channel %s after %s seconds.",
                    message.channel.id,
                    MESSAGE_AI_TIMEOUT_SECONDS,
                )
                sent = await message.channel.send(
                    "That took too long, so I stopped processing it. "
                    "For stored files, use `/file_list` or ask `what files are stored here`."
                )
                await self.store_message(sent)
                return
            except Exception:
                LOG.exception("Failed to handle message prompt.")
                sent = await message.channel.send(
                    "I hit an error while handling that. Check the bot logs."
                )
                await self.store_message(sent)
                return

        await self.send_turn(message.channel.send, turn, action_results)

    async def on_message_edit(self, before: discord.Message, after: discord.Message) -> None:
        if after.guild is None or after.guild.id != self.settings.guild_id:
            return
        await self.store_message(after)

    @tasks.loop(minutes=1)
    async def checkin_loop(self) -> None:
        now = datetime.now(UTC)
        try:
            rules = await self.db.list_checkin_rules(self.settings.guild_id, enabled_only=True)
        except Exception:
            LOG.exception("Failed to load check-in rules.")
            return
        for rule in rules:
            try:
                await self._process_checkin_rule(rule, now)
            except Exception:
                LOG.exception("Failed to process check-in rule %s.", rule.id)

    @checkin_loop.before_loop
    async def before_checkin_loop(self) -> None:
        await self.wait_until_ready()

    async def _process_checkin_rule(self, rule: CheckinRule, now: datetime) -> None:
        if not rule.is_due(now, cooldown_minutes=DEFAULT_CHECKIN_COOLDOWN_MINUTES):
            if rule.is_expired(now):
                LOG.info("Disabling expired check-in rule %s: %s", rule.id, rule.name)
                await self.db.disable_expired_checkin_rule(rule_id=rule.id)
            return
        channel = self.get_channel(rule.channel_id)
        if not isinstance(channel, discord.TextChannel):
            return
        prefix = "@everyone " if rule.ping_everyone else ""
        if rule.dynamic_response:
            message = await self._generate_checkin_message(rule)
            message = f"{prefix}**{rule.name}**\nRule #{rule.id}\n{message}".strip()
            await self._send_checkin_text(
                channel, message, ping_everyone=rule.ping_everyone, with_buttons=True
            )
            await self.db.advance_checkin_rule(rule.id)
            return
        message = (
            f"{prefix}Check-in due: **{rule.name}**\n"
            f"Rule #{rule.id}\n"
            f"{rule.prompt}\n\n"
            f"Mark complete with `/checkin_done rule_id:{rule.id}`."
        )
        await self._send_checkin_text(
            channel, message, ping_everyone=rule.ping_everyone, with_buttons=True
        )
        await self.db.mark_checkin_prompted(rule.id)

    async def _generate_checkin_message(self, rule: CheckinRule) -> str:
        managed = await self.db.get_channel(rule.channel_id)
        if managed is None:
            return rule.prompt
        previous = await self.db.recent_generated_checkins(rule_id=rule.id, limit=10)
        previous_context = "\n".join(
            f"- {row['generated_at']}: {row['response'][:240]}" for row in previous
        )
        prompt = "\n".join(
            [
                "This is a scheduled generated reminder.",
                "Generate fresh content for the reminder below using the channel profile and stored history.",
                "Do not create stored actions. Keep the response concise and directly useful.",
                "Avoid repeating the previous generated responses listed below.",
                "",
                f"Reminder prompt: {rule.prompt}",
                "",
                "Previous generated responses:",
                previous_context or "- none",
            ]
        )
        try:
            turn = await asyncio.wait_for(
                self.ai.plan_turn(
                    guild_id=rule.guild_id,
                    channel=managed,
                    user_id=0,
                    user_display_name="Scheduled reminder",
                    message=prompt,
                    allow_actions=False,
                    attachments=[],
                ),
                timeout=DYNAMIC_CHECKIN_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            LOG.warning(
                "Timed out generating dynamic check-in response for rule %s after %s seconds.",
                rule.id,
                DYNAMIC_CHECKIN_TIMEOUT_SECONDS,
            )
            return rule.prompt
        except Exception:
            LOG.exception("Failed to generate dynamic check-in response for rule %s.", rule.id)
            return rule.prompt
        response = turn.reply.strip() or rule.prompt
        await self.db.add_generated_checkin(
            rule_id=rule.id,
            guild_id=rule.guild_id,
            channel_id=rule.channel_id,
            prompt=rule.prompt,
            response=response,
        )
        return response

    async def _send_checkin_text(
        self,
        channel: discord.TextChannel,
        text: str,
        *,
        ping_everyone: bool,
        with_buttons: bool = False,
    ) -> None:
        for index, chunk in enumerate(split_discord_message(text)):
            sent = await channel.send(
                chunk,
                allowed_mentions=discord.AllowedMentions(
                    everyone=ping_everyone if index == 0 else False
                ),
                view=CheckinActionView(self) if with_buttons and index == 0 else None,
            )
            await self.store_message(sent)

    async def _send_file_inventory(
        self,
        channel: discord.abc.Messageable,
        *,
        guild_id: int,
        channel_id: int,
        limit: int = 20,
    ) -> None:
        attachments = await self.db.recent_attachments(
            guild_id=guild_id,
            channel_id=channel_id,
            limit=limit,
            supported_only=False,
        )
        if not attachments:
            sent = await channel.send("No stored files found for this channel yet.")
            await self.store_message(sent)
            return
        lines = [
            f"Stored files in this channel, newest first. Showing up to {limit}:",
            *[format_attachment_inventory_line(attachment) for attachment in attachments],
        ]
        for chunk in split_discord_message("\n".join(lines)):
            sent = await channel.send(chunk)
            await self.store_message(sent)

    async def _attachments_for_file_prompt(
        self,
        *,
        guild_id: int,
        channel_id: int,
        channel_profile: str,
        message: str,
        current_attachments: list[StoredAttachment],
        limit: int = 3,
    ) -> list[StoredAttachment]:
        selected: list[StoredAttachment] = []
        seen: set[int] = set()

        def add_many(items: list[StoredAttachment]) -> None:
            for item in items:
                if item.attachment_id in seen or not item.supported_for_ai:
                    continue
                selected.append(item)
                seen.add(item.attachment_id)

        add_many(current_attachments)
        if (
            current_attachments or should_include_recent_files(message, channel_profile)
        ) and len(selected) < limit:
            add_many(
                await self.db.recent_attachments(
                    guild_id=guild_id,
                    channel_id=channel_id,
                    limit=limit,
                    supported_only=True,
                )
            )
        return selected[:limit]

    async def _schedule_pdf_indexing(
        self,
        attachments: list[StoredAttachment],
        *,
        notify_channel: discord.abc.Messageable | None = None,
    ) -> list[StoredAttachment]:
        pending: list[StoredAttachment] = []
        for attachment in attachments:
            if not attachment.is_pdf:
                continue
            if attachment.attachment_id in self._pdf_indexing:
                pending.append(attachment)
                continue
            chunk_count = await self.db.count_attachment_chunks(attachment.attachment_id)
            if chunk_count:
                first_chunk = await self.db.first_attachment_chunk_text(attachment.attachment_id)
                stale_missing_file_placeholder = (
                    chunk_count == 1
                    and first_chunk == "No extractable text was found in this PDF."
                    and attachment_local_path(attachment) is None
                )
                if not stale_missing_file_placeholder:
                    continue
                await self.db.delete_attachment_chunks(attachment.attachment_id)
            if await self.db.count_attachment_chunks(attachment.attachment_id):
                continue
            pending.append(attachment)
            self._pdf_indexing.add(attachment.attachment_id)
            task = asyncio.create_task(self._index_pdf_attachment(attachment, notify_channel))
            task.add_done_callback(
                lambda done, attachment_id=attachment.attachment_id: self._pdf_indexing.discard(
                    attachment_id
                )
            )
        return pending

    async def _ensure_pdf_available_for_indexing(
        self, attachment: StoredAttachment
    ) -> StoredAttachment:
        if attachment_local_path(attachment) is not None:
            return attachment
        if self.settings.attachment_store_dir is None or not attachment.url:
            return attachment
        download_limit = self._pdf_index_download_limit_bytes()
        if attachment.size > download_limit:
            LOG.warning(
                "PDF attachment %s is too large to download for indexing: %s bytes.",
                attachment.attachment_id,
                attachment.size,
            )
            return attachment

        target_dir = (
            self.settings.attachment_store_dir / str(attachment.guild_id) / str(attachment.channel_id)
        )
        target_path = target_dir / f"{attachment.attachment_id}-{safe_attachment_filename(attachment.filename)}"
        try:
            if not target_path.exists():
                target_dir.mkdir(parents=True, exist_ok=True)
                await asyncio.to_thread(
                    self._download_attachment_url,
                    attachment.url,
                    target_path,
                    download_limit,
                )
            await self.db.set_attachment_local_path(attachment.attachment_id, str(target_path))
            return replace(attachment, local_path=str(target_path))
        except AttachmentDownloadError as exc:
            LOG.warning(
                "Could not download PDF attachment %s for indexing: %s",
                attachment.attachment_id,
                exc,
            )
            return attachment

    @staticmethod
    def _download_attachment_url(url: str, target_path: Path, download_limit: int) -> None:
        request = Request(url, headers={"User-Agent": "dom-bot"})
        total = 0
        try:
            with urlopen(request, timeout=60) as response, target_path.open("wb") as output:
                while True:
                    data = response.read(PDF_DOWNLOAD_CHUNK_BYTES)
                    if not data:
                        break
                    total += len(data)
                    if total > download_limit:
                        raise AttachmentDownloadError(
                            f"download exceeded {format_file_size(download_limit)}"
                        )
                    output.write(data)
        except (HTTPError, URLError, OSError, TimeoutError) as exc:
            target_path.unlink(missing_ok=True)
            raise AttachmentDownloadError(str(exc)) from exc
        except AttachmentDownloadError:
            target_path.unlink(missing_ok=True)
            raise

    def _pdf_index_download_limit_bytes(self) -> int:
        return max(PDF_INDEX_DOWNLOAD_LIMIT_BYTES, self.settings.max_attachment_bytes)

    def _pdf_unavailable_message(self, attachment: StoredAttachment) -> str:
        download_limit = self._pdf_index_download_limit_bytes()
        if attachment.size > download_limit:
            return (
                f"`{attachment.filename}` is {format_file_size(attachment.size)}, which is larger "
                f"than the indexing download limit of {format_file_size(download_limit)}."
            )
        return (
            f"`{attachment.filename}` was not saved locally and could not be downloaded again from Discord. "
            "Re-upload the PDF and I will try indexing it again."
        )

    async def _index_pdf_attachment(
        self,
        attachment: StoredAttachment,
        notify_channel: discord.abc.Messageable | None = None,
    ) -> None:
        indexed = 0
        try:
            attachment = await self._ensure_pdf_available_for_indexing(attachment)
            if attachment_local_path(attachment) is None:
                message = self._pdf_unavailable_message(attachment)
                LOG.warning("Could not index PDF attachment %s: %s", attachment.attachment_id, message)
                if notify_channel is not None:
                    sent = await notify_channel.send(f"I could not index {message}")
                    await self.store_message(sent)
                return

            await self.db.delete_attachment_chunks(attachment.attachment_id)
            batch_queue: queue.Queue[list[tuple[int, int, str]] | None] = queue.Queue(maxsize=4)
            producer = asyncio.create_task(
                asyncio.to_thread(self._produce_pdf_chunk_batches, attachment, batch_queue)
            )
            while True:
                batch = await asyncio.to_thread(batch_queue.get)
                if batch is None:
                    break
                await self.db.upsert_attachment_chunks(attachment, batch)
                indexed += len(batch)
            await producer
            if indexed == 0:
                await self.db.upsert_attachment_chunks(
                    attachment,
                    [(0, 0, "No extractable text was found in this PDF.")],
                )
                indexed = 1
            LOG.info(
                "Indexed PDF attachment %s into %s chunks.",
                attachment.attachment_id,
                indexed,
            )
            if notify_channel is not None:
                sent = await notify_channel.send(
                    f"Finished indexing `{attachment.filename}`: {indexed} searchable chunks. "
                    "You can ask questions about it now."
                )
                await self.store_message(sent)
        except Exception:
            LOG.exception("Failed to index PDF attachment %s.", attachment.attachment_id)
            if notify_channel is not None:
                sent = await notify_channel.send(
                    f"I could not finish indexing `{attachment.filename}`. Check the bot logs."
                )
                await self.store_message(sent)

    @staticmethod
    def _produce_pdf_chunk_batches(
        attachment: StoredAttachment,
        batch_queue: queue.Queue[list[tuple[int, int, str]] | None],
    ) -> None:
        batch: list[tuple[int, int, str]] = []
        try:
            for chunk in iter_pdf_text_chunks(attachment):
                batch.append(chunk)
                if len(batch) >= PDF_INDEX_BATCH_CHUNKS:
                    batch_queue.put(batch)
                    batch = []
            if batch:
                batch_queue.put(batch)
        finally:
            batch_queue.put(None)

    async def _send_pdf_indexing_message(
        self,
        channel: discord.abc.Messageable,
        attachments: list[StoredAttachment],
    ) -> None:
        files = ", ".join(attachment.filename for attachment in attachments[:3])
        suffix = "" if len(attachments) <= 3 else f" and {len(attachments) - 3} more"
        sent = await channel.send(
            f"I am indexing PDF text for {files}{suffix}. I will post here when it is ready."
        )
        await self.store_message(sent)

    async def create_managed_channel(
        self,
        guild: discord.Guild,
        *,
        name: str,
        profile: str,
        purpose: str,
    ) -> discord.TextChannel:
        channel_name = clean_channel_name(name)
        category = discord.utils.get(guild.categories, name=self.settings.category_name)
        if category is None:
            category = await guild.create_category(self.settings.category_name)
        existing = discord.utils.get(guild.text_channels, name=channel_name)
        channel = existing or await guild.create_text_channel(
            channel_name,
            category=category,
            topic=purpose[:1024],
        )
        await self.db.upsert_channel(
            guild_id=guild.id,
            channel_id=channel.id,
            name=channel.name,
            profile=profile,
            purpose=purpose,
            ai_enabled=True,
            respond_to_all=True,
        )
        return channel

    async def setup_default_channels(
        self, guild: discord.Guild, *, delete_defaults: bool = False
    ) -> list[str]:
        results: list[str] = []
        if delete_defaults:
            for channel in list(guild.channels):
                if channel.name.lower() == "general":
                    await channel.delete(reason="Dom Bot server bootstrap replacing default channels")
                    results.append(f"Deleted #{channel.name}")

        created: dict[str, discord.TextChannel] = {}
        for profile in DEFAULT_PROFILES:
            channel = await self.create_managed_channel(
                guild,
                name=profile.discord_name,
                profile=profile.name,
                purpose=profile.purpose,
            )
            created[profile.name] = channel
            results.append(f"Ready #{channel.name}")

        instructions = created.get("instructions")
        if instructions:
            sent = await instructions.send(instructions_message(self.settings.command_prefix))
            await self.store_message(sent)
        return results

    async def backfill_history(
        self,
        guild: discord.Guild,
        *,
        target_channel: discord.TextChannel | None = None,
        all_channels: bool = True,
    ) -> list[str]:
        if target_channel is not None:
            channels = [target_channel]
        elif all_channels:
            channels = list(guild.text_channels)
        else:
            managed = await self.db.list_channels(guild.id)
            managed_ids = {channel.channel_id for channel in managed}
            channels = [channel for channel in guild.text_channels if channel.id in managed_ids]

        results: list[str] = []
        for channel in channels:
            count, error = await backfill_text_channel(
                self.db,
                channel,
                attachment_store_dir=self.settings.attachment_store_dir,
                max_attachment_bytes=self.settings.max_attachment_bytes,
            )
            if error:
                results.append(f"#{channel.name}: failed after {count} messages ({error})")
            else:
                results.append(f"#{channel.name}: stored {count} messages")
        return results

    async def execute_actions(
        self,
        *,
        guild: discord.Guild,
        source_channel: discord.abc.Messageable,
        user: discord.Member | discord.User,
        managed_profile: str,
        actions: list[PlannedAction],
    ) -> list[str]:
        results: list[str] = []
        can_manage = isinstance(user, discord.Member) and user.guild_permissions.manage_guild
        source_channel_id = getattr(source_channel, "id", None)
        if source_channel_id is None:
            return ["Could not execute actions because the source channel has no id."]
        for action in actions:
            if action.type == "none":
                continue
            if action.type == "add_grocery_item":
                item = action.title or action.value
                if not item:
                    continue
                channel_id = await self._channel_id_for_profile(guild.id, "grocery")
                await self.db.add_grocery_item(
                    guild_id=guild.id,
                    channel_id=channel_id or source_channel_id,
                    user_id=user.id,
                    item=item,
                    quantity=action.quantity,
                )
                results.append(f"Added grocery item: {item}")
            elif action.type == "log_record":
                title = action.title or action.notes or action.value
                if not title:
                    continue
                await self.db.add_record(
                    guild_id=guild.id,
                    channel_id=source_channel_id,
                    user_id=user.id,
                    kind=action.kind or managed_profile,
                    title=title,
                    value=action.value,
                    unit=action.unit,
                    notes=action.notes,
                )
                results.append(f"Logged {action.kind or managed_profile}: {title}")
            elif action.type == "mark_checkin":
                rule = await self._matching_checkin_rule(
                    guild_id=guild.id,
                    channel_id=source_channel_id,
                    name=action.title or action.prompt,
                )
                if rule:
                    await self.db.complete_checkin(rule_id=rule.id, user_id=user.id, note=action.notes)
                    results.append(f"Completed check-in: {rule.name}")
            elif action.type == "create_checkin_rule":
                if not can_manage:
                    results.append("Skipped check-in rule creation: requires Manage Server permission.")
                    continue
                interval_minutes = self._interval_minutes_from_parts(
                    minutes=action.minutes,
                    hours=action.hours,
                    days=action.days,
                    months=action.months,
                )
                if interval_minutes <= 0 or not action.prompt:
                    continue
                schedule_kind = self._schedule_kind_for(
                    schedule_kind=action.schedule_kind,
                    days=action.days,
                    months=action.months,
                    time_of_day=action.time_of_day,
                    weekday=action.weekday,
                    day_of_month=action.day_of_month,
                )
                rule_id = await self.db.create_checkin_rule(
                    guild_id=guild.id,
                    channel_id=source_channel_id,
                    name=action.title or "Check-in",
                    interval_minutes=interval_minutes,
                    duration_minutes=action.duration_minutes,
                    prompt=action.prompt,
                    ping_everyone=True,
                    created_by=user.id,
                    dynamic_response=action.dynamic_response,
                    schedule_kind=schedule_kind,
                    timezone=action.timezone or self.settings.default_timezone,
                    time_of_day=action.time_of_day,
                    weekday=action.weekday,
                    day_of_month=action.day_of_month,
                )
                results.append(
                    f"Created check-in rule #{rule_id} every "
                    f"{self._format_interval(interval_minutes)}"
                    f"{' with generated reminders' if action.dynamic_response else ''}."
                )
            elif action.type == "manage_checkin_rule":
                if not can_manage:
                    results.append("Skipped reminder management: requires Manage Server permission.")
                    continue
                result = await self._manage_checkin_action(
                    guild=guild,
                    source_channel=source_channel,
                    action=action,
                )
                if result:
                    results.append(result)
            elif action.type == "create_channel":
                if not can_manage or managed_profile != "management":
                    results.append("Skipped channel creation: use #management with Manage Server permission.")
                    continue
                purpose = action.notes or action.prompt or "User-created managed channel."
                channel = await self.create_managed_channel(
                    guild,
                    name=action.channel_name or action.title,
                    profile=action.profile or "custom",
                    purpose=purpose,
                )
                results.append(f"Created managed channel #{channel.name}.")
        return results

    async def send_turn(
        self,
        send: Callable[..., Awaitable[discord.Message]],
        turn: AITurn,
        action_results: list[str],
    ) -> None:
        parts = []
        if turn.reply:
            parts.append(turn.reply)
        if action_results:
            parts.append("Actions:\n" + "\n".join(f"- {result}" for result in action_results))
        if turn.safety_flags:
            parts.append("Safety notes:\n" + "\n".join(f"- {flag}" for flag in turn.safety_flags))
        text = "\n\n".join(parts) or "Done."
        for chunk in split_discord_message(text):
            sent = await send(chunk)
            if isinstance(sent, discord.Message):
                await self.store_message(sent)

    async def build_summary(
        self,
        *,
        guild_id: int,
        channel: discord.TextChannel | None,
        period: str,
        question: str,
    ) -> str:
        period_key = period.strip().lower()
        days = {"day": 1, "daily": 1, "week": 7, "weekly": 7, "month": 30, "monthly": 30}.get(
            period_key, 7
        )
        since = datetime.now(UTC) - timedelta(days=days)
        channel_id = channel.id if channel else None
        messages = await self.db.messages_since(
            guild_id=guild_id, channel_id=channel_id, since=since, limit=200
        )
        records = await self.db.records_since(
            guild_id=guild_id, channel_id=channel_id, since=since, limit=200
        )
        record_context = "\n".join(
            f"- {row['created_at']} {row['kind']}: {row['title']} {row['value']} {row['unit']} {row['notes']}".strip()
            for row in records
        )
        prompt = "\n".join(
            [
                f"Summarize the last {days} days for "
                f"{'#' + channel.name if channel else 'the whole server'}.",
                "Focus on useful trends, unresolved items, and practical next steps.",
                f"Specific question: {question}" if question else "",
                "",
                "Stored records:",
                record_context or "- none",
                "",
                "Stored message history:",
                format_messages(messages, include_channel=channel is None) or "- none",
            ]
        )
        managed = await self.db.get_channel(channel.id) if channel else None
        if managed is None:
            managed = await self._first_managed_channel(guild_id)
        if managed is None:
            return "No managed channel context is available yet."
        try:
            return await asyncio.wait_for(
                self.ai.ask_plain(channel=managed, message=prompt, allow_actions=False),
                timeout=MESSAGE_AI_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            LOG.warning("Timed out building summary after %s seconds.", MESSAGE_AI_TIMEOUT_SECONDS)
            return "That summary took too long, so I stopped processing it. Try a shorter period or narrower question."

    async def _channel_id_for_profile(self, guild_id: int, profile: str) -> int | None:
        channels = await self.db.list_channels(guild_id)
        for channel in channels:
            if channel.profile == profile:
                return channel.channel_id
        return None

    async def _first_managed_channel(self, guild_id: int):
        channels = await self.db.list_channels(guild_id)
        return channels[0] if channels else None

    async def _matching_checkin_rule(
        self, *, guild_id: int, channel_id: int, name: str
    ) -> CheckinRule | None:
        rules = await self.db.list_checkin_rules(guild_id, channel_id=channel_id, enabled_only=True)
        if not rules:
            return None
        if len(rules) == 1 or not name:
            return rules[0]
        lowered = name.lower()
        for rule in rules:
            if lowered in rule.name.lower() or rule.name.lower() in lowered:
                return rule
        return None

    async def _matching_checkin_rule_any_channel(
        self, *, guild_id: int, preferred_channel_id: int, query: str, rule_id: int = 0
    ) -> CheckinRule | None:
        if rule_id:
            rule = await self.db.get_checkin_rule(rule_id)
            if rule and rule.guild_id == guild_id:
                return rule
        rules = await self.db.list_checkin_rules(guild_id, channel_id=preferred_channel_id)
        if not rules:
            rules = await self.db.list_checkin_rules(guild_id)
        if not rules:
            return None
        if len(rules) == 1 and not query:
            return rules[0]
        lowered = query.lower().strip()
        if not lowered:
            enabled = [rule for rule in rules if rule.enabled]
            return enabled[0] if len(enabled) == 1 else None
        best: tuple[int, CheckinRule] | None = None
        for rule in rules:
            haystack = f"{rule.name} {rule.prompt}".lower()
            score = 0
            if lowered in haystack:
                score += 10
            for term in re.findall(r"[a-zA-Z0-9_]{3,}", lowered):
                if term in haystack:
                    score += 1
            if score and (best is None or score > best[0]):
                best = (score, rule)
        return best[1] if best else None

    async def _manage_checkin_action(
        self,
        *,
        guild: discord.Guild,
        source_channel: discord.abc.Messageable,
        action: PlannedAction,
    ) -> str:
        source_channel_id = getattr(source_channel, "id", 0)
        query = action.title or action.prompt or action.notes
        rule = await self._matching_checkin_rule_any_channel(
            guild_id=guild.id,
            preferred_channel_id=source_channel_id,
            query=query,
            rule_id=action.rule_id,
        )
        if rule is None:
            return "Could not find a matching reminder."

        operation = (action.operation or "update").lower()
        if operation in {"delete", "remove", "stop"}:
            await self.db.delete_checkin_rule(guild_id=guild.id, rule_id=rule.id)
            return f"Removed reminder #{rule.id}: {rule.name}"
        if operation in {"disable"}:
            await self.db.disable_checkin_rule(guild_id=guild.id, rule_id=rule.id)
            return f"Disabled reminder #{rule.id}: {rule.name}"
        if operation in {"pause", "snooze"}:
            minutes = self._interval_minutes_from_parts(
                minutes=action.minutes or action.duration_minutes,
                hours=action.hours,
                days=action.days,
                months=action.months,
            )
            if minutes <= 0:
                minutes = 60
            await self.db.snooze_checkin_rule(guild_id=guild.id, rule_id=rule.id, minutes=minutes)
            return f"Paused reminder #{rule.id} for {self._format_interval(minutes)}."
        if operation == "enable":
            await self.db.update_checkin_rule(guild_id=guild.id, rule_id=rule.id, enabled=True)
            return f"Enabled reminder #{rule.id}: {rule.name}"

        target_channel_id = None
        if action.channel_name:
            target_name = clean_channel_name(action.channel_name)
            channel = discord.utils.get(guild.text_channels, name=target_name)
            target_channel_id = channel.id if channel else None
        interval_minutes = self._interval_minutes_from_parts(
            minutes=action.minutes,
            hours=action.hours,
            days=action.days,
            months=action.months,
        )
        schedule_kind = self._schedule_kind_for(
            schedule_kind=action.schedule_kind,
            days=action.days,
            months=action.months,
            time_of_day=action.time_of_day,
            weekday=action.weekday,
            day_of_month=action.day_of_month,
        )
        await self.db.update_checkin_rule(
            guild_id=guild.id,
            rule_id=rule.id,
            name=action.title if action.title and action.title != rule.name else None,
            prompt=action.prompt if action.prompt and action.prompt != query else None,
            channel_id=target_channel_id,
            interval_minutes=interval_minutes if interval_minutes > 0 else None,
            schedule_kind=schedule_kind,
            timezone=action.timezone or self.settings.default_timezone,
            time_of_day=action.time_of_day if action.time_of_day else None,
            weekday=action.weekday,
            day_of_month=action.day_of_month,
            dynamic_response=action.dynamic_response if action.dynamic_response else None,
            enabled=True,
        )
        return f"Updated reminder #{rule.id}: {rule.name}"

    def _register_app_commands(self) -> None:
        if self._commands_registered:
            return
        self._commands_registered = True

        async def ensure_allowed(interaction: discord.Interaction) -> bool:
            if interaction.guild is None or interaction.guild.id != self.settings.guild_id:
                await interaction.response.send_message(
                    "This bot is configured for a different server.", ephemeral=True
                )
                return False
            return True

        async def ensure_manage_guild(interaction: discord.Interaction) -> bool:
            if not await ensure_allowed(interaction):
                return False
            user = interaction.user
            if not isinstance(user, discord.Member) or not user.guild_permissions.manage_guild:
                await interaction.response.send_message(
                    "This command requires Manage Server permission.", ephemeral=True
                )
                return False
            return True

        @app_commands.command(name="setup_server", description="Create the standard Dom Bot channel layout.")
        @app_commands.describe(delete_defaults="Delete existing #general text/voice channels first.")
        async def setup_server(interaction: discord.Interaction, delete_defaults: bool = False) -> None:
            if not await ensure_manage_guild(interaction):
                return
            await interaction.response.defer(thinking=True, ephemeral=True)
            assert interaction.guild is not None
            results = await self.setup_default_channels(
                interaction.guild, delete_defaults=delete_defaults
            )
            await interaction.followup.send("\n".join(results), ephemeral=True)

        @app_commands.command(name="instructions", description="Post the bot instructions in this channel.")
        async def instructions(interaction: discord.Interaction) -> None:
            if not await ensure_allowed(interaction):
                return
            await interaction.response.send_message(
                instructions_message(self.settings.command_prefix), ephemeral=False
            )

        @app_commands.command(name="channel_create", description="Create a new managed text channel.")
        @app_commands.describe(
            name="Discord channel name.",
            purpose="What this channel should manage.",
            profile="Routing profile name, for example diet, workout, supplements, or custom.",
        )
        async def channel_create(
            interaction: discord.Interaction,
            name: str,
            purpose: str,
            profile: str = "custom",
        ) -> None:
            if not await ensure_manage_guild(interaction):
                return
            await interaction.response.defer(thinking=True, ephemeral=True)
            assert interaction.guild is not None
            channel = await self.create_managed_channel(
                interaction.guild, name=name, profile=profile, purpose=purpose
            )
            await interaction.followup.send(f"Created managed channel #{channel.name}.", ephemeral=True)

        @app_commands.command(name="channel_list", description="List managed channels.")
        async def channel_list(interaction: discord.Interaction) -> None:
            if not await ensure_allowed(interaction):
                return
            channels = await self.db.list_channels(interaction.guild_id or self.settings.guild_id)
            if not channels:
                await interaction.response.send_message("No managed channels yet.", ephemeral=True)
                return
            lines = [
                f"- <#{channel.channel_id}>: `{channel.profile}` - {channel.purpose}"
                for channel in channels
            ]
            await interaction.response.send_message("\n".join(lines), ephemeral=True)

        @app_commands.command(
            name="history_backfill",
            description="Store Discord history for one channel or all text channels.",
        )
        @app_commands.describe(
            channel="Optional channel. Leave blank to backfill all text channels.",
            all_channels="Backfill all text channels instead of only managed channels.",
        )
        async def history_backfill(
            interaction: discord.Interaction,
            channel: discord.TextChannel | None = None,
            all_channels: bool = True,
        ) -> None:
            if not await ensure_manage_guild(interaction):
                return
            await interaction.response.defer(thinking=True, ephemeral=True)
            assert interaction.guild is not None
            results = await self.backfill_history(
                interaction.guild,
                target_channel=channel,
                all_channels=all_channels,
            )
            body = "\n".join(results) or "No channels found."
            await interaction.followup.send(body[:1900], ephemeral=True)

        @app_commands.command(
            name="history_status",
            description="Show stored Discord history counts and latest backfill runs.",
        )
        async def history_status(interaction: discord.Interaction) -> None:
            if not await ensure_allowed(interaction):
                return
            guild_id = interaction.guild_id or self.settings.guild_id
            total = await self.db.count_messages(guild_id=guild_id)
            attachment_total = await self.db.count_attachments(guild_id=guild_id)
            backfills = await self.db.list_backfills(guild_id)
            lines = [
                f"Stored messages across server: {total}",
                f"Stored PDF/image/file attachments: {attachment_total}",
            ]
            for row in backfills[:12]:
                lines.append(
                    f"- <#{row['channel_id']}>: {row['status']}, "
                    f"{row['message_count']} messages, finished {row['finished_at'] or 'not yet'}"
                )
            await interaction.response.send_message("\n".join(lines), ephemeral=True)

        @app_commands.command(
            name="file_list",
            description="List recent readable PDFs/images for this channel.",
        )
        async def file_list(interaction: discord.Interaction) -> None:
            if not await ensure_allowed(interaction):
                return
            assert interaction.channel is not None
            attachments = await self.db.recent_attachments(
                guild_id=interaction.guild_id or self.settings.guild_id,
                channel_id=interaction.channel.id,
                limit=10,
                supported_only=True,
            )
            if not attachments:
                await interaction.response.send_message(
                    "No readable PDFs/images stored for this channel yet.", ephemeral=True
                )
                return
            lines = [
                format_attachment_inventory_line(attachment)
                for attachment in attachments
            ]
            await interaction.response.send_message("\n".join(lines), ephemeral=True)

        @app_commands.command(
            name="file_ask",
            description="Ask about recent PDFs/images in this channel.",
        )
        @app_commands.describe(
            prompt="Question for the assistant, for example recipe ideas from a cookbook.",
            files="How many recent files from this channel to include.",
        )
        async def file_ask(
            interaction: discord.Interaction,
            prompt: str,
            files: app_commands.Range[int, 1, 3] = 1,
        ) -> None:
            if not await ensure_allowed(interaction):
                return
            await interaction.response.defer(thinking=True)
            assert interaction.channel is not None
            managed = await self._managed_or_default(interaction)
            attachments = await self.db.recent_attachments(
                guild_id=interaction.guild_id or self.settings.guild_id,
                channel_id=interaction.channel.id,
                limit=files,
                supported_only=True,
            )
            if not attachments:
                await interaction.followup.send("No readable PDFs/images found in this channel.")
                return
            indexing = await self._schedule_pdf_indexing(
                attachments,
                notify_channel=interaction.channel,
            )
            if indexing:
                files_text = ", ".join(attachment.filename for attachment in indexing[:3])
                await interaction.followup.send(
                    f"I am indexing PDF text for {files_text}. "
                    "I will post here when it is ready."
                )
                return
            try:
                turn = await asyncio.wait_for(
                    self.ai.plan_turn(
                        guild_id=interaction.guild_id or self.settings.guild_id,
                        channel=managed,
                        user_id=interaction.user.id,
                        user_display_name=interaction.user.display_name,
                        message=prompt,
                        allow_actions=False,
                        attachments=attachments,
                    ),
                    timeout=MESSAGE_AI_TIMEOUT_SECONDS,
                )
            except TimeoutError:
                LOG.warning("Timed out handling /file_ask after %s seconds.", MESSAGE_AI_TIMEOUT_SECONDS)
                await interaction.followup.send(
                    "That file question took too long, so I stopped processing it. Try one file or a narrower question."
                )
                return
            await self.send_turn(interaction.followup.send, turn, [])

        @app_commands.command(name="ai_ask", description="Ask in the current channel profile.")
        @app_commands.describe(
            prompt="Question or task for the assistant.",
            perform_actions="Allow safe structured actions like logging or grocery additions.",
        )
        async def ai_ask(
            interaction: discord.Interaction,
            prompt: str,
            perform_actions: bool = False,
        ) -> None:
            if not await ensure_allowed(interaction):
                return
            await interaction.response.defer(thinking=True)
            managed = await self._managed_or_default(interaction)
            if interaction.channel is not None:
                prompt_attachments = await self._attachments_for_file_prompt(
                    guild_id=interaction.guild_id or self.settings.guild_id,
                    channel_id=interaction.channel.id,
                    channel_profile=managed.profile,
                    message=prompt,
                    current_attachments=[],
                )
                indexing = await self._schedule_pdf_indexing(
                    prompt_attachments,
                    notify_channel=interaction.channel,
                )
                if indexing:
                    files_text = ", ".join(attachment.filename for attachment in indexing[:3])
                    await interaction.followup.send(
                        f"I am indexing PDF text for {files_text}. "
                        "I will post here when it is ready."
                    )
                    return
            try:
                turn = await asyncio.wait_for(
                    self.ai.plan_turn(
                        guild_id=interaction.guild_id or self.settings.guild_id,
                        channel=managed,
                        user_id=interaction.user.id,
                        user_display_name=interaction.user.display_name,
                        message=prompt,
                        allow_actions=perform_actions,
                    ),
                    timeout=MESSAGE_AI_TIMEOUT_SECONDS,
                )
            except TimeoutError:
                LOG.warning("Timed out handling /ai_ask after %s seconds.", MESSAGE_AI_TIMEOUT_SECONDS)
                await interaction.followup.send(
                    "That took too long, so I stopped processing it. Try a narrower question."
                )
                return
            assert interaction.guild is not None
            action_results = []
            if perform_actions:
                action_results = await self.execute_actions(
                    guild=interaction.guild,
                    source_channel=interaction.channel,
                    user=interaction.user,
                    managed_profile=managed.profile,
                    actions=turn.actions,
                )
            await self.send_turn(interaction.followup.send, turn, action_results)

        @app_commands.command(name="log_entry", description="Store a health, diet, workout, or progress note.")
        @app_commands.describe(
            kind="Entry type.",
            title="Short label.",
            value="Value or short detail.",
            unit="Optional unit.",
            notes="Optional notes.",
        )
        @app_commands.choices(
            kind=[app_commands.Choice(name=kind, value=kind) for kind in LOG_KINDS]
        )
        async def log_entry(
            interaction: discord.Interaction,
            kind: app_commands.Choice[str],
            title: str,
            value: str = "",
            unit: str = "",
            notes: str = "",
        ) -> None:
            if not await ensure_allowed(interaction):
                return
            assert interaction.channel is not None
            record_id = await self.db.add_record(
                guild_id=interaction.guild_id or self.settings.guild_id,
                channel_id=interaction.channel.id,
                user_id=interaction.user.id,
                kind=kind.value,
                title=title,
                value=value,
                unit=unit,
                notes=notes,
            )
            await interaction.response.send_message(f"Logged `{kind.value}` entry #{record_id}.")

        @app_commands.command(name="grocery_add", description="Add an item to the grocery list.")
        async def grocery_add(
            interaction: discord.Interaction,
            item: str,
            quantity: str = "",
        ) -> None:
            if not await ensure_allowed(interaction):
                return
            assert interaction.channel is not None
            channel_id = await self._channel_id_for_profile(
                interaction.guild_id or self.settings.guild_id, "grocery"
            )
            item_id = await self.db.add_grocery_item(
                guild_id=interaction.guild_id or self.settings.guild_id,
                channel_id=channel_id or interaction.channel.id,
                user_id=interaction.user.id,
                item=item,
                quantity=quantity,
            )
            await interaction.response.send_message(f"Added grocery item #{item_id}: {item}")

        @app_commands.command(name="grocery_list", description="Show open grocery items.")
        async def grocery_list(interaction: discord.Interaction) -> None:
            if not await ensure_allowed(interaction):
                return
            items = await self.db.list_grocery_items(interaction.guild_id or self.settings.guild_id)
            if not items:
                await interaction.response.send_message("No open grocery items.")
                return
            lines = [
                f"- #{row['id']} {row['item']}" + (f" ({row['quantity']})" if row["quantity"] else "")
                for row in items
            ]
            await interaction.response.send_message("\n".join(lines))

        @app_commands.command(name="grocery_clear", description="Mark all grocery items complete.")
        async def grocery_clear(interaction: discord.Interaction) -> None:
            if not await ensure_allowed(interaction):
                return
            count = await self.db.clear_grocery_items(interaction.guild_id or self.settings.guild_id)
            await interaction.response.send_message(f"Cleared {count} grocery items.")

        @app_commands.command(name="checkin_set", description="Create a check-in reminder for this channel.")
        @app_commands.describe(
            name="Rule name.",
            prompt="Prompt sent when the check-in is overdue.",
            minutes="Reminder interval in minutes. Use this for short check-ins.",
            hours="Reminder interval in hours.",
            days="Reminder interval in days.",
            months="Reminder interval in months. One month is treated as 30 days.",
            duration_minutes="Stop after this many minutes. Leave 0 for an ongoing reminder.",
            time_of_day="Optional local time like 18:00 or 6pm.",
            weekday="Optional weekday for weekly reminders, like Monday.",
            day_of_month="Optional day of month for monthly reminders.",
            ping_everyone="Whether overdue reminders ping everyone.",
            generate_response="Generate fresh content when the reminder fires.",
        )
        async def checkin_set(
            interaction: discord.Interaction,
            name: str,
            prompt: str,
            minutes: float = 0.0,
            hours: float = 0.0,
            days: float = 0.0,
            months: float = 0.0,
            duration_minutes: float = 0.0,
            time_of_day: str = "",
            weekday: str = "",
            day_of_month: int = 0,
            ping_everyone: bool = True,
            generate_response: bool = False,
        ) -> None:
            if not await ensure_manage_guild(interaction):
                return
            interval_minutes = self._interval_minutes_from_parts(
                minutes=minutes,
                hours=hours,
                days=days,
                months=months,
            )
            if interval_minutes <= 0:
                await interaction.response.send_message(
                    "Set `minutes`, `hours`, `days`, or `months` greater than zero.",
                    ephemeral=True,
                )
                return
            if duration_minutes and duration_minutes < interval_minutes:
                await interaction.response.send_message(
                    "`duration_minutes` must be at least as long as the reminder interval.",
                    ephemeral=True,
                )
                return
            normalized_time = normalize_time_of_day(time_of_day)
            if time_of_day and not normalized_time:
                await interaction.response.send_message(
                    "`time_of_day` must look like `18:00` or `6pm`.", ephemeral=True
                )
                return
            weekday_value = self._parse_weekday(weekday)
            if weekday and weekday_value is None:
                await interaction.response.send_message(
                    "`weekday` must be a weekday name or number 0-6.", ephemeral=True
                )
                return
            day_value = day_of_month if 1 <= day_of_month <= 31 else None
            if day_of_month and day_value is None:
                await interaction.response.send_message(
                    "`day_of_month` must be between 1 and 31.", ephemeral=True
                )
                return
            schedule_kind = self._schedule_kind_for(
                days=days,
                months=months,
                time_of_day=normalized_time,
                weekday=weekday_value,
                day_of_month=day_value,
            )
            assert interaction.channel is not None
            rule_id = await self.db.create_checkin_rule(
                guild_id=interaction.guild_id or self.settings.guild_id,
                channel_id=interaction.channel.id,
                name=name,
                interval_minutes=interval_minutes,
                duration_minutes=duration_minutes,
                prompt=prompt,
                ping_everyone=ping_everyone,
                created_by=interaction.user.id,
                dynamic_response=generate_response,
                schedule_kind=schedule_kind,
                timezone=self.settings.default_timezone,
                time_of_day=normalized_time,
                weekday=weekday_value,
                day_of_month=day_value,
            )
            duration_text = (
                f" for {self._format_interval(duration_minutes)}" if duration_minutes > 0 else ""
            )
            generated_text = " with generated reminders" if generate_response else ""
            await interaction.response.send_message(
                f"Created check-in rule #{rule_id} every "
                f"{self._format_interval(interval_minutes)}{duration_text}{generated_text}."
            )

        @app_commands.command(name="checkin_done", description="Mark a check-in complete.")
        async def checkin_done(
            interaction: discord.Interaction,
            rule_id: int,
            note: str = "",
        ) -> None:
            if not await ensure_allowed(interaction):
                return
            rule = await self.db.get_checkin_rule(rule_id)
            if rule is None or rule.guild_id != (interaction.guild_id or self.settings.guild_id):
                await interaction.response.send_message("Unknown check-in rule.", ephemeral=True)
                return
            await self.db.complete_checkin(rule_id=rule_id, user_id=interaction.user.id, note=note)
            await interaction.response.send_message(f"Completed check-in: {rule.name}")

        @app_commands.command(name="checkin_list", description="List check-in reminders.")
        async def checkin_list(interaction: discord.Interaction) -> None:
            if not await ensure_allowed(interaction):
                return
            rules = await self.db.list_checkin_rules(interaction.guild_id or self.settings.guild_id)
            if not rules:
                await interaction.response.send_message("No check-in rules yet.", ephemeral=True)
                return
            lines = [self._format_rule(rule) for rule in rules]
            await interaction.response.send_message("\n".join(lines), ephemeral=True)

        @app_commands.command(name="reminders", description="Show the reminder dashboard.")
        @app_commands.describe(include_disabled="Include disabled reminders.")
        async def reminders(interaction: discord.Interaction, include_disabled: bool = False) -> None:
            if not await ensure_allowed(interaction):
                return
            rules = await self.db.list_checkin_rules(
                interaction.guild_id or self.settings.guild_id,
                enabled_only=not include_disabled,
            )
            if not rules:
                await interaction.response.send_message("No reminders found.", ephemeral=True)
                return
            lines = ["Reminder dashboard:"]
            lines.extend(self._format_rule(rule) for rule in rules)
            await interaction.response.send_message("\n".join(lines)[:1900], ephemeral=True)

        @app_commands.command(name="checkin_disable", description="Disable a check-in reminder.")
        async def checkin_disable(interaction: discord.Interaction, rule_id: int) -> None:
            if not await ensure_manage_guild(interaction):
                return
            ok = await self.db.disable_checkin_rule(
                guild_id=interaction.guild_id or self.settings.guild_id, rule_id=rule_id
            )
            await interaction.response.send_message(
                f"Disabled check-in rule #{rule_id}." if ok else "Unknown check-in rule.",
                ephemeral=True,
            )

        @app_commands.command(name="checkin_delete", description="Remove a check-in reminder.")
        async def checkin_delete(interaction: discord.Interaction, rule_id: int) -> None:
            if not await ensure_manage_guild(interaction):
                return
            ok = await self.db.delete_checkin_rule(
                guild_id=interaction.guild_id or self.settings.guild_id, rule_id=rule_id
            )
            await interaction.response.send_message(
                f"Removed check-in rule #{rule_id}." if ok else "Unknown check-in rule.",
                ephemeral=True,
            )

        @app_commands.command(name="summary", description="Summarize recent logs and channel history.")
        @app_commands.describe(
            period="day, week, or month.",
            channel="Optional channel. Leave blank for the current channel.",
            question="Optional focus for the summary.",
        )
        async def summary(
            interaction: discord.Interaction,
            period: str = "week",
            channel: discord.TextChannel | None = None,
            question: str = "",
        ) -> None:
            if not await ensure_allowed(interaction):
                return
            await interaction.response.defer(thinking=True)
            target = channel
            if target is None and isinstance(interaction.channel, discord.TextChannel):
                target = interaction.channel
            body = await self.build_summary(
                guild_id=interaction.guild_id or self.settings.guild_id,
                channel=target,
                period=period,
                question=question,
            )
            await interaction.followup.send(body[:1900])

        self.tree.add_command(setup_server)
        self.tree.add_command(instructions)
        self.tree.add_command(channel_create)
        self.tree.add_command(channel_list)
        self.tree.add_command(history_backfill)
        self.tree.add_command(history_status)
        self.tree.add_command(file_list)
        self.tree.add_command(file_ask)
        self.tree.add_command(ai_ask)
        self.tree.add_command(log_entry)
        self.tree.add_command(grocery_add)
        self.tree.add_command(grocery_list)
        self.tree.add_command(grocery_clear)
        self.tree.add_command(checkin_set)
        self.tree.add_command(checkin_done)
        self.tree.add_command(checkin_list)
        self.tree.add_command(reminders)
        self.tree.add_command(checkin_disable)
        self.tree.add_command(checkin_delete)
        self.tree.add_command(summary)

    async def _managed_or_default(self, interaction: discord.Interaction):
        assert interaction.channel is not None
        managed = await self.db.get_channel(interaction.channel.id)
        if managed:
            return managed
        profile = PROFILE_BY_DISCORD_NAME.get(getattr(interaction.channel, "name", ""))
        profile_name = profile.name if profile else "custom"
        purpose = profile.purpose if profile else "General managed workspace."
        await self.db.upsert_channel(
            guild_id=interaction.guild_id or self.settings.guild_id,
            channel_id=interaction.channel.id,
            name=getattr(interaction.channel, "name", "unknown"),
            profile=profile_name,
            purpose=purpose,
        )
        managed = await self.db.get_channel(interaction.channel.id)
        assert managed is not None
        return managed

    @staticmethod
    def _format_rule(rule: CheckinRule) -> str:
        last = rule.last_completed_at.isoformat(timespec="minutes") if rule.last_completed_at else "never"
        state = "enabled" if rule.enabled else "disabled"
        ends = f", ends: {rule.ends_at.isoformat(timespec='minutes')}" if rule.ends_at else ""
        mode = ", generated" if rule.dynamic_response else ""
        next_due = (
            rule.next_due_at.isoformat(timespec="minutes") if rule.next_due_at else "interval-based"
        )
        snooze = (
            f", snoozed until: {rule.snoozed_until.isoformat(timespec='minutes')}"
            if rule.snoozed_until
            else ""
        )
        schedule = f", {rule.schedule_kind}"
        if rule.time_of_day:
            schedule += f" at {rule.time_of_day}"
        return (
            f"- #{rule.id} <#{rule.channel_id}> `{rule.name}` every "
            f"{DomBot._format_interval(rule.effective_interval_minutes)} "
            f"({state}{mode}{schedule}, next: {next_due}, last complete: {last}{snooze}{ends})"
        )

    @staticmethod
    def _format_interval(minutes: float) -> str:
        if minutes >= 43200 and minutes % 43200 == 0:
            months = minutes / 43200
            unit = "month" if months == 1 else "months"
            return f"{months:g} {unit}"
        if minutes >= 1440 and minutes % 1440 == 0:
            days = minutes / 1440
            unit = "day" if days == 1 else "days"
            return f"{days:g} {unit}"
        if minutes >= 60 and minutes % 60 == 0:
            hours = minutes / 60
            unit = "hour" if hours == 1 else "hours"
            return f"{hours:g} {unit}"
        unit = "minute" if minutes == 1 else "minutes"
        return f"{minutes:g} {unit}"

    @staticmethod
    def _interval_minutes_from_parts(
        *,
        minutes: float = 0.0,
        hours: float = 0.0,
        days: float = 0.0,
        months: float = 0.0,
    ) -> float:
        parts = [
            max(0.0, minutes),
            max(0.0, hours) * 60,
            max(0.0, days) * 1440,
            max(0.0, months) * 43200,
        ]
        return sum(parts)

    @staticmethod
    def _parse_weekday(value: str) -> int | None:
        stripped = value.strip().lower()
        if not stripped:
            return None
        if stripped.isdigit():
            numeric = int(stripped)
            if 0 <= numeric <= 6:
                return numeric
            if 1 <= numeric <= 7:
                return numeric - 1
        return WEEKDAY_BY_NAME.get(stripped)

    @staticmethod
    def _schedule_kind_for(
        *,
        schedule_kind: str = "",
        days: float = 0.0,
        months: float = 0.0,
        time_of_day: str = "",
        weekday: int | None = None,
        day_of_month: int | None = None,
    ) -> str:
        explicit = normalize_schedule_kind(schedule_kind)
        if schedule_kind and explicit != "interval":
            return explicit
        if day_of_month:
            return "monthly"
        if weekday is not None:
            return "weekly"
        if time_of_day and months >= 1:
            return "monthly"
        if time_of_day and days >= 7 and days % 7 == 0:
            return "weekly"
        if time_of_day and days >= 1:
            return "daily"
        return "interval"


async def run() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = load_settings()
    bot = DomBot(settings)
    await bot.start(settings.discord_token)
