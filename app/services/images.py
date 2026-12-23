# app/services/images.py
"""Check that bytes are a usable crop photo before anything pays to analyse them."""

import io
import warnings

from PIL import Image

MAX_IMAGE_BYTES = 10 * 1024 * 1024        # 10 MB
MIN_SIDE_PX = 64                          # smaller shows nothing useful
MAX_PIXELS = 40_000_000                   # 40 megapixels; larger is a decompression bomb risk

MEDIA_TYPES = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp"}


class NotAPhoto(ValueError):
    """The bytes are not a JPEG, PNG or WebP photo we can use. The message says why."""


def check_photo(data: bytes) -> str:
    """Return the real media type of the photo, or raise NotAPhoto."""
    if len(data) > MAX_IMAGE_BYTES:
        raise NotAPhoto("Image too large (max 10 MB)")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            # Only these decoders may touch a stranger's file.
            with Image.open(io.BytesIO(data), formats=list(MEDIA_TYPES)) as image:
                kind = image.format
                width, height = image.size
                if kind in MEDIA_TYPES and width * height <= MAX_PIXELS:
                    image.verify()          # reads the whole file and checks its structure
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise NotAPhoto("Image has too many pixels") from exc
    except Exception as exc:
        raise NotAPhoto("Image must be a JPEG, PNG or WebP photo") from exc

    if kind not in MEDIA_TYPES:
        raise NotAPhoto("Image must be a JPEG, PNG or WebP photo")
    if width * height > MAX_PIXELS:
        raise NotAPhoto("Image has too many pixels")
    if min(width, height) < MIN_SIDE_PX:
        raise NotAPhoto("Image is too small to analyse")
    return MEDIA_TYPES[kind]
