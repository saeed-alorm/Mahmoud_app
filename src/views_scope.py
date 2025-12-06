# src/views_scope.py

import streamlit as st
import pandas as pd

from src.data_models import validate_and_prepare_scope_df
from src import db_sqlite


def render_scope_editor(scope_df: pd.DataFrame) -> None:
    st.header("Scope Editor")

    st.caption(
        """
        - This page lets you edit the **scope table** stored in SQLite.
        - Changes here will **update the database directly** (no Excel upload needed).
        - Configuration (workstreams / villas / elevations) is **not** rebuilt automatically.
          Use the Configuration page if you want to rebuild or adjust mapping.
        """
    )

    if scope_df is None or scope_df.empty:
        st.info("Scope is currently empty. You can start from a template and add rows.")
        editable = pd.DataFrame(columns=[
            "villa_id",
            "elevation",
            "group",
            "sequence_order",
            "teams_per_day",
            "days",
            "team_days_total",
            "team_days_remaining",
            "m2_total",
            "m2_remaining",
            "carryover_td",
            "is_extra_scope",
            "note",
        ])
    else:
        editable = scope_df.copy()

    edited = st.data_editor(
        editable,
        num_rows="dynamic",
        use_container_width=True,
        key="scope_editor_table",
    )

    st.markdown("---")

    if st.button("Save scope to database"):
        # Normalize + validate before saving
        cleaned = validate_and_prepare_scope_df(edited)

        try:
            db_sqlite.save_scope(cleaned)
            # Refresh in-memory copy
            _, scope_new, _, _ = db_sqlite.load_all_data()
            st.session_state.scope_df = scope_new

            st.success("Scope saved to SQLite and in-memory state refreshed.")
            st.info(
                "If you added new villas or elevations, review the Configuration page "
                "to map them correctly to workstreams and sequences."
            )
        except Exception as e:
            st.error(f"Could not save scope: {e}")
