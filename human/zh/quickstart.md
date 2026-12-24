# 启动 Backread

[English](../quickstart.md) · [首页](../../README.zh-CN.md)

准备 Git、Python 3.9 或更高版本、Node.js 和 npm。后端使用 Python 标准库。读取压缩的 Codex 会话还需要 `zstd`。

在仓库根目录运行一次 `npm --prefix web ci`，再选一种启动方式。

| 命令 | 用途 |
| --- | --- |
| `./scripts/dev.sh --prod` | 同一端口提供网页和 API，缺少构建产物或文件过期时重新构建。 |
| `./scripts/dev.sh` | 启动 API 和 Vite 开发服务，打开终端打印的网页地址。 |
| `./scripts/dev.sh --prod --repo /path/to/repo` | 选择另一个本地 Git 仓库。 |
| `./scripts/dev.sh --prod --mock-only` | 在源码环境查看示例数据。 |

API 和开发网页默认端口分别为 4318 和 5173。端口被占用时启动脚本可选择空闲端口。用 `--port` 或 `--web-port` 指定固定端口。

## 第一次使用

在概览中选中会话，用左右箭头或拖动时间线查看调用。进入会话页，点同步建立可搜索的归档。把有用的那一轮关联到事项。修改配置前先看清所选项目。

## 执行任务

用 `./scripts/backread doctor --repo /path/to/repo` 检查执行环境，并核对目标仓库的验证命令和保护路径。用 `./scripts/backread preflight plan.md` 检查计划，不会启动任务。用 `import plan.md --dry-run` 预览导入。[计划示例](../../.agents/skills/bounty-author/SKILL.md)

## 独立安装

`./scripts/backread release:host` 会构建网页，并替换 `${AGENT_LENS_HOME:-~/.agent-lens}/host` 下的程序。可以传入 `--home /path/to/installation` 单独试装。在对应目录下运行 `host/bin/backread serve --repo /path/to/repo`。安装版不含示例数据。
