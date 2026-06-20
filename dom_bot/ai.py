from __future__ import annotations

import base64
import json
import logging
import mimetypes
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from openai import APIError, AsyncOpenAI

from .config import Settings
from .db import Database, ManagedChannel, StoredAttachment, StoredAttachmentChunk, StoredMessage
from .domain import build_instructions


LOG = logging.getLogger(__name__)
MAX_HISTORY_LINE_CHARS = 320
MAX_DIRECT_ATTACHMENTS = 3
MAX_PDF_CONTEXT_CHUNKS = 8
MAX_PDF_CONTEXT_CHARS = 1200
FILE_TRIGGER_WORDS = {
    "attached",
    "attachment",
    "book",
    "cookbook",
    "document",
    "file",
    "image",
    "meal",
    "pdf",
    "photo",
    "picture",
    "recipe",
    "recipes",
}


ACTION_SCHEMA: dict[str, Any] = {
    "type": "json_schema",
    "name": "dom_bot_turn",
    "strict": False,
    "schema": {
        "type": "object",
        "properties": {
            "reply": {"type": "string"},
            "actions": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "type": {
                            "type": "string",
                            "enum": [
                                "none",
                                "add_grocery_item",
                                "log_record",
                                "mark_checkin",
                                "create_checkin_rule",
                                "manage_checkin_rule",
                                "create_channel",
                            ],
                        },
                        "operation": {
                            "type": "string",
                            "enum": [
                                "",
                                "delete",
                                "disable",
                                "pause",
                                "snooze",
                                "update",
                                "move",
                                "enable",
                            ],
                        },
                        "rule_id": {"type": "number"},
                        "kind": {"type": "string"},
                        "title": {"type": "string"},
                        "value": {"type": "string"},
                        "unit": {"type": "string"},
                        "quantity": {"type": "string"},
                        "notes": {"type": "string"},
                        "hours": {"type": "number"},
                        "days": {"type": "number"},
                        "months": {"type": "number"},
                        "minutes": {"type": "number"},
                        "duration_minutes": {"type": "number"},
                        "dynamic_response": {"type": "boolean"},
                        "schedule_kind": {"type": "string"},
                        "time_of_day": {"type": "string"},
                        "weekday": {"type": "number"},
                        "day_of_month": {"type": "number"},
                        "timezone": {"type": "string"},
                        "prompt": {"type": "string"},
                        "channel_name": {"type": "string"},
                        "profile": {"type": "string"},
                    },
                    "required": ["type"],
                    "additionalProperties": False,
                },
            },
            "safety_flags": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["reply", "actions", "safety_flags"],
        "additionalProperties": False,
    },
}


@dataclass
class PlannedAction:
    type: str
    operation: str = ""
    rule_id: int = 0
    kind: str = ""
    title: str = ""
    value: str = ""
    unit: str = ""
    quantity: str = ""
    notes: str = ""
    hours: float = 0.0
    days: float = 0.0
    months: float = 0.0
    minutes: float = 0.0
    duration_minutes: float = 0.0
    dynamic_response: bool = False
    schedule_kind: str = ""
    time_of_day: str = ""
    weekday: int | None = None
    day_of_month: int | None = None
    timezone: str = ""
    prompt: str = ""
    channel_name: str = ""
    profile: str = ""


@dataclass
class AITurn:
    reply: str
    actions: list[PlannedAction] = field(default_factory=list)
    safety_flags: list[str] = field(default_factory=list)
    response_id: str | None = None


