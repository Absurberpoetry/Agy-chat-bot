from __future__ import annotations

import argparse
import asyncio
import logging
import math
import os
from pathlib import Path
import time
from typing import Any

from aiohttp import web

logger = logging.getLogger("agy_rag_service")


def _sigmoid_if_logit(score: float) -> float:
    """Normalize raw cross-encoder logits into a clean (0, 1) relevance score."""
    if 0.0 <= score <= 1.0:
        return round(float(score), 5)
    try:
        if score >= 0:
            z = math.exp(-score)
            val = 1.0 / (1.0 + z)
        else:
            z = math.exp(score)
            val = z / (1.0 + z)
        return round(val, 5)
    except OverflowError:
        return 1.0 if score > 0 else 0.0


def _detect_ort_providers(prefer_gpu: bool = True) -> list[str]:
    try:
        import onnxruntime as ort  # type: ignore[import-not-found]

        avail = list(ort.get_available_providers())
    except Exception:
        return ["CPUExecutionProvider"]
    if prefer_gpu:
        chosen: list[str] = []
        for p in ("CUDAExecutionProvider", "DmlExecutionProvider", "CPUExecutionProvider"):
            if p in avail:
                chosen.append(p)
        if chosen:
            return chosen
    return ["CPUExecutionProvider"]


class LocalRagEngine:
    """Lightweight ONNX local Embedding + Cross-Encoder Reranker engine (ideal for 4GB VRAM GPUs / CPU)."""

    def __init__(
        self,
        *,
        embed_model: str = "BAAI/bge-small-zh-v1.5",
        rerank_model: str = "jinaai/jina-reranker-v2-base-multilingual",
        cache_dir: str = "",
        prefer_gpu: bool = True,
    ) -> None:
        self.embed_model_name = (embed_model or "").strip()
        self.rerank_model_name = (rerank_model or "").strip()
        self.cache_dir = (cache_dir or "").strip() or None
        self.prefer_gpu = bool(prefer_gpu)
        self.providers = _detect_ort_providers(prefer_gpu=prefer_gpu)
        self._embedder: Any = None
        self._embed_backend: str = "fastembed"
        self._reranker: Any = None
        self._lock = asyncio.Lock()

    def _is_sentence_transformer_model(self) -> bool:
        name = self.embed_model_name
        if not name:
            return False
        if name.startswith("st:"):
            return True
        p = Path(name)
        return p.is_dir() and ((p / "modules.json").exists() or (p / "config.json").exists())

    def _load_embedder_sync(self) -> Any:
        if self._embedder is not None:
            return self._embedder
        t0 = time.monotonic()
        if self._is_sentence_transformer_model():
            import torch  # type: ignore[import-not-found]
            from sentence_transformers import SentenceTransformer  # type: ignore[import-not-found]

            model_ref = self.embed_model_name[3:].strip() if self.embed_model_name.startswith("st:") else self.embed_model_name
            use_cuda = self.prefer_gpu and torch.cuda.is_available()
            device = "cuda" if use_cuda else "cpu"
            logger.info("正在加载本地 SentenceTransformer Embedding 模型: %s (device=%s)", model_ref, device)
            try:
                model = SentenceTransformer(model_ref, device=device)
                if use_cuda:
                    model.half()
                self._embedder = model
                self._embed_backend = f"sentence_transformers:{device}"
            except Exception as exc:
                if use_cuda:
                    logger.warning("CUDA 加载 SentenceTransformer 失败 (%s)，回退至 CPU", exc)
                    self._embedder = SentenceTransformer(model_ref, device="cpu")
                    self._embed_backend = "sentence_transformers:cpu"
                else:
                    raise
            logger.info("SentenceTransformer Embedding 模型就绪 (backend=%s, 耗时 %.2fs)", self._embed_backend, time.monotonic() - t0)
            return self._embedder

        from fastembed import TextEmbedding  # type: ignore[import-not-found]

        logger.info("正在加载本地 Embedding 模型: %s (providers=%s)", self.embed_model_name, self.providers)
        kwargs: dict[str, Any] = {"model_name": self.embed_model_name, "providers": self.providers}
        if self.cache_dir:
            kwargs["cache_dir"] = self.cache_dir
        try:
            self._embedder = TextEmbedding(**kwargs)
        except Exception as exc:
            logger.warning("GPU provider 加载 Embedding 失败 (%s)，回退至 CPUExecutionProvider", exc)
            kwargs["providers"] = ["CPUExecutionProvider"]
            self._embedder = TextEmbedding(**kwargs)
        self._embed_backend = "fastembed"
        logger.info("Embedding 模型就绪 (耗时 %.2fs)", time.monotonic() - t0)
        return self._embedder

    def _load_reranker_sync(self) -> Any:
        if self._reranker is not None:
            return self._reranker
        from fastembed.rerank.cross_encoder import TextCrossEncoder  # type: ignore[import-not-found]

        t0 = time.monotonic()
        logger.info("正在加载本地 Reranker 精排模型: %s (providers=%s)", self.rerank_model_name, self.providers)
        kwargs: dict[str, Any] = {"model_name": self.rerank_model_name, "providers": self.providers}
        if self.cache_dir:
            kwargs["cache_dir"] = self.cache_dir
        try:
            self._reranker = TextCrossEncoder(**kwargs)
        except Exception as exc:
            logger.warning("GPU provider 加载 Reranker 失败 (%s)，回退至 CPUExecutionProvider", exc)
            kwargs["providers"] = ["CPUExecutionProvider"]
            self._reranker = TextCrossEncoder(**kwargs)
        logger.info("Reranker 精排模型就绪 (耗时 %.2fs)", time.monotonic() - t0)
        return self._reranker

    async def preload(self) -> None:
        async with self._lock:
            if self.embed_model_name:
                await asyncio.to_thread(self._load_embedder_sync)
            if self.rerank_model_name:
                await asyncio.to_thread(self._load_reranker_sync)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        async with self._lock:
            def _run() -> list[list[float]]:
                model = self._load_embedder_sync()
                if self._embed_backend.startswith("sentence_transformers"):
                    vecs = model.encode(
                        texts,
                        batch_size=16,
                        normalize_embeddings=True,
                        show_progress_bar=False,
                    )
                    return [v.tolist() for v in vecs]
                return [vec.tolist() for vec in model.embed(texts)]

            return await asyncio.to_thread(_run)

    async def rerank(self, query: str, documents: list[str], top_n: int | None = None) -> list[dict[str, Any]]:
        if not query or not documents:
            return []
        async with self._lock:
            def _run() -> list[dict[str, Any]]:
                model = self._load_reranker_sync()
                raw_scores = list(model.rerank(query, documents))
                scored = [
                    {
                        "index": idx,
                        "relevance_score": _sigmoid_if_logit(float(sc)),
                        "raw_score": round(float(sc), 5),
                    }
                    for idx, sc in enumerate(raw_scores)
                ]
                scored.sort(key=lambda x: x["relevance_score"], reverse=True)
                if top_n is not None and top_n > 0:
                    scored = scored[:top_n]
                return scored

            return await asyncio.to_thread(_run)


