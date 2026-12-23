"""The Gemini models. Made on first use, so importing the app needs no key."""

from functools import lru_cache

from langchain.chat_models import init_chat_model
from langchain_core.exceptions import ModelError

from app.core.config import settings


def _make(timeout: int, attempts: int):
    options = {}
    if settings.GEMINI_THINKING_LEVEL:
        options["thinking_level"] = settings.GEMINI_THINKING_LEVEL
    # For Gemini, max_retries counts total attempts.
    return init_chat_model(
        settings.GEMINI_MODEL,
        model_provider="google_genai",
        api_key=settings.GOOGLE_API_KEY,
        timeout=timeout,
        max_retries=attempts,
        **options,
    )


# The whole turn must fit in Celery's 60 s soft time limit, and the task retries
# anyway. A retry does not repeat a finished photo analysis.
@lru_cache(maxsize=1)
def agent_model():
    return _make(timeout=30, attempts=2)


@lru_cache(maxsize=1)
def vision_model():
    return _make(timeout=25, attempts=1)


def is_permanent_error(exc: Exception) -> bool:
    """True when retrying cannot help, e.g. a bad API key or unknown model."""
    return isinstance(exc, ModelError) and not exc.is_retryable


def content_to_text(content) -> str:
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
