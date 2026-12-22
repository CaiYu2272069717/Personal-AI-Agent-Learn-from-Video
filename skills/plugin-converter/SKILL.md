---
name: plugin-converter
display_name: 第三方插件转化助手
description: 分析 DSH、OpenCode、Claude Code 等第三方 Agent 插件仓库，将可复用能力转化为本项目的 Skill 或本地 MCP Server。
triggers:
  - 转化插件
  - 导入插件
  - dsh 插件
  - opencode 插件
  - plugin-converter
---

# 第三方 Agent 插件转化指南

当用户提供一个第三方 Agent（如 DeepSeek Harness / DSH、OpenCode、Claude Code、Codex）的插件仓库路径或 GitHub 链接时，按以下四步完成评估与转化：

## 1. 先检查与分类

使用 `list_dir` / `read_file` / `glob_files` 检视目标仓库，判定其属于哪一类：

1. **纯 Skill 包**（含 `SKILL.md`、`skills/*/SKILL.md` 或 `.agents/skills/`）：无需转译，直接复制到本项目的 `skills/<name>/` 目录即可原生兼容。
2. **MCP 封装型**（含 `mcp.json`、`@modelcontextprotocol/sdk`、`fastmcp` 等）：提取启动命令、参数和环境变量，通过 `add_mcp_server` 工具或写入 `mcp_config.json` 直接接入。
3. **纯工具逻辑插件**（如 OpenCode 的 `export default { id, setup }` 工具定义，或 DSH 的 `defineTool` 后端逻辑）：可转化为本项目扩展，优先二选一：
   - **路线 A（推荐，纯逻辑清晰时）**：翻译为 Python，生成 `skills/<name>/SKILL.md` + `skills/<name>/tools.py`（导出 `TOOLS` OpenAI function calling 列表与对应 async/sync 函数）。
   - **路线 B（依赖大量 Node/TS 生态包时）**：保留原 JS/TS 逻辑，在插件目录旁新增一个轻量 stdio MCP 包装入口，再用 `add_mcp_server` 挂载。
4. **深度宿主耦合型**（依赖对方 Web UI Slot、编辑器内部事件总线、Cordis 私有服务）：明确告知用户哪些部分无法直转，仅提取其中独立的业务工具逻辑。

## 2. 转化前汇报

向用户简明列出：
- 识别出的插件类型与核心工具清单；
- 推荐的转化路线（原生 Skill / MCP 接入 / 转译 `tools.py` / 无法直转项）。

## 3. 实施与自检

- 写入 `skills/<name>/SKILL.md`（包含 `name`、`display_name`、`description`、`triggers`）与 `tools.py`（如有工具）；
- 若使用 MCP 方式，写入或更新 `mcp_config.json` 并验证进程能完成 `initialize` 与 `tools/list`；
- 提醒用户如有外部 API Key / Token，使用环境变量或 `{file:<path>}` 引用，不要硬编码明文密钥。
