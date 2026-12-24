"""
Approved doses for the agent, without letting it write one.

The model only sees a number and the name of the problem, and writes
[[TREATMENT 2]] where the treatment belongs. Code puts the approved text there,
word for word, after the rest of the reply has passed the check for doses.
"""

import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import sync_db
from app.core.config import settings
from app.models.treatment import Treatment

MAX_OFFERED = 40
MAX_SHOWN = 2            # in one reply
MAX_REPLY = 4000         # WhatsApp takes 4096 characters; a dose must never be cut

MARKER = re.compile(r"\[\[\s*TREATMENT\s*(\d{1,3})?[^\]]*\]\]", re.I)
# What the chat history says instead, so an old dose is never repeated from there.
REMEMBERED = "[approved treatment shown]"

_CROP_UR = {
    "wheat": "گندم", "cotton": "کپاس", "rice": "چاول", "sugarcane": "گنا", "maize": "مکئی",
}


def _words(name: str) -> str:
    return f" {' '.join(re.findall(r'\w+', name.lower()))} "


def _is_for(row: Treatment, disease: str) -> bool:
    """The whole name of the problem is in the diagnosis: "rust" does not match "yellow rust"."""
    return any(_words(name) in _words(disease) for name in (row.problem, *(row.aliases or [])))


def offered(profile: dict | None, photo: dict | None) -> list[Treatment]:
    """
    The approved rows the agent may choose from. After a photo, only rows for
    that diagnosis, and none if the diagnosis is not at least fairly sure.
    """
    crop = (profile or {}).get("crop_type")
    if not settings.APPROVED_DOSES_ENABLED or not crop:
        return []
    disease = None
    if photo is not None:
        diagnosis = photo.get("diagnosis") or {}
        disease = diagnosis.get("disease_name")
        if not disease or diagnosis.get("confidence") == "low":
            return []

    with Session(sync_db.engine) as db:
        rows = db.scalars(
            select(Treatment)
            .where(Treatment.crop == crop, Treatment.status == "approved")
            .order_by(Treatment.problem, Treatment.id)
        ).all()
        db.expunge_all()
    if disease:
        rows = [row for row in rows if _is_for(row, disease)]
    return list(rows[:MAX_OFFERED])


def for_the_model(rows: list[Treatment]) -> list[dict]:
    """No product and no dose: the model cannot copy what it never sees."""
    return [
        {"number": number, "problem": row.problem, "other_names": row.aliases or []}
        for number, row in enumerate(rows, 1)
    ]


def _text(row: Treatment) -> str:
    wait_ur = wait_en = ""
    if row.waiting_days:
        wait_ur = f"آخری سپرے کے بعد کٹائی سے پہلے {row.waiting_days} دن انتظار کریں۔\n"
        wait_en = f"Wait {row.waiting_days} days between the last spray and the harvest.\n"
    return (
        f"✅ *{_CROP_UR[row.crop]}: {row.problem}*\n"
        f"دوا: {row.product}\n"
        f"مقدار: {row.dose_ur}\n"
        f"{wait_ur}"
        f"✅ *{row.crop.capitalize()}: {row.problem}*\n"
        f"Product: {row.product}\n"
        f"Dose: {row.dose_en}\n"
        f"{wait_en}"
        f"Source: {row.source} ({row.source_date.isoformat()})"
    )


def without_markers(reply: str) -> str:
    """The reply as the model wrote it, for the check."""
    return MARKER.sub(" ", reply).replace(REMEMBERED, " ").strip()


def fill_in(reply: str, rows: list[Treatment]) -> tuple[str, str]:
    """
    (the reply for the farmer, the reply for the chat history). Numbers that were
    not offered, and more than MAX_SHOWN, are left out.
    """
    shown: list[int] = []

    def place(found: re.Match) -> str:
        number = int(found.group(1) or 0)
        if not 1 <= number <= len(rows) or number in shown or len(shown) == MAX_SHOWN:
            return ""
        shown.append(number)
        return f"\x00{number}\x00"

    marked = MARKER.sub(place, reply.replace("\x00", "").replace(REMEMBERED, "")).strip()

    def with_texts(text: str) -> str:
        return re.sub(r"\x00(\d+)\x00", lambda f: _text(rows[int(f.group(1)) - 1]), text)

    full = with_texts(marked)
    if shown and len(full) > MAX_REPLY:
        # Shorten the model's words, never the treatment.
        blocks = "\n\n".join(_text(rows[number - 1]) for number in shown)
        words = re.sub(r"\x00\d+\x00", " ", marked)
        full = f"{words[:MAX_REPLY - len(blocks) - 5].rstrip()}...\n\n{blocks}"
    return full, re.sub(r"\x00\d+\x00", REMEMBERED, marked)
