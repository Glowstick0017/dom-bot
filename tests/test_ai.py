from datetime import UTC, datetime

from dom_bot.ai import AIClient, build_input_payload
from dom_bot.db import StoredAttachment
from dom_bot.pdf_index import chunk_text


def test_parse_dynamic_checkin_action() -> None:
    turn = AIClient._parse_turn(
        {
            "reply": "Created.",
            "actions": [
                {
                    "type": "create_checkin_rule",
                    "title": "Dinner idea",
                    "prompt": "Send a dinner idea.",
                    "days": 1,
                    "dynamic_response": True,
                }
            ],
            "safety_flags": [],
        }
    )

    assert len(turn.actions) == 1
    action = turn.actions[0]
    assert action.days == 1
    assert action.dynamic_response


def test_parse_manage_checkin_action() -> None:
    turn = AIClient._parse_turn(
        {
            "reply": "Removed.",
            "actions": [
                {
                    "type": "manage_checkin_rule",
                    "operation": "delete",
                    "title": "dinner idea",
                }
            ],
            "safety_flags": [],
        }
    )

    action = turn.actions[0]
    assert action.type == "manage_checkin_rule"
    assert action.operation == "delete"
    assert action.title == "dinner idea"


def test_pdf_attachments_are_not_uploaded_directly() -> None:
    attachment = StoredAttachment(
        attachment_id=1,
        message_id=2,
        guild_id=3,
        channel_id=4,
        channel_name="diet-log",
        author_id=5,
        filename="cookbook.pdf",
        content_type="application/pdf",
        size=123,
        url="https://example.invalid/cookbook.pdf",
        local_path="/tmp/cookbook.pdf",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        ingested_at=datetime(2026, 1, 1, tzinfo=UTC),
    )

    assert build_input_payload("question", [attachment]) == "question"


def test_pdf_chunk_text_splits_large_text() -> None:
    chunks = chunk_text(" ".join(f"word{i}" for i in range(1000)), max_chars=400)

    assert len(chunks) > 1
    assert all(len(chunk) <= 420 for chunk in chunks)
