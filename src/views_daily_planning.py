import streamlit as st
import pandas as pd
from datetime import date as dt_date
import urllib.parse

from src.planning_engine import allocate_daily_plan


def _build_scope_lookup(scope_df: pd.DataFrame):
    """
    Build a lookup dict keyed by (villa_id, elevation) -> scope row.
    """
    lookup = {}
    if scope_df is None or scope_df.empty:
        return lookup

    for _, r in scope_df.iterrows():
        try:
            vid = int(r["villa_id"])
        except Exception:
            continue
        elev = str(r["elevation"])
        key = (vid, elev)
        lookup[key] = r
    return lookup


def _validate_override(
    plan_edit_df: pd.DataFrame,
    scope_df: pd.DataFrame,
    available_teams_day: int,
) -> list[str]:
    """
    Validate the edited daily plan before saving.

    Checks:
    - villa/elevation exists in scope
    - planned_teams >= 0
    - planned_teams <= teams_per_day for that elevation
    - planned_teams <= remaining team-days (team_days_remaining + carryover_td)
    - sum(planned_teams) <= available_teams_day
    """
    errors: list[str] = []
    if plan_edit_df is None or plan_edit_df.empty:
        return errors

    scope_lookup = _build_scope_lookup(scope_df)

    total_planned = 0

    for idx, row in plan_edit_df.iterrows():
        # skip completely empty rows
        if pd.isna(row.get("villa_id")) and str(row.get("elevation", "")).strip() == "":
            continue

        # villa_id
        try:
            villa_id = int(row["villa_id"])
        except Exception:
            errors.append(f"Row {idx + 1}: villa_id is missing or invalid.")
            continue

        # elevation
        elevation = str(row.get("elevation", "")).strip()
        if not elevation:
            errors.append(f"Row {idx + 1}: elevation is missing.")
            continue

        key = (villa_id, elevation)
        if key not in scope_lookup:
            errors.append(
                f"Row {idx + 1}: (Villa {villa_id}, '{elevation}') not found in scope."
            )
            continue

        scope_row = scope_lookup[key]

        # --- NaN-safe teams_per_day ---
        raw_teams = scope_row.get("teams_per_day", 0)
        raw_teams_num = pd.to_numeric(raw_teams, errors="coerce")
        if pd.isna(raw_teams_num):
            teams_per_day = 0
        else:
            try:
                teams_per_day = int(raw_teams_num)
            except Exception:
                teams_per_day = 0

        # --- NaN-safe remaining_td = team_days_remaining + carryover_td ---
        raw_remaining = scope_row.get("team_days_remaining", 0)
        raw_carryover = scope_row.get("carryover_td", 0)

        remaining_td = pd.to_numeric(raw_remaining, errors="coerce")
        if pd.isna(remaining_td):
            remaining_td = 0.0
        remaining_td = float(remaining_td)

        carry_td = pd.to_numeric(raw_carryover, errors="coerce")
        if pd.isna(carry_td):
            carry_td = 0.0
        remaining_td += float(carry_td)

        # planned_teams
        planned_teams = float(row.get("planned_teams", 0) or 0)
        if planned_teams < 0:
            errors.append(f"Row {idx + 1}: planned_teams cannot be negative.")
            continue

        if planned_teams > teams_per_day:
            errors.append(
                f"Row {idx + 1}: planned_teams ({planned_teams}) exceeds teams_per_day "
                f"({teams_per_day}) for Villa {villa_id}, {elevation}."
            )

        if planned_teams > remaining_td:
            errors.append(
                f"Row {idx + 1}: planned_teams ({planned_teams}) exceeds remaining team-days "
                f"({remaining_td}) for Villa {villa_id}, {elevation}."
            )

        total_planned += planned_teams

    if total_planned > available_teams_day:
        errors.append(
            f"Total planned teams ({total_planned}) exceeds available teams for the day "
            f"({available_teams_day})."
        )

    return errors


