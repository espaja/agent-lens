"""Design token convergence and WCAG 2.1 AA contrast audit tests."""

from __future__ import annotations

import re
import unittest
from pathlib import Path
from typing import Dict, List, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
WEB_SRC_DIR = REPO_ROOT / "web" / "src"
STYLES_DIR = WEB_SRC_DIR / "styles"
TOKENS_CSS = STYLES_DIR / "tokens.css"
MAIN_TSX = WEB_SRC_DIR / "main.tsx"

ALLOWED_FONT_SIZE_RE = re.compile(
    r"^(?:var\(--text-(?:caption|body|title|display)\)|inherit)$"
)
ALLOWED_TOKEN_ROOT_SELECTORS = frozenset({":root", "html.dark-film"})
FORBIDDEN_SCOPED_TOKEN_PREFIXES = (
    "--surface-",
    "--text-",
    "--border-",
    "--status-",
    "--signal-",
    "--action-mono-",
    "--accent-",
    "--ink-",
    "--font-",
    "--leading-",
    "--tp-",
)
FORBIDDEN_SCOPED_TOKEN_EXACT = frozenset(
    {
        "--radius-sm",
        "--radius-md",
        "--radius-lg",
        "--radius-pill",
        "--focus-ring",
        "--active",
        "--accent",
        "--muted",
        "--danger",
        "--warn",
    }
)
CSS_CUSTOM_PROP_DECL_RE = re.compile(r"(--[\w-]+)\s*:")
CSS_VAR_REF_RE = re.compile(r"var\(\s*(--[\w-]+)")


def _strip_css_comments(text: str) -> str:
    return re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)


def _hex_to_rgb(hex_color: str) -> Tuple[int, int, int]:
    cleaned = hex_color.lstrip("#")
    if len(cleaned) == 3:
        cleaned = "".join(ch * 2 for ch in cleaned)
    if len(cleaned) != 6:
        raise ValueError(f"Unsupported hex color length: {hex_color!r}")
    return (
        int(cleaned[0:2], 16),
        int(cleaned[2:4], 16),
        int(cleaned[4:6], 16),
    )


def _relative_luminance(rgb: Tuple[int, int, int]) -> float:
    def _channel(value: int) -> float:
        srgb = value / 255.0
        if srgb <= 0.03928:
            return srgb / 12.92
        return ((srgb + 0.055) / 1.055) ** 2.4

    r, g, b = rgb
    return 0.2126 * _channel(r) + 0.7152 * _channel(g) + 0.0722 * _channel(b)


def _contrast_ratio(hex_a: str, hex_b: str) -> float:
    lum_a = _relative_luminance(_hex_to_rgb(hex_a))
    lum_b = _relative_luminance(_hex_to_rgb(hex_b))
    lighter = max(lum_a, lum_b)
    darker = min(lum_a, lum_b)
    return (lighter + 0.05) / (darker + 0.05)


def _rgb_chroma(hex_color: str) -> int:
    r, g, b = _hex_to_rgb(hex_color)
    return max(r, g, b) - min(r, g, b)


def _parse_theme_hex_tokens(tokens_text: str) -> Tuple[Dict[str, str], Dict[str, str]]:
    stripped = _strip_css_comments(tokens_text)
    root_match = re.search(r":root\s*\{([^}]+)\}", stripped, flags=re.DOTALL)
    dark_match = re.search(r"html\.dark-film\s*\{([^}]+)\}", stripped, flags=re.DOTALL)
    if not root_match or not dark_match:
        raise AssertionError("tokens.css must define both :root and html.dark-film blocks")

    token_re = re.compile(r"(--[\w-]+)\s*:\s*(#[0-9a-fA-F]{3,6})\s*;")
    light_tokens = dict(token_re.findall(root_match.group(1)))
    dark_tokens = dict(token_re.findall(dark_match.group(1)))
    return light_tokens, dark_tokens


def _iter_css_rule_blocks(css_text: str) -> List[Tuple[str, str]]:
    """Return (selector, declaration_body) for every leaf rule block, recursing into @-rules."""
    stripped = _strip_css_comments(css_text)
    results: List[Tuple[str, str]] = []
    n = len(stripped)
    i = 0
    while i < n:
        brace_open = stripped.find("{", i)
        if brace_open == -1:
            break
        header = stripped[i:brace_open].strip()
        # Drop any preceding top-level statements (e.g. @import ...;)
        if ";" in header:
            header = header.rsplit(";", 1)[-1].strip()
        depth = 1
        j = brace_open + 1
        while j < n and depth > 0:
            ch = stripped[j]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
            j += 1
        body = stripped[brace_open + 1 : j - 1]
        if header.startswith("@"):
            results.extend(_iter_css_rule_blocks(body))
        elif header:
            results.append((header, body))
        i = j
    return results


