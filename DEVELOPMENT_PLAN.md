# 企业级 Agent 改造开发计划

> 2026-08 创建 | 依据：对全工程源码实读后的差距分析（~4200 行 Python + ~1200 行 YAML）
> 与 `docs/ROADMAP.md` 的关系：ROADMAP 是面试导向的 56 天排期，本文是从"完整企业级 Agent"系统框架出发的差距清单、阶段计划与目标模块拆分。两者兼容：P0≈Phase 1，P1≈Phase 2，P2≈Phase 3，本文额外补充 Phase 4 生产化。

---

## 一、现状诊断

**一句话：这是一个"能跑的 RAG demo"，距离"企业级 Agent 系统"还差三个量级** —— 检索闭环是真实可用的，但 Agent 编排、工程化、观测、安全几乎为零。

- 已实现：RAG 全链路（BM25 + 向量 + RRF）、苏格拉底 Agent、句读/推荐/记忆、Neo4j builder、RAGAS evaluator
- 空模块：`src/agents/{debate, graph, philosophers, tools}/` 仅 README，无代码
- 关键缺口信号：`docs/eval_reports/` 为空（评估从没跑出过报告）、Redis 已装未用、websockets 已装未用、Celery 已装未用

---

## 二、按企业级 Agent 参考架构的差距清单

### 1. Agent 编排层（最核心差距）

| 维度 | 现状 | 企业级要求 |
|---|---|---|
| 工作流 | 无 LangGraph。socrates / close_reading / recommender 是各自独立的类，直接 `llm.ainvoke()`，无状态机、无路由、无 checkpoint | 状态机编排、条件路由（问题类型→链路）、human-in-the-loop |
| 工具调用 | `agents/tools/` 为空。检索是硬编码在 Agent 内部 `searcher.search()`，不是 tool 协议 | Agent 自主选择工具（文献/概念/图谱），统一 Tool schema + 错误兜底 |
| 多 Agent | 辩论是空目录 | 回合调度、发言协议、裁判、终止收敛 |
| Persona | persona YAML 存在但无人加载 | YAML → system prompt 注入管线 |
| 记忆 | SQLite 单表，无分层；`close_reading.py` 用 `COUNT(*)` 猜阅读进度（hack） | 工作记忆 / 情景记忆 / 语义记忆分层 + 向量记忆 |
| 上下文管理 | 只保留最近 6 轮，无压缩、无摘要、无 token 预算 | 上下文窗口裁剪、摘要压缩、预算控制 |
| 反思纠错 | 无 | reflection / self-correction 机制 |

### 2. RAG 数据层

- 数据管道是顺序脚本不是管道：`rebuild_index.py` 无失败恢复、无幂等保障（有 hash 缓存但写一半失败会留下脏 collection）
- 引证校验是空的：产品核心承诺是"每个论点必须引用原文"，但代码里没有任何机制验证答案中的 `[1][2][3]` 是否真的对应检索结果 —— 反幻觉纯靠 prompt 自觉
- 无 query 改写 / 扩展 / HyDE；reranker 已装但 `use_rerank=False` 默认关闭
- Neo4j 只写不读（除一个 API 查询），GraphRAG 完全空白
- 无 chunk 策略实验、无检索质量监控

### 3. LLM 网关层

- `get_llm()` 有 retry（tenacity）但无 fallback、无熔断、无超时 —— DeepSeek 挂了整个服务就挂
- 无 token/成本统计（`count_tokens` 是粗糙估算，tiktoken 装了没用）
- 结构化输出靠"prompt 要求 + 正则解析"（recommender 的 `_parse_yaml_response`、close_reading 的 Claude list 兼容），应全面改用 `with_structured_output` / Pydantic
- 无 prompt 版本管理、无 LLM 语义缓存（Redis 装了没用）、无 rate limit

### 4. API 与产品层

- 无认证/授权：`user_id` 是前端随意传的字符串，无用户系统
- 无会话管理（历史不落服务端）
- 无流式（websockets 依赖已装未用）；无异步任务（Celery 已装未用，`/api/upload` 同步阻塞）
- 无限流、无分页、错误码不规范；Agent 能力（苏格拉底/句读）没通过 API 暴露，UI 直接 import 类
- UI 是 402 行单体脚本，无组件化

### 5. 存储层

