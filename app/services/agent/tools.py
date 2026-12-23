"""The two tools the agent may call."""

import json
import logging
from typing import Optional

from celery.exceptions import SoftTimeLimitExceeded
from langchain_core.tools import tool
from pydantic import ValidationError

from app.core.logs import mask_phone
from app.schemas.types import CROPS
from app.services.agent.profile import (
    MissingDetails,
    ProfileChange,
    explain,
    load_profile,
    save_profile,
)
from app.services.satellite import get_weather_for_field

logger = logging.getLogger(__name__)


def build_tools(phone: str) -> list:
    """Tools for this farmer only: the model cannot choose another phone."""

    @tool
    def get_weather() -> str:
        """Get the current weather and 3-day forecast for the farmer's field."""
        profile = load_profile(phone)
        if not profile:
            return "No farmer profile is saved yet."

        lat, lng = profile["latitude"], profile["longitude"]
        if lat is None or lng is None:
            return "No field location is saved. Ask the farmer to share their live location."

        weather = get_weather_for_field(lat, lng)
        if not weather:
            return "Weather data is unavailable right now."

        return json.dumps(
            {"weather": weather, "crop_type": profile["crop_type"] or "other"},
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
    ) -> str:
        """Save a new farmer's profile, or change details of a registered farmer.

        A new farmer needs at least name, district and crop_type. For a farmer
        who is already registered, pass only the details that change: only the
        details given are saved, and everything else is kept.

        crop_type must be one of: wheat, cotton, rice, sugarcane, maize, other.
        Use "other" for any other crop. area_ha is the field size in hectares.
        preferred_language is "ur" or "en".
        """
        try:
            change = ProfileChange(
                name=name,
                district=district,
                crop_type=crop_type,
                village=village,
                area_ha=area_ha,
                soil_type=soil_type,
                irrigation_method=irrigation_method,
                preferred_language=preferred_language,
            )
        except ValidationError as exc:
            return (
                f"Cannot save: {explain(exc)}. crop_type must be one of: "
                f"{', '.join(CROPS)}. Nothing was changed."
            )

        try:
            location_used = save_profile(phone, change)
        except MissingDetails:
            return "Cannot save yet: name, district, and crop_type are required."
        except SoftTimeLimitExceeded:
            raise   # the task is out of time, and tries again
        except Exception as exc:
            logger.error(f"Profile save failed for {mask_phone(phone)}: {type(exc).__name__}")
            return "Could not save the profile right now. Please try again."

        logger.info(f"Profile saved for {mask_phone(phone)}")
        # The farmer's own words are not repeated here, so they stay data.
        if location_used:
            return "Profile saved, with the location the farmer shared before."
        return "Profile saved."

    return [get_weather, save_farmer_profile]
