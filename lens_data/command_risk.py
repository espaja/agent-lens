"""Deterministic read-only shell chain and pipeline command risk analyzer.

Never executes commands, never expands shell expressions, and never relies on
exit-code diagnostic classifiers such as `_is_benign_probe_command`.
Advisory risk metadata only — never used as an execution authorization mechanism.
"""

from __future__ import annotations

import os
import pathlib
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .schema import _decode_ansic_escape, _scrub_pem_keys, scrub_sensitive_text

MAX_COMMAND_CHARS = 8192
MAX_FALLBACK_SCAN_CHARS = 512 * 1024
MAX_SEGMENTS = 24
MAX_SEGMENT_DISPLAY_CHARS = 180

_RISK_RANK: Dict[str, int] = {
    "safe": 1,
    "exec": 2,
    "unknown": 3,
    "write": 4,
    "danger": 5,
}

_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
_DEV_NULL_TARGETS = frozenset({"/dev/null", "&1", "&2", "&-"})
_SENSITIVE_TARGET_RE = re.compile(
    r"(?:^|/)(?:(?:\.env(?:\.[^/\s]+)?|id_rsa|id_ed25519|ledger\.db|\.git/config)(?:\s|$)|(?:\.ssh/|\.aws/|\.gnupg/|etc/))",
    re.IGNORECASE,
)
_ROOT_OR_HOME_RE = re.compile(r"^(?:/+|~/?|\$HOME/?|\$\{HOME\}/?|\.\./?|\*)$")
_REDIR_TARGET_SCAN_RE = re.compile(r">{1,2}\|?\s*(?:'([^'\n]+)'|\"([^\"\n]+)\"|([^\s;|&'\">]+))")
_CHAIN_SPLIT_RE = re.compile(r"[\n;]|&&|\|\|")
_STAGE_SPLIT_RE = re.compile(r"\|\&?|\&")
_SHELL_TOKEN_RE = re.compile(r"'[^'\n]*'|\"(?:\\.|[^\"\\\n])*\"|[^\s]+")
_SHELL_EXEC_RE = re.compile(r"^(?:ba|z|da|k)?sh$")
_DROP_TABLE_RE = re.compile(r"\bDROP\s+TABLE\b", re.IGNORECASE)


def _strip_outer_quotes(tok: str) -> str:
    if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ("'", '"'):
        return tok[1:-1]
    return tok


def _scan_fallback_danger(text: str) -> Optional[str]:
    """Guaranteed O(N) linear-time fallback danger scan over bounded oversized/complex commands."""
    # 1. Single linear pass over redirections (handles >log>.env, >'some dir/.env', >".env")
    for m_red in _REDIR_TARGET_SCAN_RE.finditer(text):
        target = m_red.group(1) or m_red.group(2) or m_red.group(3) or ""
        if target and _SENSITIVE_TARGET_RE.search(target):
            return "sensitive_file_redirect"

    # 2. Single linear pass over chains and pipeline stages (zero unbounded regex backtracking)
    for chain in _CHAIN_SPLIT_RE.split(text):
        if not chain.strip():
            continue
        stages = _STAGE_SPLIT_RE.split(chain) if ("|" in chain or "&" in chain) else [chain]
        prev_is_fetcher = False
        for stage in stages:
            raw_toks = _SHELL_TOKEN_RE.findall(stage)
            if not raw_toks:
                prev_is_fetcher = False
                continue
            toks = [_strip_outer_quotes(t) for t in raw_toks]
            # Strip leading env assignments and wrappers (`env`, `command`, `nohup`, `timeout N`)
            idx = 0
            while idx < len(toks):
                w = toks[idx]
                if _ENV_ASSIGN_RE.match(w):
                    idx += 1
                    continue
                base_w = os.path.basename(w) if "/" in w else w
                if base_w in ("env", "command", "nohup"):
                    idx += 1
                    continue
                if base_w in ("sudo", "su", "doas"):
                    return "privilege_escalation"
                break
            if idx >= len(toks):
                prev_is_fetcher = False
                continue
            head = os.path.basename(toks[idx]) if "/" in toks[idx] else toks[idx]
            rest = toks[idx + 1 :]

            if prev_is_fetcher and _SHELL_EXEC_RE.fullmatch(head):
                return "network_pipe_exec"
            prev_is_fetcher = head in ("curl", "wget")

            if head == "rm":
                flags: List[str] = []
                for t in rest:
                    if t == "--":
                        break
                    if t.startswith("-") and len(t) > 1:
                        flags.append(t)
                has_r = any(t == "--recursive" or (not t.startswith("--") and ("r" in t[1:] or "R" in t[1:])) for t in flags)
                has_f = any(t == "--force" or (not t.startswith("--") and "f" in t[1:]) for t in flags)
                if has_r and has_f:
                    return "rm_recursive_force"
            elif head == "git":
                sub = ""
                sub_rest: List[str] = []
                gi = 0
                while gi < len(rest):
                    gt = rest[gi]
                    if gt in ("-C", "-c", "--git-dir", "--work-tree"):
                        gi += 2
                        continue
                    if gt.startswith("-"):
                        gi += 1
                        continue
                    sub = gt
                    sub_rest = rest[gi + 1 :]
                    break
                if sub == "push" and any(a in ("-f", "--force", "--force-with-lease") or a.startswith("--force") for a in sub_rest):
                    return "git_force_push"
                if sub == "reset" and "--hard" in sub_rest:
                    return "git_reset_hard"
                if sub == "clean" and any(a.startswith("-") and not a.startswith("--") and "f" in a[1:] for a in sub_rest):
                    return "git_clean_force"
            elif head == "chmod":
                if any(a.startswith("-") and not a.startswith("--") and "R" in a[1:] for a in rest) and any("777" in a for a in rest):
                    return "perm_recursive_unsafe"
            elif head == "sqlite3":
                if any("ledger.db" in a for a in rest) or _DROP_TABLE_RE.search(stage):
                    return "db_destructive"
            elif head == "sed":
                clean_rest = [a.rstrip(")\"`'") if a.endswith((")", '"', "`")) else a for a in rest]
                if any(_SENSITIVE_TARGET_RE.search(t) for t in _sed_write_targets(clean_rest)):
                    return "sensitive_file_mutation"
                if _sed_is_in_place(clean_rest) and any(_SENSITIVE_TARGET_RE.search(a) for a in clean_rest if not a.startswith("-")):
                    return "sensitive_file_mutation"
    return None

