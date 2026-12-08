"""Salary model: title TF-IDF + one-hot categoricals -> PyTorch MLP -> log salary.

The model predicts log(salary midpoint) because pay is right-skewed; errors are
then roughly proportional (10% off on $100k and on $300k count the same).
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path

import joblib
import numpy as np
import polars as pl
import torch
from scipy.sparse import csr_matrix, hstack
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.preprocessing import OneHotEncoder
from torch import nn

from ml.salary.features import CATEGORICAL, TEXT, US_METROS

SEED = 0


@dataclass(frozen=True)
class MLPConfig:
    hidden: int = 256
    layers: int = 2
    dropout: float = 0.3
    weight_decay: float = 1e-4
    lr: float = 1e-3
    epochs: int = 200
    batch_size: int = 64


class Featurizer:
    """Fit on training rows only; reused unchanged at prediction time."""

    def __init__(self) -> None:
        self.title = TfidfVectorizer(ngram_range=(1, 2), min_df=2, sublinear_tf=True)
        self.cats = OneHotEncoder(handle_unknown="ignore", min_frequency=2)

    def fit(self, df: pl.DataFrame) -> Featurizer:
        self.title.fit(df[TEXT].to_list())
        self.cats.fit(df.select(CATEGORICAL).to_numpy())
        return self

    def transform(self, df: pl.DataFrame) -> csr_matrix:
        return hstack(
            [
                self.title.transform(df[TEXT].to_list()),
                self.cats.transform(df.select(CATEGORICAL).to_numpy()),
            ]
        ).tocsr()


def _network(n_in: int, cfg: MLPConfig) -> nn.Sequential:
    layers: list[nn.Module] = []
    width = n_in
    for i in range(cfg.layers):
        out = cfg.hidden if i == 0 else max(cfg.hidden // 4, 16)
        layers += [nn.Linear(width, out), nn.ReLU(), nn.Dropout(cfg.dropout)]
        width = out
    layers.append(nn.Linear(width, 1))
    return nn.Sequential(*layers)


def _dense(x: csr_matrix) -> torch.Tensor:
    return torch.tensor(x.toarray(), dtype=torch.float32)


class SalaryMLP:
    """Regression MLP on log salary, trained with MSE and Adam."""

    def __init__(self, cfg: MLPConfig | None = None, seed: int = SEED) -> None:
        self.cfg = cfg or MLPConfig()
        self.seed = seed
        self.net: nn.Sequential | None = None
        self.y_mean = 0.0
        self.y_std = 1.0

    def fit(self, x: csr_matrix, log_y: np.ndarray) -> SalaryMLP:
        torch.manual_seed(self.seed)
        self.y_mean, self.y_std = float(log_y.mean()), float(log_y.std() or 1.0)
        xt = _dense(x)
        yt = torch.tensor((log_y - self.y_mean) / self.y_std, dtype=torch.float32)
        self.net = _network(x.shape[1], self.cfg)
        opt = torch.optim.Adam(
            self.net.parameters(), lr=self.cfg.lr, weight_decay=self.cfg.weight_decay
        )
        loss_fn = nn.MSELoss()
        for _ in range(self.cfg.epochs):
            self.net.train()
            order = torch.randperm(len(yt))
            for start in range(0, len(yt), self.cfg.batch_size):
                idx = order[start : start + self.cfg.batch_size]
                opt.zero_grad()
                loss_fn(self.net(xt[idx]).squeeze(1), yt[idx]).backward()
                opt.step()
        return self

    def predict_log(self, x: csr_matrix) -> np.ndarray:
        assert self.net is not None, "fit() first"
        self.net.eval()
        with torch.no_grad():
            out = self.net(_dense(x)).squeeze(1).numpy()
        return out * self.y_std + self.y_mean


@dataclass
class ModelCard:
    """Everything prediction needs besides the weights, saved as JSON."""

    trained_on_run_id: str
    trained_at: str
    n_training_rows: int
    config: dict
    # Companies with enough stated salaries to estimate the rest of their postings.
    supported_companies: list[str]
    # Out-of-fold log-residual quantiles, used for an 80% range around each estimate.
    residual_q10: float
    residual_q90: float
    metrics: dict


class SalaryModel:
    """Featurizer + MLP + model card, saved to and loaded from one directory."""

    def __init__(self, featurizer: Featurizer, mlp: SalaryMLP, card: ModelCard) -> None:
        self.featurizer, self.mlp, self.card = featurizer, mlp, card

    def predict(self, df: pl.DataFrame) -> pl.DataFrame:
        """Return estimate, 80% range, and status for each row of a featured frame."""
        log_pred = self.mlp.predict_log(self.featurizer.transform(df))
        in_us = df["metro"].is_in(US_METROS)
        supported = df["company"].is_in(self.card.supported_companies) & in_us
        status = (
            pl.when(df["stated_salary"].is_not_null())
            .then(pl.lit("stated"))
            .when(supported)
            .then(pl.lit("estimated"))
            .when(df["metro"] == "international")
            .then(pl.lit("no_estimate_outside_us"))
            .when(df["metro"] == "unknown")
            .then(pl.lit("no_estimate_unknown_location"))
            .otherwise(pl.lit("no_estimate_unsupported_company"))
        )
        out = pl.DataFrame(
            {
                "predicted_salary": np.exp(log_pred),
                "predicted_low": np.exp(log_pred + self.card.residual_q10),
                "predicted_high": np.exp(log_pred + self.card.residual_q90),
            }
        )
        # Never show a number for postings the model was not validated on.
        usable = supported.to_numpy()
        out = out.with_columns(
            [
                pl.when(pl.Series(usable)).then(pl.col(c)).otherwise(None).alias(c)
                for c in out.columns
            ]
        )
        return pl.concat([out, df.select(status.alias("salary_status"))], how="horizontal")

    def save(self, model_dir: Path) -> None:
        model_dir.mkdir(parents=True, exist_ok=True)
        joblib.dump(self.featurizer, model_dir / "featurizer.joblib")
        torch.save(
            {
                "state_dict": self.mlp.net.state_dict(),
                "n_in": self.mlp.net[0].in_features,
                "y_mean": self.mlp.y_mean,
                "y_std": self.mlp.y_std,
            },
            model_dir / "mlp.pt",
        )
        (model_dir / "model_card.json").write_text(json.dumps(asdict(self.card), indent=2))

    @classmethod
    def load(cls, model_dir: Path) -> SalaryModel:
        card = ModelCard(**json.loads((model_dir / "model_card.json").read_text()))
        featurizer = joblib.load(model_dir / "featurizer.joblib")
        saved = torch.load(model_dir / "mlp.pt", weights_only=True)
        mlp = SalaryMLP(MLPConfig(**card.config))
        mlp.net = _network(saved["n_in"], mlp.cfg)
        mlp.net.load_state_dict(saved["state_dict"])
        mlp.y_mean, mlp.y_std = saved["y_mean"], saved["y_std"]
        return cls(featurizer, mlp, card)
