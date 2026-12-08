"""What the salary model's R^2 means in dollars, and how much single words move it.

    python -m ml.salary.analysis                  # latest run in data/processed
    python -m ml.salary.analysis --bootstrap 500  # quicker

Three parts, all on the same training rows as ml.salary.train:

A. Errors in dollars. Out-of-fold predictions from grouped 5-fold CV, turned into
   dollar errors (RMSE, MAE, typical miss at a typical salary, error by pay band),
   with 95% intervals from a bootstrap over (company, title) groups. Includes
   paired differences (MLP minus Ridge, title+description minus title only).

B. Title words. Fit on all rows, then add a word to every title that lacks it
   ("Data Engineer" -> "Senior Data Engineer") or remove it from titles that have
   it, and report how much the predicted salary changes. Level is derived from
   the title, so it is recomputed; a "level fixed" version is reported as well.

C. Description words. A second model also reads the job description, with every
   sentence that mentions pay removed first. Same add/remove test for words like
   RAG, LLM, PhD and Kubernetes.

These are tests of the model, not causal claims about the labour market: a word
"adds $X" only in the sense that the model learned it goes with higher pay.

Outputs (git-ignored): data/models/salary/analysis/
    results.json, model_comparison.csv, title_words.csv, description_words.csv
"""

from __future__ import annotations

import argparse
import json
import logging
import os
from pathlib import Path

import numpy as np
import polars as pl
from scipy.sparse import csr_matrix, hstack
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import Ridge
from sklearn.metrics import r2_score
from sklearn.model_selection import GroupKFold

from ml.salary.features import add_features, seniority_level, training_rows
from ml.salary.model import SEED, Featurizer, MLPConfig, SalaryMLP
from ml.salary.train import _group_median, latest_processed_run
from ml.salary.wordtests import add_word, has_word, leaks_pay, mask_pay, remove_word

log = logging.getLogger("easyapply.ml.salary.analysis")

DESC = "description_masked"
# The config train.py picks on the current data (see model_card.json). Fixed here
# so the analysis needs no nested tuning and runs in a few minutes.
CONFIG = MLPConfig(hidden=256, layers=2, dropout=0.5, weight_decay=1e-3)

TITLE_WORDS = [
    "intern", "senior", "staff", "principal", "manager", "lead",
    "machine learning", "data", "ai", "research", "phd", "llm", "rag",
]  # fmt: skip
DESC_WORDS = [
    "RAG", "LLM", "PhD", "Kubernetes", "Spark", "PyTorch", "machine learning",
    "Python", "SQL", "Rust", "C++", "quota",
]  # fmt: skip


# Feature sets compared. "title" is the production model (title + company, level,
# metro, department); the others add something read from the masked description.
MODES = {
    "title": "",
    "desc": "_desc",  # + TF-IDF over every description word
    "flags": "_flags",  # + a 0/1 flag for each word in DESC_WORDS, nothing else
}


class TextFeaturizer(Featurizer):
    """The production features, plus (optionally) something from the masked description.

    The full-text version spreads weight over thousands of words, and TF-IDF divides
    by document length, so one extra mention in a 7,000-character description barely
    registers. The flag version is the cleaner test of "with vs without RAG".
    """

    def __init__(self, mode: str = "title") -> None:
        super().__init__()
        self.mode = mode
        self.desc = TfidfVectorizer(
            min_df=3,
            max_df=0.9,
            sublinear_tf=True,
            stop_words="english",
            token_pattern=r"(?u)\b\w[\w+#]*",  # keeps "c++" and "c#" as tokens
        )

    def fit(self, df: pl.DataFrame) -> TextFeaturizer:
        super().fit(df)
        if self.mode == "desc":
            self.desc.fit(df[DESC].to_list())
        return self

    def transform(self, df: pl.DataFrame) -> csr_matrix:
        x = super().transform(df)
        if self.mode == "desc":
            return hstack([x, self.desc.transform(df[DESC].to_list())]).tocsr()
        if self.mode == "flags":
            flags = [[has_word(t, w) for w in DESC_WORDS] for t in df[DESC].to_list()]
            return hstack([x, csr_matrix(np.array(flags, dtype=float))]).tocsr()
        return x


def prepare_rows(postings: pl.DataFrame) -> pl.DataFrame:
    rows = training_rows(add_features(postings))
    rows = rows.with_columns(
        pl.col("description_text").map_elements(mask_pay, return_dtype=pl.String).alias(DESC)
    )
    leaked = sum(leaks_pay(t) for t in rows[DESC].to_list())
    if leaked:
        raise ValueError(f"{leaked} masked descriptions still mention pay")
    return rows


# ---------------------------------------------------------------- A: dollars


