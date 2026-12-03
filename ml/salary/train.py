"""Train and evaluate the salary model on one processed run.

    python -m ml.salary.train                    # latest run in data/processed
    python -m ml.salary.train --run-id <run_id>

Evaluation is cross-validated and never scores a job the model trained on:

* grouped 5-fold: folds are split by (company, title), so the same job posted in
  several cities never lands in both train and test. This is the real use case:
  estimating pay for other postings at companies whose pay we have seen.
* leave-one-company-out: how well it would do for a company it has never seen.

The MLP's size, dropout and weight decay are tuned inside each training fold
(nested), so the reported scores are not tuned on the test fold.

Outputs (git-ignored):
    data/models/salary/featurizer.joblib, mlp.pt, model_card.json
    data/models/salary/evaluation.json
"""

from __future__ import annotations

import argparse
import json
import logging
import os
from collections import Counter
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import polars as pl
from sklearn.linear_model import Ridge
from sklearn.metrics import r2_score
from sklearn.model_selection import GroupKFold, GroupShuffleSplit

from ml.salary.features import add_features, training_rows
from ml.salary.model import SEED, Featurizer, MLPConfig, ModelCard, SalaryMLP, SalaryModel

log = logging.getLogger("easyapply.ml.salary")

# A company needs this many stated salaries before we estimate its other postings.
MIN_ROWS_PER_COMPANY = 20

GRID = [
    MLPConfig(hidden=128, layers=1, dropout=0.3, weight_decay=1e-4),
    MLPConfig(hidden=256, layers=2, dropout=0.3, weight_decay=1e-4),
    MLPConfig(hidden=256, layers=2, dropout=0.5, weight_decay=1e-3),
]


def latest_processed_run(data_dir: Path) -> str:
    runs = sorted(p.name for p in (data_dir / "processed").iterdir() if p.is_dir())
    if not runs:
        raise FileNotFoundError(f"No processed runs under {data_dir / 'processed'}")
    return runs[-1]


def scores(y_true: np.ndarray, y_pred: np.ndarray) -> dict:
    """Metrics in dollars (inputs are dollars, not logs)."""
    rel = np.abs(y_pred / y_true - 1)
    return {
        "mae_usd": round(float(np.mean(np.abs(y_pred - y_true)))),
        "median_abs_pct_error": round(float(np.median(rel)) * 100, 1),
        "within_15pct": round(float(np.mean(rel < 0.15)) * 100, 1),
        "r2": round(float(r2_score(y_true, y_pred)), 3),
    }


def _group_median(
    keys_tr: list, log_y_tr: np.ndarray, keys_te: list, fallback: float
) -> np.ndarray:
    by_key: dict = {}
    for k, v in zip(keys_tr, log_y_tr, strict=True):
        by_key.setdefault(k, []).append(v)
    med = {k: float(np.median(v)) for k, v in by_key.items()}
    return np.array([med.get(k, fallback) for k in keys_te])


def _tune(train: pl.DataFrame, log_y: np.ndarray, groups: np.ndarray) -> MLPConfig:
    """Pick the MLP config with the lowest error on a held-out slice of the training fold."""
    inner_tr, inner_va = next(
        GroupShuffleSplit(n_splits=1, test_size=0.2, random_state=SEED).split(log_y, groups=groups)
    )
    feats = Featurizer().fit(train[inner_tr])
    x_tr, x_va = feats.transform(train[inner_tr]), feats.transform(train[inner_va])

    def err(cfg: MLPConfig) -> float:
        pred = SalaryMLP(cfg).fit(x_tr, log_y[inner_tr]).predict_log(x_va)
        return float(np.mean(np.abs(pred - log_y[inner_va])))

    return min(GRID, key=err)


