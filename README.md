# philosophy-reader

> 本地优先的哲学原著精读助手：**陪读，不替读**。
>
> 在本地书库里按章节、段落、文本坐标检索原文，用受控工具为模型提供证据；任何直接引文都由后端按坐标切片生成，而不是由模型自由撰写。

[![CI](https://github.com/zyttt111/socratic-rag/actions/workflows/ci.yml/badge.svg)](https://github.com/zyttt111/socratic-rag/actions/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/python-3.12+-blue.svg)](https://www.python.org/)
[![Node 22+](https://img.shields.io/badge/node-22+-green.svg)](https://nodejs.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-yellow.svg)](LICENSE)

## 目录

- [为什么做这个项目](#为什么做这个项目)
- [功能状态](#功能状态)
- [架构](#架构)
- [快速开始](#快速开始)
- [配置](#配置)
- [API 概览](#api-概览)
- [测试与 CI](#测试与-ci)
- [仓库结构](#仓库结构)
- [关键设计](#关键设计)
- [隐私与安全](#隐私与安全)
- [限制与路线图](#限制与路线图)
- [参与贡献](#参与贡献)
- [许可](#许可)

## 为什么做这个项目

通用大模型在精读哲学原著时有几个结构性问题：

- 会写出"风格很像原文"的句子，但无法回到某一版、某一页、某一段；
- 分不清作者原文、译者说明、研究者解释与 AI 自身的解释；
- 上下文是检索片段拼起来的，跨段落、跨章节的连续阅读被切碎；
- 错误的回答一旦被当作"学习笔记"沉淀下来，很难纠正。

本项目用**程序**而不是 Prompt 去约束这些问题：

1. **引文只能来自文本坐标。** 书库中的正文被拆分为 Block，任何引文都是一个 `Span`：`block_id + start/end` 加 `sha256` 哈希。模型只返回 `span_id`，`exact_text` 由后端按坐标切片；坐标或哈希不一致立即拒绝返回引文。
2. **定位到 Work → Edition → Document → Section → Block。** 每条证据都可以回溯到具体版本与章节。
3. **证据只通过受控工具进入模型。** 检索、邻段、Span 读取都是只读工具，参数经 Pydantic 校验，超时、取消、返回体大小均有上限；工具不向模型暴露文件路径、数据库连接或密钥。
4. **失败显式可见。** 无证据、索引未就绪、Span 完整性错误都返回结构化错误码，而不是让模型"换个说法再试"。

完整的契约与数据不变量见 [DEVELOPMENT_SPEC.md](DEVELOPMENT_SPEC.md)。

## 功能状态

| 能力 | 状态 | 说明 |
|---|---|---|
| EPUB 导入（EPUB2 / EPUB3） | 可用 | OPF / Spine / Nav / NCX 解析，目录树与阅读顺序分离，ZIP 安全校验，解析质量报告 |
| 书库与阅读器 | 可用 | 封面书架、目录树、正文按章节渲染、刷新恢复阅读位置 |
| 笔记 | 可用 | 单 Block 选区、锚点校验、Markdown 编辑、来源删除后标记 `source_stale` |
| 精确检索 | 可用（后端） | SQLite FTS5 + CJK 2-gram 影子列，支持 ≥2 字中文查询；`exact_text` 来自原文切片 |
| 语义 / 混合检索 | 可用（后端，需配置） | OpenAI 兼容 Embedding；RRF 合并；Embedding 不可用时降级为精确检索并如实标注 |
| 上下文工具与证据包 | 可用（后端） | `resolve_reading_context`、`read_span`、`read_neighbors`、`find_concept_mentions`、EvidencePacket |
| 模型网关与工具运行时 | 可用（后端） | OpenAI 兼容 / Anthropic Adapter；参数校验、超时、取消、事件记录 |
| 最小 Agent Loop | 可用（后端） | 有限步数、串行工具调用、Observation 回填、连续失败熔断、协作式取消；四模式 |
| 会话 API / SSE / 前端会话面板 | 可用 | 会话/Run/SSE/取消/resume/trace；前端面板、证据卡跳回、中断卡、拒答卡 |
| LangGraph Study Graph 与 Checkpoint | 可用（`STUDY_GRAPH_ENABLED=true` 切换） | 节点编排、中断与恢复、checkpoint、graph trace、repair ≤2 |
| 结构化回答校验与引文渲染 | 可用 | `StudyAnswer` / `Claim` 白名单校验、CitationRenderer、支持度徽章 |
| 教学模式（`locate` / `close_read` / `socratic` / `compare`） | 可用 | 四套 prompt、Socratic hint_level 0–4 与显式退出、Close Read 不续编、compare 分作者与缺失作者 |
| 记忆与概念卡 | 可用 | 提案 → 批准/编辑后批准/拒绝/取消 → `active`；修订保留历史（`superseded`）、撤销不再召回；按 Work 过滤召回；笔记「提升为记忆」；概念卡 AI 摘要与用户复述分字段；`get_learner_memory` / `propose_memory_write` 工具；`/memories`（作品下拉、`concept_id`/含全局筛选、JSON/Markdown 导出与历史开关）、`/concepts`（作品筛选、出现位置展开并跳转阅读器）与阅读页记忆面板 |
| 笔记管理（EX5） | 可用 | `/notes` 页按书/章节/类型/来源/状态筛选（URL 持久化）、编辑、归档、彻底删除二次确认、`source_stale` 分组、提升为记忆；笔记仍只保存在本机 |
| 数据导出 | 可用 | `GET /api/v1/export`（`format=json` 或 `format=markdown`，`include_history`）带 `schema_version` 与非敏感 `settings`；AI 摘要/用户复述、AI 笔记/用户笔记分层；不含原书文件、源文件路径与密钥；`scripts/export_data.py` 支持 `--format`、`--include-history`、`--output` |
| MOBI 转换 | 可用（需配置 Calibre） | 非 DRM MOBI/PalmDOC 上传后经 Calibre 转换（参数数组、超时、取消、进程组终止）复用 EPUB Importer；`conversion_chain` 记录转换器版本；无 Calibre 返回 `CONVERTER_UNAVAILABLE`，DRM 明确拒绝；真实 Calibre 联调 `not_run` |
| 评测黄金集与基线 | 可用（离线框架；真实模型 `not_run`） | `evals/cases/*.yaml` 39 条人工标注 Case（九类别）；Direct LLM / Naive RAG / Full System 三组 Runner；`run_eval.py --model fake` 只做 `framework_only` 自检，`--model configured` 未配置模型时写 `not_run`，不填预期数字；报告在 `docs/eval_reports/` |
| 设置与数据去向 | 可用 | `/settings` 页与 `PUT /api/v1/settings`：LLM/Embedding provider、模型、base_url、密钥（不回显）与 Calibre 路径；写入 `data/settings.json`（0600）；隐私模式按当前配置推导（`data_sending_mode` 与五类数据去向）；索引状态与重建入口 |
| 运行轨迹 | 可用 | `/runs/:runId` 展示 `agent_events` 与图节点事件（简化 Trace）；会话面板运行中显示工具列表、SSE 断开降级轮询并提示重连，失败终态可重试 |

> 未实际运行或未实现的能力不会在 README 或评估报告中被标为已完成。

## 架构

```text
┌────────────────────────────┐
│ Browser (React + Vite)     │  书库 / 阅读器 / 笔记面板
└──────────────┬─────────────┘
               │ /api/v1
┌──────────────▼─────────────┐
│ FastAPI                    │  统一错误信封、request_id、OpenAPI
│ app/api/                   │
└──────┬──────────────┬──────┘
       │              │
┌──────▼───────┐  ┌───▼─────────────────────────────┐
│ services/    │  │ harness/                        │
│ 导入、检索    │  │ ModelGateway → ToolRuntime      │
│ 证据、笔记    │  │        └── AgentLoop            │
└──────┬───────┘  └───┬─────────────────────────────┘
       │              │ 只读工具调用
┌──────▼──────────────▼──────┐      ┌──────────────────────┐
│ SQLAlchemy + SQLite        │      │ LLM Provider（可选）  │
│ + FTS5 虚表 + 向量索引      │      │ OpenAI 兼容 / Anthropic│
└────────────────────────────┘      └──────────────────────┘
```

领域模型：

```text
Work ── Edition ── Document ── Section ── Block ── Span
                     │
                     └─ 文件 SHA-256 去重；Block 保留 parser_version 与来源位置
```

- `Block` 是正文的最小持久化单位，带规范化文本哈希与阅读顺序；
- `Span` 是引文的最小单位，主键由 `(block_id, start, end, source_role)` 确定性派生；
- 向量索引与 FTS 索引均可删除重建；Block 与 Span 的坐标必须稳定。

## 快速开始

环境要求：Python 3.12+、[uv](https://docs.astral.sh/uv/)、Node 22+（仅前端）。

```bash
git clone https://github.com/zyttt111/socratic-rag.git
cd socratic-rag

cp .env.example .env            # 可选：配置模型后才有 LLM 能力
uv sync --extra dev
uv run alembic upgrade head
uv run python scripts/dev.py    # http://127.0.0.1:8000 ，API 文档在 /docs
```

前端开发模式（另开终端）：

```bash
cd frontend
npm ci
npm run dev                     # http://localhost:5173，/api 代理到 8000
```

本地演示模式：`cd frontend && npm run build`，之后 FastAPI 直接托管 `frontend/dist`。

能力降级说明：

- 未配置 `MODEL_*`：阅读、笔记、检索照常可用，仅 Agent 能力不可用；
- 未配置 `EMBEDDING_*`：仅丧失语义召回，混合检索降级为精确检索；
- 未配置 `CALIBRE_CONVERTER_PATH`（或路径不可执行）：书库仍可上传与阅读 EPUB，MOBI 上传返回 `CONVERTER_UNAVAILABLE`，`/api/v1/capabilities` 的 `mobi=false`；
- `/api/v1/capabilities` 如实报告当前可用能力，不谎报。

## 配置

全部配置通过环境变量或 `.env` 读取，示例见 [.env.example](.env.example)。也可以在 `/settings` 页面修改 LLM/Embedding 与 Calibre 路径：改动写入 `data/settings.json`（权限 0600，只保存被覆盖的键），优先级为本地覆盖文件 > 环境变量 > `.env` > 默认值；删除该文件或传 `null` 即回退到环境变量/.env；该文件不进入导出与 Git。

| 变量 | 默认 | 说明 |
|---|---|---|
| `APP_HOST` / `APP_PORT` | `127.0.0.1` / `8000` | 默认只监听本机 |
| `APP_DATA_DIR` | `./data` | 书库、索引、日志与数据库目录（Git 忽略） |
| `CALIBRE_CONVERTER_PATH` | 空 | `ebook-convert` 可执行文件路径；留空则禁用 MOBI 导入，不影响 EPUB |
| `CONVERSION_TIMEOUT_SECONDS` | `120` | 单次 MOBI→EPUB 转换超时；超时终止进程组并报 `CONVERSION_FAILED` |
| `MODEL_PROVIDER` | 空 | `openai`（OpenAI 兼容协议）或 `anthropic` |
| `MODEL_NAME` / `MODEL_API_KEY` | 空 | 模型与密钥；密钥不回显、不进日志 |
| `MODEL_BASE_URL` | 空 | 可指向自托管兼容端点 |
| `EMBEDDING_PROVIDER` / `EMBEDDING_MODEL` | 空 | 语义检索配置；留空即禁用 |
| `EMBEDDING_BASE_URL` | `https://api.openai.com/v1` | 可指向 Ollama / vLLM / LM Studio 等 |
| `EMBEDDING_DIM` | `1536` | 与已有向量 manifest 不一致时要求重建索引 |
| `AGENT_MAX_STEPS` | `8` | Agent Loop 最大模型轮次 |
| `AGENT_MAX_TOOL_FAILURES` | `3` | 连续工具失败熔断阈值 |
| `TOOL_TIMEOUT_SECONDS` | `30` | 单次工具调用的分段超时 |
| `TOOL_RESULT_MAX_CHARS` | `30000` | 工具返回体上限，超限拒绝回填 |

## API 概览

全部业务端点位于 `/api/v1`，OpenAPI 文档在 `/docs`。

| 分组 | 端点 | 说明 |
|---|---|---|
| 健康 | `GET /health`、`GET /capabilities`、`GET/PUT /settings` | 迁移状态、能力探测、非敏感配置与数据发送模式；`PUT` 写 `data/settings.json` |
| 导入 | `POST /imports`、`GET /imports/{id}`、`POST /imports/{id}/retry`、`DELETE /imports/{id}` | 202 + 状态机 + 取消 |
| 书库 | `GET /works`、`GET /authors`、`GET /documents`、`GET /documents/{id}` | 按作者聚合、封面、质量报告 |
| 阅读 | `GET /documents/{id}/toc`、`GET /documents/{id}/sections/{sid}/blocks`、`GET /blocks/{id}` | keyset 分页，返回原文坐标 |
| 位置 | `PUT/GET /documents/{id}/position` | 跨刷新恢复 |
| 笔记 | `GET/POST /notes`、`GET/PATCH/DELETE /notes/{id}` | 锚点校验；默认归档而非物理删除 |
| 检索 | `POST /search/exact`、`/search/semantic`、`/search/hybrid` | 精确 / 语义 / RRF 混合 |
| 上下文与证据 | `POST /context/resolve`、`POST /context/concept-mentions`、`GET /blocks/{id}/neighbors`、`POST /spans`、`POST /evidence/packet` | 上下文工具与其 REST 形态 |
| 索引 | `POST /documents/{id}/reindex` | 重建精确与语义索引 |

错误响应统一为：

```json
{"error": {"code": "SPAN_INTEGRITY_ERROR", "message": "...", "request_id": "req_...", "details": {}}}
```

错误码来自 [DEVELOPMENT_SPEC.md](DEVELOPMENT_SPEC.md) 9.4 节，不返回堆栈。

## 测试与 CI

一条命令覆盖后端 lint + 测试与前端测试 + 构建：

```bash
uv run python scripts/check.py            # 全部
uv run python scripts/check.py --backend  # 仅 ruff + pytest
uv run python scripts/check.py --frontend # 仅 npm test + build
```

单独运行：

```bash
uv run pytest -q          # 502 passed（全部离线，不依赖真实模型）
uv run ruff check .
cd frontend && npm test   # 171 passed
```

CI 位于 [.github/workflows/ci.yml](.github/workflows/ci.yml)，执行与本地相同的单命令。

测试用书：`tests/fixtures/` 内含两本公共领域 EPUB（柏拉图《理想国》Jowett 英译节选、庄子《内篇》节选），来源、许可与结构特征见 [tests/fixtures/README.md](tests/fixtures/README.md)。夹具由脚本生成，重复生成字节一致。

## 仓库结构

```text
app/
  api/           FastAPI 路由与响应组装
  domain/        枚举、Pydantic 契约、Span 坐标校验
  repository/    SQLAlchemy 模型与查询；精确索引维护
  importers/     EPUB 解析、质量报告
  retrieval/     FTS 查询编译、Embedding、向量索引、上下文工具
  services/      导入、检索编排、证据、笔记、删除
  harness/       ModelGateway、ToolRuntime、事件、AgentLoop
  agent/         Prompt 与后续 Workflow 编排
frontend/        React + TypeScript + Vite 阅读学习界面
migrations/      Alembic 迁移
scripts/         dev / check / import_book / reindex 等
tests/           unit / integration / fixtures
evals/           黄金 Case（YAML）、三组 Runner、指标与报告脚本
```

`evals/cases/` 有 39 条人工标注 Case（九类别）；`uv run python evals/run_eval.py --model fake` 只做离线框架自检（`framework_only`），`--model configured` 需要配置真实模型，未配置时输出 `not_run` 报告，不填预期数字。报告写入 `docs/eval_reports/`。

## 关键设计

**Span 完整性与去重。** `spans` 的唯一写入口是 `app/services/evidence.py`：坐标由后端校验，`quote_hash` 现算，ID 由坐标确定性派生，重复物化返回同一行。检索路径本身不写 Span，只有显式读取证据时才物化。

**中文精确检索。** 实测 SQLite FTS5 的 `trigram` 分词器无法匹配 2 字中文查询，`unicode61` 又会把连续中文当作整段 token。本项目使用 `unicode61` + **CJK 2-gram 影子列**（索引与查询共用同一分词函数），Span 仍从原始 Block 文本切片。在两本夹具上，2-gram 方案对 98 个不同的 2 字子串全部命中。

**混合检索与降级。** 精确与语义两路结果用 RRF 合并；Embedding 未配置或语义索引未就绪时，响应明确降级为 `mode=exact` 并附带 `degraded_reason`，不会谎称使用了语义召回。

**工具运行时。** 每个工具调用在独立线程与独立数据库 Session 中执行，`started → executed` 两段分别计时；超时后迟到结果被丢弃，但幂等写库保留。`retryable` 由服务端错误表决定，完整性错误与参数错误永远不可重试。

**最小 Agent Loop。** 模型返回工具调用后，Loop 串行执行、回填 Observation、再次请求模型；连续工具失败达到阈值即熔断，每种检索策略在一次 Run 内最多失败一次，用户取消后不再发起模型调用。模型给出的最终文本被标记为未经结构与证据校验的草稿。

## 隐私与安全

- 默认仅监听 `127.0.0.1`，CORS 只允许本地 Origin；
- 书籍文件、会话、笔记、索引、记忆全部保存在本地 `data/` 目录（Git 忽略）；
- 调用云端模型或 Embedding 时，只发送完成当前任务所需的文本，不默认发送整本书、文件路径或笔记；
- 密钥只从本地环境、`.env` 或 `/settings` 写入的 `data/settings.json`（0600）读取，永不回显；落盘日志在写入前脱敏（包括异常堆栈）；
- 原始 HTML 不直接渲染到阅读器，避免书籍内容触发脚本；书内文本一律视为不可信数据；
- `/settings` 与底部状态栏显示当前数据发送模式（`data_sending_mode` 与 16.5 五类数据去向），按 Provider 配置只读推导；
- 导出默认不包含原书文件、源文件路径与密钥。

## 限制与路线图

明确不做：PDF / OCR、Multi-Agent 辩论、MCP 集成、多用户、云端同步、页码推断。没有来源页码时，界面不显示虚构页码。

后续方向：

1. 配置真实模型后运行 `evals/run_eval.py --model configured`，把真实评测数字写入 `docs/eval_reports/`；
2. 真实 Calibre 转换、真实模型端点联调与浏览器人工验收；
3. 完整 Trace 页（P1）与更细的 UX 打磨。

## 参与贡献

- 契约变化先改 [DEVELOPMENT_SPEC.md](DEVELOPMENT_SPEC.md)，再改代码；
- 新增逻辑需附离线测试，测试不得依赖真实模型或真实书籍；
- 提交前运行 `uv run python scripts/check.py`；
- 每个变更保持单一主题，便于回滚。

## 许可

本项目使用 MIT 许可，见 [LICENSE](LICENSE)。演示与测试用书必须是公共领域或授权明确的文本，仓库内的夹具仅含公共领域内容。
