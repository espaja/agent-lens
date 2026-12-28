"""Standalone low-overhead opt-in observation emitter for agent hooks.

Designed to run via `python3 -I /abs/path/to/live_emit.py` without importing
Backread server/DB modules or relying on PYTHONPATH / current working directory.
Scrubs secrets before creating any pending file and always exits 0 on non-fatal
I/O errors so hooks never stall or break a running coding agent.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import pathlib
import re
import secrets
import stat
import sys
import threading
import time
from typing import Any, Dict, Mapping, Optional, Sequence

_MAX_STDIN_BYTES = 64 * 1024
_MAX_CMD_CHARS = 2048
_MAX_SUMMARY_CHARS = 240

# Aligned with lens_data.schema.scrub_sensitive_text (standalone stdlib copy so `-I` has zero package imports)
_URL_USERINFO_RE = re.compile(
    r"\b((?:https?|ftp|ssh|git|postgres(?:ql)?|mysql|redis|mongodb(?:\+srv)?)://)([^/\s@]+)@",
    re.IGNORECASE,
)
_PEM_BEGIN_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
_PEM_END_RE = re.compile(r"-----END [A-Z0-9 ]*PRIVATE KEY-----")
_AUTH_SCHEME_HEADER_RE = re.compile(r"(?i)\b(Authorization\s*:\s*)(Bearer|Basic|Token)\s+([^\s'\",;]+)")
_AUTH_BARE_HEADER_RE = re.compile(r"(?i)\b(Authorization\s*:\s*)([^\s'\",;]+)")
_BEARER_STANDALONE_RE = re.compile(r"(?i)\b(Bearer|Basic)\s+([A-Za-z0-9._~+/=-]{8,})")
_COOKIE_HEADER_PREFIX_RE = re.compile(r"(?i)(?<![A-Za-z0-9_-])(?:Set-)?Cookie[ \t]*:[ \t]*")
_TOKEN_RUN_RE = re.compile(r"[A-Za-z0-9_.-]+")
_SECRET_KEY_NAMES = (
    r"(?:[A-Z0-9_]*_)?(?:api[_-]?key|access[_-]?token|auth[_-]?token|refresh[_-]?token|"
    r"client[_-]?secret|private[_-]?key|secret[_-]?key|token|secret|password|passwd|passphrase|cookie)"
)
_FULL_REDACTED_RE = re.compile(r"^<REDACTED_[A-Z0-9_]+>$")
_REDACTED_ATOM = r"<REDACTED_[A-Z0-9_]+>"
_REDACTED_PREFIX_RE = re.compile(_REDACTED_ATOM)
_SINGLE_DQ_INNER_RE = re.compile(r'(?:\\[\s\S]|[^"\\])*')
_KV_EQ_UNQUOTED_ATOM = r'''(?:\\(?:\r\n|[\s\S])|,(?!\s|$)|[^\s,'";|&()<>])'''
_KV_COLON_UNQUOTED_ATOM = r'''(?:\\(?:\r\n|[\s\S])|,(?!\s|$)|[\]}](?![\s,;]|$)|[^\s,'";|&()<>\}\]])'''
_KV_EQ_VAL_RE_PART = rf'''(?:{_REDACTED_ATOM}(?:(?![\s"',;\}}\])|&<>\\])[^\s,'";|&()<>\\])*|\\\\\\"(?:\\\\\\\\[\s\S]|[^"\\])*\\\\\\"|\\"(?:\\\\[\s\S]|[^"\\])*\\"|"(?:\\[\s\S]|[^"\\])*"|'[^']*'|{_KV_EQ_UNQUOTED_ATOM}+)'''
_KV_COLON_VAL_RE_PART = rf'''(?:{_REDACTED_ATOM}(?:(?![\s"',;\}}\])|&<>\\])[^\s,'";|&()<>\}}\]\\])*|\\\\\\"(?:\\\\\\\\[\s\S]|[^"\\])*\\\\\\"|\\"(?:\\\\[\s\S]|[^"\\])*\\"|"(?:\\[\s\S]|[^"\\])*"|'[^']*'|{_KV_COLON_UNQUOTED_ATOM}+)'''
_SECRET_KEY_FULL_RE = re.compile(rf"(?i)^{_SECRET_KEY_NAMES}$")
_JSON_SECRET_RE = re.compile(rf'(?i)("{_SECRET_KEY_NAMES}"\s*:\s*")((?:\\[\s\S]|[^"\\])*)(")')
_JSON_SCALAR_SECRET_RE = re.compile(rf'(?i)("{_SECRET_KEY_NAMES}"\s*:\s*)(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)(?=\s*[,}}\]])')
_SHELL_FLAG_SPACE_RE = re.compile(
    r"(?i)^--?(?:password|passwd|passphrase|token|secret|"
    r"api[-_]?key|access[-_]?token|auth[-_]?token|refresh[-_]?token|"
    r"client[-_]?secret|private[-_]?key|secret[-_]?key|"
    r"cookie|proxy[-_]?user|(?:oauth2[-_])?bearer|http[-_]?password|ftp[-_]?password)$"
)
_SHELL_FLAG_EQ_KEY_RE = re.compile(
    r"(?i)^--?(?:[A-Z0-9_-]*[-_])?(?:api[_-]?key|access[_-]?token|auth[_-]?token|refresh[_-]?token|"
    r"client[_-]?secret|private[_-]?key|secret[_-]?key|token|secret|password|passwd|passphrase|cookie|"
    r"proxy[-_]?user|(?:oauth2[-_])?bearer)$"
)
_SHELL_ENV_EQ_KEY_RE = re.compile(rf"(?i)^{_SECRET_KEY_NAMES}$")
_KV_EQ_SECRET_RE = re.compile(rf"(?i)\b({_SECRET_KEY_NAMES})\b(\s*=\s*)({_KV_EQ_VAL_RE_PART})")
_KV_COLON_SECRET_RE = re.compile(rf"(?i)\b({_SECRET_KEY_NAMES})\b(\s*:\s*)({_KV_COLON_VAL_RE_PART})")
_KNOWN_TOKEN_PREFIXES = ("ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_", "glpat-", "sk-", "pk-", "AIza", "xox", "AKIA", "eyJ")
_SECRET_STEMS = ("pass", "token", "secret", "key", "cookie")
_SHELL_SCAN_STEMS = (
    "pass", "token", "secret", "key", "cookie", "user", "bearer",
    "curl", "wget", "http", "ftp", "lftp", "aria2c", "xh",
)
_SHELL_CMD_WRAPPERS = frozenset({
    "sudo", "env", "command", "nohup", "time", "builtin", "exec", "nice", "ionice", "stdbuf", "xargs", "timeout",
})
_AUTH_USER_FLAG_CMDS = frozenset({"curl", "wget", "http", "httpie", "xh", "ftp", "lftp", "aria2c"})
_SHELL_OBFUSCATION_CHARS = ("'", '"', "\\", "$", "`")
_SHELL_HSPACE_RE = re.compile(r"[ \t\v\f]+")
_SHELL_PLAIN_WORD_RE = re.compile(r"[^ \t\v\f\n\r;|&()<>$`'\"\\=]+")
_SHELL_SAFE_SPAN_RE = re.compile(r"(?:[ \t\v\f]+|[^ \t\v\f\n\r;|&()<>$`'\"\\=-][^ \t\v\f\n\r;|&()<>$`'\"\\=]*)+")
_SHELL_SQ_PLAIN_RE = re.compile(r"[^'=]+")
_SHELL_ANSIC_PLAIN_RE = re.compile(r"[^'\\=]+")
_SHELL_DQ_PLAIN_RE = re.compile(r'[^"\\$`=]+')
_EMBED_DQ_SKIP_RE = re.compile(r'[^"\\]+')
_EMBED_OUTER_SKIP_RE = re.compile(r'[^"\'{}\[\]]+')
_IPV4_QUICK_RE = re.compile(r"\d\.\d")
_IPV4_RE = re.compile(
    r"(?<![\d.])((?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)(?:\.(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)){3})(?![\d.])"
)


def _is_full_redacted(val: str) -> bool:
    return bool(_FULL_REDACTED_RE.fullmatch(val.strip()))


def _redact_shell_word_value(val: str) -> str:
    if len(val) >= 8 and val.startswith('\\\\\\"') and val.endswith('\\\\\\"'):
        inner_esc3 = val[4:-4]
        return val if _is_full_redacted(inner_esc3) else '\\\\\\"<REDACTED_SECRET>\\\\\\"'
    if len(val) >= 4 and val.startswith('\\"') and val.endswith('\\"'):
        inner_esc = val[2:-2]
        return val if _is_full_redacted(inner_esc) else '\\"<REDACTED_SECRET>\\"'
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
        inner = val[1:-1]
        if val[0] == "'" and "'" not in inner:
            return val if _is_full_redacted(inner) else "'<REDACTED_SECRET>'"
        if val[0] == '"' and _SINGLE_DQ_INNER_RE.fullmatch(inner):
            return val if _is_full_redacted(inner) else '"<REDACTED_SECRET>"'
    return val if _is_full_redacted(val) else "<REDACTED_SECRET>"


def _unescape_shell_dq(raw: str) -> str:
    """Single-pass POSIX double-quote unescape (`\\"`, `\\\\`, `\\$`, `` \\` ``, line continuations)."""
    if "\\" not in raw:
        return raw
    out: list[str] = []
    n = len(raw)
    i = 0
    while i < n:
        c = raw[i]
        if c == "\\" and i + 1 < n:
            nxt = raw[i + 1]
            if nxt in ('"', "\\", "$", "`"):
                out.append(nxt)
                i += 2
                continue
            if nxt == "\n":
                i += 2
                continue
            if nxt == "\r" and i + 2 < n and raw[i + 2] == "\n":
                i += 3
                continue
        out.append(c)
        i += 1
    return "".join(out)


def _escape_shell_dq(raw: str) -> str:
    """Escape a string for safe embedding inside POSIX double quotes."""
    return raw.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")


_ANSIC_SIMPLE_ESCAPES = {
    "a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f",
    "n": "\n", "r": "\r", "t": "\t", "v": "\v", "\\": "\\",
    "'": "'", '"': '"', "?": "?",
}
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
_OCT_DIGITS = frozenset("01234567")


def _scrub_pem_keys(text: str) -> str:
    """Strictly linear O(N) PEM private key redactor that fails closed on unterminated blocks."""
    if "PRIVATE KEY-----" not in text or "-----BEGIN " not in text:
        return text
    n = len(text)
    last_end = text.rfind("-----END ")
    has_more_end = last_end >= 0
    out_parts: list[str] = []
    pos = 0
    while pos < n:
        m_beg = _PEM_BEGIN_RE.search(text, pos)
        if m_beg is None:
            break
        out_parts.append(text[pos : m_beg.start()])
        out_parts.append("<REDACTED_PRIVATE_KEY>")
        m_end = None
        if has_more_end and m_beg.end() <= last_end:
            m_end = _PEM_END_RE.search(text, m_beg.end())
            if m_end is None:
                has_more_end = False
        if m_end is not None:
            pos = m_end.end()
            continue
        # Unterminated PEM block (e.g. truncated by preview/line budget): fail closed
        # monotonically to the enclosing quote terminator or end-of-text in O(N).
        end_pos = m_beg.end()
        delim = ""
        if m_beg.start() >= 2 and text[m_beg.start() - 2 : m_beg.start()] in ('\\"', "\\'"):
            delim = text[m_beg.start() - 2 : m_beg.start()]
        elif m_beg.start() >= 1 and text[m_beg.start() - 1] in ('"', "'"):
            delim = text[m_beg.start() - 1]
        if delim:
            if len(delim) == 2:
                while end_pos < n:
                    if text.startswith(delim, end_pos):
                        break
                    end_pos += 1
            else:
                while end_pos < n:
                    c = text[end_pos]
                    if delim == '"' and c == "\\" and end_pos + 1 < n:
                        end_pos += 2
                        continue
                    if c == delim:
                        break
                    end_pos += 1
        else:
            end_pos = n
        pos = end_pos
    if not out_parts:
        return text
    out_parts.append(text[pos:])
    return "".join(out_parts)


def _scrub_cookie_headers(text: str) -> str:
    """Strictly linear O(N) redactor for multi-value Cookie / Set-Cookie HTTP headers."""
    if ":" not in text or "cookie" not in text.lower():
        return text
    n = len(text)
    repls: list[tuple[int, int, str]] = []
    cursor = 0
    for m in _COOKIE_HEADER_PREFIX_RE.finditer(text):
        if m.start() < cursor:
            continue
        val_start = m.end()
        if val_start >= n or text[val_start] in ("\r", "\n"):
            continue
        delim = ""
        if m.start() >= 2 and text[m.start() - 2 : m.start()] in ('\\"', "\\'"):
            delim = text[m.start() - 2 : m.start()]
        elif m.start() >= 1 and text[m.start() - 1] in ('"', "'"):
            delim = text[m.start() - 1]
        is_ansic_sq = delim == "'" and m.start() >= 2 and text[m.start() - 2] == "$"
        pos = val_start
        if delim:
            if len(delim) == 2:
                while pos < n and text[pos] not in ("\r", "\n"):
                    if text.startswith(delim, pos):
                        break
                    pos += 1
            else:
                while pos < n and text[pos] not in ("\r", "\n"):
                    c = text[pos]
                    if (delim == '"' or is_ansic_sq) and c == "\\" and pos + 1 < n:
                        pos += 2
                        continue
                    if c == delim:
                        break
                    pos += 1
        else:
            if text[val_start] in ('"', "'"):
                q_ch = text[val_start]
                pos = val_start + 1
                while pos < n and text[pos] not in ("\r", "\n"):
                    c = text[pos]
                    if q_ch == '"' and c == "\\" and pos + 1 < n:
                        pos += 2
                        continue
                    if c == q_ch:
                        pos += 1
                        break
                    pos += 1
                peek = pos
                while peek < n and text[peek] in (" ", "\t"):
                    peek += 1
                if peek < n and text[peek] == ";":
                    in_q = ""
                    pos = peek + 1
                    while pos < n and text[pos] not in ("\r", "\n"):
                        c = text[pos]
                        if in_q:
                            if in_q == '"' and c == "\\" and pos + 1 < n:
                                pos += 2
                                continue
                            if c == in_q:
                                in_q = ""
                            pos += 1
                            continue
                        if c in ('"', "'"):
                            in_q = c
                            pos += 1
                            continue
                        if c == "|" or (c == "&" and pos + 1 < n and text[pos + 1] == "&"):
                            break
                        pos += 1
            else:
                in_q = ""
                while pos < n and text[pos] not in ("\r", "\n"):
                    c = text[pos]
                    if in_q:
                        if in_q == '"' and c == "\\" and pos + 1 < n:
                            pos += 2
                            continue
                        if c == in_q:
                            in_q = ""
                        pos += 1
                        continue
                    if c in ('"', "'"):
                        in_q = c
                        pos += 1
                        continue
                    if c == "|" or (c == "&" and pos + 1 < n and text[pos + 1] == "&"):
                        break
                    pos += 1
        raw_val = text[val_start:pos]
        trimmed = raw_val.rstrip(" \t")
        if trimmed:
            end_trim = val_start + len(trimmed)
            red = _redact_shell_word_value(trimmed) if (not delim and trimmed[0] in ('"', "'")) else (
                trimmed if _is_full_redacted(trimmed) else "<REDACTED_SECRET>"
            )
            if red != trimmed:
                repls.append((val_start, end_trim, red))
        cursor = pos
    return _apply_replacements(text, repls)


def _is_word_ch(ch: str) -> bool:
    return ch == "_" or ch.isalnum()


def _scrub_known_token_segment(
    seg: str,
    base_offset: int,
    start_is_boundary: bool,
    end_is_boundary: bool,
    repls: list[tuple[int, int, str]],
) -> None:
    """Strictly linear O(len(seg)) scanner for non-JWT known tokens inside a dot-free `[A-Za-z0-9_-]+` segment."""
    m = len(seg)
    if m < 14:
        return
    last_w = m - 1
    if not end_is_boundary:
        while last_w >= 0 and seg[last_w] != "-":
            last_w -= 1
    while last_w >= 0 and seg[last_w] == "-":
        last_w -= 1
    if last_w < 13:
        return

    xox_fail_until = -1
    p = 0
    while p <= last_w:
        if seg[p] == "-":
            p += 1
            continue
        dash = seg.find("-", p)
        if dash < 0:
            dash = m
        if p > 0 or start_is_boundary:
            if seg.startswith("glpat-", p):
                if (last_w + 1) - (p + 6) >= 12:
                    repls.append((base_offset + p, base_offset + last_w + 1, "<REDACTED_SECRET>"))
                    return
            elif seg.startswith("sk-", p) or seg.startswith("pk-", p):
                if (last_w + 1) - (p + 3) >= 12:
                    repls.append((base_offset + p, base_offset + last_w + 1, "<REDACTED_SECRET>"))
                    return
            elif seg.startswith("AIza", p):
                if (last_w + 1) - (p + 4) >= 20:
                    repls.append((base_offset + p, base_offset + last_w + 1, "<REDACTED_SECRET>"))
                    return
            elif p > xox_fail_until and p + 5 <= m and seg.startswith("xox", p) and seg[p + 3] in "baprs" and seg[p + 4] == "-":
                stop = seg.find("_", p + 5)
                if stop < 0:
                    stop = m
                x_end = stop - 1
                if (stop < m and seg[stop] == "_") or (stop == m and not end_is_boundary):
                    while x_end >= p + 5 and seg[x_end] != "-":
                        x_end -= 1
                while x_end >= p + 5 and seg[x_end] == "-":
                    x_end -= 1
                if (x_end + 1) - (p + 5) >= 10:
                    repls.append((base_offset + p, base_offset + x_end + 1, "<REDACTED_SECRET>"))
                    p = x_end + 1
                    continue
                xox_fail_until = stop
            elif dash < m or end_is_boundary:
                if p + 4 <= dash and seg.startswith("gh", p) and seg[p + 2] in "pousr" and seg[p + 3] == "_" and (dash - (p + 4)) >= 10:
                    repls.append((base_offset + p, base_offset + dash, "<REDACTED_SECRET>"))
                    p = dash + 1
                    continue
                if seg.startswith("github_pat_", p) and (dash - (p + 11)) >= 10:
                    repls.append((base_offset + p, base_offset + dash, "<REDACTED_SECRET>"))
                    p = dash + 1
                    continue
                if dash - p == 20 and seg.startswith("AKIA", p):
                    ok_akia = True
                    for ch_a in seg[p + 4 : p + 20]:
                        if not (("0" <= ch_a <= "9") or ("A" <= ch_a <= "Z")):
                            ok_akia = False
                            break
                    if ok_akia:
                        repls.append((base_offset + p, base_offset + dash, "<REDACTED_SECRET>"))
                        p = dash + 1
                        continue
        p = dash + 1


def _scrub_known_tokens(text: str) -> str:
    """Strictly linear O(N) known-token redactor replacing backtracking regex scans."""
    if not any(pfx in text for pfx in _KNOWN_TOKEN_PREFIXES):
        return text
    n = len(text)
    repls: list[tuple[int, int, str]] = []
    for m_run in _TOKEN_RUN_RE.finditer(text):
        r_start, r_end = m_run.start(), m_run.end()
        if r_end - r_start < 14:
            continue
        run = m_run.group(0)
        if not any(pfx in run for pfx in _KNOWN_TOKEN_PREFIXES):
            continue
        run_start_b = r_start == 0 or not _is_word_ch(text[r_start - 1])
        run_end_b = r_end == n or not _is_word_ch(text[r_end])
        if "." not in run:
            _scrub_known_token_segment(run, r_start, run_start_b, run_end_b, repls)
            continue

        m_len = len(run)
        segs: list[tuple[int, int]] = []
        s_idx = 0
        while True:
            dot = run.find(".", s_idx)
            if dot < 0:
                segs.append((s_idx, m_len))
                break
            segs.append((s_idx, dot))
            s_idx = dot + 1

        num_segs = len(segs)
        k = 0
        while k < num_segs:
            s0, e0 = segs[k]
            matched_jwt = False
            if k + 2 < num_segs and (e0 - s0) >= 13:
                s1, e1 = segs[k + 1]
                s2, e2 = segs[k + 2]
                if (e1 - s1) >= 10 and (e2 - s2) >= 10:
                    seg2_end_b = (k + 2 < num_segs - 1) or run_end_b
                    w2 = e2 - 1
                    if not seg2_end_b:
                        while w2 >= s2 and run[w2] != "-":
                            w2 -= 1
                    while w2 >= s2 and run[w2] == "-":
                        w2 -= 1
                    if (w2 + 1) - s2 >= 10:
                        seg0_start_b = (k > 0) or run_start_b
                        search_p = s0
                        jwt_start = -1
                        while search_p <= e0 - 13:
                            hit = run.find("eyJ", search_p, e0)
                            if hit < 0 or (e0 - hit) < 13:
                                break
                            if (hit == s0 and seg0_start_b) or (hit > s0 and run[hit - 1] == "-"):
                                jwt_start = hit
                                break
                            search_p = hit + 3
                        if jwt_start >= 0:
                            if jwt_start > s0:
                                _scrub_known_token_segment(
                                    run[s0:jwt_start], r_start + s0, seg0_start_b, True, repls
                                )
                            repls.append((r_start + jwt_start, r_start + w2 + 1, "<REDACTED_SECRET>"))
                            matched_jwt = True
                            k += 3
            if not matched_jwt:
                seg_start_b = (k > 0) or run_start_b
                seg_end_b = (k < num_segs - 1) or run_end_b
                _scrub_known_token_segment(run[s0:e0], r_start + s0, seg_start_b, seg_end_b, repls)
                k += 1
    return _apply_replacements(text, repls)


def _decode_ansic_escape(text: str, pos: int) -> tuple[str, int]:
    """Decode one POSIX/Bash ANSI-C `$'...'` backslash escape starting at `pos`."""
    n = len(text)
    if pos + 1 >= n:
        return "\\", n
    nxt = text[pos + 1]
    if nxt in _ANSIC_SIMPLE_ESCAPES:
        return _ANSIC_SIMPLE_ESCAPES[nxt], pos + 2
    if nxt == "x":
        j = pos + 2
        while j < n and j < pos + 4 and text[j] in _HEX_DIGITS:
            j += 1
        if j > pos + 2:
            return chr(int(text[pos + 2 : j], 16)), j
        return "\\x", pos + 2
    if nxt in ("u", "U"):
        max_len = 4 if nxt == "u" else 8
        j = pos + 2
        while j < n and j < pos + 2 + max_len and text[j] in _HEX_DIGITS:
            j += 1
        if j > pos + 2:
            cp = int(text[pos + 2 : j], 16)
            if 0 <= cp <= 0x10FFFF:
                return chr(cp), j
        return "\\" + nxt, pos + 2
    if nxt in _OCT_DIGITS:
        j = pos + 1
        while j < n and j < pos + 4 and text[j] in _OCT_DIGITS:
            j += 1
        return chr(int(text[pos + 1 : j], 8) & 0xFF), j
    if nxt == "c" and pos + 2 < n:
        c_ch = text[pos + 2]
        if c_ch.isascii():
            return chr(ord(c_ch.upper()) ^ 64), pos + 3
        return c_ch, pos + 3
    return "\\" + nxt, pos + 2


_MAX_SCRUB_DEPTH = 12


def _scan_balanced_subst(text: str, pos: int, open_ch: str, close_ch: str) -> int:
    """Strictly iterative O(N) balanced scanner for `$(...)`, `${...}`, `<(...)`, `>(...)` (zero Python recursion)."""
    n = len(text)
    stack: list[str] = [close_ch]
    while pos < n and stack:
        top = stack[-1]
        c = text[pos]
        if top == "'":
            if c == "'":
                stack.pop()
            pos += 1
            continue
        if top == "$'":
            if c == "'":
                stack.pop()
                pos += 1
            elif c == "\\" and pos + 1 < n:
                pos += 2
            else:
                pos += 1
            continue
        if top == "`":
            if c == "\\" and pos + 1 < n:
                pos += 2
            elif c == "`":
                stack.pop()
                pos += 1
            else:
                pos += 1
            continue
        if top == '"':
            if c == '"':
                stack.pop()
                pos += 1
            elif c == "\\" and pos + 1 < n:
                pos += 2
            elif c == "$" and pos + 1 < n and text[pos + 1] == "(":
                stack.append(")")
                pos += 2
            elif c == "$" and pos + 1 < n and text[pos + 1] == "{":
                stack.append("}")
                pos += 2
            elif c == "`":
                stack.append("`")
                pos += 1
            else:
                pos += 1
            continue
        if c == "\\" and pos + 1 < n:
            pos += 2
            continue
        if c == "$" and pos + 1 < n and text[pos + 1] == "'":
            stack.append("$'")
            pos += 2
            continue
        if c == "$" and pos + 1 < n and text[pos + 1] == "(":
            stack.append(")")
            pos += 2
            continue
        if c == "$" and pos + 1 < n and text[pos + 1] == "{":
            stack.append("}")
            pos += 2
            continue
        if c == "`":
            stack.append("`")
            pos += 1
            continue
        if c == "'":
            stack.append("'")
            pos += 1
            continue
        if c == '"':
            stack.append('"')
            pos += 1
            continue
        if top == ")" and c == "(":
            stack.append(")")
            pos += 1
            continue
        if top == "}" and c == "{":
            stack.append("}")
            pos += 1
            continue
        if c == top:
            stack.pop()
            pos += 1
            continue
        pos += 1
    return pos


def _scan_backtick(text: str, pos: int) -> int:
    """Strictly monotonic O(N) scan from right after opening backtick to right after closing backtick."""
    n = len(text)
    while pos < n:
        c = text[pos]
        if c == "\\" and pos + 1 < n:
            pos += 2
            continue
        if c == "`":
            return pos + 1
        pos += 1
    return n


def _apply_replacements(text: str, replacements: list[tuple[int, int, str]]) -> str:
    if not replacements:
        return text
    out_parts: list[str] = []
    pos = 0
    for s, e, rep in replacements:
        out_parts.append(text[pos:s])
        out_parts.append(rep)
        pos = e
    out_parts.append(text[pos:])
    return "".join(out_parts)


def _scrub_dq_nested_inner(raw_inner: str, *, depth: int) -> str:
    """Decode one enclosing double-quote layer while keeping `$(...)`/`${...}` contexts verbatim, scrub, and map back."""
    if "\\" not in raw_inner:
        return _scrub_shell_secret_tokens(raw_inner, _depth=depth)
    n = len(raw_inner)
    dec_chars: list[str] = []
    raw_starts: list[int] = []
    raw_ends: list[int] = []
    verbatim_ranges: list[tuple[int, int]] = []
    p = 0
    while p < n:
        c = raw_inner[p]
        if c == "$" and p + 1 < n and raw_inner[p + 1] in ("(", "{"):
            open_ch = raw_inner[p + 1]
            close_ch = ")" if open_ch == "(" else "}"
            end_p = _scan_balanced_subst(raw_inner, p + 2, open_ch, close_ch)
            v_start = len(dec_chars)
            for k_v in range(p, end_p):
                dec_chars.append(raw_inner[k_v])
                raw_starts.append(k_v)
                raw_ends.append(k_v + 1)
            verbatim_ranges.append((v_start, len(dec_chars)))
            p = end_p
            continue
        if c == "\\" and p + 1 < n and raw_inner[p + 1] in ('"', "\\", "$", "`", "n", "r", "t"):
            nxt = raw_inner[p + 1]
            dec_chars.append({'"': '"', "\\": "\\", "$": "$", "`": "`", "n": "\n", "r": "\r", "t": "\t"}[nxt])
            raw_starts.append(p)
            raw_ends.append(p + 2)
            p += 2
        else:
            dec_chars.append(c)
            raw_starts.append(p)
            raw_ends.append(p + 1)
            p += 1
    decoded = "".join(dec_chars)
    dec_repls = _scrub_shell_secret_tokens_spans(decoded, _depth=depth)
    if not dec_repls:
        return raw_inner
    mapped: list[tuple[int, int, str]] = []
    v_idx = 0
    v_len = len(verbatim_ranges)
    for ds, de, rep in dec_repls:
        if ds < 0 or de <= ds or de > len(raw_starts):
            continue
        rs = raw_starts[ds]
        re_ = raw_ends[de - 1]
        raw_seg = raw_inner[rs:re_]
        while v_idx < v_len and verbatim_ranges[v_idx][1] <= ds:
            v_idx += 1
        in_verbatim = v_idx < v_len and verbatim_ranges[v_idx][0] <= ds and de <= verbatim_ranges[v_idx][1]
        if in_verbatim:
            rep_esc = rep
        elif rep.startswith('"') and rep.endswith('"') and raw_seg.startswith('"') and not raw_seg.startswith('\\"'):
            rep_esc = rep.replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
        else:
            rep_esc = (
                _escape_shell_dq(rep)
                .replace("\n", "\\n")
                .replace("\r", "\\r")
                .replace("\t", "\\t")
            )
        if raw_seg != rep_esc:
            mapped.append((rs, re_, rep_esc))
    return _apply_replacements(raw_inner, mapped)


def _scrub_ansic_nested_inner(raw_inner: str, *, depth: int) -> str:
    """Decode one ANSI-C `$'...'` layer with raw offset mapping, scrub inner commands, and map spans back."""
    if "\\" not in raw_inner:
        return _scrub_shell_secret_tokens(raw_inner, _depth=depth)
    n = len(raw_inner)
    dec_chars: list[str] = []
    raw_starts: list[int] = []
    raw_ends: list[int] = []
    p = 0
    while p < n:
        if raw_inner[p] == "\\":
            dec_ch, next_p = _decode_ansic_escape(raw_inner, p)
            for ch_part in dec_ch:
                dec_chars.append(ch_part)
                raw_starts.append(p)
                raw_ends.append(next_p)
            p = next_p
        else:
            dec_chars.append(raw_inner[p])
            raw_starts.append(p)
            raw_ends.append(p + 1)
            p += 1
    decoded = "".join(dec_chars)
    dec_repls = _scrub_shell_secret_tokens_spans(decoded, _depth=depth)
    if not dec_repls:
        return raw_inner
    mapped: list[tuple[int, int, str]] = []
    for ds, de, rep in dec_repls:
        if ds < 0 or de <= ds or de > len(raw_starts):
            continue
        rs = raw_starts[ds]
        re_ = raw_ends[de - 1]
        rep_esc = rep.replace("\\", "\\\\").replace("'", "\\'").replace("\n", "\\n").replace("\r", "\\r")
        if raw_inner[rs:re_] != rep_esc:
            mapped.append((rs, re_, rep_esc))
    return _apply_replacements(raw_inner, mapped)


def _scrub_shell_secret_tokens_spans(text: str, *, _depth: int = 0) -> list[tuple[int, int, str]]:
    """Single-pass O(N) POSIX-shell-aware secret flag and assignment span collector (mirrors lens_data.schema)."""
    if "-" not in text and "=" not in text and "$" not in text and "{" not in text and "[" not in text:
        return []
    if not any(ch in text for ch in _SHELL_OBFUSCATION_CHARS):
        low_t = text.lower()
        if not any(stem in low_t for stem in _SHELL_SCAN_STEMS):
            return []
    n = len(text)
    i = 0
    expect_secret_value = False
    expect_user_colon_value = False
    skip_next_as_redir_target = False
    cmd_head = ""
    wrapper_seen = False
    replacements: list[tuple[int, int, str]] = []

    while i < n:
        ch = text[i]
        if ch in (" ", "\t", "\v", "\f"):
            m_ws = _SHELL_HSPACE_RE.match(text, i)
            i = m_ws.end() if m_ws is not None else i + 1
            continue
        if ch == "\\" and i + 1 < n:
            if text[i + 1] == "\n":
                i += 2
                continue
            if text[i + 1] == "\r" and i + 2 < n and text[i + 2] == "\n":
                i += 3
                continue
        if ch == "<" and (m_red_top := _REDACTED_PREFIX_RE.match(text, i)):
            word_start = i
            i = m_red_top.end()
            while i < n and text[i] not in (" ", "\t", "\v", "\f", "\n", "\r", ";", "|", "&", "(", ")", "<", ">"):
                if text[i] in (",", "}", "]") and (i + 1 >= n or text[i + 1] in (" ", "\t", "\v", "\f", "\n", "\r", ";", "|", "&", "(", ")", ",", "}", "]")):
                    break
                if text[i] == "\\" and i + 1 < n:
                    if text[i + 1] == "\n":
                        i += 2
                        continue
                    if text[i + 1] == "\r" and i + 2 < n and text[i + 2] == "\n":
                        i += 3
                        continue
                    i += 2
                    continue
                i += 1
            word_end = i
            if skip_next_as_redir_target:
                skip_next_as_redir_target = False
                continue
            if expect_secret_value or expect_user_colon_value:
                was_colon = expect_user_colon_value and not expect_secret_value
                expect_secret_value = False
                expect_user_colon_value = False
                word_raw = text[word_start:word_end]
                if (not was_colon) or ":" in word_raw:
                    red = _redact_shell_word_value(word_raw)
                    if red != word_raw:
                        replacements.append((word_start, word_end, red))
            continue
        if not (ch in ("<", ">") and i + 1 < n and text[i + 1] == "("):
            if ch == "&" and i + 1 < n and text[i + 1] == ">":
                i += 3 if (i + 2 < n and text[i + 2] == ">") else 2
                skip_next_as_redir_target = True
                continue
            if ch == ">":
                if i + 1 < n and text[i + 1] in (">", "|", "&"):
                    i += 2
                else:
                    i += 1
                skip_next_as_redir_target = True
                continue
            if ch == "<":
                if i + 2 < n and text[i + 1] == "<" and text[i + 2] == "<":
                    i += 3
                elif i + 1 < n and text[i + 1] in ("<", ">", "&"):
                    i += 2
                else:
                    i += 1
                skip_next_as_redir_target = True
                continue
        if ch in ("\n", "\r", ";", "|", "&", "(", ")"):
            expect_secret_value = False
            expect_user_colon_value = False
            skip_next_as_redir_target = False
            cmd_head = ""
            wrapper_seen = False
            i += 1
            continue

        if not cmd_head and not wrapper_seen and not expect_secret_value and not expect_user_colon_value and not skip_next_as_redir_target:
            if ch != "-" and (m_first := _SHELL_PLAIN_WORD_RE.match(text, i)):
                w_end = m_first.end()
                if w_end == n or text[w_end] in (" ", "\t", "\v", "\f", "\n", "\r", ";", "|", "&", "(", ")"):
                    cand_head = text[i:w_end].rsplit("/", 1)[-1].lower()
                    if cand_head in _SHELL_CMD_WRAPPERS:
                        wrapper_seen = True
                    else:
                        cmd_head = cand_head
                    i = w_end
                    continue

        if cmd_head and not expect_secret_value and not expect_user_colon_value and not skip_next_as_redir_target:
            if (m_safe := _SHELL_SAFE_SPAN_RE.match(text, i)):
                safe_end = m_safe.end()
                if safe_end == n or text[safe_end] in ("\n", "\r", ";", "|", "&", "(", ")"):
                    i = safe_end
                    continue
                last_sp = max(
                    text.rfind(" ", i, safe_end),
                    text.rfind("\t", i, safe_end),
                    text.rfind("\v", i, safe_end),
                    text.rfind("\f", i, safe_end),
                )
                if last_sp > i:
                    i = last_sp + 1
                    continue

        word_start = i
        logical: list[str] = []
        nested_spans: list[tuple[int, int, str]] = []
        q_open = -1
        q_kind = ""
        eq_pos = -1
        eq_quote = ""
        eq_prefix = ""
        eq_quote_close = -1
        in_sq = False
        in_dq = False
        in_ansic = False

        while i < n:
            c = text[i]
            if in_sq:
                if c == "'":
                    in_sq = False
                    if q_open >= 0 and i > q_open:
                        nested_spans.append((q_open, i, q_kind))
                    q_open = -1
                    if eq_quote == "'" and eq_quote_close < 0:
                        eq_quote_close = i
                    i += 1
                else:
                    if c == "=" and eq_pos < 0:
                        eq_pos = i
                        eq_quote = "'"
                        eq_prefix = "".join(logical)
                        logical.append(c)
                        i += 1
                    elif (m_sq := _SHELL_SQ_PLAIN_RE.match(text, i)):
                        logical.append(m_sq.group(0))
                        i = m_sq.end()
                    else:
                        logical.append(c)
                        i += 1
                continue
            if in_ansic:
                if c == "'":
                    in_ansic = False
                    if q_open >= 0 and i > q_open:
                        nested_spans.append((q_open, i, q_kind))
                    q_open = -1
                    if eq_quote == "'" and eq_quote_close < 0:
                        eq_quote_close = i
                    i += 1
                elif c == "\\":
                    dec_ch, next_i = _decode_ansic_escape(text, i)
                    if dec_ch == "=" and eq_pos < 0:
                        eq_pos = next_i - 1
                        eq_quote = "'"
                        eq_prefix = "".join(logical)
                    logical.append(dec_ch)
                    i = next_i
                else:
                    if c == "=" and eq_pos < 0:
                        eq_pos = i
                        eq_quote = "'"
                        eq_prefix = "".join(logical)
                        logical.append(c)
                        i += 1
                    elif (m_ac := _SHELL_ANSIC_PLAIN_RE.match(text, i)):
                        logical.append(m_ac.group(0))
                        i = m_ac.end()
                    else:
                        logical.append(c)
                        i += 1
                continue
            if in_dq:
                if c == '"':
                    in_dq = False
                    if q_open >= 0 and i > q_open:
                        nested_spans.append((q_open, i, q_kind))
                    q_open = -1
                    if eq_quote == '"' and eq_quote_close < 0:
                        eq_quote_close = i
                    i += 1
                elif c == "\\":
                    if i + 1 < n and text[i + 1] == "\n":
                        i += 2
                    elif i + 2 < n and text[i + 1] == "\r" and text[i + 2] == "\n":
                        i += 3
                    elif i + 1 < n:
                        nxt = text[i + 1]
                        if nxt in ('"', "\\", "$", "`"):
                            logical.append(nxt)
                        else:
                            logical.append("\\")
                            logical.append(nxt)
                        i += 2
                    else:
                        logical.append("\\")
                        i += 1
                elif c == "$" and i + 1 < n and text[i + 1] == "(":
                    end_pos = _scan_balanced_subst(text, i + 2, "(", ")")
                    logical.append(text[i:end_pos])
                    i = end_pos
                elif c == "$" and i + 1 < n and text[i + 1] == "{":
                    end_pos = _scan_balanced_subst(text, i + 2, "{", "}")
                    logical.append(text[i:end_pos])
                    i = end_pos
                elif c == "`":
                    end_pos = _scan_backtick(text, i + 1)
                    logical.append(text[i:end_pos])
                    i = end_pos
                else:
                    if c == "=" and eq_pos < 0:
                        eq_pos = i
                        eq_quote = '"'
                        eq_prefix = "".join(logical)
                        logical.append(c)
                        i += 1
                    elif (m_dq := _SHELL_DQ_PLAIN_RE.match(text, i)):
                        logical.append(m_dq.group(0))
                        i = m_dq.end()
                    else:
                        logical.append(c)
                        i += 1
                continue

            if c == "<" and (m_red := _REDACTED_PREFIX_RE.match(text, i)):
                logical.append(m_red.group(0))
                i = m_red.end()
                continue
            if c in ("<", ">") and i + 1 < n and text[i + 1] == "(":
                ps_start = i + 2
                end_pos = _scan_balanced_subst(text, ps_start, "(", ")")
                ps_end = end_pos - 1 if (end_pos > ps_start and text[end_pos - 1] == ")") else end_pos
                if ps_end > ps_start:
                    nested_spans.append((ps_start, ps_end, "subst"))
                logical.append(text[i:end_pos])
                i = end_pos
                continue
            if c in (" ", "\t", "\v", "\f", "\n", "\r", ";", "|", "&", "(", ")", "<", ">"):
                break
            if c == "$":
                j_d = i + 1
                while j_d + 1 < n and text[j_d] == "\\":
                    if text[j_d + 1] == "\n":
                        j_d += 2
                    elif text[j_d + 1] == "\r" and j_d + 2 < n and text[j_d + 2] == "\n":
                        j_d += 3
                    else:
                        break
                if j_d < n and text[j_d] == "(":
                    sub_start = j_d + 1
                    end_pos = _scan_balanced_subst(text, sub_start, "(", ")")
                    sub_end = end_pos - 1 if (end_pos > sub_start and text[end_pos - 1] == ")") else end_pos
                    if sub_end > sub_start:
                        nested_spans.append((sub_start, sub_end, "subst"))
                    logical.append(text[i:end_pos])
                    i = end_pos
                    continue
                if j_d < n and text[j_d] == "{":
                    pe_start = j_d + 1
                    end_pos = _scan_balanced_subst(text, pe_start, "{", "}")
                    pe_end = end_pos - 1 if (end_pos > pe_start and text[end_pos - 1] == "}") else end_pos
                    if pe_end > pe_start:
                        nested_spans.append((pe_start, pe_end, "subst"))
                    logical.append(text[i:end_pos])
                    i = end_pos
                    continue
                if j_d < n and text[j_d] == "'":
                    in_ansic = True
                    q_open = j_d + 1
                    q_kind = "$'"
                    i = j_d + 1
                    continue
            if c == "`":
                bt_start = i + 1
                end_pos = _scan_backtick(text, bt_start)
                bt_end = end_pos - 1 if (end_pos > bt_start and text[end_pos - 1] == "`") else end_pos
                if bt_end > bt_start:
                    nested_spans.append((bt_start, bt_end, "subst"))
                logical.append(text[i:end_pos])
                i = end_pos
                continue
            if c == "'":
                in_sq = True
                q_open = i + 1
                q_kind = "'"
                i += 1
                continue
            if c == '"':
                in_dq = True
                q_open = i + 1
                q_kind = '"'
                i += 1
                continue
            if c == "\\":
                if i + 1 < n and text[i + 1] == "\n":
                    i += 2
                    continue
                if i + 2 < n and text[i + 1] == "\r" and text[i + 2] == "\n":
                    i += 3
                    continue
                if i + 1 < n:
                    nxt = text[i + 1]
                    if nxt == "=" and eq_pos < 0:
                        eq_pos = i + 1
                        eq_quote = ""
                        eq_prefix = "".join(logical)
                    logical.append(nxt)
                    i += 2
                else:
                    logical.append("\\")
                    i += 1
                continue
            if c == "=" and eq_pos < 0:
                eq_pos = i
                eq_quote = ""
                eq_prefix = "".join(logical)
                logical.append(c)
                i += 1
            elif (m_plain := _SHELL_PLAIN_WORD_RE.match(text, i)):
                logical.append(m_plain.group(0))
                i = m_plain.end()
            else:
                logical.append(c)
                i += 1

        word_end = i
        if (in_sq or in_dq or in_ansic) and q_open >= 0 and word_end > q_open:
            nested_spans.append((q_open, word_end, q_kind))
        word_raw = text[word_start:word_end]
        word_logical = "".join(logical)

        if (not skip_next_as_redir_target) and word_raw.isascii() and word_raw.isdigit() and word_end < n and text[word_end] in ("<", ">"):
            continue

        if skip_next_as_redir_target:
            skip_next_as_redir_target = False
            if nested_spans:
                for qs, qe, qk in nested_spans:
                    inner = text[qs:qe]
                    if ("-" in inner or "=" in inner or "$" in inner or qk == "$'") and any(ws in inner for ws in (" ", "\t", "\n", "\r", "=", "\\")):
                        if _depth >= _MAX_SCRUB_DEPTH:
                            replacements.append((qs, qe, "<REDACTED_SECRET>"))
                        elif qk == '"':
                            scrubbed_inner = _scrub_dq_nested_inner(inner, depth=_depth + 1)
                            if scrubbed_inner != inner:
                                replacements.append((qs, qe, scrubbed_inner))
                        elif qk == "$'":
                            scrubbed_inner = _scrub_ansic_nested_inner(inner, depth=_depth + 1)
                            if scrubbed_inner != inner:
                                replacements.append((qs, qe, scrubbed_inner))
                        else:
                            scrubbed_inner = _scrub_shell_secret_tokens(inner, _depth=_depth + 1)
                            if scrubbed_inner != inner:
                                replacements.append((qs, qe, scrubbed_inner))
            continue

        if expect_secret_value:
            expect_secret_value = False
            red = _redact_shell_word_value(word_raw)
            if red != word_raw:
                replacements.append((word_start, word_end, red))
            continue

        if expect_user_colon_value:
            expect_user_colon_value = False
            if ":" in word_logical:
                red = _redact_shell_word_value(word_raw)
                if red != word_raw:
                    replacements.append((word_start, word_end, red))
                continue

        if not cmd_head:
            if eq_pos >= 0 and not word_logical.startswith("-"):
                pass
            elif wrapper_seen and (
                word_logical.startswith("-")
                or (word_logical.isascii() and word_logical.replace(".", "", 1).rstrip("smhd").isdigit())
            ):
                pass
            else:
                cand_head = word_logical.rsplit("/", 1)[-1].lower()
                if cand_head in _SHELL_CMD_WRAPPERS:
                    wrapper_seen = True
                else:
                    cmd_head = cand_head
                    wrapper_seen = False

        if (
            cmd_head == "curl"
            and len(word_logical) > 2
            and not word_logical.startswith("--")
            and word_logical[:2] in ("-u", "-U", "-b")
        ):
            if word_raw[:2] in ("-u", "-U", "-b"):
                val_raw = word_raw[2:]
                red = _redact_shell_word_value(val_raw)
                if red != val_raw:
                    replacements.append((word_start + 2, word_end, red))
            elif not _is_full_redacted(word_logical[2:]):
                replacements.append((word_start, word_end, f"{word_logical[:2]}<REDACTED_SECRET>"))
            continue

        if (
            cmd_head in ("http", "httpie", "xh")
            and len(word_logical) > 2
            and not word_logical.startswith("--")
            and word_logical[:2] == "-a"
        ):
            if word_raw[:2] == "-a":
                val_raw = word_raw[2:]
                red = _redact_shell_word_value(val_raw)
                if red != val_raw:
                    replacements.append((word_start + 2, word_end, red))
            elif not _is_full_redacted(word_logical[2:]):
                replacements.append((word_start, word_end, "-a<REDACTED_SECRET>"))
            continue

        if eq_pos >= 0:
            low_eq_prefix = eq_prefix.lower()
            is_user_eq = low_eq_prefix in ("--user", "-user", "--http-user", "--ftp-user") and (
                cmd_head in _AUTH_USER_FLAG_CMDS or ":" in word_logical[len(eq_prefix) + 1 :]
            )
            is_flag_eq = is_user_eq or bool(_SHELL_FLAG_EQ_KEY_RE.fullmatch(eq_prefix))
            is_env_eq = (not is_flag_eq) and bool(_SHELL_ENV_EQ_KEY_RE.fullmatch(eq_prefix))
            if is_flag_eq or is_env_eq:
                val_start = eq_pos + 1
                val_end = word_end
                if eq_quote == "":
                    if val_start + 2 <= n and text[val_start : val_start + 2] == '\\"':
                        j_eq = val_start
                        in_esc_q = False
                        while j_eq < n and text[j_eq] not in ("\n", "\r"):
                            if text[j_eq] == "\\" and j_eq + 1 < n:
                                if text[j_eq + 1] == '"':
                                    in_esc_q = not in_esc_q
                                    j_eq += 2
                                    continue
                                j_eq += 2
                                continue
                            if (not in_esc_q) and text[j_eq] in (" ", "\t", "\v", "\f", ";", "|", "&", "(", ")", "<", ">"):
                                break
                            j_eq += 1
                        val_end = max(val_end, j_eq)
                        i = max(i, val_end)
                    if is_env_eq and val_end > val_start and text[val_end - 1] == ",":
                        val_end -= 1
                    val_raw = text[val_start:val_end]
                    if val_raw:
                        red = _redact_shell_word_value(val_raw)
                        if red != val_raw:
                            replacements.append((val_start, val_end, red))
                else:
                    if eq_quote_close >= val_start:
                        trailing = text[eq_quote_close + 1 : word_end]
                        is_json_trailing = bool(trailing) and (
                            all(tc in ",}]" for tc in trailing)
                            or (trailing.startswith(',"') and '":' in trailing)
                        )
                        if is_json_trailing or not trailing:
                            inner = text[val_start:eq_quote_close]
                            if inner and not _is_full_redacted(inner):
                                replacements.append((val_start, eq_quote_close, "<REDACTED_SECRET>"))
                        else:
                            replacements.append((val_start, word_end, f"<REDACTED_SECRET>{eq_quote}"))
                    elif val_end > val_start:
                        inner = text[val_start:val_end]
                        if not _is_full_redacted(inner):
                            replacements.append((val_start, val_end, "<REDACTED_SECRET>"))
                continue

        if eq_pos < 0:
            low_word = word_logical.lower()
            if _SHELL_FLAG_SPACE_RE.fullmatch(word_logical):
                expect_secret_value = True
                continue
            if cmd_head == "curl" and word_logical in ("-u", "-U", "-b"):
                expect_secret_value = True
                continue
            if cmd_head in ("http", "httpie", "xh") and word_logical in ("-a", "--auth"):
                expect_secret_value = True
                continue
            if low_word in ("--user", "-user", "--http-user", "--ftp-user"):
                if cmd_head in _AUTH_USER_FLAG_CMDS:
                    expect_secret_value = True
                else:
                    expect_user_colon_value = True
                continue

        has_escaped_ws_word = (not nested_spans) and ("\\" in word_raw) and any(ws in word_logical for ws in (" ", "\t"))
        if nested_spans or has_escaped_ws_word:
            is_json_frag = (
                word_raw.startswith(("{", "["))
                or word_raw.endswith(('",', '"}', '"]', '":'))
                or ((not word_raw.startswith("-")) and '","' in word_raw and '":' in word_raw)
            )
            sole_covers_word = False
            if len(nested_spans) == 1:
                qs0, qe0, qk0 = nested_spans[0]
                if qk0 in ("'", '"') and qs0 == word_start + 1 and qe0 in (word_end - 1, word_end):
                    sole_covers_word = True
                elif qk0 == "$'" and qs0 == word_start + 2 and qe0 in (word_end - 1, word_end):
                    sole_covers_word = True
                elif qk0 == "subst" and qs0 in (word_start + 1, word_start + 2) and qe0 in (word_end - 1, word_end):
                    sole_covers_word = True
            has_quote_span = any(qk != "subst" for _, _, qk in nested_spans)

            attached_json_results: Dict[tuple[int, int], tuple[str, str, str]] = {}
            if (not is_json_frag) and (not sole_covers_word) and has_quote_span:
                for qs, qe, qk in nested_spans:
                    if qk in ("'", '"'):
                        inner_j = text[qs:qe]
                        if inner_j.lstrip().startswith(("{", "[")):
                            dec_j = _unescape_shell_dq(inner_j) if qk == '"' else inner_j
                            scrub_j = _scrub_json_document(dec_j, _depth=_depth + 1)
                            if scrub_j is not None:
                                attached_json_results[(qs, qe)] = (dec_j, scrub_j, "valid")
                            elif ":" in dec_j and '"' in dec_j:
                                fb_j = _scrub_embedded_json_spans(dec_j, _depth=_depth + 1)
                                fb_j = _scrub_json_text_fallback(fb_j)
                                if fb_j != dec_j:
                                    attached_json_results[(qs, qe)] = (dec_j, fb_j, "fallback")

            if attached_json_results:
                json_outer: list[tuple[int, int, int, int, str]] = []
                for qs, qe, qk in nested_spans:
                    if (qs, qe) in attached_json_results:
                        outer_s = qs - 1
                        outer_e = (qe + 1) if (qe < word_end and text[qe] == qk) else qe
                        json_outer.append((outer_s, outer_e, qs, qe, qk))

                chunk_cursor = word_start
                for outer_s, outer_e, qs, qe, qk in json_outer:
                    if outer_s > chunk_cursor:
                        c_start = chunk_cursor
                        if c_start == word_start and eq_quote == "" and c_start <= eq_pos < outer_s:
                            c_start = eq_pos + 1
                        if outer_s > c_start:
                            chunk_txt = text[c_start:outer_s]
                            if _depth >= _MAX_SCRUB_DEPTH:
                                replacements.append((c_start, outer_s, "<REDACTED_SECRET>"))
                            else:
                                scrubbed_chunk = _scrub_shell_secret_tokens(chunk_txt, _depth=_depth + 1)
                                if scrubbed_chunk != chunk_txt:
                                    replacements.append((c_start, outer_s, scrubbed_chunk))

                    dec_j, scrub_j, j_mode = attached_json_results[(qs, qe)]
                    if scrub_j != dec_j:
                        rep_j = (
                            scrub_j.replace("\\", "\\\\").replace('"', '\\"')
                            if qk == '"'
                            else scrub_j.replace("'", "\\u0027")
                        )
                        if j_mode == "fallback" and qk == '"' and ("$" in rep_j or "`" in rep_j):
                            rep_j = "<REDACTED_SECRET>" if _depth >= _MAX_SCRUB_DEPTH else _scrub_dq_nested_inner(rep_j, depth=_depth + 1)
                        replacements.append((qs, qe, rep_j))
                    chunk_cursor = outer_e

                if word_end > chunk_cursor:
                    c_start = chunk_cursor
                    if c_start == word_start and eq_quote == "" and c_start <= eq_pos < word_end:
                        c_start = eq_pos + 1
                    if word_end > c_start:
                        chunk_txt = text[c_start:word_end]
                        if _depth >= _MAX_SCRUB_DEPTH:
                            replacements.append((c_start, word_end, "<REDACTED_SECRET>"))
                        else:
                            scrubbed_chunk = _scrub_shell_secret_tokens(chunk_txt, _depth=_depth + 1)
                            if scrubbed_chunk != chunk_txt:
                                replacements.append((c_start, word_end, scrubbed_chunk))
                continue

            if (not is_json_frag) and (not sole_covers_word) and (has_quote_span or has_escaped_ws_word):
                if ("-" in word_logical or "=" in word_logical or "$" in word_logical or "{" in word_logical or "[" in word_logical) and any(
                    ws in word_logical for ws in (" ", "\t", "\n", "\r", "=", ":")
                ):
                    if _depth >= _MAX_SCRUB_DEPTH:
                        replacements.append((word_start, word_end, '"<REDACTED_SECRET>"'))
                    else:
                        scrubbed_logical = _scrub_shell_secret_tokens(word_logical, _depth=_depth + 1)
                        if "{" in scrubbed_logical or "[" in scrubbed_logical:
                            scrubbed_logical = _scrub_embedded_json_spans(scrubbed_logical, _depth=_depth + 1)
                            scrubbed_logical = _scrub_json_text_fallback(scrubbed_logical)
                        if scrubbed_logical != word_logical:
                            if scrubbed_logical in ("<REDACTED_SECRET>", "'<REDACTED_SECRET>'", '"<REDACTED_SECRET>"'):
                                rep_comp = '"<REDACTED_SECRET>"'
                            else:
                                rep_comp = '"' + _escape_shell_dq(scrubbed_logical) + '"'
                                if len(rep_comp) > max(len(word_raw) * 2 + 32, 256):
                                    rep_comp = '"<REDACTED_SECRET>"'
                            replacements.append((word_start, word_end, rep_comp))
            else:
                for qs, qe, qk in nested_spans:
                    inner = text[qs:qe]
                    if qk in ("'", '"') and inner.lstrip().startswith(("{", "[")):
                        dec_json_cand = _unescape_shell_dq(inner) if qk == '"' else inner
                        scrubbed_json = _scrub_json_document(dec_json_cand, _depth=_depth + 1)
                        if scrubbed_json is not None:
                            if scrubbed_json != dec_json_cand:
                                rep_j = (
                                    scrubbed_json.replace("\\", "\\\\").replace('"', '\\"')
                                    if qk == '"'
                                    else scrubbed_json.replace("'", "\\u0027")
                                )
                                replacements.append((qs, qe, rep_j))
                            continue
                        if ":" in dec_json_cand and '"' in dec_json_cand:
                            fb_json_cand = _scrub_embedded_json_spans(dec_json_cand, _depth=_depth + 1)
                            fb_json_cand = _scrub_json_text_fallback(fb_json_cand)
                            if fb_json_cand != dec_json_cand:
                                rep_j = (
                                    fb_json_cand.replace("\\", "\\\\").replace('"', '\\"')
                                    if qk == '"'
                                    else fb_json_cand.replace("'", "\\u0027")
                                )
                                if qk == '"' and ("$" in rep_j or "`" in rep_j):
                                    rep_j = "<REDACTED_SECRET>" if _depth >= _MAX_SCRUB_DEPTH else _scrub_dq_nested_inner(rep_j, depth=_depth + 1)
                                replacements.append((qs, qe, rep_j))
                                continue
                    if ("-" in inner or "=" in inner or "$" in inner or qk == "$'") and any(
                        ws in inner for ws in (" ", "\t", "\n", "\r", "=", "\\")
                    ):
                        if _depth >= _MAX_SCRUB_DEPTH:
                            replacements.append((qs, qe, "<REDACTED_SECRET>"))
                        elif qk == '"':
                            scrubbed_inner = _scrub_dq_nested_inner(inner, depth=_depth + 1)
                            if scrubbed_inner != inner:
                                replacements.append((qs, qe, scrubbed_inner))
                        elif qk == "$'":
                            scrubbed_inner = _scrub_ansic_nested_inner(inner, depth=_depth + 1)
                            if scrubbed_inner != inner:
                                replacements.append((qs, qe, scrubbed_inner))
                        else:
                            scrubbed_inner = _scrub_shell_secret_tokens(inner, _depth=_depth + 1)
                            if scrubbed_inner != inner:
                                replacements.append((qs, qe, scrubbed_inner))

    return replacements


def _scrub_shell_secret_tokens(text: str, *, _depth: int = 0) -> str:
    return _apply_replacements(text, _scrub_shell_secret_tokens_spans(text, _depth=_depth))


def _scrub_embedded_json_spans(text: str, *, _depth: int = 0) -> str:
    """Single-pass O(N) structural scrubber for unquoted embedded JSON objects/arrays (including complete inner objects inside unterminated outer containers)."""
    if (":" not in text) or ('"' not in text) or ("{" not in text and "[" not in text):
        return text
    n = len(text)
    i = 0
    completed: list[tuple[int, int]] = []
    stack_j: list[tuple[int, str]] = []
    in_sq = False
    in_dq = False
    while i < n:
        if in_sq:
            nxt_sq = text.find("'", i)
            if nxt_sq < 0:
                break
            in_sq = False
            i = nxt_sq + 1
            continue
        if in_dq:
            if (m_edq := _EMBED_DQ_SKIP_RE.match(text, i)):
                i = m_edq.end()
                continue
            c = text[i]
            if c == "\\" and i + 1 < n:
                i += 2
                continue
            if c == '"':
                in_dq = False
            i += 1
            continue
        if (m_eo := _EMBED_OUTER_SKIP_RE.match(text, i)):
            i = m_eo.end()
            continue
        c = text[i]
        if not stack_j and c == "'":
            in_sq = True
            i += 1
            continue
        if c == '"':
            in_dq = True
            i += 1
            continue
        if c == "{":
            if stack_j or i == 0 or text[i - 1] in (" ", "\t", "\n", "\r", ":", "=", "("):
                stack_j.append((i, "}"))
            i += 1
            continue
        if c == "[":
            if stack_j or i == 0 or text[i - 1] in (" ", "\t", "\n", "\r", ":", "=", "("):
                stack_j.append((i, "]"))
            i += 1
            continue
        if stack_j and c == stack_j[-1][1]:
            start_pos, _ = stack_j.pop()
            end_pos = i + 1
            while completed and completed[-1][0] >= start_pos:
                completed.pop()
            completed.append((start_pos, end_pos))
            i += 1
            continue
        i += 1

    replacements: list[tuple[int, int, str]] = []
    for s_pos, e_pos in completed:
        seg = text[s_pos:e_pos]
        if ":" in seg and '"' in seg:
            rep = _scrub_json_document(seg, _depth=_depth + 1)
            if rep is not None and rep != seg:
                replacements.append((s_pos, e_pos, rep))
    return _apply_replacements(text, replacements)


class _RawJsonNumber:
    """Marker preserving non-finite JSON numeric literals (e.g. `1e999`) without string-placeholder collisions."""

    __slots__ = ("raw",)

    def __init__(self, raw: str) -> None:
        self.raw = raw


def _dumps_json_with_raw_nums(root: Any, *, ensure_ascii: bool = False) -> str:
    """Single-pass iterative O(N) JSON serializer preserving _RawJsonNumber literals verbatim without collisions."""
    parts: list[str] = []
    stack: list[tuple[str, Any]] = [("val", root)]
    while stack:
        kind, item = stack.pop()
        if kind == "lit":
            parts.append(item)
            continue
        if isinstance(item, _RawJsonNumber):
            parts.append(item.raw)
        elif isinstance(item, dict):
            if not item:
                parts.append("{}")
                continue
            parts.append("{")
            stack.append(("lit", "}"))
            entries = list(item.items())
            for idx_e in range(len(entries) - 1, -1, -1):
                ek, ev = entries[idx_e]
                stack.append(("val", ev))
                stack.append(("lit", ": "))
                stack.append(("lit", json.dumps(ek, ensure_ascii=ensure_ascii, allow_nan=False)))
                if idx_e > 0:
                    stack.append(("lit", ", "))
        elif isinstance(item, list):
            if not item:
                parts.append("[]")
                continue
            parts.append("[")
            stack.append(("lit", "]"))
            for idx_e in range(len(item) - 1, -1, -1):
                stack.append(("val", item[idx_e]))
                if idx_e > 0:
                    stack.append(("lit", ", "))
        else:
            parts.append(json.dumps(item, ensure_ascii=ensure_ascii, allow_nan=False))
    return "".join(parts)


def _is_shell_closing_sq_at(out: str, pos: int) -> bool:
    n_o = len(out)
    return out[pos] == "'" and (
        pos + 1 >= n_o or out[pos + 1] in (" ", "\t", "\r", "\n", ";", "|", "&", ")", '"', "$", "`")
    )


def _scan_malformed_json_value_end(out: str, pos: int) -> int:
    n_o = len(out)
    while pos < n_o and out[pos] not in (",", "]", "}", "\n", "\r"):
        if _is_shell_closing_sq_at(out, pos):
            break
        if out[pos] == '"':
            pos += 1
            while pos < n_o and out[pos] not in ("\n", "\r"):
                if out[pos] == "\\" and pos + 1 < n_o:
                    pos += 2
                    continue
                if out[pos] == '"':
                    pos += 1
                    break
                pos += 1
            continue
        pos += 1
    return pos


def _scrub_json_text_fallback(text: str) -> str:
    """Single-pass O(N) fallback redactor for malformed/truncated JSON secret keys (including \\uXXXX keys, unterminated strings, and nested containers)."""
    if ":" not in text or '"' not in text:
        return text
    out = text
    if "\\u" in out:
        def _norm_u_key(m: re.Match[str]) -> str:
            raw_k = m.group(1)
            if "\\u" not in raw_k:
                return m.group(0)
            try:
                dec_k = json.loads(f'"{raw_k}"')
            except ValueError:
                return m.group(0)
            if isinstance(dec_k, str) and _SECRET_KEY_FULL_RE.fullmatch(dec_k):
                return f'"{dec_k}"{m.group(2)}'
            return m.group(0)

        out = re.sub(r'"((?:[^"\\]|\\u[0-9a-fA-F]{4})+)"(\s*:)', _norm_u_key, out)

    key_pat = re.compile(rf'(?i)"{_SECRET_KEY_NAMES}"\s*:\s*')
    repls: list[tuple[int, int, str]] = []
    n_o = len(out)
    cursor = 0
    for m_key in key_pat.finditer(out):
        if m_key.start() < cursor:
            continue
        pos = m_key.end()
        if pos >= n_o:
            continue
        ch = out[pos]
        if ch == '"':
            s_tok = pos
            s_q = pos + 1
            pos += 1
            while pos < n_o:
                if out[pos] == "\\" and pos + 1 < n_o:
                    pos += 2
                    continue
                if out[pos] == '"':
                    break
                pos += 1
            has_close_q = pos < n_o and out[pos] == '"'
            after_q = (pos + 1) if has_close_q else pos
            if (
                has_close_q
                and after_q < n_o
                and out[after_q] not in (" ", "\t", "\r", "\n", ",", "]", "}")
                and not _is_shell_closing_sq_at(out, after_q)
            ):
                end_mal = _scan_malformed_json_value_end(out, after_q)
                repls.append((s_tok, end_mal, '"<REDACTED_SECRET>"'))
                cursor = end_mal
            else:
                inner_s = out[s_q:pos]
                if inner_s and not _is_full_redacted(inner_s):
                    repls.append((s_q, pos, "<REDACTED_SECRET>"))
                cursor = after_q
        elif ch in "-0123456789":
            s_n = pos
            while pos < n_o and out[pos] in "0123456789.+-eE":
                pos += 1
            if (
                pos < n_o
                and out[pos] not in (" ", "\t", "\r", "\n", ",", "]", "}")
                and not _is_shell_closing_sq_at(out, pos)
            ):
                pos = _scan_malformed_json_value_end(out, pos)
            repls.append((s_n, pos, '"<REDACTED_SECRET>"'))
            cursor = pos
        elif ch in ("[", "{"):
            first_close = "]" if ch == "[" else "}"
            val_stack: list[list[Any]] = [[first_close, ch == "{"]]
            open_counts = {"]": 1 if first_close == "]" else 0, "}": 1 if first_close == "}" else 0}
            pos += 1
            while pos < n_o and val_stack:
                c = out[pos]
                if c in (" ", "\t", "\r", "\n"):
                    pos += 1
                    continue
                top_close, expect_key = val_stack[-1][0], val_stack[-1][1]
                if c == top_close:
                    val_stack.pop()
                    open_counts[top_close] -= 1
                    pos += 1
                    continue
                if c in ("]", "}"):
                    if open_counts[c] == 0:
                        break
                    while val_stack:
                        popped_close = val_stack.pop()[0]
                        open_counts[popped_close] -= 1
                        if popped_close == c:
                            break
                    pos += 1
                    continue
                if c == ",":
                    if top_close == "}":
                        val_stack[-1][1] = True
                    pos += 1
                    continue
                if c == ":":
                    if top_close == "}":
                        val_stack[-1][1] = False
                    pos += 1
                    continue
                if c == '"':
                    s_tok = pos
                    s_q = pos + 1
                    pos += 1
                    while pos < n_o:
                        if out[pos] == "\\" and pos + 1 < n_o:
                            pos += 2
                            continue
                        if out[pos] == '"':
                            break
                        pos += 1
                    has_close_q = pos < n_o and out[pos] == '"'
                    after_q = (pos + 1) if has_close_q else pos
                    is_real_key = False
                    if expect_key and has_close_q:
                        k_peek = after_q
                        while k_peek < n_o and out[k_peek] in (" ", "\t", "\r", "\n"):
                            k_peek += 1
                        if k_peek < n_o and out[k_peek] == ":":
                            is_real_key = True
                    if is_real_key:
                        pos = after_q
                        continue
                    if (
                        has_close_q
                        and after_q < n_o
                        and out[after_q] not in (" ", "\t", "\r", "\n", ",", "]", "}")
                        and not _is_shell_closing_sq_at(out, after_q)
                    ):
                        end_mal = _scan_malformed_json_value_end(out, after_q)
                        repls.append((s_tok, end_mal, '"<REDACTED_SECRET>"'))
                        pos = end_mal
                    else:
                        inner_el = out[s_q:pos]
                        if inner_el and not _is_full_redacted(inner_el):
                            repls.append((s_q, pos, "<REDACTED_SECRET>"))
                        pos = after_q
                    continue
                if not expect_key and c in ("{", "["):
                    next_close = "}" if c == "{" else "]"
                    val_stack.append([next_close, c == "{"])
                    open_counts[next_close] += 1
                    pos += 1
                    continue
                if not expect_key and c in "-0123456789":
                    s_n = pos
                    while pos < n_o and out[pos] in "0123456789.+-eE":
                        pos += 1
                    if (
                        pos < n_o
                        and out[pos] not in (" ", "\t", "\r", "\n", ",", "]", "}")
                        and not _is_shell_closing_sq_at(out, pos)
                    ):
                        pos = _scan_malformed_json_value_end(out, pos)
                    repls.append((s_n, pos, '"<REDACTED_SECRET>"'))
                    continue
                if not expect_key and (
                    out.startswith("null", pos) or out.startswith("true", pos) or out.startswith("false", pos)
                ):
                    kw_len = 5 if out.startswith("false", pos) else 4
                    if pos + kw_len >= n_o or out[pos + kw_len] in (" ", "\t", "\r", "\n", ",", "]", "}") or _is_shell_closing_sq_at(out, pos + kw_len):
                        pos += kw_len
                        continue
                if _is_shell_closing_sq_at(out, pos):
                    break
                s_u = pos
                pos = _scan_malformed_json_value_end(out, pos)
                if pos > s_u:
                    if not _is_full_redacted(out[s_u:pos].strip()):
                        repls.append((s_u, pos, '"<REDACTED_SECRET>"'))
                else:
                    pos += 1
            if (
                not val_stack
                and pos < n_o
                and out[pos] not in (" ", "\t", "\r", "\n", ",", "]", "}")
                and not _is_shell_closing_sq_at(out, pos)
            ):
                s_u = pos
                pos = _scan_malformed_json_value_end(out, pos)
                if pos > s_u and out[s_u:pos] != '"<REDACTED_SECRET>"' and not _is_full_redacted(out[s_u:pos].strip()):
                    repls.append((s_u, pos, '"<REDACTED_SECRET>"'))
            cursor = pos
        elif out.startswith("null", pos) or out.startswith("true", pos) or out.startswith("false", pos):
            kw_len = 5 if out.startswith("false", pos) else 4
            if pos + kw_len >= n_o or out[pos + kw_len] in (" ", "\t", "\r", "\n", ",", "]", "}") or _is_shell_closing_sq_at(out, pos + kw_len):
                cursor = pos + kw_len
                continue
            s_u = pos
            pos = _scan_malformed_json_value_end(out, pos)
            if pos > s_u and not _is_full_redacted(out[s_u:pos].strip()):
                repls.append((s_u, pos, '"<REDACTED_SECRET>"'))
            cursor = pos
        else:
            s_u = pos
            pos = _scan_malformed_json_value_end(out, pos)
            if pos > s_u and not _is_full_redacted(out[s_u:pos].strip()):
                repls.append((s_u, pos, '"<REDACTED_SECRET>"'))
            cursor = pos
    return _apply_replacements(out, repls)


def _scrub_text_non_json(text: str, *, _depth: int = 0) -> str:
    out = _scrub_pem_keys(text)
    out = _scrub_embedded_json_spans(out, _depth=_depth)
    if "@" in out and "://" in out:
        out = _URL_USERINFO_RE.sub(r"\1<REDACTED_AUTH>@", out)
    low = out.lower()
    if ":" in out and "authorization" in low:
        out = _AUTH_SCHEME_HEADER_RE.sub(lambda m: m.group(0) if _is_full_redacted(m.group(3)) else f"{m.group(1)}{m.group(2)} <REDACTED_SECRET>", out)
        out = _AUTH_BARE_HEADER_RE.sub(lambda m: m.group(0) if m.group(2).lower() in ("bearer", "basic", "token") or _is_full_redacted(m.group(2)) else f"{m.group(1)}<REDACTED_SECRET>", out)
    if ":" in out and "cookie" in low:
        out = _scrub_cookie_headers(out)
    if "bearer" in low or "basic" in low:
        out = _BEARER_STANDALONE_RE.sub(lambda m: m.group(0) if _is_full_redacted(m.group(2)) else f"{m.group(1)} <REDACTED_SECRET>", out)
    out = _scrub_json_text_fallback(out)
    prev_out = out
    out = _scrub_shell_secret_tokens(out, _depth=_depth)
    if out != prev_out:
        low = out.lower()
    if ("=" in out or ":" in out) and any(stem in low for stem in _SECRET_STEMS):
        if "=" in out:
            out = _KV_EQ_SECRET_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{_redact_shell_word_value(m.group(3) or '')}", out)
        if ":" in out:
            out = _KV_COLON_SECRET_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{_redact_shell_word_value(m.group(3) or '')}", out)
    out = _scrub_known_tokens(out)
    if "." in out and _IPV4_QUICK_RE.search(out):
        out = _IPV4_RE.sub(lambda m: m.group(1) if m.group(1) == "127.0.0.1" else "<REDACTED_IP>", out)
    return out


def _scrub_json_document(text: str, *, _depth: int = 0) -> Optional[str]:
    """Structurally scrub valid JSON objects/arrays in-place on decoded string values without corrupting JSON syntax."""
    stripped = text.strip()
    if not stripped or stripped[0] not in ("{", "["):
        return None
    lead = text[: len(text) - len(text.lstrip())]
    trail = text[len(text.rstrip()) :]
    fallback_redacted = lead + ('["<REDACTED_SECRET>"]' if stripped[0] == "[" else '{"redacted": "<REDACTED_SECRET>"}') + trail

    if len(stripped) > 512:
        cur_d = 0
        in_s = False
        idx_d = 0
        n_s = len(stripped)
        while idx_d < n_s:
            ch_d = stripped[idx_d]
            if in_s:
                if ch_d == "\\" and idx_d + 1 < n_s:
                    idx_d += 2
                    continue
                if ch_d == '"':
                    in_s = False
                idx_d += 1
                continue
            if ch_d == '"':
                in_s = True
            elif ch_d in ("{", "["):
                cur_d += 1
                if cur_d > 512:
                    return fallback_redacted
            elif ch_d in ("}", "]"):
                cur_d = max(0, cur_d - 1)
            idx_d += 1

    if stripped[0] == "{":
        first_inner = stripped[1:].lstrip()[:1]
        if first_inner not in ('"', "}"):
            return None

    has_dup_keys = False
    saw_raw_num = False

    def _pairs_hook(pairs: list[tuple[str, Any]]) -> Dict[str, Any]:
        nonlocal has_dup_keys
        out_d: Dict[str, Any] = {}
        for pk, pv in pairs:
            if pk in out_d:
                has_dup_keys = True
            out_d[pk] = pv
        return out_d

    def _parse_float(raw_num: str) -> Any:
        nonlocal saw_raw_num
        val = float(raw_num)
        if math.isfinite(val):
            return val
        saw_raw_num = True
        return _RawJsonNumber(raw_num)

    try:
        root = json.loads(stripped, object_pairs_hook=_pairs_hook, parse_float=_parse_float)
    except RecursionError:
        return fallback_redacted
    except ValueError:
        return None
    if not isinstance(root, (dict, list)):
        return None

    changed = False
    stack: list[tuple[Any, int, bool]] = [(root, 0, False)]
    while stack:
        node, lvl, force_red = stack.pop()
        if isinstance(node, dict):
            for k in list(node.keys()):
                v = node[k]
                is_sec_k = force_red or (isinstance(k, str) and bool(_SECRET_KEY_FULL_RE.fullmatch(k)))
                if is_sec_k:
                    if isinstance(v, str):
                        if not _is_full_redacted(v):
                            node[k] = "<REDACTED_SECRET>"
                            changed = True
                    elif isinstance(v, (int, float, _RawJsonNumber)) and not isinstance(v, bool):
                        node[k] = "<REDACTED_SECRET>"
                        changed = True
                    elif isinstance(v, (dict, list)):
                        if lvl >= 32:
                            node[k] = "<REDACTED_SECRET>"
                            changed = True
                        else:
                            stack.append((v, lvl + 1, True))
                elif isinstance(v, str):
                    if _depth >= _MAX_SCRUB_DEPTH:
                        if v and not _is_full_redacted(v):
                            node[k] = "<REDACTED_SECRET>"
                            changed = True
                    else:
                        sv = _scrub_json_document(v, _depth=_depth + 1)
                        if sv is None:
                            sv = _scrub_text_non_json(v, _depth=_depth)
                        if sv != v:
                            node[k] = sv
                            changed = True
                elif isinstance(v, (dict, list)):
                    if lvl >= 32:
                        node[k] = "<REDACTED_SECRET>"
                        changed = True
                    else:
                        stack.append((v, lvl + 1, False))
        elif isinstance(node, list):
            for idx_item in range(len(node)):
                v = node[idx_item]
                if force_red:
                    if isinstance(v, str):
                        if not _is_full_redacted(v):
                            node[idx_item] = "<REDACTED_SECRET>"
                            changed = True
                    elif isinstance(v, (int, float, _RawJsonNumber)) and not isinstance(v, bool):
                        node[idx_item] = "<REDACTED_SECRET>"
                        changed = True
                    elif isinstance(v, (dict, list)):
                        if lvl >= 32:
                            node[idx_item] = "<REDACTED_SECRET>"
                            changed = True
                        else:
                            stack.append((v, lvl + 1, True))
                elif isinstance(v, str):
                    if _depth >= _MAX_SCRUB_DEPTH:
                        if v and not _is_full_redacted(v):
                            node[idx_item] = "<REDACTED_SECRET>"
                            changed = True
                    else:
                        sv = _scrub_json_document(v, _depth=_depth + 1)
                        if sv is None:
                            sv = _scrub_text_non_json(v, _depth=_depth)
                        if sv != v:
                            node[idx_item] = sv
                            changed = True
                elif isinstance(v, (dict, list)):
                    if lvl >= 32:
                        node[idx_item] = "<REDACTED_SECRET>"
                        changed = True
                    else:
                        stack.append((v, lvl + 1, False))

    if not changed and not has_dup_keys:
        return text
    try:
        if saw_raw_num:
            serialized = _dumps_json_with_raw_nums(root, ensure_ascii=False)
            try:
                serialized.encode("utf-8")
            except UnicodeEncodeError:
                serialized = _dumps_json_with_raw_nums(root, ensure_ascii=True)
        else:
            serialized = json.dumps(root, ensure_ascii=False, allow_nan=False)
            try:
                serialized.encode("utf-8")
            except UnicodeEncodeError:
                serialized = json.dumps(root, ensure_ascii=True, allow_nan=False)
        return lead + serialized + trail
    except (ValueError, RecursionError):
        return fallback_redacted


_SCRUB_CLEAN_LOCK = threading.Lock()
_SCRUB_CLEAN_MEMO: dict[str, str] = {}


def _scrub(text: str) -> str:
    out = str(text or "")
    if not out:
        return out
    if len(out) <= 131072:
        with _SCRUB_CLEAN_LOCK:
            if out in _SCRUB_CLEAN_MEMO:
                return out
    if (json_out := _scrub_json_document(out)) is not None:
        res = json_out
    else:
        res = _scrub_text_non_json(out)
    if res == out and len(out) <= 131072:
        with _SCRUB_CLEAN_LOCK:
            if out not in _SCRUB_CLEAN_MEMO:
                total_chars = sum(map(len, _SCRUB_CLEAN_MEMO))
                while _SCRUB_CLEAN_MEMO and (
                    len(_SCRUB_CLEAN_MEMO) >= 256 or total_chars + len(out) > 4194304
                ):
                    evicted = next(iter(_SCRUB_CLEAN_MEMO))
                    _SCRUB_CLEAN_MEMO.pop(evicted, None)
                    total_chars -= len(evicted)
                _SCRUB_CLEAN_MEMO[out] = out
    return res


def _resolve_inbox_root(home_override: Optional[str] = None) -> pathlib.Path:
    raw = str(home_override or os.environ.get("AGENT_LENS_HOME") or "").strip()
    base = pathlib.Path(raw).expanduser() if raw else (pathlib.Path.home() / ".agent-lens")
    return base / "live_inbox"


def _is_safe_private_dir(path: pathlib.Path) -> bool:
    try:
        st = os.lstat(str(path))
    except OSError:
        return False
    if not stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode):
        return False
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        return False
    if (st.st_mode & 0o022) != 0:
        return False
    return True


