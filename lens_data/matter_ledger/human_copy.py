"""Zero-import deterministic write-time validator for plain-language Matter & Progress slots.

Enforces physical separation between human-facing slots (title, summary, next_action,
progress headline/detail) and machine evidence slots (sources_json, repos_json, raw_ref,
resume_point) while keeping CLI cold-start well under the 50ms budget.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from typing import List, Optional, Sequence, Tuple

SLOT_LIMITS = {
    "title": 36.0,
    "label": 20.0,
    "source": 36.0,
    "wait": 38.0,
    "next_action": 38.0,
    "summary": 55.0,
    "done_when": 55.0,
    "trace_headline": 26.0,
    "trace_detail": 60.0,
    "trace_single": 48.0,
}

BANNED_JARGON: Tuple[str, ...] = (
    "闭环",
    "赋能",
    "抓手",
    "拉通",
    "矩阵",
    "门禁",
    "台账",
    "单一真值",
    "最快路径",
    "铁律",
    "收口",
    "销账",
    "自收敛",
    "颗粒度",
    "组合拳",
    "底层逻辑",
    "对齐口径",
    "拍板",
    "打法",
    "落地抓手",
    "协同推进",
    "卡点",
    "真源",
    "闭环管理",
    "持续跟进",
    "继续跟进",
    "继续推进",
    "进一步推进",
    "持续优化",
    "深度赋能",
    "一键拉通",
    "抓大放小",
    "降本增效",
    "痛点赋能",
    "无缝衔接",
    "极致体验",
    "leverage synergies",
    "close the loop",
    "circle back",
    "move the needle",
    "deep dive",
    "touch base",
)

BRANCH_PREFIX_TOKENS: Tuple[str, ...] = (
    "feature_",
    "feature/",
    "dev/",
    "build/",
    "docs/",
    "wip/",
    "test/",
    "perf/",
    "bugfix/",
    "origin/",
    "refs/",
    "feat/",
    "fix/",
    "chore/",
    "integrate/",
    "cherry-pick/",
    "hotfix/",
    "refactor/",
    "release/",
    "m1/feature_",
    "m1/develop",
    "feature_develop_",
    "chore_",
)

PATH_OR_URI_TOKENS: Tuple[str, ...] = (
    "/Users/",
    "/home/",
    "/var/dev/",
    "/var/log/",
    "/private/var/",
    "/opt/",
    "~/",
    "./",
    "../",
    "://",
    "/tmp/",
    "/etc/",
    "/dev/",
    "/usr/",
    "/var/",
    "/src/",
    "git worktree",
    "git checkout",
    "git merge",
    "session://",
    "conversation://",
    "file://",
)

_CODE_FILE_SUFFIXES: Tuple[str, ...] = (
    ".md",
    ".js",
    ".json",
    ".jsx",
    ".css",
    ".log",
    ".txt",
    ".db",
    ".sql",
    ".rs",
    ".go",
    ".java",
    ".so",
    ".patch",
    ".cpp",
    ".hpp",
    ".cc",
    ".cxx",
    ".py",
    ".tsx",
    ".ts",
    ".jsonl",
    ".sqlite",
    ".toml",
    ".yaml",
    ".yml",
    ".sh",
)

_HEX_CHARS = frozenset("0123456789abcdefABCDEF")
_HEX_LETTERS = frozenset("abcdefABCDEF")
_TOKEN_KEEP_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")


def visual_char_units(text: str) -> float:
    """Count CJK/full-width characters as 1.0 unit and ASCII characters as 0.5 unit."""
    total = 0.0
    for ch in text:
        total += 0.5 if ord(ch) < 128 else 1.0
    return total


def split_trace_headline_detail(summary: str) -> Tuple[str, str]:
    """Split a two-layer trace summary (`headline：detail` or `headline: detail`)."""
    cleaned = " ".join((summary or "").split()).strip()
    if not cleaned:
        return "", ""
    for sep in ("：", ": "):
        idx = cleaned.find(sep)
        if 2 <= idx <= 44 and (idx + len(sep)) < len(cleaned):
            return cleaned[:idx].strip(), cleaned[idx + len(sep) :].strip()
    return cleaned, ""


def _iter_word_tokens(text: str) -> List[str]:
    out: List[str] = []
    buf: List[str] = []
    for ch in text:
        if ch in _TOKEN_KEEP_CHARS:
            buf.append(ch)
        elif buf:
            out.append("".join(buf))
            buf = []
    if buf:
        out.append("".join(buf))
    return out


def _find_git_sha_token(text: str) -> Optional[str]:
    for tok in _iter_word_tokens(text):
        n = len(tok)
        if 7 <= n <= 64 and all(c in _HEX_CHARS for c in tok):
            if any(c in _HEX_LETTERS for c in tok):
                return tok
    return None


def _find_code_path_token(text: str) -> Optional[str]:
    low = text.lower()
    for p_tok in PATH_OR_URI_TOKENS:
        if p_tok.lower() in low:
            return p_tok
    # Boundaries include CJK punctuation and prose abutting a filename.
    for token in "".join(
        ch if ch.isascii() and (ch.isalnum() or ch in "_-./\\") else " " for ch in text
    ).split():
        if token.lower().rstrip(".").endswith(_CODE_FILE_SUFFIXES) or token.count("/") >= 2 or "\\" in token:
            return token
    for chunk in text.replace("（", " ").replace("）", " ").replace("(", " ").replace(")", " ").split():
        cleaned = chunk.strip("`'\",.;:，。；：[]")
        low_c = cleaned.lower()
        if "/" in cleaned and not low_c.startswith(("http://", "https://")):
            segs = [s for s in cleaned.split("/") if s]
            if len(segs) >= 3 and all(ord(c) < 128 for c in cleaned):
                return cleaned
        for ext in _CODE_FILE_SUFFIXES:
            if low_c.endswith(ext) and len(low_c) > len(ext):
                return cleaned
    return None


def check_human_copy_violations(
    text: Optional[str],
    *,
    slot: str,
    strict_length: bool = True,
) -> Sequence[str]:
    """Return human-readable drift violation reasons (empty if clean)."""
    if text is None:
        return ()
    cleaned = " ".join(str(text).split()).strip()
    if not cleaned:
        return ()

    reasons: List[str] = []

    if "——" in cleaned or "—" in cleaned:
        reasons.append("remove em-dash ('——'/'—'); use a comma, colon, or period")

    for word in BANNED_JARGON:
        if word in cleaned.lower():
            reasons.append(f"replace corporate jargon {word!r} with plain everyday phrasing")
            break

    low = cleaned.lower()
    for br in BRANCH_PREFIX_TOKENS:
        if br in low:
            reasons.append(f"move git branch identifier ({br}...) into sources or --ref")
            break

    bad_path = _find_code_path_token(cleaned)
    if bad_path is not None:
        reasons.append(f"move file path or URI ({bad_path!r}) into sources, resume_point, or --ref")

    bad_sha = _find_git_sha_token(cleaned)
    if bad_sha is not None:
        reasons.append(f"move git commit hash ({bad_sha}) into sources or --ref")

    if any(
        token.upper() in {"EAFNOSUPPORT", "EACCES", "ENOSPC", "AF_UNIX", "SIGSEGV", "ENOENT", "SIGTERM"}
        for token in _iter_word_tokens(cleaned)
    ):
        reasons.append("explain the effect and move the error code to evidence")
    if slot == "next_action" and not actionable(cleaned):
        reasons.append("start with an action and name its object")
    if any(mark in cleaned for mark in ("`", " | ", "->", "=>", "## ", "\\", "MR!", "{{", "}}")):
        reasons.append("move technical details to evidence")
    if any(token.startswith(("MR", "PR")) and token[2:].isdigit() for token in _iter_word_tokens(cleaned)):
        reasons.append("move review numbers to evidence")
    if strict_length:
        if slot == "trace":
            head, detail = split_trace_headline_detail(cleaned)
            if detail:
                h_units = visual_char_units(head)
                d_units = visual_char_units(detail)
                if h_units > SLOT_LIMITS["trace_headline"]:
                    reasons.append(
                        f"trace headline exceeds {int(SLOT_LIMITS['trace_headline'])}-char cap ({h_units:.0f})"
                    )
                if d_units > SLOT_LIMITS["trace_detail"]:
                    reasons.append(
                        f"trace detail exceeds {int(SLOT_LIMITS['trace_detail'])}-char cap ({d_units:.0f})"
                    )
            else:
                s_units = visual_char_units(cleaned)
                if s_units > SLOT_LIMITS["trace_single"]:
                    reasons.append(
                        f"single-line trace exceeds {int(SLOT_LIMITS['trace_single'])}-char cap ({s_units:.0f}); "
                        "split as '结论标题：一句补充原因'"
                    )
        else:
            limit = SLOT_LIMITS.get(slot, 55.0)
            units = visual_char_units(cleaned)
            if units > limit:
                reasons.append(f"{slot} exceeds {int(limit)}-char cap ({units:.0f})")

    return reasons


# A next step must name an operation and its object. Extend this vocabulary with
# examples in the contract tests rather than accepting arbitrary status text.
_ACTIONS_ZH = tuple(
    (
        "确认 核对 核实 检查 验证 测试 复测 对比 比较 选择 决定 询问 联系 回复 告知 约定 安排 预约 "
        "请 让 找 问 发给 发送 提交 保存 暂存 下载 上传 导出 导入 打开 查看 阅读 读完 写下 写出 "
        "填写 补充 补齐 更新 修改 改用 修复 修正 设置 配置 记录 整理 汇总 列出 标出 标记 删除 清理 "
        "合并 合入 运行 重跑 执行 启动 重启 连接 连上 断开 测量 实测 复现 排查 评估 审核 审阅 审查 "
        "回看 复查 复核 预览 取消 关闭 恢复 更换 对照 选 选定 选出 确定 申请 比对 核算 计算 试用 "
        "完成 准备 约 把 将 拿 用 在 看 试 验收 拆分 设计 绘制 筛选 讨论 追问 答完 回答 调整 "
        "查明 查找 收集 统计 备份 购买 取回 重试 分享 发布 邀请 添加 创建 重新 测一下"
    ).split()
)
_ACTIONS_EN = frozenset(
    (
        "check confirm verify review compare choose decide ask contact reply send submit save approve reject "
        "read open close update change fix test retest retry run measure reproduce inspect connect reconnect "
        "schedule book draft write list add remove prepare finish collect export import share publish upload "
        "download merge start restart set select request find call meet follow resolve validate investigate "
        "replace enable disable cancel revisit record discuss try answer evaluate install build "
        "pick obtain edit complete track take look sign tell notify attach plan design split "
        "move create clean restore narrow repeat arrange assess rerun replay copy deploy "
        "reset launch print refine rename explain recheck audit clarify collect reserve buy bring report"
    ).split()
)


def actionable(text: str) -> bool:
    if text.startswith(("先", "请先")):
        text = text.removeprefix("请先").removeprefix("先").lstrip()
    if text.startswith(
        ("在等", "在进行", "在处理", "在跟进", "在推进", "在排查", "在测试", "请稍候", "已完成")
    ):
        return False
    first, _, rest = text.lower().partition(" ")
    if first in _ACTIONS_EN:
        return any(c.isalnum() for c in rest)
    return any(text.startswith(v) and any(c.isalnum() for c in text[len(v) :]) for v in _ACTIONS_ZH)
