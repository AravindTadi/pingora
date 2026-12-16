"""Twilio WhatsApp addresses.

On the wire Twilio uses ``whatsapp:+14155238886``. Our tables keep digits only
(``ChannelAccount.external_id``, ``Customer.wa_id``), the same shape the rest of the app
already uses for WhatsApp ids.
"""

from __future__ import annotations

import re

WHATSAPP_PREFIX = "whatsapp:"
# E.164 allows at most 15 digits, which is also what Customer.phone_e164 can hold.
_PHONE_ADDRESS = re.compile(r"whatsapp:\+?([0-9]{5,15})")
_ASCII_DIGITS = frozenset("0123456789")


def whatsapp_digits(address: str) -> str | None:
    """``whatsapp:+14155238886`` -> ``14155238886``.

    None when the address is not a WhatsApp phone-number address, so a webhook for
    another channel (or a sender without a phone number) is never mistaken for one.
    """
    match = _PHONE_ADDRESS.fullmatch(address.strip())
    return match.group(1) if match else None


def sender_digits(raw: str) -> str:
    """Digits of a number typed by a person: ``whatsapp:+1 415 523 8886`` -> ``14155238886``."""
    return "".join(ch for ch in raw.strip().removeprefix(WHATSAPP_PREFIX) if ch in _ASCII_DIGITS)


def to_whatsapp_address(number: str) -> str:
    """Stored digits (or any spelling of the number) -> ``whatsapp:+14155238886``."""
    return f"{WHATSAPP_PREFIX}+{sender_digits(number)}"
