# src/db_sqlite.py
import sqlite3
from pathlib import Path
from typing import Tuple, Optional
from datetime import datetime

import pandas as pd

from src.data_models import (
    create_empty_calendar_df,
    create_empty_scope_df,
    create_empty_plan_df,
    create_empty_actuals_df,
    validate_and_prepare_scope_df,  # normalize scope on load
)

DB_PATH = Path("mahmoud.db")


# ---------------------------------------------------------------------------
# Low-level helpers
# ---------------------------------------------------------------------------


def get_connection() -> sqlite3.Connection:
    """
    Open a SQLite connection.
    """
    return sqlite3.connect(DB_PATH.as_posix())


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    cur = conn.cursor()
    cur.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    )
    return cur.fetchone() is not None


def _column_exists(conn: sqlite3.Connection, table: str, column: str) -> bool:
    cur = conn.cursor()
    cur.execute(f"PRAGMA table_info({table})")
    rows = cur.fetchall()
    # row format: (cid, name, type, notnull, dflt_value, pk)
    return any(r[1] == column for r in rows)


# ---------------------------------------------------------------------------
# DB initialisation & schema
# ---------------------------------------------------------------------------


def init_db() -> None:
    """
    Ensure DB file exists and tables are created if needed.

    For the four main data tables (calendar, scope, plan, actuals) we keep
    schema simple and compatible with current DataFrames (including m² fields).

    We also own the configuration tables for workstreams, villas and elevations.
    """
    conn = get_connection()
    cur = conn.cursor()

    # calendar
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS calendar (
            date TEXT PRIMARY KEY,
            is_working_day INTEGER,
            default_daily_capacity INTEGER
        )
        """
    )

    # scope (includes m² columns)
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS scope (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            villa_id INTEGER,
            elevation TEXT,
            "group" TEXT,
            sequence_order INTEGER,
            teams_per_day INTEGER,
            days INTEGER,
            team_days_total REAL,
            team_days_remaining REAL,
            m2_total REAL,
            m2_remaining REAL,
            carryover_td REAL,
            is_extra_scope INTEGER,
            note TEXT
        )
        """
    )

    # plan
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS plan (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            date TEXT,
            villa_id INTEGER,
            elevation TEXT,
            planned_teams REAL,
            planned_from_carryover INTEGER,
            "group" TEXT,
            available_teams_day INTEGER,
            planned_m2 REAL
        )
        """
    )

    # actuals
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS actuals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            date TEXT,
            villa_id INTEGER,
            elevation TEXT,
            actual_teams REAL,
            actual_team_days REAL,
            actual_m2 REAL,
            evaluation_pct REAL,
            is_unplanned INTEGER,
            notes TEXT
        )
        """
    )

    # configuration schema + config_version columns
    _ensure_config_schema(conn)

    conn.commit()
    conn.close()


