# 近期工作

打开「概览 → 近期工作」，选择一组工作，先看每件事的进展和还没确认的部分。「查看经过」按时间排列变化，点会话数可以按会话找相关轮次。同一件事可以跨会话，一个会话也可以涉及多件事。每条引用显示当轮的提问和最终回复节选。归档中有匹配原文时，主应用还可以跳到对应轮次。

「活动记录」保留原有的工具调用和事项视图。整理结果独立保存，不修改正式事项、关注标记或会话归档。回应中的交付声明仅能证明有人这样报告过。收件、验收和合入各自需要证据。

## 在本机使用

在源码目录先执行一次 `npm --prefix web ci`。已有依赖时可直接运行以下命令。

```sh
./scripts/backread recent
./scripts/backread recent --export "$HOME/Backread.html"
open -a "Google Chrome" "$HOME/Backread.html"
```

没有整理结果时，页面列出最近七个本地日历日内可读的会话。主应用的「重新读取」会重新核对引用，并单列最近七天内整理后的对话。对话归属只描述过去的关联。刷新不会重新推断结论。导出的 HTML 是固定快照，更新同名文件需显式加 `--replace`。

## 更新整理结果

1. 在仓库外运行 `./scripts/backread recent --prepare "$HOME/Backread-sources.json"`。命令只生成本地材料。检查 `diagnostics`，再按时间阅读 `candidates` 的提问和回复。过滤会漏掉内容，也可能保留隐私，请留在本机。
2. 在独立的 JSON 文件里整理双语概览。复制材料的 `version`、`start`、`end`。顶层 `refs` 只保留实际引用的编号，每个编号的值原样复制对应候选的 `ref`。不复制节选。其余字段如下表。
3. 执行 `./scripts/backread recent --plan "$HOME/Backread-plan.json"`。已有结果需加 `--replace`，上版会保留在同目录的 `recent-work.previous.json`。默认保存到 `~/.local/share/agent-lens/recent-work.json`，遵循 `XDG_DATA_HOME`。

| 层级 | 必填字段 |
| --- | --- |
| `projects[]` | 稳定的 `id`、`title`、一扫就懂的 `summary` 和 `items` |
| `items[]` | 稳定的 `id`、`title`、证据支持的 `now`、未确认的 `boundary` 和 `events` |
| `events[]` | 变化的 `text` 和至少一个引用编号组成的 `refs` 数组 |

所有文案都是含 `zh-CN` 和 `en` 两个键的对象。交付目标相同的变化可跨会话合并。只有项目名或时间相近时，保留为独立工作。会话、轮次、时间或内容不匹配时不接受旧引用。程序能检查来源是否一致，判断是否忠实仍需核读。可以运行 `python3 -B scripts/check_recent_work.py --mock-only` 查看临时数据上的完整流程。

采集、浏览和导出都不调用模型或联网。材料和快照含有私人内容，文件权限为 `0600`。请勿提交到 Git 或对外分享。
