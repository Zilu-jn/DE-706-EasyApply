"""Exercise the Airflow DAG against saved responses and an isolated PostgreSQL DB."""

from __future__ import annotations

import json
from pathlib import Path
from subprocess import check_output

from airflow.models import DagBag

from dags.easyapply_refresh import PROJECT_DIR, PROJECT_PYTHON


def query(statement: str):
    return json.loads(
        check_output(
            [
                PROJECT_PYTHON,
                "-c",
                """
import json
import sys
from sql.db import connect

with connect() as conn:
    if not conn.info.dbname.endswith(('_demo', '_test')):
        raise ValueError('Fixture verification needs an isolated _demo or _test database')
    print(json.dumps(conn.execute(sys.argv[1]).fetchall(), default=str))
""",
                statement,
            ],
            cwd=PROJECT_DIR,
            text=True,
        )
    )


def main() -> None:
    folder = Path(__file__).resolve().parents[1] / "dags"
    bag = DagBag(dag_folder=str(folder), include_examples=False)
    assert not bag.import_errors, bag.import_errors
    dag = bag.get_dag("easyapply_refresh")

    def run(conf: dict) -> dict:
        outcome = dag.test(run_conf=conf)
        assert outcome.state == "success", outcome.state
        task = outcome.get_task_instance("validate_and_load")
        return task.xcom_pull(task_ids="validate_and_load")

    def greenhouse_postings():
        return query("""
            SELECT external_id, run_id, version_id FROM easyapply.v_current_postings
            WHERE feed_key = 'greenhouse:lilasciences' AND is_present ORDER BY external_id
        """)

    def counts():
        return query("""
            SELECT (SELECT count(*) FROM easyapply.pipeline_runs) AS runs,
                   (SELECT count(*) FROM easyapply.postings) AS postings,
                   (SELECT count(*) FROM easyapply.posting_observations) AS observations,
                   (SELECT count(*) FROM easyapply.posting_versions) AS versions
        """)[0]

    before = counts()
    baseline = run({"fixture": "normal"})
    assert baseline["status"] == "loaded" and baseline["postings"] > 0, baseline
    retained = greenhouse_postings()
    assert retained and {row["run_id"] for row in retained} == {baseline["run_id"]}
    assert counts()["runs"] == before["runs"] + 1

    failed = run({"fixture": "failed_feed"})
    assert failed["status"] == "loaded", failed
    feeds = query("""
        SELECT feed_key, health_status, latest_attempt_run, last_success_run, http_status
        FROM easyapply.v_source_health WHERE latest_attempt_run IS NOT NULL
    """)
    by_key = {row["feed_key"]: row for row in feeds}
    greenhouse = by_key["greenhouse:lilasciences"]
    assert greenhouse["health_status"] == "incomplete", greenhouse
    assert greenhouse["http_status"] == 503 and greenhouse["latest_attempt_run"] == failed["run_id"]
    assert greenhouse["last_success_run"] == baseline["run_id"]
    assert greenhouse_postings() == retained
    advanced_feeds = sorted(
        row["feed_key"]
        for row in feeds
        if row["health_status"] == "healthy" and row["last_success_run"] == failed["run_id"]
    )
    assert len(advanced_feeds) == 2, feeds

    before_replay = counts()
    replay = run({"replay_run_id": baseline["run_id"]})
    assert replay["status"] == "already_loaded", replay
    assert counts() == before_replay
    assert greenhouse_postings() == retained

    print(
        json.dumps(
            {
                "baseline": baseline,
                "failed_batch": failed,
                "greenhouse": greenhouse,
                "greenhouse_postings_retained": len(retained),
                "feeds_advanced": advanced_feeds,
                "replay": replay,
                "unchanged_counts": before_replay,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
