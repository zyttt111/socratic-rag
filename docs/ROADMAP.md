# ROADMAP — 面试导向开发路线图

> 2026-07-27 创建 | 依据：智慧芽（Agent Engineering / Model Eval）、凌志软件（AI Agent 算法工程师）等目标公司 JD 关键词盘点
> 与 `docs/TODO.md` 的关系：TODO.md 是企业级改造全景，本文件是带优先级与验收标准的执行排期

---

## 0. 现状快照（2026-07-27 核实）

| 维度 | 实况 |
|---|---|
| 代码量 | ~3900 行 Python + ~1200 行 YAML |
| 已实现 | RAG 全链路（BM25+向量+RRF）、苏格拉底 Agent、精读/推荐/记忆、Neo4j builder、RAGAS evaluator |
| 空模块 | `agents/{debate, graph, philosophers, tools}` 仅 README，无代码 |
| 测试 | 112 行，无 LLM mock，覆盖率极低 |
| CI / Docker | 无 GitHub Actions，无 Dockerfile（仅 docker-compose） |
| 评估 | evaluator 存在但从未产出报告，`docs/eval_reports/` 为空 |
| 文档 | README 12 个亮点全标 ✅（overclaim），文档导航 6 篇死链 |

核心原则：**先圆 README（功能闭环），再补工程素养（测试/CI/部署），最后上差异化亮点（MCP/GraphRAG/评估报告）。**

---

## P0 · 功能闭环：把 README 圆回来（Day 1–20）

> 目标：面试官 clone 仓库后，README 宣称的每个功能都能跑通。

### 1. LangGraph 工作流（`agents/graph/`）— 凌志 JD 直接点名

- [ ] 苏格拉底反问 → 检索 → 引证校验的条件路由（问题类型分发不同链路）
- [ ] 状态管理：对话历史 + 上下文窗口裁剪
- [ ] Checkpoint / Human-in-the-loop（用户中途修正反问方向）
- 产出物：`agents/graph/socratic_flow.py` + 1 张 LangGraph 状态图（Mermaid）
- 面试钩子：「为什么用状态机风格的 LangGraph 而不是 ReAct 循环」

### 2. Agent 工具集（`agents/tools/`）

- [ ] 文献搜索工具（书名/章节/关键词）
- [ ] 概念查询工具（定义 + 关联概念）
- [ ] 图谱检索工具（哲学家影响链）
- [ ] 统一 Tool 协议（Pydantic schema + 错误兜底）
- 产出物：3 个 `@tool` + Agent 自主选工具的演示 case
- 面试钩子：「Agent 和 chatbot 的分水岭是工具调用，我怎么设计 tool 的错误兜底」

### 3. 哲学家 Persona 运行时（`agents/philosophers/`）

- [ ] YAML persona → system prompt 注入管线
- [ ] 风格控制（语气、论证方式、引用偏好）
- 产出物：`agents/philosophers/persona.py`，复用 `src/prompts/personas/*.yaml`
- 前置阅读：`src/agents/socrates.py`（参考实现，见 CLAUDE.md 第 7 节）

### 4. Multi-Agent 辩论（`agents/debate/`）

- [ ] 回合制调度器 + 发言顺序控制
- [ ] 裁判评分 + 分歧点自动识别
- [ ] 观点收敛机制（避免无限车轱辘话）
- 产出物：一场「自由」议题的 5 人辩论完整 transcript（存 `docs/demo/`）
- 面试钩子：「多 Agent 最大的坑是收敛，我怎么设计终止条件」

**P0 验收**：README 12 个亮点中，辩论 / 角色扮演 / 思想实验 3 项从"开发中"变为可演示。

---

## P1 · 工程质量：面试必问（Day 21–38）

### 5. 测试体系

