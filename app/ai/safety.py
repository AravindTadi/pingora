"""Input safety: PII masking, content moderation and prompt-injection hygiene.

Everything here runs on customer text before it reaches the model, the stored transcript
or the logs.

- ``mask_pii`` replaces emails, phone numbers and card-like numbers with placeholders.
  Ordering needs none of them: the customer is identified by the WhatsApp sender id and the
  pickup name is handled by the cart, not by free text.
- ``Moderator`` decides whether a message is abusive (sexual, hate). The Bedrock Guardrails
  implementation is the real classifier; the term list is a small restaurant-owned extra.
  Keyword lists alone are a poor fit for a food menu ("breast", "cocktail", "thigh").
- ``wrap_customer_text`` puts customer text inside a tag the system prompt declares to be
  data, after removing any reserved tags the customer typed themselves.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from typing import Any, Protocol

from app.config import Settings
from app.logging_config import get_logger

log = get_logger(__name__)

EMAIL_TOKEN = "[email]"
PHONE_TOKEN = "[phone]"
CARD_TOKEN = "[card]"

# The lookbehind pins a match to the start of a run of address characters. Without it the
# engine retries from every position inside a long run that has no "@" (quadratic time).
_EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# A run of digits with the usual separators. Classified by digit count below, so short
# numbers (quantities, times, prices, order numbers) are left alone.
_DIGIT_RUN = re.compile(r"(?<![\w$#])\+?\(?\d(?:[\s().-]{0,2}\d){8,18}(?!\w)")


def _luhn_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def mask_pii(text: str) -> tuple[str, list[str]]:
    """Return (masked text, kinds found). Idempotent: placeholders are never re-masked."""
    found: list[str] = []

    def email(_: re.Match[str]) -> str:
        found.append("email")
        return EMAIL_TOKEN

    def digits(match: re.Match[str]) -> str:
        only = re.sub(r"\D", "", match.group(0))
        if 13 <= len(only) <= 19 and _luhn_ok(only):
            found.append("card")
            return CARD_TOKEN
        if 10 <= len(only) <= 15:
            found.append("phone")
            return PHONE_TOKEN
        return match.group(0)

    masked = _EMAIL.sub(email, text)
    masked = _DIGIT_RUN.sub(digits, masked)
    return masked, sorted(set(found))


_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)


def mask_value(value: Any) -> Any:
    """Mask PII in strings nested anywhere inside JSON-like data (used for log events)."""
    if isinstance(value, str):
        return value if _UUID.match(value) else mask_pii(value)[0]
    if isinstance(value, dict):
        return {k: mask_value(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [mask_value(v) for v in value]
    return value


# --- Prompt-injection hygiene -------------------------------------------------------------

CUSTOMER_TAG = "customer_message"
SYSTEM_CHECK_TAG = "system_check"
_RESERVED_TAGS = re.compile(r"</?\s*(?:customer_message|context|system_check|system)\b[^>]*>", re.IGNORECASE)


def wrap_customer_text(text: str) -> str:
    """Customer text as the model sees it: reserved tags removed, wrapped as data."""
    # A tag needs a closing ">", so nothing after the last one can match. Stopping there
    # keeps the scan linear when the text is full of unclosed "<system ..." openers.
    end = text.rfind(">") + 1
    cleaned = _RESERVED_TAGS.sub("", text[:end]) + text[end:]
    return f"<{CUSTOMER_TAG}>\n{cleaned}\n</{CUSTOMER_TAG}>"


# --- Moderation ---------------------------------------------------------------------------


@dataclass
class ModerationResult:
    blocked: bool = False
    categories: list[str] = field(default_factory=list)
    # Set when the moderator rewrote the text (for example Bedrock anonymized extra PII).
    text: str | None = None


class Moderator(Protocol):
    async def check(self, text: str) -> ModerationResult: ...


class TermModerator:
    """Blocks messages containing any of the restaurant's own blocked terms (whole words)."""

    def __init__(self, terms: list[str]) -> None:
        cleaned = [t.strip() for t in terms if t.strip()]
        self._pattern = (
            re.compile(r"(?<!\w)(?:" + "|".join(re.escape(t) for t in cleaned) + r")(?!\w)", re.IGNORECASE)
            if cleaned
            else None
        )

    async def check(self, text: str) -> ModerationResult:
        if self._pattern is not None and self._pattern.search(text):
            return ModerationResult(blocked=True, categories=["blocked_term"])
        return ModerationResult()


