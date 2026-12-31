# 数据从哪里来

[English](../architecture.md) · [首页](../../README.zh-CN.md)

| 页面 | 读取代码 | 何时更新 |
| --- | --- | --- |
| 工作台 · 提问（`/`） | `AskWorkspace.tsx`、`WorkbenchActions.tsx`、`question.ts`、`session_answers.py` | 打开时预览近期项目、会话动态和用量，提问后按需读取答案 |
| 工作台 · 工作回顾（`/?view=recent`） | `reading_context.py`、`recent_work.py` | 打开或手动刷新时读取 |
| 工作台 · 运行动态（`/?view=activity`） | `activity.py`、`attention.py` 和事项列表 | 页面可见时每 15 秒更新，也可手动刷新 |
| 菜单栏请求 | `attention.py`、`live_inbox.py`、`intervention.py` | 空闲时每 15 秒核对一次，有请求时每 5 秒一次，打开菜单、唤醒或手动刷新时也会核对 |
| 观察器健康诊断 | `observer_health.py`、`observer_config.py`、`live_inbox.py`、`intervention.py` | 仅在活动记录中展开或打开「配置 → 观察器」时读取，页面可见时每 15 秒更新，返回页面或手动刷新时重新核对 |
| 工作台 · 用量统计（`/?view=usage`） | `usage_stats.py` | 打开或手动刷新时读取（增量本地缓存） |
| 会话复盘（`/sessions`） | `session_archive.py`、`session_review.py`、`turn_recaps.py`、`session_answers.py` | 打开会话时读取已有概括和用量，按阅读位置补充概括，单独加载运行记录 |
| 对话搜索（`/sessions`） | `session_archive.py` | 点击同步后导入有变化的本地记录 |
| 诊断（`/sessions`） | `session_store.py`、`external_sessions.py` | 打开或刷新时读取，有会话报告运行中时每 3 秒轮询 |
| 事项（`/matters`） | `matter_ledger/http_api.py`、`goals/` | 记录修改、会话关联、可选目标契约与被动副作用证据 |
| 项目与改动（`/guide`） | `project_inspection.py`、`decision_recall.py` | 按需读取绑定项目的记录和 Git 状态，展开时才读取源码片段 |
| 运行实况（`/guide?view=runtime`） | `runtime_map.py`、`observability.py`、`server.py` | 页面可见时约每 3 秒读取当前服务进程的内存快照与不缓存的可观测性摘要 |
| 学习计划（`/matters?view=learning`） | `matter_ledger/learning.py` | 打开计划或保存练习后更新。仅在请求核对时读取该事项的作答历史 |
| 配置（`/manage`） | `config_scanner.py`、`audit.py`、`skill_manager.py` | 先显示清单，再补充使用情况 |

在首页或其他页面提问时，浏览器只选择预设的只读操作。会话回答从 `GET /api/answers/session` 读取单个 ID。Codex 明细和诊断使用同一套回执统计，逐条展示最多 6,000 条。汇总仍按解析到的全部记录计算。其他来源可用的细节较少。核对原文时需同时匹配会话、轮次、提问和可用的时间戳。页面不会发送原始提问给外部服务。

会话阅读页、运行详情和首页的整场回答共用一份运行概况。Codex 按用户输入分段，累计用时只加有记录的轮次，未结束的轮次计至最后一条已读记录。Claude 和 Pi 按每次输入到该轮最后一条回复或工具结果计时。Antigravity 沿用活跃用时。起止跨度另列，包含轮间等待。缺失边界时不使用文件修改时间补齐。复用短时详情缓存前会校验 Codex、Claude 或 Pi 的会话文件。即使索引没变，向日志追加事件也会更新统计。

复盘从 `GET /api/conversations?view=review` 读取已有概括、时间戳和核对运行记录所需的提问前缀，这一步不调用模型。点开轮次后通过 `view=turn` 读取原文。用量只读取已有索引里 Agent 和会话都匹配的记录。图表按浏览器本地时间分段，缺少单价的用量单列。

滚动时，页面通过同源 `POST /api/conversations/recap` 请求附近缺少的概括，只提交会话 ID、轮次、版本和可选时段。服务端重新读取脱敏记录，先提炼需求，再让模型读取本轮回复。简短追问可以参考上一轮，回应只取所选时段内的记录，长回复会选取相关片段。概括可能有误，也不能作为工具执行成功的依据。

