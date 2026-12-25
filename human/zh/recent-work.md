# 近期工作

在 Mac 上双击仓库里的 `Backread.command`，保持启动窗口打开。Chrome 会打开本机服务。进入「概览 → 近期工作」，点上方的项目名可以直达该段，地址中的章节标记可收藏。

先读当前结论和仍未确认的部分。交付和接入可以并列，先后变化可以按时间看，简单进展用文字。点有下划线的短句或带箭头的变化，直接进入完整会话的对应轮次。可向前后翻页，返回时回到原句。「按时间读」把本组切换到时间顺序。点会话数可展开每个会话涉及的轮次。一件事可以跨会话，一个会话也可以涉及多件事。原文有变化时会显示提示，系统不会用另一个同序号的轮次替代。

「活动记录」保留原有的工具调用和事项视图。整理结果独立保存，不修改正式事项、关注标记或会话归档。回应中的交付声明仅能证明有人这样报告过。收件、验收和合入各自需要证据。

## 在本机使用

先在源码目录执行一次 `npm --prefix web ci`。完整应用可用 `./Backread.command` 启动。只需要离线副本时，执行下面的命令。离线副本可以在变化下展开过滤后的原文节选，完整会话和配置需要本机服务。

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

## 为同一份事实安排阅读顺序

可在整理文件旁单独保存 `recent-work.a2ui.json`。文件只读，建议权限为 `0600`。顶层 `revision` 为已安装 `recent-work.json` 原始字节的 SHA-256 十六进制值，`messages` 是 A2UI 1.0 的 `updateComponents` 消息数组。每件工作最多一条消息，`surfaceId` 等于工作 ID。打开、刷新、切换语言均无模型调用。更新事实后要重新编排，过期或不合规的结构自动退回文字。

- 从 `root` 开始组合 `Stack`、`Compare`、`Steps`、`Timeline`、`Fold` 和 `Fact`。每个事实只放一次。`/now` 与 `/boundary` 始终可见。`/event0` 等按事件最后一条引用时间排序。
- 事实的 `text` 只能绑定路径，如 `{"@path":"/now"}`。短句标注 `marks` 在两种语言中分别指定 Unicode 码点区间 `[start,end)` 及该工作内的 `event`、`source` 下标，均从零开始。引用按时间排序。索引只允许指向该工作已有的原文。模型不提供链接、动作或新事实。
- 作者需要核读每处标注的语义。程序只能验证范围、结构、版本和原文一致性。组件和校验规则见 `web/src/utils/readingLayout.ts` 和 `web/src/components/ReadingSurface.tsx`。
