from __future__ import annotations

import asyncio
import json
import sys
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agy_chat_bot.adapters.onebot_v11 import OneBotV11Adapter
from agy_chat_bot.adapters.telegram import TelegramAdapter
from agy_chat_bot.adapters.weixin_ilink import WeixinILinkAdapter
from agy_chat_bot.app import format_context_prompt, format_delta_prompt
from agy_chat_bot.collector.context_store import GroupContextStore
from agy_chat_bot.config import PlatformConfig
from agy_chat_bot.forward_parser import (
    format_telegram_forward_prefix,
    parse_qq_json_card,
    parse_qq_xml_card,
    parse_wechat_record_xml,
    summarize_forward_blocks,
)
from agy_chat_bot.models import ContextSnapshot, IncomingMessage


class _FakeWS:
    def __init__(self, incoming: list[str], on_send: Any = None) -> None:
        self._queue: asyncio.Queue[str | None] = asyncio.Queue()
        for item in incoming:
            self._queue.put_nowait(item)
        self._on_send = on_send
        self.sent: list[dict[str, Any]] = []

    def push_frame(self, payload: dict[str, Any]) -> None:
        self._queue.put_nowait(json.dumps(payload, ensure_ascii=False))

    async def send(self, data: str) -> None:
        pkt = json.loads(data)
        self.sent.append(pkt)
        if self._on_send is not None:
            self._on_send(self, pkt)

    async def close(self) -> None:
        self._queue.put_nowait(None)

    async def __aenter__(self) -> "_FakeWS":
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None

    def __aiter__(self) -> "_FakeWS":
        return self

    async def __anext__(self) -> str:
        item = await self._queue.get()
        if item is None:
            raise StopAsyncIteration
        return item


