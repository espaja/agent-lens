"""Opt-in global instructions for the local, read-only workflow adviser."""
from __future__ import annotations

import argparse
from contextlib import nullcontext
import json
from pathlib import Path
import stat
import sys
from typing import Sequence

from .observer_config import (
    _atomic_write_text, _backup_bytes, _has_symlink_component,
    _observer_target_lock, _read_exact_file, _sha256_bytes,
)

TARGETS = {
    "codex": ".codex/AGENTS.md",
    "antigravity": ".gemini/GEMINI.md",
    "pi": ".pi/agent/AGENTS.md",
    "claude": ".claude/CLAUDE.md",
}
STORE = ".local/share/agent-lens/workflow"
START = "<!-- backread-workflow "
END = "<!-- /backread-workflow -->"


HOST_TOOLS = {
    "codex": "spawn_agent and wait_agent",
    "pi": "subagent (load via subagents_enable if needed)",
    "claude": "the Agent tool",
    "antigravity": "native subagents",
}


def rule(filename: str, agent: str) -> str:
    body = (
        "- **Dynamic workflow** — Routine tasks stay inline. Delegated workers are leaves: never delegate or replan. "
        "Lead: plan first. The user requests you spawn read-only subagents for useful independent work, "
        f"using {HOST_TOOLS[agent]} within existing permissions and provider. No external sharing. "
        "For broad reviews, competing causes, independent deliverables, high-impact changes or conflicting evidence, run "
        f"`python3 -I -S -B ~/{STORE}/{filename} KIND --host {agent}` "
        "(review/debug/deliver/synthesize, add independent/risk/conflict as applicable and --scope for trusted Git reviews). "
        "Follow the plan, partition by outcome, wait, cross-check and run its close command before replying. "
        "Keep one writer. If unavailable, continue safely inline and disclose gaps. Respect opt-outs."
    )
    return f"\n{START}{_sha256_bytes(body.encode())} -->\n{body}\n{END}\n"


def split_rule(text: str) -> tuple[str, str]:
    if START not in text and END not in text:
        return text, ""
    if text.count(START) != 1 or text.count(END) != 1 or "\n" + START not in text:
        raise ValueError("ambiguous rule markers")
    before, _, tail = text.partition("\n" + START)
    digest, _, rest = tail.partition(" -->\n")
    body, marker, after = rest.partition("\n" + END + "\n")
    if not marker or digest != _sha256_bytes(body.encode()):
        raise ValueError("managed rule was edited")
    return before + after, body


def read(path: Path) -> bytes | None:
    if _has_symlink_component(path, Path.home()):
        raise ValueError(f"refusing symlink: {path}")
    raw, state = _read_exact_file(path)
    if state not in ("ok", "absent") or (raw is not None and path.stat().st_nlink != 1):
        raise ValueError(f"expected a regular file without hard links: {path}")
    return raw


def write(path: Path, old: bytes | None, new: str) -> None:
    def check():
        if read(path) != old:
            raise ValueError(f"concurrent edit: {path}")
    mode = stat.S_IMODE(path.stat().st_mode) if old is not None else 0o600
    _atomic_write_text(path, new, mode=mode, pre_replace_check=check)
    if read(path) != new.encode():
        raise ValueError(f"readback failed: {path}")


def configure(action: str, agents: list[str], apply: bool) -> list[dict]:
    home = Path.home()
    store = home / STORE
    payload = Path(__file__).with_name("workflow.py").read_bytes()
    script = store / ("plan-" + _sha256_bytes(payload)[:16] + ".py")
    if _has_symlink_component(store / "observer_locks", home):
        raise ValueError("unsafe workflow directory")
    results, pending = [], []
    with _observer_target_lock(store, "workflow") if apply else nullcontext():
        installed = read(script)
        for name in agents:
            block = rule(script.name, name)
            path = home / TARGETS[name]
            item = {"agent": name, "file": TARGETS[name]}
            results.append(item)
            try:
                raw = read(path)
                text = (raw or b"").decode("utf-8")
                base, current = split_rule(text)
                if name in ("codex", "pi") and path.with_name("AGENTS.override.md").exists():
                    if action != "disable":
                        raise ValueError("AGENTS.override.md takes precedence")
                if name == "pi" and raw is None and any(
                    path.with_name(alt).exists() for alt in ("AGENTS.MD", "CLAUDE.md", "CLAUDE.MD")
                ):
                    raise ValueError("another Pi context file would be shadowed")
                item["state"] = "off" if not current else (
                    "configured" if block in text and installed == payload else "outdated"
                )
                if action == "status":
                    continue
                new = base if action == "disable" else (text if block in text else base + block)
                if new != text:
                    item["change"] = action
                    pending.append((item, path, raw, new))
            except (ValueError, OSError) as exc:
                item.update(state="blocked", reason=str(exc))
        if not apply or any(r["state"] == "blocked" for r in results):
            return results
        if action == "enable":
            if installed is None:
                write(script, None, payload.decode("utf-8"))
            elif installed != payload:
                raise ValueError("installed adviser differs from its versioned source")
        for item, path, raw, new in pending:
            item["backup"] = _backup_bytes(raw, path, store, item["agent"])
            write(path, raw, new)
            item["applied"] = True
        for item in results:
            item["state"] = "configured" if action == "enable" else "off"
    return results


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="backread workflow", description=__doc__)
    parser.add_argument("action", choices=("status", "enable", "disable"))
    parser.add_argument("agents", nargs="*", help="codex antigravity pi claude (default: all four)")
    parser.add_argument("--apply", action="store_true", help="Apply changes after explicit consent")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.action == "enable" and not args.json:
        print("Requests native read-only subagents for complex tasks. Host model usage may increase.")
    if args.action == "status" and args.apply:
        parser.error("status is read-only")
    if not set(args.agents).issubset(TARGETS):
        parser.error("unknown agent")
    try:
        results = configure(args.action, list(dict.fromkeys(args.agents or TARGETS)), args.apply)
    except (OSError, ValueError) as exc:
        print(f"Stopped: {exc}. Check workflow status before retrying.", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(results))
    else:
        if args.action != "status" and not args.apply:
            print("Preview only. Use --apply to write.")
        for row in results:
            print(row["agent"], row["state"], row.get("reason", ""), row.get("change", ""), row.get("backup", ""))
    return int(any(r["state"] == "blocked" for r in results))