_SAFE_COMMANDS = frozenset({
    "cd", "pwd", "ls", "ll", "la", "cat", "head", "tail", "rg", "grep", "egrep", "fgrep",
    "fd", "wc", "sort", "uniq", "cut", "tr", "diff", "stat", "file", "which", "whereis",
    "type", "echo", "printf", "env", "printenv", "uname", "date", "whoami", "id", "true",
    "false", "test", "[", "basename", "dirname", "realpath", "readlink", "tree", "du", "df",
    "ps", "lsof", "jq", "awk", "less", "more", "nl", "fold", "rev", "column",
})
_SAFE_GIT_SUBCOMMANDS = frozenset({
    "status", "log", "diff", "show", "rev-parse", "ls-files", "grep", "blame",
    "describe", "show-ref", "merge-base", "cat-file", "shortlog", "rev-list",
})
_GIT_BRANCH_READ_FLAGS = frozenset({
    "-a", "--all", "-r", "--remotes", "-v", "-vv", "--verbose", "-l", "--list",
    "--show-current", "--merged", "--no-merged", "--contains", "--no-contains",
    "--abbrev", "--no-abbrev", "--color", "--no-color", "--column", "--no-column",
    "-i", "--ignore-case",
})
_GIT_BRANCH_READ_VALUE_FLAGS = frozenset({"--sort", "--format", "--points-at", "--merged", "--no-merged", "--contains", "--no-contains"})
_GIT_REMOTE_READ_SUBS = frozenset({"show", "get-url"})
_WRITE_GIT_SUBCOMMANDS = frozenset({
    "add", "apply", "checkout", "cherry-pick", "commit", "merge", "mv", "rebase",
    "restore", "rm", "stash", "switch", "tag", "am", "pull", "fetch", "init", "clone",
})
_WRITE_COMMANDS = frozenset({
    "mv", "cp", "rm", "rmdir", "mkdir", "touch", "tee", "patch", "ln", "chmod", "chown",
    "tar", "unzip", "zip", "gzip", "gunzip", "truncate", "install", "rsync", "scp",
})
_EXEC_COMMANDS = frozenset({
    "cmake", "ctest", "ninja", "make", "cargo", "rustc", "go", "npm", "npx", "pnpm", "yarn",
    "bun", "node", "deno", "python", "python3", "pytest", "pip", "pip3", "uv", "poetry",
    "bash", "sh", "zsh", "dash", "fish", "ruby", "perl", "php", "java", "javac", "mvn",
    "gradle", "dotnet", "swift", "clang", "gcc", "g++", "cc", "docker", "podman", "kubectl",
    "helm", "terraform", "ssh", "curl", "wget", "ast-grep", "tsc", "vite", "eslint", "ruff",
    "mypy", "playwright", "vitest", "jest", "xcodebuild", "bazel", "buck2", "just", "task",
})
_DESTRUCTIVE_SYS_COMMANDS = frozenset({
    "dd", "mkfs", "fdisk", "diskutil", "shutdown", "reboot", "halt", "poweroff", "kill", "killall", "pkill",
})
_SHELL_INTERPRETERS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "python", "python3", "node", "perl", "ruby"})
_NETWORK_FETCHERS = frozenset({"curl", "wget"})
_WRAPPER_COMMANDS = frozenset({"env", "command", "builtin", "time", "nohup", "nice", "timeout", "xargs"})


def _fold_shell_continuations(raw: str) -> str:
    """Strictly linear O(N) POSIX shell line-continuation folding prior to lexical recognition.

    Removes `\\<LF>` and `\\<CRLF>` everywhere outside single-quoted `'...'` and ANSI-C `$'...'`
    literals so split compound tokens (e.g. `$\\\n'...'`, `$\\\n(...)`, `>\\\n>`, `&\\\n&`)
    are recognized accurately before chain or word tokenization.
    """
    if "\\\n" not in raw and "\\\r\n" not in raw:
        return raw
    out: List[str] = []
    in_single = False
    in_double = False
    in_ansic = False
    prev_dollar = False
    paren_depth = 0
    dq_resume_depths: List[int] = []
    n = len(raw)
    i = 0
    while i < n:
        ch = raw[i]
        if in_single:
            out.append(ch)
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_ansic:
            if ch == "\\" and i + 1 < n:
                out.append(raw[i : i + 2])
                i += 2
                continue
            out.append(ch)
            if ch == "'":
                in_ansic = False
            i += 1
            continue
        if in_double:
            if ch == "\\" and i + 1 < n:
                nxt = raw[i + 1]
                if nxt == "\n":
                    i += 2
                    continue
                if nxt == "\r" and i + 2 < n and raw[i + 2] == "\n":
                    i += 3
                    continue
                out.append(raw[i : i + 2])
                i += 2
                continue
            if ch == "$" and i + 1 < n and raw[i + 1] == "(":
                dq_resume_depths.append(paren_depth)
                paren_depth += 1
                in_double = False
                out.append("$(")
                i += 2
                continue
            out.append(ch)
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            nxt = raw[i + 1]
            if nxt == "\n":
                # Keep prev_dollar intact so `$\\\n'...'` still forms ANSI-C `$'...'`
                i += 2
                continue
            if nxt == "\r" and i + 2 < n and raw[i + 2] == "\n":
                i += 3
                continue
            out.append(raw[i : i + 2])
            prev_dollar = False
            i += 2
            continue
        if ch == "(" and prev_dollar:
            paren_depth += 1
            out.append("(")
            prev_dollar = False
            i += 1
            continue
        if ch == "(":
            paren_depth += 1
            out.append("(")
            prev_dollar = False
            i += 1
            continue
        if ch == ")":
            paren_depth = max(0, paren_depth - 1)
            if dq_resume_depths and paren_depth == dq_resume_depths[-1]:
                dq_resume_depths.pop()
                in_double = True
            out.append(")")
            prev_dollar = False
            i += 1
            continue
        if ch == "#" and (i == 0 or raw[i - 1] in (" ", "\t", "\v", "\f", "\n", "\r", ";", "|", "&", "(")):
            nl = raw.find("\n", i)
            if nl < 0:
                out.append(raw[i:])
                break
            out.append(raw[i:nl])
            prev_dollar = False
            i = nl
            continue
        if ch == "'":
            out.append("'")
            if prev_dollar:
                in_ansic = True
                prev_dollar = False
            else:
                in_single = True
            i += 1
            continue
        if ch == '"':
            out.append('"')
            in_double = True
            prev_dollar = False
            i += 1
            continue
        out.append(ch)
        prev_dollar = (ch == "$" and not prev_dollar)
        i += 1
    return "".join(out)


