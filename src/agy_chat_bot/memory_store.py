from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import math
import re
import sqlite3
import struct
import threading
import time
import urllib.parse
import uuid
from collections import Counter
from pathlib import Path
from typing import Any

import aiohttp

from .config import MemoryConfig

logger = logging.getLogger(__name__)


# =============================================================================
# Multilingual Tokenizer (CJK Bigram/Trigram + ASCII Words) & Okapi BM25
# =============================================================================

_ASCII_WORD_RE = re.compile(r"[a-z0-9_]+")
_CJK_RUN_RE = re.compile(r"[\u3400-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]+")
_STOPWORDS = frozenset(
    {
        "的", "了", "是", "在", "我", "你", "他", "她", "它", "们", "这", "那",
        "和", "与", "或", "就", "都", "也", "很", "啊", "呢", "吧", "吗", "哦",
        "the", "and", "for", "with", "that", "this", "from", "are", "was", "have",
    }
)


def tokenize_multilingual(text: str) -> list[str]:
    """Zero-dependency CJK + English tokenizer using ASCII words + CJK unigrams & overlapping bigrams."""
    low = (text or "").lower()
    if not low.strip():
        return []
    tokens: list[str] = []
    for w in _ASCII_WORD_RE.findall(low):
        if len(w) >= 2 and w not in _STOPWORDS:
            tokens.append(w)
    for run in _CJK_RUN_RE.findall(low):
        n = len(run)
        if n == 1:
            if run not in _STOPWORDS:
                tokens.append(run)
            continue
        # Add overlapping bigrams (primary Chinese phrase signal)
        for i in range(n - 1):
            bg = run[i : i + 2]
            tokens.append(bg)
        # Add selective unigrams for short queries / rare single-char nouns
        if n <= 4:
            for ch in run:
                if ch not in _STOPWORDS:
                    tokens.append(ch)
    return tokens


def compute_bm25_scores(
    query_tokens: list[str],
    docs_tokens: list[list[str]],
    *,
    k1: float = 1.5,
    b: float = 0.75,
) -> list[float]:
    """Compute normalized Okapi BM25 scores for each document against query_tokens."""
    n_docs = len(docs_tokens)
    if n_docs == 0 or not query_tokens:
        return [0.0] * n_docs

    q_unique = list(dict.fromkeys(query_tokens))
    avg_dl = sum(len(d) for d in docs_tokens) / max(1, n_docs)
    avg_dl = max(1.0, avg_dl)

    df: dict[str, int] = {t: 0 for t in q_unique}
    doc_counters: list[Counter[str]] = []
    for dt in docs_tokens:
        cnt = Counter(dt)
        doc_counters.append(cnt)
        for t in q_unique:
            if cnt.get(t, 0) > 0:
                df[t] += 1

    idf: dict[str, float] = {}
    for t in q_unique:
        # Smooth IDF so even single-document corpora get positive non-zero score
        idf[t] = math.log(1.0 + (n_docs - df[t] + 0.5) / (df[t] + 0.5))

    scores: list[float] = []
    for dt, cnt in zip(docs_tokens, doc_counters):
        dl = max(1, len(dt))
        s = 0.0
        for t in q_unique:
            tf = cnt.get(t, 0)
            if tf <= 0:
                continue
            denom = tf + k1 * (1.0 - b + b * (dl / avg_dl))
            s += idf[t] * ((tf * (k1 + 1.0)) / denom)
        scores.append(s)

    # Normalize against query length so scores stay comparable across short & long queries
    norm = max(1.0, math.sqrt(len(q_unique)))
    return [round(s / norm, 4) for s in scores]


def pack_embedding(vec: list[float]) -> bytes:
    if not vec:
        return b""
    return struct.pack(f"<{len(vec)}f", *(float(x) for x in vec))


def unpack_embedding(blob: bytes | None) -> list[float]:
    if not blob or (len(blob) % 4) != 0:
        return []
    n = len(blob) // 4
    return list(struct.unpack(f"<{n}f", blob))


