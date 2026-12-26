"""External solution adversarial Absorption Adjudicator for Backread.

Read-only toward all evaluated target repositories. Persists evaluation ledgers
in `${AGENT_LENS_HOME:-~/.agent-lens}/absorption.db`, isolated from reviewed
Matters (`ledger.db`) and Goal Contracts (`goals.db`).
"""

from __future__ import annotations

from .adjudicator import (
    ADJUDICATOR_SYSTEM_PROMPT,
    VERDICT_JSON_SCHEMA,
    CleanRoomGateViolation,
    VerdictValidationError,
    adjudicate_intake,
    build_adjudication_prompt,
    get_inference_capabilities,
    validate_verdict_payload,
)
from .db import (
    ABSORPTION_SCHEMA_VERSION,
    EVALUATION_STATUSES,
    absorption_db_path,
    find_deferred_wakeups,
    get_evaluation,
    list_evaluations,
    list_registered_projects,
    open_absorption_db,
    open_absorption_db_ro,
    register_project,
    update_evaluation_status,
)
from .fetcher import (
    CONTENT_BUDGET_CHARS,
    README_BUDGET_RATIO,
    FetchResult,
    QualityGateTriggered,
    build_source_fingerprint,
    canonicalize_url,
    check_clean_room_license,
    fetch_and_prepare_source,
    normalize_focus_hint,
    sanitize_untrusted_text,
)
from .profile import (
    PainEntry,
    TargetProfile,
    discover_workspace_profiles,
    load_target_profile,
    parse_backread_yaml,
    render_profile_yaml,
)

__all__ = [
    "ABSORPTION_SCHEMA_VERSION",
    "ADJUDICATOR_SYSTEM_PROMPT",
    "CONTENT_BUDGET_CHARS",
    "EVALUATION_STATUSES",
    "FetchResult",
    "PainEntry",
    "QualityGateTriggered",
    "README_BUDGET_RATIO",
    "TargetProfile",
    "VERDICT_JSON_SCHEMA",
    "CleanRoomGateViolation",
    "VerdictValidationError",
    "absorption_db_path",
    "adjudicate_intake",
    "build_adjudication_prompt",
    "build_source_fingerprint",
    "canonicalize_url",
    "check_clean_room_license",
    "discover_workspace_profiles",
    "fetch_and_prepare_source",
    "find_deferred_wakeups",
    "get_evaluation",
    "get_inference_capabilities",
    "list_evaluations",
    "list_registered_projects",
    "load_target_profile",
    "normalize_focus_hint",
    "open_absorption_db",
    "open_absorption_db_ro",
    "parse_backread_yaml",
    "register_project",
    "render_profile_yaml",
    "sanitize_untrusted_text",
    "update_evaluation_status",
    "validate_verdict_payload",
]
