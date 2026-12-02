"""Find the stated annual salary of a posting. Pure functions, no ML dependencies.

Two places carry pay information:

1. Lever's structured ``salary_range`` field (kept in ``extra``).
2. A pay-transparency range written in the description, e.g.
   "$120,000 - $150,000" or "$120K–$150K".

Only annual USD ranges are kept. Hourly wages, other currencies, and amounts
outside a plausible annual range are ignored rather than guessed at.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

MIN_ANNUAL = 30_000
MAX_ANNUAL = 1_500_000

_AMOUNT = r"\d{2,3}(?:,\d{3})+(?:\.\d+)?|\d{2,3}(?:\.\d+)?\s?[kK]"
_RANGE = re.compile(
    rf"\$\s?(?P<low>{_AMOUNT})\s*(?:USD)?\s*(?:-|–|—|to)\s*\$?\s?(?P<high>{_AMOUNT})"
)
_HOURLY = re.compile(r"per hour|/\s?h(ou)?r\b|hourly", re.IGNORECASE)
_NON_USD = re.compile(r"\b(CAD|AUD|SGD|NZD|HKD|MXN)\b|C\$|A\$|S\$|£|€")
# "per hour" is looked for this far after a range; a currency code only right
# next to it, so a CAD range earlier in the text doesn't hide a later USD one.
_HOURLY_CHARS = 40
_CURRENCY_CHARS = 6


@dataclass(frozen=True)
class StatedSalary:
    low: float
    high: float
    origin: str  # "lever_field" or "description"

    @property
    def midpoint(self) -> float:
        return (self.low + self.high) / 2


def _to_number(text: str) -> float:
    text = text.replace(",", "").strip().lower()
    if text.endswith("k"):
        return float(text[:-1].strip()) * 1000
    return float(text)


def _plausible(low: float, high: float) -> bool:
    return MIN_ANNUAL <= low <= high <= MAX_ANNUAL


def salary_from_description(text: str | None) -> StatedSalary | None:
    """Return the first annual USD range written in the description, if any."""
    if not text:
        return None
    for match in _RANGE.finditer(text):
        after = text[match.end() : match.end() + _HOURLY_CHARS]
        near = text[max(0, match.start() - _CURRENCY_CHARS) : match.end() + _CURRENCY_CHARS]
        if _HOURLY.search(after) or _NON_USD.search(near):
            continue
        low, high = _to_number(match["low"]), _to_number(match["high"])
        if _plausible(low, high):
            return StatedSalary(low, high, "description")
    return None


def salary_from_lever_extra(extra: str | None) -> StatedSalary | None:
    """Return Lever's structured salary range when it is an annual USD salary."""
    if not extra:
        return None
    try:
        rng = json.loads(extra).get("salary_range")
    except (json.JSONDecodeError, AttributeError):
        return None
    if not isinstance(rng, dict):
        return None
    if rng.get("currency") != "USD" or rng.get("interval") != "per-year-salary":
        return None
    low, high = rng.get("min"), rng.get("max")
    if not isinstance(low, int | float) or not isinstance(high, int | float):
        return None
    if not _plausible(float(low), float(high)):
        return None
    return StatedSalary(float(low), float(high), "lever_field")


def stated_salary(description_text: str | None, extra: str | None) -> StatedSalary | None:
    """Structured field first (it is exact), then the description text."""
    return salary_from_lever_extra(extra) or salary_from_description(description_text)
