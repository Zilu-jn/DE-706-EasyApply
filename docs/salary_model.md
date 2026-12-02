# Salary model

**Question:** many postings don't say what they pay. For companies whose pay we
have seen in other postings, can we estimate the annual salary of the ones that
don't?

Code: `ml/salary/`. Output: `data/processed/{run_id}/salary_estimates.parquet`
(columns in [`data_contract.md`](data_contract.md#stage-3-salary-estimates-mlsalary)).

## Data

Training labels come from postings that state an annual US salary range. The
label is the midpoint of the range.

| Where the salary comes from | Jobs |
|---|---|
| Pay range written in the description (e.g. "$120,000 - $150,000") | 847 |
| Lever's structured `salary_range` field | 269 |
| **Total distinct jobs** | **1,116** |

Numbers are from the 2026-11-19 run (4,055 postings, 10 companies plus the
GitHub list).

Rules that keep the labels clean (`ml/salary/parse.py`):

- Annual USD only. Hourly wages and ranges labelled CAD, GBP, SGD etc. are skipped.
- Amounts must fall between $30k and $1.5M.
- When a description lists several ranges (one per location), the first annual USD
  range is used.
- Postings outside the US are not used, even if a dollar range appears.
- A job reposted once per city with the same description counts once.

## Model

Inputs are fields every posting has. The description is not used, so postings
with and without stated pay are described the same way.

| Input | Encoding |
|---|---|
| Job title | TF-IDF of words and word pairs |
| Company | one-hot |
| Seniority (`intern`, `entry`, `mid`, `senior`, `staff+`), from the title | one-hot |
| Metro (Bay Area, New York, Seattle, ..., remote US), from location and office fields | one-hot |
| Department or team from the job board | one-hot |

The model is a PyTorch MLP that predicts log(salary), so errors are proportional
(10% off on $100k and on $300k count the same). It has two hidden layers
(256 → 64, ReLU), dropout 0.5, weight decay 1e-3, and is trained for 200 epochs
with Adam on MSE loss.

Hidden size, depth, dropout and weight decay were chosen from a small grid
**inside each training fold** (nested), so the test scores below were not used
for tuning.

## Results

### Grouped 5-fold cross-validation (estimating postings at known companies)

Folds are split by (company, title), so the same job never appears in both
training and test. This matches how the model is used.

| Model | Mean abs. error | Median % error | Within 15% | R² |
|---|---|---|---|---|
| Overall median | $52.5k | 20.0% | 33% | −0.01 |
| Company median | $42.2k | 17.9% | 43% | 0.28 |
| Company × seniority median | $37.1k | 15.8% | 49% | 0.42 |
| Ridge regression | $24.0k | 8.8% | 70% | 0.74 |
| **MLP** | **$22.0k** | **7.3%** | **73%** | **0.76** |

The MLP cuts the error of the strongest simple baseline (company × seniority
median) by about 40% and slightly beats ridge regression on the same features.

Median error by company (MLP, out of fold):

| Company | Jobs | Median salary | Median % error |
|---|---|---|---|
| Palantir | 139 | $150k | 3.8% |
| Cloudflare | 164 | $230k | 6.4% |
| Figma | 83 | $233k | 6.6% |
| IMC Trading | 38 | $200k | 6.7% |
| Field AI | 64 | $163k | 7.4% |
| Zoox | 205 | $225k | 8.0% |
| DoorDash | 287 | $161k | 8.2% |
| Lila Sciences | 93 | $224k | 9.5% |
| Addepar | 43 | $146k | 10.9% |

### Leave-one-company-out (a company the model has never seen)

| Model | Mean abs. error | Median % error | R² |
|---|---|---|---|
| Overall median | $57.5k | 23.2% | −0.17 |
| Ridge regression | $45.5k | 18.0% | 0.18 |
| MLP | $46.1k | 18.3% | 0.14 |

Pay depends heavily on the employer, and the model can't learn a new employer's
pay level from its titles alone. **So the model only estimates for companies with
at least 20 stated salaries in training**, and leaves the rest blank.

## What the model produces (2026-11-19 run)

| `salary_status` | Postings | Meaning |
|---|---|---|
| `stated` | 1,182 | The posting states its pay |
| `estimated` | 446 | Model estimate with an 80% range |
| `no_estimate_unsupported_company` | 1,603 | 1,555 GitHub-list postings at companies with no pay data, plus 48 TRI postings (TRI states almost no salaries) |
| `no_estimate_outside_us` | 729 | Non-US job; a US pay model doesn't apply |
| `no_estimate_unknown_location` | 95 | Location gives no country |

Estimates by company: Cloudflare 117 (mostly Austin, where Texas doesn't require
pay ranges), DoorDash 126, Palantir 47, Zoox 47, Field AI 32, IMC 28, Lila 28,
Figma 13, Addepar 8. Median estimate: $161k.

**80% range:** `predicted_low` / `predicted_high` are the estimate scaled by the
10th and 90th percentiles of the cross-validated errors, about −18% / +18%. By
construction, 8 in 10 cross-validated predictions fell inside that range.

## Limitations

- Estimates are only as good as the companies' stated ranges, which are wide
  (often ±15–25% around the midpoint). The model predicts the midpoint.
- Internships are thin: only 8 state an annual figure (hourly pay is excluded), so
  intern estimates lean on the company and title more than on intern examples.
- One snapshot of 10 companies. Accuracy for a company depends on how many of
  its postings state pay.
- Seniority comes from title keywords; an unusual title falls into `mid`.

## Reproducing

```bash
uv sync --group ml
uv run python -m ml.salary.train      # ~1 minute on a laptop CPU
uv run python -m ml.salary.predict
uv run pytest tests/unit/test_salary_features.py tests/unit/test_salary_model.py
```

Training writes `data/models/salary/` (`featurizer.joblib`, `mlp.pt`,
`model_card.json`, `evaluation.json`). All randomness is seeded.
