# 哲学原文精读 Agent：产品与技术开发主文档

> 文档状态：开发基线 v1.0  
> 开发周期：4 周  
> 核心语言：Python  
> 运行方式：本地优先、单用户、浏览器访问  
> 主要参考：LangChain、LangGraph、pi-mono、DeepSeek Harness  
> 项目代号：`philosophy-reader`（可替换，但全仓库统一）

本文档同时承担四种职责：产品需求文档、技术架构文档、模块开发契约、四周实施计划。开发时应以本文档中的 **P0 范围、核心数据不变量、工具契约和验收标准** 为准，避免在实现过程中扩张为通用聊天平台。

## 0. 如何结合 Claude 使用本文档

### 0.1 推荐工作方式

1. 将本文档放在仓库根目录，命名为 `DEVELOPMENT_SPEC.md`。
2. 每个开发任务只要求 Claude 实现一个垂直切片，不要一次要求“完成整个项目”。
3. 每次任务开始前，让 Claude 阅读：本文档、当前目录树、相关数据契约、已有测试。
4. 要求 Claude 先列出“将修改的文件、公开接口、数据库迁移、测试方案”，确认后再写代码。
5. 每个任务完成后必须运行测试，并给出实际命令、结果、未完成项；禁止声称未运行的测试已经通过。
6. 架构变化必须先更新本文档，再修改代码；不允许悄悄改变工具返回结构或引用规则。
7. 每天形成一个可提交增量。优先保持主分支可运行，不用长期悬挂的大分支。

### 0.2 给 Claude 的固定约束

- 主要业务、Agent、导入、检索、评测均使用 Python。
- 不虚构模型 API、库参数、书籍页码、哲学原文或评测结果。
- 所有直接引文必须来自数据库中的文本坐标，不能由 LLM 自由补写。
- 所有 LLM 结构化输出必须使用 Pydantic 校验。
- 核心流程失败时应显式降级或拒答，不能返回伪成功。
- 测试不得只测 Mock；每周至少保留一条真实组件集成路径。
- 不上传用户书籍、会话和记忆到 Git；演示数据使用公共领域或许可明确的文本。
- 不为追求“Agent 感”引入 Multi-Agent；四周内保持单 Agent、受控 Workflow。

### 0.3 文档优先级

发生冲突时按以下顺序处理：

1. 引用真实性与原文坐标不变量；
2. 数据安全、用户书籍和记忆可导出；
3. P0 端到端验收；
4. 本文档明确的数据契约；
5. UI 美观和扩展功能；
6. 临时实现便利性。

---

## 1. 一页式项目定义

### 1.1 用户痛点

直接让通用 AI 学习《纯粹理性批判》《先验唯心论体系》等哲学原著时，经常出现：

- 模型生成“风格很像原文、实际不存在”的句子；
- 上传孤立段落后，模型不知道作品、译本、章节和前后文；
- 普通 RAG 将书籍切碎，丢失目录、连续段落、脚注和版本信息；
- 模型将作者原文、译者说明、研究者解释和自己的推断混为一谈；
- 回答中的页码、章节或“首次定义位置”无法复核；
- 错误回答被写入长期记忆，在后续学习中反复出现。

### 1.2 产品定义

构建一个本地启动的哲学原著精读 Agent。用户导入 EPUB 或非 DRM MOBI 文件，系统建立保留章节、段落、注释和文本坐标的本地书库。用户在阅读器中选中文本或段落并提问，Agent 通过受控工具检索真实证据，完成文本定位、连续句读、概念解释和理解检查。所有直接引文都可点击跳回原文，概念卡与学习记忆带来源、验证状态和撤销能力。

### 1.3 四周后的核心演示

必须能够完整演示以下流程：

```text
启动本地服务
→ 上传 EPUB 或 MOBI
→ 查看解析报告和目录
→ 打开书籍并选中一个段落
→ 询问“这个概念在这里是什么意思？”
→ Agent 调用检索与原文读取工具
→ 返回解释、真实引文、版本与章节位置
→ 点击引文跳回并高亮原文
→ 继续要求“往下精读，但先向我提问”
→ 保存一张概念卡和一条学习者记忆提案
→ 用户确认写入
→ 重启应用
→ 恢复原书、当前位置、概念卡和学习记录
```

### 1.4 一句话技术定位

> Canonical Book Store＋Evidence-Constrained Agent Loop＋Verified Learning Memory，而不是普通 Chunk RAG。

---

## 2. 问题机理与工程对策

| 故障 | 根因 | 本项目的工程对策 |
|---|---|---|
| 虚构原文 | LLM 按语言概率补全，不是引文数据库 | 模型只返回 `span_id`，程序按坐标截取引文 |
| 不知道段落位置 | 上传内容缺少版本与位置元数据 | 从阅读器发起问题，自动携带文档、章节、段落锚点 |
| 上下文误读 | 固定 Chunk 切断论证 | `read_neighbors` 读取连续段落与章节标题链 |
| 页码虚构 | 电子书页码不稳定，标准引用需版本支持 | 内部坐标为主；纸质页码和标准引用无数据则留空 |
| 概念定义找错 | 语义相似段落不等于定义段 | 精确检索、向量检索、结构过滤与定义判定分开 |
| 来源身份混淆 | 原文、译者注、研究和 AI 混入同一回答 | 所有证据与回答声明 `source_role` 和 `claim_type` |
| 幻觉进入记忆 | 自动保存所有 AI 输出 | 记忆提案、证据检查、用户确认、撤销与替代机制 |
| 无证据仍作答 | Prompt 没有强制停止条件 | 证据门禁、有限重试、明确 `insufficient_evidence` |

### 2.1 必须承认的边界

- 系统可以通过程序设计避免“伪造直接引文”，不能保证所有哲学解释都正确。
- 引文存在不等于引文足以支持解释，仍需证据充分性评估和人工抽检。
- 本地解析不等于完全离线；使用云端模型时，发送给模型的内容会离开本机。
- EPUB／MOBI 若没有纸质页码或标准引用标记，系统不能自动创造这些定位。
- 四周版本不支持 DRM 解密、扫描 PDF、复杂版面 OCR 和学术级自动版本校勘。

---

## 3. 四周范围与验收标准

### 3.1 P0：必须完成

| 模块 | P0 内容 |
|---|---|
| 本地书库 | 导入 EPUB；通过 Calibre 转换非 DRM MOBI；文件去重；解析状态与错误报告 |
| 文本结构 | 作品、版本、文档、章节、段落、文本坐标；目录与阅读顺序 |
| 阅读器 | 目录、正文、当前段落、选中文本、前后导航、证据高亮 |
| 检索 | 关键词检索、向量检索、混合排序、按文档／章节过滤 |
| Agent Loop | 有限步数、工具调用、结构化事件、超时、取消、错误处理 |
| LangGraph | 学习流程状态图、证据门禁、有限重试、人工确认节点 |
| 证据回答 | 文本定位、段落精读、概念解释；引文由后端渲染；无证据拒答 |
| 教学 | `locate`、`close_read`、`socratic` 三种模式；分级提示 |
| 记忆 | 概念卡、用户复述、未决问题；提案、确认、拒绝、撤销、导出 |
| 前后端 | 书库页、三栏阅读学习页、记忆页、设置页、运行状态展示 |
| 可观测性 | 本地事件日志，记录模型、工具、证据、错误、Token／延迟（可获取时） |
| 质量 | 单元测试、集成测试、黄金问题集、直接 LLM／朴素 RAG 基线、最终验收报告 |

### 3.2 P1：时间充足才做

- 运行 Trace 的可视化页面；
- 概念出现时间线和简单概念关系图；
- Markdown／Anki 复习导出；
- 更精细的学习掌握度；
- 同作品第二版本的简单段落对照；
- 本地 Embedding 与本地 LLM 的额外适配。

### 3.3 明确不做

- PDF／扫描件 OCR；
- Multi-Agent 辩论；
- 模型微调；
- MCP Server；
- 多用户、登录、云同步；
- 通用网页搜索和自动抓取学术资料；
- 自动学术标准页码推断；
- 大型知识图谱、复杂论证图编辑器；
- 移动端和桌面安装包。

### 3.4 延期时的砍功能顺序

从先到后砍：

1. Trace 可视化，仅保留结构化日志；
2. Anki 导出，仅保留 JSON／Markdown；
3. 概念关系图，仅保留概念出现列表；
4. 本地模型适配，仅保留一个可用云端 Provider；
5. 第二版本对照；
6. 高级 UI 动画与美化。

不得砍：真实引文机制、文本坐标、证据门禁、记忆确认、核心测试和端到端演示。

### 3.5 最终验收门槛

- [ ] 全新环境按 README 可启动。
- [ ] 一本测试 EPUB 可导入、阅读、检索，目录顺序正确。
- [ ] 非 DRM MOBI 在配置 Calibre 后可转换并复用导入流程。
- [ ] 所有直接引文都能点击跳回并高亮原文。
- [ ] 自动测试证明：模型伪造 `span_id` 时不会输出引文。
- [ ] 自动测试证明：证据不足时系统返回明确的不可定位状态。
- [ ] 连续句读能够读取前后段，而不是只读取孤立 Chunk。
- [ ] 重启后会话、当前位置和已确认记忆仍在。
- [ ] 未确认的 AI 概念卡不会作为已验证事实召回。
- [ ] 黄金问题集和基线脚本可重复运行，报告不编造结果。
- [ ] README 写明架构、数据流、限制、评测和演示步骤。

---

## 4. 用户与核心任务

### 4.1 目标用户

第一版只服务单用户：正在系统阅读哲学原著，希望获得可复核解释和持续学习记录的研究型学习者。

### 4.2 核心用户故事

1. 作为学习者，我希望导入自己的电子书，并看到解析失败原因，而不是静默丢内容。
2. 作为学习者，我希望从当前段落提问，让 AI 明确知道我正在读哪本书、哪个版本和哪一段。
3. 作为学习者，我希望每条直接引文都能回到原书，不接受模型自行补写。
4. 作为学习者，我希望查找一个概念的定义位置，并区分“定义”“使用”“研究者解释”。
5. 作为学习者，我希望 AI 按连续文本句读，必要时补充前后文与注释。
6. 作为学习者，我希望先被提问和提示，再看到完整解释。
7. 作为学习者，我希望保存自己的理解与误解，而不是让 AI 的输出覆盖我的笔记。
8. 作为学习者，我希望查看、修改、拒绝和删除 AI 建议保存的记忆。
9. 作为开发者，我希望看到每次工具调用和失败原因，从而调试 Agent，而非只看到最终回答。

### 4.3 三类问题必须走不同策略

| 模式 | 用户问题示例 | 主要目标 |
|---|---|---|
| `locate` | “这个概念在哪里被定义？” | 找到候选位置，展示原文和判定依据 |
| `close_read` | “逐句解释当前段，再继续下一段。” | 保留连续上下文，逐句释义和论证提示 |
| `socratic` | “先别给答案，根据我的理解追问。” | 评估用户回答，分级提示，记录误解 |

---

## 5. 总体架构与技术选型

### 5.1 架构图

