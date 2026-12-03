from __future__ import annotations

import base64
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch

from agy_chat_bot.adapters.onebot_v11 import OneBotV11Adapter
from agy_chat_bot.config import PlatformConfig, TTSConfig, config_to_dict, load_config_from_dict
from agy_chat_bot.models import IncomingMessage
from agy_chat_bot.tts_service import (
    clean_text_for_tts,
    extract_voice_tags,
    should_auto_voice_reply,
    synthesize_speech,
    user_requested_voice,
)


class TTSServiceUnitTest(unittest.IsolatedAsyncioTestCase):
    def test_extract_voice_tags(self) -> None:
        raw = "文字说明\n<agy_voice>你好呀群友！</agy_voice>\n补充一句"
        rem, voices = extract_voice_tags(raw)
        self.assertEqual(voices, ["你好呀群友！"])
        self.assertEqual(rem, "文字说明\n\n补充一句")

    def test_clean_text_for_tts(self) -> None:
        s = "**男爵** `Baron` 参考 [Wiki](https://example.com) ```python\nprint(1)\n``` 很强！"
        cleaned = clean_text_for_tts(s)
        self.assertNotIn("https://", cleaned)
        self.assertNotIn("```", cleaned)
        self.assertIn("男爵", cleaned)
        self.assertIn("很强", cleaned)

    def test_should_auto_voice_reply_smart_mode(self) -> None:
        cfg = TTSConfig(enabled=True, trigger_mode="smart", max_chars=60, also_send_text=False)
        # Normal text query -> no voice
        utts, suppress = should_auto_voice_reply(
            cfg=cfg, trigger_text="今天天气怎么样", trigger_has_audio=False, reply_text="今天天气不错", explicit_voice_tags=[]
        )
        self.assertEqual(utts, [])
        self.assertFalse(suppress)

        # User explicitly asks for voice -> speak & suppress duplicate text
        self.assertTrue(user_requested_voice("用语音回复我一下"))
        self.assertTrue(user_requested_voice("宝宝来句语音"))
        self.assertTrue(user_requested_voice("发一句语音给我听"))
        self.assertTrue(user_requested_voice("听听你的声音"))
        utts2, suppress2 = should_auto_voice_reply(
            cfg=cfg, trigger_text="用语音回复我一下", trigger_has_audio=False, reply_text="没问题，这就用语音回你！", explicit_voice_tags=[]
        )
        self.assertEqual(utts2, ["没问题，这就用语音回你！"])
        self.assertTrue(suppress2)

        # Incoming audio -> auto reply with voice
        utts3, suppress3 = should_auto_voice_reply(
            cfg=cfg, trigger_text="", trigger_has_audio=True, reply_text="听到啦！", explicit_voice_tags=[]
        )
        self.assertEqual(utts3, ["听到啦！"])
        self.assertTrue(suppress3)

        # Explicit <agy_voice> tag -> always speak, keep remaining text
        utts4, suppress4 = should_auto_voice_reply(
            cfg=cfg, trigger_text="随便聊聊", trigger_has_audio=False, reply_text="附带文字", explicit_voice_tags=["语音内容"]
        )
        self.assertEqual(utts4, ["语音内容"])
        self.assertFalse(suppress4)

    def test_tts_config_roundtrip(self) -> None:
        raw = {
            "tts": {
                "enabled": True,
                "provider": "gpt_sovits",
                "api_base": "http://127.0.0.1:9880",
                "ref_audio_path": "C:/tts/ref.wav",
                "prompt_text": "你好呀",
                "trigger_mode": "smart",
                "max_chars": 150,
                "speed_factor": 1.1,
                "also_send_text": True,
            }
        }
        cfg = load_config_from_dict(raw, base_dir=Path("."))
        self.assertTrue(cfg.tts.enabled)
        self.assertEqual(cfg.tts.provider, "gpt_sovits")
        self.assertEqual(cfg.tts.ref_audio_path, "C:/tts/ref.wav")
        self.assertEqual(cfg.tts.max_chars, 150)
        d = config_to_dict(cfg)
        self.assertEqual(d["tts"]["prompt_text"], "你好呀")
        self.assertTrue(d["tts"]["also_send_text"])

    async def test_onebot_send_voice_record_segment(self) -> None:
        pcfg = PlatformConfig(id="qq_1", type="onebot_v11", ws_url="ws://127.0.0.1:3001")
        adapter = OneBotV11Adapter(pcfg)
        adapter.call_action = AsyncMock(return_value={"status": "ok", "retcode": 0, "data": {"message_id": 999}})  # type: ignore[method-assign]
        target = IncomingMessage(
            platform="onebot_v11",
            adapter_id="qq_1",
            scene="group",
            channel_id="123456",
            user_id="10001",
            sender_name="Tester",
            text="发语音",
            message_id="888",
            timestamp=1700000000.0,
            self_id="2607813928",
        )
        wav = b"RIFF....WAVEfmt "
        mid = await adapter.send_voice(target, wav, ext="wav")
        self.assertEqual(mid, "999")
        adapter.call_action.assert_awaited_once()
        action, params = adapter.call_action.call_args.args[:2]
        self.assertEqual(action, "send_group_msg")
        self.assertEqual(len(params["message"]), 1)
        self.assertEqual(params["message"][0]["type"], "record")
        expected_b64 = "base64://" + base64.b64encode(wav).decode("ascii")
        self.assertEqual(params["message"][0]["data"]["file"], expected_b64)

    async def test_synthesize_gpt_sovits_requires_ref_audio(self) -> None:
        cfg = TTSConfig(enabled=True, provider="gpt_sovits", ref_audio_path="")
        with self.assertRaises(ValueError):
            await synthesize_speech("测试一下", cfg)

    async def test_webui_tts_voices_list_and_traversal_guard(self) -> None:
        import json
        import tempfile
        from types import SimpleNamespace
        from aiohttp.test_utils import make_mocked_request
        from agy_chat_bot.webui.server import WebUIServer

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            vdir = data_dir / "tts" / "voices"
            vdir.mkdir(parents=True)
            (vdir / "v1.wav").write_bytes(b"RIFF0000WAVEfmt ")
            (vdir / "v2.wav").write_bytes(b"RIFF1111WAVEfmt ")
            (vdir / "voices.json").write_text(
                json.dumps(
                    {
                        "voices": [
                            {
                                "id": "an_1",
                                "name": "小猫版",
                                "file": "v1.wav",
                                "prompt_text": "你好呀",
                            }
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            fake_bot = SimpleNamespace(
                _data_dir=data_dir,
                config=SimpleNamespace(
                    webui=SimpleNamespace(host="127.0.0.1", port=6185, username="", password=""),
                ),
            )
            srv = WebUIServer(fake_bot, fake_bot.config.webui)  # type: ignore[arg-type]
            req = make_mocked_request("GET", "/api/tts/voices")
            resp = await srv._handle_list_tts_voices(req)
            body = json.loads(resp.text)
            self.assertTrue(body["ok"])
            self.assertEqual(len(body["data"]), 2)
            self.assertEqual(body["data"][0]["id"], "an_1")
            self.assertEqual(body["data"][0]["prompt_text"], "你好呀")
            self.assertEqual(body["data"][1]["file"], "v2.wav")

            bad_req = make_mocked_request("GET", "/api/tts/voices/..%2Fsecret.wav", match_info={"filename": "../secret.wav"})
            bad_resp = await srv._handle_get_tts_voice_file(bad_req)
            self.assertEqual(bad_resp.status, 400)

    def test_self_dev_skill_and_gemini_guidance(self) -> None:
        import tempfile
        from agy_chat_bot.extensions import parse_skill_md
        from agy_chat_bot.persona_store import PersonaStore

        repo_root = Path(__file__).resolve().parents[1]
        skill_md = repo_root / "skills" / "agy-bot-self-dev" / "SKILL.md"
        doc_md = repo_root / "docs" / "开发者与接口文档.md"
        self.assertTrue(skill_md.is_file())
        self.assertTrue(doc_md.is_file())
        name, desc, body = parse_skill_md(skill_md.read_text(encoding="utf-8"))
        self.assertEqual(name, "agy-bot-self-dev")
        self.assertIn("插件", desc)
        self.assertIn("开发者与接口文档.md", body)

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            store = PersonaStore(p / "personas.json", p / "workspace")
            rendered = store.render_gemini_md("", bot_name="安挽行", tts_enabled=True)
            self.assertIn("agy-bot-self-dev/SKILL.md", rendered)
            self.assertIn("开发者与接口文档.md", rendered)
            self.assertIn("emotion=", rendered)

    def test_voice_emotion_extraction_and_config_routing(self) -> None:
        import json
        import tempfile
        from agy_chat_bot.tts_service import extract_voice_utterances, resolve_emotion_tts_config

        raw = '先文字<agy_voice emotion="shy">唔……别夸我啦</agy_voice>\n<agy_voice emotion="委屈">对不起……</agy_voice>'
        rem, pairs = extract_voice_utterances(raw)
        self.assertEqual(rem, "先文字")
        self.assertEqual(pairs, [("唔……别夸我啦", "shy"), ("对不起……", "sad")])

        with tempfile.TemporaryDirectory() as tmp:
            vdir = Path(tmp)
            shy_wav = vdir / "anwanxing_emo_shy.wav"
            shy_wav.write_bytes(b"RIFF0000WAVEfmt ")
            (vdir / "voices.json").write_text(
                json.dumps(
                    {
                        "emotions": {
                            "shy": {
                                "file": "anwanxing_emo_shy.wav",
                                "prompt_text": "害羞原台词",
                                "speed_factor": 0.96,
                            }
                        }
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            base_cfg = TTSConfig(enabled=True, provider="gpt_sovits", ref_audio_path=str(vdir / "default.wav"), prompt_text="默认台词")
            shy_cfg = resolve_emotion_tts_config(base_cfg, "害羞", voices_dir=vdir)
            self.assertEqual(Path(shy_cfg.ref_audio_path).name, "anwanxing_emo_shy.wav")
            self.assertEqual(shy_cfg.prompt_text, "害羞原台词")
            self.assertAlmostEqual(shy_cfg.speed_factor, 0.96)
            # Unknown emotion falls back to base_cfg
            same_cfg = resolve_emotion_tts_config(base_cfg, "unknown", voices_dir=vdir)
            self.assertEqual(same_cfg.ref_audio_path, base_cfg.ref_audio_path)


if __name__ == "__main__":
    unittest.main()