class BedrockGuardrailModerator:
    """Amazon Bedrock Guardrails through the standalone ApplyGuardrail API.

    Works the same for Claude and Nova because it does not go through the model call.
    Configure the guardrail's content filters (hate, sexual, insults, ...) in AWS. Do not
    enable the NAME entity in its sensitive-information policy: the pickup name must reach
    the model.
    """

    def __init__(self, settings: Settings, client: Any | None = None) -> None:
        self._guardrail_id = settings.bedrock_guardrail_id
        self._version = settings.bedrock_guardrail_version
        if client is None:
            import boto3
            from botocore.config import Config

            session = boto3.Session(profile_name=settings.aws_profile, region_name=settings.aws_region)
            client = session.client(
                "bedrock-runtime", config=Config(read_timeout=10, retries={"max_attempts": 3, "mode": "standard"})
            )
        self._client = client

    async def check(self, text: str) -> ModerationResult:
        try:
            raw = await asyncio.to_thread(
                self._client.apply_guardrail,
                guardrailIdentifier=self._guardrail_id,
                guardrailVersion=self._version,
                source="INPUT",
                content=[{"text": {"text": text}}],
            )
        except Exception as exc:  # fail open: a moderation outage must not stop ordering
            log.error("moderation.unavailable", error=str(exc))
            return ModerationResult()
        return parse_guardrail_response(raw)


def parse_guardrail_response(raw: dict[str, Any]) -> ModerationResult:
    if raw.get("action") != "GUARDRAIL_INTERVENED":
        return ModerationResult()
    categories: list[str] = []
    for assessment in raw.get("assessments", []):
        for f in assessment.get("contentPolicy", {}).get("filters", []):
            if f.get("action") == "BLOCKED":
                categories.append(str(f.get("type", "content")).lower())
        for t in assessment.get("topicPolicy", {}).get("topics", []):
            if t.get("action") == "BLOCKED":
                categories.append(f"topic:{t.get('name', '')}")
        words = assessment.get("wordPolicy", {})
        for w in [*words.get("customWords", []), *words.get("managedWordLists", [])]:
            if w.get("action") == "BLOCKED":
                categories.append("word")
        pii = assessment.get("sensitiveInformationPolicy", {})
        for p in [*pii.get("piiEntities", []), *pii.get("regexes", [])]:
            if p.get("action") == "BLOCKED":
                categories.append("pii")
    if categories:
        return ModerationResult(blocked=True, categories=sorted(set(categories)))
    # Intervened without blocking: the guardrail anonymized something and returned new text.
    outputs = raw.get("outputs") or []
    rewritten = outputs[0].get("text") if outputs else None
    return ModerationResult(text=rewritten or None)


class ChainModerator:
    def __init__(self, moderators: list[Moderator]) -> None:
        self._moderators = moderators

    async def check(self, text: str) -> ModerationResult:
        result = ModerationResult()
        for moderator in self._moderators:
            step = await moderator.check(result.text or text)
            if step.blocked:
                return step
            if step.text:
                result.text = step.text
        return result


def build_moderator(settings: Settings) -> Moderator:
    moderators: list[Moderator] = []
    if settings.moderation_blocked_terms:
        moderators.append(TermModerator(settings.moderation_blocked_terms))
    if settings.bedrock_guardrail_id and settings.llm_provider == "bedrock":
        moderators.append(BedrockGuardrailModerator(settings))
    return ChainModerator(moderators)
