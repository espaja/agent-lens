"""XDG paths, out-of-repo config.toml overlay, worktree scope normalization, mute gate, and ref verification."""

from __future__ import annotations

import os
TYPE_CHECKING = False

if TYPE_CHECKING:
    import pathlib
    from typing import Any, Dict, List, Mapping, Optional, Pattern, Sequence, Tuple

_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on"})
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
_COMMON_FILE_EXTS = frozenset(
    {
        ".py", ".md", ".txt", ".json", ".jsonl", ".toml", ".yaml", ".yml",
        ".ts", ".tsx", ".js", ".jsx", ".css", ".html", ".sh", ".sql", ".csv",
        ".tsv", ".log", ".rs", ".go", ".c", ".cc", ".cpp", ".h", ".hpp", ".java",
    }
)
_SUBAGENT_BOOLEAN_ENV_KEYS = (
    "AGENT_LENS_SUBAGENT",
    "LENS_SUBAGENT",
    "AGENT_LENS_MUTE_LEDGER",
    "AGENT_LENS_BACKGROUND",
    "LENS_BACKGROUND_CHECK",
    "AGENT_LENS_AUTOMATED_CHECK",
    "HEARTBEAT_CRON",
    "CLAUDE_SUBAGENT",
    "CLAUDE_CODE_SUBAGENT",
    "CODEX_SUBAGENT",
    "GEMINI_SUBAGENT",
    "ANTIGRAVITY_SUBAGENT",
    "AGENT_LENS_NONINTERACTIVE",
)
_SUBAGENT_ID_ENV_KEYS = (
    "SUBAGENT_ID",
    "PARENT_AGENT_ID",
    "BOUNTY_ID",
    "BOUNTY_FILE",
)
_SESSION_ENV_KEYS = (
    "CLAUDE_SESSION_ID",
    "CODEX_SESSION_ID",
    "GEMINI_SESSION_ID",
    "ANTIGRAVITY_CONVERSATION_ID",
    "TERM_SESSION_ID",
    "TMUX_PANE",
)


class PolicyConfigError(ValueError):
    """Raised when XDG config.toml is malformed."""


class RefVerificationError(ValueError):
    """Raised when a local file, object or conversation is unavailable."""

    code = "ERR_INVALID_REF"


class XdgPaths:
    __slots__ = ("config_dir", "data_dir", "config_file", "db_path")

    def __init__(self, config_dir: str, data_dir: str, config_file: str, db_path: str) -> None:
        self.config_dir = config_dir
        self.data_dir = data_dir
        self.config_file = config_file
        self.db_path = db_path


def _resolve_home_str(environ: Mapping[str, str]) -> str:
    raw_home = environ.get("HOME", "").strip()
    if raw_home:
        return os.path.expanduser(raw_home)
    return os.path.expanduser("~")


def _expand_path_str(raw: str | os.PathLike[str], home: str) -> str:
    cleaned = os.fspath(raw).strip()
    if cleaned == "~":
        return home
    if cleaned.startswith("~/"):
        return os.path.join(home, cleaned[2:])
    return os.path.expanduser(cleaned)


def resolve_xdg_paths(
    environ: Optional[Mapping[str, str]] = None,
    *,
    config_path_override: Optional[str | os.PathLike[str]] = None,
    db_path_override: Optional[str | os.PathLike[str]] = None,
) -> XdgPaths:
    env = os.environ if environ is None else environ
    home = _resolve_home_str(env)

    raw_cfg_home = env.get("XDG_CONFIG_HOME", "").strip()
    cfg_base = _expand_path_str(raw_cfg_home, home) if raw_cfg_home else os.path.join(home, ".config")
    config_dir = os.path.join(cfg_base, "agent-lens")

    raw_data_home = env.get("XDG_DATA_HOME", "").strip()
    data_base = _expand_path_str(raw_data_home, home) if raw_data_home else os.path.join(home, ".local", "share")
    data_dir = os.path.join(data_base, "agent-lens")

    config_file = (
        _expand_path_str(config_path_override, home)
        if config_path_override is not None
        else os.path.join(config_dir, "config.toml")
    )
    db_path = (
        _expand_path_str(db_path_override, home)
        if db_path_override is not None
        else os.path.join(data_dir, "ledger.db")
    )
    return XdgPaths(config_dir=config_dir, data_dir=data_dir, config_file=config_file, db_path=db_path)


