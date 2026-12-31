"""Small read-only projections of recent local tool events. Never return arguments or logs."""

from __future__ import annotations

import json
import logging
import os
import pathlib
import re
import sqlite3
import threading
import time
from collections import Counter
from functools import lru_cache

from .parse_cache import cache_get, cache_put, file_stat_sig, is_path_under_home
from .schema import parse_iso_timestamp, scrub_sensitive_text, ts_to_iso

_LOG = logging.getLogger(__name__)

_RECENT_SESSIONS_TTL = 1.5
_RECENT_SESSIONS_LOCK = threading.Lock()
_RECENT_SESSIONS_INFLIGHT: dict[tuple[int, int], threading.Event] = {}
_RECENT_SESSIONS_CACHE: dict[tuple[int, int], tuple[float, dict]] = {}
_RECENT_IDS_CACHE: dict[tuple[int, int], tuple[float, tuple, set[str]]] = {}

WINDOW = 512 * 1024
_EXIT = re.compile(
    r"^(?:Process exited with code |Exit code:\s*|Command exited with (?:status |code )?)(-?\d+)\b",
    re.MULTILINE,
)
_WRAPPED_EXIT = re.compile(r'^\s*\{[^\n]{0,200}?"exit_code"\s*:\s*(-?\d+)\b')
_NAME = re.compile(r"^[\w.:-]{1,100}$")


@lru_cache(maxsize=512)
def _name_cached(text: str) -> str:
    return scrub_sensitive_text(text) if _NAME.fullmatch(text) else "tool"


def _name(value):
    return _name_cached(str(value or ""))


def _tool(block):
    name = _name(block.get("name") or block.get("type"))
    # Codex often wraps calls in a JS executor. Keep only the tool identifier.
    if name == "exec" and isinstance(block.get("input"), str):
        nested = re.findall(r"\bawait\s+tools\.(\w+)\s*\(", block["input"][:2048])
        if len(set(nested)) == 1:
            return _name(nested[0])
    return name


def _output(value):
    if isinstance(value, list):
        return "\n".join(str(x.get("text") or "")[:1200] for x in value[:4] if isinstance(x, dict))
    return str(value or "")[:1800]


def _reason(text, code, failed):
    if not failed and code in (0, None):
        return ""
    if re.search(r"permission denied|not permitted|access denied|approval required", text, re.IGNORECASE):
        return "permission"
    if code == 124 or re.search(r"timed? ?out|deadline exceeded", text, re.IGNORECASE):
        return "timeout"
    if re.search(
        r"API error|connection (?:refused|reset)|network is unreachable|unable to connect",
        text,
        re.IGNORECASE,
    ):
        return "request_failed"
    return "error"


