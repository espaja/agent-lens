"""Private reading layouts and full conversation navigation. No inference or archive writes."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import sys
import threading
import time
from typing import Any, Optional

from . import recent_work as recent
from .parse_cache import cache_get, cache_put
from .recent_work import (
    _can_cache_projection_result as _can_cache_overview_result,
    _clone_projection_result as _clone_overview_result,
    _clone_value,
    _collect_watch_entries,
    _fixed_watch_paths,
    _pack_other_entries,
    _path_stat_tuple,
    _verify_watch_paths,
)

_LOG = logging.getLogger(__name__)

_SA_LOADED = False
_DEFAULT_SOURCES: Any = None
_OVERVIEW_CACHE_LOCK = threading.Lock()
_OVERVIEW_MEM_CACHE: dict[str, dict] = {}
_MAX_OVERVIEW_MEM_CACHE = 8


_SA_EXPORTS = (
    "_find_native_source",
    "_subprocess_exc_types",
    "archive_path",
    "linked_matters",
    "read_messages",
    "sources",
)


def _ensure_session_archive() -> None:
    global _SA_LOADED, _DEFAULT_SOURCES
    g = globals()
    if _SA_LOADED and all(k in g for k in _SA_EXPORTS):
        return
    from . import session_archive as _sa
    for name in _SA_EXPORTS:
        if name not in g:
            g[name] = getattr(_sa, name)
    if _DEFAULT_SOURCES is None:
        _DEFAULT_SOURCES = _sa.sources
    _SA_LOADED = True


def __getattr__(name: str) -> Any:
    if name in _SA_EXPORTS or name == "_DEFAULT_SOURCES":
        _ensure_session_archive()
        return globals()[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def checked_plan(home):
    import hashlib
    path = recent.plan_path(home)
    if not path.is_file() or path.is_symlink() or path.stat().st_size > 3_000_000:
        raise ValueError("No readable plan")
    raw = path.read_bytes()
    plan = json.loads(raw)
    recent.validate(plan)
    return plan, hashlib.sha256(raw).hexdigest()


def overview(home: Path):
    """Keep local layouts separate. A failed layout never takes the facts down with it."""
    home = Path(home)
    can_use_cache = recent._is_default_archive_hooks()
    plan_file = recent.plan_path(home)
    layout_file = plan_file.with_name("recent-work.a2ui.json")
    now = time.time()
    rolling = recent._week_start(now)
    has_plan = plan_file.exists()
    plan_is_symlink = plan_file.is_symlink()
    layout_is_symlink = layout_file.is_symlink()
    plan_stat = _path_stat_tuple(str(plan_file), is_dir=False) if has_plan else (0, 0, 0, 0, 0)
    layout_stat = _path_stat_tuple(str(layout_file), is_dir=False) if layout_file.exists() else (0, 0, 0, 0, 0)
    home_key = os.path.realpath(str(home))
    header_sig = (rolling, plan_stat, layout_stat, int(plan_is_symlink), int(layout_is_symlink))

    if can_use_cache and not plan_is_symlink:
        with _OVERVIEW_CACHE_LOCK:
            mem_entry = _OVERVIEW_MEM_CACHE.get(home_key)
        if (
            mem_entry is not None
            and mem_entry["header_sig"] == header_sig
            and mem_entry["end"] <= now
            and (mem_entry["valid_until"] is None or now < mem_entry["valid_until"])
            and _verify_watch_paths(
                mem_entry["dir_entries"],
                mem_entry["file_entries"],
                mem_entry.get("other_entries") or (),
                home=home,
                other_groups=mem_entry.get("other_groups"),
                _plan_cache=mem_entry,
            )
        ):
            return _clone_overview_result(mem_entry["payload"], now, pinned=has_plan)

        disk_entry = cache_get(home, "recent_work_proj_v1", "v3", home_key, header_sig)
        if isinstance(disk_entry, dict):
            try:
                end_v = float(disk_entry["end"])
                valid_until = disk_entry.get("valid_until")
                dir_entries = disk_entry["dir_entries"]
                file_entries = disk_entry["file_entries"]
                other_groups = disk_entry.get("other_groups")
                other_entries = () if other_groups is not None else (disk_entry.get("other_entries") or ())
                payload_d = disk_entry["payload"]
                if (
                    end_v <= now
                    and (valid_until is None or now < float(valid_until))
                    and isinstance(payload_d, dict)
                    and isinstance(dir_entries, list)
                    and isinstance(file_entries, list)
                    and _can_cache_overview_result(payload_d)
                ):
                    new_mem = {
                        "header_sig": header_sig,
                        "end": end_v,
                        "valid_until": float(valid_until) if valid_until is not None else None,
                        "dir_entries": dir_entries,
                        "file_entries": file_entries,
                        "other_entries": other_entries,
                        "other_groups": other_groups,
                        "payload": payload_d,
                    }
                    if _verify_watch_paths(
                        dir_entries,
                        file_entries,
                        other_entries,
                        home=home,
                        other_groups=other_groups,
                        _plan_cache=new_mem if "lens_data._native" in sys.modules else None,
                    ):
                        with _OVERVIEW_CACHE_LOCK:
                            if len(_OVERVIEW_MEM_CACHE) >= _MAX_OVERVIEW_MEM_CACHE:
                                _OVERVIEW_MEM_CACHE.clear()
                            _OVERVIEW_MEM_CACHE[home_key] = new_mem
                        return _clone_overview_result(payload_d, now, pinned=has_plan)
            except (KeyError, IndexError, TypeError, ValueError) as exc:
                _LOG.debug("Ignoring malformed recent_work_proj_v1 cache entry: %s", exc)

    # Snapshot fixed DB/root watch paths BEFORE reading any sources (prevents TOCTOU races)
    pre_fixed_dirs: dict[str, tuple[int, int, int, int, int]] = {}
    pre_fixed_files: dict[str, tuple[int, int, int, int, int]] = {}
    if can_use_cache:
        f_dirs, f_files = _fixed_watch_paths(home)
        for p in f_dirs:
            pre_fixed_dirs[p] = _path_stat_tuple(p, is_dir=True)
        for p in f_files:
            pre_fixed_files[p] = _path_stat_tuple(p, is_dir=False)

    watch_meta: dict = {}
    if not has_plan:
        result = recent.project(home, now=now, _watch_out=watch_meta if can_use_cache else None)
    else:
        plan, revision = checked_plan(home)
        result = recent.project(home, plan, now=now, _watch_out=watch_meta if can_use_cache else None)
        result["revision"] = revision
        try:
            if layout_file.exists():
                if layout_file.is_symlink() or not layout_file.is_file() or layout_file.stat().st_size > 512_000:
                    raise ValueError("Invalid layout file")
                wire = json.loads(layout_file.read_bytes(), parse_constant=lambda _: None)
                if (not isinstance(wire, dict) or wire.get("revision") != revision
                        or not isinstance(wire.get("messages"), list) or len(wire["messages"]) > 600):
                    raise ValueError("Layout does not match this revision")
                # The renderer additionally validates each tree against the local catalog
                # and the exact data paths. No wire message is executed on the server.
                result["layouts"] = wire["messages"]
        except (OSError, ValueError, RecursionError, UnicodeError):
            result["layoutUnavailable"] = True

    if can_use_cache and _can_cache_overview_result(result) and not watch_meta.get("had_discovery_error"):
        dir_entries, file_entries, other_entries, had_watch_err = _collect_watch_entries(home, watch_meta)
        # Verify nothing mutated between pre-read discovery snapshot and post-read watch registration (TOCTOU guard)
        stable_snapshot = not had_watch_err
        if stable_snapshot:
            cur_plan_stat = _path_stat_tuple(str(plan_file), is_dir=False) if plan_file.exists() else (0, 0, 0, 0, 0)
            cur_layout_stat = _path_stat_tuple(str(layout_file), is_dir=False) if layout_file.exists() else (0, 0, 0, 0, 0)
            if (
                cur_plan_stat != plan_stat
                or cur_layout_stat != layout_stat
                or plan_file.is_symlink() != plan_is_symlink
                or layout_file.is_symlink() != layout_is_symlink
            ):
                stable_snapshot = False
        if stable_snapshot:
            post_dir_map = {e[0]: e[1:] for e in dir_entries}
            for p, exp in pre_fixed_dirs.items():
                if post_dir_map.get(p) != exp:
                    stable_snapshot = False
                    break
        if stable_snapshot:
            post_file_full_map = {e[0]: e[1:] for e in file_entries}
            for p, exp in pre_fixed_files.items():
                if post_file_full_map.get(p) != exp:
                    stable_snapshot = False
                    break
        if stable_snapshot:
            pre_fstats = watch_meta.get("pre_file_stats") or {}
            if pre_fstats:
                post_3_map = {e[0]: (e[1], e[2], e[3]) for e in file_entries}
                for e in other_entries:
                    post_3_map[e[0]] = (e[1], e[2], e[3])
                for p, exp3 in pre_fstats.items():
                    if post_3_map.get(p) != exp3:
                        stable_snapshot = False
                        break
        if stable_snapshot:
            end_v = float(result["end"])
            valid_until = watch_meta.get("valid_until")
            snap_payload = _clone_overview_result(result, now, pinned=has_plan)
            other_groups = _pack_other_entries(other_entries)
            with _OVERVIEW_CACHE_LOCK:
                if len(_OVERVIEW_MEM_CACHE) >= _MAX_OVERVIEW_MEM_CACHE:
                    _OVERVIEW_MEM_CACHE.clear()
                _OVERVIEW_MEM_CACHE[home_key] = {
                    "header_sig": header_sig,
                    "end": end_v,
                    "valid_until": valid_until,
                    "dir_entries": dir_entries,
                    "file_entries": file_entries,
                    "other_entries": other_entries,
                    "other_groups": None,
                    "payload": snap_payload,
                }
            cache_put(
                home,
                "recent_work_proj_v1",
                "v3",
                home_key,
                header_sig,
                {
                    "end": end_v,
                    "valid_until": valid_until,
                    "dir_entries": [list(e) for e in dir_entries],
                    "file_entries": [list(e) for e in file_entries],
                    "other_groups": other_groups,
                    "payload": snap_payload,
                },
            )
    return result


def conversation(home: Path, *, revision: str, token: str, sid: str, turn: int):
    """Reopen only a cited local session. Resolve its file through native discovery.

    The citation must still identify the exact visible question/reply in the pinned
    time window, even when paging through other turns in the same conversation.
    """
    import sqlite3
    from .schema import parse_iso_timestamp, scrub_sensitive_text
    _ensure_session_archive()
    plan, current = checked_plan(home)
    if revision != current or not (0 < turn <= 2**31 - 1):
        raise ValueError("Invalid reading or turn")
    ref = plan["refs"].get(token)
    if not ref or not sid or sid != ref["sid"] or not ref.get("fingerprint"):
        raise ValueError("Unrecognized reference")
    cand_sources = (
        [s] if (sources is _DEFAULT_SOURCES and (s := _find_native_source(home, sid)) is not None) else (
            [] if sources is _DEFAULT_SOURCES else sources(home)
        )
    )
    for source in cand_sources:
        if source.system or source.id != sid:
            continue
        try:
            rows, auto, malformed = read_messages(source)
        except (ValueError, OSError, UnicodeError, *_subprocess_exc_types()):
            continue
        if auto:
            continue
        anchor = next((r for r in recent._turns(rows, plan["start"], plan["end"])
                       if r[0] == ref["turn"]), None)
        if (not anchor or anchor[1] != ref["timestamp"] or recent._fingerprint(*anchor) != ref["fingerprint"]
                or not any(recent._excerpt(s) for s in anchor[2:])):
            raise ValueError("Source changed")
        pages = [dict(turn=index, role=role, body=body, stamp=stamp)
                 for index, role, body, stamp in rows if turn <= index < turn + 20]
        if not pages or pages[0]["turn"] != turn:
            raise ValueError("Missing turn")
        title = source.title or next((body for _, role, body, _ in rows if role == "user"), "")
        item = dict(id=sid, app=source.app, title=scrub_sensitive_text(" ".join(title.split())[:160]),
                    turns=max(r[0] for r in rows), partial=int(bool(source.inline) and source.app != "T3 Code"),
                    summaries=int(source.app == "Trae CN"), system=0,
                    updated=max((parse_iso_timestamp(r[3]) or 0 for r in rows), default=0))
        try:
            links = linked_matters(home, sid)
        except (OSError, ValueError, sqlite3.Error):
            links = []
        context = [dict(title=m["title"], change=e["text"], item=m["id"])
                   for group in plan["projects"] for m in group["items"]
                   for e in m["events"] if token in e["refs"]]
        return dict(ready=True, item=item, messages=pages, first=turn, anchor=ref["turn"],
                    context=context, links=links, malformed=malformed)
    raise ValueError("Source unavailable")
