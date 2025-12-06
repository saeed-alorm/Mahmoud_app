import streamlit as st
import pandas as pd
import altair as alt
from datetime import date as dt_date, timedelta

from src.planning_engine import allocate_daily_plan, DEFAULT_CONFIG


def _simulate_schedule_with_existing_data(
    scope_df: pd.DataFrame,
    plan_df: pd.DataFrame,
    actuals_df: pd.DataFrame,
    start_date: dt_date,
    end_date: dt_date,
    default_daily_capacity: int,
    calendar_df: pd.DataFrame | None = None,
    config: dict | None = None,
) -> pd.DataFrame:
    """
    Hybrid schedule simulation between start_date and end_date:

    Priority per day:
    1) If there is an approved plan for that date in plan_df -> use it.
    2) Else, if there are actuals for that date -> use them as the day's work.
    3) Else -> simulate using allocate_daily_plan with default_daily_capacity.

    All three cases decrement remaining scope for later days.

    This is mainly used for the "Progress (Gantt)" view where you want
    a mixed historical + simulated picture over a chosen window.
    """
    if config is None:
        config = DEFAULT_CONFIG

    if scope_df.empty or default_daily_capacity <= 0:
        return pd.DataFrame(
            columns=[
                "date",
                "villa_id",
                "elevation",
                "planned_teams",
                "planned_from_carryover",
                "group",
                "available_teams_day",
            ]
        )

    # Prepare remaining scope (copy, don't mutate session_state)
    remaining = scope_df.copy()
    remaining["team_days_remaining"] = pd.to_numeric(
        remaining.get("team_days_remaining", 0), errors="coerce"
    ).fillna(0)

    # Normalize plan / actuals dates
    p = plan_df.copy()
    if not p.empty:
        p["date"] = pd.to_datetime(p["date"])

    a = actuals_df.copy()
    if not a.empty:
        a["date"] = pd.to_datetime(a["date"])
        a["actual_team_days"] = pd.to_numeric(
            a.get("actual_team_days", 0), errors="coerce"
        ).fillna(0)
        a = a[a["actual_team_days"] > 0]

    # Precompute groups for actuals (if group is missing)
    scope_lookup = remaining.set_index(["villa_id", "elevation"])["group"].to_dict()

    all_days_plan = []

    current = start_date
    while current <= end_date:
        current_ts = pd.to_datetime(current)

        # 1) Use real plan if it exists
        day_plan = pd.DataFrame()
        if not p.empty:
            day_plan = p[p["date"] == current_ts].copy()

        if not day_plan.empty:
            if "available_teams_day" not in day_plan.columns:
                day_plan["available_teams_day"] = default_daily_capacity

            day_plan = day_plan[
                [
                    "date",
                    "villa_id",
                    "elevation",
                    "planned_teams",
                    "planned_from_carryover",
                    "group",
                    "available_teams_day",
                ]
            ]
        else:
            # 2) No plan: use actuals if present
            day_act = pd.DataFrame()
            if not a.empty:
                day_act = a[a["date"] == current_ts].copy()

            if not day_act.empty:
                # Build pseudo-plan from actuals
                rows = []
                for _, r in day_act.iterrows():
                    villa = r["villa_id"]
                    elev = r["elevation"]
                    key = (villa, elev)
                    group = r.get("group")
                    if pd.isna(group) or group is None:
                        group = scope_lookup.get(key, "other")

                    rows.append(
                        {
                            "date": current_ts,
                            "villa_id": villa,
                            "elevation": elev,
                            "planned_teams": float(r["actual_team_days"]),
                            "planned_from_carryover": False,
                            "group": group,
                            "available_teams_day": default_daily_capacity,
                        }
                    )
                day_plan = pd.DataFrame(rows)
            else:
                # 3) Neither plan nor actuals: simulate using planning engine
                day_plan = allocate_daily_plan(
                    scope_df=remaining,
                    remaining_scope_df=remaining,
                    date=current,
                    available_teams=int(default_daily_capacity),
                    config=config,
                    calendar_df=calendar_df,
                )

        # Deduct from remaining scope
        if not day_plan.empty:
            all_days_plan.append(day_plan)
            for _, r in day_plan.iterrows():
                mask = (
                    (remaining["villa_id"] == r["villa_id"])
                    & (remaining["elevation"] == r["elevation"])
                    & (remaining["group"] == r["group"])
                )
                if mask.any():
                    remaining.loc[mask, "team_days_remaining"] -= float(
                        r["planned_teams"]
                    )

            remaining["team_days_remaining"] = remaining["team_days_remaining"].clip(
                lower=0
            )

        current += timedelta(days=1)

    if not all_days_plan:
        return pd.DataFrame(
            columns=[
                "date",
                "villa_id",
                "elevation",
                "planned_teams",
                "planned_from_carryover",
                "group",
                "available_teams_day",
            ]
        )

    full_plan = pd.concat(all_days_plan, ignore_index=True)
    full_plan["date"] = pd.to_datetime(full_plan["date"])
    return full_plan


