# app/services/login.py
"""
Login codes for farmers.

The worker makes a code and sends it by WhatsApp. Redis keeps only a keyed hash
of it, for 5 minutes. A code works once and allows 5 wrong tries. The API gives
the same answer for every phone number, and never looks up who is registered
before the code is proven.
"""

import hashlib
import hmac
import secrets

from app.core.config import settings

CODE_SECONDS = 300
MAX_TRIES = 5

# One script, so tries sent at the same moment are all counted and only one of
# them can use the code. The key holds "<wrong tries>:<hash>".
CHECK_SCRIPT = (
    "local saved = redis.call('get', KEYS[1]) "
    "if not saved then return 0 end "
    "local tries, digest = string.match(saved, '^(%d+):(.+)$') "
    "if digest == ARGV[1] then "
    "redis.call('del', KEYS[1]) "
    "return 1 "
    "end "
    "tries = tonumber(tries) + 1 "
    "if tries >= tonumber(ARGV[2]) then "
    "redis.call('del', KEYS[1]) "
    "else "
    "redis.call('set', KEYS[1], tries .. ':' .. digest, 'KEEPTTL') "
    "end "
    "return 0"
)


def code_key(phone: str) -> str:
    return f"login:code:{phone}"


def _digest(phone: str, code: str) -> str:
    # Keyed: a plain hash of 6 digits can be reversed in a moment.
    return hmac.new(
        settings.SECRET_KEY.encode(), f"login-code:{phone}:{code}".encode(), hashlib.sha256
    ).hexdigest()


def new_code(client, phone: str) -> str:
    """Make a code for this phone. It replaces an earlier one."""
    code = f"{secrets.randbelow(10**6):06d}"
    client.set(code_key(phone), f"0:{_digest(phone, code)}", ex=CODE_SECONDS)
    return code


async def use_code(client, phone: str, code: str) -> bool:
    """True once, if this is the code. For the API's asynchronous connection."""
    return bool(await client.eval(
        CHECK_SCRIPT, 1, code_key(phone), _digest(phone, code), MAX_TRIES
    ))
