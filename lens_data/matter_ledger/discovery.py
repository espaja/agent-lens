"""Live local source/git verification, multi-repo scanning, 4-agent + external-chat hydration, and candidate discovery."""

from __future__ import annotations

import datetime
import json
import os
import pathlib
import re
import subprocess
import urllib.parse
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

_SESSION_URI_RE = re.compile(r"^(?:session|conversation)://([^#?\s]+)(?:#turn=(\d+))?$", re.IGNORECASE)
_EXTCHAT_URI_RE = re.compile(r"^extchat://([^/?#\s]+)(?:/([^\s#?]*))?$", re.IGNORECASE)
_HTTP_URI_RE = re.compile(r"^https?://\S+$", re.IGNORECASE)
_NOISE_SESSION_KEYWORDS = (
    "周报",
    "weekly_report",
    "weekly report",
    "公众号",
    "自媒体",
    "timesheet",
    "工时",
    "鹈鹕",
    "pelican",
)


def parse_repos_json(raw_json: Optional[str], scope_hint: Optional[str] = None) -> List[str]:
    """Return deduplicated list of repository/workspace paths bound to a matter."""
    out: List[str] = []
    seen: set[str] = set()
    if scope_hint and str(scope_hint).strip():
        sh = os.path.expanduser(str(scope_hint).strip()).rstrip("/")
        if sh:
            seen.add(sh)
            out.append(sh)
    if raw_json and raw_json.strip():
        try:
            parsed = json.loads(raw_json)
        except (json.JSONDecodeError, ValueError):
            parsed = []
        if isinstance(parsed, list):
            for item in parsed:
                if not isinstance(item, str) or not item.strip():
                    continue
                norm = os.path.expanduser(item.strip()).rstrip("/")
                if norm and norm not in seen:
                    seen.add(norm)
                    out.append(norm)
    return out


def dump_repos_json(
    repos: Optional[Sequence[str]],
    *,
    scope_hint: Optional[str] = None,
) -> Optional[str]:
    if repos is None:
        return None
    normalized = parse_repos_json(json.dumps([str(r) for r in repos], ensure_ascii=False), scope_hint=scope_hint)
    if not normalized:
        return None
    return json.dumps(normalized, ensure_ascii=False, separators=(",", ":"))


def parse_sources_json(raw_json: Optional[str]) -> List[Dict[str, Any]]:
    if not raw_json or not raw_json.strip():
        return []
    try:
        parsed = json.loads(raw_json)
    except (json.JSONDecodeError, ValueError):
        return []
    if not isinstance(parsed, list):
        return []
    out: List[Dict[str, Any]] = []
    for item in parsed:
        if not isinstance(item, Mapping):
            continue
        kind = str(item.get("kind") or "doc").strip().lower()
        if kind not in ("doc", "branch", "worktree", "evidence", "repo"):
            kind = "doc"
        label = str(item.get("label") or "").strip()
        path = str(item.get("path") or "").strip()
        branch = str(item.get("branch") or "").strip()
        base_branch = str(item.get("baseBranch") or "develop").strip() or "develop"
        note = str(item.get("note") or "").strip()
        if not label and path:
            label = os.path.basename(path.rstrip("/")) or path
        if not label and branch:
            label = branch
        if not label:
            continue
        entry: Dict[str, Any] = {"kind": kind, "label": label}
        if path:
            entry["path"] = path
        if branch:
            entry["branch"] = branch
            entry["baseBranch"] = base_branch
        if note:
            entry["note"] = note
        out.append(entry)
    return out


def dump_sources_json(sources: Optional[Sequence[Mapping[str, Any]]]) -> Optional[str]:
    if sources is None:
        return None
    normalized = parse_sources_json(json.dumps(list(sources), ensure_ascii=False))
    if not normalized:
        return None
    return json.dumps(normalized, ensure_ascii=False, separators=(",", ":"))