def _simulate_forecast_to_completion(
    scope_df: pd.DataFrame,
    start_date: dt_date,
    default_daily_capacity: int,
    calendar_df: pd.DataFrame | None = None,
    config: dict | None = None,
    max_days: int = 365,
) -> pd.DataFrame:
    """
    Pure forward-looking forecast FROM TODAY UNTIL COMPLETION.

    - Uses the current remaining scope (which already reflects past actuals).
    - For each day from start_date:
        * Uses calendar (if provided) to respect working / non-working days.
        * Uses the planning engine (allocate_daily_plan) with 65/35, sequencing, etc.
        * Deducts planned_teams from remaining scope.
    - Stops when all remaining scope is done or max_days is reached.

    This is the "master forecast" Gantt the project started with.
    """
    if config is None:
        config = DEFAULT_CONFIG

    if scope_df.empty or default_daily_capacity <= 0:
        return pd.DataFrame(
            columns=[
                "date",
                "villa_id",
                "elevation",
                "planned_teams",
                "planned_from_carryover",
                "group",
                "available_teams_day",
            ]
        )

    remaining = scope_df.copy()
    remaining["team_days_remaining"] = pd.to_numeric(
        remaining.get("team_days_remaining", 0), errors="coerce"
    ).fillna(0)
    if "carryover_td" in remaining.columns:
        remaining["carryover_td"] = pd.to_numeric(
            remaining.get("carryover_td", 0), errors="coerce"
        ).fillna(0)
    else:
        remaining["carryover_td"] = 0.0

    def _total_needed(df: pd.DataFrame) -> float:
        return float(
            pd.to_numeric(df["team_days_remaining"], errors="coerce").fillna(0).sum()
            + pd.to_numeric(df.get("carryover_td", 0), errors="coerce")
            .fillna(0)
            .sum()
        )

    all_days_plan = []
    current = start_date
    days_used = 0

    # Prepare calendar df if present
    cal = None
    if calendar_df is not None and not calendar_df.empty:
        cal = calendar_df.copy()
        if "date" in cal.columns:
            cal["date"] = pd.to_datetime(cal["date"])

    while _total_needed(remaining) > 0 and days_used < max_days:
        # Determine capacity for this particular date
        capacity = int(default_daily_capacity)
        if cal is not None:
            row = cal[cal["date"] == pd.to_datetime(current)]
            if not row.empty and "default_daily_capacity" in row.columns:
                try:
                    capacity_val = int(row["default_daily_capacity"].iloc[0])
                    if capacity_val > 0:
                        capacity = capacity_val
                except Exception:
                    pass

        day_plan = allocate_daily_plan(
            scope_df=remaining,
            remaining_scope_df=remaining,
            date=current,
            available_teams=capacity,
            config=config,
            calendar_df=calendar_df,
        )

        if not day_plan.empty:
            all_days_plan.append(day_plan)
            # Deduct from remaining scope
            for _, r in day_plan.iterrows():
                mask = (
                    (remaining["villa_id"] == r["villa_id"])
                    & (remaining["elevation"] == r["elevation"])
                    & (remaining["group"] == r["group"])
                )
                if mask.any():
                    remaining.loc[mask, "team_days_remaining"] -= float(
                        r["planned_teams"]
                    )

            remaining["team_days_remaining"] = remaining["team_days_remaining"].clip(
                lower=0
            )

        current += timedelta(days=1)
        days_used += 1

    if not all_days_plan:
        return pd.DataFrame(
            columns=[
                "date",
                "villa_id",
                "elevation",
                "planned_teams",
                "planned_from_carryover",
                "group",
                "available_teams_day",
            ]
        )

    full_plan = pd.concat(all_days_plan, ignore_index=True)
    full_plan["date"] = pd.to_datetime(full_plan["date"])
    return full_plan


def _gantt_table(plan_df: pd.DataFrame) -> pd.DataFrame:
    """
    Build a Gantt-style summary table from a plan dataframe.
    """
    if plan_df.empty:
        return pd.DataFrame()

    p = plan_df.copy()
    p["date"] = pd.to_datetime(p["date"])
    p["planned_td"] = pd.to_numeric(p["planned_teams"], errors="coerce").fillna(0)

    p_sum = p.groupby(["group", "villa_id", "elevation"]).agg(
        start_date=("date", "min"),
        end_date=("date", "max"),
        planned_team_days=("planned_td", "sum"),
    ).reset_index()

    p_sum["duration_days"] = (p_sum["end_date"] - p_sum["start_date"]).dt.days + 1
    p_sum["duration_days"] = p_sum["duration_days"].astype(int)

    p_sum = p_sum.sort_values(["group", "villa_id", "elevation"])

    return p_sum[
        [
            "group",
            "villa_id",
            "elevation",
            "start_date",
            "end_date",
            "duration_days",
            "planned_team_days",
        ]
    ]


