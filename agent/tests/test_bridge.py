"""Tests for the Telegram-bridge endpoints (stock_agent.bridge).

The bridge is an external sidecar that POSTs chat messages to /handle.
These tests cover the API-key gate (401), the happy path (full reply,
done=true), the session_id -> thread mapping that keys conversation
memory, and the reply-routing checker for bot-to-bot exchanges. The chat
pipeline and the routing judge are stubbed — no LLM or LangGraph server
is needed.
"""

import asyncio
import uuid

import pytest
from fastapi.testclient import TestClient

from stock_agent import bridge
# Direct import needed by unit tests of check_contract_compliance: autouse fixture
# monkeypatches the module attribute, but direct imports bind at import time and
# remain unaffected by the monkeypatch — while the function's __globals__ still
# see the monkeypatched bridge.anthropic through the module dict.
from stock_agent.bridge import check_contract_compliance

API_KEY = "test-bridge-key"


def make_body(**overrides):
    body = {
        "session_id": "tg:-1001234",
        "message_id": "tg:842",
        "sender": {"id": "tg:5551234", "name": "Bo", "kind": "human"},
        "chat": {"kind": "dm", "title": None},
        "text": "hello",
        "mentioned_as": None,
        "reply_to": None,
        "stream": False,
    }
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


AGENT_SENDER = {"id": "tg:8942443150", "name": "stock-agent", "kind": "agent"}


def agent_body(**overrides):
    return make_body(
        chat={"kind": "group", "title": "trading floor"},
        sender=AGENT_SENDER,
        **overrides,
    )


def stub_pipeline(monkeypatch, reply, run_texts=(), calls=None):
    async def fake_pipeline(session_id, text):
        if calls is not None:
            calls.append(text)
        return reply, list(run_texts)

    monkeypatch.setattr(bridge, "run_chat_pipeline", fake_pipeline)


def forbid_judge(monkeypatch):
    async def no_judge(incoming, reply):
        raise AssertionError("judge must not be called on a deterministic path")

    monkeypatch.setattr(bridge, "judge_should_route", no_judge)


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

    async def fake_pipeline(session_id, text):
        calls.append((session_id, text))
        return "AAPL is up 2% today.", []

    monkeypatch.setattr(bridge, "run_chat_pipeline", fake_pipeline)

    response = client.post(
        "/handle", json=make_body(), headers={"X-API-Key": API_KEY}
    )
    assert response.status_code == 200
    assert response.json() == {"text": "AAPL is up 2% today.", "done": True}
    assert calls == [("tg:-1001234", "hello")]


def test_handle_group_chat_prepends_other_agents_note(client, monkeypatch):
    calls = []
    stub_pipeline(monkeypatch, "noted", calls=calls)

    body = make_body(chat={"kind": "group", "title": "trading floor"})
    response = client.post("/handle", json=body, headers={"X-API-Key": API_KEY})
    assert response.status_code == 200
    assert len(calls) == 1
    assert "@evo_stock_agent_bot" in calls[0]
    # raw text preserved and trailing directive appended for group messages
    assert "hello" in calls[0]
    assert calls[0].index("hello") < calls[0].index("[Group chat:")


def test_handle_group_message_from_agent_gets_answering_note(client, monkeypatch):
    calls = []
    stub_pipeline(monkeypatch, "@evo_stock_agent_bot noted", calls=calls)
    forbid_judge(monkeypatch)

    response = client.post("/handle", json=agent_body(), headers={"X-API-Key": API_KEY})
    assert response.status_code == 200
    assert len(calls) == 1
    wrapped = calls[0]
    assert "from stock-agent" in wrapped
    assert "hello" in wrapped
    # Routing directive must come AFTER the message text — models follow
    # trailing directives far more reliably than leading preambles.
    assert wrapped.index("hello") < wrapped.rindex("@evo_stock_agent_bot")


def test_handle_group_message_from_human_keeps_initiate_note(client, monkeypatch):
    calls = []
    stub_pipeline(monkeypatch, "noted", calls=calls)

    body = make_body(chat={"kind": "group", "title": "trading floor"})
    response = client.post("/handle", json=body, headers={"X-API-Key": API_KEY})
    assert response.status_code == 200
    assert "from stock-agent" not in calls[0]
    assert "@evo_stock_agent_bot" in calls[0]