class ForwardParserUnitTests(unittest.TestCase):
    def test_qq_json_multimsg_and_share_card(self) -> None:
        multimsg = {
            "app": "com.tencent.multimsg",
            "desc": "[聊天记录]",
            "prompt": "[聊天记录]",
            "meta": {
                "detail": {
                    "resid": "res_abc_123",
                    "source": "技术交流群的聊天记录",
                    "summary": "查看4条转发消息",
                    "news": [
                        {"text": "张三: 明天几点开会？"},
                        {"text": "李四: 下午三点，记得带方案"},
                    ],
                }
            },
        }
        parsed = parse_qq_json_card(json.dumps(multimsg, ensure_ascii=False))
        self.assertTrue(parsed.is_multimsg)
        self.assertEqual(parsed.resid, "res_abc_123")
        self.assertEqual(parsed.title, "技术交流群的聊天记录")
        self.assertIn("[合并转发聊天记录 开始]", parsed.rendered_text)
        self.assertIn("张三: 明天几点开会？", parsed.rendered_text)
        self.assertIn("查看4条转发消息", parsed.rendered_text)

        bili_card = {
            "app": "com.tencent.miniapp_01",
            "prompt": "[QQ小程序]哔哩哔哩",
            "meta": {
                "detail_1": {
                    "title": "哔哩哔哩",
                    "desc": "RAG 从入门到实战教程",
                    "qqdocurl": "https://b23.tv/demo123",
                }
            },
        }
        parsed_share = parse_qq_json_card(json.dumps(bili_card, ensure_ascii=False))
        self.assertFalse(parsed_share.is_multimsg)
        self.assertIn("哔哩哔哩", parsed_share.rendered_text)
        self.assertIn("RAG 从入门到实战教程", parsed_share.rendered_text)
        self.assertIn("https://b23.tv/demo123", parsed_share.rendered_text)

    def test_qq_xml_multimsg_and_xxe_guard(self) -> None:
        xml_str = (
            '<msg serviceID="35" action="viewMultiMsg" brief="[聊天记录]" m_resid="xml_res_99">'
            "<item><title>产品群的聊天记录</title><title>Alice: 新版本上线了</title><summary>查看2条转发消息</summary></item>"
            "</msg>"
        )
        parsed = parse_qq_xml_card(xml_str)
        self.assertTrue(parsed.is_multimsg)
        self.assertEqual(parsed.resid, "xml_res_99")
        self.assertIn("产品群的聊天记录", parsed.rendered_text)
        self.assertIn("Alice: 新版本上线了", parsed.rendered_text)

        # Reject DOCTYPE / ENTITY payloads safely
        xxe = '<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><msg>&xxe;</msg>'
        blocked = parse_qq_xml_card(xxe)
        self.assertFalse(blocked.is_multimsg)
        self.assertEqual(blocked.rendered_text, "[卡片消息]")

    def test_wechat_nested_record_xml(self) -> None:
        nested_wx_xml = """
        <msg>
          <appmsg>
            <type>19</type>
            <title>研发群的聊天记录</title>
            <recorditem><![CDATA[
              <recordinfo>
                <title>研发群的聊天记录</title>
                <datalist count="3">
                  <dataitem datatype="1">
                    <sourcename>王五</sourcename>
                    <sourcetime>2026-11-30 14:00:00</sourcetime>
                    <datadesc>先把端口切到 7890</datadesc>
                  </dataitem>
                  <dataitem datatype="8">
                    <sourcename>赵六</sourcename>
                    <sourcetime>2026-11-30 14:01:05</sourcetime>
                    <datatitle>部署清单.pdf</datatitle>
                    <datafmt>pdf</datafmt>
                  </dataitem>
                  <dataitem datatype="17">
                    <sourcename>王五</sourcename>
                    <sourcetime>2026-11-30 14:02:00</sourcetime>
                    <datatitle>子群聊天记录</datatitle>
                    <recordxml>
                      <recordinfo>
                        <title>子群聊天记录</title>
                        <datalist count="1">
                          <dataitem datatype="1">
                            <sourcename>内层群友</sourcename>
                            <sourcetime>2026-11-30 13:50:00</sourcetime>
                            <datadesc>确认测试全部通过</datadesc>
                          </dataitem>
                        </datalist>
                      </recordinfo>
                    </recordxml>
                  </dataitem>
                </datalist>
              </recordinfo>
            ]]></recorditem>
          </appmsg>
        </msg>
        """
        rendered = parse_wechat_record_xml(nested_wx_xml)
        self.assertIsNotNone(rendered)
        assert rendered is not None
        self.assertIn("[合并转发聊天记录 开始]", rendered)
        self.assertIn("来源: 研发群的聊天记录", rendered)
        self.assertIn("[2026-11-30 14:00:00] 王五: 先把端口切到 7890", rendered)
        self.assertIn("[文件: 部署清单.pdf]", rendered)
        self.assertIn("来源: 子群聊天记录", rendered)
        self.assertIn("内层群友: 确认测试全部通过", rendered)
        self.assertIn("[合并转发聊天记录 结束]", rendered)

        stats = summarize_forward_blocks([rendered])
        self.assertIsNotNone(stats)
        assert stats is not None
        self.assertEqual(stats["blocks"], 1)
        self.assertGreaterEqual(stats["speaker_count"], 3)

    def test_telegram_forward_origin_prefix(self) -> None:
        p1 = format_telegram_forward_prefix({
            "forward_origin": {
                "type": "chat",
                "date": 1764475200,
                "sender_chat": {"id": -1001, "title": "Python交流群"},
                "author_signature": "群主",
            }
        })
        self.assertIn("转发自 群聊:Python交流群 (群主)", p1)

        p2 = format_telegram_forward_prefix({
            "forward_from_chat": {"id": -1002, "title": "科技早报"},
            "forward_date": 1764475200,
        })
        self.assertIn("转发自 群聊/频道:科技早报", p2)


class ForwardAdapterIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_onebot_json_multimsg_expands_via_rpc_and_falls_back_cleanly(self) -> None:
        store = GroupContextStore()
        cfg = PlatformConfig(id="qq_1", type="onebot_v11", ws_url="ws://localhost:3001", self_id="999999")
        ws_holder: dict[str, _FakeWS] = {}

        def on_send(ws: _FakeWS, pkt: dict[str, Any]) -> None:
            if pkt.get("action") == "get_forward_msg":
                params = pkt.get("params", {})
                # Succeed only when res_id is used for res_ok
                if params.get("res_id") == "res_ok":
                    ws.push_frame({
                        "status": "ok",
                        "retcode": 0,
                        "echo": pkt["echo"],
                        "data": {
                            "content": [
                                {
                                    "sender": {"user_id": 1001, "card": "甲"},
                                    "time": 1700000000,
                                    "content": json.dumps([
                                        {"type": "text", "data": {"text": "这是JSON编码节点里的内容 "}},
                                        {"type": "image", "data": {"file": "card_img.png", "url": "https://example.invalid/card_img.png"}},
                                    ], ensure_ascii=False),
                                }
                            ]
                        },
                    })
                    return
            ws.push_frame({"status": "failed", "retcode": 100, "echo": pkt["echo"], "data": None})

        card_ok = json.dumps({
            "app": "com.tencent.multimsg",
            "prompt": "[聊天记录]",
            "meta": {"detail": {"resid": "res_ok", "source": "项目群的聊天记录", "summary": "查看1条转发消息"}},
        }, ensure_ascii=False)
        card_expired = json.dumps({
            "app": "com.tencent.multimsg",
            "prompt": "[聊天记录]",
            "meta": {
                "detail": {
                    "resid": "res_expired",
                    "source": "过期群的聊天记录",
                    "summary": "查看2条转发消息",
                    "news": [{"text": "乙: 预览第一条"}, {"text": "丙: 预览第二条"}],
                }
            },
        }, ensure_ascii=False)

        events = [
            json.dumps({
                "post_type": "message",
                "message_type": "group",
                "self_id": 999999,
                "group_id": 10001,
                "user_id": 22222,
                "message_id": "m_json_ok",
                "sender": {"card": "转发者"},
                "message": [{"type": "json", "data": {"data": card_ok}}],
            }),
            json.dumps({
                "post_type": "message",
                "message_type": "group",
                "self_id": 999999,
                "group_id": 10001,
                "user_id": 22222,
                "message_id": "m_json_fallback",
                "sender": {"card": "转发者"},
                "message": [{"type": "json", "data": {"data": card_expired}}],
            }),
        ]

        ws = _FakeWS(events, on_send=on_send)
        ws_holder["ws"] = ws
        adapter = OneBotV11Adapter(cfg, message_lookup=store.lookup_message, ws_connect=lambda url, **kw: ws_holder["ws"])

        received: list[IncomingMessage] = []
        done = asyncio.Event()

        async def on_msg(msg: IncomingMessage) -> None:
            received.append(msg)
            if len(received) == 2:
                done.set()

        task = asyncio.create_task(adapter.start(on_msg))
        await asyncio.wait_for(done.wait(), timeout=5.0)
        await adapter.stop()
        await asyncio.wait_for(task, timeout=2.0)

        m_ok, m_fb = received
        self.assertIn("来源: 项目群的聊天记录", m_ok.text)
        self.assertIn("甲(1001): 这是JSON编码节点里的内容 [图片]", m_ok.text)
        self.assertEqual(len(m_ok.attachments), 1)
        self.assertEqual(m_ok.attachments[0].file_id, "card_img.png")
        self.assertEqual(m_ok.attachments[0].source, "forward")

        self.assertIn("来源: 过期群的聊天记录 | 查看2条转发消息", m_fb.text)
        self.assertIn("乙: 预览第一条", m_fb.text)
        self.assertIn("丙: 预览第二条", m_fb.text)

    def test_weixin_ilink_forward_xml_structured_item_and_prompt_quote_without_msgid(self) -> None:
        cfg = PlatformConfig(id="wx_1", type="weixin_ilink", ws_url="https://ilinkai.weixin.qq.com")
        adapter = WeixinILinkAdapter(cfg)

        # 1) Structured chat_record_item with image + text
        raw_struct = {
            "message_type": 1,
            "from_user_id": "u_alice@im.wechat",
            "message_id": "wx_fwd_1",
            "context_token": "ctx_1",
            "item_list": [
                {
                    "type": 19,
                    "chat_record_item": {
                        "title": "产品讨论群的聊天记录",
                        "record_list": [
                            {"sender_name": "张三", "text": "本周五发布 v2.0"},
                            {
                                "sender_name": "李四",
                                "image_item": {"media": {"full_url": "https://cdn.example/img1", "aes_key": "00" * 16}},
                            },
                        ],
                    },
                }
            ],
        }
        msg = adapter._parse_inbound_message(raw_struct)
        self.assertIsNotNone(msg)
        assert msg is not None
        self.assertIn("[合并转发聊天记录 开始]", msg.text)
        self.assertIn("张三: 本周五发布 v2.0", msg.text)
        self.assertEqual(len(msg.attachments), 1)
        self.assertEqual(msg.attachments[0].source, "forward")

        # 2) Quoted forwarded XML without reply_to_msg_id must still render in format_context_prompt & format_delta_prompt
        raw_quote = {
            "message_type": 1,
            "from_user_id": "u_alice@im.wechat",
            "message_id": "wx_q_2",
            "context_token": "ctx_2",
            "item_list": [
                {
                    "type": 1,
                    "text_item": {"text": "帮我总结一下这条转发的群记录"},
                    "ref_msg": {
                        "message_item": {
                            "text_item": {
                                "text": (
                                    "<msg><appmsg><type>19</type><title>运维群的聊天记录</title>"
                                    "<recorditem><![CDATA[<recordinfo><title>运维群的聊天记录</title>"
                                    "<datalist><dataitem datatype=\"1\"><sourcename>老王</sourcename>"
                                    "<datadesc>服务器代理已切到 Clash Verge 7890</datadesc></dataitem></datalist>"
                                    "</recordinfo>]]></recorditem></appmsg></msg>"
                                )
                            }
                        }
                    },
                }
            ],
        }
        q_msg = adapter._parse_inbound_message(raw_quote)
        self.assertIsNotNone(q_msg)
        assert q_msg is not None
        self.assertIsNone(q_msg.reply_to_msg_id)
        self.assertIsNotNone(q_msg.reply_to_text)
        assert q_msg.reply_to_text is not None
        self.assertIn("老王: 服务器代理已切到 Clash Verge 7890", q_msg.reply_to_text)

        snap = ContextSnapshot(
            session_key=q_msg.session_key,
            adapter_id=q_msg.adapter_id,
            platform=q_msg.platform,
            scene=q_msg.scene,
            channel_id=q_msg.channel_id,
            trigger_message=q_msg,
            messages=[q_msg],
            tracked_user_ids={q_msg.user_id},
            extra_messages_collected=0,
            primary_trigger="private",
            matched_triggers=["private"],
            trigger_reason="private",
            settled_at=q_msg.timestamp,
        )
        prompt = format_context_prompt(snap, "小助手")
        self.assertIn("老王: 服务器代理已切到 Clash Verge 7890", prompt)
        self.assertNotIn("[转发聊天记录解析提示]", prompt)

        delta_prompt = format_delta_prompt(snap, [q_msg], "小助手")
        self.assertIn("老王: 服务器代理已切到 Clash Verge 7890", delta_prompt)
        self.assertNotIn("[转发聊天记录解析提示]", delta_prompt)

    async def test_deferred_forward_auto_parses_only_on_ai_trigger_with_max_limit(self) -> None:
        from agy_chat_bot.config import config_to_dict, load_config_from_dict
        from agy_chat_bot.forward_parser import has_pending_forward

        # 1) Verify config roundtrip for forward parsing settings
        cfg_obj = load_config_from_dict({
            "collector": {
                "forward_parse_enabled": True,
                "forward_parse_on_trigger": True,
                "forward_max_messages": 5,
                "forward_max_depth": 3,
            }
        }, base_dir=Path("."))
        self.assertTrue(cfg_obj.collector.forward_parse_enabled)
        self.assertTrue(cfg_obj.collector.forward_parse_on_trigger)
        self.assertEqual(cfg_obj.collector.forward_max_messages, 5)
        self.assertEqual(cfg_obj.collector.forward_max_depth, 3)
        dumped = config_to_dict(cfg_obj)
        self.assertEqual(dumped["collector"]["forward_max_messages"], 5)
        self.assertEqual(dumped["collector"]["forward_max_depth"], 3)

        # 2) Verify deferred mode does NOT call get_forward_msg on arrival, and auto-expands up to max_nodes on trigger!
        store = GroupContextStore()
        pcfg = PlatformConfig(id="qq_1", type="onebot_v11", ws_url="ws://localhost:3001", self_id="999999")
        ws_holder: dict[str, _FakeWS] = {}
        rpc_calls: list[str] = []

        twenty_nodes = [
            {
                "type": "node",
                "data": {
                    "uin": str(1000 + i),
                    "name": f"群友{i}",
                    "content": [{"type": "text", "data": {"text": f"转发第{i}条"}}],
                },
            }
            for i in range(1, 21)
        ]

        def on_send(ws: _FakeWS, pkt: dict[str, Any]) -> None:
            action = str(pkt.get("action") or "")
            rpc_calls.append(action)
            if action == "get_forward_msg":
                ws.push_frame({
                    "status": "ok",
                    "retcode": 0,
                    "echo": pkt["echo"],
                    "data": {"messages": twenty_nodes},
                })
                return
            ws.push_frame({"status": "failed", "retcode": 100, "echo": pkt["echo"], "data": None})

        events = [
            json.dumps({
                "post_type": "message",
                "message_type": "group",
                "self_id": 999999,
                "group_id": 10001,
                "user_id": 22222,
                "message_id": "m_fwd_defer",
                "sender": {"card": "转发者"},
                "message": [{"type": "forward", "data": {"id": "fwd_20"}}],
            }),
        ]

        ws = _FakeWS(events, on_send=on_send)
        ws_holder["ws"] = ws
        adapter = OneBotV11Adapter(pcfg, message_lookup=store.lookup_message, ws_connect=lambda url, **kw: ws_holder["ws"])
        adapter.configure_forward_parsing(enabled=True, defer_on_trigger=True, max_nodes=5, max_depth=3)

        received: list[IncomingMessage] = []
        got_one = asyncio.Event()

        async def on_msg(msg: IncomingMessage) -> None:
            store.add_message(msg)
            received.append(msg)
            got_one.set()

        task = asyncio.create_task(adapter.start(on_msg))
        await asyncio.wait_for(got_one.wait(), timeout=5.0)

        # Background arrival must NOT have invoked get_forward_msg yet!
        self.assertNotIn("get_forward_msg", rpc_calls)
        self.assertTrue(has_pending_forward(received[0].text))

        # Now simulate AI trigger resolving new message forwards with max_nodes=5
        changed = await adapter.resolve_message_forwards(received[0], max_nodes=5, max_depth=3)
        self.assertTrue(changed)
        self.assertIn("get_forward_msg", rpc_calls)
        self.assertIn("转发第1条", received[0].text)
        self.assertIn("转发第5条", received[0].text)
        self.assertNotIn("转发第6条", received[0].text)
        self.assertIn("超过 5 条上限", received[0].text)

        await adapter.stop()
        await asyncio.wait_for(task, timeout=2.0)

    def test_weixin_forward_respects_max_nodes_limit(self) -> None:
        cfg = PlatformConfig(id="wx_1", type="weixin_ilink", ws_url="https://ilinkai.weixin.qq.com")
        adapter = WeixinILinkAdapter(cfg)
        adapter.configure_forward_parsing(enabled=True, max_nodes=3, max_depth=2)
        raw_struct = {
            "message_type": 1,
            "from_user_id": "u_bob@im.wechat",
            "message_id": "wx_cap_1",
            "context_token": "ctx_cap",
            "item_list": [
                {
                    "type": 19,
                    "chat_record_item": {
                        "title": "大群记录",
                        "record_list": [{"sender_name": f"人{i}", "text": f"消息{i}"} for i in range(1, 11)],
                    },
                }
            ],
        }
        msg = adapter._parse_inbound_message(raw_struct)
        self.assertIsNotNone(msg)
        assert msg is not None
        self.assertIn("消息1", msg.text)
        self.assertIn("消息3", msg.text)
        self.assertNotIn("消息4", msg.text)
        self.assertIn("超过 3 条上限", msg.text)

    def test_telegram_adapter_preserves_forward_origin(self) -> None:
        cfg = PlatformConfig(id="tg_1", type="telegram", ws_url="https://api.telegram.org", access_token="123:abc", self_id="123")
        adapter = TelegramAdapter(cfg)
        parsed = adapter.parse_message({
            "message_id": 88,
            "date": 1764475300,
            "chat": {"id": -10088, "type": "supergroup"},
            "from": {"id": 555, "first_name": "小明"},
            "text": "大家快看这条群公告",
            "forward_origin": {
                "type": "chat",
                "date": 1764475200,
                "sender_chat": {"id": -10099, "title": "公告大群"},
            },
        })
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertIn("[转发自 群聊:公告大群", parsed.text)
        self.assertIn("大家快看这条群公告", parsed.text)


if __name__ == "__main__":
    unittest.main()
