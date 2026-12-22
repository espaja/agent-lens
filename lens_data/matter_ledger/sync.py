"""Legacy ledger CSV/TSV/JSON seed importer and airgapped cloud-mailbox sync adapter."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import pathlib
import re
import tempfile
import time
from typing import Any, Dict, List, Mapping, Optional, Sequence

try:
    from .policy import PolicyOverlay
    from .protocol import LedgerStore
    from .store import LedgerError, VALID_TRACE_KINDS, validate_human_copy
    from .ulid import is_valid_matter_code, normalize_matter_code
except ImportError:
    from policy import PolicyOverlay  # type: ignore[no-redef]
    from protocol import LedgerStore  # type: ignore[no-redef]
    from store import LedgerError, VALID_TRACE_KINDS, validate_human_copy  # type: ignore[no-redef]
    from ulid import is_valid_matter_code, normalize_matter_code  # type: ignore[no-redef]

_INBOX_LINE_RE = re.compile(
    r"^(?:[-*]\s+)?\[(?P<stamp>[^\]]+)\]\s*\[(?P<target>[^\]]+)\]\s*\[(?P<kind>[A-Za-z_]+)\]\s*(?P<summary>.+)$"
)

_ARCHIVED_STATUS_MAP: Mapping[str, str] = {
    "achieved": "achieved",
    "done": "achieved",
    "completed": "achieved",
    "已完结": "achieved",
    "已达成": "achieved",
    "falsified": "falsified",
    "证伪": "falsified",
    "已证伪": "falsified",
    "dropped": "dropped",
    "archived": "dropped",
    "retired": "dropped",
    "resolved": "dropped",
    "closed": "dropped",
    "可归档": "dropped",
    "已归档": "dropped",
    "淘汰": "dropped",
    "放弃": "dropped",
}

_WAITING_STATUS_TOKENS = frozenset(
    {
        "waiting",
        "wait",
        "blocked",
        "pending_external",
        "等外部",
        "等待外部",
        "等待",
        "外部阻塞",
    }
)

_PINNED_PRIORITY_TOKENS = frozenset(
    {
        "top 4",
        "top4",
        "top-4",
        "pin",
        "pinned",
        "focus",
        "置顶",
        "焦点",
    }
)

_HEADLESS_SHEET_STATUS_TOKENS = frozenset(
    {
        "进行中",
        "搁置",
        "等外部",
        "可归档",
        "已完结",
        "已归档",
        "active",
        "waiting",
        "resolved",
        "dropped",
    }
)

_CANONICAL_SHEET_HEADERS = (
    "领域",
    "事项",
    "状态",
    "下一步",
    "优先级",
    "最后活跃",
    "来源会话",
    "关联会话数",
)

_TITLE_FIELD_KEYS = ("seed_text", "title", "matter", "summary", "name", "事项", "事项名称", "标题", "内容")


def _pick_field(row: Mapping[str, Any], keys: Sequence[str]) -> str:
    lower_map = {str(k).strip().lower(): v for k, v in row.items() if k is not None}
    for key in keys:
        val = row.get(key)
        if val is None:
            val = lower_map.get(key.lower())
        if val is not None:
            s = str(val).strip()
            if s:
                return s
    return ""


def _parse_int_safe(raw: str, default: int = 0) -> int:
    if not raw:
        return default
    try:
        return max(0, int(float(raw)))
    except ValueError:
        return default


def _atomic_write_text(path: pathlib.Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp_name, str(path))
    except BaseException:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError as cleanup_err:
                _ = cleanup_err
        raise


def _parse_legacy_rows_from_text(raw_text: str, *, source_name: str = "clipboard") -> List[Dict[str, Any]]:
    cleaned = raw_text.lstrip("\ufeff")
    stripped = cleaned.lstrip()
    if not stripped:
        raise LedgerError("ERR_IMPORT_EMPTY", "Import content is empty.")

    suffix = pathlib.Path(source_name).suffix.lower()
    if suffix == ".json" or stripped.startswith(("[", "{")):
        try:
            parsed = json.loads(stripped)
        except ValueError as exc:
            raise LedgerError("ERR_IMPORT_PARSE", f"Invalid JSON in {source_name}: {exc}") from exc
        if isinstance(parsed, list):
            return [dict(x) for x in parsed if isinstance(x, Mapping)]
        if isinstance(parsed, Mapping):
            for key in ("matters", "items", "rows", "entries"):
                arr = parsed.get(key)
                if isinstance(arr, list):
                    return [dict(x) for x in arr if isinstance(x, Mapping)]
        raise LedgerError(
            "ERR_IMPORT_PARSE",
            f"JSON root must be a list or object with 'matters'/'items': {source_name}",
        )

    first_line = next((ln for ln in cleaned.splitlines() if ln.strip()), "")
    delim = "\t" if (suffix == ".tsv" or "\t" in first_line) else ","

    raw_rows = list(csv.reader(io.StringIO(cleaned), delimiter=delim))
    non_empty = [r for r in raw_rows if any(str(c).strip() for c in r)]
    if not non_empty:
        return []

    first_row = [str(c).strip() for c in non_empty[0]]
    expected_low = {k.lower() for k in _TITLE_FIELD_KEYS}
    first_low = {c.lower() for c in first_row if c}

    # Support pasting headless data rows copied directly from the 8-column Google Sheet (A2:H...)
    if (
        not (first_low & expected_low)
        and len(first_row) in (7, 8)
        and first_row[1]
        and first_row[2].lower() in _HEADLESS_SHEET_STATUS_TOKENS
    ):
        headers = list(_CANONICAL_SHEET_HEADERS[: len(first_row)])
        return [
            {headers[i]: (row[i].strip() if i < len(row) else "") for i in range(len(headers))}
            for row in non_empty
        ]

    reader = csv.DictReader(io.StringIO(cleaned), delimiter=delim)
    return [dict(r) for r in reader if isinstance(r, Mapping)]


def _load_legacy_rows(source_path: pathlib.Path) -> List[Dict[str, Any]]:
    if not source_path.is_file():
        raise LedgerError("ERR_IMPORT_SOURCE_MISSING", f"Legacy ledger file not found: {source_path}")
    raw_text = source_path.read_text(encoding="utf-8-sig")
    return _parse_legacy_rows_from_text(raw_text, source_name=source_path.name)


def _parse_legacy_timestamp(raw: str, fallback_ts: int) -> int:
    cleaned = str(raw or "").strip()
    if not cleaned:
        return fallback_ts
    if cleaned.isdigit():
        val = int(cleaned)
        return val // 1000 if val > 10_000_000_000 else val
    import calendar

    norm = cleaned.replace("/", "-").replace(".", "-")
    for fmt, slice_len in (
        ("%Y-%m-%dT%H:%M:%SZ", 20),
        ("%Y-%m-%d %H:%M:%S", 19),
        ("%Y-%m-%d", 10),
    ):
        if len(norm) >= slice_len:
            chunk = norm[:slice_len]
            try:
                tm = time.strptime(chunk, fmt)
                parsed = int(calendar.timegm(tm))
                if fmt == "%Y-%m-%d":
                    parsed += 12 * 3600
                return min(parsed, fallback_ts)
            except ValueError:
                continue
    return fallback_ts


def _run_legacy_rows_import(
    rows: Sequence[Mapping[str, Any]],
    *,
    source_name: str,
    store: Optional[LedgerStore] = None,
    policy: Optional[PolicyOverlay] = None,
    dry_run: bool = False,
    read_existing: bool = True,
    now_ts: Optional[int] = None,
) -> Dict[str, Any]:
    eff_policy = policy or PolicyOverlay()
    ts = int(time.time()) if now_ts is None else int(now_ts)

    if not dry_run and store is not None:
        # Run the same validator over the whole batch before making the first write.
        _run_legacy_rows_import(rows, source_name=source_name, store=store, policy=eff_policy,
                                dry_run=True, read_existing=read_existing, now_ts=ts)
    if rows:
        first_keys_low = {str(k).strip().lower() for k in rows[0].keys() if k is not None and str(k).strip()}
        expected_low = {k.lower() for k in _TITLE_FIELD_KEYS}
        if not (first_keys_low & expected_low):
            detected = ", ".join(sorted(str(k).strip() for k in rows[0].keys() if k is not None and str(k).strip())[:8])
            raise LedgerError(
                "ERR_IMPORT_HEADER_MISMATCH",
                f"No matter title column found in {source_name} (detected headers: {detected or 'none'}). "
                f"If exporting from Google Sheets, select the main ledger tab before downloading CSV.",
            )

    existing_profiles = (
        store.query_profile(include_resolved=True, include_sunk_proposed=True, now_ts=ts)
        if (store is not None and read_existing)
        else []
    )
    seen_seeds = {p.seed_text for p in existing_profiles}
    seen_codes = {p.code for p in existing_profiles}
    active_pinned_count = sum(1 for p in existing_profiles if p.status_gate == "active" and p.is_pinned)

    imported_count = 0
    resolved_count = 0
    pinned_count = 0
    waiting_count = 0
    skipped_count = 0
    local_only_count = 0
    imported_codes: List[str] = []
    preview_titles: List[str] = []

    for row in rows:
        seed_text = _pick_field(row, _TITLE_FIELD_KEYS)
        if not seed_text:
            skipped_count += 1
            continue

        raw_code = _pick_field(row, ("code", "short_code", "短码"))
        norm_code = normalize_matter_code(raw_code) if raw_code else ""
        if norm_code and not is_valid_matter_code(norm_code):
            norm_code = ""

        if (norm_code and norm_code in seen_codes) or (seed_text in seen_seeds):
            skipped_count += 1
            continue

        raw_domain = _pick_field(row, ("domain", "category", "area", "领域", "分类"))
        raw_group = _pick_field(row, ("project_group", "group", "project", "项目", "分组"))
        raw_status = _pick_field(row, ("status", "status_gate", "state", "状态")).lower()
        raw_outcome = _pick_field(row, ("outcome", "结局", "结果")).lower()
        raw_priority = _pick_field(row, ("priority", "优先级")).lower()
        raw_pin_flag = _pick_field(row, ("is_pinned", "pinned", "置顶")).lower()
        raw_last_active = _pick_field(
            row,
            ("last_active", "updated_at", "last_updated", "date", "最后活跃", "更新时间", "活跃日期"),
        )
        row_ts = _parse_legacy_timestamp(raw_last_active, ts)

        next_step = _pick_field(
            row,
            ("next_step", "current_brief", "brief", "下一步", "当前进展", "进展"),
        )
        done_when = _pick_field(row, ("done_when", "acceptance", "完成条件", "验收条件"))
        explicit_resume = _pick_field(row, ("resume_point", "恢复点"))
        explicit_wake = _pick_field(row, ("wake_condition", "wait_until", "唤醒条件", "等待条件"))

        next_action = _pick_field(row, ("next_action", "nextAction", "下一步行动"))
        for value, slot in ((seed_text, "title"), (next_step, "summary"), (next_action, "next_action"),
                            (done_when, "done_when"), (explicit_wake, "wait"), (raw_domain, "label"), (raw_group, "label")):
            validate_human_copy(value, slot=slot)
        baseline_sessions = _parse_int_safe(
            _pick_field(row, ("baseline_sessions", "sessions", "session_count", "关联会话数", "会话数")),
            default=0,
        )
        scope_raw = _pick_field(row, ("scope_hint", "repo", "workspace", "path", "仓库", "目录"))
        scope_hint: Optional[str] = None
        if scope_raw:
            exp_scope = os.path.expanduser(scope_raw)
            scope_hint = os.path.realpath(exp_scope) if os.path.exists(exp_scope) else exp_scope

        source_sess = _pick_field(row, ("source_session", "来源会话", "session"))
        eff_resume = explicit_resume or source_sess or ""
        notes = _pick_field(row, ("notes", "note", "context", "remark", "备注", "说明"))
        ctx_parts = [
            p
            for p in (
                f"领域={raw_domain}" if raw_domain else "",
                f"下一步={next_step}" if next_step else "",
                f"完成条件={done_when}" if done_when else "",
                notes,
                f"来源会话={source_sess}" if source_sess else "",
            )
            if p
        ]
        ctx_summary = " | ".join(ctx_parts)

        raw_vis = _pick_field(row, ("visibility", "可见性")).lower()
        is_sens = (
            raw_vis == "local_only"
            or eff_policy.is_sensitive(
                seed_text,
                next_step,
                next_action,
                done_when,
                eff_resume,
                ctx_summary,
                raw_domain,
                raw_group,
                scope_hint,
                paths=(scope_hint, scope_raw),
            )
        )
        vis = "local_only" if is_sens else "normal"

        mapped_outcome: Optional[str] = None
        if raw_outcome in ("achieved", "falsified", "dropped"):
            mapped_outcome = raw_outcome
        elif raw_outcome in _ARCHIVED_STATUS_MAP:
            mapped_outcome = _ARCHIVED_STATUS_MAP[raw_outcome]
        elif raw_status in _ARCHIVED_STATUS_MAP:
            mapped_outcome = _ARCHIVED_STATUS_MAP[raw_status]

        is_resolved = mapped_outcome is not None or raw_status == "resolved"
        if is_resolved and mapped_outcome is None:
            mapped_outcome = "dropped"

        wake_cond: Optional[str] = None
        if not is_resolved:
            if explicit_wake:
                wake_cond = explicit_wake
            elif raw_status in _WAITING_STATUS_TOKENS:
                wake_cond = "等外部条件"

        wants_pin = (
            raw_priority in _PINNED_PRIORITY_TOKENS
            or raw_pin_flag in ("1", "true", "yes", "top 4", "置顶")
        )
        should_pin = False
        if wants_pin and not is_resolved and not wake_cond and active_pinned_count < 4:
            should_pin = True
            active_pinned_count += 1

        raw_grounded = _pick_field(row, ("is_grounded", "grounded")).lower()
        if raw_grounded in ("1", "true", "yes"):
            is_grounded = True
        elif raw_grounded in ("0", "false", "no"):
            is_grounded = False
        else:
            is_grounded = bool(is_resolved)

        seen_seeds.add(seed_text)
        if norm_code:
            seen_codes.add(norm_code)
        if len(preview_titles) < 4:
            preview_titles.append(seed_text)

        if dry_run or store is None:
            imported_count += 1
            if is_resolved:
                resolved_count += 1
            if should_pin:
                pinned_count += 1
            if wake_cond:
                waiting_count += 1
            if vis == "local_only":
                local_only_count += 1
            continue

        created = store.seed_matter(
            seed_text,
            actor_source="human",
            is_pinned=should_pin,
            is_grounded=is_grounded,
            visibility=vis,
            scope_hint=scope_hint,
            baseline_sessions=baseline_sessions,
            status_gate="resolved" if is_resolved else "active",
            outcome=mapped_outcome if is_resolved else None,
            wake_condition=wake_cond,
            done_when=done_when or None,
            next_action=next_action or None,
            resume_point=eff_resume or None,
            category=raw_domain or None,
            project_group=raw_group or None,
            code=norm_code or None,
            now_ts=row_ts,
        )
        seen_codes.add(created.code)
        imported_count += 1
        imported_codes.append(created.code)
        if is_resolved:
            resolved_count += 1
        if created.is_pinned:
            pinned_count += 1
        if wake_cond:
            waiting_count += 1
        if created.visibility == "local_only":
            local_only_count += 1

        appended_trace_id: Optional[str] = None
        if ctx_summary:
            idem_digest = hashlib.sha256(f"{created.code}:{seed_text}:{ctx_summary}".encode("utf-8")).hexdigest()[:24]
            appended = store.append_trace(
                ctx_summary,
                kind="context",
                actor_source="import",
                matter_id=created.id,
                raw_ref=source_sess if source_sess.startswith(("http://", "https://", "conversation://", "session://")) else None,
                scope_hint=scope_hint,
                visibility=vis,
                idempotency_key=f"legacy-import:{idem_digest}",
                now_ts=row_ts,
                occurred_at=row_ts,
                route_source="legacy_import",
            )
            appended_trace_id = appended.trace.id

        if next_step:
            store.fold_matter(
                created.code,
                new_brief=next_step,
                through_trace_id=appended_trace_id,
                visibility=vis,
                now_ts=row_ts,
            )

    return {
        "ok": True,
        "dry_run": dry_run,
        "imported_count": imported_count,
        "resolved_count": resolved_count,
        "pinned_count": pinned_count,
        "waiting_count": waiting_count,
        "ungrounded_active_count": imported_count - resolved_count,
        "skipped_count": skipped_count,
        "local_only_count": local_only_count,
        "codes": imported_codes,
        "preview_titles": preview_titles,
    }


def import_legacy_text(
    store: Optional[LedgerStore],
    raw_text: str,
    *,
    source_name: str = "clipboard",
    policy: Optional[PolicyOverlay] = None,
    dry_run: bool = False,
    read_existing: bool = True,
    now_ts: Optional[int] = None,
) -> Dict[str, Any]:
    """Preview or import pasted/dropped CSV/TSV/JSON text directly without temp files."""
    rows = _parse_legacy_rows_from_text(raw_text, source_name=source_name)
    return _run_legacy_rows_import(
        rows,
        source_name=source_name,
        store=store,
        policy=policy,
        dry_run=dry_run,
        read_existing=read_existing,
        now_ts=now_ts,
    )


def import_legacy_ledger(
    store: LedgerStore,
    source_path: str | os.PathLike[str],
    *,
    policy: Optional[PolicyOverlay] = None,
    now_ts: Optional[int] = None,
) -> Dict[str, Any]:
    """Import CSV/TSV/JSON legacy open-loops ledger with is_grounded=0 and baseline_sessions."""
    src_obj = pathlib.Path(os.fspath(source_path)).expanduser()
    rows = _load_legacy_rows(src_obj)
    return _run_legacy_rows_import(
        rows,
        source_name=src_obj.name,
        store=store,
        policy=policy,
        dry_run=False,
        read_existing=True,
        now_ts=now_ts,
    )


def export_cloud_brief(
    store: LedgerStore,
    *,
    policy: Optional[PolicyOverlay] = None,
    output_path: Optional[str | os.PathLike[str]] = None,
    now_ts: Optional[int] = None,
) -> Dict[str, Any]:
    """Generate sanitized MATTERS_BRIEF markdown with a hard airgap for local_only items."""
    eff_policy = policy or PolicyOverlay()
    ts = int(time.time()) if now_ts is None else int(now_ts)
    profiles = store.query_profile(include_resolved=False, include_sunk_proposed=False, now_ts=ts)

    normal_lines: List[str] = []
    local_slot_lines: List[str] = []
    normal_exported = 0
    local_only_redacted = 0

    for prof in profiles:
        traces = store.list_traces(matter_id=prof.id, limit=50)
        matter_hit = (
            prof.visibility == "local_only"
            or eff_policy.is_sensitive(
                prof.seed_text,
                prof.current_brief,
                prof.done_when,
                prof.resume_point,
                prof.wake_condition,
                prof.scope_hint,
                paths=(prof.scope_hint, prof.resume_point),
            )
            or any(
                t.visibility == "local_only"
                or eff_policy.is_sensitive(t.summary, t.raw_ref, t.scope_hint, paths=(t.scope_hint, t.raw_ref))
                for t in traces
            )
        )

        if matter_hit:
            local_only_redacted += 1
            if prof.visibility != "local_only":
                store.update_gate(prof.code, visibility="local_only", now_ts=ts)
            slot_label = eff_policy.slot_label_for(prof.code)
            local_slot_lines.append(
                f"| `{prof.code}` | {slot_label} | {prof.status_gate} | {prof.idle_days:.1f}d |"
            )
            continue

        normal_exported += 1
        flags: List[str] = []
        if prof.is_pinned:
            flags.append("PINNED")
        if not prof.is_grounded:
            flags.append("UNGROUNDED")
        if prof.wake_condition:
            flags.append(f"WAIT:{eff_policy.redact_text(prof.wake_condition)}")
        flag_str = f" [{' · '.join(flags)}]" if flags else ""
        safe_title = eff_policy.redact_text(prof.display_title)
        normal_lines.append(
            f"- **`{prof.code}`**{flag_str} {safe_title} "
            f"_(traces={prof.trace_count}, dead_ends={prof.dead_ends_hit}, idle={prof.idle_days:.1f}d)_"
        )

        recent_normal = [
            t
            for t in traces[-5:]
            if t.visibility == "normal"
            and not eff_policy.is_sensitive(t.summary, t.raw_ref, t.scope_hint, paths=(t.scope_hint, t.raw_ref))
        ]
        for tr in recent_normal:
            if tr.kind in ("dead_end", "blocker", "grounding", "progress", "intent"):
                safe_sum = eff_policy.redact_text(tr.summary)
                normal_lines.append(f"  - `[{tr.kind}]` {safe_sum}")

    unassigned = store.list_traces(unassigned_only=True, limit=200)
    normal_unassigned_cnt = sum(
        1
        for t in unassigned
        if t.visibility == "normal"
        and not eff_policy.is_sensitive(t.summary, t.raw_ref, t.scope_hint, paths=(t.scope_hint, t.raw_ref))
    )

    doc_parts: List[str] = [
        "# MATTERS_BRIEF (Sanitized Cloud Projection)",
        "",
        "## Active & Open Matters",
    ]
    if normal_lines:
        doc_parts.extend(normal_lines)
    else:
        doc_parts.append("- _(No public/normal open matters)_")

    if local_slot_lines:
        doc_parts.extend(
            [
                "",
                "## Airgapped Local-Only Slots (Whitelist Projection)",
                "| Code | Slot | Status | Idle |",
                "| :--- | :--- | :--- | :--- |",
                *local_slot_lines,
            ]
        )

    if normal_unassigned_cnt > 0:
        doc_parts.extend(["", f"Unassigned normal inbox buffer: {normal_unassigned_cnt} item(s)."])

    markdown = "\n".join(doc_parts).rstrip() + "\n"
    raw_target = os.fspath(output_path) if output_path is not None else eff_policy.matters_brief_path
    target = pathlib.Path(raw_target).expanduser() if raw_target else None
    if target is not None:
        _atomic_write_text(target, markdown)

    return {
        "ok": True,
        "markdown": markdown,
        "output_path": str(target) if target is not None else None,
        "normal_count": normal_exported,
        "local_only_count": local_only_redacted,
    }


def drain_cloud_inbox(
    store: LedgerStore,
    inbox_path: Optional[str | os.PathLike[str]] = None,
    *,
    policy: Optional[PolicyOverlay] = None,
    keep_inbox: bool = False,
    dry_run: bool = False,
    now_ts: Optional[int] = None,
) -> Dict[str, Any]:
    """Idempotently drain append-only CLOUD_INBOX entries into local traces."""
    eff_policy = policy or PolicyOverlay()
    raw_target = os.fspath(inbox_path) if inbox_path is not None else eff_policy.cloud_inbox_path
    target = pathlib.Path(raw_target).expanduser() if raw_target else None
    if target is None or not target.is_file():
        return {
            "ok": True,
            "inbox_path": str(target) if target is not None else None,
            "consumed_count": 0,
            "created_count": 0,
            "duplicate_count": 0,
            "retained_lines": 0,
        }

    raw_lines = target.read_text(encoding="utf-8").splitlines()
    ts = int(time.time()) if now_ts is None else int(now_ts)
    consumed = 0
    created = 0
    duplicates = 0
    retained: List[str] = []

    for line in raw_lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            if stripped.startswith("#"):
                retained.append(line)
            continue
        m = _INBOX_LINE_RE.match(stripped)
        if not m:
            retained.append(line)
            continue

        stamp = m.group("stamp").strip()
        target_tok = m.group("target").strip()
        raw_kind = m.group("kind").strip().lower()
        summary = m.group("summary").strip()
        kind = raw_kind if raw_kind in VALID_TRACE_KINDS else "intent"
        if not summary:
            continue

        consumed += 1
        if dry_run:
            continue

        canonical = f"{stamp}|{target_tok.lower()}|{kind}|{summary}"
        idem_key = "cloud-inbox:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]

        matter_id: Optional[str] = None
        if target_tok.upper() not in ("INBOX", "UNASSIGNED", "BUFFER", "NULL"):
            found = store.get_matter(target_tok)
            if found is not None:
                matter_id = found.id

        vis = "local_only" if eff_policy.is_sensitive(summary, stamp) else "normal"
        res = store.append_trace(
            summary,
            kind=kind,
            actor_source="cloud_inbox",
            matter_id=matter_id,
            visibility=vis,
            idempotency_key=idem_key,
            now_ts=ts,
            route_source="cloud_inbox",
        )
        if res.created:
            created += 1
        else:
            duplicates += 1

    if not dry_run and not keep_inbox and consumed > 0:
        new_body = ("\n".join(retained).rstrip() + "\n") if retained else ""
        _atomic_write_text(target, new_body)

    return {
        "ok": True,
        "inbox_path": str(target),
        "consumed_count": consumed,
        "created_count": created,
        "duplicate_count": duplicates,
        "retained_lines": len(retained),
    }


def sync_cloud_mailbox(
    store: LedgerStore,
    *,
    policy: Optional[PolicyOverlay] = None,
    brief_output_path: Optional[str | os.PathLike[str]] = None,
    inbox_path: Optional[str | os.PathLike[str]] = None,
    keep_inbox: bool = False,
    dry_run: bool = False,
    now_ts: Optional[int] = None,
) -> Dict[str, Any]:
    """Drain CLOUD_INBOX first, then project airgapped MATTERS_BRIEF."""
    eff_policy = policy or PolicyOverlay()
    inbox_res = drain_cloud_inbox(
        store,
        inbox_path=inbox_path,
        policy=eff_policy,
        keep_inbox=keep_inbox,
        dry_run=dry_run,
        now_ts=now_ts,
    )
    brief_res = export_cloud_brief(
        store,
        policy=eff_policy,
        output_path=None if dry_run else brief_output_path,
        now_ts=now_ts,
    )
    return {
        "ok": True,
        "dry_run": dry_run,
        "inbox": inbox_res,
        "brief": brief_res,
    }
