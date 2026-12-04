# EasyApply Architecture

EasyApply collects public job postings, reconciles records across feeds, and
publishes the latest complete results for each feed through PostgreSQL views.

```mermaid
flowchart TB
    A["Airflow DAG · easyapply_refresh"] -. "Schedules tasks" .-> C["Collect source responses"]
    A -. "Task state and XCom" .-> F["Airflow metadata PostgreSQL"]
    S["Greenhouse · Lever · SimplifyJobs"] --> C
    C --> R["Raw snapshots and collection manifest"]
    R --> T["Normalize and deduplicate with Polars"]
    T --> P["Processed postings and review candidates · Parquet"]
    P --> L["Validate and load the batch"]
    P --> M["Optional salary model · TF-IDF + PyTorch MLP"]
    L --> H["Report feed health"]
    L --> DB["EasyApply PostgreSQL · current, history and review views"]
    DB --> D["Streamlit dashboard"]
    M --> E["Salary estimates · Parquet"]
    E --> D
    classDef task fill:#eaf2f9,stroke:#7293b1,color:#092754
    classDef store fill:#e9f6f3,stroke:#558a84,color:#0e4444
    class A,C,T,L,H task
    class R,P,DB,F,D,E store
```

The optional salary workflow reads processed postings from Parquet and writes
salary estimates for the dashboard. It runs separately from the Airflow DAG.
Streamlit reads published PostgreSQL views in live mode and can fall back to
saved pipeline files.

## Run the workflow

Start the Airflow profile from the repository root. The initializer waits for
both databases, migrates Airflow metadata, and runs the EasyApply SQL
migrations. The scheduler shares the data directory with the existing
`app` service. The project dependencies come from `uv.lock` and run in a
separate virtual environment from Airflow. On Linux, set `AIRFLOW_UID` to
your host user ID so Airflow can write to the bind mount.

```bash
# Linux: export AIRFLOW_UID="$(id -u)"
docker compose --profile airflow up -d --build airflow-scheduler airflow-webserver
docker compose --profile airflow exec airflow-scheduler airflow dags list
docker compose --profile airflow exec airflow-scheduler airflow dags unpause easyapply_refresh
```

Open the Airflow UI at <http://localhost:8080> (sign in with `AIRFLOW_ADMIN_USER` /
`AIRFLOW_ADMIN_PASSWORD`, `admin` / `admin` by default) to see the DAG graph, run
history, and task logs. Set `AIRFLOW_WEB_PORT` if port 8080 is taken. The admin
account and secret key are for local development only.

Unpausing enables the daily UTC schedule with catchup disabled. To request an
additional live run, use `airflow dags trigger easyapply_refresh` in the
scheduler container. Airflow processes one DAG run at a time. Check scheduler
output with `docker compose logs airflow-scheduler`. Task logs are in the UI and
under `/opt/airflow/logs` in the scheduler container.

## Logs and feed health

Each task runs its stage in the project environment and streams the stage's log
lines into the Airflow task log. If a stage fails, the task error includes the
last lines of its output, so the cause is visible without opening the container.
`report_health` logs a warning for every feed that is not `healthy` (for example
`incomplete` after an HTTP 503). The run itself still succeeds, because that
feed keeps serving its last complete results.

## Publication and replay

- Each successful collection task hands off its exact `run_id`. A collection
  that returns an incomplete feed still proceeds to the loader. An exception
  that prevents producing a valid batch fails the task and blocks publication.
- The loader validates artifacts and writes the batch transactionally. A feed
  with an incomplete collection stays on its last complete publication while
  complete feeds can advance. Inspect `easyapply.v_source_health` for the
  latest attempt and last successful run.
- For a saved batch that already has processed artifacts, trigger with
  `--conf '{"replay_run_id":"<saved-run-id>"}'`. The DAG reuses the original
  files. The loader returns `already_loaded` for identical published bytes
  and rejects changed bytes under an existing ID.
- An Airflow retry of the load stage keeps the original batch ID. A retry of a
  collection that raised before handing off a valid batch makes a new fetch.
  Raw files from an interrupted attempt can remain on disk for inspection.
- Keep credentials in local environment variables or the ignored `.env` file.
  The profile uses a separate, internal Airflow metadata database with local
  development credentials.

## Verify with saved responses

Use a separate Compose project, business database, and artifact directory so the synthetic
Greenhouse failure stays isolated. Keep the DAG paused in this project.
The verifier uses Airflow's DAG test runner to execute all tasks against
PostgreSQL with the same image and mounted files used by the scheduler.

```bash
# Linux: export AIRFLOW_UID="$(id -u)"
export POSTGRES_DB=easyapply_test POSTGRES_PORT=55476
export EASYAPPLY_DATA_PATH=./data/airflow-fixtures
mkdir -p "$EASYAPPLY_DATA_PATH"
docker compose -p easyapply-airflow-test --profile airflow up -d --build airflow-scheduler
docker compose -p easyapply-airflow-test --profile airflow exec -T airflow-scheduler \
  python -m orchestration.verify_fixtures
docker compose -p easyapply-airflow-test --profile airflow down
```

The verifier checks that a normal batch publishes, a simulated HTTP 503
preserves the previous Greenhouse postings while Lever and GitHub advance,
and replay leaves run, posting, observation, and version counts unchanged.