def _tokenize_shell_chains(raw: str) -> Tuple[List[Tuple[str, str]], bool]:
    """Split shell command into (leading_operator, segment_text) tuples without executing anything."""
    raw = _fold_shell_continuations(raw)
    segments: List[Tuple[str, str]] = []
    buf: List[str] = []
    cur_op = ""
    in_single = False
    in_double = False
    in_ansic = False
    escaped = False
    paren_depth = 0
    dq_resume_depths: List[int] = []
    has_complex = False

    n = len(raw)
    i = 0
    while i < n:
        ch = raw[i]
        nxt = raw[i + 1] if i + 1 < n else ""

        if escaped:
            buf.append(ch)
            escaped = False
            i += 1
            continue

        if in_single:
            buf.append(ch)
            if ch == "'":
                in_single = False
            i += 1
            continue

        if in_ansic:
            if ch == "\\" and i + 1 < n:
                buf.append(ch)
                buf.append(nxt)
                i += 2
                continue
            buf.append(ch)
            if ch == "'":
                in_ansic = False
            i += 1
            continue

        if ch == "\\":
            if nxt == "\r" and i + 2 < n and raw[i + 2] == "\n":
                buf.append("\\\r\n")
                i += 3
                continue
            buf.append(ch)
            escaped = True
            i += 1
            continue

        if in_double:
            if ch == "`":
                has_complex = True
                buf.append(ch)
                i += 1
                continue
            if ch == "$" and nxt == "(":
                has_complex = True
                dq_resume_depths.append(paren_depth)
                paren_depth += 1
                in_double = False
                buf.append("$(")
                i += 2
                continue
            buf.append(ch)
            if ch == '"':
                in_double = False
            i += 1
            continue

        if ch == "#" and (i == 0 or raw[i - 1] in (" ", "\t", "\v", "\f", "\n", "\r", ";", "|", "&", "(")):
            nl = raw.find("\n", i)
            if nl < 0:
                break
            i = nl
            continue
        if ch == "$" and nxt == "'":
            in_ansic = True
            buf.append("$'")
            i += 2
            continue
        if ch == "'":
            in_single = True
            buf.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            buf.append(ch)
            i += 1
            continue
        if ch == "`":
            has_complex = True
            buf.append(ch)
            i += 1
            continue
        if ch == "$" and nxt == "(":
            has_complex = True
            paren_depth += 1
            buf.append("$(")
            i += 2
            continue
        if ch in ("<", ">") and nxt == "(":
            has_complex = True
            paren_depth += 1
            buf.append(ch + "(")
            i += 2
            continue
        if ch == "<" and nxt == "<":
            has_complex = True
            buf.append("<<")
            i += 2
            continue
        if ch == "(":
            has_complex = True
            paren_depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch == ")":
            paren_depth = max(0, paren_depth - 1)
            if dq_resume_depths and paren_depth == dq_resume_depths[-1]:
                dq_resume_depths.pop()
                in_double = True
            buf.append(ch)
            i += 1
            continue

        if paren_depth == 0:
            if ch == "\n":
                seg = "".join(buf).strip()
                if seg:
                    segments.append((cur_op, seg))
                    cur_op = ";"
                buf = []
                i += 1
                continue

            matched_op = ""
            if ch == "&" and nxt == "&":
                matched_op = "&&"
            elif ch == "|" and nxt == "|":
                matched_op = "||"
            elif ch == "|" and nxt == "&":
                matched_op = "|&"
            elif ch == ";":
                matched_op = ";"
            elif ch == "|":
                matched_op = "|"
            elif ch == "&" and nxt == ">":
                # Output redirection `&>` or `&>>`, NOT a chain separator
                matched_op = ""
            elif ch == "&" and (i == 0 or raw[i - 1] not in (">", "<")):
                matched_op = "&"

            if matched_op:
                seg = "".join(buf).strip()
                if seg:
                    segments.append((cur_op, seg))
                buf = []
                cur_op = matched_op
                i += len(matched_op)
                continue

        buf.append(ch)
        i += 1

    tail = "".join(buf).strip()
    if tail:
        segments.append((cur_op, tail))

    unbalanced = in_single or in_double or in_ansic or escaped or paren_depth > 0
    return segments, (has_complex or unbalanced)