def dollar_metrics(y: np.ndarray, pred: np.ndarray) -> dict:
    err = pred - y
    rel = np.abs(pred / y - 1)
    return {
        "r2": float(r2_score(y, pred)),
        "r2_log": float(r2_score(np.log(y), np.log(pred))),
        "rmse_usd": float(np.sqrt(np.mean(err**2))),
        "mae_usd": float(np.mean(np.abs(err))),
        "median_abs_usd": float(np.median(np.abs(err))),
        "median_abs_pct": float(np.median(rel) * 100),
        "within_10pct": float(np.mean(rel < 0.10) * 100),
        "within_15pct": float(np.mean(rel < 0.15) * 100),
        "within_20pct": float(np.mean(rel < 0.20) * 100),
    }


def out_of_fold(rows: pl.DataFrame, groups: np.ndarray) -> dict[str, np.ndarray]:
    """Out-of-fold log predictions for baselines and both feature sets."""
    log_y = np.log(rows["stated_salary"].to_numpy())
    company = rows["company"].to_list()
    company_level = list(zip(company, rows["level"].to_list(), strict=True))
    names = ["global_median", "company_level_median"]
    names += [m + s for s in MODES.values() for m in ("ridge", "mlp")]
    oof = {k: np.zeros_like(log_y) for k in names}
    for fold, (tr, te) in enumerate(GroupKFold(n_splits=5).split(log_y, groups=groups)):
        log.info("  fold %d/5", fold + 1)
        fallback = float(np.median(log_y[tr]))
        oof["global_median"][te] = fallback
        oof["company_level_median"][te] = _group_median(
            [company_level[i] for i in tr], log_y[tr], [company_level[i] for i in te], fallback
        )
        for mode, suffix in MODES.items():
            feats = TextFeaturizer(mode).fit(rows[tr])
            x_tr, x_te = feats.transform(rows[tr]), feats.transform(rows[te])
            oof["ridge" + suffix][te] = Ridge(alpha=1.0).fit(x_tr, log_y[tr]).predict(x_te)
            mlp = SalaryMLP(CONFIG).fit(x_tr, log_y[tr])
            oof["mlp" + suffix][te] = mlp.predict_log(x_te)
    return oof


def bootstrap(
    y: np.ndarray, preds: dict[str, np.ndarray], groups: np.ndarray, n: int, seed: int = SEED
) -> dict:
    """95% intervals, resampling whole (company, title) groups with replacement.

    Rows in a group are near-copies (one job, several cities), so resampling rows
    would make the intervals look tighter than they are.
    """
    _, inverse = np.unique(groups, return_inverse=True)
    members = [np.where(inverse == g)[0] for g in range(inverse.max() + 1)]
    rng = np.random.default_rng(seed)
    pairs = [
        ("mlp", "ridge"),
        ("ridge_desc", "ridge"),
        ("mlp_desc", "mlp"),
        ("ridge_flags", "ridge"),
        ("mlp_flags", "mlp"),
    ]
    draws: dict[str, list[float]] = {}

    def add(key: str, value: float) -> None:
        draws.setdefault(key, []).append(value)

    for _ in range(n):
        idx = np.concatenate([members[g] for g in rng.integers(0, len(members), len(members))])
        stats = {}
        for name, pred in preds.items():
            p, t = pred[idx], y[idx]
            stats[name] = {
                "r2": r2_score(t, p),
                "mae_usd": np.mean(np.abs(p - t)),
                "median_abs_pct": np.median(np.abs(p / t - 1)) * 100,
            }
            for metric, value in stats[name].items():
                add(f"{name}.{metric}", float(value))
        for a, b in pairs:
            for metric in ["r2", "mae_usd", "median_abs_pct"]:
                add(f"{a}-{b}.{metric}", float(stats[a][metric] - stats[b][metric]))

    return {k: [float(np.percentile(v, q)) for q in (2.5, 97.5)] for k, v in draws.items()}


def by_pay_band(y: np.ndarray, pred: np.ndarray) -> list[dict]:
    edges = np.quantile(y, [0, 0.25, 0.5, 0.75, 1])
    band = np.clip(np.searchsorted(edges, y, side="right") - 1, 0, 3)
    out = []
    for b in range(4):
        m = band == b
        out.append(
            {
                "band": f"Q{b + 1}",
                "salary_from": round(float(edges[b])),
                "salary_to": round(float(edges[b + 1])),
                "n": int(m.sum()),
                "median_abs_usd": round(float(np.median(np.abs(pred[m] - y[m])))),
                "median_abs_pct": round(float(np.median(np.abs(pred[m] / y[m] - 1)) * 100), 1),
                "mean_signed_pct": round(float(np.mean(pred[m] / y[m] - 1) * 100), 1),
            }
        )
    return out


