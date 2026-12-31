"""ObservationV1 schema normalization and validation for opt-in live telemetry."""

from __future__ import annotations

import hashlib
import math
import os
import re
import time
from typing import Any, Dict, Mapping, Optional, Tuple

from .schema import parse_iso_timestamp, scrub_sensitive_text, ts_to_iso

OBSERVATION_SCHEMA_VERSION = 1
MAX_OBSERVATION_BYTES = 32 * 1024
MAX_SUMMARY_CHARS = 240
MAX_COMMAND_CHARS = 2048
MAX_SQLITE_SAFE_INT = (1 << 62) - 1
MAX_PROCESS_PID = (1 << 31) - 1
MIN_VALID_EPOCH_SEC = 1_000_000_000.0
MAX_FUTURE_SKEW_SEC = 300.0

VALID_SOURCES = frozenset({
    "claude_hook",
    "codex_hook",
    "pi_extension",
    "osc_7501",
    "jsonl_poll",
})

# Historical sources retained for read-only compatibility with existing local SQLite rows.
RETIRED_SOURCES = frozenset({
    "bounty_runner",
})

VALID_EVENT_TYPES = frozenset({
    "session_start",
    "session_end",
    "permission_request",
    "permission_notification",
    "permission_denied",
    "ui_prompt_start",
    "ui_prompt_end",
    "tool_start",
    "tool_end",
    "tool_failure",
    "turn_stop",
    "status_report",
    "human_intervention",
})

_SAFE_ID_CHARS_RE = re.compile(r"^[A-Za-z0-9_.:/-]+$")
_SOURCE_PROVIDER_PREFIX = {
    "claude_hook": "claude",
    "codex_hook": "codex",
    "pi_extension": "pi",
    "osc_7501": "terminal",
    "bounty_runner": "bounty",
    "jsonl_poll": "session",
}
_KNOWN_PROVIDER_PREFIXES = frozenset({"claude", "codex", "pi", "antigravity", "terminal", "bounty", "session"})


def canonical_session_key(source: str, session_key: str, *, source_instance: str = "") -> str:
    """Return a canonical provider-qualified session identifier (e.g., `claude:<id>`)."""
    clean_src = str(source or "").strip().lower()
    clean_sk = str(session_key or "").strip()
    clean_inst = str(source_instance or "").strip()
    if not clean_sk:
        return ""
    inst_suffix = f"@{clean_inst}" if (clean_inst and clean_inst.lower() != clean_src) else ""
    if ":" in clean_sk:
        prefix, rest = clean_sk.split(":", 1)
        if prefix.lower() in _KNOWN_PROVIDER_PREFIXES and rest.strip():
            return f"{prefix.lower()}{inst_suffix}:{rest.strip()}"
    prov = _SOURCE_PROVIDER_PREFIX.get(clean_src, clean_src or "live")
    return f"{prov}{inst_suffix}:{clean_sk}"


def _has_invalid_unicode(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        value.encode("utf-8")
        return False
    except UnicodeEncodeError:
        return True


def _payload_has_invalid_unicode(obj: Any) -> bool:
    if isinstance(obj, str):
        return _has_invalid_unicode(obj)
    if isinstance(obj, Mapping):
        return any(_has_invalid_unicode(k) or _payload_has_invalid_unicode(v) for k, v in obj.items())
    if isinstance(obj, (list, tuple)):
        return any(_payload_has_invalid_unicode(v) for v in obj)
    return False


def _clean_short(val: Any, max_len: int = 120) -> str:
    raw = str(val or "").replace("\x00", "")
    if not raw.strip():
        return ""
    scrubbed = scrub_sensitive_text(raw)
    return " ".join(scrubbed.split()).strip()[:max_len]


def _clean_id(val: Any, fallback_prefix: str = "") -> str:
    raw = str(val or "").strip()
    if not raw:
        return ""
    scrubbed = scrub_sensitive_text(raw)
    if _SAFE_ID_CHARS_RE.fullmatch(scrubbed) and ".." not in scrubbed:
        if len(scrubbed) <= 160:
            return scrubbed
        digest = hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:16]
        candidate = f"{scrubbed[:143]}-{digest}"
        if scrub_sensitive_text(candidate) == candidate and _SAFE_ID_CHARS_RE.fullmatch(candidate) and ".." not in candidate:
            return candidate
        return f"{fallback_prefix}{digest}" if fallback_prefix else digest
    digest = hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:16]
    return f"{fallback_prefix}{digest}" if fallback_prefix else digest


