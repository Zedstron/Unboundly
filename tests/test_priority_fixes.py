"""Regression tests for the priority fixes (A-series findings)."""
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta

import pytest

from app.domain.mood import MoodEngine
from app.infrastructure.ai import parse_agent_response
from app.infrastructure.sqlite import (
    _stage_for_trust_value,
    clear_persona_messages,
    get_persona_conversations,
    get_unread_user_messages,
    init_db,
    save_message,
)
from app.services.conversation import ConversationService
from tests.test_contacts_and_trust import FakeRedis, dummy_persona

PERSONA_ID = "trust_test_persona"


@pytest.fixture(autouse=True)
async def setup_db():
    await init_db()
    yield


def _service() -> ConversationService:
    return ConversationService(dummy_persona(), FakeRedis())


def test_cycle_phase_follows_offsets_and_wraps_by_cycle_length():
    persona = dummy_persona()
    persona["biological_cycle"] = {
        "enabled": True,
        "cycle_days": 28,
        "anchor_date": "2024-01-01",
        "phase_offsets_days": {
            "menstrual": 0,
            "follicular": 6,
            "ovulatory": 14,
            "luteal": 16,
        },
        "modifiers": {
            "menstrual": {"irritability": 0.10},
            "follicular": {"curiosity": 0.10},
            "ovulatory": {"affection": 0.10},
            "luteal": {"irritability": 0.05},
        },
    }
    engine = MoodEngine(persona)
    start = datetime(2024, 1, 1, 12, tzinfo=UTC)

    assert engine._cycle_modifier(start) == {"irritability": 0.10}
    assert engine._cycle_modifier(start + timedelta(days=6)) == {"curiosity": 0.10}
    assert engine._cycle_modifier(start + timedelta(days=14)) == {"affection": 0.10}
    assert engine._cycle_modifier(start + timedelta(days=16)) == {"irritability": 0.05}

    # One full cycle later the phase is the same; it must not reset because a
    # new calendar month started.
    assert engine._cycle_modifier(start + timedelta(days=28)) == {"irritability": 0.10}
    assert engine._cycle_modifier(start + timedelta(days=70)) == {"affection": 0.10}


def test_relationship_band_uses_persona_gender():
    assert _stage_for_trust_value(0.80, gender="female") == "girlfriend"
    assert _stage_for_trust_value(0.80, gender="male") == "boyfriend"
    assert _stage_for_trust_value(0.80, gender=None) == "partner"


def test_fenced_json_response_is_parsed():
    response = parse_agent_response('```json\n{"type": "text", "text": "hello"}\n```')

    assert response.type == "text"
    assert response.text == "hello"


def test_malformed_json_is_rejected_instead_of_sent_as_text():
    with pytest.raises(ValueError):
        parse_agent_response('{"type": "text", "text": "unterminated')


async def test_classifier_failure_uses_neutral_event(monkeypatch):
    service = _service()

    async def boom(_text, _events):
        raise RuntimeError("classifier down")

    monkeypatch.setattr(service.agent, "classify_event", boom)

    assert await service._classify_event("hey") == "neutral"


async def test_get_presence_is_read_only():
    service = _service()

    presence = await service.get_presence()

    assert presence["online"] is False
    assert f"persona:presence:{PERSONA_ID}" not in service.short_memory.redis.data


async def test_offline_sweep_leaves_messages_unread():
    await clear_persona_messages(PERSONA_ID)
    await save_message(PERSONA_ID, "conv-offline", "user", "still waiting", "delivered")
    service = _service()

    actions = await service.process_unread_messages()

    assert actions == []
    assert len(await get_unread_user_messages(PERSONA_ID)) == 1


def test_bridge_mode_still_exposes_an_asgi_app():
    env = {**os.environ, "IDENTITY_MODE": "bridge"}
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import app.main as m; print(type(m.app).__name__)",
        ],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "FastAPI"


async def test_conversation_list_uses_one_query_and_latest_message():
    await clear_persona_messages(PERSONA_ID)
    await save_message(PERSONA_ID, "conv-a", "user", "first", "seen")
    await save_message(PERSONA_ID, "conv-a", "bot", "reply", "seen")
    await save_message(PERSONA_ID, "conv-b", "user", "only", "delivered")

    rows = await get_persona_conversations(PERSONA_ID)
    by_id = {row["conversation_id"]: row for row in rows}

    assert by_id["conv-a"]["message_count"] == 2
    assert by_id["conv-a"]["last_message"] == "reply"
    assert by_id["conv-b"]["message_count"] == 1
    assert by_id["conv-b"]["last_message"] == "only"
