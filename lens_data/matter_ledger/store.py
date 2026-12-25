"""SQLite STRICT WAL Event-Sourced Matter & Trace Ledger store (zero heavy startup imports)."""

from __future__ import annotations

import os
import sqlite3
import time
TYPE_CHECKING = False

if TYPE_CHECKING:
    from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    from .human_copy import check_human_copy_violations
    from .ulid import generate_matter_code, generate_ulid, normalize_matter_code
except ImportError:
    from human_copy import check_human_copy_violations  # type: ignore[no-redef]
    from ulid import generate_matter_code, generate_ulid, normalize_matter_code  # type: ignore[no-redef]

VALID_STATUS_GATES = ("proposed", "active", "resolved")
VALID_OUTCOMES = ("achieved", "falsified", "dropped")
VALID_TRACE_KINDS = ("intent", "grounding", "progress", "dead_end", "blocker", "context")
VALID_VISIBILITIES = ("normal", "local_only")
VALID_LINK_RELATIONS = ("prereq", "supports", "related")

PROPOSED_SINK_SECONDS = 48 * 3600
DEFAULT_SESSION_TTL_SECONDS = 12 * 3600
MAX_ACTIVE_PINNED_MATTERS = 4
MIN_REVIEW_INTERVAL_DAYS = 1
MAX_REVIEW_INTERVAL_DAYS = 180
_SCHEMA_USER_VERSION = 7
_BATCH_IN_CHUNK_SIZE = 500


def _local_day_ymd(ts: int) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def _days_from_ymd(ymd: Optional[str]) -> Optional[int]:
    if not ymd or len(ymd) != 10 or ymd[4] != "-" or ymd[7] != "-":
        return None
    ys, ms, ds = ymd[:4], ymd[5:7], ymd[8:10]
    if not (ys.isdigit() and ms.isdigit() and ds.isdigit()):
        return None
    y, m, d = int(ys), int(ms), int(ds)
    if m < 1 or m > 12 or d < 1 or d > 31:
        return None
    y -= 1 if m <= 2 else 0
    era = (y if y >= 0 else y - 399) // 400
    yoe = y - era * 400
    doy = (153 * (m + (-3 if m > 2 else 9)) + 2) // 5 + d - 1
    doe = yoe * 365 + yoe // 4 - yoe // 100 + doy
    return era * 146097 + doe - 719468