class Trace:
    """Match results by native call ID. Without an ID, keep ambiguous failures separate."""

    def __init__(self, *, format_timestamps=True, review=None):
        self.format_timestamps = format_timestamps
        self.review = review
        self.events = []
        self.pending = {}
        self.last = ""
        self.step = None
        self.last_event = None
        self.start = 0
        self.command = None

    def feed(self, raw, turn=None):
        if not isinstance(raw, dict):
            return
        self.step = raw.get("step_index")
        before = len(self.events)
        kind = raw.get("type")
        data = raw.get("payload") if isinstance(raw.get("payload"), dict) else {}
        sub = data.get("type")
        if self.review is not None:
            self.review.begin(raw, self.start)
        _stamp_cache = None if self.format_timestamps else ""

        def _get_stamp():
            nonlocal _stamp_cache
            if _stamp_cache is None:
                s = parse_iso_timestamp(raw.get("timestamp") or raw.get("created_at"))
                _stamp_cache = ts_to_iso(s) if s and 0 < s < 10000000000 else ""
            return _stamp_cache

        def call(block):
            item = {"tool": _tool(block), "at": _get_stamp(), "result": "unknown"}
            if isinstance(self.step, int):
                item["step"] = self.step
            item["key"] = f"{self.start}.{len(self.events) - before}"
            self.events.append(item)
            if self.review is not None:
                self.review.call(item, block)
            key = block.get("call_id") or block.get("id")
            if key:
                self.pending[str(key)] = (item, turn)
            self.last_event = item
            self.last = "call"

        def result(key, text, code=None, failed=False, fallback="tool", direct=None):
            item, owner = self.pending.pop(str(key), (None, turn)) if key else (None, turn)
            if direct and not key:
                item, command = direct
                if code == 1 and command:
                    from .session_store import _classify_command_diagnostic

                    if _classify_command_diagnostic(command, text, code) == "benign":
                        item.update(result="probe", code=code, end=_get_stamp())
                        self.last_event, self.last = item, "result"
                        return
            reason = _reason(text, code, failed)
            if item is None and reason:
                item = {"tool": _name(fallback), "at": _get_stamp()}
                if isinstance(self.step, int):
                    item["step"] = self.step
                item["key"] = f"{self.start}.{len(self.events) - before}"
                self.events.append(item)
            if self.review is not None:
                self.review.result(item, raw, text, code, reason)
            if item is None:
                return
            item.update(result=reason or "returned", code=code, end=_get_stamp())
            self.last_event = item
            self.last = "failure" if reason else "result"
            if reason and owner is not None:
                owner["errorCount"] += 1
                owner["hasAnomaly"] = True
                owner["severity"] = "warn"
                owner["errorSummaries"].append(
                    f"{item['tool']} · {reason}" + (f" ({code})" if code is not None else "")
                )

        if kind == "response_item":
            if sub in ("function_call", "custom_tool_call", "local_shell_call"):
                call(data)
            elif sub in ("function_call_output", "custom_tool_call_output", "local_shell_call_output"):
                text = _output(data.get("output"))
                match = _EXIT.search(text[:350])
                if text.startswith("Script completed") and "Output:\n" in text:
                    match = _WRAPPED_EXIT.match(text.split("Output:\n", 1)[1])
                result(
                    data.get("call_id"),
                    text,
                    int(match[1]) if match else None,
                    text.startswith(("Error:", "Script failed", "failed to parse", "tool call error"))
                    or data.get("status") == "failed",
                )
            elif sub == "message" and data.get("role") == "assistant" and data.get("phase") == "final_answer":
                self.last = "reply"
        elif kind == "event_msg":
            if sub in ("turn_aborted", "task_aborted"):
                self.last = "interrupted"
            elif sub == "task_complete":
                self.last = "reply"
            elif sub in ("task_started", "user_message"):
                self.last = "request"
            elif sub == "error":
                result(None, _output(data.get("message")), failed=True, fallback="agent")
        elif kind == "PLANNER_RESPONSE":
            self.command = None
            calls = raw.get("tool_calls")
            if isinstance(calls, list) and calls:
                for entry in calls:
                    if isinstance(entry, dict):
                        call(entry)
                        if len(calls) == 1 and entry.get("name") == "run_command":
                            args = entry.get("args")
                            cmd = args.get("CommandLine") if isinstance(args, dict) else None
                            self.command = (self.events[-1], cmd if isinstance(cmd, str) else "")
            elif raw.get("content"):
                self.last = "reply"
        elif kind == "USER_INPUT":
            self.command = None
            self.last = "request"
        elif kind in ("GENERIC", "ERROR_MESSAGE", "TOOL_RESULT", "COMMAND_RESULT"):
            code = raw.get("exit_code")
            direct = self.command if isinstance(code, int) and kind in ("GENERIC", "COMMAND_RESULT") else None
            self.command = None
            result(
                raw.get("call_id"),
                _output(raw.get("error") or raw.get("content")),
                code if isinstance(code, int) else None,
                kind == "ERROR_MESSAGE" or raw.get("status") in ("ERROR", "FAILED"),
                "agent" if kind == "ERROR_MESSAGE" else "command",
                direct,
            )
        elif kind in ("message", "user", "assistant"):
            msg = raw.get("message")
            if not isinstance(msg, dict):
                return
            role = msg.get("role") or kind
            if role == "toolResult":
                result(
                    msg.get("toolCallId"),
                    _output(msg.get("content")),
                    failed=msg.get("isError") is True,
                    fallback=msg.get("toolName"),
                )
                return
            if msg.get("stop_reason") == "end_turn" or msg.get("stopReason") == "stop":
                self.last = "reply"
            blocks = msg.get("content")
            if isinstance(blocks, list):
                for block in blocks:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") in ("tool_use", "toolCall"):
                        call(block)
                    elif block.get("type") == "tool_result":
                        result(
                            block.get("tool_use_id"),
                            _output(block.get("content")),
                            failed=block.get("is_error") is True,
                        )

    def project(self, partial):
        failures = [
            e for e in self.events if e["result"] in ("error", "timeout", "permission", "request_failed")
        ]
        last = self.last_event or {}
        streak = 0
        for event in reversed(self.events):
            if event["result"] != last["result"] or event["tool"] != last["tool"]:
                break
            streak += 1
        counts = Counter(e["result"] for e in failures)
        counts["error"] += counts.pop("request_failed", 0)
        return {
            "state": self.last or "unknown",
            "streak": streak,
            "counts": dict(counts),
            "partial": partial,
            "total": len(self.events),
            "latest": self.last_event,
            "failures": len(failures),
            "latestFailure": failures[-1] if failures else None,
            "events": self.events[-32:],
        }


