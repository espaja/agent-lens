"""Load and cache Backread settings."""

from __future__ import annotations

import copy
import json
import os
import pathlib
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple, Union

from .schema import expand_home_path

SETTINGS_REL_PATH = pathlib.Path(".config") / "agent-lens" / "settings.json"
SUBDIR_SKIP_NAMES: FrozenSet[str] = frozenset({
    ".git", ".hg", ".svn", "node_modules", "dist", "build", "target",
    "__pycache__", ".venv", "venv", ".next", ".turbo", "_archive",
})
DEFAULT_SETTINGS: Dict[str, Any] = {
    "paths": {"codeRoot": "~/code", "storeDir": "~/.local/share/agent-lens/skill-store", "backupRoot": "~/.tmp/agent-lens-backups"},
    "workspaces": {
        "scanDirs": ["~/code/learning", "~/code/person/*", "~/code/work/*", "~/code/work/*/*"],
        "domainRules": [
            {"match": "agent-lens", "label": "Local Observability Workbench"},
            {"match": "learning", "label": "Writing & Proposals"},
            {"match": "learning/*", "label": "Writing & Proposals"},
            {"match": "person/*", "label": "Personal Tools & Labs"},
            {"match": "work/*", "label": "Engineering Repository"},
        ],
        "archivedDirNames": ["_archive", "archive", "archived", ".archive"],
        "subdirMaxDepth": 2,
    },
    "localSkillRoots": [],
    "audit": {
        "extraDotfileLinks": [],
        "localPathPrefixes": ["/Users/", "/home/", "/Volumes/", "/tmp/", "/var/", "/opt/", "/etc/"],
        "retiredConfigTargets": [],
        "sshAliasConfigs": [],
        "workRepoDriftRules": [],
    },
    "server": {"host": "127.0.0.1", "port": 4318, "webPort": 5173},
    "github": {"apiBase": "https://api.github.com", "timeoutSec": 15},
    "limits": {"snapshotSessions": 40, "maxSnapshotSessions": 500, "previewLines": 100, "maxPreviewLines": 500, "gitTimeoutSec": 5},
}

_FILE_CACHE: Dict[str, Tuple[Optional[int], Optional[int], Dict[str, Any]]] = {}


def clear_settings_cache() -> None:
    _FILE_CACHE.clear()


def display_home_path(path: Union[pathlib.Path, str], home_dir: Optional[pathlib.Path] = None) -> str:
    p = path if isinstance(path, pathlib.Path) else pathlib.Path(str(path))
    home = (home_dir or pathlib.Path.home()).expanduser()
    for a, b in ((p, home), (p, home)):
        try:
            rel = (a.resolve() if a is not p else a).relative_to(b.resolve() if a is not p else b)
            return "~" if not rel.parts else f"~/{rel.as_posix()}"
        except (OSError, ValueError):
            try:
                rel = p.resolve().relative_to(home.resolve())
                return "~" if not rel.parts else f"~/{rel.as_posix()}"
            except (OSError, ValueError):
                return str(p)
    return str(p)


def _deep_merge(base: Dict[str, Any], override: Mapping[str, Any]) -> Dict[str, Any]:
    merged = copy.deepcopy(base)
    for k, v in override.items():
        merged[k] = _deep_merge(merged[k], v) if isinstance(v, Mapping) and isinstance(merged.get(k), dict) else copy.deepcopy(v)
    return merged


def _read_settings_file_cached(settings_path: pathlib.Path) -> Dict[str, Any]:
    key = str(settings_path)
    try:
        st = settings_path.stat()
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        _FILE_CACHE[key] = (None, None, {})
        return {}
    if (cached := _FILE_CACHE.get(key)) is not None and cached[:2] == sig:
        return cached[2]
    try:
        raw = json.loads(settings_path.read_text(encoding="utf-8", errors="replace"))
        data = raw if isinstance(raw, dict) else {}
    except (OSError, json.JSONDecodeError, ValueError):
        data = {}
    _FILE_CACHE[key] = (sig[0], sig[1], data)
    return data