def _split_words_and_redirections(segment: str) -> Tuple[List[str], List[str], bool]:
    """Quote-aware tokenizer extracting command words and unquoted output-redirection targets.

    Handles both spaced (`echo ok > .env`) and adjacent (`echo ok>.env`, `cmd 2>>err.log`,
    `cmd &>/tmp/out`) output redirections while ignoring `>` inside single/double quotes.
    """
    segment = _fold_shell_continuations(segment)
    tokens: List[Tuple[str, str]] = []  # ("word"|"redir_out"|"redir_in", text)
    cur: List[str] = []
    in_s = in_d = in_ansic = esc = False
    n = len(segment)
    i = 0

    def _flush_word() -> None:
        if cur:
            tokens.append(("word", "".join(cur)))
            cur.clear()

    while i < n:
        ch = segment[i]
        nxt = segment[i + 1] if i + 1 < n else ""

        if esc:
            cur.append(ch)
            esc = False
            i += 1
            continue
        if in_s:
            if ch == "'":
                in_s = False
            else:
                cur.append(ch)
            i += 1
            continue
        if in_ansic:
            if ch == "'":
                in_ansic = False
                i += 1
            elif ch == "\\":
                dec_ch, next_i = _decode_ansic_escape(segment, i)
                cur.append(dec_ch)
                i = next_i
            else:
                cur.append(ch)
                i += 1
            continue
        if in_d:
            if ch == "\\":
                if nxt == "\n":
                    i += 2
                    continue
                if nxt == "\r" and i + 2 < n and segment[i + 2] == "\n":
                    i += 3
                    continue
                esc = True
                i += 1
                continue
            if ch == '"':
                in_d = False
            else:
                cur.append(ch)
            i += 1
            continue
        if ch == "\\":
            # POSIX shell line continuation (`\<LF>` / `\<CRLF>`) is erased before tokenization
            if nxt == "\n":
                i += 2
                continue
            if nxt == "\r" and i + 2 < n and segment[i + 2] == "\n":
                i += 3
                continue
            esc = True
            i += 1
            continue
        if ch == "#" and (i == 0 or segment[i - 1] in (" ", "\t", "\v", "\f", "\n", "\r", ";", "|", "&", "(")):
            nl = segment.find("\n", i)
            if nl < 0:
                break
            i = nl
            continue
        if ch == "$" and nxt == "'":
            in_ansic = True
            i += 2
            continue
        if ch == "'":
            in_s = True
            i += 1
            continue
        if ch == '"':
            in_d = True
            i += 1
            continue

        if ch.isspace():
            _flush_word()
            i += 1
            continue

        # Unquoted output redirections: `>`, `>>`, `>|`, `>&`, `&>`, `&>>`, `2>`, `1>>`, etc.
        if ch == "&" and nxt == ">":
            _flush_word()
            op = "&>>" if (i + 2 < n and segment[i + 2] == ">") else "&>"
            tokens.append(("redir_out", op))
            i += len(op)
            continue
        if ch == ">":
            # If cur is purely an fd number like "1" or "2", attach it to the redirection instead of leaving as arg
            if cur and "".join(cur).isdigit():
                fd_prefix = "".join(cur)
                cur.clear()
            else:
                _flush_word()
                fd_prefix = ""
            if nxt == ">":
                tokens.append(("redir_out", fd_prefix + ">>"))
                i += 2
            elif nxt == "|":
                tokens.append(("redir_out", fd_prefix + ">|"))
                i += 2
            elif nxt == "&":
                tokens.append(("redir_out", fd_prefix + ">&"))
                i += 2
            else:
                tokens.append(("redir_out", fd_prefix + ">"))
                i += 1
            continue
        if ch == "<":
            if cur and "".join(cur).isdigit():
                cur.clear()
            else:
                _flush_word()
            if nxt == ">":
                # Read-write redirection `<>` opens file for writing too
                tokens.append(("redir_out", "<>"))
                i += 2
            else:
                tokens.append(("redir_in", "<"))
                i += 1
            continue

        cur.append(ch)
        i += 1

    _flush_word()

    words: List[str] = []
    write_targets: List[str] = []
    idx = 0
    while idx < len(tokens):
        kind, val = tokens[idx]
        if kind == "redir_out":
            target = ""
            if idx + 1 < len(tokens) and tokens[idx + 1][0] == "word":
                target = tokens[idx + 1][1]
                idx += 2
            else:
                idx += 1
            if val.endswith(">&"):
                if target in ("1", "2", "-"):
                    continue
                if target:
                    write_targets.append("&" + target)
                continue
            write_targets.append(target)
            continue
        if kind == "redir_in":
            idx += 2 if (idx + 1 < len(tokens) and tokens[idx + 1][0] == "word") else 1
            continue
        words.append(val)
        idx += 1

    return words, write_targets, (in_s or in_d or in_ansic or esc)


def _strip_wrappers(words: Sequence[str]) -> Tuple[str, List[str], Optional[Tuple[str, str]]]:
    """Strip leading env assignments and safe wrappers; flag sudo/eval immediately."""
    idx = 0
    n = len(words)
    while idx < n and _ENV_ASSIGN_RE.match(words[idx]):
        idx += 1
    while idx < n:
        head = pathlib.PurePosixPath(words[idx]).name
        if head in ("sudo", "su", "doas"):
            return head, list(words[idx + 1 :]), ("danger", "privilege_escalation")
        if head == "eval":
            return head, list(words[idx + 1 :]), ("danger", "dynamic_eval")
        if head in _WRAPPER_COMMANDS:
            idx += 1
            if head == "timeout":
                while idx < n and words[idx].startswith("-"):
                    idx += 1
                if idx < n and re.match(r"^\d+(?:\.\d+)?[smhd]?$", words[idx]):
                    idx += 1
            elif head == "env":
                while idx < n and (words[idx].startswith("-") or _ENV_ASSIGN_RE.match(words[idx])):
                    idx += 1
            elif head in ("nice", "xargs"):
                while idx < n and words[idx].startswith("-"):
                    idx += 2 if words[idx] in ("-n", "-I", "-P", "-L", "-d") else 1
            else:
                while idx < n and words[idx].startswith("-"):
                    idx += 1
            continue
        return head, list(words[idx + 1 :]), None
    return "", [], None


def _analyze_redirections(write_targets: Sequence[str]) -> Tuple[bool, bool]:
    """Return (has_non_null_write_redirect, touches_sensitive_target)."""
    wrote = False
    sensitive = False
    for raw_t in write_targets:
        target = str(raw_t or "").strip().strip("'\"")
        if not target or target in _DEV_NULL_TARGETS:
            continue
        wrote = True
        if _SENSITIVE_TARGET_RE.search(target):
            sensitive = True
    return wrote, sensitive


def _git_branch_is_read_only(rest: Sequence[str]) -> bool:
    """Only classify `git branch` as read-only when strictly listing/inspecting branches."""
    i = 0
    n = len(rest)
    while i < n:
        tok = rest[i]
        if tok in _GIT_BRANCH_READ_FLAGS:
            i += 1
            continue
        if tok in _GIT_BRANCH_READ_VALUE_FLAGS:
            i += 2
            continue
        if any(tok.startswith(f + "=") for f in _GIT_BRANCH_READ_VALUE_FLAGS):
            i += 1
            continue
        if tok.startswith("--color=") or tok.startswith("--abbrev="):
            i += 1
            continue
        # Any mutation flag (-D, -d, -m, -M, -c, -f, -u, --set-upstream-to) OR positional branch name mutates!
        return False
    return True


