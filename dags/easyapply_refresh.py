"""Orchestrate collection, transformation, and transactional publication."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from airflow.decorators import dag, task
from airflow.operators.python import get_current_context

PROJECT_DIR = Path(os.getenv("EASYAPPLY_PROJECT_DIR", "/app"))
PROJECT_PYTHON = os.getenv("EASYAPPLY_PYTHON", "/opt/easyapply-venv/bin/python")


def run_stage(stage: str, *args: str) -> dict:
    result = subprocess.run(
        [
            PROJECT_PYTHON,
            "-m",
            "orchestration.tasks",
            stage,
            "--data-dir",
            os.getenv("DATA_DIR", "/app/data"),
            *args,
        ],
        cwd=PROJECT_DIR,
        stdout=subprocess.PIPE,
        text=True,
        check=True,
    )
    sys.stdout.write(result.stdout)
    return json.loads(result.stdout.splitlines()[-1])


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
        return run_stage("health", "--run-id", load_result["run_id"])

    report_health(validate_and_load(transform_batch(collect())))


dag = easyapply_refresh()
