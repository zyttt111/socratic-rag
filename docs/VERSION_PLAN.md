# VERSION_PLAN — 本地哲学阅读学习 Agent 版本路线图

> 2026-11-17 | 依据：全仓库实读 + 运行时验证（非 README 宣称）
> 产品定义：**本地部署、单用户优先、AI 陪读哲学文献**。
> 与既有文档关系：`DEVELOPMENT_PLAN.md` / `docs/ROADMAP.md` 是"企业级 Agent / 面试"视角；本文是"可交付产品"视角，优先级不同，见第 9 节。

---

## 0. 产品定义与三条不可妥协的承诺

目标用户的完整闭环：

```
导入书籍 → 解析结构与章节 → 建立知识库 → 按书阅读 → 提问/精读 → 引证可回跳 → 笔记/复习
```

三条承诺（任何版本不得破坏）：

1. **本地可用**：一条命令启动，核心链路不依赖云服务（LLM 可选云端 API；数据与索引全在本地）。
2. **书级隔离**：每个回答只基于当前选中的书/知识库，引证必须能定位到 书 → 章 → 页/段。
3. **数据可重建**：书籍可增量入库、可删除、可重建；不产生孤儿 chunk / 孤儿图谱节点。

降级承诺（可以晚做）：多用户、云端托管、多 Agent 辩论、企业级可观测性。

---

## 1. 实测基线（v0.1，2026-11-17）

| 模块 | 实际状态 | 证据 |
|---|---|---|
| RAG 向量检索 | 可用 | `src/rag/qdrant_client.py`，本机已有 `data/qdrant_local`（7.9 MB，仅谢林一书） |
| BM25 混合检索 | **默认不可用** | `HybridSearcher` 每次新建空 `BM25Index`，生产路径无 `fit()`；`search()` 直接抛 `ValueError`（`src/rag/bm25.py:57`）。仅 `close_reading.py:217` 用临时 hack 加载 200 条 |
| Qdrant local 模式 | **单进程独占** | 运行时验证：第二个 `QdrantClient(path=...)` 直接抛 `Storage folder ... already accessed`。API、UI、入库脚本各起进程即冲突 |
| UI 问答 | **必崩** | `ui/app.py:101` 读取 `src['location']`，而 `RAGChain._extract_sources`（`src/rag/rag_chain.py:118-127`）根本不返回该字段 → `KeyError` |
| `/api/query` | 名义存在、产品不可用 | `src/api/main.py:89` 的 `question` 是 query 参数而非 body；无 book_id、无流式、每次请求新建 `RAGChain` |
| 书籍入库 | **只支持"预先放好文件名"的书** | `scripts/rebuild_index.py:50-83` 靠文件名硬编码映射；未知书 philosopher="未知"；上传接口只存文件（`src/api/main.py:40-69`） |
| 结构感知切分 | 有函数、未接入 | `src/data/splitter.py:70 split_by_chapter()` 存在，但 `rebuild_index.py:133` 用的是无章节信息的 `split_text()` |
| 引证元数据 | 只有 page / chunk_index | 无 chapter、section、para_index、char offset；PDF page 注释称"+1"但代码没加（`rebuild_index.py:126-129`） |
| 引证校验（反幻觉） | **不存在** | 全仓库无 `[n]` 与检索结果的对应校验 |
| 书籍目录 / 状态 | 不存在 | 只有 `data/raw` 目录列表（`src/api/main.py:72-86`）；无书表、无章节、无入库进度、无删除 |
| 通用概念抽取 | **一次性脚本** | `scripts/build_schelling.py` 硬编码谢林元数据与章节；`close_reading.py:72,86,99` 硬编码 354 页与"谢林" |
| 精读 / 推荐 / 记忆 | 存在但是单书 demo | `src/agents/close_reading.py`、`recommender.py`、`memory.py`；推荐仍用正则解析 YAML（`recommender.py:104`） |
| 前端 | Streamlit 单体 demo | 5 Tab 中辩论为占位文案、图谱只有计数+概念查询；**没有阅读器**；UI 直接 import 业务类，不走 API |
| 评估 | 从未产出报告 | `docs/eval_reports/` 为空；评估集仅 3 + 5 题 |
| 测试 | 依赖真实 API/数据 | `tests/test_rag.py`、`test_core.py` 需 DEEPSEEK_API_KEY 与已建索引 |
| 部署 | 只有中间件 compose | 无 Dockerfile；本机未装 Docker；Qdrant 走 embedded 模式 |
| 格式支持 | `.txt/.pdf/.md` | 无 EPUB；MinerU 扫描版解析已实现但未接入管线（`src/data/loader.py:58,166`） |

