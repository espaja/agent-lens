---
name: matter-sync
description: Import local Agent Lens conversations, enforce Turn-1 origin & coalescing gates, and create or update bilingual matters with verified evidence.
---

# Matter sync

Use this skill when importing, creating, updating, or auditing matters. Keep native agent data read-only. Work on the local ledger only. Never send messages, change external records, or submit a form as part of a sync.

## Hard Granularity & Anti-Drift Gates (Enforced in Code)

`./scripts/lens write-card` enforces three structural rules at write time — do not work around them:

1. **Turn-1 Origin Anchor (`ERR_TAIL_SLICE_UNGROUNDED`)**: Never slice the tail error or delivery step of a multi-turn conversation (e.g., Turn 22 "send zip file failed") into a standalone matter. Always read Turn 1 first. When creating a new matter from turn $\ge 4$ of a conversation with $\ge 5$ turns, you MUST include `"originRef": "session://<id>#turn=1"` so the title and brief capture the original inquiry and verified findings, while the tail delivery step goes into `nextAction`.
2. **Same-Session Coalescing & Subagent Gate (`ERR_SAME_SESSION_OPEN`, `ERR_SUBAGENT_ORIGIN`)**: Background `system=1` subagent/heartbeat logs cannot anchor a new matter. If a conversation is already linked to an open matter `m-xxxx`, update `code: "m-xxxx"` instead of creating a duplicate card (pass `splitFrom: "m-xxxx"` only when an explicit long-term side-track diverges with its own finish condition).
3. **Micro-Errands vs. Genuine Blockers**: A `< 5 min` one-shot handoff (sending a file in chat, clicking submit, restarting an app) is a `nextAction` on its parent matter, never an independent matter and never a permanent `blocker` unless a genuine decision or missing prerequisite stops work today. Web or real-life discussions without a local coding transcript use `extchat://<source>/<topic>` or an `https://` URL as `rawRef`.

## Review & Critic Pass Before Writing

1. Run `./scripts/lens sync-sessions --dry-run` to inventory sources, then `./scripts/lens sync-sessions` to refresh changed conversations.
2. Check existing open matters via `./scripts/lens matters --all --json` before drafting any card.
3. Run a **read-only Critic check** against `[Turn 1 prompt, intermediate conclusions/ruled-out paths, final turn state, existing same-project matters]`:
   - If the session resolves or advances an existing project matter, pass `"code": "m-xxxx"`.
   - Confirm 14-day standalone value: two weeks later, a reader must see *why* the work started and *what technical or practical conclusion was reached*, not just a courier errand.

## Publish a Reviewed Card

Pipe one JSON object per card to `./scripts/lens write-card --dry-run`, then `./scripts/lens write-card`.

```json
{
  "seedText": {"en": "Verify recorder compatibility for schema changes", "zh-CN": "核对录制模块对消息结构变更的兼容性"},
  "brief": {"en": "Optional field edits need no parser change; built the regression bundle.", "zh-CN": "可选字段改动无需改解析器，已编出回归测试包。"},
  "nextAction": {"en": "Share the test bundle in team chat if still missing", "zh-CN": "核对联调群是否已收到测试包，缺少时补发"},
  "doneWhen": {"en": "The team can download and run the test bundle.", "zh-CN": "联调群能下载并运行对应版本的测试包。"},
  "category": {"en": "Work", "zh-CN": "工作"},
  "projectGroup": {"en": "recorder", "zh-CN": "recorder"},
  "kind": "progress",
  "summary": {"en": "Built and verified the regression test bundle", "zh-CN": "编出并通过回归检查的测试包"},
  "originRef": "session://codex:example#turn=1",
  "rawRef": "session://codex:example#turn=2"
}
```

- Treat `lens_data/matter_ledger/human_copy.py` as the authority for field limits and plain-language rules. Keep identical numbers in both languages and never disable validation or write directly to SQLite.