_TAIL_MEM_LOCK = threading.Lock()
_TAIL_MEM_CACHE: dict[tuple[pathlib.Path, int, int, int], dict] = {}
_MAX_TAIL_MEM_CACHE = 256


def _act_readable_sig(path: pathlib.Path):
    try:
        real = os.path.realpath(str(path))
        st = os.stat(real)
        if not os.access(real, os.R_OK):
            return None
        return (real, int(st.st_dev), int(st.st_ino), int(st.st_mtime_ns), int(st.st_size), int(st.st_mode))
    except OSError:
        return None


def _act_cache_get_many(items):
    if not items:
        return {}
    home = pathlib.Path.home()
    try:
        from . import parse_cache as _pc
        fn = getattr(_pc, "cache_get_many", None)
        if callable(fn):
            return fn("act_trace", items, home=home, version="v2")
    except Exception as exc:
        _LOG.debug("act_trace cache_get_many unavailable; falling back to single get: %s", exc)
    out = {}
    for ck, sig in items:
        val = cache_get(home, "act_trace", "v2", ck, sig)
        if val is not None:
            out[ck] = val
    return out


def _act_cache_put_many(items):
    if not items:
        return
    home = pathlib.Path.home()
    try:
        from . import parse_cache as _pc
        fn = getattr(_pc, "cache_put_many", None)
        if callable(fn):
            fn("act_trace", items, home=home, version="v2")
            return
    except Exception as exc:
        _LOG.debug("act_trace cache_put_many unavailable; falling back to single put: %s", exc)
    for ck, sig, val in items:
        cache_put(home, "act_trace", "v2", ck, sig, val)


_CODEX_NOOP_TAIL_PREFIXES = (
    b'","type":"event_msg","payload":{"type":"item_completed"',
    b'","type":"event_msg","payload":{"type":"item_started"',
    b'","type":"event_msg","payload":{"type":"token_count"',
    b'","type":"event_msg","payload":{"type":"agent_reasoning"',
    b'","type":"event_msg","payload":{"type":"agent_message"',
    b'","type":"response_item","payload":{"type":"reasoning"',
    b'","type":"turn_context"',
    b'","type":"session_meta"',
    b'","type":"token_usage_record"',
)


def _should_skip_tail_line(line: bytes) -> bool:
    """Fast-skip ONLY strictly top-level Codex no-op JSONL lines when window_partial is already True."""
    n = len(line)
    if n < 40 or not line.startswith(b'{"timestamp":"'):
        return False
    if not (
        line[-1] == 125
        or (line[-1] == 10 and (line[-2] == 125 or (n >= 3 and line[-2] == 13 and line[-3] == 125)))
    ):
        return False
    # Exact timestamp value end right after '{"timestamp":"' (typically 20-35 bytes, max 48)
    ts_end = line.find(b'"', 14, 64)
    if ts_end < 0:
        return False
    after_ts = line[ts_end : ts_end + 80]
    return after_ts.startswith(_CODEX_NOOP_TAIL_PREFIXES)


def _parse_tail_file_checked(path, size, *, review=None):
    trace = Trace(review=review)
    fd = os.open(str(path), os.O_RDONLY)
    try:
        if size > WINDOW:
            offset = size - WINDOW
            buf = os.pread(fd, WINDOW, offset)
            nl = buf.find(b"\n")
            if nl >= 0:
                trace.start = offset + nl + 1
                raw = buf[nl + 1 :]
            else:
                trace.start = offset + len(buf)
                raw = b""
        else:
            trace.start = 0
            raw = os.pread(fd, size, 0) if size > 0 else b""
    finally:
        os.close(fd)
    window_partial = size > WINDOW
    partial = window_partial
    had_parse_error = False
    for line in raw.splitlines(keepends=True):
        if window_partial and _should_skip_tail_line(line):
            trace.start += len(line)
            continue
        try:
            trace.feed(json.loads(line))
        except (ValueError, TypeError, OverflowError, RecursionError):
            partial = True
            had_parse_error = True
            if review is not None:
                review.gap()
        finally:
            trace.start += len(line)
    return trace.project(partial), had_parse_error


def _parse_tail_file(path, size):
    proj, _ = _parse_tail_file_checked(path, size)
    return proj