- SQLite 单文件：无并发、无迁移（alembic）、无索引（`reading_history.user_id` 无索引）
- Qdrant local 模式只适合开发，无备份策略；上传书籍直接落本地磁盘，无对象存储
- Redis 完全未使用（缓存/会话/队列三件套都空着）

### 6. 可观测性（企业级硬门槛）

- 只有 loguru 打印，无结构化日志（JSON）、无 request correlation id
- 无 tracing：LLM 延迟、检索延迟、token 消耗全部不可见
- 无指标：检索命中率、空检索率、幻觉率、成本

### 7. 评估与质量

- evaluator 存在但 `docs/eval_reports/` 是空的 —— 从没跑出过报告
- 测试 112 行且 `test_rag_chain_query` 真调 API + 真数据库，CI 不可行；无 LLM mock
- 无 badcase 分析流程、无回归测试集、无 A/B

### 8. 安全与治理

- 无提示注入防护、无输出校验 guardrail、无审计日志、无内容安全过滤、无密钥管理方案

### 9. 工程实践

- 无 CI、无 Dockerfile（只有 compose 起中间件）、mypy 配了没跑、无数据库迁移

---

## 三、初步开发计划（4 个阶段）

> 排期按半日开发节奏估算；每阶段可独立交付、可演示、可讲取舍。

### Phase 1 · 功能闭环（约 2–3 周）——先圆 README

| 模块 | 内容 | 验收标准 |
|---|---|---|
| LangGraph 工作流 | `socratic_flow.py`：问题类型条件路由（概念问答→RAG / 追问→苏格拉底 / 对比→辩论）+ 状态管理 + checkpoint | 1 张状态图（Mermaid）+ 路由 demo |
| Agent 工具集 | 文献搜索 / 概念查询 / 图谱检索 3 个 `@tool`，统一 Pydantic schema + 错误兜底 | Agent 自主选工具的演示 case |
| Persona 运行时 | YAML → system prompt 注入管线 | 苏格拉底/康德两种风格可切换 |
| Multi-Agent 辩论 | 回合调度 + 裁判评分 + 终止收敛 | 一场「自由」5 人辩论 transcript |
| 引证校验器 | 验证答案 `[1][2][3]` 与检索来源的对应关系，防幻觉闭环 | 校验通过/失败 demo |
| 流式输出 | FastAPI SSE + UI 打字机 | 问答实时流式 |

### Phase 2 · 工程化（约 2–3 周）——企业级门槛

| 模块 | 内容 | 验收标准 |
|---|---|---|
| 测试体系 | `get_llm()` mock 层（拦截 LLM 工厂，不调真实 API）+ RAG 链路回归 + 覆盖率 60% | `pytest --cov` 报告 |
| CI | GitHub Actions：ruff → mypy → pytest | CI 绿灯徽章 |
| 部署 | 多阶段 Dockerfile + compose 一键全栈 + health check + dev/prod 配置分离 | `docker-compose up` 一条命令 |
| 可观测性 | 结构化 JSON 日志 + correlation id + LLM 埋点（延迟/token/成本）+ 检索命中率 | 每请求可查链路日志 |
| API 完善 | 简单认证（JWT/API key）+ 会话管理 + 限流 + 错误码规范 | OpenAPI 文档完整 |

### Phase 3 · 智能化（约 3–4 周）——差异化亮点

| 模块 | 内容 | 验收标准 |
|---|---|---|
| GraphRAG | 多跳检索（概念→关联概念→哲学家）、影响链分析、图路径注入 RAG context | 图谱多跳推理 demo |
| 记忆升级 | 向量记忆 + 会话摘要 + 用户画像丰富（掌握度追踪） | 跨会话记住"你上次卡在物自体" |
| 结构化输出全面化 | 所有 Agent 改 `with_structured_output`，删掉正则解析 | 无一处正则解析 LLM 输出 |
| 评估闭环 | 跑通 `phil-eval` 产出第一份真实报告 + badcase 分析 + chunk A/B | 4 指标达标挂 README |
| MCP Server | 概念查询/图谱检索封装成 MCP tools | 外部 MCP client 可调用 |
| 私有化 fallback | `get_llm(model="ollama")` 接入工厂 | DeepSeek 挂时自动降级 |

### Phase 4 · 生产化（约 2–3 周）——上线级

