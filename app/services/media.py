"""Safe download of WhatsApp photos."""

import time
from typing import Optional

import httpx

from app.core.config import settings

# The only hosts that may receive the WhatsApp token: one for looking up a photo,
# one for downloading it.
GRAPH_HOST = "graph.facebook.com"
MEDIA_HOST = "lookaside.fbsbx.com"
MAX_IMAGE_BYTES = 10 * 1024 * 1024  # 10 MB
MAX_SECONDS = 20                    # for the whole download


class ImageRefused(RuntimeError):
    """The photo is not on an allowed Meta host, or is too large."""


def is_dead_link(exc: Exception) -> bool:
    """True when an image URL will never work, as opposed to a temporary failure."""
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        return 400 <= status < 500 and status not in (408, 429)
    return isinstance(exc, ImageRefused)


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


def fetch_photo(image_url: Optional[str]) -> bytes:
    """
    Download a WhatsApp photo. Raises ImageRefused, or an httpx error that is
    worth a retry unless is_dead_link() says otherwise.
    """
    started = time.monotonic()
    lookup_url = _require_meta_url(image_url, GRAPH_HOST)
    if not settings.WHATSAPP_TOKEN:
        raise ImageRefused("WHATSAPP_TOKEN is not set")

    # Redirects stay off (the httpx default), so the token cannot be sent elsewhere.
    headers = {"Authorization": f"Bearer {settings.WHATSAPP_TOKEN}"}
    with httpx.Client(timeout=10.0, headers=headers) as client:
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
                # httpx limits each step, not the whole download.
                if time.monotonic() - started > MAX_SECONDS:
                    raise httpx.ReadTimeout("The photo download is too slow")
    return bytes(img_bytes)
