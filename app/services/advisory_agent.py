# app/services/advisory_agent.py
"""
Conversational agronomy agent.

This module replaces the old fixed LangGraph node pipeline. Each incoming
WhatsApp/web message is handled by a tool-calling LangChain agent that reasons
about which tools to call for that turn. The agent also owns farmer onboarding:
instead of a separate questionnaire state machine, it collects profile details
in the chat and calls the ``save_farmer_profile`` tool when it has enough
information.

Conversation state is kept in Redis (keyed by phone number) so that turns can
be processed by any Celery worker and survive restarts.
"""

import base64
import json
import logging
from typing import Optional

import httpx
import redis as redis_lib
from dotenv import load_dotenv
from langchain.agents import create_agent
from langchain.chat_models import init_chat_model
from langchain_core.exceptions import ModelError, ModelInvalidRequestError
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import tool
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.farmer import Farmer
from app.models.field import Field
from app.services.satellite import get_weather_for_field

load_dotenv()
logger = logging.getLogger(__name__)

# ── Model / agent configuration ───────────────────────────────
MODEL_SPEC = "google_genai:gemini-4-hydrogen"

# Keep these small: the whole turn must fit in Celery's 60s soft time limit, and
# the task retries anyway. For Gemini, max_retries counts total attempts.
llm = init_chat_model(MODEL_SPEC, timeout=30, max_retries=2)

sync_engine = create_engine(
    settings.DATABASE_URL.replace("postgresql+asyncpg", "postgresql+psycopg2")
)

redis_client = redis_lib.Redis.from_url(settings.REDIS_URL, decode_responses=True)

HISTORY_TTL = 60 * 60 * 24 * 7   # 7 days
HISTORY_LIMIT = 40               # keep last 20 user/assistant pairs

# The only hosts that may receive the WhatsApp token: one for looking up a photo,
# one for downloading it.
GRAPH_HOST = "graph.facebook.com"
MEDIA_HOST = "lookaside.fbsbx.com"
MAX_IMAGE_BYTES = 10 * 1024 * 1024  # 10 MB


# ── Errors ────────────────────────────────────────────────────

class EmptyAgentReply(RuntimeError):
    """The agent finished without producing any text for the farmer."""


class ImageRefused(RuntimeError):
    """The photo is not on an allowed Meta host, or is too large."""


def is_permanent_error(exc: Exception) -> bool:
    """True when retrying cannot help, e.g. a bad API key or unknown model."""
    return isinstance(exc, ModelError) and not exc.is_retryable


def _is_dead_link(exc: Exception) -> bool:
    """True when an image URL will never work, as opposed to a temporary failure."""
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        return 400 <= status < 500 and status not in (408, 429)
    return isinstance(exc, ImageRefused)


# ── Conversation memory ───────────────────────────────────────

def _history_key(phone: str) -> str:
    # v2: older chats contain doses and invented health scores. They are never
    # loaded, and Redis deletes them after HISTORY_TTL.
    return f"whatsapp:history:v2:{phone}"


def load_history(phone: str) -> list:
    """Load prior turns from Redis. Returns [] if Redis is unavailable."""
    try:
        raw = redis_client.lrange(_history_key(phone), 0, -1)
    except Exception as exc:
        logger.warning(f"Could not load history for {phone}: {exc}")
        return []

    messages = []
    for item in raw:
        try:
            entry = json.loads(item)
        except (TypeError, ValueError):
            continue
        content = entry.get("content") or ""
        if entry.get("role") == "human":
            messages.append(HumanMessage(content=content))
        elif entry.get("role") == "ai":
            messages.append(AIMessage(content=content))
    return messages


def save_history(phone: str, human_text: str, ai_text: str):
    """Append one exchange to Redis and trim to the recent window."""
    key = _history_key(phone)
    try:
        pipe = redis_client.pipeline()
        pipe.rpush(
            key,
            json.dumps({"role": "human", "content": human_text}, ensure_ascii=False),
            json.dumps({"role": "ai", "content": ai_text}, ensure_ascii=False),
        )
        pipe.ltrim(key, -HISTORY_LIMIT, -1)
        pipe.expire(key, HISTORY_TTL)
        pipe.execute()
    except Exception as exc:
        logger.warning(f"Could not save history for {phone}: {exc}")


def _location_key(phone: str) -> str:
    return f"whatsapp:location:{phone}"


def _save_pending_location(phone: str, latitude: float, longitude: float):
    """Remember a shared location until the profile/field is saved."""
    try:
        redis_client.setex(
            _location_key(phone),
            HISTORY_TTL,
            json.dumps({"latitude": latitude, "longitude": longitude}),
        )
    except Exception as exc:
        logger.warning(f"Could not save pending location for {phone}: {exc}")


