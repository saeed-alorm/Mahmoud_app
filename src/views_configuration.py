# src/views_configuration.py
"""
Configuration management UI for Mahmoud.

This page lets (for now) any user:
- Inspect and edit workstreams (e.g. CORE / OTHER, later INTERNAL / EXTERNAL / GENERAL)
- Map villas to workstreams
- Manage the elevation catalogue and sequence

All edits are persisted into the SQLite config tables via db_sqlite.
"""

from __future__ import annotations

import streamlit as st
import pandas as pd

from src import db_sqlite
from src.planning_engine import DEFAULT_CONFIG


def _ensure_bool_int(col: pd.Series) -> pd.Series:
    """
    Normalise a "boolean-ish" column into 0/1 integers for SQLite.
    """
    if col is None:
        return pd.Series(dtype="int64")
    return col.fillna(0).astype(int)


def _refresh_engine_config() -> None:
    """
    Rebuild planning-engine configuration from DB and store it in session state.

    This ensures that after saving config (workstreams, villas, elevations),
    the daily planning logic actually uses the updated configuration.
    """
    build_from_db = getattr(db_sqlite, "build_engine_config", None)
    if callable(build_from_db):
        try:
            st.session_state["config"] = build_from_db(DEFAULT_CONFIG)
        except Exception:
            # Fail soft: DB is correct; engine will pick it up on next full reload.
            pass