**结论：当前是"单本书 + 预处理好的 demo"，不是"导入任意书籍 → 知识库 → 阅读"的工具。**
核心缺口不在 Agent 花活，而在**入库管线 + 数据所有权架构 + API/阅读前端**。

---

## 1.5 v0.1 发布口径（GitHub 首个可跑版本）

**定义**：v0.1 = **一本真实的中文哲学书（谢林《先验唯心论体系》）能被导入、索引并完成带引证的问答**，在干净环境按 README 可复现。不承诺"任意书籍全自动入库"。

**必须包含（阻塞发布）**

| 项 | 验收命令 / 判断 |
|---|---|
| 已实现功能据实标注 | README 移除或标 🚧：辩论 Tab、`/api/debate`、图增强检索、默认 Rerank、5 位哲学家 |
| `LICENSE` 文件 | README 链接 `LICENSE` 不 404 |
| 演示数据管线 | 用已提交的 `data/processed/schelling-ti/*.json` 切分块即可建立索引，无需用户先有 32MB PDF |
| 可选 PDF 入口 | PDF 存在时覆盖同名 processed 缓存；不存在时只用 JSON，文档写清两种路径 |
| 单进程数据所有权 | API 持有 Qdrant 单例；UI 不直接 import 业务类，改走 HTTP（否则多进程锁冲突） |
| 搜索链路真实可用 | BM25 懒加载建索引；指定书时 BM25/向量都按 `book` 过滤 |
| 引证字段与页码 | UI 不再 `KeyError`；引用显示 书/章/页/段 |
| 引证校验（最小版） | 校验 `[n]` 序号存在且引文片段命中对应 chunk；不通过则标注"未通过校验"，不静默通过 |
| API 契约 | `POST /api/query` body 含 `question/book_id/top_k`；`/api/books` 返回状态；OpenAPI 可见 |
| 一键启动 | 至少 `uv run phil-serve`（API + UI 单进程或 UI 仅连 API）+ 启动自检 |
| 离线单测 | `get_llm`/embedding 可 mock；`pytest` 不依赖真实 API 也能绿 |
| 第一份真实评估报告 | `docs/eval_reports/` 有 JSON，README 指标引用它而非空链接 |
| 文档诚实化 | 删除"10 本默认下载 / 6 周学习路径 / 12 个亮点全 ✅"等与当前实现不符的表述 |

**可延后到 v0.2 / v0.3**

- 任意 PDF/EPUB 全自动结构解析、人工校正 UI
- 多书书架管理、删除/重建、任务进度
- 多副本去重与并发 embedding 流水线
- 笔记列表/复习、SSE 流式（v0.4）
- 概念批量抽取图谱化（v0.5）
- 一键 Lite/Full 双模式与 Dockerfile（v0.6）
- 辩论、persona 运行时、GraphRAG、MCP、多用户

**现有内容处置建议（公开仓库）**

- 提交：`src/` 现有代码（修完 P0 后）、`data/yaml/`（档案，自制内容）、`data/eval/`（自制题）、`data/processed/schelling-ti/*.json`（自制处理产物，需确认可公开）、`docs/`、`tests/`
- 不提交：`data/raw/`（32MB 原著，版权+体积）、`data/qdrant_local/`、`data/memory.db`、`.env`
- 待确认：`DEVELOPMENT_PLAN.md`（含面试/内部规划）是否公开；`docs/ROADMAP.md`、`docs/TODO.md` 的面试导向内容是否保留在公开仓库
- 新增：`LICENSE`（你当前 pyproject 声明 MIT 但无文件）；`CHANGELOG.md`；`docs/VERSION_PLAN.md`（本文）

