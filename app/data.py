"""Data access for the dashboard. No Streamlit imports here, so it can be unit tested.

The dashboard reads from one of two backends and shows the same columns either way:

* ``postgres``: the published views in the ``easyapply`` schema (``sql/002_views.sql``).
  Used whenever ``sql/`` is present, the database is reachable, and at least one run
  has been loaded. This is what the Airflow DAG keeps fresh.
* ``files``: the Parquet/JSON files under ``DATA_DIR`` (``data/`` by default). Used as a
  fallback so the dashboard works on a laptop with no database running.

Salary estimates (``ml/salary``) are always read from files: the model writes
``data/processed/{run_id}/salary_estimates.parquet`` and nothing loads it into Postgres.
They are joined on ``opportunity_id`` (a hash of ``opportunity_key``), which is the same
in both backends.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import polars as pl

POSTGRES = "postgres"
FILES = "files"

# Columns of one row per current opportunity, identical for both backends.
OPPORTUNITY_COLUMNS = [
    "opportunity_key",
    "opportunity_id",
    "company",
    "title",
    "location",
    "apply_url",
    "description_text",
    "posted_at",
    "is_target_role",
    "posting_count",
    "source_count",
    "sources",
    "first_seen_at",
    "last_seen_at",
]

SALARY_COLUMNS = [
    "opportunity_id",
    "level",
    "metro",
    "department",
    "stated_low",
    "stated_high",
    "stated_salary",
    "stated_origin",
    "predicted_salary",
    "predicted_low",
    "predicted_high",
    "salary_status",
]

# GitHub list metadata values that say something definite about sponsorship.
_NO_SPONSOR_METADATA = ("does not offer sponsorship", "citizenship is required")
_SPONSOR_METADATA = ("offers sponsorship",)

SPONSORSHIP_ORDER = ["No sponsorship", "Sponsors visas", "Mentioned (unclear)", "Not mentioned"]


@dataclass(frozen=True)
class Backend:
    mode: str  # POSTGRES or FILES
    reason: str
    data_dir: Path

    @property
    def is_postgres(self) -> bool:
        return self.mode == POSTGRES


def default_data_dir() -> Path:
    return Path(os.getenv("DATA_DIR", "data"))


def detect_backend(data_dir: Path | None = None, force: str | None = None) -> Backend:
    """Prefer Postgres; fall back to files with a human-readable reason."""
    data_dir = Path(data_dir) if data_dir else default_data_dir()
    force = (force or os.getenv("EASYAPPLY_BACKEND") or "").lower() or None
    if force == FILES:
        return Backend(FILES, "File mode forced (EASYAPPLY_BACKEND=files)", data_dir)
    try:
        from sql.db import connect
    except ImportError:
        return Backend(
            FILES, "PostgreSQL mode turns on once the storage branch (sql/) is merged", data_dir
        )
    try:
        with connect() as conn:
            row = conn.execute(
                "SELECT count(*) AS n FROM easyapply.pipeline_runs WHERE status = 'loaded'"
            ).fetchone()
    except Exception as exc:  # noqa: BLE001 - any connection/schema problem means "use files"
        first_line = str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__
        return Backend(FILES, f"PostgreSQL unavailable: {first_line}", data_dir)
    if not row or row["n"] == 0:
        return Backend(
            FILES, "PostgreSQL has no loaded runs yet (run the DAG or sql.run)", data_dir
        )
    return Backend(POSTGRES, f"PostgreSQL ({row['n']} loaded runs)", data_dir)


# --------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------


def _query(sql: str, params: tuple = ()) -> pl.DataFrame:
    from sql.db import connect

    with connect() as conn:
        cur = conn.execute(sql, params)
        rows = cur.fetchall()
        columns = [d.name for d in cur.description]
    if not rows:
        return pl.DataFrame({c: [] for c in columns})
    return pl.from_dicts(rows, infer_schema_length=None).select(columns)


def _execute(sql: str, params: tuple = ()) -> None:
    from sql.db import connect

    with connect() as conn:
        conn.execute(sql, params)


def processed_runs(data_dir: Path) -> list[str]:
    """Run ids with a postings.parquet, oldest first."""
    root = Path(data_dir) / "processed"
    if not root.is_dir():
        return []
    return sorted(p.name for p in root.iterdir() if (p / "postings.parquet").is_file())


def _read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def _utc(df: pl.DataFrame, *cols: str) -> pl.DataFrame:
    """Make timestamp columns timezone-aware UTC so both backends compare equal."""
    out = []
    for c in cols:
        if c not in df.columns:
            continue
        dtype = df.schema[c]
        if dtype == pl.Null:
            out.append(pl.col(c).cast(pl.Datetime("us", "UTC")))
        elif isinstance(dtype, pl.Datetime):
            expr = pl.col(c).dt.cast_time_unit("us")
            expr = (
                expr.dt.replace_time_zone("UTC")
                if dtype.time_zone is None
                else expr.dt.convert_time_zone("UTC")
            )
            out.append(expr)
    return df.with_columns(out) if out else df


# --------------------------------------------------------------------------------------
# Opportunities (one row per deduplicated job)
# --------------------------------------------------------------------------------------


def load_opportunities(backend: Backend, run_id: str | None = None) -> pl.DataFrame:
    if backend.is_postgres:
        df = _query(
            "SELECT " + ", ".join(OPPORTUNITY_COLUMNS) + " FROM easyapply.v_current_opportunities"
        )
    else:
        df = _file_opportunities(backend.data_dir, run_id)
    return _utc(df, "posted_at", "first_seen_at", "last_seen_at")


def _file_opportunities(data_dir: Path, run_id: str | None) -> pl.DataFrame:
    runs = processed_runs(data_dir)
    if not runs:
        return pl.DataFrame({c: [] for c in OPPORTUNITY_COLUMNS})
    run_id = run_id or runs[-1]
    postings = pl.read_parquet(Path(data_dir) / "processed" / run_id / "postings.parquet")
    postings = _utc(postings, "posted_at", "fetched_at")

    # Same preference as v_current_opportunities: ATS over GitHub, then has description.
    preferred = postings.sort(
        [
            pl.col("source") == "github",
            pl.col("description_text").is_null(),
            pl.col("fetched_at"),
            pl.col("source"),
            pl.col("external_id"),
        ],
        descending=[False, False, True, False, False],
    ).unique("opportunity_key", keep="first", maintain_order=True)

    coverage = postings.group_by("opportunity_key").agg(
        pl.len().alias("posting_count"),
        pl.col("source").n_unique().alias("source_count"),
        pl.col("source").unique().sort().alias("sources"),
        pl.col("is_target_role").any().alias("is_target_role"),
    )
    first_seen = _first_seen(data_dir, runs[: runs.index(run_id) + 1] if run_id in runs else runs)
    return (
        preferred.drop("is_target_role")
        .rename({"fetched_at": "last_seen_at"})
        .join(coverage, on="opportunity_key", how="left")
        .join(first_seen, on="opportunity_key", how="left")
        .with_columns(pl.col("first_seen_at").fill_null(pl.col("last_seen_at")))
        .select(OPPORTUNITY_COLUMNS)
    )


def _first_seen(data_dir: Path, runs: list[str]) -> pl.DataFrame:
    frames = [
        pl.read_parquet(
            Path(data_dir) / "processed" / r / "postings.parquet",
            columns=["opportunity_key", "fetched_at"],
        )
        for r in runs
    ]
    frames = [_utc(f, "fetched_at") for f in frames]
    return (
        pl.concat(frames)
        .group_by("opportunity_key")
        .agg(pl.col("fetched_at").min().alias("first_seen_at"))
    )


# --------------------------------------------------------------------------------------
# Salary estimates (ml/salary output)
# --------------------------------------------------------------------------------------


def salary_run(data_dir: Path, run_id: str | None = None) -> str | None:
    """The run to read salary estimates from: the requested one, else the newest scored run."""
    root = Path(data_dir) / "processed"
    if run_id and (root / run_id / "salary_estimates.parquet").is_file():
        return run_id
    scored = [
        r for r in processed_runs(data_dir) if (root / r / "salary_estimates.parquet").is_file()
    ]
    return scored[-1] if scored else None


def load_salary(data_dir: Path, run_id: str | None = None) -> pl.DataFrame | None:
    """One row per opportunity_id; a stated salary wins over a model estimate."""
    run = salary_run(data_dir, run_id)
    if run is None:
        return None
    est = pl.read_parquet(Path(data_dir) / "processed" / run / "salary_estimates.parquet")
    rank = (
        pl.when(pl.col("salary_status") == "stated")
        .then(0)
        .when(pl.col("salary_status") == "estimated")
        .then(1)
        .otherwise(2)
    )
    return (
        est.sort(rank, maintain_order=True)
        .unique("opportunity_id", keep="first", maintain_order=True)
        .select([c for c in SALARY_COLUMNS if c in est.columns])
        .with_columns(
            pl.coalesce("stated_salary", "predicted_salary").alias("best_salary"),
            pl.lit(run).alias("salary_run_id"),
        )
    )


def load_model_report(data_dir: Path) -> dict:
    model_dir = Path(data_dir) / "models" / "salary"
    return {
        "evaluation": _read_json(model_dir / "evaluation.json"),
        "card": _read_json(model_dir / "model_card.json"),
    }


# --------------------------------------------------------------------------------------
# Skill and sponsorship evidence (sql/evidence.py rules)
# --------------------------------------------------------------------------------------


def load_evidence(backend: Backend, run_id: str | None = None) -> pl.DataFrame | None:
    """Rows of (opportunity_key, attribute, value, excerpt). None if the rules are not merged."""
    if backend.is_postgres:
        return _query(
            """
            SELECT opportunity_key, attribute, value, excerpt, evidence_field
            FROM easyapply.v_current_requirement_evidence
            """
        )
    try:
        from sql.evidence import extract_evidence
    except ImportError:
        return None
    runs = processed_runs(backend.data_dir)
    if not runs:
        return None
    run_id = run_id if run_id in runs else runs[-1]
    postings = pl.read_parquet(
        backend.data_dir / "processed" / run_id / "postings.parquet",
        columns=["opportunity_key", "description_text", "extra"],
    )
    rows = []
    for key, text, extra in postings.iter_rows():
        try:
            extra_dict = json.loads(extra) if extra else {}
        except ValueError:
            extra_dict = {}
        for r in extract_evidence(text, extra_dict if isinstance(extra_dict, dict) else {}):
            rows.append({"opportunity_key": key, **r})
    schema = ["opportunity_key", "attribute", "value", "excerpt", "evidence_field"]
    if not rows:
        return pl.DataFrame({c: [] for c in schema}, schema={c: pl.Utf8 for c in schema})
    return pl.from_dicts(rows).select(schema).unique(maintain_order=True)


def sponsorship_labels(evidence: pl.DataFrame) -> pl.DataFrame:
    """Collapse sponsorship evidence to one conservative label per opportunity."""
    sp = evidence.filter(pl.col("attribute") == "sponsorship").with_columns(
        pl.col("excerpt").str.to_lowercase().alias("_text")
    )
    no_meta = pl.any_horizontal(
        [pl.col("_text").str.contains(p, literal=True) for p in _NO_SPONSOR_METADATA]
    )
    yes_meta = pl.any_horizontal(
        [pl.col("_text").str.contains(p, literal=True) for p in _SPONSOR_METADATA]
    )
    is_meta = pl.col("value") == "source_metadata"
    sp = sp.with_columns(
        pl.when((pl.col("value") == "explicit_unavailable") | (is_meta & no_meta))
        .then(0)
        .when((pl.col("value") == "explicit_available") | (is_meta & yes_meta))
        .then(1)
        .when(pl.col("value") == "statement")
        .then(2)
        .otherwise(None)  # uninformative metadata such as GitHub's "Other"
        .alias("_rank")
    ).drop_nulls("_rank")
    return sp.group_by("opportunity_key").agg(
        pl.col("_rank")
        .min()
        .replace_strict({0: SPONSORSHIP_ORDER[0], 1: SPONSORSHIP_ORDER[1], 2: SPONSORSHIP_ORDER[2]})
        .alias("sponsorship")
    )


def skill_lists(evidence: pl.DataFrame) -> pl.DataFrame:
    return (
        evidence.filter(pl.col("attribute") == "skill")
        .group_by("opportunity_key")
        .agg(pl.col("value").unique().sort().alias("skills"))
    )


def enrich(
    opportunities: pl.DataFrame,
    salary: pl.DataFrame | None,
    evidence: pl.DataFrame | None,
) -> pl.DataFrame:
    """Attach salary, skills and sponsorship columns to the opportunities table."""
    df = opportunities
    if salary is not None:
        df = df.join(salary, on="opportunity_id", how="left")
    else:
        df = df.with_columns(
            *[
                pl.lit(None, dtype=pl.Float64).alias(c)
                for c in (
                    "best_salary",
                    "stated_salary",
                    "predicted_salary",
                    "predicted_low",
                    "predicted_high",
                )
            ],
            *[pl.lit(None, dtype=pl.Utf8).alias(c) for c in ("level", "metro", "salary_status")],
        )
    if evidence is not None:
        df = df.join(sponsorship_labels(evidence), on="opportunity_key", how="left").join(
            skill_lists(evidence), on="opportunity_key", how="left"
        )
        df = df.with_columns(pl.col("sponsorship").fill_null(SPONSORSHIP_ORDER[3]))
    else:
        df = df.with_columns(
            pl.lit(None, dtype=pl.Utf8).alias("sponsorship"),
            pl.lit(None, dtype=pl.List(pl.Utf8)).alias("skills"),
        )
    return df


# --------------------------------------------------------------------------------------
# Pipeline health and history
# --------------------------------------------------------------------------------------


def load_runs(backend: Backend) -> pl.DataFrame:
    if backend.is_postgres:
        df = _query(
            """
            SELECT run_id, fetched_at, status, input_records, posting_count, review_count,
                   error_type, finished_at
            FROM easyapply.pipeline_runs ORDER BY fetched_at DESC, run_id DESC
            """
        )
        return _utc(df, "fetched_at", "finished_at")
    rows = []
    staging = backend.data_dir / "staging"
    run_ids = sorted(p.name for p in staging.iterdir() if p.is_dir()) if staging.is_dir() else []
    for run_id in run_ids:
        manifest = _read_json(staging / run_id / "manifest.json") or {}
        summary = _read_json(backend.data_dir / "processed" / run_id / "summary.json")
        rows.append(
            {
                "run_id": run_id,
                "fetched_at": manifest.get("fetched_at"),
                "status": "processed" if summary else "collected",
                "input_records": manifest.get("total_records"),
                "posting_count": (summary or {}).get("unique_opportunities"),
                "review_count": (summary or {}).get("review_candidates"),
                "all_complete": manifest.get("all_complete"),
            }
        )
    if not rows:
        return pl.DataFrame({"run_id": [], "fetched_at": [], "status": []})
    df = pl.from_dicts(rows, infer_schema_length=None).with_columns(
        pl.col("fetched_at").str.to_datetime(time_zone="UTC", strict=False)
    )
    return _utc(df, "fetched_at").sort("fetched_at", descending=True)


def load_source_health(backend: Backend, now: datetime | None = None) -> pl.DataFrame:
    if backend.is_postgres:
        df = _query(
            """
            SELECT feed_key, source, display_name, health_status, last_attempt_at,
                   latest_complete, http_status, error, last_success_at,
                   (extract(epoch FROM success_age) / 3600.0)::float8 AS hours_since_success
            FROM easyapply.v_source_health ORDER BY source, display_name
            """
        )
        return _utc(df, "last_attempt_at", "last_success_at")
    return _file_source_health(backend.data_dir, now or datetime.now(UTC))


def _file_source_health(data_dir: Path, now: datetime) -> pl.DataFrame:
    staging = Path(data_dir) / "staging"
    feeds: dict[str, dict] = {}
    run_ids = sorted(p.name for p in staging.iterdir() if p.is_dir()) if staging.is_dir() else []
    for run_id in run_ids:  # oldest first, so later runs overwrite
        manifest = _read_json(staging / run_id / "manifest.json")
        if not manifest:
            continue
        fetched = datetime.fromisoformat(manifest["fetched_at"])
        for c in manifest.get("collections", []):
            key = f"{c['source']}:{c.get('company_token') or 'list'}"
            feed = feeds.setdefault(
                key,
                {
                    "feed_key": key,
                    "source": c["source"],
                    "display_name": c.get("company_token") or c["source"],
                    "last_success_at": None,
                },
            )
            feed.update(
                last_attempt_at=fetched,
                latest_complete=c.get("is_complete"),
                http_status=c.get("http_status"),
                error=c.get("error"),
                expected_count=c.get("expected_count"),
                received_count=c.get("received_count"),
            )
            if c.get("is_complete"):
                feed["last_success_at"] = fetched
    rows = []
    for feed in feeds.values():
        last_ok = feed["last_success_at"]
        hours = (now - last_ok).total_seconds() / 3600 if last_ok else None
        if not feed["latest_complete"]:
            status = "incomplete"
        elif hours is not None and hours > 24:
            status = "stale"
        else:
            status = "healthy"
        rows.append({**feed, "health_status": status, "hours_since_success": hours})
    if not rows:
        return pl.DataFrame({"feed_key": [], "health_status": []})
    df = pl.from_dicts(rows, infer_schema_length=None)
    return _utc(df, "last_attempt_at", "last_success_at").sort(["source", "display_name"])


def load_review_candidates(backend: Backend, run_id: str | None = None) -> pl.DataFrame | None:
    if backend.is_postgres:
        return _query(
            """
            SELECT left_posting_id, right_posting_id, left_source, left_external_id, left_title,
                   left_location, right_source, right_external_id, right_title, right_location,
                   title_score, location_overlap, status
            FROM easyapply.v_pending_reviews ORDER BY title_score DESC
            """
        )
    runs = processed_runs(backend.data_dir)
    if not runs:
        return None
    path = backend.data_dir / "processed" / (run_id or runs[-1]) / "review_candidates.parquet"
    return pl.read_parquet(path).sort("title_score", descending=True) if path.is_file() else None


def load_changes(backend: Backend, limit: int = 500) -> pl.DataFrame | None:
    """Posting edits between runs; only the database keeps version history."""
    if not backend.is_postgres:
        return None
    df = _query(
        """
        SELECT fetched_at, source, external_id, title, previous_title, location,
               previous_location, content_hash <> previous_content_hash AS content_changed
        FROM easyapply.v_posting_changes ORDER BY fetched_at DESC LIMIT %s
        """,
        (limit,),
    )
    return _utc(df, "fetched_at")


# --------------------------------------------------------------------------------------
# Student tracker (database only; uses sql/decisions.py so validation stays in one place)
# --------------------------------------------------------------------------------------

DECISIONS = ["saved", "applied", "reviewed", "dismissed"]
REVIEW_OUTCOMES = ["confirmed_duplicate", "distinct", "dismissed"]


def save_decision(student_key: str, opportunity_key: str, decision: str, notes: str | None) -> None:
    from sql.decisions import save_decision as _save

    _save(student_key.strip(), opportunity_key, decision, notes=notes or None)


def remove_decision(student_key: str, opportunity_key: str) -> None:
    _execute(
        "DELETE FROM easyapply.student_decisions WHERE student_key = %s AND opportunity_key = %s",
        (student_key.strip(), opportunity_key),
    )


def load_decisions(student_key: str) -> pl.DataFrame:
    df = _query(
        """
        SELECT d.opportunity_key, d.decision, d.decided_at, d.notes,
               c.company, c.title, c.location, c.apply_url, c.opportunity_id,
               c.opportunity_key IS NOT NULL AS still_listed,
               coalesce(d.reviewed_signature <> c.current_signature, false)
                   AS changed_since_review
        FROM easyapply.student_decisions d
        LEFT JOIN easyapply.v_current_opportunities c USING (opportunity_key)
        WHERE d.student_key = %s
        ORDER BY d.decided_at DESC
        """,
        (student_key.strip(),),
    )
    return _utc(df, "decided_at")


def resolve_review(left_id: int, right_id: int, outcome: str, reviewer: str, notes: str) -> None:
    from sql.decisions import resolve_candidate

    resolve_candidate(left_id, right_id, outcome, reviewer=reviewer.strip(), notes=notes or None)
