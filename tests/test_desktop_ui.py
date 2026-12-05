from __future__ import annotations

import logging
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from agy_chat_bot.desktop_ui import (
    AgyBotDesktopWindow,
    build_webui_url,
    format_platform_summary,
    format_uptime,
    matches_log_filter,
)
from agy_chat_bot.webui.log_buffer import LogRingBufferHandler


class DesktopUiHelpersTest(unittest.TestCase):
    def test_build_webui_url(self) -> None:
        self.assertEqual(build_webui_url("0.0.0.0", 6185), "http://127.0.0.1:6185")
        self.assertEqual(build_webui_url("::", 8618), "http://127.0.0.1:8618")
        self.assertEqual(build_webui_url("", 8618), "http://127.0.0.1:8618")
        self.assertEqual(build_webui_url("192.168.1.10", 9000), "http://192.168.1.10:9000")

    def test_format_uptime(self) -> None:
        self.assertEqual(format_uptime(0), "00:00:00")
        self.assertEqual(format_uptime(65), "00:01:05")
        self.assertEqual(format_uptime(3661), "01:01:01")
        self.assertEqual(format_uptime(90061), "1天 01:01:01")

    def test_format_platform_summary(self) -> None:
        self.assertEqual(format_platform_summary([]), ("暂无平台", 0, 0))
        txt, on, total = format_platform_summary(
            [
                {"id": "qq_napcat_1", "connected": True},
                {"id": "wx_ilink_1", "connected": False},
            ]
        )
        self.assertEqual((on, total), (1, 2))
        self.assertIn("● qq_napcat_1", txt)
        self.assertIn("○ wx_ilink_1", txt)

    def test_matches_log_filter(self) -> None:
        e_info = {
            "level": "INFO",
            "logger": "agy_chat_bot.runner.agy_stream",
            "message": "[工具] agy 调用工具: run_command",
            "formatted": "2026-11-29 16:00:00 [INFO] agy_stream: [工具] agy 调用工具: run_command",
            "tags": ["tool"],
        }
        e_err = {
            "level": "ERROR",
            "logger": "agy_chat_bot.adapters.weixin_ilink",
            "message": "微信 iLink 登录凭证已过期",
            "formatted": "2026-11-29 16:00:01 [ERROR] weixin_ilink: 微信 iLink 登录凭证已过期",
            "tags": [],
        }
        self.assertTrue(matches_log_filter(e_info, level="ALL", tag="all", keyword=""))
        self.assertTrue(matches_log_filter(e_info, level="INFO", tag="tool", keyword="run_command"))
        self.assertFalse(matches_log_filter(e_info, level="WARNING", tag="all", keyword=""))
        self.assertFalse(matches_log_filter(e_info, level="ALL", tag="mcp", keyword=""))
        self.assertTrue(matches_log_filter(e_err, level="WARNING", tag="all", keyword=""))
        self.assertTrue(matches_log_filter(e_err, level="ERROR", tag="all", keyword="ilink"))
        self.assertFalse(matches_log_filter(e_err, level="INFO", tag="all", keyword=""))

    def test_desktop_window_renders_logs_and_filters(self) -> None:
        handler = LogRingBufferHandler(max_entries=200)
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
        rec1 = logging.LogRecord("agy_chat_bot.app", logging.INFO, __file__, 1, "Web 管理端已启动: http://0.0.0.0:6185", (), None)
        rec2 = logging.LogRecord("agy_chat_bot.runner.agy_stream", logging.WARNING, __file__, 2, "[工具] 调用超时重试", (), None)
        handler.emit(rec1)
        handler.emit(rec2)

        dummy_app = SimpleNamespace(
            config=SimpleNamespace(
                webui=SimpleNamespace(host="0.0.0.0", port=6185),
                agy=SimpleNamespace(model="gemini-4-hydrogen-medium"),
            ),
            get_runtime_status=lambda: {
                "runner": {"model": "gemini-4-hydrogen-medium"},
                "platforms": [{"id": "qq_napcat_1", "connected": True}],
                "plugins_loaded": 1,
                "plugins_total": 2,
                "skills_enabled": 3,
                "mcp_enabled": 2,
            },
        )
        with tempfile.TemporaryDirectory() as td:
            try:
                win = AgyBotDesktopWindow(
                    app=dummy_app,
                    log_handler=handler,
                    webui_url="http://127.0.0.1:6185",
                    work_dir=Path(td),
                    log_file_path=Path(td) / "bot.log",
                )
            except Exception as exc:
                self.skipTest(f"Tkinter display unavailable in test environment: {exc}")
            try:
                win.root.withdraw()
                win.set_runtime_state("running")
                win._reload_all_logs()
                content = win._log_text.get("1.0", "end")
                self.assertIn("Web 管理端已启动", content)
                self.assertIn("调用超时重试", content)

                win._set_level_filter("WARNING")
                filtered = win._log_text.get("1.0", "end")
                self.assertNotIn("Web 管理端已启动", filtered)
                self.assertIn("调用超时重试", filtered)

                # Native OS window frame (no overrideredirect/SetWindowRgn) + live Day/Night toggle
                self.assertFalse(win._frameless)
                self.assertEqual(win._theme_mode, "light")
                win.toggle_theme()
                self.assertEqual(win._theme_mode, "dark")
                self.assertEqual(win._log_text.cget("bg"), "#15171d")
                win.toggle_theme()
                self.assertEqual(win._theme_mode, "light")
                self.assertEqual(win._log_text.cget("bg"), "#ffffff")
            finally:
                win._closing = True
                win.root.destroy()


if __name__ == "__main__":
    unittest.main()