def cross_validate(rows: pl.DataFrame, splits: list, tune: bool) -> tuple[dict, np.ndarray, list]:
    """Out-of-fold predictions for every model; returns (scores, mlp_oof_log, configs)."""
    log_y = np.log(rows["stated_salary"].to_numpy())
    company = rows["company"].to_list()
    company_level = list(zip(company, rows["level"].to_list(), strict=True))
    groups = (rows["company"] + "|" + rows["title"].str.to_lowercase()).to_numpy()
    oof = {
        k: np.zeros_like(log_y)
        for k in ["global_median", "company_median", "company_level_median", "ridge", "mlp"]
    }
    chosen: list[MLPConfig] = []

    for tr, te in splits:
        fallback = float(np.median(log_y[tr]))
        oof["global_median"][te] = fallback
        oof["company_median"][te] = _group_median(
            [company[i] for i in tr], log_y[tr], [company[i] for i in te], fallback
        )
        oof["company_level_median"][te] = _group_median(
            [company_level[i] for i in tr], log_y[tr], [company_level[i] for i in te], fallback
        )
        feats = Featurizer().fit(rows[tr])
        x_tr, x_te = feats.transform(rows[tr]), feats.transform(rows[te])
        oof["ridge"][te] = Ridge(alpha=1.0).fit(x_tr, log_y[tr]).predict(x_te)
        cfg = _tune(rows[tr], log_y[tr], groups[tr]) if tune else MLPConfig()
        chosen.append(cfg)
        oof["mlp"][te] = SalaryMLP(cfg).fit(x_tr, log_y[tr]).predict_log(x_te)

    y = np.exp(log_y)
    return {k: scores(y, np.exp(v)) for k, v in oof.items()}, oof["mlp"], chosen


def per_company(rows: pl.DataFrame, mlp_oof_log: np.ndarray) -> list[dict]:
    y = rows["stated_salary"].to_numpy()
    out = []
    for name in sorted(set(rows["company"].to_list())):
        m = (rows["company"] == name).to_numpy()
        rel = np.abs(np.exp(mlp_oof_log[m]) / y[m] - 1)
        out.append(
            {
                "company": name,
                "n": int(m.sum()),
                "median_salary": round(float(np.median(y[m]))),
                "median_abs_pct_error": round(float(np.median(rel)) * 100, 1),
            }
        )
    return out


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

    postings = pl.read_parquet(data_dir / "processed" / run_id / "postings.parquet")
    rows = training_rows(add_features(postings))
    log_y = np.log(rows["stated_salary"].to_numpy())
    log.info(
        "Run %s: %d postings, %d distinct jobs with a stated US salary",
        run_id,
        postings.height,
        rows.height,
    )

    groups = (rows["company"] + "|" + rows["title"].str.to_lowercase()).to_numpy()
    grouped = list(GroupKFold(n_splits=5).split(log_y, groups=groups))
    cv_scores, mlp_oof, chosen = cross_validate(rows, grouped, tune=True)
    loco = [
        (np.where(rows["company"] != c)[0], np.where(rows["company"] == c)[0])
        for c in sorted(set(rows["company"].to_list()))
    ]
    loco_scores, _, _ = cross_validate(rows, loco, tune=False)

    for name, table in [
        ("Grouped 5-fold (known companies)", cv_scores),
        ("Leave-one-company-out (unseen companies)", loco_scores),
    ]:
        log.info(name)
        for model, s in table.items():
            log.info(
                "  %-22s MAE $%7d | median error %5.1f%% | within 15%% %5.1f%% | R2 %.3f",
                model,
                s["mae_usd"],
                s["median_abs_pct_error"],
                s["within_15pct"],
                s["r2"],
            )

    # Final model: the config chosen most often across folds, refit on all rows.
    final_cfg = Counter(chosen).most_common(1)[0][0]
    feats = Featurizer().fit(rows)
    mlp = SalaryMLP(final_cfg).fit(feats.transform(rows), log_y)
    residuals = log_y - mlp_oof
    counts = rows["company"].value_counts()
    supported = sorted(counts.filter(pl.col("count") >= MIN_ROWS_PER_COMPANY)["company"].to_list())

    evaluation = {
        "run_id": run_id,
        "n_training_rows": rows.height,
        "rows_by_origin": dict(rows["stated_origin"].value_counts().iter_rows()),
        "grouped_5fold": cv_scores,
        "leave_one_company_out": loco_scores,
        "per_company_mlp": per_company(rows, mlp_oof),
        "mlp_configs_chosen": [asdict(c) for c in chosen],
    }
    card = ModelCard(
        trained_on_run_id=run_id,
        trained_at=datetime.now(UTC).isoformat(timespec="seconds"),
        n_training_rows=rows.height,
        config=asdict(final_cfg),
        supported_companies=supported,
        residual_q10=float(np.quantile(residuals, 0.10)),
        residual_q90=float(np.quantile(residuals, 0.90)),
        metrics=cv_scores["mlp"],
    )
    SalaryModel(feats, mlp, card).save(model_dir)
    (model_dir / "evaluation.json").write_text(json.dumps(evaluation, indent=2))
    log.info("Supported companies: %s", ", ".join(supported))
    log.info("Wrote %s", model_dir)
    return model_dir


if __name__ == "__main__":
    main()
