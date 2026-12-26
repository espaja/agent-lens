"""Read-only URL normalization, 1-hop unwrapping, HTML extraction, GitHub sampler & gates.

Pure Python 3 stdlib implementation: zero headless browsers, zero git clone, zero
execution of untrusted scripts or hooks. Enforces the 24,000-char source budget,
25% README hard cap, Quality Gate, License Gate, and prompt-injection sanitization.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import html
import ipaddress
import json
import logging
import pathlib
import posixpath
import re
import socket
import time
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlparse, urlunparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

CONTENT_BUDGET_CHARS = 24_000
META_TREE_BUDGET_RATIO = 0.15
README_BUDGET_RATIO = 0.25
SAMPLES_BUDGET_RATIO = 0.60
README_HARD_CAP_CHARS = int(CONTENT_BUDGET_CHARS * README_BUDGET_RATIO)  # 6,000
META_TREE_CAP_CHARS = int(CONTENT_BUDGET_CHARS * META_TREE_BUDGET_RATIO)  # 3,600
SINGLE_FILE_SOFT_CAP = 3_500
SHORT_TEXT_UNWRAP_THRESHOLD = 600
QUALITY_GATE_MIN_CHARS = 300
MAX_HTTP_BODY_BYTES = 2 * 1024 * 1024
MAX_RAW_FILE_BYTES = 512 * 1024
DEFAULT_USER_AGENT = "Backread-Intake/1.0 (+https://localhost; read-only)"
_LOGGER = logging.getLogger(__name__)

HttpFetcher = Callable[[str, Dict[str, str], int], Tuple[int, bytes, Dict[str, str]]]

_TRACKING_PARAMS = frozenset({
    "fbclid", "gclid", "dclid", "msclkid", "mc_cid", "mc_eid", "ref", "ref_src",
    "ref_url", "si", "spm", "vd_source", "share_token", "igshid", "s", "t",
    "feature", "app", "from", "share_from", "isappinstalled", "wx_header",
    "ck_subscriber_id", "trk", "source",
})

_SOCIAL_HOSTS = frozenset({
    "x.com", "twitter.com", "mobile.twitter.com", "t.co", "weibo.com", "m.weibo.cn",
    "threads.net", "bsky.app", "okjike.com", "m.okjike.com", "reddit.com",
    "www.reddit.com", "old.reddit.com", "news.ycombinator.com", "v2ex.com",
    "www.v2ex.com", "xiaohongshu.com", "www.xiaohongshu.com", "douyin.com",
    "www.douyin.com", "linkedin.com", "www.linkedin.com",
})

_NON_REPO_GITHUB_OWNERS = frozenset({
    "topics", "orgs", "settings", "issues", "pulls", "search", "explore",
    "marketplace", "sponsors", "notifications", "features", "enterprise",
    "pricing", "about", "login", "signup", "trending", "collections",
})

_ARXIV_PATH_RE = re.compile(r"^/(abs|pdf|html)/([A-Za-z0-9._-]+?(?:/[A-Za-z0-9._-]+?)?)(?:\.pdf)?/?$")
_URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>\"'\)\]\u3002\uff0c\uff01\uff1f\u3001\uff1b\uff1a\u201d\u2019]+")
_TRAILING_URL_PUNCT = ".,;:!?)]}'\"。，！？、；：”’"

_ANTIBOT_PATTERNS = (
    re.compile(r"enable\s+javascript\s+and\s+cookies", re.IGNORECASE),
    re.compile(r"just\s+a\s+moment", re.IGNORECASE),
    re.compile(r"checking\s+your\s+browser", re.IGNORECASE),
    re.compile(r"attention\s+required!\s*\|\s*cloudflare", re.IGNORECASE),
    re.compile(r"verify\s+you\s+are\s+human", re.IGNORECASE),
    re.compile(r"cf-browser-verification", re.IGNORECASE),
    re.compile(r"please\s+enable\s+cookies", re.IGNORECASE),
    re.compile(r"please\s+enable\s+javascript", re.IGNORECASE),
    re.compile(r"sign\s+in\s+to\s+(?:view|continue)", re.IGNORECASE),
    re.compile(r"log\s+in\s+to\s+(?:view|continue)", re.IGNORECASE),
    re.compile(r"pardon\s+our\s+interruption", re.IGNORECASE),
    re.compile(r"access\s+to\s+this\s+page\s+has\s+been\s+denied", re.IGNORECASE),
    re.compile(r"环境异常"),
    re.compile(r"请完成验证"),
    re.compile(r"当前环境存在风险"),
    re.compile(r"请先登录(?:后查看|以继续)?"),
)

_GPL_COPYLEFT_RE = re.compile(r"(?:^|[^A-Z])A?GPL(?:\b|[-0-9.])", re.IGNORECASE)

# Repomix-aligned ignore rules
_IGNORED_DIR_NAMES = frozenset({
    ".git", ".hg", ".svn", "node_modules", "dist", "build", "out", "target",
    ".next", ".nuxt", ".turbo", ".svelte-kit", ".cache", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", "__pycache__", ".venv", "venv", "env",
    "vendor", "third_party", "thirdparty", "coverage", ".nyc_output",
    "Pods", "DerivedData", "storybook-static", ".gradle", ".idea", ".vscode",
    "bower_components", "jspm_packages", ".terraform",
})

_IGNORED_FILENAMES = frozenset({
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "cargo.lock", "poetry.lock",
    "go.sum", "composer.lock", "gemfile.lock", "pipfile.lock", "uv.lock", "bun.lockb",
    "bun.lock", "flake.lock", "shrinkwrap.json", ".ds_store", "thumbs.db",
})

_IGNORED_SUFFIXES = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".tiff", ".svg",
    ".woff", ".woff2", ".ttf", ".eot", ".otf", ".pdf", ".zip", ".tar", ".gz",
    ".tgz", ".bz2", ".xz", ".7z", ".rar", ".wasm", ".mp4", ".mov", ".avi",
    ".webm", ".mp3", ".wav", ".ogg", ".flac", ".db", ".sqlite", ".sqlite3",
    ".exe", ".dll", ".so", ".dylib", ".jar", ".war", ".class", ".pyc", ".pyo",
    ".o", ".a", ".lib", ".bin", ".dat", ".iso", ".dmg", ".map", ".snap",
    ".lock", ".pb",
})

_GENERATED_FILE_RE = re.compile(
    r"(?:\.min\.(?:js|css|mjs)$|\.bundle\.js$|\.pb\.go$|_pb2\.py$|\.generated\.|\.gen\.go$)",
    re.IGNORECASE,
)

_MANIFEST_NAMES = frozenset({
    "package.json", "pyproject.toml", "cargo.toml", "go.mod", "agents.md",
    "skill.md", "claude.md", "gemini.md", "deno.json", "composer.json",
    "requirements.txt", "setup.cfg", "makefile", "dockerfile",
})

_CONTRACT_NAME_RE = re.compile(
    r"(?:^|/)(?:types?|schemas?|models?|contracts?|interfaces?|protocol|spec|openapi)\b.*\.(?:ts|tsx|py|go|rs|json|ya?ml|proto|graphql)$",
    re.IGNORECASE,
)

_TEST_PATH_RE = re.compile(
    r"(?:^|/)(?:tests?|__tests__|spec)/|(?:\.(?:test|spec)\.[A-Za-z0-9]+$|^test_.*\.py$|_test\.go$|_test\.rs$)",
    re.IGNORECASE,
)

_CODE_EXTS = frozenset({
    ".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".go", ".rs", ".java",
    ".kt", ".swift", ".c", ".cc", ".cpp", ".h", ".hpp", ".rb", ".php", ".cs",
    ".sh", ".zsh", ".sql", ".proto", ".graphql", ".toml", ".yaml", ".yml", ".json", ".md",
})

_README_REF_PATH_RE = re.compile(
    r"(?:`|\b)([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\.(?:ts|tsx|js|jsx|py|go|rs|java|kt|swift|md|json|ya?ml|toml|sql))(?:`|\b)"
)

_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_UNCLOSED_COMMENT_RE = re.compile(r"<!--.*$", re.DOTALL)
_INLINE_SVG_RE = re.compile(r"<svg\b[^>]*>.*?</svg>", re.DOTALL | re.IGNORECASE)
_DATA_URI_BASE64_RE = re.compile(r"data:[A-Za-z0-9/+.-]+(?:;[A-Za-z0-9=.+-]+)*;base64,[A-Za-z0-9+/=\s]+", re.IGNORECASE)
_CONTROL_AND_ZW_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]")
_ENVELOPE_TAG_RE = re.compile(
    r"<(\s*/?\s*(?:target_profile|source_meta|prior_decisions|source_content)\b[^>]*)>",
    re.IGNORECASE,
)

_BADGE_LINK_RE = re.compile(r"\[!\[[^\]]*\]\([^)]*\)\]\([^)]*\)")
_BADGE_IMG_RE = re.compile(r"!\[[^\]]*\]\([^)]*(?:shields\.io|badge|travis-ci|circleci|codecov|coveralls|github\.com/[^)]+/workflows|github\.com/[^)]+/actions)[^)]*\)", re.IGNORECASE)
_HTML_DECOR_TAG_RE = re.compile(r"</?(?:p|div|span|center|picture|source|img|br|hr|table|tr|td|th|thead|tbody)\b[^>]*>", re.IGNORECASE)
_SPONSOR_SECTION_RE = re.compile(
    r"(?im)^##+\s*(?:sponsors?|backers?|donors?|supporting|financial contributors?)\b.*?(?=^##+\s|\Z)",
    re.DOTALL,
)

_SIGNATURE_LINE_RE = re.compile(
    r"^\s*(?:import\b|from\s+\S+\s+import\b|export\b|def\s+|async\s+def\s+|class\s+|interface\s+|type\s+\w+\s*=|enum\s+|function\s+|async\s+function\s+|const\s+\w+\s*=\s*(?:async\s*)?\(|pub\s+(?:fn|struct|enum|trait|type)|fn\s+|struct\s+|func\s+|package\s+|use\s+|module\.exports)"
)


class QualityGateTriggered(Exception):
    """Raised when input fails Quality Gate and must short-circuit to NEEDS_PASTE with 0 LLM calls."""

    def __init__(self, reason: str, detail: str, *, canonical_url: str = "", extracted_preview: str = "") -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail
        self.canonical_url = canonical_url
        self.extracted_preview = extracted_preview


@dataclass(frozen=True)
class CanonicalUrlInfo:
    canonical_url: str
    fetch_url: str
    fallback_fetch_url: Optional[str]
    source_type: str  # "repo" | "article"
    github_owner: Optional[str] = None
    github_repo: Optional[str] = None
    deep_link_ref: Optional[str] = None
    deep_link_anchor: Optional[str] = None


@dataclass(frozen=True)
class FetchResult:
    input_url: str
    canonical_url: str
    source_type: str  # "repo" | "article"
    fetch_depth: str  # "readme_only" | "tree_and_core_files" | "full_article"
    license_spdx: str
    clean_room_only: bool
    effective_focus_hint: Optional[str]
    commit_sha: Optional[str]
    sanitized_content: str
    unwrapped_from_url: Optional[str] = None
    sampled_files: Tuple[str, ...] = ()
    readme_chars: int = 0
    evidence_origin: str = "fetched"  # "fetched" | "pasted"


def normalize_focus_hint(focus_hint: Optional[str]) -> str:
    if not focus_hint:
        return ""
    return " ".join(str(focus_hint).strip().lower().split())


def check_clean_room_license(license_spdx: Optional[str], *, source_type: str = "repo") -> bool:
    """Trigger clean_room_only for GPL/AGPL or missing/unknown repository licenses."""
    spdx = str(license_spdx or "").strip().upper()
    if _GPL_COPYLEFT_RE.search(spdx):
        return True
    if source_type == "repo" and spdx in ("", "NONE", "NOASSERTION", "UNKNOWN"):
        return True
    return False


def build_source_fingerprint(
    canonical_url: str,
    *,
    commit_sha: Optional[str],
    normalized_text: str,
    source_type: str = "",
    fetch_depth: str = "",
    license_spdx: str = "",
    clean_room_only: Optional[bool] = None,
    sampled_files: Sequence[str] = (),
) -> str:
    """Deterministic cache fingerprint covering canonical URL, commit/content, evidence depth, and license."""
    compact = " ".join(normalized_text.split())
    content_digest = hashlib.sha256(compact.encode("utf-8")).hexdigest()
    parts = [
        canonical_url.strip(),
        (commit_sha or "").strip(),
        content_digest,
        source_type.strip().lower(),
        fetch_depth.strip().lower(),
        license_spdx.strip().upper(),
        "" if clean_room_only is None else ("1" if clean_room_only else "0"),
        ",".join(str(p).strip() for p in sampled_files),
    ]
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


def canonicalize_url(raw_url: str) -> CanonicalUrlInfo:
    """Strip tracking params, normalize arXiv to prefer /html/, and extract GitHub deep-link anchors."""
    cleaned = (raw_url or "").strip()
    if not cleaned:
        raise ValueError("URL cannot be empty")
    parsed = urlparse(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme: {scheme!r}")
    host = (parsed.hostname or "").lower()
    if not host:
        raise ValueError(f"URL missing host: {raw_url!r}")
    port = parsed.port
    default_port = (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    netloc = host if (port is None or default_port) else f"{host}:{port}"

    # Strip tracking query params
    kept_qs = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if not k.lower().startswith("utm_") and k.lower() not in _TRACKING_PARAMS
    ]
    norm_query = urlencode(sorted(kept_qs))
    raw_path = parsed.path or "/"

    # arXiv normalization
    if host in ("arxiv.org", "www.arxiv.org"):
        m_arxiv = _ARXIV_PATH_RE.match(raw_path)
        if m_arxiv:
            paper_id = m_arxiv.group(2)
            canon = f"https://arxiv.org/abs/{paper_id}"
            return CanonicalUrlInfo(
                canonical_url=canon,
                fetch_url=f"https://arxiv.org/html/{paper_id}",
                fallback_fetch_url=canon,
                source_type="article",
            )

    # GitHub repo / deep-link normalization
    if host in ("github.com", "www.github.com"):
        parts = [p for p in raw_path.split("/") if p]
        if len(parts) >= 2 and parts[0].lower() not in _NON_REPO_GITHUB_OWNERS:
            owner = parts[0]
            repo = parts[1][:-4] if parts[1].endswith(".git") else parts[1]
            rest = parts[2:]
            if not rest or rest[0] in ("blob", "tree"):
                deep_ref: Optional[str] = None
                deep_anchor: Optional[str] = None
                if len(rest) >= 2 and rest[0] in ("blob", "tree"):
                    deep_ref = rest[1]
                    if len(rest) >= 3:
                        deep_anchor = "/".join(rest[2:])
                canon = f"https://github.com/{owner}/{repo}"
                return CanonicalUrlInfo(
                    canonical_url=canon,
                    fetch_url=canon,
                    fallback_fetch_url=None,
                    source_type="repo",
                    github_owner=owner,
                    github_repo=repo,
                    deep_link_ref=deep_ref,
                    deep_link_anchor=deep_anchor,
                )

    norm_path = raw_path.rstrip("/") or "/"
    canon = urlunparse((scheme, netloc, norm_path, "", norm_query, ""))
    return CanonicalUrlInfo(
        canonical_url=canon,
        fetch_url=canon,
        fallback_fetch_url=None,
        source_type="article",
    )


def sanitize_untrusted_text(text: str, *, max_chars: int = CONTENT_BUDGET_CHARS) -> str:
    """Remove HTML comments, control/ZW chars, inline SVG & data:base64; escape envelope tags."""
    s = str(text or "")
    s = _HTML_COMMENT_RE.sub("", s)
    s = _UNCLOSED_COMMENT_RE.sub("", s)
    s = _INLINE_SVG_RE.sub("[svg-removed]", s)
    s = _DATA_URI_BASE64_RE.sub("[inline-data-removed]", s)
    s = _CONTROL_AND_ZW_RE.sub("", s)
    s = _ENVELOPE_TAG_RE.sub(lambda m: f"&lt;{m.group(1)}&gt;", s)
    s = re.sub(r"\n{4,}", "\n\n\n", s).strip()
    if max_chars > 0 and len(s) > max_chars:
        marker = "\n[...truncated to budget]"
        keep = max(0, max_chars - len(marker))
        s = s[:keep].rstrip() + marker
        if len(s) > max_chars:
            s = s[:max_chars]
    return s


def _validate_outbound_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Blocked non-HTTP(S) scheme: {parsed.scheme!r}")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("URL missing hostname")
    if host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
        raise ValueError(f"Blocked local hostname: {host!r}")
    try:
        ip_obj = ipaddress.ip_address(host)
        if not ip_obj.is_global:
            raise ValueError(f"Blocked non-public IP address: {host!r}")
        return
    except ValueError as exc:
        if "Blocked" in str(exc):
            raise
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except OSError as exc:
        raise RuntimeError(f"DNS lookup failed for {host}: {exc}") from exc
    for _, _, _, _, sockaddr in infos:
        addr = sockaddr[0]
        try:
            ip_obj = ipaddress.ip_address(addr)
        except ValueError:
            continue
        if not ip_obj.is_global:
            raise ValueError(f"Blocked non-public resolved address for {host}: {addr}")


class _SafeRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        _validate_outbound_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def default_live_http_fetcher(url: str, headers: Dict[str, str], timeout: int = 15) -> Tuple[int, bytes, Dict[str, str]]:
    """SSRF-guarded stdlib HTTP fetcher with bounded read size."""
    _validate_outbound_url(url)
    opener = build_opener(_SafeRedirectHandler())
    req_headers = {"User-Agent": DEFAULT_USER_AGENT, **headers}
    last_err: Optional[Exception] = None
    for attempt in range(2):
        try:
            with opener.open(Request(url, headers=req_headers), timeout=timeout) as resp:
                body = resp.read(MAX_HTTP_BODY_BYTES + 1)
                if len(body) > MAX_HTTP_BODY_BYTES:
                    body = body[:MAX_HTTP_BODY_BYTES]
                return int(getattr(resp, "status", 200)), body, {k.lower(): v for k, v in resp.headers.items()}
        except HTTPError as err:
            try:
                body = err.read(MAX_HTTP_BODY_BYTES)
            except OSError:
                body = b""
            return int(err.code), body, {k.lower(): v for k, v in (err.headers.items() if err.headers else [])}
        except (URLError, OSError) as err:
            last_err = err
            if attempt == 0:
                time.sleep(0.3)
    raise RuntimeError(f"Network request failed for {url}: {getattr(last_err, 'reason', last_err)}") from last_err


# --- Lightweight Stdlib HTML Readability + Markdown Extractor ---

_DROP_TAGS = frozenset({
    "script", "style", "noscript", "svg", "template", "iframe", "canvas",
    "object", "embed", "nav", "header", "footer", "aside", "form", "button",
    "input", "select", "option",
})
_VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
    "param", "source", "track", "wbr",
})


class _HtmlNode:
    __slots__ = ("tag", "attrs", "children", "text")

    def __init__(self, tag: str, attrs: Optional[Dict[str, str]] = None, text: str = "") -> None:
        self.tag = tag
        self.attrs = attrs or {}
        self.children: List[_HtmlNode] = []
        self.text = text


class _DomBuilder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _HtmlNode("document")
        self._stack: List[_HtmlNode] = [self.root]
        self._drop_depth = 0
        self.title_parts: List[str] = []
        self._in_title = False
        self.links: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        low = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if low == "title":
            self._in_title = True
            return
        if low in _DROP_TAGS:
            if low not in _VOID_TAGS:
                self._drop_depth += 1
            return
        if self._drop_depth > 0:
            return
        node = _HtmlNode(low, attr_map)
        self._stack[-1].children.append(node)
        if low not in _VOID_TAGS:
            self._stack.append(node)

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        if low == "title":
            self._in_title = False
            return
        if low in _DROP_TAGS:
            if self._drop_depth > 0:
                self._drop_depth -= 1
            return
        if self._drop_depth > 0:
            return
        for i in range(len(self._stack) - 1, 0, -1):
            if self._stack[i].tag == low:
                del self._stack[i:]
                break

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)
            return
        if self._drop_depth > 0:
            return
        if data:
            self._stack[-1].children.append(_HtmlNode("#text", text=data))

    def handle_comment(self, data: str) -> None:
        # Always drop HTML comments at parse time
        return


def _node_text_stats(node: _HtmlNode, *, in_link: bool = False) -> Tuple[int, int, int]:
    """Return `(total_chars, link_chars, paragraph_count)`."""
    if node.tag == "#text":
        n = len(" ".join(node.text.split()))
        return n, (n if in_link else 0), 0
    is_link = in_link or node.tag == "a"
    total = 0
    link_total = 0
    p_count = 1 if node.tag in ("p", "li", "pre", "blockquote") else 0
    for child in node.children:
        ct, cl, cp = _node_text_stats(child, in_link=is_link)
        total += ct
        link_total += cl
        p_count += cp
    return total, link_total, p_count


def _select_main_node(root: _HtmlNode) -> _HtmlNode:
    semantic: List[_HtmlNode] = []
    candidates: List[_HtmlNode] = []

    def _walk(node: _HtmlNode) -> None:
        if node.tag in ("article", "main"):
            semantic.append(node)
        if node.tag in ("article", "main", "section", "div", "body"):
            candidates.append(node)
        for ch in node.children:
            if ch.tag != "#text":
                _walk(ch)

    _walk(root)
    best_semantic: Optional[Tuple[float, _HtmlNode]] = None
    for node in semantic:
        total, link_chars, p_count = _node_text_stats(node)
        non_link = max(0, total - link_chars)
        if non_link >= 200:
            density = link_chars / max(1, total)
            score = non_link * (1.0 + 0.15 * min(p_count, 20)) / (1.0 + 4.0 * density)
            if best_semantic is None or score > best_semantic[0]:
                best_semantic = (score, node)
    if best_semantic is not None:
        return best_semantic[1]

    best: Tuple[float, _HtmlNode] = (-1.0, root)
    for node in candidates:
        total, link_chars, p_count = _node_text_stats(node)
        if total < 40:
            continue
        non_link = max(0, total - link_chars)
        density = link_chars / max(1, total)
        score = non_link * (1.0 + 0.12 * min(p_count, 25)) / (1.0 + 4.0 * density)
        if score > best[0]:
            best = (score, node)
    return best[1]


def _render_node_markdown(node: _HtmlNode, base_url: str, *, in_pre: bool = False) -> str:
    tag = node.tag
    if tag == "#text":
        return node.text if in_pre else re.sub(r"\s+", " ", node.text)
    if tag == "br":
        return "\n"
    if tag == "hr":
        return "\n\n---\n\n"
    if tag == "pre":
        raw = "".join(_render_node_markdown(c, base_url, in_pre=True) for c in node.children).strip("\n")
        return f"\n\n```\n{raw}\n```\n\n" if raw else ""
    if tag == "code" and not in_pre:
        inner = "".join(_render_node_markdown(c, base_url, in_pre=True) for c in node.children).strip()
        return f"`{inner}`" if inner else ""

    inner = "".join(_render_node_markdown(c, base_url, in_pre=in_pre) for c in node.children)
    if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
        lvl = int(tag[1])
        clean = inner.strip()
        return f"\n\n{'#' * lvl} {clean}\n\n" if clean else ""
    if tag == "p":
        clean = inner.strip()
        return f"\n\n{clean}\n\n" if clean else ""
    if tag == "blockquote":
        clean = inner.strip()
        if not clean:
            return ""
        quoted = "\n".join(f"> {line}" for line in clean.splitlines())
        return f"\n\n{quoted}\n\n"
    if tag == "li":
        clean = inner.strip()
        return f"- {clean}\n" if clean else ""
    if tag in ("ul", "ol"):
        clean = inner.strip()
        return f"\n\n{clean}\n\n" if clean else ""
    if tag == "a":
        label = inner.strip()
        href = (node.attrs.get("href") or "").strip()
        if not label:
            return ""
        if href and not href.lower().startswith(("javascript:", "data:", "#")):
            full = urljoin(base_url, href)
            if full != label:
                return f"[{label}]({full})"
        return label
    if tag in ("div", "section", "article", "main", "tr"):
        clean = inner.strip()
        return f"\n{clean}\n" if clean else ""
    if tag in ("td", "th"):
        clean = inner.strip()
        return f" {clean} |" if clean else ""
    return inner


def _collect_node_links(node: _HtmlNode, base_url: str) -> List[str]:
    abs_links: List[str] = []
    seen: Set[str] = set()

    def _walk(cur: _HtmlNode) -> None:
        if cur.tag == "a":
            href = (cur.attrs.get("href") or "").strip()
            if href and not href.startswith(("#", "javascript:", "mailto:", "data:")):
                full = urljoin(base_url, href)
                if full.startswith(("http://", "https://")) and full not in seen:
                    seen.add(full)
                    abs_links.append(full)
        for ch in cur.children:
            if ch.tag != "#text":
                _walk(ch)

    _walk(node)
    return abs_links


def extract_article_from_html(html_text: str, base_url: str) -> Tuple[str, str, List[str]]:
    """Return `(title, markdown_body, extracted_absolute_links)` using Python stdlib HTMLParser."""
    builder = _DomBuilder()
    builder.feed(html_text)
    builder.close()
    title = " ".join(html.unescape("".join(builder.title_parts)).split())
    main_node = _select_main_node(builder.root)
    md = _render_node_markdown(main_node, base_url)
    md = re.sub(r"[ \t]+\n", "\n", md)
    md = re.sub(r"\n{3,}", "\n\n", md).strip()
    if title and title.lower() not in md[:240].lower():
        md = f"# {title}\n\n{md}" if md else f"# {title}"

    abs_links = _collect_node_links(main_node, base_url)
    return title, md, abs_links


def _extract_urls_from_text(text: str) -> List[str]:
    urls: List[str] = []
    seen = set()
    for match in _URL_IN_TEXT_RE.finditer(text or ""):
        raw = match.group(0).rstrip(_TRAILING_URL_PUNCT)
        if raw and raw not in seen:
            seen.add(raw)
            urls.append(raw)
    return urls


def _is_core_tech_link(url: str) -> bool:
    try:
        info = canonicalize_url(url)
    except ValueError:
        return False
    if info.source_type == "repo":
        return True
    parsed = urlparse(info.canonical_url)
    host = (parsed.hostname or "").lower()
    if host in _SOCIAL_HOSTS:
        return False
    # Ignore image/asset-only URLs
    if pathlib.PurePosixPath(parsed.path).suffix.lower() in _IGNORED_SUFFIXES:
        return False
    return True


def find_unique_unwrap_target(
    text: str,
    *,
    extra_links: Sequence[str] = (),
    source_canonical_url: str = "",
) -> Optional[str]:
    """Find a unique core external technical link in a short post, preserving deep-link refs/anchors."""
    by_canon: Dict[str, Tuple[bool, str]] = {}
    for raw in (*_extract_urls_from_text(text), *extra_links):
        if not _is_core_tech_link(raw):
            continue
        try:
            info = canonicalize_url(raw)
        except ValueError:
            continue
        if source_canonical_url and info.canonical_url == source_canonical_url:
            continue
        has_deep = bool(info.deep_link_ref or info.deep_link_anchor)
        prev = by_canon.get(info.canonical_url)
        if prev is None or (has_deep and not prev[0]):
            by_canon[info.canonical_url] = (has_deep, raw)
    if len(by_canon) != 1:
        return None
    return next(iter(by_canon.values()))[1]


def _merge_focus_hint(existing_hint: Optional[str], short_post_text: str, unwrapped_url: str) -> Optional[str]:
    cleaned_post = short_post_text
    for u in _extract_urls_from_text(short_post_text):
        try:
            if canonicalize_url(u).canonical_url == canonicalize_url(unwrapped_url).canonical_url:
                cleaned_post = cleaned_post.replace(u, " ")
        except ValueError as exc:
            _LOGGER.debug("Skipping non-canonical URL during hint merge: %s", exc)
    cleaned_post = " ".join(cleaned_post.split()).strip("：: -—")
    parts: List[str] = []
    if existing_hint and existing_hint.strip():
        parts.append(existing_hint.strip())
    if cleaned_post and cleaned_post not in " ".join(parts):
        parts.append(cleaned_post)
    merged = " | ".join(parts).strip()
    return merged[:600] if merged else None


def _check_quality_gate(text: str, *, title: str = "", canonical_url: str = "") -> None:
    plain = " ".join(str(text or "").split())
    head_sample = f"{title}\n{plain[:450]}"
    hit_pattern: Optional[str] = None
    for pat in _ANTIBOT_PATTERNS:
        if pat.search(head_sample) or (len(plain) < 1500 and pat.search(plain)):
            hit_pattern = pat.pattern
            break
    if hit_pattern is not None:
        # Guard against long technical articles that happen to discuss anti-bot headers
        paragraphs = [p for p in str(text or "").split("\n\n") if len(p.strip()) >= 80]
        if len(plain) < 1500 or len(paragraphs) < 3:
            raise QualityGateTriggered(
                "anti_bot_or_login_wall",
                f"Blocked by anti-bot or login wall signature ({hit_pattern}). Please paste full article text.",
                canonical_url=canonical_url,
                extracted_preview=plain[:400],
            )
    if len(plain) < QUALITY_GATE_MIN_CHARS:
        raise QualityGateTriggered(
            "content_too_short",
            f"Extracted text is only {len(plain)} chars (< {QUALITY_GATE_MIN_CHARS} minimum). Please paste full text.",
            canonical_url=canonical_url,
            extracted_preview=plain[:400],
        )


# --- GitHub No-Clone Budgeted Sampler ---

def _is_ignored_repo_path(rel_path: str, size: int = 0) -> bool:
    if not rel_path or rel_path.startswith("/") or size > MAX_RAW_FILE_BYTES:
        return True
    parts = [p for p in rel_path.split("/") if p]
    if any(p in _IGNORED_DIR_NAMES for p in parts[:-1]):
        return True
    name_low = parts[-1].lower()
    if name_low in _IGNORED_FILENAMES:
        return True
    if _GENERATED_FILE_RE.search(name_low):
        return True
    suffix = posixpath.splitext(name_low)[1]
    if suffix in _IGNORED_SUFFIXES:
        return True
    return False


def _clean_readme_markdown(raw_readme: str) -> str:
    text = str(raw_readme or "").replace("\r\n", "\n")
    text = _SPONSOR_SECTION_RE.sub("", text)
    text = _BADGE_LINK_RE.sub("", text)
    text = _BADGE_IMG_RE.sub("", text)
    text = _HTML_DECOR_TAG_RE.sub("", text)
    lines = [ln.rstrip() for ln in text.splitlines()]
    cleaned = "\n".join(lines)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    cleaned = sanitize_untrusted_text(cleaned, max_chars=README_HARD_CAP_CHARS)
    return cleaned


def _truncate_source_file(content: str, *, max_chars: int = SINGLE_FILE_SOFT_CAP) -> str:
    text = str(content or "").replace("\r\n", "\n").strip()
    if len(text) <= max_chars:
        return text
    lines = text.splitlines()
    selected_indices: Set[int] = set(range(min(120, len(lines))))
    for idx, line in enumerate(lines):
        if _SIGNATURE_LINE_RE.match(line):
            selected_indices.add(idx)
    out_lines: List[str] = []
    prev_idx = -1
    for idx in sorted(selected_indices):
        if prev_idx >= 0 and idx > prev_idx + 1:
            out_lines.append("    // ...")
        out_lines.append(lines[idx])
        prev_idx = idx
    assembled = "\n".join(out_lines)
    marker = f"\n[...truncated at {max_chars} chars]"
    if len(assembled) > max_chars:
        assembled = assembled[: max(0, max_chars - len(marker))].rstrip() + marker
    elif len(lines) > 120 or len(selected_indices) < len(lines):
        if len(assembled) + len(marker) <= max_chars:
            assembled += marker
    return assembled


def _extract_focus_keywords(focus_hint: Optional[str]) -> List[str]:
    if not focus_hint:
        return []
    tokens: List[str] = []
    for tok in re.findall(r"[A-Za-z0-9_.-]{3,}|[\u4e00-\u9fff]{2,}", focus_hint):
        low = tok.lower()
        if low not in tokens:
            tokens.append(low)
    return tokens


def _select_repo_sample_paths(
    blobs: Sequence[Tuple[str, int]],
    *,
    deep_link_anchor: Optional[str],
    focus_hint: Optional[str],
    readme_text: str,
    max_files: int = 8,
) -> List[str]:
    """Select 4-8 high-signal files across P0 (anchors), P1 (manifests/contracts), P2 (core), P3 (tests)."""
    blob_map = {p: sz for p, sz in blobs if not _is_ignored_repo_path(p, sz)}
    all_paths = sorted(blob_map.keys())
    if not all_paths:
        return []

    readme_refs = set(_README_REF_PATH_RE.findall(readme_text or ""))
    focus_kws = _extract_focus_keywords(focus_hint)

    p0: List[str] = []
    p1: List[str] = []
    p2: List[str] = []
    p3: List[str] = []

    for path in all_paths:
        low = path.lower()
        base = posixpath.basename(low)
        ext = posixpath.splitext(low)[1]
        if base.startswith("readme"):
            continue
        if ext and ext not in _CODE_EXTS and base not in _MANIFEST_NAMES:
            continue

        # P0: deep-link anchor, focus_hint match, or README explicit path reference
        is_deep = bool(
            deep_link_anchor
            and (path == deep_link_anchor or path.startswith(deep_link_anchor.rstrip("/") + "/"))
        )
        is_focus = bool(focus_kws and any(kw in low for kw in focus_kws))
        is_readme_ref = path in readme_refs or any(path.endswith("/" + ref) for ref in readme_refs)
        if is_deep or is_focus or is_readme_ref:
            p0.append(path)
            continue

        # P3: unit tests
        if _TEST_PATH_RE.search(path):
            p3.append(path)
            continue

        # P1: manifests and contract/schema/types definitions
        if base in _MANIFEST_NAMES or _CONTRACT_NAME_RE.search(path):
            p1.append(path)
            continue

        # P2: core backbone source files
        if ext in _CODE_EXTS and ext not in (".md", ".json", ".yaml", ".yml", ".toml"):
            p2.append(path)

    def _rank_p2(p: str) -> Tuple[int, int, int, str]:
        low = p.lower()
        base = posixpath.basename(low)
        depth = low.count("/")
        core_bonus = 0 if any(seg in low for seg in ("/core/", "/src/", "/lib/", "/pkg/", "/internal/", "lens_data/")) else 1
        entry_bonus = 0 if any(base.startswith(pre) for pre in ("index.", "main.", "app.", "server.", "engine.", "guard.", "sampler.")) else 1
        return (core_bonus, entry_bonus, depth, low)

    p0.sort(key=lambda p: (0 if (deep_link_anchor and p == deep_link_anchor) else 1, p.count("/"), p))
    p1.sort(key=lambda p: (p.count("/"), p))
    p2.sort(key=_rank_p2)
    p3.sort(key=lambda p: (p.count("/"), p))

    chosen: List[str] = []

    def _take(pool: Sequence[str], limit: int) -> None:
        taken = 0
        for item in pool:
            if len(chosen) >= max_files or taken >= limit:
                break
            if item not in chosen:
                chosen.append(item)
                taken += 1

    _take(p0, 3)
    _take(p1, 2)
    _take(p2, 3)
    _take(p3, 2)
    # Top up remaining slots up to max_files
    _take(p0, max_files)
    _take(p1, max_files)
    _take(p2, max_files)
    _take(p3, max_files)
    return chosen[:max_files]


def _format_tree_summary(blobs: Sequence[Tuple[str, int]], *, max_chars: int) -> str:
    filtered = [(p, sz) for p, sz in blobs if not _is_ignored_repo_path(p, sz)]
    lines: List[str] = []
    used = 0
    for path, sz in filtered:
        size_str = f"{sz / 1024:.1f}KB" if sz >= 1024 else f"{sz}B"
        line = f"{path} ({size_str})"
        if used + len(line) + 1 > max_chars - 40:
            rem = len(filtered) - len(lines)
            if rem > 0:
                lines.append(f"... ({rem} more files omitted)")
            break
        lines.append(line)
        used += len(line) + 1
    return "\n".join(lines)


def _fetch_github_repo(
    info: CanonicalUrlInfo,
    *,
    input_url: str,
    effective_focus_hint: Optional[str],
    unwrapped_from_url: Optional[str],
    http_fetcher: HttpFetcher,
    github_api_base: str,
    github_token: str,
    timeout_sec: int,
) -> FetchResult:
    owner = info.github_owner or ""
    repo = info.github_repo or ""
    api_base = github_api_base.rstrip("/")
    api_headers: Dict[str, str] = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if github_token:
        api_headers["Authorization"] = f"Bearer {github_token}"

    default_branch = info.deep_link_ref or "HEAD"
    license_spdx = "UNKNOWN"
    archived = False
    last_push = "unknown"
    commit_sha: Optional[str] = None
    top_issues: List[str] = []
    blobs: List[Tuple[str, int]] = []
    rate_limited_or_degraded = False
    tree_ok = False

    def _raw_url(branch: str, rel_path: str) -> str:
        encoded_path = "/".join(quote(seg, safe="") for seg in rel_path.split("/"))
        return f"https://raw.githubusercontent.com/{owner}/{repo}/{quote(branch, safe='')}/{encoded_path}"

    def _fetch_raw_readme(branch: str, candidate_paths: Sequence[str] = ("README.md", "readme.md", "README.rst", "README.txt")) -> str:
        for cand in candidate_paths:
            try:
                st, body, _ = http_fetcher(_raw_url(branch, cand), {"Accept": "text/plain"}, timeout_sec)
            except RuntimeError:
                continue
            if st == 200 and body:
                return body.decode("utf-8", errors="replace")
        return ""

    # 1. Repo metadata
    try:
        st_meta, body_meta, _ = http_fetcher(f"{api_base}/repos/{owner}/{repo}", api_headers, timeout_sec)
    except RuntimeError:
        st_meta, body_meta = 0, b""

    if st_meta in (403, 429):
        rate_limited_or_degraded = True
    elif st_meta == 200:
        try:
            meta_obj = json.loads(body_meta.decode("utf-8", errors="replace"))
            if isinstance(meta_obj, dict):
                repo_default_branch = str(meta_obj.get("default_branch") or "main")
                if not info.deep_link_ref:
                    default_branch = repo_default_branch
                # Only trust default-branch license metadata when evaluating the default branch.
                # For explicit non-default refs/tags/SHAs, resolve license at that ref or fail closed (UNKNOWN).
                if not info.deep_link_ref or info.deep_link_ref == repo_default_branch:
                    lic = meta_obj.get("license")
                    if isinstance(lic, dict):
                        license_spdx = str(lic.get("spdx_id") or "UNKNOWN")
                    elif lic is None:
                        license_spdx = "NONE"
                else:
                    try:
                        st_lic, body_lic, _ = http_fetcher(
                            f"{api_base}/repos/{owner}/{repo}/license?ref={quote(info.deep_link_ref, safe='')}",
                            api_headers,
                            timeout_sec,
                        )
                        if st_lic == 200:
                            lic_obj = json.loads(body_lic.decode("utf-8", errors="replace"))
                            if isinstance(lic_obj, dict) and isinstance(lic_obj.get("license"), dict):
                                license_spdx = str(lic_obj["license"].get("spdx_id") or "UNKNOWN")
                    except (RuntimeError, ValueError, TypeError) as exc:
                        _LOGGER.debug("Could not resolve ref-specific license for %s/%s@%s: %s", owner, repo, info.deep_link_ref, exc)
                        license_spdx = "UNKNOWN"
                archived = bool(meta_obj.get("archived", False))
                pushed = str(meta_obj.get("pushed_at") or "")
                last_push = pushed[:10] if len(pushed) >= 10 else (pushed or "unknown")
        except (ValueError, TypeError) as exc:
            _LOGGER.debug("Malformed GitHub repo metadata JSON for %s/%s: %s", owner, repo, exc)

    # 2. Recursive Git Tree + Top 5 Open Issues (skip if already rate-limited)
    if not rate_limited_or_degraded:
        try:
            st_tree, body_tree, _ = http_fetcher(
                f"{api_base}/repos/{owner}/{repo}/git/trees/{quote(default_branch, safe='')}?recursive=1",
                api_headers,
                timeout_sec,
            )
        except RuntimeError:
            st_tree, body_tree = 0, b""

        if st_tree in (403, 429):
            rate_limited_or_degraded = True
        elif st_tree == 200:
            try:
                tree_obj = json.loads(body_tree.decode("utf-8", errors="replace"))
                if isinstance(tree_obj, dict):
                    commit_sha = str(tree_obj.get("sha") or "") or None
                    truncated = bool(tree_obj.get("truncated", False))
                    raw_entries = tree_obj.get("tree") or []
                    for ent in raw_entries:
                        if isinstance(ent, dict) and ent.get("type") == "blob":
                            p = str(ent.get("path") or "").strip()
                            sz = int(ent.get("size") or 0)
                            if p:
                                blobs.append((p, sz))
                    if blobs and not (truncated and len(blobs) < 2):
                        tree_ok = True
                    elif truncated:
                        rate_limited_or_degraded = True
            except (ValueError, TypeError) as exc:
                _LOGGER.debug("Malformed GitHub tree JSON for %s/%s: %s", owner, repo, exc)

    if not rate_limited_or_degraded:
        try:
            st_iss, body_iss, _ = http_fetcher(
                f"{api_base}/repos/{owner}/{repo}/issues?state=open&sort=comments&direction=desc&per_page=10",
                api_headers,
                timeout_sec,
            )
            if st_iss == 200:
                iss_list = json.loads(body_iss.decode("utf-8", errors="replace"))
                if isinstance(iss_list, list):
                    for item in iss_list:
                        if not isinstance(item, dict) or "pull_request" in item:
                            continue
                        num = item.get("number")
                        title = " ".join(str(item.get("title") or "").split())[:140]
                        comments = int(item.get("comments") or 0)
                        if num and title:
                            top_issues.append(f"- #{num} {title} (comments: {comments})")
                        if len(top_issues) >= 5:
                            break
        except (RuntimeError, ValueError, TypeError) as exc:
            _LOGGER.debug("Could not load top open issues for %s/%s: %s", owner, repo, exc)

    # 3. README fetch: preserve explicit deep_link_ref strictly (never fall back to HEAD for a pinned ref)
    readme_candidates = [p for p, _ in blobs if posixpath.basename(p).lower() in ("readme.md", "readme.rst", "readme.txt")]
    readme_candidates.sort(key=lambda p: (p.count("/"), p.lower()))
    if not readme_candidates:
        readme_candidates = ["README.md", "readme.md", "README.rst"]
    if info.deep_link_ref:
        raw_readme = _fetch_raw_readme(info.deep_link_ref, readme_candidates)
    else:
        raw_readme = _fetch_raw_readme(default_branch if not rate_limited_or_degraded else "HEAD", readme_candidates)
        if not raw_readme and default_branch != "HEAD":
            raw_readme = _fetch_raw_readme("HEAD", ("README.md", "readme.md", "README.rst"))
    cleaned_readme = _clean_readme_markdown(raw_readme)

    # 4. Concurrent sampling of 4-8 high-signal files when tree succeeded
    sampled_contents: List[Tuple[str, str]] = []
    if tree_ok and not rate_limited_or_degraded:
        sample_paths = _select_repo_sample_paths(
            blobs,
            deep_link_anchor=info.deep_link_anchor,
            focus_hint=effective_focus_hint,
            readme_text=cleaned_readme,
            max_files=8,
        )
        if sample_paths:
            def _fetch_one(rel_p: str) -> Tuple[str, Optional[str]]:
                try:
                    st_f, body_f, _ = http_fetcher(_raw_url(default_branch, rel_p), {"Accept": "text/plain"}, timeout_sec)
                except RuntimeError:
                    return rel_p, None
                if st_f == 200 and body_f:
                    if b"\x00" in body_f[:1024]:
                        return rel_p, None
                    return rel_p, body_f[:MAX_RAW_FILE_BYTES].decode("utf-8", errors="replace")
                return rel_p, None

            with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(sample_paths))) as pool:
                fetched_map = dict(pool.map(_fetch_one, sample_paths))
            for sp in sample_paths:
                txt = fetched_map.get(sp)
                if txt:
                    sampled_contents.append((sp, _truncate_source_file(txt, max_chars=SINGLE_FILE_SOFT_CAP)))

    fetch_depth = "tree_and_core_files" if (tree_ok and len(sampled_contents) >= 2) else "readme_only"
    clean_room = check_clean_room_license(license_spdx, source_type="repo")

    # 5. Assemble budgeted sections (Section 3.3 format) within 24,000-char hard limit
    issues_block = "\n".join(top_issues) if top_issues else "- (none or unavailable)"
    meta_section = (
        "## [REPO_META]\n"
        f"repo: {owner}/{repo} | default_branch: {default_branch} | license: {license_spdx} "
        f"| archived: {str(archived).lower()} | last_push: {last_push}\n"
        f"top_open_issues:\n{issues_block}"
    )
    tree_budget = max(400, META_TREE_CAP_CHARS - len(meta_section) - 80)
    tree_body = _format_tree_summary(blobs, max_chars=tree_budget) if blobs else "(tree unavailable; degraded to readme_only)"
    meta_and_tree = f"{meta_section}\n\n## [DIRECTORY_TREE_SUMMARY] (filtered, budget ~15%)\n{tree_body}"
    if len(meta_and_tree) > META_TREE_CAP_CHARS:
        meta_and_tree = meta_and_tree[: META_TREE_CAP_CHARS - 20].rstrip() + "\n[...tree truncated]"

    readme_section = (
        "## [README_CLAIMS] (capped at 25% budget)\n"
        f"{cleaned_readme or '(README unavailable)'}"
    )

    samples_header = "## [VERIFIED_SOURCE_SAMPLES] (budget ~60%)\n"
    remaining_for_samples = max(
        0,
        CONTENT_BUDGET_CHARS - len(meta_and_tree) - len(readme_section) - len(samples_header) - 64,
    )
    sample_blocks: List[str] = []
    used_sample_chars = 0
    actually_included_files: List[str] = []
    for rel_p, snippet in sampled_contents:
        block = f"### File: {rel_p}\n{snippet}\n"
        if used_sample_chars + len(block) > remaining_for_samples:
            avail = remaining_for_samples - used_sample_chars
            if avail >= 300:
                block = block[: avail - 24].rstrip() + "\n[...sample truncated]\n"
                sample_blocks.append(block)
                actually_included_files.append(rel_p)
            break
        sample_blocks.append(block)
        used_sample_chars += len(block)
        actually_included_files.append(rel_p)

    if not sample_blocks:
        samples_section = f"{samples_header}(no verified source files fetched; fetch_depth={fetch_depth})"
    else:
        samples_section = samples_header + "\n".join(sample_blocks).rstrip()

    assembled = f"{meta_and_tree}\n\n{readme_section}\n\n{samples_section}"
    sanitized = sanitize_untrusted_text(assembled, max_chars=CONTENT_BUDGET_CHARS)

    if not cleaned_readme and not sample_blocks:
        raise QualityGateTriggered(
            "github_content_unavailable",
            f"Unable to retrieve README or source samples from {info.canonical_url}. Please paste relevant excerpts.",
            canonical_url=info.canonical_url,
        )

    return FetchResult(
        input_url=input_url,
        canonical_url=info.canonical_url,
        source_type="repo",
        fetch_depth=fetch_depth,
        license_spdx=license_spdx,
        clean_room_only=clean_room,
        effective_focus_hint=effective_focus_hint,
        commit_sha=commit_sha,
        sanitized_content=sanitized,
        unwrapped_from_url=unwrapped_from_url,
        sampled_files=tuple(actually_included_files),
        readme_chars=len(cleaned_readme),
    )


def _fetch_article_url(
    info: CanonicalUrlInfo,
    *,
    input_url: str,
    effective_focus_hint: Optional[str],
    unwrapped_from_url: Optional[str],
    allow_unwrap: bool,
    http_fetcher: HttpFetcher,
    github_api_base: str,
    github_token: str,
    timeout_sec: int,
) -> FetchResult:
    headers = {"Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.8"}
    try:
        st, body, resp_headers = http_fetcher(info.fetch_url, headers, timeout_sec)
    except RuntimeError as exc:
        st, body, resp_headers = 0, b"", {}
        primary_err: Optional[str] = str(exc)
    else:
        primary_err = None
    used_url = info.fetch_url
    if st != 200 and info.fallback_fetch_url:
        try:
            st, body, resp_headers = http_fetcher(info.fallback_fetch_url, headers, timeout_sec)
            used_url = info.fallback_fetch_url
            primary_err = None
        except RuntimeError as exc:
            st, body, resp_headers = 0, b"", {}
            primary_err = str(exc)

    if primary_err is not None:
        raise QualityGateTriggered(
            "network_error",
            f"Unable to reach source URL ({primary_err}). Please paste the page content directly.",
            canonical_url=info.canonical_url,
        )

    if st in (401, 403, 429):
        raise QualityGateTriggered(
            f"http_{st}",
            f"Source returned HTTP {st} (access/rate limit). Please paste the page content directly.",
            canonical_url=info.canonical_url,
        )
    if st != 200:
        raise QualityGateTriggered(
            f"http_{st}",
            f"Source returned HTTP {st}. Please verify the URL or paste the content directly.",
            canonical_url=info.canonical_url,
        )

    ctype = (resp_headers.get("content-type") or "").lower()
    is_binary_ctype = any(
        ctype.startswith(prefix)
        for prefix in (
            "application/pdf",
            "application/octet-stream",
            "application/zip",
            "application/gzip",
            "application/x-tar",
            "application/wasm",
            "image/",
            "audio/",
            "video/",
            "font/",
        )
    )
    sample_bytes = body[:2048]
    has_nul_bytes = b"\x00" in sample_bytes
    if not is_binary_ctype and sample_bytes and not has_nul_bytes:
        non_text_count = sum(1 for b in sample_bytes if b < 9 or (13 < b < 32))
        high_binary_ratio = (non_text_count / len(sample_bytes)) > 0.15
    else:
        high_binary_ratio = False

    if is_binary_ctype or has_nul_bytes or high_binary_ratio:
        raise QualityGateTriggered(
            "binary_content",
            f"Source returned binary or non-text content ({ctype or 'binary'}). Please paste extracted text directly.",
            canonical_url=info.canonical_url,
        )

    decoded = body.decode("utf-8", errors="replace")
    if "html" in ctype or "<html" in decoded[:1024].lower() or "<body" in decoded[:2048].lower():
        title, extracted_md, abs_links = extract_article_from_html(decoded, used_url)
    else:
        title, extracted_md, abs_links = "", decoded.strip(), _extract_urls_from_text(decoded)

    # 1-hop link unwrapping for short fetched posts (< 600 chars)
    plain_len = len(" ".join(extracted_md.split()))
    if allow_unwrap and plain_len < SHORT_TEXT_UNWRAP_THRESHOLD:
        target = find_unique_unwrap_target(
            extracted_md,
            extra_links=abs_links,
            source_canonical_url=info.canonical_url,
        )
        if target:
            merged_hint = _merge_focus_hint(effective_focus_hint, extracted_md, target)
            target_info = canonicalize_url(target)
            if target_info.source_type == "repo":
                return _fetch_github_repo(
                    target_info,
                    input_url=input_url,
                    effective_focus_hint=merged_hint,
                    unwrapped_from_url=info.canonical_url,
                    http_fetcher=http_fetcher,
                    github_api_base=github_api_base,
                    github_token=github_token,
                    timeout_sec=timeout_sec,
                )
            return _fetch_article_url(
                target_info,
                input_url=input_url,
                effective_focus_hint=merged_hint,
                unwrapped_from_url=info.canonical_url,
                allow_unwrap=False,
                http_fetcher=http_fetcher,
                github_api_base=github_api_base,
                github_token=github_token,
                timeout_sec=timeout_sec,
            )

    sanitized = sanitize_untrusted_text(extracted_md, max_chars=CONTENT_BUDGET_CHARS)
    _check_quality_gate(sanitized, title=title, canonical_url=info.canonical_url)
    return FetchResult(
        input_url=input_url,
        canonical_url=info.canonical_url,
        source_type="article",
        fetch_depth="full_article",
        license_spdx="UNKNOWN",
        clean_room_only=False,
        effective_focus_hint=effective_focus_hint,
        commit_sha=None,
        sanitized_content=sanitized,
        unwrapped_from_url=unwrapped_from_url,
        evidence_origin="fetched",
    )


def fetch_and_prepare_source(
    *,
    url: Optional[str] = None,
    raw_text: Optional[str] = None,
    focus_hint: Optional[str] = None,
    paste_recovery: bool = False,
    http_fetcher: Optional[HttpFetcher] = None,
    github_api_base: str = "https://api.github.com",
    github_token: str = "",
    timeout_sec: int = 15,
) -> FetchResult:
    """Entry routing, 1-hop unwrapping, Quality Gate, GitHub sampling, and sanitization."""
    clean_url = (url or "").strip()
    clean_raw = (raw_text or "").strip()
    eff_hint = (focus_hint or "").strip() or None
    fetcher = http_fetcher or default_live_http_fetcher

    if not clean_url and not clean_raw:
        raise QualityGateTriggered(
            "empty_input",
            "Provide either a URL or pasted text (>= 300 chars).",
        )

    # Canonicalize input URL if supplied
    url_info: Optional[CanonicalUrlInfo] = canonicalize_url(clean_url) if clean_url else None
    canon_for_paste = url_info.canonical_url if url_info else "pasted://inline"

    def _pasted_result(sanitized: str) -> FetchResult:
        # Preserve repository source classification and fail-closed unknown-license clean-room gate
        # whenever a GitHub repository URL accompanies pasted content.
        is_repo_url = url_info is not None and url_info.source_type == "repo"
        src_type = "repo" if is_repo_url else "article"
        depth = "readme_only" if is_repo_url else "full_article"
        clean_room = check_clean_room_license("UNKNOWN", source_type=src_type)
        return FetchResult(
            input_url=clean_url,
            canonical_url=canon_for_paste,
            source_type=src_type,
            fetch_depth=depth,
            license_spdx="UNKNOWN",
            clean_room_only=clean_room,
            effective_focus_hint=eff_hint,
            commit_sha=None,
            sanitized_content=sanitized,
            evidence_origin="pasted",
        )

    # Case 1: Explicit paste recovery (accepts >= 300 chars without re-fetching blocked URL)
    # or substantial raw_text (>= 600 chars) -> skip network fetch directly.
    if clean_raw and (paste_recovery or len(clean_raw) >= SHORT_TEXT_UNWRAP_THRESHOLD):
        sanitized = sanitize_untrusted_text(clean_raw, max_chars=CONTENT_BUDGET_CHARS)
        _check_quality_gate(sanitized, canonical_url=canon_for_paste)
        return _pasted_result(sanitized)

    # Case 2: Short raw_text (< 600 chars, not paste recovery) -> attempt 1-hop link unwrap first
    if clean_raw:
        unwrap_target = find_unique_unwrap_target(
            clean_raw,
            source_canonical_url=url_info.canonical_url if url_info else "",
        )
        if unwrap_target:
            merged_hint = _merge_focus_hint(eff_hint, clean_raw, unwrap_target)
            target_info = canonicalize_url(unwrap_target)
            if target_info.source_type == "repo":
                return _fetch_github_repo(
                    target_info,
                    input_url=clean_url or unwrap_target,
                    effective_focus_hint=merged_hint,
                    unwrapped_from_url=clean_url or None,
                    http_fetcher=fetcher,
                    github_api_base=github_api_base,
                    github_token=github_token,
                    timeout_sec=timeout_sec,
                )
            return _fetch_article_url(
                target_info,
                input_url=clean_url or unwrap_target,
                effective_focus_hint=merged_hint,
                unwrapped_from_url=clean_url or None,
                allow_unwrap=False,
                http_fetcher=fetcher,
                github_api_base=github_api_base,
                github_token=github_token,
                timeout_sec=timeout_sec,
            )

        # No unique unwrap target in short raw_text: if no URL supplied, enforce Quality Gate on raw_text
        if url_info is None:
            sanitized = sanitize_untrusted_text(clean_raw, max_chars=CONTENT_BUDGET_CHARS)
            _check_quality_gate(sanitized, canonical_url=canon_for_paste)
            return _pasted_result(sanitized)

        # Short raw_text accompanied by an explicit URL -> merge short note into focus_hint and fetch URL
        eff_hint = _merge_focus_hint(eff_hint, clean_raw, url_info.canonical_url)

    assert url_info is not None
    if url_info.source_type == "repo":
        return _fetch_github_repo(
            url_info,
            input_url=clean_url,
            effective_focus_hint=eff_hint,
            unwrapped_from_url=None,
            http_fetcher=fetcher,
            github_api_base=github_api_base,
            github_token=github_token,
            timeout_sec=timeout_sec,
        )
    return _fetch_article_url(
        url_info,
        input_url=clean_url,
        effective_focus_hint=eff_hint,
        unwrapped_from_url=None,
        allow_unwrap=True,
        http_fetcher=fetcher,
        github_api_base=github_api_base,
        github_token=github_token,
        timeout_sec=timeout_sec,
    )
