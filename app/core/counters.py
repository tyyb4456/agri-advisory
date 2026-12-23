# app/core/counters.py
"""
Counters in Redis that always expire.

Counting and setting the expiry happen in one script, so a crash cannot leave a
counter that lives forever. A counter found without an expiry gets one.
"""

COUNT_SCRIPT = (
    "local count = redis.call('incr', KEYS[1]) "
    "local ttl = redis.call('ttl', KEYS[1]) "
    "if ttl < 0 then "
    "redis.call('expire', KEYS[1], ARGV[1]) "
    "ttl = tonumber(ARGV[1]) "
    "end "
    "return {count, ttl}"
)


def hit(client, key: str, seconds: int) -> tuple[int, int]:
    """Add one. Returns the new count and the seconds until it starts again."""
    count, ttl = client.eval(COUNT_SCRIPT, 1, key, seconds)
    return int(count), int(ttl)


async def hit_async(client, key: str, seconds: int) -> tuple[int, int]:
    """The same for the API's asynchronous connection."""
    count, ttl = await client.eval(COUNT_SCRIPT, 1, key, seconds)
    return int(count), int(ttl)