def _pos_int(val: Any, fallback: int, min_val: int = 1, max_val: Optional[int] = None) -> int:
    if isinstance(val, bool):
        return fallback
    try:
        num = int(val)
    except (TypeError, ValueError):
        return fallback
    if num < min_val:
        return fallback
    return min(num, max_val) if max_val is not None else num


def _str_list(val: Any, fallback: Sequence[str]) -> Tuple[str, ...]:
    return tuple(str(x).strip() for x in val if isinstance(x, str) and x.strip()) if isinstance(val, list) else tuple(fallback)


def _domain_rules(val: Any, fallback: Sequence[Dict[str, str]]) -> Tuple[Tuple[str, str], ...]:
    src = val if isinstance(val, list) else fallback
    out = [(m, l) for it in src if isinstance(it, Mapping) and (m := str(it.get("match") or "").strip()) and (l := str(it.get("label") or "").strip())]
    return tuple(out) if (out or val is fallback) else _domain_rules(fallback, fallback)


def _retired_config_targets(val: Any) -> Tuple[Tuple[str, str], ...]:
    if not isinstance(val, list):
        return ()
    out: List[Tuple[str, str]] = []
    for item in val:
        if isinstance(item, Mapping):
            raw_p = str(item.get("path") or "").strip()
            reason = str(item.get("reason") or "").strip() or "Retired configuration path"
            if raw_p and "\x00" not in raw_p:
                out.append((raw_p, reason))
        elif isinstance(item, str) and item.strip() and "\x00" not in item:
            out.append((item.strip(), "Retired configuration path"))
    return tuple(out)


def _ssh_alias_configs(val: Any) -> Tuple[Tuple[str, str], ...]:
    if not isinstance(val, list):
        return ()
    out: List[Tuple[str, str]] = []
    for item in val:
        if isinstance(item, Mapping):
            raw_p = str(item.get("path") or "").strip()
            label = str(item.get("label") or "").strip() or "SSH config"
            if raw_p and "\x00" not in raw_p:
                out.append((raw_p, label))
        elif isinstance(item, str) and item.strip() and "\x00" not in item:
            out.append((item.strip(), "SSH config"))
    return tuple(out)


def _work_repo_drift_rules(val: Any) -> Tuple[Dict[str, Any], ...]:
    if not isinstance(val, list):
        return ()
    out: List[Dict[str, Any]] = []
    for item in val:
        if not isinstance(item, Mapping):
            continue
        rule: Dict[str, Any] = {}
        doc_path = str(item.get("docPath") or "").strip()
        tool_name = str(item.get("toolName") or "").strip()
        if doc_path and "\x00" not in doc_path:
            rule["docPath"] = doc_path
        if tool_name:
            rule["toolName"] = tool_name
        raw_aliases = item.get("toolAliases")
        if isinstance(raw_aliases, list):
            aliases = [str(a).strip() for a in raw_aliases if isinstance(a, str) and a.strip()]
            if aliases:
                rule["toolAliases"] = tuple(aliases)
        raw_vdirs = item.get("versionDirs")
        if isinstance(raw_vdirs, list):
            vdirs = [str(d).strip() for d in raw_vdirs if isinstance(d, str) and d.strip() and "\x00" not in d]
            if vdirs:
                rule["versionDirs"] = tuple(vdirs)
        vcmd = str(item.get("versionCmd") or "").strip()
        if vcmd:
            rule["versionCmd"] = vcmd
        raw_trig = item.get("missingAgentsTrigger")
        if isinstance(raw_trig, Mapping):
            src_f = str(raw_trig.get("sourceFile") or "").strip()
            needle = str(raw_trig.get("contains") or "").strip()
            if src_f and needle and "\x00" not in src_f:
                rule["missingAgentsTrigger"] = {"sourceFile": src_f, "contains": needle}
        if rule:
            out.append(rule)
    return tuple(out)


def _resolve_path(raw: Any, home: pathlib.Path, fallback: str) -> pathlib.Path:
    if isinstance(raw, pathlib.Path):
        return raw.expanduser()
    return expand_home_path(raw.strip() if isinstance(raw, str) and raw.strip() else fallback, home)


