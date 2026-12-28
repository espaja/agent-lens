"""Names and evidence counts only. Never execute commands or return their arguments."""

from __future__ import annotations

import json
import pathlib
import re
from collections import Counter, defaultdict
from urllib.parse import unquote

from .command_risk import _split_words_and_redirections, _tokenize_shell_chains
from .schema import scrub_sensitive_text


_RULES = ("AGENTS.md", "GEMINI.md", "CLAUDE.md")
_READERS = ("cat", "head", "tail", "less", "more", "nl", "bat")
_INTERPRETERS = ("bash", "sh", "zsh", "python", "python3", "node", "ruby")
_NAME = re.compile(r"[\w.:-]{1,120}")
_ASSIGN = re.compile(r"([a-zA-Z_][a-zA-Z_0-9]*)=(.*)")
_REF = re.compile(r"\$(?:([a-zA-Z_][a-zA-Z_0-9]*)|\{([a-zA-Z_][a-zA-Z_0-9]*)\})")
_HEREDOC = re.compile(r"<<(-?)[ \t]*(['\"]?)([a-zA-Z_][a-zA-Z_0-9]*)\2[ \t]*$")


def _without_documents(cmd):
    """Discard literal here-doc bodies. Stop at ambiguous redirection syntax."""
    if "<<" not in cmd:
        return cmd
    result = []
    terminator = None
    for line in cmd.splitlines():
        if terminator is not None:
            if (line.lstrip("\t") if tabs else line) == terminator:
                terminator = None
        elif "<<" in line:
            match = _HEREDOC.search(line)
            if not match or line.count("<<") != 1:
                break
            # Keep the command head and earlier alias assignments on this
            # line. Only the here-doc body and its terminator are data.
            result.append(line[:match.start()])
            terminator, tabs = match.group(3), match.group(1)
        else:
            result.append(line)
    return "\n".join(result)


def _script_owner(path):
    """Identify a skill's own helper, without following a path from the log."""
    if "/scripts/" not in path or "/skills/" not in path or ".." in path.split("/"):
        return ""
    folder, _, child = path.rpartition("/scripts/")
    if not child or not folder.partition("/skills/")[2]:
        return ""
    name = folder.rsplit("/", 1)[-1]
    return name if _NAME.fullmatch(name) else ""


def _executable(segment, word, aliases):
    ref = _REF.fullmatch(word)
    if not ref:
        return word
    # The tokenizer removes quotes. A single-quoted reference cannot expand.
    head = segment.lstrip().split(None, 1)[0]
    if head not in (word, '"' + word + '"'):
        return ""
    return aliases.get(ref[1] or ref[2], "")


def _loop_requests(words, segments, aliases, output):
    """Count a literal loop only when every printed iteration has its own output.

    Accept one unconditional skill command after the label. A conditional,
    reassignment, duplicate marker or missing output leaves the loop unresolved.
    The output is local to this call and is never retained.
    """
    if (not isinstance(output, str) or len(output) > 2**20 or not 4 <= len(words) <= 67
            or words[2] != "in" or not re.fullmatch(r"[a-zA-Z_]\w*", words[1], re.ASCII)
            or words[1] in aliases or not 3 <= len(segments) <= 6):
        return None
    values = words[3:]
    labels = set(values)
    if len(labels) != len(values) or any(not _NAME.fullmatch(v) or v.startswith("-") for v in values):
        return None
    (sep, marker), (op, call), *tail = segments
    var = "$" + words[1]
    if (sep != ";" or op != ";" or marker not in ("do echo " + var, 'do echo "' + var + '"')
            or tail[-1] != (";", "done")):
        return None
    for operator, step in tail[:-1]:
        if operator == ";" and step == "echo":
            continue
        if operator != "|" or not step.strip() or step.split(None, 1)[0] not in ("head", "tail", "cat"):
            return None
    args, redirects, invalid = _split_words_and_redirections(call)
    if not args or invalid or redirects:
        return None
    exe = _executable(call, args[0], aliases)
    if not _script_owner(exe):
        return None
    seen = 0
    result = False
    for line in output.splitlines():
        if line in labels:
            if seen >= len(values) or values[seen] != line or (seen and not result):
                return None
            seen += 1
            result = False
        elif seen and line.strip():
            result = True
    return (exe, seen) if seen == len(values) and result else None


