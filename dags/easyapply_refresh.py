"""Orchestrate collection, transformation, and transactional publication."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
from collections import deque
from datetime import UTC, datetime, timedelta
from pathlib import Path

from airflow.decorators import dag, task
from airflow.operators.python import get_current_context

PROJECT_DIR = Path(os.getenv("EASYAPPLY_PROJECT_DIR", "/app"))
PROJECT_PYTHON = os.getenv("EASYAPPLY_PYTHON", "/opt/easyapply-venv/bin/python")
ERROR_TAIL_LINES = 30

log = logging.getLogger("airflow.task")


def run_stage(stage: str, *args: str) -> dict:
    """Run one project stage and return the JSON it prints on its last stdout line.

    Stage logs and tracebacks go to stderr. They are streamed into the Airflow task
    log as they arrive, and the last lines are included in the error on failure.
    """
    cmd = [
        PROJECT_PYTHON,
        "-m",
        "orchestration.tasks",
        stage,
        "--data-dir",
        os.getenv("DATA_DIR", "/app/data"),
        *args,
    ]
    stdout_chunks: list[str] = []
    stderr_tail: deque[str] = deque(maxlen=ERROR_TAIL_LINES)
    with subprocess.Popen(
        cmd,
        cwd=PROJECT_DIR,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as proc:
        # Drain stdout in the background so a full pipe can never block the stage.
        reader = threading.Thread(target=lambda: stdout_chunks.append(proc.stdout.read()))
        reader.start()
        for line in proc.stderr:
            line = line.rstrip()
            stderr_tail.append(line)
            log.info("[%s] %s", stage, line)
        reader.join()
        returncode = proc.wait()

    stdout = "".join(stdout_chunks)
    if returncode != 0:
        tail = "\n".join(stderr_tail) or "(no stderr output)"
        raise RuntimeError(f"Stage '{stage}' exited with code {returncode}. Last stderr:\n{tail}")
    log.info("[%s] result: %s", stage, stdout.strip())
    return json.loads(stdout.splitlines()[-1])


@dag(
    schedule="@daily",
    start_date=datetime(2026, 11, 16, tzinfo=UTC),
    catchup=False,
    is_paused_upon_creation=True,
    max_active_runs=1,
    default_args={"retries": 1, "retry_delay": timedelta(minutes=2)},
    tags=["easyapply"],
)
def easyapply_refresh():
    @task(execution_timeout=timedelta(minutes=30))
    def collect() -> dict:
        conf = get_current_context()["dag_run"].conf or {}
        replay_id = conf.get("replay_run_id")
        fixture = conf.get("fixture")
        if "replay_run_id" in conf:
            if (
                fixture is not None
                or not isinstance(replay_id, str)
                or not replay_id
                or Path(replay_id).name != replay_id
                or replay_id in {".", ".."}
            ):
                raise ValueError("Provide a valid replay_run_id without fixture mode")
            return {"run_id": replay_id, "replay": True}
        if fixture is not None:
            if fixture not in ("normal", "failed_feed"):
                raise ValueError("fixture must be normal or failed_feed")
            return run_stage("collect", "--fixture", fixture)
        return run_stage("collect")

    @task(execution_timeout=timedelta(minutes=10))
    def transform_batch(batch: dict) -> str:
        run_id = batch["run_id"]
        if not batch.get("replay"):
            run_stage("transform", "--run-id", run_id)
        return run_id

    @task(execution_timeout=timedelta(minutes=10))
    def validate_and_load(batch_id: str) -> dict:
        return run_stage("load", "--run-id", batch_id)

    @task(execution_timeout=timedelta(minutes=2))
    def report_health(load_result: dict) -> dict:
        health = run_stage("health", "--run-id", load_result["run_id"])
        # An unhealthy feed does not fail the run: its last complete results stay
        # published. Warn so the problem is visible in the task log.
        for feed in health["feeds"]:
            if feed["health_status"] != "healthy":
                log.warning(
                    "Feed %s is %s (HTTP %s: %s). Last successful run: %s",
                    feed["feed_key"],
                    feed["health_status"],
                    feed["http_status"],
                    feed["error"],
                    feed["last_success_run"],
                )
        return health

    report_health(validate_and_load(transform_batch(collect())))


dag = easyapply_refresh()
