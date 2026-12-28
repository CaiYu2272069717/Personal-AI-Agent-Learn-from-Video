"""知识库数据库操作：CRUD + 模糊多词/FTS5 混合检索"""

import asyncio
import re
from typing import Optional, List, Dict, Any
from datetime import datetime

import aiosqlite

from ..database import get_db, Database
from ..summary import parse_tags

_SEARCH_SPLIT_RE = re.compile(r"[\s,，、;；/|\-_+#()（）【】\[\]《》\"']+")


def _normalize_tags_str(tags: str) -> str:
    return ",".join(parse_tags(tags or "", max_tags=12))


def _extract_search_tokens(query: str) -> tuple[List[str], List[str]]:
    """拆分搜索词为 (主词元列表, 模糊双字词元列表)，提升中文与多词召回。"""
    raw = (query or "").strip().lower()
    if not raw:
        return [], []
    primary = [t for t in _SEARCH_SPLIT_RE.split(raw) if t]
    if not primary:
        primary = [raw]
    bigrams: List[str] = []
    for tok in primary:
        # 对较长连续中文词补充 2 字滑窗，避免“飞轮效应拖延”这类连写搜不到
        if len(tok) >= 4 and all('\u4e00' <= c <= '\u9fff' for c in tok):
            for i in range(len(tok) - 1):
                bg = tok[i : i + 2]
                if bg not in bigrams and bg not in primary:
                    bigrams.append(bg)
    return primary[:8], bigrams[:12]