def _ymd_from_days(z: int) -> str:
    z += 719468
    era = (z if z >= 0 else z - 146096) // 146097
    doe = z - era * 146097
    yoe = (doe - doe // 1460 + doe // 36524 - doe // 146096) // 365
    y = yoe + era * 400
    doy = doe - (365 * yoe + yoe // 4 - yoe // 100)
    mp = (5 * doy + 2) // 153
    d = doy - (153 * mp + 2) // 5 + 1
    m = mp + (3 if mp < 10 else -9)
    y += 1 if m <= 2 else 0
    return f"{y:04d}-{m:02d}-{d:02d}"


def is_review_due(review_due_date: Optional[str], now_ts: int) -> bool:
    if _days_from_ymd(review_due_date) is None:
        return False
    assert review_due_date is not None
    return review_due_date <= _local_day_ymd(now_ts)


def _clean_playbook_id(raw: Optional[str]) -> Optional[str]:
    if raw is None:
        return None
    cleaned = str(raw).strip()
    if not cleaned:
        return None
    if len(cleaned) > 96:
        raise LedgerError("ERR_INVALID_PLAYBOOK", "Playbook identifier is too long")
    for ch in cleaned:
        if not (ch.isalnum() or ch in ("_", "-", ":", ".")):
            raise LedgerError("ERR_INVALID_PLAYBOOK", f"Invalid playbook identifier: {cleaned!r}")
    return cleaned


def extract_iso_date_token(text: Optional[str]) -> Optional[str]:
    if not text:
        return None
    n = len(text)
    for i in range(n - 9):
        chunk = text[i : i + 10]
        if (
            chunk[4] == "-"
            and chunk[7] == "-"
            and chunk[:4].isdigit()
            and chunk[5:7].isdigit()
            and chunk[8:10].isdigit()
        ):
            return chunk
    return None


def is_wake_condition_due(wake_condition: Optional[str], now_ts: int) -> bool:
    iso_d = extract_iso_date_token(wake_condition)
    if not iso_d:
        return False
    today_iso = time.strftime("%Y-%m-%d", time.gmtime(now_ts))
    return iso_d <= today_iso


class LedgerError(Exception):
    """Base domain error for the Matter & Trace Ledger."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class HumanCopyDriftError(LedgerError):
    """Raised when human-facing copy leaks code identifiers, jargon, or exceeds plain-language length caps."""

    def __init__(self, slot: str, reasons: Sequence[str]) -> None:
        joined = "; ".join(reasons)
        super().__init__(
            "ERR_HUMAN_COPY_DRIFT",
            f"ERR_HUMAN_COPY_DRIFT [{slot}]: {joined}",
        )
        self.slot = slot
        self.reasons = tuple(reasons)


def validate_human_copy(
    text: Optional[str],
    *,
    slot: str,
    strict_length: bool = True,
) -> Optional[str]:
    """Validate plain-language copy for a human-facing slot and return normalized text."""
    if text is None:
        return None
    cleaned = " ".join(str(text).split()).strip()
    if not cleaned:
        return None
    reasons = check_human_copy_violations(cleaned, slot=slot, strict_length=strict_length)
    if reasons:
        raise HumanCopyDriftError(slot, reasons)
    return cleaned


def validate_reviewed_copy(en: str, zh: str, *, slot: str) -> Tuple[str, str]:
    """Shared contract for a reviewed field, including direct store writes and previews."""
    import re
    if not isinstance(en, str) or not isinstance(zh, str):
        raise LedgerError("ERR_COPY_LANGUAGE", "Both English and Chinese are required")
    english = validate_human_copy(en, slot=slot)
    chinese = validate_human_copy(zh, slot=slot)
    if (not english or not chinese or re.search(r"[一-鿿]", english)
            or not re.search(r"[A-Za-z]", english) or not re.search(r"[一-鿿]", chinese)):
        raise LedgerError("ERR_COPY_LANGUAGE", "Both English and Chinese are required")
    # Compare named months with numeric Chinese dates. Keep all other digits,
    # including decimals, version numbers and repeated quantities.
    normalized = english
    if re.search(r"\d+\s*月", chinese):
        months = "jan feb mar apr may jun jul aug sep oct nov dec".split()
        normalized = re.sub(
            r"\b(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|"
            r"Aug(?:ust)?|Sept?(?:ember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?(?=\s+\d)",
            lambda m: str(months.index(m[0][:3].lower()) + 1), english, flags=re.I,
        )
    numbers = r"\d+(?:\.\d+)?"
    if sorted(re.findall(numbers, normalized)) != sorted(re.findall(numbers, chinese)):
        raise LedgerError("ERR_COPY_LANGUAGE", f"Check the numbers in both versions of {slot}")
    return english, chinese


class PinCapExceededError(LedgerError):
    def __init__(self, message: str = "ERR_PIN_CAP: active pinned matters cannot exceed 4") -> None:
        super().__init__("ERR_PIN_CAP", message)


class ImmutableTraceError(LedgerError):
    def __init__(self, message: str = "ERR_IMMUTABLE_TRACE: traces are append-only") -> None:
        super().__init__("ERR_IMMUTABLE_TRACE", message)


class InvalidOutcomeError(LedgerError):
    def __init__(self, message: str = "ERR_INVALID_OUTCOME: resolved matter requires valid outcome") -> None:
        super().__init__("ERR_INVALID_OUTCOME", message)


class MatterNotFoundError(LedgerError):
    def __init__(self, identifier: str) -> None:
        super().__init__("ERR_MATTER_NOT_FOUND", f"Matter not found: {identifier}")


class TraceNotFoundError(LedgerError):
    def __init__(self, identifier: str) -> None:
        super().__init__("ERR_TRACE_NOT_FOUND", f"Trace not found: {identifier}")


class AmbiguousPrefixError(LedgerError):
    def __init__(self, prefix: str, candidates: Sequence[str]) -> None:
        super().__init__(
            "ERR_AMBIGUOUS_PREFIX",
            f"Ambiguous prefix {prefix!r} matches multiple records: {', '.join(candidates[:5])}",
        )


class MatterRecord:
    __slots__ = (
        "id",
        "code",
        "seed_text",
        "current_brief",
        "done_when",
        "resume_point",
        "brief_locked",
        "folded_trace_id",
        "status_gate",
        "outcome",
        "is_pinned",
        "is_grounded",
        "visibility",
        "wake_condition",
        "scope_hint",
        "baseline_sessions",
        "created_at",
        "updated_at",
        "category",
        "project_group",
        "sources_json",
        "next_action",
        "repos_json",
        "playbook_id",
        "review_due_date",
        "review_interval_days",
        "last_reviewed_at",
        "review_count",
    )

    def __init__(
        self,
        id: str,
        code: str,
        seed_text: str,
        current_brief: Optional[str],
        folded_trace_id: Optional[str],
        status_gate: str,
        outcome: Optional[str],
        is_pinned: int,
        is_grounded: int,
        visibility: str,
        wake_condition: Optional[str],
        scope_hint: Optional[str],
        baseline_sessions: int,
        created_at: int,
        updated_at: int,
        done_when: Optional[str] = None,
        resume_point: Optional[str] = None,
        brief_locked: int = 0,
        category: Optional[str] = None,
        project_group: Optional[str] = None,
        sources_json: Optional[str] = None,
        next_action: Optional[str] = None,
        repos_json: Optional[str] = None,
        playbook_id: Optional[str] = None,
        review_due_date: Optional[str] = None,
        review_interval_days: Optional[int] = None,
        last_reviewed_at: Optional[int] = None,
        review_count: int = 0,
    ) -> None:
        self.id = id
        self.code = code
        self.seed_text = seed_text
        self.current_brief = current_brief
        self.done_when = done_when
        self.resume_point = resume_point
        self.brief_locked = brief_locked
        self.folded_trace_id = folded_trace_id
        self.status_gate = status_gate
        self.outcome = outcome
        self.is_pinned = is_pinned
        self.is_grounded = is_grounded
        self.visibility = visibility
        self.wake_condition = wake_condition
        self.scope_hint = scope_hint
        self.baseline_sessions = baseline_sessions
        self.created_at = created_at
        self.updated_at = updated_at
        self.category = category
        self.project_group = project_group
        self.sources_json = sources_json
        self.next_action = next_action
        self.repos_json = repos_json
        self.playbook_id = playbook_id
        self.review_due_date = review_due_date
        self.review_interval_days = review_interval_days
        self.last_reviewed_at = last_reviewed_at
        self.review_count = review_count

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "code": self.code,
            "seed_text": self.seed_text,
            "current_brief": self.current_brief,
            "next_action": self.next_action,
            "done_when": self.done_when,
            "resume_point": self.resume_point,
            "brief_locked": bool(self.brief_locked),
            "folded_trace_id": self.folded_trace_id,
            "status_gate": self.status_gate,
            "outcome": self.outcome,
            "is_pinned": bool(self.is_pinned),
            "is_grounded": bool(self.is_grounded),
            "visibility": self.visibility,
            "wake_condition": self.wake_condition,
            "scope_hint": self.scope_hint,
            "repos_json": self.repos_json,
            "baseline_sessions": self.baseline_sessions,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "category": self.category,
            "project_group": self.project_group,
            "sources_json": self.sources_json,
            "playbook_id": self.playbook_id,
            "review_due_date": self.review_due_date,
            "review_interval_days": self.review_interval_days,
            "last_reviewed_at": self.last_reviewed_at,
            "review_count": self.review_count,
        }

    def __eq__(self, other: object) -> bool:
        return isinstance(other, MatterRecord) and self.to_dict() == other.to_dict()


class TraceRecord:
    __slots__ = (
        "id",
        "idempotency_key",
        "matter_id",
        "actor_source",
        "kind",
        "summary",
        "raw_ref",
        "scope_hint",
        "visibility",
        "created_at",
        "occurred_at",
    )

    def __init__(
        self,
        id: str,
        idempotency_key: Optional[str],
        matter_id: Optional[str],
        actor_source: str,
        kind: str,
        summary: str,
        raw_ref: Optional[str],
        scope_hint: Optional[str],
        visibility: str,
        created_at: int,
        occurred_at: Optional[int] = None,
    ) -> None:
        self.id = id
        self.idempotency_key = idempotency_key
        self.matter_id = matter_id
        self.actor_source = actor_source
        self.kind = kind
        self.summary = summary
        self.raw_ref = raw_ref
        self.scope_hint = scope_hint
        self.visibility = visibility
        self.created_at = created_at
        self.occurred_at = occurred_at

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "idempotency_key": self.idempotency_key,
            "matter_id": self.matter_id,
            "actor_source": self.actor_source,
            "kind": self.kind,
            "summary": self.summary,
            "raw_ref": self.raw_ref,
            "scope_hint": self.scope_hint,
            "visibility": self.visibility,
            "created_at": self.created_at,
            "occurred_at": self.occurred_at if self.occurred_at is not None else self.created_at,
        }

    def __eq__(self, other: object) -> bool:
        return isinstance(other, TraceRecord) and self.to_dict() == other.to_dict()


class SessionBindingRecord:
    __slots__ = ("binding_key", "matter_id", "bound_at", "expires_at")

    def __init__(self, binding_key: str, matter_id: str, bound_at: int, expires_at: int) -> None:
        self.binding_key = binding_key
        self.matter_id = matter_id
        self.bound_at = bound_at
        self.expires_at = expires_at

    def to_dict(self) -> Dict[str, Any]:
        return {
            "binding_key": self.binding_key,
            "matter_id": self.matter_id,
            "bound_at": self.bound_at,
            "expires_at": self.expires_at,
        }


class MatterLinkRecord:
    __slots__ = ("from_matter_id", "to_matter_id", "relation", "created_at")

    def __init__(self, from_matter_id: str, to_matter_id: str, relation: str, created_at: int) -> None:
        self.from_matter_id = from_matter_id
        self.to_matter_id = to_matter_id
        self.relation = relation
        self.created_at = created_at

    def to_dict(self) -> Dict[str, Any]:
        return {
            "from_matter_id": self.from_matter_id,
            "to_matter_id": self.to_matter_id,
            "relation": self.relation,
            "created_at": self.created_at,
        }

    def __eq__(self, other: object) -> bool:
        return isinstance(other, MatterLinkRecord) and self.to_dict() == other.to_dict()


class MatterProfile:
    __slots__ = (
        "id",
        "code",
        "display_title",
        "seed_text",
        "current_brief",
        "done_when",
        "resume_point",
        "brief_locked",
        "folded_trace_id",
        "status_gate",
        "outcome",
        "is_pinned",
        "is_grounded",
        "visibility",
        "wake_condition",
        "scope_hint",
        "baseline_sessions",
        "created_at",
        "updated_at",
        "trace_count",
        "human_pushes",
        "dead_ends_hit",
        "total_sessions",
        "age_days",
        "idle_days",
        "has_open_blocker",
        "category",
        "project_group",
        "sources_json",
        "next_action",
        "repos_json",
        "playbook_id",
        "review_due_date",
        "review_interval_days",
        "last_reviewed_at",
        "review_count",
    )

    def __init__(
        self,
        id: str,
        code: str,
        display_title: str,
        seed_text: str,
        current_brief: Optional[str],
        folded_trace_id: Optional[str],
        status_gate: str,
        outcome: Optional[str],
        is_pinned: int,
        is_grounded: int,
        visibility: str,
        wake_condition: Optional[str],
        scope_hint: Optional[str],
        baseline_sessions: int,
        created_at: int,
        updated_at: int,
        trace_count: int,
        human_pushes: int,
        dead_ends_hit: int,
        total_sessions: int,
        age_days: float,
        idle_days: float,
        done_when: Optional[str] = None,
        resume_point: Optional[str] = None,
        brief_locked: int = 0,
        has_open_blocker: int = 0,
        category: Optional[str] = None,
        project_group: Optional[str] = None,
        sources_json: Optional[str] = None,
        next_action: Optional[str] = None,
        repos_json: Optional[str] = None,
        playbook_id: Optional[str] = None,
        review_due_date: Optional[str] = None,
        review_interval_days: Optional[int] = None,
        last_reviewed_at: Optional[int] = None,
        review_count: int = 0,
    ) -> None:
        self.id = id
        self.code = code
        self.display_title = display_title
        self.seed_text = seed_text
        self.current_brief = current_brief
        self.done_when = done_when
        self.resume_point = resume_point
        self.brief_locked = brief_locked
        self.folded_trace_id = folded_trace_id
        self.status_gate = status_gate
        self.outcome = outcome
        self.is_pinned = is_pinned
        self.is_grounded = is_grounded
        self.visibility = visibility
        self.wake_condition = wake_condition
        self.scope_hint = scope_hint
        self.baseline_sessions = baseline_sessions
        self.created_at = created_at
        self.updated_at = updated_at
        self.trace_count = trace_count
        self.human_pushes = human_pushes
        self.dead_ends_hit = dead_ends_hit
        self.total_sessions = total_sessions
        self.age_days = age_days
        self.idle_days = idle_days
        self.has_open_blocker = has_open_blocker
        self.category = category
        self.project_group = project_group
        self.sources_json = sources_json
        self.next_action = next_action
        self.repos_json = repos_json
        self.playbook_id = playbook_id
        self.review_due_date = review_due_date
        self.review_interval_days = review_interval_days
        self.last_reviewed_at = last_reviewed_at
        self.review_count = review_count

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "code": self.code,
            "display_title": self.display_title,
            "seed_text": self.seed_text,
            "current_brief": self.current_brief,
            "next_action": self.next_action,
            "done_when": self.done_when,
            "resume_point": self.resume_point,
            "brief_locked": bool(self.brief_locked),
            "folded_trace_id": self.folded_trace_id,
            "status_gate": self.status_gate,
            "outcome": self.outcome,
            "is_pinned": bool(self.is_pinned),
            "is_grounded": bool(self.is_grounded),
            "visibility": self.visibility,
            "wake_condition": self.wake_condition,
            "scope_hint": self.scope_hint,
            "repos_json": self.repos_json,
            "baseline_sessions": self.baseline_sessions,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "trace_count": self.trace_count,
            "human_pushes": self.human_pushes,
            "dead_ends_hit": self.dead_ends_hit,
            "total_sessions": self.total_sessions,
            "age_days": self.age_days,
            "idle_days": self.idle_days,
            "has_open_blocker": bool(self.has_open_blocker),
            "category": self.category,
            "project_group": self.project_group,
            "sources_json": self.sources_json,
            "playbook_id": self.playbook_id,
            "review_due_date": self.review_due_date,
            "review_interval_days": self.review_interval_days,
            "last_reviewed_at": self.last_reviewed_at,
            "review_count": self.review_count,
        }


class TraceAppendResult:
    __slots__ = ("trace", "created", "route_source")

    def __init__(self, trace: TraceRecord, created: bool, route_source: str = "direct") -> None:
        self.trace = trace
        self.created = created
        self.route_source = route_source


class FoldResult:
    __slots__ = ("matter", "delta_traces", "updated", "skipped_locked")

    def __init__(
        self,
        matter: MatterRecord,
        delta_traces: Tuple[TraceRecord, ...],
        updated: bool,
        skipped_locked: bool = False,
    ) -> None:
        self.matter = matter
        self.delta_traces = delta_traces
        self.updated = updated
        self.skipped_locked = skipped_locked


_TRIGGERS_AND_VIEW_SQL = """
CREATE TABLE IF NOT EXISTS matter_copy (
  matter_id TEXT NOT NULL REFERENCES matters(id),
  slot TEXT NOT NULL,
  original TEXT NOT NULL,
  en TEXT NOT NULL,
  zh TEXT NOT NULL,
  PRIMARY KEY (matter_id,slot,original)
) STRICT;
DROP TRIGGER IF EXISTS traces_immutable_upd;
CREATE TRIGGER traces_immutable_upd BEFORE UPDATE ON traces
WHEN NOT (
  OLD.matter_id IS NULL
  AND NEW.matter_id IS NOT NULL
  AND EXISTS (SELECT 1 FROM matters WHERE id = NEW.matter_id)
  AND OLD.id IS NEW.id
  AND OLD.idempotency_key IS NEW.idempotency_key
  AND OLD.actor_source IS NEW.actor_source
  AND OLD.kind IS NEW.kind
  AND OLD.summary IS NEW.summary
  AND OLD.raw_ref IS NEW.raw_ref
  AND OLD.scope_hint IS NEW.scope_hint
  AND OLD.visibility IS NEW.visibility
  AND OLD.created_at IS NEW.created_at
  AND OLD.occurred_at IS NEW.occurred_at
)
BEGIN
  SELECT RAISE(ABORT, 'ERR_IMMUTABLE_TRACE: only one-way buffer attachment (NULL -> valid matter_id) with identical payload columns is permitted');
END;

DROP TRIGGER IF EXISTS traces_touch_matter_ins;
CREATE TRIGGER traces_touch_matter_ins AFTER INSERT ON traces
WHEN NEW.matter_id IS NOT NULL
BEGIN
  UPDATE matters
  SET updated_at = MAX(updated_at, COALESCE(NEW.occurred_at, NEW.created_at)),
      visibility = CASE WHEN NEW.visibility = 'local_only' THEN 'local_only' ELSE visibility END
  WHERE id = NEW.matter_id;
END;

DROP TRIGGER IF EXISTS traces_touch_matter_bind;
CREATE TRIGGER traces_touch_matter_bind AFTER UPDATE OF matter_id ON traces
WHEN OLD.matter_id IS NULL AND NEW.matter_id IS NOT NULL
BEGIN
  UPDATE matters
  SET updated_at = MAX(updated_at, COALESCE(NEW.occurred_at, NEW.created_at)),
      is_grounded = CASE WHEN NEW.kind = 'grounding' THEN 1 ELSE is_grounded END,
      visibility = CASE WHEN NEW.visibility = 'local_only' THEN 'local_only' ELSE visibility END
  WHERE id = NEW.matter_id;
END;

DROP VIEW IF EXISTS matter_emergent_profile;
CREATE VIEW matter_emergent_profile AS
SELECT
  m.id,
  m.code,
  COALESCE(m.current_brief, m.seed_text) AS display_title,
  m.seed_text,
  m.current_brief,
  m.folded_trace_id,
  m.status_gate,
  m.outcome,
  m.is_pinned,
  m.is_grounded,
  m.visibility,
  m.wake_condition,
  m.scope_hint,
  m.baseline_sessions,
  m.created_at,
  m.updated_at,
  COUNT(t.id) AS trace_count,
  COALESCE(SUM(CASE WHEN t.id IS NOT NULL AND (t.kind = 'intent' OR t.actor_source = 'human') THEN 1 ELSE 0 END), 0) AS human_pushes,
  COALESCE(SUM(CASE WHEN t.kind = 'dead_end' THEN 1 ELSE 0 END), 0) AS dead_ends_hit,
  m.baseline_sessions + COUNT(DISTINCT CASE
    WHEN t.actor_source != 'import' AND (
      t.raw_ref LIKE 'session://%' OR t.raw_ref LIKE 'conversation://%' OR t.raw_ref LIKE 'extchat://%'
    ) THEN
      CASE
        WHEN instr(t.raw_ref, '#') > 0 THEN substr(t.raw_ref, 1, instr(t.raw_ref, '#') - 1)
        ELSE t.raw_ref
      END
    WHEN t.actor_source = 'external_chat' THEN COALESCE(t.raw_ref, t.id)
    WHEN t.actor_source NOT IN ('human', 'git', 'hook', 'import') AND t.raw_ref IS NOT NULL THEN t.raw_ref
  END) AS total_sessions,
  ROUND((unixepoch() - m.created_at) / 86400.0, 1) AS age_days,
  ROUND((unixepoch() - m.updated_at) / 86400.0, 1) AS idle_days,
  m.done_when,
  m.resume_point,
  m.brief_locked,
  CASE
    WHEN COALESCE(MAX(CASE WHEN t.kind = 'blocker' THEN printf('%012d:%s', COALESCE(t.occurred_at, t.created_at), t.id) END), '')
       > COALESCE(MAX(CASE WHEN t.kind IN ('progress', 'grounding') AND t.actor_source NOT IN ('git', 'hook') THEN printf('%012d:%s', COALESCE(t.occurred_at, t.created_at), t.id) END), '')
    THEN 1 ELSE 0
  END AS has_open_blocker,
  m.category,
  m.project_group,
  m.sources_json,
  m.next_action,
  m.repos_json,
  m.playbook_id,
  m.review_due_date,
  m.review_interval_days,
  m.last_reviewed_at,
  m.review_count
FROM matters m
LEFT JOIN traces t ON t.matter_id = m.id
GROUP BY m.id;
"""

_SCHEMA_SQL = f"""
BEGIN;
CREATE TABLE IF NOT EXISTS matters (
  id                   TEXT PRIMARY KEY,
  code                 TEXT NOT NULL UNIQUE,
  seed_text            TEXT NOT NULL,
  current_brief        TEXT,
  done_when            TEXT,
  resume_point         TEXT,
  brief_locked         INTEGER NOT NULL DEFAULT 0 CHECK (brief_locked IN (0, 1)),
  folded_trace_id      TEXT,
  status_gate          TEXT NOT NULL DEFAULT 'active'
                       CHECK (status_gate IN ('proposed', 'active', 'resolved')),
  outcome              TEXT CHECK (outcome IN ('achieved', 'falsified', 'dropped')),
  is_pinned            INTEGER NOT NULL DEFAULT 0 CHECK (is_pinned IN (0, 1)),
  is_grounded          INTEGER NOT NULL DEFAULT 1 CHECK (is_grounded IN (0, 1)),
  visibility           TEXT NOT NULL DEFAULT 'normal' CHECK (visibility IN ('normal', 'local_only')),
  wake_condition       TEXT,
  scope_hint           TEXT,
  baseline_sessions    INTEGER NOT NULL DEFAULT 0,
  created_at           INTEGER NOT NULL,
  updated_at           INTEGER NOT NULL,
  category             TEXT,
  project_group        TEXT,
  sources_json         TEXT,
  next_action          TEXT,
  repos_json           TEXT,
  playbook_id          TEXT,
  review_due_date      TEXT,
  review_interval_days INTEGER CHECK (review_interval_days IS NULL OR (review_interval_days >= 1 AND review_interval_days <= 180)),
  last_reviewed_at     INTEGER,
  review_count         INTEGER NOT NULL DEFAULT 0 CHECK (review_count >= 0),
  CHECK (
    (status_gate = 'resolved' AND outcome IS NOT NULL AND is_pinned = 0) OR
    (status_gate != 'resolved' AND outcome IS NULL)
  )
) STRICT;

CREATE TRIGGER IF NOT EXISTS matters_pin_cap_ins BEFORE INSERT ON matters
WHEN NEW.is_pinned = 1 AND NEW.status_gate = 'active'
  AND (SELECT COUNT(*) FROM matters WHERE is_pinned = 1 AND status_gate = 'active') >= 4
BEGIN
  SELECT RAISE(ABORT, 'ERR_PIN_CAP: active pinned matters cannot exceed 4');
END;

CREATE TRIGGER IF NOT EXISTS matters_pin_cap_upd BEFORE UPDATE OF is_pinned, status_gate ON matters
WHEN NEW.is_pinned = 1 AND NEW.status_gate = 'active'
  AND NOT (OLD.is_pinned = 1 AND OLD.status_gate = 'active')
  AND (SELECT COUNT(*) FROM matters WHERE is_pinned = 1 AND status_gate = 'active') >= 4
BEGIN
  SELECT RAISE(ABORT, 'ERR_PIN_CAP: active pinned matters cannot exceed 4');
END;

CREATE TRIGGER IF NOT EXISTS matters_resolve_outcome_ins BEFORE INSERT ON matters
WHEN NEW.status_gate = 'resolved'
  AND (NEW.outcome IS NULL OR NEW.outcome NOT IN ('achieved', 'falsified', 'dropped'))
BEGIN
  SELECT RAISE(ABORT, 'ERR_INVALID_OUTCOME: resolved matter requires valid outcome (achieved, falsified, dropped)');
END;

CREATE TRIGGER IF NOT EXISTS matters_resolve_outcome_upd BEFORE UPDATE ON matters
WHEN NEW.status_gate = 'resolved'
  AND (NEW.outcome IS NULL OR NEW.outcome NOT IN ('achieved', 'falsified', 'dropped'))
BEGIN
  SELECT RAISE(ABORT, 'ERR_INVALID_OUTCOME: resolved matter requires valid outcome (achieved, falsified, dropped)');
END;

CREATE TABLE IF NOT EXISTS traces (
  id                TEXT PRIMARY KEY,
  idempotency_key   TEXT UNIQUE,
  matter_id         TEXT REFERENCES matters(id),
  actor_source      TEXT NOT NULL,
  kind              TEXT NOT NULL CHECK (kind IN (
                      'intent',
                      'grounding',
                      'progress',
                      'dead_end',
                      'blocker',
                      'context'
                    )),
  summary           TEXT NOT NULL,
  raw_ref           TEXT,
  scope_hint        TEXT,
  visibility        TEXT NOT NULL DEFAULT 'normal' CHECK (visibility IN ('normal', 'local_only')),
  created_at        INTEGER NOT NULL,
  occurred_at       INTEGER
) STRICT;

CREATE TRIGGER IF NOT EXISTS traces_fk_matter_ins BEFORE INSERT ON traces
WHEN NEW.matter_id IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM matters WHERE id = NEW.matter_id)
BEGIN
  SELECT RAISE(ABORT, 'ERR_MATTER_NOT_FOUND: target matter_id does not exist');
END;

CREATE TRIGGER IF NOT EXISTS traces_immutable_del BEFORE DELETE ON traces
BEGIN
  SELECT RAISE(ABORT, 'ERR_IMMUTABLE_TRACE: traces cannot be deleted');
END;

CREATE TRIGGER IF NOT EXISTS traces_auto_ground AFTER INSERT ON traces
WHEN NEW.matter_id IS NOT NULL AND NEW.kind = 'grounding'
BEGIN
  UPDATE matters SET is_grounded = 1 WHERE id = NEW.matter_id AND is_grounded = 0;
END;

CREATE TABLE IF NOT EXISTS session_bindings (
  binding_key       TEXT PRIMARY KEY,
  matter_id         TEXT NOT NULL REFERENCES matters(id),
  bound_at          INTEGER NOT NULL,
  expires_at        INTEGER NOT NULL
) STRICT;

CREATE TABLE IF NOT EXISTS matter_links (
  from_matter_id    TEXT NOT NULL REFERENCES matters(id) ON DELETE CASCADE,
  to_matter_id      TEXT NOT NULL REFERENCES matters(id) ON DELETE CASCADE,
  relation          TEXT NOT NULL CHECK (relation IN ('prereq', 'supports', 'related')),
  created_at        INTEGER NOT NULL,
  PRIMARY KEY (from_matter_id, to_matter_id, relation),
  CHECK (from_matter_id != to_matter_id)
) STRICT;

CREATE INDEX IF NOT EXISTS idx_matters_status_pin ON matters(status_gate, is_pinned);
CREATE INDEX IF NOT EXISTS idx_matters_scope_status ON matters(scope_hint, status_gate);
CREATE INDEX IF NOT EXISTS idx_matters_category ON matters(category, project_group);
CREATE INDEX IF NOT EXISTS idx_traces_matter_id ON traces(matter_id, id);
CREATE INDEX IF NOT EXISTS idx_traces_matter_order ON traces(matter_id, COALESCE(occurred_at, created_at), id);
CREATE INDEX IF NOT EXISTS idx_traces_unassigned ON traces(created_at) WHERE matter_id IS NULL;
CREATE INDEX IF NOT EXISTS idx_session_bindings_expires ON session_bindings(expires_at);
CREATE INDEX IF NOT EXISTS idx_matter_links_to ON matter_links(to_matter_id, relation);

{_TRIGGERS_AND_VIEW_SQL}
PRAGMA user_version = {_SCHEMA_USER_VERSION};
COMMIT;
"""

_MATTER_COLS = (
    "id, code, seed_text, current_brief, folded_trace_id, status_gate, outcome, "
    "is_pinned, is_grounded, visibility, wake_condition, scope_hint, baseline_sessions, "
    "created_at, updated_at, done_when, resume_point, brief_locked, category, project_group, sources_json, "
    "next_action, repos_json, playbook_id, review_due_date, review_interval_days, last_reviewed_at, review_count"
)
_TRACE_COLS = (
    "id, idempotency_key, matter_id, actor_source, kind, summary, raw_ref, scope_hint, visibility, created_at, occurred_at"
)
_PROFILE_COLS = (
    "id, code, display_title, seed_text, current_brief, folded_trace_id, status_gate, outcome, "
    "is_pinned, is_grounded, visibility, wake_condition, scope_hint, baseline_sessions, "
    "created_at, updated_at, trace_count, human_pushes, dead_ends_hit, total_sessions, age_days, idle_days, "
    "done_when, resume_point, brief_locked, has_open_blocker, category, project_group, sources_json, "
    "next_action, repos_json, playbook_id, review_due_date, review_interval_days, last_reviewed_at, review_count"
)


def _row_to_matter(row: Tuple[Any, ...]) -> MatterRecord:
    return MatterRecord(
        id=str(row[0]),
        code=str(row[1]),
        seed_text=str(row[2]),
        current_brief=str(row[3]) if row[3] is not None else None,
        folded_trace_id=str(row[4]) if row[4] is not None else None,
        status_gate=str(row[5]),
        outcome=str(row[6]) if row[6] is not None else None,
        is_pinned=int(row[7]),
        is_grounded=int(row[8]),
        visibility=str(row[9]),
        wake_condition=str(row[10]) if row[10] is not None else None,
        scope_hint=str(row[11]) if row[11] is not None else None,
        baseline_sessions=int(row[12]),
        created_at=int(row[13]),
        updated_at=int(row[14]),
        done_when=str(row[15]) if row[15] is not None else None,
        resume_point=str(row[16]) if row[16] is not None else None,
        brief_locked=int(row[17]) if row[17] is not None else 0,
        category=str(row[18]) if row[18] is not None else None,
        project_group=str(row[19]) if row[19] is not None else None,
        sources_json=str(row[20]) if row[20] is not None else None,
        next_action=str(row[21]) if len(row) > 21 and row[21] is not None else None,
        repos_json=str(row[22]) if len(row) > 22 and row[22] is not None else None,
        playbook_id=str(row[23]) if len(row) > 23 and row[23] is not None else None,
        review_due_date=str(row[24]) if len(row) > 24 and row[24] is not None else None,
        review_interval_days=int(row[25]) if len(row) > 25 and row[25] is not None else None,
        last_reviewed_at=int(row[26]) if len(row) > 26 and row[26] is not None else None,
        review_count=int(row[27]) if len(row) > 27 and row[27] is not None else 0,
    )


def _row_to_trace(row: Tuple[Any, ...]) -> TraceRecord:
    return TraceRecord(
        id=str(row[0]),
        idempotency_key=str(row[1]) if row[1] is not None else None,
        matter_id=str(row[2]) if row[2] is not None else None,
        actor_source=str(row[3]),
        kind=str(row[4]),
        summary=str(row[5]),
        raw_ref=str(row[6]) if row[6] is not None else None,
        scope_hint=str(row[7]) if row[7] is not None else None,
        visibility=str(row[8]),
        created_at=int(row[9]),
        occurred_at=int(row[10]) if row[10] is not None else None,
    )


def _row_to_profile(row: Tuple[Any, ...]) -> MatterProfile:
    return MatterProfile(
        id=str(row[0]),
        code=str(row[1]),
        display_title=str(row[2]),
        seed_text=str(row[3]),
        current_brief=str(row[4]) if row[4] is not None else None,
        folded_trace_id=str(row[5]) if row[5] is not None else None,
        status_gate=str(row[6]),
        outcome=str(row[7]) if row[7] is not None else None,
        is_pinned=int(row[8]),
        is_grounded=int(row[9]),
        visibility=str(row[10]),
        wake_condition=str(row[11]) if row[11] is not None else None,
        scope_hint=str(row[12]) if row[12] is not None else None,
        baseline_sessions=int(row[13]),
        created_at=int(row[14]),
        updated_at=int(row[15]),
        trace_count=int(row[16]),
        human_pushes=int(row[17]),
        dead_ends_hit=int(row[18]),
        total_sessions=int(row[19]),
        age_days=float(row[20]),
        idle_days=float(row[21]),
        done_when=str(row[22]) if row[22] is not None else None,
        resume_point=str(row[23]) if row[23] is not None else None,
        brief_locked=int(row[24]) if row[24] is not None else 0,
        has_open_blocker=int(row[25]) if row[25] is not None else 0,
        category=str(row[26]) if row[26] is not None else None,
        project_group=str(row[27]) if row[27] is not None else None,
        sources_json=str(row[28]) if row[28] is not None else None,
        next_action=str(row[29]) if len(row) > 29 and row[29] is not None else None,
        repos_json=str(row[30]) if len(row) > 30 and row[30] is not None else None,
        playbook_id=str(row[31]) if len(row) > 31 and row[31] is not None else None,
        review_due_date=str(row[32]) if len(row) > 32 and row[32] is not None else None,
        review_interval_days=int(row[33]) if len(row) > 33 and row[33] is not None else None,
        last_reviewed_at=int(row[34]) if len(row) > 34 and row[34] is not None else None,
        review_count=int(row[35]) if len(row) > 35 and row[35] is not None else 0,
    )


def _translate_sqlite_error(exc: sqlite3.Error) -> LedgerError:
    msg = str(exc)
    if "ERR_PIN_CAP" in msg:
        return PinCapExceededError(msg)
    if "ERR_IMMUTABLE_TRACE" in msg:
        return ImmutableTraceError(msg)
    if "ERR_INVALID_OUTCOME" in msg or "outcome" in msg:
        return InvalidOutcomeError(msg)
    return LedgerError("ERR_STORAGE_CONSTRAINT", msg)


def _ensure_or_migrate_schema(con: sqlite3.Connection, *, existed: bool) -> bool:
    """Bootstrap new DB or migrate older databases losslessly. Returns True if newly created."""
    if existed:
        uv_row = con.execute("PRAGMA user_version;").fetchone()
        if uv_row and int(uv_row[0]) >= _SCHEMA_USER_VERSION:
            return False
        tbl_row = con.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name IN ('matters', 'traces', 'session_bindings')"
        ).fetchone()
        if tbl_row and int(tbl_row[0]) == 3:
            m_cols = {str(r[1]) for r in con.execute("PRAGMA table_info(matters);").fetchall()}
            t_cols = {str(r[1]) for r in con.execute("PRAGMA table_info(traces);").fetchall()}
            alter_stmts: List[str] = ["BEGIN;"]
            if "done_when" not in m_cols:
                alter_stmts.append("ALTER TABLE matters ADD COLUMN done_when TEXT;")
            if "resume_point" not in m_cols:
                alter_stmts.append("ALTER TABLE matters ADD COLUMN resume_point TEXT;")
            if "brief_locked" not in m_cols:
                alter_stmts.append(
                    "ALTER TABLE matters ADD COLUMN brief_locked INTEGER NOT NULL DEFAULT 0 CHECK (brief_locked IN (0, 1));"
                )
            if "category" not in m_cols:
                alter_stmts.append("ALTER TABLE matters ADD COLUMN category TEXT;")
            if "project_group" not in m_cols:
                alter_stmts.append("ALTER TABLE matters ADD COLUMN project_group TEXT;")
            if "sources_json" not in m_cols:
                alter_stmts.append("ALTER TABLE matters ADD COLUMN sources_json TEXT;")
            if "next_action" not in m_cols:
                alter_stmts.append("ALTER TABLE matters ADD COLUMN next_action TEXT;")
            if "repos_json" not in m_cols:
                alter_stmts.append("ALTER TABLE matters ADD COLUMN repos_json TEXT;")
            if "playbook_id" not in m_cols:
                alter_stmts.append("ALTER TABLE matters ADD COLUMN playbook_id TEXT;")
            if "review_due_date" not in m_cols:
                alter_stmts.append("ALTER TABLE matters ADD COLUMN review_due_date TEXT;")
            if "review_interval_days" not in m_cols:
                alter_stmts.append(
                    "ALTER TABLE matters ADD COLUMN review_interval_days INTEGER "
                    "CHECK (review_interval_days IS NULL OR (review_interval_days >= 1 AND review_interval_days <= 180));"
                )
            if "last_reviewed_at" not in m_cols:
                alter_stmts.append("ALTER TABLE matters ADD COLUMN last_reviewed_at INTEGER;")
            if "review_count" not in m_cols:
                alter_stmts.append(
                    "ALTER TABLE matters ADD COLUMN review_count INTEGER NOT NULL DEFAULT 0 CHECK (review_count >= 0);"
                )
            if "occurred_at" not in t_cols:
                alter_stmts.append("ALTER TABLE traces ADD COLUMN occurred_at INTEGER;")
            alter_stmts.append(
                """
                CREATE TABLE IF NOT EXISTS matter_links (
                  from_matter_id    TEXT NOT NULL REFERENCES matters(id) ON DELETE CASCADE,
                  to_matter_id      TEXT NOT NULL REFERENCES matters(id) ON DELETE CASCADE,
                  relation          TEXT NOT NULL CHECK (relation IN ('prereq', 'supports', 'related')),
                  created_at        INTEGER NOT NULL,
                  PRIMARY KEY (from_matter_id, to_matter_id, relation),
                  CHECK (from_matter_id != to_matter_id)
                ) STRICT;
                """
            )
            alter_stmts.append("CREATE INDEX IF NOT EXISTS idx_matters_category ON matters(category, project_group);")
            alter_stmts.append(
                "CREATE INDEX IF NOT EXISTS idx_traces_matter_order ON traces(matter_id, COALESCE(occurred_at, created_at), id);"
            )
            alter_stmts.append("CREATE INDEX IF NOT EXISTS idx_matter_links_to ON matter_links(to_matter_id, relation);")
            alter_stmts.append(_TRIGGERS_AND_VIEW_SQL)
            # Losslessly backfill resume_point & category from imported legacy context traces
            alter_stmts.append(
                """
                UPDATE matters
                SET resume_point = TRIM(SUBSTR(
                  (SELECT t.summary FROM traces t WHERE t.matter_id = matters.id AND t.actor_source = 'import' AND instr(t.summary, '来源会话=') > 0 LIMIT 1),
                  instr((SELECT t.summary FROM traces t WHERE t.matter_id = matters.id AND t.actor_source = 'import' AND instr(t.summary, '来源会话=') > 0 LIMIT 1), '来源会话=') + 5
                ))
                WHERE resume_point IS NULL
                  AND EXISTS (
                    SELECT 1 FROM traces t
                    WHERE t.matter_id = matters.id AND t.actor_source = 'import' AND instr(t.summary, '来源会话=') > 0
                  );
                """
            )
            alter_stmts.append(
                """
                UPDATE matters
                SET category = TRIM(
                  CASE
                    WHEN instr(
                      SUBSTR(
                        (SELECT t.summary FROM traces t WHERE t.matter_id = matters.id AND t.actor_source = 'import' AND instr(t.summary, '领域=') > 0 LIMIT 1),
                        instr((SELECT t.summary FROM traces t WHERE t.matter_id = matters.id AND t.actor_source = 'import' AND instr(t.summary, '领域=') > 0 LIMIT 1), '领域=') + 3
                      ),
                      ' | '
                    ) > 0
                    THEN SUBSTR(
                      SUBSTR(
                        (SELECT t.summary FROM traces t WHERE t.matter_id = matters.id AND t.actor_source = 'import' AND instr(t.summary, '领域=') > 0 LIMIT 1),
                        instr((SELECT t.summary FROM traces t WHERE t.matter_id = matters.id AND t.actor_source = 'import' AND instr(t.summary, '领域=') > 0 LIMIT 1), '领域=') + 3
                      ),
                      1,
                      instr(
                        SUBSTR(
                          (SELECT t.summary FROM traces t WHERE t.matter_id = matters.id AND t.actor_source = 'import' AND instr(t.summary, '领域=') > 0 LIMIT 1),
                          instr((SELECT t.summary FROM traces t WHERE t.matter_id = matters.id AND t.actor_source = 'import' AND instr(t.summary, '领域=') > 0 LIMIT 1), '领域=') + 3
                        ),
                        ' | '
                      ) - 1
                    )
                    ELSE SUBSTR(
                      (SELECT t.summary FROM traces t WHERE t.matter_id = matters.id AND t.actor_source = 'import' AND instr(t.summary, '领域=') > 0 LIMIT 1),
                      instr((SELECT t.summary FROM traces t WHERE t.matter_id = matters.id AND t.actor_source = 'import' AND instr(t.summary, '领域=') > 0 LIMIT 1), '领域=') + 3
                    )
                  END
                )
                WHERE category IS NULL
                  AND EXISTS (
                    SELECT 1 FROM traces t
                    WHERE t.matter_id = matters.id AND t.actor_source = 'import' AND instr(t.summary, '领域=') > 0
                  );
                """
            )
            alter_stmts.append(f"PRAGMA user_version = {_SCHEMA_USER_VERSION};")
            alter_stmts.append("COMMIT;")
            con.executescript("\n".join(alter_stmts))
            return False

    con.execute("PRAGMA journal_mode = WAL;")
    con.executescript(_SCHEMA_SQL)
    return True


def _profile_decision_sort_key(prof: MatterProfile, now_ts: int) -> Tuple[int, int, str]:
    """Order matters for deciding the next human action rather than raw message churn."""
    if prof.status_gate == "active":
        wake_due = is_wake_condition_due(prof.wake_condition, now_ts)
        if wake_due or (prof.has_open_blocker and not prof.wake_condition):
            bucket = 0
        elif prof.is_pinned and not prof.wake_condition:
            bucket = 1
        elif not prof.wake_condition:
            bucket = 2
        else:
            bucket = 3
    elif prof.status_gate == "proposed":
        bucket = 4
    else:
        bucket = 5
    return (bucket, -prof.updated_at, prof.id)


class _ConnTx:
    __slots__ = ("store", "ensure_schema", "write_tx", "read_tx", "con", "owns_con", "began")

    def __init__(self, store: SqliteLedgerStore, *, ensure_schema: bool, write_tx: bool, read_tx: bool = False) -> None:
        self.store = store
        self.ensure_schema = ensure_schema
        self.write_tx = write_tx
        self.read_tx = read_tx
        self.con: Optional[sqlite3.Connection] = None
        self.owns_con = False
        self.began = False

    def __enter__(self) -> sqlite3.Connection:
        shared = self.store._shared_con
        if shared is not None:
            con = shared
            self.con = con
            self.owns_con = False
            if self.ensure_schema and not self.store._schema_ready:
                _ensure_or_migrate_schema(con, existed=True)
                self.store._schema_ready = True
        else:
            parent = os.path.dirname(self.store.db_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            existed = os.path.isfile(self.store.db_path)
            con = sqlite3.connect(self.store.db_path, timeout=5.0, isolation_level=None)
            self.con = con
            self.owns_con = not self.store._keep_open
            if self.store._keep_open:
                self.store._shared_con = con
            con.execute("PRAGMA synchronous = NORMAL;")
            con.execute("PRAGMA busy_timeout = 5000;")
            con.execute("PRAGMA foreign_keys = ON;")
            if self.ensure_schema and not self.store._schema_ready:
                _ensure_or_migrate_schema(con, existed=existed)
                self.store._schema_ready = True
        if not con.in_transaction:
            if self.write_tx:
                con.execute("BEGIN IMMEDIATE;")
                self.began = True
            elif self.read_tx:
                con.execute("BEGIN DEFERRED;")
                self.began = True
        return con

    def __exit__(self, exc_type: Any, _exc: Any, _tb: Any) -> None:
        con = self.con
        if con is None:
            return
        try:
            if self.began and con.in_transaction:
                con.execute("ROLLBACK;" if exc_type is not None else "COMMIT;")
        finally:
            if self.owns_con:
                con.close()


class SqliteLedgerStore:
    """Zero-daemon SQLite STRICT WAL implementation of LedgerStore."""

    def __init__(
        self,
        db_path: str | os.PathLike[str],
        *,
        auto_init: bool = True,
        keep_open: bool = False,
    ) -> None:
        _ = auto_init
        self.db_path = os.path.expanduser(os.fspath(db_path))
        self._schema_ready = False
        self._keep_open = keep_open
        self._shared_con: Optional[sqlite3.Connection] = None

    def close(self) -> None:
        con = self._shared_con
        self._shared_con = None
        if con is not None:
            try:
                if con.in_transaction:
                    con.execute("ROLLBACK;")
            finally:
                con.close()

    def _connect(self, *, ensure_schema: bool = True, write_tx: bool = False, read_tx: bool = False) -> _ConnTx:
        return _ConnTx(self, ensure_schema=ensure_schema, write_tx=write_tx, read_tx=read_tx)

    def transaction(self) -> _ConnTx:
        """Group validated writes on a private connection. Only the outer owner commits."""
        if not self._keep_open:
            raise LedgerError("ERR_CONNECTION", "Transactions require keep_open=True")
        return self._connect(write_tx=True)

    def init_schema(self) -> Dict[str, Any]:
        parent = os.path.dirname(self.db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        existed_file = os.path.isfile(self.db_path)
        con = (
            self._shared_con
            if self._shared_con is not None
            else sqlite3.connect(self.db_path, timeout=5.0, isolation_level=None)
        )
        owns = self._shared_con is None and not self._keep_open
        if self._keep_open and self._shared_con is None:
            self._shared_con = con
        try:
            con.execute("PRAGMA synchronous = NORMAL;")
            con.execute("PRAGMA busy_timeout = 5000;")
            con.execute("PRAGMA foreign_keys = ON;")
            jm_row = con.execute("PRAGMA journal_mode = WAL;").fetchone()
            created = _ensure_or_migrate_schema(con, existed=existed_file)
            self._schema_ready = True
            journal_mode = str(jm_row[0]).lower() if jm_row else "wal"
        finally:
            if owns:
                con.close()
        return {
            "ok": True,
            "db_path": self.db_path,
            "created": created,
            "journal_mode": journal_mode,
        }

    def _lookup_matter_in_conn(self, con: sqlite3.Connection, identifier: str) -> Optional[MatterRecord]:
        clean = identifier.strip()
        if not clean:
            return None
        norm_code = normalize_matter_code(clean)
        row = con.execute(
            f"SELECT {_MATTER_COLS} FROM matters WHERE code = ? OR id = ? LIMIT 1",
            (norm_code, clean.upper()),
        ).fetchone()
        if row is not None:
            return _row_to_matter(row)
        rows = con.execute(
            f"SELECT {_MATTER_COLS} FROM matters WHERE id LIKE ? ORDER BY created_at DESC LIMIT 2",
            (f"{clean.upper()}%",),
        ).fetchall()
        if len(rows) == 1:
            return _row_to_matter(rows[0])
        if len(rows) > 1:
            raise AmbiguousPrefixError(clean, [str(r[0]) for r in rows])
        return None

    def get_matter(self, identifier: str) -> Optional[MatterRecord]:
        with self._connect() as con:
            return self._lookup_matter_in_conn(con, identifier)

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
    ) -> MatterRecord:
        clean_text = str(seed_text or "").strip()
        if not clean_text:
            raise LedgerError("ERR_EMPTY_SEED", "seed_text cannot be empty")
        clean_actor = str(actor_source or "human").strip().lower() or "human"
        eff_gate = status_gate if status_gate is not None else ("active" if clean_actor == "human" else "proposed")
        if eff_gate not in VALID_STATUS_GATES:
            raise LedgerError("ERR_INVALID_STATUS", f"Invalid status_gate: {eff_gate!r}")
        if visibility not in VALID_VISIBILITIES:
            raise LedgerError("ERR_INVALID_VISIBILITY", f"Invalid visibility: {visibility!r}")

        clean_next_action = (
            validate_human_copy(next_action, slot="next_action", strict_length=True)
            if isinstance(next_action, str) and next_action.strip()
            else None
        )
        clean_text = validate_human_copy(clean_text, slot="title", strict_length=True) or clean_text
        clean_done = done_when.strip() if isinstance(done_when, str) and done_when.strip() else None
        if clean_done is not None:
            clean_done = validate_human_copy(clean_done, slot="done_when", strict_length=True)

        eff_pinned = 1 if (is_pinned and eff_gate == "active" and not wake_condition) else 0
        eff_grounded = 1 if is_grounded else 0
        ts = int(time.time()) if now_ts is None else int(now_ts)
        mid = matter_id.strip().upper() if matter_id else generate_ulid(ts * 1000 if now_ts is not None else None)
        clean_wake = validate_human_copy(wake_condition, slot="wait")
        clean_resume = resume_point.strip() if isinstance(resume_point, str) and resume_point.strip() else None
        clean_cat = validate_human_copy(category, slot="label")
        clean_grp = validate_human_copy(project_group, slot="label")
        clean_sources = sources_json.strip() if isinstance(sources_json, str) and sources_json.strip() else None
        clean_repos = repos_json.strip() if isinstance(repos_json, str) and repos_json.strip() else None
        clean_playbook = _clean_playbook_id(playbook_id)
        base_sess = max(0, int(baseline_sessions))

        with self._connect(write_tx=True) as con:
            eff_code = normalize_matter_code(code) if code else ""
            if not eff_code:
                for _ in range(32):
                    cand = generate_matter_code()
                    if con.execute("SELECT 1 FROM matters WHERE code = ?", (cand,)).fetchone() is None:
                        eff_code = cand
                        break
                if not eff_code:
                    raise LedgerError("ERR_CODE_COLLISION", "Failed to allocate unique 4-char matter code")
            try:
                con.execute(
                    "INSERT INTO matters ("
                    "id, code, seed_text, current_brief, done_when, resume_point, brief_locked, folded_trace_id, "
                    "status_gate, outcome, is_pinned, is_grounded, visibility, wake_condition, scope_hint, "
                    "baseline_sessions, created_at, updated_at, category, project_group, sources_json, "
                    "next_action, repos_json, playbook_id"
                    ") VALUES (?, ?, ?, NULL, ?, ?, 0, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        mid,
                        eff_code,
                        clean_text,
                        clean_done,
                        clean_resume,
                        eff_gate,
                        outcome,
                        eff_pinned,
                        eff_grounded,
                        visibility,
                        clean_wake,
                        scope_hint,
                        base_sess,
                        ts,
                        ts,
                        clean_cat,
                        clean_grp,
                        clean_sources,
                        clean_next_action,
                        clean_repos,
                        clean_playbook,
                    ),
                )
            except sqlite3.Error as exc:
                raise _translate_sqlite_error(exc) from exc
            return MatterRecord(
                id=mid,
                code=eff_code,
                seed_text=clean_text,
                current_brief=None,
                folded_trace_id=None,
                status_gate=eff_gate,
                outcome=outcome,
                is_pinned=eff_pinned,
                is_grounded=eff_grounded,
                visibility=visibility,
                wake_condition=clean_wake,
                scope_hint=scope_hint,
                baseline_sessions=base_sess,
                created_at=ts,
                updated_at=ts,
                done_when=clean_done,
                resume_point=clean_resume,
                brief_locked=0,
                category=clean_cat,
                project_group=clean_grp,
                sources_json=clean_sources,
                next_action=clean_next_action,
                repos_json=clean_repos,
                playbook_id=clean_playbook,
            )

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
    ) -> TraceAppendResult:
        clean_sum = str(summary or "").strip()
        if not clean_sum:
            raise LedgerError("ERR_EMPTY_SUMMARY", "trace summary cannot be empty")
        clean_kind = str(kind or "").strip().lower()
        if clean_kind not in VALID_TRACE_KINDS:
            raise LedgerError("ERR_INVALID_KIND", f"trace kind must be one of {VALID_TRACE_KINDS}, got {kind!r}")
        if visibility not in VALID_VISIBILITIES:
            raise LedgerError("ERR_INVALID_VISIBILITY", f"Invalid visibility: {visibility!r}")
        clean_actor = str(actor_source or "human").strip().lower() or "human"
        if clean_actor not in ("git", "hook", "import") or curated:
            clean_sum = validate_human_copy(clean_sum, slot="trace", strict_length=True) or clean_sum
        step = validate_human_copy(next_action, slot="next_action")
        if step and not matter_id:
            raise LedgerError("ERR_NO_ACTIVE_MATTER", "Choose a matter for this next step")
        clean_idem = idempotency_key.strip() if isinstance(idempotency_key, str) and idempotency_key.strip() else None
        ts = int(time.time()) if now_ts is None else int(now_ts)
        eff_occurred = int(occurred_at) if occurred_at is not None else None
        tid = trace_id.strip().upper() if trace_id else generate_ulid(ts * 1000 if now_ts is not None else None)

        with self._connect(write_tx=True) as con:
            if clean_idem is not None:
                existing = con.execute(
                    f"SELECT {_TRACE_COLS} FROM traces WHERE idempotency_key = ? LIMIT 1",
                    (clean_idem,),
                ).fetchone()
                if existing is not None:
                    return TraceAppendResult(trace=_row_to_trace(existing), created=False, route_source="idempotent_noop")

            eff_vis = visibility
            if matter_id is not None:
                m_row = con.execute("SELECT visibility FROM matters WHERE id = ?", (matter_id,)).fetchone()
                if m_row is None:
                    raise MatterNotFoundError(matter_id)
                if str(m_row[0]) == "local_only":
                    eff_vis = "local_only"

            try:
                con.execute(
                    "INSERT INTO traces ("
                    "id, idempotency_key, matter_id, actor_source, kind, summary, raw_ref, scope_hint, visibility, created_at, occurred_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        tid,
                        clean_idem,
                        matter_id,
                        clean_actor,
                        clean_kind,
                        clean_sum,
                        raw_ref,
                        scope_hint,
                        eff_vis,
                        ts,
                        eff_occurred,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                if clean_idem is not None and "idempotency_key" in str(exc):
                    existing = con.execute(
                        f"SELECT {_TRACE_COLS} FROM traces WHERE idempotency_key = ? LIMIT 1",
                        (clean_idem,),
                    ).fetchone()
                    if existing is not None:
                        return TraceAppendResult(trace=_row_to_trace(existing), created=False, route_source="idempotent_noop")
                raise _translate_sqlite_error(exc) from exc
            except sqlite3.Error as exc:
                raise _translate_sqlite_error(exc) from exc

            if step and matter_id:
                # An older backfill stays in history without changing what to do now.
                con.execute("UPDATE matters SET next_action=? WHERE id=? AND updated_at<=?",
                            (step, matter_id, eff_occurred if eff_occurred is not None else ts))
            rec = TraceRecord(
                id=tid,
                idempotency_key=clean_idem,
                matter_id=matter_id,
                actor_source=clean_actor,
                kind=clean_kind,
                summary=clean_sum,
                raw_ref=raw_ref,
                scope_hint=scope_hint,
                visibility=eff_vis,
                created_at=ts,
                occurred_at=eff_occurred,
            )
            return TraceAppendResult(trace=rec, created=True, route_source=route_source)

    def attach_trace(self, trace_id_or_prefix: str, matter_identifier: str) -> TraceRecord:
        clean_pref = trace_id_or_prefix.strip().upper()
        if not clean_pref:
            raise TraceNotFoundError(trace_id_or_prefix)
        with self._connect(write_tx=True) as con:
            matter = self._lookup_matter_in_conn(con, matter_identifier)
            if matter is None:
                raise MatterNotFoundError(matter_identifier)

            exact = con.execute(f"SELECT {_TRACE_COLS} FROM traces WHERE id = ?", (clean_pref,)).fetchone()
            if exact is not None:
                t_row = exact
            else:
                matches = con.execute(
                    f"SELECT {_TRACE_COLS} FROM traces WHERE id LIKE ? ORDER BY created_at DESC LIMIT 6",
                    (f"{clean_pref}%",),
                ).fetchall()
                if not matches:
                    raise TraceNotFoundError(trace_id_or_prefix)
                if len(matches) > 1:
                    raise AmbiguousPrefixError(trace_id_or_prefix, [str(r[0]) for r in matches])
                t_row = matches[0]

            tid = str(t_row[0])
            try:
                con.execute("UPDATE traces SET matter_id = ? WHERE id = ?", (matter.id, tid))
            except sqlite3.Error as exc:
                raise _translate_sqlite_error(exc) from exc

            updated = con.execute(f"SELECT {_TRACE_COLS} FROM traces WHERE id = ?", (tid,)).fetchone()
            assert updated is not None
            return _row_to_trace(updated)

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
    ) -> MatterRecord:
        ts = int(time.time()) if now_ts is None else int(now_ts)
        with self._connect(write_tx=True) as con:
            matter = self._lookup_matter_in_conn(con, identifier)
            if matter is None:
                raise MatterNotFoundError(identifier)

            new_status = status_gate if status_gate is not None else matter.status_gate
            new_outcome = outcome if status_gate == "resolved" else (None if new_status != "resolved" else matter.outcome)
            if outcome is not None and status_gate is None:
                new_outcome = outcome
            new_pinned = (1 if is_pinned else 0) if is_pinned is not None else matter.is_pinned
            if new_status == "resolved":
                new_pinned = 0
            new_wake = (
                matter.wake_condition
                if wake_condition is ...
                else validate_human_copy(wake_condition, slot="wait")
            )
            new_vis = matter.visibility
            if visibility == "local_only" or matter.visibility == "local_only":
                new_vis = "local_only"
            elif visibility == "normal":
                new_vis = "normal"

            try:
                con.execute(
                    "UPDATE matters SET status_gate = ?, outcome = ?, is_pinned = ?, "
                    "wake_condition = ?, visibility = ?, updated_at = MAX(updated_at, ?) WHERE id = ?",
                    (new_status, new_outcome, new_pinned, new_wake, new_vis, ts, matter.id),
                )
            except sqlite3.Error as exc:
                raise _translate_sqlite_error(exc) from exc

            row = con.execute(f"SELECT {_MATTER_COLS} FROM matters WHERE id = ?", (matter.id,)).fetchone()
            assert row is not None
            return _row_to_matter(row)

    def bind_session(
        self,
        binding_key: str,
        matter_id: str,
        *,
        ttl_sec: int = DEFAULT_SESSION_TTL_SECONDS,
        now_ts: Optional[int] = None,
    ) -> SessionBindingRecord:
        clean_key = binding_key.strip()
        if not clean_key:
            raise LedgerError("ERR_EMPTY_BINDING_KEY", "binding_key cannot be empty")
        ts = int(time.time()) if now_ts is None else int(now_ts)
        expires = ts + max(1, int(ttl_sec))
        with self._connect(write_tx=True) as con:
            con.execute(
                "INSERT INTO session_bindings (binding_key, matter_id, bound_at, expires_at) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(binding_key) DO UPDATE SET "
                "matter_id = excluded.matter_id, bound_at = excluded.bound_at, expires_at = excluded.expires_at",
                (clean_key, matter_id, ts, expires),
            )
            return SessionBindingRecord(
                binding_key=clean_key,
                matter_id=matter_id,
                bound_at=ts,
                expires_at=expires,
            )

    def get_active_binding(self, binding_key: str, *, now_ts: Optional[int] = None) -> Optional[SessionBindingRecord]:
        clean_key = binding_key.strip()
        if not clean_key:
            return None
        ts = int(time.time()) if now_ts is None else int(now_ts)
        with self._connect() as con:
            row = con.execute(
                "SELECT sb.binding_key, sb.matter_id, sb.bound_at, sb.expires_at "
                "FROM session_bindings sb "
                "JOIN matters m ON m.id = sb.matter_id "
                "WHERE sb.binding_key = ? AND sb.expires_at > ? AND m.status_gate = 'active'",
                (clean_key, ts),
            ).fetchone()
            if row is None:
                return None
            return SessionBindingRecord(
                binding_key=str(row[0]),
                matter_id=str(row[1]),
                bound_at=int(row[2]),
                expires_at=int(row[3]),
            )

    def clear_session_binding(self, binding_key: str) -> bool:
        clean_key = binding_key.strip()
        if not clean_key:
            return False
        with self._connect(write_tx=True) as con:
            cur = con.execute("DELETE FROM session_bindings WHERE binding_key = ?", (clean_key,))
            return cur.rowcount > 0

    def clear_bindings_for_matter(self, matter_id: str) -> int:
        with self._connect(write_tx=True) as con:
            cur = con.execute("DELETE FROM session_bindings WHERE matter_id = ?", (matter_id,))
            return int(cur.rowcount)

    def find_unique_active_matter_by_scope(self, scope_hint: str) -> Optional[MatterRecord]:
        if not scope_hint:
            return None
        needle = f'"{scope_hint}"'
        with self._connect() as con:
            rows = con.execute(
                f"SELECT {_MATTER_COLS} FROM matters WHERE status_gate = 'active' "
                "AND (scope_hint = ? OR (repos_json IS NOT NULL AND instr(repos_json, ?) > 0)) LIMIT 2",
                (scope_hint, needle),
            ).fetchall()
            if len(rows) == 1:
                return _row_to_matter(rows[0])
            return None

    def list_traces(
        self,
        *,
        matter_id: Optional[str] = None,
        unassigned_only: bool = False,
        after_trace_id: Optional[str] = None,
        kinds: Optional[Sequence[str]] = None,
        limit: Optional[int] = 200,
    ) -> List[TraceRecord]:
        clauses: List[str] = []
        params: List[Any] = []
        if unassigned_only:
            clauses.append("matter_id IS NULL")
        elif matter_id is not None:
            clauses.append("matter_id = ?")
            params.append(matter_id)
        if after_trace_id:
            clauses.append("id > ?")
            params.append(after_trace_id)
        if kinds:
            placeholders = ", ".join("?" for _ in kinds)
            clauses.append(f"kind IN ({placeholders})")
            params.extend(kinds)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(-1 if limit is None else max(1, int(limit)))
        with self._connect() as con:
            rows = con.execute(
                f"SELECT {_TRACE_COLS} FROM traces {where_sql} ORDER BY COALESCE(occurred_at, created_at) ASC, id ASC LIMIT ?",
                params,
            ).fetchall()
            return [_row_to_trace(r) for r in rows]

    def read_snapshot(self) -> _ConnTx:
        """Open a single shared DEFERRED read transaction for consistent multi-query snapshots."""
        if not self._keep_open:
            raise LedgerError("ERR_CONNECTION", "Read snapshots require keep_open=True")
        return self._connect(ensure_schema=True, write_tx=False, read_tx=True)

    def list_traces_by_matters(self, matter_ids: Sequence[str]) -> Dict[str, List[TraceRecord]]:
        unique_ids = list(dict.fromkeys(mid for mid in matter_ids if mid))
        if not unique_ids:
            return {}
        grouped: Dict[str, List[TraceRecord]] = {mid: [] for mid in unique_ids}
        with self._connect() as con:
            for idx in range(0, len(unique_ids), _BATCH_IN_CHUNK_SIZE):
                chunk = unique_ids[idx : idx + _BATCH_IN_CHUNK_SIZE]
                placeholders = ", ".join("?" for _ in chunk)
                rows = con.execute(
                    f"SELECT {_TRACE_COLS} FROM traces WHERE matter_id IN ({placeholders}) "
                    "ORDER BY matter_id ASC, COALESCE(occurred_at, created_at) ASC, id ASC",
                    chunk,
                ).fetchall()
                for row in rows:
                    tr = _row_to_trace(row)
                    if tr.matter_id is not None:
                        grouped[tr.matter_id].append(tr)
        return grouped

    def count_unassigned_traces(self) -> int:
        with self._connect() as con:
            row = con.execute("SELECT COUNT(*) FROM traces WHERE matter_id IS NULL").fetchone()
            return int(row[0]) if row else 0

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
    ) -> FoldResult:
        ts = int(time.time()) if now_ts is None else int(now_ts)
        wants_write = (
            new_brief is not None
            or clear_brief
            or next_action is not ...
            or done_when is not ...
            or resume_point is not ...
            or category is not ...
            or project_group is not ...
            or sources_json is not ...
            or repos_json is not ...
            or playbook_id is not ...
            or lock_brief is not None
        )
        with self._connect(write_tx=wants_write) as con:
            matter = self._lookup_matter_in_conn(con, identifier)
            if matter is None:
                raise MatterNotFoundError(identifier)

            params: List[Any] = [matter.id]
            cursor_clause = ""
            if matter.folded_trace_id:
                cursor_clause = " AND id > ?"
                params.append(matter.folded_trace_id)
            delta_rows = con.execute(
                f"SELECT {_TRACE_COLS} FROM traces WHERE matter_id = ?{cursor_clause} ORDER BY id ASC",
                params,
            ).fetchall()
            deltas = tuple(_row_to_trace(r) for r in delta_rows)

            if not wants_write:
                return FoldResult(matter=matter, delta_traces=deltas, updated=False)

            if is_auto and matter.brief_locked and not force:
                return FoldResult(matter=matter, delta_traces=deltas, updated=False, skipped_locked=True)

            if next_action is ...:
                eff_next_action = matter.next_action
            elif isinstance(next_action, str) and next_action.strip():
                eff_next_action = validate_human_copy(next_action, slot="next_action", strict_length=True)
            else:
                eff_next_action = None


            if clear_brief:
                next_brief: Optional[str] = None
            elif new_brief is not None:
                clean_brief = new_brief.strip()
                if not clean_brief:
                    raise LedgerError("ERR_EMPTY_BRIEF", "Folded brief text cannot be empty")
                clean_brief = validate_human_copy(clean_brief, slot="summary", strict_length=True) or clean_brief
                next_brief = clean_brief
            else:
                next_brief = matter.current_brief

            if done_when is ...:
                next_done = matter.done_when
            elif isinstance(done_when, str) and done_when.strip():
                raw_done = done_when.strip()
                next_done = validate_human_copy(raw_done, slot="done_when")
            else:
                next_done = None

            next_resume = (
                matter.resume_point
                if resume_point is ...
                else (resume_point.strip() if isinstance(resume_point, str) and resume_point.strip() else None)
            )
            next_category = (
                matter.category
                if category is ...
                else validate_human_copy(category, slot="label")
            )
            next_group = (
                matter.project_group
                if project_group is ...
                else validate_human_copy(project_group, slot="label")
            )
            next_sources = (
                matter.sources_json
                if sources_json is ...
                else (sources_json.strip() if isinstance(sources_json, str) and sources_json.strip() else None)
            )
            next_repos = (
                matter.repos_json
                if repos_json is ...
                else (repos_json.strip() if isinstance(repos_json, str) and repos_json.strip() else None)
            )
            next_playbook = (
                matter.playbook_id
                if playbook_id is ...
                else _clean_playbook_id(playbook_id if isinstance(playbook_id, str) else None)
            )
            next_locked = matter.brief_locked if lock_brief is None else (1 if lock_brief else 0)

            advance_cursor = (new_brief is not None or clear_brief) or through_trace_id is not None
            target_cursor = (
                through_trace_id.strip().upper()
                if through_trace_id
                else (deltas[-1].id if (advance_cursor and deltas) else matter.folded_trace_id)
            )
            if target_cursor is not None:
                chk = con.execute(
                    "SELECT 1 FROM traces WHERE id = ? AND matter_id = ?",
                    (target_cursor, matter.id),
                ).fetchone()
                if chk is None:
                    raise TraceNotFoundError(target_cursor)

            new_vis = (
                "local_only"
                if (visibility == "local_only" or matter.visibility == "local_only")
                else matter.visibility
            )
            con.execute(
                "UPDATE matters SET current_brief = ?, next_action = ?, done_when = ?, resume_point = ?, "
                "brief_locked = ?, folded_trace_id = ?, category = ?, project_group = ?, sources_json = ?, "
                "repos_json = ?, playbook_id = ?, visibility = ?, updated_at = MAX(updated_at, ?) WHERE id = ?",
                (
                    next_brief,
                    eff_next_action,
                    next_done,
                    next_resume,
                    next_locked,
                    target_cursor,
                    next_category,
                    next_group,
                    next_sources,
                    next_repos,
                    next_playbook,
                    new_vis,
                    ts,
                    matter.id,
                ),
            )
            updated_row = con.execute(f"SELECT {_MATTER_COLS} FROM matters WHERE id = ?", (matter.id,)).fetchone()
            assert updated_row is not None
            return FoldResult(matter=_row_to_matter(updated_row), delta_traces=deltas, updated=True)

    def add_link(
        self,
        from_identifier: str,
        to_identifier: str,
        relation: str,
        *,
        now_ts: Optional[int] = None,
    ) -> MatterLinkRecord:
        clean_rel = str(relation or "").strip().lower()
        if clean_rel not in VALID_LINK_RELATIONS:
            raise LedgerError("ERR_INVALID_LINK_RELATION", f"Relation must be one of {VALID_LINK_RELATIONS}")
        ts = int(time.time()) if now_ts is None else int(now_ts)
        with self._connect(write_tx=True) as con:
            src = self._lookup_matter_in_conn(con, from_identifier)
            if src is None:
                raise MatterNotFoundError(from_identifier)
            dst = self._lookup_matter_in_conn(con, to_identifier)
            if dst is None:
                raise MatterNotFoundError(to_identifier)
            if src.id == dst.id:
                raise LedgerError("ERR_LINK_SELF", "A matter cannot link to itself")

            if clean_rel == "related":
                a_id, b_id = (src.id, dst.id) if src.id < dst.id else (dst.id, src.id)
            else:
                a_id, b_id = src.id, dst.id
                # Prevent directed cycles for prereq / supports chains
                visited = {b_id}
                stack = [b_id]
                while stack:
                    cur_id = stack.pop()
                    if cur_id == a_id:
                        raise LedgerError("ERR_LINK_CYCLE", f"Adding this {clean_rel} link would create a cycle")
                    next_rows = con.execute(
                        "SELECT to_matter_id FROM matter_links WHERE from_matter_id = ? AND relation = ?",
                        (cur_id, clean_rel),
                    ).fetchall()
                    for (nxt,) in next_rows:
                        nxt_id = str(nxt)
                        if nxt_id == a_id:
                            raise LedgerError("ERR_LINK_CYCLE", f"Adding this {clean_rel} link would create a cycle")
                        if nxt_id not in visited:
                            visited.add(nxt_id)
                            stack.append(nxt_id)

            try:
                con.execute(
                    "INSERT OR IGNORE INTO matter_links (from_matter_id, to_matter_id, relation, created_at) "
                    "VALUES (?, ?, ?, ?)",
                    (a_id, b_id, clean_rel, ts),
                )
            except sqlite3.Error as exc:
                raise _translate_sqlite_error(exc) from exc
            row = con.execute(
                "SELECT from_matter_id, to_matter_id, relation, created_at FROM matter_links "
                "WHERE from_matter_id = ? AND to_matter_id = ? AND relation = ?",
                (a_id, b_id, clean_rel),
            ).fetchone()
            assert row is not None
            return MatterLinkRecord(str(row[0]), str(row[1]), str(row[2]), int(row[3]))

    def remove_link(self, from_identifier: str, to_identifier: str, relation: str) -> bool:
        clean_rel = str(relation or "").strip().lower()
        if clean_rel not in VALID_LINK_RELATIONS:
            raise LedgerError("ERR_INVALID_LINK_RELATION", f"Relation must be one of {VALID_LINK_RELATIONS}")
        with self._connect(write_tx=True) as con:
            src = self._lookup_matter_in_conn(con, from_identifier)
            if src is None:
                raise MatterNotFoundError(from_identifier)
            dst = self._lookup_matter_in_conn(con, to_identifier)
            if dst is None:
                raise MatterNotFoundError(to_identifier)
            if clean_rel == "related":
                a_id, b_id = (src.id, dst.id) if src.id < dst.id else (dst.id, src.id)
            else:
                a_id, b_id = src.id, dst.id
            cur = con.execute(
                "DELETE FROM matter_links WHERE from_matter_id = ? AND to_matter_id = ? AND relation = ?",
                (a_id, b_id, clean_rel),
            )
            return cur.rowcount > 0

    def list_all_links(self) -> List[MatterLinkRecord]:
        with self._connect() as con:
            rows = con.execute(
                "SELECT from_matter_id, to_matter_id, relation, created_at "
                "FROM matter_links ORDER BY created_at ASC, from_matter_id ASC, to_matter_id ASC"
            ).fetchall()
            return [MatterLinkRecord(str(r[0]), str(r[1]), str(r[2]), int(r[3])) for r in rows]

    def list_links_for_matter(self, matter_id: str) -> List[MatterLinkRecord]:
        with self._connect() as con:
            rows = con.execute(
                "SELECT from_matter_id, to_matter_id, relation, created_at FROM matter_links "
                "WHERE from_matter_id = ? OR to_matter_id = ? "
                "ORDER BY created_at ASC, from_matter_id ASC, to_matter_id ASC",
                (matter_id, matter_id),
            ).fetchall()
            return [MatterLinkRecord(str(r[0]), str(r[1]), str(r[2]), int(r[3])) for r in rows]

    def get_matter_stubs_by_ids(self, matter_ids: Sequence[str]) -> Dict[str, Dict[str, Any]]:
        unique_ids = list(dict.fromkeys(mid for mid in matter_ids if mid))
        if not unique_ids:
            return {}
        out: Dict[str, Dict[str, Any]] = {}
        with self._connect() as con:
            for idx in range(0, len(unique_ids), _BATCH_IN_CHUNK_SIZE):
                chunk = unique_ids[idx : idx + _BATCH_IN_CHUNK_SIZE]
                placeholders = ", ".join("?" for _ in chunk)
                rows = con.execute(
                    f"SELECT id, code, seed_text, current_brief, status_gate, outcome, category, review_due_date "
                    f"FROM matters WHERE id IN ({placeholders})",
                    chunk,
                ).fetchall()
                for row in rows:
                    out[str(row[0])] = {
                        "id": str(row[0]),
                        "code": str(row[1]),
                        "displayTitle": str(row[2]),
                        "currentBrief": str(row[3]) if row[3] is not None else None,
                        "statusGate": str(row[4]),
                        "outcome": str(row[5]) if row[5] is not None else None,
                        "category": str(row[6]) if row[6] is not None else None,
                        "reviewDueDate": str(row[7]) if row[7] is not None else None,
                    }
        return out

    def update_review(
        self,
        identifier: str,
        *,
        action: str,
        next_days: Optional[int] = None,
        now_ts: Optional[int] = None,
    ) -> MatterRecord:
        clean_action = str(action or "").strip().lower()
        if clean_action not in ("schedule", "pass", "miss", "clear"):
            raise LedgerError("ERR_INVALID_REVIEW_ACTION", f"Invalid review action: {action!r}")
        ts = int(time.time()) if now_ts is None else int(now_ts)
        today_ymd = _local_day_ymd(ts)
        today_num = _days_from_ymd(today_ymd)
        assert today_num is not None

        with self._connect(write_tx=True) as con:
            matter = self._lookup_matter_in_conn(con, identifier)
            if matter is None:
                raise MatterNotFoundError(identifier)

            new_due: Optional[str] = matter.review_due_date
            new_interval: Optional[int] = matter.review_interval_days
            new_last: Optional[int] = matter.last_reviewed_at
            new_count: int = matter.review_count

            if clean_action == "clear":
                new_due = None
                new_interval = None
            elif clean_action == "schedule":
                days = MIN_REVIEW_INTERVAL_DAYS if next_days is None else int(next_days)
                days = max(MIN_REVIEW_INTERVAL_DAYS, min(MAX_REVIEW_INTERVAL_DAYS, days))
                new_interval = days
                new_due = _ymd_from_days(today_num + days)
            elif clean_action == "pass":
                cur_interval = matter.review_interval_days or MIN_REVIEW_INTERVAL_DAYS
                due_num = _days_from_ymd(matter.review_due_date)
                same_day = (
                    matter.last_reviewed_at is not None
                    and _local_day_ymd(matter.last_reviewed_at) == today_ymd
                )
                if same_day and due_num is not None and due_num > today_num:
                    next_interval = cur_interval
                elif due_num is None:
                    next_interval = min(MAX_REVIEW_INTERVAL_DAYS, max(2, cur_interval * 2))
                elif today_num >= due_num:
                    if today_num >= due_num + cur_interval:
                        next_interval = min(MAX_REVIEW_INTERVAL_DAYS, cur_interval * 3)
                    else:
                        next_interval = min(MAX_REVIEW_INTERVAL_DAYS, cur_interval * 2)
                else:
                    next_interval = cur_interval
                new_interval = max(MIN_REVIEW_INTERVAL_DAYS, min(MAX_REVIEW_INTERVAL_DAYS, next_interval))
                new_due = _ymd_from_days(today_num + new_interval)
                new_last = ts
                new_count = matter.review_count + 1
            elif clean_action == "miss":
                cur_interval = matter.review_interval_days or MIN_REVIEW_INTERVAL_DAYS
                new_interval = max(MIN_REVIEW_INTERVAL_DAYS, cur_interval // 2)
                new_due = _ymd_from_days(today_num + new_interval)
                new_last = ts
                new_count = matter.review_count + 1

            try:
                con.execute(
                    "UPDATE matters SET review_due_date = ?, review_interval_days = ?, "
                    "last_reviewed_at = ?, review_count = ? WHERE id = ?",
                    (new_due, new_interval, new_last, new_count, matter.id),
                )
            except sqlite3.Error as exc:
                raise _translate_sqlite_error(exc) from exc
            row = con.execute(f"SELECT {_MATTER_COLS} FROM matters WHERE id = ?", (matter.id,)).fetchone()
            assert row is not None
            return _row_to_matter(row)

    def set_copy(self, identifier: str, slot: str, original: str, *, en: str, zh: str) -> None:
        """Store reviewed translations without editing historical source text."""
        if slot not in ("title", "summary", "next_action", "done_when", "trace", "wait", "label", "source"):
            raise LedgerError("ERR_COPY_SLOT", "Unknown text field")
        english, chinese = validate_reviewed_copy(en, zh, slot=slot)
        if not original:
            raise LedgerError("ERR_COPY_LANGUAGE", "An original value is required")
        with self._connect(write_tx=True) as con:
            matter = self._lookup_matter_in_conn(con, identifier)
            if not matter:
                raise MatterNotFoundError(identifier)
            con.execute("INSERT OR REPLACE INTO matter_copy VALUES (?,?,?,?,?)",
                        (matter.id, slot, original, english, chinese))

    def read_copy(self, matter_id: str) -> Dict[Tuple[str, str], Tuple[str, str]]:
        with self._connect() as con:
            return {(slot, source): (en, zh) for slot, source, en, zh in con.execute(
                "SELECT slot,original,en,zh FROM matter_copy WHERE matter_id=?", (matter_id,))}

    def read_copies_by_matters(
        self, matter_ids: Sequence[str]
    ) -> Dict[str, Dict[Tuple[str, str], Tuple[str, str]]]:
        unique_ids = list(dict.fromkeys(mid for mid in matter_ids if mid))
        if not unique_ids:
            return {}
        grouped: Dict[str, Dict[Tuple[str, str], Tuple[str, str]]] = {mid: {} for mid in unique_ids}
        with self._connect() as con:
            for idx in range(0, len(unique_ids), _BATCH_IN_CHUNK_SIZE):
                chunk = unique_ids[idx : idx + _BATCH_IN_CHUNK_SIZE]
                placeholders = ", ".join("?" for _ in chunk)
                rows = con.execute(
                    f"SELECT matter_id, slot, original, en, zh FROM matter_copy WHERE matter_id IN ({placeholders})",
                    chunk,
                ).fetchall()
                for matter_id, slot, source, en, zh in rows:
                    grouped[str(matter_id)][(str(slot), str(source))] = (str(en), str(zh))
        return grouped

    def query_profile(
        self,
        identifier: Optional[str] = None,
        *,
        include_resolved: bool = False,
        include_sunk_proposed: bool = False,
        now_ts: Optional[int] = None,
    ) -> List[MatterProfile]:
        ts = int(time.time()) if now_ts is None else int(now_ts)
        with self._connect() as con:
            if identifier is not None:
                matter = self._lookup_matter_in_conn(con, identifier)
                if matter is None:
                    raise MatterNotFoundError(identifier)
                row = con.execute(
                    f"SELECT {_PROFILE_COLS} FROM matter_emergent_profile WHERE id = ?",
                    (matter.id,),
                ).fetchone()
                return [_row_to_profile(row)] if row is not None else []

            clauses: List[str] = []
            params: List[Any] = []
            if not include_resolved:
                clauses.append("status_gate != 'resolved'")
            if not include_sunk_proposed:
                clauses.append("NOT (status_gate = 'proposed' AND created_at <= ?)")
                params.append(ts - PROPOSED_SINK_SECONDS)
            where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            rows = con.execute(
                f"SELECT {_PROFILE_COLS} FROM matter_emergent_profile {where_sql} "
                "ORDER BY is_pinned DESC, updated_at DESC, id DESC",
                params,
            ).fetchall()
            profiles = [_row_to_profile(r) for r in rows]
            profiles.sort(key=lambda p: _profile_decision_sort_key(p, ts))
            return profiles


def __getattr__(name: str) -> Any:
    if name == "LedgerStore":
        try:
            from .protocol import LedgerStore
        except ImportError:
            from protocol import LedgerStore  # type: ignore[no-redef]
        globals()["LedgerStore"] = LedgerStore
        return LedgerStore
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
