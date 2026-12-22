"""Zero-dependency TOML loader using stdlib tomllib (3.11+) with pure-Python 3.9+ fallback."""

from __future__ import annotations

import re
from typing import Any, Dict, List, Tuple

try:
    import tomllib as _STDLIB_TOMLLIB  # type: ignore[import-not-found]
except ImportError:
    _STDLIB_TOMLLIB = None


class TomlDecodeError(ValueError):
    """Raised when a TOML document cannot be parsed."""


_BARE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_INT_RE = re.compile(r"^[+-]?(?:0|[1-9](?:_?\d)*)$")
_FLOAT_RE = re.compile(r"^[+-]?(?:\d(?:_?\d)*\.\d(?:_?\d)*(?:[eE][+-]?\d+)?|\d(?:_?\d)*[eE][+-]?\d+)$")


def loads_toml(text: str, *, force_fallback: bool = False) -> Dict[str, Any]:
    if _STDLIB_TOMLLIB is not None and not force_fallback:
        try:
            res = _STDLIB_TOMLLIB.loads(text)
            if isinstance(res, dict):
                return res
        except ValueError as exc:
            raise TomlDecodeError(str(exc)) from exc
    return _PureTomlParser(text).parse()


class _PureTomlParser:
    def __init__(self, src: str) -> None:
        self.src = src.replace("\r\n", "\n")
        self.n = len(self.src)
        self.pos = 0

    def parse(self) -> Dict[str, Any]:
        root: Dict[str, Any] = {}
        cur_table = root
        while True:
            self._skip_ws_and_comments(newlines=True)
            if self.pos >= self.n:
                break
            ch = self.src[self.pos]
            if ch == "[":
                is_array_table = self._peek(1) == "["
                self.pos += 2 if is_array_table else 1
                key_path = self._parse_key_path()
                self._skip_ws_only()
                if is_array_table:
                    if self.src[self.pos : self.pos + 2] != "]]":
                        raise TomlDecodeError(f"Expected ']]' at offset {self.pos}")
                    self.pos += 2
                    cur_table = self._ensure_array_table(root, key_path)
                else:
                    if self._cur() != "]":
                        raise TomlDecodeError(f"Expected ']' at offset {self.pos}")
                    self.pos += 1
                    cur_table = self._ensure_table(root, key_path)
                self._expect_eol()
            else:
                key_path = self._parse_key_path()
                self._skip_ws_only()
                if self._cur() != "=":
                    raise TomlDecodeError(f"Expected '=' after key at offset {self.pos}")
                self.pos += 1
                self._skip_ws_only()
                val = self._parse_value()
                self._assign_key_path(cur_table, key_path, val)
                self._expect_eol()
        return root

    def _cur(self) -> str:
        return self.src[self.pos] if self.pos < self.n else ""

    def _peek(self, delta: int) -> str:
        idx = self.pos + delta
        return self.src[idx] if 0 <= idx < self.n else ""

    def _skip_ws_only(self) -> None:
        while self.pos < self.n and self.src[self.pos] in (" ", "\t"):
            self.pos += 1

    def _skip_ws_and_comments(self, *, newlines: bool) -> None:
        while self.pos < self.n:
            ch = self.src[self.pos]
            if ch in (" ", "\t") or (newlines and ch == "\n"):
                self.pos += 1
            elif ch == "#":
                while self.pos < self.n and self.src[self.pos] != "\n":
                    self.pos += 1
            else:
                break

    def _expect_eol(self) -> None:
        self._skip_ws_only()
        if self.pos < self.n and self.src[self.pos] == "#":
            while self.pos < self.n and self.src[self.pos] != "\n":
                self.pos += 1
        if self.pos < self.n:
            if self.src[self.pos] != "\n":
                raise TomlDecodeError(f"Unexpected trailing token at offset {self.pos}: {self.src[self.pos]!r}")
            self.pos += 1

    def _parse_key_segment(self) -> str:
        self._skip_ws_only()
        ch = self._cur()
        if ch == '"':
            return self._parse_basic_string(multiline_allowed=False)
        if ch == "'":
            return self._parse_literal_string(multiline_allowed=False)
        start = self.pos
        while self.pos < self.n and (self.src[self.pos].isalnum() or self.src[self.pos] in ("_", "-")):
            self.pos += 1
        seg = self.src[start : self.pos]
        if not seg or not _BARE_KEY_RE.match(seg):
            raise TomlDecodeError(f"Invalid TOML key at offset {start}")
        return seg

    def _parse_key_path(self) -> List[str]:
        parts = [self._parse_key_segment()]
        while True:
            self._skip_ws_only()
            if self._cur() == ".":
                self.pos += 1
                parts.append(self._parse_key_segment())
            else:
                break
        return parts

    def _ensure_table(self, root: Dict[str, Any], path: List[str]) -> Dict[str, Any]:
        node = root
        for seg in path:
            existing = node.get(seg)
            if existing is None:
                child: Dict[str, Any] = {}
                node[seg] = child
                node = child
            elif isinstance(existing, dict):
                node = existing
            elif isinstance(existing, list) and existing and isinstance(existing[-1], dict):
                node = existing[-1]
            else:
                raise TomlDecodeError(f"Cannot redefine non-table key {seg!r} as table")
        return node

    def _ensure_array_table(self, root: Dict[str, Any], path: List[str]) -> Dict[str, Any]:
        parent = self._ensure_table(root, path[:-1]) if len(path) > 1 else root
        leaf = path[-1]
        existing = parent.get(leaf)
        new_item: Dict[str, Any] = {}
        if existing is None:
            parent[leaf] = [new_item]
        elif isinstance(existing, list):
            existing.append(new_item)
        else:
            raise TomlDecodeError(f"Key {leaf!r} is already defined as non-array")
        return new_item

    def _assign_key_path(self, table: Dict[str, Any], path: List[str], value: Any) -> None:
        target = self._ensure_table(table, path[:-1]) if len(path) > 1 else table
        leaf = path[-1]
        if leaf in target:
            raise TomlDecodeError(f"Duplicate TOML key: {leaf!r}")
        target[leaf] = value

    def _parse_value(self) -> Any:
        ch = self._cur()
        if not ch:
            raise TomlDecodeError("Unexpected EOF while parsing value")
        if ch == '"':
            return self._parse_basic_string(multiline_allowed=True)
        if ch == "'":
            return self._parse_literal_string(multiline_allowed=True)
        if ch == "[":
            return self._parse_array()
        if ch == "{":
            return self._parse_inline_table()
        return self._parse_scalar()

    def _parse_basic_string(self, *, multiline_allowed: bool) -> str:
        if multiline_allowed and self.src[self.pos : self.pos + 3] == '"""':
            self.pos += 3
            if self._cur() == "\n":
                self.pos += 1
            out: List[str] = []
            while self.pos < self.n:
                if self.src[self.pos : self.pos + 3] == '"""':
                    self.pos += 3
                    while self._cur() == '"' and len(out) < 2:
                        out.append('"')
                        self.pos += 1
                    return "".join(out)
                if self.src[self.pos] == "\\":
                    self.pos += 1
                    if self.pos < self.n and self.src[self.pos] in (" ", "\t", "\n"):
                        while self.pos < self.n and self.src[self.pos] in (" ", "\t", "\n"):
                            self.pos += 1
                        continue
                    out.append(self._parse_escape_char())
                else:
                    out.append(self.src[self.pos])
                    self.pos += 1
            raise TomlDecodeError("Unterminated multiline basic string")

        self.pos += 1
        chars: List[str] = []
        while self.pos < self.n:
            ch = self.src[self.pos]
            if ch == '"':
                self.pos += 1
                return "".join(chars)
            if ch == "\n":
                raise TomlDecodeError("Unescaped newline in basic string")
            if ch == "\\":
                self.pos += 1
                chars.append(self._parse_escape_char())
            else:
                chars.append(ch)
                self.pos += 1
        raise TomlDecodeError("Unterminated basic string")

    def _parse_escape_char(self) -> str:
        if self.pos >= self.n:
            raise TomlDecodeError("Trailing backslash in string")
        esc = self.src[self.pos]
        self.pos += 1
        simple = {
            "b": "\b",
            "t": "\t",
            "n": "\n",
            "f": "\f",
            "r": "\r",
            '"': '"',
            "\\": "\\",
        }
        if esc in simple:
            return simple[esc]
        if esc in ("u", "U"):
            width = 4 if esc == "u" else 8
            hex_part = self.src[self.pos : self.pos + width]
            if len(hex_part) != width:
                raise TomlDecodeError(f"Incomplete unicode escape \\{esc}{hex_part}")
            self.pos += width
            try:
                return chr(int(hex_part, 16))
            except ValueError as exc:
                raise TomlDecodeError(f"Invalid unicode escape \\{esc}{hex_part}") from exc
        raise TomlDecodeError(f"Invalid string escape \\{esc}")

    def _parse_literal_string(self, *, multiline_allowed: bool) -> str:
        if multiline_allowed and self.src[self.pos : self.pos + 3] == "'''":
            self.pos += 3
            if self._cur() == "\n":
                self.pos += 1
            end = self.src.find("'''", self.pos)
            if end < 0:
                raise TomlDecodeError("Unterminated multiline literal string")
            val = self.src[self.pos : end]
            self.pos = end + 3
            return val
        self.pos += 1
        end = self.src.find("'", self.pos)
        nl = self.src.find("\n", self.pos)
        if end < 0 or (nl >= 0 and nl < end):
            raise TomlDecodeError("Unterminated literal string")
        val = self.src[self.pos : end]
        self.pos = end + 1
        return val

    def _parse_array(self) -> List[Any]:
        self.pos += 1
        items: List[Any] = []
        while True:
            self._skip_ws_and_comments(newlines=True)
            if self._cur() == "]":
                self.pos += 1
                return items
            items.append(self._parse_value())
            self._skip_ws_and_comments(newlines=True)
            ch = self._cur()
            if ch == ",":
                self.pos += 1
                continue
            if ch == "]":
                self.pos += 1
                return items
            raise TomlDecodeError(f"Expected ',' or ']' in array at offset {self.pos}")

    def _parse_inline_table(self) -> Dict[str, Any]:
        self.pos += 1
        tbl: Dict[str, Any] = {}
        while True:
            self._skip_ws_only()
            if self._cur() == "}":
                self.pos += 1
                return tbl
            key_path = self._parse_key_path()
            self._skip_ws_only()
            if self._cur() != "=":
                raise TomlDecodeError(f"Expected '=' in inline table at offset {self.pos}")
            self.pos += 1
            self._skip_ws_only()
            val = self._parse_value()
            self._assign_key_path(tbl, key_path, val)
            self._skip_ws_only()
            ch = self._cur()
            if ch == ",":
                self.pos += 1
                continue
            if ch == "}":
                self.pos += 1
                return tbl
            raise TomlDecodeError(f"Expected ',' or '}}' in inline table at offset {self.pos}")

    def _parse_scalar(self) -> Any:
        start = self.pos
        while self.pos < self.n and self.src[self.pos] not in (" ", "\t", "\n", "#", ",", "]", "}"):
            self.pos += 1
        token = self.src[start : self.pos].strip()
        if not token:
            raise TomlDecodeError(f"Empty scalar value at offset {start}")
        if token == "true":
            return True
        if token == "false":
            return False
        low = token.lower()
        if low.startswith(("0x", "0o", "0b")):
            try:
                return int(token.replace("_", ""), 0)
            except ValueError as exc:
                raise TomlDecodeError(f"Invalid integer {token!r}") from exc
        if _INT_RE.match(token):
            return int(token.replace("_", ""), 10)
        if _FLOAT_RE.match(token):
            return float(token.replace("_", ""))
        raise TomlDecodeError(f"Unsupported TOML literal {token!r} at offset {start}")