macOS 上的可选进程使用已有的 `~/.local/share/agent-lens-models/Qwen3.5-9B-4bit`，从 `model/` 读取权重，通过装有 MLX LM 的 `runtime/bin/python` 推理。进程禁止联网，空闲八秒后释放模型。应用不会自动下载模型。概括和版本信息单独保存在归档旁的私有文件 `turn-recaps-v1.sqlite` 中。本轮或前一轮记录变化后，页面会隐藏旧概括。对持续收到回复的长对话，服务端会从更新后的整轮回复中重新选取材料。只有提问、相关上下文和模型输入都一致，且原有回答再次通过校验，才会复用整轮概括。按日期筛选时单独计算。模型不可用时仍可查看已有概括和对话原文。

打开单个会话时，`/api/answers/session?view=review` 最多读取 512 MiB 的 Codex 日志，返回最多 30,000 条逐次事件。复盘标记缺失记录，合并同名文件。技能说明来自本地资料，只解释用途，不能证明技能已执行。系统按项目或标题匹配进行中事项，确认后才写入关联。

运行日志同时统计明确的上下文压缩事件。Codex 检查点与对应的完成通知只计一次。Antigravity 只统计明确写明压缩后恢复的已完成检查点。Claude 和 Pi 分别按压缩边界和压缩事件计数。复盘只读取次数和时间，不展示检查点正文。页面按浏览器时区归入各时段，记录不完整时标注下限。

点开轮次中的压缩记录时，页面通过本机同源接口 `GET /api/conversations/compactions?id=…&turn=…` 读取详情。服务端在同一次有上限的读取中核对原生日志与可见对话。结果包含计数、比对状态、原文差异位置及可验证的轮次引用。为支持关键词搜索，可从已脱敏的对话补全长提问，每次最多补充约一百万字符。接口不返回检查点正文、工具输出或内部消息 ID。Codex 区分压缩后替换的历史和本地另存的记录。压缩请求输入须匹配响应 ID，压后仅含总量的上下文读数与同轮下次模型输入分别列出。Antigravity 逐条核对摘要中列出的完整用户请求。助手副本只关联压缩前完整、唯一匹配的可见回复，打开时再次检查原文版本。未匹配到原文也无法判断加密摘要中是否保留了相关信息。

复盘使用 `records=summary`。超过 512 条回执时，先读取逐轮统计、文件变更和各轮版本。查看调用时只取选中轮次，再核对提问和回执版本。多个窗口同时读取同一版日志时只解析一次。对于持续追加的 Codex 普通日志，服务端最多在内存中保留一份解析状态，45 秒后释放。继续解析前会在同一个已打开的文件中校验此前的全部字节。遇到改写、文件替换、读取不完整或无法安全续读时，重新完整读取。解析状态不会写入磁盘。

用量页只有在日期范围固定、筛选条件和价格一致、SQLite 数据库及其预写日志均未变化时，才会跨页复用统计。滚动的近 24 小时范围会重新计算。历史统计和请求明细从同一次数据库快照读取，活跃会话与配额独立刷新。

搜索、引用和提醒仍定位到原文。资源名称去重，读取、上下文、脚本请求和调用分别计数。同一条 MCP 调用可能同时归属插件。不能把封装内动作和外层调用相加。

Antigravity 的多个客户端可能记录了同一会话。按可信的会话时间取最新一条，同一时刻的停止或空闲状态优先。会话历史保留来源上次报告的状态，缺少可靠时间时标为未核实。菜单栏和用量页只把五分钟内的原生运行或后台信号计入活跃。更新的提问或工具活动可在 90 秒内单独佐证运行。轮询时间和文件修改时间不能代替会话活动时间。

本地服务入口是 `lens_data/server.py`。前端 `web/src/components/` 下的 React 组件读取结构化数据。工具输出不会作为界面代码执行。

菜单栏通过 `/api/attention` 读取不缓存的精简列表，按来源和会话核对待入库、入库中和已入库的事件，不移动文件，也不主动消费队列。手动导入时，除最近 2,000 条事件外，还会保留更早的未结束请求及关联通知。新增提醒必须能定位到可读、非自动化的原生会话和明确的用户轮次。为核对原始工具调用或后续结果，候选请求的检查范围可以超出活动记录的扫描窗口。

`view=menu` 不返回请求说明。有命令风险提示时，只有对应的主要实时请求会收到风险级别、解析状态和截断标记，菜单栏不接收命令正文或解析片段。风险提示会影响「待核实」的预览顺序。只有核实为正在等待的请求才计入提醒角标的会话数。打开请求前会重新核对请求标识、会话和原轮次。

请求等待满 6 秒后才可能计入角标。满 3 分钟后，条目转为灰色「待核实」，原链接仍然有效。若另有活动表明等待状态已不确定，条目会提前转灰。收到匹配的工具结果、处理决定、轮次或会话结束信号后，再移除请求。仅从日志发现的提问不计入角标，3 分钟后不再展示。

