"""Structured logging setup (structlog on top of the standard library)."""

from __future__ import annotations

import logging
import sys

import structlog

from app.config import Settings

# Not personal data, and needed verbatim to debug: the restaurant's own WhatsApp sender
# (the Twilio number's digits, or the Meta phone_number_id).
_UNMASKED_LOG_KEYS = frozenset({"timestamp", "channel_account_external_id"})


def _mask_pii(_: object, __: str, event_dict: structlog.types.EventDict) -> structlog.types.EventDict:
    """Mask emails, phone numbers and card numbers in every logged value."""
    from app.ai.safety import mask_value  # imported late: safety itself logs

    return {k: v if k in _UNMASKED_LOG_KEYS else mask_value(v) for k, v in event_dict.items()}


def configure_logging(settings: Settings) -> None:
    level = getattr(logging, settings.log_level.upper(), logging.INFO)

    shared_processors: list[structlog.types.Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
    ]
    if settings.pii_masking_enabled:
        shared_processors.append(_mask_pii)
    renderer: structlog.types.Processor = (
        structlog.processors.JSONRenderer()
        if settings.log_json
        else structlog.dev.ConsoleRenderer(colors=sys.stderr.isatty())
    )

    structlog.configure(
        processors=[*shared_processors, structlog.stdlib.ProcessorFormatter.wrap_for_formatter],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )

    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared_processors,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.processors.format_exc_info,
            renderer,
        ],
    )
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)

    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level)
    for noisy in ("uvicorn.access", "botocore", "httpx", "httpx2"):
        logging.getLogger(noisy).setLevel(max(level, logging.WARNING))


def get_logger(name: str | None = None) -> structlog.stdlib.BoundLogger:
    return structlog.get_logger(name)