class PolicyOverlay:
    __slots__ = (
        "config_path",
        "loaded",
        "sensitive_roots",
        "sensitive_remotes",
        "secret_regex_sources",
        "secret_regexes",
        "slot_prefix",
        "matter_aliases",
        "legacy_import_path",
        "matters_brief_path",
        "cloud_inbox_path",
        "custom_db_path",
    )

    def __init__(
        self,
        *,
        config_path: Optional[str] = None,
        loaded: bool = False,
        sensitive_roots: Tuple[str, ...] = (),
        sensitive_remotes: Tuple[str, ...] = (),
        secret_regex_sources: Tuple[str, ...] = (),
        secret_regexes: Tuple[Pattern[str], ...] = (),
        slot_prefix: str = "LOCAL-ONLY",
        matter_aliases: Optional[Mapping[str, str]] = None,
        legacy_import_path: Optional[str] = None,
        matters_brief_path: Optional[str] = None,
        cloud_inbox_path: Optional[str] = None,
        custom_db_path: Optional[str] = None,
    ) -> None:
        self.config_path = config_path
        self.loaded = loaded
        self.sensitive_roots = sensitive_roots
        self.sensitive_remotes = sensitive_remotes
        self.secret_regex_sources = secret_regex_sources
        self.secret_regexes = secret_regexes
        self.slot_prefix = slot_prefix
        self.matter_aliases: Dict[str, str] = dict(matter_aliases) if matter_aliases else {}
        self.legacy_import_path = legacy_import_path
        self.matters_brief_path = matters_brief_path
        self.cloud_inbox_path = cloud_inbox_path
        self.custom_db_path = custom_db_path

    def is_sensitive_path(self, candidate: Optional[str | os.PathLike[str]]) -> bool:
        if not candidate or not self.sensitive_roots:
            return False
        raw = os.fspath(candidate).strip()
        if not raw:
            return False
        variants = {raw.rstrip(os.sep)}
        expanded = os.path.expanduser(raw).rstrip(os.sep)
        if expanded:
            variants.add(expanded)
        try:
            resolved = os.path.realpath(expanded or raw).rstrip(os.sep)
            if resolved:
                variants.add(resolved)
        except OSError:
            resolved = ""
        for v in variants:
            if not v:
                continue
            for root in self.sensitive_roots:
                if v == root or v.startswith(root + os.sep):
                    return True
        return False

    def is_sensitive_text(self, text: Optional[str]) -> bool:
        if not text or (not self.sensitive_roots and not self.secret_regexes):
            return False
        val = str(text)
        for root in self.sensitive_roots:
            if root and root in val:
                return True
        for rx in self.secret_regexes:
            if rx.search(val):
                return True
        return False

    def is_sensitive_remote(self, git_common_dir: Optional[str]) -> bool:
        if not git_common_dir or not self.sensitive_remotes:
            return False
        cfg_file = os.path.join(git_common_dir, "config")
        if not os.path.isfile(cfg_file):
            return False
        try:
            with open(cfg_file, "r", encoding="utf-8", errors="replace") as fh:
                cfg_text = fh.read()
        except OSError:
            return False
        for pat in self.sensitive_remotes:
            if pat and pat in cfg_text:
                return True
        return False

    def is_sensitive(
        self,
        *texts: Optional[str],
        paths: Sequence[Optional[str | os.PathLike[str]]] = (),
        git_common_dir: Optional[str] = None,
    ) -> bool:
        if not self.loaded and not self.sensitive_roots and not self.secret_regexes and not self.sensitive_remotes:
            return False
        for p in paths:
            if self.is_sensitive_path(p):
                return True
        if self.is_sensitive_remote(git_common_dir):
            return True
        for t in texts:
            if self.is_sensitive_path(t) or self.is_sensitive_text(t):
                return True
        return False

    def redact_text(self, text: str) -> str:
        if not text:
            return ""
        out = str(text)
        for root in self.sensitive_roots:
            if root and root in out:
                out = out.replace(root, "[REDACTED_PATH]")
        for rx in self.secret_regexes:
            out = rx.sub("[REDACTED]", out)
        return out

    def slot_label_for(self, code: str) -> str:
        alias = self.matter_aliases.get(code)
        if alias and not self.is_sensitive_text(alias):
            return alias
        return f"[{self.slot_prefix} {code}]"