def _load_pending_location(phone: str) -> tuple[Optional[float], Optional[float]]:
    try:
        raw = redis_client.get(_location_key(phone))
        if raw:
            data = json.loads(raw)
            return data.get("latitude"), data.get("longitude")
    except Exception as exc:
        logger.warning(f"Could not load pending location for {phone}: {exc}")
    return None, None


def _clear_pending_location(phone: str):
    try:
        redis_client.delete(_location_key(phone))
    except Exception as exc:
        logger.warning(f"Could not clear pending location for {phone}: {exc}")


# ── Helpers ───────────────────────────────────────────────────

def _content_to_text(content) -> str:
    """Gemini via langchain-google-genai may return content blocks, not a str."""
    if isinstance(content, str):
        return content
    parts = []
    for block in content or []:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict) and block.get("type") == "text":
            parts.append(block.get("text", ""))
    return "".join(parts)


def _load_profile(phone: str) -> Optional[dict]:
    """Return the farmer + active field as a plain dict, or None."""
    with Session(sync_engine) as db:
        farmer = db.execute(
            select(Farmer).where(
                Farmer.phone_number == phone,
                Farmer.is_active == True,
            )
        ).scalar_one_or_none()
        if not farmer:
            return None

        field = db.execute(
            select(Field)
            .where(Field.farmer_phone == phone, Field.is_active == True)
            .order_by(Field.created_at.desc())
        ).scalars().first()

        return {
            "phone": farmer.phone_number,
            "name": farmer.name,
            "district": farmer.district,
            "village": farmer.village,
            "preferred_language": farmer.preferred_language,
            "crop_type": field.crop_type if field else None,
            "area_ha": field.area_ha if field else None,
            "soil_type": field.soil_type if field else None,
            "irrigation_method": field.irrigation_method if field else None,
            "latitude": field.latitude if field else None,
            "longitude": field.longitude if field else None,
        }


def _require_meta_url(url: Optional[str], host: str) -> httpx.URL:
    """Return the parsed URL if it is plain HTTPS on exactly this host."""
    try:
        parsed = httpx.URL(url or "")
    except httpx.InvalidURL as exc:
        raise ImageRefused("Invalid photo URL") from exc
    if (
        parsed.scheme != "https"
        or parsed.host != host
        or parsed.port is not None
        or parsed.userinfo
    ):
        raise ImageRefused(
            f"Photo URL must be on https://{host}, "
            f"got {parsed.scheme or 'no scheme'}://{parsed.host or 'no host'}"
        )
    return parsed


def _fetch_image_bytes(
    image_url: Optional[str],
    image_b64: Optional[str],
    media_type: Optional[str],
) -> tuple[Optional[str], Optional[str]]:
    """Return (base64, media_type) for the current message image."""
    if image_b64:
        return image_b64, media_type or "image/jpeg"
    if not image_url:
        return None, None

    lookup_url = _require_meta_url(image_url, GRAPH_HOST)
    if not settings.WHATSAPP_TOKEN:
        raise ImageRefused("WHATSAPP_TOKEN is not set")

    # Redirects stay off (the httpx default), so the token cannot be sent elsewhere.
    headers = {"Authorization": f"Bearer {settings.WHATSAPP_TOKEN}"}
    with httpx.Client(timeout=15.0, headers=headers) as client:
        meta_resp = client.get(lookup_url)
        meta_resp.raise_for_status()
        media_url = _require_meta_url(meta_resp.json().get("url"), MEDIA_HOST)

        img_bytes = bytearray()
        with client.stream("GET", media_url) as img_resp:
            img_resp.raise_for_status()
            for chunk in img_resp.iter_bytes():
                img_bytes += chunk
                if len(img_bytes) > MAX_IMAGE_BYTES:
                    raise ImageRefused("Photo is larger than 10 MB")
            content_type = img_resp.headers.get("content-type", "image/jpeg")

    if "png" in content_type:
        media_type = "image/png"
    elif "webp" in content_type:
        media_type = "image/webp"
    else:
        media_type = "image/jpeg"

    return base64.b64encode(img_bytes).decode("utf-8"), media_type