---

## 2. 差距清单（按产品闭环排序）

### P0 — 不解决则产品不成立

| # | 缺口 | 当前 | 目标 |
|---|---|---|---|
| P0-1 | 单进程数据所有权 | 每个调用新建 Qdrant client；多进程必冲突 | 全局单例 `DataStore` 独占 Qdrant；UI 只经 HTTP 访问 API；入库在 API 进程内受控执行 |
| P0-2 | 通用入库管线 | 文件名启发式 + 通用切分 | 任意 PDF/TXT/MD/EPUB → 结构解析 → 章/段/chunk → 批量 embedding → 索引 → 目录登记；可预览、可校正、可重试 |
| P0-3 | 书级检索隔离 | `filter_conditions` 只作用于向量检索，BM25 全库召回（`src/rag/hybrid_search.py:63`） | BM25 与向量都按 `book_id` 过滤；问答默认锁定当前书 |
| P0-4 | 引用即数据结构 | 只有 page/chunk | chunk 必带 `book_id/chapter_index/chapter_title/para_index/page/char_start/char_end`，前端可回跳 |
| P0-5 | 引证校验 | 无 | 解析 `[n]`、校验序号存在、校验引文片段确实出现在对应 chunk；不通过则降级/重试并记录指标 |
| P0-6 | 书架与生命周期 | 无 | 书列表/状态/进度/删除/重建；删除时同步清理 Qdrant points、目录、processed 缓存、图谱节点 |
| P0-7 | 阅读器 | 无 | 目录树 → 章节 → 段落视图；侧栏 AI（解释/追问/笔记）；引证点击回跳原文 |
| P0-8 | 真正可用的 API | 3 个零散接口 | books / jobs / toc / paragraphs / chat(SSE) / notes / search，全部有 Pydantic schema |
| P0-9 | 本地一键启动 | 5 条命令 + 依赖 Docker | `phil serve` 启动 API + UI（UI 只连 localhost API）；启动自检（模型、索引、端口、密钥） |
| P0-10 | 最小质量基线 | 无 mock、无真实评估 | 可离线单测（mock LLM/embedding）+ 一份真实 RAGAS 报告 + 引证通过率指标 |

### P1 — 核心体验

| # | 缺口 | 目标 |
|---|---|---|
| P1-1 | 通用概念/关系抽取 | 从入库管线产出 concept/relation，写目录 SQLite，Neo4j 可选 |
| P1-2 | 阅读学习闭环 | 进度恢复（不再 `COUNT(*)` hack）、笔记列表、按章节复习、推荐基于真实目录 |
| P1-3 | 流式输出 | `/api/chat` SSE + 前端逐字显示，避免长答案卡 UI |
| P1-4 | EPUB / 扫描 PDF | EPUB 章节解析（ebooklib）；MinerU 接入并给出"扫描版降级"提示 |
| P1-5 | 图谱轻量模式 | 无 Docker 时用 SQLite 关系表提供概念关联/影响链；Neo4j 作为 Full 模式增强 |
| P1-6 | 检索质量 | query 改写（可选）、reranker 默认评估后开启、按书/按章过滤、空结果兜底 |

### P2 — 差异化（产品跑通后再做）

- GraphRAG 多跳（概念→哲学家→著作路径注入 context）
- 跨文化对比、思想实验、人物视角切换（persona 运行时）
- Markdown / Anki / Mermaid 导出
- 可选 Ollama 本地 LLM fallback（完全离线）
- 评估集扩至每书 ≥20 题，badcase 分析

### P3 — 明确后置（不要在当前版本做）