def _parse_defined_css_tokens(tokens_text: str) -> Tuple[set[str], set[str]]:
    """Return (all_defined_tokens, root_theme_tokens) from tokens.css."""
    all_defined: set[str] = set()
    root_theme: set[str] = set()
    for selector, body in _iter_css_rule_blocks(tokens_text):
        props = set(CSS_CUSTOM_PROP_DECL_RE.findall(body))
        all_defined.update(props)
        parts = [part.strip() for part in selector.split(",") if part.strip()]
        if parts and all(part in ALLOWED_TOKEN_ROOT_SELECTORS for part in parts):
            root_theme.update(props)
    return all_defined, root_theme


def _find_scoped_token_overrides(css_text: str, root_tokens: set[str]) -> List[str]:
    violations: List[str] = []
    for selector, body in _iter_css_rule_blocks(css_text):
        parts = [part.strip() for part in selector.split(",") if part.strip()]
        if parts and all(part in ALLOWED_TOKEN_ROOT_SELECTORS for part in parts):
            continue
        for prop in CSS_CUSTOM_PROP_DECL_RE.findall(body):
            if (
                prop in root_tokens
                or prop in FORBIDDEN_SCOPED_TOKEN_EXACT
                or prop.startswith(FORBIDDEN_SCOPED_TOKEN_PREFIXES)
            ):
                compact_sel = " ".join(selector.split())
                violations.append(f"{compact_sel} overrides {prop}")
    return violations


def _find_undefined_css_var_refs(
    source_text: str, defined_tokens: set[str], *, strip_css_comments: bool = False
) -> List[Tuple[int, str]]:
    text = _strip_css_comments(source_text) if strip_css_comments else source_text
    violations: List[Tuple[int, str]] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        for match in CSS_VAR_REF_RE.finditer(line):
            var_name = match.group(1)
            if var_name not in defined_tokens:
                violations.append((lineno, var_name))
    return violations