# ------------------------------------------------------------ B, C: word tests


class FullFit:
    """Ridge plus a few MLP seeds, fit on every row; MLP effects are averaged over seeds."""

    def __init__(self, rows: pl.DataFrame, mode: str, seeds: int) -> None:
        log_y = np.log(rows["stated_salary"].to_numpy())
        self.feats = TextFeaturizer(mode).fit(rows)
        x = self.feats.transform(rows)
        self.ridge = Ridge(alpha=1.0).fit(x, log_y)
        self.mlps = [SalaryMLP(CONFIG, seed=SEED + s).fit(x, log_y) for s in range(seeds)]

    def predict_log(self, df: pl.DataFrame) -> dict[str, np.ndarray]:
        x = self.feats.transform(df)
        per_seed = np.stack([m.predict_log(x) for m in self.mlps])
        return {"ridge": self.ridge.predict(x), "mlp": per_seed.mean(0), "mlp_seeds": per_seed}

    def in_vocabulary(self, field: str, word: str) -> bool:
        if field == "desc" and self.feats.mode != "desc":
            return self.feats.mode == "flags" and word in DESC_WORDS
        vec = self.feats.title if field == "title" else self.feats.desc
        terms = vec.build_analyzer()(word)
        return bool(terms) and all(t in vec.vocabulary_ for t in terms)


def _summary(delta_log: np.ndarray) -> dict:
    pct = (np.exp(delta_log) - 1) * 100
    return {
        "mean_pct": round(float(np.mean(pct)), 2),
        "median_pct": round(float(np.median(pct)), 2),
        "p10_pct": round(float(np.percentile(pct, 10)), 2),
        "p90_pct": round(float(np.percentile(pct, 90)), 2),
    }


def _edit(rows: pl.DataFrame, field: str, word: str, action: str, relevel: bool) -> pl.DataFrame:
    col = "title" if field == "title" else DESC
    where = "start" if field == "title" else "end"

    def fn(t):
        return add_word(t, word, where) if action == "add" else remove_word(t, word)

    out = rows.with_columns(pl.col(col).map_elements(fn, return_dtype=pl.String))
    if field == "title" and relevel:
        out = out.with_columns(
            pl.col("title").map_elements(seniority_level, return_dtype=pl.String).alias("level")
        )
    return out


def word_effect(model: FullFit, rows: pl.DataFrame, field: str, word: str) -> dict:
    """Change in predicted salary when the word is added (where absent) or removed."""
    col = "title" if field == "title" else DESC
    has = np.array([has_word(t, word) for t in rows[col].to_list()])
    y = rows["stated_salary"].to_numpy()
    resid = np.log(y) - _company_level_mean(rows)
    out: dict = {
        "word": word,
        "in_vocabulary": model.in_vocabulary(field, word),
        "n_with": int(has.sum()),
        "n_without": int((~has).sum()),
        # What the data itself says, before any model: pay gap with vs without the
        # word, raw and after subtracting each (company, level) average.
        "raw_gap_pct": None,
        "within_company_level_gap_pct": None,
    }
    if has.any() and (~has).any():
        out["raw_gap_pct"] = round(float(np.median(y[has]) / np.median(y[~has]) - 1) * 100, 1)
        gap = float(np.mean(resid[has]) - np.mean(resid[~has]))
        out["within_company_level_gap_pct"] = round((np.exp(gap) - 1) * 100, 1)

    variants = [("add", ~has, True), ("remove", has, True)]
    if field == "title":
        variants += [("add_level_fixed", ~has, False), ("remove_level_fixed", has, False)]
    for name, mask, relevel in variants:
        if not mask.any():
            continue
        subset = rows.filter(pl.Series(mask))
        before = model.predict_log(subset)
        after = model.predict_log(_edit(subset, field, word, name.split("_")[0], relevel))
        for m in ["ridge", "mlp"]:
            out[f"{name}.{m}"] = _summary(after[m] - before[m])
        seed_means = (np.exp(after["mlp_seeds"] - before["mlp_seeds"]) - 1).mean(1) * 100
        out[f"{name}.mlp_seed_sd_pct"] = round(float(np.std(seed_means)), 2)
    return out


def _company_level_mean(rows: pl.DataFrame) -> np.ndarray:
    log_y = np.log(rows["stated_salary"].to_numpy())
    key = (rows["company"] + "|" + rows["level"]).to_numpy()
    means = {k: log_y[key == k].mean() for k in np.unique(key)}
    return np.array([means[k] for k in key])


