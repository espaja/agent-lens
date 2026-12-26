"""Passive Matter Goal Contracts and Four-Dimension Side-Effects engine for Backread."""

from __future__ import annotations

from .adapters import (
    VALID_GOAL_AGENTS,
    VALID_GOAL_TIERS,
    build_adapters_for_goal,
    get_goal_prefs,
    save_goal_prefs,
)
from .attribution import (
    build_goal_effects_projection,
    decide_side_effect,
    read_open_goal_alerts,
)
from .contract import (
    MAX_GOAL_MD_BYTES,
    bind_readonly_goal,
    enable_managed_goal,
    get_matter_goal_payload,
    load_matter_readonly,
    parse_goal_markdown,
    save_goal_contract,
    unbind_goal,
)
from .db import (
    compute_ledger_id,
    goals_db_path,
    open_goals_db,
    open_goals_db_ro,
)
from .worktrees import (
    inspect_repo_worktrees,
    parse_worktree_porcelain_z,
    snapshot_and_diff_worktrees,
)

__all__ = [
    "MAX_GOAL_MD_BYTES",
    "VALID_GOAL_AGENTS",
    "VALID_GOAL_TIERS",
    "bind_readonly_goal",
    "build_adapters_for_goal",
    "build_goal_effects_projection",
    "compute_ledger_id",
    "decide_side_effect",
    "enable_managed_goal",
    "get_goal_prefs",
    "get_matter_goal_payload",
    "goals_db_path",
    "inspect_repo_worktrees",
    "load_matter_readonly",
    "open_goals_db",
    "open_goals_db_ro",
    "parse_goal_markdown",
    "parse_worktree_porcelain_z",
    "read_open_goal_alerts",
    "save_goal_contract",
    "save_goal_prefs",
    "snapshot_and_diff_worktrees",
    "unbind_goal",
]