def cosine_similarity(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    denom = math.sqrt(na) * math.sqrt(nb)
    if denom <= 1e-12:
        return 0.0
    return max(-1.0, min(1.0, dot / denom))


def chunk_document_text(text: str, *, chunk_size: int = 450, chunk_overlap: int = 80) -> list[str]:
    """Paragraph & heading-aware sliding window chunker for RAG knowledge documents."""
    cleaned = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not cleaned:
        return []
    max_len = max(100, int(chunk_size))
    overlap = max(0, min(max_len // 2, int(chunk_overlap)))

    raw_paras = [p.strip() for p in re.split(r"\n\s*\n+", cleaned) if p.strip()]
    units: list[str] = []
    for p in raw_paras:
        if len(p) <= max_len:
            units.append(p)
        else:
            # Split oversized paragraph by sentence boundary first, then hard slice
            sentences = re.split(r"(?<=[。！？.!?\n])", p)
            buf = ""
            for s in sentences:
                s = s.strip()
                if not s:
                    continue
                if len(s) > max_len:
                    if buf:
                        units.append(buf)
                        buf = ""
                    step = max(1, max_len - overlap)
                    for i in range(0, len(s), step):
                        part = s[i : i + max_len].strip()
                        if part:
                            units.append(part)
                elif not buf:
                    buf = s
                elif len(buf) + 1 + len(s) <= max_len:
                    buf = f"{buf} {s}"
                else:
                    units.append(buf)
                    buf = s
            if buf:
                units.append(buf)

    chunks: list[str] = []
    cur = ""
    for u in units:
        if not cur:
            cur = u
        elif len(cur) + 2 + len(u) <= max_len:
            cur = f"{cur}\n\n{u}"
        else:
            chunks.append(cur)
            if overlap > 0 and len(cur) > overlap:
                tail = cur[-overlap:].strip()
                cur = f"{tail}\n{u}" if len(tail) + 1 + len(u) <= max_len else u
            else:
                cur = u
    if cur:
        chunks.append(cur)
    return chunks


# =============================================================================
# Optional Async Embedding Client (OpenAI-Compatible / Ollama / SiliconFlow / Gemini)
# =============================================================================

async def fetch_embeddings(
    texts: list[str],
    cfg: MemoryConfig,
    *,
    default_proxy: str = "",
    timeout_seconds: float = 20.0,
) -> list[list[float]]:
    """Fetch dense vector embeddings from configured provider (OpenAI-compatible or Gemini)."""
    if not texts:
        return []
    provider = (cfg.embedding_provider or "openai_compatible").strip().lower()
    model = (cfg.embedding_model or "").strip()
    api_key = (cfg.embedding_api_key or "").strip()
    api_base = (cfg.embedding_api_base or "").strip().rstrip("/")
    proxy = default_proxy.strip() if cfg.embedding_use_agy_proxy else ""
    eff_proxy = proxy if proxy.lower().startswith(("http://", "https://")) else None
    timeout = aiohttp.ClientTimeout(total=max(5.0, float(timeout_seconds)))

    if not model:
        raise ValueError("未配置 Embedding 模型名称 (embedding_model)")

    async with aiohttp.ClientSession(timeout=timeout) as session:
        if provider == "gemini":
            if not api_key:
                raise ValueError("Gemini Embedding 需要配置 API Key")
            base = api_base or "https://generativelanguage.googleapis.com"
            clean_model = model if model.startswith("models/") else f"models/{model}"
            out: list[list[float]] = []
            for txt in texts:
                url = f"{base}/v1beta/{clean_model}:embedContent?key={urllib.parse.quote(api_key)}"
                payload = {"model": clean_model, "content": {"parts": [{"text": txt}]}}
                async with session.post(url, json=payload, proxy=eff_proxy) as resp:
                    data = await resp.json(content_type=None)
                    if resp.status != 200 or not isinstance(data, dict):
                        raise RuntimeError(f"Gemini Embedding HTTP {resp.status}: {data}")
                    emb = (data.get("embedding") or {}).get("values")
                    if not isinstance(emb, list) or not emb:
                        raise RuntimeError(f"Gemini Embedding 返回异常: {data}")
                    out.append([float(x) for x in emb])
            return out

        # Default: OpenAI-compatible (`/v1/embeddings` — works with Ollama, SiliconFlow, OpenAI, vLLM, etc.)
        if not api_base:
            raise ValueError("未配置 Embedding API Base 地址（例如 http://127.0.0.1:11434/v1）")
        url = api_base if api_base.endswith("/embeddings") else f"{api_base}/embeddings"
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        payload = {"model": model, "input": texts}
        async with session.post(url, json=payload, headers=headers, proxy=eff_proxy) as resp:
            data = await resp.json(content_type=None)
            if resp.status != 200 or not isinstance(data, dict):
                raise RuntimeError(f"Embedding 接口返回 HTTP {resp.status}: {data}")
            items = data.get("data")
            if not isinstance(items, list) or len(items) != len(texts):
                raise RuntimeError(f"Embedding 响应条数不匹配: {data}")
            items_sorted = sorted(items, key=lambda x: int(x.get("index", 0)))
            result: list[list[float]] = []
            for it in items_sorted:
                vec = it.get("embedding")
                if not isinstance(vec, list) or not vec:
                    raise RuntimeError(f"Embedding 向量为空: {it}")
                result.append([float(x) for x in vec])
            return result


async def fetch_rerank_scores(
    query: str,
    documents: list[str],
    cfg: MemoryConfig,
    *,
    top_n: int | None = None,
    default_proxy: str = "",
    timeout_seconds: float = 15.0,
) -> list[dict[str, Any]]:
    """Call a standard `/v1/rerank` (Jina / Cohere / SiliconFlow / local ONNX) cross-encoder reranker."""
    clean_q = (query or "").strip()
    if not clean_q or not documents:
        return []
    api_base = (cfg.rerank_api_base or "").strip().rstrip("/")
    model = (cfg.rerank_model or "").strip()
    api_key = (cfg.rerank_api_key or "").strip()
    if not api_base:
        raise ValueError("未配置 Rerank API Base 地址（例如 http://127.0.0.1:8620/v1）")
    url = api_base if api_base.endswith("/rerank") else f"{api_base}/rerank"
    proxy = default_proxy.strip() if cfg.rerank_use_agy_proxy else ""
    eff_proxy = proxy if proxy.lower().startswith(("http://", "https://")) else None
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    payload: dict[str, Any] = {
        "model": model or "default",
        "query": clean_q,
        "documents": documents,
    }
    if top_n is not None and top_n > 0:
        payload["top_n"] = int(top_n)
    timeout = aiohttp.ClientTimeout(total=max(5.0, float(timeout_seconds)))
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(url, json=payload, headers=headers, proxy=eff_proxy) as resp:
            data = await resp.json(content_type=None)
            if resp.status != 200 or not isinstance(data, dict):
                raise RuntimeError(f"Rerank 接口返回 HTTP {resp.status}: {data}")
            raw_res = data.get("results")
            if not isinstance(raw_res, list):
                raise RuntimeError(f"Rerank 响应格式异常: {data}")
            parsed: list[dict[str, Any]] = []
            for item in raw_res:
                if not isinstance(item, dict):
                    continue
                idx = int(item.get("index", -1))
                if 0 <= idx < len(documents):
                    sc = float(item.get("relevance_score", item.get("score", 0.0)))
                    parsed.append({"index": idx, "relevance_score": round(sc, 5)})
            parsed.sort(key=lambda x: x["relevance_score"], reverse=True)
            return parsed


# =============================================================================
# Long-Term Memory + Hybrid RAG SQLite Store
# =============================================================================

_VALID_SCOPES = ("global", "group", "user")
_VALID_CATEGORIES = ("fact", "preference", "profile", "event", "rule")


class MemoryRAGStore:
    """SQLite-backed Long-Term Memory & Hybrid RAG Knowledge Store (BM25 + optional Vector RRF)."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = Path(db_path).resolve()
        self._lock = threading.Lock()
        self._init_db()

    @property
    def db_path(self) -> Path:
        return self._db_path

    @contextlib.contextmanager
    def _conn(self):
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._db_path), timeout=10.0)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA foreign_keys=ON")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._lock, self._conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS memories (
                    id TEXT PRIMARY KEY,
                    scope TEXT NOT NULL DEFAULT 'group',
                    scope_id TEXT NOT NULL DEFAULT '',
                    category TEXT NOT NULL DEFAULT 'fact',
                    content TEXT NOT NULL,
                    keywords TEXT NOT NULL DEFAULT '',
                    importance INTEGER NOT NULL DEFAULT 3,
                    source TEXT NOT NULL DEFAULT 'manual',
                    embedding BLOB,
                    embedding_model TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    last_accessed_at REAL NOT NULL DEFAULT 0,
                    access_count INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_memories_scope ON memories(scope, scope_id);
                CREATE INDEX IF NOT EXISTS idx_memories_updated ON memories(updated_at DESC);

                CREATE TABLE IF NOT EXISTS kb_documents (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    scope_id TEXT NOT NULL DEFAULT '',
                    tags TEXT NOT NULL DEFAULT '',
                    source_name TEXT NOT NULL DEFAULT '',
                    char_count INTEGER NOT NULL DEFAULT 0,
                    chunk_count INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS kb_chunks (
                    id TEXT PRIMARY KEY,
                    doc_id TEXT NOT NULL,
                    chunk_index INTEGER NOT NULL,
                    content TEXT NOT NULL,
                    embedding BLOB,
                    embedding_model TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    FOREIGN KEY (doc_id) REFERENCES kb_documents(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_kb_chunks_doc ON kb_chunks(doc_id, chunk_index);
                """
            )

    @staticmethod
    def _normalize_scope(scope: str) -> str:
        s = (scope or "group").strip().lower()
        return s if s in _VALID_SCOPES else "group"

    @staticmethod
    def _normalize_category(category: str) -> str:
        c = (category or "fact").strip().lower()
        return c if c in _VALID_CATEGORIES else "fact"

    # ---------------- Memory CRUD ----------------

    def add_memory(
        self,
        *,
        content: str,
        scope: str = "group",
        scope_id: str = "",
        category: str = "fact",
        importance: int = 3,
        keywords: str = "",
        source: str = "manual",
        embedding: list[float] | None = None,
        embedding_model: str = "",
    ) -> dict[str, Any]:
        body = (content or "").strip()
        if not body:
            raise ValueError("记忆内容不能为空")
        norm_scope = self._normalize_scope(scope)
        norm_sid = "" if norm_scope == "global" else (scope_id or "").strip()
        norm_cat = self._normalize_category(category)
        imp = max(1, min(5, int(importance or 3)))
        kw = (keywords or "").strip()
        src = (source or "manual").strip()
        now = time.time()
        emb_blob = pack_embedding(embedding) if embedding else None
        emb_mod = (embedding_model or "").strip() if emb_blob else ""

        with self._lock, self._conn() as conn:
            # Smart deduplication within the same (scope, scope_id)
            existing = conn.execute(
                "SELECT id, content, importance, keywords FROM memories WHERE scope = ? AND scope_id = ?",
                (norm_scope, norm_sid),
            ).fetchall()
            new_toks = set(tokenize_multilingual(body))
            for eid, econtent, eimp, ekw in existing:
                eclean = (econtent or "").strip()
                if eclean == body:
                    conn.execute(
                        "UPDATE memories SET importance = ?, keywords = ?, category = ?, updated_at = ?, "
                        "embedding = COALESCE(?, embedding), embedding_model = CASE WHEN ? != '' THEN ? ELSE embedding_model END "
                        "WHERE id = ?",
                        (max(imp, int(eimp or 3)), kw or ekw, norm_cat, now, emb_blob, emb_mod, emb_mod, eid),
                    )
                    return self._get_memory_row(conn, eid)
                if new_toks:
                    etoks = set(tokenize_multilingual(eclean))
                    if etoks:
                        jaccard = len(new_toks & etoks) / max(1, len(new_toks | etoks))
                        if jaccard >= 0.82:
                            conn.execute(
                                "UPDATE memories SET content = ?, importance = ?, keywords = ?, category = ?, source = ?, updated_at = ?, "
                                "embedding = COALESCE(?, embedding), embedding_model = CASE WHEN ? != '' THEN ? ELSE embedding_model END "
                                "WHERE id = ?",
                                (body, max(imp, int(eimp or 3)), kw or ekw, norm_cat, src, now, emb_blob, emb_mod, emb_mod, eid),
                            )
                            return self._get_memory_row(conn, eid)

            mem_id = f"mem_{uuid.uuid4().hex[:12]}"
            conn.execute(
                """
                INSERT INTO memories (
                    id, scope, scope_id, category, content, keywords,
                    importance, source, embedding, embedding_model,
                    created_at, updated_at, last_accessed_at, access_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0)
                """,
                (mem_id, norm_scope, norm_sid, norm_cat, body, kw, imp, src, emb_blob, emb_mod, now, now),
            )
            return self._get_memory_row(conn, mem_id)

    def _get_memory_row(self, conn: sqlite3.Connection, mem_id: str) -> dict[str, Any]:
        row = conn.execute(
            "SELECT id, scope, scope_id, category, content, keywords, importance, source, "
            "embedding IS NOT NULL, embedding_model, created_at, updated_at, last_accessed_at, access_count "
            "FROM memories WHERE id = ?",
            (mem_id,),
        ).fetchone()
        if not row:
            raise KeyError(f"未找到记忆: {mem_id}")
        return {
            "id": row[0],
            "scope": row[1],
            "scope_id": row[2],
            "category": row[3],
            "content": row[4],
            "keywords": row[5],
            "importance": int(row[6]),
            "source": row[7],
            "has_embedding": bool(row[8]),
            "embedding_model": row[9],
            "created_at": float(row[10]),
            "updated_at": float(row[11]),
            "last_accessed_at": float(row[12]),
            "access_count": int(row[13]),
        }

    def update_memory(
        self,
        mem_id: str,
        *,
        content: str | None = None,
        scope: str | None = None,
        scope_id: str | None = None,
        category: str | None = None,
        importance: int | None = None,
        keywords: str | None = None,
        embedding: list[float] | None = None,
        embedding_model: str = "",
    ) -> dict[str, Any]:
        mid = (mem_id or "").strip()
        with self._lock, self._conn() as conn:
            cur = self._get_memory_row(conn, mid)
            new_content = cur["content"] if content is None else content.strip()
            if not new_content:
                raise ValueError("记忆内容不能为空")
            new_scope = cur["scope"] if scope is None else self._normalize_scope(scope)
            new_sid = "" if new_scope == "global" else (cur["scope_id"] if scope_id is None else scope_id.strip())
            new_cat = cur["category"] if category is None else self._normalize_category(category)
            new_imp = cur["importance"] if importance is None else max(1, min(5, int(importance)))
            new_kw = cur["keywords"] if keywords is None else keywords.strip()
            now = time.time()
            if embedding is not None:
                emb_blob = pack_embedding(embedding)
                emb_mod = (embedding_model or "").strip()
                conn.execute(
                    "UPDATE memories SET scope=?, scope_id=?, category=?, content=?, keywords=?, importance=?, "
                    "embedding=?, embedding_model=?, updated_at=? WHERE id=?",
                    (new_scope, new_sid, new_cat, new_content, new_kw, new_imp, emb_blob, emb_mod, now, mid),
                )
            else:
                # Clear stale embedding if content changed
                if new_content != cur["content"]:
                    conn.execute(
                        "UPDATE memories SET scope=?, scope_id=?, category=?, content=?, keywords=?, importance=?, "
                        "embedding=NULL, embedding_model='', updated_at=? WHERE id=?",
                        (new_scope, new_sid, new_cat, new_content, new_kw, new_imp, now, mid),
                    )
                else:
                    conn.execute(
                        "UPDATE memories SET scope=?, scope_id=?, category=?, content=?, keywords=?, importance=?, "
                        "updated_at=? WHERE id=?",
                        (new_scope, new_sid, new_cat, new_content, new_kw, new_imp, now, mid),
                    )
            return self._get_memory_row(conn, mid)

    def delete_memory(self, mem_id: str) -> bool:
        mid = (mem_id or "").strip()
        if not mid:
            return False
        with self._lock, self._conn() as conn:
            cur = conn.execute("DELETE FROM memories WHERE id = ?", (mid,))
            return cur.rowcount > 0

    def list_memories(
        self,
        *,
        scope: str = "",
        scope_id: str = "",
        keyword: str = "",
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if scope and scope != "all":
            clauses.append("scope = ?")
            params.append(scope)
        if scope_id:
            clauses.append("scope_id = ?")
            params.append(scope_id)
        if keyword:
            like = f"%{keyword}%"
            clauses.append("(content LIKE ? OR keywords LIKE ? OR scope_id LIKE ?)")
            params.extend([like, like, like])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        lim = max(1, min(500, int(limit or 200)))
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                f"SELECT id, scope, scope_id, category, content, keywords, importance, source, "
                f"embedding IS NOT NULL, embedding_model, created_at, updated_at, last_accessed_at, access_count "
                f"FROM memories {where} ORDER BY importance DESC, updated_at DESC LIMIT ?",
                (*params, lim),
            ).fetchall()
        return [
            {
                "id": r[0],
                "scope": r[1],
                "scope_id": r[2],
                "category": r[3],
                "content": r[4],
                "keywords": r[5],
                "importance": int(r[6]),
                "source": r[7],
                "has_embedding": bool(r[8]),
                "embedding_model": r[9],
                "created_at": float(r[10]),
                "updated_at": float(r[11]),
                "last_accessed_at": float(r[12]),
                "access_count": int(r[13]),
            }
            for r in rows
        ]

    def search_memories(
        self,
        query: str,
        *,
        session_key: str = "",
        user_id: str = "",
        scope: str = "",
        limit: int = 6,
        min_score: float = 0.05,
        query_embedding: list[float] | None = None,
        touch_access: bool = False,
    ) -> list[dict[str, Any]]:
        """Hybrid BM25 + optional Vector Cosine + RRF recall over scoped long-term memories."""
        q_text = (query or "").strip()
        q_toks = tokenize_multilingual(q_text)

        # Build scope filter: allow global + matching group/session + matching user
        where_parts: list[str] = []
        params: list[Any] = []
        if scope and scope in _VALID_SCOPES:
            where_parts.append("scope = ?")
            params.append(scope)
            if scope == "group" and session_key:
                where_parts.append("scope_id = ?")
                params.append(session_key)
            elif scope == "user" and user_id:
                where_parts.append("scope_id = ?")
                params.append(user_id)
        elif session_key or user_id:
            or_bits = ["scope = 'global'"]
            if session_key:
                or_bits.append("(scope = 'group' AND scope_id = ?)")
                params.append(session_key)
                # Also match short channel_id suffix if stored as plain group id
                if ":" in session_key:
                    ch_tail = session_key.rsplit(":", 1)[-1]
                    or_bits.append("(scope = 'group' AND scope_id = ?)")
                    params.append(ch_tail)
            if user_id:
                or_bits.append("(scope = 'user' AND scope_id = ?)")
                params.append(user_id)
            where_parts.append(f"({' OR '.join(or_bits)})")

        where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                f"SELECT id, scope, scope_id, category, content, keywords, importance, source, "
                f"embedding, embedding_model, created_at, updated_at, last_accessed_at, access_count "
                f"FROM memories {where_sql} ORDER BY updated_at DESC LIMIT 2000",
                params,
            ).fetchall()

        if not rows:
            return []

        docs_tokens = [tokenize_multilingual(f"{r[4]} {r[5]}") for r in rows]
        bm25_scores = compute_bm25_scores(q_toks, docs_tokens) if q_toks else [0.0] * len(rows)

        vec_scores: list[float] = [0.0] * len(rows)
        has_vec_hits = False
        if query_embedding:
            for i, r in enumerate(rows):
                emb = unpack_embedding(r[8])
                if emb and len(emb) == len(query_embedding):
                    sim = max(0.0, cosine_similarity(query_embedding, emb))
                    vec_scores[i] = round(sim, 4)
                    if sim > 0.0:
                        has_vec_hits = True

        # Rank indices for RRF when vectors are present
        bm25_rank = {idx: rk for rk, idx in enumerate(sorted(range(len(rows)), key=lambda i: bm25_scores[i], reverse=True), 1)}
        vec_rank = {idx: rk for rk, idx in enumerate(sorted(range(len(rows)), key=lambda i: vec_scores[i], reverse=True), 1)}

        now = time.time()
        scored: list[dict[str, Any]] = []
        for i, r in enumerate(rows):
            b_sc = bm25_scores[i]
            v_sc = vec_scores[i]
            if not q_text:
                # Empty query: rank by importance & recency
                base_sc = 0.2 + 0.15 * int(r[6])
            elif has_vec_hits and v_sc > 0.0:
                # Hybrid RRF (scaled to ~0..1 range) + direct similarity bonus
                rrf = (1.0 / (60.0 + bm25_rank[i]) if b_sc > 0 else 0.0) + (1.2 / (60.0 + vec_rank[i]))
                base_sc = rrf * 35.0 + v_sc * 0.45 + min(1.0, b_sc) * 0.25
            else:
                base_sc = b_sc

            # Gentle importance boost & recency weighting
            imp_mult = 0.8 + 0.08 * max(1, min(5, int(r[6])))
            age_days = max(0.0, (now - float(r[11] or now)) / 86400.0)
            recency_mult = 0.88 + 0.12 / (1.0 + age_days / 30.0)
            final_sc = round(base_sc * imp_mult * recency_mult, 4)

            if q_text and final_sc < min_score and v_sc < 0.35:
                continue

            scored.append(
                {
                    "id": r[0],
                    "scope": r[1],
                    "scope_id": r[2],
                    "category": r[3],
                    "content": r[4],
                    "keywords": r[5],
                    "importance": int(r[6]),
                    "source": r[7],
                    "has_embedding": r[8] is not None,
                    "embedding_model": r[9],
                    "updated_at": float(r[11]),
                    "access_count": int(r[13]),
                    "bm25_score": b_sc,
                    "vector_score": v_sc,
                    "score": final_sc,
                }
            )

        scored.sort(key=lambda x: (x["score"], x["importance"], x["updated_at"]), reverse=True)
        top = scored[: max(1, int(limit or 6))]

        if touch_access and top:
            hit_ids = [item["id"] for item in top]
            with self._lock, self._conn() as conn:
                conn.executemany(
                    "UPDATE memories SET access_count = access_count + 1, last_accessed_at = ? WHERE id = ?",
                    [(now, mid) for mid in hit_ids],
                )
        return top

    # ---------------- RAG Knowledge Base CRUD ----------------

    def upsert_document(
        self,
        *,
        title: str,
        content: str,
        scope_id: str = "",
        tags: str = "",
        source_name: str = "",
        chunk_size: int = 450,
        chunk_overlap: int = 80,
        chunk_embeddings: list[list[float]] | None = None,
        embedding_model: str = "",
    ) -> dict[str, Any]:
        doc_title = (title or "").strip() or "未命名文档"
        body = (content or "").strip()
        if not body:
            raise ValueError("知识库文档内容不能为空")
        chunks = chunk_document_text(body, chunk_size=chunk_size, chunk_overlap=chunk_overlap)
        if not chunks:
            raise ValueError("文档未能切分出有效文本块")

        doc_id = f"doc_{uuid.uuid4().hex[:12]}"
        now = time.time()
        with self._lock, self._conn() as conn:
            conn.execute(
                """
                INSERT INTO kb_documents (
                    id, title, scope_id, tags, source_name, char_count, chunk_count, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    doc_id,
                    doc_title,
                    (scope_id or "").strip(),
                    (tags or "").strip(),
                    (source_name or "").strip(),
                    len(body),
                    len(chunks),
                    now,
                    now,
                ),
            )
            for idx, ch in enumerate(chunks):
                emb = (
                    chunk_embeddings[idx]
                    if (chunk_embeddings is not None and idx < len(chunk_embeddings))
                    else None
                )
                emb_blob = pack_embedding(emb) if emb else None
                emb_mod = (embedding_model or "").strip() if emb_blob else ""
                cid = f"chk_{hashlib.md5(f'{doc_id}:{idx}'.encode('utf-8')).hexdigest()[:14]}"
                conn.execute(
                    """
                    INSERT INTO kb_chunks (id, doc_id, chunk_index, content, embedding, embedding_model, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (cid, doc_id, idx, ch, emb_blob, emb_mod, now),
                )
        return {
            "id": doc_id,
            "title": doc_title,
            "scope_id": (scope_id or "").strip(),
            "tags": (tags or "").strip(),
            "source_name": (source_name or "").strip(),
            "char_count": len(body),
            "chunk_count": len(chunks),
            "created_at": now,
            "updated_at": now,
        }

    def list_documents(self) -> list[dict[str, Any]]:
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                """
                SELECT d.id, d.title, d.scope_id, d.tags, d.source_name, d.char_count, d.chunk_count,
                       d.created_at, d.updated_at,
                       COALESCE(SUM(CASE WHEN c.embedding IS NOT NULL THEN 1 ELSE 0 END), 0) AS embedded_chunks
                FROM kb_documents d
                LEFT JOIN kb_chunks c ON c.doc_id = d.id
                GROUP BY d.id
                ORDER BY d.updated_at DESC
                """
            ).fetchall()
        return [
            {
                "id": r[0],
                "title": r[1],
                "scope_id": r[2],
                "tags": r[3],
                "source_name": r[4],
                "char_count": int(r[5]),
                "chunk_count": int(r[6]),
                "created_at": float(r[7]),
                "updated_at": float(r[8]),
                "embedded_chunks": int(r[9]),
            }
            for r in rows
        ]

    def get_document_chunks(self, doc_id: str) -> list[dict[str, Any]]:
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                "SELECT id, chunk_index, content, embedding IS NOT NULL, embedding_model "
                "FROM kb_chunks WHERE doc_id = ? ORDER BY chunk_index ASC",
                ((doc_id or "").strip(),),
            ).fetchall()
        return [
            {
                "id": r[0],
                "chunk_index": int(r[1]),
                "content": r[2],
                "has_embedding": bool(r[3]),
                "embedding_model": r[4],
            }
            for r in rows
        ]

    def delete_document(self, doc_id: str) -> bool:
        did = (doc_id or "").strip()
        if not did:
            return False
        with self._lock, self._conn() as conn:
            conn.execute("DELETE FROM kb_chunks WHERE doc_id = ?", (did,))
            cur = conn.execute("DELETE FROM kb_documents WHERE id = ?", (did,))
            return cur.rowcount > 0

    def search_knowledge(
        self,
        query: str,
        *,
        scope_id: str = "",
        limit: int = 4,
        min_score: float = 0.08,
        query_embedding: list[float] | None = None,
    ) -> list[dict[str, Any]]:
        """Hybrid BM25 + optional Vector Cosine + RRF search across RAG knowledge chunks."""
        q_text = (query or "").strip()
        if not q_text:
            return []
        q_toks = tokenize_multilingual(q_text)

        where_sql = ""
        params: list[Any] = []
        if scope_id:
            ch_tail = scope_id.rsplit(":", 1)[-1] if ":" in scope_id else scope_id
            where_sql = "WHERE (d.scope_id = '' OR d.scope_id = ? OR d.scope_id = ?)"
            params.extend([scope_id, ch_tail])

        with self._lock, self._conn() as conn:
            rows = conn.execute(
                f"""
                SELECT c.id, c.doc_id, c.chunk_index, c.content, c.embedding, c.embedding_model,
                       d.title, d.scope_id, d.tags
                FROM kb_chunks c
                JOIN kb_documents d ON d.id = c.doc_id
                {where_sql}
                LIMIT 5000
                """,
                params,
            ).fetchall()

        if not rows:
            return []

        docs_tokens = [tokenize_multilingual(f"{r[6]} {r[8]} {r[3]}") for r in rows]
        bm25_scores = compute_bm25_scores(q_toks, docs_tokens) if q_toks else [0.0] * len(rows)

        vec_scores: list[float] = [0.0] * len(rows)
        has_vec_hits = False
        if query_embedding:
            for i, r in enumerate(rows):
                emb = unpack_embedding(r[4])
                if emb and len(emb) == len(query_embedding):
                    sim = max(0.0, cosine_similarity(query_embedding, emb))
                    vec_scores[i] = round(sim, 4)
                    if sim > 0.0:
                        has_vec_hits = True

        bm25_rank = {idx: rk for rk, idx in enumerate(sorted(range(len(rows)), key=lambda i: bm25_scores[i], reverse=True), 1)}
        vec_rank = {idx: rk for rk, idx in enumerate(sorted(range(len(rows)), key=lambda i: vec_scores[i], reverse=True), 1)}

        scored: list[dict[str, Any]] = []
        for i, r in enumerate(rows):
            b_sc = bm25_scores[i]
            v_sc = vec_scores[i]
            if has_vec_hits and v_sc > 0.0:
                rrf = (1.0 / (60.0 + bm25_rank[i]) if b_sc > 0 else 0.0) + (1.2 / (60.0 + vec_rank[i]))
                final_sc = round(rrf * 35.0 + v_sc * 0.45 + min(1.0, b_sc) * 0.25, 4)
            else:
                final_sc = b_sc

            if final_sc < min_score and v_sc < 0.35:
                continue

            scored.append(
                {
                    "chunk_id": r[0],
                    "doc_id": r[1],
                    "chunk_index": int(r[2]),
                    "content": r[3],
                    "title": r[6],
                    "scope_id": r[7],
                    "tags": r[8],
                    "has_embedding": r[4] is not None,
                    "embedding_model": r[5],
                    "bm25_score": b_sc,
                    "vector_score": v_sc,
                    "score": final_sc,
                }
            )

        scored.sort(key=lambda x: x["score"], reverse=True)
        return scored[: max(1, int(limit or 4))]

    # ---------------- Stats & Reindex ----------------

    def get_stats(self) -> dict[str, Any]:
        with self._lock, self._conn() as conn:
            m_tot, m_emb = conn.execute(
                "SELECT COUNT(1), COALESCE(SUM(CASE WHEN embedding IS NOT NULL THEN 1 ELSE 0 END), 0) FROM memories"
            ).fetchone()
            d_tot = conn.execute("SELECT COUNT(1) FROM kb_documents").fetchone()[0]
            c_tot, c_emb = conn.execute(
                "SELECT COUNT(1), COALESCE(SUM(CASE WHEN embedding IS NOT NULL THEN 1 ELSE 0 END), 0) FROM kb_chunks"
            ).fetchone()
        db_size = self._db_path.stat().st_size if self._db_path.is_file() else 0
        return {
            "db_path": str(self._db_path),
            "db_size_bytes": db_size,
            "memories_total": int(m_tot or 0),
            "memories_embedded": int(m_emb or 0),
            "documents_total": int(d_tot or 0),
            "chunks_total": int(c_tot or 0),
            "chunks_embedded": int(c_emb or 0),
        }

    async def reindex_all_embeddings(
        self,
        cfg: MemoryConfig,
        *,
        default_proxy: str = "",
        batch_size: int = 16,
    ) -> dict[str, Any]:
        """Recompute vector embeddings for all stored memories and knowledge chunks."""
        if not cfg.embedding_enabled:
            raise ValueError("请先开启「启用 Embedding 语义向量检索」开关并填写模型信息")
        with self._lock, self._conn() as conn:
            mem_rows = conn.execute("SELECT id, content, keywords FROM memories").fetchall()
            chk_rows = conn.execute(
                "SELECT c.id, c.content, d.title FROM kb_chunks c JOIN kb_documents d ON d.id = c.doc_id"
            ).fetchall()

        updated_mem = 0
        updated_chk = 0
        bs = max(1, min(64, int(batch_size)))

        for i in range(0, len(mem_rows), bs):
            batch = mem_rows[i : i + bs]
            texts = [f"{r[1]} {r[2]}".strip() for r in batch]
            vecs = await fetch_embeddings(texts, cfg, default_proxy=default_proxy)
            with self._lock, self._conn() as conn:
                for row, vec in zip(batch, vecs):
                    conn.execute(
                        "UPDATE memories SET embedding = ?, embedding_model = ? WHERE id = ?",
                        (pack_embedding(vec), cfg.embedding_model, row[0]),
                    )
                    updated_mem += 1

        for i in range(0, len(chk_rows), bs):
            batch = chk_rows[i : i + bs]
            texts = [f"{r[2]}\n{r[1]}".strip() for r in batch]
            vecs = await fetch_embeddings(texts, cfg, default_proxy=default_proxy)
            with self._lock, self._conn() as conn:
                for row, vec in zip(batch, vecs):
                    conn.execute(
                        "UPDATE kb_chunks SET embedding = ?, embedding_model = ? WHERE id = ?",
                        (pack_embedding(vec), cfg.embedding_model, row[0]),
                    )
                    updated_chk += 1

        return {
            "ok": True,
            "embedding_model": cfg.embedding_model,
            "memories_indexed": updated_mem,
            "chunks_indexed": updated_chk,
        }


