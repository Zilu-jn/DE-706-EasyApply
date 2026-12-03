"""EasyApply dashboard.

    uv sync --group app
    uv run streamlit run app/dashboard.py

Reads the PostgreSQL views when the database is up and loaded, otherwise the files
under DATA_DIR. See app/README.md.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import altair as alt
import polars as pl
import streamlit as st

# `streamlit run app/dashboard.py` puts app/ on sys.path, not the repo root.
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import data  # noqa: E402

st.set_page_config(page_title="EasyApply", page_icon="📋", layout="wide")

ACCENT = "#2563eb"
STATUS_COLORS = {
    "healthy": "#16a34a",
    "stale": "#d97706",
    "incomplete": "#dc2626",
    "load_failed": "#dc2626",
    "loading": "#2563eb",
    "never_collected": "#6b7280",
}
SPONSOR_COLORS = {
    "No sponsorship": "#dc2626",
    "Sponsors visas": "#16a34a",
    "Mentioned (unclear)": "#d97706",
    "Not mentioned": "#9ca3af",
}


# --------------------------------------------------------------------------------------
# Cached loaders
# --------------------------------------------------------------------------------------


@st.cache_data(ttl=60, show_spinner=False)
def get_backend(data_dir: str, force: str | None) -> data.Backend:
    return data.detect_backend(Path(data_dir), force)


@st.cache_data(ttl=300, show_spinner="Loading opportunities…")
def get_opportunities(backend: data.Backend, run_id: str | None) -> pl.DataFrame:
    opps = data.load_opportunities(backend, run_id)
    salary = data.load_salary(backend.data_dir, run_id if not backend.is_postgres else None)
    evidence = get_evidence(backend, run_id)
    return data.enrich(opps, salary, evidence)


@st.cache_data(ttl=300, show_spinner="Reading skill and sponsorship evidence…")
def get_evidence(backend: data.Backend, run_id: str | None) -> pl.DataFrame | None:
    return data.load_evidence(backend, run_id)


@st.cache_data(ttl=300, show_spinner=False)
def get_runs(backend: data.Backend) -> pl.DataFrame:
    return data.load_runs(backend)


@st.cache_data(ttl=300, show_spinner=False)
def get_health(backend: data.Backend) -> pl.DataFrame:
    return data.load_source_health(backend)


@st.cache_data(ttl=300, show_spinner=False)
def get_reviews(backend: data.Backend, run_id: str | None) -> pl.DataFrame | None:
    return data.load_review_candidates(backend, run_id)


@st.cache_data(ttl=300, show_spinner=False)
def get_changes(backend: data.Backend) -> pl.DataFrame | None:
    return data.load_changes(backend)


@st.cache_data(ttl=300, show_spinner=False)
def get_model_report(data_dir: Path) -> dict:
    return data.load_model_report(data_dir)


def refresh() -> None:
    st.cache_data.clear()


# --------------------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------------------


def money(x: float | None) -> str:
    return "—" if x is None else f"${x:,.0f}"


def ago(ts: datetime | None) -> str:
    if ts is None:
        return "—"
    delta = datetime.now(UTC) - ts
    if delta < timedelta(hours=1):
        return f"{int(delta.total_seconds() // 60)} min ago"
    if delta < timedelta(days=2):
        return f"{delta.total_seconds() / 3600:.0f} h ago"
    return f"{delta.days} days ago"


def bar(
    df: pl.DataFrame,
    x: str,
    y: str,
    *,
    title: str = "",
    color: str | None = None,
    sort: str = "-x",
    height: int | None = None,
    x_format: str | None = None,
) -> alt.Chart:
    enc_x = alt.X(x, title=None, axis=alt.Axis(format=x_format) if x_format else alt.Axis())
    chart = alt.Chart(df.to_pandas(), title=title).mark_bar(color=None if color else ACCENT)
    chart = chart.encode(
        x=enc_x,
        y=alt.Y(y, sort=sort, title=None),
        tooltip=list(df.columns),
    )
    if color:
        chart = chart.encode(color=alt.Color(color, legend=alt.Legend(orient="bottom")))
    return chart.properties(height=height or max(180, 24 * df.height))


def empty(msg: str) -> None:
    st.info(msg, icon="ℹ️")


OPP_TABLE_CONFIG = {
    "company": st.column_config.TextColumn("Company"),
    "title": st.column_config.TextColumn("Title", width="large"),
    "location": st.column_config.TextColumn("Location", width="medium"),
    "level": st.column_config.TextColumn("Level", width="small"),
    "salary_k": st.column_config.NumberColumn(
        "Pay", format="$%dk", width="small", help="Stated midpoint, else model estimate"
    ),
    "pay_basis": st.column_config.TextColumn("Pay basis", width="small"),
    "sponsorship": st.column_config.TextColumn("Sponsorship"),
    "skills": st.column_config.ListColumn("Skills mentioned"),
    "sources": st.column_config.ListColumn("Sources"),
    "first_seen_at": st.column_config.DatetimeColumn("First seen", format="MMM D, YYYY"),
    "apply_url": st.column_config.LinkColumn("Apply", display_text="Open ↗"),
}


# --------------------------------------------------------------------------------------
# Sidebar (shared by every page)
# --------------------------------------------------------------------------------------


def sidebar() -> tuple[data.Backend, str | None, str]:
    with st.sidebar:
        st.markdown("### 📋 EasyApply")
        st.caption("Data-role openings, deduplicated across ATS boards and GitHub lists.")
        data_dir = st.text_input(
            "Data directory",
            str(data.default_data_dir()),
            help="DATA_DIR; holds staging/, processed/ and models/.",
        )
        force = st.session_state.get("force_files")
        backend = get_backend(data_dir, "files" if force else None)

        if backend.is_postgres:
            st.success(f"**Live:** {backend.reason}", icon="🟢")
        else:
            st.info(
                f"**Reading local files** in `{backend.data_dir}/`  \n{backend.reason}", icon="🗂️"
            )
        st.toggle("Read files even if PostgreSQL is up", key="force_files")

        run_id = None
        if not backend.is_postgres:
            runs = data.processed_runs(backend.data_dir)
            if runs:
                run_id = st.selectbox("Processed run", runs[::-1], help="Newest first")
        if st.button("↻ Refresh data", width="stretch"):
            refresh()
            st.rerun()

        student = ""
        if backend.is_postgres:
            st.divider()
            student = st.text_input(
                "Your student key",
                key="student_key",
                placeholder="e.g. netid",
                help="Saves and tracks your decisions in PostgreSQL.",
            )
    return backend, run_id, student


# --------------------------------------------------------------------------------------
# Pages
# --------------------------------------------------------------------------------------


def page_overview() -> None:
    backend, run_id, _ = CTX
    opps = get_opportunities(backend, run_id)
    st.title("Overview")
    if opps.is_empty():
        empty(
            "No opportunities yet. Run the pipeline: `uv run python -m ingestion.run` then "
            "`uv run python -m transform.run` (or trigger the Airflow DAG)."
        )
        return

    target = opps.filter(pl.col("is_target_role"))
    week_ago = datetime.now(UTC) - timedelta(days=7)
    new = target.filter(pl.col("first_seen_at") >= week_ago)
    salaries = target["best_salary"].drop_nulls()

    c = st.columns(6)
    c[0].metric(
        "Data-role openings", f"{target.height:,}", help="Titles matching data-role keywords"
    )
    c[1].metric("All openings", f"{opps.height:,}")
    c[2].metric("Companies", f"{target['company'].n_unique():,}")
    c[3].metric("New this week", f"{new.height:,}")
    c[4].metric("Found on 2+ sources", f"{opps.filter(pl.col('source_count') > 1).height:,}")
    c[5].metric("Median data-role pay", money(salaries.median() if len(salaries) else None))
    st.caption(f"Last refreshed {ago(opps['last_seen_at'].max())} · backend: {backend.mode}")

    left, right = st.columns([3, 2])
    with left:
        by_company = (
            target.group_by("company").len("openings").sort("openings", descending=True).head(20)
        )
        st.altair_chart(
            bar(
                by_company,
                "openings:Q",
                "company:N",
                title="Data-role openings by company (top 20)",
            ),
            width="stretch",
        )
    with right:
        by_source = (
            opps.explode("sources")
            .group_by("sources")
            .agg(pl.len().alias("openings"))
            .rename({"sources": "source"})
        )
        st.altair_chart(
            bar(by_source, "openings:Q", "source:N", title="Openings by source"), width="stretch"
        )
        if target["sponsorship"].drop_nulls().len():
            spons = target.group_by("sponsorship").len("openings")
            chart = (
                alt.Chart(spons.to_pandas(), title="Visa sponsorship (data roles)")
                .mark_arc(innerRadius=55)
                .encode(
                    theta="openings:Q",
                    color=alt.Color(
                        "sponsorship:N",
                        scale=alt.Scale(
                            domain=list(SPONSOR_COLORS), range=list(SPONSOR_COLORS.values())
                        ),
                        legend=alt.Legend(orient="bottom", columns=2),
                    ),
                    tooltip=["sponsorship", "openings"],
                )
                .properties(height=260)
            )
            st.altair_chart(chart, width="stretch")

    by_day = (
        target.with_columns(pl.col("first_seen_at").dt.date().alias("day"))
        .group_by("day")
        .len("new_openings")
        .sort("day")
    )
    if by_day.height > 1:
        st.altair_chart(
            alt.Chart(by_day.to_pandas(), title="New data-role openings by first-seen date")
            .mark_bar(color=ACCENT)
            .encode(
                x=alt.X("day:T", title=None),
                y=alt.Y("new_openings:Q", title=None),
                tooltip=["day:T", "new_openings"],
            )
            .properties(height=220),
            width="stretch",
        )
    else:
        st.caption("The first-seen timeline appears once more than one run has been collected.")

    health = get_health(backend)
    if "health_status" in health.columns and health.height:
        bad = health.filter(pl.col("health_status") != "healthy")
        stale_only = bad.height and bad["health_status"].eq("stale").all()
        if stale_only and bad.height == health.height:
            newest = health["last_success_at"].max()
            st.info(
                f"Data is from {newest:%b %d} ({ago(newest)}): every feed is older than 24 h. "
                "Collect fresh postings with `uv run python -m ingestion.run` and "
                "`uv run python -m transform.run`, or turn on the Airflow DAG to refresh daily.",
                icon="🕒",
            )
        elif bad.height:
            st.warning(
                f"{bad.height} of {health.height} source feeds need attention: "
                + ", ".join(
                    f"{r['display_name']} ({r['health_status']})" for r in bad.iter_rows(named=True)
                )
                + ". See **Pipeline health**.",
                icon="⚠️",
            )
        else:
            st.success(f"All {health.height} source feeds healthy.", icon="✅")


def page_jobs() -> None:
    backend, run_id, student = CTX
    opps = get_opportunities(backend, run_id)
    st.title("Find jobs")
    if opps.is_empty():
        empty("No opportunities loaded yet.")
        return

    with st.container(border=True):
        r1 = st.columns([3, 2, 2])
        query = r1[0].text_input(
            "Search title, company or description",
            placeholder="e.g. machine learning, analytics, spark",
        )
        companies = r1[1].multiselect("Company", sorted(opps["company"].drop_nulls().unique()))
        location = r1[2].text_input("Location contains", placeholder="e.g. New York, Remote")

        r2 = st.columns([2, 2, 2, 2, 2])
        levels = r2[0].multiselect(
            "Level",
            [
                x
                for x in ["intern", "entry", "mid", "senior", "staff+"]
                if x in set(opps["level"].drop_nulls().to_list())
            ],
        )
        sponsorship = r2[1].multiselect(
            "Sponsorship",
            [
                s
                for s in data.SPONSORSHIP_ORDER
                if s in set(opps["sponsorship"].drop_nulls().to_list())
            ],
        )
        skills_all = sorted(set(opps["skills"].explode().drop_nulls().to_list()))
        skills = r2[2].multiselect("Mentions skills (all of)", skills_all)
        new_within = r2[3].selectbox(
            "First seen", ["Any time", "Last 24 h", "Last 7 days", "Last 30 days"]
        )
        min_pay = r2[4].number_input(
            "Min salary ($k)", min_value=0, max_value=600, value=0, step=10
        )

        r3 = st.columns(4)
        target_only = r3[0].toggle("Data roles only", value=True)
        with_pay = r3[1].toggle("Has salary info")
        multi = r3[2].toggle("Found on 2+ sources")
        hide_dismissed = r3[3].toggle("Hide my dismissed", value=True, disabled=not student)

    df = opps
    if target_only:
        df = df.filter(pl.col("is_target_role"))
    if query:
        q = query.lower()
        df = df.filter(
            pl.concat_str(
                ["title", "company", "description_text"], separator=" ", ignore_nulls=True
            )
            .str.to_lowercase()
            .str.contains(q, literal=True)
        )
    if companies:
        df = df.filter(pl.col("company").is_in(companies))
    if location:
        df = df.filter(
            pl.col("location").str.to_lowercase().str.contains(location.lower(), literal=True)
        )
    if levels:
        df = df.filter(pl.col("level").is_in(levels))
    if sponsorship:
        df = df.filter(pl.col("sponsorship").is_in(sponsorship))
    for s in skills:
        df = df.filter(pl.col("skills").list.contains(s))
    days = {"Last 24 h": 1, "Last 7 days": 7, "Last 30 days": 30}.get(new_within)
    if days:
        df = df.filter(pl.col("first_seen_at") >= datetime.now(UTC) - timedelta(days=days))
    if with_pay:
        df = df.filter(pl.col("best_salary").is_not_null())
    if min_pay:
        df = df.filter(pl.col("best_salary") >= min_pay * 1000)
    if multi:
        df = df.filter(pl.col("source_count") > 1)
    if student and hide_dismissed and backend.is_postgres:
        try:
            dismissed = data.load_decisions(student).filter(pl.col("decision") == "dismissed")
            df = df.filter(~pl.col("opportunity_key").is_in(dismissed["opportunity_key"]))
        except Exception as exc:  # noqa: BLE001
            st.caption(f"Could not read your decisions: {exc}")

    df = df.sort(["first_seen_at", "company", "title"], descending=[True, False, False])
    st.caption(f"**{df.height:,}** matching openings · click a row for details")
    shown = df.select(
        "company",
        "title",
        "location",
        "level",
        (pl.col("best_salary") / 1000).round(0).alias("salary_k"),
        pl.col("salary_status")
        .replace_strict({"stated": "stated", "estimated": "estimate"}, default=None)
        .alias("pay_basis"),
        "sponsorship",
        "skills",
        "sources",
        "first_seen_at",
        "apply_url",
    )
    event = st.dataframe(
        shown,
        hide_index=True,
        width="stretch",
        height=420,
        column_config=OPP_TABLE_CONFIG,
        on_select="rerun",
        selection_mode="single-row",
        key="jobs_table",
    )
    st.download_button(
        "Download these results (CSV)",
        shown.with_columns(
            pl.col("skills").list.join(", "), pl.col("sources").list.join(", ")
        ).write_csv(),
        file_name="easyapply_jobs.csv",
        mime="text/csv",
    )

    rows = event.selection.rows if event and event.selection else []
    if rows:
        job_detail(df.row(rows[0], named=True), backend, student)


def job_detail(job: dict, backend: data.Backend, student: str) -> None:
    st.divider()
    head, actions = st.columns([3, 1])
    with head:
        st.subheader(job["title"])
        st.markdown(f"**{job['company']}** · {job['location'] or 'Location not given'}")
        st.caption(
            f"Sources: {', '.join(job['sources'] or [])} · first seen {ago(job['first_seen_at'])}"
            f" · last seen {ago(job['last_seen_at'])} · id `{job['opportunity_id']}`"
        )
    with actions:
        if job["apply_url"]:
            st.link_button("Apply ↗", job["apply_url"], type="primary", width="stretch")

    c = st.columns(3)
    status = job.get("salary_status")
    if status == "stated":
        c[0].metric("Stated salary (midpoint)", money(job.get("stated_salary")))
        if job.get("predicted_salary"):
            c[0].caption(f"Model would have predicted {money(job['predicted_salary'])}")
    elif status == "estimated":
        c[0].metric(
            "Estimated salary",
            money(job.get("predicted_salary")),
            help="MLP estimate; the range is an 80% interval",
        )
        c[0].caption(
            f"80% range {money(job.get('predicted_low'))} – {money(job.get('predicted_high'))}"
        )
    else:
        c[0].metric("Salary", "—")
        if status:
            c[0].caption(status.replace("no_estimate_", "No estimate: ").replace("_", " "))
    c[1].metric("Level", job.get("level") or "—")
    c[2].metric("Visa sponsorship", job.get("sponsorship") or "—")

    evidence = get_evidence(backend, None if backend.is_postgres else CTX[1])
    if evidence is not None:
        ev = evidence.filter(pl.col("opportunity_key") == job["opportunity_key"])
        if job.get("skills"):
            st.markdown("**Skills mentioned:** " + " ".join(f"`{s}`" for s in job["skills"]))
        sp = ev.filter(pl.col("attribute") == "sponsorship")
        if sp.height:
            with st.expander(f"Sponsorship evidence ({sp.height})", expanded=True):
                for r in sp.iter_rows(named=True):
                    st.markdown(f"- *{r['value'].replace('_', ' ')}* — “{r['excerpt'].strip()}”")
    if job.get("description_text"):
        with st.expander("Full description"):
            st.write(job["description_text"])

    if backend.is_postgres:
        with st.form(f"decide_{job['opportunity_key']}", border=True):
            st.markdown("**Track this opening**")
            f = st.columns([1, 3])
            decision = f[0].selectbox("Decision", data.DECISIONS)
            notes = f[1].text_input("Notes", placeholder="optional")
            if st.form_submit_button("Save", disabled=not student):
                try:
                    data.save_decision(student, job["opportunity_key"], decision, notes)
                    st.toast(f"Saved as {decision}", icon="✅")
                except Exception as exc:  # noqa: BLE001
                    st.error(f"Could not save: {exc}")
            if not student:
                st.caption("Enter your student key in the sidebar to save decisions.")


def page_salaries() -> None:
    backend, run_id, _ = CTX
    opps = get_opportunities(backend, run_id)
    report = get_model_report(backend.data_dir)
    st.title("Salaries")
    if opps["salary_status"].drop_nulls().is_empty():
        empty(
            "No salary estimates found. Train and score the model:\n\n"
            "`uv sync --group ml` → `uv run python -m ml.salary.train` → "
            "`uv run python -m ml.salary.predict`"
        )
        return

    target_only = st.toggle("Data roles only", value=True, key="sal_target")
    df = opps.filter(pl.col("is_target_role")) if target_only else opps
    stated = df.filter(pl.col("salary_status") == "stated")
    est = df.filter(pl.col("salary_status") == "estimated")

    c = st.columns(4)
    c[0].metric("Openings stating pay", f"{stated.height:,}")
    c[1].metric("Openings with a model estimate", f"{est.height:,}")
    c[2].metric("Median stated", money(stated["stated_salary"].median()))
    c[3].metric("Median estimated", money(est["predicted_salary"].median()))
    run = df["salary_run_id"].drop_nulls().first() if "salary_run_id" in df.columns else None
    st.caption(f"Estimates from `data/processed/{run}/salary_estimates.parquet`.")

    left, right = st.columns([3, 2])
    with left:
        pay = (
            df.filter(pl.col("best_salary").is_not_null())
            .with_columns(
                pl.when(pl.col("salary_status") == "stated")
                .then(pl.lit("stated"))
                .otherwise(pl.lit("estimated"))
                .alias("kind")
            )
            .select("company", "best_salary", "kind")
        )
        order = (
            pay.group_by("company")
            .agg(pl.col("best_salary").median())
            .sort("best_salary", descending=True)["company"]
            .to_list()
        )
        st.altair_chart(
            alt.Chart(pay.to_pandas(), title="Pay by company (stated and estimated)")
            .mark_boxplot(extent="min-max", size=14)
            .encode(
                y=alt.Y("company:N", sort=order, title=None),
                x=alt.X("best_salary:Q", title="Annual USD", axis=alt.Axis(format="$,.0f")),
                color=alt.Color(
                    "kind:N",
                    scale=alt.Scale(domain=["stated", "estimated"], range=[ACCENT, "#f59e0b"]),
                    legend=alt.Legend(orient="bottom"),
                ),
                yOffset="kind:N",
            )
            .properties(height=max(240, 40 * len(order))),
            width="stretch",
        )
    with right:
        status = df.group_by("salary_status").len("openings").drop_nulls()
        st.altair_chart(
            bar(status, "openings:Q", "salary_status:N", title="Salary coverage"), width="stretch"
        )
        by_level = (
            df.filter(pl.col("best_salary").is_not_null() & pl.col("level").is_not_null())
            .group_by("level")
            .agg(pl.col("best_salary").median().alias("median_pay"), pl.len().alias("n"))
        )
        st.altair_chart(
            bar(
                by_level,
                "median_pay:Q",
                "level:N",
                title="Median pay by level",
                sort=["intern", "entry", "mid", "senior", "staff+"],
                x_format="$,.0f",
            ),
            width="stretch",
        )

    st.subheader("How good are the estimates?")
    ev = report.get("evaluation")
    if not ev:
        empty("No `data/models/salary/evaluation.json` yet (run `python -m ml.salary.train`).")
        return
    rows = []
    for split, label in [
        ("grouped_5fold", "Known company (grouped 5-fold)"),
        ("leave_one_company_out", "Unseen company (leave-one-company-out)"),
    ]:
        for method, m in (ev.get(split) or {}).items():
            rows.append({"evaluation": label, "method": method, **m})
    if rows:
        table = pl.from_dicts(rows)
        st.dataframe(
            table,
            hide_index=True,
            width="stretch",
            column_config={
                "mae_usd": st.column_config.NumberColumn("MAE", format="dollar"),
                "median_abs_pct_error": st.column_config.NumberColumn(
                    "Median % error", format="%.1f%%"
                ),
                "within_15pct": st.column_config.NumberColumn("Within 15%", format="%.1f%%"),
                "r2": st.column_config.NumberColumn("R²", format="%.3f"),
            },
        )
    st.caption(
        f"Trained on {ev.get('n_training_rows', '?')} postings with a stated salary from run "
        f"`{ev.get('run_id', '?')}`. Baselines (medians, ridge) are shown for comparison; the "
        "dashboard uses the MLP. Estimates are only made for US postings at companies with "
        "20+ stated salaries."
    )


def page_skills() -> None:
    backend, run_id, _ = CTX
    opps = get_opportunities(backend, run_id)
    evidence = get_evidence(backend, run_id)
    st.title("Skills & sponsorship")
    if evidence is None:
        empty(
            "Skill and sponsorship evidence comes from `sql/evidence.py` (storage branch). "
            "It appears here once that module is on this branch."
        )
        return
    target = opps.filter(pl.col("is_target_role"))
    n = max(target.height, 1)

    skill_counts = (
        target.explode("skills")
        .drop_nulls("skills")
        .group_by("skills")
        .len("openings")
        .with_columns((pl.col("openings") / n).alias("share"))
        .rename({"skills": "skill"})
        .sort("openings", descending=True)
    )
    left, right = st.columns(2)
    with left:
        st.altair_chart(
            bar(
                skill_counts,
                "share:Q",
                "skill:N",
                title=f"Share of {n:,} data-role openings mentioning each skill",
                x_format="%",
            ),
            width="stretch",
        )
    with right:
        sp = (
            target.group_by("company", "sponsorship")
            .len("openings")
            .with_columns(
                (pl.col("openings") / pl.col("openings").sum().over("company")).alias("share")
            )
        )
        st.altair_chart(
            alt.Chart(sp.to_pandas(), title="Sponsorship language by company")
            .mark_bar()
            .encode(
                y=alt.Y("company:N", title=None, sort="ascending"),
                x=alt.X("share:Q", stack="normalize", axis=alt.Axis(format="%"), title=None),
                color=alt.Color(
                    "sponsorship:N",
                    scale=alt.Scale(
                        domain=list(SPONSOR_COLORS), range=list(SPONSOR_COLORS.values())
                    ),
                    legend=alt.Legend(orient="bottom", columns=2),
                ),
                order=alt.Order("sponsorship:N"),
                tooltip=[
                    "company",
                    "sponsorship",
                    "openings",
                    alt.Tooltip("share:Q", format=".0%"),
                ],
            )
            .properties(height=max(240, 22 * target["company"].n_unique())),
            width="stretch",
        )

    heat = (
        target.explode("skills")
        .drop_nulls("skills")
        .group_by("company", "skills")
        .len("openings")
        .join(target.group_by("company").len("total"), on="company")
        .with_columns((pl.col("openings") / pl.col("total")).alias("share"))
        .rename({"skills": "skill"})
    )
    if heat.height:
        st.altair_chart(
            alt.Chart(heat.to_pandas(), title="Which companies ask for which skills")
            .mark_rect()
            .encode(
                x=alt.X("skill:N", title=None, sort=skill_counts["skill"].to_list()),
                y=alt.Y("company:N", title=None),
                color=alt.Color(
                    "share:Q",
                    scale=alt.Scale(scheme="blues"),
                    legend=alt.Legend(format="%", title="share"),
                ),
                tooltip=["company", "skill", "openings", alt.Tooltip("share:Q", format=".0%")],
            )
            .properties(height=max(240, 22 * heat["company"].n_unique())),
            width="stretch",
        )

    st.subheader("Read the evidence")
    st.caption(
        "Every label is backed by a literal excerpt from the posting (rules in "
        "`sql/evidence.py`). A skill mention is not necessarily a requirement."
    )
    c = st.columns(2)
    attribute = c[0].selectbox("Attribute", ["sponsorship", "skill"])
    values = sorted(evidence.filter(pl.col("attribute") == attribute)["value"].unique())
    value = c[1].selectbox("Value", values)
    sample = (
        evidence.filter((pl.col("attribute") == attribute) & (pl.col("value") == value))
        .join(opps.select("opportunity_key", "company", "title"), on="opportunity_key")
        .select("company", "title", "excerpt")
        .head(200)
    )
    st.dataframe(
        sample,
        hide_index=True,
        width="stretch",
        column_config={"excerpt": st.column_config.TextColumn("Excerpt", width="large")},
    )


def page_tracker() -> None:
    backend, run_id, student = CTX
    st.title("My tracker")
    if not backend.is_postgres:
        empty(
            "Saving and tracking decisions needs PostgreSQL. Start it with "
            "`docker compose up -d postgres`, then `uv run python -m sql.run init` and load a "
            "run (see app/README.md)."
        )
        return
    if not student:
        empty("Enter your student key in the sidebar, then save openings from **Find jobs**.")
        return
    decisions = data.load_decisions(student)
    if decisions.is_empty():
        empty("Nothing tracked yet. Open **Find jobs**, click a row and save it.")
        return

    c = st.columns(5)
    for i, d in enumerate(data.DECISIONS):
        c[i].metric(d.title(), decisions.filter(pl.col("decision") == d).height)
    changed = decisions.filter(pl.col("changed_since_review") & (pl.col("decision") != "dismissed"))
    gone = decisions.filter(~pl.col("still_listed"))
    c[4].metric("Changed since you looked", changed.height)
    if changed.height:
        st.warning(
            "These postings changed after you reviewed them: "
            + "; ".join(f"{r['company']} – {r['title']}" for r in changed.iter_rows(named=True)),
            icon="🔔",
        )
    if gone.height:
        st.info(f"{gone.height} tracked opening(s) are no longer listed by any source.")

    st.dataframe(
        decisions.select(
            "decision",
            "company",
            "title",
            "location",
            "notes",
            "decided_at",
            "changed_since_review",
            "still_listed",
            "apply_url",
        ),
        hide_index=True,
        width="stretch",
        column_config={
            "decided_at": st.column_config.DatetimeColumn("Decided", format="MMM D, h:mm a"),
            "changed_since_review": st.column_config.CheckboxColumn("Changed"),
            "still_listed": st.column_config.CheckboxColumn("Still listed"),
            "apply_url": st.column_config.LinkColumn("Apply", display_text="Open ↗"),
        },
    )
    with st.form("tracker_update"):
        st.markdown("**Update or remove**")
        labels = {
            f"{r['company'] or '?'} – {r['title'] or r['opportunity_key']}": r["opportunity_key"]
            for r in decisions.iter_rows(named=True)
        }
        f = st.columns([3, 1, 2])
        pick = f[0].selectbox("Opening", list(labels))
        decision = f[1].selectbox("New decision", [*data.DECISIONS, "remove"])
        notes = f[2].text_input("Notes")
        if st.form_submit_button("Apply"):
            try:
                if decision == "remove":
                    data.remove_decision(student, labels[pick])
                else:
                    data.save_decision(student, labels[pick], decision, notes)
                st.rerun()
            except Exception as exc:  # noqa: BLE001
                st.error(f"Could not update: {exc}")


def page_health() -> None:
    backend, _, _ = CTX
    st.title("Pipeline health")
    health = get_health(backend)
    runs = get_runs(backend)

    if "health_status" in health.columns and health.height:
        counts = health.group_by("health_status").len()
        c = st.columns(max(counts.height, 1) + 1)
        c[0].metric("Feeds", health.height)
        for i, (status, n) in enumerate(counts.sort("health_status").iter_rows(), start=1):
            c[i].metric(status.replace("_", " ").title(), n)
        cols = [
            x
            for x in [
                "display_name",
                "source",
                "health_status",
                "last_success_at",
                "hours_since_success",
                "last_attempt_at",
                "http_status",
                "expected_count",
                "received_count",
                "error",
            ]
            if x in health.columns
        ]
        st.dataframe(
            health.select(cols).with_columns(
                pl.col("health_status").replace_strict(
                    {
                        k: f"{'🟢' if k == 'healthy' else '🟠' if k == 'stale' else '🔴'} {k}"
                        for k in STATUS_COLORS
                    },
                    default=pl.col("health_status"),
                )
            ),
            hide_index=True,
            width="stretch",
            column_config={
                "display_name": "Feed",
                "hours_since_success": st.column_config.NumberColumn(
                    "Hours since success", format="%.1f"
                ),
                "last_success_at": st.column_config.DatetimeColumn("Last success"),
                "last_attempt_at": st.column_config.DatetimeColumn("Last attempt"),
            },
        )
        st.caption(
            "healthy = latest attempt complete and < 24 h old · stale = last success "
            "older than 24 h · incomplete = latest attempt failed or was partial (its "
            "previous results stay published)."
        )
    else:
        empty("No collection runs found.")

    st.subheader("Runs")
    if runs.height:
        if runs.height > 1 and "input_records" in runs.columns:
            st.altair_chart(
                alt.Chart(runs.to_pandas())
                .mark_line(point=True, color=ACCENT)
                .encode(
                    x=alt.X("fetched_at:T", title=None),
                    y=alt.Y("input_records:Q", title="records collected"),
                    tooltip=["run_id", "status", "input_records", "posting_count"],
                )
                .properties(height=220),
                width="stretch",
            )
        st.dataframe(runs, hide_index=True, width="stretch")

    st.subheader("Posting changes")
    changes = get_changes(backend)
    if changes is None:
        empty("Version history lives in PostgreSQL; changes appear here in live mode.")
    elif changes.is_empty():
        st.caption("No postings have changed between runs yet.")
    else:
        st.dataframe(changes, hide_index=True, width="stretch")


def page_reviews() -> None:
    backend, run_id, _ = CTX
    st.title("Duplicate review")
    st.caption(
        "Same company, similar title, but no shared ATS id or URL: these are never "
        "merged automatically. Confirm or reject them here."
    )
    reviews = get_reviews(backend, run_id)
    if reviews is None or reviews.is_empty():
        empty("No pending review candidates.")
        return
    cols = [
        c
        for c in [
            "company_normalized",
            "title_score",
            "left_source",
            "left_title",
            "left_location",
            "right_source",
            "right_title",
            "right_location",
            "location_overlap",
        ]
        if c in reviews.columns
    ]
    event = st.dataframe(
        reviews.select(cols),
        hide_index=True,
        width="stretch",
        on_select="rerun",
        selection_mode="single-row",
        key="review_table",
        column_config={
            "title_score": st.column_config.ProgressColumn(
                "Title similarity", min_value=0, max_value=100, format="%.0f"
            )
        },
    )
    if not backend.is_postgres:
        st.caption("Resolving candidates writes to PostgreSQL; read-only in file mode.")
        return
    rows = event.selection.rows if event and event.selection else []
    if not rows:
        st.caption("Select a pair to resolve it.")
        return
    pair = reviews.row(rows[0], named=True)
    with st.form("resolve"):
        st.markdown(
            f"**{pair['left_title']}** ({pair['left_source']}) vs "
            f"**{pair['right_title']}** ({pair['right_source']})"
        )
        f = st.columns([1, 1, 2])
        outcome = f[0].selectbox("Outcome", data.REVIEW_OUTCOMES)
        reviewer = f[1].text_input("Reviewer", value=st.session_state.get("student_key", ""))
        notes = f[2].text_input("Notes")
        if st.form_submit_button("Save review"):
            try:
                data.resolve_review(
                    pair["left_posting_id"], pair["right_posting_id"], outcome, reviewer, notes
                )
                refresh()
                st.rerun()
            except Exception as exc:  # noqa: BLE001
                st.error(f"Could not save: {exc}")


# --------------------------------------------------------------------------------------

CTX = sidebar()
pages = st.navigation(
    {
        "Explore": [
            st.Page(page_overview, title="Overview", icon="📊", default=True),
            st.Page(page_jobs, title="Find jobs", icon="🔎", url_path="jobs"),
            st.Page(page_tracker, title="My tracker", icon="📌", url_path="tracker"),
        ],
        "Insights": [
            st.Page(page_salaries, title="Salaries", icon="💵", url_path="salaries"),
            st.Page(page_skills, title="Skills & sponsorship", icon="🧠", url_path="skills"),
        ],
        "Operations": [
            st.Page(page_health, title="Pipeline health", icon="🩺", url_path="health"),
            st.Page(page_reviews, title="Duplicate review", icon="🔁", url_path="reviews"),
        ],
    }
)
pages.run()
