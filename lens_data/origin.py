"""Single source of truth for evidence-driven asset origin classification."""

from __future__ import annotations

import os
import pathlib
import re
from typing import Any, Dict, Optional, Set, Tuple, Union
from urllib.parse import urlparse

from .schema import safe_load_json

_PLUGIN_DIR_RE = re.compile(r"/plugins/([^/]+)/", re.I)
_PACKAGE_RUNNERS = {"npx", "uvx", "bunx", "docker", "pnpx"}
_STANDARD_INTERPRETERS = {"node", "python", "python3", "sh", "bash", "zsh", "ruby", "deno", "bun"}


def _extract_repo_slug(repo_val: Any) -> str:
    url_str = repo_val.strip() if isinstance(repo_val, str) else (str(repo_val.get("url") or "").strip() if isinstance(repo_val, dict) else "")
    if not url_str:
        return ""
    parsed = urlparse(url_str)
    parts = [p for p in (parsed.path if parsed.scheme else url_str).strip("/").split("/") if p]
    if not parts:
        return ""
    slug = parts[-1]
    return (slug[:-4] if slug.endswith(".git") else slug).strip().lower()


def resolve_plugin_origin(pname: str, meta: Optional[Dict[str, Any]]) -> Tuple[str, str]:
    if (pname or "").strip().lower() == "swarm":
        return "official", "Official Plugin"
    if isinstance(meta, dict) and isinstance(inst := meta.get("installedFrom"), dict):
        mkt, cat_id = str(inst.get("marketplace") or "").strip().lower(), str(inst.get("id") or "").strip().lower()
        if mkt == "antigravity-plugins-official" or cat_id.startswith("antigravity-plugins-official/"):
            return "official", "Official Plugin"
        if mkt or cat_id:
            return "external", "External"
    return "custom", "Custom"


def load_official_plugins_index(gemini_dir: pathlib.Path) -> Dict[str, Set[str]]:
    plugin_names: Set[str] = set()
    tokens: Set[str] = set()
    plugins = (safe_load_json(gemini_dir / "config" / "config.json") or {}).get("plugins")
    if not isinstance(plugins, dict):
        return {"pluginNames": plugin_names, "tokens": tokens}

    def _add_tok(name: str) -> None:
        if not name:
            return
        tokens.add(name)
        if name.endswith("-plugin") and len(name) > 7:
            tokens.add(name[:-7])

    for pname, meta in plugins.items():
        if not isinstance(meta, dict) or meta.get("enabled") is False or resolve_plugin_origin(pname, meta)[0] != "official":
            continue
        if not (pl := pname.strip().lower()):
            continue
        plugin_names.add(pl)
        _add_tok(pl)
        for pjson_path in (gemini_dir / "config" / "plugins" / pname / "plugin.json", gemini_dir / "antigravity" / "plugins" / pname / "plugin.json"):
            if not (pjson := safe_load_json(pjson_path)):
                continue
            _add_tok(str(pjson.get("name") or "").strip().lower())
            if (slug := _extract_repo_slug(pjson.get("repository"))):
                tokens.add(slug)
            if isinstance(mcp_srv := pjson.get("mcpServers"), dict):
                tokens.update(k.strip().lower() for k in mcp_srv if isinstance(k, str) and k.strip())
    return {"pluginNames": plugin_names, "tokens": tokens}