@lru_cache(maxsize=256)
def _tail(path, size, mtime_ns):
    sig = _act_readable_sig(path)
    if sig is None:
        return _parse_tail_file(path, size)
    st_mode = sig[5]
    tkey = (path, size, mtime_ns, st_mode)
    with _TAIL_MEM_LOCK:
        mhit = _TAIL_MEM_CACHE.get(tkey)
    if mhit is not None:
        return mhit
    use_disk = bool(
        sig[4] == size
        and sig[3] == mtime_ns
        and is_path_under_home(path)
    )
    if use_disk:
        cached = cache_get(pathlib.Path.home(), "act_trace", "v2", sig[0], sig)
        if isinstance(cached, dict) and "state" in cached and "events" in cached:
            with _TAIL_MEM_LOCK:
                if len(_TAIL_MEM_CACHE) >= _MAX_TAIL_MEM_CACHE:
                    _TAIL_MEM_CACHE.clear()
                _TAIL_MEM_CACHE[tkey] = cached
            return cached
    proj, had_err = _parse_tail_file_checked(path, size)
    if not had_err:
        with _TAIL_MEM_LOCK:
            if len(_TAIL_MEM_CACHE) >= _MAX_TAIL_MEM_CACHE:
                _TAIL_MEM_CACHE.clear()
            _TAIL_MEM_CACHE[tkey] = proj
        if use_disk:
            cache_put(pathlib.Path.home(), "act_trace", "v2", sig[0], sig, proj)
    return proj


def batch_recent_traces(paths):
    """Batch-load recent traces using ONE parse_cache get_many/put_many round-trip with mode/error guards."""
    results = {}
    uniq_paths = []
    seen_p = set()
    for path in paths:
        if not path or path.suffix != ".jsonl" or path in seen_p:
            continue
        seen_p.add(path)
        uniq_paths.append(path)
    if not uniq_paths:
        return results

    home_real_pref = os.path.realpath(str(pathlib.Path.home())).rstrip(os.sep) + os.sep
    pending = []
    disk_reqs = []
    for path in uniq_paths:
        sig = _act_readable_sig(path)
        if sig is None:
            results[path] = None
            continue
        try:
            if not path.is_file():
                results[path] = None
                continue
        except OSError:
            results[path] = None
            continue
        real_p, _dev_v, _ino_v, mtime_ns, size, st_mode = sig
        tkey = (path, size, mtime_ns, st_mode)
        with _TAIL_MEM_LOCK:
            mhit = _TAIL_MEM_CACHE.get(tkey)
        if mhit is not None:
            results[path] = mhit
            continue
        use_disk = bool(real_p.startswith(home_real_pref))
        pending.append((path, size, mtime_ns, tkey, sig, use_disk))
        if use_disk:
            disk_reqs.append((real_p, sig))

    disk_hits = _act_cache_get_many(disk_reqs) if disk_reqs else {}
    to_parse = []
    for path, size, mtime_ns, tkey, sig, use_disk in pending:
        if use_disk:
            cached = disk_hits.get(sig[0])
            if isinstance(cached, dict) and "state" in cached and "events" in cached:
                results[path] = cached
                with _TAIL_MEM_LOCK:
                    if len(_TAIL_MEM_CACHE) >= _MAX_TAIL_MEM_CACHE:
                        _TAIL_MEM_CACHE.clear()
                    _TAIL_MEM_CACHE[tkey] = cached
                continue
        to_parse.append((path, size, mtime_ns, tkey, sig, use_disk))

    disk_puts = []
    parsed_map = {}
    raw_off_act = os.environ.get("AGENT_LENS_NO_NATIVE", "").strip().lower()
    if len(to_parse) >= 2 and not (raw_off_act and raw_off_act not in ("0", "false", "no")):
        try:
            from . import _native as _nat
            fn_tail = getattr(_nat, "filter_activity_tails_batch", None)
            if callable(fn_tail):
                nat_reqs = [
                    {"id": str(idx), "path": str(item[0]), "size": int(item[1])}
                    for idx, item in enumerate(to_parse)
                ]
                nat_out = fn_tail(nat_reqs, window=WINDOW, home_dir=pathlib.Path.home())
                if isinstance(nat_out, list) and len(nat_out) == len(to_parse):
                    for idx, rec in enumerate(nat_out):
                        if not isinstance(rec, dict) or rec.get("error") or rec.get("fallback"):
                            continue
                        trace = Trace()
                        partial = bool(rec.get("partial"))
                        had_err = bool(rec.get("hadParseError"))
                        if had_err:
                            partial = True
                        for off_val, ev_obj in rec.get("events") or ():
                            trace.start = int(off_val)
                            trace.feed(ev_obj)
                        parsed_map[idx] = (trace.project(partial), had_err)
        except Exception as exc:
            _LOG.debug("filter_activity_tails_batch fallback: %s", exc)

    parsed_list = []
    for idx, (path, size, *_) in enumerate(to_parse):
        if idx in parsed_map:
            parsed_list.append(parsed_map[idx])
        else:
            try:
                parsed_list.append(_parse_tail_file_checked(path, size))
            except OSError:
                parsed_list.append((None, True))

    for (path, size, mtime_ns, tkey, sig, use_disk), (proj, had_err) in zip(to_parse, parsed_list):
        results[path] = proj
        if proj is None or had_err:
            continue
        with _TAIL_MEM_LOCK:
            if len(_TAIL_MEM_CACHE) >= _MAX_TAIL_MEM_CACHE:
                _TAIL_MEM_CACHE.clear()
            _TAIL_MEM_CACHE[tkey] = proj
        if use_disk:
            disk_puts.append((sig[0], sig, proj))
    if disk_puts:
        _act_cache_put_many(disk_puts)
    return results


