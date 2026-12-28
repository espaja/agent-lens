"""Read Codex poll results without evaluating wrapper code or retaining command output."""

from __future__ import annotations

from collections import Counter
import hashlib
import json
import re

# A command launch and a poll have the same return shape. Only parse a
# position-preserving prefix of direct prints, or a literal process-ID loop.
# The accepted syntax is deliberately small. Unknown code ends the prefix.
_PRINT = re.compile(
    r"\s*text\(\s*(?P<field>\(\s*)?await\s+tools\.write_stdin\(\s*"
    r"\{(?P<args>[^{}();]{1,4096})\}\s*\)\s*"
    r"(?(field)\)\.(?P<area>output|exit_code))\s*\)"
)
_SKIP = re.compile(
    r"""\s*text\(\s*(?:load\(\s*(["'])[\w.-]{1,100}\1\s*\)|ALL_TOOLS\.[^;{}\n]{1,512})\s*\)"""
)
_SESSION = re.compile(r"""(?:^|,)\s*["']?session_id["']?\s*:\s*(\d{1,18}|[A-Za-z_$][\w$]*)\s*(?=,|$)""")
_LOOP = re.compile(
    r"\s*for\s*\(\s*(?:let|const)\s+(?P<key>[A-Za-z_]\w*)\s+of\s*"
    r"\[(?P<ids>[\s\d,]+)\]\s*\)\s*(?P<brace>\{)?", re.ASCII,
)
_PAIR = re.compile(
    r"\s*(?P<attempt>try\s*\{)?\s*(?:let|const)\s+(?P<var>[A-Za-z_]\w*)\s*=\s*"
    r"await\s+tools\.write_stdin\(\s*\{(?P<args>[^{}();]{1,4096})\}\s*\)\s*;\s*"
    r"text\(\s*\{\s*(?P<key>[A-Za-z_]\w*)\s*,\s*(?P<code>[A-Za-z_]\w*)\s*:\s*"
    r"(?P=var)\.exit_code\s*\}\s*\)\s*;?\s*(?(attempt)\}\s*catch\s*\{\s*\})",
    re.ASCII,
)


# Some hosts retain a small printer across cells. Recognize only a literal,
# straight-line function that polls its first argument and prints a pair.
# An invocation still needs a native process match. Never run stored source.
_SAVED = re.compile(
    r"""store\(\s*(['"])([\w.-]{1,100})\1\s*,\s*`([^`\\]{1,2048})`\s*\)\s*;?""", re.ASCII,
)
_STORE_CALL = re.compile(r"\bstore\s*\(")
_LITERAL_KEY = re.compile(r"""\s*(['"])([\w.-]{1,100})\1\s*,""", re.ASCII)
_PRINTER = re.compile(
    r"""async\s*\(\s*session_id(?:\s*,\s*\w+(?:\s*=\s*\d+)?)?"""
    r"""(?:\s*,\s*\w+(?:\s*=\s*\d+)?)?\s*\)\s*=>\s*\{\s*"""
    r"""(?:const|let)\s+(?P<val>\w+)\s*=\s*await\s+tools\.write_stdin\(\{\s*session_id"""
    r"""(?:\s*,\s*(?:chars\s*:\s*(?:''|"")|max_output_tokens|yield_time_ms)){0,3}\s*\}\)\s*;\s*"""
    r"""text\(\[\s*(?P=val)\.session_id\s*\?\?\s*(?P=val)\.exit_code\s*,\s*(?P=val)\.output\s*\]\)\s*;?\s*\}""",
    re.ASCII,
)
_INVOKE = re.compile(
    r"""await\s+eval\(load\((['"])([\w.-]{1,100})\1\)\)\((\d{1,18})(?:\s*,\s*\d+){0,2}\)\s*;?""",
    re.ASCII,
)


def _decode(raw):
    try:
        return json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return None


def slots(script):
    """Yield the print index, process ID and projection to verify against native records."""
    if not isinstance(script, str) or len(script) > 65536 or "tools.write_stdin(" not in script:
        return
    if script.startswith("// @exec:"):
        script = script.partition("\n")[2]
    pos, index = 0, 1  # output[0] is the host header
    while pos < len(script):
        loop = _LOOP.match(script, pos)
        start = loop.end() if loop else pos
        direct = _PRINT.match(script, start)
        pair = _PAIR.match(script, start) if loop and not direct else None
        match = direct or pair or (not loop and _SKIP.match(script, start))
        if not match:
            return
        end = match.end()
        if loop and loop["brace"]:
            tail = re.compile(r"\s*;?\s*\}").match(script, end)
            if not tail:
                return
            end = tail.end()
        while end < len(script) and script[end] in " \t\r":
            end += 1
        if end < len(script) and script[end] not in ";\n":
            return
        pos = end + 1
        if not direct and not pair:
            index += 1
            continue
        ids = _SESSION.findall(match["args"])
        if len(ids) != 1:
            return
        if loop:
            if ids[0] != loop["key"]:
                return
            pids = _decode("[" + loop["ids"] + "]")
            if not pids or len(pids) != len(set(pids)):
                return
        elif ids[0].isascii() and ids[0].isdigit():
            pids = [int(ids[0])]
        else:
            return
        if pair and (pair["key"] != loop["key"] or pair["code"] == pair["key"]):
            return
        how = (pair["key"], pair["code"]) if pair else direct["area"] or "full"
        for pid in pids:
            yield index, pid, how
            index += 1


def _digest(text):
    return hashlib.sha256(text.encode("utf-8", "surrogatepass"))