注意力队列、菜单栏链接、已忽略请求和观察器诊断共用同一套原始日志核对规则。Codex 的工具结果必须对应原轮次和原调用，带原轮次编号的完成或中止记录也能确认该轮已结束。Claude Code 要求同一会话中有匹配的工具调用与结果，Pi 要求明确对应这次输入请求的结束记录。工具失败可以结束权限等待，独立的失败记录仍会保留。工具启动、回复正文、同名工具或无法唯一对应的结果都只会让请求转为待核实。原轮次无法定位时，网页保留灰色记录，不提供可能指错轮次的链接。

服务先核对请求，再过滤隐藏项。多个请求共用调用编号且时间重叠时，单凭调用编号无法同时清除它们。若所有编号都相同，必须确认上次调用已结束、新请求前又发起了独立调用，才会将它视为新请求。核对不会补写观察器事件。提醒可在下次刷新时撤下，诊断仍会等待观察器回调。

网页通过 `GET /api/attention?view=cleared` 展示最近 24 小时按日志自动清理的提醒，从首次匹配且尚未经用户恢复的结束记录算起。等待不足 6 秒、观察器已确认结束或已彻底移除的请求不进入列表。菜单栏不接收历史记录。本机服务在启动时、每隔 15 秒和最近一条记录到期时核对。发现新的清理依据可提前唤醒后台核对。没有打开网页或菜单时，服务也会独立核实并保存记录。

`clearance_history.py` 仅在 `live_inbox/request-anchors.json` 中保存带来源的会话标识、请求标识、原轮次、发起和清理时间、原因代码及用于核对的摘要。若标识复用，另存已核实的后续调用标识摘要。文件仅限当前用户读写，采用原子替换。文件不包含对话正文、标题、命令、输出、工具名或工作区路径。显示名称只从当下能核验的原会话读取。读取列表不会移动观察记录或更改原会话。每次读取都会排除过期记录，后台负责移除，停机期间过期的记录会在下次启动时清理。

历史链接携带清理依据的摘要。原请求标识绑定发起事件、会话、发起时间、轮次、当时的用户消息和消息时间。日志改写不会改变已核实的请求身份。若无法核实原轮次，阅读页只展示保存的清理依据，仍允许恢复提醒，不会改开相邻轮次或归档副本。原记录重新通过核对后可再次定位。普通提醒链接不能打开历史记录。

「恢复为待核实」通过原有的本机显示设置接口发送 `action=recover`，沿用同源检查。服务取得写入锁后重新核对单次请求和当前证据，拒绝过期或已变化的操作。偏好文件只增加这次请求及已核对证据的摘要，不另存历史列表、会话正文或命令。恢复后始终显示「待核实」。超过 24 小时后，手动恢复的提醒只保留管理该请求所需的标识信息及用户已复核的证据摘要，清理时间和原因会过期。新的对应结束记录可以再次撤下提醒，观察器确认结束后清理恢复标记。「彻底移除」始终优先。

「忽略本次」只改变本机提醒的显示。服务会先核对请求标识、会话、轮次与当前状态，只允许忽略「待核实」的权限或输入请求。`live_inbox/ignored-requests.json` 仅保存单次请求的标识。服务先匹配请求及其结束事件，再过滤忽略项，最后选出该会话的主要提醒。撤销时重新核对当前证据。这些操作不会改动观察器事件、会话原文或 Agent 设置。

网页批量忽略和撤销共用本机 `POST /api/attention/ignore`。请求中列出每一条的 `id`、`sessionId` 和 `turn`，用布尔值 `ignored` 指定忽略或撤销。格式有误、标识重复或混入其他操作时整批拒绝。服务取得写入锁后，读取一次最新的注意力队列，逐条核对并跳过不再符合条件或无需更改的请求，一次保存所有变更。响应返回实际变更的标识和跳过的数量。撤销只核对这次变更的请求。单条操作沿用原格式。

网页单独统计已忽略的请求。展开时通过不缓存的 `/api/attention?view=ignored` 读取列表。恢复和快捷撤销使用同一个本机写入接口，重新核对请求标识、会话、轮次与未结束状态，保留原请求时间。本机服务每 15 秒核对一次，只有在观察器事件或原始会话中确认对应请求结束后，才清理本地忽略标识。证据缺失或读取失败无法证明请求已结束。读取列表不会改动忽略记录。

网页上的「彻底移除」只针对一条仍在「已忽略」中的提醒。服务重新核验请求身份，取得写入锁后再次确认该条仍处于忽略状态，再将其替换为由会话、起始事件标识和原始时间生成的摘要。首次移除时，服务会在同一文件中分开保存可恢复的忽略标识和永久移除标记。标记不含会话原文或命令。重启、事件迟到、会话原文变化或旧页面发出撤销操作，都不会使该提醒再次出现。自动清理不会删除永久移除标记，后续请求按各自的起始事件独立判断。

