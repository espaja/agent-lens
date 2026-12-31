"""Small projections of a single conversation's visible text and existing usage index."""

from __future__ import annotations

from contextlib import closing
import hashlib
from itertools import groupby
import json
import logging
import math
from pathlib import Path
import sqlite3
from typing import Iterable, Optional

from .schema import parse_iso_timestamp, scrub_sensitive_text

_LOG = logging.getLogger(__name__)


def _milliseconds(stamp: str) -> Optional[int]:
    ts = parse_iso_timestamp(stamp)
    # The transcript uses Date.parse, which truncates sub-millisecond digits.
    # Round to the parser's microsecond precision first to avoid float drift.
    return round(ts * 1_000_000) // 1000 if ts is not None and 0 < ts < 10**10 else None


def review_turns(messages: Iterable[tuple]) -> list[dict]:
    """Bind each recap to the complete visible exchange, including progress and corrections."""
    turns: list[dict] = []
    preceding = b""
    for index, entries in groupby(messages, key=lambda m: m[0]):
        row = {"turn": index, "role": "assistant", "stamp": "", "prompt": "", "replies": []}
        digest = hashlib.sha256()
        for _, role, body, stamp in entries:
            record = json.dumps([role, body, stamp], ensure_ascii=False).encode("utf-8")
            digest.update(record)
            if role == "assistant":
                row["replies"].append(_milliseconds(stamp))
            else:
                # A new reply can invalidate the answer without changing the request.
                row["inputRevision"] = hashlib.sha256(preceding + record).hexdigest()
                # The input prefix is used only to verify a run or original turn.
                row.update(role=role, stamp=stamp, at=_milliseconds(stamp), prompt=body.strip()[:1201])
        # Short follow-ups can refer to the preceding turn. Bind only that turn,
        # without invalidating all earlier work when new messages arrive.
        current = digest.digest()
        row["revision"] = hashlib.sha256(preceding + current).hexdigest()
        preceding = current
        turns.append(row)
    return turns


_AGENTS = {
    "Antigravity": "antigravity", "Antigravity CLI": "antigravity",
    "Codex": "codex", "Claude": "claude", "Pi": "pi",
}