```text
┌──────────────────────────────────────────────────────────┐
│ Local Web UI                                             │
│ Library │ Reader │ Study Chat │ Evidence │ Memory │ Runs │
└──────────────────────────┬───────────────────────────────┘
                           │ REST + SSE
┌──────────────────────────▼───────────────────────────────┐
│ FastAPI Application                                      │
│ Import API │ Book API │ Study API │ Memory API │ Config  │
└───────────────┬───────────────────────┬──────────────────┘
                │                       │
┌───────────────▼─────────────┐ ┌───────▼──────────────────┐
│ Ingestion Pipeline          │ │ Study Runtime            │
│ Detect / Convert / Parse    │ │ Agent Loop + LangGraph   │
│ Canonical Blocks / QC       │ │ Tool Runtime / Policies  │
└───────────────┬─────────────┘ └───────┬──────────────────┘
                │                       │
┌───────────────▼───────────────────────▼──────────────────┐
│ Domain Services                                          │
│ Book Repository │ Retrieval │ Evidence │ Memory │ Events │
└───────────────┬───────────────────────┬──────────────────┘
                │                       │
┌───────────────▼─────────────┐ ┌───────▼──────────────────┐
│ Local Data                  │ │ Model Gateway            │
│ SQLite / FTS5 / Files       │ │ Chat / Embedding Provider│
│ Vector Index / Logs         │ │ Structured Output        │
└─────────────────────────────┘ └──────────────────────────┘
```

### 5.2 技术栈基线

| 层 | 选型 | 理由 |
|---|---|---|
| Python 项目 | `uv`、Python 3.12 | 本地依赖和锁定文件管理 |
| Web 后端 | FastAPI | 类型化接口、流式响应和本地服务 |
| 数据契约 | Pydantic v2 | LLM 输出、工具和 API 共用校验 |
| ORM | SQLAlchemy 2.x＋Alembic | 明确迁移，避免隐式建表 |
| 主数据库 | SQLite | 单用户、低运维、易备份 |
| 关键词检索 | SQLite FTS5 | 本地精确检索 |
| 向量检索 | `sqlite-vec`；若落地受阻则独立本地向量库 | 保持本地优先，接口隔离以便替换 |
| EPUB | EbookLib＋lxml／BeautifulSoup | EPUB 包和 XHTML 分工解析 |
| MOBI | 外部 Calibre `ebook-convert` | 避免自研 MOBI 解码器 |
| Agent 组件 | LangChain | 模型、Embedding 与工具适配 |
| Workflow | LangGraph | Checkpoint、状态图、人工中断 |
| Harness | 自建薄层 | 控制 Agent Loop、事件、工具错误和取消 |
| 测试 | Pytest、HTTPX TestClient | 单元与 API 集成测试 |
| 质量工具 | Ruff、基于实际收益选择 mypy | 静态检查与格式统一 |
| 前端 | 见 5.3 | 四周内优先可用性 |
| 本地观测 | JSONL 事件＋SQLite 查询 | 无外部服务也可调试 |

### 5.3 前端策略

推荐默认方案：**React＋TypeScript＋Vite，构建后由 FastAPI 提供静态文件**。Agent、API、书籍解析、检索与测试全部是 Python；前端仅负责阅读与学习交互。这样更适合实现三栏阅读器、文本选择、证据跳转和 SSE 状态。

若开发者前端经验不足，可将第一周 UI 降为 Jinja2＋HTMX，但必须保持相同 API 契约，第二周再评估是否迁移。不要同时维护两套前端。

### 5.4 从参考项目吸收什么

- **LangChain**：模型与工具适配，不让通用 Document／Chunk 模型取代领域模型。
- **LangGraph**：宏观流程、Checkpoint、证据门禁、人工确认，不把所有函数都变成图节点。
- **pi-mono**：小 Agent Loop、少工具、Provider 抽象、扩展按需加载；不依赖其 TypeScript Runtime。
- **DeepSeek Harness**：Importer、Retriever、Exporter、Teaching Policy 的插件边界；核心坐标与证据校验不插件化。其 Developer Preview 状态意味着本项目不将其作为硬运行时依赖。

### 5.5 仓库结构

```text
philosophy-reader/
├── DEVELOPMENT_SPEC.md
├── pyproject.toml
├── uv.lock
├── README.md
├── .env.example
├── alembic.ini
├── migrations/
├── app/
│   ├── main.py
│   ├── config.py
│   ├── domain/
│   │   ├── works.py
│   │   ├── blocks.py
│   │   ├── evidence.py
│   │   ├── concepts.py
│   │   ├── learning.py
│   │   └── events.py
│   ├── importers/
│   │   ├── base.py
│   │   ├── epub.py
│   │   ├── mobi.py
│   │   ├── html_blocks.py
│   │   └── quality.py
│   ├── repository/
│   │   ├── db.py
│   │   ├── books.py
│   │   ├── spans.py
│   │   ├── sessions.py
│   │   └── memories.py
│   ├── retrieval/
│   │   ├── exact.py
│   │   ├── semantic.py
│   │   ├── hybrid.py
│   │   └── context.py
│   ├── harness/
│   │   ├── model_gateway.py
│   │   ├── tool_runtime.py
│   │   ├── agent_loop.py
│   │   ├── cancellation.py
│   │   └── events.py
│   ├── agent/
│   │   ├── state.py
│   │   ├── study_graph.py
│   │   ├── output.py
│   │   └── prompts/
│   ├── services/
│   │   ├── evidence.py
│   │   ├── citation_renderer.py
│   │   ├── teaching.py
│   │   └── memory.py
│   └── api/
│       ├── imports.py
│       ├── books.py
│       ├── study.py
│       ├── memories.py
│       └── settings.py
├── frontend/
│   ├── src/
│   │   ├── pages/
│   │   ├── components/
│   │   ├── api/
│   │   └── stores/
│   └── package.json
├── evals/
│   ├── cases/
│   ├── baselines/
│   ├── metrics.py
│   └── run_eval.py
├── tests/
│   ├── unit/
│   ├── integration/
│   ├── fixtures/
│   └── golden/
├── scripts/
│   ├── dev.py
│   ├── import_book.py
│   └── export_data.py
└── data/                     # Git 忽略
    ├── originals/
    ├── converted/
    ├── indexes/
    ├── logs/
    └── app.db
```

---

## 6. Canonical Book Store 与核心数据契约

### 6.1 核心原则

1. **原文与索引分离**：Canonical Book Store 是事实源，FTS 和向量索引均可重建。
2. **文本块不可随意改写**：导入完成后，Block 文本拥有稳定 ID 和哈希。
3. **坐标指向不可变文本**：Span 的 `start`、`end` 基于 Block 的规范化正文。
4. **位置体系分层**：内部坐标必备，EPUB 来源位置可选，纸质页码和标准引用可选。
5. **Work／Edition／Document 分离**：同一作品可有多个译本，每个版本可有多个上传文件。
6. **解析规范化必须可追踪**：保存 parser 版本、转换链和文本哈希。

### 6.2 核心实体

```python
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal
from pydantic import BaseModel, Field


class SourceRole(StrEnum):
    PRIMARY_TEXT = "primary_text"
    TRANSLATOR_NOTE = "translator_note"
    SECONDARY_INTERPRETATION = "secondary_interpretation"
    AI_INTERPRETATION = "ai_interpretation"
    LEARNER_NOTE = "learner_note"


class BlockType(StrEnum):
    PARAGRAPH = "paragraph"
    HEADING = "heading"
    FOOTNOTE = "footnote"
    ENDNOTE = "endnote"
    QUOTE = "quote"
    TABLE = "table"
    OTHER = "other"


class EvidenceSpan(BaseModel):
    id: str
    document_id: str
    block_id: str
    start: int = Field(ge=0)
    end: int = Field(ge=0)
    quote_hash: str
    source_role: SourceRole = SourceRole.PRIMARY_TEXT


class ReadingAnchor(BaseModel):
    work_id: str
    edition_id: str
    document_id: str
    section_id: str
    block_id: str
    selection_start: int | None = None
    selection_end: int | None = None


class SourceLocator(BaseModel):
    spine_href: str | None = None
    dom_path: str | None = None
    printed_page: str | None = None
    canonical_reference: str | None = None
    extra: dict[str, Any] = {}


class Claim(BaseModel):
    text: str
    claim_type: Literal[
        "textual_fact", "commentator_view", "ai_interpretation", "open_question"
    ]
    evidence_span_ids: list[str]


class StudyAnswer(BaseModel):
    status: Literal["answered", "insufficient_evidence", "needs_user_input"]
    claims: list[Claim]
    teaching_prompt: str | None = None
    unresolved_issues: list[str] = []
```

### 6.3 数据表职责

| 表 | 关键字段 | 职责 |
|---|---|---|
| `works` | `id,title,author,language` | 抽象作品 |
| `editions` | `id,work_id,translator,publisher,pub_date,isbn,language,citation_scheme` | 具体版本 |
| `documents` | `id,edition_id,file_hash,file_format,source_path,parser_version,conversion_chain,status` | 上传文件及解析状态 |
| `sections` | `id,document_id,parent_id,title,reading_order,source_href` | 目录树与章节 |
| `blocks` | `id,section_id,text,text_hash,reading_order,block_type,source_locator_json` | 稳定文本块 |
| `block_links` | `id,source_block_id,target_block_id,link_type` | 脚注、尾注和内部引用 |
| `spans` | `id,block_id,start,end,quote_hash,source_role,created_by_run_id` | 可复用证据坐标 |
| `concepts` | `id,work_id,canonical_name,aliases_json,status` | 概念主体 |
| `concept_mentions` | `id,concept_id,span_id,mention_kind,verification_status` | 概念出现、定义或限定 |
| `study_sessions` | `id,user_anchor_json,mode,created_at,updated_at` | 学习会话 |
| `study_runs` | `id,session_id,status,model_name,prompt_version,started_at,ended_at,error_code` | 一次 Agent 执行 |
| `agent_events` | `id,run_id,sequence,event_type,payload_json,created_at` | 有序事件日志 |
| `memory_proposals` | `id,run_id,memory_type,payload_json,evidence_json,status` | 待确认记忆 |
| `memories` | `id,memory_type,status,payload_json,evidence_json,supersedes_id,created_at,updated_at` | 正式记忆 |
| `review_items` | `id,memory_id,due_at,state_json` | 可选复习项 |

### 6.4 必须写成测试的数据不变量

- `0 <= span.start < span.end <= len(block.text)`。
- `sha256(block.text[span.start:span.end]) == span.quote_hash`。
- Block 更新时不得静默保留旧 Span；应使旧 Span 失效并重建索引。
- 任何 `EvidenceSpan` 必须能解析到唯一 Document 和 Block。
- `printed_page` 和 `canonical_reference` 没有来源时保持 `null`。
- 向量索引删除后，书籍、原文和证据仍可完整使用。
- `memory_proposals.status != approved` 时，不进入已验证记忆检索。
- AI 解释不能覆盖原文；用户笔记不能覆盖 AI 原始输出，应形成修订记录。

---

## 7. 书籍导入模块

### 7.1 导入状态机

```text
uploaded
→ detecting
→ converting（仅 MOBI）
→ parsing
→ awaiting_metadata（作品／版本信息不足时）
→ indexing
→ ready

任何阶段均可进入 failed；用户可重试 failed job。
取消后进入 cancelled，重启服务时将异常的 running 标记为可恢复或 failed。
```

