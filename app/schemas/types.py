# app/schemas/types.py
"""
One set of validated types for the API and the agent tools (M9).

Use these instead of plain str/float wherever a value comes from outside: a
request body, a path or query parameter, a form field or a tool argument. The
database has CHECK constraints with the same limits, as a last line of defence.
"""

import re
import unicodedata
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, BeforeValidator, Field, StringConstraints

# ── Phone numbers ─────────────────────────────────────────────

# E.164: a + and 8 to 15 digits, never starting with 0.
E164 = re.compile(r"^\+[1-9][0-9]{7,14}$")
# The same rule for the database CHECK (Postgres regex).
E164_SQL = r"^\+[1-9][0-9]{7,14}$"
_SEPARATORS = re.compile(r"[\s\-.()]")


def normalize_phone(raw: str) -> str:
    """
    The one way a phone number is turned into its stored form, e.g. +923001234567.

    The phone links farmers, fields, advisories and WhatsApp messages, so every
    way in must use this, or one farmer becomes two.

    Accepted: +92 300-123 4567, 0092..., Pakistani local 03001234567, and bare
    international digits such as 923001234567 (WhatsApp's form, and what a + in
    a URL query becomes after it is read as a space).
    """
    if not isinstance(raw, str):
        raise ValueError("Phone number must be text")
    value = _SEPARATORS.sub("", raw)
    if value.startswith("+"):
        digits = value[1:]
    elif value.startswith("00"):
        digits = value[2:]
    elif value.startswith("0"):
        digits = "92" + value[1:]      # a Pakistani local number
    else:
        digits = value
    phone = "+" + digits
    if not E164.match(phone):
        raise ValueError("Phone number must be in international format, e.g. +923001234567")
    return phone


Phone = Annotated[str, BeforeValidator(normalize_phone)]


# ── Places and fields ─────────────────────────────────────────

MAX_AREA_HA = 10_000

Latitude = Annotated[float, Field(ge=-90, le=90)]
Longitude = Annotated[float, Field(ge=-180, le=180)]
AreaHa = Annotated[float, Field(gt=0, le=MAX_AREA_HA)]

CROPS = ("wheat", "cotton", "rice", "sugarcane", "maize", "other")


def _known_crop(value: str) -> str:
    crop = value.strip().lower()
    if crop not in CROPS:
        raise ValueError(f"crop_type must be one of: {', '.join(CROPS)}")
    return crop


Crop = Annotated[str, AfterValidator(_known_crop)]

Language = Literal["ur", "en"]


# ── Text ──────────────────────────────────────────────────────

def _one_line(value):
    """
    Line breaks become spaces, and control and invisible characters go. Two
    invisible ones stay, because Urdu words need them (ZWNJ and ZWJ).
    """
    if not isinstance(value, str):
        return value
    kept = []
    for char in value:
        kind = unicodedata.category(char)
        if kind in ("Cc", "Zl", "Zp"):
            kept.append(" ")
        elif kind != "Cf" or char in "\u200c\u200d":
            kept.append(char)
    return " ".join("".join(kept).split())


def _line(max_length: int):
    return Annotated[_text(max_length), BeforeValidator(_one_line)]


def _text(max_length: int, min_length: int = 1):
    return Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=min_length, max_length=max_length),
    ]


Name = _line(100)              # farmer, field, village, district: VARCHAR(100)
ShortText = _line(50)          # soil type, irrigation method: VARCHAR(50)
MAX_QUERY_LENGTH = 2000
QueryText = _text(MAX_QUERY_LENGTH)


# ── Paging ────────────────────────────────────────────────────

MAX_PAGE = 200


class CropProfile(BaseModel):
    """farmers.crop_profile: the crops grown and the total area."""

    crops: list[Crop] = Field(default_factory=list, max_length=10)
    area_ha: AreaHa | None = None