def resolve_mcp_origin(srv_name: str, srv_cfg: Dict[str, Any], official_plugins_index: Optional[Dict[str, Set[str]]] = None) -> Tuple[str, str]:
    name_low = (srv_name or "").strip().lower()
    cmd = str(srv_cfg.get("command") or "").strip()
    url = str(srv_cfg.get("url") or srv_cfg.get("serverUrl") or "").strip()
    args_list = [str(a).strip() for a in (srv_cfg.get("args") if isinstance(srv_cfg.get("args"), list) else ()) if a is not None]
    tokens = (official_plugins_index or {}).get("tokens") or set()
    searchable = " ".join(p for p in [name_low, cmd.lower(), url.lower(), *(a.lower() for a in args_list)] if p)

    if name_low in tokens or any(tok == searchable or (len(tok) >= 4 and re.search(r"(?:^|[^a-z0-9_-])" + re.escape(tok) + r"(?:$|[^a-z0-9_-])", searchable)) for tok in tokens):
        return "official", "Official Plugin"
    cmd_base = pathlib.Path(cmd).name.lower() if cmd else ""
    if url.lower().startswith(("http://", "https://")) or cmd_base in _PACKAGE_RUNNERS:
        return "external", "External"
    if any("/node_modules/" in p.replace("\\", "/").lower() or p.replace("\\", "/").lower().startswith("node_modules/") for p in [cmd, *args_list]):
        return "external", "External"
    if cmd.replace("\\", "/").lower().startswith(("/opt/homebrew/", "/usr/local/")) and cmd_base not in _STANDARD_INTERPRETERS:
        return "external", "External"
    if any(a.replace("\\", "/").lower().startswith(("/opt/homebrew/", "/usr/local/")) for a in args_list):
        return "external", "External"
    return "custom", "Custom"


def _has_external_frontmatter(skill_md: pathlib.Path) -> bool:
    try:
        if not skill_md.is_file():
            return False
        lines = skill_md.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return False
    if not lines or lines[0].strip() != "---":
        return False
    end = next((i for i in range(1, min(len(lines), 80)) if lines[i].strip() == "---"), None)
    if end is None:
        return False
    in_meta = False
    for ln in lines[1:end]:
        if not (st := ln.strip()) or st.startswith("#"):
            continue
        if not ln[0].isspace():
            in_meta = st.lower().startswith("metadata:")
            if re.match(r"^(author|repository|origin|homepage|source)\s*:\s*\S+", st, re.I):
                return True
        elif in_meta and re.match(r"^(author|origin|repository|source)\s*:\s*\S+", st, re.I):
            return True
    return False


def resolve_skill_origin(skill_path: Union[pathlib.Path, str], gemini_dir: pathlib.Path, official_plugins_index: Optional[Dict[str, Set[str]]] = None) -> Tuple[str, str]:
    raw_p = pathlib.Path(str(skill_path))
    try:
        real_p = pathlib.Path(os.path.realpath(str(raw_p)))
    except OSError:
        real_p = raw_p
    raw_low, real_low = str(raw_p).replace("\\", "/").lower(), str(real_p).replace("\\", "/").lower()
    gemini_low = str(gemini_dir).rstrip("/").replace("\\", "/").lower()
    official_names = (official_plugins_index or {}).get("pluginNames") or set()

    for c in (raw_low, real_low):
        if "/builtin/skills/" in c or (gemini_low and c.startswith(gemini_low) and "/builtin/" in c):
            return "official", "Built-in"
    for c in (raw_low, real_low):
        if "antigravity-plugins-official" in c or ((mp := _PLUGIN_DIR_RE.search(c)) and mp.group(1).lower() in official_names):
            return "official", "Official Plugin"

    real_dir, skill_md = (real_p.parent, real_p) if real_p.name.lower() == "skill.md" else (real_p, real_p / "SKILL.md")
    if (mm := safe_load_json(real_dir / ".agent-lens-managed.json")) and mm.get("managedBy") == "agent-lens":
        canon = str(mm.get("canonicalPath") or mm.get("sourcePath") or "").strip()
        if canon and os.path.realpath(canon) != str(real_dir) and os.path.isdir(canon):
            return resolve_skill_origin(canon, gemini_dir, official_plugins_index)
    if (sc := safe_load_json(real_dir / ".agent-lens-source.json")):
        sk, src = str(sc.get("kind") or "").strip().lower(), str(sc.get("source") or "").strip().lower()
        if sk == "github" or src.startswith(("http://", "https://")) or "/third-party/" in src or "/third_party/" in src:
            return "external", "External"
    if any(p.lower() in ("third-party", "third_party") for p in real_dir.parts) or _has_external_frontmatter(skill_md):
        return "external", "External"
    if any("/plugins/" in c or "marketplace" in c for c in (raw_low, real_low)):
        return "external", "External"
    return "custom", "Custom"


def resolve_rule_origin() -> Tuple[str, str]:
    return "custom", "Custom"