def _ensure_config_schema(conn: sqlite3.Connection) -> None:
    """
    Create / migrate configuration tables and config_version columns.
    """
    cur = conn.cursor()

    # Version header
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS engine_config_versions (
            version_id   TEXT PRIMARY KEY,
            created_at   TEXT NOT NULL,
            description  TEXT,
            is_active    INTEGER NOT NULL DEFAULT 0
        )
        """
    )

    # Workstreams (CORE / OTHER / later INTERNAL / EXTERNAL / GENERAL...)
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS config_workstreams (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            version_id     TEXT NOT NULL,
            code           TEXT NOT NULL,
            display_name   TEXT NOT NULL,
            weight_ratio   REAL NOT NULL,
            sequence_order INTEGER NOT NULL DEFAULT 0,
            is_active      INTEGER NOT NULL DEFAULT 1,
            FOREIGN KEY(version_id) REFERENCES engine_config_versions(version_id)
        )
        """
    )

    # Elevations catalogue
        # Elevations catalogue
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS config_elevations (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            version_id      TEXT NOT NULL,
            code            TEXT NOT NULL,
            display_name    TEXT NOT NULL,
            management_name TEXT,
            sequence_order  INTEGER NOT NULL DEFAULT 0,
            max_teams       INTEGER,
            is_active       INTEGER NOT NULL DEFAULT 1,
            FOREIGN KEY(version_id) REFERENCES engine_config_versions(version_id)
        )
        """
    )

    # Ensure new column exists on older DBs
    if _table_exists(conn, "config_elevations") and not _column_exists(conn, "config_elevations", "max_teams"):
        cur.execute("ALTER TABLE config_elevations ADD COLUMN max_teams INTEGER")


    # Villas-to-workstream mapping
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS config_villas (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            version_id      TEXT NOT NULL,
            villa_id        INTEGER NOT NULL,
            workstream_code TEXT NOT NULL,
            sequence_order  INTEGER NOT NULL DEFAULT 0,
            is_active       INTEGER NOT NULL DEFAULT 1,
            FOREIGN KEY(version_id) REFERENCES engine_config_versions(version_id)
        )
        """
    )

    # Tag plan + actuals with config_version if needed
    for table in ("plan", "actuals"):
        if _table_exists(conn, table) and not _column_exists(conn, table, "config_version"):
            cur.execute(f"ALTER TABLE {table} ADD COLUMN config_version TEXT")

    conn.commit()

    # Ensure at least one configuration exists
    _ensure_initial_config(conn)


# ---------------------------------------------------------------------------
# Helper for unique elevations
# ---------------------------------------------------------------------------


def _compute_unique_elevations(scope_df: pd.DataFrame) -> pd.DataFrame:
    """
    Return a dataframe with ONE row per elevation.

    - elevation: unique name (string, trimmed)
    - sequence_order: the minimum sequence_order seen for that elevation
      (falls back to 0 if not present).
    """
    df = scope_df.copy()

    if "elevation" not in df.columns:
        return pd.DataFrame(columns=["elevation", "sequence_order"])

    if "sequence_order" not in df.columns:
        df["sequence_order"] = 0

    df["elevation"] = df["elevation"].fillna("").astype(str).str.strip()
    df = df[df["elevation"] != ""]

    if df.empty:
        return pd.DataFrame(columns=["elevation", "sequence_order"])

    df = df[["elevation", "sequence_order"]].copy()
    df["sequence_order"] = pd.to_numeric(df["sequence_order"], errors="coerce").fillna(0).astype(int)
    df = df.sort_values(["elevation", "sequence_order"])

    unique_elev = df.groupby("elevation", as_index=False).first()
    return unique_elev


# ---------------------------------------------------------------------------
# Initial config bootstrap
# ---------------------------------------------------------------------------


