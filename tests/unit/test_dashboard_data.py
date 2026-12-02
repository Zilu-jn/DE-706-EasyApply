"""Dashboard data layer in file mode (no Streamlit or PostgreSQL needed)."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import polars as pl
import pytest

from app import data

RUN_1 = "20261101T000000Z-aaaaaa"
RUN_2 = "20261102T000000Z-bbbbbb"


def _posting(
    source,
    external_id,
    key,
    *,
    company="Acme",
    title="Data Analyst",
    description="We use Python and SQL.",
    target=True,
    fetched=RUN_2,
    extra=None,
):
    fetched_at = datetime.strptime(fetched[:15], "%Y%m%dT%H%M%S").replace(tzinfo=UTC)
    return {
        "source": source,
        "external_id": external_id,
        "company": company,
        "title": title,
        "location": "New York, NY",
        "apply_url": f"https://example.com/{external_id}",
        "description_text": description,
        "posted_at": fetched_at,
        "fetched_at": fetched_at,
        "extra": json.dumps(extra or {}),
        "is_target_role": target,
        "opportunity_key": key,
        "opportunity_id": key[-16:].rjust(16, "0"),
    }


@pytest.fixture
def data_dir(tmp_path):
    for run_id, rows in {
        RUN_1: [_posting("greenhouse", "1", "greenhouse:1", fetched=RUN_1)],
        RUN_2: [
            _posting("greenhouse", "1", "greenhouse:1"),
            _posting(
                "github",
                "g1",
                "greenhouse:1",
                description=None,
                extra={"sponsorship": "Does Not Offer Sponsorship"},
            ),
            _posting(
                "lever",
                "2",
                "lever:2",
                company="Beta",
                title="Barista",
                target=False,
                description="Visa sponsorship is available.",
            ),
        ],
    }.items():
        out = tmp_path / "processed" / run_id
        out.mkdir(parents=True)
        pl.DataFrame(rows).write_parquet(out / "postings.parquet")
        stage = tmp_path / "staging" / run_id
        stage.mkdir(parents=True)
        (stage / "manifest.json").write_text(
            json.dumps(
                {
                    "run_id": run_id,
                    "fetched_at": f"{run_id[:4]}-{run_id[4:6]}-{run_id[6:8]}T00:00:00+00:00",
                    "total_records": len(rows),
                    "all_complete": run_id == RUN_1,
                    "collections": [
                        {
                            "source": "greenhouse",
                            "company_token": "acme",
                            "is_complete": run_id == RUN_1,
                            "http_status": 200,
                            "expected_count": 1,
                            "received_count": 1,
                            "error": None,
                        }
                    ],
                }
            )
        )
    pl.DataFrame(
        {
            "opportunity_id": ["0000greenhouse:1", "0000greenhouse:1", "000000000lever:2"],
            "salary_status": ["estimated", "stated", "no_estimate_outside_us"],
            "stated_salary": [None, 150000.0, None],
            "predicted_salary": [140000.0, 145000.0, None],
            "level": ["entry", "entry", None],
        }
    ).write_parquet(tmp_path / "processed" / RUN_2 / "salary_estimates.parquet")
    return tmp_path


def test_file_backend_when_forced(data_dir):
    backend = data.detect_backend(data_dir, force="files")
    assert backend.mode == data.FILES and backend.data_dir == data_dir


def test_one_row_per_opportunity_prefers_ats_posting(data_dir):
    backend = data.Backend(data.FILES, "test", data_dir)
    opps = data.load_opportunities(backend).sort("opportunity_key")
    assert opps.columns == data.OPPORTUNITY_COLUMNS
    assert opps["opportunity_key"].to_list() == ["greenhouse:1", "lever:2"]
    acme = opps.row(0, named=True)
    assert acme["description_text"] == "We use Python and SQL."  # ATS row, not GitHub
    assert acme["sources"] == ["github", "greenhouse"] and acme["source_count"] == 2
    # First seen comes from the earlier run, last seen from the current one.
    assert acme["first_seen_at"] < acme["last_seen_at"]


def test_salary_prefers_stated_and_joins_on_opportunity_id(data_dir):
    backend = data.Backend(data.FILES, "test", data_dir)
    salary = data.load_salary(data_dir)
    assert salary.height == 2
    enriched = data.enrich(data.load_opportunities(backend), salary, None).sort("opportunity_key")
    assert enriched["salary_status"].to_list() == ["stated", "no_estimate_outside_us"]
    assert enriched["best_salary"].to_list() == [150000.0, None]


def test_sponsorship_label_is_conservative():
    evidence = pl.DataFrame(
        {
            "opportunity_key": ["a", "a", "b", "c", "d"],
            "attribute": ["sponsorship"] * 4 + ["skill"],
            "value": [
                "explicit_available",
                "source_metadata",
                "explicit_available",
                "source_metadata",
                "python",
            ],
            "excerpt": [
                "We sponsor.",
                "Does Not Offer Sponsorship",
                "Sponsorship available.",
                "Other",
                "Python",
            ],
            "evidence_field": ["description_text"] * 5,
        }
    )
    labels = dict(data.sponsorship_labels(evidence).iter_rows())
    assert labels == {"a": "No sponsorship", "b": "Sponsors visas"}  # "Other" says nothing
    assert dict(data.skill_lists(evidence).iter_rows()) == {"d": ["python"]}


def test_runs_and_health_from_manifests(data_dir):
    backend = data.Backend(data.FILES, "test", data_dir)
    runs = data.load_runs(backend)
    assert runs["run_id"].to_list() == [RUN_2, RUN_1]
    health = data.load_source_health(backend, now=datetime(2026, 11, 2, 1, tzinfo=UTC))
    row = health.row(0, named=True)
    # Latest attempt failed, so the feed is incomplete but keeps its last success time.
    assert row["health_status"] == "incomplete"
    assert row["last_success_at"] == datetime(2026, 11, 1, tzinfo=UTC)


def test_empty_data_dir(tmp_path):
    backend = data.Backend(data.FILES, "test", tmp_path)
    assert data.load_opportunities(backend).is_empty()
    assert data.load_salary(tmp_path) is None
    assert data.load_review_candidates(backend) is None