class AIClient:
    def __init__(self, settings: Settings, db: Database):
        self.settings = settings
        self.db = db
        self.client = AsyncOpenAI(
            api_key=settings.azure_openai_api_key,
            base_url=settings.azure_base_url,
        )

    async def plan_turn(
        self,
        *,
        guild_id: int,
        channel: ManagedChannel,
        user_id: int,
        user_display_name: str,
        message: str,
        allow_actions: bool,
        attachments: list[StoredAttachment] | None = None,
    ) -> AITurn:
        attachments = attachments or []
        recent = await self.db.recent_records(
            guild_id=guild_id, channel_id=channel.channel_id, limit=8
        )
        recent_messages = await self.db.recent_messages(
            guild_id=guild_id, channel_id=channel.channel_id, limit=20
        )
        same_channel_hits, cross_channel_hits = await self.db.relevant_messages(
            guild_id=guild_id,
            channel_id=channel.channel_id,
            query=message,
            same_channel_limit=20,
            cross_channel_limit=15,
        )
        direct_attachments = await self._attachments_for_turn(
            guild_id=guild_id,
            channel_id=channel.channel_id,
            channel_profile=channel.profile,
            message=message,
            current_attachments=attachments,
        )
        pdf_context = await self._pdf_context_for_turn(
            guild_id=guild_id,
            channel_id=channel.channel_id,
            message=message,
            attachments=direct_attachments,
        )
        uses_file_context = bool(direct_attachments)
        recent_context = "\n".join(
            f"- {row['kind']}: {row['title']} {row['value']} {row['unit']} {row['notes']}".strip()
            for row in recent
        )
        recent_message_context = format_messages(recent_messages)
        same_channel_context = format_messages(same_channel_hits)
        cross_channel_context = format_messages(cross_channel_hits, include_channel=True)
        attachment_context = format_attachments(direct_attachments)
        input_text = "\n".join(
            [
                f"Discord user: {user_display_name} ({user_id})",
                f"Channel: #{channel.name}",
                "",
                "Relevant history policy:",
                (
                    "Use the durable Discord history below as primary context. "
                    "Messages from this channel are more important than cross-channel matches, "
                    "but cross-channel context can inform summaries and reminders when relevant."
                ),
                "",
                "Recent messages in this channel:",
                recent_message_context or "- none stored yet",
                "",
                "Relevant stored history from this channel:",
                same_channel_context or "- no keyword matches",
                "",
                "Relevant stored history from other managed channels:",
                cross_channel_context or "- no keyword matches",
                "",
                "Attached/recent files included in this request:",
                attachment_context or "- no readable PDF/image attachments selected",
                "",
                "Relevant PDF text snippets:",
                pdf_context or "- no indexed PDF text matched this request",
                "",
                "Recent stored records in this channel:",
                recent_context or "- none",
                "",
                "User message:",
                message,
            ]
        )
        instructions = build_instructions(channel.profile, channel.purpose, allow_actions)
        previous_response_id = (
            None
            if uses_file_context
            else await self.db.get_previous_response(channel_id=channel.channel_id, user_id=user_id)
        )

        response = await self._create_response(
            instructions=instructions,
            input_payload=build_input_payload(input_text, direct_attachments),
            previous_response_id=previous_response_id,
            structured=True,
            model=self.settings.file_ai_deployment if uses_file_context else None,
            reasoning_effort=self.settings.file_reasoning_effort if uses_file_context else None,
            verbosity=self.settings.file_verbosity if uses_file_context else None,
        )
        output_text = getattr(response, "output_text", "") or ""

        try:
            parsed = json.loads(output_text)
        except json.JSONDecodeError:
            LOG.info("AI response was not JSON; falling back to plain reply.")
            turn = AITurn(reply=output_text.strip() or "I could not produce a useful response.")
        else:
            turn = self._parse_turn(parsed)

        response_id = getattr(response, "id", None)
        turn.response_id = response_id
        if response_id and not uses_file_context:
            await self.db.set_previous_response(
                channel_id=channel.channel_id, user_id=user_id, response_id=response_id
            )
        return turn

    async def ask_plain(
        self,
        *,
        channel: ManagedChannel,
        message: str,
        allow_actions: bool = False,
    ) -> str:
        response = await self._create_response(
            instructions=build_instructions(channel.profile, channel.purpose, allow_actions),
            input_payload=message,
            previous_response_id=None,
            structured=False,
        )
        return (getattr(response, "output_text", "") or "").strip()

    async def _create_response(
        self,
        *,
        instructions: str,
        input_payload: str | list[dict[str, Any]],
        previous_response_id: str | None,
        structured: bool,
        model: str | None = None,
        reasoning_effort: str | None = None,
        verbosity: str | None = None,
    ) -> Any:
        selected_model = model or self.settings.azure_openai_deployment
        selected_reasoning = reasoning_effort or self.settings.reasoning_effort
        selected_verbosity = verbosity or self.settings.verbosity
        kwargs: dict[str, Any] = {
            "model": selected_model,
            "instructions": instructions,
            "input": input_payload,
            "store": True,
            "reasoning": {"effort": selected_reasoning},
            "text": {"verbosity": selected_verbosity},
        }
        if previous_response_id:
            kwargs["previous_response_id"] = previous_response_id
        if structured:
            kwargs["text"]["format"] = ACTION_SCHEMA

        try:
            return await self.client.responses.create(**kwargs)
        except TypeError:
            # Keep the bot usable if a provider or SDK version rejects newer convenience params.
            kwargs.pop("reasoning", None)
            if not structured:
                kwargs.pop("text", None)
            elif "text" in kwargs:
                kwargs["text"] = {"format": ACTION_SCHEMA}
            return await self.client.responses.create(**kwargs)
        except APIError:
            if (
                selected_model != self.settings.azure_openai_deployment
                or selected_reasoning != self.settings.reasoning_effort
                or selected_verbosity != self.settings.verbosity
            ):
                LOG.warning("Fast file response settings failed; retrying with default settings.")
                kwargs["model"] = self.settings.azure_openai_deployment
                kwargs["reasoning"] = {"effort": self.settings.reasoning_effort}
                kwargs["text"] = {"verbosity": self.settings.verbosity}
                if structured:
                    kwargs["text"]["format"] = ACTION_SCHEMA
                return await self.client.responses.create(**kwargs)
            LOG.exception("Model request failed.")
            raise

    async def _attachments_for_turn(
        self,
        *,
        guild_id: int,
        channel_id: int,
        channel_profile: str,
        message: str,
        current_attachments: list[StoredAttachment],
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
        should_add_recent = bool(current_attachments) or should_include_recent_files(
            message, channel_profile
        )
        if should_add_recent and len(selected) < MAX_DIRECT_ATTACHMENTS:
            add_many(
                await self.db.recent_attachments(
                    guild_id=guild_id,
                    channel_id=channel_id,
                    limit=MAX_DIRECT_ATTACHMENTS,
                    supported_only=True,
                )
            )
        return selected[:MAX_DIRECT_ATTACHMENTS]

    async def _pdf_context_for_turn(
        self,
        *,
        guild_id: int,
        channel_id: int,
        message: str,
        attachments: list[StoredAttachment],
    ) -> str:
        pdfs = [attachment for attachment in attachments if attachment.is_pdf]
        if not pdfs:
            return ""
        chunks = await self.db.search_attachment_chunks(
            guild_id=guild_id,
            channel_id=channel_id,
            query=message,
            attachment_ids=[attachment.attachment_id for attachment in pdfs],
            limit=MAX_PDF_CONTEXT_CHUNKS,
        )
        if not chunks:
            chunks = await self.db.search_attachment_chunks(
                guild_id=guild_id,
                channel_id=channel_id,
                query="",
                attachment_ids=[attachment.attachment_id for attachment in pdfs],
                limit=3,
            )
        return format_pdf_chunks(chunks)

    @staticmethod
    def _parse_turn(payload: dict[str, Any]) -> AITurn:
        actions = [
            PlannedAction(
                type=str(item.get("type", "none")),
                operation=str(item.get("operation", "")),
                rule_id=int(item.get("rule_id") or 0),
                kind=str(item.get("kind", "")),
                title=str(item.get("title", "")),
                value=str(item.get("value", "")),
                unit=str(item.get("unit", "")),
                quantity=str(item.get("quantity", "")),
                notes=str(item.get("notes", "")),
                hours=float(item.get("hours") or 0),
                days=float(item.get("days") or 0),
                months=float(item.get("months") or 0),
                minutes=float(item.get("minutes") or 0),
                duration_minutes=float(item.get("duration_minutes") or 0),
                dynamic_response=bool(item.get("dynamic_response") or False),
                schedule_kind=str(item.get("schedule_kind", "")),
                time_of_day=str(item.get("time_of_day", "")),
                weekday=int(item["weekday"]) if item.get("weekday") is not None else None,
                day_of_month=int(item["day_of_month"])
                if item.get("day_of_month") is not None
                else None,
                timezone=str(item.get("timezone", "")),
                prompt=str(item.get("prompt", "")),
                channel_name=str(item.get("channel_name", "")),
                profile=str(item.get("profile", "")),
            )
            for item in payload.get("actions", [])
            if isinstance(item, dict)
        ]
        return AITurn(
            reply=str(payload.get("reply", "")).strip(),
            actions=actions,
            safety_flags=[str(flag) for flag in payload.get("safety_flags", [])],
        )


def format_messages(messages: list[StoredMessage], *, include_channel: bool = False) -> str:
    lines = []
    for message in messages:
        content = message.content.strip()
        if not content and message.attachments_json == "[]":
            continue
        if len(content) > MAX_HISTORY_LINE_CHARS:
            content = f"{content[: MAX_HISTORY_LINE_CHARS - 3]}..."
        channel_prefix = f"#{message.channel_name} " if include_channel else ""
        author = f"{message.author_name}{' [bot]' if message.is_bot else ''}"
        timestamp = message.created_at.isoformat(timespec="minutes")
        attachment_note = "" if message.attachments_json == "[]" else " [attachments]"
        lines.append(f"- {timestamp} {channel_prefix}{author}: {content}{attachment_note}")
    return "\n".join(lines)


def format_attachments(attachments: list[StoredAttachment]) -> str:
    lines = []
    for attachment in attachments:
        kind = "PDF" if attachment.is_pdf else "image" if attachment.is_image else "file"
        availability = "local" if attachment.local_path else "url-only"
        lines.append(
            f"- {kind}: {attachment.filename} in #{attachment.channel_name} "
            f"({attachment.size} bytes, {availability})"
        )
    return "\n".join(lines)


def format_pdf_chunks(chunks: list[StoredAttachmentChunk]) -> str:
    lines = []
    for chunk in chunks:
        location = "unknown page" if chunk.page_number <= 0 else f"page {chunk.page_number}"
        text = chunk.text.strip()
        if len(text) > MAX_PDF_CONTEXT_CHARS:
            text = f"{text[: MAX_PDF_CONTEXT_CHARS - 3]}..."
        lines.append(f"- {chunk.filename}, {location}: {text}")
    return "\n".join(lines)


def should_include_recent_files(message: str, channel_profile: str) -> bool:
    lowered = message.lower()
    if any(word in lowered for word in FILE_TRIGGER_WORDS):
        return True
    return channel_profile in {"diet", "grocery"} and any(
        word in lowered for word in {"meal", "cook", "dinner", "lunch", "breakfast"}
    )


def build_input_payload(
    input_text: str, attachments: list[StoredAttachment]
) -> str | list[dict[str, Any]]:
    content: list[dict[str, Any]] = [{"type": "input_text", "text": input_text}]
    for attachment in attachments:
        part = attachment_to_input_part(attachment)
        if part is not None:
            content.append(part)
    if len(content) == 1:
        return input_text
    return [{"role": "user", "content": content}]


def attachment_to_input_part(attachment: StoredAttachment) -> dict[str, Any] | None:
    if attachment.is_image:
        data_url = local_file_data_url(attachment)
        if data_url:
            return {"type": "input_image", "image_url": data_url, "detail": "high"}
        if attachment.url:
            return {"type": "input_image", "image_url": attachment.url, "detail": "high"}
    return None


def local_file_data_url(
    attachment: StoredAttachment, *, fallback_mime: str | None = None
) -> str | None:
    if not attachment.local_path:
        return None
    path = Path(attachment.local_path)
    if not path.exists() or not path.is_file():
        return None
    mime = attachment.content_type or fallback_mime or mimetypes.guess_type(attachment.filename)[0]
    if not mime:
        return None
    data = base64.b64encode(path.read_bytes()).decode("utf-8")
    return f"data:{mime};base64,{data}"
