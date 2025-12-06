import pandas as pd

DEFAULT_CONFIG = {
    "core_ratio": 0.65,
    "other_ratio": 0.35,
    "core_villas": list(range(85, 78, -1)),   # 85 -> 79
    # other: 66 -> 75, then 86 at the end
    "other_villas": list(range(66, 76, 1)) + [86],
    # 🔽 updated elevation sequence with E1 prime at the end
    "elevation_sequence": ["E1", "E4", "columns", "E2/C-shape", "E3", "E2", "E1 prime"],
}



def _compute_split(available_teams: int, core_ratio: float) -> tuple[int, int]:
    """Split daily available teams into core/other capacity."""
    core_cap = int(round(available_teams * core_ratio))
    other_cap = max(available_teams - core_cap, 0)
    return core_cap, other_cap


def _add_sort_ranks(df: pd.DataFrame, config: dict) -> pd.DataFrame:
    """
    Add helper columns for sequencing:

    - clearance_rank:
        0 for normal tasks
        1 for tasks with note == "no clearance" (lowest priority)
    - elev_rank:
        based on fixed elevation sequence in config
    - villa_rank:
        core villas descending, other villas ascending
    - sequence_order:
        optional numeric tiebreaker (default 0 if missing)
    """
    elev_seq = config.get("elevation_sequence", [])
    elev_rank_map = {e: i for i, e in enumerate(elev_seq)}

    df = df.copy()

    # Clearance rank based on 'note' column if present
    if "note" in df.columns:
        df["note_str"] = df["note"].astype(str).str.lower().str.strip()
        df["clearance_rank"] = df["note_str"].apply(
            lambda x: 1 if x == "no clearance" else 0
        )
    else:
        df["clearance_rank"] = 0

    # Elevation ordering
    df["elev_rank"] = df["elevation"].map(elev_rank_map).fillna(9999).astype(int)

    # Villa ordering: core desc, other asc
    def _villa_rank(row):
        try:
            vid = int(row["villa_id"])
        except Exception:
            return 0
        return -vid if row["group"] == "core" else vid

    df["villa_rank"] = df.apply(_villa_rank, axis=1)

    # Sequence_order as optional numeric tiebreaker
    if "sequence_order" in df.columns:
        df["sequence_order"] = pd.to_numeric(
            df["sequence_order"], errors="coerce"
        ).fillna(0).astype(int)
    else:
        df["sequence_order"] = 0

    return df

def _allocate_group_tasks(
    group_df: pd.DataFrame,
    capacity: int,
    elevation_max_teams: dict[str, int] | None = None,
) -> tuple[pd.DataFrame, int]:
    """
    Allocate teams for a single group (core or other) for one day.

    Priority:
      1) tasks with clearance_rank == 0
      2) tasks with clearance_rank == 1 (e.g. `no clearance`)

    Within each subset, respect:
      - carryover_td first
      - then remaining team_days_remaining
      - teams_per_day limit
      - per-elevation max_teams (from configuration, if set)
      - group capacity
    """
    rows = []
    cap_left = int(capacity)
    elev_max_map = elevation_max_teams or {}

    if group_df.empty or cap_left <= 0:
        return pd.DataFrame(rows), 0

    # Sort with clearance_rank first
    group_df = group_df.sort_values(
        ["clearance_rank", "villa_rank", "elev_rank", "sequence_order"]
    )

    for _, task in group_df.iterrows():
        if cap_left <= 0:
            break

        teams_per_day = int(task["teams_per_day"])
        remaining_td = float(task["team_days_remaining"])
        carry_td = float(task.get("carryover_td", 0))

        if remaining_td <= 0 and carry_td <= 0:
            continue

        total_needed_td = remaining_td + carry_td
        if total_needed_td <= 0:
            continue

        # Base limit from scope and remaining capacity
        max_today = min(teams_per_day, cap_left)

        # Additional cap from elevation configuration, if any
        elev_code = str(task["elevation"])
        elev_cap = elev_max_map.get(elev_code)
        if elev_cap is not None and elev_cap > 0:
            max_today = min(max_today, int(elev_cap))

        teams_today = int(min(max_today, total_needed_td))
        if teams_today <= 0:
            continue

        carry_used = min(carry_td, teams_today)

        rows.append(
            {
                "villa_id": int(task["villa_id"]),
                "elevation": task["elevation"],
                "planned_teams": teams_today,
                "planned_from_carryover": carry_used > 0,
                "group": task["group"],
            }
        )
        cap_left -= teams_today

    plan_df = pd.DataFrame(rows)
    used = int(capacity - cap_left)
    return plan_df, used


def _is_working_day(calendar_df: pd.DataFrame, date) -> bool:
    """Return True if date is a working day or calendar is empty."""
    if calendar_df is None or calendar_df.empty:
        return True
    cal = calendar_df.copy()
    cal["date"] = pd.to_datetime(cal["date"])
    row = cal[cal["date"] == pd.to_datetime(date)]
    if row.empty:
        return True
    return bool(row["is_working_day"].iloc[0])