def recent_trace(path):
    if path and path.suffix == ".jsonl":
        try:
            stat = path.stat()
            if path.is_file():
                sig = _act_readable_sig(path)
                if sig is None:
                    return None
                return _tail(path, stat.st_size, stat.st_mtime_ns)
        except OSError:
            return None
    return None


def signals(activity):
    if not activity:
        return {}
    counts = Counter(activity["counts"])
    category = (activity["latestFailure"] or {}).get("result", "none")
    return {
        "activity": activity,
        "anomalyCount": activity["failures"],
        "anomalySeverity": "warn" if activity["failures"] else "none",
        "issueCategory": "error" if category == "request_failed" else category,
        "issueCounts": {key: counts[key] for key in ("error", "timeout", "permission", "benign")},
    }


def recent_sessions(store, limit=60):
    from .external_sessions import scan_external_session_summaries
    from .session_archive import lookup

    cache_key = (id(store), int(limit))
    now = time.monotonic()
    with _RECENT_SESSIONS_LOCK:
        hit = _RECENT_SESSIONS_CACHE.get(cache_key)
        if hit is not None and (now - hit[0]) < _RECENT_SESSIONS_TTL:
            return {"scannedAt": hit[1]["scannedAt"], "sessions": list(hit[1]["sessions"])}
        ev = _RECENT_SESSIONS_INFLIGHT.get(cache_key)
        if ev is None:
            ev = threading.Event()
            _RECENT_SESSIONS_INFLIGHT[cache_key] = ev
            is_owner = True
        else:
            is_owner = False

    if not is_owner:
        ev.wait(timeout=5.0)
        with _RECENT_SESSIONS_LOCK:
            hit = _RECENT_SESSIONS_CACHE.get(cache_key)
            if hit is not None and (time.monotonic() - hit[0]) < _RECENT_SESSIONS_TTL:
                return {"scannedAt": hit[1]["scannedAt"], "sessions": list(hit[1]["sessions"])}

    try:
        pre_disc_sig, pre_had_err = _recent_discovery_sig(store)
        native_err: list[bool] = []
        ext_diag: dict = {"_errors_only": True}
        native = store._build_session_index([], _had_err_out=native_err)[2]
        ext_paths: dict[str, pathlib.Path] = {}
        external = scan_external_session_summaries(
            store.home_dir, [], limit=limit, activity=False, diagnostics=ext_diag, _out_paths=ext_paths
        )
        scan_had_err = bool(pre_had_err or native_err or _has_fatal_ext_diag(ext_diag))
        rows = sorted([*native, *external], key=lambda s: s["lastModifiedIso"], reverse=True)
        top_rows = rows[:limit]
        if not scan_had_err:
            post_disc_sig, post_had_err = _recent_discovery_sig(store)
            if not post_had_err and post_disc_sig == pre_disc_sig:
                top_ids = {row["id"] for row in top_rows}
                with _RECENT_SESSIONS_LOCK:
                    if len(_RECENT_IDS_CACHE) > 32:
                        _RECENT_IDS_CACHE.clear()
                    _RECENT_IDS_CACHE[cache_key] = (time.monotonic(), post_disc_sig, top_ids)
                try:
                    cdir_rs = store.home_dir / ".agent-lens"
                    if not cdir_rs.is_symlink() and cdir_rs.is_dir():
                        disk_key_rs = f"{os.path.realpath(str(store.home_dir))}|{int(limit)}"
                        cache_put(store.home_dir, "act_recent_ids_v1", "v1", disk_key_rs, post_disc_sig, sorted(top_ids))
                except OSError as exc:
                    _LOG.debug("Skipping act_recent_ids_v1 write from recent_sessions: %s", exc)
        try:
            archive = lookup(store.home_dir, [s["id"] for s in top_rows])
        except (sqlite3.Error, OSError):
            archive = {}

        home_resolved = store.home_dir.resolve()
        trace_paths: list[pathlib.Path] = []
        row_trace_path: dict[int, pathlib.Path] = {}
        for idx_r, row in enumerate(top_rows):
            if row["sourceApp"] in ("codex", "claude", "pi"):
                ep = ext_paths.get(row["id"])
                if ep is not None:
                    try:
                        if ep.resolve().is_relative_to(home_resolved):
                            row_trace_path[idx_r] = ep
                            trace_paths.append(ep)
                    except OSError:
                        continue
            else:
                root = store._find_brain_dir(row["id"], row["sourceApp"])
                if root:
                    tp = root / ".system_generated/logs/transcript.jsonl"
                    row_trace_path[idx_r] = tp
                    trace_paths.append(tp)

        traces_by_path = batch_recent_traces(trace_paths)
        items = []
        for idx_r, row in enumerate(top_rows):
            tp = row_trace_path.get(idx_r)
            activity = traces_by_path.get(tp) if tp is not None else row.get("activity")
            last = (activity or {}).get("latest") or {}
            updated = max(row["lastModifiedIso"], last.get("end") or last.get("at") or "")
            archived = archive.get(row["id"].lower())
            items.append(
                {
                    "id": row["id"],
                    "archivedAt": archived["updated"] if archived else None,
                    "sourceApp": row["sourceApp"],
                    "lastModifiedIso": updated,
                    "title": scrub_sensitive_text(row["title"]),
                    "workspaceLabel": scrub_sensitive_text(row["workspaceLabel"].removeprefix("External · ")),
                    "activity": activity,
                }
            )
        items.sort(key=lambda item: item["lastModifiedIso"], reverse=True)
        payload = {"scannedAt": ts_to_iso(time.time()), "sessions": items}
        if not scan_had_err:
            with _RECENT_SESSIONS_LOCK:
                if len(_RECENT_SESSIONS_CACHE) > 32:
                    _RECENT_SESSIONS_CACHE.clear()
                _RECENT_SESSIONS_CACHE[cache_key] = (time.monotonic(), payload)
        return {"scannedAt": payload["scannedAt"], "sessions": list(payload["sessions"])}
    finally:
        if is_owner:
            with _RECENT_SESSIONS_LOCK:
                done_ev = _RECENT_SESSIONS_INFLIGHT.pop(cache_key, None)
            if done_ev is not None:
                done_ev.set()