# =============================================================================
# Prompt Recall Formatting & Compaction Auto-Extraction Helpers
# =============================================================================

def format_recalled_context_block(
    memories: list[dict[str, Any]],
    knowledge_chunks: list[dict[str, Any]],
) -> str:
    """Format recalled long-term memories and RAG knowledge chunks into a compact prompt block."""
    if not memories and not knowledge_chunks:
        return ""
    lines: list[str] = ["[长期记忆与 RAG 知识库按需召回（仅作背景参考，自然融入回复即可，切勿生硬复述标签）]"]
    if memories:
        lines.append("■ 相关长期记忆:")
        for m in memories:
            scope_cn = {"global": "全局", "group": "群聊", "user": "用户"}.get(str(m.get("scope")), "记忆")
            cat_cn = {
                "fact": "事实",
                "preference": "偏好",
                "profile": "画像",
                "event": "事件",
                "rule": "约定",
            }.get(str(m.get("category")), "事实")
            lines.append(f"  - ({scope_cn}/{cat_cn}, id={m['id']}) {m['content']}")
    if knowledge_chunks:
        lines.append("■ 相关知识库参考片段 (RAG):")
        for idx, c in enumerate(knowledge_chunks, 1):
            snippet = str(c.get("content") or "").strip().replace("\n", " ")
            if len(snippet) > 420:
                snippet = snippet[:420] + "..."
            lines.append(f"  [{idx}] 《{c.get('title') or '知识库'}》: {snippet}")
    return "\n".join(lines)


