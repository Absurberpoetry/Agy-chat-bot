from __future__ import annotations

import argparse
import importlib
import json
import sys
from pathlib import Path
from typing import Any

# Support standalone script execution (`python mcp_memory_server.py --db ...`) regardless of package name (agy_chat_bot / agy_bot)
_THIS_DIR = Path(__file__).resolve().parent
_PARENT_DIR = _THIS_DIR.parent
if str(_PARENT_DIR) not in sys.path:
    sys.path.insert(0, str(_PARENT_DIR))

MemoryRAGStore = importlib.import_module(f"{_THIS_DIR.name}.memory_store").MemoryRAGStore  # noqa: E402


_TOOLS_SPEC: list[dict[str, Any]] = [
    {
        "name": "save_memory",
        "description": "写入一条长期记忆（用户画像/偏好/群聊常识/重要事件/约定）。若同一作用域已有高度相似记忆会自动更新去重。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "scope": {
                    "type": "string",
                    "enum": ["user", "group", "global"],
                    "description": "user=某位用户的个人偏好/画像；group=当前群聊或私聊会话记忆；global=跨群全局常识。",
                },
                "scope_id": {
                    "type": "string",
                    "description": "当 scope=user 时填用户 ID（如 QQ号/wxid）；scope=group 时填当前 session_key；scope=global 留空。",
                },
                "content": {
                    "type": "string",
                    "description": "简洁清晰的一句话记忆内容（不要存废话）。",
                },
                "category": {
                    "type": "string",
                    "enum": ["profile", "preference", "fact", "event", "rule"],
                    "description": "记忆分类：profile=画像，preference=偏好，fact=事实，event=事件，rule=约定/规则。",
                },
                "importance": {
                    "type": "integer",
                    "description": "重要度 1~5（默认 3，核心偏好/身份设 4~5）。",
                },
                "keywords": {
                    "type": "string",
                    "description": "可选：便于检索的关键词（空格分隔）。",
                },
            },
            "required": ["scope", "content"],
        },
    },
    {
        "name": "search_memories",
        "description": "按关键词/语义检索长期记忆库中的相关记忆。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "检索查询语句或关键词（留空则按重要度列出最近记忆）。",
                },
                "session_key": {
                    "type": "string",
                    "description": "可选：当前会话 session_key，用于优先匹配该群聊记忆。",
                },
                "user_id": {
                    "type": "string",
                    "description": "可选：当前发言用户 ID，用于匹配该用户的个人记忆。",
                },
                "limit": {
                    "type": "integer",
                    "description": "最多返回条数（1~20，默认 6）。",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "update_memory",
        "description": "修改或纠正一条已有长期记忆（通过 memory_id）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "memory_id": {"type": "string", "description": "要更新的记忆 ID（如 mem_xxxxxxxxxxxx）。"},
                "content": {"type": "string", "description": "更新后的完整记忆内容。"},
                "importance": {"type": "integer", "description": "可选：更新重要度 1~5。"},
            },
            "required": ["memory_id", "content"],
        },
    },
    {
        "name": "delete_memory",
        "description": "删除一条过时、错误或用户要求遗忘的长期记忆。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "memory_id": {"type": "string", "description": "要删除的记忆 ID（如 mem_xxxxxxxxxxxx）。"},
            },
            "required": ["memory_id"],
        },
    },
    {
        "name": "search_knowledge",
        "description": "检索本地 RAG 知识库文档切片（用于查阅项目文档、FAQ、自定义资料库）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "要查询的问题或关键词。"},
                "scope_id": {"type": "string", "description": "可选：当前会话 session_key（同时包含全局知识库）。"},
                "limit": {"type": "integer", "description": "最多返回片段数（1~10，默认 4）。"},
            },
            "required": ["query"],
        },
    },
]