def _has_script(segments, aliases):
    """Only flag control flow that contains a possible script command."""
    for _, segment in segments:
        words, _, _ = _split_words_and_redirections(segment)
        if words and words[0] in ("do", "then", "else"):
            words = words[1:]
        if not words:
            continue
        if _script_owner(words[0]):
            return True
        ref = _REF.fullmatch(words[0])
        if ref and _script_owner(aliases.get(ref[1] or ref[2], "")):
            return True
    return False


class RunUsage:
    def __init__(self, catalog):
        self.rows = Counter()
        self.by_turn = defaultdict(Counter)
        self.turn = None
        self.event = None
        self.plugins = {}
        self.conditional_scripts = Counter()
        self.iterations = defaultdict(Counter)
        for item in catalog:
            if item.get("pluginName"):
                if item.get("kind") == "mcp":
                    name = item.get("name") or item.get("title", "").replace("MCP · ", "")
                    key = ("mcp", name.lower())
                    if self.plugins.setdefault(key, item["pluginName"]) != item["pluginName"]:
                        self.plugins[key] = None
                elif item.get("kind") == "skill" and item.get("fullPath"):
                    self.plugins[("skill", item["fullPath"])] = item["pluginName"]

    def _count(self, key, count):
        self.rows[key] += count
        if self.event is not None:
            kind, name, evidence = key
            links = self.event.setdefault("resources", [])
            if len(links) < 48:
                links.append({"kind": kind, "name": name, "evidence": evidence, "count": count})
            else:
                self.event["resourcesLimited"] = True
        if self.turn:
            self.by_turn[key][self.turn] += count

    def add(self, kind, name, evidence, count=1, path="", plugin_id=None):
        if not name or not count:
            return
        label = scrub_sensitive_text(str(name)[:160])
        self._count((kind, label, evidence), count)
        # A native receipt identifies the owner at execution time. Today's
        # installation may be different and must not add a second owner.
        recorded = plugin_id.partition("@")[0] if isinstance(plugin_id, str) else ""
        plugin = recorded if _NAME.fullmatch(recorded) else ""
        if not plugin and kind == "skill" and "/plugins/cache/" in (path or ""):
            parts = path.partition("/plugins/cache/")[2].split("/")
            if len(parts) >= 4 and "skills" in parts[2:] and _NAME.fullmatch(parts[1]):
                plugin = parts[1]
        if not plugin:
            plugin = self.plugins.get((kind, path if kind == "skill" else label.lower()))
            evidence = "linked"
        if plugin:
            self._count(("plugin", scrub_sensitive_text(str(plugin)[:100]), evidence), count)

    def read(self, path):
        p = pathlib.PurePosixPath(path)
        if p.name == "SKILL.md":
            self.add("skill", p.parent.name or p.name, "read", path=path)
        elif p.name in _RULES:
            self.add("rule", "/".join(p.parts[-2:]), "read")
        elif owner := _script_owner(path):
            self.add("skill", owner, "resource", path=path)

    def shell(self, cmd, *, cwd="", completed_output=None):
        # Only claims about commands submitted to the shell, never their success.
        if not isinstance(cmd, str) or len(cmd) > 65536 or not any(
            token in cmd for token in (*_RULES, "SKILL.md", "/skills/")
        ):
            return
        folder = unquote(cwd[7:]) if isinstance(cwd, str) and cwd.startswith("file:///") else cwd
        base = pathlib.PurePosixPath(folder) if isinstance(folder, str) and folder.startswith("/") else None
        aliases = {}
        source = _without_documents(cmd)
        segments = iter(_tokenize_shell_chains(source)[0])
        for op, segment in segments:
            words, _, unbalanced = _split_words_and_redirections(segment)
            if not words or unbalanced:
                continue
            if op in ("&&", "||"):
                # A preceding command controls whether this branch ran.
                # Never carry a possibly overwritten alias past it.
                if _ASSIGN.fullmatch(words[0]) or words[0] in ("unset", "export", "typeset", "local", "declare"):
                    aliases.clear()
                continue
            if words[0] in ("unset", "export", "typeset", "local", "declare", "read"):
                for word in words[1:]:
                    if not word.startswith("-"):
                        aliases.pop(word.partition("=")[0], None)
                continue
            if words[0] in ("if", "case", "while", "until", "for", "function", "exit", "return"):
                tail = list(segments)
                loop = _loop_requests(words, tail, aliases, completed_output) if words[0] == "for" else None
                if loop:
                    path, count = loop
                    owner = _script_owner(path)
                    self.add("skill", owner, "script", count=count, path=path)
                    self.iterations[("skill", scrub_sensitive_text(owner), "script")][self.turn] += count
                elif words[0] not in ("exit", "return") and _has_script(tail, aliases):
                    self.conditional_scripts[self.turn] += 1
                break
            idx = 0
            while idx < len(words) and _ASSIGN.fullmatch(words[idx]):
                idx += 1
            if idx == len(words):
                for assignment in words:
                    key, _, value = assignment.partition("=")
                    aliases[key] = value
                continue
            exe, args = words[idx], words[idx + 1:]
            exe = _executable(segment, exe, aliases)
            name = exe.rsplit("/", 1)[-1]
            if name in ("cd", "pushd", "popd"):
                base = None
            if name in _READERS:
                for arg in args:
                    if not arg.startswith("-"):
                        self.read(str(base / arg) if base and arg.removeprefix("./") in _RULES else arg)
            elif name in _INTERPRETERS and args and not args[0].startswith("-"):
                exe = args[0]
            if owner := _script_owner(exe):
                self.add("skill", owner, "script", path=exe)

    def tool(self, name, args, *, plugin_id=None):
        from .session_store import _extract_mcp_server_from_tool

        if name.startswith("mcp_"):
            self.add("mcp", _extract_mcp_server_from_tool(name), "call", plugin_id=plugin_id)
            return
        if name.lower() not in ("skill", "read", "read_file", "view", "exec_command", "shell_command", "bash", "shell"):
            return
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except (ValueError, RecursionError):
                return
        if not isinstance(args, dict):
            return
        if name.lower() == "skill":
            skill = args.get("skill") or args.get("name")
            if isinstance(skill, str) and _NAME.fullmatch(skill):
                self.add("skill", skill, "call")
        elif name.lower() in ("read", "view", "read_file"):
            self.read(str(args.get("file_path") or args.get("path") or ""))
        else:
            self.shell(args.get("cmd") or args.get("command"))

    def context(self, text):
        if text.startswith("# AGENTS.md instructions for "):
            folder = pathlib.PurePosixPath(text.split("\n", 1)[0].removeprefix("# AGENTS.md instructions for "))
            self.add("rule", folder.name + "/AGENTS.md", "context")
        elif text.startswith("<skill>"):
            name = text.partition("<name>")[2].partition("</name>")[0].strip()
            if _NAME.fullmatch(name):
                self.add("skill", name, "context")

    def items(self):
        out = []
        for key, count in self.rows.most_common():
            kind, name, evidence = key
            row = {"kind": kind, "name": name, "evidence": evidence, "count": count}
            loops = self.iterations.get(key, {})
            if loops:
                row["loopCount"] = sum(loops.values())
            if turns := self.by_turn.get(key):
                row["byTurn"] = [
                    {"turn": idx, "count": turns[idx], **({"loopCount": loops[idx]} if idx in loops else {})}
                    for idx in sorted(turns)
                ]
            out.append(row)
        return out
