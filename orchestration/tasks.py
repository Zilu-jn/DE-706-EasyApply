"""Project-side commands called from Airflow using the locked project environment."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from ingestion.base import RunContext
from ingestion.run import main as ingest
from sql.db import connect
from sql.demo import collect_fixture
from sql.load import load_run
from transform.run import main as transform


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("stage", choices=["collect", "transform", "load", "health"])
    parser.add_argument("--data-dir", required=True, type=Path)
    parser.add_argument("--run-id")
    parser.add_argument("--fixture", choices=["normal", "failed_feed"])
    args = parser.parse_args()
    stage_args = ["--data-dir", str(args.data_dir)]

    if args.stage == "collect":
        if args.fixture:
            with connect() as conn:
                if not conn.info.dbname.endswith(("_demo", "_test")):
                    raise ValueError("Use a dedicated _demo or _test database for fixtures")
            ctx = RunContext.new(args.data_dir)
            output = collect_fixture(
                ctx.data_dir, ctx.run_id, ctx.fetched_at, failed=args.fixture == "failed_feed"
            )
        else:
            output = ingest(stage_args)
        manifest = json.loads((output / "manifest.json").read_text())
        result = {
            "run_id": output.name,
            "total_records": manifest["total_records"],
            "incomplete_feeds": [
                {
                    "source": feed["source"],
                    "company_token": feed["company_token"],
                    "error": feed["error"],
                }
                for feed in manifest["collections"]
                if not feed["is_complete"]
            ],
        }
    elif args.stage == "transform":
        transform([*stage_args, "--run-id", args.run_id])
        result = {"run_id": args.run_id}
    elif args.stage == "load":
        result = load_run(args.data_dir, args.run_id)
    else:
        with connect() as conn:
            feeds = conn.execute(
                """
                SELECT feed_key, health_status, latest_attempt_run, http_status, error,
                       last_success_run, last_success_at
                FROM easyapply.v_source_health
                WHERE health_status <> 'never_collected'
                ORDER BY feed_key
                """
            ).fetchall()
        result = {"run_id": args.run_id, "feeds": feeds}

    print(json.dumps(result, default=str))


if __name__ == "__main__":
    main()