| 模块 | 内容 | 验收标准 |
|---|---|---|
| 异步任务 | Celery ingestion 管道（上传→处理→进度推送）+ Redis broker | 上传大书不阻塞 |
| 用户系统 | 注册/登录/多租户数据隔离 | 多用户并发可用 |
| LLM 网关升级 | 多 provider fallback + 熔断 + 语义缓存 + 成本配额 | 故障演练通过 |
| Guardrails | 提示注入防护 + 输出校验 + 审计日志 | 审计可回溯 |
| 存储迁移 | SQLite → PostgreSQL（alembic 迁移） | 平滑迁移 |
| 性能 | 检索缓存、并发优化、负载测试 | 压测报告 |

---

## 四、目标模块拆分（未来态目录）

```text
src/
├── core/
│   ├── llm.py              # 升级为 LLM 网关：fallback/熔断/缓存/成本统计
│   ├── settings.py         # 已有 + 多环境
│   ├── metrics.py          # 新增：指标采集
│   └── tracing.py          # 新增：OpenTelemetry / LangSmith
│
├── agents/
│   ├── graph/              # LangGraph 工作流（替代现在的直调）
│   │   ├── state.py        #   对话状态 schema
│   │   ├── router.py       #   问题类型路由
│   │   ├── socratic_flow.py
│   │   └── debate_flow.py
│   ├── tools/              # Agent 工具协议
│   │   ├── base.py         #   @tool 统一 schema + 错误兜底
│   │   ├── literature_search.py
│   │   ├── concept_query.py
│   │   └── graph_query.py
│   ├── debate/             # 多 Agent
│   │   ├── orchestrator.py #   回合调度
│   │   ├── judge.py        #   裁判评分
│   │   └── convergence.py  #   收敛终止
│   ├── philosophers/       # persona 运行时
│   │   └── persona.py      #   YAML → system prompt
│   ├── memory/             # 记忆分层
│   │   ├── working_memory.py
│   │   ├── vector_memory.py
│   │   └── user_profile.py
│   ├── socrates.py         # 已有 → 接入 workflow
│   ├── close_reading.py    # 已有 → 去掉 COUNT(*) hack
│   └── recommender.py      # 已有 → 结构化输出
│
├── rag/
│   ├── hybrid_search.py    # 已有
│   ├── query_rewrite.py    # 新增
│   ├── reranker.py         # 开启 bge-reranker
│   ├── citation.py         # 新增：引证校验器（反幻觉闭环）
│   └── graph_rag.py        # 新增：图增强检索
│
├── graph/
│   ├── builder.py          # 已有 + 约束/索引
│   └── queries.py          # 新增：影响链/多跳查询
│
├── api/
│   ├── main.py             # 已有 → 挂中间件
│   ├── routers/
│   │   ├── auth.py  chat.py(SSE)  books.py  graph.py  users.py
│   ├── deps.py             # 认证/限流依赖
│   └── schemas.py          # Pydantic 请求/响应
│
├── tasks/                  # 新增：Celery
│   ├── ingestion.py
│   └── eval.py
│
├── evaluation/
│   ├── evaluator.py        # 已有
│   ├── regression.py       # 新增：回归测试集
│   └── badcase.py          # 新增
│
├── security/               # 新增
│   ├── guardrails.py
│   └── audit.py
│
├── data/                   # 升级为可恢复 pipeline
│   ├── pipeline.py         # 新增：幂等 + 断点恢复
│   ├── loader.py  cleaner.py  splitter.py  # 已有
│
└── observability/          # 新增（或并入 core）
    ├── middleware.py       # FastAPI 请求链路
    └── llm_monitor.py
```

---

## 五、建议的落地顺序与理由

1. **先做「引证校验器」**（Phase 1）：这是产品的反幻觉承诺，成本一天，是差异化叙事里最容易被追问的点，且是后续评估闭环的地基。
2. **再做 LangGraph 工作流**：把 3 个零散 Agent 收编进状态机，解决"演示像脚本拼接"的根本问题。
3. **测试 mock 层尽早做**（Phase 2 第一件事）：现在所有测试要真 API + 真数据库，不解决它，后续每个模块都无法安全重构。
4. **评估闭环紧跟**：`phil-eval` 从没跑出过报告是最大的"宣称 vs 实际"鸿沟，跑通后所有优化才有度量。

**风险提示**：现有 `docs/ROADMAP.md` 的 56 天排期建议全部保留 —— 本文阶段划分与它兼容，只是补了 Phase 4 生产化和更细的模块职责边界。