def _ensure_private_dir(path: pathlib.Path) -> bool:
    try:
        try:
            os.lstat(str(path))
            return _is_safe_private_dir(path)
        except FileNotFoundError as exc:
            _ = exc
        # Validate existing ancestors up to the first missing parent do not traverse a symlink leaf
        parent = path.parent
        if parent != path:
            try:
                pst = os.lstat(str(parent))
                if stat.S_ISLNK(pst.st_mode) or not stat.S_ISDIR(pst.st_mode):
                    return False
            except FileNotFoundError:
                parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.mkdir(mode=0o700, exist_ok=True)
        try:
            os.chmod(str(path), 0o700)
        except OSError as exc:
            _ = exc
        return _is_safe_private_dir(path)
    except OSError:
        return False


def _utc_iso(ts: Optional[float] = None) -> str:
    millis = int((time.time() if ts is None else ts) * 1000)
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(millis // 1000)) + f".{millis % 1000:03d}Z"


def _sanitize_single_line(text: str) -> str:
    return " ".join(str(text or "").replace("\x00", "").split()).strip()


_SAFE_ID_CHARS_RE = re.compile(r"^[A-Za-z0-9_.:/-]+$")


def _bound_id(val: Any, fallback_prefix: str = "", max_len: int = 160) -> str:
    """Idempotently canonicalize and bound an identifier identically to lens_data.observation._clean_id."""
    raw = str(val or "").strip()
    if not raw:
        return ""
    scrubbed = _scrub(raw)
    if _SAFE_ID_CHARS_RE.fullmatch(scrubbed) and ".." not in scrubbed:
        if len(scrubbed) <= max_len:
            return scrubbed
        digest = hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:16]
        if max_len >= 18:
            candidate = f"{scrubbed[: max_len - 17]}-{digest}"
            if _scrub(candidate) == candidate and _SAFE_ID_CHARS_RE.fullmatch(candidate) and ".." not in candidate:
                return candidate
        return f"{fallback_prefix}{digest}" if fallback_prefix else digest
    digest = hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:16]
    return f"{fallback_prefix}{digest}" if fallback_prefix else digest


