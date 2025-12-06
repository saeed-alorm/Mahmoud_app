import pandas as pd


CALENDAR_COLS = ["date", "is_working_day", "default_daily_capacity"]

SCOPE_COLS = [
    "villa_id",
    "elevation",
    "group",
    "sequence_order",
    "teams_per_day",
    "days",
    "team_days_total",
    "team_days_remaining",
    "m2_total",      # NEW: total scope in m²
    "m2_remaining",  # NEW: remaining scope in m²
]

PLAN_COLS = [
    "date",
    "villa_id",
    "elevation",
    "planned_teams",
    "planned_from_carryover",
    "group",
    "available_teams_day",
    "planned_m2",  # NEW: planned area for that line
]

ACTUALS_COLS = [
    "date",
    "villa_id",
    "elevation",
    "actual_teams",
    "actual_team_days",
    "actual_m2",   # NEW: actual executed area for that line
    "is_unplanned",
    "notes",
]


def create_empty_calendar_df() -> pd.DataFrame:
    return pd.DataFrame(columns=CALENDAR_COLS)


def create_empty_scope_df() -> pd.DataFrame:
    """
    Empty scope template including m² fields + carryover + flags.
    """
    df = pd.DataFrame(
        columns=SCOPE_COLS + ["carryover_td", "is_extra_scope", "note"]
    )
    return df


def create_empty_plan_df() -> pd.DataFrame:
    return pd.DataFrame(columns=PLAN_COLS)


def create_empty_actuals_df() -> pd.DataFrame:
    return pd.DataFrame(columns=ACTUALS_COLS)


def ensure_columns(df: pd.DataFrame, cols: list, fill_value=0) -> pd.DataFrame:
    """
    Ensure that all columns in `cols` exist in df.
    """
    for c in cols:
        if c not in df.columns:
            df[c] = fill_value
    return df


def validate_and_prepare_scope_df(scope_df: pd.DataFrame) -> pd.DataFrame:
    """
    Normalize/validate scope:

    - Adds missing columns (including m² fields)
    - Computes team_days_total if missing
    - Initializes team_days_remaining if missing
    - Ensures carryover_td and is_extra_scope exist
    - Ensures m2_total and m2_remaining exist and are numeric
    - Normalizes group to 'core' / 'other' style (lowercase)
    - Auto-assigns sequence_order if blank/zero, based on:
        * clearance: 'no clearance' last
        * villa order: core descending, other ascending
        * elevation order: E1, E4, columns, E2/C-shape, E3, E2, E1 prime
    """
    scope_df = scope_df.copy()

    # Ensure base columns exist (including any new ones you added into SCOPE_COLS)
    scope_df = ensure_columns(scope_df, SCOPE_COLS, fill_value=None)

    # Coerce numeric fields
    for col in ["villa_id", "sequence_order", "teams_per_day", "days"]:
        scope_df[col] = pd.to_numeric(scope_df[col], errors="coerce")

    # Compute team_days_total if missing
    if "team_days_total" not in scope_df.columns:
        scope_df["team_days_total"] = scope_df["teams_per_day"] * scope_df["days"]

    scope_df["team_days_total"] = pd.to_numeric(
        scope_df["team_days_total"], errors="coerce"
    ).fillna(0)

    scope_df["teams_per_day"] = pd.to_numeric(
        scope_df.get("teams_per_day", 0), errors="coerce"
    ).fillna(0).astype(int)

    # Initialize team_days_remaining if missing
    if "team_days_remaining" not in scope_df.columns:
        scope_df["team_days_remaining"] = scope_df["team_days_total"]

    scope_df["team_days_remaining"] = pd.to_numeric(
        scope_df["team_days_remaining"], errors="coerce"
    ).fillna(0)

    # carryover & extra_scope flags
    if "carryover_td" not in scope_df.columns:
        scope_df["carryover_td"] = 0
    scope_df["carryover_td"] = pd.to_numeric(
        scope_df["carryover_td"], errors="coerce"
    ).fillna(0)

    if "is_extra_scope" not in scope_df.columns:
        scope_df["is_extra_scope"] = False

    # note column for clearance logic
    if "note" not in scope_df.columns:
        scope_df["note"] = ""

    # --- m² columns: ensure they exist and are numeric ---
    if "m2_total" not in scope_df.columns:
        scope_df["m2_total"] = 0
    scope_df["m2_total"] = pd.to_numeric(
        scope_df["m2_total"], errors="coerce"
    ).fillna(0)

    if "m2_remaining" not in scope_df.columns:
        # If not provided, assume full remaining = total m²
        scope_df["m2_remaining"] = scope_df["m2_total"]

    scope_df["m2_remaining"] = pd.to_numeric(
        scope_df["m2_remaining"], errors="coerce"
    ).fillna(scope_df["m2_total"])

    # Normalize group field (string, lowercase, stripped)
    scope_df["group"] = scope_df["group"].astype(str).str.lower().str.strip()

    # Elevation sequence (must match planning_engine)
    elevation_sequence = ["E1", "E4", "columns", "E2/C-shape", "E3", "E2", "E1 prime"]
    elev_rank_map = {e: i for i, e in enumerate(elevation_sequence)}

    # Helper columns for ordering
    scope_df["villa_id_num"] = pd.to_numeric(scope_df["villa_id"], errors="coerce")
    scope_df["elev_rank"] = (
        scope_df["elevation"].map(elev_rank_map).fillna(9999).astype(int)
    )

    scope_df["note_str"] = scope_df["note"].astype(str).str.lower().str.strip()
    scope_df["clearance_rank"] = scope_df["note_str"].apply(
        lambda x: 1 if x == "no clearance" else 0
    )

    # Core vs other direction on villas:
    # - core: higher villa_id first (85 -> 79)
    # - other: lower villa_id first (66 -> 75 -> 86 etc.)
    def _villa_rank(row):
        vid = row["villa_id_num"]
        if pd.isna(vid):
            return 0
        if row["group"] == "core":
            return -vid
        return vid

    scope_df["villa_rank"] = scope_df.apply(_villa_rank, axis=1)

    # Decide whether to recompute sequence_order:
    # If it's entirely missing or all zeros/NaN, we build it from scratch.
    seq_all_zero_or_na = scope_df["sequence_order"].isna() | (
        scope_df["sequence_order"] == 0
    )
    if seq_all_zero_or_na.all():
        # Sort by our priority keys
        scope_df = scope_df.sort_values(
            ["group", "clearance_rank", "villa_rank", "elev_rank"],
            ascending=[True, True, True, True],
        )
        # Assign explicit sequence numbers starting at 1
        scope_df["sequence_order"] = range(1, len(scope_df) + 1)
    else:
        # Otherwise, keep existing user-provided sequence_order
        scope_df["sequence_order"] = pd.to_numeric(
            scope_df["sequence_order"], errors="coerce"
        ).fillna(0).astype(int)

    # Drop helper columns
    scope_df = scope_df.drop(
        columns=[
            "villa_id_num",
            "elev_rank",
            "note_str",
            "clearance_rank",
            "villa_rank",
        ],
        errors="ignore",
    )

    return scope_df