_DEFAULT_RECENT_SESSIONS = recent_sessions


def _dir_stat_sig(path_str: str) -> tuple[int, int, int]:
    try:
        st = os.stat(path_str)
        return (int(st.st_mtime_ns), int(st.st_size), int(st.st_mode))
    except FileNotFoundError:
        return (0, 0, 0)
    except OSError:
        return (-1, -1, -1)


_CUR_EUID = os.geteuid() if hasattr(os, "geteuid") else -1
_NON_FATAL_EXT_DIAG = frozenset({
    "codex_workspace_unverified",
    "claude_workspace_unverified",
    "pi_workspace_unverified",
    "codex_unindexed_rollouts",
})


def _has_fatal_ext_diag(ext_diag: dict) -> bool:
    return any(code not in _NON_FATAL_EXT_DIAG for code in (ext_diag.get("errors") or ()))


def _is_readable_stat(path_str: str, mode: int, uid: int, *, is_dir: bool = False) -> bool:
    need = 0o500 if is_dir else 0o400
    if _CUR_EUID > 0 and uid == _CUR_EUID:
        return (mode & need) == need
    return os.access(path_str, (os.R_OK | os.X_OK) if is_dir else os.R_OK)


def _recent_discovery_sig(store) -> tuple:
    """Fast stat signature covering Gemini DBs/brains + Codex + Claude/Pi dirs & `.jsonl` files."""
    from .session_archive import _find_codex_state_db

    home = store.home_dir
    db_sigs = store._db_wal_sigs()
    sig_parts: list = [db_sigs]
    had_err = any(v == -1 for row_s in db_sigs for v in row_s)
    for sub in ("antigravity", "antigravity-cli", "antigravity-ide"):
        db_p = str(store.gemini_dir / sub / "conversation_summaries.db")
        try:
            dst = os.stat(db_p)
            sig_parts.append((int(dst.st_mtime_ns), int(dst.st_size), int(dst.st_mode)))
            if not _is_readable_stat(db_p, int(dst.st_mode), int(dst.st_uid), is_dir=False):
                had_err = True
        except FileNotFoundError:
            sig_parts.append((0, 0, 0))
        except OSError:
            had_err = True
            sig_parts.append((-1, -1, -1))
        br_p = str(store.gemini_dir / sub / "brain")
        try:
            bst = os.stat(br_p)
            sig_parts.append((int(bst.st_mtime_ns), int(bst.st_size), int(bst.st_mode)))
            if not _is_readable_stat(br_p, int(bst.st_mode), int(bst.st_uid), is_dir=True):
                had_err = True
        except FileNotFoundError:
            sig_parts.append((0, 0, 0))
        except OSError:
            had_err = True
            sig_parts.append((-1, -1, -1))
    codex_dir = home / ".codex"
    sig_parts.append(_dir_stat_sig(str(codex_dir)))
    if sig_parts[-1][0] == -1:
        had_err = True
    codex_db = _find_codex_state_db(codex_dir)
    codex_files: list[str] = [str(codex_dir / "session_index.jsonl")]
    if codex_db is not None:
        codex_files.append(str(codex_db))
        codex_files.append(str(codex_db) + "-wal")
    else:
        codex_files.append(str(codex_dir / "state_5.sqlite"))
        codex_files.append(str(codex_dir / "state_5.sqlite-wal"))
    for fp in codex_files:
        try:
            fst = os.stat(fp)
            sig_parts.append((fp, int(fst.st_mtime_ns), int(fst.st_size), int(fst.st_mode)))
            if not _is_readable_stat(fp, int(fst.st_mode), int(fst.st_uid), is_dir=False):
                had_err = True
        except FileNotFoundError:
            sig_parts.append((fp, 0, 0, 0))
        except OSError:
            had_err = True
            sig_parts.append((fp, -1, -1, -1))
    for root_rel in (".claude/projects", ".pi/agent/sessions"):
        root_str = str(home / root_rel)
        root_sig = _dir_stat_sig(root_str)
        if root_sig[0] == -1:
            had_err = True
        sub_sigs: list = []
        if root_sig[0] > 0:
            try:
                with os.scandir(root_str) as it:
                    for ent in it:
                        try:
                            if ent.is_dir(follow_symlinks=True):
                                st_e = ent.stat()
                                if not _is_readable_stat(ent.path, int(st_e.st_mode), int(st_e.st_uid), is_dir=True):
                                    had_err = True
                                f_sigs: list = []
                                with os.scandir(ent.path) as f_it:
                                    for f_ent in f_it:
                                        if not f_ent.name.endswith(".jsonl"):
                                            continue
                                        try:
                                            fst = f_ent.stat()
                                            if not _is_readable_stat(f_ent.path, int(fst.st_mode), int(fst.st_uid), is_dir=False):
                                                had_err = True
                                            f_sigs.append((f_ent.name, int(fst.st_mtime_ns), int(fst.st_size), int(fst.st_mode)))
                                        except OSError:
                                            had_err = True
                                            f_sigs.append((f_ent.name, -1, -1, -1))
                                f_sigs.sort()
                                sub_sigs.append((ent.name, int(st_e.st_mtime_ns), int(st_e.st_size), int(st_e.st_mode), tuple(f_sigs)))
                        except OSError:
                            had_err = True
                            sub_sigs.append((ent.name, -1, -1, -1, ()))
            except OSError:
                had_err = True
                sub_sigs.append(("__err__", -1, -1, -1, ()))
            sub_sigs.sort()
        sig_parts.append((root_sig, tuple(sub_sigs)))
    return tuple(sig_parts), had_err