- Multi-Agent 辩论（现有计划里被列为 Phase 1，但对本产品是"演示功能"，不是阅读工具刚需）
- LangGraph 全量状态机编排（当工具数 ≥3 且路由确实复杂时再上）
- 企业级 observability / JWT / 多租户 / Celery / MCP
- React/Next 前端迁移（先验证交互，见 ADR-5）

---

## 3. 关键架构决策（ADR）

### ADR-1 单进程数据所有权 + API-first

**决定**：Qdrant（embedded local 模式）只由 API 进程持有；UI、CLI 均通过 HTTP 访问 API；入库作为 API 进程内的受控任务（串行队列 + 写锁）。
**理由**：已实测 local 模式文件锁不可多实例；Streamlit 直接 import 业务类会让"本地部署"在多进程下必然崩。
**做法**：
- `src/rag/store.py`：`@lru_cache` 的 `get_store()`，封装 search/upsert/delete/scroll，持有唯一 client。
- `src/ingest/jobs.py`：`queue.Queue` + 单 worker thread；`upsert` 与 `search` 通过 `threading.RLock` 串行化写读。
- UI 禁止 import `RAGChain`/`HybridSearcher`。
**可选 Full 模式**：`QDRANT_MODE=remote` + docker，允许并发，但 Lite 为默认。

### ADR-2 Lite / Full 双部署模式

| 模式 | 依赖 | 能力 | 默认 |
|---|---|---|---|
| Lite | 仅 Python + 本地文件 | Qdrant embedded + SQLite 目录/笔记/关系；无 Neo4j/Redis | ✅ |
| Full | Docker（Qdrant server + Neo4j） | 并发检索、图谱可视化、更大规模 | 可选 |

**理由**：本机没有 Docker；"本地部署"不能让用户先装 Neo4j。图谱能力用 SQLite 兜底，Neo4j 仅增强。

### ADR-3 结构感知入库 + 人工校正

**决定**：解析结果先落目录库并可预览；章节识别失败时允许用户在 UI 中改章节边界，再触发索引。
**理由**：哲学 PDF（尤其扫描版/多栏/古籍）没有稳定的自动结构化，纯自动化会把"章"切错，直接毁掉引证。
**做法**：`parsed` 状态可编辑（章节标题、起止页）；`chunked` 后锁定；重建可只对单章。

### ADR-4 引用即数据结构

**决定**：引证不是 prompt 文案，而是 chunk 的一等元数据 + 校验器。
**chunk schema（Qdrant payload 必填）**：

```
book_id, book_title, philosopher
chapter_index, chapter_title
section            # 可选，如 "§12"
page               # 1-based，PDF 原生页码
para_index         # 章内段落序号
chunk_index        # 全书 chunk 序号
char_start, char_end
source_file, file_hash
```

引用清单展示 `《书》哲学家 第X章「标题」 P.xx 第x段`；前端用 `book_id + chunk_index` 回跳。

### ADR-5 前端策略：Streamlit 验证 → 按门槛迁移

**决定**：v0.3–v0.4 继续用 Streamlit，把"书架 + 解析预览 + 阅读器 + AI 侧栏"跑通；v0.5 设置迁移门槛——若段落级高亮、笔记锚点、键盘导航成为日常阻塞，再迁 React/Next。
**理由**：当前瓶颈是数据管线，不是组件库；先验证交互，再付前端工程成本。

---

## 4. 开发顺序（关键路径）

```
Sprint 0（2–3 天）  修复可用性
  ├─ Qdrant 单例/单进程数据所有权
  ├─ BM25 真正建索引 + 书级过滤
  ├─ UI 引证字段 / 页码 +1 / API body
  └─ 跑出第一份真实评估基线
        │
        ▼
v0.3（7–10 天）  通用入库 + 书架 + 引证校验      ★ 当前最重要
  ├─ src/ingest/（解析/目录/切分/批量 embedding/幂等/删除）
  ├─ 目录 SQLite（books/chapters/chunks/jobs）
  ├─ 解析预览 + 人工校正
  └─ 书级问答 + citation validator
        │
        ▼
v0.4（5–7 天）  阅读学习闭环
  ├─ 阅读器（目录/章节/段落/AI 侧栏/引证回跳）
  ├─ 进度恢复、笔记列表
  ├─ SSE 流式
  └─ 精读 Agent 通用化（去掉 354 页/谢林硬编码）
        │
        ├───────────────┐
        ▼               ▼
v0.5（5–7 天）      v0.6（3–5 天）
概念抽取 + 图谱/推荐   本地一键部署 + 质量门槛
        │               │
        └───────┬───────┘
                ▼
             v1.0 稳定发布
```

