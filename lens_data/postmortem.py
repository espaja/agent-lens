"""Deterministic, read-only, evidence-backed Postmortem and AGENTS.md guardrail draft preview.

Never writes directly to target repositories and never modifies reviewed Matters.
Generated AGENTS.md diff lines come strictly from allowlisted structural templates
and strictly sanitized evidence anchors (preventing persistent prompt injection).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import os
import pathlib
import re
from collections import Counter
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .command_risk import analyze_command_risk
from .schema import scrub_sensitive_text, slugify_id

_SAFE_ANCHOR_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,120}$")
_SAFE_ANCHOR_URI_RE = re.compile(r"^[a-z]+://[A-Za-z0-9_.:/#=-]{1,200}$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")

_GUARDRAIL_TEMPLATES: Dict[str, Tuple[str, str]] = {
    "rm_recursive_force": (
        "Avoid recursive forced deletion (`rm -rf`) during clean/rebuild steps",
        "- Prefer project clean targets or `--fresh` build flags instead of `rm -rf` on build trees.",
    ),
    "network_pipe_exec": (
        "Avoid piping remote downloads directly into a shell",
        "- Never pipe `curl`/`wget` directly into `sh`/`bash`; download, inspect, and verify checksums first.",
    ),
    "git_force_push": (
        "Prevent destructive Git history rewrites",
        "- Never run `git push --force` or `git reset --hard` without explicit human confirmation.",
    ),
    "git_reset_hard": (
        "Prevent destructive Git working-tree resets",
        "- Avoid `git reset --hard` in active workspaces; preserve uncommitted work or use isolated worktrees.",
    ),
    "db_destructive": (
        "Protect local SQLite state from direct destructive CLI edits",
        "- Do not mutate local ledger/state databases directly with `sqlite3`; use sanctioned APIs or migrations.",
    ),
    "permission": (
        "Document required environment/sandbox permissions upfront",
        "- Verify required paths, environment variables, and read-only boundaries before invoking privileged commands.",
    ),
    "timeout": (
        "Replace long-running blind retries with bounded targeted checks",
        "- Run fast, targeted unit or deterministic checks before launching full stress/integration suites; stop after two consecutive timeouts.",
    ),
    "circuit_breaker_spin": (
        "Break identical failure loops early",
        "- Stop and inspect root cause instead of repeating an unchanged failing command more than twice.",
    ),
    "circuit_breaker_high_risk": (
        "Keep edits strictly scoped away from sensitive files",
        "- Do not modify secrets, CI workflows, or auth/schema files unless explicitly requested in the task scope.",
    ),
    "error": (
        "Codify repeatable preflight checks before broad edits",
        "- Run the narrowest failing test or build check first and verify the root cause before applying further edits.",
    ),
}
_ALLOWED_RULE_LINES = frozenset(rule for _, rule in _GUARDRAIL_TEMPLATES.values())

_CB_SPIN_RULES = frozenset({"cb_identical_strike_spin", "cb_repeated_cmd_loop", "cb_sandbox_escape_burst"})
_CB_HIGH_RISK_RULES = frozenset({"cb_sensitive_path_unrequested", "cb_mass_deletion_churn", "cb_dangerous_shell_cmd"})


def _today_utc() -> str:
    return dt.datetime.now(tz=dt.timezone.utc).strftime("%Y-%m-%d")


def _clean_line(text: Any, max_len: int = 160) -> str:
    scrubbed = scrub_sensitive_text(str(text or ""))
    no_ctrl = _CONTROL_CHARS_RE.sub(" ", scrubbed)
    return " ".join(no_ctrl.split()).strip()[:max_len]


def _safe_anchor_segment(raw: Any, prefix: str = "ref") -> str:
    s = str(raw or "").strip()
    if s and _SAFE_ANCHOR_SEGMENT_RE.fullmatch(s) and ".." not in s and "--" not in s:
        return s
    digest = hashlib.sha256(s.encode("utf-8", errors="replace")).hexdigest()[:12]
    return f"{prefix}-{digest}"


def _safe_anchor_uri(raw_uri: str, *, fallback_kind: str, fallback_id: str) -> str:
    clean = _CONTROL_CHARS_RE.sub("", str(raw_uri or "")).strip()
    if _SAFE_ANCHOR_URI_RE.fullmatch(clean) and ".." not in clean and "--" not in clean:
        return clean
    return f"{_safe_anchor_segment(fallback_kind, 'src')}://{_safe_anchor_segment(fallback_id, 'id')}"


def _read_existing_agents_md(repo_path: Optional[pathlib.Path]) -> Optional[Tuple[List[str], bool]]:
    """Safely read existing repo-root AGENTS.md (read-only, non-symlink, bounded)."""
    if repo_path is None:
        return None
    try:
        repo_real = os.path.realpath(str(repo_path))
        if not repo_real or not os.path.isdir(repo_real):
            return None
        cand = pathlib.Path(repo_real) / "AGENTS.md"
        if cand.is_symlink() or not cand.is_file():
            return None
        cand_real = os.path.realpath(str(cand))
        if os.path.dirname(cand_real) != repo_real:
            return None
        if os.lstat(str(cand)).st_size > 256 * 1024:
            return None
        raw = cand.read_bytes()
        if b"\x00" in raw:
            return None
        text = raw.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    if not text:
        return [], True
    has_trailing_nl = text.endswith("\n")
    body = text[:-1] if has_trailing_nl else text
    return body.split("\n"), has_trailing_nl


def _build_agents_md_diff(
    tmpl_rule: str,
    anchor_comment: str,
    *,
    repo_path: Optional[pathlib.Path] = None,
) -> str:
    """Build a strictly valid, directly applicable unified diff for AGENTS.md."""
    assert tmpl_rule in _ALLOWED_RULE_LINES
    assert "\n" not in anchor_comment and "\r" not in anchor_comment
    existing = _read_existing_agents_md(repo_path)
    if existing is None:
        diff_lines = [
            "--- /dev/null",
            "+++ b/AGENTS.md",
            "@@ -0,0 +1,3 @@",
            "+## Guardrails",
            f"+{tmpl_rule}",
            f"+{anchor_comment}",
        ]
        return "\n".join(diff_lines) + "\n"

    lines, has_trailing_nl = existing
    if not lines:
        diff_lines = [
            "--- a/AGENTS.md",
            "+++ b/AGENTS.md",
            "@@ -0,0 +1,3 @@",
            "+## Guardrails",
            f"+{tmpl_rule}",
            f"+{anchor_comment}",
        ]
        return "\n".join(diff_lines) + "\n"

    ctx = lines[-3:]
    ctx_len = len(ctx)
    start = len(lines) - ctx_len + 1
    added = (
        ["## Guardrails", tmpl_rule, anchor_comment]
        if ctx[-1] == ""
        else ["", "## Guardrails", tmpl_rule, anchor_comment]
    )
    diff_lines = [
        "--- a/AGENTS.md",
        "+++ b/AGENTS.md",
        f"@@ -{start},{ctx_len} +{start},{ctx_len + len(added)} @@",
    ]
    if has_trailing_nl:
        diff_lines.extend(f" {ln}" for ln in ctx)
        diff_lines.extend(f"+{ln}" for ln in added)
    else:
        diff_lines.extend(f" {ln}" for ln in ctx[:-1])
        diff_lines.append(f"-{ctx[-1]}")
        diff_lines.append("\\ No newline at end of file")
        diff_lines.append(f"+{ctx[-1]}")
        diff_lines.extend(f"+{ln}" for ln in added)
    return "\n".join(diff_lines) + "\n"


def _build_draft_payload(
    *,
    subject_kind: str,
    subject_id: str,
    title: str,
    workspace_label: str,
    friction_title: str,
    primary_category: str,
    citations: Sequence[Dict[str, Any]],
    observed_facts: Sequence[str],
    command_risk: Optional[Dict[str, Any]],
    uncertainties: Sequence[str],
    repo_path: Optional[pathlib.Path] = None,
    date_str: Optional[str] = None,
) -> Dict[str, Any]:
    day = date_str or _today_utc()
    safe_kind = _safe_anchor_segment(subject_kind, "src")
    safe_sid = _safe_anchor_segment(subject_id, "id")
    slug = slugify_id(friction_title or title or safe_sid, fallback="friction-note")[:48]
    suggested_path = f"postmortem/{day}-{slug}.md"

    tmpl_heading, tmpl_rule = _GUARDRAIL_TEMPLATES.get(
        primary_category,
        _GUARDRAIL_TEMPLATES["error"],
    )

    sanitized_citations: List[Dict[str, Any]] = []
    for c in citations[:8]:
        safe_ref = _safe_anchor_uri(str(c.get("ref") or ""), fallback_kind=safe_kind, fallback_id=safe_sid)
        sanitized_citations.append({
            "ref": safe_ref,
            "label": _clean_line(c.get("label") or safe_ref, 120),
            "turnIndex": c.get("turnIndex"),
            "stepIndex": c.get("stepIndex"),
        })

    primary_anchor = sanitized_citations[0]["ref"] if sanitized_citations else f"{safe_kind}://{safe_sid}"
    cite_lines = [
        f"- `{c['ref']}` — {c['label']}"
        for c in sanitized_citations
    ] or [f"- `{safe_kind}://{safe_sid}` (no step-level anchor recorded)"]

    fact_lines = [f"- {_clean_line(f, 200)}" for f in observed_facts[:8]] or ["- No structured failure facts were recorded."]
    unc_lines = [f"- {_clean_line(u, 200)}" for u in uncertainties[:5]] or [
        "- Draft generated deterministically from local records; verify root cause before adopting any rule change."
    ]

    md_parts = [
        f"# Postmortem Draft: {_clean_line(friction_title, 140)}",
        "",
        f"- **Date**: {day}",
        f"- **Workspace**: `{_clean_line(workspace_label or 'unknown', 80)}`",
        f"- **Source**: `{safe_kind}:{safe_sid}`",
        f"- **Category**: `{_safe_anchor_segment(primary_category, 'error')}`",
        "",
        "## Verified Evidence Anchors",
        *cite_lines,
        "",
        "## Observed Facts",
        *fact_lines,
    ]
    if command_risk and command_risk.get("segments"):
        md_parts.extend(["", "## Command Risk Breakdown"])
        for seg in command_risk["segments"][:8]:
            op = f"{seg['operator']} " if seg.get("operator") else ""
            md_parts.append(
                f"- `[{_clean_line(seg['classification'], 20)}:{_clean_line(seg['reasonCode'], 40)}]` `{_clean_line(op + str(seg['displayText']), 160)}`"
            )
    md_parts.extend([
        "",
        "## Proposed Guardrail (Review Required)",
        f"- **Objective**: {tmpl_heading}",
        f"- **Candidate `AGENTS.md` rule**: `{tmpl_rule}`",
        "",
        "## Uncertainties & Review Checklist",
        *unc_lines,
        "",
    ])
    markdown = "\n".join(md_parts)

    # Strict allowlist verification for every added line in guardrailDiff
    anchor_comment = f"<!-- Evidence anchor: {primary_anchor} -->"
    guardrail_diff = _build_agents_md_diff(tmpl_rule, anchor_comment, repo_path=repo_path)

    preview_digest = hashlib.sha256((markdown + "\n" + guardrail_diff).encode("utf-8")).hexdigest()[:24]
    return {
        "ok": True,
        "readOnlyPreview": True,
        "subjectKind": safe_kind,
        "subjectId": str(subject_id),
        "workspaceLabel": _clean_line(workspace_label, 80),
        "frictionTitle": _clean_line(friction_title, 140),
        "category": primary_category,
        "suggestedPath": suggested_path,
        "guardrailTarget": "AGENTS.md",
        "citations": sanitized_citations,
        "observedFacts": [_clean_line(f, 200) for f in observed_facts[:8]],
        "uncertainties": [_clean_line(u, 200) for u in uncertainties[:5]],
        "commandRisk": command_risk,
        "postmortemMarkdown": markdown,
        "guardrailDiff": guardrail_diff,
        "previewDigest": preview_digest,
    }


def _step_failure_signature(step: Mapping[str, Any]) -> Tuple[str, str]:
    cat = str(step.get("category") or "error").lower()
    risk = step.get("commandRisk") if isinstance(step.get("commandRisk"), Mapping) else None
    if risk is None and isinstance(step.get("cmd"), str) and step["cmd"].strip():
        risk = analyze_command_risk(step["cmd"])
    eff_cat = cat
    if risk and risk.get("highestRisk") == "danger":
        for seg in risk.get("segments") or ():
            if seg.get("classification") == "danger" and seg.get("reasonCode") in _GUARDRAIL_TEMPLATES:
                eff_cat = str(seg["reasonCode"])
                break
    cmd = _clean_line(step.get("cmd") or "", 64).lower()
    head = cmd.split()[0] if cmd else ""
    summary = _clean_line(step.get("summary") or "", 64).lower()
    return f"{eff_cat}|{head}|{summary}", eff_cat


def build_session_postmortem_draft(
    detail: Mapping[str, Any],
    *,
    repo_path: Optional[pathlib.Path] = None,
) -> Dict[str, Any]:
    """Synthesize a deterministic postmortem draft from a SessionDetailResponse."""
    eff_repo_path = repo_path
    if eff_repo_path is None:
        ws_acc = detail.get("workspaceAccess") if isinstance(detail.get("workspaceAccess"), Mapping) else {}
        sel_ws = ws_acc.get("selected") if isinstance(ws_acc.get("selected"), Sequence) else ()
        for item in sel_ws:
            if isinstance(item, Mapping):
                fp = str(item.get("fullPath") or "").strip()
                if fp:
                    eff_repo_path = pathlib.Path(fp)
                    break
    raw_sid = str(detail.get("id") or "session")
    safe_sid = _safe_anchor_segment(raw_sid, "sess")
    title = _clean_line(detail.get("title") or safe_sid, 120)
    ws_label = _clean_line(detail.get("workspaceLabel") or "Unbound workspace", 80)

    osc = detail.get("oscilloscope") if isinstance(detail.get("oscilloscope"), Mapping) else {}
    steps = [s for s in (osc.get("steps") or ()) if isinstance(s, Mapping)]
    anomalies = [a for a in (detail.get("anomalies") or ()) if isinstance(a, Mapping)]

    citations: List[Dict[str, Any]] = []
    observed_facts: List[str] = []
    uncertainties: List[str] = [
        "Generated from recorded session telemetry without LLM inference; confirm causal root cause before committing.",
        "Untrusted command stderr and raw identifiers are excluded from proposed AGENTS.md rules by design.",
    ]

    primary_category = "error"
    best_cmd_risk: Optional[Dict[str, Any]] = None
    primary_cite_idx: Optional[int] = None

    # Exclude user prompt entries so requests are never misreported as observed failures
    fail_steps = [
        s for s in steps
        if str(s.get("category") or "") in ("error", "permission", "timeout")
        and str(s.get("stepKind") or "").lower() != "user"
    ]

    for idx_f, st in enumerate(fail_steps[:6]):
        turn_n = int(st.get("turnIndex") or 1)
        step_n = int(st.get("stepIndex") or 0)
        cat = str(st.get("category") or "error")
        summary = _clean_line(st.get("summary") or cat, 140)
        ref = f"session://{safe_sid}#turn={turn_n}"
        citations.append({
            "ref": ref,
            "label": f"Turn {turn_n} · Step #{step_n} ({cat})",
            "turnIndex": turn_n,
            "stepIndex": step_n,
        })
        observed_facts.append(f"Turn {turn_n} Step #{step_n} [{cat}]: {summary}")

        risk = st.get("commandRisk") if isinstance(st.get("commandRisk"), Mapping) else None
        if risk is None and isinstance(st.get("cmd"), str) and st["cmd"].strip():
            risk = analyze_command_risk(st["cmd"])
        # Lock primary guardrail category & anchor to the FIRST dangerous step so anchor always matches rule
        if primary_cite_idx is None and risk and risk.get("highestRisk") == "danger":
            best_cmd_risk = dict(risk)
            for seg in risk.get("segments") or ():
                if seg.get("classification") == "danger" and seg.get("reasonCode") in _GUARDRAIL_TEMPLATES:
                    primary_category = str(seg["reasonCode"])
                    primary_cite_idx = idx_f
                    break
        elif best_cmd_risk is None and risk and risk.get("segments"):
            best_cmd_risk = dict(risk)

    if primary_cite_idx is not None and primary_cite_idx > 0:
        # Promote exact triggering citation to index 0 so guardrailDiff anchor matches rule
        picked = citations.pop(primary_cite_idx)
        citations.insert(0, picked)

    if primary_category == "error" and fail_steps:
        cats = [str(s.get("category") or "") for s in fail_steps]
        if "permission" in cats:
            primary_category = "permission"
        elif "timeout" in cats:
            primary_category = "timeout"

    for an in anomalies[:4]:
        an_title = _clean_line(an.get("title") or "", 120)
        if an_title:
            observed_facts.append(f"Anomaly: {an_title}")
        if not citations and an.get("turnIndex"):
            tn = int(an["turnIndex"])
            citations.append({
                "ref": f"session://{safe_sid}#turn={tn}",
                "label": an_title or f"Turn {tn}",
                "turnIndex": tn,
                "stepIndex": an.get("stepIndex"),
            })

    unused_skills = [
        str(eq.get("name") or "")
        for eq in (detail.get("equipment") or ())
        if isinstance(eq, Mapping)
        and str(eq.get("kind") or "").upper() == "SKILL"
        and not eq.get("usedInRun")
        and "workspace" in str(eq.get("scopeLabel") or "").lower()
    ]
    if fail_steps and unused_skills:
        uncertainties.append(
            f"Workspace skill(s) not invoked in this session: {', '.join(unused_skills[:4])}. Verify whether one applies."
        )

    # Only attribute a "Repeated <cat> loop" or "Multiple <cat> steps" accurately to matching steps
    sig_pairs = [_step_failure_signature(s) for s in fail_steps]
    sig_counts = Counter(sig_pairs)
    top_pair, max_repeat = sig_counts.most_common(1)[0] if sig_counts else (("", ""), 0)
    repeated_cat = top_pair[1] if max_repeat >= 3 else ""
    matching_primary = sum(1 for _, c in sig_pairs if c == primary_category)
    if max_repeat >= 3:
        if repeated_cat == primary_category:
            friction_title = f"Repeated {repeated_cat} loop ({max_repeat} matching steps) in {title[:64]}"
        else:
            friction_title = (
                f"Recorded {primary_category} risk and repeated {repeated_cat} loop ({max_repeat} matching steps) in {title[:48]}"
            )
    elif len(fail_steps) >= 2:
        if matching_primary == len(fail_steps):
            friction_title = f"Multiple {primary_category} steps ({len(fail_steps)}) in {title[:64]}"
        elif matching_primary >= 2:
            friction_title = f"Multiple {primary_category} steps ({matching_primary} of {len(fail_steps)} failures) in {title[:56]}"
        else:
            friction_title = f"Recorded {primary_category} risk among {len(fail_steps)} failed steps in {title[:56]}"
    elif fail_steps:
        friction_title = f"Recorded {primary_category} friction in {title[:72]}"
    else:
        friction_title = f"Session review note for {title[:72]}"
        uncertainties.append("No failing tool steps were recorded in this session; consider whether a guardrail is needed.")

    return _build_draft_payload(
        subject_kind="session",
        subject_id=raw_sid,
        title=title,
        workspace_label=ws_label,
        friction_title=friction_title,
        primary_category=primary_category,
        citations=citations,
        observed_facts=observed_facts,
        command_risk=best_cmd_risk,
        uncertainties=uncertainties,
        repo_path=eff_repo_path,
    )


def build_bounty_postmortem_draft(
    source: Mapping[str, Any],
    *,
    repo_path: Optional[pathlib.Path] = None,
) -> Dict[str, Any]:
    """Synthesize a deterministic postmortem draft from a read-only bounty source or inspect payload."""
    eff_repo_path = repo_path
    if eff_repo_path is None and str(source.get("repoPath") or "").strip():
        eff_repo_path = pathlib.Path(str(source["repoPath"]).strip())
    raw_bid = str(source.get("bountyId") or source.get("id") or "task")
    safe_bid = _safe_anchor_segment(raw_bid, "task")
    raw_repo_id = str(source.get("repoId") or "").strip()
    safe_repo_id = _safe_anchor_segment(raw_repo_id, "repo") if raw_repo_id else ""
    title = _clean_line(source.get("title") or source.get("objective") or safe_bid, 120)
    repo_disp = _clean_line(source.get("repoName") or source.get("repoPath") or "repo", 80)
    status = str(source.get("status") or "")
    report = source.get("lastGateReport") if isinstance(source.get("lastGateReport"), Mapping) else {}
    stage = _safe_anchor_segment(report.get("stage") or status.lower() or "state", "stage")
    attn_rule = str(source.get("attentionRuleId") or "").strip()
    attn_cat = str(source.get("attentionCategory") or "").strip()
    attn_detail = _clean_line(source.get("attentionDetail") or "", 160)
    reason = _clean_line(report.get("reason") or attn_detail or source.get("stopReason") or source.get("summaryLine") or "", 160)
    cmd = str(report.get("command") or "").strip()

    bounty_anchor = (
        f"bounty://{safe_repo_id}/{safe_bid}#stage={stage}"
        if safe_repo_id
        else f"bounty://{safe_bid}#stage={stage}"
    )
    citations: List[Dict[str, Any]] = [
        {"ref": bounty_anchor, "label": f"Task {safe_bid} ({status or 'unknown'})", "turnIndex": None, "stepIndex": None}
    ]
    observed_facts: List[str] = [f"Task status: {status or 'unknown'}" + (f" · gate stage `{stage}`" if stage else "")]
    if attn_rule:
        observed_facts.append(f"Circuit breaker / attention rule: `{_clean_line(attn_rule, 64)}`")
    if reason:
        observed_facts.append(f"Recorded reason: {reason}")

    ev_matched = ""
    if isinstance(source.get("attentionEvidence"), Mapping):
        ev_matched = str(source["attentionEvidence"].get("matched") or "").strip()
    cmd_risk = analyze_command_risk(ev_matched or cmd) if (ev_matched or cmd) else None

    primary_category = "error"
    stop_reason = str(source.get("stopReason") or "").strip().lower()
    combined_signal = f"{stop_reason} {attn_rule.lower()} {attn_cat.lower()}"
    if attn_rule in _CB_SPIN_RULES or attn_cat == "circuit_breaker_spin" or "spin" in combined_signal or "loop" in combined_signal:
        primary_category = "circuit_breaker_spin"
    elif attn_rule in _CB_HIGH_RISK_RULES or attn_cat == "circuit_breaker_high_risk" or any(
        kw in combined_signal for kw in ("sensitive", "deletion", "dangerous")
    ):
        primary_category = "circuit_breaker_high_risk"
    elif stop_reason == "circuit_breaker":
        # Fallback when circuit_breaker fired without specific rule_id metadata
        primary_category = "circuit_breaker_high_risk"
    elif cmd_risk and cmd_risk.get("highestRisk") == "danger":
        for seg in cmd_risk.get("segments") or ():
            if seg.get("classification") == "danger" and seg.get("reasonCode") in _GUARDRAIL_TEMPLATES:
                primary_category = str(seg["reasonCode"])
                break

    friction_title = f"Task {safe_bid} {stage} friction: {title[:64]}"
    uncertainties = [
        "Draft generated from task gate metadata without LLM synthesis; review diffs and logs before updating AGENTS.md.",
        "This preview does not modify the repository or update reviewed Matters.",
    ]
    return _build_draft_payload(
        subject_kind="bounty",
        subject_id=raw_bid,
        title=title,
        workspace_label=repo_disp,
        friction_title=friction_title,
        primary_category=primary_category,
        citations=citations,
        observed_facts=observed_facts,
        command_risk=cmd_risk,
        uncertainties=uncertainties,
        repo_path=eff_repo_path,
    )