def _recent_session_ids_light(store, limit=60):
    """Exact same top-limit session IDs as `recent_sessions`, without reading 60 trace tails."""
    cache_key = (id(store), int(limit))
    now = time.monotonic()
    disc_sig, had_err = _recent_discovery_sig(store)
    with _RECENT_SESSIONS_LOCK:
        id_hit = _RECENT_IDS_CACHE.get(cache_key)
        if id_hit is not None and (now - id_hit[0]) < _RECENT_SESSIONS_TTL and id_hit[1] == disc_sig:
            return id_hit[2]
    home = store.home_dir
    try:
        home_real = os.path.realpath(str(home))
        cdir = home / ".agent-lens"
        can_disk = (not had_err) and (not cdir.is_symlink()) and cdir.is_dir()
    except OSError:
        home_real = str(home)
        can_disk = False
    disk_key = f"{home_real}|{int(limit)}"
    if can_disk:
        disk_ids = cache_get(home, "act_recent_ids_v1", "v1", disk_key, disc_sig)
        if isinstance(disk_ids, list):
            ids_set = {str(x) for x in disk_ids if isinstance(x, str)}
            with _RECENT_SESSIONS_LOCK:
                if len(_RECENT_IDS_CACHE) > 32:
                    _RECENT_IDS_CACHE.clear()
                _RECENT_IDS_CACHE[cache_key] = (time.monotonic(), disc_sig, ids_set)
            return ids_set
    from .external_sessions import scan_external_session_summaries
    native_err: list[bool] = []
    ext_diag: dict = {"_errors_only": True}
    native = store._build_session_index([], _had_err_out=native_err)[2]
    external = scan_external_session_summaries(
        store.home_dir, [], limit=limit, activity=False, diagnostics=ext_diag
    )
    if native_err or _has_fatal_ext_diag(ext_diag):
        had_err = True
    rows = sorted([*native, *external], key=lambda s: s["lastModifiedIso"], reverse=True)
    ids = {row["id"] for row in rows[:limit]}
    if not had_err:
        post_disc_sig, post_had_err = _recent_discovery_sig(store)
        if not post_had_err and post_disc_sig == disc_sig:
            with _RECENT_SESSIONS_LOCK:
                if len(_RECENT_IDS_CACHE) > 32:
                    _RECENT_IDS_CACHE.clear()
                _RECENT_IDS_CACHE[cache_key] = (time.monotonic(), post_disc_sig, ids)
            if can_disk:
                cache_put(home, "act_recent_ids_v1", "v1", disk_key, post_disc_sig, sorted(ids))
    return ids


