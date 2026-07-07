"""句读 Agent —— 逐段精读 + 概念解释 + 苏格拉底追问。

核心体验：
    原文段落 → 自动匹配概念 → 哲学家关联提示 → 苏格拉底追问 → 继续下一段

使用方式：
    agent = CloseReadingAgent("schelling-ti")
    result = agent.read_next("user-001")
    # → {"paragraph": ..., "concepts": [...], "relations": [...], "question": ...}
"""

import json
import re
from pathlib import Path
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from loguru import logger

from src.agents.memory import MemoryManager
from src.core.llm import get_llm
from src.rag.rag_chain import RAGChain


class CloseReadingAgent:
    """句读 Agent。

    按章节/段落推进阅读，每个段落：
    1. 展示原文
    2. 匹配概念库中的概念并解释
    3. 匹配哲学家关联
    4. 苏格拉底反问
    """

    def __init__(
        self,
        book_id: str,
        processed_dir: str = "data/processed",
    ):
        self.book_id = book_id
        self.book_dir = Path(processed_dir) / book_id

        # 加载知识库
        self.concept_index: dict[str, dict] = self._build_concept_index()
        self.relations: list[dict] = self._load_json("relations.json").get("relations", [])
        self.chapters: list[dict] = self._load_json("chapters.json")

        # 段落来源：从 Qdrant 按页码取原文
        self.rag_chain = RAGChain()
        self.memory = MemoryManager()

        # 苏格拉底反问用 Claude
        self.llm = get_llm(model="claude", temperature=0.3)

        logger.info(f"句读 Agent 初始化完成: {book_id} ({len(self.concept_index)} 概念, "
                     f"{len(self.relations)} 组关系)")

    # ---- 公共 API ----

    def read_next(self, user_id: str) -> dict:
        """获取下一个段落 + 概念解释 + 反问。

        自动从用户上次阅读位置继续。首次阅读从第 1 页开始。

        Returns:
            {"paragraph": str, "page": int, "concepts": [...], "relations": [...],
             "question": str, "progress": "5/354"}
        """
        progress = self._get_progress(user_id)
        page = progress + 1
        if page > 354:
            return {"message": "已完成全书阅读", "progress": "354/354"}

        paragraph, real_page, chunk_idx = self._get_paragraph(page)
        if not paragraph:
            return {"message": f"未找到第 {page} 页内容", "progress": f"{progress}/354"}

        concepts = self._match_concepts(paragraph)
        relations = self._match_relations(paragraph)
        question = self._generate_question(paragraph, concepts)

        # 记录进度
        self.memory.record_reading(
            user_id=user_id,
            philosopher="谢林",
            book="先验唯心论体系",
            concept=",".join([c["name"] for c in concepts[:3]]) if concepts else "阅读",
            question=question,
            answer="",
        )

        return {
            "paragraph": paragraph,
            "page": real_page,
            "chunk": chunk_idx,
            "concepts": concepts,
            "relations": relations,
            "question": question,
            "progress": f"{page}/354",
        }

    def read_page(self, page: int) -> dict:
        """指定页码阅读（不更新进度）。"""
        paragraph, real_page, chunk_idx = self._get_paragraph(page)
        if not paragraph:
            return {"message": f"未找到第 {page} 页内容"}

        concepts = self._match_concepts(paragraph)
        relations = self._match_relations(paragraph)
        question = self._generate_question(paragraph, concepts)

        return {
            "paragraph": paragraph,
            "page": real_page,
            "chunk": chunk_idx,
            "concepts": concepts,
            "relations": relations,
            "question": question,
        }

    def search_concept(self, name: str) -> dict | None:
        """查询概念详情。"""
        return self.concept_index.get(name)

    def list_concepts(self) -> list[str]:
        """列出所有已知概念名。"""
        return sorted(self.concept_index.keys())

    # ---- 内部实现 ----

    def _build_concept_index(self) -> dict[str, dict]:
        """构建概念名 → 详情的索引（支持模糊匹配）。"""
        concepts = self._load_json("concepts.json")
        index: dict[str, dict] = {}
        for c in concepts:
            name = c.get("concept", "")
            if not name:
                continue
            # 主名称
            index[name] = {
                "name": name,
                "definition": c.get("definition", ""),
                "concept_de": c.get("concept_de", ""),
                "location": c.get("location", ""),
                "related_to": c.get("related_to", []),
            }
            # 别名：如果名称含括号或斜杠，也索引分拆后的部分
            for part in re.split(r"[（(/]", name):
                part = part.rstrip(")）").strip()
                if len(part) >= 3 and part not in index:
                    index[part] = index[name]
        return index

    def _load_json(self, filename: str) -> dict | list:
        path = self.book_dir / filename
        if not path.exists():
            logger.warning(f"文件不存在: {path}")
            return {} if filename != "chapters.json" else []
        return json.loads(path.read_text(encoding="utf-8"))

    def _get_progress(self, user_id: str) -> int:
        """获取用户上次读到的页码。"""
        history = self.memory.get_user_history(user_id, limit=1)
        if not history:
            return 0
        # 从最近一条阅读记录推断进度（简化：用 SQLite rowid 计数）
        import sqlite3
        db = Path("data/memory.db")
        if db.exists():
            conn = sqlite3.connect(str(db))
            row = conn.execute(
                "SELECT COUNT(*) FROM reading_history WHERE user_id = ? AND book = ?",
                (user_id, "先验唯心论体系"),
            ).fetchone()
            conn.close()
            # 假设每条约对应一页（粗略估计）
            return row[0] if row else 0
        return 0

    def _get_paragraph(self, target_page: int) -> tuple[str, int, int]:
        """从 Qdrant 检索指定页码附近的段落。"""
        from src.core.llm import get_embeddings
        from src.rag.qdrant_client import get_qdrant_client, search

        self._ensure_bm25_index()

        # 用 HybridSearcher 按页码过滤检索
        try:
            results = self.rag_chain.searcher.search(
                f"第{target_page}页", top_k=5,
                filter_conditions={"book": "schelling-ti"},
            )
            if results:
                meta = results[0].get("metadata", {})
                pg = meta.get("page", 0)
                txt = results[0].get("text", "")
                chunk = meta.get("chunk_index", 0)
                return txt, pg, chunk
        except Exception:
            pass

        # 回退：直接用 Qdrant 向量检索
        embeddings = get_embeddings()
        client = get_qdrant_client()
        qv = embeddings.embed_query(f"第{target_page}页")
        results = search(qv, client=client, top_k=5,
                         filter_conditions={"book": "schelling-ti"})
        if results:
            meta = results[0].get("metadata", {})
            pg = meta.get("page", 0)
            txt = results[0].get("text", "")
            chunk = meta.get("chunk_index", 0)
            return txt, pg, chunk

        return "", 0, 0

    def _ensure_bm25_index(self):
        """确保 HybridSearcher 的 BM25 索引已构建。"""
        if self.rag_chain.searcher.bm25_index.bm25 is None:
            logger.info("BM25 索引为空，尝试从 Qdrant 加载...")
            from src.rag.qdrant_client import get_qdrant_client, search
            from src.core.llm import get_embeddings
            from langchain_core.documents import Document

            client = get_qdrant_client()
            emb = get_embeddings()
            qv = emb.embed_query("先验唯心论体系")
            results = search(qv, client=client, top_k=200)
            docs = [Document(page_content=r["text"], metadata=r["metadata"]) for r in results]
            self.rag_chain.searcher.index(docs)
            logger.info(f"BM25 索引构建完成: {len(docs)} 文档")

    def _match_concepts(self, text: str) -> list[dict]:
        """在文本中匹配已知概念，返回匹配到的概念详情。"""
        matched = []
        seen = set()
        for name, info in self.concept_index.items():
            if name in seen:
                continue
            if len(name) < 3:
                continue
            if name in text:
                matched.append(info)
                seen.add(name)
                seen.add(info.get("name", ""))
        # 按相关度排序：定义越长的概念（越核心）越靠前
        matched.sort(key=lambda x: len(x.get("definition", "")), reverse=True)
        return matched[:5]

    def _match_relations(self, text: str) -> list[dict]:
        """在文本中匹配哲学家关系（如遇到康德相关段落则提示）。"""
        matched = []
        for r in self.relations:
            ctx = r.get("context", "")
            # 简单关键词匹配
            philosopher = r.get("philosopher", "")
            if philosopher in text:
                matched.append(r)
        return matched[:3]

    def _generate_question(self, paragraph: str, concepts: list[dict]) -> str:
        """生成苏格拉底式反问（聚焦当前段落的核心概念）。"""
        if not concepts:
            return "你觉得这段文字的核心主张是什么？"

        concept_names = "、".join([c["name"] for c in concepts[:2]])
        concept_defs = "; ".join([f'{c["name"]}: {c["definition"][:80]}' for c in concepts[:2]])

        prompt = f"""你是苏格拉底，正在逐段陪读谢林的《先验唯心论体系》。

【当前段落】
{paragraph[:500]}

【本段涉及的核心概念】
{concept_defs}

请用苏格拉底式反问引导读者思考这段话，要求：
1. 不直接解释段落含义
2. 围绕核心概念 {concept_names} 提问
3. 追问对前提、论证链条、或概念关系的理解
4. 限制在 2 句话以内
5. 语气温和谦逊
6. 直接输出反问句，不要输出 JSON 或任何解释性文字"""

        try:
            response = self.llm.invoke(
                [SystemMessage(content="你是苏格拉底，只问问题，不给答案。直接输出反问句，不要输出 JSON。"),
                 HumanMessage(content=prompt)]
            )
            text = response.content
            # Claude extended thinking 可能返回 list[dict] 格式
            if isinstance(text, list):
                for item in text:
                    if isinstance(item, dict) and item.get("type") == "text":
                        return item["text"]
                return str(text[0]) if text else "你觉得这段话的核心论证是什么？"
            return str(text)
        except Exception:
            return f"你如何理解谢林说的'{concept_names}'？"
