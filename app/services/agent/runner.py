"""
One turn of the conversation, in a fixed order:

1. a shared location is saved
2. an attached photo is analysed, or its saved diagnosis is used again
3. the agent answers, with two tools: get_weather and save_farmer_profile
4. the exchange is added to the chat history

Steps 1 and 2 are code, so the model cannot skip them. The history is in Redis
by phone number, so any worker can handle the next message.
"""

import uuid

from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage

from app.services.agent import llm, memory, vision
from app.services.agent.metrics import Meter, MeterCalls
from app.services.agent.profile import load_profile, save_location
from app.services.agent.prompts import SYSTEM_PROMPT, turn_message
from app.services.agent.tools import build_tools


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
    meter.save("answered")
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

    agent = create_agent(
        model=llm.agent_model(),
        tools=build_tools(phone),
        system_prompt=SYSTEM_PROMPT,
        middleware=[MeterCalls(meter)],
    )
    messages = [
        *memory.load_history(phone),
        HumanMessage(content=turn_message(profile, text, photo, location)),
    ]
    result = agent.invoke({"messages": messages}, config={"recursion_limit": 12})

    reply = _final_text(result.get("messages", [])[len(messages):])
    if not reply:
        raise EmptyAgentReply("Agent returned no text")

    memory.save_history(phone, " ".join(remembered) or "[empty message]", reply)
    return reply


def _final_text(messages: list) -> str:
    for message in reversed(messages):
        if isinstance(message, AIMessage):
            text = llm.content_to_text(message.content).strip()
            if text:
                return text
    return ""