class DesignTokenAuditTests(unittest.TestCase):
    def _non_token_stylesheets(self) -> List[Path]:
        files = sorted(p for p in STYLES_DIR.glob("*.css") if p.name != "tokens.css")
        self.assertGreaterEqual(len(files), 6, "Expected all 6 feature stylesheets")
        return files

    def test_tokens_css_imported_first_in_main_tsx(self) -> None:
        source = MAIN_TSX.read_text(encoding="utf-8")
        css_imports = re.findall(r'import\s+["\'](\./styles/[^"\']+\.css)["\']\s*;', source)
        self.assertGreaterEqual(len(css_imports), 7)
        self.assertEqual(
            css_imports[0],
            "./styles/tokens.css",
            f"Expected ./styles/tokens.css to be imported first, got {css_imports}",
        )

    def test_zero_raw_color_literals_outside_tokens(self) -> None:
        violations: List[str] = []
        hex_re = re.compile(r"#[0-9a-fA-F]{3,8}\b")
        fn_re = re.compile(r"\b(?:rgba?|hsla?)\s*\(", flags=re.IGNORECASE)

        for css_file in self._non_token_stylesheets():
            content = _strip_css_comments(css_file.read_text(encoding="utf-8"))
            for lineno, line in enumerate(content.splitlines(), start=1):
                if hex_re.search(line) or fn_re.search(line):
                    violations.append(f"{css_file.name}:{lineno}: {line.strip()}")

        self.assertEqual(
            violations,
            [],
            "Found raw color literals outside tokens.css:\n" + "\n".join(violations[:20]),
        )

    def test_zero_raw_font_size_literals_outside_tokens(self) -> None:
        violations: List[str] = []
        fs_re = re.compile(r"font-size\s*:\s*([^;}\n]+)")

        for css_file in self._non_token_stylesheets():
            content = _strip_css_comments(css_file.read_text(encoding="utf-8"))
            for lineno, line in enumerate(content.splitlines(), start=1):
                for match in fs_re.finditer(line):
                    raw_val = match.group(1).strip()
                    if not ALLOWED_FONT_SIZE_RE.match(raw_val):
                        violations.append(f"{css_file.name}:{lineno}: font-size: {raw_val}")

        self.assertEqual(
            violations,
            [],
            "Found raw or non-canonical font-size values outside tokens.css:\n"
            + "\n".join(violations[:20]),
        )

    def test_zero_raw_border_radius_literals_outside_tokens(self) -> None:
        violations: List[str] = []
        br_re = re.compile(r"border-radius\s*:\s*([^;}\n]+)")
        raw_unit_re = re.compile(r"\b[1-9]\d*(?:\.\d+)?(?:px|rem|em)\b")

        for css_file in self._non_token_stylesheets():
            content = _strip_css_comments(css_file.read_text(encoding="utf-8"))
            for lineno, line in enumerate(content.splitlines(), start=1):
                for match in br_re.finditer(line):
                    raw_val = match.group(1).strip()
                    if raw_unit_re.search(raw_val):
                        violations.append(f"{css_file.name}:{lineno}: border-radius: {raw_val}")

        self.assertEqual(
            violations,
            [],
            "Found raw border-radius literals outside tokens.css:\n"
            + "\n".join(violations[:20]),
        )

    def test_zero_transition_all_outside_tokens(self) -> None:
        violations: List[str] = []
        tr_all_re = re.compile(r"transition(?:-property)?\s*:[^;}\n]*\ball\b", flags=re.IGNORECASE)

        for css_file in self._non_token_stylesheets():
            content = _strip_css_comments(css_file.read_text(encoding="utf-8"))
            for lineno, line in enumerate(content.splitlines(), start=1):
                if tr_all_re.search(line):
                    violations.append(f"{css_file.name}:{lineno}: {line.strip()}")

        self.assertEqual(
            violations,
            [],
            "Found forbidden `transition: all` declarations:\n" + "\n".join(violations[:20]),
        )

    def test_wcag_aa_contrast_and_neutral_chroma_in_tokens_css(self) -> None:
        light_tokens, dark_tokens = _parse_theme_hex_tokens(
            TOKENS_CSS.read_text(encoding="utf-8")
        )

        for theme_name, palette in (("light", light_tokens), ("dark", dark_tokens)):
            # 1. Neutral chroma <= 15 for all neutral surface, border, ink, and monochrome action tokens
            neutral_prefixes = ("--surface-", "--border-", "--text-", "--action-mono-")
            neutral_keys = [k for k in palette if k.startswith(neutral_prefixes)]
            self.assertGreaterEqual(
                len(neutral_keys),
                15,
                f"Expected full neutral token ramp in {theme_name} theme",
            )
            for key in neutral_keys:
                chroma = _rgb_chroma(palette[key])
                self.assertLessEqual(
                    chroma,
                    15,
                    f"{theme_name} neutral token {key}={palette[key]} has chroma {chroma} > 15",
                )

            # 2. Text / Surface pairs >= 4.5:1 WCAG AA
            surface_keys = [k for k in palette if k.startswith("--surface-")]
            text_keys = ("--text-primary", "--text-secondary", "--text-muted")
            for surf_key in surface_keys:
                for text_key in text_keys:
                    ratio = _contrast_ratio(palette[text_key], palette[surf_key])
                    self.assertGreaterEqual(
                        ratio,
                        4.5,
                        f"{theme_name} text pair {text_key} ({palette[text_key]}) on "
                        f"{surf_key} ({palette[surf_key]}) contrast {ratio:.2f}:1 < 4.5:1",
                    )

            text_pairs: List[Tuple[str, str]] = [
                ("--action-mono-ink", "--action-mono-bg"),
                ("--action-mono-ink", "--action-mono-hover"),
                ("--status-ready-ink", "--status-ready-soft"),
                ("--status-ready-ink", "--surface-card"),
                ("--status-ready-on-solid", "--status-ready-solid"),
                ("--status-blocked-ink", "--status-blocked-soft"),
                ("--status-blocked-ink", "--surface-card"),
                ("--status-blocked-on-solid", "--status-blocked-solid"),
                ("--status-danger-ink", "--status-danger-soft"),
                ("--status-danger-ink", "--surface-card"),
                ("--status-danger-on-solid", "--status-danger-solid"),
                ("--status-info-ink", "--status-info-soft"),
                ("--status-info-ink", "--surface-card"),
                ("--accent-gemini-ink", "--accent-gemini-soft"),
                ("--accent-gemini-ink", "--surface-card"),
                ("--accent-gemini-on-solid", "--accent-gemini-solid"),
                ("--accent-gemini-on-solid", "--accent-gemini-hover"),
            ]
            for fg_key, bg_key in text_pairs:
                ratio = _contrast_ratio(palette[fg_key], palette[bg_key])
                self.assertGreaterEqual(
                    ratio,
                    4.5,
                    f"{theme_name} semantic text pair {fg_key} ({palette[fg_key]}) on "
                    f"{bg_key} ({palette[bg_key]}) contrast {ratio:.2f}:1 < 4.5:1",
                )

            # 3. Interactive Border / UI Indicator pairs >= 3.0:1 WCAG AA
            ui_pairs: List[Tuple[str, str]] = [
                ("--border-strong", "--surface-card"),
                ("--border-strong", "--surface-subtle"),
                ("--status-ready-border", "--surface-card"),
                ("--status-ready-solid", "--surface-card"),
                ("--status-blocked-border", "--surface-card"),
                ("--status-blocked-solid", "--surface-card"),
                ("--status-danger-border", "--surface-card"),
                ("--status-danger-solid", "--surface-card"),
                ("--status-info-border", "--surface-card"),
                ("--accent-gemini-border", "--surface-card"),
                ("--accent-gemini-solid", "--surface-card"),
            ]
            for ui_key, bg_key in ui_pairs:
                ratio = _contrast_ratio(palette[ui_key], palette[bg_key])
                self.assertGreaterEqual(
                    ratio,
                    3.0,
                    f"{theme_name} UI/border pair {ui_key} ({palette[ui_key]}) on "
                    f"{bg_key} ({palette[bg_key]}) contrast {ratio:.2f}:1 < 3.0:1",
                )

    def test_topology_action_bar_preserves_tp_module_background(self) -> None:
        tactile_css = _strip_css_comments((STYLES_DIR / "tactile.css").read_text(encoding="utf-8"))
        self.assertRegex(
            tactile_css,
            r"\.tp-topology-shell\s+\.ws-action-bar\s*\{[^}]*background\s*:\s*var\(--tp-module\)",
        )
        self.assertRegex(
            tactile_css,
            r"\.tp-topology-shell\s+\.ws-action-bar-anchor\.tp-ws-action-tray\s+\.ws-action-bar\s*\{[^}]*background\s*:\s*var\(--tp-module\)",
        )

    def test_zero_scoped_root_token_overrides(self) -> None:
        tokens_text = TOKENS_CSS.read_text(encoding="utf-8")
        _, root_tokens = _parse_defined_css_tokens(tokens_text)
        self.assertGreaterEqual(len(root_tokens), 40)

        violations: List[str] = []
        for css_file in sorted(WEB_SRC_DIR.rglob("*.css")):
            rel = css_file.relative_to(REPO_ROOT).as_posix()
            for item in _find_scoped_token_overrides(
                css_file.read_text(encoding="utf-8"), root_tokens
            ):
                violations.append(f"{rel}: {item}")

        self.assertEqual(
            violations,
            [],
            "Found forbidden scoped overrides of root design tokens:\n" + "\n".join(violations[:20]),
        )

    def test_zero_undefined_css_var_references_across_web_src(self) -> None:
        defined_tokens, _ = _parse_defined_css_tokens(TOKENS_CSS.read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(defined_tokens), 40)

        violations: List[str] = []
        scanned = 0
        for ext in ("*.css", "*.ts", "*.tsx"):
            for src_file in sorted(WEB_SRC_DIR.rglob(ext)):
                scanned += 1
                rel = src_file.relative_to(REPO_ROOT).as_posix()
                refs = _find_undefined_css_var_refs(
                    src_file.read_text(encoding="utf-8"),
                    defined_tokens,
                    strip_css_comments=(ext == "*.css"),
                )
                for lineno, var_name in refs:
                    violations.append(f"{rel}:{lineno}: undefined var({var_name})")

        self.assertGreater(scanned, 10, "Expected to scan web/src .css/.ts/.tsx files")
        self.assertEqual(
            violations,
            [],
            "Found undefined CSS custom property references in web/src/:\n"
            + "\n".join(violations[:20]),
        )

    def test_audit_helpers_catch_scoped_override_and_undefined_tsx_var(self) -> None:
        defined_tokens, root_tokens = _parse_defined_css_tokens(
            TOKENS_CSS.read_text(encoding="utf-8")
        )
        scoped_sample = """
        .mt-shell { --surface-canvas: #f9f9f9; --status-blocked-solid: var(--text-primary); }
        @media (max-width: 959px) { .mt-shell { --text-display: 22px; } }
        """
        scoped_hits = _find_scoped_token_overrides(scoped_sample, root_tokens)
        self.assertEqual(len(scoped_hits), 3)

        tsx_sample = '<div style={{ color: "var(--undefined-demo-token)" }} />'
        undefined_hits = _find_undefined_css_var_refs(tsx_sample, defined_tokens)
        self.assertEqual(undefined_hits, [(1, "--undefined-demo-token")])


if __name__ == "__main__":
    unittest.main()
