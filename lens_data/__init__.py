"""Zero-Database Read-Only Local Session Observability Data Layer for Agent Lens."""

from __future__ import annotations

from typing import Any, List

__all__ = [
    "SCHEMA_VERSION",
    "SessionStore",
    "SkillManager",
    "build_snapshot",
    "compute_dir_sha256",
    "load_official_plugins_index",
    "parse_skill_source",
    "parse_transcript_file",
    "resolve_mcp_origin",
    "resolve_plugin_origin",
    "resolve_rule_origin",
    "resolve_skill_origin",
    "run_audit",
    "scan_global_baseline",
    "scan_local_config",
    "scan_workspaces",
]

_LAZY_EXPORTS = {
    "SCHEMA_VERSION": (".schema", "SCHEMA_VERSION"),
    "load_official_plugins_index": (".origin", "load_official_plugins_index"),
    "resolve_mcp_origin": (".origin", "resolve_mcp_origin"),
    "resolve_plugin_origin": (".origin", "resolve_plugin_origin"),
    "resolve_rule_origin": (".origin", "resolve_rule_origin"),
    "resolve_skill_origin": (".origin", "resolve_skill_origin"),
    "scan_global_baseline": (".config_scanner", "scan_global_baseline"),
    "scan_workspaces": (".config_scanner", "scan_workspaces"),
    "scan_local_config": (".config_scanner", "scan_local_config"),
    "run_audit": (".audit", "run_audit"),
    "SessionStore": (".session_store", "SessionStore"),
    "build_snapshot": (".session_store", "build_snapshot"),
    "parse_transcript_file": (".session_store", "parse_transcript_file"),
    "SkillManager": (".skill_manager", "SkillManager"),
    "compute_dir_sha256": (".skill_manager", "compute_dir_sha256"),
    "parse_skill_source": (".skill_manager", "parse_skill_source"),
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
