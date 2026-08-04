"""Tests for the Telegram-bridge endpoints (stock_agent.bridge).

The bridge is an external sidecar that POSTs chat messages to /handle. These
tests cover the API-key gate (401), the happy path (full reply, done=true,
addressing), turn-mode directive injection, artifact-mode transcript
rendering, and the deliberation-contract compliance check (log-only, LLM
judge). Conversation mechanics (transcript, participants, termination,
brief rendering) live in the bridge now, not here — this module only runs
text through the chat graph and reports back whether it wants the exchange
to continue. The chat pipeline is stubbed — no LLM or LangGraph server is
needed.
"""

import asyncio
import uuid

import pytest
from fastapi.testclient import TestClient

from stock_agent import bridge
# Direct import needed by unit tests of check_contract_compliance: autouse
# fixture monkeypatches the module attribute, but direct imports bind at
# import time and remain unaffected by the monkeypatch — while the
# function's __globals__ still see the monkeypatched bridge.anthropic
# through the module dict.
from stock_agent.bridge import check_contract_compliance

API_KEY = "test-bridge-key"


def make_body(**overrides):
    body = {"session_id": "tg:-1001234", "text": "hello"}
    body.update(overrides)
    return body


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("BRIDGE_API_KEY", API_KEY)
    return TestClient(bridge.app)