def _git_remote_is_read_only(rest: Sequence[str]) -> bool:
    if not rest:
        return True
    first = rest[0]
    if first in ("-v", "--verbose"):
        return len(rest) == 1
    if first in _GIT_REMOTE_READ_SUBS:
        return True
    return False


def _parse_sed_expr_write_targets(expr: str, targets: List[str]) -> None:
    """Strictly monotonic single-pass O(N) scanner extracting `w`/`W` and `s///...w` targets."""
    if "w" not in expr and "W" not in expr:
        return
    n = len(expr)
    i = 0

    def _skip_delimited(pos: int, delim: str, *, allow_charclass: bool = False) -> Tuple[int, bool]:
        """Advance monotonically to right after unescaped delim. Returns (next_pos, found_delim)."""
        while pos < n:
            c = expr[pos]
            if c == "\\":
                pos += 2 if pos + 1 < n else 1
                continue
            if c == delim:
                return pos + 1, True
            if c == "\n":
                return pos, False
            if allow_charclass and c == "[":
                pos += 1
                if pos < n and expr[pos] == "^":
                    pos += 1
                if pos < n and expr[pos] == "]":
                    pos += 1
                while pos < n and expr[pos] != "]":
                    if expr[pos] == "\n":
                        return pos, False
                    if expr[pos] == "[" and pos + 1 < n and expr[pos + 1] in (":", ".", "="):
                        close_pair = expr[pos + 1] + "]"
                        pos += 2
                        while pos < n and expr[pos] != "\n":
                            if expr[pos : pos + 2] == close_pair:
                                pos += 2
                                break
                            pos += 1
                        continue
                    pos += 1
                if pos < n:
                    pos += 1
                continue
            pos += 1
        return n, False

    def _read_write_target(pos: int) -> Tuple[str, int]:
        while pos < n and expr[pos] in (" ", "\t"):
            pos += 1
        start = pos
        while pos < n and expr[pos] not in ("\n", "\r", ";", "}"):
            pos += 1
        return expr[start:pos].strip(), pos

    while i < n:
        while i < n and expr[i] in (" ", "\t", "\r", "\n", ";", "{", "}"):
            i += 1
        if i >= n:
            break
        if expr[i] == "#":
            nl = expr.find("\n", i)
            i = n if nl < 0 else nl + 1
            continue
        # Skip optional sed address(es): line numbers, `~`, `+`, `$`, `/regex/`, `\<d>regex<d>`, `,`, `!`
        while i < n:
            c = expr[i]
            if c in (" ", "\t", ",", "!", "~", "+", "$"):
                i += 1
                continue
            if c.isdigit():
                while i < n and expr[i].isdigit():
                    i += 1
                continue
            if c == "/":
                i, _ = _skip_delimited(i + 1, "/", allow_charclass=True)
                while i < n and expr[i] in ("I", "M"):
                    i += 1
                continue
            if c == "\\" and i + 1 < n and expr[i + 1] not in ("\n", "\r"):
                delim = expr[i + 1]
                i, _ = _skip_delimited(i + 2, delim, allow_charclass=True)
                while i < n and expr[i] in ("I", "M"):
                    i += 1
                continue
            break
        if i >= n:
            break
        if expr[i] in ("{", "}", ";", "\n", "\r"):
            i += 1
            continue

        cmd = expr[i]
        if cmd == "s" and i + 1 < n and expr[i + 1] not in ("\n", "\r", "\\"):
            delim = expr[i + 1]
            p1, ok1 = _skip_delimited(i + 2, delim, allow_charclass=True)
            if not ok1:
                i = max(p1, i + 1)
                continue
            p2, ok2 = _skip_delimited(p1, delim, allow_charclass=False)
            if not ok2:
                i = max(p2, i + 1)
                continue
            i = p2
            while i < n and expr[i] in (" ", "\t", "g", "i", "I", "p", "e", "m", "M", "0", "1", "2", "3", "4", "5", "6", "7", "8", "9"):
                i += 1
            if i < n and expr[i] == "w":
                tgt, i = _read_write_target(i + 1)
                if tgt:
                    targets.append(tgt)
            while i < n and expr[i] not in (";", "\n", "}"):
                i += 1
            continue

        if cmd == "y" and i + 1 < n and expr[i + 1] not in ("\n", "\r", "\\"):
            delim = expr[i + 1]
            p1, ok1 = _skip_delimited(i + 2, delim, allow_charclass=False)
            if not ok1:
                i = max(p1, i + 1)
                continue
            p2, _ = _skip_delimited(p1, delim, allow_charclass=False)
            i = max(p2, i + 1)
            continue

        if cmd in ("w", "W"):
            tgt, i = _read_write_target(i + 1)
            if tgt:
                targets.append(tgt)
            while i < n and expr[i] not in ("\n", ";", "}"):
                i += 1
            continue

        i += 1
        while i < n and expr[i] not in (";", "\n", "}", "{"):
            i += 1


