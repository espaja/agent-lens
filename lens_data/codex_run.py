"""Join Codex message segments, outer calls and native execution receipts, read-only."""

from __future__ import annotations

import bisect
import copy
import json
import re
from collections import Counter

from .activity import Trace, _name
from .compactions import Compactions
from .codex_polls import PollReceipts
from .run_timing import RunWindow
from .run_usage import RunUsage
from .schema import parse_iso_timestamp, scrub_sensitive_text, ts_to_local_hhmm


def _tools(counts):
    return [{"name": name, "count": count} for name, count in counts.most_common()]


def _exits(counts):
    return [{"code": code, "count": counts[code]} for code in sorted(counts)]


def _shell_text(command):
    if isinstance(command, str):
        return command
    if not isinstance(command, list) or not all(isinstance(v, str) for v in command):
        return ""
    if len(command) >= 3 and command[0].rsplit("/", 1)[-1] in ("sh", "bash", "zsh", "dash", "ksh"):
        if command[1].startswith("-") and "c" in command[1]:
            return command[2]
    import shlex
    return shlex.join(command)


class CodexRun:
    """Project only observed calls. A wrapper is never replaced by a guess from JS source."""

    def __init__(self, catalog, model, updated_ts, *, journal=None):
        self.window = RunWindow()
        self.journal = journal
        self.compactions = Compactions() if journal else None
        self.usage = RunUsage(catalog)
        self.model = model
        self.turns = []
        self.current = None
        self.start = None
        self.last = None
        self.mirror = None
        self.has_user_command = False
        # The journal already records millisecond timestamps. Only use the
        # trace to match results here, without parsing and formatting dates twice.
        self.trace = Trace(format_timestamps=False)
        self.tools = Counter()
        self.nested = Counter()
        self.exits = Counter()
        self.times = []
        self.calls = []
        self.ids = {}
        self.receipts = set()
        self.wrappers = []
        self.polls = PollReceipts()
        self.direct_mcp = []
        self.partial = False

    def _finish(self, end):
        if self.current is not None:
            if self.start and end and end >= self.start:
                self.current["durationSec"] = round(end - self.start, 3)
                self.window.observe(end)
            else:
                self.current["durationPartial"] = True
        self.current = None
        self.start = None
        self.mirror = None

    def _message(self, body, source, ts, stamp):
        from .external_sessions import _is_noise_user_text
        from .session_archive import codex_input

        role, text = codex_input(body)
        if role == "command":
            self.has_user_command = True
        if not role or not text or _is_noise_user_text(text) or text.startswith((
            "<environment_", "<turn_aborted", "<subagent_notification", "<SYSTEM_MESSAGE>", "<task-notification>",
        )):
            return
        # Legacy event_msg and response_item may mirror the same prompt. Two
        # messages in the same format are distinct even if their text repeats.
        if self.mirror and self.mirror[0] != source and self.mirror[1] == text:
            self.mirror = None
            return
        self._finish(ts)
        self.mirror = (source, text)
        idx = len(self.turns) + 1
        self.start = ts
        self.window.observe(ts)
        self.usage.turn = idx
        self.current = {
            "id": f"turn-{idx}", "turnIndex": idx, "timestamp": ts_to_local_hhmm(ts) or "—",
            "inputStamp": stamp, "userPrompt": scrub_sensitive_text(" ".join(text.split())[:120]),
            "fullPrompt": scrub_sensitive_text(text[:1200]), "slashCommand": "",
            "stepRange": f"Turn {idx}", "models": [self.model], "triggeredSkills": [],
            "toolCallCount": 0, "filesRead": [], "artifactsTouched": [], "durationSec": 0.0,
            "filesModified": [], "errorCount": 0, "errorSummaries": [], "hasAnomaly": False,
            "severity": "none", "_outer": Counter(), "_inner": Counter(), "_exits": Counter(),
        }
        self.turns.append(self.current)

    def _call(self, payload, ts):
        key = payload.get("call_id") or payload.get("id")
        name = _name(payload.get("name") or payload["type"])
        ns = payload.get("namespace")
        if isinstance(ns, str) and re.fullmatch(r"mcp__[\w.-]{1,100}", ns) and not name.startswith("mcp__"):
            name = f"{scrub_sensitive_text(ns)}__{name}"
        self.tools[name] += 1
        self.usage.turn = self.current and self.current["turnIndex"]
        if self.current:
            self.current["toolCallCount"] += 1
            self.current["_outer"][name] += 1
        body = payload.get("input")
        call = {"name": name, "turn": self.current, "observed": False,
                "start": round(ts * 1000) if ts is not None else None, "end": None}
        if self.journal:
            self.usage.event = self.journal.record(call, name)
            if key and str(key) in self.trace.pending:
                call["trace"] = self.trace.pending[str(key)][0]
        if not name.startswith("mcp_"):
            self.usage.tool(name, payload.get("arguments") or payload.get("input"))
        if name == "exec":
            call["polls"] = self.polls.plan(body)
            call["pendingPolls"] = len(call["polls"])
            self.wrappers.append(call)
        elif name.startswith("mcp_"):
            call["plugin"] = payload.get("pluginId")
            self.direct_mcp.append(call)
        if key:
            self.ids[str(key)] = call
        if ts is not None:
            when = round(ts * 1000)
            if not self.times or when >= self.times[-1]:
                self.times.append(when)
                self.calls.append(call)
            else:
                self.partial = True

    def _nested(self, call, name, receipt=None, *, command="", proof=None):
        if self.journal:
            self.usage.event = self.journal.record(call, name, receipt=receipt, command=command, proof=proof)
        self.nested[name] += 1
        call["observed"] = True
        turn = call["turn"]
        self.usage.turn = turn and turn["turnIndex"]
        if turn:
            turn["_inner"][name] += 1

    def _receipt(self, payload, ts):
        item = payload.get("item")
        if not isinstance(item, dict) or item.get("type") not in (
            "CommandExecution", "ImageView", "McpToolCall", "Extension", "FileChange"
        ):
            return
        key = item.get("id")
        if key:
            if str(key) in self.receipts:
                return
            self.receipts.add(str(key))
        call = self.ids.get(str(item.get("call_id") or key))
        if not call:
            # Native exec-UUIDs differ from wrapper IDs. A server started in
            # one turn may exit many minutes later in an entirely different one.
            start = payload.get("started_at_ms")
            if type(start) is not int:
                self.partial = True
                return
            idx = bisect.bisect_right(self.times, start) - 1
            if idx < 0:
                self.partial = True
                return
            call = self.calls[idx]
            if call["end"] is not None and start > call["end"]:
                self.partial = True
                return
        wrapped = call["name"] == "exec"
        if item["type"] == "CommandExecution":
            if item.get("source") in ("user_shell", "user_shell_command", "unified_exec_interaction"):
                return
            code = item.get("exit_code")
            if wrapped:
                command = _shell_text(item.get("command"))
                self._nested(call, "exec_command", payload, command=command)
                self.usage.shell(
                    command, cwd=item.get("cwd"),
                    completed_output=item.get("aggregated_output") if type(code) is int and code == 0 else None,
                )
            self.polls.complete(item, payload.get("started_at_ms"), payload.get("completed_at_ms"))
            if type(code) is int:
                self.exits[code] += 1
                if call["turn"]:
                    call["turn"]["_exits"][code] += 1
        elif wrapped and item["type"] == "ImageView":
            self._nested(call, "view_image", payload)
        elif wrapped and item["type"] == "FileChange":
            self._nested(call, "apply_patch", payload)
        elif wrapped and item["type"] == "Extension" and item.get("kind") == "web.search":
            self._nested(call, "web__run", payload)
        elif item["type"] == "McpToolCall" and item.get("server") and item.get("tool"):
            if wrapped:
                name = _name(f"mcp__{item['server']}__{item['tool']}")
                self._nested(call, name, payload)
                self.usage.add("mcp", str(item["server"]).lower(), "call", plugin_id=item.get("pluginId"))
            elif call["name"].startswith("mcp_") and item.get("pluginId"):
                call["plugin"] = item["pluginId"]

    def feed(self, event):
        from .session_archive import message_text

        payload = event.get("payload")
        if not isinstance(payload, dict):
            return
        kind, sub = event.get("type"), payload.get("type")
        stamp = str(event.get("timestamp") or "")
        ts = parse_iso_timestamp(stamp)
        if self.compactions and (kind == "compacted" or kind == "event_msg" and sub in ("context_compacted", "item_completed")):
            self.compactions.codex(kind, payload, ts)
        self.trace.feed(event, self.current)
        if ts:
            self.last = ts
        if kind == "event_msg":
            if self.journal and sub == "token_count":
                self.journal.measured(payload)
            elif sub in ("task_complete", "turn_aborted", "task_aborted"):
                self._finish(ts)
            elif sub == "task_started" and self.current:
                self._finish(None)
            elif sub == "user_message":
                self._message(message_text(payload.get("message")), kind, ts, stamp)
            elif sub == "item_completed":
                self._receipt(payload, ts)
        elif kind == "response_item":
            if self.journal and sub == "message" and payload.get("role") == "assistant":
                self.journal.note(self.current, payload.get("phase"), message_text(payload.get("content")))
            elif sub == "message" and payload.get("role") == "user":
                content = payload.get("content")
                self.usage.turn = None
                self.usage.event = None
                for part in content if isinstance(content, list) else [content]:
                    text = part.get("text") if isinstance(part, dict) else part
                    if isinstance(text, str):
                        self.usage.context(text.strip())
                body = message_text(content)
                if not body and isinstance(content, list):
                    body = "\n".join(p["text"] for p in content if isinstance(p, dict)
                                     and "type" not in p and isinstance(p.get("text"), str))
                self._message(body, kind, ts, stamp)
            elif sub in ("function_call", "custom_tool_call", "local_shell_call"):
                self.mirror = None
                self._call(payload, ts)
            elif sub in ("function_call_output", "custom_tool_call_output", "local_shell_call_output"):
                call = self.ids.get(str(payload.get("call_id")))
                if call:
                    if ts:
                        call["end"] = round(ts * 1000)
                    if self.journal:
                        self.journal.complete(call)
                    if call["name"] == "exec":
                        for proof in self.polls.match(call, payload.get("output")):
                            call["pendingPolls"] -= 1
                            self._nested(call, "write_stdin", proof=proof)
                            if call["turn"]:
                                call["turn"].setdefault("pollEvidence", Counter())[proof] += 1
                        call["polls"] = []

    def for_report(self):
        """Isolate the fields finish() settles while the parser stays open for an append.

        Settled receipts can be shared until the response is encoded. Direct
        MCP calls can still attach resource links during finish(), so give
        their entries private copies at the same chronological positions.
        """
        view = copy.copy(self)
        view.window = copy.copy(self.window)
        view.turns, view.current, view.direct_mcp, view.usage = copy.deepcopy(
            (self.turns, self.current, self.direct_mcp, self.usage)
        )
        view.wrappers = [
            {**call, "turn": view.turns[call["turn"]["turnIndex"] - 1]} if call["turn"] else call
            for call in self.wrappers
        ]
        view.journal = copy.copy(self.journal)
        view.journal.events = list(self.journal.events)
        for call in view.direct_mcp:
            if entry := call.get("entry"):
                view.journal.events[entry["id"] - 1] = entry
        return view

    def finish(self):
        for call in self.wrappers:
            turn = call["turn"]
            if turn and not call["observed"]:
                turn["unverifiedWrappers"] = turn.get("unverifiedWrappers", 0) + 1
            if turn and call["pendingPolls"]:
                turn["unverifiedPolls"] = turn.get("unverifiedPolls", 0) + call["pendingPolls"]
        for call in self.direct_mcp:
            self.usage.event = call.get("entry")
            self.usage.turn = call["turn"] and call["turn"]["turnIndex"]
            self.usage.tool(call["name"], None, plugin_id=call.get("plugin"))
        if self.current:
            self.current["durationPartial"] = True
            self._finish(self.last)
        for turn in self.turns:
            if n := self.usage.conditional_scripts[turn["turnIndex"]]:
                turn["conditionalScripts"] = n
            turn["toolUsage"] = _tools(turn.pop("_outer"))
            turn["nestedToolUsage"] = _tools(turn.pop("_inner"))
            turn["commandExits"] = _exits(turn.pop("_exits"))
        for item in self.usage.items():
            if item["kind"] != "skill" or item["evidence"] not in ("script", "call"):
                continue
            for entry in item.get("byTurn", []):
                skills = self.turns[entry["turn"] - 1]["triggeredSkills"]
                if not any(sk["name"] == item["name"] for sk in skills):
                    skills.append({"id": f"skill-{len(skills)}", "name": item["name"], "path": ""})
        return {
            "nestedToolUsage": _tools(self.nested),
            "pollEvidence": dict(self.polls.totals),
            "commandExits": _exits(self.exits),
            "unverifiedPolls": sum(c["pendingPolls"] for c in self.wrappers),
            "conditionalScripts": sum(self.usage.conditional_scripts.values()),
            "unverifiedWrappers": sum(not c["observed"] for c in self.wrappers),
            "evidencePartial": self.partial,
            "runWindow": self.window.export(),
        }