**依赖判断**：
- 没有 P0-2 入库，阅读器无内容可读、评估无题可测，所有下游都是空转。
- 没有 P0-1，入库和 API/UI 同时运行就崩，无法验证 P0-2。
- 引证校验必须和"可回跳元数据"一起做，否则只能校验序号存在，不能校验内容。

**现在不要做**：辩论、LangGraph 全量编排、MCP、多用户、CI 全家桶、GraphRAG。它们不阻塞产品闭环，且会稀释唯一的瓶颈。

---

## 5. 当前最重要的开发内容（Sprint 0 + v0.3）

### Sprint 0：先让现有链路真的能跑（2–3 天）

| # | 任务 | 文件 | 验收 |
|---|---|---|---|
| 0.1 | Qdrant 单例 + 关闭钩子 | `src/rag/qdrant_client.py`、`src/api/main.py` | 同进程反复查询不报锁；API 启动后 UI 经 HTTP 查询成功 |
| 0.2 | BM25 从目录/Qdrant 懒加载并缓存；加 `book` 过滤 | `src/rag/hybrid_search.py`、`src/rag/bm25.py` | 混合检索不抛 `ValueError`；指定书时 BM25 不串书 |
| 0.3 | 修 UI 引证 `location` 字段、页码 1-based | `ui/app.py:101`、`scripts/rebuild_index.py:126` | 问答 Tab 不 `KeyError`；引用页码与 PDF 对齐 |
| 0.4 | `/api/query` 改 POST body（`question`, `book_id`, `top_k`） | `src/api/main.py` | OpenAPI 可见 schema；curl 可调用 |
| 0.5 | 评估基线 | `scripts/run_eval.py` | `docs/eval_reports/` 出现第一份真实报告并记入 README |

### v0.3：通用入库（这是"最重要的一个模块"）

新增模块：

```
src/ingest/
├── models.py      # BookManifest, ChapterSpan, ChunkMeta, JobState
├── parser.py      # 目录/章节识别（PDF 书签 > 标题正则 > 空行段落），产出干跑预览
├── chunker.py     # 章节内切分，写全 citation metadata
├── pipeline.py    # parse → clean → chunk → embed(batch) → index → extract(可选)
├── catalog.py     # SQLite: books/chapters/chunks/jobs/notes/progress
└── jobs.py        # 串行任务队列 + 进度/失败恢复
src/rag/
├── store.py       # 单例 DataStore：search/upsert/delete_by_book/scroll
└── citation.py    # 引证校验器
src/api/routers/
├── books.py       # list/upload/delete/reindex/toc/paragraphs
├── jobs.py        # 状态/进度
└── chat.py        # 书级问答（v0.4 加 SSE）
```

**验收标准**：
1. 上传 3 本异构书（Gutenberg TXT、文本层 PDF、中文扫描/双栏 PDF），均在 UI 可见并入库；失败的书给出可读原因。
2. 同一文件二次入库不重复；删除书后 Qdrant/目录/缓存无残留。
3. 指定 `book_id` 提问，检索结果 100% 来自该书；引用可显示到章/页/段。
4. 引证校验器对 20 个生成答案：能识别不存在的 `[n]`、能识别"标了引用但原文没有该句"的伪造引用。
5. 300 页书在 CPU 上入库 ≤15 分钟（批量 embedding，不再逐 chunk `embed_query`）。

**明确不做**：概念抽取先可选开关（不阻塞入库）；Neo4j 不参与 Lite 模式。

