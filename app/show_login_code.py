# app/show_login_code.py
"""
Show a login code for the farmer portal without WhatsApp. Development only:

    uv run python -m app.show_login_code 03001234567
"""

import sys

import redis as redis_lib

from app.core.config import settings
from app.schemas.types import normalize_phone
from app.services import login


def main(arguments: list[str], client=None) -> int:
    if not settings.is_development:
        print("This works only with ENVIRONMENT=development.")
        return 1
    try:
        [raw] = arguments
        phone = normalize_phone(raw)
    except ValueError:
        print("Give one phone number, for example: python -m app.show_login_code 03001234567")
        return 1
    client = client or redis_lib.Redis.from_url(settings.REDIS_URL, decode_responses=True)
    print(f"{login.new_code(client, phone)}  (valid for {login.CODE_SECONDS // 60} minutes)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
