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

## What R² = 0.76 means in dollars, and how much single words matter

Run with `python -m ml.salary.analysis` (about 5 minutes). It uses the same 1,116
jobs and the same grouped 5-fold split as training, with the final MLP config
fixed (no nested tuning), so its MLP numbers differ from the table above in the
third decimal. Intervals are 95% bootstrap intervals over (company, title)
groups (2,000 resamples). Groups are resampled rather than rows, because one job
posted in five cities would otherwise count as five pieces of evidence.

### R² in dollars

Stated salaries have a median of $193,750 and a standard deviation of $67,500
(10th–90th percentile: $121k–$280k).

| Model | R² [95% CI] | RMSE | MAE | Median miss | Within 10% / 15% / 20% |
|---|---|---|---|---|---|
| Company + level median | 0.42 [0.39, 0.45] | $51,400 | $37,100 | 15.8% | – |
| Ridge | 0.74 [0.71, 0.78] | $34,200 | $24,000 | 8.8% | – |
| MLP | 0.76 [0.72, 0.80] | $33,100 | $21,900 | 7.4% ($14,500) | 60% / 73% / 82% |
| MLP + description | 0.79 [0.75, 0.82] | $31,000 | $20,600 | 7.2% ($13,400) | 61% / 75% / 85% |

Ways to read R² = 0.76:

- If you guess every job pays the average, you are off by about $67,500 (one
  standard deviation). The MLP is off by $33,100 (RMSE), about half as much.
  In general RMSE = SD × √(1 − R²), and √(1 − 0.76) ≈ 0.49.
- The typical miss is smaller than RMSE suggests, because a few big misses
  inflate RMSE. Half of the predictions are within $14,500 (7.4%) of the stated
  midpoint, and 73% are within 15%. For a $190k job, that is roughly ±$14k.
  Most company pay bands are ±15–25% wide, so this is usually inside the band.
- The jump from 0.42 to 0.76 is what the title words add on top of "which
  company, which level". Most of the variance a simple lookup can't explain,
  the title can.

The error isn't the same at every pay level. The model pulls toward the middle:
it overestimates cheap jobs and underestimates expensive ones.

| Pay quartile (stated) | Jobs | Median miss | Average bias |
|---|---|---|---|
| $68k – $154k | 274 | $12,700 (10.2%) | +15.9% (too high) |
| $154k – $194k | 284 | $10,600 (6.1%) | +2.9% |
| $194k – $239k | 266 | $12,900 (6.0%) | −0.9% |
| $239k – $516k | 292 | $20,800 (7.8%) | −6.5% (too low) |

**Is the MLP really better than Ridge?** Paired on the same bootstrap samples, the
MLP's R² is higher by 0.016 [−0.004, +0.037], which includes zero. Its MAE is
lower by $1,100–$2,900 and its median miss by 0.7–2.3 points, and both of those
intervals exclude zero. So the MLP is reliably a bit closer on typical jobs, but
it doesn't explain clearly more variance.

### Adding the job description

The production model reads only the title. A second version also reads the
description, as TF-IDF over 6,424 words. Before training, every sentence or line
that mentions pay is removed: "salary", "compensation", "$", "USD", "bonus",
"equity", and so on. Then any leftover amount like "180,000" or "150k" is
scrubbed, and the script stops if anything pay-like survives. 93% of the
description text is kept.

The description helps, but not much. R² goes up by 0.031 [+0.017, +0.044] and MAE
drops by $700–$2,000. The median miss doesn't move in a way we can distinguish
from zero. Most of what the description says about pay, the title, company and
level already say.

### Word tests: change one word, see how the estimate moves

Each model is fit on all 1,116 jobs. Then, for each word, we add it to every
title (or description) that lacks it, or remove it from every one that has it,
and compare the new prediction with the old one. MLP numbers are averaged over 3
training seeds. The seed-to-seed spread of the average effect is at most 0.9
points, so differences of about a point are noise.

These numbers describe the model, not the job market. "Adding PhD raises the
estimate 7%" means the model learned that PhD-mentioning jobs pay more at the
same company and title. It does not mean that writing "PhD" into a posting
raises its pay.

**Title words** (MLP, title-only model, mean change in predicted salary):

| Word | Titles with it | Add | Remove | Add, level held fixed |
|---|---|---|---|---|
| principal | 38 | +24.7% | −22.4% | +1.0% |
| staff | 105 | +21.8% | −16.1% | −0.4% |
| machine learning | 39 | +8.1% | −7.4% | (same) |
| senior | 317 | +6.9% | −8.9% | +1.1% |
| manager | 262 | +4.7% | −11.1% | −0.3% |
| research | 26 | +3.5% | −6.9% | (same) |
| data | 57 | +1.8% | +0.1% | (same) |
| ai | 69 | +0.9% | +0.6% | (same) |
| intern | 8 | −12.0% | +9.0% | −1.3% |
| RAG, LLM | 0 | 0 | – | – |