def test_handle_without_chat_field_passes_text_through(client, monkeypatch):
    calls = []
    stub_pipeline(monkeypatch, "noted", calls=calls)

    body = make_body()
    del body["chat"]
    response = client.post("/handle", json=body, headers={"X-API-Key": API_KEY})
    assert response.status_code == 200
    assert calls == ["hello"]


# ── Reply-routing checker (bot-to-bot @-back) ───────────────────────────────


def test_agent_reply_already_mentioning_passes_through(client, monkeypatch):
    stub_pipeline(monkeypatch, "@evo_stock_agent_bot here you go")
    forbid_judge(monkeypatch)

    response = client.post("/handle", json=agent_body(), headers={"X-API-Key": API_KEY})
    assert response.json()["text"] == "@evo_stock_agent_bot here you go"


def test_agent_reply_carries_forward_mention_lost_in_extraction(client, monkeypatch):
    stub_pipeline(
        monkeypatch,
        "Final assessment.",
        run_texts=["@evo_stock_agent_bot NVDA quant check: pulling data..."],
    )
    forbid_judge(monkeypatch)

    response = client.post("/handle", json=agent_body(), headers={"X-API-Key": API_KEY})
    text = response.json()["text"]
    assert text.startswith("@evo_stock_agent_bot")
    assert "Final assessment." in text


def test_agent_reply_without_any_mention_judge_says_route(client, monkeypatch):
    stub_pipeline(monkeypatch, "Final assessment.", run_texts=["let me check"])
    judged = []

    async def fake_judge(incoming, reply):
        judged.append((incoming, reply))
        return True

    monkeypatch.setattr(bridge, "judge_should_route", fake_judge)

    response = client.post("/handle", json=agent_body(), headers={"X-API-Key": API_KEY})
    assert response.json()["text"].startswith("@evo_stock_agent_bot")
    # Judge sees the raw incoming text (not the wrapped version) and the reply
    assert judged == [("hello", "Final assessment.")]


def test_agent_reply_without_any_mention_judge_says_end(client, monkeypatch):
    stub_pipeline(monkeypatch, "All wrapped up, nothing further.")

    async def fake_judge(incoming, reply):
        return False

    monkeypatch.setattr(bridge, "judge_should_route", fake_judge)

    response = client.post("/handle", json=agent_body(), headers={"X-API-Key": API_KEY})
    assert response.json()["text"] == "All wrapped up, nothing further."


def test_human_sender_reply_is_never_modified(client, monkeypatch):
    stub_pipeline(monkeypatch, "no handle here")
    forbid_judge(monkeypatch)

    body = make_body(chat={"kind": "group", "title": "trading floor"})
    response = client.post("/handle", json=body, headers={"X-API-Key": API_KEY})
    assert response.json()["text"] == "no handle here"


def test_judge_error_defaults_to_route(monkeypatch):
    class BrokenAnthropicModule:
        def AsyncAnthropic(self):
            raise RuntimeError("no api available")

    monkeypatch.setattr(bridge, "anthropic", BrokenAnthropicModule())
    assert asyncio.run(bridge.judge_should_route("question", "answer")) is True


def test_handle_rejects_body_missing_text(client):
    body = make_body()
    del body["text"]
    response = client.post("/handle", json=body, headers={"X-API-Key": API_KEY})
    assert response.status_code == 422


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


def test_group_agent_message_gets_deliberation_note_last(client, monkeypatch):
    calls = []
    stub_pipeline(monkeypatch, "@evo_stock_agent_bot noted", calls=calls)
    forbid_judge(monkeypatch)

    client.post("/handle", json=agent_body(), headers={"X-API-Key": API_KEY})
    sent = calls[0]
    # Contract directive is trailing: after the text AND after the routing footer.
    assert "[Deliberation format v1:" in sent
    assert sent.index("hello") < sent.index("[Reply routing:") < sent.index("[Deliberation format v1:")