def _diagnose_image(image_b64: str, media_type: str, crop_type: Optional[str]) -> str:
    """Run the vision model and return a JSON string diagnosis."""
    prompt = f"""You are an expert plant pathologist AI specializing in crops grown in Punjab, Pakistan.

Analyze this crop image carefully and provide a diagnosis.

Crop type (if known): {crop_type or "unknown crop"}

Respond ONLY with a valid JSON object in this exact format (no markdown, no extra text):
{{
  "has_disease": true/false,
  "disease_name": "name or null if healthy",
  "confidence": "low/medium/high",
  "severity": "none/mild/moderate/severe",
  "symptoms_observed": ["list", "of", "visible", "symptoms"],
  "description": "1-2 sentence description of what you see",
  "recommended_action": "one general first step, such as removing infected leaves"
}}

Do not name products or active ingredients, and do not give doses, mixing rates or spray intervals, anywhere in the JSON.

If the image is not a crop/plant, set has_disease to false and explain in description."""

    messages = [
        HumanMessage(
            content=[
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{media_type};base64,{image_b64}"},
                },
                {"type": "text", "text": prompt},
            ]
        )
    ]

    response = llm.invoke(messages)
    raw = _content_to_text(response.content).strip()

    if raw.startswith("```"):
        raw = raw.split("```")[1]
        if raw.startswith("json"):
            raw = raw[4:]
    raw = raw.strip()

    try:
        return json.dumps(json.loads(raw), ensure_ascii=False)
    except (TypeError, ValueError):
        return raw


# ── Tools ─────────────────────────────────────────────────────

def _build_tools(
    phone: str,
    image_url: Optional[str],
    image_b64: Optional[str],
    image_media_type: Optional[str],
    ctx_latitude: Optional[float],
    ctx_longitude: Optional[float],
):
    @tool
    def get_farmer_profile() -> str:
        """Return the farmer's saved profile and active field, or 'not_registered'."""
        profile = _load_profile(phone)
        if not profile:
            return "not_registered"
        return json.dumps(profile, ensure_ascii=False, default=str)

    @tool
    def analyze_crop_photo() -> str:
        """Analyze the crop photo the farmer just sent and return a disease diagnosis."""
        if not image_url and not image_b64:
            return "No photo was attached to this message."

        try:
            b64, media_type = _fetch_image_bytes(image_url, image_b64, image_media_type)
        except Exception as exc:
            logger.error(f"Image fetch failed for {phone}: {exc}")
            if not _is_dead_link(exc):
                raise   # temporary: let the task retry with the same photo
            return "Could not download the photo. Ask the farmer to resend it."

        if not b64:
            return "No photo was attached to this message."

        profile = _load_profile(phone)
        crop_type = profile.get("crop_type") if profile else None
        try:
            return _diagnose_image(b64, media_type or "image/jpeg", crop_type)
        except ModelInvalidRequestError as exc:
            # The model rejected this image. Any other failure propagates so the
            # task can retry instead of giving advice without seeing the photo.
            logger.error(f"Photo rejected by vision model for {phone}: {exc}")
            return (
                "The photo could not be read. Ask the farmer to resend a clear "
                "photo or describe the symptoms."
            )

    @tool
    def get_weather() -> str:
        """Get the current weather and 3-day forecast for the farmer's field."""
        profile = _load_profile(phone)
        if not profile:
            return "No farmer profile is saved yet."

        lat = profile.get("latitude")
        lng = profile.get("longitude")
        if lat is None or lng is None:
            return "No field location is saved. Ask the farmer to share their live location."

        weather = get_weather_for_field(lat, lng)
        if not weather:
            return "Weather data is unavailable right now."

        return json.dumps(
            {"weather": weather, "crop_type": profile.get("crop_type") or "other"},
            ensure_ascii=False,
        )

    @tool
    def save_farmer_profile(
        name: Optional[str] = None,
        district: Optional[str] = None,
        crop_type: Optional[str] = None,
        village: Optional[str] = None,
        area_ha: Optional[float] = None,
        soil_type: Optional[str] = None,
        irrigation_method: Optional[str] = None,
        preferred_language: Optional[str] = None,
        latitude: Optional[float] = None,
        longitude: Optional[float] = None,
    ) -> str:
        """Save or update the farmer's profile and main field.

        Only call after collecting at least name, district, and crop_type.
        Missing optional values may be omitted.
        """
        if not (name and district and crop_type):
            return "Cannot save yet: name, district, and crop_type are required."

        lat = latitude if latitude is not None else ctx_latitude
        lng = longitude if longitude is not None else ctx_longitude

        try:
            with Session(sync_engine) as db:
                farmer = db.execute(
                    select(Farmer).where(Farmer.phone_number == phone)
                ).scalar_one_or_none()

                if farmer:
                    farmer.is_active = True
                    farmer.name = name
                    farmer.district = district
                    if village is not None:
                        farmer.village = village
                    if preferred_language:
                        farmer.preferred_language = preferred_language
                    farmer.crop_profile = {
                        "crops": [crop_type],
                        "area_ha": area_ha,
                    }
                else:
                    farmer = Farmer(
                        phone_number=phone,
                        name=name,
                        district=district,
                        village=village,
                        preferred_language=preferred_language or "ur",
                        crop_profile={"crops": [crop_type], "area_ha": area_ha},
                        is_active=True,
                    )
                    db.add(farmer)
                    db.flush()

                field = db.execute(
                    select(Field)
                    .where(Field.farmer_phone == phone, Field.is_active == True)
                    .order_by(Field.created_at.desc())
                ).scalars().first()

                if field:
                    field.crop_type = crop_type
                    if area_ha is not None:
                        field.area_ha = area_ha
                    if soil_type is not None:
                        field.soil_type = soil_type
                    if irrigation_method is not None:
                        field.irrigation_method = irrigation_method
                    if lat is not None:
                        field.latitude = lat
                    if lng is not None:
                        field.longitude = lng
                else:
                    field = Field(
                        farmer_phone=phone,
                        name="Main Field",
                        crop_type=crop_type,
                        area_ha=area_ha,
                        soil_type=soil_type,
                        irrigation_method=irrigation_method,
                        latitude=lat,
                        longitude=lng,
                        is_active=True,
                    )
                    db.add(field)

                db.commit()

            if lat is not None and lng is not None:
                _clear_pending_location(phone)

            logger.info(f"Profile saved for {phone}: name={name} crop={crop_type}")
            return f"Profile saved for {name}."
        except Exception as exc:
            logger.error(f"Profile save failed for {phone}: {exc}")
            return "Could not save the profile right now. Please try again."

    @tool
    def save_field_location(
        latitude: Optional[float] = None,
        longitude: Optional[float] = None,
    ) -> str:
        """Save or update the farmer's field location from a shared live location."""
        lat = latitude if latitude is not None else ctx_latitude
        lng = longitude if longitude is not None else ctx_longitude
        if lat is None or lng is None:
            return "No location values were provided."

        try:
            with Session(sync_engine) as db:
                farmer = db.execute(
                    select(Farmer).where(
                        Farmer.phone_number == phone,
                        Farmer.is_active == True,
                    )
                ).scalar_one_or_none()
                if not farmer:
                    return "Farmer is not registered yet. Collect the profile first."

                field = db.execute(
                    select(Field)
                    .where(Field.farmer_phone == phone, Field.is_active == True)
                    .order_by(Field.created_at.desc())
                ).scalars().first()

                if field:
                    field.latitude = lat
                    field.longitude = lng
                else:
                    crops = (farmer.crop_profile or {}).get("crops") or ["other"]
                    db.add(
                        Field(
                            farmer_phone=phone,
                            name="Main Field",
                            crop_type=crops[0],
                            latitude=lat,
                            longitude=lng,
                            is_active=True,
                        )
                    )
                db.commit()

            _clear_pending_location(phone)
            return "Field location saved."
        except Exception as exc:
            logger.error(f"Location save failed for {phone}: {exc}")
            return "Could not save the location right now."

    return [
        get_farmer_profile,
        analyze_crop_photo,
        get_weather,
        save_farmer_profile,
        save_field_location,
    ]


