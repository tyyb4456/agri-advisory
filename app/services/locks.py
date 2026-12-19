# app/services/locks.py
"""
A small Redis lock with an owner token.

The lock expires on its own, so a dead worker cannot block a farmer forever,
and only the worker that holds the token can release it.
"""

import uuid

# Delete the key only if it still holds our token.
RELEASE_SCRIPT = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('del', KEYS[1]) "
    "else return 0 end"
)


def acquire(client, key: str, ttl_ms: int) -> str | None:
    """Take the lock for ttl_ms milliseconds. Returns the token, or None if busy."""
    token = uuid.uuid4().hex
    if client.set(key, token, nx=True, px=ttl_ms):
        return token
    return None


def release(client, key: str, token: str) -> bool:
    """Release the lock if we still own it. Returns False if someone else does."""
    return bool(client.eval(RELEASE_SCRIPT, 1, key, token))
