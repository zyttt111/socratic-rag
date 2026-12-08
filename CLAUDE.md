# CLAUDE.md — philosophy-reader 协作手册

> 给 Claude 的项目级规约。基线是根目录 `DEVELOPMENT_SPEC.md`；两者冲突时以 spec 的数据不变量与验收标准为准。

## 1. 项目定位

本地优先、单用户的哲学原著精读 Agent。

- 用户导入 EPUB / 非 DRM MOBI，系统建立保留章节、段落、注释与文本坐标的本地书库；
- 从阅读器当前段落提问，Agent 通过受控工具取证据，回答中的直接引文只能由后端按 `span_id` 截取；
- 三种教学模式：`locate` / `close_read` / `socratic`；
- 记忆走「提案 → 用户确认 → 可撤销」，未确认内容不作为已验证事实召回。

**明确不做**（spec 3.3）：PDF/OCR、Multi-Agent 辩论、MCP、多用户、云端同步、大型知识图谱、页码推断。

## 2. 启动顺序

```bash
cp .env.example .env          # 至少配置 MODEL_* 才有 LLM 能力，其余能力缺失只降级
uv sync --extra dev
uv run alembic upgrade head
uv run python scripts/dev.py  # http://127.0.0.1:8000
```

前端开发：`cd frontend && npm install && npm run dev`（Vite 5173，代理 `/api` 到 8000）。
本地演示：`cd frontend && npm run build`，之后 FastAPI 直接托管 `frontend/dist`。

## 3. 架构速查

| 层 | 位置 | 说明 |
|---|---|---|
| API | `app/main.py`、`app/api/` | FastAPI，前缀 `/api/v1`，统一错误信封 |
| 配置 | `app/config.py` | Pydantic Settings 单例；密钥不回显 |
| 领域契约 | `app/domain/` | 枚举 + Pydantic 模型 + Span 坐标校验 |
| 持久化 | `app/repository/` | SQLAlchemy 模型；`db.py` 引擎与 pragma |
| 迁移 | `migrations/versions/` | Alembic；初始版本 `0001` |
| 导入 | `app/importers/` | EPUB 解析、MOBI 转换、质量报告 |
| 检索 | `app/retrieval/` | 精确 / 语义 / RRF 混合 / 邻段上下文 |
| Harness | `app/harness/` | ModelGateway、ToolRuntime、有限 Agent Loop |
| Workflow | `app/agent/` | LangGraph Study Graph、输出校验 |
| 服务 | `app/services/` | 证据、引文渲染、教学策略、记忆状态机 |
| 前端 | `frontend/` | React + TS + Vite；`domSelection.ts` 负责选区偏移 |

## 4. 强制规则

1. **所有直接引文只来自 Span**：LLM 只返回 `span_id`；`exact_text` 由 `app/domain/spans.py` 按坐标切片生成。坐标或哈希校验失败返回 `SPAN_INTEGRITY_ERROR`，禁止模型复述"补救"。
2. **所有 LLM 结构化输出用 Pydantic 校验**（`StudyAnswer` / `Claim`），Claim 只能引用本次 EvidencePacket 内的 Span。
3. **证据门禁是确定性代码**：无证据时返回 `insufficient_evidence`，不由模型自我宣称"足够"。
4. **记忆写入只能是提案**：`memory_proposals` → 用户批准 → `memories(active)`；Pending/Rejected/Revoked 不进入召回。
5. **不静默改契约**：修改工具返回结构、引用规则或数据库字段前，先更新 `DEVELOPMENT_SPEC.md`。
6. **文案与文件不用 emoji**（用户明确要求除外）；中文回复，技术术语保留英文。
7. **不主动 commit / push**，等用户明确要求。

## 5. Prompt 与引证

- Prompt 位于 `app/agent/prompts/`。P0 只维护 `zh`；新增语种必须同步占位符并补 schema 校验测试。
- 占位符固定为 `{question}` / `{context}` / `{history}`，禁止 f-string 硬编码。
- 引用清单格式：`[1] 《理想国》柏拉图 第七卷 514a-517a 洞穴寓言`；无 `printed_page` / `canonical_reference` 时留空，UI 显示"电子书内部位置"。
- System Prompt 必须包含 spec 第 12.4 节的七条规则（证据限定、来源身份、Socratic 提示级别、记忆只能提案）。

## 6. 中文精确检索

stdlib SQLite FTS5 的 `trigram` 无法匹配 2 字中文查询（已实测）。实现 `search_exact` 时：
FTS5 正文使用 `unicode61`，另建 jieba 预分词影子列，写入与查询用同一分词器；Span 仍从原始 Block 文本切片。

## 7. 数据不变量（必须有测试）

- `0 <= span.start < span.end <= len(block.text)`
- `sha256(block.text[span.start:span.end]) == span.quote_hash`
- 任何 Span 可解析到唯一 Document 与 Block
- 无来源时 `printed_page` / `canonical_reference` 保持 `null`
- 删除向量索引后原文与证据仍可用
- 未批准提案不进入已验证记忆召回
- 同一文件 SHA-256 重复上传不生成第二份 Document

## 8. 测试与评估

- `uv run pytest -q` 必须离线可跑（不依赖真实模型与真实书库）。
- 集成测试至少保留：Fixture EPUB → Import API → SQLite → TOC/Block API；Span → 引文精确匹配；Memory 提案 → 批准 → 新会话召回。
- 评估：`evals/` 黄金问题集 ≥30 题，Direct LLM / Naive RAG / Full System 三组 Runner；未运行的指标写 `not_run`，禁止填预期数字。

## 9. 协作约定

- 每个任务只做一个垂直切片；先列「将改的文件、契约变化、测试计划」，确认后写代码。
- 完成后给出实际运行的命令与结果；未运行的明确写 `not_run`。
- 旧实现已冻结在 tag `v0.1-legacy`，不要在旧架构（Qdrant/Neo4j/Streamlit/哲学家辩论）上继续开发。
