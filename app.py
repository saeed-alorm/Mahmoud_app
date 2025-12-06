import streamlit as st
import streamlit.components.v1 as components
import pandas as pd
from datetime import date as dt_date

from src.io_excel import load_data_file, save_to_excel_bytes
from src.data_models import (
    create_empty_calendar_df,
    create_empty_scope_df,
    create_empty_plan_df,
    create_empty_actuals_df,
    validate_and_prepare_scope_df,
)
from src.views_daily_planning import render_daily_planning
from src.views_actuals import render_actuals
from src.views_dashboard import render_dashboard
from src.views_scope import render_scope_editor
from src.planning_engine import DEFAULT_CONFIG
from src import db_sqlite


st.set_page_config(
    page_title="Mahmoud - Façade Planning",
    layout="wide",
)


def _init_state() -> None:
    """
    Initialize Streamlit session state.

    Priority:
    - Try to hydrate all dataframes from the SQLite backend (if it exists).
    - Else fall back to empty template dataframes from data_models.
    - Always ensure a config dict is present in session_state.
    """
    # Dataframes
    if (
        "calendar_df" not in st.session_state
        or "scope_df" not in st.session_state
        or "plan_df" not in st.session_state
        or "actuals_df" not in st.session_state
    ):
        # Try DB first
        try:
            db_sqlite.init_db()
            (
                calendar_df,
                scope_df,
                plan_df,
                actuals_df,
            ) = db_sqlite.load_all_data()
        except Exception:
            # Fallback to empty templates
            calendar_df = create_empty_calendar_df()
            scope_df = create_empty_scope_df()
            plan_df = create_empty_plan_df()
            actuals_df = create_empty_actuals_df()

        st.session_state.calendar_df = calendar_df
        st.session_state.scope_df = scope_df
        st.session_state.plan_df = plan_df
        st.session_state.actuals_df = actuals_df

    # Planning-engine configuration
    if "config" not in st.session_state:
        # Start from DEFAULT_CONFIG
        cfg = DEFAULT_CONFIG.copy()

        # If the DB layer exposes a builder, allow override (optional, backwards compatible)
        build_from_db = getattr(db_sqlite, "build_engine_config", None)
        if callable(build_from_db):
            try:
                cfg = build_from_db(DEFAULT_CONFIG)
            except Exception:
                # Soft failure: keep DEFAULT_CONFIG
                pass

        st.session_state.config = cfg


def scroll_to_top() -> None:
    """
    Small helper to nudge the UI to the top on rerun.
    Optional, but keeps navigation feeling snappier.
    """
    components.html(
        """
        <script>
        window.onload = function() {
            window.scrollTo(0, 0);
        };
        </script>
        """,
        height=0,
    )


