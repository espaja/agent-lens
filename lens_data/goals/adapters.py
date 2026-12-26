"""Read-only native Agent handoff prompt adapters and preference storage.

Generates prompts across 5 agents (`antigravity`, `claude`, `codex`, `pi`, `generic`)
and 3 tiers (`minimal`, `standard`, `guarded`) plus an `inlinePrompt` fallback for
sandboxed/remote agents that cannot read host XDG paths directly.
"""

from __future__ import annotations

import pathlib
from contextlib import closing
from typing import Any, Dict, List, Mapping, Optional, Tuple

from ..errors import LensApiError
from ..schema import scrub_sensitive_text
from .db import open_goals_db, open_goals_db_ro, utc_now_iso

VALID_GOAL_AGENTS: Tuple[str, ...] = ("antigravity", "claude", "codex", "pi", "generic")
VALID_GOAL_TIERS: Tuple[str, ...] = ("minimal", "standard", "guarded")
DEFAULT_GOAL_AGENT = "antigravity"
DEFAULT_GOAL_TIER = "minimal"

_AGENT_COMMANDS: Dict[str, str] = {
    "antigravity": "agy",
    "claude": "claude",
    "codex": "codex",
    "pi": "pi",
    "generic": "",
}


def get_goal_prefs(
    *,
    agent_lens_home: Optional[pathlib.Path] = None,
) -> Tuple[str, str]:
    """Read preferred agent & tier from goals.db without creating any files if absent."""
    ro = open_goals_db_ro(agent_lens_home)
    if ro is None:
        return DEFAULT_GOAL_AGENT, DEFAULT_GOAL_TIER
    with closing(ro):
        rows = ro.execute(
            "SELECT pref_key, pref_value FROM goal_prefs WHERE pref_key IN ('preferred_agent', 'preferred_tier')"
        ).fetchall()
    vals = {str(r["pref_key"]): str(r["pref_value"]).strip().lower() for r in rows}
    agent = vals.get("preferred_agent", DEFAULT_GOAL_AGENT)
    tier = vals.get("preferred_tier", DEFAULT_GOAL_TIER)
    if agent not in VALID_GOAL_AGENTS:
        agent = DEFAULT_GOAL_AGENT
    if tier not in VALID_GOAL_TIERS:
        tier = DEFAULT_GOAL_TIER
    return agent, tier


def save_goal_prefs(
    *,
    preferred_agent: Optional[str] = None,
    preferred_tier: Optional[str] = None,
    agent_lens_home: Optional[pathlib.Path] = None,
) -> Tuple[str, str]:
    """Persist user's preferred agent & prompt tier in goals.db."""
    updates: List[Tuple[str, str]] = []
    if preferred_agent is not None:
        ag = str(preferred_agent).strip().lower()
        if ag not in VALID_GOAL_AGENTS:
            raise LensApiError(
                "invalid_goal_agent",
                f"preferredAgent must be one of {VALID_GOAL_AGENTS}.",
                status_code=400,
            )
        updates.append(("preferred_agent", ag))
    if preferred_tier is not None:
        tr = str(preferred_tier).strip().lower()
        if tr not in VALID_GOAL_TIERS:
            raise LensApiError(
                "invalid_goal_tier",
                f"preferredTier must be one of {VALID_GOAL_TIERS}.",
                status_code=400,
            )
        updates.append(("preferred_tier", tr))
    if updates:
        now_iso = utc_now_iso()
        with closing(open_goals_db(agent_lens_home)) as conn:
            for k, v in updates:
                conn.execute(
                    "INSERT OR REPLACE INTO goal_prefs(pref_key, pref_value, updated_at) VALUES (?, ?, ?)",
                    (k, v, now_iso),
                )
            conn.commit()
    return get_goal_prefs(agent_lens_home=agent_lens_home)


def _anchor_line(matter_code: str, rev_short: Optional[str]) -> str:
    rev_tag = f" [rev:{rev_short}]" if rev_short else ""
    return f"[goal:{matter_code}]{rev_tag}"


