"""Telegram-bridge HTTP endpoints.

An external Telegram sidecar POSTs chat messages to /handle. Each message
runs through the existing chat graph (`monet_agent`) via the in-process
LangGraph API. The bridge's opaque session_id maps deterministically to a
LangGraph thread UUID, so the same session always continues the same
conversation.

Registered as a custom app in langgraph.json (`http.app`) — served
alongside the LangGraph API routes without modifying them or their auth.
Auth here is a shared secret: the X-API-Key header must equal the
BRIDGE_API_KEY env var. Nothing in this module logs the key or message
contents; the contract check logs judge verdicts only.

Conversation mechanics — transcript, participant tracking, exchange
termination, and brief rendering — now live in the bridge (agent-bridge
repo), which sees every message in a room; an agent only ever receives
messages addressed to it, so it can't own any of that. This module is the
thin per-agent endpoint: it runs the incoming text (or, in artifact mode,
the room transcript) through the chat graph and reports back whether it
still wants the exchange to continue. See agent-bridge/CONTRACT.md for the
full request/response field reference.
"""

import asyncio
import hmac
import logging
import os
import uuid

import anthropic
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from langgraph_sdk import get_client
from pydantic import BaseModel, Field, ValidationError

ASSISTANT_ID = "monet_agent"
JUDGE_MODEL = "claude-opus-4-8"
# Bound on the awaited judge call so a hung judge can't stall the reply path.
CONTRACT_JUDGE_TIMEOUT_S = 10
# Bound on the awaited artifact-writing call so a hung provider can't stall
# the reply path; on timeout the bridge falls back to the plain reply.
ARTIFACT_TIMEOUT_S = 30
# Bound on the room transcript rendered into an artifact-mode prompt: a long
# exchange (or a bridge bug) must not go into the prompt unbounded. Truncated
# oldest-first — the newest messages matter most for a closing summary.
MAX_TRANSCRIPT_MESSAGES = 40
MAX_TRANSCRIPT_CHARS = 20_000

# Fixed namespace so a given session_id always maps to the same thread UUID.
_THREAD_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "monet-agent/telegram-bridge")

logger = logging.getLogger(__name__)

app = FastAPI()


class HandleRequest(BaseModel):
    """The bridge-contract fields this endpoint acts on; extras are ignored.

    The agent has one persistent identity and conversation memory is keyed
    per thread (session_id), not per user account. The deliberation fields
    (mode, kind, deliberation, directive, roster, participants, transcript,
    schema) are optional and additive per agent-bridge/CONTRACT.md — this
    agent carries no conversation bookkeeping of its own; the bridge owns
    the room and tells this agent everything it needs via these fields.
    """

    session_id: str
    text: str
    mode: str = "turn"
    kind: str | None = None
    deliberation: bool = False
    directive: str | None = None
    roster: list[str] | None = None
    participants: list[str] | None = None
    transcript: list[dict] | None = None
    schema_: dict | None = Field(default=None, alias="schema")


def thread_id_for_session(session_id: str) -> str:
    """Map an opaque bridge session_id to a stable LangGraph thread UUID."""
    return str(uuid.uuid5(_THREAD_NAMESPACE, session_id))


def _ai_text(message: dict) -> str | None:
    """Text of an AI message, or None if the message isn't AI-typed."""
    if message.get("type") != "ai":
        return None
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            block.get("text", "")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        )
    return None


def extract_reply(state: dict) -> str:
    """Pull the final AI reply text from a chat run's output state."""
    for message in reversed((state or {}).get("messages") or []):
        text = _ai_text(message)
        if text is not None:
            return text
    raise RuntimeError("Chat run produced no AI reply")


async def run_chat_pipeline(session_id: str, text: str) -> tuple[str, list[str]]:
    """Run text through the chat graph on the session's persistent thread.

    Returns (final reply, texts of ALL AI messages produced by this run).
    The full list matters: in multi-step tool runs the model may address
    its reply in an intermediate message that never gets posted — only the
    final one does.
    """
    client = get_client()  # in-process connection to this server's API
    thread_id = thread_id_for_session(session_id)
    await client.threads.create(
        thread_id=thread_id,
        if_exists="do_nothing",
        metadata={"origin": "telegram-bridge", "session_id": session_id},
    )
    before = await client.threads.get_state(thread_id)
    prior_count = len(((before or {}).get("values") or {}).get("messages") or [])
    state = await client.runs.wait(
        thread_id,
        ASSISTANT_ID,
        input={"messages": [{"role": "user", "content": text}]},
    )
    run_messages = ((state or {}).get("messages") or [])[prior_count:]
    run_ai_texts = [t for m in run_messages if (t := _ai_text(m)) is not None]
    return extract_reply(state), run_ai_texts


