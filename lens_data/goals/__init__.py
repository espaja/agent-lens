"""Passive Matter Goal Contracts and Four-Dimension Side-Effects engine for Backread."""

from __future__ import annotations

from typing import Any, List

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

_LAZY_EXPORTS = {
    "VALID_GOAL_AGENTS": (".adapters", "VALID_GOAL_AGENTS"),
    "VALID_GOAL_TIERS": (".adapters", "VALID_GOAL_TIERS"),
    "build_adapters_for_goal": (".adapters", "build_adapters_for_goal"),
    "get_goal_prefs": (".adapters", "get_goal_prefs"),
    "save_goal_prefs": (".adapters", "save_goal_prefs"),
    "build_goal_effects_projection": (".attribution", "build_goal_effects_projection"),
    "decide_side_effect": (".attribution", "decide_side_effect"),
    "read_open_goal_alerts": (".attribution", "read_open_goal_alerts"),
    "MAX_GOAL_MD_BYTES": (".contract", "MAX_GOAL_MD_BYTES"),
    "bind_readonly_goal": (".contract", "bind_readonly_goal"),
    "enable_managed_goal": (".contract", "enable_managed_goal"),
    "get_matter_goal_payload": (".contract", "get_matter_goal_payload"),
    "load_matter_readonly": (".contract", "load_matter_readonly"),
    "parse_goal_markdown": (".contract", "parse_goal_markdown"),
    "save_goal_contract": (".contract", "save_goal_contract"),
    "unbind_goal": (".contract", "unbind_goal"),
    "compute_ledger_id": (".db", "compute_ledger_id"),
    "goals_db_path": (".db", "goals_db_path"),
    "open_goals_db": (".db", "open_goals_db"),
    "open_goals_db_ro": (".db", "open_goals_db_ro"),
    "inspect_repo_worktrees": (".worktrees", "inspect_repo_worktrees"),
    "parse_worktree_porcelain_z": (".worktrees", "parse_worktree_porcelain_z"),
    "snapshot_and_diff_worktrees": (".worktrees", "snapshot_and_diff_worktrees"),
}


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    mod = importlib.import_module(target[0], __name__)
    val = getattr(mod, target[1])
    globals()[name] = val
    return val


def __dir__() -> List[str]:
    return sorted(set(globals().keys()) | set(__all__))