@dataclass(frozen=True)
class LensSettings:
    home_dir: pathlib.Path
    settings_path: pathlib.Path
    code_root: pathlib.Path
    store_dir: pathlib.Path
    backup_root: pathlib.Path
    scan_dirs: Tuple[str, ...]
    has_custom_scan_dirs: bool
    domain_rules: Tuple[Tuple[str, str], ...]
    archived_dir_names: FrozenSet[str]
    subdir_max_depth: int
    local_skill_roots: Tuple[str, ...]
    extra_dotfile_links: Tuple[str, ...]
    local_path_prefixes: Tuple[str, ...]
    retired_config_targets: Tuple[Tuple[str, str], ...]
    ssh_alias_configs: Tuple[Tuple[str, str], ...]
    work_repo_drift_rules: Tuple[Dict[str, Any], ...]
    host: str
    port: int
    web_port: int
    github_api_base: str
    github_timeout_sec: int
    github_token: str
    snapshot_sessions: int
    max_snapshot_sessions: int
    preview_lines: int
    max_preview_lines: int
    git_timeout_sec: int

    def get_dotfile_links(self, home_dir: Optional[pathlib.Path] = None, gemini_dir: Optional[pathlib.Path] = None) -> List[pathlib.Path]:
        h = (home_dir or self.home_dir).expanduser()
        g = (gemini_dir or (h / ".gemini")).expanduser()
        links = [h / ".gitconfig", h / ".claude" / "CLAUDE.md", h / ".codex" / "AGENTS.md", g / "GEMINI.md"]
        seen = {str(p) for p in links}
        for raw in self.extra_dotfile_links:
            p = expand_home_path(raw, h)
            s = str(p)
            if s and "\x00" not in s and ".." not in p.parts and s not in seen:
                seen.add(s)
                links.append(p)
        return links

    def get_subdir_skip_names(self) -> FrozenSet[str]:
        return SUBDIR_SKIP_NAMES | self.archived_dir_names

    def resolved_scan_dirs(self, code_root: Optional[pathlib.Path] = None) -> List[str]:
        eff = (code_root or self.code_root).expanduser()
        out: List[str] = []
        for raw_pat in self.scan_dirs:
            if not (pat := raw_pat.strip()):
                continue
            if "{codeRoot}" in pat:
                out.append(str(expand_home_path(pat.replace("{codeRoot}", str(eff)), self.home_dir)))
            elif not self.has_custom_scan_dirs and (pat == "~/code" or pat.startswith("~/code/")):
                sfx = pat[7:] if pat.startswith("~/code/") else ""
                out.append(str(eff / sfx) if sfx else str(eff))
            else:
                out.append(str(expand_home_path(pat, self.home_dir)))
        return out

    def to_config_info(self, home_dir: Optional[pathlib.Path] = None, store_dir: Optional[pathlib.Path] = None, backup_root: Optional[pathlib.Path] = None, code_root: Optional[pathlib.Path] = None) -> Dict[str, str]:
        h = (home_dir or self.home_dir).expanduser()
        return {
            "settingsPath": display_home_path(self.settings_path, h),
            "backupDisplayPath": display_home_path(backup_root or self.backup_root, h),
            "storeDisplayPath": display_home_path(store_dir or self.store_dir, h),
            "codeRootDisplayPath": display_home_path(code_root or self.code_root, h),
        }