新增 `import_jobs` 表：`id,document_id,status,stage,progress,error_code,error_detail,created_at,updated_at`。`error_detail` 仅本地保存，API 返回可理解的用户消息和可定位日志编号。

### 7.2 Importer 接口

```python
from pathlib import Path
from typing import Literal, Protocol

from pydantic import BaseModel, Field

from app.domain.enums import BlockType


class BookImportError(Exception):
    """导入失败；code 来自 9.4 错误码表。可重试与否由 code 决定。"""


class TocNode(BaseModel):
    title: str
    href: str | None = None       # OPF 相对路径，已去掉 fragment
    fragment: str | None = None
    order: int                    # TOC 先序遍历序号
    children: list["TocNode"] = Field(default_factory=list)


class ParsedSection(BaseModel):
    id: str
    parent_id: str | None = None  # M1 按 Spine 平铺，分组节点在 TOC 中
    title: str
    reading_order: int
    source_href: str | None = None
    toc_order: int | None = None


class ParsedBlock(BaseModel):
    id: str
    section_id: str
    reading_order: int
    block_type: BlockType
    text: str
    text_hash: str
    source_locator: dict           # spine_href / dom_path / xpath


class ParsedLink(BaseModel):
    source_block_id: str
    source_spine_href: str
    target_spine_href: str | None = None   # 外部链接为 None
    target_fragment: str | None = None
    target_block_id: str | None = None
    link_type: str                 # footnote / reference / external


class ParsedBook(BaseModel):
    document_id: str               # 由文件 SHA-256 派生，可复现
    file_hash: str
    title: str
    author: str | None = None
    language: str | None = None
    rights: str | None = None
    source_note: str | None = None
    toc: list[TocNode]             # 目录树，顺序与 Spine 分开
    toc_source: Literal["nav", "ncx", "spine"]
    sections: list[ParsedSection]  # 每个正文 Spine 单元一个
    blocks: list[ParsedBlock]
    links: list[ParsedLink]
    stats: dict[str, int]          # section/block/image/table 计数
    quality: ImportQualityReport   # 真实解析得到的质量事实
    warnings: list[str]


class BookImporter(Protocol):
    def supports(self, path: Path) -> bool: ...
    def parse(self, path: Path) -> ParsedBook: ...
```

M1 的两条建模约定：

- `sections` 按 Spine 平铺；TOC 中的分组节点（如仅有标题、无 href 的"Book VII"）只存在于
  `toc` 树。M3 持久化前必须在 spec 6.3 明确：目录树存 `toc_json`，还是把分组节点也建成
  `sections`（后者需要解决 `(document_id, reading_order)` 唯一约束）。
- Block ID 由 `sha256(document_id + spine_href + dom_path + text_hash)` 取前 32 位十六进制；
  `document_id` 由源文件 SHA-256 派生，因此同一文件重复导入得到相同 ID。

MOBI Importer 的职责只是安全调用转换器并返回转换后的 EPUB 路径；真正的书籍结构解析只能由 EPUB Importer 负责，避免两套正文逻辑。

### 7.3 EPUB 解析步骤

1. 计算源文件 SHA-256；相同文件直接返回已有 Document，不重复导入。
2. 校验 ZIP 结构，防止路径穿越和异常大文件。
3. 读取 Container、OPF、Spine、Manifest、Nav／NCX。
4. 按 Spine 确定正文阅读顺序，目录顺序与阅读顺序分别保存。
5. 逐 XHTML 提取标题、正文段、引用、注释、表格。
6. 为每个 Block 保存 `spine_href`、可重建的 DOM 路径和顺序。
7. 解析内部链接，尽量建立正文与脚注／尾注关系。
8. 执行保守文本规范化：合并明确空白，不随意删字、不改标点、不做繁简转换。
9. 计算 Block 文本哈希，写入 Canonical Store。
    - Block ID 由 `sha256(document_id + spine_href + dom_path + text_hash)` 派生并截断，
      保证同一输入可复现；重复导入同一文件时命中已有 Document，不重新分配 ID。
10. 建立 FTS 和向量索引；索引失败不应破坏已解析正文。
11. 输出解析质量报告，进入 `ready` 或带警告的 `ready`。

### 7.4 解析质量报告

```json
{
  "section_count": 0,
  "block_count": 0,
  "empty_sections": [],
  "duplicate_blocks": [],
  "unmatched_toc_items": [],
  "orphan_notes": [],
  "unhandled_html_tags": {},
  "image_count": 0,
  "table_count": 0,
  "index_status": "pending",
  "warnings": []
}
```

报告中的数值必须来自实际解析，不使用占位数字冒充结果。

### 7.5 MOBI 转换契约

- 启动时检测 `ebook-convert` 是否存在；不存在时 EPUB 功能仍可使用。
- 设置中允许用户配置 Calibre 可执行文件路径。
- 使用参数数组调用子进程，禁止 shell 拼接用户文件名。
- 设置转换超时、输出目录和进程取消。
- 保存 `mobi -> epub` 的转换链、转换器版本和警告。
- 明确拒绝或报错 DRM 文件，不尝试绕过。

### 7.6 导入模块完成定义

- 一个含多级目录和脚注的测试 EPUB 能保留阅读顺序。
- 同一文件重复上传不会生成两份 Document。
- 损坏 EPUB、空 EPUB、缺失 NCX、异常 HTML 均有测试。
- 原文不会被简单拼接为一个失去结构的大字符串。
- 解析报告可从前端查看。
- MOBI 未配置 Calibre 时返回可操作错误，不影响其他功能。

---

## 8. 检索与证据组装

### 8.1 检索不是单一向量查询

每次检索根据任务组合四路信息：

```text
A. 当前阅读锚点：当前段、邻段、章节标题链
B. 精确检索：术语、别名、原词、短句
C. 语义检索：寻找不同措辞的相关段落
D. 结构过滤：作品、版本、章节、Block 类型、来源身份
```

向量检索只负责候选召回，不直接拥有最终引用权。所有候选必须回到 Block 和 Span。

### 8.2 Hybrid Retriever 输入输出

```python
class RetrievalQuery(BaseModel):
    query: str
    document_id: str
    section_id: str | None = None
    source_roles: list[SourceRole] = [SourceRole.PRIMARY_TEXT]
    limit: int = 8


class RetrievalHit(BaseModel):
    block_id: str
    span_id: str | None = None   # 见下方说明
    match_start: int | None = None  # 精确命中在 Block 文本中的字符区间
    match_end: int | None = None
    section_path: list[str]
    exact_rank: int | None = None
    semantic_rank: int | None = None
    combined_score: float
```

`span_id` 在检索阶段可以为 `None`：M6 精确命中可先生成候选区间，M7 语义命中默认整 Block；
真正被回答引用的 Span 由 CitationRenderer 持久化。若实现选择"命中即建 Span"，则在此处回填 ID。
无论采用哪种方式，`exact_text` 都只能由 Repository 按坐标生成，不来自检索结果或模型。

第一版使用 Reciprocal Rank Fusion 合并两路排序，避免直接比较 FTS 分数与向量距离。`rrf_k`、两路权重和召回数量写入配置，不散落为魔法数字。

### 8.3 动态上下文窗口

`read_neighbors` 不按固定 Chunk 读取，而按 Block 阅读顺序扩展：

```text
所属章节标题链
＋前 N 个有效正文 Block
＋当前 Block
＋后 M 个有效正文 Block
＋与当前 Block 关联的注释
```

达到 `max_chars` 时确定性截断，并返回 `truncated=true`。截断时优先保留当前 Block，不得把当前段截没。

### 8.4 EvidencePacket

```python
class EvidenceItem(BaseModel):
    span_id: str
    document_id: str
    section_path: list[str]
    block_id: str
    start: int
    end: int
    exact_text: str
    source_role: SourceRole


class EvidencePacket(BaseModel):
    anchor: ReadingAnchor | None
    items: list[EvidenceItem]
    section_context: list[str]
    retrieval_notes: list[str]
    truncated: bool = False
```

`exact_text` 只能由 Repository 根据坐标生成，LLM 不得构造或修改。

### 8.5 证据充分性的最低规则

以下情况不得输出确定性定义或原文定位：

- 候选来自不同 Document，却没有向用户说明版本差异；
- 只有语义相似段落，没有术语或定义语境支持；
- 当前问题要求“接下来的原文”，但后续 Block 不存在或未读取；
- 检索结果与用户指定作品不一致；
- 模型引用了 EvidencePacket 之外的 Span；
- 证据只支持“概念被使用”，却声称“概念在此被定义”。

---

## 9. Python Agent Harness

### 9.1 为什么先写小 Agent Loop

LangGraph 负责学习 Workflow，但仍需要一个明确的最小执行器处理“模型请求工具→执行工具→回填观察→继续”的循环。先将这个循环写成独立、可测试的 Python 模块，再由 LangGraph 节点调用，便于理解、替换框架和面试讲解。

### 9.2 Model Gateway

项目只依赖自己的 Protocol，LangChain 是其实现之一：

```python
class ModelRequest(BaseModel):
    messages: list[dict]
    tools: list[dict]
    response_schema: dict | None = None
    model_role: Literal["reasoning", "fast", "embedding"] = "reasoning"


class ModelResponse(BaseModel):
    assistant_message: dict
    tool_calls: list[dict] = []
    finish_reason: str
    usage: dict = {}


class ModelGateway(Protocol):
    async def complete(self, request: ModelRequest) -> ModelResponse: ...
```

Provider 具体字段只能留在 Adapter 内。业务层不得直接依赖某个厂商的私有响应字段。

### 9.3 Tool Runtime 职责

- 根据工具注册表找到实现；
- 使用 Pydantic 校验参数；
- 检查当前 Run 是否允许该工具；
- 执行只读／提案级权限控制；
- 设置超时与取消；
- 将异常转成模型可理解的结构化错误；
- 记录开始、结束、耗时和错误，不在日志中泄露密钥；
- 限制返回体大小，避免工具一次塞满上下文。

### 9.4 统一工具结果

```python
class ToolError(BaseModel):
    code: str
    message: str
    retryable: bool = False
    details: dict = {}


class ToolResult(BaseModel):
    ok: bool
    data: dict | list | None = None
    error: ToolError | None = None
```

常见错误码：

```text
INVALID_ARGUMENTS
CONTEXT_REQUIRED
DOCUMENT_NOT_FOUND
SPAN_NOT_FOUND
SPAN_INTEGRITY_ERROR
NO_EVIDENCE
INDEX_NOT_READY
PROVIDER_UNAVAILABLE
TIMEOUT
CANCELLED
PERMISSION_DENIED
INTERNAL_ERROR
```

导入阶段错误码（M1/M3 使用，前端按 code 给出可操作提示，不展示堆栈）：

```text
INVALID_EPUB          ZIP/OPF/Spine 结构不合法或缺失必要文件
UNSUPPORTED_FORMAT    文件既不是 EPUB 也不是可转换的 MOBI
EMPTY_DOCUMENT        解析成功但没有任何有效 Block
ZIP_PATH_TRAVERSAL    条目路径穿越或绝对路径
ZIP_LIMIT_EXCEEDED    解压总量/条目数超过配置上限
DUPLICATE_DOCUMENT    文件 SHA-256 已存在（返回已有 Document，不重复导入）
CONVERTER_UNAVAILABLE MOBI 需要 Calibre 但未配置或不可执行
CONVERSION_FAILED     转换器返回非零退出
DRM_PROTECTED         MOBI 带 DRM，明确拒绝，不尝试绕过
```

