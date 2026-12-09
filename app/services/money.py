"""Integer money helpers. Amounts are minor units (cents); never use floats for money."""

from __future__ import annotations

_SYMBOLS = {"USD": "$"}


def format_money(amount_minor: int, currency: str = "USD") -> str:
    sign = "-" if amount_minor < 0 else ""
    amount_minor = abs(amount_minor)
    symbol = _SYMBOLS.get(currency, "")
    text = f"{amount_minor // 100:,}.{amount_minor % 100:02d}"
    return f"{sign}{symbol}{text}" if symbol else f"{sign}{text} {currency}"


def tax_on(amount_minor: int, rate_bps: int) -> int:
    """Sales tax rounded half-up to the cent. rate_bps: 825 = 8.25%."""
    return (amount_minor * rate_bps + 5000) // 10000
