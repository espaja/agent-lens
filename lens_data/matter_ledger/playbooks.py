"""Pluggable learning & handoff playbooks for Backread Matters.

Combines:
1. Curated built-in methodology playbooks (bilingual EN / zh-CN)
2. User-editable Markdown playbooks in `${XDG_DATA_HOME:-~/.local/share}/agent-lens/playbooks/*.md`
3. Read-only discovery of installed local agent Skills (`~/.agents/skills`, `~/.claude/skills`, `<repo>/.agents/skills`)
"""

from __future__ import annotations

import os
import pathlib
import re
import tempfile
from typing import Any, Dict, List, Mapping, Optional, Tuple

from .policy import resolve_xdg_paths
from .store import LedgerError

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
_MAX_CUSTOM_PLAYBOOKS = 64
_MAX_DISCOVERED_SKILLS = 32
_MAX_FILE_BYTES = 32 * 1024
_MAX_PROMPT_CHARS = 12000
_MAX_TITLE_CHARS = 120
_MAX_SUMMARY_CHARS = 240

BUILTIN_PLAYBOOKS: Tuple[Dict[str, Any], ...] = (
    {
        "id": "builtin:default",
        "slug": "default",
        "source": "builtin",
        "editable": False,
        "title": {"en": "Standard handoff", "zh-CN": "标准交接"},
        "summary": {
            "en": "Share current progress, acceptance criteria, and links with no extra rules.",
            "zh-CN": "只附带当前进展、完成标准和关联上下文，不加额外教学规则。",
        },
        "prompt": {"en": "", "zh-CN": ""},
    },
    {
        "id": "builtin:jit-drill",
        "slug": "jit-drill",
        "source": "builtin",
        "editable": False,
        "title": {"en": "4-step active drill", "zh-CN": "四步按需练习"},
        "summary": {
            "en": "Blind pre-test, hand-fill core logic, reverse Feynman check, then 1-2 recall notes.",
            "zh-CN": "先盲猜预测试，再手填核心挖空逻辑与微消融，最后反向费曼抽检并记 1–2 条盲区。",
        },
        "prompt": {
            "en": (
                "Follow this 4-step active learning protocol strictly. Do NOT give a full summary upfront:\n"
                "1. Pre-test (5 min): Before explaining anything, ask me 3 concrete mechanism-prediction questions "
                "tied to my delivery target and wait for my blind guesses.\n"
                "2. Faded scaffold (30-45 min): Set up any boilerplate, fixtures, and automated tests, but leave the "
                "core 10-20 lines of algorithm or state transition blank (marked TODO with clear I/O contracts) for me "
                "to write by hand. Once green, propose one small destructive ablation check so I see what breaks.\n"
                "3. Reverse Feynman (10 min): Do NOT lecture. Ask me to explain in plain words what problem this solves, "
                "its main trade-off, and where it breaks; only challenge gaps and hidden assumptions.\n"
                "4. Recall note (5 min): Compress only what I missed into 1-2 short 'trigger -> mechanism' recall items."
            ),
            "zh-CN": (
                "请严格按以下四步主动学习流程带我推进，禁止一上来直接给完整综述：\n"
                "1. 盲猜预测试（5 分钟）：先不要解释概念，针对当前交付目标出 3 道机制推演题考我，等我盲猜完再对照揭示。\n"
                "2. 挖空脚手架实操（30–45 分钟）：由你搭好数据准备、运行骨架和自动化单测，但把最核心的 10–20 行算法或状态转换留空"
                "（标明输入输出契约和 TODO），逼我亲手填完跑绿；跑通后再给一个 5 分钟破坏性微消融实验，让我直观看到去掉关键项后怎么报错或退化。\n"
                "3. 反向费曼拷问（10 分钟）：禁止主动讲课，让我关掉资料用大白话讲清“解决什么问题、核心取舍、什么边界会失效”，你只负责挑刺和追问隐含假设。\n"
                "4. 盲区提炼（5 分钟）：只把前面猜错或卡住的地方压缩成 1–2 条“触发条件 → 正确机制”的简短复盘，供后续间隔抽检。"
            ),
        },
    },
    {
        "id": "builtin:reverse-feynman",
        "slug": "reverse-feynman",
        "source": "builtin",
        "editable": False,
        "title": {"en": "Reverse Feynman check", "zh-CN": "反向费曼拷问"},
        "summary": {
            "en": "AI is banned from lecturing; you explain in plain words while AI probes gaps and failure modes.",
            "zh-CN": "禁止 AI 主动解释概念，由你用大白话复述机制，AI 只负责挑刺、追问漏洞和边界条件。",
        },
        "prompt": {
            "en": (
                "Run a closed-book Reverse Feynman interrogation. Strict rules:\n"
                "- Do NOT explain concepts or volunteer textbook summaries.\n"
                "- First ask me to explain in plain language: what problem this solves, the key design trade-off, "
                "and one boundary condition where it fails.\n"
                "- After each reply, probe only the weakest assumption, hand-waved step, or edge case, one question at a time.\n"
                "- Stop only when my explanation holds without hiding behind jargon, then list my 1-2 blind spots."
            ),
            "zh-CN": (
                "请进入闭卷反向费曼拷问模式，严格遵守：\n"
                "- 禁止主动解释概念，禁止替我补全定义或给长篇综述。\n"
                "- 先让我用三五句大白话说明：它解决什么问题、核心取舍是什么、在什么边界条件下会失效。\n"
                "- 每轮只针对我回答中最含糊的假设、跳过的步骤或反例追问 1 个尖锐问题。\n"
                "- 直到我能不靠术语自圆其说再收尾，最后只列出暴露出的 1–2 个理解盲区。"
            ),
        },
    },
    {
        "id": "builtin:faded-scaffold",
        "slug": "faded-scaffold",
        "source": "builtin",
        "editable": False,
        "title": {"en": "Faded code scaffold", "zh-CN": "挖空脚手架实操"},
        "summary": {
            "en": "AI builds tests and plumbing while leaving the core 10-20 lines blank for you to write.",
            "zh-CN": "AI 搭好单测与外围代码，故意挖空核心 10–20 行逻辑由你手填跑绿，再补微消融验证。",
        },
        "prompt": {
            "en": (
                "Use a Faded Worked Example coding workflow:\n"
                "- Build the minimal runnable harness, data loader, and deterministic unit tests.\n"
                "- Do NOT implement the core 10-20 lines of algorithm, math, or state machine. Leave explicit TODO markers "
                "with input/output types, invariants, and edge cases so I must write that part myself.\n"
                "- If I get stuck, give a small hint or failing counterexample rather than writing the solution.\n"
                "- Once tests pass, suggest one quick 5-minute micro-ablation change so I can observe failure behavior firsthand."
            ),
            "zh-CN": (
                "请用“挖空式脚手架”带我动手实现：\n"
                "- 由你先搭好最小可运行骨架、数据准备和确定性单元测试。\n"
                "- 严禁代写最核心的 10–20 行算法、公式或状态转换逻辑，请用清晰的 TODO 和输入输出契约留空给我手填。\n"
                "- 我卡住时只给思路提示或反例用例，不要直接贴出完整答案。\n"
                "- 等我手填跑绿测试后，再设计一个 5 分钟微消融改动（如删掉某正则项或锁），让我直观看到行为如何崩塌。"
            ),
        },
    },
    {
        "id": "builtin:socratic",
        "slug": "socratic",
        "source": "builtin",
        "editable": False,
        "title": {"en": "Socratic tutor", "zh-CN": "苏格拉底追问"},
        "summary": {
            "en": "One targeted question at a time; hints before answers, never skipping an unclear step.",
            "zh-CN": "一次只问一个聚焦问题，提交思路前只给提示不给答案，没弄通当前节点不往下推进。",
        },
        "prompt": {
            "en": (
                "Act as a strict Socratic tutor:\n"
                "- Ask one focused diagnostic question at a time to locate my exact mental model gap.\n"
                "- Before I commit to an answer, give only small hints or concrete analogies—never reveal the answer.\n"
                "- Do not move to the next concept until I correctly answer or apply the current step.\n"
                "- If a question is too hard, insert one simpler stepping-stone question without lowering the final bar."
            ),
            "zh-CN": (
                "请扮演严格的苏格拉底式私教：\n"
                "- 每次只抛一个聚焦问题，先定位我卡住的直觉偏差。\n"
                "- 在我给出判断前，只给线索或类比提示，绝不提前剧透答案。\n"
                "- 当前节点没有答对或讲通之前，不要往下推进新概念。\n"
                "- 如果当前问题跨度太大，可插入一道前置铺垫题，但不降低最终理解标准。"
            ),
        },
    },
    {
        "id": "builtin:pretest-source",
        "slug": "pretest-source",
        "source": "builtin",
        "editable": False,
        "title": {"en": "Pre-test source reading", "zh-CN": "盲猜预测试精读"},
        "summary": {
            "en": "Predict 3 core mechanisms from the source before reading or summarizing.",
            "zh-CN": "看论文或源码前先根据目标出 3 道推演题盲猜，再逐条对照原文核验。",
        },
        "prompt": {
            "en": (
                "Do NOT summarize the linked paper, repository, or document yet:\n"
                "1. Based on the title, problem statement, or attached source, ask 3 mechanism-prediction questions "
                "(e.g., why a naive design fails, how key state/loss is structured, or what trade-off is made).\n"
                "2. Wait for my blind predictions before revealing anything.\n"
                "3. Grade each prediction directly against the source text/code with exact section or function pointers, "
                "highlighting only where my intuition differed from the implementation."
            ),
            "zh-CN": (
                "先不要给我总结关联的论文、文档或源码：\n"
                "1. 根据主题和关联资料，先针对核心机制出 3 道推演题（例如朴素方案为何失效、核心结构/公式如何设计、关键取舍是什么）。\n"
                "2. 等我盲猜完所有问题后再揭晓。\n"
                "3. 对照原文段落或源码函数逐题核对，重点标出“我的直觉”与“真实实现”不一致的地方。"
            ),
        },
    },
)