def render_configuration() -> None:
    """
    Main entry point for the Configuration page.
    """
    st.header("Configuration")

    # Make sure DB and config schema exist
    db_sqlite.init_db()
    active_version = db_sqlite.get_active_config_version()
    st.caption(f"Active configuration version: **{active_version}**")

    st.markdown(
        """
        Use this page to control how the planning engine behaves:

        - **Workstreams** (e.g. CORE / OTHER) and their capacity split (weight ratios).
        - **Villas mapping** to workstreams.
        - **Elevations catalogue** and their sequence.

        Changes are stored in the database and used by the engine when generating plans.
        """
    )

    with st.expander("Advanced: rebuild configuration from current scope", expanded=False):
        st.markdown(
            """
            This button reads the **current scope table** and rebuilds configuration
            (workstreams, villa mappings, elevations) for the active version.

            It is mainly useful **after you load a completely new scope file** and want
            to bootstrap configuration quickly.

            ⚠️ It will reset workstream ratios to **equal values** for the detected
            groups (e.g. 0.5 / 0.5 for two groups).  
            After rebuilding, you should adjust the ratios in the Workstreams tab
            (for example, set CORE = 0.65 and OTHER = 0.35) and save.
            """
        )
        if st.button("Rebuild configuration from current scope", key="btn_rebuild_from_scope"):
            db_sqlite.rebuild_config_from_scope()
            st.success("Configuration rebuilt from scope for the active version.")
            # Rerun the app so the tabs reload fresh config
            try:
                st.rerun()
            except AttributeError:
                # On older Streamlit versions, user can manually switch tabs to refresh.
                pass

    tab_work, tab_villas, tab_elev = st.tabs(
        ["Workstreams (65/35 etc.)", "Villas mapping", "Elevations"]
    )

    # ------------------------------------------------------------------ #
    # 1) WORKSTREAMS (CORE/OTHER, later INTERNAL/EXTERNAL/GENERAL)
    # ------------------------------------------------------------------ #
    with tab_work:
        st.subheader("Workstreams and capacity split")

        ws_df = db_sqlite.load_config_workstreams(active_version)

        if ws_df.empty:
            st.info(
                "No workstreams configured yet for this version. "
                "Bootstrapping a default CORE / OTHER pair."
            )
            ws_df = pd.DataFrame(
                {
                    "code": ["CORE", "OTHER"],
                    "display_name": ["Core work", "Other work"],
                    "weight_ratio": [0.65, 0.35],
                    "sequence_order": [0, 1],
                    "is_active": [1, 1],
                }
            )

        # Ensure standard columns exist
        base_cols = ["code", "display_name", "weight_ratio", "sequence_order", "is_active"]
        for c in base_cols:
            if c not in ws_df.columns:
                if c == "weight_ratio":
                    ws_df[c] = 0.0
                elif c in ("sequence_order", "is_active"):
                    ws_df[c] = 0
                else:
                    ws_df[c] = ""

        ws_df = ws_df.reindex(columns=["id", "version_id"] + base_cols, fill_value=None)

        edited_ws = st.data_editor(
            ws_df,
            num_rows="dynamic",
            disabled=["id", "version_id"],
            use_container_width=True,
            key="config_ws_editor",
            column_config={
                "code": st.column_config.TextColumn(
                    "Code",
                    help="Short key, e.g. CORE, OTHER, INTERNAL, EXTERNAL",
                ),
                "display_name": st.column_config.TextColumn("Display name"),
                "weight_ratio": st.column_config.NumberColumn(
                    "Weight ratio",
                    help="Share of the total daily capacity (must sum to 1.0 over active rows)",
                    min_value=0.0,
                    max_value=1.0,
                ),
                "sequence_order": st.column_config.NumberColumn(
                    "Sequence order",
                    help="Lower numbers are prioritised when allocating.",
                ),
                "is_active": st.column_config.CheckboxColumn("Active"),
            },
        )

        if st.button("Save workstreams", key="btn_save_ws"):
            df = edited_ws.copy()

            # Basic hygiene
            df["code"] = df["code"].astype(str).str.strip()
            df["display_name"] = df["display_name"].astype(str).str.strip()
            df["weight_ratio"] = pd.to_numeric(df["weight_ratio"], errors="coerce").fillna(0.0)
            df["sequence_order"] = pd.to_numeric(
                df["sequence_order"], errors="coerce"
            ).fillna(0).astype(int)
            df["is_active"] = _ensure_bool_int(df["is_active"])

            # Remove empty codes
            df = df[df["code"] != ""].copy()

            # Validate weight sum over active rows
            active_rows = df[df["is_active"] == 1]
            total_ratio = float(active_rows["weight_ratio"].sum()) if not active_rows.empty else 0.0

            if abs(total_ratio - 1.0) > 1e-6:
                st.error(
                    f"Sum of weight_ratio over active rows must be 1.0, "
                    f"got {total_ratio:.4f}. Adjust the numbers and try again."
                )
            else:
                db_sqlite.save_config_workstreams(df, active_version)

                # Refresh engine config in session so daily planning uses new ratios
                _refresh_engine_config()

                st.success(
                    "Workstreams saved. Engine will use these ratios "
                    "(e.g. replacing 65/35)."
                )

    # ------------------------------------------------------------------ #
    # 2) VILLAS → WORKSTREAMS
    # ------------------------------------------------------------------ #
    with tab_villas:
        st.subheader("Villas mapped to workstreams")

        villas_df = db_sqlite.load_config_villas(active_version)

        if villas_df.empty:
            st.info(
                "No villa mappings found for this version. "
                "They were initially bootstrapped from scope (group → CORE/OTHER). "
                "You can edit or add mappings here."
            )
            villas_df = pd.DataFrame(
                {
                    "villa_id": [],
                    "workstream_code": [],
                    "sequence_order": [],
                    "is_active": [],
                }
            )

        base_cols = ["villa_id", "workstream_code", "sequence_order", "is_active"]
        for c in base_cols:
            if c not in villas_df.columns:
                if c in ("sequence_order", "is_active"):
                    villas_df[c] = 0
                else:
                    villas_df[c] = None

        villas_df = villas_df.reindex(
            columns=["id", "version_id"] + base_cols,
            fill_value=None,
        )

        edited_villas = st.data_editor(
            villas_df,
            num_rows="dynamic",
            disabled=["id", "version_id"],
            use_container_width=True,
            key="config_villas_editor",
            column_config={
                "villa_id": st.column_config.NumberColumn(
                    "Villa ID",
                    help="Numeric ID used in scope and planning.",
                ),
                "workstream_code": st.column_config.TextColumn(
                    "Workstream",
                    help="Must match a workstream code above, e.g. CORE / OTHER / INTERNAL / EXTERNAL.",
                ),
                "sequence_order": st.column_config.NumberColumn(
                    "Sequence order",
                    help="Optional: control villa ordering within a workstream.",
                ),
                "is_active": st.column_config.CheckboxColumn("Active"),
            },
        )

        if st.button("Save villas mapping", key="btn_save_villas"):
            df = edited_villas.copy()

            # Basic validation
            df["villa_id"] = pd.to_numeric(df["villa_id"], errors="coerce")
            df["sequence_order"] = pd.to_numeric(
                df["sequence_order"], errors="coerce"
            ).fillna(0).astype(int)
            df["is_active"] = _ensure_bool_int(df["is_active"])
            df["workstream_code"] = df["workstream_code"].astype(str).str.strip()

            # Drop rows without villa_id or workstream_code
            df = df[~df["villa_id"].isna()].copy()
            df = df[df["workstream_code"] != ""].copy()

            if df.empty:
                st.error("You must have at least one valid row with villa_id and workstream_code.")
            else:
                db_sqlite.save_config_villas(df, active_version)

                # Refresh engine config in session so villa → workstream changes apply
                _refresh_engine_config()

                st.success("Villa → workstream mappings saved. Engine configuration updated.")

        # ------------------------------------------------------------------ #
    # 3) ELEVATIONS CATALOGUE & SEQUENCE
    # ------------------------------------------------------------------ #
    with tab_elev:
        st.subheader("Elevations catalogue and sequence")

        elev_df = db_sqlite.load_config_elevations(active_version)

        if elev_df.empty:
            st.info(
                "No elevations configured yet. They were initially bootstrapped "
                "from distinct elevations in scope. You can edit or add new ones."
            )
            elev_df = pd.DataFrame(
                {
                    "code": [],
                    "display_name": [],
                    "management_name": [],
                    "sequence_order": [],
                    "max_teams": [],
                    "is_active": [],
                }
            )

        base_cols = [
            "code",
            "display_name",
            "management_name",
            "sequence_order",
            "max_teams",
            "is_active",
        ]
        for c in base_cols:
            if c not in elev_df.columns:
                if c in ("sequence_order", "is_active"):
                    elev_df[c] = 0
                elif c == "max_teams":
                    elev_df[c] = None  # None/0 = no special limit
                elif c == "display_name":
                    elev_df[c] = elev_df.get("code", "")
                else:
                    elev_df[c] = ""

        elev_df = elev_df.reindex(
            columns=["id", "version_id"] + base_cols,
            fill_value=None,
        )

        edited_elev = st.data_editor(
            elev_df,
            num_rows="dynamic",
            disabled=["id", "version_id"],
            use_container_width=True,
            key="config_elev_editor",
            column_config={
                "code": st.column_config.TextColumn(
                    "Code",
                    help="Internal key used by engine, must match elevation in scope (e.g. E1, E2, columns...)",
                ),
                "display_name": st.column_config.TextColumn(
                    "Display name",
                    help="How it appears in the UI (can be more descriptive).",
                ),
                "management_name": st.column_config.TextColumn(
                    "Management name",
                    help="Name as in management spreadsheet, if different.",
                ),
                "sequence_order": st.column_config.NumberColumn(
                    "Sequence order",
                    help="Lower numbers are scheduled earlier within their workstream.",
                ),
                "max_teams": st.column_config.NumberColumn(
                    "Max teams",
                    help="Maximum teams allowed on this elevation in one day. "
                         "Leave blank or 0 for no special limit.",
                    min_value=0,
                ),
                "is_active": st.column_config.CheckboxColumn("Active"),
            },
        )

        if st.button("Save elevations", key="btn_save_elev"):
            df = edited_elev.copy()
            df["code"] = df["code"].astype(str).str.strip()
            df["display_name"] = df["display_name"].astype(str).str.strip()
            df["management_name"] = df["management_name"].astype(str).str.strip()
            df["sequence_order"] = pd.to_numeric(
                df["sequence_order"], errors="coerce"
            ).fillna(0).astype(int)
            df["max_teams"] = pd.to_numeric(
                df["max_teams"], errors="coerce"
            ).fillna(0).astype(int)
            df["is_active"] = _ensure_bool_int(df["is_active"])

            # Drop rows without code
            df = df[df["code"] != ""].copy()

            if df.empty:
                st.error("You must have at least one elevation with a non-empty code.")
            else:
                db_sqlite.save_config_elevations(df, active_version)
                st.success("Elevations configuration saved.")