def _sed_write_targets(args: Sequence[str]) -> List[str]:
    exprs: List[str] = []
    positional: List[str] = []
    saw_script_opt = False
    saw_separate_i = False
    idx = 0
    n_args = len(args)
    while idx < n_args:
        a = args[idx]
        if not a:
            idx += 1
            continue
        if a == "--":
            positional.extend(args[idx + 1 :])
            break
        if a in ("-e", "--expression"):
            saw_script_opt = True
            if idx + 1 < n_args:
                exprs.append(args[idx + 1])
                idx += 2
            else:
                idx += 1
            continue
        if a.startswith("--expression="):
            saw_script_opt = True
            exprs.append(a[len("--expression=") :])
            idx += 1
            continue
        if a in ("-f", "--file"):
            saw_script_opt = True
            idx += 2
            continue
        if a.startswith("--file="):
            saw_script_opt = True
            idx += 1
            continue
        if a == "--line-length":
            idx += 2
            continue
        if a.startswith("--line-length="):
            idx += 1
            continue
        if a == "-l":
            # GNU `-l N` consumes a numeric line-length operand; BSD `-l` is a standalone boolean flag
            idx += 2 if (idx + 1 < n_args and args[idx + 1].isdigit()) else 1
            continue
        if a == "--in-place" or a.startswith("--in-place="):
            idx += 1
            continue
        if a.startswith("--"):
            # Skip GNU long boolean flags (`--quiet`, `--silent`, `--regexp-extended`, `--posix`, etc.)
            idx += 1
            continue
        if a.startswith("-") and not a.startswith("--") and len(a) > 1:
            short = a[1:]
            # Walk short option cluster left-to-right stopping at operand-taking flags (`e`, `f`, `i`, `I`, GNU `l N`)
            handled_cluster = False
            for pos, ch in enumerate(short):
                if ch == "e":
                    saw_script_opt = True
                    if pos + 1 < len(short):
                        exprs.append(short[pos + 1 :])
                        idx += 1
                    elif idx + 1 < n_args:
                        exprs.append(args[idx + 1])
                        idx += 2
                    else:
                        idx += 1
                    handled_cluster = True
                    break
                if ch == "f":
                    saw_script_opt = True
                    idx += 1 if (pos + 1 < len(short)) else 2
                    handled_cluster = True
                    break
                if ch == "l":
                    if pos + 1 < len(short):
                        if short[pos + 1 :].isdigit():
                            idx += 1
                            handled_cluster = True
                            break
                        # BSD `-l` boolean flag followed by other short flags (e.g. `-li`, `-ln`)
                        continue
                    idx += 2 if (idx + 1 < n_args and args[idx + 1].isdigit()) else 1
                    handled_cluster = True
                    break
                if ch in ("i", "I"):
                    if pos + 1 == len(short):
                        saw_separate_i = True
                    idx += 1
                    handled_cluster = True
                    break
            if not handled_cluster:
                idx += 1
            continue
        positional.append(a)
        idx += 1

    if not saw_script_opt and positional:
        first_pos = positional[0]
        probe_first: List[str] = []
        _parse_sed_expr_write_targets(first_pos, probe_first)
        # Handle BSD `sed -i/-I <backup_ext> <script> <file>` without misreading GNU `sed -i <script> <file>`
        if (
            saw_separate_i
            and len(positional) >= 2
            and not probe_first
            and not any(ch in first_pos for ch in ("/", ";", " ", "\t", "\n", "{", "}"))
        ):
            exprs.append(positional[1])
        else:
            exprs.append(first_pos)

    targets: List[str] = []
    for expr in exprs:
        if expr:
            _parse_sed_expr_write_targets(expr, targets)
    return targets


def _sed_is_in_place(args: Sequence[str]) -> bool:
    """Detect `-i`, `-I` (BSD), `--in-place`, and combined short options like `-ni`, `-Ei`, `-lI`, `-zEi.bak`."""
    idx = 0
    n_args = len(args)
    while idx < n_args:
        a = args[idx]
        if a == "--":
            break
        if a in ("-e", "--expression", "-f", "--file", "--line-length"):
            idx += 2
            continue
        if a == "-l":
            idx += 2 if (idx + 1 < n_args and args[idx + 1].isdigit()) else 1
            continue
        if a == "--in-place" or a.startswith("--in-place="):
            return True
        if a.startswith("--"):
            idx += 1
            continue
        if a.startswith("-") and not a.startswith("--") and len(a) > 1:
            short = a[1:]
            for pos, ch in enumerate(short):
                if ch in ("e", "f"):
                    if pos + 1 == len(short):
                        idx += 1
                    break
                if ch == "l":
                    if pos + 1 < len(short):
                        if short[pos + 1 :].isdigit():
                            break
                        continue
                    if idx + 1 < n_args and args[idx + 1].isdigit():
                        idx += 1
                    break
                if ch in ("i", "I"):
                    return True
        idx += 1
    return False


def _sort_output_target(args: Sequence[str]) -> Optional[str]:
    """Return output target if `sort` specifies `-o`, `--output`, or combined short flag like `-uo`/`-ro`."""
    idx = 0
    n_args = len(args)
    while idx < n_args:
        a = args[idx]
        if a == "--":
            break
        if a == "--output":
            return args[idx + 1] if idx + 1 < n_args else ""
        if a.startswith("--output="):
            return a.split("=", 1)[1]
        if a.startswith("-") and not a.startswith("--") and len(a) > 1:
            short = a[1:]
            for pos, ch in enumerate(short):
                if ch in ("t", "k", "T", "S"):
                    if pos + 1 == len(short):
                        idx += 1
                    break
                if ch == "o":
                    if pos + 1 < len(short):
                        return short[pos + 1 :]
                    return args[idx + 1] if idx + 1 < n_args else ""
        idx += 1
    return None