菜单栏在点击时再次核对。网页用最新证据核实请求标识、会话、可见轮次和原始消息。无法核实时，不会跳到其他轮次。阅读页可见时每 15 秒核对一次，转灰后仍继续核对。若请求离开列表，提醒转为历史说明。若提醒仍有效但原轮次已无法核实，阅读页会收起原文并说明原因。

## 观察器健康诊断

本机接口 `GET /api/observer/status?view=health` 不缓存结果，核对所有工作区。最近请求和最近匹配的结束信号来自保留的观察记录，可能属于不同轮次。找不到对应请求的工具结果不会更新结束时间。配置检查只核对标准钩子及其匹配条件，或 Pi 扩展的完整内容，无法证明钩子已获信任、执行或投递成功。

每个 Agent 最多核对最近 20 条未配对请求。前 6 秒不判断，已彻底移除和已忽略的提醒不会重新显示。只有当请求标识、Agent 和轮次都能与当前注意力队列中的可见请求匹配时，活动记录才会显示原轮次链接。诊断接口不返回会话原文、原生会话标识、命令或文件路径。

会话出现对应结果后，诊断再等 60 秒，给异步投递留出时间。命令开始执行、轮次中止或 Claude 的一般工具结果都属于「已有进展」。Claude 的标准配置没有为每个成功调用安装回调。Pi 的通用停止标记也无法确认某个特定输入框已关闭。没有新事件、进程消失、会话重启、切换轮次或工具同名，都不足以证明结束信号丢失。记录不完整时暂停给出检查建议。

只有当本机配置与预期匹配，且同一 Agent 在 24 小时内至少有两个不同会话出现明确的结束证据却没有配对信号时，才在面板内建议检查 Hooks。证据限于原轮次明确结束，或对应调用结束且有明确的成功标识。迟到的事件会在刷新时重新配对。诊断不写入偏好、不消费队列，也不改变菜单栏角标。

## 读取范围

项目视图使用下表明确写出的文件关联。一个文件可关联多个主题，改动总数只计一次。未关联文件按区域归类，仅在列表展示已跟踪的常规源码路径。关联可以提示要查什么，验证结果仍需实测。

运行实况统计当前服务进程在处理和已完成的 API 请求。最近 16 条已完成请求仅记录功能区域、时间、响应码和耗时，不保留请求正文或查询字符串。状态、健康检查与可观测性摘要轮询除外。切出视野后暂停轮询，读取失败后撤下旧值。

`observability.py` 为 API 响应附加 `X-Request-Id`、W3C `traceparent` 与 `Server-Timing` 响应头，在内存中维护有界分位数（`p50`/`p95`/`p99`）与慢/错链路追踪，并在 `${AGENT_LENS_HOME:-~/.agent-lens}/logs/` 下按大小轮转写入脱敏 JSONL 文件（`server.jsonl`、`traces.jsonl` 以及默认关闭的 `telemetry.jsonl`，目录 `0o700`，文件 `0o600`）。本地使用统计纯本地运行、默认关闭、强制白名单校验与限流；关闭或处于 `--mock-only` 模式时零磁盘写入。所有 `/api/observability/*` 接口均执行回环地址 + 严格同源/本地令牌校验、`Cache-Control: no-store`，并在持久化前及 2 MiB 上限的脱敏诊断导出包（`GET /api/observability/export`）中再次执行 O(N) 失败关闭脱敏。修改可观测性设置（`POST /api/observability/settings`）会先备份现有 `settings.json` 再原子替换，遇到损坏 JSON 时拒绝覆写。

Codex 常规诊断逐行核对解压后最多 64 MiB 的记录。打开单个会话复盘时，上限提高到 512 MiB。命令按启动时间归属，退出结果单列。外层调用和封装内已核实动作不可相加。轮询需要结构化回执或匹配的进程证据。对于列表已写明的简单循环，仅在每个唯一标签后都有按序输出且命令正常退出时计入脚本请求。页面会标出这部分。其他循环、分支、改写输出与日志缺口仍可能让次数偏低。同一个 MCP 调用也可归属某个插件。

概览中的「活动记录」（`/?view=activity`）读取最近最多 60 个 Codex、Claude Code、Pi 和 Antigravity 桌面或 CLI 会话。列表对每个 JSONL 文件只取末尾 512 KiB。「最近调用」展示最多 32 条事件。点有报错的会话时，会从同一段日志核对最多 128 次报错，包括调用条范围之外的报错。系统可读取所选会话最多 512 MiB 的对话记录定位轮次。页面只收到原因类型与执行结果，不接收命令参数或原始日志。只有同一命令重试，或针对同一文件修正读取方法，且退出码为 0，才标记重试成功。后台任务还需要核对任务编号。「最近问答」只在点击时读取所选对话，不写入归档。最后一次调用不能证明进程仍在运行。报错后收到回复也不能证明问题解决。诊断页可能覆盖更长的时间，并单独识别无害的探测命令。