class KnowledgeDB:
    """知识库 CRUD 操作"""

    async def create_item(
        self,
        source: str,
        source_id: str,
        title: str,
        url: str = "",
        author: str = "",
        duration_sec: int = 0,
        transcript: str = "",
        summary_md: str = "",
        tags: str = "",
        md_path: str = "",
        status: str = "completed",
    ) -> int:
        """创建知识条目，返回 ID"""
        norm_tags = _normalize_tags_str(tags)
        async with Database() as db:
            cursor = await db.execute(
                """INSERT INTO items
                   (source, source_id, title, url, author, duration_sec,
                    transcript, summary_md, tags, md_path, status)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (source, source_id, title, url, author, duration_sec,
                 transcript, summary_md, norm_tags, md_path, status),
            )
            await db.commit()
            return cursor.lastrowid

    async def get_item(self, item_id: int) -> Optional[Dict[str, Any]]:
        """获取单条知识条目"""
        async with Database() as db:
            cursor = await db.execute(
                "SELECT * FROM items WHERE id = ?", (item_id,)
            )
            row = await cursor.fetchone()
            if row:
                return dict(row)
            return None

    async def get_item_by_source_id(self, source_id: str) -> Optional[Dict[str, Any]]:
        """根据 source_id 查找（去重用）"""
        async with Database() as db:
            cursor = await db.execute(
                "SELECT * FROM items WHERE source_id = ?", (source_id,)
            )
            row = await cursor.fetchone()
            if row:
                return dict(row)
            return None

    async def list_items(
        self,
        page: int = 1,
        size: int = 20,
        source: Optional[str] = None,
    ) -> tuple:
        """列表查询（时间倒序），返回 (items, total)"""
        offset = (page - 1) * size
        conditions = []
        params = []

        if source:
            conditions.append("source = ?")
            params.append(source)

        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""

        async with Database() as db:
            # 总数
            cursor = await db.execute(f"SELECT COUNT(*) FROM items {where}", params)
            total = (await cursor.fetchone())[0]

            # 分页
            cursor = await db.execute(
                f"SELECT * FROM items {where} ORDER BY created_at DESC LIMIT ? OFFSET ?",
                params + [size, offset]
            )
            rows = await cursor.fetchall()
            items = [dict(r) for r in rows]

        return items, total

    async def search_fts(self, query: str, limit: int = 20, source: Optional[str] = None) -> List[Dict[str, Any]]:
        """多词模糊 + 字段加权 + FTS5 混合检索（解决中文分词缺失与严格连续匹配问题）。"""
        q = (query or "").strip()
        if not q:
            items, _ = await self.list_items(page=1, size=limit, source=source)
            return items

        primary_terms, bigram_terms = _extract_search_tokens(q)
        all_terms = primary_terms + bigram_terms

        # 1. FTS5 召回（用于加分，不作为唯一来源）
        fts_ids: set[int] = set()
        try:
            fts_query = " OR ".join(f'"{t.replace(chr(34), "")}"' for t in primary_terms if t)
            if fts_query:
                async with Database() as db:
                    cursor = await db.execute(
                        """SELECT items.id FROM items_fts
                           JOIN items ON items.id = items_fts.rowid
                           WHERE items_fts MATCH ?
                           LIMIT ?""",
                        (fts_query, limit * 2),
                    )
                    fts_ids = {row[0] for row in await cursor.fetchall()}
        except Exception:
            fts_ids = set()

        # 2. 宽松多词候选召回（任意词元命中 title / tags / author / summary_md / transcript）
        where_parts = []
        params: List[Any] = []
        token_clauses = []
        for tok in all_terms:
            like = f"%{tok}%"
            token_clauses.append(
                "(LOWER(title) LIKE ? OR LOWER(tags) LIKE ? OR LOWER(author) LIKE ? OR LOWER(summary_md) LIKE ? OR LOWER(transcript) LIKE ?)"
            )
            params.extend([like, like, like, like, like])
        if token_clauses:
            where_parts.append("(" + " OR ".join(token_clauses) + ")")
        if source:
            where_parts.append("source = ?")
            params.append(source)

        where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
        async with Database() as db:
            cursor = await db.execute(
                f"SELECT * FROM items {where_sql} ORDER BY created_at DESC LIMIT ?",
                params + [max(limit * 5, 100)],
            )
            candidates = [dict(r) for r in await cursor.fetchall()]

        # 3. 综合相关度打分：全词命中优先 + 标题/标签/作者高权重 + 完整短语加分 + FTS 加分
        q_lower = q.lower()
        scored: List[tuple[float, Dict[str, Any]]] = []
        for item in candidates:
            title_l = (item.get("title") or "").lower()
            tags_l = (item.get("tags") or "").lower()
            author_l = (item.get("author") or "").lower()
            summary_l = (item.get("summary_md") or "").lower()
            transcript_l = (item.get("transcript") or "").lower()

            score = 0.0
            primary_hits = 0
            for tok in primary_terms:
                hit = False
                if tok in title_l:
                    score += 10.0
                    hit = True
                if tok in tags_l:
                    score += 8.0
                    hit = True
                if tok in author_l:
                    score += 6.0
                    hit = True
                if tok in summary_l:
                    score += 4.0
                    hit = True
                if tok in transcript_l:
                    score += 1.5
                    hit = True
                if hit:
                    primary_hits += 1

            # 全部主词都命中给额外奖励
            if primary_terms and primary_hits == len(primary_terms):
                score += 12.0

            # 完整短语命中奖励
            if q_lower in title_l:
                score += 8.0
            elif q_lower in tags_l or q_lower in summary_l:
                score += 4.0

            # 双字滑窗模糊命中补充
            for bg in bigram_terms:
                if bg in title_l:
                    score += 2.5
                elif bg in tags_l or bg in summary_l:
                    score += 1.2
                elif bg in transcript_l:
                    score += 0.4

            if item.get("id") in fts_ids:
                score += 3.0

            if score > 0:
                scored.append((score, item))

        scored.sort(key=lambda pair: (pair[0], pair[1].get("created_at") or ""), reverse=True)
        return [item for _, item in scored[:limit]]

    async def update_item(self, item_id: int, **kwargs) -> None:
        """更新条目字段"""
        if not kwargs:
            return
        if "tags" in kwargs and isinstance(kwargs["tags"], str):
            kwargs["tags"] = _normalize_tags_str(kwargs["tags"])
        kwargs['updated_at'] = datetime.now().isoformat()
        set_clause = ', '.join(f"{k} = ?" for k in kwargs)
        values = list(kwargs.values()) + [item_id]

        async with Database() as db:
            await db.execute(
                f"UPDATE items SET {set_clause} WHERE id = ?",
                values
            )
            await db.commit()

    async def delete_item(self, item_id: int) -> None:
        """删除条目（级联删除 chunks）"""
        async with Database() as db:
            await db.execute("DELETE FROM chunks WHERE item_id = ?", (item_id,))
            await db.execute("DELETE FROM items WHERE id = ?", (item_id,))
            await db.commit()

    async def get_all_items_for_embedding(self) -> List[Dict[str, Any]]:
        """获取所有需要嵌入的条目（有 summary 但无 chunks）"""
        async with Database() as db:
            cursor = await db.execute(
                """SELECT i.* FROM items i
                   WHERE i.summary_md != ''
                   AND i.id NOT IN (SELECT DISTINCT item_id FROM chunks)"""
            )
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]