def build_event_from_hook_payload(
    *,
    source: str,
    event_type: str,
    raw_input: Mapping[str, Any],
    session_key: str = "",
    cwd: str = "",
    summary: str = "",
    tool: str = "",
    command: str = "",
    request_id: str = "",
    tool_call_id: str = "",
    turn_id: str = "",
) -> Dict[str, Any]:
    """Extract only bounded, scrubbed metadata from native hook stdin JSON."""
    raw_session = (
        session_key
        or str(raw_input.get("session_id") or raw_input.get("sessionId") or raw_input.get("thread_id") or "").strip()
    )
    eff_cwd_raw = cwd or str(raw_input.get("cwd") or raw_input.get("working_directory") or os.getcwd()).strip()
    eff_cwd = _sanitize_single_line(_scrub(eff_cwd_raw))[:512]

    eff_session = _bound_id(raw_session, "sess-")
    if not eff_session:
        eff_session = "cwd-" + hashlib.sha256(f"{source}:{eff_cwd}".encode("utf-8")).hexdigest()[:12]

    eff_tool = tool or str(raw_input.get("tool_name") or raw_input.get("toolName") or raw_input.get("tool") or "").strip()
    tool_input = raw_input.get("tool_input") if isinstance(raw_input.get("tool_input"), Mapping) else {}
    eff_cmd_raw = command or str(
        raw_input.get("command")
        or tool_input.get("command")
        or tool_input.get("cmd")
        or tool_input.get("CommandLine")
        or ""
    ).strip()
    scrubbed_cmd = _scrub(eff_cmd_raw)
    cmd_truncated = len(eff_cmd_raw) > _MAX_CMD_CHARS or len(scrubbed_cmd) > _MAX_CMD_CHARS

    eff_summary = summary or str(
        raw_input.get("summary")
        or (tool_input.get("description") if event_type == "permission_request" else "")
        or raw_input.get("message")
        or raw_input.get("notification")
        or raw_input.get("reason")
        or raw_input.get("title")
        or ""
    ).strip()
    if not eff_summary and eff_tool:
        eff_summary = f"{event_type}: {eff_tool}"
    elif not eff_summary:
        eff_summary = event_type

    eff_req = _bound_id(request_id or str(raw_input.get("request_id") or raw_input.get("requestId") or ""), "req-")
    eff_call = _bound_id(tool_call_id or str(raw_input.get("tool_use_id") or raw_input.get("call_id")
                                             or raw_input.get("tool_call_id") or raw_input.get("toolCallId") or ""), "call-")
    eff_turn = _bound_id(turn_id or str(raw_input.get("turn_id") or raw_input.get("turnId") or ""), "turn-")
    raw_seq = raw_input.get("sourceSequence") if "sourceSequence" in raw_input else raw_input.get("source_sequence")
    eff_seq = raw_seq if (isinstance(raw_seq, int) and not isinstance(raw_seq, bool) and raw_seq >= 0) else None

    now_ts = time.time()
    # Detached Pi emitters may finish in a different order than the UI callbacks.
    prompt_ms = raw_input.get("promptTimeMs")
    if source == "pi_extension" and isinstance(prompt_ms, int) and 10**12 <= prompt_ms <= now_ts * 1000:
        now_ts = prompt_ms / 1000
    obs_id = f"obs_{int(now_ts * 1000):x}_{secrets.token_hex(4)}"
    ev_out: Dict[str, Any] = {
        "version": 1,
        "observationId": obs_id,
        "source": source,
        "sourceInstance": source,
        "sessionKey": eff_session,
        "eventType": event_type,
        "occurredAt": _utc_iso(now_ts),
        "requestId": eff_req,
        "toolCallId": eff_call,
        "turnId": eff_turn,
        "cwd": eff_cwd,
        "tool": _sanitize_single_line(_scrub(eff_tool))[:80],
        "summary": _sanitize_single_line(_scrub(eff_summary))[:_MAX_SUMMARY_CHARS],
        "command": scrubbed_cmd[:_MAX_CMD_CHARS],
        "commandTruncated": bool(cmd_truncated),
    }
    if eff_seq is not None:
        ev_out["sourceSequence"] = eff_seq
    return ev_out