def normalize_observation(
    payload: Mapping[str, Any],
    *,
    received_ts: Optional[float] = None,
    lifecycle_only: bool = False,
) -> Tuple[Optional[Dict[str, Any]], str]:
    """Validate, scrub, and normalize an incoming ObservationV1 payload.

    Returns (normalized_dict, "") on success or (None, fixed_reason_code) on rejection.
    """
    if not isinstance(payload, Mapping):
        return None, "payload_not_object"
    if _payload_has_invalid_unicode(payload):
        return None, "invalid_unicode"

    ver = payload.get("version", OBSERVATION_SCHEMA_VERSION)
    if isinstance(ver, bool) or ver != OBSERVATION_SCHEMA_VERSION:
        return None, "unsupported_version"

    source = str(payload.get("source") or "").strip().lower()
    if source not in VALID_SOURCES:
        return None, "invalid_source"

    event_type = str(payload.get("eventType") or payload.get("event_type") or "").strip().lower()
    if event_type not in VALID_EVENT_TYPES:
        return None, "invalid_event_type"

    session_key = _clean_id(payload.get("sessionKey") or payload.get("session_key"), "sess-")
    if not session_key:
        return None, "missing_session_key"

    recv_epoch = float(received_ts) if received_ts is not None else time.time()
    received_at = ts_to_iso(recv_epoch)

    raw_occ = payload.get("occurredAt") if "occurredAt" in payload else payload.get("occurred_at")
    occ_ts: Optional[float] = None
    occurred_at = ""
    if raw_occ is not None and str(raw_occ).strip() != "":
        if isinstance(raw_occ, bool):
            return None, "invalid_occurred_at"
        try:
            parsed_occ = parse_iso_timestamp(raw_occ)
        except (OverflowError, ValueError, OSError, TypeError):
            return None, "invalid_occurred_at"
        if (
            parsed_occ is None
            or not math.isfinite(parsed_occ)
            or parsed_occ < MIN_VALID_EPOCH_SEC
            or parsed_occ > (recv_epoch + MAX_FUTURE_SKEW_SEC)
        ):
            return None, "invalid_occurred_at"
        occ_ts = float(parsed_occ)
        try:
            occurred_at = ts_to_iso(occ_ts)
        except (OverflowError, ValueError, OSError):
            return None, "invalid_occurred_at"

    source_instance = _clean_short(payload.get("sourceInstance") or payload.get("source_instance") or source, 80)

    raw_seq = payload.get("sourceSequence") if "sourceSequence" in payload else payload.get("source_sequence")
    source_seq: Optional[int] = None
    if raw_seq is not None:
        if isinstance(raw_seq, bool) or not isinstance(raw_seq, int) or raw_seq < 0 or raw_seq > MAX_SQLITE_SAFE_INT:
            return None, "invalid_source_sequence"
        source_seq = int(raw_seq)

    request_id = _clean_id(payload.get("requestId") or payload.get("request_id"), "req-")
    tool_call_id = _clean_id(payload.get("toolCallId") or payload.get("tool_call_id"), "call-")
    turn_id = _clean_id(payload.get("turnId") or payload.get("turn_id"), "turn-")
    tool_name = _clean_short(payload.get("tool") or payload.get("toolName") or "", 80)
    summary = _clean_short(payload.get("summary") or "", MAX_SUMMARY_CHARS)

    # Historical tool completions used solely to correlate prompts need IDs,
    # tool name and timestamps. Never materialize their command in that path.
    # The whole payload (including command text) was checked for invalid Unicode.
    omit_command = lifecycle_only and event_type in ("tool_end", "tool_failure")
    raw_cmd = "" if omit_command else str(payload.get("command") or "").strip()
    scrubbed_cmd = scrub_sensitive_text(raw_cmd) if raw_cmd else ""
    cmd_truncated = bool(
        payload.get("commandTruncated") is True
        or payload.get("command_truncated") is True
        or len(raw_cmd) > MAX_COMMAND_CHARS
        or len(scrubbed_cmd) > MAX_COMMAND_CHARS
    )
    command = scrubbed_cmd[:MAX_COMMAND_CHARS]

    raw_cwd = str(payload.get("cwd") or "").strip()
    cwd = ""
    if raw_cwd and "\x00" not in raw_cwd and "\r" not in raw_cwd and "\n" not in raw_cwd and len(raw_cwd) <= 512:
        cwd = scrub_sensitive_text(os.path.normpath(raw_cwd))[:512]

    workspace_id = _clean_id(payload.get("workspaceId") or payload.get("workspace_id"), "ws-")
    evidence_ref = _clean_short(payload.get("evidenceRef") or payload.get("evidence_ref") or "", 180)

    proc_raw = payload.get("process")
    process_info: Optional[Dict[str, Any]] = None
    if proc_raw is not None:
        if not isinstance(proc_raw, Mapping):
            return None, "invalid_process_info"
        raw_pid = proc_raw.get("pid")
        if raw_pid is not None:
            if isinstance(raw_pid, bool) or not isinstance(raw_pid, int) or raw_pid < 2 or raw_pid > MAX_PROCESS_PID:
                return None, "invalid_process_pid"
            raw_start = proc_raw.get("startIdentity")
            start_id = _clean_short(raw_start or "", 64)
            if start_id and (not start_id.isascii() or not start_id.isdigit()):
                return None, "invalid_process_start_identity"
            process_info = {
                "pid": int(raw_pid),
                "startIdentity": start_id,
                "bootIdentity": _clean_short(proc_raw.get("bootIdentity") or "", 64),
            }

    obs_id = _clean_id(payload.get("observationId") or payload.get("observation_id"))
    if not obs_id:
        seq_part = "" if source_seq is None else str(source_seq)
        basis = f"{source}|{source_instance}|{session_key}|{event_type}|{occurred_at or received_at}|{seq_part}|{turn_id}|{request_id}|{tool_call_id}|{summary[:64]}"
        obs_id = "obs_" + hashlib.sha256(basis.encode("utf-8", errors="replace")).hexdigest()[:16]

    return (
        {
            "version": OBSERVATION_SCHEMA_VERSION,
            "observationId": obs_id,
            "source": source,
            "sourceInstance": source_instance,
            "sessionKey": session_key,
            "canonicalSessionKey": canonical_session_key(source, session_key, source_instance=source_instance),
            "eventType": event_type,
            "occurredAt": occurred_at,
            "occurredTs": occ_ts,
            "receivedAt": received_at,
            "sourceSequence": source_seq,
            "requestId": request_id,
            "toolCallId": tool_call_id,
            "turnId": turn_id,
            "process": process_info,
            "cwd": cwd,
            "workspaceId": workspace_id,
            "evidenceRef": evidence_ref,
            "tool": tool_name,
            "summary": summary,
            "command": command,
            "commandTruncated": cmd_truncated,
        },
        "",
    )
