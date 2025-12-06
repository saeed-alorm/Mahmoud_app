import streamlit as st
import pandas as pd
from datetime import date as dt_date

from src.planning_engine import update_remaining_scope_from_actuals


def _ensure_actuals_columns(df: pd.DataFrame) -> pd.DataFrame:
    """
    Ensure all columns needed by the Actuals view exist.

    Core columns used by the engine:
    - date
    - villa_id
    - elevation
    - planned_teams
    - actual_teams
    - actual_team_days
    - is_unplanned

    UI-only / reporting columns:
    - actual_m2
    - evaluation_pct
    - notes
    """
    df = df.copy()

    base_cols = [
        "date",
        "villa_id",
        "elevation",
        "planned_teams",
        "actual_teams",
        "actual_team_days",
        "is_unplanned",
        "actual_m2",
        "evaluation_pct",
        "notes",
    ]
    for c in base_cols:
        if c not in df.columns:
            if c == "date":
                df[c] = pd.NaT
            elif c in (
                "villa_id",
                "planned_teams",
                "actual_teams",
                "actual_team_days",
                "actual_m2",
                "evaluation_pct",
            ):
                df[c] = 0
            elif c == "is_unplanned":
                df[c] = False
            else:
                df[c] = ""

    return df


def render_actuals(plan_df, actuals_df, scope_df, calendar_df, config):
    st.header("Actuals")

    st.caption(
        """
        - Select a date to record what really happened on site.
        - **Planned work**: for the tasks that were in the daily plan, enter the real
          actual teams / team-days / m² / notes / evaluation%.
        - **Extra unplanned work**: add any tasks that were not in the plan, they will
          be marked as unplanned and deducted from remaining scope.
        - When you click **Save actuals**, the remaining scope is automatically updated.
        """
    )

    if scope_df is None or scope_df.empty:
        st.info("No scope loaded yet. Upload data first.")
        return

    # --- Date selection ---
    today = dt_date.today()
    actual_date = st.date_input("Actuals date", value=today)

    # Normalize dtypes on plan_df and actuals_df
    if plan_df is None:
        plan_df = pd.DataFrame()
    if actuals_df is None:
        actuals_df = pd.DataFrame()

    plan_df = plan_df.copy()
    actuals_df = actuals_df.copy()

    if not plan_df.empty:
        plan_df["date"] = pd.to_datetime(plan_df["date"])
    if not actuals_df.empty:
        actuals_df["date"] = pd.to_datetime(actuals_df["date"])

    # --- Planned tasks for this date ---
    planned_for_date = pd.DataFrame()
    if not plan_df.empty:
        planned_for_date = plan_df[
            plan_df["date"] == pd.to_datetime(actual_date)
        ].copy()

    # Existing actuals for this date
    existing_actuals_for_date = pd.DataFrame()
    if not actuals_df.empty:
        existing_actuals_for_date = actuals_df[
            actuals_df["date"] == pd.to_datetime(actual_date)
        ].copy()

    # Separate existing unplanned rows (they belong to second editor)
    existing_unplanned = pd.DataFrame()
    if not existing_actuals_for_date.empty:
        mask_unplanned = existing_actuals_for_date.get("is_unplanned", False) == True
        existing_unplanned = existing_actuals_for_date[mask_unplanned].copy()
        existing_actuals_for_date = existing_actuals_for_date[~mask_unplanned].copy()

    # Ensure planned/actual frames have all expected columns
    existing_actuals_for_date = _ensure_actuals_columns(existing_actuals_for_date)

    # ---- PLANNED WORK EDITOR ----
    st.subheader("Planned Work – Actuals")

    if planned_for_date.empty:
        st.info(
            "No planned work for this date in the plan. "
            "You can still record extra unplanned work below."
        )
        planned_edit = None
    else:
        # Merge planned info with any existing actuals for same villa/elevation
        merged = planned_for_date.merge(
            existing_actuals_for_date[
                [
                    "villa_id",
                    "elevation",
                    "actual_teams",
                    "actual_team_days",
                    "actual_m2",
                    "evaluation_pct",
                    "notes",
                ]
            ],
            on=["villa_id", "elevation"],
            how="left",
            suffixes=("", "_act"),
        )

        # Ensure all columns exist
        merged = _ensure_actuals_columns(merged)

        # Planned work should never be flagged as unplanned
        merged["is_unplanned"] = False

        # Fill NaNs
        for c in [
            "planned_teams",
            "actual_teams",
            "actual_team_days",
            "actual_m2",
            "evaluation_pct",
        ]:
            merged[c] = pd.to_numeric(merged[c], errors="coerce").fillna(0)

        merged["notes"] = merged["notes"].astype(str).fillna("")

        # Editor
        planned_edit = st.data_editor(
            merged[
                [
                    "date",
                    "villa_id",
                    "elevation",
                    "planned_teams",
                    "actual_teams",
                    "actual_team_days",
                    "actual_m2",
                    "evaluation_pct",
                    "notes",
                ]
            ],
            num_rows="dynamic",
            width="stretch",
            key="actuals_planned_editor",
            column_config={
                "date": st.column_config.DateColumn(
                    "Date", disabled=True, default=actual_date
                ),
                "villa_id": st.column_config.NumberColumn("Villa"),
                "elevation": st.column_config.TextColumn("Elevation"),
                "planned_teams": st.column_config.NumberColumn(
                    "Planned Teams", disabled=True
                ),
                "actual_teams": st.column_config.NumberColumn("Actual Teams"),
                "actual_team_days": st.column_config.NumberColumn(
                    "Actual Team-Days"
                ),
                "actual_m2": st.column_config.NumberColumn(
                    "Actual m²",
                    help="Executed area in square meters for this task on this date.",
                ),
                "evaluation_pct": st.column_config.NumberColumn(
                    "Evaluation (%)",
                    help="How well this team performed today (0–100%).",
                    min_value=0,
                    max_value=100,
                ),
                "notes": st.column_config.TextColumn("Notes"),
            },
        )

    # ---- EXTRA UNPLANNED WORK EDITOR ----
    st.subheader("Extra Unplanned Work")

    # Base template for unplanned rows
    extra_cols = [
        "date",
        "villa_id",
        "elevation",
        "planned_teams",
        "actual_teams",
        "actual_team_days",
        "actual_m2",
        "evaluation_pct",
        "is_unplanned",
        "notes",
    ]

    if existing_unplanned.empty:
        extra_df = pd.DataFrame(columns=extra_cols)
    else:
        extra_df = existing_unplanned.copy()

    extra_df = _ensure_actuals_columns(extra_df)
    extra_df["date"] = pd.to_datetime(actual_date)
    extra_df["is_unplanned"] = True

    extra_edit = st.data_editor(
        extra_df[extra_cols],
        num_rows="dynamic",
        width="stretch",
        key="actuals_unplanned_editor",
        column_config={
            "date": st.column_config.DateColumn(
                "Date", disabled=True, default=actual_date
            ),
            "villa_id": st.column_config.NumberColumn("Villa"),
            "elevation": st.column_config.TextColumn("Elevation"),
            "planned_teams": st.column_config.NumberColumn(
                "Planned Teams",
                help=(
                    "Usually 0 for extra work, unless you want to capture "
                    "a small planned portion."
                ),
            ),
            "actual_teams": st.column_config.NumberColumn("Actual Teams"),
            "actual_team_days": st.column_config.NumberColumn(
                "Actual Team-Days"
            ),
            "actual_m2": st.column_config.NumberColumn(
                "Actual m²",
                help="Executed area in square meters for this task on this date.",
            ),
            "evaluation_pct": st.column_config.NumberColumn(
                "Evaluation (%)",
                help="How well this team performed today (0–100%).",
                min_value=0,
                max_value=100,
            ),
            "is_unplanned": st.column_config.CheckboxColumn(
                "Unplanned", disabled=True
            ),
            "notes": st.column_config.TextColumn("Notes"),
        },
    )

    # ---- SAVE BUTTON ----
    if st.button("Save actuals for this date"):
        frames = []

        # Planned part
        if isinstance(planned_edit, pd.DataFrame) and not planned_edit.empty:
            df_planned = planned_edit.copy()
            df_planned["date"] = pd.to_datetime(actual_date)
            df_planned["is_unplanned"] = False
            frames.append(df_planned)

        # Extra part
        if isinstance(extra_edit, pd.DataFrame) and not extra_edit.empty:
            df_extra = extra_edit.copy()
            # Drop rows with no villa and no elevation
            mask_non_empty = ~(
                df_extra["villa_id"].isna()
                & df_extra["elevation"].astype(str).str.strip().eq("")
            )
            df_extra = df_extra[mask_non_empty].copy()
            df_extra["date"] = pd.to_datetime(actual_date)
            df_extra["is_unplanned"] = True
            frames.append(df_extra)

        if not frames:
            st.warning("Nothing to save for this date.")
            return

        new_actuals_for_date = pd.concat(frames, ignore_index=True)
        new_actuals_for_date["date"] = pd.to_datetime(actual_date)

        # Normalize numeric columns
        for c in [
            "villa_id",
            "planned_teams",
            "actual_teams",
            "actual_team_days",
            "actual_m2",
            "evaluation_pct",
        ]:
            if c in new_actuals_for_date.columns:
                new_actuals_for_date[c] = pd.to_numeric(
                    new_actuals_for_date[c], errors="coerce"
                ).fillna(0)

        # Ensure is_unplanned is boolean
        new_actuals_for_date["is_unplanned"] = new_actuals_for_date[
            "is_unplanned"
        ].astype(bool)

        # Merge with global actuals_df: drop existing rows for this date, then append
        if not actuals_df.empty:
            remaining_other_dates = actuals_df[
                actuals_df["date"] != pd.to_datetime(actual_date)
            ].copy()
        else:
            remaining_other_dates = pd.DataFrame(
                columns=new_actuals_for_date.columns
            )

        updated_actuals = pd.concat(
            [remaining_other_dates, new_actuals_for_date],
            ignore_index=True,
        )

        # Update remaining scope based on these actuals
        # (engine only cares about teams / team-days / is_unplanned)
        new_scope = update_remaining_scope_from_actuals(
            remaining_scope_df=scope_df,
            actuals_for_date_df=new_actuals_for_date,
            config=config,
        )

        # Persist in session state
        st.session_state.actuals_df = updated_actuals
        st.session_state.scope_df = new_scope

        st.success("Actuals saved and remaining scope updated.")