def _ensure_initial_config(conn: sqlite3.Connection) -> None:
    """
    If there is no configuration yet, bootstrap a v1.0.0 config from
    the existing scope table.

    Behaviour (aligned with scope):
    - Workstreams: one per distinct `group` in scope.
        * group 'core'   → code 'CORE'
        * group 'other'  → code 'OTHER'
        * anything else  → code = UPPER(group) with spaces -> '_'
      Initial ratios are equal (1 / N); they can be edited later in UI.
    - Villas: one row per (villa_id, group), mapping to the corresponding workstream.
    - Elevations: distinct `elevation` values (one row per name), ordered by
      `sequence_order` if present (otherwise by index).
    """
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM engine_config_versions")
    (count_versions,) = cur.fetchone()
    if count_versions > 0:
        return

    version_id = "v1.0.0"
    cur.execute(
        """
        INSERT INTO engine_config_versions (version_id, created_at, description, is_active)
        VALUES (?, ?, ?, 1)
        """,
        (
            version_id,
            datetime.utcnow().isoformat(timespec="seconds"),
            "Bootstrap config from existing scope",
        ),
    )

    # Read whatever scope exists (if any)
    try:
        scope_df = pd.read_sql("SELECT * FROM scope", conn)
    except Exception:
        scope_df = create_empty_scope_df()

    # Ensure expected columns exist
    if "group" not in scope_df.columns:
        scope_df["group"] = ""
    if "sequence_order" not in scope_df.columns:
        scope_df["sequence_order"] = 0
    if "elevation" not in scope_df.columns:
        scope_df["elevation"] = ""
    if "villa_id" not in scope_df.columns:
        scope_df["villa_id"] = None

    scope_df["group"] = scope_df["group"].fillna("").astype(str)
    scope_df["elevation"] = scope_df["elevation"].fillna("").astype(str)

    # 1) WORKSTREAMS FROM DISTINCT GROUPS
    groups = (
        scope_df["group"]
        .astype(str)
        .str.strip()
        .replace("", pd.NA)
        .dropna()
        .unique()
        .tolist()
    )

    workstreams_rows = []

    if groups:
        n = len(groups)
        equal_ratio = 1.0 / float(n) if n > 0 else 1.0
        for idx, g in enumerate(sorted(groups)):
            g_str = str(g).strip()
            g_lower = g_str.lower()
            if g_lower == "core":
                code = "CORE"
            elif g_lower == "other":
                code = "OTHER"
            else:
                code = g_str.upper().replace(" ", "_")
            display_name = g_str
            workstreams_rows.append(
                (version_id, code, display_name, equal_ratio, idx, 1)
            )
    else:
        # Fallback: if no groups at all, keep old CORE/OTHER behaviour
        workstreams_rows = [
            (version_id, "CORE", "Core work", 0.65, 0, 1),
            (version_id, "OTHER", "Other work", 0.35, 1, 1),
        ]

    cur.executemany(
        """
        INSERT INTO config_workstreams (
            version_id, code, display_name, weight_ratio, sequence_order, is_active
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        workstreams_rows,
    )

    def _group_to_ws_code(g: str) -> str:
        g = str(g).strip()
        gl = g.lower()
        if gl == "core":
            return "CORE"
        if gl == "other":
            return "OTHER"
        return g.upper().replace(" ", "_")

    # 2) VILLAS FROM scope.villa_id (UNIQUE)
    if not scope_df.empty:
        villas_rows = []
        uniq_villas = (
            scope_df[["villa_id", "group"]]
            .dropna(subset=["villa_id"])
            .drop_duplicates()
        )

        for _, r in uniq_villas.iterrows():
            try:
                villa_id = int(r["villa_id"])
            except Exception:
                continue
            grp = str(r["group"]).strip()
            ws_code = _group_to_ws_code(grp)
            villas_rows.append((version_id, villa_id, ws_code, 0, 1))

        if villas_rows:
            cur.executemany(
                """
                INSERT INTO config_villas (
                    version_id, villa_id, workstream_code, sequence_order, is_active
                ) VALUES (?, ?, ?, ?, ?)
                """,
                villas_rows,
            )

        # 3) ELEVATIONS FROM scope.elevation (ONE ROW PER NAME)
        elev_rows = []
        elevations = _compute_unique_elevations(scope_df)

        for i, r in enumerate(elevations.itertuples(index=False)):
            code = str(r.elevation)
            try:
                seq = int(r.sequence_order)
            except Exception:
                seq = i
            elev_rows.append((version_id, code, code, code, seq, 1))

        if elev_rows:
            cur.executemany(
                """
                INSERT INTO config_elevations (
                    version_id, code, display_name, management_name, sequence_order, is_active
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                elev_rows,
            )

    conn.commit()


# ---------------------------------------------------------------------------
# Configuration public API
# ---------------------------------------------------------------------------


def get_active_config_version(conn: Optional[sqlite3.Connection] = None) -> str:
    own = conn is None
    if own:
        conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT version_id FROM engine_config_versions WHERE is_active = 1 "
            "ORDER BY created_at DESC LIMIT 1"
        )
        row = cur.fetchone()
        if row:
            return row[0]

        cur.execute("SELECT version_id FROM engine_config_versions ORDER BY created_at DESC LIMIT 1")
        row = cur.fetchone()
        if row:
            return row[0]

        # Last resort: initialise config and try again
        if own:
            _ensure_initial_config(conn)
            cur.execute("SELECT version_id FROM engine_config_versions ORDER BY created_at DESC LIMIT 1")
            row = cur.fetchone()
            if row:
                return row[0]
        return "v1.0.0"
    finally:
        if own and conn is not None:
            conn.close()


