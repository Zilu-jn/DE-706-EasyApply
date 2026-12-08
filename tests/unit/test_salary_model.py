"""Salary model end to end on synthetic data. Skipped unless `uv sync --group ml`."""

import json

import polars as pl
import pytest

pytest.importorskip("torch")
pytest.importorskip("sklearn")

import numpy as np  # noqa: E402  (installed with torch, not in the base install)

from ml.salary import predict, train  # noqa: E402
from ml.salary.model import SalaryModel  # noqa: E402

LEVEL_PAY = {"Intern": 90_000, "": 150_000, "Senior": 200_000, "Staff": 260_000}


def _write_run(data_dir, run_id="20260101T000000Z-test"):
    rng = np.random.default_rng(0)
    rows = []
    i = 0
    for company, bump in [("Acme", 1.0), ("Globex", 1.2)]:
        for level, pay in LEVEL_PAY.items():
            for role in [
                "Data Scientist",
                "Software Engineer",
                "Analyst",
                "ML Engineer",
                "Data Engineer",
                "Research Scientist",
            ]:
                for city in ["New York, NY", "San Francisco, CA", "Austin, TX"]:
                    i += 1
                    title = f"{level} {role}".strip()
                    mid = pay * bump * rng.uniform(0.95, 1.05)
                    stated = i % 4 != 0  # a quarter of postings state no pay
                    desc = (
                        f"{title} in {city}. Pay ${mid - 10000:,.0f} - ${mid + 10000:,.0f}."
                        if stated
                        else f"{title} in {city}."
                    )
                    rows.append(
                        (
                            "greenhouse",
                            str(i),
                            company,
                            title,
                            city,
                            desc,
                            json.dumps({"departments": ["Engineering"]}),
                            f"opp{i}",
                        )
                    )
    rows.append(
        ("greenhouse", "x1", "Acme", "Data Scientist", "London, UK", "No pay.", None, "oppx1")
    )
    rows.append(("github", "x2", "Initech", "Data Scientist", "New York, NY", None, None, "oppx2"))
    cols = [
        "source",
        "external_id",
        "company",
        "title",
        "location",
        "description_text",
        "extra",
        "opportunity_id",
    ]
    run_dir = data_dir / "processed" / run_id
    run_dir.mkdir(parents=True)
    pl.DataFrame(rows, schema=cols, orient="row").write_parquet(run_dir / "postings.parquet")
    return run_id


@pytest.fixture(scope="module")
def trained(tmp_path_factory):
    data_dir = tmp_path_factory.mktemp("data")
    run_id = _write_run(data_dir)
    # Small, fast settings for the synthetic data; restored afterwards.
    saved = train.MIN_ROWS_PER_COMPANY, train.GRID
    train.MIN_ROWS_PER_COMPANY = 5
    train.GRID = [train.MLPConfig(hidden=32, layers=1, epochs=40)]
    try:
        model_dir = train.main(["--data-dir", str(data_dir), "--run-id", run_id])
    finally:
        train.MIN_ROWS_PER_COMPANY, train.GRID = saved
    return data_dir, run_id, model_dir


def test_train_writes_artifacts(trained):
    _, run_id, model_dir = trained
    for name in ["featurizer.joblib", "mlp.pt", "model_card.json", "evaluation.json"]:
        assert (model_dir / name).exists()
    card = json.loads((model_dir / "model_card.json").read_text())
    assert card["trained_on_run_id"] == run_id
    assert card["supported_companies"] == ["Acme", "Globex"]
    evaluation = json.loads((model_dir / "evaluation.json").read_text())
    # The synthetic pay depends on level and company, so the model must beat the median.
    assert (
        evaluation["grouped_5fold"]["mlp"]["r2"]
        > evaluation["grouped_5fold"]["global_median"]["r2"]
    )


def test_predict_statuses_and_ranges(trained):
    data_dir, run_id, _ = trained
    predict.main(["--data-dir", str(data_dir), "--run-id", run_id])
    out = pl.read_parquet(data_dir / "processed" / run_id / "salary_estimates.parquet")
    assert out.columns == predict.OUTPUT_COLUMNS
    status = dict(zip(out["external_id"], out["salary_status"], strict=True))
    assert status["x1"] == "no_estimate_outside_us"
    assert status["x2"] == "no_estimate_unsupported_company"
    est = out.filter(pl.col("salary_status") == "estimated")
    assert est.height > 0
    assert (est["predicted_low"] <= est["predicted_salary"]).all()
    assert (est["predicted_salary"] <= est["predicted_high"]).all()
    # Unsupported or non-US rows never get a number.
    assert out.filter(pl.col("external_id").is_in(["x1", "x2"]))["predicted_salary"].is_null().all()


def test_saved_model_reloads_identically(trained):
    data_dir, run_id, model_dir = trained
    postings = pl.read_parquet(data_dir / "processed" / run_id / "postings.parquet")
    a = predict.estimate(postings, SalaryModel.load(model_dir))
    b = predict.estimate(postings, SalaryModel.load(model_dir))
    assert a.equals(b)


def test_word_analysis_runs_end_to_end(tmp_path, monkeypatch):
    from ml.salary import analysis

    data_dir = tmp_path / "data"
    run_id = _write_run(data_dir)
    monkeypatch.setattr(analysis, "CONFIG", train.MLPConfig(hidden=32, layers=1, epochs=40))
    out_dir = analysis.main(
        ["--data-dir", str(data_dir), "--run-id", run_id, "--bootstrap", "20", "--seeds", "1"]
    )
    results = json.loads((out_dir / "results.json").read_text())
    metrics = results["errors_in_dollars"]["metrics"]
    assert {"ridge", "mlp", "mlp_desc", "mlp_flags"} <= metrics.keys()
    assert metrics["mlp"]["r2"] > metrics["global_median"]["r2"]
    # Synthetic pay rises with level, so taking "Senior" out of titles must lower it.
    senior = next(
        e for e in results["title_words"] if e["model"] == "title" and e["word"] == "senior"
    )
    assert senior["remove.mlp"]["mean_pct"] < 0
    for name in ["model_comparison.csv", "title_words.csv", "description_words.csv"]:
        assert (out_dir / name).exists()
