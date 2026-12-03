"""Salary parsing and feature rules. No ML dependencies needed."""

import json

import polars as pl
import pytest

from ml.salary.features import (
    add_features,
    department,
    location_text,
    metro,
    seniority_level,
    training_rows,
)
from ml.salary.parse import salary_from_description, salary_from_lever_extra, stated_salary


@pytest.mark.parametrize(
    "text, expected",
    [
        ("The base salary range is $120,000 - $150,000 per year.", (120_000, 150_000)),
        ("Pay: $120K–$150K plus equity", (120_000, 150_000)),
        ("Range $185,000 to $225,000 USD", (185_000, 225_000)),
        ("$132,500.00 - $160,000.00", (132_500, 160_000)),
    ],
)
def test_description_ranges(text, expected):
    s = salary_from_description(text)
    assert (s.low, s.high) == expected
    assert s.origin == "description"


@pytest.mark.parametrize(
    "text",
    [
        "Hourly pay is $25 - $30 per hour.",
        "Base pay: $45,000 - $60,000 per hour",  # hourly marker wins
        "CAD $100,000 - $120,000",
        "We raised $10,000 - $20,000 for charity",  # below annual floor
        "No pay information here.",
        None,
    ],
)
def test_description_rejects(text):
    assert salary_from_description(text) is None


def test_skips_non_usd_range_and_finds_usd_one():
    text = "Toronto: CAD $90,000 - $110,000. New York: $140,000 - $170,000."
    s = salary_from_description(text)
    assert (s.low, s.high) == (140_000, 170_000)


def test_lever_field():
    extra = json.dumps(
        {
            "salary_range": {
                "currency": "USD",
                "interval": "per-year-salary",
                "min": 109000,
                "max": 131000,
            }
        }
    )
    s = salary_from_lever_extra(extra)
    assert (s.low, s.high, s.midpoint, s.origin) == (109_000, 131_000, 120_000, "lever_field")


@pytest.mark.parametrize(
    "rng",
    [
        {"currency": "USD", "interval": "per-hour-wage", "min": 40, "max": 50},
        {"currency": "GBP", "interval": "per-year-salary", "min": 60000, "max": 80000},
        {"currency": "USD", "interval": "per-year-salary", "min": None, "max": 80000},
    ],
)
def test_lever_field_rejects(rng):
    assert salary_from_lever_extra(json.dumps({"salary_range": rng})) is None


def test_structured_field_preferred_over_text():
    extra = json.dumps(
        {
            "salary_range": {
                "currency": "USD",
                "interval": "per-year-salary",
                "min": 100000,
                "max": 120000,
            }
        }
    )
    s = stated_salary("Range $150,000 - $170,000", extra)
    assert s.origin == "lever_field"


@pytest.mark.parametrize(
    "title, level",
    [
        ("Software Engineer Intern, Summer 2027", "intern"),
        ("Co-Op, Bayesian Methods", "intern"),
        ("Software Engineer, New Grad", "entry"),
        ("Platform Scientist I", "entry"),
        ("Staff Software Engineer", "staff+"),
        ("Director of Data", "staff+"),
        ("Senior Data Scientist", "senior"),
        ("Engineering Manager", "senior"),
        ("Data Scientist", "mid"),
    ],
)
def test_seniority_level(title, level):
    assert seniority_level(title) == level


@pytest.mark.parametrize(
    "location, extra, expected",
    [
        ("Foster City, CA", None, "bay_area"),
        ("Hybrid", json.dumps({"offices": ["Singapore"]}), "international"),
        ("Hybrid", json.dumps({"offices": ["Austin, TX", "Lisbon, Portugal"]}), "austin"),
        ("London", json.dumps({"country": "GB"}), "international"),
        ("United States - Remote", None, "remote_us"),
        ("Tempe, AZ", None, "other_us"),
        ("In-Office", None, "unknown"),
    ],
)
def test_metro(location, extra, expected):
    assert metro(location_text(location, extra)) == expected


def test_department():
    assert department("greenhouse", json.dumps({"departments": ["Engineering"]})) == "engineering"
    assert department("lever", json.dumps({"team": "Autonomy"})) == "autonomy"
    assert department("lever", None) == "unknown"


def _postings(rows):
    cols = ["source", "external_id", "company", "title", "location", "description_text", "extra"]
    return pl.DataFrame(rows, schema=cols, orient="row")


def test_training_rows_dedups_and_drops_non_us():
    text = "Pay $100,000 - $120,000"
    df = add_features(
        _postings(
            [
                ("greenhouse", "1", "Acme", "Data Scientist", "New York, NY", text, None),
                ("greenhouse", "2", "Acme", "Data Scientist", "New York, NY", text, None),  # repost
                ("greenhouse", "3", "Acme", "Data Scientist", "London, UK", text, None),
                ("greenhouse", "4", "Acme", "Analyst", "New York, NY", "no pay listed", None),
            ]
        )
    )
    rows = training_rows(df)
    assert rows["external_id"].to_list() == ["1"]
    assert rows["stated_salary"].to_list() == [110_000]