def _gantt_chart(gantt_df: pd.DataFrame):
    """
    Build an Altair Gantt chart (horizontal bars from start_date to end_date).
    """
    if gantt_df.empty:
        return None

    df = gantt_df.copy()
    df["start_date"] = pd.to_datetime(df["start_date"])
    df["end_date"] = pd.to_datetime(df["end_date"])

    df["task"] = df["villa_id"].astype(str) + " " + df["elevation"].astype(str)

    chart = (
        alt.Chart(df)
        .mark_bar()
        .encode(
            x=alt.X("start_date:T", title="Date"),
            x2="end_date:T",
            y=alt.Y("task:N", title="Villa / Elevation", sort=None),
            color=alt.Color("group:N", legend=alt.Legend(title="Group")),
            tooltip=[
                alt.Tooltip("group:N", title="Group"),
                alt.Tooltip("villa_id:N", title="Villa"),
                alt.Tooltip("elevation:N", title="Elevation"),
                alt.Tooltip("start_date:T", title="Start"),
                alt.Tooltip("end_date:T", title="End"),
                alt.Tooltip("duration_days:Q", title="Duration (days)"),
                alt.Tooltip("planned_team_days:Q", title="Planned TD"),
            ],
        )
        .properties(height=400)
    )

    return chart


def _compute_productivity_kpis(actuals_df: pd.DataFrame, scope_df: pd.DataFrame):
    """
    Compute daily productivity + evaluation-based KPIs from actuals.

    Returns:
    - daily_df: per-date metrics (including executed m², m²/TD)
    - overall: dict with overall KPIs (TD + m²)
    """
    if actuals_df.empty:
        return pd.DataFrame(), {}

    a = actuals_df.copy()
    a["date"] = pd.to_datetime(a["date"])
    a["actual_team_days"] = pd.to_numeric(
        a.get("actual_team_days", 0), errors="coerce"
    ).fillna(0)
    a["actual_teams"] = pd.to_numeric(
        a.get("actual_teams", 0), errors="coerce"
    ).fillna(0)
    a["villa_id"] = pd.to_numeric(a.get("villa_id", None), errors="coerce")
    a["elevation"] = a.get("elevation", "").astype(str)

    # Evaluation in %, may be missing
    a["evaluation_pct"] = pd.to_numeric(
        a.get("evaluation_pct", None), errors="coerce"
    )

    # --- m² per Team-Day mapping from scope ---
    s = scope_df.copy()
    s["villa_id"] = pd.to_numeric(s.get("villa_id", None), errors="coerce")
    s["elevation"] = s.get("elevation", "").astype(str)
    s["team_days_total"] = pd.to_numeric(
        s.get("team_days_total", 0), errors="coerce"
    ).fillna(0)
    s["m2_total"] = pd.to_numeric(s.get("m2_total", 0), errors="coerce").fillna(0)

    s_valid = s[
        (s["villa_id"].notna())
        & (s["elevation"] != "")
        & (s["team_days_total"] > 0)
        & (s["m2_total"] > 0)
    ].copy()
    s_valid["m2_per_td"] = s_valid["m2_total"] / s_valid["team_days_total"]

    a_merged = a.merge(
        s_valid[["villa_id", "elevation", "m2_per_td"]],
        on=["villa_id", "elevation"],
        how="left",
    )
    a_merged["m2_per_td"] = pd.to_numeric(
        a_merged.get("m2_per_td", 0), errors="coerce"
    ).fillna(0)

    # Executed m² per row
    a_merged["executed_m2"] = a_merged["actual_team_days"] * a_merged["m2_per_td"]

    # Daily aggregates
    grp = a_merged.groupby("date")
    daily = grp.agg(
        actual_team_days=("actual_team_days", "sum"),
        actual_teams=("actual_teams", "sum"),
        executed_m2=("executed_m2", "sum"),
    ).reset_index()

    # Daily productivity: TD per team
    daily["productivity_td_per_team"] = daily.apply(
        lambda r: r["actual_team_days"] / r["actual_teams"]
        if r["actual_teams"] > 0
        else 0,
        axis=1,
    )

    # Daily productivity: m² per TD
    daily["m2_per_team_day"] = daily.apply(
        lambda r: r["executed_m2"] / r["actual_team_days"]
        if r["actual_team_days"] > 0
        else 0,
        axis=1,
    )

    # Daily evaluation quality (weighted by team-days)
    eval_rows = a_merged.dropna(subset=["evaluation_pct"]).copy()
    if not eval_rows.empty:
        eval_grp = eval_rows.groupby("date").apply(
            lambda g: (
                (g["actual_team_days"] * g["evaluation_pct"]).sum()
                / g["actual_team_days"].sum()
                if g["actual_team_days"].sum() > 0
                else float("nan")
            )
        )
        eval_grp = eval_grp.rename("quality_pct").reset_index()
        daily = daily.merge(eval_grp, on="date", how="left")
    else:
        daily["quality_pct"] = float("nan")

    daily = daily.sort_values("date")

    # Overall TD KPIs
    total_td = daily["actual_team_days"].sum()
    total_teams = daily["actual_teams"].sum()
    overall_prod_td = total_td / total_teams if total_teams > 0 else 0

    # Overall quality index
    if not eval_rows.empty:
        weighted_eval = (
            eval_rows["actual_team_days"] * eval_rows["evaluation_pct"]
        ).sum()
        total_eval_td = eval_rows["actual_team_days"].sum()
        overall_quality = (
            weighted_eval / total_eval_td if total_eval_td > 0 else float("nan")
        )
    else:
        overall_quality = float("nan")

    # Overall m² KPIs
    total_executed_m2 = float(daily["executed_m2"].sum())
    overall_m2_per_td = (
        total_executed_m2 / total_td if total_td > 0 else 0
    )

    # Total scope in TD and m²
    if not scope_df.empty and "team_days_total" in scope_df.columns:
        total_scope_td = pd.to_numeric(
            scope_df["team_days_total"], errors="coerce"
        ).fillna(0).sum()
    else:
        total_scope_td = float("nan")

    if "m2_total" in scope_df.columns:
        scope_m2 = pd.to_numeric(scope_df["m2_total"], errors="coerce").fillna(0)
    else:
        # No m² column → treat as zero but keep shape
        scope_m2 = pd.Series(0, index=scope_df.index, dtype=float)

    total_scope_m2 = float(scope_m2.sum())

    overall = {
        "total_executed_td": float(total_td),
        "total_executed_teams": float(total_teams),
        "overall_productivity_td_per_team": float(overall_prod_td),
        "overall_quality_pct": float(overall_quality)
        if pd.notna(overall_quality)
        else None,
        "total_scope_td": float(total_scope_td)
        if pd.notna(total_scope_td)
        else None,
        "total_executed_m2": total_executed_m2,
        "overall_m2_per_td": float(overall_m2_per_td),
        "total_scope_m2": total_scope_m2 if total_scope_m2 > 0 else None,
    }

    return daily, overall