def emit_pending_event(
    event: Mapping[str, Any],
    *,
    home_override: Optional[str] = None,
) -> Optional[pathlib.Path]:
    """Atomically write an exclusive 0600 JSON observation file into pending/."""
    root = _resolve_inbox_root(home_override)
    pending = root / "pending"
    if not _ensure_private_dir(root) or not _ensure_private_dir(pending):
        return None

    encoded = json.dumps(dict(event), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(encoded) > 32 * 1024:
        return None

    stamp = int(time.time() * 1000)
    nonce = secrets.token_hex(6)
    tmp_name = f".tmp-{stamp}-{nonce}.json"
    final_name = f"{stamp}_{nonce}.json"
    dir_flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        dir_flags |= os.O_DIRECTORY
    if hasattr(os, "O_NOFOLLOW"):
        dir_flags |= os.O_NOFOLLOW

    dir_fd = -1
    try:
        dir_fd = os.open(str(pending), dir_flags)
        dst = os.fstat(dir_fd)
        if not stat.S_ISDIR(dst.st_mode) or (hasattr(os, "getuid") and dst.st_uid != os.getuid()) or (dst.st_mode & 0o022) != 0:
            return None
        file_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            file_flags |= os.O_NOFOLLOW
        fd = os.open(tmp_name, file_flags, 0o600, dir_fd=dir_fd)
        try:
            view = memoryview(encoded)
            written = 0
            while written < len(encoded):
                n = os.write(fd, view[written:])
                if n <= 0:
                    raise OSError("short write")
                written += n
        finally:
            os.close(fd)
        os.link(tmp_name, final_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        os.unlink(tmp_name, dir_fd=dir_fd)
        return pending / final_name
    except OSError:
        if dir_fd >= 0:
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except OSError as exc:
                _ = exc
        return None
    finally:
        if dir_fd >= 0:
            try:
                os.close(dir_fd)
            except OSError as exc:
                _ = exc


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Backread opt-in live observation emitter (never blocks agent).")
    ap.add_argument("--source", required=True, choices=("claude_hook", "codex_hook", "pi_extension", "osc_7501"))
    ap.add_argument("--event", required=True)
    ap.add_argument("--session", default="")
    ap.add_argument("--cwd", default="")
    ap.add_argument("--tool", default="")
    ap.add_argument("--summary", default="")
    ap.add_argument("--command", default="")
    ap.add_argument("--request-id", default="")
    ap.add_argument("--home", default="")
    ap.add_argument("--no-stdin", action="store_true")
    args = ap.parse_args(argv)

    raw_input: Dict[str, Any] = {}
    if not args.no_stdin and not sys.stdin.isatty():
        try:
            raw_bytes = sys.stdin.buffer.read(_MAX_STDIN_BYTES)
            if raw_bytes.strip():
                parsed = json.loads(raw_bytes.decode("utf-8", errors="replace"))
                if isinstance(parsed, dict):
                    raw_input = parsed
        except (OSError, ValueError, RecursionError):
            raw_input = {}

    ev = build_event_from_hook_payload(
        source=args.source,
        event_type=args.event,
        raw_input=raw_input,
        session_key=args.session,
        cwd=args.cwd,
        summary=args.summary,
        tool=args.tool,
        command=args.command,
        request_id=args.request_id,
    )
    emit_pending_event(ev, home_override=args.home or None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