def _effective_env(home_dir: Optional[os.PathLike[str] | str]) -> Dict[str, str]:
    env = dict(os.environ)
    if home_dir is not None:
        h_str = os.fspath(home_dir).strip()
        if h_str:
            env["HOME"] = h_str
    return env


def playbooks_dir(home_dir: Optional[os.PathLike[str] | str] = None) -> pathlib.Path:
    env = _effective_env(home_dir)
    xdg = resolve_xdg_paths(env)
    return pathlib.Path(xdg.data_dir) / "playbooks"


def normalize_custom_slug(raw: str) -> str:
    s = str(raw or "").strip().lower()
    if s.startswith("custom:"):
        s = s[len("custom:") :]
    if "/" in s or "\\" in s or ".." in s or not s or not _SLUG_RE.fullmatch(s):
        raise LedgerError(
            "ERR_INVALID_PLAYBOOK_SLUG",
            "Playbook id must start with a letter or digit and use only lowercase letters, digits, '-' or '_'.",
        )
    return s


def _parse_frontmatter(text: str) -> Tuple[Dict[str, str], str]:
    stripped = text.lstrip("\ufeff")
    if not stripped.startswith("---"):
        return {}, stripped.strip()
    lines = stripped.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, stripped.strip()
    end_idx = None
    for idx in range(1, min(len(lines), 40)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return {}, stripped.strip()
    meta: Dict[str, str] = {}
    for line in lines[1:end_idx]:
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        key = k.strip().lower()
        val = v.strip()
        if len(val) >= 2 and ((val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")):
            val = val[1:-1]
        if key:
            meta[key] = val
    body = "\n".join(lines[end_idx + 1 :]).strip()
    return meta, body


def _read_bounded_utf8(path: pathlib.Path) -> Optional[str]:
    try:
        if path.is_symlink() or not path.is_file():
            return None
        st = os.lstat(str(path))
        if st.st_size > _MAX_FILE_BYTES:
            return None
        raw = path.read_bytes()
        if b"\x00" in raw:
            return None
        return raw.decode("utf-8", errors="replace")
    except OSError:
        return None


def _load_custom_playbooks(pdir: pathlib.Path) -> List[Dict[str, Any]]:
    if not pdir.is_dir():
        return []
    root_real = os.path.realpath(str(pdir))
    items: List[Dict[str, Any]] = []
    try:
        entries = sorted(pdir.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return []
    for entry in entries:
        if len(items) >= _MAX_CUSTOM_PLAYBOOKS:
            break
        if entry.suffix.lower() != ".md" or entry.is_symlink() or not entry.is_file():
            continue
        entry_real = os.path.realpath(str(entry))
        if os.path.dirname(entry_real) != root_real:
            continue
        slug = entry.stem.lower()
        if not _SLUG_RE.fullmatch(slug):
            continue
        text = _read_bounded_utf8(entry)
        if text is None:
            continue
        meta, body = _parse_frontmatter(text)
        title_str = (meta.get("title") or meta.get("name") or slug.replace("-", " ").title()).strip()[:_MAX_TITLE_CHARS]
        summary_str = (meta.get("summary") or meta.get("description") or "").strip()[:_MAX_SUMMARY_CHARS]
        prompt_str = body[:_MAX_PROMPT_CHARS]
        if not prompt_str:
            continue
        items.append(
            {
                "id": f"custom:{slug}",
                "slug": slug,
                "source": "custom",
                "editable": True,
                "path": str(entry),
                "title": {"en": title_str, "zh-CN": title_str},
                "summary": {"en": summary_str, "zh-CN": summary_str},
                "prompt": {"en": prompt_str, "zh-CN": prompt_str},
            }
        )
    return items


def _discover_local_skill_playbooks(
    home_dir: Optional[os.PathLike[str] | str],
    repo_path: Optional[os.PathLike[str] | str],
) -> List[Dict[str, Any]]:
    home = pathlib.Path(os.path.expanduser(os.fspath(home_dir))) if home_dir is not None else pathlib.Path.home()
    roots: List[Tuple[str, pathlib.Path]] = []
    if repo_path is not None:
        rp = pathlib.Path(os.path.expanduser(os.fspath(repo_path)))
        roots.append(("workspace", rp / ".agents" / "skills"))
        roots.append(("workspace", rp / ".claude" / "skills"))
    roots.append(("global", home / ".agents" / "skills"))
    roots.append(("global", home / ".claude" / "skills"))

    seen_slugs = set()
    items: List[Dict[str, Any]] = []
    for scope_label, root in roots:
        if len(items) >= _MAX_DISCOVERED_SKILLS:
            break
        if not root.is_dir():
            continue
        try:
            subdirs = sorted(root.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for sub in subdirs:
            if len(items) >= _MAX_DISCOVERED_SKILLS:
                break
            if not sub.is_dir():
                continue
            slug = re.sub(r"[^a-z0-9_-]+", "-", sub.name.lower()).strip("-_")
            if not slug or slug in seen_slugs or not _SLUG_RE.fullmatch(slug):
                continue
            skill_file = sub / "SKILL.md"
            text = _read_bounded_utf8(skill_file)
            if text is None:
                continue
            meta, body = _parse_frontmatter(text)
            name = (meta.get("name") or sub.name).strip()[:_MAX_TITLE_CHARS]
            desc = (meta.get("description") or "").strip()[:_MAX_SUMMARY_CHARS]
            excerpt = body[:3000].strip()
            if not excerpt and not desc:
                continue
            prompt_en = (
                f"Apply local skill `{name}` ({skill_file.name}):\n"
                + (f"{desc}\n\n" if desc else "")
                + excerpt
            )
            prompt_zh = (
                f"请按本地 Skill `{name}` 的规则推进：\n"
                + (f"{desc}\n\n" if desc else "")
                + excerpt
            )
            seen_slugs.add(slug)
            items.append(
                {
                    "id": f"skill:{slug}",
                    "slug": slug,
                    "source": "skill",
                    "scope": scope_label,
                    "editable": False,
                    "path": str(skill_file),
                    "title": {"en": name, "zh-CN": name},
                    "summary": {"en": desc, "zh-CN": desc},
                    "prompt": {"en": prompt_en[:_MAX_PROMPT_CHARS], "zh-CN": prompt_zh[:_MAX_PROMPT_CHARS]},
                }
            )
    return items


def list_playbooks_payload(
    *,
    home_dir: Optional[os.PathLike[str] | str] = None,
    repo_path: Optional[os.PathLike[str] | str] = None,
) -> Dict[str, Any]:
    pdir = playbooks_dir(home_dir)
    custom = _load_custom_playbooks(pdir)
    skills = _discover_local_skill_playbooks(home_dir, repo_path)
    return {
        "ok": True,
        "playbooksDir": str(pdir),
        "playbooks": [*BUILTIN_PLAYBOOKS, *custom, *skills],
    }


def _quote_yaml_scalar(value: str) -> str:
    clean = " ".join(str(value or "").splitlines()).strip()
    escaped = clean.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def save_custom_playbook(
    raw_slug: str,
    *,
    title: str,
    summary: str = "",
    prompt: str,
    home_dir: Optional[os.PathLike[str] | str] = None,
) -> Dict[str, Any]:
    slug = normalize_custom_slug(raw_slug)
    clean_title = " ".join(str(title or "").split()).strip()
    if not clean_title or len(clean_title) > _MAX_TITLE_CHARS:
        raise LedgerError("ERR_INVALID_PLAYBOOK", "Playbook title is required (1-120 chars).")
    clean_summary = " ".join(str(summary or "").split()).strip()[:_MAX_SUMMARY_CHARS]
    clean_prompt = str(prompt or "").strip()
    if not clean_prompt or len(clean_prompt) > _MAX_PROMPT_CHARS:
        raise LedgerError("ERR_INVALID_PLAYBOOK", "Playbook instructions are required (1-12000 chars).")

    pdir = playbooks_dir(home_dir)
    pdir.mkdir(parents=True, exist_ok=True)
    target = pdir / f"{slug}.md"
    if target.is_symlink():
        raise LedgerError("ERR_INVALID_PLAYBOOK", "Refusing to overwrite symlinked playbook file.")
    root_real = os.path.realpath(str(pdir))
    target_real = os.path.realpath(str(target))
    if os.path.dirname(target_real) != root_real:
        raise LedgerError("ERR_INVALID_PLAYBOOK", "Invalid playbook path.")

    doc = (
        "---\n"
        f"title: {_quote_yaml_scalar(clean_title)}\n"
        f"summary: {_quote_yaml_scalar(clean_summary)}\n"
        "---\n\n"
        f"{clean_prompt}\n"
    )
    fd, tmp_name = tempfile.mkstemp(prefix=".playbook-", suffix=".tmp", dir=str(pdir))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(doc)
        os.replace(tmp_name, str(target))
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError as unlink_err:
            import sys

            sys.stderr.write(f"[playbooks] cleanup failed for {tmp_name}: {unlink_err}\n")
        raise

    return {
        "id": f"custom:{slug}",
        "slug": slug,
        "source": "custom",
        "editable": True,
        "path": str(target),
        "title": {"en": clean_title, "zh-CN": clean_title},
        "summary": {"en": clean_summary, "zh-CN": clean_summary},
        "prompt": {"en": clean_prompt, "zh-CN": clean_prompt},
    }


def delete_custom_playbook(
    raw_slug: str,
    *,
    home_dir: Optional[os.PathLike[str] | str] = None,
) -> bool:
    slug = normalize_custom_slug(raw_slug)
    pdir = playbooks_dir(home_dir)
    if not pdir.is_dir():
        return False
    target = pdir / f"{slug}.md"
    if target.is_symlink() or not target.is_file():
        return False
    if os.path.dirname(os.path.realpath(str(target))) != os.path.realpath(str(pdir)):
        raise LedgerError("ERR_INVALID_PLAYBOOK", "Invalid playbook path.")
    target.unlink()
    return True
