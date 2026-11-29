from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web

from agy_chat_bot.app import BotApplication
from agy_chat_bot.config import MemoryConfig, config_to_dict, load_config_from_dict
from agy_chat_bot.mcp_memory_server import execute_memory_tool
from agy_chat_bot.memory_store import (
    MemoryRAGStore,
    chunk_document_text,
    compute_bm25_scores,
    cosine_similarity,
    fetch_embeddings,
    format_recalled_context_block,
    pack_embedding,
    parse_extracted_memories_json,
    tokenize_multilingual,
    unpack_embedding,
)
from agy_chat_bot.models import IncomingMessage, RunnerResult
from agy_chat_bot.webui.server import WebUIServer


class MemoryRAGCoreTest(unittest.TestCase):
    def test_tokenizer_bm25_and_chunking(self) -> None:
        toks = tokenize_multilingual("长期记忆与 RAG 混合检索 BM25")
        self.assertIn("长期", toks)
        self.assertIn("记忆", toks)
        self.assertIn("rag", toks)
        self.assertIn("bm25", toks)

        docs = [
            tokenize_multilingual("用户喜欢用 Python 和 Windows 部署聊天机器人"),
            tokenize_multilingual("今天天气不错适合去公园散步"),
        ]
        scores = compute_bm25_scores(tokenize_multilingual("Python 聊天机器人"), docs)
        self.assertGreater(scores[0], scores[1])
        self.assertGreater(scores[0], 0.2)

        vec = [0.25, -0.5, 0.75, 1.0]
        restored = unpack_embedding(pack_embedding(vec))
        self.assertEqual(len(restored), 4)
        self.assertAlmostEqual(cosine_similarity(vec, restored), 1.0, places=5)

        long_doc = "\n\n".join([f"第{i}段：这是关于 Antigravity 和长期记忆系统的详细说明内容。" * 6 for i in range(6)])
        chunks = chunk_document_text(long_doc, chunk_size=260, chunk_overlap=50)
        self.assertGreaterEqual(len(chunks), 3)
        self.assertTrue(all(len(c) <= 280 for c in chunks))

    def test_memory_crud_dedup_hybrid_search_and_mcp_tools(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "memory_rag.db"
            store = MemoryRAGStore(db)

            m1 = store.add_memory(
                content="用户外号叫星哥，偏好简短直白的中文回复",
                scope="user",
                scope_id="3253907237",
                category="profile",
                importance=5,
                keywords="外号 偏好",
                embedding=[1.0, 0.0, 0.0, 0.0],
                embedding_model="mock-emb",
            )
            # Duplicate content within same scope should update rather than duplicate
            m1_dup = store.add_memory(
                content="用户外号叫星哥，偏好简短直白的中文回复",
                scope="user",
                scope_id="3253907237",
                category="profile",
                importance=4,
            )
            self.assertEqual(m1["id"], m1_dup["id"])
            self.assertEqual(len(store.list_memories()), 1)

            store.add_memory(
                content="技术群约定：每次发版前先跑完 unittest",
                scope="group",
                scope_id="qq_1:group:1001",
                category="rule",
                importance=4,
                embedding=[0.0, 1.0, 0.0, 0.0],
                embedding_model="mock-emb",
            )

            # Hybrid recall with vector + BM25
            hits = store.search_memories(
                "星哥喜欢什么回复风格",
                session_key="qq_1:group:1001",
                user_id="3253907237",
                query_embedding=[0.98, 0.02, 0.0, 0.0],
                touch_access=True,
            )
            self.assertGreaterEqual(len(hits), 1)
            self.assertEqual(hits[0]["id"], m1["id"])
            self.assertGreater(hits[0]["vector_score"], 0.9)

            # RAG knowledge base upsert & search
            doc = store.upsert_document(
                title="Agy Chat Bot 部署指南",
                content="使用 start_gui.bat 可以无黑框启动桌面控制台。\n\n在 WebUI 平台页可以扫码登录官方个人微信 iLink 通道。",
                tags="部署 微信",
                chunk_size=120,
                chunk_overlap=20,
            )
            self.assertEqual(doc["chunk_count"], 1)
            kb_hits = store.search_knowledge("怎么扫码登录个人微信")
            self.assertEqual(len(kb_hits), 1)
            self.assertIn("iLink", kb_hits[0]["content"])

            # Prompt formatter
            block = format_recalled_context_block(hits, kb_hits)
            self.assertIn("长期记忆与 RAG 知识库", block)
            self.assertIn("星哥", block)
            self.assertIn("Agy Chat Bot 部署指南", block)

            # Standalone MCP tool execution
            out_save = execute_memory_tool(
                db,
                "save_memory",
                {"scope": "global", "content": "本项目默认 WebUI 端口是 8618", "category": "fact", "importance": 4},
            )
            self.assertIn("已保存长期记忆", out_save)
            out_search = execute_memory_tool(db, "search_memories", {"query": "WebUI 端口"})
            self.assertIn("8618", out_search)
            out_kb = execute_memory_tool(db, "search_knowledge", {"query": "start_gui.bat"})
            self.assertIn("桌面控制台", out_kb)

            # Parse extracted JSON with code fence
            parsed = parse_extracted_memories_json(
                '```json\n[{"scope":"user","scope_id":"u1","category":"preference","importance":4,"keywords":"猫","content":"用户养了一只橘猫"}]\n```'
            )
            self.assertEqual(len(parsed), 1)
            self.assertEqual(parsed[0]["content"], "用户养了一只橘猫")

    def test_config_memory_roundtrip(self) -> None:
        raw = {
            "memory": {
                "enabled": True,
                "inject_into_prompt": True,
                "auto_extract_on_compact": True,
                "extract_model": "gemini-3.8-flash-low",
                "embedding_enabled": True,
                "embedding_provider": "openai_compatible",
                "embedding_api_base": "http://127.0.0.1:11434/v1",
                "embedding_model": "bge-m3",
                "chunk_size": 500,
                "chunk_overlap": 100,
            }
        }
        cfg = load_config_from_dict(raw, base_dir=Path("."))
        self.assertTrue(cfg.memory.embedding_enabled)
        self.assertEqual(cfg.memory.embedding_model, "bge-m3")
        dumped = config_to_dict(cfg)
        self.assertEqual(dumped["memory"]["extract_model"], "gemini-3.8-flash-low")
        self.assertEqual(dumped["memory"]["chunk_size"], 500)


class MemoryRAGIntegrationTest(unittest.IsolatedAsyncioTestCase):
    async def test_mock_embedding_webui_api_and_compaction_extract(self) -> None:
        # Spin up a tiny mock OpenAI-compatible embedding server
        async def h_embed(request: web.Request) -> web.Response:
            body = await request.json()
            inputs = body.get("input") or []
            data = []
            for idx, text in enumerate(inputs):
                s = str(text)
                v = [1.0, 0.0, 0.0, 0.0] if ("微信" in s or "iLink" in s) else [0.0, 1.0, 0.0, 0.0]
                data.append({"index": idx, "embedding": v})
            return web.json_response({"data": data})

        async def h_rerank(request: web.Request) -> web.Response:
            body = await request.json()
            docs = body.get("documents") or []
            results = []
            for idx, d in enumerate(docs):
                sc = 0.96 if ("微信" in str(d) or "iLink" in str(d)) else 0.12
                results.append({"index": idx, "relevance_score": sc})
            results.sort(key=lambda x: x["relevance_score"], reverse=True)
            return web.json_response({"model": body.get("model"), "results": results})

        emb_app = web.Application()
        emb_app.router.add_post("/v1/embeddings", h_embed)
        emb_app.router.add_post("/v1/rerank", h_rerank)
        emb_runner = web.AppRunner(emb_app)
        await emb_runner.setup()
        emb_site = web.TCPSite(emb_runner, "127.0.0.1", 0)
        await emb_site.start()
        emb_port = emb_site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        emb_base = f"http://127.0.0.1:{emb_port}/v1"

        try:
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                cfg = load_config_from_dict(
                    {
                        "webui": {"password": ""},
                        "memory": {
                            "enabled": True,
                            "db_file": str(td_path / "memory_rag.db"),
                            "embedding_enabled": True,
                            "embedding_provider": "openai_compatible",
                            "embedding_api_base": emb_base,
                            "embedding_model": "mock-bge-m3",
                            "rerank_enabled": True,
                            "rerank_api_base": emb_base,
                            "rerank_model": "mock-bge-reranker",
                        },
                    },
                    base_dir=td_path,
                    config_path=td_path / "config.json",
                )

                class _FakeExtractRunner:
                    async def ask(self, session_key: str, prompt: str, **kwargs: Any) -> RunnerResult:
                        return RunnerResult(
                            ok=True,
                            response='[{"scope":"user","scope_id":"u42","category":"profile","importance":4,"keywords":"咖啡","content":"用户每天早上喝美式咖啡"}]',
                        )

                    def get_status(self) -> dict[str, Any]:
                        return {"mode": "mock", "model": "mock"}

                bot_app = BotApplication(cfg, runner=_FakeExtractRunner())  # type: ignore[arg-type]

                # Test compaction auto-extraction directly
                dropped = [
                    IncomingMessage(
                        adapter_id="qq1",
                        platform="onebot_v11",
                        self_id="999",
                        scene="group",
                        channel_id="1001",
                        message_id=f"m{i}",
                        user_id="u42",
                        sender_name="Star",
                        text="我每天早上必喝一杯美式咖啡",
                        timestamp=1700000000.0 + i,
                    )
                    for i in range(4)
                ]
                await bot_app._extract_memories_on_compaction(
                    session_key="qq1:group:1001",
                    scene="group",
                    dropped_messages=dropped,
                )
                mems = bot_app.memory_store.list_memories()
                self.assertEqual(len(mems), 1)
                self.assertIn("美式咖啡", mems[0]["content"])
                self.assertEqual(mems[0]["source"], "auto_compact")
                self.assertTrue(mems[0]["has_embedding"])

                # Test WebUI /api/memory/* endpoints
                srv = WebUIServer(bot_app, cfg.webui)
                ui_runner = web.AppRunner(srv.web_app)
                await ui_runner.setup()
                ui_site = web.TCPSite(ui_runner, "127.0.0.1", 0)
                await ui_site.start()
                ui_port = ui_site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
                ui_base = f"http://127.0.0.1:{ui_port}"
                try:
                    async with aiohttp.ClientSession() as client:
                        async with client.post(
                            f"{ui_base}/api/memory/embedding/test",
                            json={"embedding_api_base": emb_base, "embedding_model": "mock-bge-m3"},
                        ) as r_emb:
                            d_emb = await r_emb.json()
                            self.assertTrue(d_emb["ok"])
                            self.assertEqual(d_emb["dimension"], 4)

                        async with client.post(
                            f"{ui_base}/api/memory/documents",
                            json={"title": "微信接入说明", "content": "个人微信使用官方 iLink 扫码登录，支持一对一私聊。"},
                        ) as r_doc:
                            d_doc = await r_doc.json()
                            self.assertTrue(d_doc["ok"])
                            doc_id = d_doc["document"]["id"]

                        async with client.post(
                            f"{ui_base}/api/memory/rerank/test",
                            json={"rerank_api_base": emb_base, "rerank_model": "mock-bge-reranker"},
                        ) as r_rr:
                            d_rr = await r_rr.json()
                            self.assertTrue(d_rr["ok"])
                            self.assertEqual(d_rr["results"][0]["index"], 0)

                        async with client.post(
                            f"{ui_base}/api/memory/search",
                            json={"query": "怎么用微信扫码登录"},
                        ) as r_s:
                            d_s = await r_s.json()
                            self.assertTrue(d_s["ok"])
                            self.assertTrue(d_s["used_vector"])
                            self.assertTrue(d_s["used_rerank"])
                            self.assertGreaterEqual(len(d_s["knowledge"]), 1)
                            self.assertGreater(d_s["knowledge"][0]["vector_score"], 0.9)
                            self.assertAlmostEqual(d_s["knowledge"][0]["rerank_score"], 0.96, places=2)

                        async with client.post(f"{ui_base}/api/memory/embedding/reindex", json={}) as r_re:
                            d_re = await r_re.json()
                            self.assertTrue(d_re["ok"])
                            self.assertEqual(d_re["memories_indexed"], 1)
                            self.assertEqual(d_re["chunks_indexed"], 1)

                        async with client.delete(f"{ui_base}/api/memory/documents/{doc_id}") as r_del:
                            d_del = await r_del.json()
                            self.assertTrue(d_del["deleted"])
                finally:
                    await ui_runner.cleanup()
        finally:
            await emb_runner.cleanup()

    async def test_mcp_memory_server_subprocess_handshake(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "mcp_test.db"
            script = Path(__file__).resolve().parents[1] / "src" / "agy_chat_bot" / "mcp_memory_server.py"
            proc = subprocess.Popen(
                [sys.executable, "-X", "utf8", "-u", str(script), "--db", str(db)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
            )
            try:
                assert proc.stdin and proc.stdout
                proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}) + "\n")
                proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}) + "\n")
                proc.stdin.flush()
                r1 = json.loads(proc.stdout.readline())
                r2 = json.loads(proc.stdout.readline())
                self.assertEqual(r1["result"]["serverInfo"]["name"], "agy-memory-rag")
                tool_names = [t["name"] for t in r2["result"]["tools"]]
                self.assertIn("save_memory", tool_names)
                self.assertIn("search_knowledge", tool_names)
            finally:
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    if stream is not None:
                        stream.close()
                proc.terminate()
                proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