def _list_repo_worktrees(repo_dir: str) -> List[Dict[str, str]]:
    if not repo_dir or not os.path.isdir(repo_dir):
        return []
    try:
        proc = subprocess.run(
            ["git", "-C", repo_dir, "worktree", "list", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    items: List[Dict[str, str]] = []
    cur: Dict[str, str] = {}
    for ln in proc.stdout.splitlines():
        s = ln.strip()
        if not s:
            if cur:
                items.append(cur)
                cur = {}
            continue
        if s.startswith("worktree "):
            cur["path"] = s[len("worktree ") :].strip()
        elif s.startswith("HEAD "):
            cur["head"] = s[len("HEAD ") :].strip()[:7]
        elif s.startswith("branch "):
            br = s[len("branch ") :].strip()
            cur["branch"] = br[len("refs/heads/") :] if br.startswith("refs/heads/") else br
        elif s.startswith("prunable"):
            cur["prunable"] = "1"
    if cur:
        items.append(cur)
    return items


def enrich_matter_sources(
    raw_sources_json: Optional[str],
    *,
    scope_hint: Optional[str] = None,
    repos_json: Optional[str] = None,
) -> List[Dict[str, Any]]:
    items = parse_sources_json(raw_sources_json)
    if not items:
        return []

    bound_repos = parse_repos_json(repos_json, scope_hint=scope_hint)
    worktree_cache: Dict[str, List[Dict[str, str]]] = {}
    enriched: List[Dict[str, Any]] = []

    for src in items:
        kind = src["kind"]
        path_s = str(src.get("path") or scope_hint or "").strip()
        rec = dict(src)
        rec["liveStatus"] = "unknown"
        rec["statusLabel"] = ""
        rec["previewable"] = False

        if kind == "branch":
            branch_name = str(src.get("branch") or src.get("label") or "").strip()
            base_br = str(src.get("baseBranch") or "develop").strip() or "develop"
            if path_s and os.path.isdir(path_s) and branch_name:
                try:
                    head_proc = subprocess.run(
                        ["git", "-C", path_s, "log", "-1", "--date=short", "--format=%h|%ad|%s", branch_name],
                        capture_output=True,
                        text=True,
                        timeout=1.5,
                        check=False,
                    )
                    if head_proc.returncode != 0 or not head_proc.stdout.strip():
                        rec["liveStatus"] = "cleaned"
                        rec["statusLabel"] = "分支已清理"
                    else:
                        parts = head_proc.stdout.strip().split("|", 2)
                        sha = parts[0] if parts else ""
                        dt_s = parts[1] if len(parts) > 1 else ""
                        rec["commitSha"] = sha
                        rec["updatedDate"] = dt_s
                        lr_proc = subprocess.run(
                            ["git", "-C", path_s, "rev-list", "--left-right", "--count", f"{base_br}...{branch_name}"],
                            capture_output=True,
                            text=True,
                            timeout=1.5,
                            check=False,
                        )
                        if lr_proc.returncode == 0 and "\t" in lr_proc.stdout.strip():
                            behind_s, ahead_s = lr_proc.stdout.strip().split("\t", 1)
                            ahead_n = int(ahead_s) if ahead_s.isdigit() else 0
                            behind_n = int(behind_s) if behind_s.isdigit() else 0
                            rec["aheadCount"] = ahead_n
                            rec["behindCount"] = behind_n
                            if ahead_n == 0:
                                rec["liveStatus"] = "merged"
                                rec["statusLabel"] = f"已合入 {base_br}"
                            else:
                                rec["liveStatus"] = "unmerged"
                                rec["statusLabel"] = f"领先 {base_br} {ahead_n} 提交 · {sha}"
                        else:
                            rec["liveStatus"] = "present"
                            rec["statusLabel"] = f"{sha} · {dt_s}"
                except (OSError, subprocess.SubprocessError):
                    rec["liveStatus"] = "unknown"
        elif kind == "worktree":
            wt_list: List[Dict[str, str]] = []
            for repo_cand in bound_repos:
                if repo_cand not in worktree_cache:
                    worktree_cache[repo_cand] = _list_repo_worktrees(repo_cand)
                wt_list.extend(worktree_cache[repo_cand])
            matched_wt = next(
                (
                    w
                    for w in wt_list
                    if (
                        path_s
                        and (
                            w.get("path") == path_s
                            or os.path.basename(path_s.rstrip("/")) in str(w.get("path") or "")
                        )
                    )
                    or (src.get("branch") and w.get("branch") == src.get("branch"))
                ),
                None,
            )
            disk_exists = False
            try:
                disk_exists = bool(path_s and os.path.exists(path_s))
            except OSError:
                disk_exists = False

            if matched_wt is not None or disk_exists:
                rec["liveStatus"] = "present"
                is_prunable = matched_wt is not None and matched_wt.get("prunable") == "1"
                rec["statusLabel"] = "记录未清 (prunable)" if is_prunable else "工作树仍在磁盘"
            else:
                rec["liveStatus"] = "cleaned"
                rec["statusLabel"] = "已清理"
        elif kind == "repo":
            try:
                if path_s and os.path.isdir(path_s):
                    rec["liveStatus"] = "present"
                    br_proc = subprocess.run(
                        ["git", "-C", path_s, "rev-parse", "--abbrev-ref", "HEAD"],
                        capture_output=True,
                        text=True,
                        timeout=1.5,
                        check=False,
                    )
                    cur_br = br_proc.stdout.strip() if br_proc.returncode == 0 else ""
                    rec["statusLabel"] = f"当前 {cur_br}" if cur_br else "本地仓库就绪"
                elif path_s:
                    rec["liveStatus"] = "missing"
                    rec["statusLabel"] = "路径不存在"
            except (OSError, subprocess.SubprocessError):
                rec["liveStatus"] = "unknown"
        else:
            try:
                if path_s and os.path.exists(path_s):
                    rec["liveStatus"] = "present"
                    st = os.stat(path_s)
                    dt_s = datetime.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d")
                    rec["updatedDate"] = dt_s
                    is_f = os.path.isfile(path_s)
                    ext = os.path.splitext(path_s)[1].lower()
                    rec["previewable"] = bool(
                        is_f and ext not in (".png", ".jpg", ".jpeg", ".gif", ".zip", ".db", ".sqlite", ".so", ".pdf")
                    )
                    rec["statusLabel"] = f"{dt_s} 更新"
                elif path_s:
                    rec["liveStatus"] = "missing"
                    rec["statusLabel"] = "路径不存在"
            except OSError:
                rec["liveStatus"] = "unknown"

        enriched.append(rec)
    return enriched


def _infer_external_chat_agent(raw_ref: str, idem_key: Optional[str]) -> str:
    if idem_key and idem_key.startswith("extchat:"):
        parts = idem_key.split(":", 2)
        if len(parts) >= 2 and parts[1].strip():
            return parts[1].strip()
    m_ext = _EXTCHAT_URI_RE.match(raw_ref)
    if m_ext:
        return urllib.parse.unquote(m_ext.group(1)).strip() or "外部对话"
    low = raw_ref.lower()
    if "chatgpt.com" in low or "openai.com" in low:
        return "ChatGPT"
    if "gemini.google.com" in low or "g.co/gemini" in low:
        return "Gemini"
    if "claude.ai" in low:
        return "Claude Web"
    if "feishu.cn" in low or "larksuite.com" in low:
        return "飞书讨论"
    return "外部对话"


def extract_session_refs_from_matter(
    traces: Sequence[Any],
    resume_point: Optional[str],
) -> List[Tuple[str, Optional[int], str, str]]:
    """Return deduplicated [(session_id_or_ext_key, turn_index, trace_summary, raw_ref), ...]."""
    found: List[Tuple[str, Optional[int], str, str]] = []
    seen: set[str] = set()

    for tr in reversed(list(traces)):
        if isinstance(tr, Mapping):
            raw_ref = tr.get("rawRef") or tr.get("raw_ref")
            summary = str(tr.get("summary") or "")
            actor = str(tr.get("actorSource") or tr.get("actor_source") or "")
        else:
            raw_ref = getattr(tr, "raw_ref", None)
            summary = str(getattr(tr, "summary", "") or "")
            actor = str(getattr(tr, "actor_source", "") or "")
        s_ref = str(raw_ref or "").strip()
        m = _SESSION_URI_RE.match(s_ref)
        if m:
            sid = m.group(1).rstrip("/")
            turn_n = int(m.group(2)) if m.group(2) and m.group(2).isdigit() else None
            dedup_k = sid.lower()
            if dedup_k in seen:
                continue
            seen.add(dedup_k)
            found.append((sid, turn_n, summary, s_ref))
            continue

        if actor == "external_chat" or _EXTCHAT_URI_RE.match(s_ref):
            ext_key = s_ref or f"extchat://note/{len(found)}"
            dedup_k = ext_key.lower()
            if dedup_k in seen:
                continue
            seen.add(dedup_k)
            found.append((ext_key, None, summary, ext_key))

    rp = str(resume_point or "").strip()
    m_rp = _SESSION_URI_RE.match(rp)
    if m_rp:
        sid = m_rp.group(1).rstrip("/")
        if sid.lower() not in seen:
            turn_n = int(m_rp.group(2)) if m_rp.group(2) and m_rp.group(2).isdigit() else None
            found.append((sid, turn_n, "", rp))

    return found


def _map_source_app_label(src_app: str) -> str:
    low = (src_app or "").strip().lower()
    if low == "codex":
        return "Codex"
    if low == "claude":
        return "Claude"
    if low == "pi":
        return "Pi"
    return "Antigravity"


def hydrate_linked_sessions(
    traces: Sequence[Any],
    resume_point: Optional[str],
    *,
    home_dir: Optional[os.PathLike[str] | str] = None,
) -> List[Dict[str, Any]]:
    refs = extract_session_refs_from_matter(traces, resume_point)
    if not refs:
        return []

    trace_meta_by_ref: Dict[str, Tuple[Optional[str], int]] = {}
    for tr in traces:
        if isinstance(tr, Mapping):
            rf = str(tr.get("rawRef") or tr.get("raw_ref") or "").strip()
            ik = tr.get("idempotencyKey") or tr.get("idempotency_key")
            ts_v = int(tr.get("occurredAt") or tr.get("occurred_at") or tr.get("createdAt") or tr.get("created_at") or 0)
        else:
            rf = str(getattr(tr, "raw_ref", "") or "").strip()
            ik = getattr(tr, "idempotency_key", None)
            ts_v = int(getattr(tr, "occurred_at", None) or getattr(tr, "created_at", 0) or 0)
        if rf:
            trace_meta_by_ref[rf.lower()] = (str(ik) if ik else None, ts_v)

    local_refs = [r for r in refs if _SESSION_URI_RE.match(r[3])]
    snap_by_id: Dict[str, Mapping[str, Any]] = {}
    eff_home = pathlib.Path(os.path.expanduser(os.fspath(home_dir))) if home_dir else pathlib.Path.home()
    workspaces: Sequence[Any] = ()

    from ..session_archive import lookup
    archived = lookup(eff_home, [r[0] for r in local_refs])
    if any(r[0].lower() not in archived for r in local_refs):
        from ..config_scanner import scan_workspaces
        from ..external_sessions import scan_external_session_summaries
        from ..session_store import SessionStore
        from ..settings import load_settings

        cfg = load_settings(home_dir=eff_home)
        workspaces = scan_workspaces(eff_home, cfg.code_root, eff_home / ".gemini", settings=cfg)
        s_store = SessionStore(
            home_dir=eff_home,
            code_root=cfg.code_root,
            global_agents_dir=eff_home / ".agents",
            gemini_dir=eff_home / ".gemini",
        )
        try:
            snap = s_store.get_snapshot(limit=200, include_system=True, _no_copy=True)
            for s in snap.get("sessions") or ():
                sid_k = str(s.get("id") or "")
                if sid_k:
                    snap_by_id[sid_k.lower()] = s
        except OSError:
            snap_by_id = {}
    else:
        scan_external_session_summaries = None  # type: ignore[assignment]

    hydrated: List[Dict[str, Any]] = []
    for raw_sid, turn_n, tr_summary, raw_ref in refs:
        if not _SESSION_URI_RE.match(raw_ref):
            ik_val, ts_val = trace_meta_by_ref.get(raw_ref.lower(), (None, 0))
            agent_lbl = _infer_external_chat_agent(raw_ref, ik_val)
            dt_s = datetime.datetime.fromtimestamp(ts_val).strftime("%Y-%m-%d") if ts_val > 0 else ""
            ext_url = raw_ref if _HTTP_URI_RE.match(raw_ref) else None
            title_part = tr_summary
            note_part = ""
            for sep in ("：", ": "):
                if sep in tr_summary:
                    h_s, d_s = tr_summary.split(sep, 1)
                    if h_s.strip() and d_s.strip():
                        title_part = h_s.strip()
                        note_part = d_s.strip()
                        break
            hydrated.append(
                {
                    "sessionId": raw_sid,
                    "kind": "external",
                    "agent": agent_lbl,
                    "title": title_part or agent_lbl,
                    "updatedDate": dt_s,
                    "turnIndex": None,
                    "turnCount": None,
                    "note": note_part,
                    "rawRef": raw_ref,
                    "externalUrl": ext_url,
                    "resolvable": bool(ext_url),
                }
            )
            continue

        record = archived.get(raw_sid.lower())
        if record and record["turns"]:
            hydrated.append({
                "sessionId": raw_sid, "kind": "local", "agent": record["app"],
                "title": record["title"] or record["app"], "turnIndex": turn_n,
                "turnCount": record["turns"], "note": "", "rawRef": raw_ref,
                "updatedDate": datetime.datetime.fromtimestamp(record["updated"]).strftime("%Y-%m-%d"),
                "resolvable": not turn_n or turn_n <= record["turns"], "externalUrl": None,
            })
            continue
        hit = snap_by_id.get(raw_sid.lower())
        if hit is None and ":" not in raw_sid:
            hit = (
                snap_by_id.get(f"codex:{raw_sid}".lower())
                or snap_by_id.get(f"claude:{raw_sid}".lower())
                or snap_by_id.get(f"pi:{raw_sid}".lower())
            )
        if hit is None and scan_external_session_summaries is not None:
            ext_hits = scan_external_session_summaries(eff_home, workspaces, limit=12, session_filter=raw_sid)
            hit = next(
                (
                    eh
                    for eh in ext_hits
                    if str(eh.get("id") or "").lower() == raw_sid.lower()
                    or (":" not in raw_sid and raw_sid.lower() in str(eh.get("id") or "").lower())
                ),
                None,
            )

        if hit is not None:
            resolved_id = str(hit.get("id") or raw_sid)
            src_app = str(hit.get("sourceApp") or "antigravity").lower()
            agent_lbl = _map_source_app_label(src_app)
            raw_t = str(hit.get("title") or resolved_id)
            for prefix in ("[Codex] ", "[Claude] ", "[Pi] "):
                if raw_t.startswith(prefix):
                    raw_t = raw_t[len(prefix) :]
            iso_s = str(hit.get("lastModifiedIso") or "")[:10]
            step_cnt = int(hit.get("stepCount") or 0)
            clean_note = tr_summary if not tr_summary.startswith("关联 ") else ""
            hydrated.append(
                {
                    "sessionId": resolved_id,
                    "kind": "local",
                    "agent": agent_lbl,
                    "title": raw_t,
                    "updatedDate": iso_s,
                    "turnIndex": turn_n,
                    "turnCount": step_cnt if step_cnt > 1 else None,
                    "note": clean_note,
                    "rawRef": raw_ref,
                    "externalUrl": None,
                    "resolvable": True,
                }
            )
        else:
            prov_low = raw_sid.split(":", 1)[0].lower() if ":" in raw_sid else ""
            agent_lbl = (
                "Codex"
                if prov_low == "codex"
                else ("Claude" if prov_low == "claude" else ("Pi" if prov_low == "pi" else "Session"))
            )
            hydrated.append(
                {
                    "sessionId": raw_sid,
                    "kind": "local",
                    "agent": agent_lbl,
                    "title": tr_summary or raw_sid,
                    "updatedDate": "",
                    "turnIndex": turn_n,
                    "turnCount": None,
                    "note": tr_summary,
                    "rawRef": raw_ref,
                    "externalUrl": None,
                    "resolvable": False,
                }
            )
    return hydrated


def discover_local_candidates(
    query: str,
    *,
    repos: Optional[Sequence[str]] = None,
    home_dir: Optional[os.PathLike[str] | str] = None,
) -> Dict[str, Any]:
    kw = (query or "").strip()
    bound_repos = [os.path.expanduser(str(r).strip()).rstrip("/") for r in (repos or ()) if str(r).strip()]
    if len(kw) < 2 and not bound_repos:
        return {"ok": True, "query": kw, "branches": [], "docs": [], "sessions": []}
    kw_low = kw.lower()

    eff_home = pathlib.Path(os.path.expanduser(os.fspath(home_dir))) if home_dir else pathlib.Path.home()
    from ..config_scanner import scan_workspaces
    from ..external_sessions import scan_external_session_summaries
    from ..session_store import SessionStore
    from ..settings import load_settings

    cfg = load_settings(home_dir=eff_home)
    code_root = cfg.code_root
    workspaces = scan_workspaces(eff_home, code_root, eff_home / ".gemini", settings=cfg)

    branches_out: List[Dict[str, Any]] = []
    docs_out: List[Dict[str, Any]] = []
    seen_repo_paths: set[str] = set()
    seen_doc_paths: set[str] = set()
    bound_repo_set = set(bound_repos)
    candidate_repos: List[Tuple[str, str]] = []

    for bp in bound_repos:
        if os.path.isdir(bp) and bp not in seen_repo_paths:
            seen_repo_paths.add(bp)
            candidate_repos.append((bp, os.path.basename(bp)))

    for ws in workspaces:
        fp = str(ws.get("fullPath") or "").strip().rstrip("/")
        if fp and os.path.isdir(fp) and fp not in seen_repo_paths:
            seen_repo_paths.add(fp)
            candidate_repos.append((fp, str(ws.get("label") or "")))

    if code_root.is_dir():
        for root, dirs, files in os.walk(str(code_root)):
            norm_root = root.rstrip("/")
            if ".git" in dirs or os.path.exists(os.path.join(root, ".git")):
                if norm_root not in seen_repo_paths:
                    seen_repo_paths.add(norm_root)
                    candidate_repos.append((norm_root, os.path.basename(norm_root)))
            dirs[:] = [
                d
                for d in dirs
                if d
                not in (
                    "node_modules",
                    ".git",
                    "target",
                    "dist",
                    "build",
                    "__pycache__",
                    ".venv",
                    "venv",
                    "_openmontage-src",
                    "objects",
                )
            ]
            in_bound_repo = any(norm_root == br or norm_root.startswith(br + "/") for br in bound_repo_set)
            for fn in files:
                if not fn.lower().endswith((".md", ".html")):
                    continue
                full_p = os.path.join(root, fn)
                if full_p in seen_doc_paths:
                    continue
                kw_hit = bool(kw_low) and (kw_low in fn.lower() or (kw_low in root.lower() and fn.lower().endswith(".md")))
                if kw_hit or (in_bound_repo and fn.lower() not in ("readme.md", "changelog.md", "license.md")):
                    try:
                        st = os.stat(full_p)
                        dt_s = datetime.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d")
                    except OSError:
                        continue
                    seen_doc_paths.add(full_p)
                    rel_lbl = os.path.relpath(full_p, str(code_root))
                    docs_out.append(
                        {
                            "kind": "evidence" if rel_lbl.startswith("outputs/") else "doc",
                            "label": fn,
                            "path": full_p,
                            "updatedDate": dt_s,
                            "note": f"~/code/{rel_lbl}",
                        }
                    )
                    if len(docs_out) >= 28:
                        break

    for fp, ws_lbl in candidate_repos:
        is_bound = fp in bound_repo_set
        ws_match = is_bound or (bool(kw_low) and (kw_low in fp.lower() or kw_low in ws_lbl.lower()))
        if os.path.exists(os.path.join(fp, ".git")):
            try:
                proc = subprocess.run(
                    [
                        "git",
                        "-C",
                        fp,
                        "for-each-ref",
                        "--sort=-committerdate",
                        "refs/heads/",
                        "--format=%(refname:short)|%(committerdate:short)|%(objectname:short)|%(subject)",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=2.0,
                    check=False,
                )
                if proc.returncode == 0:
                    for ln in proc.stdout.splitlines()[:25]:
                        parts = ln.split("|", 3)
                        if len(parts) < 4:
                            continue
                        br_name, br_dt, br_sha, br_subj = parts
                        if br_name in ("main", "master", "develop"):
                            continue
                        if ws_match or (bool(kw_low) and (kw_low in br_name.lower() or kw_low in br_subj.lower())):
                            branches_out.append(
                                {
                                    "kind": "branch",
                                    "label": f"{os.path.basename(fp)}:{br_name}",
                                    "path": fp,
                                    "branch": br_name,
                                    "baseBranch": "develop",
                                    "updatedDate": br_dt,
                                    "note": f"{br_sha} · {br_subj[:72]}",
                                }
                            )
            except (OSError, subprocess.SubprocessError):
                branches_out = branches_out

    docs_out.sort(key=lambda d: (0 if d["kind"] == "doc" else 1, d.get("updatedDate") or ""), reverse=False)
    docs_out.sort(key=lambda d: d.get("updatedDate") or "", reverse=True)

    sessions_out: List[Dict[str, Any]] = []
    seen_sids: set[str] = set()

    from ..session_archive import browse
    archive = browse(eff_home, query=kw)
    if archive["ready"]:
        for row in archive["items"]:
            sessions_out.append({
                "sessionId": row["id"], "agent": row["app"], "title": row["title"] or row["app"],
                "workspace": "", "updatedDate": datetime.datetime.fromtimestamp(row["updated"]).strftime("%Y-%m-%d"),
                "turnCount": row["turns"], "turnIndex": row["hit"], "recommended": bool(kw),
            })
        return {"ok": True, "query": kw, "branches": branches_out[:16], "docs": docs_out[:16], "sessions": sessions_out}

    ext_matches = scan_external_session_summaries(eff_home, workspaces, limit=30, keyword_filter=kw)
    for es in ext_matches:
        sid = str(es.get("id") or "")
        if not sid or sid in seen_sids:
            continue
        seen_sids.add(sid)
        raw_t = str(es.get("title") or "")
        for pf in ("[Codex] ", "[Claude] ", "[Pi] "):
            if raw_t.startswith(pf):
                raw_t = raw_t[len(pf) :]
        is_noise = any(nk in raw_t.lower() for nk in _NOISE_SESSION_KEYWORDS)
        src_app = str(es.get("sourceApp") or "codex")
        step_cnt = int(es.get("stepCount") or 0)
        sessions_out.append(
            {
                "sessionId": sid,
                "agent": _map_source_app_label(src_app),
                "title": raw_t,
                "workspace": str(es.get("workspaceLabel") or ""),
                "updatedDate": str(es.get("lastModifiedIso") or "")[:10],
                "turnCount": step_cnt if step_cnt > 1 else None,
                "recommended": not is_noise,
            }
        )

    try:
        s_store = SessionStore(
            home_dir=eff_home,
            code_root=code_root,
            global_agents_dir=eff_home / ".agents",
            gemini_dir=eff_home / ".gemini",
        )
        snap = s_store.get_snapshot(limit=150, include_system=False, _no_copy=True)
        for s in snap.get("sessions") or ():
            sid = str(s.get("id") or "")
            if not sid or sid in seen_sids or str(s.get("sourceApp") or "") in ("codex", "claude", "pi"):
                continue
            hay = f"{s.get('title') or ''} {s.get('workspaceLabel') or ''}".lower()
            if kw_low and kw_low in hay:
                seen_sids.add(sid)
                t_str = str(s.get("title") or "")
                sessions_out.append(
                    {
                        "sessionId": sid,
                        "agent": "Antigravity",
                        "title": t_str,
                        "workspace": str(s.get("workspaceLabel") or ""),
                        "updatedDate": str(s.get("lastModifiedIso") or "")[:10],
                        "turnCount": int(s.get("stepCount") or 0) or None,
                        "recommended": not any(nk in t_str.lower() for nk in _NOISE_SESSION_KEYWORDS),
                    }
                )
    except OSError:
        sessions_out = sessions_out

    sessions_out.sort(key=lambda s: (1 if s["recommended"] else 0, s.get("updatedDate") or ""), reverse=True)

    return {
        "ok": True,
        "query": kw,
        "branches": branches_out[:16],
        "docs": docs_out[:16],
        "sessions": sessions_out[:22],
    }
