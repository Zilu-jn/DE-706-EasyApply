"""Turn cleaned postings into model inputs. Pure functions, no ML dependencies.

Inputs come only from fields every posting has (title, company, location,
department), not from the description, so the same model can score postings
whether or not they state a salary.
"""

from __future__ import annotations

import json
import re

import polars as pl

from ml.salary.parse import stated_salary

CATEGORICAL = ["company", "level", "metro", "department"]
TEXT = "title"
# Metros the model is trained on and allowed to estimate for.
US_METROS = [
    "bay_area",
    "new_york",
    "seattle",
    "socal",
    "boston",
    "washington_dc",
    "chicago",
    "denver",
    "austin",
    "remote_us",
    "other_us",
]

_LEVELS = [
    ("intern", r"\bintern(ship)?\b|co-?op\b|apprentice|\bstudent\b"),
    ("entry", r"new grad|early career|\bjunior\b|\bjr\b|entry[- ]level|\b(i|1)$|\b(i|1)\b,"),
    (
        "staff+",
        r"\bprincipal\b|\bstaff\b|\bdirector\b|head of|\bvp\b|vice president|"
        r"distinguished|\bchief\b",
    ),
    ("senior", r"\bsenior\b|\bsr\.?\b|\blead\b|\bmanager\b|\b(iii|iv)\b"),
]

# US metros are checked first: a job listed in "Austin, TX / Lisbon" has a US pay
# range for its Austin opening. Then non-US places, then US-wide remote.
_METROS = [
    (
        "bay_area",
        r"san francisco|foster city|palo alto|los altos|sunnyvale|oakland|"
        r"mountain view|san jose|san mateo|menlo park|redwood city|bay area",
    ),
    ("new_york", r"new york|\bnyc\b|brooklyn"),
    ("seattle", r"seattle|bellevue|redmond"),
    ("socal", r"los angeles|irvine|san diego|santa monica"),
    ("boston", r"boston|cambridge, ma"),
    ("washington_dc", r"washington, d\.?c|washington dc|arlington, va|mclean|reston"),
    ("chicago", r"chicago"),
    ("denver", r"denver|boulder"),
    ("austin", r"austin"),
    (
        "international",
        r"united kingdom|\buk\b|london|edinburgh|england|india|pune|mumbai|"
        r"bangalore|bengaluru|australia|sydney|netherlands|amsterdam|germany|"
        r"berlin|munich|poland|warsaw|singapore|canada|toronto|vancouver|"
        r"japan|tokyo|france|paris|switzerland|zurich|israel|ireland|dublin|"
        r"korea|seoul|hong kong|portugal|lisbon|dubai|emirates|mexico|brazil|"
        r"spain|madrid|sweden|denmark|china|taiwan|country:(?!us\b)[a-z]{2}\b",
    ),
    ("remote_us", r"remote|distributed"),
]
_US_SIGNAL = re.compile(
    r"united states|\busa?\b|country:us\b|, (al|ak|az|ar|ca|co|ct|de|fl|ga|hi|id|il|in|ia|ks|ky|"
    r"la|me|md|ma|mi|mn|ms|mo|mt|ne|nv|nh|nj|nm|ny|nc|nd|oh|ok|or|pa|ri|sc|sd|tn|tx|ut|vt|"
    r"va|wa|wv|wi|wy)\b"
)


def seniority_level(title: str | None) -> str:
    text = (title or "").lower().strip()
    for level, pattern in _LEVELS:
        if re.search(pattern, text):
            return level
    return "mid"


def location_text(location: str | None, extra: str | None) -> str:
    """Location plus Greenhouse office names and Lever's country code.

    Many postings say only "Hybrid" or "In-Office"; the office list or country
    is what tells a Singapore job from an Austin one.
    """
    parts = [location or ""]
    try:
        info = json.loads(extra) if extra else {}
    except json.JSONDecodeError:
        info = {}
    parts += [o for o in info.get("offices") or [] if o]
    if info.get("country"):
        parts.append(f"country:{info['country']}")
    return " | ".join(parts).lower()


def metro(text: str | None) -> str:
    """Bucket a location into a US metro, remote_us, other_us, international or unknown."""
    text = (text or "").lower()
    for name, pattern in _METROS:
        if re.search(pattern, text):
            return name
    return "other_us" if _US_SIGNAL.search(text) else "unknown"


def department(source: str, extra: str | None) -> str:
    try:
        info = json.loads(extra) if extra else {}
    except json.JSONDecodeError:
        return "unknown"
    if source == "greenhouse":
        names = info.get("departments") or []
        value = names[0] if names else None
    else:
        value = info.get("department") or info.get("team")
    return (value or "unknown").strip().lower()


def add_features(postings: pl.DataFrame) -> pl.DataFrame:
    """Add model inputs plus the stated salary (if any) to each posting."""

    def _stated(row: dict) -> dict:
        s = stated_salary(row["description_text"], row["extra"])
        if s is None:
            return {"stated_low": None, "stated_high": None, "stated_origin": None}
        return {"stated_low": s.low, "stated_high": s.high, "stated_origin": s.origin}

    stated = postings.select(
        pl.struct("description_text", "extra")
        .map_elements(
            _stated,
            return_dtype=pl.Struct(
                {"stated_low": pl.Float64, "stated_high": pl.Float64, "stated_origin": pl.Utf8}
            ),
        )
        .alias("s")
    ).unnest("s")

    return pl.concat([postings, stated], how="horizontal").with_columns(
        pl.col("title").fill_null("").alias(TEXT),
        pl.col("title").map_elements(seniority_level, return_dtype=pl.Utf8).alias("level"),
        pl.struct("location", "extra")
        .map_elements(
            lambda r: metro(location_text(r["location"], r["extra"])), return_dtype=pl.Utf8
        )
        .alias("metro"),
        pl.struct("source", "extra")
        .map_elements(lambda r: department(r["source"], r["extra"]), return_dtype=pl.Utf8)
        .alias("department"),
        ((pl.col("stated_low") + pl.col("stated_high")) / 2).alias("stated_salary"),
    )


def training_rows(featured: pl.DataFrame) -> pl.DataFrame:
    """Postings with a stated US salary, one row per distinct job.

    The same job is often posted once per city with an identical description;
    keeping all copies would let the same job appear in both train and test folds.
    """
    return featured.filter(
        pl.col("stated_salary").is_not_null() & pl.col("metro").is_in(US_METROS)
    ).unique(subset=["company", "title", "description_text"], keep="first", maintain_order=True)
