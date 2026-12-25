"""Storage-agnostic LedgerStore protocol for local SQLite or cloud/embedded-replica backends."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Protocol, Sequence, runtime_checkable

try:
    from .store import (
        DEFAULT_SESSION_TTL_SECONDS,
        FoldResult,
        MatterLinkRecord,
        MatterProfile,
        MatterRecord,
        SessionBindingRecord,
        TraceAppendResult,
        TraceRecord,
    )
except ImportError:
    from store import (  # type: ignore[no-redef]
        DEFAULT_SESSION_TTL_SECONDS,
        FoldResult,
        MatterLinkRecord,
        MatterProfile,
        MatterRecord,
        SessionBindingRecord,
        TraceAppendResult,
        TraceRecord,
    )


@runtime_checkable
class LedgerStore(Protocol):
    """Storage-agnostic Matter & Trace Ledger contract."""

    def init_schema(self) -> Dict[str, Any]: ...

    def seed_matter(
        self,
        seed_text: str,
        *,
        actor_source: str = "human",
        is_pinned: bool = False,
        is_grounded: bool = True,
        visibility: str = "normal",
        scope_hint: Optional[str] = None,
        baseline_sessions: int = 0,
        status_gate: Optional[str] = None,
        outcome: Optional[str] = None,
        wake_condition: Optional[str] = None,
        done_when: Optional[str] = None,
        resume_point: Optional[str] = None,
        category: Optional[str] = None,
        project_group: Optional[str] = None,
        sources_json: Optional[str] = None,
        next_action: Optional[str] = None,
        repos_json: Optional[str] = None,
        playbook_id: Optional[str] = None,
        curated: bool = False,
        code: Optional[str] = None,
        matter_id: Optional[str] = None,
        now_ts: Optional[int] = None,
    ) -> MatterRecord: ...

    def get_matter(self, identifier: str) -> Optional[MatterRecord]: ...

    def append_trace(
        self,
        summary: str,
        *,
        kind: str,
        actor_source: str = "human",
        matter_id: Optional[str] = None,
        raw_ref: Optional[str] = None,
        scope_hint: Optional[str] = None,
        visibility: str = "normal",
        idempotency_key: Optional[str] = None,
        trace_id: Optional[str] = None,
        now_ts: Optional[int] = None,
        occurred_at: Optional[int] = None,
        route_source: str = "direct",
        next_action: Optional[str] = None,
        curated: bool = False,
    ) -> TraceAppendResult: ...

    def attach_trace(self, trace_id_or_prefix: str, matter_identifier: str) -> TraceRecord: ...

    def update_gate(
        self,
        identifier: str,
        *,
        status_gate: Optional[str] = None,
        outcome: Optional[str] = None,
        is_pinned: Optional[bool] = None,
        wake_condition: Any = ...,
        visibility: Optional[str] = None,
        now_ts: Optional[int] = None,
    ) -> MatterRecord: ...

    def bind_session(
        self,
        binding_key: str,
        matter_id: str,
        *,
        ttl_sec: int = DEFAULT_SESSION_TTL_SECONDS,
        now_ts: Optional[int] = None,
    ) -> SessionBindingRecord: ...

    def get_active_binding(self, binding_key: str, *, now_ts: Optional[int] = None) -> Optional[SessionBindingRecord]: ...

    def clear_session_binding(self, binding_key: str) -> bool: ...

    def clear_bindings_for_matter(self, matter_id: str) -> int: ...

    def find_unique_active_matter_by_scope(self, scope_hint: str) -> Optional[MatterRecord]: ...

    def list_traces(
        self,
        *,
        matter_id: Optional[str] = None,
        unassigned_only: bool = False,
        after_trace_id: Optional[str] = None,
        kinds: Optional[Sequence[str]] = None,
        limit: Optional[int] = 200,
    ) -> List[TraceRecord]: ...

    def count_unassigned_traces(self) -> int: ...

    def fold_matter(
        self,
        identifier: str,
        *,
        new_brief: Optional[str] = None,
        clear_brief: bool = False,
        next_action: Any = ...,
        done_when: Any = ...,
        resume_point: Any = ...,
        category: Any = ...,
        project_group: Any = ...,
        sources_json: Any = ...,
        repos_json: Any = ...,
        playbook_id: Any = ...,
        lock_brief: Optional[bool] = None,
        is_auto: bool = False,
        force: bool = False,
        curated: bool = False,
        through_trace_id: Optional[str] = None,
        visibility: Optional[str] = None,
        now_ts: Optional[int] = None,
    ) -> FoldResult: ...

    def add_link(
        self,
        from_identifier: str,
        to_identifier: str,
        relation: str,
        *,
        now_ts: Optional[int] = None,
    ) -> MatterLinkRecord: ...

    def remove_link(self, from_identifier: str, to_identifier: str, relation: str) -> bool: ...

    def list_all_links(self) -> List[MatterLinkRecord]: ...

    def list_links_for_matter(self, matter_id: str) -> List[MatterLinkRecord]: ...

    def update_review(
        self,
        identifier: str,
        *,
        action: str,
        next_days: Optional[int] = None,
        now_ts: Optional[int] = None,
    ) -> MatterRecord: ...

    def query_profile(
        self,
        identifier: Optional[str] = None,
        *,
        include_resolved: bool = False,
        include_sunk_proposed: bool = False,
        now_ts: Optional[int] = None,
    ) -> List[MatterProfile]: ...