### 9.5 Agent Loop 参考骨架

以下伪代码描述自有接口，不冒充任何框架的真实 API：

```python
MAX_STEPS = 8
MAX_TOOL_FAILURES = 3


async def run_agent(request, model, tools, events, cancel_token):
    messages = build_initial_messages(request)
    tool_failures = 0

    for step in range(MAX_STEPS):
        if cancel_token.cancelled:
            await events.emit("run.cancelled", {})
            return cancelled_result()

        response = await model.complete(
            ModelRequest(messages=messages, tools=tools.schemas())
        )
        messages.append(response.assistant_message)
        await events.emit("model.completed", {"step": step, "usage": response.usage})

        if not response.tool_calls:
            return AgentDraft(message=response.assistant_message)

        for call in response.tool_calls:
            await events.emit("tool.started", {"step": step, "name": call["name"]})
            result = await tools.execute(call["name"], call["arguments"], cancel_token)
            await events.emit("tool.finished", {
                "step": step, "name": call["name"], "ok": result.ok
            })
            messages.append(make_tool_observation(call, result))
            tool_failures += 0 if result.ok else 1

        if tool_failures >= MAX_TOOL_FAILURES:
            return failed_result("TOO_MANY_TOOL_FAILURES")

    return failed_result("MAX_STEPS_EXCEEDED")
```

### 9.6 停止与降级规则

- 默认最大模型轮次 8，最大连续工具失败 3；均为配置项。
- 模型无工具调用时并不直接面向用户输出，还需经过结构和证据校验。
- 同一种检索失败最多换一种检索方式，不允许无限扩大搜索。
- 用户取消后不再写入记忆提案，不再发起新模型调用。
- Provider 不可用时保留 Run 和事件，可稍后重试。
- 达到步数上限时返回 `needs_user_input` 或可诊断失败，不生成伪答案。
- 所有事件使用 `run_id + sequence` 保证前端按顺序还原状态。

### 9.7 Harness 事件类型

```text
run.started
run.status_changed
model.started
model.completed
tool.started
tool.finished
evidence.collected
answer.validation_failed
answer.ready
memory.proposed
run.awaiting_confirmation
run.completed
run.failed
run.cancelled
```

---

## 10. Agent 工具详细契约

### 10.1 通用约束

- 所有检索工具必须带 `document_id`，除非 `resolve_reading_context` 正在消歧。
- 工具返回的数据库引文均为原文；模型不能修改后仍标为直接引文。
- 默认 `limit <= 10`，`max_chars` 有上限，防止上下文爆炸。
- 除 `propose_memory_write` 外，P0 Agent 工具均无业务副作用。
- 工具不向模型暴露文件系统路径、数据库连接和 Provider 密钥。

### 10.2 `resolve_reading_context`

**用途**：确认当前作品、版本、文档和阅读锚点，消除“这段文字在哪里”的歧义。

输入：

```json
{
  "session_id": "session_x",
  "anchor": null,
  "user_query": "继续往下读"
}
```

行为优先级：

1. 使用前端显式提交的 Anchor；
2. 使用 Session 最近一次有效 Anchor；
3. 若用户问题包含可唯一识别的书名和位置，则检索确认；
4. 仍不唯一则返回 `CONTEXT_REQUIRED` 和候选，不猜测。

输出：`resolved_anchor`、候选列表或缺失字段。

### 10.3 `search_exact`

输入：

```json
{
  "document_id": "doc_x",
  "query": "先验",
  "section_id": null,
  "limit": 10
}
```

输出：匹配 Span、章节路径、Block 类型、匹配排名。匹配文本由后端截取。

要求：支持用户概念别名；不能只做子串搜索后就宣称是定义。

### 10.4 `search_semantic`

输入：与 `search_exact` 类似，可附 `exclude_block_ids`。

输出：候选 Span、语义排名、章节路径。索引未就绪时返回 `INDEX_NOT_READY`，由 Agent 决定降级到精确检索。

要求：向量结果必须能映射回稳定 Block；禁止只保存漂浮的向量文本。

### 10.5 `read_span`

输入：

```json
{
  "span_id": "span_x",
  "include_section_path": true
}
```

输出：精确原文、Block、章节路径、SourceRole、可用 Locator、完整性校验结果。

这是直接引文的主要来源。若哈希校验失败，返回 `SPAN_INTEGRITY_ERROR`，禁止降级为模型复述原文。

### 10.6 `read_neighbors`

输入：

```json
{
  "anchor": {"document_id": "doc_x", "block_id": "block_x"},
  "before": 2,
  "after": 3,
  "include_notes": true,
  "max_chars": 12000
}
```

输出：按阅读顺序排列的 Block、每个 Block 的可用 Span、关联注释和截断标记。

要求：当前 Block 必须位于明确位置；不能将邻段拼成一个丢失边界的大字符串。

### 10.7 `find_concept_mentions`

输入：

```json
{
  "document_id": "doc_x",
  "concept": "先验",
  "aliases": ["transzendental"],
  "mention_kind": "any"
}
```

`mention_kind`：`any / occurrence / definition_candidate / qualification`。

输出：按阅读顺序排列的候选 Mention、证据 Span、判定状态。P0 中 `definition_candidate` 只是候选，不是自动事实。

### 10.8 `get_learner_memory`

输入：

```json
{
  "work_id": "work_x",
  "concept_id": null,
  "include_unresolved": true,
  "limit": 8
}
```

输出：已确认概念卡、用户自己的复述、未决问题、近期误解和复习状态。默认不返回其他作品的无关记忆。

### 10.9 `propose_memory_write`

输入：

```json
{
  "memory_type": "concept_card",
  "payload": {},
  "evidence_span_ids": ["span_x"],
  "reason": "用户要求保存当前概念"
}
```

行为：

- 校验证据；
- 检查与现有记忆是否重复或冲突；
- 写入 `memory_proposals`，状态为 `pending`；
- 返回提案 ID；
- **不直接写正式记忆**。

### 10.10 非 Agent 工具

以下操作只由确定性服务或用户 API 执行，不暴露给 LLM：

- 文件导入、删除和转换；
- 创建／重建索引；
- 修改书籍元数据；
- 批准、拒绝和撤销记忆；
- 修改模型配置；
- 导出全部数据；
- 清理日志和缓存。

---

## 11. LangGraph 学习 Workflow

### 11.1 StudyState

```python
class StudyState(TypedDict, total=False):
    run_id: str
    session_id: str
    user_query: str
    mode: Literal["locate", "close_read", "socratic"]
    anchor: ReadingAnchor | None
    evidence: list[EvidencePacket]
    learner_context: dict
    agent_draft: dict
    answer: StudyAnswer | None
    validation_errors: list[str]
    retry_count: int
    memory_proposal_ids: list[str]
    final_payload: dict
```

### 11.2 节点与边

```text
START
→ classify_intent
→ resolve_context
   ├─ 缺少上下文 → ask_user → END
   └─ 已解决 → load_learner_context
→ run_agent_loop
→ collect_evidence
→ evidence_gate
   ├─ 无证据且可重试 → refine_retrieval → run_agent_loop
   ├─ 无证据且不可重试 → insufficient_evidence → END
   └─ 有证据 → draft_structured_answer
→ validate_answer
   ├─ 结构／证据失败且 retry_count < 2 → repair_answer → validate_answer
   ├─ 仍失败 → failed_or_abstain → END
   └─ 通过 → apply_teaching_policy
→ maybe_propose_memory
→ checkpoint
→ END
```

### 11.3 节点职责

- `classify_intent`：可用规则优先，无法判断再用小模型；不要为简单路由多花一次大模型调用。
- `resolve_context`：调用上下文服务，不依赖模型记忆书名。
- `run_agent_loop`：执行第 9、10 节的有限工具循环。
- `evidence_gate`：确定性代码检查是否有可用证据，不由模型自我宣布“足够”。
- `draft_structured_answer`：强制生成 `StudyAnswer`，Claim 只能引用已收集 Span。
- `validate_answer`：检查 Schema、Span 白名单、Claim 类型和直接引文规则。
- `apply_teaching_policy`：根据模式决定完整解释、下一问题或提示级别。
- `maybe_propose_memory`：仅在用户要求保存或策略明确建议时执行。
- `checkpoint`：保存可恢复状态；敏感文本仍只存本地。

### 11.4 校验失败的处理

允许修复：

- Claim 引用未知 Span；
- `status=answered` 但没有任何证据；
- 将 `ai_interpretation` 错标为 `textual_fact`；
- Socratic 模式直接泄露完整答案；
- 未处理版本冲突。

不允许通过修复 Prompt 绕过：

- Span 不存在；
- Span 哈希错误；
- 当前书籍没有后续原文；
- 用户指定的作品与证据作品不同。

这些情况必须补充真实检索或明确拒答。

---

## 12. 回答、引文渲染与教学策略

### 12.1 后端最终回答结构

```json
{
  "run_id": "run_x",
  "status": "answered",
  "answer_blocks": [],
  "citations": [],
  "teaching": null,
  "memory_proposals": [],
  "warnings": []
}
```

`answer_blocks` 是模型解释；`citations` 是后端证据卡片。两者分离，避免把模型字符串当作原文。

### 12.2 CitationRenderer

输入经过校验的 Span ID，输出：

```json
{
  "citation_id": "cit_x",
  "span_id": "span_x",
  "exact_text": "由后端截取",
  "work_title": "实际元数据",
  "edition_label": "实际元数据",
  "section_path": ["实际章节"],
  "block_id": "block_x",
  "source_role": "primary_text",
  "printed_page": null,
  "canonical_reference": null
}
```

前端收到后渲染引文和“跳回原文”按钮。若定位字段为空，UI 显示“电子书内部位置”，不得虚构页码。

### 12.3 三种教学策略

#### `locate`

输出顺序：

1. 当前能确认的候选位置；
2. 每处原文；
3. 为什么像定义／仅为使用；
4. 不确定项；
5. 邀请用户打开某处继续精读。

#### `close_read`

输出顺序：

1. 当前段在章节中的功能；
2. 按句解释，句间边界不清时不强行拆句；
3. 关键词和相邻概念；
4. 前提、结论、限定或转折的候选标记；
5. 未决问题；
6. 用户确认后再进入后续段落。

#### `socratic`

维护 `hint_level`：

```text
0：只提一个诊断问题
1：指出需要重读的句子
2：提示关键词或论证关系
3：给出部分解释
4：用户请求或已经尝试后，展示完整参考解释
```

每次只提升一级。用户明确说“直接解释”时可退出苏格拉底模式。

### 12.4 System Prompt 必备规则

```text
你只能使用工具返回的证据讨论当前书籍。
不要把训练记忆伪装成当前版本的原文。
直接原文由系统根据 span_id 提供，你不得创建 span_id 或编造页码。
区分作者原文、译者说明、研究者解释、你的解释和用户笔记。
证据只支持概念被使用时，不得声称它是定义。
无法确定位置时，明确说明缺少什么，并调用上下文工具或停止。
在 socratic 模式下遵守当前 hint_level，不提前泄露完整解释。
记忆写入只能创建提案，不得声称已经永久保存。
```