def render_dashboard(calendar_df, scope_df, plan_df, actuals_df, config=None):

    st.header("Dashboard")

    st.caption(
        """
        - Top metrics show total scope, work done to date, and remaining (Team-Days + m²).
        - Use filters to focus on specific groups or villas.
        - Views:
          - Remaining by Villa
          - Progress (Gantt)
          - Forecast to Completion
          - Remaining Chart
          - Productivity KPIs
          - Visualizations
          - Latest Plans
          - Latest Actuals
        """
    )
    
    if config is None:
        config = DEFAULT_CONFIG


    if scope_df.empty:
        st.info("No scope data loaded yet.")
        return

    scope_df = scope_df.copy()

    # Ensure numeric columns exist (TD + m²)
    scope_df["team_days_remaining"] = pd.to_numeric(
        scope_df.get("team_days_remaining", 0), errors="coerce"
    ).fillna(0)

    if "team_days_total" in scope_df.columns:
        scope_df["team_days_total"] = pd.to_numeric(
            scope_df["team_days_total"], errors="coerce"
        ).fillna(scope_df["team_days_remaining"])
    else:
        scope_df["team_days_total"] = scope_df["team_days_remaining"]

    # Ensure m² columns exist and are numeric
    if "m2_total" not in scope_df.columns:
        # If missing, create with zeros
        scope_df["m2_total"] = 0

    scope_df["m2_total"] = pd.to_numeric(
        scope_df["m2_total"], errors="coerce"
    ).fillna(0)

    if "m2_remaining" not in scope_df.columns:
        # If missing, start equal to total m²
        scope_df["m2_remaining"] = scope_df["m2_total"]

    scope_df["m2_remaining"] = pd.to_numeric(
        scope_df["m2_remaining"], errors="coerce"
    ).fillna(scope_df["m2_total"])

    # ---------- FILTERS (Group & Villa) ----------
    all_groups = sorted(scope_df["group"].dropna().unique().tolist())
    all_villas = sorted(scope_df["villa_id"].dropna().astype(int).unique().tolist())

    fcol1, fcol2 = st.columns(2)
    with fcol1:
        selected_groups = st.multiselect(
            "Filter by group",
            options=all_groups,
            default=all_groups,
        )

    with fcol2:
        selected_villas = st.multiselect(
            "Filter by villa",
            options=all_villas,
            default=all_villas,
        )

    # If user deselects everything, fall back to all to avoid empty filters by mistake
    if not selected_groups:
        selected_groups = all_groups
    if not selected_villas:
        selected_villas = all_villas

    scope_filtered = scope_df[
        scope_df["group"].isin(selected_groups)
        & scope_df["villa_id"].astype(int).isin(selected_villas)
    ].copy()

    # Filter plan & actuals by villa (group filter is already handled via scope)
    if plan_df.empty:
        plan_filtered = plan_df.copy()
    else:
        plan_filtered = plan_df.copy()
        if "villa_id" in plan_filtered.columns:
            plan_filtered["villa_id"] = pd.to_numeric(
                plan_filtered["villa_id"], errors="coerce"
            )
            plan_filtered = plan_filtered[
                plan_filtered["villa_id"].astype(int).isin(selected_villas)
            ]

    if actuals_df.empty:
        actuals_filtered = actuals_df.copy()
    else:
        actuals_filtered = actuals_df.copy()
        if "villa_id" in actuals_filtered.columns:
            actuals_filtered["villa_id"] = pd.to_numeric(
                actuals_filtered["villa_id"], errors="coerce"
            )
            actuals_filtered = actuals_filtered[
                actuals_filtered["villa_id"].astype(int).isin(selected_villas)
            ]

    # Masks for filtered scope
    core_mask = scope_filtered["group"] == "core"
    other_mask = scope_filtered["group"] == "other"

    # Totals (filtered) - Team-Days
    total_scope_td = float(scope_filtered["team_days_total"].sum())
    total_remaining_td = float(scope_filtered["team_days_remaining"].sum())
    total_done_td = max(total_scope_td - total_remaining_td, 0)

    core_scope_td = float(scope_filtered.loc[core_mask, "team_days_total"].sum())
    core_remaining_td = float(
        scope_filtered.loc[core_mask, "team_days_remaining"].sum()
    )
    core_done_td = max(core_scope_td - core_remaining_td, 0)

    other_scope_td = float(scope_filtered.loc[other_mask, "team_days_total"].sum())
    other_remaining_td = float(
        scope_filtered.loc[other_mask, "team_days_remaining"].sum()
    )
    other_done_td = max(other_scope_td - other_remaining_td, 0)

    # Totals (filtered) - m²
    total_scope_m2 = float(scope_filtered["m2_total"].sum())
    total_remaining_m2 = float(scope_filtered["m2_remaining"].sum())
    total_done_m2 = max(total_scope_m2 - total_remaining_m2, 0)
    pct_complete_m2 = (
        (total_done_m2 / total_scope_m2 * 100) if total_scope_m2 > 0 else 0
    )

    core_scope_m2 = float(scope_filtered.loc[core_mask, "m2_total"].sum())
    core_remaining_m2 = float(scope_filtered.loc[core_mask, "m2_remaining"].sum())
    core_done_m2 = max(core_scope_m2 - core_remaining_m2, 0)
    core_pct_m2 = (
        (core_done_m2 / core_scope_m2 * 100) if core_scope_m2 > 0 else 0
    )

    other_scope_m2 = float(scope_filtered.loc[other_mask, "m2_total"].sum())
    other_remaining_m2 = float(scope_filtered.loc[other_mask, "m2_remaining"].sum())
    other_done_m2 = max(other_scope_m2 - other_remaining_m2, 0)
    other_pct_m2 = (
        (other_done_m2 / other_scope_m2 * 100) if other_scope_m2 > 0 else 0
    )

    # --- High-level KPIs ---

    # Overall TD
    row1_col1, row1_col2, row1_col3 = st.columns(3)
    row1_col1.metric("Total Scope (Team-Days)", f"{total_scope_td:,.0f}")
    row1_col2.metric("Work Done to Date (TD)", f"{total_done_td:,.0f}")
    row1_col3.metric("Total Remaining (TD)", f"{total_remaining_td:,.0f}")

    # Core TD
    row2_col1, row2_col2, row2_col3 = st.columns(3)
    row2_col1.metric("Core Scope (TD)", f"{core_scope_td:,.0f}")
    row2_col2.metric("Core Done (TD)", f"{core_done_td:,.0f}")
    row2_col3.metric("Core Remaining (TD)", f"{core_remaining_td:,.0f}")

    # Other TD
    row3_col1, row3_col2, row3_col3 = st.columns(3)
    row3_col1.metric("Other Scope (TD)", f"{other_scope_td:,.0f}")
    row3_col2.metric("Other Done (TD)", f"{other_done_td:,.0f}")
    row3_col3.metric("Other Remaining (TD)", f"{other_remaining_td:,.0f}")

    st.markdown("---")

    # Overall m²
    m1_col1, m1_col2, m1_col3 = st.columns(3)
    m1_col1.metric("Total Scope (m²)", f"{total_scope_m2:,.0f}")
    m1_col2.metric("Executed to Date (m²)", f"{total_done_m2:,.0f}")
    m1_col3.metric("Remaining (m²)", f"{total_remaining_m2:,.0f}")

    # Core / Other m² with % complete
    m2_col1, m2_col2, m2_col3 = st.columns(3)
    m2_col1.metric("Core Scope (m²)", f"{core_scope_m2:,.0f}")
    m2_col2.metric("Core Remaining (m²)", f"{core_remaining_m2:,.0f}")
    m2_col3.metric("Core % Complete (m²)", f"{core_pct_m2:,.1f}%")

    m3_col1, m3_col2, m3_col3 = st.columns(3)
    m3_col1.metric("Other Scope (m²)", f"{other_scope_m2:,.0f}")
    m3_col2.metric("Other Remaining (m²)", f"{other_remaining_m2:,.0f}")
    m3_col3.metric("Other % Complete (m²)", f"{other_pct_m2:,.1f}%")

    st.markdown(
        f"**Overall % Complete (m²):** {pct_complete_m2:,.1f}%"
    )

    st.divider()

    view = st.radio(
        "Select dashboard view",
        [
            "Remaining by Villa",
            "Progress (Gantt)",
            "Forecast to Completion",
            "Remaining Chart",
            "Productivity KPIs",
            "Visualizations",
            "Latest Plans",
            "Latest Actuals",
        ],
        horizontal=True,
    )

    # ---------- Remaining by Villa ----------
    if view == "Remaining by Villa":
        st.subheader("Remaining by Villa (filtered)")

        by_villa = (
            scope_filtered.groupby(["group", "villa_id"])
            .agg(
                team_days_remaining=("team_days_remaining", "sum"),
                m2_remaining=("m2_remaining", "sum"),
            )
            .reset_index()
        )

        st.dataframe(by_villa, width="stretch")

    # ---------- Progress (Gantt) ----------
    elif view == "Progress (Gantt)":
        st.subheader("Progress by Task (Gantt) – filtered scope")

        today = dt_date.today()
        default_start = today
        default_end = today + timedelta(days=30)

        c1, c2 = st.columns(2)
        with c1:
            start_date = st.date_input("From date", value=default_start)
        with c2:
            end_date = st.date_input("To date", value=default_end, min_value=start_date)

        default_cap = st.number_input(
            "Default daily capacity (teams)",
            min_value=1,
            step=1,
            value=55,
        )

        if st.button("Generate Gantt"):
            sim_plan = _simulate_schedule_with_existing_data(
                scope_df=scope_filtered,
                plan_df=plan_filtered,
                actuals_df=actuals_filtered,
                start_date=start_date,
                end_date=end_date,
                default_daily_capacity=int(default_cap),
                calendar_df=calendar_df,
                config=config,
            )

            if sim_plan.empty:
                st.info(
                    "No work scheduled in this period with the given capacity / filters."
                )
                return

            gantt = _gantt_table(sim_plan)

            gantt_display = gantt.copy()
            gantt_display["start_date"] = gantt_display["start_date"].dt.date
            gantt_display["end_date"] = gantt_display["end_date"].dt.date
            st.dataframe(gantt_display, width="stretch")

            st.markdown("### Visual Gantt chart (hybrid schedule)")
            chart = _gantt_chart(gantt)
            if chart is not None:
                st.altair_chart(chart, width="stretch")

    # ---------- Forecast to Completion ----------
    elif view == "Forecast to Completion":
        st.subheader(
            "Full Forecast – from today until completion (using actuals up to now)"
        )

        today = dt_date.today()
        default_cap = st.number_input(
            "Default daily capacity (teams)",
            min_value=1,
            step=1,
            value=55,
            help=(
                "Base number of teams per day for the forecast. "
                "If the calendar sheet has a different default_daily_capacity "
                "for a specific date, that value overrides this base."
            ),
        )

        if st.button("Generate full forecast to completion"):
            forecast_plan = _simulate_forecast_to_completion(
                scope_df=scope_filtered,
                start_date=today,
                default_daily_capacity=int(default_cap),
                calendar_df=calendar_df,
                config=config,
                max_days=365,
            )

            if forecast_plan.empty:
                st.info(
                    "No remaining scope to forecast with the current filters, "
                    "or capacity is zero."
                )
            else:
                gantt = _gantt_table(forecast_plan)
                gantt_display = gantt.copy()
                gantt_display["start_date"] = gantt_display["start_date"].dt.date
                gantt_display["end_date"] = gantt_display["end_date"].dt.date

                st.markdown("### Forecast Gantt Table (to completion)")
                st.dataframe(gantt_display, width="stretch")

                st.markdown("### Visual Forecast Gantt (to completion)")
                chart = _gantt_chart(gantt)
                if chart is not None:
                    st.altair_chart(chart, width="stretch")

    # ---------- Remaining Chart ----------
    elif view == "Remaining Chart":
        st.subheader("Remaining Chart (filtered)")

        metric_choice = st.radio(
            "Metric",
            ["Team-Days", "Square meters (m²)"],
            horizontal=True,
        )

        by_villa = scope_filtered.groupby(["group", "villa_id"]).agg(
            team_days_remaining=("team_days_remaining", "sum"),
            m2_remaining=("m2_remaining", "sum"),
        ).reset_index()

        if by_villa.empty:
            st.info("No scope in the current filter selection.")
        else:
            if metric_choice == "Team-Days":
                chart_df = (
                    by_villa.pivot(
                        index="villa_id",
                        columns="group",
                        values="team_days_remaining",
                    )
                    .fillna(0)
                )
            else:
                chart_df = (
                    by_villa.pivot(
                        index="villa_id",
                        columns="group",
                        values="m2_remaining",
                    )
                    .fillna(0)
                )

            st.bar_chart(chart_df)

    # ---------- Productivity KPIs ----------
    elif view == "Productivity KPIs":
        st.subheader("Productivity KPIs (filtered by villas/groups)")

        if actuals_filtered.empty:
            st.info("No actuals in the current filter selection.")
        else:
            daily, overall = _compute_productivity_kpis(
                actuals_filtered, scope_filtered
            )

            if not overall:
                st.info("Unable to compute KPIs yet.")
            else:
                col1, col2, col3 = st.columns(3)
                col1.metric(
                    "Total Executed Team-Days",
                    f"{overall['total_executed_td']:,.0f}",
                )
                col2.metric(
                    "Overall Productivity (TD per Team)",
                    f"{overall['overall_productivity_td_per_team']:.2f}",
                )
                if overall["overall_quality_pct"] is not None:
                    col3.metric(
                        "Overall Workforce Quality (%)",
                        f"{overall['overall_quality_pct']:.1f}%",
                    )
                else:
                    col3.metric("Overall Workforce Quality (%)", "—")

                mcol1, mcol2, mcol3 = st.columns(3)
                mcol1.metric(
                    "Total Executed (m²)",
                    f"{overall.get('total_executed_m2', 0):,.0f}",
                )
                mcol2.metric(
                    "Overall Productivity (m² per TD)",
                    f"{overall.get('overall_m2_per_td', 0):.2f}",
                )
                if overall.get("total_scope_m2"):
                    mcol3.metric(
                        "Total Scope (m²)",
                        f"{overall['total_scope_m2']:,.0f}",
                    )
                else:
                    mcol3.metric("Total Scope (m²)", "—")

                # Recent (last 7 days) m² productivity
                if not daily.empty:
                    d_recent = daily.copy()
                    d_recent["date"] = pd.to_datetime(d_recent["date"])
                    last_date = d_recent["date"].max()
                    cutoff = last_date - timedelta(days=6)
                    d_recent = d_recent[d_recent["date"] >= cutoff]
                    td_recent = d_recent["actual_team_days"].sum()
                    m2_recent = d_recent["executed_m2"].sum()
                    recent_m2_per_td = (
                        m2_recent / td_recent if td_recent > 0 else 0
                    )
                    st.markdown(
                        f"**Last 7 days – m² per Team-Day:** "
                        f"{recent_m2_per_td:.2f} (total {m2_recent:,.0f} m² on {td_recent:,.0f} TD)"
                    )

                st.markdown("### Daily Productivity Table (TD + m²)")
                daily_display = daily.copy()
                daily_display["date"] = daily_display["date"].dt.date
                st.dataframe(daily_display, width="stretch")

    # ---------- Visualizations ----------
    elif view == "Visualizations":
        st.subheader("Visualizations (filtered by villas/groups)")

        if actuals_filtered.empty:
            st.info("No actuals in the current filter selection.")
        else:
            daily, overall = _compute_productivity_kpis(
                actuals_filtered, scope_filtered
            )
            if daily.empty:
                st.info("No daily data to plot yet.")
            else:
                daily_plot = daily.copy()
                daily_plot["date"] = pd.to_datetime(daily_plot["date"])

                # 1) Daily team-days
                st.markdown("#### Daily Executed Team-Days")
                chart_td = (
                    alt.Chart(daily_plot)
                    .mark_bar()
                    .encode(
                        x=alt.X("date:T", title="Date"),
                        y=alt.Y("actual_team_days:Q", title="Team-Days"),
                        tooltip=[
                            alt.Tooltip("date:T", title="Date"),
                            alt.Tooltip(
                                "actual_team_days:Q", title="Executed Team-Days"
                            ),
                        ],
                    )
                    .properties(height=250)
                )
                st.altair_chart(chart_td, width="stretch")

                # 2) Daily TD productivity
                st.markdown("#### Daily Productivity (Team-Days per Team)")
                chart_prod_td = (
                    alt.Chart(daily_plot)
                    .mark_line(point=True)
                    .encode(
                        x=alt.X("date:T", title="Date"),
                        y=alt.Y(
                            "productivity_td_per_team:Q",
                            title="TD per Team",
                        ),
                        tooltip=[
                            alt.Tooltip("date:T", title="Date"),
                            alt.Tooltip(
                                "productivity_td_per_team:Q",
                                title="TD per Team",
                                format=".2f",
                            ),
                        ],
                    )
                    .properties(height=250)
                )
                st.altair_chart(chart_prod_td, width="stretch")

                # 3) Daily m² per TD
                st.markdown("#### Daily Productivity (m² per Team-Day)")
                chart_prod_m2 = (
                    alt.Chart(daily_plot)
                    .mark_line(point=True)
                    .encode(
                        x=alt.X("date:T", title="Date"),
                        y=alt.Y(
                            "m2_per_team_day:Q",
                            title="m² per TD",
                        ),
                        tooltip=[
                            alt.Tooltip("date:T", title="Date"),
                            alt.Tooltip(
                                "m2_per_team_day:Q",
                                title="m² per TD",
                                format=".2f",
                            ),
                        ],
                    )
                    .properties(height=250)
                )
                st.altair_chart(chart_prod_m2, width="stretch")

                # 4) Burn-down: remaining TD vs time
                if overall.get("total_scope_td") is not None:
                    total_scope_td_val = overall["total_scope_td"]
                    burn_td = daily_plot[["date", "actual_team_days"]].copy()
                    burn_td["cum_executed_td"] = burn_td["actual_team_days"].cumsum()
                    burn_td["remaining_td"] = (
                        total_scope_td_val - burn_td["cum_executed_td"]
                    )

                    st.markdown("#### Burn-down Chart (Remaining Team-Days over Time)")
                    chart_burn_td = (
                        alt.Chart(burn_td)
                        .mark_line(point=True)
                        .encode(
                            x=alt.X("date:T", title="Date"),
                            y=alt.Y(
                                "remaining_td:Q",
                                title="Remaining Team-Days (approx.)",
                            ),
                            tooltip=[
                                alt.Tooltip("date:T", title="Date"),
                                alt.Tooltip(
                                    "remaining_td:Q",
                                    title="Remaining TD",
                                    format=".0f",
                                ),
                            ],
                        )
                        .properties(height=250)
                    )
                    st.altair_chart(chart_burn_td, width="stretch")

                # 5) Burn-down: remaining m² vs time
                if overall.get("total_scope_m2") is not None:
                    total_scope_m2_val = overall["total_scope_m2"]
                    burn_m2 = daily_plot[["date", "executed_m2"]].copy()
                    burn_m2["cum_executed_m2"] = burn_m2["executed_m2"].cumsum()
                    burn_m2["remaining_m2"] = (
                        total_scope_m2_val - burn_m2["cum_executed_m2"]
                    )

                    st.markdown("#### Burn-down Chart (Remaining m² over Time)")
                    chart_burn_m2 = (
                        alt.Chart(burn_m2)
                        .mark_line(point=True)
                        .encode(
                            x=alt.X("date:T", title="Date"),
                            y=alt.Y(
                                "remaining_m2:Q",
                                title="Remaining m² (approx.)",
                            ),
                            tooltip=[
                                alt.Tooltip("date:T", title="Date"),
                                alt.Tooltip(
                                    "remaining_m2:Q",
                                    title="Remaining m²",
                                    format=".0f",
                                ),
                            ],
                        )
                        .properties(height=250)
                    )
                    st.altair_chart(chart_burn_m2, width="stretch")

        # Planned vs Actual per villa (still filtered)
        st.markdown("#### Planned vs Actual (Team-Days per Villa, filtered)")
        if plan_filtered.empty or actuals_filtered.empty:
            st.info(
                "Need both plan and actuals in the current filter selection to compare planned vs actual per villa."
            )
        else:
            p = plan_filtered.copy()
            a = actuals_filtered.copy()
            p["planned_teams"] = pd.to_numeric(
                p.get("planned_teams", 0), errors="coerce"
            ).fillna(0)
            a["actual_team_days"] = pd.to_numeric(
                a.get("actual_team_days", 0), errors="coerce"
            ).fillna(0)

            planned_villa = (
                p.groupby("villa_id")["planned_teams"].sum().reset_index()
            )
            actual_villa = (
                a.groupby("villa_id")["actual_team_days"].sum().reset_index()
            )

            comp = planned_villa.merge(actual_villa, on="villa_id", how="outer").fillna(
                0
            )
            if comp.empty:
                st.info("No overlapping villas for planned vs actual in this filter.")
            else:
                comp["villa_id"] = comp["villa_id"].astype(int)

                comp_long = comp.melt(
                    id_vars="villa_id",
                    value_vars=["planned_teams", "actual_team_days"],
                    var_name="type",
                    value_name="team_days",
                )

                chart_comp = (
                    alt.Chart(comp_long)
                    .mark_bar()
                    .encode(
                        x=alt.X("villa_id:O", title="Villa"),
                        y=alt.Y("team_days:Q", title="Team-Days"),
                        color=alt.Color(
                            "type:N",
                            title="Type",
                            scale=alt.Scale(
                                domain=["planned_teams", "actual_team_days"],
                                range=["#1f77b4", "#ff7f0e"],
                            ),
                        ),
                        tooltip=[
                            alt.Tooltip("villa_id:O", title="Villa"),
                            alt.Tooltip("type:N", title="Type"),
                            alt.Tooltip("team_days:Q", title="Team-Days", format=".0f"),
                        ],
                    )
                    .properties(height=300)
                )
                st.altair_chart(chart_comp, width="stretch")

    # ---------- Latest Plans ----------
    elif view == "Latest Plans":
        st.subheader("Latest Plans (filtered by villas)")
        if plan_filtered.empty:
            st.info("No plans in the current filter selection.")
        else:
            df = plan_filtered.copy()
            df["date"] = pd.to_datetime(df["date"])
            st.dataframe(
                df.sort_values("date", ascending=False).head(200),
                width="stretch",
            )

    # ---------- Latest Actuals ----------
    elif view == "Latest Actuals":
        st.subheader("Latest Actuals (filtered by villas)")
        if actuals_filtered.empty:
            st.info("No actuals in the current filter selection.")
        else:
            df = actuals_filtered.copy()
            df["date"] = pd.to_datetime(df["date"])
            st.dataframe(
                df.sort_values("date", ascending=False).head(200),
                width="stretch",
            )