def _classify_segment(segment: str, *, prev_head: str = "", operator: str = "") -> Tuple[str, str, str]:
    """Return (classification, reason_code, resolved_head)."""
    words, write_targets, unbalanced = _split_words_and_redirections(segment)
    head, args, immediate = _strip_wrappers(words)
    if immediate is not None:
        return immediate[0], immediate[1], head

    # Check high-risk pipeline combinations (e.g. curl ... | sh)
    if operator in ("|", "|&") and prev_head in _NETWORK_FETCHERS and head in _SHELL_INTERPRETERS:
        return "danger", "network_pipe_exec", head

    # Run raw regex danger scan when quotes are unbalanced, command is a shell/script wrapper, or contains subshell syntax
    if unbalanced or head in _SHELL_INTERPRETERS or "$(" in segment or "`" in segment:
        if (fb_code := _scan_fallback_danger(segment)) is not None:
            return "danger", fb_code, head

    wrote_redir, sensitive_redir = _analyze_redirections(write_targets)
    if sensitive_redir:
        return "danger", "sensitive_file_redirect", head

    if not head:
        if wrote_redir:
            return "write", "shell_redirect_write", ""
        return ("unknown", "unparsed_segment", "") if unbalanced else ("safe", "env_assignment", "")

    if unbalanced:
        return "unknown", "unbalanced_quotes", head

    # Specific command analyzers
    if head == "rm":
        flags = "".join(a[1:] for a in args if a.startswith("-") and not a.startswith("--"))
        long_flags = {a for a in args if a.startswith("--")}
        targets = [a for a in args if not a.startswith("-")]
        is_recursive = ("r" in flags) or ("R" in flags) or ("--recursive" in long_flags)
        is_force = ("f" in flags) or ("--force" in long_flags)
        if is_recursive and is_force:
            return "danger", "rm_recursive_force", head
        if is_recursive or any(_ROOT_OR_HOME_RE.match(t) or _SENSITIVE_TARGET_RE.search(t) for t in targets):
            return "danger", "rm_destructive", head
        return "write", "file_delete", head

    if head in _DESTRUCTIVE_SYS_COMMANDS:
        return "danger", "system_destructive", head

    if head == "chmod":
        if any(a.startswith("-") and "R" in a for a in args) and any("777" in a for a in args):
            return "danger", "perm_recursive_unsafe", head
        return "write", "file_permission_change", head

    if head == "git":
        sub = ""
        rest: List[str] = []
        i = 0
        while i < len(args):
            tok = args[i]
            if tok in ("-C", "-c", "--git-dir", "--work-tree"):
                i += 2
                continue
            if tok.startswith("-"):
                i += 1
                continue
            sub = tok
            rest = args[i + 1 :]
            break
        if sub == "push" and any(a in ("-f", "--force", "--force-with-lease") or a.startswith("--force") for a in rest):
            return "danger", "git_force_push", head
        if sub == "reset" and "--hard" in rest:
            return "danger", "git_reset_hard", head
        if sub == "clean" and any(a.startswith("-") and "f" in a for a in rest):
            return "danger", "git_clean_force", head
        if sub == "branch":
            if not _git_branch_is_read_only(rest):
                return "write", "git_branch_mutate", head
            return ("write", "shell_redirect_write", head) if wrote_redir else ("safe", "git_read_only", head)
        if sub == "remote":
            if not _git_remote_is_read_only(rest):
                return "write", "git_remote_mutate", head
            return ("write", "shell_redirect_write", head) if wrote_redir else ("safe", "git_read_only", head)
        if sub in _SAFE_GIT_SUBCOMMANDS:
            for idx_r, r_tok in enumerate(rest):
                if r_tok in ("-o", "--output") or r_tok.startswith("--output=") or (r_tok.startswith("-o") and len(r_tok) > 2):
                    out_t = (
                        r_tok.split("=", 1)[1]
                        if r_tok.startswith("--output=")
                        else (r_tok[2:] if r_tok.startswith("-o") and len(r_tok) > 2 else (rest[idx_r + 1] if idx_r + 1 < len(rest) else ""))
                    )
                    if out_t and _SENSITIVE_TARGET_RE.search(out_t):
                        return "danger", "sensitive_file_mutation", head
                    return "write", "git_output_write", head
            return ("write", "shell_redirect_write", head) if wrote_redir else ("safe", "git_read_only", head)
        if sub in _WRITE_GIT_SUBCOMMANDS or sub == "push":
            return "write", f"git_{sub or 'mutate'}", head
        return "exec", "git_command", head

    if head == "find":
        if "-delete" in args:
            return "danger", "find_delete", head
        if any(a in ("-exec", "-execdir", "-ok", "-okdir") for a in args):
            return "exec", "find_exec", head
        for idx_f, a in enumerate(args):
            if a in ("-fprint", "-fprint0", "-fprintf", "-fls"):
                out_t = args[idx_f + 1] if idx_f + 1 < len(args) else ""
                if out_t and _SENSITIVE_TARGET_RE.search(out_t):
                    return "danger", "sensitive_file_mutation", head
                return "write", "find_file_write", head
        return ("write", "shell_redirect_write", head) if wrote_redir else ("safe", "read_only_inspect", head)

    if head == "sed":
        sed_w_targets = _sed_write_targets(args)
        if any(_SENSITIVE_TARGET_RE.search(t) for t in sed_w_targets):
            return "danger", "sensitive_file_mutation", head
        if _sed_is_in_place(args):
            if any(_SENSITIVE_TARGET_RE.search(a) for a in args if not a.startswith("-")):
                return "danger", "sensitive_file_mutation", head
            return "write", "in_place_edit", head
        if sed_w_targets:
            return "write", "sed_file_write", head
        return ("write", "shell_redirect_write", head) if wrote_redir else ("safe", "read_only_stream", head)

    if head == "uniq":
        pos_args: List[str] = []
        i_u = 0
        while i_u < len(args):
            tok_u = args[i_u]
            if tok_u == "--":
                pos_args.extend(args[i_u + 1 :])
                break
            if tok_u in ("-f", "-s", "-w", "--skip-fields", "--skip-chars", "--check-chars"):
                i_u += 2
                continue
            if tok_u.startswith("-") and tok_u != "-":
                i_u += 1
                continue
            pos_args.append(tok_u)
            i_u += 1
        if len(pos_args) >= 2:
            if _SENSITIVE_TARGET_RE.search(pos_args[1]):
                return "danger", "sensitive_file_mutation", head
            return "write", "file_mutation", head
        return ("write", "shell_redirect_write", head) if wrote_redir else ("safe", "read_only_inspect", head)

    if head == "sort":
        sort_out = _sort_output_target(args)
        if sort_out is not None:
            if sort_out and _SENSITIVE_TARGET_RE.search(sort_out):
                return "danger", "sensitive_file_mutation", head
            return "write", "file_mutation", head
        return ("write", "shell_redirect_write", head) if wrote_redir else ("safe", "read_only_inspect", head)

    if head == "awk":
        joined_awk = " ".join(args)
        if "system(" in joined_awk or "| getline" in joined_awk:
            return "exec", "awk_script_exec", head
        if ">" in joined_awk:
            return "write", "awk_file_write", head
        return ("write", "shell_redirect_write", head) if wrote_redir else ("safe", "read_only_inspect", head)

    if head == "sqlite3":
        if any("ledger.db" in a for a in args) or any(re.search(r"\b(?:DROP|DELETE|UPDATE|INSERT|ALTER)\b", a, re.IGNORECASE) for a in args):
            return "danger", "db_destructive", head
        return "exec", "sqlite_query", head

    if head == "cd":
        return ("write", "shell_redirect_write", head) if wrote_redir else ("safe", "dir_change", head)

    if head == "tee":
        if any(_SENSITIVE_TARGET_RE.search(a) for a in args if not a.startswith("-")):
            return "danger", "sensitive_file_mutation", head
        return "write", "log_or_file_write", head

    if head in _WRITE_COMMANDS:
        if any(_SENSITIVE_TARGET_RE.search(a) for a in args):
            return "danger", "sensitive_file_mutation", head
        return "write", "file_mutation", head

    if head in _EXEC_COMMANDS or "/" in (words[0] if words else ""):
        if head in ("npm", "pnpm", "yarn", "cargo", "go", "pytest", "ctest", "jest", "vitest", "playwright"):
            return "exec", "build_or_test_exec", head
        if head in _SHELL_INTERPRETERS:
            return "exec", "script_interpreter", head
        return "exec", "process_exec", head

    if head in _SAFE_COMMANDS:
        return ("write", "shell_redirect_write", head) if wrote_redir else ("safe", "read_only_inspect", head)

    return ("write", "shell_redirect_write", head) if wrote_redir else ("unknown", "unrecognized_command", head)