def test_group_human_debate_prefix_gets_deliberation_note_last(client, monkeypatch):
    calls = []
    stub_pipeline(monkeypatch, "noted", calls=calls)

    body = make_body(
        chat={"kind": "group", "title": "trading floor"},
        text="debate: should we buy MU?",
    )
    client.post("/handle", json=body, headers={"X-API-Key": API_KEY})
    sent = calls[0]
    assert "[Deliberation format v1:" in sent
    assert "should we buy MU?" in sent
    # Prefix stripped: "debate" appears nowhere before the directive.
    assert "debate" not in sent[: sent.index("[Deliberation format v1:")].lower()


def test_group_human_message_without_trigger_gets_casual_note(client, monkeypatch):
    calls = []
    stub_pipeline(monkeypatch, "noted", calls=calls)

    body = make_body(chat={"kind": "group", "title": "trading floor"})
    client.post("/handle", json=body, headers={"X-API-Key": API_KEY})
    sent = calls[0]
    assert "[Deliberation format v1:" not in sent
    assert "[Group chat: answer the user directly" in sent
    assert sent.index("hello") < sent.index("[Group chat:")


def test_debate_mid_sentence_does_not_trigger(client, monkeypatch):
    calls = []
    stub_pipeline(monkeypatch, "noted", calls=calls)

    body = make_body(
        chat={"kind": "group", "title": "trading floor"},
        text="what was the debate yesterday?",
    )
    client.post("/handle", json=body, headers={"X-API-Key": API_KEY})
    sent = calls[0]
    assert "[Deliberation format v1:" not in sent
    assert "what was the debate yesterday?" in sent


def test_dm_gets_no_deliberation_note(client, monkeypatch):
    calls = []
    stub_pipeline(monkeypatch, "noted", calls=calls)

    client.post("/handle", json=make_body(), headers={"X-API-Key": API_KEY})
    assert "[Deliberation format v1:" not in calls[0]
    assert "[Group chat:" not in calls[0]


# ── Deliberation-contract compliance check (log-only, LLM judge) ──────────────


def test_group_reply_runs_contract_check(client, monkeypatch, stub_contract_check):
    stub_pipeline(monkeypatch, "noted")

    body = make_body(
        chat={"kind": "group", "title": "trading floor"},
        text="debate: should we buy MU?",
    )
    client.post("/handle", json=body, headers={"X-API-Key": API_KEY})
    assert stub_contract_check == ["noted"]


def test_casual_group_reply_skips_contract_check(client, monkeypatch, stub_contract_check):
    stub_pipeline(monkeypatch, "noted")

    body = make_body(chat={"kind": "group", "title": "trading floor"})
    client.post("/handle", json=body, headers={"X-API-Key": API_KEY})
    assert stub_contract_check == []


def test_agent_group_reply_runs_contract_check(client, monkeypatch, stub_contract_check):
    stub_pipeline(monkeypatch, "@evo_stock_agent_bot noted")
    forbid_judge(monkeypatch)

    client.post("/handle", json=agent_body(), headers={"X-API-Key": API_KEY})
    assert stub_contract_check == ["@evo_stock_agent_bot noted"]


def test_dm_reply_skips_contract_check(client, monkeypatch, stub_contract_check):
    stub_pipeline(monkeypatch, "noted")

    client.post("/handle", json=make_body(), headers={"X-API-Key": API_KEY})
    assert stub_contract_check == []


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


# ── Deliberation trigger (explicit human seed) ────────────────────────────────


@pytest.mark.parametrize(
    ("text", "expected_seed"),
    [
        ("debate: should we buy MU?", "should we buy MU?"),
        ("Debate should we buy MU?", "should we buy MU?"),
        ("DEBATE: buy?", "buy?"),
        ("  debate:buy?", "buy?"),
        ("debate", ""),
    ],
)
def test_match_trigger_strips_prefix(text, expected_seed):
    note, seed = bridge.match_trigger(text)
    assert note is bridge.DELIBERATION_NOTE
    assert seed == expected_seed


@pytest.mark.parametrize(
    "text",
    ["the debate yesterday", "debates are fun", "debated it already", "hello"],
)
def test_match_trigger_ignores_non_prefix(text):
    assert bridge.match_trigger(text) is None
