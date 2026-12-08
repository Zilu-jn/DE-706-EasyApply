"""Text helpers for the word tests: hide pay from descriptions, add or remove a word.

No torch or sklearn here, so these run (and are tested) in the base install.
"""

from __future__ import annotations

import re

# A sentence or line that mentions pay in any way is dropped whole. Leaving
# "Base salary range: $180k" in the text would let the model read the answer.
_PAY_WORDS = re.compile(
    r"salary|salaries|compensation|\bpay\b|pay range|base pay|\bwages?\b|\bOTE\b|"
    r"on[- ]target|\bbonus|\bequity\b|\bstock\b|\bRSUs?\b|per (year|annum|hour)|"
    r"\bannual(ly)?\b|\bUSD\b|\bUS\$|\$|€|£",
    re.IGNORECASE,
)
# Anything that still looks like an amount after that: 180,000 / 180k / 180K.
_AMOUNT = re.compile(r"\b\d{2,3}(,\d{3})+\b|\b\d{2,3}(\.\d)?\s?[kK]\b")
_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+")


def mask_pay(text: str | None) -> str:
    """Drop every sentence or line that talks about pay, then scrub stray amounts."""
    kept = [s for s in _SPLIT.split(text or "") if s.strip() and not _PAY_WORDS.search(s)]
    return _AMOUNT.sub(" ", "\n".join(kept))


def leaks_pay(text: str) -> bool:
    """True if a dollar amount or pay word survived masking (should never happen)."""
    return bool(_PAY_WORDS.search(text) or _AMOUNT.search(text))


def _word(word: str) -> re.Pattern:
    # Not \b: "C++" ends in a non-word character. Letters, digits and "+" on
    # either side mean it is part of a longer token ("drag" is not "RAG"). A plural
    # "s" is allowed, so removing "LLM" also removes "LLMs".
    core = re.escape(word).replace(r"\ ", r"\s+") + ("s?" if word[-1].isalpha() else "")
    return re.compile(r"(?<![A-Za-z0-9+])" + core + r"(?![A-Za-z0-9+])", re.IGNORECASE)


def has_word(text: str | None, word: str) -> bool:
    return bool(_word(word).search(text or ""))


def remove_word(text: str | None, word: str) -> str:
    out = _word(word).sub(" ", text or "")
    return re.sub(r"[ \t]{2,}", " ", out).strip()


def add_word(text: str | None, word: str, where: str = "end") -> str:
    """Add the word once: at the start (titles, "Senior Data Engineer") or the end."""
    text = (text or "").strip()
    return f"{word} {text}" if where == "start" else f"{text} {word}"