class PollReceipts:
    """Only full typed receipts or native process matches can add a poll."""

    def __init__(self):
        self.completed = {}
        self.prefixes = {}
        self.chunks = set()
        self.totals = Counter()
        self.printers = set()

    def plan(self, script):
        """Keep unknown output positions as gaps, including within a mixed cell."""
        if not isinstance(script, str) or len(script) > 65536:
            return []
        result = list(slots(script))
        # A mixed cell may emit an indeterminate number of earlier records.
        # A final direct print can only correspond to the final typed receipt.
        # In this case require the native process and exit as a second check.
        if not result and "tools.write_stdin(" in script:
            lines = script.rstrip().rsplit("\n", 1)
            if len(lines) == 2 and lines[0].rstrip().endswith((")", ";")):
                last = list(slots(lines[-1]))
                if len(last) == 1 and last[0][2] == "full" and _PRINT.fullmatch(lines[-1].strip().rstrip(";")):
                    result.append((-1, last[0][1], "tail"))
        if not self.printers and "store(" not in script:
            return result
        position = 1
        for raw in script.splitlines():
            line = raw.strip()
            if not line:
                continue
            saved = _SAVED.fullmatch(line) if position else None
            if saved:
                self.printers.discard(saved[2])
                if _PRINTER.fullmatch(saved[3]) and len(self.printers) < 32:
                    self.printers.add(saved[2])
                continue
            # Saving an unrelated value must not erase a known poll printer.
            # Unknown keys may replace any printer. An invocation still needs
            # a typed response and matching native process before it counts.
            for write in _STORE_CALL.finditer(line):
                target = _LITERAL_KEY.match(line, write.end())
                if not target:
                    self.printers.clear()
                    break
                self.printers.discard(target[2])
            use = _INVOKE.fullmatch(line)
            if use and use[2] in self.printers:
                result.append((position, int(use[3]), "pair"))
                if position:
                    position += 1
            else:
                position = 0
        return result

    def complete(self, item, started, finished):
        pid = str(item.get("process_id") or "")
        if not pid.isascii() or not pid.isdigit() or len(pid) > 18:
            return
        pid = int(pid)
        if pid in self.completed:
            self.completed[pid] = None  # reused process identifier
        elif type(started) is int and type(finished) is int and started <= finished:
            text = item.get("aggregated_output")
            digest = _digest(text).digest() if isinstance(text, str) and text else None
            self.completed[pid] = (started, finished, item.get("exit_code"), digest)

    def _prefix(self, output, call):
        # A wrapper may print its session ID followed by a first chunk. A
        # later suffix only counts if both halves reproduce the native output.
        if len(output) != 3 or not all(isinstance(x, dict) for x in output[1:]):
            return
        raw = output[1].get("text")
        if not isinstance(raw, str) or len(raw) > 80 or not raw.startswith("{"):
            return
        data = _decode(raw)
        text = output[2].get("text")
        if (isinstance(data, dict) and set(data) == {"session"} and type(data["session"]) is int
                and isinstance(text, str) and text and call["start"] is not None and call["end"] is not None):
            self.prefixes[data["session"]] = call["start"], call["end"], _digest(text)

    def _verify(self, call, raw, pid, how):
        if how in ("full", "tail"):
            receipt = _decode(raw)
            if not isinstance(receipt, dict):
                return None
            chunk = receipt.get("chunk_id")
            if (not isinstance(chunk, str) or not chunk or chunk in self.chunks
                    or type(receipt.get("wall_time_seconds")) not in (int, float)
                    or (type(receipt.get("exit_code")) is not int and receipt.get("session_id") != pid)):
                return None
            if how == "tail":
                done = self.completed.get(pid)
                if (not done or call["start"] is None or call["end"] is None or done[0] > call["start"]
                        or done[1] > call["end"] or type(done[2]) is not int or receipt.get("exit_code") != done[2]):
                    return None
            self.chunks.add(chunk)
            return "full"
        process = self.completed.get(pid)
        if not process or call["start"] is None or call["end"] is None:
            return None
        start, end, code, digest = process
        if start > call["start"] or end > call["end"]:
            return None
        if how == "output":
            if not raw or not digest:
                return None
            if _digest(raw).digest() == digest:
                return "output"
            prefix = self.prefixes.get(pid)
            if prefix and prefix[0] <= start <= prefix[1] <= call["start"]:
                combined = prefix[2].copy()
                combined.update(raw.encode("utf-8", "surrogatepass"))
                if combined.digest() == digest:
                    return "output"
            return None
        entry = _decode(raw)
        if how == "pair":
            if not (isinstance(entry, list) and len(entry) == 2 and isinstance(entry[1], str)):
                return None
            entry = entry[0]
        if isinstance(how, tuple):
            key, field = how
            if (not isinstance(entry, dict) or set(entry) != {key, field}
                    or type(entry[key]) is not int or entry[key] != pid):
                return None
            entry = entry[field]
        return "exit" if type(entry) is int and type(code) is int and entry == code else None

    def match(self, call, output):
        if not isinstance(output, list) or not output or not isinstance(output[0], dict):
            return
        header = output[0].get("text")
        if not isinstance(header, str) or not header.startswith("Script completed\n"):
            return
        if not call["polls"]:
            self._prefix(output, call)
            return
        for index, pid, how in call["polls"]:
            if not index or index >= len(output) or not isinstance(output[index], dict):
                continue
            raw = output[index].get("text")
            if not isinstance(raw, str):
                continue
            proof = self._verify(call, raw, pid, how)
            if proof:
                self.totals[proof] += 1
                yield proof
