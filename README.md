# philosophy-reader

> 本地优先的哲学原著精读 Agent：**陪读，不替读**。
>
> Canonical Book Store + 证据约束 Agent Loop + 经验证的学习记忆。开发基线见 [DEVELOPMENT_SPEC.md](DEVELOPMENT_SPEC.md)。

![status](https://img.shields.io/badge/status-Gate%20B%20in%20progress-orange)

## 这个项目解决什么

通用 AI 陪读哲学原著时有四类硬伤：编造"风格很像原文"的句子、不知道你读到哪一版哪一段、把原文/译者注/AI 解释混在一起、错误回答被写进长期记忆。本项目用程序而不是 Prompt 保证：

- **直接引文只能来自书库文本坐标**。模型只返回 `span_id`，后端按 `Block[start:end]` 截取并校验 `sha256`，校验失败即拒答。
- **定位到书 → 版本 → 章节 → 段落**。答案里的每条引文都能点击跳回并高亮原文。
- **三种教学模式**：`locate`（概念在哪里定义）、`close_read`（连续句读前后文）、`socratic`（分级提示先问后答）。
- **记忆需确认**。AI 只能提交提案，用户批准后才进入召回；可撤销、可导出，AI 摘要与你的复述始终分开。

明确不做：PDF/OCR、Multi-Agent 辩论、MCP、多用户、云端同步、页码推断（见 spec 3.3）。

## 当前进度

| 阶段 | 状态 |
|---|---|
| Day 0 骨架：配置 / 错误信封 / 健康检查 / 首个迁移 / 前端选区模块 | 已完成 |
| M0 工程基线：ruff 清零、结构化日志与密钥脱敏、两本 Fixture、一键检查与 CI | 已完成 |
| M1 EPUB 结构解析：SHA-256、ZIP 安全、OPF/Spine/Nav/NCX、目录树与阅读顺序分离、Block 候选 | 已完成，64 后端测试 + 6 前端测试通过 |
| Gate A 第 1 周：Import Job、TOC/Block API、阅读器（M2–M5） | 已完成，验收记录见 `docs/M5_GATE_A_STATUS.md`；`gate-a` 标签延后到 Gate B 完成时一并处理 |
| Gate B 第 2 周：FTS5 + 向量 + 工具契约 + Agent Loop + SSE | 进行中：M6 精确检索、M7 向量/Hybrid、M8 上下文/EvidencePacket、M9 模型网关/工具运行时/事件、M10 最小 Agent Loop 已完成（记录见 `docs/M6_EXACT_SEARCH_DESIGN.md`、`docs/M7_VECTOR_HYBRID_DESIGN.md`、`docs/M8_CONTEXT_EVIDENCE_DESIGN.md`、`docs/M9_MODEL_TOOL_RUNTIME_DESIGN.md`、`docs/M10_AGENT_LOOP_DESIGN.md`）；M11 Study API/SSE 未开始 |
| Gate C 第 3 周：LangGraph 学习闭环、三种教学模式、记忆确认、MOBI | 未开始 |
| Gate D 第 4 周：黄金问题集、基线对比、安全回归、演示 | 未开始 |

评估报告在 `docs/eval_reports/`；**未实际运行的一律标 `not_run`，不填预期数字。**

## 快速开始

```bash
cp .env.example .env            # 配置 MODEL_* 后才有 LLM 能力；密钥不会写入日志
uv sync --extra dev
uv run alembic upgrade head
uv run python scripts/dev.py    # http://127.0.0.1:8000  → /docs 看 API
```

前端开发模式：

```bash
cd frontend
npm install
npm run dev        # http://localhost:5173，/api 代理到 8000
```

本地演示模式：先 `npm run build`，FastAPI 会直接托管 `frontend/dist`。

> 未配置模型或 Calibre 时，应用照常启动，只降级对应能力；`/api/v1/capabilities` 会如实报告。

## 检查与 CI

```bash
uv run python scripts/check.py            # ruff + pytest + 前端 test + build
uv run python scripts/check.py --backend  # 只跑后端（前端依赖未安装时使用）

# 只解析 EPUB 并打印结构摘要 / 质量报告，不写数据库
uv run python scripts/import_book.py tests/fixtures/plato_republic_jowett_excerpt.epub --dry-run
```

CI 在 `.github/workflows/ci.yml` 中执行同一命令，口径与本地一致。
结构化日志写入 `data/logs/app.jsonl`（JSONL，带 `request_id`/`run_id`），密钥在落盘前脱敏。
Gate A 的两本测试 EPUB 位于 `tests/fixtures/`，来源与许可见该目录 `README.md`。

## 技术栈

| 层 | 选型 | 理由 |
|---|---|---|
| 后端 | FastAPI + Pydantic v2 | 类型化 API 与 LLM 结构化输出共用校验 |
| 存储 | SQLite + SQLAlchemy 2.x + Alembic | 单用户、零运维；迁移显式可审计 |
| 精确检索 | SQLite FTS5（CJK 2-gram 影子列 + `unicode61`） | 实测 jieba 粒度不一致会漏召回；2-gram 98/98 命中（spec A.1、A.6） |
| 向量检索 | 可替换的 `VectorIndex` Protocol（默认 numpy 暴力检索） | 万级 Block 足够；sqlite-vec 作为可选后端 |
| 书籍解析 | EbookLib + lxml；MOBI 走 Calibre `ebook-convert` | 不绕过 DRM，不自研 MOBI 解码 |
| Agent | 自建 Python Harness + LangGraph 学习图 | Loop 可单测，图只负责编排与证据门禁 |
| 前端 | React + TypeScript + Vite | 三栏阅读器、DOM 选区偏移、SSE 状态 |
| 测试 | Pytest + Vitest | 离线可跑，不依赖真实模型 |

## 仓库结构

```text
app/            API、领域契约、持久化、导入、检索、Harness、LangGraph、服务
frontend/       React 阅读学习界面
evals/          黄金问题集与 Direct LLM / Naive RAG / Full System 基线
migrations/     Alembic 迁移（初始版本 0001）
scripts/        dev.py / import_book.py / export_data.py
tests/          unit / integration / fixtures / golden
data/           运行时数据（Git 忽略）：originals converted indexes logs app.db
```

## 数据与隐私

- 服务默认只监听 `127.0.0.1`；CORS 只允许本地 Origin。
- 书籍、会话、记忆、索引全部本地；调用云端模型时只发送完成当前任务所需文本。
- 密钥只从 `.env` 或环境变量读取，不出现在日志、Trace、导出或 API 响应。

## 旧版本

上一版"苏格拉底 + 哲学家辩论 + 知识图谱"的 demo 已冻结在 git tag **`v0.1-legacy`**，不再维护。
旧本地数据（原著 PDF、Qdrant 索引、旧记忆库、YAML 档案）已移到仓库之外的本地归档目录（不在 Git 内），需要对照或迁移时在本地工作区查看。

## 许可

MIT（见 `LICENSE`）。演示用书籍必须是公共领域或授权明确的文本。