---

## 6. 版本计划

> 版本号规则：产品闭环未稳定前保持 0.x；"新机器一条命令 → 导入 → 阅读 → 有引证的问答 → 笔记"成立时发 v1.0。

### v0.2.0 — 可用性修复（Sprint 0）

- 目标：现有单书链路真实可跑，有第一份评估报告。
- 范围：P0-1、P0-3（最小版）、P0-4（页码修正）、P0-8（query schema）、评估基线。
- 不含：入库管线、阅读器。
- 退出条件：`/api/query` + UI 问答 + 混合检索在同一运行架构下稳定；评估报告入库。

### v0.3.0 — 通用入库与书架（★ 当前主线）

- 目标：任意书可导入、可预览、可校正、可删除、可重建，并进入书级知识库。
- 范围：P0-2、P0-4、P0-5、P0-6、P0-8 的 books/jobs 部分；EPUB 支持（P1-4 前半）。
- 交付：`src/ingest/`、目录 SQLite、`DataStore`、`citation.py`、解析预览 UI、书架 UI。
- 验收：第 5 节 5 条。
- 不含：概念图谱、阅读器正文页（仅预览/书架）。

### v0.4.0 — 阅读学习闭环

- 目标：从"能查"变成"能读"。
- 范围：P0-7、P1-2、P1-3；精读 Agent 通用化；引证点击回跳原文；阅读进度落库。
- 交付：`/toc`、`/paragraphs`、`/chat` SSE、笔记 API；Streamlit 阅读器（目录 + 段落 + AI 侧栏）。
- 验收：
  - 连续阅读整本书，退出后进度可恢复；
  - 每条 AI 回答的引证可点击并定位到原文段落；
  - 苏格拉底/精读模式不再硬编码书与页数（`close_reading.py:72,86,99` 清除）。
- 不含：图谱、推荐改版、React。

### v0.5.0 — 概念、图谱与推荐

- 目标：知识图谱从"种子 YAML"变成"从书里长出来"。
- 范围：P1-1、P1-5、P1-6；推荐改用目录 + 进度；概念卡片。
- 交付：批式概念/关系抽取（`with_structured_output`，去正则）、Lite 关系表、Full Neo4j builder、按书图谱查询、概念回链到段落。
- 验收：一本书产出 ≥40 个可用概念，每个概念至少 1 条原文定位；图谱查询能回到原文 chunk。
- 决策点：前端迁移 React/Next（ADR-5 门槛评估）。

### v0.6.0 — 本地部署与质量门槛

- 目标：换一台机器 10 分钟可用。
- 范围：P0-9、P0-10 后半；`phil serve`；配置向导；备份/恢复；启动自检；离线测试；评估集扩到 ≥20 题/书并出报告。
- 交付：`scripts/serve.py`、`Dockerfile`（可选 Full）、`phil doctor`、`data/backups`、CI（lint + 离线单测）。
- 验收：
  - 全新环境按 README 一条命令启动，无需 Docker（Lite）；
  - `phil doctor` 能指出密钥/索引/端口/模型问题；
  - 测试不依赖真实 API，CI 绿灯；
  - Faithfulness ≥0.85、Context Precision ≥0.75（或记录未达标的改进项）。
- 不含：多用户、辩论、MCP。

### v1.0.0 — 稳定发布

- 目标：产品承诺全部成立，可长期自用/小范围分发。
- 范围：稳定性、错误恢复、数据迁移（目录 schema 版本号）、文档与 demo、导出（Markdown/Anki）、可选 Ollama 离线 LLM。
- 退出条件：v0.3–v0.6 验收项回归通过；引证通过率 ≥95%；连续使用 2 周无数据损坏。
- 发布物：tag、CHANGELOG、迁移脚本、示例书 1 本 + 评估报告。

### v1.x — 候选（按用户反馈排序，默认后置）

