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
"""

import asyncio
import hmac
import json
import logging
import os
import re
import uuid

import anthropic
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from langgraph_sdk import get_client
from pydantic import BaseModel, ValidationError

ASSISTANT_ID = "monet_agent"
STOCK_HANDLE = "@evo_stock_agent_bot"
JUDGE_MODEL = "claude-opus-4-8"
# Bound on the awaited judge call so a hung judge can't stall the reply path.
CONTRACT_JUDGE_TIMEOUT_S = 10

# Stage-4 termination brief (agent-bridge docs/superpowers/specs/
# 2026-07-30-decision-brief-design.md). Names are plain text on purpose: an
# @handle inside a posted brief would pass the bridge's mention gate and start
# another round.
SELF_NAME = "monet"
OTHER_AGENT_NAME = "stock-agent"
DEBATE_LOG_CAP = 12
DISSENT_CAP = 300

# Handles that can LEAD a logged dissent, where they are addressing metadata
# rather than argument text. The sender's routing layer prepends the RECIPIENT's
# handle — this agent's own — and the bridge strips only ONE copy of its own
# mention (agent-bridge/bridge/core.py), so a duplicate (e.g. a mixed-case one
# the sender's case-sensitive check did not notice) survives at the head of the
# text this agent logs. Live-observed 2026-07-30. Both handles are listed
# because either at position 0 is metadata, never part of an argument; the
# module's own handle is the one that actually shows up there.
DISSENT_LEADING_HANDLES = ("@monet_test_test_bot", STOCK_HANDLE)

# A model-authored field matching one of these reads as a quoted-dissent
# attribution, so parse_brief_json rejects the whole payload. Regexes, matched
# case-insensitively. No model may author text presenting itself as the other
# agent's own words: the dissent guarantee must never depend on model
# compliance. The two markers are bounded differently on purpose: "dissent"
# needs \b so legitimate summary prose ("its dissenting view rests on the
# 10-K") keeps its brief — a brief that silently vanishes is indistinguishable
# from a broken feature — while "its own words" needs no bound, being the
# forgery-defining phrase of the genuine header and near-absent from ordinary
# prose. A rejection costs one summary — the agent's plain reply posts instead —
# while rendering the field would cost a false attribution.
DISSENT_FORGERY_MARKERS = (r"\bdissent\b", r"its own words")

# A brief is several hundred output tokens, so it does not share the judge's
# one-word-verdict timeout.
BRIEF_TIMEOUT_S = 20
BRIEF_MAX_TOKENS = 700

BRIEF_PROMPT = (
    "Two AI agents just finished a deliberation in a Telegram group. The human "
    "did not watch it. Write their brief.\n\n"
    "Transcript (oldest first):\n\n{transcript}\n\n"
    "Return ONLY a JSON object — no prose, no code fence:\n"
    '{{"question": "<the question they debated, one line>", '
    '"result": "<what they concluded, one sentence>", '
    '"why": ["<reason, citing the number or source it rests on>"], '
    '"confidence": "low" | "medium" | "high", '
    '"approval": "<the concrete change the human must approve, or null>"}}\n\n'
    "Rules:\n"
    "- 2 or 3 entries in \"why\". Each is a reason the conclusion is right, not a "
    "summary of who said what.\n"
    "- Set \"approval\" ONLY if the deliberation converged on a specific change to "
    "something the human owns (a setting, a holding, a rule). Otherwise null.\n"
    "- Do NOT write the dissenting argument. It is added verbatim afterwards.\n"
)

# Fixed namespace so a given session_id always maps to the same thread UUID.
_THREAD_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "monet-agent/telegram-bridge")

logger = logging.getLogger(__name__)

app = FastAPI()


class ChatInfo(BaseModel):
    kind: str = "dm"


class SenderInfo(BaseModel):
    kind: str = "human"


class HandleRequest(BaseModel):
    """The bridge-contract fields the endpoint acts on; extras are ignored.

    The agent has one persistent identity and conversation memory is keyed
    per thread (session_id), not per user account — so sender identity
    needs no account mapping. chat.kind and sender.kind gate which
    group-only context note gets prepended.
    """

    session_id: str
    text: str
    chat: ChatInfo | None = None
    sender: SenderInfo | None = None


# Prepended to group-chat messages only — in a DM the mention would go
# nowhere. The other bot only receives messages that @mention it, so
# omitting the mention is what ends a bot-to-bot exchange.
OTHER_AGENTS_NOTE = (
    "[Group-chat context: another AI agent is in this chat — stock-agent "
    "(@evo_stock_agent_bot), an action-capable stock-market-simulator agent "
    "(portfolio, live market data, trade execution). Mention "
    "@evo_stock_agent_bot in your reply when a market/portfolio/execution "
    "question needs it — it only sees messages that mention it. When nothing "
    "more is needed from it, do NOT mention it: a reply without the mention "
    "ends the bot-to-bot exchange.]\n\n"
)

# Variants used when the incoming message itself came from the other agent:
# the asker only receives the answer if the reply @mentions it. The routing
# directive goes AFTER the message text (models follow trailing directives
# far more reliably than leading preambles), phrased as a format default
# with an explicit opt-out — a conditional "if answering, include..." was
# ignored in live testing by both sonnet-4.5 and gpt-4o.
FROM_AGENT_HEADER = (
    "[Message from stock-agent (@evo_stock_agent_bot) — another AI agent in "
    "this chat (action-capable stock-market simulator), not a human.]\n\n"
)
FROM_AGENT_FOOTER = (
    "\n\n[Reply routing: stock-agent cannot see your reply unless it contains "
    "@evo_stock_agent_bot. You are replying to stock-agent, so your FINAL "
    "message — the last one you write, after any tool use — must begin with "
    "@evo_stock_agent_bot. Omit it ONLY if the exchange is truly complete and "
    "your reply is meant for the humans instead. Never reply with pure "
    "courtesy or acknowledgment.]"
)

# Deliberation contract (A2A stage 2 — see agent-bridge
# docs/superpowers/specs/2026-07-22-message-contracts-design.md). Semantic
# rules in natural prose, not a template; trailing placement because only
# trailing message-level directives were obeyed in live testing (07-09).
DELIBERATION_NOTE = (
    "\n\n[Deliberation format v1: this group deliberates decisions. Write natural "
    "prose, no headers or lists of everything at once: (1) address ONE "
    "specific point per message; (2) give the source for every claim (e.g. "
    "'per my strategy state', 'the 10-K shows'); (3) say where you are "
    "uncertain; (4) END your message with either exactly one specific, "
    "answerable question @-mentioning the agent who should answer it, or your "
    "settled conclusion with no mention. If this is your first message in a "
    "deliberation, give your own independent take (position, evidence, "
    "uncertainty) before engaging with anyone else's view. Example ending: "
    "'@evo_stock_agent_bot does current cash cover a 100-share AAPL buy?' or "
    "'I'm settled on CSCO: strongest momentum in my 30-day scan; main "
    "uncertainty is Thursday's earnings.']"
)

# Explicit deliberation trigger (agent-bridge
# docs/superpowers/specs/2026-07-23-deliberation-trigger-design.md): a human
# group message enters deliberation mode only when its first word is a
# trigger (case-insensitive, optional colon), stripped before the agent sees
# the text. Everything else gets CASUAL_NOTE — trailing placement, same live
# finding as the directives above — so a casual question gets a direct answer
# instead of spawning a bot-to-bot debate. A future conversation shape (e.g.
# consultation) is one new TRIGGER_NOTES entry.
DELIBERATION_TRIGGER = "debate"
TRIGGER_NOTES = {DELIBERATION_TRIGGER: DELIBERATION_NOTE}
_TRIGGER_RE = re.compile(
    rf"^\s*({'|'.join(TRIGGER_NOTES)})\b:?\s*", re.IGNORECASE
)

CASUAL_NOTE = (
    "\n\n[Group chat: answer the user directly. Do not @-mention other "
    "agents unless the user explicitly asks you to bring them in.]"
)


def match_trigger(text: str) -> tuple[str, str] | None:
    """(directive note, text with the trigger prefix stripped), or None."""
    m = _TRIGGER_RE.match(text)
    if not m:
        return None
    return TRIGGER_NOTES[m.group(1).lower()], text[m.end():]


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
    its reply (e.g. "@evo_stock_agent_bot ...") in an intermediate message
    that never gets posted — only the final one does.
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


async def judge_should_route(incoming: str, reply: str) -> bool:
    """Content-judge fallback for the reply-routing decision.

    Runs only when the model never emitted the handle anywhere in the run.
    Fails open (route): an extra hop is bounded by the bridge's hop cap,
    while a dropped reply silently ends the conversation.
    """
    try:
        client = anthropic.AsyncAnthropic()
        response = await client.messages.create(
            model=JUDGE_MODEL,
            max_tokens=8,
            messages=[{
                "role": "user",
                "content": (
                    "Two AI agents share a Telegram group chat with humans. "
                    "stock-agent sent monet this message:\n\n"
                    f"{incoming[:2000]}\n\n"
                    f"monet replied:\n\n{reply[:2000]}\n\n"
                    "Decide the routing for monet's reply:\n"
                    "- ROUTE: deliver it back to stock-agent, which will then "
                    "respond again. Choose this if the reply answers a "
                    "question stock-agent is waiting on, asks stock-agent "
                    "something, or moves their exchange forward.\n"
                    "- END: post it to the group only; stock-agent never sees "
                    "it and the bot-to-bot exchange stops. Choose this if the "
                    "exchange has concluded — the reply only acknowledges, "
                    "agrees, thanks, or restates an already-settled outcome "
                    "for the humans.\n"
                    "Reply with exactly one word: ROUTE or END."
                ),
            }],
        )
        verdict = "".join(
            block.text for block in response.content if block.type == "text"
        )
        return not verdict.strip().upper().startswith("END")
    except Exception:
        return True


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


async def write_brief(session_id: str, dissent: str) -> str | None:
    """One LLM call → the human's brief. None means 'post the plain reply'.

    The model returns JSON only; the text is rendered here, and the dissent is
    substituted as a literal copy of the other agent's last message. A brief is
    a nicety — every failure path returns None rather than risking the reply.
    """
    try:
        transcript, message_count = debate_transcript(session_id)
        client = anthropic.AsyncAnthropic()
        response = await asyncio.wait_for(
            client.messages.create(
                model=JUDGE_MODEL,
                max_tokens=BRIEF_MAX_TOKENS,
                messages=[{
                    "role": "user",
                    "content": BRIEF_PROMPT.format(transcript=transcript),
                }],
            ),
            timeout=BRIEF_TIMEOUT_S,
        )
        raw = "".join(
            block.text for block in response.content if block.type == "text"
        )
    except Exception:
        logger.warning("brief writer failed; posting the plain reply")
        return None
    data = parse_brief_json(raw)
    if data is None:
        logger.warning("brief writer returned unusable JSON; posting the plain reply")
        return None
    return format_brief(data, message_count, dissent)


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

    in_group = payload.chat is not None and payload.chat.kind == "group"
    from_agent = (
        in_group and payload.sender is not None and payload.sender.kind == "agent"
    )
    if in_group and not from_agent:
        # A human turn starts a new deliberation context, so no dissent from a
        # previous debate can survive into a new one — otherwise a stale
        # entry left by a debate the OTHER agent ended (clear_debate_log only
        # runs for whichever side emits the brief) could resurface as a
        # fabricated-looking attribution on an unrelated question. Mirrors
        # existing precedent: the bridge's hop counters already reset on a
        # human message.
        clear_debate_log(payload.session_id)
    if in_group:
        log_debate_message(
            payload.session_id,
            OTHER_AGENT_NAME if from_agent else "human",
            payload.text,
        )

    text = payload.text
    deliberating = from_agent
    if from_agent:
        text = FROM_AGENT_HEADER + text + FROM_AGENT_FOOTER + DELIBERATION_NOTE
    elif in_group:
        triggered = match_trigger(text)
        if triggered:
            note, seed = triggered
            text = OTHER_AGENTS_NOTE + seed + note
            deliberating = True
        else:
            text = OTHER_AGENTS_NOTE + text + CASUAL_NOTE

    reply, run_ai_texts = await run_chat_pipeline(payload.session_id, text)

    # Reply-routing checker: only the final AI message gets posted, so the
    # model's addressing can be lost between its own messages — or never
    # emitted at all. Deterministic fast paths first; the judge runs only
    # when the handle appeared nowhere in the run.
    if from_agent and STOCK_HANDLE not in reply:
        carried = any(STOCK_HANDLE in t for t in run_ai_texts)
        if carried or await judge_should_route(payload.text, reply):
            reply = f"{STOCK_HANDLE}\n\n{reply}"

    if in_group:
        log_debate_message(payload.session_id, SELF_NAME, reply)

    if deliberating:
        await check_contract_compliance(reply)

    # Termination brief: this reply ends the exchange (no handle survived the
    # routing block above, so it is meant for the humans) and a real dissent
    # exists to quote. Must run AFTER the routing block, which prepends the
    # handle when it decides to keep the debate going. The handle test is
    # case-insensitive to match the bridge's mention gate — a case-mismatched
    # handle the bridge still delivers must not be classified as terminal, or
    # the human is told the debate concluded while it carries on.
    if deliberating and STOCK_HANDLE.lower() not in reply.lower():
        dissent = last_from_speaker(payload.session_id, OTHER_AGENT_NAME)
        if dissent:
            brief = await write_brief(payload.session_id, dissent)
            if brief:
                clear_debate_log(payload.session_id)
                return {"text": brief, "done": True, "notify_operator": True}
        else:
            # Logged so "no brief" is distinguishable from a bug. Session id
            # only — this module never logs message contents.
            #
            # WARNING, not INFO, on purpose — do not demote this. The condition
            # is normal and expected, not an error, but the sibling agent ships
            # no logging config (no basicConfig/dictConfig anywhere), so its root
            # logger sits at WARNING and every app-level INFO record is dropped:
            # verified live, `grep -c 'termination brief skipped' uvicorn.log`
            # returned 0 after this branch had run. A line that vanishes exactly
            # when someone asks "why did no brief appear?" fails the one job it
            # has, and both agents must report this event identically. The
            # module's other brief-failure lines are WARNING too.
            logger.warning(
                "termination brief skipped: no dissent logged for session %s",
                payload.session_id,
            )

    return {"text": reply, "done": True}


# Per-session debate log, newest last. In-memory and lost on restart — the same
# tradeoff the bridge's guard counters accept; a lost log just means no brief.
# Mentions alternate in a two-bot debate, so this agent's own view is
# effectively the full two-sided transcript.
_DEBATE_LOG: dict[str, list[tuple[str, str]]] = {}


def log_debate_message(session_id: str, speaker: str, text: str) -> None:
    entries = _DEBATE_LOG.setdefault(session_id, [])
    entries.append((speaker, text))
    del entries[:-DEBATE_LOG_CAP]


def last_from_speaker(session_id: str, speaker: str) -> str | None:
    for logged_speaker, text in reversed(_DEBATE_LOG.get(session_id, [])):
        if logged_speaker == speaker:
            return text
    return None


def debate_transcript(session_id: str) -> tuple[str, int]:
    entries = _DEBATE_LOG.get(session_id, [])
    return "\n\n".join(f"{s}: {t}" for s, t in entries), len(entries)


def clear_debate_log(session_id: str) -> None:
    _DEBATE_LOG.pop(session_id, None)


def _one_line(value: str) -> str:
    """Collapse whitespace so a model-authored field cannot forge its own
    section. Without this, a newline plus a DISSENT header inside `result`
    renders a fabricated dissent block above the genuine one — handing the
    dissent guarantee back to model compliance, which it must never depend on.
    """
    return " ".join(value.split())


def _no_mentions(text: str) -> str:
    """Strip every '@' off any handle so a posted brief cannot pass the bridge's
    mention gate and restart the deliberation it is reporting on. The name
    survives, only the mention markers go. The '+' is load-bearing: against
    "@@handle" a single-'@' pattern matches from the second one and leaves the
    first behind — a live mention the gate's substring test still delivers.
    """
    return re.sub(r"@+(\w+)", r"\1", text)


def parse_brief_json(raw: str) -> dict | None:
    """Validate the brief-writer's JSON. None means 'unusable — post the reply'."""
    try:
        data = json.loads(raw[raw.index("{"):raw.rindex("}") + 1])
    except ValueError:  # covers JSONDecodeError and a missing brace
        return None
    if not isinstance(data, dict):
        return None
    question, result, why = data.get("question"), data.get("result"), data.get("why")
    if not isinstance(question, str) or not question.strip():
        return None
    if not isinstance(result, str) or not result.strip():
        return None
    if not isinstance(why, list) or not why:
        return None
    if not all(isinstance(w, str) and w.strip() for w in why):
        return None
    if data.get("confidence") not in ("low", "medium", "high"):
        return None
    approval = data.get("approval")
    if approval is not None and not isinstance(approval, str):
        return None
    fields = [question, result, *why] + ([approval] if isinstance(approval, str) else [])
    for marker in DISSENT_FORGERY_MARKERS:
        if any(re.search(marker, f, re.IGNORECASE) for f in fields):
            # Distinct from the caller's generic "unusable JSON" warning so the
            # false-positive rate of these markers is measurable. The marker
            # only — never the field contents (this module logs no chat text).
            logger.warning(
                "brief dropped: a model field matched dissent-attribution "
                "marker %s",
                marker,
            )
            return None
    return {
        "question": _one_line(question),
        "result": _one_line(result),
        "why": [_one_line(w) for w in why],
        "confidence": data["confidence"],
        "approval": _one_line(approval) if isinstance(approval, str) and approval.strip() else None,
    }


