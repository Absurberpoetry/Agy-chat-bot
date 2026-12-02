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


if __name__ == "__main__":
    unittest.main()