- [ ] LLM mock 层（拦截 `get_llm()`，不调真实 API）
- [ ] pytest-asyncio 异步测试覆盖 RAG 链路
- [ ] 检索精度回归测试（固定评估题，防重构劣化）
- [ ] 覆盖率冲 60%+（pytest-cov 出报告）
- 面试钩子：「怎么测试一个输出不确定的 LLM 系统」

### 6. CI

- [ ] GitHub Actions：ruff → mypy → pytest（pyproject 配置已就绪，接上即可）
- [ ] PR 自动检查 + 覆盖率 comment

### 7. 部署

- [ ] 多阶段 Dockerfile（builder + runtime 分层）
- [ ] docker-compose 一键起全栈（app + Qdrant + Neo4j + Redis）
- [ ] Health check + 生产/开发配置分离

### 8. 可观测性

- [ ] structlog / loguru 结构化日志统一
- [ ] LLM 调用埋点：延迟、token 消耗、成本
- [ ] RAG 检索命中率监控（可接 LangSmith 或自建）

### 9. 流式输出

- [ ] FastAPI SSE 流式问答（`websockets` 依赖已装未用）
- [ ] Streamlit 前端打字机效果

**P1 验收**：CI 绿灯徽章上 README；`docker-compose up` 一条命令起全栈；每次问答能看到 token/延迟数据。

---

## P2 · 差异化亮点：2026 JD 新关键词（Day 39–50）

### 10. MCP Server — 阿里/美团 Agent 岗 JD 点名

- [ ] 把概念查询 / 图谱检索封装成 MCP tools
- [ ] Claude Desktop / 任意 MCP client 可直接调用本项目知识库
- 面试钩子：「MCP 和 function calling 的关系，为什么 MCP 是趋势」

### 11. GraphRAG 增强推理 — 凌志 JD 点名

- [ ] 概念 → 关联概念 → 哲学家的多跳推理链
- [ ] 影响链分析（康德 → 黑格尔 → 马克思）
- [ ] 图路径检索结果注入 RAG context
- 前置：Neo4j builder 已在（`src/graph/builder.py`），只做检索侧

### 12. 评估闭环 — 智慧芽专设 Model Eval 岗，稀缺叙事

- [ ] 跑通 `phil-eval`，产出第一份真实 RAGAS 报告 → `docs/eval_reports/`
- [ ] 4 指标达标：Context Precision ≥ 0.75，Faithfulness ≥ 0.85
- [ ] badcase 分析报告（哪类问题最容易幻觉，怎么修的）
- [ ] chunk 策略 A/B 对比实验
- 面试钩子：「Faithfulness 从 X 提到 0.85，我做了哪三件事」

### 13. 私有化部署 fallback — 凌志 JD 点名"低成本私有化"

- [ ] Ollama 本地模型 fallback（DeepSeek 不可用时自动降级）
- [ ] `get_llm(model="ollama")` 接入 LLM 工厂

**P2 验收**：README 新增「评估报告」一节挂真实数据；MCP server 可被外部 client 调用。

---

## P3 · 面试材料（Day 51–56）

- [ ] 修复文档死链（6 篇不存在的 docs：补或删，已部分完成于 README 修正）
- [ ] UI 截图 → `docs/screenshots/`
- [ ] 技术博客 2–3 篇 → `docs/blog_drafts/`，选题建议：
  1. 为什么 50 个概念用 BM25 不用向量库（工程取舍）
  2. 怎么测试一个输出不确定的 LLM 系统
  3. RAGAS Faithfulness 优化实录
- [ ] 简历话术校准：从功能清单转向「问题 → 取舍 → 指标」

---

## 节奏说明

- 排期按 56 天冲刺映射，每天留 30% 弹性；状态差可暂停，不评判。
- 每个 P 之间允许穿插：如 P0 卡壳可先做 P1 的 CI（半天能拿下，快速回血）。
- 完成 > 完美：每个 checkbox 的"做完"标准是「能演示 + 能讲清取舍」，不是「做到极致」。
