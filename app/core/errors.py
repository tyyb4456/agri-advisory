# app/core/errors.py
"""
Error tracking with Sentry. Off unless SENTRY_DSN is set.

Farmers' phone numbers and messages must never reach Sentry. An error's text
may contain them, so the text is not sent. Every event is built again from the
few safe values below, and anything else, including what a later version of the
SDK may add, is left out. The full error is in our own log.
"""

import logging
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _place(filename: str) -> str:
    """The path inside the project, or the file name."""
    try:
        return Path(filename).resolve().relative_to(ROOT).as_posix()
    except (ValueError, OSError):
        return Path(filename).name


def _safe_frame(frame: dict) -> dict:
    return {
        "filename": _place(frame.get("abs_path") or frame.get("filename") or ""),
        "function": frame.get("function"),
        "module": frame.get("module"),
        "lineno": frame.get("lineno"),
        "in_app": bool((frame.get("module") or "").startswith("app.")),
    }


def _safe_exception(error: dict) -> dict:
    frames = (error.get("stacktrace") or {}).get("frames") or []
    return {
        "type": error.get("type"),
        "module": error.get("module"),
        "value": "(the text is only in the server log)",
        "stacktrace": {"frames": [_safe_frame(frame) for frame in frames]},
    }


def _task_name(record: logging.LogRecord | None) -> str | None:
    from celery import current_task

    data = getattr(record, "data", None)       # set by Celery's own error lines
    if isinstance(data, dict) and data.get("name"):
        return str(data["name"])
    return current_task.name if current_task else None


def _only_safe_values(event: dict, hint: dict) -> dict:
    record = hint.get("log_record")
    safe = {
        key: event[key]
        for key in ("event_id", "timestamp", "platform", "level", "environment", "logger")
        if key in event
    }
    task = _task_name(record)
    if task:
        safe["tags"] = {"task": task}

    errors = (event.get("exception") or {}).get("values") or []
    if errors:
        safe["exception"] = {"values": [_safe_exception(error) for error in errors]}
    elif record is not None:
        place = f"{_place(record.pathname)} in {record.funcName}"
        safe["message"] = f"Error logged at {place}, line {record.lineno}"
        # One issue per place in the code.
        safe["fingerprint"] = [_place(record.pathname), str(record.funcName), str(record.lineno)]
    return safe


def _nothing(*_args):
    return None


def start(dsn: str, environment: str, transport=None):
    """
    Send logged errors to Sentry. Uncaught errors are logged by Uvicorn and
    Celery, so they are included.
    """
    if not dsn:
        return
    import sentry_sdk
    from sentry_sdk.integrations.logging import LoggingIntegration

    sentry_sdk.init(
        dsn=dsn,
        environment=environment,
        transport=transport,
        # Only the log handler. The other integrations read requests, SQL, Redis
        # commands and prompts, and add headers to calls to Meta and Google.
        default_integrations=False,
        auto_enabling_integrations=False,
        # level=None: by default every INFO line is sent as a "Sentry log".
        integrations=[
            LoggingIntegration(level=None, event_level=logging.ERROR, breadcrumb_level=None)
        ],
        before_send=_only_safe_values,
        before_breadcrumb=_nothing,
        before_send_log=_nothing,
        before_send_metric=_nothing,
        before_send_span=_nothing,
        max_breadcrumbs=0,
        max_request_body_size="never",
        auto_session_tracking=False,
        send_client_reports=False,
        enable_backpressure_handling=False,
    )