1. 多用户与认证（仅当确实要共享服务）
2. Multi-Agent 辩论 / 人物视角（作为学习玩法，不是阅读刚需）
3. GraphRAG 多跳与跨文化对比
4. MCP Server（把书库/概念查询暴露给外部 Agent）
5. 企业级可观测性与成本配额

---

## 7. 质量与评估门槛

| 指标 | v0.3 | v0.6 | v1.0 |
|---|---|---|---|
| 入库成功率（文本层 PDF/TXT/MD/EPUB） | ≥90% | ≥95% | ≥98% |
| 引用可回跳率 | ≥90% | ≥95% | ≥98% |
| 引证校验通过率（抽查） | ≥85% | ≥90% | ≥95% |
| RAGAS Faithfulness | 记录基线 | ≥0.85 | ≥0.85 |
| RAGAS Context Precision | 记录基线 | ≥0.75 | ≥0.75 |
| 离线单测覆盖核心管线 | 关键路径 | 60% | 保持 |

**评估集策略**：每本书 ≥20 题（概念/论证/对比/引证定位四类），随书入库一起产出；报告固定写入 `docs/eval_reports/`，README 只引用真实报告。

---

## 8. 主要风险

| 风险 | 影响 | 缓解 |
|---|---|---|
| PDF 结构解析不可靠（扫描/双栏/古籍） | 章节切错 → 引证失效 | 解析预览 + 人工校正（ADR-3）；MinerU 显式降级提示；不自动承诺"完美解析" |
| Qdrant embedded 并发/性能 | 入库时检索卡顿 | 单写锁 + 串行任务；Full 模式可切 server；入库期间只读旧索引 |
| CPU embedding 慢（bge-large-zh） | 入库时间长 | 批量 `embed_documents`；可配置小模型/GPU；进度可视化 |
| Neo4j 本地依赖 | 部署门槛 | Lite 用 SQLite 关系表；Neo4j 仅 Full |
| 前端返工 | 拖慢主线 | ADR-5 门槛式迁移，先 Streamlit 验证 |
| 评估集自嗨 | 质量不可信 | 题从真实书章节生成，必须含"原文不可回答"的拒答题 |
| 版权/来源 | 分发受限 | 只分发管线与 YAML 档案；原著由用户自行导入 |

---

## 9. 与现有计划文档的关系

- `DEVELOPMENT_PLAN.md` / `docs/ROADMAP.md` 的 P0 是 "LangGraph + 工具集 + 辩论 + Persona"，面向"企业级 Agent / 面试"。
- 本文不改其工程目标，只做**产品优先级重排**：
  - 保留且提前：引证校验器、测试 mock 层、评估闭环。
  - 后置：LangGraph 全量编排、Multi-Agent 辩论、可观测性、认证/多租户。
- 建议把 `DEVELOPMENT_PLAN.md` 标注为 "Engineering track（v1.x 之后）"，避免两份计划同时在 P0 抢工期。

---

## 10. 立即行动清单（按顺序）

1. **修数据所有权**：`src/rag/qdrant_client.py` 加单例 + `close`，`src/api/main.py` 生命周期管理；UI 改走 HTTP。（0.5 天）
2. **修 BM25**：`HybridSearcher` 懒加载目录全文建索引，缓存并按 `book_id` 过滤；删除 `close_reading` 的 200 条 hack。（0.5 天）
3. **修引证字段/页码**：`ui/app.py:101`、`rebuild_index.py:126`；给 sources 增加 `location`/`chapter`。（0.5 天）
4. **立目录库**：新建 `src/ingest/catalog.py`（books/chapters/chunks/jobs），先支撑现有单书，再扩展。（0.5 天）
5. **跑评估基线**：`uv run phil-eval`，把报告提交并修正 README 的指标宣称。（0.5 天）
6. 进入 v0.3：先写 `parser.py` + 入库干跑预览，再写批量 embedding 与幂等索引。

> 一句话：**当前最重要的不是"更聪明的 Agent"，而是"让任意一本书可靠地变成可引证的知识库"；Sprint 0 把地基修平，v0.3 全部投入入库管线。**