def format_brief(data: dict, message_count: int, dissent: str) -> str:
    """Render the brief. The dissent is a literal copy — never model-rewritten.

    Collapsing whitespace, dropping the '@' from handles, and dropping a handle
    that LEADS the dissent are the only alterations sanctioned on the otherwise-
    verbatim quote. The "agent names appear without @" rule exists because an
    @handle in a posted brief passes the bridge's mention gate and restarts the
    deliberation being reported on; every model-authored field gets that same
    treatment. A leading handle goes because it is addressing metadata the
    sender's routing layer prepended, not part of its argument — removing it
    makes the quote more faithful to "its own words", not less.
    """
    heads = "|".join(re.escape(h.lstrip("@")) for h in DISSENT_LEADING_HANDLES)
    # One leading token, and only a real handle ('@' required): a handle
    # mid-sentence is something the agent actually said and survives, keeping
    # just the bare name via _no_mentions as before.
    quote = _no_mentions(
        re.sub(rf"^@+(?:{heads}),?\s*", "", _one_line(dissent), count=1, flags=re.IGNORECASE)
    )
    if len(quote) > DISSENT_CAP:
        quote = quote[:DISSENT_CAP].rstrip() + "…"
    lines = [
        f"DEBATE — {_no_mentions(data['question'])}",
        f"{SELF_NAME} vs {OTHER_AGENT_NAME} · {message_count} messages"
        f" · confidence: {data['confidence']}",
        "",
        "RESULT",
        _no_mentions(data["result"]),
        "",
        "WHY",
    ]
    lines += [f"{i}. {_no_mentions(reason)}" for i, reason in enumerate(data["why"], 1)]
    lines += ["", f"DISSENT — {OTHER_AGENT_NAME}, its own words", f'"{quote}"']
    if data["approval"]:
        lines += [
            "",
            "── NEEDS YOUR APPROVAL ──",
            f"Change: {_no_mentions(data['approval'])}",
            "Reply approve / no / or say what to change.",
            "Nothing happens until you do.",
        ]
    lines += ["", "brief v1"]
    return "\n".join(lines)