def _render_upload_data() -> None:
    """
    Page: Upload / Download data.

    - Upload Excel/CSV with sheets: calendar, scope, plan, actuals
    - Preview what will be loaded
    - Save into SQLite
    - Download current DB contents as an Excel workbook
    """
    st.header("Upload / Download Data")

    # UX instructions for this page
    st.caption(
        """
        **How to use this page**

        1. Start from a template (download the current workbook below, or use the official starter file).
        2. Update the `scope` sheet with:
           - `villa_id`, `elevation`, `group` (`core` / `other` / future groups)
           - `teams_per_day`, `days`, `team_days_remaining`, and m² columns if applicable.
        3. (Optional) Update the `calendar` sheet with working days and `default_daily_capacity`.
        4. Upload the Excel here to refresh the planning engine.
        """
    )

    uploaded = st.file_uploader("Upload Excel/CSV", type=["xlsx", "xls", "csv"])
    if uploaded:
        dfs = load_data_file(uploaded)

        # Update session_state from uploaded sheets if present
        if "calendar" in dfs:
            st.session_state.calendar_df = dfs["calendar"]

        if "scope" in dfs:
            st.session_state.scope_df = validate_and_prepare_scope_df(dfs["scope"])

        if "plan" in dfs:
            st.session_state.plan_df = dfs["plan"]

        if "actuals" in dfs:
            st.session_state.actuals_df = dfs["actuals"]

        st.success("File loaded into memory. Preview below before saving to database.")

        st.subheader("Preview – Calendar")
        st.dataframe(st.session_state.calendar_df, use_container_width=True)

        st.subheader("Preview – Scope")
        st.dataframe(st.session_state.scope_df, use_container_width=True)

        st.subheader("Preview – Plan")
        st.dataframe(st.session_state.plan_df, use_container_width=True)

        st.subheader("Preview – Actuals")
        st.dataframe(st.session_state.actuals_df, use_container_width=True)

        if st.button("Save uploaded data to database"):
            try:
                db_sqlite.init_db()
                db_sqlite.save_all(
                    calendar_df=st.session_state.calendar_df,
                    scope_df=st.session_state.scope_df,
                    plan_df=st.session_state.plan_df,
                    actuals_df=st.session_state.actuals_df,
                )
                rebuild_from_scope = getattr(db_sqlite, "rebuild_config_from_scope", None)
                if callable(rebuild_from_scope):
                    if st.checkbox("Also rebuild configuration from scope (advanced)", value=False):
                        rebuild_from_scope()
                    st.info("Configuration rebuilt from scope. Existing mappings may have changed.")

               

                # Refresh in-memory from DB to be sure we see exactly what's persisted
                (
                    st.session_state.calendar_df,
                    st.session_state.scope_df,
                    st.session_state.plan_df,
                    st.session_state.actuals_df,
                ) = db_sqlite.load_all_data()

                # Refresh config if builder is available
                build_from_db = getattr(db_sqlite, "build_engine_config", None)
                if callable(build_from_db):
                    st.session_state.config = build_from_db(DEFAULT_CONFIG)

                st.success("Data saved to SQLite and in-memory state refreshed.")
            except Exception as e:
                st.error(f"Could not save to database: {e}")

    st.markdown("---")

    col1, col2 = st.columns(2)

    with col1:
        st.subheader("Current data snapshot")
        st.write(
            f"- Calendar rows: {len(st.session_state.calendar_df)}  \n"
            f"- Scope rows: {len(st.session_state.scope_df)}  \n"
            f"- Plan rows: {len(st.session_state.plan_df)}  \n"
            f"- Actuals rows: {len(st.session_state.actuals_df)}"
        )

    with col2:
        st.subheader("Download Current Data")
        bytes_xlsx = save_to_excel_bytes(
            calendar_df=st.session_state.calendar_df,
            scope_df=st.session_state.scope_df,
            plan_df=st.session_state.plan_df,
            actuals_df=st.session_state.actuals_df,
        )
        st.download_button(
            label="Download workbook",
            data=bytes_xlsx,
            file_name="mahmoud_data.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )


def main() -> None:
    _init_state()
    scroll_to_top()

    calendar_df = st.session_state.calendar_df
    scope_df = st.session_state.scope_df
    plan_df = st.session_state.plan_df
    actuals_df = st.session_state.actuals_df
    config = st.session_state.config

    st.sidebar.title("Mahmoud")
    page = st.sidebar.radio(
    "Navigate",
    ["Upload Data", "Scope Editor", "Daily Planning", "Actuals", "Dashboard", "Configuration"],
    index=0,
    )


    if page == "Upload Data":
        _render_upload_data()

    elif page == "Scope Editor":
        render_scope_editor(scope_df=scope_df)

    elif page == "Daily Planning":
        render_daily_planning(
            calendar_df=calendar_df,
            scope_df=scope_df,
            plan_df=plan_df,
            config=config,
        )

    elif page == "Actuals":
        render_actuals(
            plan_df=plan_df,
            actuals_df=actuals_df,
            scope_df=scope_df,
            calendar_df=calendar_df,
            config=config,
        )

    elif page == "Dashboard":
        render_dashboard(
            calendar_df=calendar_df,
            scope_df=scope_df,
            plan_df=plan_df,
            actuals_df=actuals_df,
        )

    elif page == "Configuration":
        try:
            from src.views_configuration import render_configuration

            render_configuration()
        except ImportError:
            st.error(
                "Configuration view is not available. "
                "Create src/views_configuration.py with a render_configuration() function."
            )


if __name__ == "__main__":
    main()