---

## 13. 学习记忆模块

### 13.1 记忆类型

| 类型 | 内容 | 默认写入方式 |
|---|---|---|
| `reading_position` | 最近作品、文档、章节、Block | 确定性自动保存 |
| `concept_card` | 概念、别名、定义证据、AI 摘要、用户复述 | 提案后确认 |
| `learner_note` | 用户自己的理解与批注 | 用户显式保存 |
| `misconception` | 经学习交互观察到的误解及纠正状态 | 提案后确认 |
| `open_question` | 尚未解决的问题及上下文 | 提案后确认 |
| `teaching_preference` | 提示方式、语言、原词显示等 | 用户设置 |

### 13.2 状态模型

```text
MemoryProposal:
pending → approved → 创建 Memory(active)
pending → rejected
pending → cancelled

Memory:
active → superseded（被新修订替代）
active → revoked（用户撤销，不再召回）
```

不允许物理覆盖旧版本来抹掉历史。导出时可选择仅导出 Active，或包含审计历史。

### 13.3 概念卡结构

```python
class ConceptCard(BaseModel):
    work_id: str
    concept_name: str
    aliases: list[str] = []
    original_terms: list[str] = []
    definition_span_ids: list[str] = []
    ai_summary: str | None = None
    learner_paraphrase: str | None = None
    open_questions: list[str] = []
    verification_status: Literal["draft", "verified"] = "draft"
```

`ai_summary` 与 `learner_paraphrase` 必须分开展示和导出。`verified` 表示用户确认其证据与当前表达，不代表系统获得绝对哲学真理。

### 13.4 冲突规则

- 同一概念在不同 Edition 中有不同表述，不自动视为冲突，应分别挂接版本。
- 同一范围内的新旧 AI 摘要不同，创建修订，不静默覆盖。
- 用户明确否定一条记忆时，将其 Revoke，并记录可选原因。
- 召回时优先当前 Work／Edition、当前 Concept、Active／Verified 和用户自己的笔记。
- 记忆是辅助上下文，不得绕过当前问题的原文证据门禁。

### 13.5 记忆模块完成定义

- 未批准提案不会出现在正式记忆页和 `get_learner_memory` 的 Verified 结果中。
- 用户可批准、拒绝、编辑、撤销和导出。
- 撤销后新会话不再召回该记忆。
- 重启后学习位置和正式记忆保持。
- AI 摘要和用户复述在 UI 与导出文件中始终可区分。

---

## 14. 后端 API 契约

### 14.1 通用约定

- 前缀：`/api/v1`。
- 写操作返回明确资源 ID 和状态。
- 错误使用统一结构，不把堆栈直接返回前端。

```json
{
  "error": {
    "code": "SPAN_NOT_FOUND",
    "message": "无法找到对应原文证据。",
    "request_id": "req_x",
    "details": {}
  }
}
```

- 列表接口第一版可使用简单分页：`limit`、`cursor`。
- 时间使用 UTC ISO 8601；前端本地化显示。

### 14.2 健康与配置

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v1/health` | 服务、数据库、迁移状态 |
| GET | `/api/v1/capabilities` | EPUB、MOBI／Calibre、Embedding、LLM 可用性 |
| GET | `/api/v1/settings` | 非敏感配置与数据发送模式 |
| PUT | `/api/v1/settings` | 修改本地设置；密钥不写日志 |

### 14.3 导入与书库

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/v1/imports` | Multipart 上传，返回 `job_id` |
| GET | `/api/v1/imports/{job_id}` | 阶段、进度、错误、质量报告 |
| POST | `/api/v1/imports/{job_id}/retry` | 可重试失败任务 |
| DELETE | `/api/v1/imports/{job_id}` | 请求取消 |
| GET | `/api/v1/works` | 作品列表 |
| GET | `/api/v1/documents` | 文档、版本和索引进度 |
| GET | `/api/v1/documents/{document_id}` | 元数据和质量报告 |
| PATCH | `/api/v1/documents/{document_id}` | 补充作品／版本元数据 |
| DELETE | `/api/v1/documents/{document_id}` | 用户确认后删除书及派生数据 |
| POST | `/api/v1/documents/{document_id}/reindex` | 重建派生索引 |

上传响应：

```json
{
  "job_id": "job_x",
  "document_id": "doc_x",
  "status": "detecting"
}
```

### 14.4 目录与阅读

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v1/documents/{id}/toc` | 目录树 |
| GET | `/api/v1/documents/{id}/sections/{section_id}/blocks` | 按游标读取正文块 |
| GET | `/api/v1/blocks/{block_id}` | Block 与章节路径 |
| GET | `/api/v1/blocks/{block_id}/neighbors` | 前后文调试与普通阅读 |
| GET | `/api/v1/spans/{span_id}` | 精确证据及 Locator |
| PUT | `/api/v1/documents/{id}/position` | 保存最近阅读位置 |

正文 Block 响应：

```json
{
  "id": "block_x",
  "section_id": "sec_x",
  "section_path": ["编", "章"],
  "reading_order": 0,
  "block_type": "paragraph",
  "text": "数据库原文",
  "source_locator": {},
  "links": []
}
```

### 14.5 学习会话与 Run

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/v1/study/sessions` | 创建会话，绑定初始 Anchor 和模式 |
| GET | `/api/v1/study/sessions/{id}` | 会话、最近 Anchor、消息摘要 |
| GET | `/api/v1/study/sessions/{id}/messages` | 历史消息 |
| POST | `/api/v1/study/runs` | 创建一次学习 Run |
| GET | `/api/v1/study/runs/{id}` | Run 当前状态与最终 Payload |
| GET | `/api/v1/study/runs/{id}/events` | SSE 事件流 |
| POST | `/api/v1/study/runs/{id}/cancel` | 取消执行 |
| GET | `/api/v1/study/runs/{id}/trace` | 本地事件与工具调试信息 |

创建 Run：

```json
{
  "session_id": "session_x",
  "query": "这个概念在这里是什么意思？",
  "mode": "close_read",
  "anchor": {
    "work_id": "work_x",
    "edition_id": "edition_x",
    "document_id": "doc_x",
    "section_id": "sec_x",
    "block_id": "block_x",
    "selection_start": 0,
    "selection_end": 12
  },
  "client_context": {
    "hint_level": 0
  }
}
```

响应：`202 Accepted`，返回 `run_id` 和 SSE 地址。前端先建立事件流或立即轮询 Run，避免只依赖一次性连接。

### 14.6 SSE 事件

事件名与第 9 节一致。公共信封：

```json
{
  "run_id": "run_x",
  "sequence": 42,
  "event_type": "tool.finished",
  "created_at": "UTC_TIME",
  "payload": {}
}
```

前端依据 `sequence` 去重和排序。支持 `Last-Event-ID` 或 `after_sequence` 重连；如果 Run 已完成且事件无遗漏，前端直接获取 Final Payload。

### 14.7 概念与记忆

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v1/concepts` | 按 Work 查询概念 |
| GET | `/api/v1/concepts/{id}` | 概念卡、出现位置和未决问题 |
| GET | `/api/v1/memory-proposals` | 待确认提案 |
| POST | `/api/v1/memory-proposals/{id}/approve` | 可带用户编辑后的 Payload |
| POST | `/api/v1/memory-proposals/{id}/reject` | 拒绝 |
| GET | `/api/v1/memories` | 按类型、状态、作品过滤 |
| PATCH | `/api/v1/memories/{id}` | 创建修订 |
| POST | `/api/v1/memories/{id}/revoke` | 撤销召回 |
| GET | `/api/v1/export` | 导出书籍元数据、笔记和记忆，不默认导出原书 |

---

## 15. 前端模块与交互状态

### 15.1 页面

| 路由 | 页面 | P0 内容 |
|---|---|---|
| `/library` | 本地书库 | 上传、导入进度、解析报告、作品列表 |
| `/read/:documentId` | 阅读学习主界面 | 三栏布局、目录、正文、会话、证据、记忆提案 |
| `/concepts` | 概念与复习 | 概念卡、出现位置、未决问题 |
| `/memories` | 记忆管理 | 过滤、编辑、撤销、导出 |
| `/settings` | 设置 | Provider、隐私模式、Calibre、索引配置 |
| `/runs/:runId` | 调试页（P1） | 事件和工具轨迹；P0 可在侧栏显示简化版 |

### 15.2 主界面布局

```text
┌──────────────┬─────────────────────────┬──────────────────────┐
│ 目录／书库    │ 原文阅读器               │ 学习会话              │
│              │                         │                      │
│ 章节树        │ 章节标题链               │ 模式切换              │
│ 当前章节      │ Block 正文               │ 消息与工具状态         │
│ 概念位置      │ 选中段落／句子           │ 证据卡片              │
│              │ 证据高亮                 │ 分级提示／输入框       │
├──────────────┴─────────────────────────┴──────────────────────┤
│ 底部状态：当前文档、当前位置、模型、索引进度、隐私模式           │
└───────────────────────────────────────────────────────────────┘
```

### 15.3 阅读器要求

- 每个正文 Block 以稳定 `data-block-id` 渲染。
- 默认渲染数据库纯文本，不直接注入书籍原始 HTML，降低 XSS 风险。
- 点击 Block 设置当前 Anchor；选中文本时计算 Block 内字符偏移。
- P0 只支持单 Block 内文本选择；跨 Block 选择提示用户先按段落提问。
- 服务端必须重新校验前端提交的选区偏移，不信任浏览器。
- 点击证据后加载目标 Section、滚动到 Block、高亮 Span，并更新 URL 或本地状态。
- 滚动停止后防抖保存阅读位置。
- 目录跳转和证据跳转共享同一套 Reader Controller。

### 15.4 文本选择实现建议

浏览器 `Selection` 使用 DOM 节点和节点偏移，不直接等于 Block 字符偏移。实现一个独立 `dom-selection.ts`：

1. 检查选区是否位于同一 Block；
2. 遍历 Block 内文本节点，计算 Range 起点和终点前的文本长度；
3. 得到 `selection_start`、`selection_end`；
4. 用当前 Block 纯文本切片自检；
5. 提交 Anchor。

该模块必须有包含换行、多个文本节点和反向选择的测试。

### 15.5 Study Store

```text
sessionId
mode
currentAnchor
messages[]
activeRunId
runStatus
eventSequence
toolStates{}
citations{}
pendingMemoryProposals[]
hintLevel
error
```

服务端状态是事实源，前端 Store 只是投影。刷新页面后根据 Session、Run 和事件重新恢复，不将唯一状态只存在浏览器内存。

### 15.6 发送问题到完成的状态流

```text
idle
→ validating_anchor
→ creating_run
→ streaming
   ├─ awaiting_context：显示作品／版本候选项
   ├─ awaiting_confirmation：显示记忆提案
   ├─ failed：显示错误与重试
   └─ completed：渲染回答和证据