def _build_whatsapp_message(plan_df: pd.DataFrame, plan_date) -> str:
    """
    Build a plain-text WhatsApp message for the supervisor from a daily plan dataframe.

    Expected columns in plan_df:
    - villa_id
    - elevation
    - planned_teams
    - group (optional, used only for sorting)
    """
    if plan_df is None or plan_df.empty:
        return "No planned work for this date."

    df = plan_df.copy()

    # Normalize types
    df["villa_id"] = pd.to_numeric(df["villa_id"], errors="coerce")
    df["planned_teams"] = pd.to_numeric(df["planned_teams"], errors="coerce").fillna(0)

    # Drop rows with no villa or no elevation
    df = df.dropna(subset=["villa_id"])
    df["elevation"] = df["elevation"].astype(str).str.strip()
    df = df[df["elevation"] != ""]
    if df.empty:
        return "No planned work for this date."

    # Sort for nicer output: by group, then villa_id, then elevation
    if "group" in df.columns:
        df["group"] = df["group"].astype(str)
        df = df.sort_values(["group", "villa_id", "elevation"])
    else:
        df = df.sort_values(["villa_id", "elevation"])

    total_teams = df["planned_teams"].sum()

    lines = []
    lines.append(f"DAILY WORK PLAN – {pd.to_datetime(plan_date).date()}")
    lines.append("")

    for villa_id, group_df in df.groupby("villa_id"):
        lines.append(f"Villa {int(villa_id)}")
        for _, r in group_df.iterrows():
            elev = r["elevation"]
            teams = r["planned_teams"]
            lines.append(f"- {elev} → {int(teams)} teams")
        lines.append("")

    lines.append(f"Total planned teams: {int(total_teams)}")

    return "\n".join(lines).strip()