def build_memory_extraction_prompt(
    *,
    session_key: str,
    scene: str,
    dropped_messages: list[Any],
    existing_memories: list[dict[str, Any]],
) -> str:
    """Build a concise structured-JSON extraction prompt for archived chat messages."""
    transcript_lines: list[str] = []
    for m in dropped_messages[:60]:
        who = f"{getattr(m, 'sender_name', '')}({getattr(m, 'user_id', '')})"
        if getattr(m, "is_self", False):
            who = f"机器人({getattr(m, 'sender_name', 'bot')})"
        txt = str(getattr(m, "text", "") or "").strip()
        if txt:
            transcript_lines.append(f"- {who}: {txt[:260]}")

    existing_lines = [
        f"- [{x.get('scope')}:{x.get('scope_id')}] {x.get('content')}"
        for x in existing_memories[:25]
    ]
    existing_block = "\n".join(existing_lines) if existing_lines else "（暂无已有记忆）"
    transcript_block = "\n".join(transcript_lines)

    return (
        "你是长期记忆提炼器。请阅读以下即将归档的历史聊天片段，只提取【长期有价值】的信息：\n"
        "- 值得记住的：用户的稳定偏好/性格/外号/技术栈/身份事实、重要约定/事件、群聊固定黑话或项目背景。\n"
        "- 不要记住的：一次性寒暄、临时表情包、无意义水群、已经在下方「已有记忆」里记录过的重复信息。\n"
        "- 如果没有值得长期记住的新信息，直接返回空数组 `[]`。\n\n"
        f"当前会话: session_key=`{session_key}`, scene=`{scene}`\n"
        f"已有记忆参考:\n{existing_block}\n\n"
        f"待提炼的归档聊天记录:\n{transcript_block}\n\n"
        "请严格只输出一个 JSON 数组（不要任何解释文字），每项格式如下：\n"
        '[{"scope":"user|group","scope_id":"填user_id或当前session_key","category":"profile|preference|fact|event|rule","importance":3,"keywords":"关键词1 关键词2","content":"简洁的一句话记忆"}]'
    )