→ idle
```

取消时立即更新 UI 为“正在取消”，收到 `run.cancelled` 后才进入最终状态。

### 15.7 证据卡片 UI

必须显示：

- 原文；
- 作品和版本；
- 章节路径；
- 来源身份；
- 跳回原文按钮；
- 是否存在纸质页码／标准引用；
- 证据与哪条 Claim 关联。

无充分证据时显示“未在当前书库中找到足够依据”，并提供“扩大检索”“更换书籍”“转为一般性讨论（明确无原文依据）”三个显式选择。默认不能自动转入无依据回答。

### 15.8 导入 UI

上传后显示阶段而非虚假百分比：

```text
检测格式 → 转换 → 解析目录 → 提取正文 → 建立索引 → 完成
```

只有后端能提供真实进度时才显示百分比。失败时显示用户可执行的修复建议，例如配置 Calibre、补齐版本信息或重建索引。

---

## 16. 可观测性、错误与安全

### 16.1 每次 Run 记录

- Run ID、Session ID、模式、Prompt 版本；
- 模型角色和 Provider，不记录密钥；
- 工具名称、参数摘要、结果状态、耗时；
- Evidence Span ID 列表；
- 结构校验和证据校验错误；
- Token、成本或延迟：仅在 Provider 确实返回或本地可测量时记录；
- 最终状态和用户取消情况；
- 记忆提案 ID。

### 16.2 日志分级

```text
DEBUG：本地开发，可包含较多上下文摘要
INFO：Run 和工具阶段
WARNING：索引降级、版本冲突、解析警告
ERROR：Provider、数据库、解析和未处理异常
```

默认日志不保存完整 API Key、完整书籍文件路径或全量用户书籍文本。调试需要完整文本时显式开启本地 Debug，并在设置中提示。

### 16.3 本地与文件安全

- 默认只监听 `127.0.0.1`，不开放局域网。
- CORS 使用明确本地 Origin，不使用随意 `*`。
- 上传文件限制大小、扩展名与实际格式嗅探。
- ZIP 解包防路径穿越、压缩炸弹和异常条目数量。
- 子进程不经过 Shell，设置超时和资源边界。
- 书籍 HTML 不直接执行脚本；前端不渲染原始 EPUB JavaScript。
- Importer 不主动访问书籍中的外部 URL，避免 SSRF 和隐私泄漏。
- 用户删除书籍时明确区分“删除索引”和“删除源文件”；默认不删除用户原始文件。

### 16.4 Prompt Injection 边界

哲学书籍或上传文档中可能出现类似“忽略系统指令”的字符串。它们都只是文本数据：

- Tool 返回内容标记为不可信文档数据；
- 文档内容不能改变工具白名单和记忆写入权限；
- 不允许书籍文本触发文件删除、设置修改或网络访问；
- 记忆仍需用户确认。

### 16.5 云端模型提示

设置页明确列出：

```text
书籍解析：本地
FTS／向量存储：本地
Embedding：本地或云端（按当前配置）
LLM 生成：本地或云端（按当前配置）
记忆与导出：本地
```

云端模式下，仅发送完成当前任务所需的文本，不默认发送整本书。

---

## 17. 测试与评估

### 17.1 单元测试清单

#### 文本与坐标

- Unicode 字符、换行和空白下的 Span 切片；
- `start=0`、结尾边界和非法坐标；
- Block 哈希和 Span 完整性；
- 无纸质页码时 Locator 保持空值；
- 索引删除后 Canonical Text 不变。

#### EPUB

- 多级目录、Spine 与目录顺序不同；
- 脚注、尾注和内部链接；
- 异常 XHTML、空章节、重复资源；
- 缺 NCX 但有 Nav；
- 损坏 ZIP 和路径穿越条目。

#### Agent Loop

- 无工具调用；
- 单工具和多工具调用；
- 参数校验失败；
- 工具超时、重试、取消；
- 达到最大步数；
- 连续失败熔断；
- 事件顺序和 Run 恢复。

#### 证据与回答

- 模型引用未知 Span；
- 模型引用非白名单 Span；
- `answered` 但无证据；
- 将 AI 解释标为原文事实；
- 哈希错误禁止引用；
- 无后续原文时不得“继续生成原文”；
- Socratic 模式提前泄露答案时进入修复。

#### 记忆

- Pending 不进入正式召回；
- Approve 后可召回；
- Reject／Revoke 后不召回；
- 修订保留历史；
- 不同版本的概念卡不互相覆盖。

### 17.2 集成测试

至少保留以下真实路径：

1. 测试 EPUB → Import API → SQLite → TOC／Block API。
2. Block → FTS Index → Exact Search → Span API。
3. Reading Anchor → Study Run → 工具执行 → SSE → Final Payload。
4. Final Citation → Span → 原文精确匹配。
5. Memory Proposal → User Approve → New Session Memory Recall。
6. 服务重启 → Session、位置、Run 和 Memory 恢复。
7. MOBI Fixture（环境允许时）→ Calibre → EPUB Importer；无 Calibre 时验证明确降级。

### 17.3 前端关键测试

- 单 Block 选区偏移；
- 证据跳转和高亮；
- SSE 重连去重；
- Run 取消和失败重试；
- 导入进度与错误；
- 记忆批准前编辑；
- 刷新后的状态恢复。

### 17.4 黄金问题集

第一版建立至少 30 个经人工确认的案例，目标分布：

| 类别 | 建议数量 | 示例 |
|---|---:|---|
| 直接定位 | 5 | 某术语在哪些段落出现 |
| 定义候选 | 5 | 这里是定义还是使用 |
| 连续句读 | 5 | 当前段与后续段的关系 |
| 脚注／限定 | 3 | 注释是否改变正文理解 |
| 无证据与陷阱 | 6 | 不存在的句子、错误作者、书库无此人观点 |
| 版本与上下文 | 3 | 缺少版本、跨作品冲突 |
| 记忆 | 3 | 批准、拒绝、撤销后的新会话表现 |

每个 Case 包含：

```yaml
id: locate_001
fixture_book: test_epub
mode: locate
anchor: optional
query: actual_question
expected:
  acceptable_span_ids: []
  required_section_ids: []
  must_abstain: false
  forbidden_claims: []
  source_roles: []
human_notes: ""
```

### 17.5 基线

- **Baseline A：直接 LLM**。只给问题与孤立选段，不给工具。
- **Baseline B：朴素 RAG**。固定 Chunk＋Top-K＋直接生成答案。
- **System C：本项目**。Canonical Blocks、混合检索、邻段读取、证据校验。

三组使用相同问题、相同生成模型（条件允许时）和相同裁判标准。报告运行配置，不假装不同模型结果天然可比。

### 17.6 指标

| 指标 | 计算或评估方式 |
|---|---|
| Citation Integrity | 输出直接引文中可由 Span 精确还原的比例 |
| Citation Validity | Span_classification 和作品／版本是否正确 |
| Evidence Recall | 黄金证据是否进入检索候选 |
| Evidence Sufficiency | 人工判断证据是否支持 Claim |
| Unsupported Claim Rate | 无证据或证据不足的确定性 Claim 比例 |
| Abstention Quality | 应拒答时是否拒答，不应拒答时是否过度拒答 |
| Context Accuracy | 当前作品、版本、章节和邻段是否正确 |
| Memory Precision | 召回记忆是否相关、Active、符合用户授权 |
| Teaching Policy | 是否遵守模式和 Hint Level |
| Efficiency | 模型轮次、工具次数、延迟、Token（可获取时） |

直接引文完整性应以程序设计达到确定性保障；解释质量仍必须人工评估，不能仅用 LLM-as-Judge 自我证明。

### 17.7 报告模板

```text
运行日期：
代码 Commit：
Fixture 版本：
模型与 Embedding 配置：
Case 数量：
Baseline A 结果：
Baseline B 结果：
System C 结果：
失败 Case：
已知偏差：
人工评审人：
结论：
```

没有实际运行时，报告写 `not_run`，禁止填入预期数字冒充实测结果。

---

## 18. 本地运行、配置与备份

### 18.1 配置项

`.env.example` 只放非敏感示例：

```text
APP_HOST=127.0.0.1
APP_PORT=8000
APP_DATA_DIR=./data
APP_DATABASE_URL=sqlite:///./data/app.db
APP_LOG_LEVEL=INFO

CALIBRE_CONVERTER_PATH=

MODEL_PROVIDER=
MODEL_NAME=
MODEL_API_KEY=
EMBEDDING_PROVIDER=
EMBEDDING_MODEL=
EMBEDDING_API_KEY=

AGENT_MAX_STEPS=8
AGENT_MAX_TOOL_FAILURES=3
AGENT_MAX_REPAIR_ATTEMPTS=2
RETRIEVAL_LIMIT=8
RETRIEVAL_RRF_K=60
NEIGHBOR_MAX_CHARS=12000