def set_active_config_version(version_id: str) -> None:
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute("UPDATE engine_config_versions SET is_active = 0")
        cur.execute(
            "UPDATE engine_config_versions SET is_active = 1 WHERE version_id = ?",
            (version_id,),
        )
        conn.commit()
    finally:
        conn.close()


def load_config_workstreams(version_id: Optional[str] = None) -> pd.DataFrame:
    conn = get_connection()
    try:
        if version_id is None:
            version_id = get_active_config_version(conn)
        df = pd.read_sql(
            "SELECT * FROM config_workstreams WHERE version_id = ? "
            "ORDER BY sequence_order, code",
            conn,
            params=(version_id,),
        )
        return df
    finally:
        conn.close()


def load_config_villas(version_id: Optional[str] = None) -> pd.DataFrame:
    conn = get_connection()
    try:
        if version_id is None:
            version_id = get_active_config_version(conn)
        df = pd.read_sql(
            "SELECT * FROM config_villas WHERE version_id = ? "
            "ORDER BY sequence_order, villa_id",
            conn,
            params=(version_id,),
        )
        return df
    finally:
        conn.close()


def load_config_elevations(version_id: Optional[str] = None) -> pd.DataFrame:
    conn = get_connection()
    try:
        if version_id is None:
            version_id = get_active_config_version(conn)
        df = pd.read_sql(
            "SELECT * FROM config_elevations WHERE version_id = ? "
            "ORDER BY sequence_order, code",
            conn,
            params=(version_id,),
        )
        return df
    finally:
        conn.close()


def save_config_workstreams(df: pd.DataFrame, version_id: str) -> None:
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute("DELETE FROM config_workstreams WHERE version_id = ?", (version_id,))
        conn.commit()

        df_to_save = df.copy()
        df_to_save["version_id"] = version_id
        if "id" in df_to_save.columns:
            df_to_save = df_to_save.drop(columns=["id"])
        df_to_save.to_sql("config_workstreams", conn, if_exists="append", index=False)
        conn.commit()
    finally:
        conn.close()


def save_config_villas(df: pd.DataFrame, version_id: str) -> None:
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute("DELETE FROM config_villas WHERE version_id = ?", (version_id,))
        conn.commit()

        df_to_save = df.copy()
        df_to_save["version_id"] = version_id
        if "id" in df_to_save.columns:
            df_to_save = df_to_save.drop(columns=["id"])
        df_to_save.to_sql("config_villas", conn, if_exists="append", index=False)
        conn.commit()
    finally:
        conn.close()


def save_config_elevations(df: pd.DataFrame, version_id: str) -> None:
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute("DELETE FROM config_elevations WHERE version_id = ?", (version_id,))
        conn.commit()

        df_to_save = df.copy()
        df_to_save["version_id"] = version_id
        if "id" in df_to_save.columns:
            df_to_save = df_to_save.drop(columns=["id"])
        df_to_save.to_sql("config_elevations", conn, if_exists="append", index=False)
        conn.commit()
    finally:
        conn.close()