def render_daily_planning(calendar_df, scope_df, plan_df, config):
    st.header("Daily Planning")

    st.caption(
        """
        - Select a date and enter available teams for that day.
        - Click **Generate proposed plan** to let the engine allocate work (65/35, sequencing, clearance).
        - You can then **edit the plan**:
          - Add/remove rows.
          - Change villa/elevation using dropdowns.
          - Adjust planned teams and (optionally) planned m².
        - Use the **WhatsApp message** section to generate a supervisor-friendly message.
        - Finally click **Approve and save plan** to lock it.
        """
    )

    if scope_df is None or scope_df.empty:
        st.info("No scope loaded yet. Upload data first.")
        return

    # --- Date & capacity selection ---
    today = dt_date.today()
    plan_date = st.date_input("Plan date", value=today)

    # Default capacity: from calendar if present, else 55
    default_cap = 55
    if calendar_df is not None and not calendar_df.empty:
        cal = calendar_df.copy()
        cal["date"] = pd.to_datetime(cal["date"])
        row = cal[cal["date"] == pd.to_datetime(plan_date)]
        if not row.empty:
            try:
                default_cap = int(row["default_daily_capacity"].iloc[0])
            except Exception:
                pass

    available_teams = st.number_input(
        "Available teams for this date",
        min_value=1,
        step=1,
        value=default_cap,
        key="available_teams_input",  # explicit key so it can't get tangled with the table
    )

    # --- Generate proposed plan ---
    if "proposed_plan" not in st.session_state:
        st.session_state.proposed_plan = None
        st.session_state.proposed_plan_date = None

    col_gen, col_clear = st.columns(2)
    with col_gen:
        if st.button("Generate proposed plan"):
            plan_for_day = allocate_daily_plan(
                scope_df=scope_df,
                remaining_scope_df=scope_df,
                date=plan_date,
                available_teams=int(available_teams),
                config=config,
                calendar_df=calendar_df,
            )
            st.session_state.proposed_plan = plan_for_day
            st.session_state.proposed_plan_date = plan_date

    with col_clear:
        if st.button("Clear proposed plan"):
            st.session_state.proposed_plan = None
            st.session_state.proposed_plan_date = None

    proposed = st.session_state.proposed_plan
    proposed_date = st.session_state.proposed_plan_date

    if proposed is None or proposed.empty or proposed_date != plan_date:
        st.info("No proposed plan for this date yet. Click 'Generate proposed plan'.")
        return

    # --- Editable plan with dropdowns ---
    st.subheader("Edit Daily Plan (override if needed)")

    editable_df = proposed.copy()

    # Ensure required columns exist
    for col in [
        "date",
        "villa_id",
        "elevation",
        "planned_teams",
        "planned_from_carryover",
        "group",
        "available_teams_day",
    ]:
        if col not in editable_df.columns:
            if col == "date":
                editable_df[col] = pd.to_datetime(plan_date)
            elif col in ("planned_teams", "available_teams_day"):
                editable_df[col] = 0
            elif col == "planned_from_carryover":
                editable_df[col] = False
            elif col == "group":
                editable_df[col] = ""
            else:
                editable_df[col] = None

    # m² planning column (optional, for reporting)
    if "planned_m2" not in editable_df.columns:
        editable_df["planned_m2"] = None

    # Set base values for this plan date
    editable_df["date"] = pd.to_datetime(plan_date)
    editable_df["available_teams_day"] = int(available_teams)

    # Dropdown options from scope
    villa_options = sorted(
        scope_df["villa_id"].dropna().astype(int).unique().tolist()
    )
    elevation_options = sorted(
        scope_df["elevation"].dropna().astype(str).unique().tolist()
    )

    edited_plan = st.data_editor(
        editable_df,
        num_rows="dynamic",
        width="stretch",
        key="daily_plan_editor",
        column_config={
            "date": st.column_config.DateColumn(
                "Date",
                disabled=True,
                default=plan_date,
            ),
            "villa_id": st.column_config.SelectboxColumn(
                "Villa",
                options=villa_options,
            ),
            "elevation": st.column_config.SelectboxColumn(
                "Elevation",
                options=elevation_options,
            ),
            "group": st.column_config.TextColumn("Group", disabled=True),
            "planned_teams": st.column_config.NumberColumn("Planned Teams"),
            "planned_m2": st.column_config.NumberColumn(
                "Planned m²",
                help="Optional planned work in square meters for this line.",
            ),
            "planned_from_carryover": st.column_config.CheckboxColumn(
                "From Carryover", disabled=True
            ),
            "available_teams_day": st.column_config.NumberColumn(
                "Available Teams (day)", disabled=True
            ),
        },
    )

    # Ensure any NaT dates from new rows are set to plan_date
    if "date" in edited_plan.columns:
        edited_plan["date"] = pd.to_datetime(edited_plan["date"])
        edited_plan["date"] = edited_plan["date"].fillna(pd.to_datetime(plan_date))

    # --- WhatsApp supervisor message ---
    st.subheader("Supervisor WhatsApp Message")

    msg = _build_whatsapp_message(edited_plan, plan_date)
    st.text_area("Message preview", value=msg, height=200)

    # WhatsApp Web link (pre-filled text)
    encoded = urllib.parse.quote(msg)
    whatsapp_url = f"https://wa.me/?text={encoded}"
    st.markdown(
        f"[Open in WhatsApp with this message]({whatsapp_url})",
        help="Opens WhatsApp Web / App with the message pre-filled. You just need to choose the contact and send.",
    )

    st.markdown("---")

    # --- Approve & save ---
    if st.button("Approve and save plan"):
        df = edited_plan.copy()

        # Drop rows with no villa AND no elevation
        mask_non_empty = ~(
            df["villa_id"].isna() & df["elevation"].astype(str).str.strip().eq("")
        )
        df = df[mask_non_empty].copy()

        if df.empty:
            st.warning("No rows to save for this date.")
            return

        # Normalize types
        df["villa_id"] = pd.to_numeric(df["villa_id"], errors="coerce")
        df["planned_teams"] = pd.to_numeric(
            df["planned_teams"], errors="coerce"
        ).fillna(0)
        # planned_m2 is optional; if present, keep as numeric
        if "planned_m2" in df.columns:
            df["planned_m2"] = pd.to_numeric(
                df["planned_m2"], errors="coerce"
            ).fillna(0)

        df["date"] = pd.to_datetime(plan_date)
        df["available_teams_day"] = int(available_teams)

        # Re-derive group from scope (ignore any group values in the editor)
        scope_lookup = _build_scope_lookup(scope_df)
        groups = []
        for _, r in df.iterrows():
            key = (int(r["villa_id"]), str(r["elevation"]))
            scope_row = scope_lookup.get(key, {})
            grp = (
                scope_row.get("group", "other")
                if isinstance(scope_row, dict)
                else scope_row.get("group", "other")
            )
            groups.append(grp)
        df["group"] = groups

        # Validate against scope & capacity (NaN-safe now)
        errors = _validate_override(df, scope_df, int(available_teams))
        if errors:
            for e in errors:
                st.error(e)
            return

        # Build final plan schema
        base_cols = [
            "date",
            "villa_id",
            "elevation",
            "planned_teams",
            "planned_from_carryover",
            "group",
            "available_teams_day",
        ]
        # Keep planned_m2 if present so it is saved to the plan & Excel export
        if "planned_m2" in df.columns:
            base_cols.append("planned_m2")

        final_plan = df[base_cols].copy()

        # Merge into global plan_df: drop existing rows for this date, then append
        existing = plan_df.copy()
        if not existing.empty:
            existing["date"] = pd.to_datetime(existing["date"])
            existing = existing[existing["date"] != pd.to_datetime(plan_date)]

        new_plan_df = pd.concat([existing, final_plan], ignore_index=True)

        # Persist
        st.session_state.plan_df = new_plan_df

        st.success("Plan approved and saved for this date.")
