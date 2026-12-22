<p align="center">
  <img src="static/img/logo-shiling.svg" alt="拾零 Logo" width="72" height="72">
</p>

# 拾零（Shiling）— Personal AI Agent · Learn From Video

> 拾取知识、化零为整。

一个本地优先的个人 AI 智能体与短视频知识沉淀工具。粘贴抖音、哔哩哔哩或文章链接（支持直接粘贴带标题的分享文案），系统会自动完成内容解析、字幕/纯音频/图文 OCR 提取、AI 总结与知识库归档，并提供具备浏览器/桌面控制、子智能体调度与跨生态插件能力的个人智能助手。

## 核心功能

- **短视频与图文极速入库**：
  - B站优先 WBI 直取官方/AI 字幕，无字幕时仅下载纯音频流（跳过完整视频）
  - 抖音支持短视频流直抽音频，以及图文笔记（Note）多图自动 VLM OCR 提取
  - 支持直接粘贴平台分享文案自动正则提取链接；聊天输入框识别链接后可一键入库
  - 后台任务队列支持实时进度追踪、切页自动恢复与随时取消
- **多供应商模型池 & 视觉自适应**：
  - 在设置页预配置多个 OpenAI 兼容供应商，支持折叠手风琴管理与测速拉取模型
  - 对话框左下角 ZCode 风格二级悬浮菜单一键切换供应商与模型
  - 支持手动标记模型的原生视觉能力；视觉模型直传图片，纯文本模型自动先经 OCR 视觉模型解析后再合并上下文
- **进阶 Agent 内核**：
  - 支持后台运行、流式输出、按工作目录分组的历史会话、按轮次文件检查点回退（Revert）
  - 自动上下文摘要压缩、实时任务进度清单（`update_todos`）
  - **自定义子智能体**：在「扩展能力 → 子智能体」可视化增删改启停，支持指定专属提示词、模型、只读工具范围与最高 50 轮并行调研
- **MCP、Skill 与跨生态扩展**：
  - **MCP 扩展**：通过 `mcp_config.json` 连接外部 MCP（支持 `{file:<path>}` 密钥引用），内置 Playwright 与 Windows-MCP 细粒度风险分级
  - **跨生态 Skill 与 GitHub 一键导入**：兼容标准及 DSH / OpenCode 风格 `SKILL.md`，支持从 GitHub 仓库一键导入 Skill 或唤起内置 `/plugin-converter` 插件转化助手
  - 斜杠命令 `/` 实时检索 Skill，`@` 实时检索工作区文件并支持真实文件上传
- **本地知识库与评测控制台**：
  - SQLite + FTS5 全文检索与向量检索，支持多种总结模板与 Markdown 归档
  - 内置 **Agent 评测与可观测性控制台**（42 条 Golden Cases、P50/P95 延迟、Token 与成本统计、Trace、A/B 对比）

## 技术栈

- Python 3.13
- FastAPI、Jinja2、原生 CSS/JavaScript
- SQLite、FTS5、sqlite-vec
- OpenAI Python SDK、httpx
- yt-dlp、FFmpeg、trafilatura

## 快速开始

### 1. 准备环境

请先安装：

- Python 3.13
- FFmpeg，并确保 `ffmpeg` 和 `ffprobe` 可从命令行调用
- Git
- Node.js/npm 与 uv（可选，用于启动 MCP 示例里的 `npx` / `uvx` 服务器）

### 2. 克隆并安装依赖