def allocate_daily_plan(
    scope_df: pd.DataFrame,
    remaining_scope_df: pd.DataFrame,
    date,
    available_teams: int,
    config: dict | None = None,
    calendar_df: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """
    Core daily allocation engine.

    - Skips non-working days (if calendar marks them)
    - 65% / 35% split (with overflow)
    - Sequences by:
        clearance_rank (no-clearance last),
        villa order,
        elevation order,
        optional sequence_order
    - Respects:
        teams_per_day,
        remaining scope,
        carryover first
    """
    if config is None:
        config = DEFAULT_CONFIG

    if not _is_working_day(calendar_df, date):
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

    remaining = remaining_scope_df.copy()
    remaining = remaining[
        (remaining["team_days_remaining"] > 0) | (remaining.get("carryover_td", 0) > 0)
    ]

    if remaining.empty or available_teams <= 0:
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

    core_cap, other_cap = _compute_split(int(available_teams), config["core_ratio"])
    # Optional per-elevation max caps from config
    elevation_max_teams = config.get("elevation_max_teams") or {}

    remaining["total_needed"] = remaining["team_days_remaining"] + remaining.get("carryover_td", 0)
    group_needed = remaining.groupby("group")["total_needed"].sum().to_dict()

    core_needed = group_needed.get("core", 0)
    other_needed = group_needed.get("other", 0)

    # Overflow: if one group needs less than its share, give the rest to the other group
    if core_needed < core_cap:
        overflow = core_cap - core_needed
        core_cap = int(core_needed)
        other_cap += int(overflow)

    if other_needed < other_cap:
        overflow = other_cap - other_needed
        other_cap = int(other_needed)
        core_cap += int(overflow)

    # Add sequencing ranks (including clearance)
    remaining = _add_sort_ranks(remaining, config)

    core_df = remaining[remaining["group"] == "core"]
    other_df = remaining[remaining["group"] == "other"]

    core_plan, _ = _allocate_group_tasks(core_df, core_cap, elevation_max_teams)
    other_plan, _ = _allocate_group_tasks(other_df, other_cap, elevation_max_teams)

    plan_df = pd.concat([core_plan, other_plan], ignore_index=True)
    plan_df["date"] = pd.to_datetime(date)
    plan_df["available_teams_day"] = int(available_teams)

    return plan_df[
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


def update_remaining_scope_from_actuals(
    remaining_scope_df: pd.DataFrame,
    actuals_for_date_df: pd.DataFrame,
    config: dict | None = None,
) -> pd.DataFrame:
    """
    Updates remaining scope using actual execution.

    - Deducts actual_team_days from team_days_remaining.
    - Adds carryover for unfinished planned work (planned > actual).
    - Creates extra scope rows for true unplanned tasks if needed.
    """
    if config is None:
        config = DEFAULT_CONFIG

    remaining = remaining_scope_df.copy()
    actuals = actuals_for_date_df.copy()

    if actuals.empty:
        return remaining

    for c in ["actual_teams", "actual_team_days", "planned_teams"]:
        if c not in actuals.columns:
            actuals[c] = 0

    actuals["actual_team_days"] = pd.to_numeric(actuals["actual_team_days"], errors="coerce").fillna(0)
    actuals["actual_teams"] = pd.to_numeric(actuals["actual_teams"], errors="coerce").fillna(0)
    actuals["planned_teams"] = pd.to_numeric(actuals["planned_teams"], errors="coerce").fillna(0)

    # Ensure missing unplanned tasks exist in scope
    for _, a in actuals.iterrows():
        mask = (remaining["villa_id"] == a["villa_id"]) & (remaining["elevation"] == a["elevation"])
        if not mask.any() and bool(a.get("is_unplanned", False)) is True:
            villa_id = int(a["villa_id"])
            group = "core" if villa_id in config["core_villas"] else "other"

            remaining = pd.concat(
                [
                    remaining,
                    pd.DataFrame(
                        [
                            {
                                "villa_id": villa_id,
                                "elevation": a["elevation"],
                                "group": group,
                                "sequence_order": 9999,
                                "teams_per_day": max(int(a["actual_teams"]), 1),
                                "days": 0,
                                "team_days_total": 0,
                                "team_days_remaining": 0,
                                "carryover_td": 0,
                                "is_extra_scope": True,
                            }
                        ]
                    ),
                ],
                ignore_index=True,
            )

    # Deduct executed work
    for _, a in actuals.iterrows():
        mask = (remaining["villa_id"] == a["villa_id"]) & (remaining["elevation"] == a["elevation"])
        if mask.any():
            remaining.loc[mask, "team_days_remaining"] -= float(a["actual_team_days"])

    # Carryover for unfinished planned work
    unfinished = actuals[
        (actuals.get("is_unplanned", False) != True)
        & (actuals["planned_teams"] > actuals["actual_teams"])
    ].copy()

    unfinished["carryover_add"] = unfinished["planned_teams"] - unfinished["actual_teams"]

    for _, u in unfinished.iterrows():
        mask = (remaining["villa_id"] == u["villa_id"]) & (remaining["elevation"] == u["elevation"])
        if mask.any():
            remaining.loc[mask, "carryover_td"] += float(u["carryover_add"])

    remaining["team_days_remaining"] = remaining["team_days_remaining"].clip(lower=0)
    return remaining