def _collect_str_list(containers: Sequence[Mapping[str, Any]], keys: Sequence[str]) -> List[str]:
    out: List[str] = []
    for box in containers:
        for k in keys:
            val = box.get(k)
            if isinstance(val, str) and val.strip():
                out.append(val.strip())
            elif isinstance(val, list):
                for item in val:
                    if isinstance(item, str) and item.strip():
                        out.append(item.strip())
    return out


def _first_str(containers: Sequence[Mapping[str, Any]], keys: Sequence[str]) -> Optional[str]:
    for box in containers:
        for k in keys:
            val = box.get(k)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def load_policy_overlay(
    config_path: Optional[str | os.PathLike[str]] = None,
    *,
    environ: Optional[Mapping[str, str]] = None,
) -> PolicyOverlay:
    env = os.environ if environ is None else environ
    xdg = resolve_xdg_paths(env, config_path_override=config_path)
    cfg_file = xdg.config_file
    if not os.path.isfile(cfg_file):
        return PolicyOverlay(config_path=cfg_file, loaded=False)

    import re

    try:
        from .toml_compat import TomlDecodeError, loads_toml
    except ImportError:
        from toml_compat import TomlDecodeError, loads_toml  # type: ignore[no-redef]

    home = _resolve_home_str(env)
    try:
        with open(cfg_file, "r", encoding="utf-8") as fh:
            raw_text = fh.read()
        parsed = loads_toml(raw_text)
    except (OSError, TomlDecodeError) as exc:
        raise PolicyConfigError(f"Failed to load {cfg_file}: {exc}") from exc

    privacy_boxes: List[Mapping[str, Any]] = [parsed]
    for sect in ("privacy", "redaction", "security", "policy"):
        sub = parsed.get(sect)
        if isinstance(sub, dict):
            privacy_boxes.append(sub)

    raw_roots = _collect_str_list(
        privacy_boxes,
        (
            "sensitive_roots",
            "sensitive_paths",
            "sensitive_workspaces",
            "protected_roots",
            "local_only_roots",
            "local_only_paths",
        ),
    )
    norm_roots: List[str] = []
    seen_roots = set()
    for raw_r in raw_roots:
        exp = _expand_path_str(raw_r, home).rstrip(os.sep)
        if exp and exp not in seen_roots:
            seen_roots.add(exp)
            norm_roots.append(exp)
        try:
            real_r = os.path.realpath(exp).rstrip(os.sep)
            if real_r and real_r not in seen_roots:
                seen_roots.add(real_r)
                norm_roots.append(real_r)
        except OSError:
            real_r = ""

    raw_remotes = _collect_str_list(privacy_boxes, ("sensitive_remotes", "private_remotes"))
    raw_patterns = _collect_str_list(
        privacy_boxes,
        (
            "secret_patterns",
            "secret_regexes",
            "sensitive_patterns",
            "sensitive_regexes",
            "redact_patterns",
        ),
    )
    compiled_rx = []
    clean_sources: List[str] = []
    seen_pat = set()
    for pat in raw_patterns:
        if pat in seen_pat:
            continue
        seen_pat.add(pat)
        try:
            compiled_rx.append(re.compile(pat))
            clean_sources.append(pat)
        except re.error as exc:
            raise PolicyConfigError(f"Invalid secret regex {pat!r} in {cfg_file}: {exc}") from exc

    slot_prefix = _first_str(privacy_boxes, ("slot_prefix", "redacted_slot_prefix")) or "LOCAL-ONLY"
    aliases: Dict[str, str] = {}
    for box in privacy_boxes:
        raw_al = box.get("aliases") or box.get("matter_aliases")
        if isinstance(raw_al, dict):
            for ak, av in raw_al.items():
                if isinstance(ak, str) and isinstance(av, str) and ak.strip() and av.strip():
                    aliases[ak.strip().lower()] = av.strip()

    import_boxes: List[Mapping[str, Any]] = [parsed]
    for sect in ("legacy_import", "import", "seed_import"):
        sub = parsed.get(sect)
        if isinstance(sub, dict):
            import_boxes.append(sub)
    raw_imp = _first_str(import_boxes, ("source_path", "path", "csv_path", "json_path", "legacy_ledger_path"))

    cloud_boxes: List[Mapping[str, Any]] = [parsed]
    for sect in ("cloud_sync", "cloud", "sync", "mailbox"):
        sub = parsed.get(sect)
        if isinstance(sub, dict):
            cloud_boxes.append(sub)
    raw_brief = _first_str(cloud_boxes, ("matters_brief_path", "brief_path"))
    raw_inbox = _first_str(cloud_boxes, ("cloud_inbox_path", "inbox_path"))

    storage_boxes: List[Mapping[str, Any]] = [parsed]
    if isinstance(parsed.get("storage"), dict):
        storage_boxes.append(parsed["storage"])
    raw_db = _first_str(storage_boxes, ("db_path", "database_path"))

    return PolicyOverlay(
        config_path=cfg_file,
        loaded=True,
        sensitive_roots=tuple(norm_roots),
        sensitive_remotes=tuple(dict.fromkeys(raw_remotes)),
        secret_regex_sources=tuple(clean_sources),
        secret_regexes=tuple(compiled_rx),
        slot_prefix=slot_prefix,
        matter_aliases=aliases,
        legacy_import_path=_expand_path_str(raw_imp, home) if raw_imp else None,
        matters_brief_path=_expand_path_str(raw_brief, home) if raw_brief else None,
        cloud_inbox_path=_expand_path_str(raw_inbox, home) if raw_inbox else None,
        custom_db_path=_expand_path_str(raw_db, home) if raw_db else None,
    )