同步还支持部分 Claude 桌面会话、CodeM 和 T3 Code。Trae CN 提供按日期保存的摘要。Codex 归档可读取压缩文件。不同页面能看到的会话可能有差异。浏览不会修改原生会话。

## 存储位置

- `${AGENT_LENS_HOME:-~/.agent-lens}/` 保存运行时状态，包括用量统计的增量缓存（`usage_cache_v1.sqlite`）、可选实时观测队列（`live_inbox/`）、目标契约观测数据库（`goals.db`）以及 `logs/` 下的轮转可观测性日志（`server.jsonl`、`traces.jsonl` 和默认关闭的 `telemetry.jsonl`，`--mock-only` 模式下不读不写）。可选价格覆盖配置位于 `~/.config/agent-lens/usage_pricing.json`。早期版本遗留在该目录下的 `ledger.db` 会保持原样，不再写入。
- 事项库、对话归档、受管目标契约与历史回放默认放在 `${XDG_DATA_HOME:-~/.local/share}/agent-lens/` 下，分别对应 `ledger.db`、`conversations.db`、`goals/<matter_code>.md` 和 `blind/`。事项策略可以覆盖事项库路径。
- 关联轮次来自明确记录的引用。回放引用只说明该次运行使用了某条来源，不会更新正式事项。网页对话笔记只在本地保存填写的内容和可选链接。

## 目标契约与被动副作用

每个事项最多绑定 1 个当前目标契约（`0..1`）：既可在 `${XDG_DATA_HOME:-~/.local/share}/agent-lens/goals/<matter_code>.md` 创建受管 Markdown，也可只读绑定允许仓库内已有的 `.md` 文件。绑定权限、仓库范围、软预算阈值与契约修订记录保存在 `${AGENT_LENS_HOME:-~/.agent-lens}/goals.db`；Markdown 仅表达意图，绝不授予本机命令执行权限。

Backread 以完全只读的方式从外部 Agent 观测四维副作用证据，不主动拉起任务，也绝不执行 `verify_cmd`：

- **Git 与原生工作树**：通过 `git worktree list --porcelain -z` 对照绑定基线快照，明确区分工作树差异与会话记录的编辑文件。
- **会话与异常**：区分已确认、已关联（`[goal:<code>]` 或工作树）、接触观测与弱信号候选会话；事项标记完成后自动停止扩大归因窗口并保留历史证据。
- **用量与成本**：按 `(provider, session_id)` 关联本机用量，候选会话不计入已确认预算，未定价 Token 明确标注为未知而非 `$0`。
- **被动验证证据**：从归因会话中提取已观测到的测试或检查命令与退出码，并将建议验收命令连同静态风险分析仅提供复制，不直接执行。

确认或忽略候选副作用、确认软阈值告警或编辑受管目标契约仅更新 `goals.db`（及受管 Markdown），绝不改写正式 `matter_ledger` 中的已审阅结论。标记为 `local_only` 的事项默认禁止导出外部提示词，需显式确认后方可导出。未确认的目标告警会只读投影到工作台 → 运行动态（`/api/attention`），未启用时不会创建 `goals.db`。

## 历史回放

```sh
./scripts/backread replay --project Example --until 2026-01-31T23:59:59Z
./scripts/backread replay --project Example --until 2026-01-31T23:59:59Z --resume --goals
```

第一条命令冻结本地输入并提取证据，第二条按目标归并同一批材料。另做实验时用新的 `--directory`，界面读取默认目录。回放可能遗漏证据，也可能把同批的多次变化合成一次。重要结论请回到原始轮次核对。

只有显式添加 `--codex-model MODEL` 才会通过已登录的 Codex CLI 请求云端推理。发送摘录前需获许可。脱敏和可选的 `LENS_REPLAY_REDACT_WORDS` 别名无法保证匿名。被过滤的批次会标记为缺口。`--resume` 可以复用匹配的检查点。

## 改动前查什么

启用后的宿主指引会要求先按功能（`--topic`）、文件（`--path`）或审查范围（`--scope`）只读查询。顾问最多返回三条仓库记录和两个本地事项中的已锁定决定或人工记录的失败路径。查询核对项目、可见性与策略，不读取会话正文。仍需回到现有代码核实，未命中时换关键词再查。宿主有可能跳过指引。

