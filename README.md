# EasyApply

## Executive Summary

EasyApply helps students find data-related jobs and internships without repeatedly screening the same opening across job boards. It combines postings from Greenhouse, Lever, and the SimplifyJobs GitHub list into a single view. In the first live run, the pipeline collected **4,055 source records** and resolved them to **3,990 unique opportunities**, with **65 confirmed cross-source matches** and **15 pairs sent for review**.

Python adapters save timestamped source snapshots and record collection completeness. Polars standardizes company names, titles, locations, and application links, then matches records using source IDs and normalized URLs. Ambiguous matches go to a review queue. PostgreSQL stores source records, canonical opportunities, posting versions, and the excerpts behind skill and sponsorship information. SQL views expose current openings, posting changes, and feed health. The [architecture diagram](docs/architecture.md) and [database design and ERD](docs/database.md) document how these pieces fit together.

Airflow coordinates collection, transformation, validation, and loading using the same batch ID throughout. Docker Compose provides a reproducible environment, and GitHub Actions runs automated checks. In the [fixture walkthrough](docs/architecture.md#verify-with-saved-responses), a simulated Greenhouse outage left three previously published postings available while Lever and GitHub updated. Replaying the original batch returned `already_loaded` and left database counts unchanged. Raw snapshots and run records make it possible to trace published results back to the source.

The [Streamlit dashboard](app/README.md) lets students filter openings by company, location, seniority, skills, and sponsorship, inspect supporting excerpts, and track jobs they have saved or applied to. An optional [salary model](docs/salary_model.md) estimates annual U.S. pay when a posting does not list it. The model achieved **R² of 0.76** and **7.3% median percentage error** in grouped five-fold cross-validation on postings at known companies. The dashboard distinguishes stated pay from estimates.

[![CI](https://github.com/Zilu-jn/DE-706-EasyApply/actions/workflows/ci.yml/badge.svg)](https://github.com/Zilu-jn/DE-706-EasyApply/actions/workflows/ci.yml)

*Because job hunting should not be a full-time job.*

EasyApply collects data-related job and internship postings from several public
sources, cleans them, and figures out which listings are actually the same
opportunity. The goal is a single, deduplicated view where students can tell a
genuinely new opening from one they've already seen.

IDS 706 Data Engineering Systems, final project (Fall 2026).

## Data sources

| Source | What we get | How |
|---|---|---|
| [Greenhouse Job Board API](https://developers.greenhouse.io/job-board.html) | Full postings with descriptions from 6 employer boards | `GET /v1/boards/{token}/jobs?content=true` |
| [Lever Postings API](https://github.com/lever/postings-api) | Full postings with descriptions from 4 companies | `GET /v0/postings/{company}?mode=json`, paginated |
| [SimplifyJobs internship list](https://github.com/SimplifyJobs/Summer2027-Internships) | Community-maintained listings (no descriptions) | `listings.json`, pinned to a commit SHA each run |

Employers are listed in [`config/sources.yaml`](config/sources.yaml). We picked
companies that use Greenhouse or Lever **and** show up in the SimplifyJobs list,
so we can measure real cross-source duplicates.

## Setup

Requires [uv](https://docs.astral.sh/uv/) (or any Python 3.11+ environment).

```bash
uv sync                 # creates .venv and installs dependencies
cp .env.example .env    # fill in values; never commit .env
```

### Docker (reproducible environment)

The same environment, pinned by `uv.lock`, also runs in Docker without a local
Python or uv installation. `.env` is optional; defaults work out of the box.

```bash
docker compose build
docker compose run --rm app uv run pytest -q              # test suite
docker compose run --rm app uv run python -m ingestion.run
docker compose run --rm app uv run python -m transform.run
docker compose up -d postgres                             # database only
```

The repo is bind-mounted into the container, so code edits apply without a
rebuild; rebuild only when dependencies change. Set `POSTGRES_PORT` in `.env`
if 5432 is taken on your machine.

## Running the pipeline

```bash
uv run python -m ingestion.run     # collect from all sources
uv run python -m transform.run     # clean + deduplicate the latest run
uv run pytest                      # tests use saved fixtures, no network
```

`ingestion.run` also accepts `--only greenhouse|lever|github`.

### PostgreSQL storage and queries

The PostgreSQL component is implemented under [`sql/`](sql/README.md). Follow its
setup instructions to start PostgreSQL, export the connection variables, and initialize:

```bash
uv run python -m sql.run init
uv run python -m sql.run load --run-id YOUR_RUN_ID
uv run python -m sql.run summary
```

Use the same run ID that ingestion and transformation produced. The database
preserves posting history, source completeness, requirement evidence, matching
reviews, and student decisions. Reusable views support current opportunities,
new discoveries, changes, follow-up, and feed health. The
[database design](docs/database.md) includes the ERD and data dictionary;
[example SQL queries](sql/example_queries.sql) demonstrate downstream use.

The storage guide also includes a saved-source demo and PostgreSQL integration
test commands. Ordinary `pytest` skips database integration tests unless
`TEST_DATABASE_URL` selects a dedicated test database. The focused
[PostgreSQL workflow](.github/workflows/postgres.yml) requires them to run.

Salary model (optional; installs PyTorch and scikit-learn):

```bash
uv sync --group ml
uv run python -m ml.salary.train      # fit + cross-validate on the latest processed run
uv run python -m ml.salary.predict    # write salary_estimates.parquet for that run
```

See [`docs/salary_model.md`](docs/salary_model.md) for the method and results.

Outputs, all under `data/` (git-ignored):

```
data/raw/{source}/{date}/{run_id}/*.json        raw API responses (immutable)
data/staging/{run_id}/raw_records.parquet       all sources in one schema
data/staging/{run_id}/manifest.json             per-source status, counts, checksums
data/processed/{run_id}/postings.parquet        cleaned + deduplicated postings
data/processed/{run_id}/review_candidates.parquet   uncertain matches for review
data/processed/{run_id}/summary.json            run statistics
data/processed/{run_id}/salary_estimates.parquet   stated + predicted salary per posting
data/models/salary/                             trained salary model + evaluation.json
```

The column definitions and identity rules are in
[`docs/data_contract.md`](docs/data_contract.md). That file is the interface
the database, Airflow, and dashboard work builds on.

## How deduplication works

1. **Same source:** `(source, external_id)` is unique.
2. **Across sources, confident match:** Greenhouse job IDs and Lever posting IDs
   are globally unique. We parse them out of every URL, including GitHub list
   links, so the same posting is linked even when the titles differ
   (e.g. *"Bayesian Methods Co-op"* on GitHub vs. *"Co-Op, Bayesian Methods for
   Complex Decision Making"* on Greenhouse). Normalized URLs are the fallback.
3. **Uncertain:** same company and a near-identical title but different IDs go
   to `review_candidates.parquet` instead of being merged. For example, Toyota
   Research Institute has posted the same intern title under several Lever IDs,
   which could be separate openings or reposts.

First live run (2026-11-19): 4,055 records → 3,990 unique opportunities, 65
confirmed cross-source matches, 15 pairs sent to review.

## Testing, CI, and dedup accuracy

Three layers, all offline (saved API responses, no network):

1. **Unit tests** (`tests/unit/`): adapters (including feed failures,
   incomplete collections, and retry behavior), normalization, content
   hashing, and duplicate detection.
2. **End-to-end tests** (`tests/test_pipeline_fixtures.py`): the full
   ingest → clean → dedup pipeline on saved source responses, including
   idempotent replay.
3. **Accuracy evaluation** (`evaluation/`): a manually labeled sample of
   posting pairs (`evaluation/labeled_pairs.csv`) is scored against the
   pipeline's matches, reporting precision/recall, *missed duplicates*
   (and whether the review queue caught them) and *incorrect matches*:

   ```bash
   uv run python -m evaluation.dedup_accuracy          # human-readable report
   uv run python -m evaluation.dedup_accuracy --json
   ```

   It exits non-zero on any incorrect match or on a missed duplicate the
   review queue did not catch, so regressions fail CI.

GitHub Actions runs on every push and pull request
([`.github/workflows/ci.yml`](.github/workflows/ci.yml)): ruff lint, the full
pytest suite, the accuracy evaluation, and a Docker build check that re-runs
the tests inside the container. Postgres-backed storage tests have a separate
workflow.

## Project structure

```
ingestion/   source adapters (Greenhouse, Lever, GitHub list) + run script
transform/   Polars cleaning, normalization, deduplication
sql/         PostgreSQL schema, views, batch loader, decisions, and saved-source demo
dags/        Airflow DAGs
app/         Streamlit dashboard
ml/          salary prediction model (PyTorch MLP)
config/      source and employer configuration
docs/        data contract, ERD, architecture diagram
tests/       unit + fixture-based end-to-end tests
evaluation/  labeled posting pairs + dedup accuracy evaluation
```

## Streamlit dashboard

The dashboard lets students filter deduplicated listings, inspect skill and
sponsorship excerpts, and track applications. It also displays feed health and
the duplicate-review queue. With a loaded PostgreSQL database it reads SQL
views and can save tracker decisions. It can fall back to saved pipeline files.
When salary outputs exist, it shows stated pay and model estimates side by side.

```bash
uv sync --group app && uv run streamlit run app/dashboard.py
```

Open [localhost:8501](http://localhost:8501). See the [dashboard guide](app/README.md)
for database setup and the optional salary outputs.

## Airflow orchestration

The [architecture and runbook](docs/architecture.md) covers the Airflow Compose
profile, the DAG stages, and the fixture checks for normal publication, an
incomplete feed, and replay. The DAG carries one run ID across collection,
transformation, and loading. PostgreSQL preserves the last complete results
for an incomplete feed, and replay reuses the saved batch without adding records.

Start the scheduler and webserver, then enable the DAG's daily UTC schedule:

```bash
docker compose --profile airflow up -d --build \
  airflow-scheduler airflow-webserver
docker compose --profile airflow exec airflow-scheduler \
  airflow dags unpause easyapply_refresh
```

Open [localhost:8080](http://localhost:8080) to inspect the DAG graph, task logs,
and run history. A simulated Greenhouse HTTP 503 left three previously published
postings available while Lever and GitHub updated. Replaying the original batch
returned `already_loaded` without changing database counts.

## Team roles

| Member | Area |
|---|---|
| Zilu Jin | Repository setup, data ingestion, cleaning and transformation |
| Agastya Vinchhi | ML salary estimation and Streamlit dashboard |
| Yiran Chen | Storage (PostgreSQL), ERD, SQL queries and views |
| Jacey Dai | Orchestration (Airflow) and reliability |
| Tsaone Tapologo | Containerization, CI/CD, and testing |

## Data engineering principles

Implemented examples, with database details in [`docs/database.md`](docs/database.md):

- **Modularity / reusability:** every adapter returns the same `RawRecord`
  shape (`ingestion/base.py`); adding a source means adding one file.
- **Scalability:** Additional feeds can use the same adapter contract and batch
  manifest. Polars processes records in columnar frames. Each load handles a
  single batch, and content hashes let storage reuse unchanged posting versions
  and skip repeated evidence extraction.
- **Reliability:** HTTP retries with backoff; each collection is checked for
  completeness (Greenhouse `meta.total`, Lever pagination) and flagged in the
  run manifest instead of failing silently.
- **Idempotency:** replaying the same batch produces identical output
  (`tests/test_pipeline_fixtures.py`). Database fingerprints and unique keys prevent
  duplicate rows on replay, and changed registered inputs are rejected.
- **Governance / lineage:** raw responses are stored unchanged with a SHA-256
  checksum, and every record carries its `run_id` and `snapshot_path`. Database
  observations connect source snapshots, collection outcomes, versions, and opportunities.
- **Efficiency:** `content_hash` lets later steps skip descriptions that
  haven't changed. Storage reuses unchanged versions and skips repeated evidence extraction.
- **Security:** credentials live in `.env`, which is git-ignored.
  Database connections read exported environment variables, and SQL binds input parameters.
- **Observability:** collection and load records expose errors, completeness,
  counts, and last successful publication through `v_source_health`.
- **Storage reliability:** failed or incomplete feeds preserve their last
  successfully published results; database transactions prevent partial publication.
- **Reproducibility:** the Docker image installs exactly
  `uv.lock`; CI runs lint, tests, the dedup accuracy report, and an
  in-container test run on every push.