def is_subagent_or_background_muted(
    environ: Optional[Mapping[str, str]] = None,
    *,
    force_interactive: bool = False,
) -> Tuple[bool, str]:
    """Return (muted, reason) when running inside a spawned subagent or background check."""
    if force_interactive:
        return False, ""
    env = os.environ if environ is None else environ
    if env.get("AGENT_LENS_ALLOW_LEDGER", "").strip().lower() in _TRUTHY_ENV_VALUES:
        return False, ""

    for key in _SUBAGENT_BOOLEAN_ENV_KEYS:
        val = env.get(key, "").strip().lower()
        if val in _TRUTHY_ENV_VALUES:
            return True, f"env:{key}"

    for key in _SUBAGENT_ID_ENV_KEYS:
        val = env.get(key, "").strip()
        if val:
            return True, f"env:{key}"

    raw_depth = env.get("AGENT_SUBAGENT_DEPTH", "").strip()
    if raw_depth:
        try:
            if int(raw_depth) > 0:
                return True, "env:AGENT_SUBAGENT_DEPTH"
        except ValueError:
            return True, "env:AGENT_SUBAGENT_DEPTH"

    return False, ""


def resolve_session_binding_key(
    environ: Optional[Mapping[str, str]] = None,
    *,
    explicit_session: Optional[str] = None,
    no_session: bool = False,
) -> Optional[str]:
    """Resolve session/TTY sticky routing key."""
    if no_session:
        return None
    if explicit_session is not None:
        cleaned = explicit_session.strip()
        return f"session:{cleaned}" if cleaned and cleaned.lower() != "none" else None

    env = os.environ if environ is None else environ
    for explicit_key in ("LENS_SESSION_ID", "AGENT_LENS_SESSION_ID"):
        if explicit_key in env:
            val = env[explicit_key].strip()
            if not val or val.lower() == "none":
                return None
            return f"session:{val}"

    for skey in _SESSION_ENV_KEYS:
        val = env.get(skey, "").strip()
        if val:
            return f"{skey.lower()}:{val}"

    for fd in (0, 1, 2):
        try:
            if os.isatty(fd):
                tty_name = os.ttyname(fd).strip()
                if tty_name:
                    return f"tty:{tty_name}"
        except OSError:
            continue

    return f"ppid:{os.getppid()}"