`./scripts/backread brief --topic 学习` 列出下表对应的决定、相关提交和本项目近期用户原话。原话可能引用别人的想法，请回到对应轮次核对。查询只读本机 Codex 和 Antigravity 索引中工作目录精确匹配的顶层会话，最多 24 条、96 MiB，排除已知的当前 Codex 会话。Git 最多查相关文件最近 200 条提交。

`./scripts/backread brief --changes` 按实际改动的文件名选出需要复核的事项，不读取聊天内容。下表按主题列出容易出错的情形，查到文件只说明存在对应实现或测试，验证结果仍需另行检查。

<!-- backread-review -->

| 主题 | 关联文件与符号 | 项目决定 | 要验证的反例 | 容易踩的坑 |
| --- | --- | --- | --- | --- |
| Project 项目总览 入门 设计 导览 模块 功能介绍 分工 系统结构 modules structure onboarding 组成 概览 walkthrough | 找出需要跟进的工作 `web/src/components/Overview.tsx#Overview`<br>核对当时说了什么 `web/src/components/ConversationArchive.tsx#ConversationArchive`<br>记下决定和下一步 `web/src/components/MattersView.tsx#MattersView`<br>检查项目启用的配置 `web/src/components/ManageView.tsx#ManageView`<br>为这些页面提供本机数据 `lens_data/server.py#LensHTTPServer` | Backread 帮你接着上次的工作做下去。在工作台里找进展，到会话里看原话，在事项里记决定。配置页告诉你用了哪些工具。 | 在工作台里找一件工作，打开原始对话，再返回。应该回到刚才读到的位置。 | 整理完的结论可能已经过时。先看整理之后还发生了什么。 |
| Recent 近期工作 最近工作 进展 近况 新会话 原话 出处 工作概览 上周 本周 核对原文 overview citation citations progress 证据 evidence recap summary 提问 问答 ask intelligent | 按提问组合视图 `web/src/components/ask/AskWorkspace.tsx#AskWorkspace`<br>识别范围和追问 `web/src/components/ask/question.ts#parseQuestion`<br>找出仍待确认的问题 `web/src/components/ReadingStory.tsx#ReadingStory`<br>核对阅读上下文 `lens_data/reading_context.py`<br>分开整理之后的会话 `lens_data/recent_work.py#load`<br>打开原轮次 `lens_data/session_archive.py#browse`<br>验证引用 `tests/test_matter_conversations.py`<br>核对最后一步的异常 `web/src/components/OverviewActivity.tsx#OverviewActivity` | 直接展示问题对应的记录，未选会话时先请用户指定。把工作结论和当时的原话对照着读。整理之后的新会话单独显示。 | 打开出处再返回，应回到原来的位置。原记录已变动时，不能拿相邻轮次顶替。 | 搜索归档可能落后于本机会话。搜索没有结果，不能证明这段对话没有发生过。 |
| Sessions 会话 时间轴 封装 Timeline 调用 工具次数 跨轮 轮询 进程退出 执行记录 插件 日志 Skill MCP Plugin session wrapper counts 耗时 运行详情 polls receipts diagnostics | 核对逐次调用 `lens_data/session_answers.py#SessionJournal`<br>按轮次追问 `web/src/components/ask/SessionAnswer.tsx#SessionAnswer`<br>筛选相关轮次 `web/src/components/SessionRunSummary.tsx#SessionRunSummary`<br>把命令归到发起轮次 `lens_data/codex_run.py#CodexRun`<br>识别工具和资源 `lens_data/run_usage.py#RunUsage`<br>校验封装内轮询 `lens_data/codex_polls.py#PollReceipts`<br>读取 Codex 记录 `lens_data/external_sessions.py#_load_codex_detail`<br>区分关联和调用 `web/src/components/RunOverview.tsx#RunOverview`<br>区分累计用时和跨度 `lens_data/run_timing.py#RunWindow`<br>核对一轮的关联与调用 `web/src/components/TurnEvidence.tsx#TurnEvidence`<br>提取可见问答 `lens_data/session_review.py#review_turns`<br>复盘会话 `web/src/components/SessionReview.tsx#SessionReview`<br>核对会话原文 `web/src/components/ConversationArchive.tsx#ConversationArchive`<br>查看诊断和文件记录 `web/src/components/SessionsWorkspace.tsx#SessionsWorkspace`<br>核对原文和时间戳 `web/src/utils/originalTurn.ts#hasOriginal` | 默认看时间线、逐轮问答与执行概况，引用直达指定轮次，按需查看运行明细。按启动轮次分别计算外层调用和已核实的封装内动作。 | 让进程跨轮退出，确认只归到启动轮。引文中提到的工具不能多算一次。 | 一段封装曾把 14 次轮询压成简化结果，缺少独立回执。即使内外总数相同，也可能漏计。 |
| Matters 事项交接 事项 交接 目标契约 简报 进度 待办 阻塞 继续工作 goals handoff briefing matter resume blockers decisionlog dependencies 待确认 关联图 | 阅读上次决定 `web/src/components/MatterBrief.tsx#MatterBrief`<br>选择下一件事 `web/src/components/MattersView.tsx#MattersView`<br>查找关联记录 `lens_data/matter_ledger/store.py#SqliteLedgerStore`<br>预览交接内容 `lens_data/goals/contract.py#get_matter_goal_payload`<br>验证事项和证据的关联 `tests/test_matter_trace_ledger.py`<br>核对先修关系 `web/src/components/MatterRelationsMap.tsx#MatterRelationsMap` | 从已确认的结论、下一步和原始轮次接续事项。新进展需要单独核对。 | 回到引用轮次，核对未确认的新记录是否被误当成已采纳的结论。 | 给新的待学引用核对原文时，若把同样限制套到旧卡片，会破坏归档建立前的引用。 |
| Learning 学习 待学 复习 练习 学法 自测 复测 隔天 做题 遮答 先修 题目 进修 practice study quiz retest methods spaced flashcards 学会 学过 错题 | 从会话留下一道题 `web/src/components/ConversationArchive.tsx#LinkTurn`<br>遮住答案，自己重做 `web/src/components/MatterLearning.tsx#Practice`<br>记录用过哪些帮助 `lens_data/matter_ledger/learning.py#record_practice`<br>选择练习方法 `lens_data/matter_ledger/playbooks.py`<br>验证跨日复测 `tests/test_matter_learning.py#test_http_api_learning_flow_and_server_routing` | 在事项里练习。把会话中的问题留作待学，先独立作答，再按上次用的学法比较隔天表现。 | 今天和明天各重做一次同一题，只有明天增加复测次数。仅收藏不能算首次练习。 | 归档滞后时，能打开的会话也曾无法关联。拒绝新引用前，要核对本机原始轮次。 |
| Intake 借鉴评估 吸收裁决 借鉴 吸收 裁决 Absorption 外部方案 好做法 评估 粘贴原文 采纳 外部做法 adjudication verdict external proposal evaluation evaluate adoption borrow 适用性 practices adapt | 贴入外部做法 `web/src/components/intake/IntakeView.tsx#IntakeView`<br>评估适用范围 `lens_data/intake/adjudicator.py#adjudicate_intake`<br>核对目标项目画像 `lens_data/intake/profile.py`<br>核对采纳条件 `tests/test_intake_adjudicator.py`<br>接收体检提案 `web/src/utils/regressionReview.ts#regressionProposal` | 在事项的「借鉴评估」中对照目标项目评估外部方案，只交接获准的范围。 | 从体检进入裁决，草稿不得含本地路径或提交号。打开草稿不能自动提交。 | 早先讨论用的是「吸收」，后来找功能时用的是「借鉴」。只搜其中一个词容易漏掉已有入口。 |
| Checkup 体检 回测 回归 历史故障 静态检查 历史修复 门禁 误报 regression guard lint CI regressions static checks 历史缺陷 清理 检查项 缺陷 bug fixes | 选择仓库和耗时上限 `web/src/components/manage/RegressionCard.tsx#RegressionCard`<br>筛选历史修复 `lens_data/checkup/regressions.py#scan_regressions`<br>核对规则能否拦住旧问题 `lens_data/checkup/guard.py#run_guard`<br>准备借鉴评估草稿 `web/src/utils/regressionReview.ts#regressionProposal`<br>验证体检结果 `tests/test_weekly_checkup.py`<br>逐条复核发现 `web/src/components/manage/CheckupDecisionPanel.tsx#CheckupDecisionPanel` | 修复标题只提供候选。用同一条检查对照父提交、修复提交和当前 HEAD。 | 只有修复前命中同一故障才算有效。缺少父提交或环境报错要保留未知。 | 可选开关的检查在 b4249f7 前后都有命中。到 334438a 才消失，不能把两次都计为拦截。 |
| Attention 等待提醒 提醒 忽略 问题待答 审批 权限请求 等待 结束信号 notification permission pending approval ignore clearance waiting 权限 通知 | 查看待答请求 `web/src/components/AttentionQueue.tsx#AttentionQueue`<br>核对最新记录 `lens_data/attention.py#build_attention_projection`<br>保留已忽略的请求 `lens_data/attention_ignores.py`<br>查看已处理的提醒 `lens_data/clearance_history.py`<br>验证结束事件有没有错配 `tests/test_attention.py` | 先核对请求与原始轮次，再清除提醒。迟迟没有结束信号时保留「待核实」。 | 让同名工具在另一轮结束，原请求应继续保留。 | 调用标识可能重复使用。只对标识会把早先的结束事件错配给后一次请求。 |
| Usage 用量统计 用量 费用 花费 模型消耗 计费 缓存命中 消费 成本 Token pricing cost quota tokens costs billing spend requests 消耗 价格 账单 活跃会话 Antigravity | 选择日期和范围 `web/src/components/usage/UsageDashboard.tsx#UsageDashboard`<br>统计范围内的请求 `lens_data/usage_stats.py#get_usage_dashboard`<br>核对单次请求 `web/src/components/usage/UsageTables.tsx`<br>比较模型和工作区 `web/src/components/usage/UsageBreakdown.tsx#UsageBreakdown`<br>核实活跃状态 `lens_data/antigravity_status.py#live_activity` | 用同一时间范围比较模型和项目用量，从贡献最大的对象下钻到请求明细。 | 切换日期和指标，排名与占比应取同一份完整结果。明细翻页不能改变总数。 | 当前页的请求无法代表全部消耗。没有匹配单价的记录也不能当作零费用。 无时间的旧 CLI 标记曾在每次轮询时被算作刚刚活跃。 |
| Config 配置 配置管理 规则 技能 插件 挂载 管理 工作区 钩子 skills plugins mcp hooks rules configuration settings mounts workspace inventory | 根据会话记录找到原文件 `web/src/components/ManageView.tsx#ManageView`<br>看哪些项目有使用记录 `web/src/components/manage/ManagePatchbay.tsx#ManagePatchbay`<br>读取配置清单 `lens_data/skill_manager.py`<br>按项目归纳使用记录 `lens_data/session_store.py#get_config_usage_telemetry`<br>核对项目与全局作用范围 `tests/test_skill_manager.py` | 按来源路径和作用范围定位配置。Skill 关联可能只是读取或提及，调用次数只看调用证据。 | 两个项目都有同名规则时，核对打开的是不是会话里记录的那份。再比较两边各自的使用记录。 在开发模式中直接打开配置页，延迟返回清单，确认仍能显示。 | 取会话数和调用数中较大的值，会让一次关联看起来像一次调用。 严格模式曾让清单成功返回后仍一直显示加载中。 |
| Workflow 动态工作流 决定 工作流 踩坑 找回 重复实现 子代理 派工 盲测 会话接续 交接计划 brief delegation agents decisions recall workflows subagents memory 重复开发 记忆 | 确定任务范围 `lens_data/workflow.py#main`<br>找回决定和踩过的坑 `lens_data/decision_recall.py#recall`<br>更新已启用的宿主规则 `lens_data/workflow_rules.py#configure`<br>按需查找原始讨论 `lens_data/matter_ledger/context_brief.py#build_context` | 宿主遵循已启用的动态工作流时，会在开工前按需找回决定，不必手动跑 brief。先核对实现，只补缺口。 | 用新会话提出一项已有功能，分别检查首次找回结果和最终文件差异。 | 只改仓库 CLI 并不会更新已安装的版本。宿主显示已配置，也不能证明实际调用过。 |
| Replay 回放 复盘 自动回放 版本差异 增量回放 回放对照 增量整理 回放比较 postmortem | 比较两次整理的结果 `web/src/components/ReplayView.tsx#ReplayView`<br>核对原轮次 `lens_data/matter_ledger/replay.py#cited_source`<br>查找关联会话 `web/src/components/SessionLinks.tsx#ReplayLinks` | 比较不同版本如何描述同一件事，再看原话。回放内容与已经确认的事项分开。 | 打开一句改写过的话，对照引用的轮次。切换回放版本后，正式事项应保持不变。 | 同一个事实换了措辞，字面比较也会标出删除。仅看差异无法证明事实丢失。 |
| Runtime 运行实况 运行地图 架构 实况 Architecture 项目导览 请求状态 进程 运行情况 服务状态 离线 请求量 pid live 运行状态 server traffic process 改动影响 实时 | 查看本机请求 `web/src/components/architecture/ArchitectureMap.tsx#ArchitectureMap`<br>区分处理中与已完成 `lens_data/runtime_map.py#RuntimeMap`<br>核对服务进程 `lens_data/server.py#LensHTTPServer`<br>查找已有功能 `web/src/components/architecture/ProjectAnswers.tsx#ProjectAnswers`<br>把改动对应到项目记录 `lens_data/project_inspection.py#project_view` | 按功能查看本地服务收到了哪些请求。服务总量要汇总所有接口分组。 | 刷新页面不能制造业务流量。断开服务后，旧数字应当消失。 | 曾把未分类的接口请求当成整个服务的请求数。接口在响应也无法证明 Agent 正在工作。 |