def parse_extracted_memories_json(raw_text: str) -> list[dict[str, Any]]:
    """Safely parse LLM extraction output into normalized memory candidate dicts."""
    txt = (raw_text or "").strip()
    if not txt:
        return []
    # Strip markdown code fence if wrapped
    m = re.search(r"```(?:json)?\s*(\[[\s\S]*?\])\s*```", txt, re.I)
    if m:
        txt = m.group(1).strip()
    else:
        start = txt.find("[")
        end = txt.rfind("]")
        if start != -1 and end != -1 and end > start:
            txt = txt[start : end + 1]
    try:
        parsed = json.loads(txt)
    except Exception:
        return []
    if not isinstance(parsed, list):
        return []
    out: list[dict[str, Any]] = []
    for item in parsed[:12]:
        if not isinstance(item, dict):
            continue
        content = str(item.get("content") or "").strip()
        if len(content) < 4:
            continue
        out.append(
            {
                "scope": str(item.get("scope") or "group").strip().lower(),
                "scope_id": str(item.get("scope_id") or "").strip(),
                "category": str(item.get("category") or "fact").strip().lower(),
                "importance": max(1, min(5, int(item.get("importance") or 3))),
                "keywords": str(item.get("keywords") or "").strip(),
                "content": content[:300],
            }
        )
    return out