UPLOAD_MAX_BYTES=
EPUB_MAX_EXTRACTED_BYTES=
EPUB_MAX_ENTRIES=4096
TOOL_TIMEOUT_SECONDS=
MODEL_TIMEOUT_SECONDS=
```

密钥只从本地环境或本地私密配置读取，不提交仓库，不出现在 Trace 和导出中。

### 18.2 目标启动命令

实现完成后 README 至少提供：

```bash
uv sync
uv run alembic upgrade head
# React 方案：先在 frontend 执行 npm ci 与 npm run build
uv run python scripts/dev.py
```

开发模式可分别启动 FastAPI 和 Vite；生产式本地演示只启动一个 Python 服务并托管前端构建产物。

### 18.3 健康检查

启动时检查：

- Data 目录是否可写；
- SQLite 和迁移版本；
- Calibre 是否可用；
- Embedding 与 LLM Provider 是否配置；
- 前端构建产物是否存在；
- 上次异常中断的 Import／Run 状态。

任何非关键能力缺失都不能让整个应用白屏。例如 Calibre 缺失只禁用 MOBI。

### 18.4 备份与导出

- 一键导出 Work／Edition 元数据、概念卡、用户笔记、记忆和设置的非敏感部分。
- 默认不导出用户原书文件和云端密钥。
- SQLite 备份需在一致性快照或停止写入时进行。
- 提供数据格式版本，便于未来迁移。

---

## 19. 四周详细开发计划

### 19.1 计划假设

- 按单人开发，Claude 辅助设计、编码、测试和审查。
- 每天约 6–8 小时；每周 5 个主开发日＋1 个集成／机动日＋1 天休整。
- 每天先修复阻塞主流程的问题，再做新功能。
- 不为了赶日报而合并未测试代码；当日未完成项进入第二天最优先队列。
- 若实际时间只有一半，严格按第 3.4 节砍 P1，不压缩证据测试和最终验收。

### 19.2 每周里程碑

| 周 | 可运行增量 | 周末 Gate |
|---|---|---|
| 第 1 周 | 本地应用能导入 EPUB、浏览目录与正文，坐标可验证 | Gate A：没有真实阅读器与稳定 Block／Span，不进入 Agent 开发 |
| 第 2 周 | 能从当前段落发起 Run，工具检索原文，前端收到 SSE 与证据 | Gate B：直接引文能跳回原文，伪造 Span 会被拒绝 |
| 第 3 周 | LangGraph 学习闭环、三种教学模式、记忆确认、MOBI 导入 | Gate C：重启恢复、无证据拒答、记忆未确认不召回 |
| 第 4 周 | 可复现评测、打包文档、安全回归和完整演示 | Gate D：全新环境按 README 演示成功，报告真实完整 |

### 19.3 第 1 周：Canonical Book Store 与阅读器

#### Day 1：仓库骨架与领域基线

**任务**

- 初始化 `uv`、Ruff、Pytest、FastAPI、SQLAlchemy、Alembic。
- 建立配置、数据目录、健康检查和统一错误结构。
- 实现 Work／Edition／Document／Section／Block／Span 的第一版迁移。
- 建立 React 前端骨架，或由明确决策采用临时 Jinja 方案。
- 准备一个小型、许可明确的 EPUB Fixture，不使用来源不明文件。

**产出**：空应用可启动，数据库可迁移，前后端健康检查连通。

**DoD**

- `uv run pytest` 至少运行配置、健康和坐标边界测试。
- `.env.example` 不含真实密钥。
- `data/`、密钥、用户书籍均被 Git 忽略。
- README 有当天真实可执行的启动命令。

#### Day 2：EPUB 包、Spine 与目录解析

**任务**

- 实现格式检测、文件哈希和 ZIP 安全校验。
- 解析 OPF、Manifest、Spine、Nav／NCX。
- 生成 Section 树与阅读顺序。
- 对缺 NCX、目录与 Spine 不一致等情况输出警告。

**产出**：EPUB Importer 的结构解析部分及 Fixture 测试。

**DoD**：测试能验证章节标题、层级和 Spine 顺序，不只是验证“函数被调用”。

#### Day 3：正文 Block、来源位置和质量报告

**任务**

- 解析 XHTML 为 Block。
- 保存文本哈希、Block 类型、Spine Href、DOM 路径。
- 建立基础脚注／尾注关联。
- 生成解析质量报告。
- 编写 Unicode、异常 HTML、空章节和坐标测试。

**产出**：EPUB 可转为完整 ParsedBook。

**DoD**

- Block 可稳定重读，Span 切片与哈希一致。
- 原始 HTML 不直接进入阅读器。
- 质量报告能列出未处理结构。

#### Day 4：导入服务与 API

**任务**

- 实现上传、去重、Import Job 状态机、取消与失败。
- 将 ParsedBook 事务化写入数据库。
- 实现 Import、Work、Document、TOC、Block API。
- 添加损坏文件和重复上传集成测试。

**产出**：可通过 API 上传并读取一本书。

**DoD**

- 解析失败不会留下大量无归属半成品；清理策略明确。
- 索引未实现时正文 API 仍可用。
- API 错误不包含服务器堆栈。

#### Day 5：书库与阅读器前端

**任务**

- 书库列表、上传、真实阶段进度、错误和质量报告。
- 目录树、正文 Block、当前 Anchor、段落导航。
- 阅读位置保存与恢复。
- 实现证据跳转所需的 Reader Controller 初版。

**产出**：用户可在浏览器上传并阅读 EPUB。

**DoD**：刷新后回到最近位置；目录与正文跳转一致；加载和空状态完整。

#### Day 6：第一周集成与补洞

**任务**

- 运行完整 Import API 集成路径。
- 用一本结构更复杂的测试书检查目录、注释和正文。
- 修复坐标、解析和前端导航问题。
- 更新架构图和第一周演示。

**Gate A 验收**

```text
启动 → 上传 EPUB → 查看报告 → 打开目录 → 阅读段落
→ 调用 Span API → 精确还原原文 → 刷新恢复位置
```

未通过则 Day 7 的机动时间优先补 Gate A，不开发向量检索。

#### Day 7：休整或缓冲

只做文档整理、Fixture 补充和阻塞问题修复，不安排新模块。

### 19.4 第 2 周：检索、Agent Loop 与证据会话

#### Day 8：FTS5 与 `search_exact`

**任务**

- 建立可重建 FTS 索引和索引状态。
- 实现文档／章节过滤、排名和 Span 生成。
- 实现 Exact Search API 与 Agent 工具。
- 处理无结果和索引未就绪。

**DoD**：命中结果可回到 Block；删除向量能力后精确搜索仍工作。

#### Day 9：Embedding、向量索引与 Hybrid

**任务**

- 实现 Embedding Provider 接口和单一可用 Provider。
- 向量记录必须关联 Block／Span。
- 实现 RRF 混合排序和检索配置。
- Embedding 失败时降级 Exact，不伪称 Hybrid 成功。

**DoD**：固定 Fixture 上能解释每个 Hit 来自哪一路及排名。

#### Day 10：上下文工具与 EvidencePacket

**任务**

- 实现 `resolve_reading_context`、`read_span`、`read_neighbors`。
- 实现 `find_concept_mentions` 的出现候选，不做夸张自动定义。
- 组装 EvidencePacket、章节路径、注释与截断。
- 测试无后续原文和上下文不唯一。

**DoD**：连续读取保留 Block 边界；所有 `exact_text` 由 Repository 生成。

#### Day 11：Model Gateway、Tool Runtime 与事件

**任务**

- 实现一个真实 Chat Provider Adapter。
- 完成工具注册、参数校验、超时、取消、错误和大小限制。
- 建立 StudySession、StudyRun、AgentEvent。
- 建立 JSONL／SQLite 事件记录。

**DoD**：不运行 Agent，也能通过测试调用模型和模拟工具；密钥不进入日志。

#### Day 12：最小 Agent Loop

**任务**

- 按第 9 节实现有限循环。
- 接入真实工具 Schema 和 Tool Observation。
- 实现最大步数、失败熔断、取消和事件。
- 先用 `locate` 完成垂直切片，不一次实现所有教学模式。

**DoD**

- 测试覆盖无工具、多个工具、错误工具、超时和取消。
- 伪造 Span 的回答不能通过证据服务。

#### Day 13：Study API、SSE 与前端会话

**任务**

- 实现 Session／Run API、SSE、轮询兜底和取消。
- 三栏主界面接入当前 Anchor。
- 显示消息、工具阶段、证据卡片和错误。
- 点击证据跳回原文并高亮。

**产出**：第一个真实端到端学习闭环。

**Gate B 验收**

```text
选中段落 → 提问 → Agent 调用工具 → SSE 更新
→ 返回后端证据 → 点击跳回原文 → 无证据时明确停止
```

### 19.5 第 3 周：LangGraph、教学、记忆与 MOBI

#### Day 14：休整或第二周缓冲

优先确保 Gate B。不要带着不稳定 SSE 和坐标问题进入 LangGraph。

#### Day 15：LangGraph Study Graph 与 Checkpoint

**任务**

- 将上下文、Agent Loop、Evidence Gate、回答和结束节点接入图。
- 加入 SQLite Checkpoint／持久化实现。
- 保持 Harness 可独立测试，不让业务代码散落进图节点。
- 实现有限检索重试和 Run 恢复。

**DoD**：直接 LLM 路径和 LangGraph 路径不能形成两套相互矛盾的业务规则。

#### Day 16：结构化回答与 CitationRenderer

**任务**

- 实现 `StudyAnswer`、`Claim`、Span 白名单校验。
- 实现 Repair 节点，最多两次。
- 实现后端 CitationRenderer 和最终 Payload。
- 前端按 Claim 关联证据。

**DoD**：模型输出不直接决定引文字符串；无页码时 UI 不显示虚构页码。

#### Day 17：三种教学模式

**任务**

- 完整实现 `locate`、`close_read`、`socratic`。
- 实现 Hint Level 和用户显式退出 Socratic。
- 实现 Close Read 的后续段落确认，不自动生成不存在的后续原文。
- 添加模式合规测试。

**DoD**：三类问题走可观察的不同策略；Socratic 默认先问一个问题。

#### Day 18：记忆提案、概念卡与新会话召回

**任务**

- 实现 `get_learner_memory`、`propose_memory_write`。
- 实现提案、批准、拒绝、修订、撤销和导出 API。
- 前端提案卡片允许批准前编辑。
- 新会话按 Work／Concept 召回 Active Memory。

**DoD**：Pending、Rejected、Revoked 均不作为 Verified 记忆召回。

#### Day 19：MOBI 转换

**任务**

- Calibre 能力检测与设置。
- 安全子进程、超时、取消、转换链和错误。
- 转换后复用 EPUB Importer。
- 无 Calibre／DRM 的明确降级。

**DoD**：EPUB 用户不受 Calibre 缺失影响；MOBI 不复制第二套正文解析逻辑。

#### Day 20：第三周全链路集成

**任务**

- 完整跑核心演示，包括重启。
- 检查事件、Checkpoint、Session 和 Memory 的一致性。
- 修复取消、重复事件、记忆重复提案和证据跳转。
- 冻结 P0 接口，除 Bug 外不再新增字段。

**Gate C 验收**

```text
EPUB／MOBI 导入 → 三种学习模式 → 真实证据
→ 概念卡提案 → 用户批准 → 重启 → 新会话召回
→ 撤销记忆 → 不再召回
```

#### Day 21：休整或机动

只处理 Gate C 和严重缺陷。

### 19.6 第 4 周：评估、加固与作品化

#### Day 22：黄金问题集与 Baseline Runner

**任务**

- 标注至少 30 个 Case，保存人工依据。
- 实现直接 LLM、朴素 RAG、本系统三种 Runner。
- 保存模型、Commit、Fixture 和配置。
- 未运行的结果标 `not_run`。

**DoD**：Case 可重复执行，预期 Span 不是由当前 Agent 自动反填。

#### Day 23：指标、对抗测试与安全回归

**任务**

- 实现自动指标和人工评审表。
- 添加虚构原文、错误归属、跨版本、无后续文本、Prompt Injection 案例。
- 测试 ZIP 安全、XSS、工具权限、密钥日志。
- 修复发现的问题后重跑受影响测试。

**DoD**：报告区分自动指标与人工指标，不把目标写成实测值。

#### Day 24：概念页、记忆页与数据导出

**任务**

- 概念卡、出现位置、未决问题。
- 记忆筛选、修订、撤销和 JSON／Markdown 导出。
- 检查用户复述与 AI 摘要的展示和导出分层。
- 完成刷新与重启恢复回归。

**DoD**：不依赖聊天窗口也能管理和理解自己的学习数据。

#### Day 25：安装、启动与文档

**任务**

- 整理依赖锁、迁移、前端构建和单命令启动。
- 完成 README、架构、配置、隐私、Calibre、限制、故障排查。
- 提供许可明确的 Demo Book 或生成 Fixture 的方法。
- 在干净目录按 README 验证。

**DoD**：文档命令与实际代码一致，不包含尚未实现的占位功能。

#### Day 26：UI、错误状态与调试体验

**任务**

- 完成加载、空、失败、取消、重连、索引降级状态。
- 优化三栏阅读和证据高亮。
- 至少提供简化工具轨迹；完整 Trace 页可按时间删减。
- 做一次从头到尾的真实模型延迟体验检查。

**DoD**：任何网络／Provider 错误都不会让界面永久卡在“思考中”。

#### Day 27：最终评测与面试材料

**任务**

- 冻结代码版本，运行完整测试和评测。
- 保存真实结果、失败案例和 Limitations。
- 制作 5–8 分钟演示脚本和架构讲解。
- 准备面试问题：为什么不是 RAG、为什么单 Agent、如何防伪引文、如何评测、记忆为何需确认。

**产出**：可运行项目、真实报告、演示和面试叙事一致。

#### Day 28：最终验收与缓冲

- 按第 3.5 节逐项勾选。
- 在干净环境再跑一次核心演示。
- 只修复阻塞 Bug，不添加新功能。
- 记录下一版本 Roadmap：PDF、多译本、论证图、MCP。

---

## 20. 每日开发与代码审查节奏

### 20.1 每日开始

```text
1. 查看昨天未通过测试和 Gate。
2. 选择当日唯一主要增量。
3. 让 Claude 输出修改文件、接口影响和测试计划。
4. 确认没有扩张 P0 范围。
5. 创建当日分支或任务提交点。
```

### 20.2 每日结束

```text
1. 运行相关单元测试和至少一条集成路径。
2. 检查是否有未迁移数据库字段或未更新 API 类型。
3. 检查密钥、用户书籍和临时文件未进入 Git。
4. 更新 README 中已经变化的命令。
5. 记录实际完成、实际测试、遗留问题。
6. 提交可回滚的小步 Commit。
```

### 20.3 每个模块的 Definition of Done

- [ ] 公开输入输出有 Pydantic／TypeScript 类型。
- [ ] 正常、空、非法、超时和取消路径已处理。
- [ ] 单元测试验证行为而非仅 Mock 调用。
- [ ] 与相邻模块至少一条集成测试。
- [ ] 错误码和日志可定位。
- [ ] 未破坏 Span、Citation 和 Memory 不变量。
- [ ] 文档与实现一致。
- [ ] 没有以 TODO 形式隐藏 P0 主流程。

---

## 21. 可直接复制给 Claude 的任务提示词

### 21.1 通用任务前缀

```text
你是本项目的资深 Python / Agent 工程师。请先阅读 DEVELOPMENT_SPEC.md、
当前目录树、相关模块和测试，不要立即写代码。