def analyze_command_risk(command: str, *, truncated: bool = False) -> Dict[str, Any]:
    """Parse and classify a recorded shell command into bounded risk segments."""
    raw = str(command or "").strip()
    if not raw:
        return {
            "parseStatus": "unparsed",
            "highestRisk": "unknown",
            "truncated": bool(truncated),
            "segmentCount": 0,
            "dangerCount": 0,
            "segments": [],
        }

    raw_full = raw[:MAX_FALLBACK_SCAN_CHARS]
    input_truncated = bool(truncated or len(raw) > MAX_COMMAND_CHARS)

    # Use the exact same quote-aware O(N) shell chain tokenizer & segment classifier over raw_full
    # so oversized commands never diverge from short commands or trigger quoted false positives.
    raw_segments, had_complex = _tokenize_shell_chains(raw_full)
    if not raw_segments:
        return {
            "parseStatus": "unparsed",
            "highestRisk": "unknown",
            "truncated": input_truncated,
            "segmentCount": 0,
            "dangerCount": 0,
            "segments": [],
        }

    has_pem = "PRIVATE KEY-----" in raw_full
    overflow = len(raw_segments) > MAX_SEGMENTS
    parsed_segments: List[Dict[str, Any]] = []
    highest = "safe"
    prev_head = ""
    danger_count = 0
    first_danger_reason = ""
    overflow_danger_reason = ""

    for idx, (op, seg_text) in enumerate(raw_segments, start=1):
        cls, reason, head = _classify_segment(seg_text, prev_head=prev_head, operator=op)
        if cls == "danger":
            danger_count += 1
            if not first_danger_reason:
                first_danger_reason = reason
            if idx > MAX_SEGMENTS and not overflow_danger_reason:
                overflow_danger_reason = reason
        elif (had_complex or input_truncated) and cls == "safe" and ("$(" in seg_text or "`" in seg_text):
            cls, reason = "unknown", "command_substitution"
        if _RISK_RANK[cls] > _RISK_RANK[highest]:
            highest = cls

        if not has_pem and idx <= MAX_SEGMENTS:
            clean_disp = " ".join(scrub_sensitive_text(seg_text[:2048]).split())
            if len(clean_disp) > MAX_SEGMENT_DISPLAY_CHARS:
                clean_disp = clean_disp[: MAX_SEGMENT_DISPLAY_CHARS - 3].rstrip() + "..."
            parsed_segments.append(
                {
                    "index": idx,
                    "operator": op,
                    "classification": cls,
                    "reasonCode": reason,
                    "displayText": clean_disp,
                }
            )
        prev_head = head

    # Collapse multiline complete/truncated PEM blocks BEFORE segmentation for displayText
    # while preserving all risk verdicts computed on the untouched raw command above.
    if has_pem:
        pem_safe_full = _scrub_pem_keys(raw_full)
        disp_segments, _ = _tokenize_shell_chains(pem_safe_full)
        if len(disp_segments) > MAX_SEGMENTS:
            overflow = True
        disp_prev_head = ""
        for idx, (op, seg_text) in enumerate(disp_segments[:MAX_SEGMENTS], start=1):
            cls_d, reason_d, head_d = _classify_segment(seg_text, prev_head=disp_prev_head, operator=op)
            if (had_complex or input_truncated) and cls_d == "safe" and ("$(" in seg_text or "`" in seg_text):
                cls_d, reason_d = "unknown", "command_substitution"
            clean_disp = " ".join(scrub_sensitive_text(seg_text[:2048]).split())
            if len(clean_disp) > MAX_SEGMENT_DISPLAY_CHARS:
                clean_disp = clean_disp[: MAX_SEGMENT_DISPLAY_CHARS - 3].rstrip() + "..."
            parsed_segments.append(
                {
                    "index": idx,
                    "operator": op,
                    "classification": cls_d,
                    "reasonCode": reason_d,
                    "displayText": clean_disp,
                }
            )
            disp_prev_head = head_d
        if danger_count > 0 and parsed_segments and all(s["classification"] != "danger" for s in parsed_segments):
            parsed_segments[-1]["classification"] = "danger"
            parsed_segments[-1]["reasonCode"] = first_danger_reason or overflow_danger_reason or "dangerous_command"

    if overflow_danger_reason and parsed_segments and all(s["classification"] != "danger" for s in parsed_segments):
        parsed_segments[-1]["classification"] = "danger"
        parsed_segments[-1]["reasonCode"] = overflow_danger_reason

    # Only run raw fallback danger scan when shell quoting was unbalanced / subshell-complex
    if danger_count == 0 and had_complex:
        if (fb_code := _scan_fallback_danger(raw_full)) is not None:
            highest = "danger"
            danger_count = 1
            if parsed_segments:
                parsed_segments[-1]["classification"] = "danger"
                parsed_segments[-1]["reasonCode"] = fb_code

    if overflow or input_truncated or had_complex:
        parse_status = "partial" if parsed_segments else "unparsed"
        # Never confidently mark a truncated or dynamically-substituted command as safe
        if highest == "safe":
            highest = "unknown"
    elif any(seg["classification"] == "unknown" for seg in parsed_segments):
        parse_status = "partial"
    else:
        parse_status = "complete"

    return {
        "parseStatus": parse_status,
        "highestRisk": highest,
        "truncated": input_truncated or overflow,
        "segmentCount": len(parsed_segments),
        "dangerCount": danger_count,
        "segments": parsed_segments,
    }