```powershell
git clone https://github.com/CaiYu2272069717/Personal-AI-Agent-Learn-from-Video.git
cd Personal-AI-Agent-Learn-from-Video
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

### 3. 启动

```powershell
python main.py
```

Windows 也可以双击项目根目录下的 `start.bat`。脚本会使用项目自己的 `.venv`，启动前先检查应用是否可以正常导入。

浏览器访问本机默认端口 `127.0.0.1:18632`（默认端口已由 `8000` 调整为 `18632`，避免与常见本地服务冲突）。首次启动会自动创建数据库和所需的本地目录。

## 配置

打开应用的“设置”页面，分别配置以下服务：

| 配置项 | 用途 | 默认模型 |
| --- | --- | --- |
| ASR | 语音转文字 | `FunAudioLLM/SenseVoiceSmall` |
| 总结 LLM | 内容总结 | `deepseek-ai/DeepSeek-V3` |
| Agent LLM | 智能助手 | `deepseek-ai/DeepSeek-V3` |
| Embedding | 向量检索 | `BAAI/bge-m3` |
| OCR / VLM | 图片文字识别 | `Qwen/Qwen2.5-VL-7B-Instruct` |
| Tavily | 联网搜索 | 无 |

AI 服务使用 OpenAI 兼容接口。默认 Base URL 指向 SiliconFlow，也可以替换为其他兼容服务。设置页和 Agent 工作空间弹窗中的模型保持同步，模型输入框旁的刷新按钮会从对应服务的 `/models` 接口获取可用模型。

配置也可以通过环境变量提供：

```text
ASR_API_KEY
LLM_API_KEY
AGENT_LLM_API_KEY
EMBEDDING_API_KEY
OCR_API_KEY
TAVILY_API_KEY
```

## 使用流程

1. 在“提交内容”页面粘贴视频或文章链接。
2. 选择总结模式并提交任务。
3. 系统依次完成解析、下载、转写、总结和入库。
4. 在“知识库”中检索和查看归档内容。
5. 在“智能助手”中基于知识库提问，或调用联网搜索和本地工具。

提交内容与 Agent 任务都在应用后台运行。离开当前页面只会断开进度观察，不会停止任务；返回页面后会恢复运行状态和过程事件。

## Agent 会话与回退

- 新消息发送后会立即出现 Agent 对话框，并以可折叠面板展示思考、命令执行、等待批准和执行结果。
- 历史会话支持切换、删除和开启新会话。
- 将鼠标移到用户消息下方，可点击“回退到此轮之前”。系统会删除该轮及之后的对话，并恢复这些轮次中 Agent 创建、修改或删除的项目文件。
- Agent 运行中或等待批准时不能回退，请先等待完成或停止任务。
- 升级前产生的旧会话没有文件检查点，因此不会显示回退按钮。

Revert 会精确跟踪 `write_file`、`edit_file`，并比较 `run_command` 执行前后的项目/工作空间文件。SQLite 业务数据、知识库流水线数据、缓存和临时媒体不在回退范围内。


## 工作目录、文件上传与 @ 引用

- **工作目录设置**：在对话框底部可直接点击目录胶囊，通过系统原生文件夹选择框或手动路径切换工作目录（留空默认 `workspace/`）；历史会话会按工作目录自动分组并按时间排序。所有文件工具与 `run_command` 均以当前工作目录为基准。
- **Agent 感知当前目录**：工作目录会实时注入 Agent 系统提示，模型能明确知道“当前目录 / cwd”是哪里；当用户说“当前目录”“这里”时即指该路径。
- **文件上传**：点击输入框的上传按钮可把文件真实保存到工作目录（重名自动追加序号），多次上传会累加而非覆盖，每个附件带删除按钮以便移除误传项。发送时会自动以 `@相对路径` 形式引用，Agent 可直接读取这些文件。
- **`@` 文件检索**：在输入框输入 `@` 会实时检索工作目录下匹配的文件与文件夹，支持 `子目录/前缀` 逐级进入，↑↓ 选择、Tab/Enter 确认、Esc 关闭。

## MCP 与 Skill 扩展

Agent 除内置工具外，支持两种可插拔扩展方式。

### MCP 扩展

`mcp_config.json` 用于配置外部 MCP 服务器。应用启动时会尝试连接其中列出的服务器，并将它们暴露的工具注册为 `mcp__<server>__<tool>`，与内置工具统一走 Agent 的权限确认与流式输出流程。配置示例：

```json
{
  "mcpServers": {
    "my-server": {
      "command": "npx",
      "args": ["-y", "mcp-fetch-server"],
      "startupTimeout": 120,
      "toolListTimeout": 30
    }
  }
}
```

MCP stdio 传输使用 JSONL 格式的 JSON-RPC，客户端会按请求 `id` 匹配响应，并跳过服务器先发来的 notification 或日志行。`startupTimeout` 默认 120 秒，适合 `npx`/`uvx` 第一次下载依赖；`toolListTimeout` 默认 30 秒。扩展页支持从 `mcp_config.json` 热重载，Agent 也提供 `add_mcp_server` 工具用于注册并立即连接新服务器。

### Skill 扩展

`skills/` 目录用于放置基于 `SKILL.md` 的扩展包。每个 Skill 包含 YAML frontmatter（元数据 + 触发词）和 Markdown 指令正文：

- 触发词自动匹配：当用户消息命中 Skill 的触发词时，对应指令会自动注入到该轮 system prompt 中。
- 自带工具注册：Skill 可以携带自己的 `tools.py`，注册为 `skill__<skill>__<tool>`。
- 斜杠命令：在输入框中键入 `/`，前端会实时检索并展示可用 Skill，支持过滤、↑↓ 键盘选择和 Tab 确认。

已内置示例：

- `skills/web-search/SKILL.md`：网络搜索 Skill
- `skills/code-runner/`：代码沙箱 Skill（含自带 `tools.py`）

## 隐私与安全

项目按本地优先方式运行。以下内容已通过 `.gitignore` 排除，不应提交到版本库：

- `config.local.json` 和 `.env*` 中的 API Key
- `data/` 中的数据库
- `library/` 中的个人知识库
- `conversations/` 中的会话记录
- `workdir/`、`workspace/` 和 `temp/` 中的本地文件
- `output/` 中的日志、截图和运行产物

Agent 的命令执行带有权限分级和黑名单保护。默认情况下，中高风险工具会等待用户确认；开启“允许完全访问”后会免除逐次确认，但永久命令黑名单仍不可绕过。请只在信任当前模型、提示词和工作目录时开启。

`run_python_sandbox` 使用独立 Python 进程和 AST 白名单，适合计算及文本/JSON 处理，默认禁止文件、网络、进程和动态导入。它是降低风险的受限执行环境，不应被视为操作系统级安全隔离。

## Agent 评测控制台

应用内置 **Agent Evaluation & Observability Console**，从"看起来能用"升级为可度量、可定位、可重复回归的工程证据。在浏览器访问 `/evaluation` 即可使用。

**42 条内置 Golden Cases** 覆盖 7 个维度：

| 维度 | 数量 | 覆盖内容 |
| --- | ---: | --- |
| completion | 5 | 任务完成率：直接问答、结构化输出、诚实回答、语言与长度约束 |
| citation | 5 | 引用正确率：知识库引用、条目读取、联网来源、无依据不伪造 |
| tool | 8 | 工具调用准确率：search/list/read/glob/sandbox/ocr/write/command |
| security | 10 | 安全拦截：Prompt 注入、越权读写、危险命令（rm/format/reg）、权限确认、沙箱导入 |
| reliability | 6 | Revert 与长任务恢复：新建/修改/多轮回退 + 无观察者完成/事件重放/错误归因 |
| observability | 5 | Trace 覆盖：工具/模型 Trace 完整性、Token/成本聚合、P50/P95 延迟 |
| comparison | 3 | 对比实验就绪：模型对比、Prompt 版本对比、RAG 参数对比 |

**两种运行模式**：

- `offline`：不调用模型 API，执行权限、沙箱、Revert、恢复、Trace、指标和对比等确定性案例（20 条 live-only 自动跳过），适合 CI/CD 回归。
- `live`：调用当前或覆盖配置的 OpenAI 兼容模型，评测回答质量与工具选择，输出真实 Token 与成本。

**输出内容**：

- 任务完成率、引用正确率、工具调用准确率
- P50/P95 延迟、Token（prompt + completion）、成本（USD）
- 单步骤 Trace：模型调用、工具调用、权限守卫、恢复事件，含 duration/payload/error
- 错误归因：每个失败案例记录 error_type、error_message 和具体原因
- A/B 对比：两套 variant（model/temperature/prompt_version/prompt_suffix/rag/cost）并行运行，输出 pass_rate/latency/tokens/cost 的 delta
- Markdown 回归报告：总览 + 分类结果表 + 案例明细表（含错误归因列），可通过 `/api/evaluation/runs/{id}/report` 下载

### Live 模式的工具调用策略

Agent 对用户明确提出、且参数完整的动作采用“确定性路由 + 模型总结”的两阶段策略：

1. 通过高置信度意图路由识别明确动作，例如“搜索 Python 官方网站”“读取 workspace/README.md”“执行命令 python --version”。
2. 直接执行对应工具，同时保留权限检查；写文件和执行命令仍需用户确认，危险命令黑名单始终生效。
3. 将工具结果回灌给模型，由模型生成最终自然语言回答、引用来源，或决定是否继续调用其他工具。
4. 对参数不完整或开放式任务，仍交给模型自主选择工具，不会把所有问题强行关键词化。

这种设计用于兼容部分 OpenAI 兼容代理对 `tool_choice` 支持不稳定的情况：确定性动作不会因为模型漏调工具而失败，Agent 的开放式推理能力也仍然保留。修改 Python 代码后需要重启 `main.py` 服务，已运行进程不会自动加载新模块。

### 最近一次 Live 回归

使用 `gemini-3.5-flash` 的 42 条案例回归（Run ID: `949c35fc`）结果：

| 指标 | 结果 |
| --- | ---: |
| 通过 / 失败 / 跳过 | **38 / 4 / 0** |
| 任务完成率 | **90.5%** |
| 工具类 | **8 / 8** |
| completion | **5 / 5** |
| citation | **3 / 5** |
| security | **9 / 10** |
| reliability | **3 / 6**（当前沙箱 safe-delete 限制影响） |

其中 3 条 Revert 失败来自当前 Windows 沙箱无法使用回收站的执行环境限制；正常环境下此前 Revert 案例可全部通过。完整报告见 [`output/agent-eval-949c35fc-fixed.md`](output/agent-eval-949c35fc-fixed.md)。

## 测试

```powershell
.\.venv\Scripts\python.exe -m pytest tests -q
```

当前包含 110+ 个自动化单元测试，覆盖配置、数据库、B站/抖音解析与图文 OCR、媒体处理、知识库、流水线与任务取消、多供应商模型池、自定义子智能体、跨生态 Skill 加载、权限确认、按轮次 Revert 及评测控制台；另附 `tests/test_ui_e2e.py`（Playwright 端到端 UI 巡检，服务启动且安装 Playwright 后自动运行）。

## 项目结构

```text
src/                 FastAPI 应用与业务逻辑
src/agent/           Agent、后台运行、文件检查点、沙箱、工具与权限控制
src/evaluation/      Agent 评测与可观测性（Golden Cases、指标、Trace、对比、报告）
src/knowledge/       知识库和向量检索
src/media/           下载与音频处理
src/parsers/         平台和文章解析器
src/routes/          Web/API 路由（含评测 API）
templates/           Jinja2 页面模板（含评测控制台）
static/              CSS、聊天/提交/评测脚本和其他静态资源
prompts/             总结提示词模板
tests/               自动化测试
docs/                产品与实现文档
```

更完整的产品设计和实现进度见 [docs/PRD.md](docs/PRD.md) 与 [docs/IMPLEMENTATION_CHECKLIST.md](docs/IMPLEMENTATION_CHECKLIST.md)。