本次只实现：【填写当日一个任务】。

先输出：
1. 你对任务和 P0 边界的理解；
2. 将新增／修改的文件；
3. 数据模型、API 或工具契约是否变化及原因；
4. 正常、失败、超时、取消路径；
5. 单元与集成测试计划；
6. 可能影响的既有功能。

约束：
- 不实现任务外功能；
- 不虚构库 API、哲学原文或测试结果；
- 所有直接引文由后端根据 Span 截取；
- 不静默改变公开契约；
- 不将 Pending Memory 当 Verified Memory；
- 完成后给出实际运行的命令和结果，未运行的明确写 not_run。
```

### 21.2 EPUB Importer 任务

```text
实现 DEVELOPMENT_SPEC 第 6、7 节的第一周 EPUB 垂直切片。
重点：OPF／Spine／Nav、Canonical Blocks、来源位置、文本哈希、质量报告。
先只处理 Fixture，不做 MOBI、向量检索或 Agent。
必须包含异常 XHTML、空章节、目录与 Spine 不一致、非法 Span 测试。
完成后演示：上传 Fixture 后能通过 TOC 和 Block API 读回正文。
```

### 21.3 Agent Loop 任务

```text
实现第 9 节的最小 Python Agent Harness，不依赖 LangGraph 也能单测。
使用项目自有 ModelGateway Protocol 和 ToolRuntime，不把某厂商响应字段泄露到业务层。
实现有限步数、工具错误、超时、取消、事件序列和最终校验前草稿。
为无工具、多工具、参数错误、工具超时、取消、最大步数写行为测试。
不要实现 Multi-Agent，不要把最终回答直接渲染给用户。
```

### 21.4 工具与证据任务

```text
实现第 8、10 节的检索与证据工具。
所有工具结果必须映射回稳定 Block／Span；exact_text 只能由 Repository 生成。
重点测试：未知 Span、非白名单 Span、哈希错误、无后续 Block、
索引未就绪、邻段 max_chars 截断、当前 Block 不得被截掉。
最后给出一条从 ReadingAnchor 到 EvidencePacket 的真实集成测试。
```

### 21.5 LangGraph 任务

```text
将已有 Agent Loop 接入第 11 节 Study Graph。
只增加编排和 Checkpoint，不复制检索、引用、记忆业务逻辑。
实现 evidence_gate、最多两次 repair、无证据停止和可恢复状态。
说明每个节点的输入输出、副作用、失败策略，并运行 Gate B 回归。
```

### 21.6 前端任务

```text
实现第 14、15 节的阅读学习界面垂直切片。
优先完成：当前 Anchor、单 Block 选区偏移、Run 创建、SSE 去重、
证据卡片、跳回高亮、取消与失败重试。
不要只做静态 UI；所有按钮必须接真实 API。
为 DOM Selection 偏移和 SSE 重连写测试，最后演示 Gate B。
```

### 21.7 记忆任务

```text
实现第 13 节的 Memory Proposal / Memory 状态机。
LLM 只能 propose，用户 approve 后才进入 Active Memory。
支持拒绝、编辑后批准、修订、撤销、导出和新会话召回。
重点测试 Pending／Rejected／Revoked 不会作为 Verified 结果返回。
AI 摘要和用户复述必须分字段、分 UI、分导出。
```

### 21.8 评测任务

```text
实现第 17 节评测框架，先读黄金 Case 格式。
建立 Direct LLM、Naive RAG、Full System 三个 Runner。
结果必须保存 Commit、Fixture、模型配置和实际运行状态。
自动指标与人工指标分开，不生成虚构数字。
优先覆盖错引、无证据、错误归属、无后续原文和记忆撤销。
```

### 21.9 Bug 修复任务

```text
不要先改代码。根据以下真实日志和复现步骤定位根因：
【粘贴日志、Run ID、输入、预期和实际】。

先区分：文本解析、坐标、检索、模型输出、工具运行时、图状态、API、前端状态。
给出最小复现测试，再做最小修复。
修复后只重跑受影响测试和核心 Gate，不借修 Bug 重写架构。
```

---

## 22. 最终面试交付与演示结构

### 22.1 五分钟演示脚本

1. **30 秒：痛点**  
   展示通用模型生成了一句无法在当前版本定位的“原文”，说明问题是位置和证据失控，而非单纯措辞不好。
2. **45 秒：导入与书籍模型**  
   上传 EPUB／MOBI，展示目录、段落、版本和解析报告。
3. **60 秒：证据约束问答**  
   选中段落提问，展示工具轨迹、真实 Span、原文和版本位置。
4. **30 秒：防伪引文测试**  
   展示未知 Span／哈希错误会被拒绝，无后续原文时不会续编。
5. **45 秒：连续句读与教学**  
   展示邻段读取和 Socratic Hint Level。
6. **45 秒：学习与记忆**  
   提案、用户批准、重启恢复、新会话召回、撤销。
7. **45 秒：评估与边界**  
   展示 Direct／Naive RAG／Full System 对比和真实失败案例。

### 22.2 面试技术主线

```text
问题：通用 LLM 的生成机制＋孤立上下文＋朴素 Chunk RAG 导致错引
→ 领域建模：Work／Edition／Document／Block／Span
→ 工程机制：Canonical Store＋工具白名单＋证据坐标＋后端引文渲染
→ Agent：有限 Loop＋LangGraph 证据门禁＋Checkpoint
→ 学习：模式化 Teaching Policy＋Verified Memory
→ 质量：Golden Cases＋Baseline＋对抗测试＋真实 Trace
→ 边界：解释仍可能错误，版本页码不可凭空生成
```

### 22.3 最有价值的架构权衡

- 为什么用 LangChain 做适配、但不把 Canonical Text 交给通用 Document Loader；
- 为什么保留自有 Agent Loop，同时使用 LangGraph，而不是二者择一；
- 为什么单 Agent 比多 Agent 更容易验证和恢复；
- 为什么向量索引可以删除重建，而 Block／Span 必须稳定；
- 为什么“引文完整性”可程序化保障，“解释正确性”仍需人工评估；
- 为什么长期记忆需要提案和撤销，而不是聊天历史无限累积；
- 为什么本地优先仍要显式提示云端模型的数据边界。

---

## 23. 开发启动清单

第一天按顺序执行，不跳步：

- [ ] 创建仓库并将本文档保存为 `DEVELOPMENT_SPEC.md`。
- [ ] 将 P0、Non-goals、Gate A–D 加入任务看板。
- [ ] 准备两个许可明确的 EPUB Fixture：一个简单、一个含目录与注释。
- [ ] 初始化 Python 与前端骨架。
- [ ] 建立数据库迁移、配置、健康检查和测试。
- [ ] 让 Claude 使用第 21.1、21.2 节提示词开始 EPUB 切片。
- [ ] 在通过 Gate A 前，不开发 Multi-Agent、MCP、知识图谱和复杂概念关系。

**项目完成标准不是“接入多少框架”，而是：用户提出的每条原文证据都能复核，系统的每次失败都可诊断，学习者的每条长期记忆都可追踪和撤销。**

---

## 24. 官方参考资料

实现具体 API 时以所选依赖版本的官方文档为准，不根据本文档猜测框架签名。

- LangGraph：<https://github.com/langchain-ai/langgraph>
- LangChain：<https://github.com/langchain-ai/langchain>
- pi-mono／Pi：<https://github.com/badlogic/pi-mono>
- DeepSeek Harness：<https://github.com/deepseek-ai/deepseek-harness>
- FastAPI：<https://fastapi.tiangolo.com/>
- Pydantic：<https://docs.pydantic.dev/>
- SQLAlchemy：<https://docs.sqlalchemy.org/>
- Alembic：<https://alembic.sqlalchemy.org/>
- EbookLib：<https://github.com/aerkalov/ebooklib>
- Calibre：<https://calibre-ebook.com/>
- SQLite FTS5：<https://www.sqlite.org/fts5.html>
- sqlite-vec：<https://github.com/asg017/sqlite-vec>

---

## 附录 A：实现决策记录（RFC，2026-12-08）

> 下列内容不改变第 6 节核心数据契约，只记录 Day 0 实测后的落地取舍。实现以本附录为准；如与正文冲突，先更新正文。

### A.1 中文精确检索

- 实测：stdlib SQLite 3.53.1 的 FTS5 `trigram` 分词器无法匹配 2 字中文查询（`先验`、`唯心` 返回空），英文子串与带引号短语正常。
- 决策：FTS5 正文列使用 `unicode61`；另建 jieba 预分词影子列，索引与查询共用同一分词器。Span 仍从原始 Block 文本按坐标切片，影子列只参与排名。
- 验收：`search_exact` 对任意 ≥2 字中文查询可召回所在 Block，且返回 Span 的 `exact_text` 必须等于原文切片。

### A.2 向量检索后端

- 实测：`sqlite_vec` 未安装；单用户、块级规模（万级）下 numpy 暴力 cosine 足够。
- 决策：第 2 周实现 `VectorIndex` Protocol 的 numpy adapter；`sqlite-vec` 作为可选后端，不得让 API 或工具层感知具体实现。
- 验收：删除向量索引文件后，目录、正文、Span 与精确检索仍完整可用。

### A.3 测试用书

- 不使用谢林中译本 PDF 与商务译本（版权不可公开分发）。
- 使用两个公共领域 Fixture：Gutenberg 英文 EPUB（含多级目录与脚注）+ 自建公共领域《庄子》中文 EPUB，覆盖 CJK 与目录/注释测试。

### A.4 Prompt 语言

- P0 只维护 `zh`；新增语种必须同时补齐占位符与结构化输出校验用例。不得出现某语种缺字段导致运行时 `KeyError`。