def _recent_source(store, sid: str):
    """Resolve a recent human session by discovery ID, never by a client-supplied path."""
    from .session_archive import _find_codex_recent_source_fast, _find_native_source

    if not sid:
        return None
    if recent_sessions is _DEFAULT_RECENT_SESSIONS:
        try:
            source = (
                _find_codex_recent_source_fast(store.home_dir, sid)
                if sid.startswith("codex:")
                else _find_native_source(store.home_dir, sid)
            )
        except (sqlite3.Error, OSError, ValueError, RuntimeError):
            return None
        if (
            not source
            or source.system
            or source.inline
            or source.path.suffix != ".jsonl"
            or not source.path.resolve().is_relative_to(store.home_dir.resolve())
        ):
            return None
        now_m = time.monotonic()
        known_recent = False
        with _RECENT_SESSIONS_LOCK:
            rs_hit = _RECENT_SESSIONS_CACHE.get((id(store), 60))
            if rs_hit is not None and (now_m - rs_hit[0]) < _RECENT_SESSIONS_TTL:
                known_recent = any(row["id"] == sid for row in rs_hit[1]["sessions"])
            if not known_recent:
                id_hit = _RECENT_IDS_CACHE.get((id(store), 60))
                if id_hit is not None and (now_m - id_hit[0]) < _RECENT_SESSIONS_TTL and sid in id_hit[2]:
                    known_recent = True
        if not known_recent and sid not in _recent_session_ids_light(store):
            return None
    else:
        if not any(row["id"] == sid for row in recent_sessions(store)["sessions"]):
            return None
        try:
            source = _find_native_source(store.home_dir, sid)
        except (sqlite3.Error, OSError, ValueError, RuntimeError):
            return None
        if (
            not source
            or source.system
            or source.inline
            or source.path.suffix != ".jsonl"
            or not source.path.resolve().is_relative_to(store.home_dir.resolve())
        ):
            return None
    return source


def recent_exchange(store, sid: str):
    from .session_archive import read_messages

    source = _recent_source(store, sid)
    if not source:
        return None
    try:
        messages, automated, malformed = read_messages(source)
    except (sqlite3.Error, OSError, ValueError, RuntimeError):
        return None
    if automated:
        return None
    question = next((m for m in reversed(messages) if m[1] == "user"), None)
    if not question:
        return None
    answer = next((m for m in reversed(messages) if m[0] == question[0] and m[1] == "assistant"), None)

    def excerpt(message):
        if not message:
            return None
        body = message[2].strip()
        if message[1] == "user" and body.startswith(("# Files mentioned", "## Referenced chats")):
            body = body.partition("## My request:")[2].strip() or body
        return body[:360] + ("…" if len(body) > 360 else "")

    return {
        "turn": question[0],
        "question": excerpt(question),
        "answer": excerpt(answer),
        "partial": bool(malformed),
    }