def rebuild_config_from_scope(version_id: Optional[str] = None) -> None:
    """
    Rebuild configuration tables (workstreams, villas, elevations) for a given
    version_id based on the current contents of the scope table.

    Behaviour:
    - Workstreams: created from distinct `group` values in scope with **equal ratios**,
      but **sequence_order = 0** for all rows (user decides the real order in UI).
    - Villas: one per (villa_id, group) → workstream_code, with sequence_order = 0.
    - Elevations: distinct `elevation` values, with sequence_order = 0.

    This is used after uploading a new workbook so that config follows the new scope,
    but ordering is fully controlled in the Configuration page.
    """
    conn = get_connection()
    try:
        cur = conn.cursor()
        # Determine target version
        if version_id is None:
            version_id = get_active_config_version(conn)

        # Ensure there is a version header row
        cur.execute(
            "SELECT COUNT(*) FROM engine_config_versions WHERE version_id = ?",
            (version_id,),
        )
        (count_version,) = cur.fetchone()
        if count_version == 0:
            cur.execute(
                """
                INSERT INTO engine_config_versions (version_id, created_at, description, is_active)
                VALUES (?, ?, ?, 1)
                """,
                (
                    version_id,
                    datetime.utcnow().isoformat(timespec="seconds"),
                    "Rebuilt config from scope",
                ),
            )

        # Clear existing config rows for this version
        cur.execute("DELETE FROM config_workstreams WHERE version_id = ?", (version_id,))
        cur.execute("DELETE FROM config_villas      WHERE version_id = ?", (version_id,))
        cur.execute("DELETE FROM config_elevations  WHERE version_id = ?", (version_id,))

        # Load scope
        try:
            scope_df = pd.read_sql("SELECT * FROM scope", conn)
        except Exception:
            scope_df = create_empty_scope_df()

        if scope_df.empty:
            conn.commit()
            return

        # Normalise required columns
        if "group" not in scope_df.columns:
            scope_df["group"] = ""
        if "sequence_order" not in scope_df.columns:
            scope_df["sequence_order"] = 0
        if "elevation" not in scope_df.columns:
            scope_df["elevation"] = ""
        if "villa_id" not in scope_df.columns:
            scope_df["villa_id"] = None

        scope_df["group"] = scope_df["group"].fillna("").astype(str)
        scope_df["elevation"] = scope_df["elevation"].fillna("").astype(str)

        # ------------------------------------------------------------------ #
        # 1) WORKSTREAMS FROM DISTINCT GROUPS
        # ------------------------------------------------------------------ #
        groups = (
            scope_df["group"]
            .astype(str)
            .str.strip()
            .replace("", pd.NA)
            .dropna()
            .unique()
            .tolist()
        )

        ws_rows = []
        if groups:
            n = len(groups)
            equal_ratio = 1.0 / float(n) if n > 0 else 1.0
            for g in sorted(groups):
                g_str = str(g).strip()
                g_lower = g_str.lower()
                if g_lower == "core":
                    code = "CORE"
                elif g_lower == "other":
                    code = "OTHER"
                else:
                    code = g_str.upper().replace(" ", "_")

                display_name = g_str
                # 🔑 sequence_order = 0 (user defines the real order)
                ws_rows.append(
                    (version_id, code, display_name, equal_ratio, 0, 1)
                )
        else:
            # Fallback: if no groups, keep classic CORE/OTHER but with seq=0
            ws_rows = [
                (version_id, "CORE",  "Core work",  0.65, 0, 1),
                (version_id, "OTHER", "Other work", 0.35, 0, 1),
            ]

        cur.executemany(
            """
            INSERT INTO config_workstreams (
                version_id, code, display_name, weight_ratio, sequence_order, is_active
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            ws_rows,
        )

        def _group_to_ws_code(g: str) -> str:
            g = str(g).strip()
            gl = g.lower()
            if gl == "core":
                return "CORE"
            if gl == "other":
                return "OTHER"
            return g.upper().replace(" ", "_")

        # ------------------------------------------------------------------ #
        # 2) VILLAS FROM scope.villa_id (UNIQUE)
        # ------------------------------------------------------------------ #
        villas_rows = []
        uniq_villas = (
            scope_df[["villa_id", "group"]]
            .dropna(subset=["villa_id"])
            .drop_duplicates()
        )
        for _, r in uniq_villas.iterrows():
            try:
                villa_id = int(r["villa_id"])
            except Exception:
                continue
            grp = str(r["group"]).strip()
            ws_code = _group_to_ws_code(grp)
            # 🔑 sequence_order = 0; user sets ordering per workstream
            villas_rows.append((version_id, villa_id, ws_code, 0, 1))

        if villas_rows:
            cur.executemany(
                """
                INSERT INTO config_villas (
                    version_id, villa_id, workstream_code, sequence_order, is_active
                ) VALUES (?, ?, ?, ?, ?)
                """,
                villas_rows,
            )

        # ------------------------------------------------------------------ #
        # 3) ELEVATIONS FROM scope.elevation (UNIQUE)
        # ------------------------------------------------------------------ #
        elev_rows = []
        elevations = (
            scope_df[["elevation", "sequence_order"]]
            .dropna(subset=["elevation"])
            .drop_duplicates()
        )
        for r in elevations.itertuples(index=False):
            code = str(r.elevation)
            # 🔑 sequence_order = 0; user defines the full elevation sequence in UI
            elev_rows.append((version_id, code, code, code, 0, 1))

        if elev_rows:
            cur.executemany(
                """
                INSERT INTO config_elevations (
                    version_id, code, display_name, management_name, sequence_order, is_active
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                elev_rows,
            )

        conn.commit()
    finally:
        conn.close()


def build_engine_config(base_config: Optional[dict] = None) -> dict:
    """
    Build a planning-engine config dict based on the *active* configuration
    stored in the database.

    The returned dict is compatible with the previous DEFAULT_CONFIG keys:
    - core_ratio
    - other_ratio
    - core_villas
    - other_villas
    - elevation_sequence

    If configuration tables are empty or incomplete, fall back to base_config.
    """
    config = dict(base_config or {})

    conn = get_connection()
    try:
        version_id = get_active_config_version(conn)
        ws_df = pd.read_sql(
            "SELECT * FROM config_workstreams WHERE version_id = ? AND is_active = 1",
            conn,
            params=(version_id,),
        )
        villas_df = pd.read_sql(
            "SELECT * FROM config_villas WHERE version_id = ? AND is_active = 1",
            conn,
            params=(version_id,),
        )
        elev_df = pd.read_sql(
            "SELECT * FROM config_elevations WHERE version_id = ? AND is_active = 1",
            conn,
            params=(version_id,),
        )
    finally:
        conn.close()

    if ws_df.empty:
        return config  # nothing to override

    ws_df = ws_df.copy()
    ws_df["code"] = ws_df["code"].astype(str)
    ratios = {row.code: float(row.weight_ratio) for row in ws_df.itertuples(index=False)}

    if "CORE" in ratios:
        config["core_ratio"] = ratios["CORE"]
    if "OTHER" in ratios:
        config["other_ratio"] = ratios["OTHER"]

    # Villas
    if not villas_df.empty:
        villas_df = villas_df.copy()
        villas_df["workstream_code"] = villas_df["workstream_code"].astype(str)

        core_villas = (
            villas_df.loc[villas_df["workstream_code"] == "CORE", "villa_id"]
            .dropna()
            .astype(int)
            .unique()
            .tolist()
        )
        other_villas = (
            villas_df.loc[villas_df["workstream_code"] == "OTHER", "villa_id"]
            .dropna()
            .astype(int)
            .unique()
            .tolist()
        )

        # Preserve previous ordering semantics:
        core_villas = sorted(core_villas, reverse=True)
        other_villas = sorted(other_villas)

        config["core_villas"] = core_villas
        config["other_villas"] = other_villas

        # Elevation sequence + per-elevation max teams (optional)
    if not elev_df.empty:
        elev_df = elev_df.copy()
        elev_df = elev_df.sort_values(["sequence_order", "code"])
        sequence = elev_df["code"].astype(str).tolist()
        if sequence:
            config["elevation_sequence"] = sequence

        # Optional: max teams per elevation (if column exists and > 0)
        if "max_teams" in elev_df.columns:
            elev_df["max_teams"] = pd.to_numeric(
                elev_df["max_teams"], errors="coerce"
            )
            elevation_max_teams = {
                str(row.code): int(row.max_teams)
                for row in elev_df.itertuples(index=False)
                if pd.notna(row.max_teams) and row.max_teams > 0
            }
            if elevation_max_teams:
                config["elevation_max_teams"] = elevation_max_teams

    return config


# ---------------------------------------------------------------------------
# Load / save for main dataframes
# ---------------------------------------------------------------------------


def load_all_data() -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """
    Load calendar, scope, plan, actuals into DataFrames.
    If DB or tables are missing, return empty templates.

    Scope is passed through validate_and_prepare_scope_df so that
    new columns (like m² fields) are always present.
    """
    if not DB_PATH.exists():
        return (
            create_empty_calendar_df(),
            create_empty_scope_df(),
            create_empty_plan_df(),
            create_empty_actuals_df(),
        )

    conn = get_connection()

    # calendar
    if _table_exists(conn, "calendar"):
        calendar_df = pd.read_sql("SELECT * FROM calendar", conn)
        if not calendar_df.empty and "date" in calendar_df.columns:
            calendar_df["date"] = pd.to_datetime(calendar_df["date"])
    else:
        calendar_df = create_empty_calendar_df()

    # scope
    if _table_exists(conn, "scope"):
        scope_df = pd.read_sql("SELECT * FROM scope", conn)
        if not scope_df.empty:
            scope_df = validate_and_prepare_scope_df(scope_df)
        else:
            scope_df = create_empty_scope_df()
    else:
        scope_df = create_empty_scope_df()

    # plan
    if _table_exists(conn, "plan"):
        plan_df = pd.read_sql("SELECT * FROM plan", conn)
        if not plan_df.empty and "date" in plan_df.columns:
            plan_df["date"] = pd.to_datetime(plan_df["date"])
    else:
        plan_df = create_empty_plan_df()

    # actuals
    if _table_exists(conn, "actuals"):
        actuals_df = pd.read_sql("SELECT * FROM actuals", conn)
        if not actuals_df.empty and "date" in actuals_df.columns:
            actuals_df["date"] = pd.to_datetime(actuals_df["date"])
    else:
        actuals_df = create_empty_actuals_df()

    conn.close()
    return calendar_df, scope_df, plan_df, actuals_df


def save_calendar(calendar_df: pd.DataFrame) -> None:
    conn = get_connection()
    df = calendar_df.copy()
    if not df.empty and "date" in df.columns:
        df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
    df.to_sql("calendar", conn, if_exists="replace", index=False)
    conn.close()


def save_scope(scope_df: pd.DataFrame) -> None:
    """
    Save scope to DB. We assume scope_df has already been normalized
    (including m² fields) by validate_and_prepare_scope_df or by the
    upload pipeline.
    """
    conn = get_connection()
    df = scope_df.copy()
    df.to_sql("scope", conn, if_exists="replace", index=False)
    conn.close()


def save_plan(plan_df: pd.DataFrame) -> None:
    conn = get_connection()
    df = plan_df.copy()
    if not df.empty and "date" in df.columns:
        df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")

    # Tag with active config_version
    version_id = get_active_config_version(conn)
    if "config_version" not in df.columns:
        df["config_version"] = version_id
    else:
        df["config_version"] = df["config_version"].fillna(version_id)

    df.to_sql("plan", conn, if_exists="replace", index=False)
    conn.close()


def save_actuals(actuals_df: pd.DataFrame) -> None:
    conn = get_connection()
    df = actuals_df.copy()
    if not df.empty and "date" in df.columns:
        df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")

    version_id = get_active_config_version(conn)
    if "config_version" not in df.columns:
        df["config_version"] = version_id
    else:
        df["config_version"] = df["config_version"].fillna(version_id)

    df.to_sql("actuals", conn, if_exists="replace", index=False)
    conn.close()


def save_all(
    calendar_df: pd.DataFrame,
    scope_df: pd.DataFrame,
    plan_df: pd.DataFrame,
    actuals_df: pd.DataFrame,
) -> None:
    """
    Convenience to persist everything after a major change.
    """
    init_db()
    save_calendar(calendar_df)
    save_scope(scope_df)
    save_plan(plan_df)
    save_actuals(actuals_df)