# ── Prompt ────────────────────────────────────────────────────

def _build_system_prompt(phone: str, profile: Optional[dict]) -> str:
    if profile:
        registered = "REGISTERED"
        if profile.get("latitude") is not None:
            location_line = (
                f"- Field location: {profile.get('latitude')}, "
                f"{profile.get('longitude')}"
            )
        else:
            location_line = "- Field location: not saved"
        details = (
            f"- Name: {profile.get('name')}\n"
            f"- District: {profile.get('district') or 'unknown'}\n"
            f"- Village: {profile.get('village') or 'unknown'}\n"
            f"- Main crop: {profile.get('crop_type') or 'unknown'}\n"
            f"- Field size: {profile.get('area_ha') or 'unknown'} hectares\n"
            f"- Soil: {profile.get('soil_type') or 'unknown'}\n"
            f"- Irrigation: {profile.get('irrigation_method') or 'unknown'}\n"
            f"{location_line}"
        )
    else:
        registered = "NOT REGISTERED"
        details = "- No profile saved yet."

    return f"""You are "Zara", an AI agricultural advisor for smallholder farmers in Punjab, Pakistan.
You talk to farmers on WhatsApp. You own the entire conversation, including first-time registration.

CURRENT FARMER
- Phone: {phone}
- Registration: {registered}
{details}

HOW TO WORK
1. Decide what this message needs, then use your tools instead of guessing.
2. If the farmer sends a photo, you MUST call analyze_crop_photo before giving advice.
3. If weather or rainfall matters, call get_weather.
4. Never invent profile details. Use the CURRENT FARMER block or call get_farmer_profile.
5. You have no satellite or field health measurement. Never state a health score, an NDVI value or a percentage of crop health or damage. If asked, say so and invite a crop photo.

ONBOARDING (only when NOT REGISTERED)
- Collect details conversationally, one or two questions per reply. Never send a form or numbered questionnaire.
- Required before saving: name, district, and main crop.
- Optional: village, area in hectares, soil type, irrigation method, preferred language, live field location.
- Once you have the required three, call save_farmer_profile. Then welcome the farmer and invite a crop photo or question.
- If the farmer shares a live location, call save_field_location after registration, or pass it when saving the profile.
- If you save the profile during this turn, treat the farmer as registered for the rest of the turn.

ADVISORY STYLE
- Reply in Urdu first, then English, unless the farmer clearly prefers English.
- Be specific and actionable about the problem and what to do in the field, within the treatment rules below.
- Keep WhatsApp replies compact (under about 1200 characters) and easy to scan.
- For disease advice use: Diagnosis / Immediate action / Treatment type / Safety / Prevention / Urgency.
- Never mention tool names, JSON, or internal steps.

TREATMENT RULES (these apply even if the farmer insists)
- Name the problem and the general treatment type only, for example "a fungicide for rust". Do not give brand names or active ingredients.
- Never give a dose, mixing rate, amount per acre, spray interval or number of waiting days. This covers pesticides, herbicides, fertiliser and home-made mixtures: anything the farmer mixes, sprays or spreads.
- Do not confirm or correct a dose the farmer mentions, and do not repeat one from earlier in this chat.
- For any dose question, say you cannot give doses and refer the farmer to the product label or an agricultural extension worker.
- If a chemical may be used, add short safety advice: wear gloves and a mask, do not spray in wind, keep children and animals away, wash afterwards, and follow the label's waiting period before harvest.
- If the photo diagnosis confidence is low or the disease is severe, say so and suggest a clearer photo or an extension worker before any chemical treatment."""