def load_settings(home_dir: Optional[pathlib.Path] = None, cli_overrides: Optional[Mapping[str, Any]] = None, environ: Optional[Mapping[str, str]] = None) -> LensSettings:
    home = (home_dir or pathlib.Path.home()).expanduser()
    settings_path = home / SETTINGS_REL_PATH
    file_cfg = _read_settings_file_cached(settings_path)
    merged = _deep_merge(DEFAULT_SETTINGS, file_cfg)
    env, cli = (os.environ if environ is None else environ), (cli_overrides or {})

    def _cli(*ks: str) -> Any:
        return next((v for k in ks if (v := cli.get(k)) is not None and (not isinstance(v, str) or v.strip() != "")), None)

    def _env(*ks: str) -> Optional[str]:
        return next((v.strip() for k in ks if isinstance(v := env.get(k), str) and v.strip()), None)

    def _sect(name: str) -> Dict[str, Any]:
        return merged[name] if isinstance(merged.get(name), dict) else {}

    paths_c, ws_c, audit_c, srv_c, gh_c, lim_c = _sect("paths"), _sect("workspaces"), _sect("audit"), _sect("server"), _sect("github"), _sect("limits")
    d = DEFAULT_SETTINGS
    nonempty = lambda v, fb: v.strip() if isinstance(v, str) and v.strip() else fb

    file_ws = file_cfg.get("workspaces") if isinstance(file_cfg.get("workspaces"), dict) else {}
    max_snap = _pos_int(lim_c.get("maxSnapshotSessions"), d["limits"]["maxSnapshotSessions"], 1, 10000)
    max_prev = _pos_int(lim_c.get("maxPreviewLines"), d["limits"]["maxPreviewLines"], 1, 5000)
    f_port = _pos_int(srv_c.get("port"), d["server"]["port"], 1, 65535)
    f_wport = _pos_int(srv_c.get("webPort"), d["server"]["webPort"], 1, 65535)

    return LensSettings(
        home_dir=home, settings_path=settings_path,
        code_root=_resolve_path(_cli("code_root", "codeRoot") or _env("AGENT_LENS_CODE_ROOT") or paths_c.get("codeRoot"), home, d["paths"]["codeRoot"]),
        store_dir=_resolve_path(_cli("store_dir", "storeDir") or _env("AGENT_LENS_STORE_DIR") or paths_c.get("storeDir"), home, d["paths"]["storeDir"]),
        backup_root=_resolve_path(_cli("backup_root", "backupRoot") or _env("AGENT_LENS_BACKUP_ROOT") or paths_c.get("backupRoot"), home, d["paths"]["backupRoot"]),
        scan_dirs=_str_list(ws_c.get("scanDirs"), d["workspaces"]["scanDirs"]),
        has_custom_scan_dirs=isinstance(file_ws.get("scanDirs"), list),
        domain_rules=_domain_rules(ws_c.get("domainRules"), d["workspaces"]["domainRules"]),
        archived_dir_names=frozenset(n.lower() for n in _str_list(ws_c.get("archivedDirNames"), d["workspaces"]["archivedDirNames"]) if n),
        subdir_max_depth=_pos_int(ws_c.get("subdirMaxDepth"), d["workspaces"]["subdirMaxDepth"], 1, 8),
        local_skill_roots=_str_list(merged.get("localSkillRoots"), d["localSkillRoots"]),
        extra_dotfile_links=_str_list(audit_c.get("extraDotfileLinks"), d["audit"]["extraDotfileLinks"]),
        local_path_prefixes=_str_list(audit_c.get("localPathPrefixes"), d["audit"]["localPathPrefixes"]),
        retired_config_targets=_retired_config_targets(audit_c.get("retiredConfigTargets")),
        ssh_alias_configs=_ssh_alias_configs(audit_c.get("sshAliasConfigs")),
        work_repo_drift_rules=_work_repo_drift_rules(audit_c.get("workRepoDriftRules")),
        host=nonempty(_cli("host") or _env("AGENT_LENS_HOST"), nonempty(srv_c.get("host"), d["server"]["host"])),
        port=_pos_int(_cli("port"), _pos_int(_env("AGENT_LENS_PORT"), f_port, 1, 65535), 1, 65535),
        web_port=_pos_int(_cli("web_port", "webPort"), _pos_int(_env("AGENT_LENS_WEB_PORT", "LENS_WEB_PORT"), f_wport, 1, 65535), 1, 65535),
        github_api_base=nonempty(gh_c.get("apiBase"), d["github"]["apiBase"]).rstrip("/"),
        github_timeout_sec=_pos_int(gh_c.get("timeoutSec"), d["github"]["timeoutSec"], 1, 120),
        github_token=_env("GITHUB_TOKEN") or "",
        snapshot_sessions=_pos_int(lim_c.get("snapshotSessions"), d["limits"]["snapshotSessions"], 1, max_snap),
        max_snapshot_sessions=max_snap,
        preview_lines=_pos_int(lim_c.get("previewLines"), d["limits"]["previewLines"], 1, max_prev),
        max_preview_lines=max_prev,
        git_timeout_sec=_pos_int(lim_c.get("gitTimeoutSec"), d["limits"]["gitTimeoutSec"], 1, 60),
    )