def _flat(effects: list[dict]) -> pl.DataFrame:
    rows = []
    for e in effects:
        row = {}
        for k, v in e.items():
            if isinstance(v, dict):
                row.update({f"{k}.{kk}": vv for kk, vv in v.items()})
            else:
                row[k] = v
        rows.append(row)
    return pl.DataFrame(rows)


# ------------------------------------------------------------------------ main


def main(argv: list[str] | None = None) -> Path:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--run-id")
    parser.add_argument("--data-dir", default=os.getenv("DATA_DIR", "data"))
    parser.add_argument("--out-dir", help="default: <data-dir>/models/salary/analysis")
    parser.add_argument("--bootstrap", type=int, default=2000)
    parser.add_argument("--seeds", type=int, default=3, help="MLP seeds for the word tests")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    data_dir = Path(args.data_dir)
    run_id = args.run_id or latest_processed_run(data_dir)
    out_dir = Path(args.out_dir) if args.out_dir else data_dir / "models" / "salary" / "analysis"
    out_dir.mkdir(parents=True, exist_ok=True)

    rows = prepare_rows(pl.read_parquet(data_dir / "processed" / run_id / "postings.parquet"))
    y = rows["stated_salary"].to_numpy()
    groups = (rows["company"] + "|" + rows["title"].str.to_lowercase()).to_numpy()
    kept = rows[DESC].str.len_chars().sum() / rows["description_text"].str.len_chars().sum()
    log.info("Run %s: %d training rows, %.0f%% of description text kept after masking pay",
             run_id, rows.height, kept * 100)  # fmt: skip

    log.info("A. Cross-validating (grouped 5-fold)")
    oof_log = out_of_fold(rows, groups)
    preds = {k: np.exp(v) for k, v in oof_log.items()}
    metrics = {k: dollar_metrics(y, p) for k, p in preds.items()}
    log.info("   bootstrap x%d", args.bootstrap)
    intervals = bootstrap(y, preds, groups, args.bootstrap)
    part_a = {
        "n_rows": rows.height,
        "n_groups": int(len(np.unique(groups))),
        "salary": {
            "median": float(np.median(y)),
            "mean": float(np.mean(y)),
            "sd": float(np.std(y)),
            "p10": float(np.percentile(y, 10)),
            "p90": float(np.percentile(y, 90)),
        },
        "metrics": metrics,
        "ci95": intervals,
        "mlp_by_pay_band": by_pay_band(y, preds["mlp"]),
        "mlp_desc_by_pay_band": by_pay_band(y, preds["mlp_desc"]),
    }

    log.info("B/C. Fitting on all rows for word tests (%d MLP seeds each)", args.seeds)
    fits = {mode: FullFit(rows, mode, args.seeds) for mode in MODES}
    title_words = [
        {"model": mode, **word_effect(fits[mode], rows, "title", w)}
        for mode in ["title", "desc"]
        for w in TITLE_WORDS
    ]
    desc_words = [
        {"model": mode, **word_effect(fits[mode], rows, "desc", w)}
        for mode in ["desc", "flags"]
        for w in DESC_WORDS
    ]

    results = {
        "run_id": run_id,
        "config": CONFIG.__dict__,
        "description_text_kept_pct": round(kept * 100, 1),
        "description_vocabulary_size": len(fits["desc"].feats.desc.vocabulary_),
        "errors_in_dollars": part_a,
        "title_words": title_words,
        "description_words": desc_words,
    }
    (out_dir / "results.json").write_text(json.dumps(results, indent=2))
    pl.DataFrame(
        [{"model": k, **{m: round(v, 3) for m, v in s.items()}} for k, s in metrics.items()]
    ).write_csv(out_dir / "model_comparison.csv")
    _flat(title_words).write_csv(out_dir / "title_words.csv")
    _flat(desc_words).write_csv(out_dir / "description_words.csv")

    for k, s in metrics.items():
        ci = intervals.get(f"{k}.r2", [np.nan, np.nan])
        log.info(
            "  %-22s R2 %.3f [%.3f, %.3f] | RMSE $%6.0f | MAE $%6.0f | median miss %.1f%%",
            *(k, s["r2"], ci[0], ci[1], s["rmse_usd"], s["mae_usd"], s["median_abs_pct"]),
        )
    for e in title_words + desc_words:
        a, r = e.get("add.mlp", {}), e.get("remove.mlp", {})
        log.info("  %-10s %-18s vocab=%-5s n=%4d  add %+6.1f%%  remove %+6.1f%%",
                 e["model"], e["word"], e["in_vocabulary"], e["n_with"],
                 a.get("mean_pct", float("nan")), r.get("mean_pct", float("nan")))  # fmt: skip
    log.info("Wrote %s", out_dir)
    return out_dir


if __name__ == "__main__":
    main()