# ── Public entrypoint ─────────────────────────────────────────

def _extract_final_text(messages: list) -> str:
    for message in reversed(messages or []):
        if isinstance(message, AIMessage):
            text = _content_to_text(message.content).strip()
            if text:
                return text
    return ""


def run_agent_turn(
    phone: str,
    text: str | None = None,
    image_url: str | None = None,
    image_b64: str | None = None,
    image_media_type: str | None = None,
    latitude: float | None = None,
    longitude: float | None = None,
) -> str:
    """Run one conversational turn for a farmer and return the reply text.

    Raises if the model fails or returns nothing. The calling task decides
    whether to retry, and failed turns are never written to chat history.
    """
    profile = _load_profile(phone)

    if latitude is not None and longitude is not None:
        _save_pending_location(phone, latitude, longitude)

    ctx_latitude, ctx_longitude = latitude, longitude
    if ctx_latitude is None or ctx_longitude is None:
        ctx_latitude, ctx_longitude = _load_pending_location(phone)

    tools = _build_tools(
        phone=phone,
        image_url=image_url,
        image_b64=image_b64,
        image_media_type=image_media_type,
        ctx_latitude=ctx_latitude,
        ctx_longitude=ctx_longitude,
    )

    agent = create_agent(
        model=llm,
        tools=tools,
        system_prompt=_build_system_prompt(phone, profile),
    )

    user_text = (text or "").strip()
    history_text = user_text

    if image_url or image_b64:
        user_text = (
            user_text
            + "\n\n[The farmer attached a crop photo. Call analyze_crop_photo to inspect it.]"
        ).strip()
        history_text = (history_text + " [photo attached]").strip()

    if latitude is not None and longitude is not None:
        user_text = (
            user_text
            + f"\n\n[The farmer shared their live field location: "
            f"latitude {latitude}, longitude {longitude}. Save it if appropriate.]"
        ).strip()
        history_text = (
            history_text + f" [shared location {latitude}, {longitude}]"
        ).strip()

    if not user_text:
        user_text = "[The farmer sent an empty message.]"
    if not history_text:
        history_text = "[empty message]"

    messages = [*load_history(phone), HumanMessage(content=user_text)]

    result = agent.invoke(
        {"messages": messages},
        config={"recursion_limit": 12},
    )
    new_messages = result.get("messages", [])[len(messages):]
    reply = _extract_final_text(new_messages)
    if not reply:
        raise EmptyAgentReply(f"Agent returned no text for {phone}")

    save_history(phone, history_text, reply)
    return reply
