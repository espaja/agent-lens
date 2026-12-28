"""Read-only session answer data. Never return native command arguments or tool output."""

from __future__ import annotations

from pathlib import PurePosixPath

from .schema import scrub_sensitive_text

_MAX_EVENTS = 6000
_MAX_LABELS = 8
# A command is identified by a known program only. A freeform first word may be private.
_PROGRAMS = frozenset((
    "git", "ls", "cat", "rg", "sed", "grep", "find", "head", "tail", "wc", "diff",
    "npm", "npx", "node", "pnpm", "yarn", "cargo", "go", "swift", "python", "python3",
    "pytest", "make", "bash", "sh", "zsh", "curl", "cd", "pwd", "backread",
))


def _program(command):
    first = command.lstrip()[:256].split(None, 1)
    if not first:
        return None
    name = first[0].rsplit("/", 1)[-1]
    return name if name in _PROGRAMS else None


def _excerpt(text):
    # Avoid retaining long answers or rendering arbitrary Markdown in the answer UI.
    clean = scrub_sensitive_text(text[:4096])
    return " ".join(clean.split())[:720]


class SessionJournal:
    """Add a bounded, chronological drill-down to the same counters as diagnostics."""

    def __init__(self):
        self.events = []
        self.limited = False
        self.tokens = None

    def measured(self, payload):
        # Use the latest cumulative reading. Summing snapshots or repeated
        # last-request counters double counts work after context compaction.
        info = payload.get("info")
        totals = info.get("total_token_usage") if isinstance(info, dict) else None
        if not isinstance(totals, dict):
            return
        keys = ("input_tokens", "cached_input_tokens", "output_tokens", "total_tokens")
        values = {k: totals[k] for k in keys if type(totals.get(k)) is int and 0 <= totals[k] <= 2**53 - 1}
        if "total_tokens" in values:
            self.tokens = values

    def note(self, turn, phase, text):
        if turn and text and phase in ("final_answer", "commentary", None):
            key = "reported" if phase == "final_answer" else "progress"
            turn[key] = _excerpt(text)

    def record(self, call, name, *, receipt=None, command="", proof=None):
        if len(self.events) >= _MAX_EVENTS:
            self.limited = True
            return
        index = len(self.events) + 1
        turn = call.get("turn")
        event = {"id": index, "turn": turn["turnIndex"] if turn else None, "name": name}
        if receipt is None and proof is None:
            call["entry"] = event
        else:
            event["parent"] = call["entry"]["id"]
        if receipt is not None:
            item = receipt["item"]
            start, end = receipt.get("started_at_ms"), receipt.get("completed_at_ms")
            if type(start) is int and 0 < start < 10**13:
                event["at"] = start
                if type(end) is int and start <= end < 10**13:
                    event["ms"] = end - start
            event["result"] = "observed"
            if item.get("status") in ("completed", "failed", "cancelled", "declined"):
                event["result"] = item["status"]
            if item["type"] == "CommandExecution":
                if type(item.get("exit_code")) is int:
                    event["code"] = item["exit_code"]
                if label := _program(command):
                    event["program"] = label
            if item["type"] == "FileChange" and isinstance(item.get("changes"), dict):
                # Log basenames from recorded edits, never the patch, stdin or cwd.
                paths = list(item["changes"])[:_MAX_LABELS]
                event["files"] = [scrub_sensitive_text(PurePosixPath(p).name[:128])
                                  for p in paths if isinstance(p, str) and not PurePosixPath(p).name.startswith(".")]
                event["fileCount"] = len(item["changes"])
        elif proof:
            event.update(result="observed", proof=proof)
        if "at" not in event and call["start"] is not None:
            event["at"] = call["start"]
        self.events.append(event)
        return event

    def complete(self, call):
        entry = call.get("entry")
        if not entry:
            return
        result = call.get("trace", {}).get("result")
        entry["result"] = result if result and result != "unknown" else "returned"
        start, end = call.get("start"), call.get("end")
        if start is not None and end is not None and end >= start:
            entry["ms"] = end - start

    def data(self):
        return {"measuredTokens": self.tokens, "records": sorted(self.events, key=lambda e: e.get("at") or 0), "recordsLimited": self.limited}


def session_projection(store, sid, repo_path, data_home, mock_state=None):
    if mock_state is not None:
        from .mock_fixtures import get_mock_session_detail_payload
        detail = get_mock_session_detail_payload(sid)
    elif sid.startswith("codex:"):
        from .external_sessions import _load_codex_detail
        # Re-read the requested rollout. Neither a global settings scan nor
        # inferred plugin ownership from today's catalog is needed for an answer.
        detail = _load_codex_detail(sid[6:], store.home_dir, (), (), journal=SessionJournal())
    else:
        detail = store.get_session_detail(sid, repo_path=repo_path, agent_lens_home=data_home, _no_copy=True)
    if not detail or detail.get("id") != sid:
        return None
    keys = ("id", "title", "sourceApp", "lastModifiedIso", "durationSec", "runWindow", "turns", "runUsage", "commandExits", "toolUsage",
            "nestedToolUsage", "pollEvidence", "unverifiedWrappers", "unverifiedPolls", "conditionalScripts",
            "evidencePartial", "evidenceLimitMiB", "records", "recordsLimited", "measuredTokens")
    return {key: detail[key] for key in keys if key in detail}