At a $194k job, "Staff" is worth about +$42k to the model and "Senior" about
+$13k. Almost all of that comes through the level feature: if level is held fixed,
the seniority words barely matter. "Machine learning" is the one topic word in
titles with a clear effect (+8%, about $16k).

**RAG and LLM never appear in a training title**, so the title-only model can't
react to them at all: adding "RAG" to a title changes the estimate by exactly $0.
That's why the description model is needed to ask the question at all.

**Description words.** Two description versions were tested:

1. *Full text (TF-IDF).* Adding or removing any of the words below changes the
   estimate by at most 0.3%. TF-IDF divides by document length, and descriptions
   are long (median ~7,900 characters), so one word among hundreds carries almost
   no weight. This model's accuracy gain comes from the overall mix of words, not
   from single skills.
2. *Skill flags.* The title-only features plus one 0/1 flag per word: "does the
   description mention RAG?" A flag doesn't shrink with length, so this is the
   direct with/without test. On accuracy it ties the title-only model (R² 0.755).

| Word in description | Jobs | Data: raw gap | Data: gap within company + level | MLP: add | MLP: remove | Ridge: add |
|---|---|---|---|---|---|---|
| PhD | 114 | +19.0% | +16.7% | +6.7% | −4.6% | +6.9% |
| Rust | 56 | +13.2% | +3.2% | +3.9% | −2.0% | −0.2% |
| Spark | 47 | −15.1% | +12.4% | +3.4% | −1.7% | +4.0% |
| LLM | 122 | +20.2% | +6.2% | +3.3% | −1.6% | +1.8% |
| Kubernetes | 98 | −1.3% | +5.7% | +2.9% | −0.9% | +0.9% |
| quota | 43 | +36.7% | +20.1% | +2.7% | −3.0% | +7.6% |
| machine learning | 247 | +25.9% | +7.3% | +2.2% | −1.9% | +2.4% |
| C++ | 192 | +1.4% | +10.3% | +2.2% | −1.5% | +2.7% |
| PyTorch | 39 | +24.2% | +15.6% | +1.5% | −1.8% | −0.1% |
| Python | 379 | −2.7% | +6.8% | +0.4% | +0.0% | +0.7% |
| **RAG** | **26** | **+36.4%** | **+7.5%** | **+0.3%** | **−0.2%** | **−2.3%** |
| SQL | 190 | −18.1% | −5.6% | −2.8% | +3.6% | −3.9% |

The two "Data" columns are plain comparisons before any model. The first is the
median pay of jobs that mention the word vs jobs that don't. The second is the
same comparison after subtracting each company-and-level average.

What this says:

- **RAG: about $0.** Jobs that mention RAG pay 36% more on paper, but mostly
  because they sit at high-paying companies and senior levels. Within the same
  company and level the gap is 7.5%, and once the model also knows the title, RAG
  adds +0.3% for the MLP (about $500 on a $194k job) and −2.3% for Ridge. With only
  26 jobs, the model has too little evidence to give RAG its own premium.
- **PhD is the clearest premium**, at +5–7% (about $10–13k at the median),
  and the MLP and Ridge agree. It also shows up in the raw data (+17% within
  company and level).
- **SQL goes the other way.** Mentioning it lowers the estimate by about 3%. SQL
  shows up more in analyst and business-facing roles, which pay less than ML or
  infrastructure roles at the same level.
- **Words that look valuable in the raw data mostly shrink once company, level
  and title are known.** PyTorch is +24% raw but +1.5% in the model; quota is +37%
  raw but +3% in the MLP. The raw gaps are mostly about who posts the job, not
  about the skill.
- Ridge and the MLP disagree on a few words (Rust, PyTorch, RAG). Effects under
  about 3% should be read as "the model has no firm opinion".

Outputs go to `data/models/salary/analysis/`: `results.json` (everything),
`model_comparison.csv`, `title_words.csv` and `description_words.csv`. The CSVs
also have the median and 10th/90th percentile change per word, and the
level-fixed versions.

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
uv run python -m ml.salary.analysis   # R² in dollars + word tests, ~5 minutes
uv run pytest tests/unit/test_salary_features.py tests/unit/test_salary_model.py \
  tests/unit/test_salary_wordtests.py
```

Training writes `data/models/salary/` (`featurizer.joblib`, `mlp.pt`,
`model_card.json`, `evaluation.json`). All randomness is seeded.
