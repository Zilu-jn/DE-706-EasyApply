"""Score every posting in a processed run with the trained salary model.

    python -m ml.salary.predict                    # latest run in data/processed
    python -m ml.salary.predict --run-id <run_id>

Output (see docs/data_contract.md):
    data/processed/{run_id}/salary_estimates.parquet
    data/processed/{run_id}/salary_summary.json
"""

from __future__ import annotations

import argparse
import json
import logging
import os
from pathlib import Path

import polars as pl

from ml.salary.features import add_features
from ml.salary.model import SalaryModel
from ml.salary.train import latest_processed_run

log = logging.getLogger("easyapply.ml.salary")

OUTPUT_COLUMNS = [
    "source",
    "external_id",
    "opportunity_id",
    "company",
    "title",
    "location",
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
    "model_run_id",
]


def estimate(postings: pl.DataFrame, model: SalaryModel) -> pl.DataFrame:
    featured = add_features(postings)
    preds = model.predict(featured)
    return (
        pl.concat([featured, preds], how="horizontal")
        .with_columns(
            pl.lit(model.card.trained_on_run_id).alias("model_run_id"),
            # Round to the nearest $1,000; more precision would be false precision.
            *[
                (pl.col(c) / 1000).round(0) * 1000
                for c in ["predicted_salary", "predicted_low", "predicted_high"]
            ],
        )
        .select(OUTPUT_COLUMNS)
    )


def summarize(out: pl.DataFrame) -> dict:
    est = out.filter(pl.col("salary_status") == "estimated")
    return {
        "postings": out.height,
        "by_status": dict(out["salary_status"].value_counts().sort("salary_status").iter_rows()),
        "estimated_by_company": dict(est["company"].value_counts().sort("company").iter_rows()),
        "median_estimate_usd": None if est.is_empty() else float(est["predicted_salary"].median()),
    }


def main(argv: list[str] | None = None) -> Path:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--run-id")
    parser.add_argument("--data-dir", default=os.getenv("DATA_DIR", "data"))
    parser.add_argument("--model-dir", help="default: <data-dir>/models/salary")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    data_dir = Path(args.data_dir)
    run_id = args.run_id or latest_processed_run(data_dir)
    model_dir = Path(args.model_dir) if args.model_dir else data_dir / "models" / "salary"
    model = SalaryModel.load(model_dir)

    run_dir = data_dir / "processed" / run_id
    out = estimate(pl.read_parquet(run_dir / "postings.parquet"), model)
    out.write_parquet(run_dir / "salary_estimates.parquet")
    summary = summarize(out)
    (run_dir / "salary_summary.json").write_text(json.dumps(summary, indent=2))
    log.info("Summary: %s", json.dumps(summary))
    log.info("Wrote %s", run_dir / "salary_estimates.parquet")
    return run_dir


if __name__ == "__main__":
    main()
