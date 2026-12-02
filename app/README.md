# EasyApply dashboard (`app/`)

A Streamlit app over everything the pipeline produces: deduplicated openings,
salary estimates, skill and sponsorship evidence, source health, run history, and
the duplicate-review queue.

```bash
uv sync --group app                     # once: installs streamlit + altair
uv run streamlit run app/dashboard.py   # opens http://localhost:8501
```

Add `--group ml` to the sync if you also want to train/score the salary model in
the same environment (`uv sync --group app --group ml`).

## Where the data comes from

The sidebar shows which backend is in use.

| Backend | When | Reads |
|---|---|---|
| **PostgreSQL** (live) | `sql/` is present, the database is reachable, and at least one run is loaded | `easyapply.v_current_opportunities`, `v_current_requirement_evidence`, `v_source_health`, `pipeline_runs`, `v_posting_changes`, `v_pending_reviews`, `student_decisions` |
| **Files** (fallback) | anything else, or the "Read files" toggle is on | `data/processed/{run_id}/postings.parquet`, `review_candidates.parquet`, `data/staging/{run_id}/manifest.json` |

Salary estimates always come from `data/processed/{run_id}/salary_estimates.parquet`
and `data/models/salary/evaluation.json` (written by `ml/salary`), joined on
`opportunity_id`. If they are missing the salary columns are simply empty.

Connection settings are the same as the rest of the project (`.env`:
`POSTGRES_HOST/PORT/DB/USER/PASSWORD`, or `DATABASE_URL`). `DATA_DIR` sets the data
directory. `EASYAPPLY_BACKEND=files` forces file mode.

## Pages

| Page | What it shows | Needs |
|---|---|---|
| Overview | Headline counts, openings by company and source, sponsorship split, new-openings timeline, feed alerts | — |
| Find jobs | Filterable table (search, company, location, level, sponsorship, skills, recency, min pay); click a row for salary, evidence excerpts, description and an Apply link; CSV export | — |
| My tracker | Your saved/applied/reviewed/dismissed openings; flags ones that changed since you looked or were taken down | PostgreSQL |
| Salaries | Stated vs. estimated pay by company and level, coverage, model accuracy vs. baselines | `ml/salary` outputs |
| Skills & sponsorship | Skill demand, company × skill heatmap, sponsorship language by company, the literal excerpts behind each label | `sql/evidence.py` |
| Pipeline health | Per-feed status (healthy / stale / incomplete), run history, posting edits between runs | change history needs PostgreSQL |
| Duplicate review | Uncertain cross-source matches; resolve them in live mode | resolving needs PostgreSQL |

Everything degrades gracefully: a page whose inputs are missing says what to run.

## Full live setup

```bash
cp .env.example .env                       # if you don't have one
docker compose up -d postgres
uv run python -m sql.run init              # create schema + views
uv run python -m ingestion.run             # or trigger the Airflow DAG instead
uv run python -m transform.run
uv run python -m sql.run load --run-id <run_id>   # see sql/README.md
uv sync --group app --group ml
uv run python -m ml.salary.train && uv run python -m ml.salary.predict
uv run streamlit run app/dashboard.py
```

## Code

- `app/data.py`: all reads and writes, returning Polars frames with the same columns
  for both backends. No Streamlit imports, so it is unit tested in CI
  (`tests/unit/test_dashboard_data.py`).
- `app/dashboard.py`: the Streamlit pages; results are cached for 5 minutes
  (sidebar **Refresh data** clears the cache).
- Writes (tracker decisions, review outcomes) go through `sql/decisions.py`, so
  validation lives in one place.