async def check_contract_compliance(reply: str) -> None:
    """Log-only deliberation-contract check (v1 of the message-contracts spec).

    Never blocks, mutates, or raises — a failed check is a log line, nothing
    more. Logs the judge's verdict only, never the reply text (module promise:
    message contents are not logged). Retry-enforcement is a documented future
    option, gated on what these logs show.
    """
    try:
        excerpt = (
            reply if len(reply) <= 2000
            else reply[:1200] + "\n[...middle omitted...]\n" + reply[-800:]
        )
        client = anthropic.AsyncAnthropic()
        # Bound the judge call so a hung judge can't stall the reply path.
        response = await asyncio.wait_for(
            client.messages.create(
                model=JUDGE_MODEL,
                max_tokens=60,
                messages=[{
                    "role": "user",
                    "content": (
                        "Check an AI agent's group-chat deliberation message "
                        "against these rules: (1) addresses ONE specific point, "
                        "not everything at once; (2) every claim names its "
                        "evidence or source; (3) uncertainty stated where it "
                        "exists; (4) ends with either exactly one specific "
                        "answerable @-mention question or a settled conclusion — "
                        "never pure courtesy.\n\nMessage:\n\n"
                        f"{excerpt}\n\n"
                        "Reply with exactly 'OK' if all rules pass; otherwise "
                        "list the violated rule numbers, each with a reason of "
                        "five words or fewer, one per line."
                    ),
                }],
            ),
            timeout=CONTRACT_JUDGE_TIMEOUT_S,
        )
        verdict = "".join(
            block.text for block in response.content if block.type == "text"
        ).strip()
        if verdict.rstrip(".").upper() != "OK":
            logger.warning(
                "deliberation-contract violation (len=%d): %s", len(reply), verdict
            )
    except Exception:
        pass  # log-only path must never break the reply


def _format(transcript: list[dict] | None) -> str:
    """Render the bridge-supplied room transcript for an artifact-mode prompt.

    Bounded to MAX_TRANSCRIPT_MESSAGES / MAX_TRANSCRIPT_CHARS, trimming
    oldest-first — the newest messages matter most for a closing summary.
    A missing or empty transcript renders as an empty string rather than
    raising.
    """
    if not transcript:
        return ""
    kept = list(transcript[-MAX_TRANSCRIPT_MESSAGES:])
    text = "\n\n".join(f"{m['speaker']}: {m['text']}" for m in kept)
    while len(text) > MAX_TRANSCRIPT_CHARS and len(kept) > 1:
        kept.pop(0)
        text = "\n\n".join(f"{m['speaker']}: {m['text']}" for m in kept)
    return text


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/handle")
async def handle(request: Request):
    # Auth before body parsing: an unauthenticated request is always 401,
    # never 422. Compare in constant time; fail closed if the key is unset.
    expected = os.environ.get("BRIDGE_API_KEY", "")
    provided = request.headers.get("X-API-Key", "")
    if not expected or not hmac.compare_digest(provided, expected):
        return JSONResponse({"detail": "Unauthorized"}, status_code=401)

    try:
        payload = HandleRequest.model_validate(await request.json())
    except ValidationError as exc:
        detail = [
            {"loc": err.get("loc"), "msg": err.get("msg"), "type": err.get("type")}
            for err in exc.errors(include_input=False)
        ]
        return JSONResponse({"detail": detail}, status_code=422)
    except ValueError:
        return JSONResponse({"detail": "Request body is not valid JSON"}, status_code=422)

    if payload.mode == "artifact":
        # Per contract the bridge always sends both; a caller that doesn't is
        # malformed, not a case worth guessing at — reject rather than 500
        # (the None/None f-string would silently prompt the model with
        # "None\n\nTranscript:\n").
        if payload.transcript is None or payload.directive is None:
            return JSONResponse(
                {"detail": "mode=artifact requires transcript and directive"},
                status_code=422,
            )
        try:
            reply, _ = await asyncio.wait_for(
                run_chat_pipeline(
                    payload.session_id,
                    f"{payload.directive}\n\nTranscript:\n{_format(payload.transcript)}",
                ),
                timeout=ARTIFACT_TIMEOUT_S,
            )
        except asyncio.TimeoutError:
            logger.warning(
                "artifact call timed out after %ss; returning plain reply",
                ARTIFACT_TIMEOUT_S,
            )
            return {
                "text": f"[artifact generation timed out after {ARTIFACT_TIMEOUT_S}s]",
                "done": True,
            }
        return {"text": reply, "done": True}

    text = payload.text
    if payload.directive:
        text = f"{text}\n\n{payload.directive}"
    reply, _ = await run_chat_pipeline(payload.session_id, text)
    if payload.deliberation:
        await check_contract_compliance(reply)
    return {
        "text": reply,
        "done": True,
        "addressing": "agent" if payload.deliberation else "humans",
    }