def indexed_usage(home: Path, data_home: Optional[Path], item: dict) -> Optional[dict]:
    """Read one agent/session only. Never create, update or rescan the usage index here."""
    from .session_archive import read_native
    from .usage_stats import compute_cost_usd, load_pricing_config, resolve_agent_lens_home, resolve_model_pricing

    agent = _AGENTS.get(item["app"])
    if not agent:
        return None
    sid = item["id"].removeprefix(agent + ":")
    if not sid or ":" in sid:
        return None
    try:
        path = resolve_agent_lens_home(data_home) / "usage_cache_v1.sqlite"
        if not path.is_file() or path.is_symlink():
            return None
        pricing = load_pricing_config(home)
        prices = {}
        intervals = {}
        seen = set()
        input_tokens = output = cached = written = unpriced = estimated = 0
        first = last = 0
        cost = 0.0
        with closing(read_native(path)) as db:
            # Equalities let SQLite merge two ordered session-index scans.
            # IN with ORDER BY can scan every request for the whole agent.
            query = """SELECT dedup_key, ts_ms, model, input_tokens, output_tokens,
                              cache_read_tokens, cache_write_tokens, provider_cost_usd, id
                       FROM usage_events WHERE session_id=? AND agent=?"""
            rows = db.execute(query + " UNION ALL " + query + " ORDER BY ts_ms, id",
                              (sid, agent, agent + ":" + sid, agent))
            for key, ts, model, fresh, out, read, write, provider, _ in rows:
                tokens = fresh + out + read + write
                if key in seen or tokens <= 0:
                    continue
                seen.add(key)
                if 0 < ts < 10**13:
                    first = first or ts
                    last = ts
                # Quarter-hour boundaries also align to modern half-hour and
                # quarter-hour time zones. The browser assigns local dates.
                start_ms = ts - ts % 900_000
                period = intervals.get(start_ms)
                if period is None:
                    period = {"at": start_ms, "samples": 0, "tokens": 0, "unpriced": 0, "costUsd": 0.0}
                    intervals[start_ms] = period
                period["samples"] += 1
                period["tokens"] += tokens
                input_tokens += fresh
                output += out
                cached += read
                written += write
                if model not in prices:
                    prices[model] = resolve_model_pricing(model, pricing["customModels"])
                rates, kind = prices[model]
                if not (provider and provider > 0):
                    if kind == "unknown":
                        unpriced += tokens
                        period["unpriced"] += tokens
                        continue
                    estimated += tokens
                amount = compute_cost_usd(fresh, out, read, write, rates, provider)
                cost += amount
                period["costUsd"] += amount
        total = input_tokens + output + cached + written
        if not total or not math.isfinite(cost):
            return None
        return {
            "tokens": total, "input": input_tokens, "output": output,
            "cacheRead": cached, "cacheWrite": written,
            "samples": len(seen), "firstMs": first or None, "lastMs": last or None,
            "intervals": [{**v, "costUsd": round(v["costUsd"], 8)} for v in intervals.values()],
            "models": [scrub_sensitive_text(m[:96]) for m in prices if m][:8],
            "estimated": bool(estimated), "unpriced": unpriced,
            "costUsd": round(cost, 8) if total > unpriced else None,
            "currency": pricing["currency"], "exchangeRates": pricing["exchangeRates"],
        }
    except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError) as exc:
        # An unavailable or incompatible secondary index must not hide the conversation.
        _LOG.debug("Session usage unavailable (%s)", type(exc).__name__)
        return None


def skill_descriptions(home: Path, run: dict) -> dict[str, str]:
    """Return short, unambiguous catalog descriptions for observed names only."""
    names = {row["name"] for row in run.get("runUsage") or () if row.get("kind") == "skill" and row.get("name")}
    names.update(skill["name"] for turn in run.get("turns") or ()
                 for skill in turn.get("triggeredSkills") or () if skill.get("name"))
    if not names:
        return {}
    from .config_scanner import direct_config_path
    from .skill_manager import _codex_skill_catalog, _parse_skill_metadata

    found: dict[str, set[str]] = {}
    wanted = {n.casefold(): n for n in names if isinstance(n, str) and 0 < len(n) <= 160}

    def remember(name, desc):
        key = wanted.get(name.casefold())
        if key and desc and desc != "On-demand workflow and script skill package":
            found.setdefault(key, set()).add(scrub_sensitive_text(" ".join(desc.split())[:160]))

    # None of the paths in an old log are opened. The current local catalog
    # supplies descriptions, never the evidence that a skill was used.
    for folder in (".codex/skills", ".agents/skills", ".claude/skills",
                   ".gemini/antigravity/skills", ".pi/agent/skills"):
        root = home / folder
        if not direct_config_path(root, home):
            continue
        try:
            entries = [p for p in root.iterdir() if p.name.casefold() in wanted and not p.name.startswith(".")]
        except OSError:
            continue
        for directory in entries:
            entry = directory / "SKILL.md"
            if not direct_config_path(entry, home) or not entry.is_file():
                continue
            try:
                with entry.open(encoding="utf-8", errors="replace") as stream:
                    _, _, desc = _parse_skill_metadata(stream.read(8192), directory.name)
                remember(directory.name, desc)
            except OSError:
                continue
    if run.get("sourceApp") == "codex":
        try:
            for entry in _codex_skill_catalog(home):
                remember(entry["name"], entry["description"])
        except (OSError, ValueError) as exc:
            _LOG.debug("Optional Codex skill descriptions unavailable (%s)", type(exc).__name__)
    return {name: next(iter(values)) for name, values in found.items() if len(values) == 1}