def resolve_git_dirs(
    cwd: Optional[os.PathLike[str] | str] = None,
    *,
    environ: Optional[Mapping[str, str]] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Return (git_dir, common_git_dir) as realpaths without spawning git in the common case."""
    start_raw = os.fspath(cwd) if cwd is not None and os.fspath(cwd).strip() else os.getcwd()
    real_start = os.path.realpath(os.path.expanduser(start_raw))
    probe = real_start if os.path.isdir(real_start) else os.path.dirname(real_start)

    cur = probe
    while True:
        dot_git = os.path.join(cur, ".git")
        if os.path.isdir(dot_git):
            git_dir = os.path.realpath(dot_git)
            common_file = os.path.join(git_dir, "commondir")
            if os.path.isfile(common_file):
                try:
                    with open(common_file, "r", encoding="utf-8", errors="replace") as fh:
                        rel_common = fh.read().strip()
                    common_dir = os.path.realpath(
                        rel_common if os.path.isabs(rel_common) else os.path.join(git_dir, rel_common)
                    )
                    return git_dir, common_dir
                except OSError:
                    return git_dir, git_dir
            return git_dir, git_dir

        if os.path.isfile(dot_git):
            try:
                with open(dot_git, "r", encoding="utf-8", errors="replace") as fh:
                    first_line = fh.readline().strip()
            except OSError:
                first_line = ""
            if first_line.lower().startswith("gitdir:"):
                raw_gd = first_line.split(":", 1)[1].strip()
                git_dir = os.path.realpath(raw_gd if os.path.isabs(raw_gd) else os.path.join(cur, raw_gd))
                common_file = os.path.join(git_dir, "commondir")
                common_dir = git_dir
                if os.path.isfile(common_file):
                    try:
                        with open(common_file, "r", encoding="utf-8", errors="replace") as fh:
                            rel_c = fh.read().strip()
                        if rel_c:
                            common_dir = os.path.realpath(
                                rel_c if os.path.isabs(rel_c) else os.path.join(git_dir, rel_c)
                            )
                    except OSError:
                        common_dir = git_dir
                return git_dir, common_dir

        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent

    env = os.environ if environ is None else environ
    if env.get("GIT_COMMON_DIR") or env.get("GIT_DIR"):
        import subprocess

        try:
            proc = subprocess.run(
                ["git", "-C", probe, "rev-parse", "--git-dir", "--git-common-dir"],
                capture_output=True,
                text=True,
                timeout=3.0,
            )
            if proc.returncode == 0:
                lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
                if len(lines) >= 2:
                    gd = os.path.realpath(lines[0] if os.path.isabs(lines[0]) else os.path.join(probe, lines[0]))
                    cd = os.path.realpath(lines[1] if os.path.isabs(lines[1]) else os.path.join(probe, lines[1]))
                    return gd, cd
        except (OSError, subprocess.SubprocessError):
            return None, None

    return None, None


def resolve_scope_hint(
    cwd: Optional[os.PathLike[str] | str] = None,
    *,
    fallback_to_cwd: bool = False,
    environ: Optional[Mapping[str, str]] = None,
) -> Optional[str]:
    """Normalize primary git repository and all secondary worktrees to the exact same scope_hint."""
    start_raw = os.fspath(cwd) if cwd is not None and os.fspath(cwd).strip() else os.getcwd()
    real_start = os.path.realpath(os.path.expanduser(start_raw))
    probe = real_start if os.path.isdir(real_start) else os.path.dirname(real_start)

    _git_dir, common_dir = resolve_git_dirs(probe, environ=environ)
    if common_dir is not None:
        if os.path.basename(common_dir) == ".git":
            return os.path.realpath(os.path.dirname(common_dir))
        return common_dir

    return probe if fallback_to_cwd else None


def _strip_line_anchor(raw: str) -> str:
    if "#L" in raw:
        base, anchor = raw.rsplit("#L", 1)
        if base and anchor.replace("-L", "").replace("-", "").isdigit():
            return base
    if ":" in raw:
        parts = raw.rsplit(":", 2)
        if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit() and parts[0]:
            return parts[0]
        if len(parts) >= 2 and parts[-1].isdigit():
            prefix = raw[: -(len(parts[-1]) + 1)]
            if prefix:
                return prefix
    return raw


def _is_external_uri(ref: str) -> bool:
    low = ref.lower()
    if low.startswith(("mailto:", "urn:")):
        return True
    idx = low.find("://")
    if 1 <= idx <= 24:
        scheme = low[:idx]
        return scheme[0].isalpha() and all(ch.isalnum() or ch in "+.-" for ch in scheme[1:])
    return False


def _check_local_file_candidate(raw: str, base_dir: str) -> Optional[str]:
    expanded = os.path.expanduser(raw)
    cand = expanded if os.path.isabs(expanded) else os.path.join(base_dir, expanded)
    if os.path.exists(cand):
        return raw
    stripped_raw = _strip_line_anchor(raw)
    if stripped_raw != raw:
        stripped = os.path.expanduser(stripped_raw)
        cand_stripped = stripped if os.path.isabs(stripped) else os.path.join(base_dir, stripped)
        if os.path.exists(cand_stripped):
            return raw
    return None


def verify_session_ref(
    ref: str, *, environ: Optional[Mapping[str, str]] = None,
    require_turn: bool = False, allow_native: bool = False,
) -> None:
    """Validate the requested turn, or the first visible input for a session link."""
    import re
    import sqlite3
    from contextlib import closing
    from pathlib import Path

    match = re.fullmatch(r"(?:session|conversation)://([\w.:-]+)(?:#turn=([1-9][0-9]{0,8}))?", ref)
    if not match or (require_turn and not match[2]):
        raise RefVerificationError("Choose a conversation and an existing turn")
    path = Path(resolve_xdg_paths(environ).data_dir) / "conversations.db"
    if not path.exists() and not require_turn:
        return  # Existing references can predate the optional archive.
    if path.exists():
        params = "?mode=ro" if Path(str(path) + "-wal").exists() else "?mode=ro&immutable=1"
        with closing(sqlite3.connect(path.as_uri() + params, uri=True)) as db:
            row = db.execute("SELECT turns FROM conversations WHERE id=?", (match[1],)).fetchone()
        if row and row[0] >= int(match[2] or 1):
            return
    if allow_native:
        from lens_data.session_archive import verified_native_item

        home = Path((environ or os.environ).get("HOME") or Path.home())
        # A whole-session link may be newer than the last import. Check that
        # session locally without turning the link into a citation of turn 1.
        if verified_native_item(home, match[1], int(match[2] or 1)):
            return
    raise RefVerificationError("Import the conversation and choose an existing turn")


def verify_raw_ref(
    raw_ref: Optional[str],
    *,
    cwd: Optional[os.PathLike[str] | str] = None,
    environ: Optional[Mapping[str, str]] = None,
    allow_native: bool = False,
) -> Optional[str]:
    """Statically verify local file paths and in-repo Git object SHAs before trace insertion."""
    if raw_ref is None:
        return None
    ref = str(raw_ref).strip()
    if not ref:
        return None

    if ref.lower().startswith(("session://", "conversation://")):
        verify_session_ref(ref, environ=environ, allow_native=allow_native)
    if _is_external_uri(ref):
        return ref

    start_raw = os.fspath(cwd) if cwd is not None and os.fspath(cwd).strip() else os.getcwd()
    real_start = os.path.realpath(os.path.expanduser(start_raw))
    base_dir = real_start if os.path.isdir(real_start) else os.path.dirname(real_start)

    file_hit = _check_local_file_candidate(ref, base_dir)
    if file_hit is not None:
        return file_hit

    ext = os.path.splitext(_strip_line_anchor(ref))[1].lower()
    looks_like_path = ref.startswith(("/", "./", "../", "~/")) or ("/" in ref) or ("\\" in ref) or (ext in _COMMON_FILE_EXTS)
    if looks_like_path:
        raise RefVerificationError(f"ERR_INVALID_REF: local file path does not exist: {ref}")

    git_dir, common_dir = resolve_git_dirs(base_dir, environ=environ)
    is_hex_sha = 4 <= len(ref) <= 64 and all(ch in _HEX_DIGITS for ch in ref)
    if is_hex_sha:
        if common_dir is None:
            raise RefVerificationError(f"ERR_INVALID_REF: cannot verify Git SHA outside a Git repository: {ref}")
        low_sha = ref.lower()
        if len(low_sha) == 40:
            for obj_base in (common_dir, git_dir):
                if obj_base and os.path.isfile(os.path.join(obj_base, "objects", low_sha[:2], low_sha[2:])):
                    return ref
        import subprocess

        try:
            proc = subprocess.run(
                ["git", "-C", base_dir, "cat-file", "-e", f"{ref}^{{object}}"],
                capture_output=True,
                text=True,
                timeout=3.0,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise RefVerificationError(f"ERR_INVALID_REF: git verification failed for {ref}: {exc}") from exc
        if proc.returncode != 0:
            raise RefVerificationError(f"ERR_INVALID_REF: Git object SHA not found in repository: {ref}")
        return ref

    if common_dir is not None:
        import subprocess

        try:
            proc = subprocess.run(
                ["git", "-C", base_dir, "cat-file", "-e", f"{ref}^{{object}}"],
                capture_output=True,
                text=True,
                timeout=3.0,
            )
            if proc.returncode == 0:
                return ref
        except (OSError, subprocess.SubprocessError):
            raise RefVerificationError(f"ERR_INVALID_REF: reference path or Git object does not exist: {ref}")

    raise RefVerificationError(f"ERR_INVALID_REF: reference path or Git object does not exist: {ref}")