def build_rag_app(engine: LocalRagEngine) -> web.Application:
    app = web.Application(client_max_size=16 * 1024 * 1024)

    async def handle_health(_request: web.Request) -> web.Response:
        return web.json_response(
            {
                "ok": True,
                "embed_model": engine.embed_model_name,
                "embed_backend": engine._embed_backend,
                "rerank_model": engine.rerank_model_name,
                "providers": engine.providers,
                "embed_loaded": engine._embedder is not None,
                "rerank_loaded": engine._reranker is not None,
            }
        )

    async def handle_embeddings(request: web.Request) -> web.Response:
        body = await request.json()
        raw_in = body.get("input")
        if isinstance(raw_in, str):
            texts = [raw_in]
        elif isinstance(raw_in, list):
            texts = [str(x) for x in raw_in]
        else:
            return web.json_response({"error": "input 必须为字符串或字符串数组"}, status=400)
        vecs = await engine.embed(texts)
        return web.json_response(
            {
                "object": "list",
                "model": str(body.get("model") or engine.embed_model_name),
                "data": [{"object": "embedding", "index": i, "embedding": v} for i, v in enumerate(vecs)],
            }
        )

    async def handle_rerank(request: web.Request) -> web.Response:
        body = await request.json()
        query = str(body.get("query") or "").strip()
        raw_docs = body.get("documents") or []
        if not query or not isinstance(raw_docs, list):
            return web.json_response({"error": "缺少 query 或 documents 参数"}, status=400)
        docs = [str(d.get("text") if isinstance(d, dict) else d) for d in raw_docs]
        top_n_raw = body.get("top_n")
        top_n = int(top_n_raw) if top_n_raw is not None else None
        results = await engine.rerank(query, docs, top_n=top_n)
        return web.json_response(
            {
                "model": str(body.get("model") or engine.rerank_model_name),
                "results": results,
            }
        )

    app.router.add_get("/health", handle_health)
    app.router.add_post("/v1/embeddings", handle_embeddings)
    app.router.add_post("/embeddings", handle_embeddings)
    app.router.add_post("/v1/rerank", handle_rerank)
    app.router.add_post("/rerank", handle_rerank)
    return app


def main() -> int:
    parser = argparse.ArgumentParser(description="Local ONNX Embedding & Reranker HTTP Service for Agy Chat Bot")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8620)
    parser.add_argument("--embed-model", default="BAAI/bge-small-zh-v1.5")
    parser.add_argument("--rerank-model", default="jinaai/jina-reranker-v2-base-multilingual")
    parser.add_argument("--cache-dir", default="")
    parser.add_argument("--cpu-only", action="store_true")
    parser.add_argument("--preload", action="store_true")
    parser.add_argument("--proxy", default="")
    args = parser.parse_args()

    if args.proxy:
        os.environ["HTTP_PROXY"] = args.proxy
        os.environ["HTTPS_PROXY"] = args.proxy
        os.environ["ALL_PROXY"] = args.proxy

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    engine = LocalRagEngine(
        embed_model=args.embed_model,
        rerank_model=args.rerank_model,
        cache_dir=args.cache_dir,
        prefer_gpu=not args.cpu_only,
    )

    async def _run() -> None:
        if args.preload:
            await engine.preload()
        app = build_rag_app(engine)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, args.host, args.port)
        await site.start()
        logger.info(
            "本地 RAG 推理服务已启动: http://%s:%d (embed=%s, rerank=%s, providers=%s)",
            args.host,
            args.port,
            engine.embed_model_name,
            engine.rerank_model_name,
            engine.providers,
        )
        stop_evt = asyncio.Event()
        await stop_evt.wait()

    asyncio.run(_run())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