def _build_tier_prompt(
    *,
    matter_code: str,
    rev_short: Optional[str],
    md_path: str,
    parsed: Mapping[str, Any],
    dead_ends: List[str],
    tier: str,
) -> str:
    anchor = _anchor_line(matter_code, rev_short)
    if tier == "minimal":
        return "\n".join(
            [
                anchor,
                f"Goal file: {md_path}",
                "Complete the goal and provide observable verification evidence for Done When.",
            ]
        )

    goal_line = scrub_sensitive_text(str(parsed.get("goal") or parsed.get("title") or matter_code)).strip()[:280]
    done_when = [scrub_sensitive_text(str(x)).strip() for x in (parsed.get("doneWhen") or ()) if str(x).strip()]
    guardrails = [scrub_sensitive_text(str(x)).strip() for x in (parsed.get("guardrails") or ()) if str(x).strip()]
    suggested_verify = str(parsed.get("suggestedVerifyCmd") or "").strip()

    lines = [
        anchor,
        f"Goal file: {md_path}",
        f"Goal: {goal_line}",
    ]
    if done_when:
        lines.append("Done When:")
        lines.extend(f"- {item}" for item in done_when[:6])
    if suggested_verify:
        lines.append(f"Suggested verify command (run manually if appropriate): `{suggested_verify}`")

    if tier == "guarded":
        if guardrails:
            lines.append("Guardrails:")
            lines.extend(f"- {g}" for g in guardrails[:6])
        if dead_ends:
            lines.append("Ruled-out Dead Ends (do not repeat):")
            lines.extend(f"- {de[:200]}" for de in dead_ends[:4])
        lines.append("Keep changes scoped to the bound repositories and report explicit verification evidence.")
    else:
        lines.append("Provide concrete verification evidence when finished.")
    return "\n".join(lines)


def _build_inline_prompt(
    *,
    matter_code: str,
    rev_short: Optional[str],
    content: str,
    dead_ends: List[str],
    tier: str,
) -> str:
    anchor = _anchor_line(matter_code, rev_short)
    body = scrub_sensitive_text(content).strip()[:6000]
    parts = [
        anchor,
        "Inline Goal Contract (for sandboxed or remote agents without host file access):",
        "```markdown",
        body,
        "```",
    ]
    if tier == "guarded" and dead_ends:
        parts.append("Ruled-out Dead Ends:")
        parts.extend(f"- {scrub_sensitive_text(de)[:200]}" for de in dead_ends[:4])
    parts.append("Complete the goal above and provide concrete verification evidence for Done When.")
    return "\n".join(parts)


def build_adapters_for_goal(
    *,
    matter: Mapping[str, Any],
    goal_dto: Mapping[str, Any],
    agent: str = DEFAULT_GOAL_AGENT,
    tier: str = DEFAULT_GOAL_TIER,
    inline: bool = False,
    allow_local_only: bool = False,
) -> Dict[str, Any]:
    """Build deterministic read-only handoff adapters across all 5 agents x 3 tiers."""
    eff_agent = agent if agent in VALID_GOAL_AGENTS else DEFAULT_GOAL_AGENT
    eff_tier = tier if tier in VALID_GOAL_TIERS else DEFAULT_GOAL_TIER
    matter_code = str(goal_dto.get("matterCode") or matter.get("matterCode") or "")
    rev_short = goal_dto.get("revisionShort")
    md_path = str(goal_dto.get("mdPath") or "")
    parsed = goal_dto.get("parsed") if isinstance(goal_dto.get("parsed"), Mapping) else {}
    content = str(goal_dto.get("content") or "")
    dead_ends = [str(d) for d in (matter.get("deadEnds") or ()) if str(d).strip()]
    local_only_blocked = (str(matter.get("visibility") or "normal") == "local_only") and not bool(allow_local_only)

    by_agent: Dict[str, Dict[str, Dict[str, str]]] = {}
    for ag in VALID_GOAL_AGENTS:
        cmd = _AGENT_COMMANDS[ag]
        by_agent[ag] = {
            tr: {
                "command": cmd,
                "prompt": _build_tier_prompt(
                    matter_code=matter_code,
                    rev_short=rev_short,
                    md_path=md_path,
                    parsed=parsed,
                    dead_ends=dead_ends,
                    tier=tr,
                ),
            }
            for tr in VALID_GOAL_TIERS
        }

    inline_prompt = _build_inline_prompt(
        matter_code=matter_code,
        rev_short=rev_short,
        content=content,
        dead_ends=dead_ends,
        tier=eff_tier,
    )
    selected = by_agent[eff_agent][eff_tier]
    return {
        "agent": eff_agent,
        "tier": eff_tier,
        "inline": bool(inline),
        "command": selected["command"],
        "prompt": inline_prompt if inline else selected["prompt"],
        "localOnlyBlocked": local_only_blocked,
        "byAgent": by_agent,
        "inlinePrompt": inline_prompt,
    }
