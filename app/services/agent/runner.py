"""
One turn of the conversation, in a fixed order:

1. a shared location is saved
2. an attached photo is analysed, or its saved diagnosis is used again; a serious or
   unclear one opens a case for an extension worker
3. the agent answers, with two tools: get_weather and save_farmer_profile
4. the reply is checked for doses and products; a bad one is written again or replaced
5. an approved treatment is put in where the agent asked for it
6. the exchange is added to the chat history

Steps 1, 2, 4 and 5 are code, so the model cannot skip them. The history is in Redis
by phone number, so any worker can handle the next message.
"""

import json
import logging
import uuid

from celery.exceptions import SoftTimeLimitExceeded
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from app.services import escalation
from app.services.agent import llm, memory, treatments, vision
from app.services.agent.metrics import Meter, MeterCalls
from app.services.agent.profile import load_profile, save_location
from app.services.agent.prompts import SYSTEM_PROMPT, turn_message
from app.services.agent.safety import REWRITE_NOTE, SAFE_REPLY, reply_problem
from app.services.agent.tools import build_tools

logger = logging.getLogger(__name__)

# A refused reply is written again only this early in the turn. The new version
# may take 25 seconds, and the whole turn has 60.
REWRITE_BEFORE = 25  # seconds


class EmptyAgentReply(RuntimeError):
    """The agent finished without producing any text for the farmer."""


def run_agent_turn(
    *,
    phone: str,
    request_key: str,
    advisory_id: uuid.UUID | None = None,
    text: str | None = None,
    image_url: str | None = None,
    image_b64: str | None = None,
    latitude: float | None = None,
    longitude: float | None = None,
    channel: str = "whatsapp",
) -> str:
    """Run one conversational turn for a farmer and return the reply text.

    Raises if a model fails or returns nothing. The calling task decides
    whether to retry, and failed turns are never written to chat history.
    `request_key` names the message: a retry with the same key does not analyse
    its photo again.

    Every Gemini call is counted for this phone and channel. The caller checks
    the daily caps before starting a turn.
    """
    meter = Meter(phone, channel, has_photo=bool(image_url or image_b64))
    try:
        reply = _run(
            meter, phone, request_key, advisory_id, text, image_url, image_b64,
            latitude, longitude,
        )
    except Exception as exc:
        meter.save(type(exc).__name__)
        raise
    meter.save(meter.outcome)
    return reply


def _run(
    meter, phone, request_key, advisory_id, text, image_url, image_b64, latitude, longitude
) -> str:
    text = (text or "").strip()
    remembered = [text] if text else []

    location = None
    if latitude is not None and longitude is not None:
        location = save_location(phone, latitude, longitude)
        remembered.append("[shared location]")

    profile = load_profile(phone)

    photo = None
    if meter.has_photo:
        photo = vision.photo_result(
            phone=phone,
            request_key=request_key,
            advisory_id=advisory_id,
            crop_type=profile["crop_type"] if profile else None,
            image_url=image_url,
            image_b64=image_b64,
            meter=meter,
        )
        remembered.append("[photo attached]")
        # Before the agent runs, so a serious case is not lost if it fails.
        reason = escalation.reason_for(photo)
        if reason:
            escalation.open_case(phone, request_key, reason)

    rows = treatments.offered(profile, photo)
    agent = create_agent(
        model=llm.agent_model(),
        tools=build_tools(phone),
        system_prompt=SYSTEM_PROMPT,
        middleware=[MeterCalls(meter)],
    )
    messages = [
        *memory.load_history(phone),
        HumanMessage(content=turn_message(
            profile, text, photo, location, treatments.for_the_model(rows)
        )),
    ]
    result = agent.invoke({"messages": messages}, config={"recursion_limit": 12})

    reply = _final_text(result.get("messages", [])[len(messages):])
    if not reply:
        raise EmptyAgentReply("Agent returned no text")
    reply = _checked(reply, messages, meter)

    if meter.outcome == "blocked":
        escalation.open_case(phone, request_key, "blocked_reply")
    reply, history = treatments.fill_in(reply, rows)
    if not reply:
        raise EmptyAgentReply("The reply had only an unknown treatment")

    memory.save_history(phone, " ".join(remembered) or "[empty message]", history)
    return reply


def _checked(reply: str, messages: list, meter: Meter) -> str:
    """The reply if it is safe to send, or a new version, or SAFE_REPLY."""
    problem = reply_problem(treatments.without_markers(reply))
    if problem is None:
        return reply
    # Only the kind of problem: the reply itself is private.
    logger.warning(f"A reply was refused: it has a {problem}")

    if meter.seconds() < REWRITE_BEFORE:
        try:
            meter.count_call()
            answer = llm.vision_model().invoke([
                SystemMessage(content=SYSTEM_PROMPT),
                *messages,
                AIMessage(content=reply),
                HumanMessage(content=json.dumps({"app_note": REWRITE_NOTE})),
            ])
            meter.add_tokens(answer)
            second = llm.content_to_text(answer.content).strip()
            if second and reply_problem(treatments.without_markers(second)) is None:
                meter.outcome = "rewritten"
                return second
        except SoftTimeLimitExceeded:
            raise
        except Exception as exc:
            # The farmer still gets the safe reply, so the turn is not repeated.
            logger.warning(f"A refused reply could not be written again: {type(exc).__name__}")

    logger.warning("The safe reply was used instead")
    meter.outcome = "blocked"
    return SAFE_REPLY


def _final_text(messages: list) -> str:
    for message in reversed(messages):
        if isinstance(message, AIMessage):
            text = llm.content_to_text(message.content).strip()
            if text:
                return text
    return ""