def execute_memory_tool(db_path: Path, name: str, args: dict[str, Any]) -> str:
    store = MemoryRAGStore(db_path)
    if name == "save_memory":
        res = store.add_memory(
            content=str(args.get("content") or ""),
            scope=str(args.get("scope") or "group"),
            scope_id=str(args.get("scope_id") or ""),
            category=str(args.get("category") or "fact"),
            importance=int(args.get("importance") or 3),
            keywords=str(args.get("keywords") or ""),
            source="ai_tool",
        )
        return f"已保存长期记忆 id={res['id']} ({res['scope']}/{res['category']}): {res['content']}"

    if name == "search_memories":
        hits = store.search_memories(
            str(args.get("query") or ""),
            session_key=str(args.get("session_key") or ""),
            user_id=str(args.get("user_id") or ""),
            limit=max(1, min(20, int(args.get("limit") or 6))),
            min_score=0.04,
            touch_access=True,
        )
        if not hits:
            return "长期记忆库中未找到相关记录。"
        lines = [
            f"- [id={h['id']} | {h['scope']}:{h['scope_id'] or 'global'} | {h['category']} | 重要度={h['importance']} | 相关度={h['score']}] {h['content']}"
            for h in hits
        ]
        return f"命中 {len(hits)} 条长期记忆:\n" + "\n".join(lines)

    if name == "update_memory":
        mid = str(args.get("memory_id") or "").strip()
        imp_raw = args.get("importance")
        res = store.update_memory(
            mid,
            content=str(args.get("content") or ""),
            importance=int(imp_raw) if imp_raw is not None else None,
        )
        return f"已更新长期记忆 id={res['id']}: {res['content']}"

    if name == "delete_memory":
        mid = str(args.get("memory_id") or "").strip()
        ok = store.delete_memory(mid)
        return f"已删除长期记忆 id={mid}" if ok else f"未找到记忆 id={mid}"

    if name == "search_knowledge":
        hits = store.search_knowledge(
            str(args.get("query") or ""),
            scope_id=str(args.get("scope_id") or ""),
            limit=max(1, min(10, int(args.get("limit") or 4))),
            min_score=0.05,
        )
        if not hits:
            return "RAG 知识库中未检索到相关文档片段。"
        lines = [
            f"[{i}] 《{h['title']}》(chunk #{h['chunk_index']}, score={h['score']}):\n{h['content']}"
            for i, h in enumerate(hits, 1)
        ]
        return f"检索到 {len(hits)} 条知识库片段:\n\n" + "\n\n".join(lines)

    raise ValueError(f"未知记忆/RAG 工具: {name}")


def _write_jsonrpc(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> int:
    parser = argparse.ArgumentParser(description="Built-in Agy Chat Bot Long-Term Memory & RAG MCP server")
    parser.add_argument("--db", required=True, help="Path to memory_rag.db SQLite file")
    args = parser.parse_args()
    db_path = Path(args.db)

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            continue
        if not isinstance(req, dict):
            continue
        method = str(req.get("method") or "")
        req_id = req.get("id")
        if req_id is None:
            continue

        try:
            if method == "initialize":
                _write_jsonrpc(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "protocolVersion": "2024-11-05",
                            "capabilities": {"tools": {}},
                            "serverInfo": {"name": "agy-memory-rag", "version": "1.0.0"},
                        },
                    }
                )
            elif method == "tools/list":
                _write_jsonrpc({"jsonrpc": "2.0", "id": req_id, "result": {"tools": _TOOLS_SPEC}})
            elif method == "tools/call":
                params = req.get("params") if isinstance(req.get("params"), dict) else {}
                tool_name = str(params.get("name") or "")
                tool_args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
                text = execute_memory_tool(db_path, tool_name, tool_args)
                _write_jsonrpc(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"content": [{"type": "text", "text": text}], "isError": False},
                    }
                )
            elif method == "ping":
                _write_jsonrpc({"jsonrpc": "2.0", "id": req_id, "result": {}})
            else:
                _write_jsonrpc(
                    {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}
                )
        except Exception as exc:
            _write_jsonrpc(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": f"工具执行失败: {exc}"}], "isError": True},
                }
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