def test_health_returns_ok_without_auth(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_handle_rejects_missing_api_key(client):
    response = client.post("/handle", json=make_body())
    assert response.status_code == 401


def test_handle_rejects_wrong_api_key(client):
    response = client.post(
        "/handle", json=make_body(), headers={"X-API-Key": "wrong-key"}
    )
    assert response.status_code == 401


def test_handle_rejects_empty_body_without_key(client):
    # Auth is checked before body validation: '{}' with no key is 401, not 422.
    response = client.post("/handle", json={})
    assert response.status_code == 401


def test_handle_rejects_when_key_not_configured(monkeypatch):
    monkeypatch.delenv("BRIDGE_API_KEY", raising=False)
    client = TestClient(bridge.app)
    response = client.post(
        "/handle", json=make_body(), headers={"X-API-Key": API_KEY}
    )
    assert response.status_code == 401


def test_handle_rejects_body_missing_text(client):
    body = make_body()
    del body["text"]
    response = client.post("/handle", json=body, headers={"X-API-Key": API_KEY})
    assert response.status_code == 422


def stub_pipeline(monkeypatch, reply, calls=None):
    async def fake_pipeline(session_id, text):
        if calls is not None:
            calls.append((session_id, text))
        return reply, []

    monkeypatch.setattr(bridge, "run_chat_pipeline", fake_pipeline)


@pytest.fixture(autouse=True)
def stub_contract_check(monkeypatch):
    """Contract check is log-only and LLM-backed; never let tests hit the API."""
    checked = []

    async def fake_check(reply):
        checked.append(reply)

    monkeypatch.setattr(bridge, "check_contract_compliance", fake_check)
    return checked


def test_handle_happy_path_returns_full_reply(client, monkeypatch):
    calls = []
    stub_pipeline(monkeypatch, "AAPL is up 2% today.", calls=calls)

    response = client.post(
        "/handle", json=make_body(), headers={"X-API-Key": API_KEY}
    )
    assert response.status_code == 200
    assert response.json() == {
        "text": "AAPL is up 2% today.",
        "done": True,
        "addressing": "humans",
    }
    assert calls == [("tg:-1001234", "hello")]


# ── Turn mode ────────────────────────────────────────────────────────────────


def test_turn_mode_appends_the_directive(client, monkeypatch):
    calls = []
    stub_pipeline(monkeypatch, "noted", calls=calls)

    body = make_body(directive="[Deliberation format v1: ...]")
    client.post("/handle", json=body, headers={"X-API-Key": API_KEY})
    assert calls == [("tg:-1001234", "hello\n\n[Deliberation format v1: ...]")]


def test_turn_mode_without_directive_sends_text_unchanged(client, monkeypatch):
    calls = []
    stub_pipeline(monkeypatch, "noted", calls=calls)

    client.post("/handle", json=make_body(), headers={"X-API-Key": API_KEY})
    assert calls == [("tg:-1001234", "hello")]


def test_deliberation_turn_reports_addressing_agent(client, monkeypatch):
    stub_pipeline(monkeypatch, "noted")

    body = make_body(deliberation=True)
    response = client.post("/handle", json=body, headers={"X-API-Key": API_KEY})
    assert response.json()["addressing"] == "agent"


def test_non_deliberation_turn_reports_addressing_humans(client, monkeypatch):
    stub_pipeline(monkeypatch, "noted")

    response = client.post("/handle", json=make_body(), headers={"X-API-Key": API_KEY})
    assert response.json()["addressing"] == "humans"


def test_deliberation_turn_runs_contract_check(client, monkeypatch, stub_contract_check):
    stub_pipeline(monkeypatch, "noted")

    body = make_body(deliberation=True)
    client.post("/handle", json=body, headers={"X-API-Key": API_KEY})
    assert stub_contract_check == ["noted"]


def test_non_deliberation_turn_skips_contract_check(client, monkeypatch, stub_contract_check):
    stub_pipeline(monkeypatch, "noted")

    client.post("/handle", json=make_body(), headers={"X-API-Key": API_KEY})
    assert stub_contract_check == []


# ── Artifact mode ────────────────────────────────────────────────────────────


def test_artifact_mode_returns_text_without_addressing(client, monkeypatch):
    calls = []
    stub_pipeline(monkeypatch, '{"question": "q", "result": "r"}', calls=calls)

    body = make_body(
        mode="artifact",
        directive="Write the closing brief.",
        transcript=[
            {"speaker": "monet", "text": "I think yes."},
            {"speaker": "stock-agent", "text": "I disagree."},
        ],
    )
    response = client.post("/handle", json=body, headers={"X-API-Key": API_KEY})
    assert response.status_code == 200
    assert response.json() == {"text": '{"question": "q", "result": "r"}', "done": True}
    assert calls == [(
        "tg:-1001234",
        "Write the closing brief.\n\nTranscript:\nmonet: I think yes."
        "\n\nstock-agent: I disagree.",
    )]


def test_artifact_mode_skips_contract_check(client, monkeypatch, stub_contract_check):
    stub_pipeline(monkeypatch, "{}")

    body = make_body(mode="artifact", directive="Write the brief.", transcript=[])
    client.post("/handle", json=body, headers={"X-API-Key": API_KEY})
    assert stub_contract_check == []


def test_artifact_mode_missing_transcript_returns_422(client, monkeypatch):
    stub_pipeline(monkeypatch, "should not be called")

    body = make_body(mode="artifact", directive="Write the brief.")
    response = client.post("/handle", json=body, headers={"X-API-Key": API_KEY})
    assert response.status_code == 422


def test_artifact_mode_missing_directive_returns_422(client, monkeypatch):
    stub_pipeline(monkeypatch, "should not be called")

    body = make_body(mode="artifact", transcript=[{"speaker": "monet", "text": "hi"}])
    response = client.post("/handle", json=body, headers={"X-API-Key": API_KEY})
    assert response.status_code == 422


def test_artifact_mode_respects_artifact_timeout(client, monkeypatch):
    monkeypatch.setattr(bridge, "ARTIFACT_TIMEOUT_S", 0.01)

    async def slow_pipeline(session_id, text):
        await asyncio.sleep(0.1)
        return "too slow", []

    monkeypatch.setattr(bridge, "run_chat_pipeline", slow_pipeline)

    body = make_body(mode="artifact", directive="Write the brief.", transcript=[])
    response = client.post("/handle", json=body, headers={"X-API-Key": API_KEY})
    assert response.status_code == 200
    data = response.json()
    assert data["done"] is True
    assert "timed out" in data["text"]


# ── Transcript capping ───────────────────────────────────────────────────────


def test_format_handles_none_transcript():
    assert bridge._format(None) == ""


def test_format_handles_empty_transcript():
    assert bridge._format([]) == ""


def test_format_truncates_to_message_cap_keeping_newest():
    transcript = [
        {"speaker": "monet", "text": f"message {i}"}
        for i in range(bridge.MAX_TRANSCRIPT_MESSAGES + 10)
    ]
    rendered = bridge._format(transcript)
    # Oldest 10 dropped; newest entry (the last one built) survives.
    assert "message 0" not in rendered
    assert "message 9" not in rendered
    assert f"message {bridge.MAX_TRANSCRIPT_MESSAGES + 9}" in rendered
    assert rendered.count("monet:") == bridge.MAX_TRANSCRIPT_MESSAGES


def test_format_truncates_to_char_cap_keeping_newest():
    transcript = [
        {"speaker": "monet", "text": "x" * 1000}
        for _ in range(bridge.MAX_TRANSCRIPT_MESSAGES)
    ]
    transcript[-1] = {"speaker": "monet", "text": "THE NEWEST MESSAGE"}
    rendered = bridge._format(transcript)
    assert len(rendered) <= bridge.MAX_TRANSCRIPT_CHARS
    assert "THE NEWEST MESSAGE" in rendered


# ── Session / reply plumbing ────────────────────────────────────────────────


def test_thread_id_for_session_is_deterministic():
    first = bridge.thread_id_for_session("tg:-1001234")
    second = bridge.thread_id_for_session("tg:-1001234")
    other = bridge.thread_id_for_session("tg:999")
    assert first == second
    assert first != other
    uuid.UUID(first)  # valid UUID, usable as a LangGraph thread_id


def test_extract_reply_string_content():
    state = {"messages": [{"type": "ai", "content": "hi there"}]}
    assert bridge.extract_reply(state) == "hi there"


def test_extract_reply_content_blocks():
    state = {
        "messages": [
            {
                "type": "ai",
                "content": [
                    {"type": "text", "text": "part one. "},
                    {"type": "text", "text": "part two."},
                ],
            }
        ]
    }
    assert bridge.extract_reply(state) == "part one. part two."


def test_extract_reply_picks_last_ai_message():
    state = {
        "messages": [
            {"type": "human", "content": "question"},
            {"type": "ai", "content": "thinking + tool call"},
            {"type": "tool", "content": "tool result"},
            {"type": "ai", "content": "final answer"},
        ]
    }
    assert bridge.extract_reply(state) == "final answer"


# ── Deliberation-contract compliance check (log-only, LLM judge) ──────────────


def test_contract_check_logs_verdict_not_reply(monkeypatch, caplog):
    class FakeBlock:
        type = "text"
        text = "2: momentum claim unsourced"

    class FakeMessages:
        async def create(self, **kwargs):
            class R:
                content = [FakeBlock()]
            return R()

    class FakeClient:
        messages = FakeMessages()

    class FakeAnthropicModule:
        def AsyncAnthropic(self):
            return FakeClient()

    monkeypatch.setattr(bridge, "anthropic", FakeAnthropicModule())
    with caplog.at_level("WARNING"):
        asyncio.run(check_contract_compliance("secret reply text"))
    assert "2: momentum claim unsourced" in caplog.text
    # Module promise: message contents are never logged.
    assert "secret reply text" not in caplog.text


def test_contract_check_ok_verdict_logs_nothing(monkeypatch, caplog):
    class FakeBlock:
        type = "text"
        text = "OK"

    class FakeMessages:
        async def create(self, **kwargs):
            class R:
                content = [FakeBlock()]
            return R()

    class FakeClient:
        messages = FakeMessages()

    class FakeAnthropicModule:
        def AsyncAnthropic(self):
            return FakeClient()

    monkeypatch.setattr(bridge, "anthropic", FakeAnthropicModule())
    with caplog.at_level("WARNING"):
        asyncio.run(check_contract_compliance("fine message"))
    assert caplog.text == ""


def test_contract_check_error_is_swallowed(monkeypatch):
    class BrokenAnthropicModule:
        def AsyncAnthropic(self):
            raise RuntimeError("no api available")

    monkeypatch.setattr(bridge, "anthropic", BrokenAnthropicModule())
    asyncio.run(check_contract_compliance("reply"))  # must not raise


def test_contract_check_prompt_keeps_ending_of_long_reply(monkeypatch):
    captured = {}

    class FakeBlock:
        type = "text"
        text = "OK"

    class FakeMessages:
        async def create(self, **kwargs):
            captured["content"] = kwargs["messages"][0]["content"]
            class R:
                content = [FakeBlock()]
            return R()

    class FakeClient:
        messages = FakeMessages()

    class FakeAnthropicModule:
        def AsyncAnthropic(self):
            return FakeClient()

    monkeypatch.setattr(bridge, "anthropic", FakeAnthropicModule())
    ending = "@handle final question?"
    reply = ("x" * 2500) + ending
    asyncio.run(check_contract_compliance(reply))
    # A naive reply[:2000] truncation would cut this ending — rule 4 is an
    # ending check, so the judge must still see it.
    assert ending in captured["content"]


def test_contract_check_respects_judge_timeout(monkeypatch, caplog):
    monkeypatch.setattr(bridge, "CONTRACT_JUDGE_TIMEOUT_S", 0.01)

    class FakeMessages:
        async def create(self, **kwargs):
            await asyncio.sleep(0.1)
            class R:
                content = []
            return R()

    class FakeClient:
        messages = FakeMessages()

    class FakeAnthropicModule:
        def AsyncAnthropic(self):
            return FakeClient()

    monkeypatch.setattr(bridge, "anthropic", FakeAnthropicModule())
    with caplog.at_level("WARNING"):
        asyncio.run(check_contract_compliance("reply"))  # must not raise
    assert caplog.text == ""
