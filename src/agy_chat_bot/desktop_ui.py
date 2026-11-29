from __future__ import annotations

import asyncio
import contextlib
import ctypes
import logging
import os
import subprocess
import sys
import threading
import time
import webbrowser
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .webui.log_buffer import LogRingBufferHandler

logger = logging.getLogger(__name__)


def build_webui_url(host: str, port: int) -> str:
    """Build a browser-openable WebUI URL (maps wildcard bind hosts to 127.0.0.1)."""
    clean_host = (host or "").strip()
    if not clean_host or clean_host in ("0.0.0.0", "::", "[::]", "*"):
        clean_host = "127.0.0.1"
    elif ":" in clean_host and not clean_host.startswith("["):
        clean_host = f"[{clean_host}]"
    safe_port = int(port or 8618)
    return f"http://{clean_host}:{safe_port}"


def format_uptime(seconds: float) -> str:
    """Format elapsed uptime seconds into compact human-readable duration."""
    total = max(0, int(seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days > 0:
        return f"{days}天 {hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def format_platform_summary(platforms: list[dict[str, Any]]) -> tuple[str, int, int]:
    """Summarize active platform adapters into (display_text, connected_count, total_count)."""
    if not platforms:
        return "暂无平台", 0, 0
    parts: list[str] = []
    online = 0
    for item in platforms:
        if not isinstance(item, dict):
            continue
        pid = str(item.get("id") or item.get("platform") or "client").strip()
        connected = bool(item.get("connected"))
        if connected:
            online += 1
        dot = "●" if connected else "○"
        parts.append(f"{dot} {pid}")
    return "   ".join(parts), online, len(parts)


def matches_log_filter(
    entry: dict[str, Any],
    *,
    level: str = "",
    tag: str = "",
    keyword: str = "",
) -> bool:
    """Check whether a log entry satisfies the active desktop UI level/tag/keyword filters."""
    lvl_filter = (level or "").strip().upper()
    if lvl_filter and lvl_filter != "ALL":
        entry_lvl = str(entry.get("level") or "").upper()
        if lvl_filter == "WARNING":
            if entry_lvl not in ("WARNING", "WARN", "ERROR", "CRITICAL"):
                return False
        elif lvl_filter == "ERROR":
            if entry_lvl not in ("ERROR", "CRITICAL"):
                return False
        elif entry_lvl != lvl_filter:
            return False

    tag_filter = (tag or "").strip().lower()
    if tag_filter and tag_filter != "all":
        entry_tags = [str(t).lower() for t in (entry.get("tags") or [])]
        if tag_filter not in entry_tags:
            return False

    kw = (keyword or "").strip().lower()
    if kw:
        hay = (
            f"{entry.get('formatted') or ''} "
            f"{entry.get('message') or ''} "
            f"{entry.get('logger') or ''}"
        ).lower()
        if kw not in hay:
            return False

    return True


def enable_windows_dark_titlebar(hwnd: int) -> bool:
    """Apply Windows 10/11 immersive dark title bar attribute to a native HWND."""
    if os.name != "nt" or not hwnd:
        return False
    try:
        dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
        value = ctypes.c_int(1)
        # 20 = DWMWA_USE_IMMERSIVE_DARK_MODE (Win10 2004+/Win11), 19 = older Win10
        for attr in (20, 19):
            res = dwmapi.DwmSetWindowAttribute(
                ctypes.c_void_p(hwnd),
                ctypes.c_uint(attr),
                ctypes.byref(value),
                ctypes.sizeof(value),
            )
            if res == 0:
                return True
    except Exception:
        pass
    return False


def _enable_windows_dpi_awareness() -> None:
    if os.name != "nt":
        return
    with contextlib.suppress(Exception):
        ctypes.windll.shcore.SetProcessDpiAwareness(1)


def _open_path_in_os(target: Path) -> None:
    try:
        resolved = target.resolve()
        if os.name == "nt":
            os.startfile(str(resolved))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(resolved)])
        else:
            subprocess.Popen(["xdg-open", str(resolved)])
    except Exception as exc:
        logger.warning("打开目录失败: %s", exc)


# Palette aligned with Agy Chat Bot WebUI dark obsidian theme
_C = {
    "bg": "#09090b",
    "surface": "#111114",
    "card": "#18181b",
    "card_hover": "#222227",
    "border": "#27272a",
    "text": "#f4f4f5",
    "text_2": "#d4d4d8",
    "muted": "#a1a1aa",
    "dim": "#71717a",
    "primary": "#2563eb",
    "primary_hover": "#3b82f6",
    "ok": "#22c55e",
    "ok_bg": "#11261a",
    "warn": "#f59e0b",
    "warn_bg": "#2a1f0b",
    "err": "#f87171",
    "err_bg": "#2b1215",
    "tag_tool": "#38bdf8",
    "tag_mcp": "#c084fc",
    "tag_sub": "#fbbf24",
    "tag_plug": "#34d399",
}


class AgyBotDesktopWindow:
    """Native Tkinter dark-mode control window for Agy Chat Bot (WebUI shortcut + live logs)."""

    MAX_VISIBLE_LINES = 2000

    def __init__(
        self,
        *,
        app: Any,
        log_handler: LogRingBufferHandler,
        webui_url: str,
        work_dir: Path,
        log_file_path: Path | None = None,
        on_request_stop: Callable[[], None] | None = None,
    ) -> None:
        import tkinter as tk
        from tkinter import messagebox, ttk

        self._tk = tk
        self._ttk = ttk
        self._messagebox = messagebox
        self._app = app
        self._log_handler = log_handler
        self._webui_url = webui_url
        self._work_dir = work_dir
        self._log_file_path = log_file_path
        self._on_request_stop = on_request_stop

        self._started_at = time.time()
        self._pid = os.getpid()
        self._last_seq = 0
        self._visible_lines = 0
        self._paused = False
        self._auto_scroll = True
        self._closing = False
        self._runtime_state = "starting"  # starting | running | stopped | error
        self._runtime_error = ""
        self._level_filter = "ALL"
        self._tag_filter = "all"
        self._search_var_text = ""

        _enable_windows_dpi_awareness()
        self.root = tk.Tk()
        self.root.title(f"Agy Chat Bot 控制台  ·  PID {self._pid}")
        self.root.geometry("1040x680")
        self.root.minsize(780, 480)
        self.root.configure(bg=_C["bg"])
        self.root.protocol("WM_DELETE_WINDOW", self._handle_close_request)

        self._icon_img = self._build_window_icon()
        if self._icon_img is not None:
            with contextlib.suppress(Exception):
                self.root.iconphoto(True, self._icon_img)

        self._setup_styles()
        self._build_ui()

        # Apply native Windows dark titlebar once window handle exists
        self.root.update_idletasks()
        with contextlib.suppress(Exception):
            hwnd = ctypes.windll.user32.GetParent(self.root.winfo_id()) if os.name == "nt" else 0
            if not enable_windows_dark_titlebar(hwnd):
                enable_windows_dark_titlebar(self.root.winfo_id())

        # Start UI timers
        self._schedule_log_poll()
        self._schedule_status_poll()

    def _build_window_icon(self) -> Any:
        """Draw a crisp 32x32 Agy 'A' emblem using stdlib PhotoImage (no Pillow required)."""
        tk = self._tk
        try:
            size = 32
            img = tk.PhotoImage(width=size, height=size)
            img.put(_C["bg"], to=(0, 0, size, size))
            # Subtle rounded border frame
            for x in range(2, size - 2):
                img.put(_C["border"], (x, 2))
                img.put(_C["border"], (x, size - 3))
            for y in range(2, size - 2):
                img.put(_C["border"], (2, y))
                img.put(_C["border"], (size - 3, y))
            # Stylized Agy 'A' arch
            cx = 15.5
            for y in range(6, 26):
                t = (y - 6) / 19.0
                outer_half = 1.6 + 8.6 * (t ** 1.15)
                inner_half = max(0.0, (t - 0.42) * 10.5) if t > 0.42 else -1.0
                for x in range(5, 27):
                    dx = abs(x - cx)
                    if dx <= outer_half and (inner_half < 0 or dx >= inner_half):
                        color = "#ffffff" if t < 0.45 else "#e4e4e7"
                        img.put(color, (x, y))
            return img
        except Exception:
            return None

    def _setup_styles(self) -> None:
        ttk = self._ttk
        style = ttk.Style(self.root)
        with contextlib.suppress(Exception):
            style.theme_use("clam")
        style.configure(
            "Dark.Vertical.TScrollbar",
            background=_C["card"],
            troughcolor=_C["bg"],
            bordercolor=_C["bg"],
            arrowcolor=_C["muted"],
            relief="flat",
        )
        style.map(
            "Dark.Vertical.TScrollbar",
            background=[("active", "#3f3f46"), ("pressed", "#52525b")],
        )

    def _make_btn(
        self,
        parent: Any,
        text: str,
        command: Callable[[], None],
        *,
        bg: str = _C["card"],
        hover_bg: str = _C["card_hover"],
        fg: str = _C["text"],
        font: tuple[Any, ...] = ("Microsoft YaHei UI", 9),
        padx: int = 12,
        pady: int = 5,
    ) -> Any:
        tk = self._tk
        btn = tk.Button(
            parent,
            text=text,
            command=command,
            bg=bg,
            fg=fg,
            activebackground=hover_bg,
            activeforeground=fg,
            relief="flat",
            bd=0,
            highlightthickness=1,
            highlightbackground=_C["border"],
            highlightcolor=_C["border"],
            cursor="hand2",
            font=font,
            padx=padx,
            pady=pady,
        )
        btn.bind("<Enter>", lambda _e: btn.configure(bg=hover_bg))
        btn.bind("<Leave>", lambda _e: btn.configure(bg=bg))
        return btn

    def _build_ui(self) -> None:
        tk = self._tk
        ttk = self._ttk

        # ===== 1. Header Bar =====
        header = tk.Frame(self.root, bg=_C["surface"], padx=16, pady=12)
        header.pack(fill="x")
        tk.Frame(self.root, bg=_C["border"], height=1).pack(fill="x")

        left_hdr = tk.Frame(header, bg=_C["surface"])
        left_hdr.pack(side="left", fill="y")

        logo_cv = tk.Canvas(left_hdr, width=32, height=32, bg=_C["surface"], highlightthickness=0)
        logo_cv.pack(side="left", padx=(0, 10))
        logo_cv.create_rectangle(2, 2, 30, 30, fill=_C["card"], outline=_C["border"], width=1)
        logo_cv.create_polygon(16, 6, 25, 25, 20, 25, 16, 17, 12, 25, 7, 25, fill="#f4f4f5", smooth=False)

        title_col = tk.Frame(left_hdr, bg=_C["surface"])
        title_col.pack(side="left")

        title_row = tk.Frame(title_col, bg=_C["surface"])
        title_row.pack(anchor="w")
        tk.Label(
            title_row,
            text="Agy Chat Bot",
            bg=_C["surface"],
            fg=_C["text"],
            font=("Microsoft YaHei UI", 12, "bold"),
        ).pack(side="left")

        self._status_pill = tk.Label(
            title_row,
            text="● 启动中",
            bg=_C["warn_bg"],
            fg=_C["warn"],
            font=("Microsoft YaHei UI", 8, "bold"),
            padx=8,
            pady=2,
        )
        self._status_pill.pack(side="left", padx=(10, 0))

        self._sub_meta = tk.Label(
            title_col,
            text=f"PID {self._pid}  ·  运行 00:00:00",
            bg=_C["surface"],
            fg=_C["muted"],
            font=("Consolas", 9),
        )
        self._sub_meta.pack(anchor="w", pady=(2, 0))

        # Header Right Actions
        right_hdr = tk.Frame(header, bg=_C["surface"])
        right_hdr.pack(side="right", fill="y")

        self._btn_open_webui = self._make_btn(
            right_hdr,
            "进入 WebUI ↗",
            self._open_webui,
            bg=_C["primary"],
            hover_bg=_C["primary_hover"],
            fg="#ffffff",
            font=("Microsoft YaHei UI", 9, "bold"),
            padx=14,
            pady=6,
        )
        self._btn_open_webui.pack(side="left", padx=(0, 8))

        self._btn_copy_url = self._make_btn(right_hdr, "复制地址", self._copy_webui_url)
        self._btn_copy_url.pack(side="left", padx=(0, 8))

        self._btn_open_dir = self._make_btn(right_hdr, "日志目录", self._open_log_dir)
        self._btn_open_dir.pack(side="left", padx=(0, 8))

        self._btn_stop = self._make_btn(
            right_hdr,
            "停止并退出",
            self._handle_close_request,
            bg=_C["err_bg"],
            hover_bg="#3f171c",
            fg=_C["err"],
        )
        self._btn_stop.pack(side="left")

        # ===== 2. Live Runtime Status Strip =====
        strip = tk.Frame(self.root, bg=_C["bg"], padx=16, pady=8)
        strip.pack(fill="x")

        # WebUI URL chip (clickable)
        url_box = tk.Frame(strip, bg=_C["card"], padx=10, pady=5, highlightbackground=_C["border"], highlightthickness=1)
        url_box.pack(side="left", padx=(0, 8))
        tk.Label(url_box, text="WebUI", bg=_C["card"], fg=_C["dim"], font=("Microsoft YaHei UI", 8)).pack(side="left", padx=(0, 6))
        self._lbl_url = tk.Label(
            url_box,
            text=self._webui_url,
            bg=_C["card"],
            fg=_C["primary_hover"],
            font=("Consolas", 9, "underline"),
            cursor="hand2",
        )
        self._lbl_url.pack(side="left")
        self._lbl_url.bind("<Button-1>", lambda _e: self._open_webui())

        # Model chip
        model_box = tk.Frame(strip, bg=_C["card"], padx=10, pady=5, highlightbackground=_C["border"], highlightthickness=1)
        model_box.pack(side="left", padx=(0, 8))
        tk.Label(model_box, text="模型", bg=_C["card"], fg=_C["dim"], font=("Microsoft YaHei UI", 8)).pack(side="left", padx=(0, 6))
        self._lbl_model = tk.Label(model_box, text="-", bg=_C["card"], fg=_C["text_2"], font=("Consolas", 9))
        self._lbl_model.pack(side="left")

        # Platforms chip
        plat_box = tk.Frame(strip, bg=_C["card"], padx=10, pady=5, highlightbackground=_C["border"], highlightthickness=1)
        plat_box.pack(side="left", fill="x", expand=True)
        tk.Label(plat_box, text="平台", bg=_C["card"], fg=_C["dim"], font=("Microsoft YaHei UI", 8)).pack(side="left", padx=(0, 6))
        self._lbl_platforms = tk.Label(
            plat_box,
            text="等待连接...",
            bg=_C["card"],
            fg=_C["text_2"],
            font=("Microsoft YaHei UI", 9),
            anchor="w",
        )
        self._lbl_platforms.pack(side="left", fill="x", expand=True)

        self._lbl_ext = tk.Label(
            plat_box,
            text="",
            bg=_C["card"],
            fg=_C["muted"],
            font=("Microsoft YaHei UI", 8),
        )
        self._lbl_ext.pack(side="right", padx=(8, 0))

        # ===== 3. Log Filter Toolbar =====
        toolbar = tk.Frame(self.root, bg=_C["surface"], padx=16, pady=7)
        toolbar.pack(fill="x")
        tk.Frame(self.root, bg=_C["border"], height=1).pack(fill="x")

        # Level filter buttons
        self._level_btns: dict[str, Any] = {}
        lvl_grp = tk.Frame(toolbar, bg=_C["surface"])
        lvl_grp.pack(side="left")
        for key, label in (("ALL", "全部"), ("INFO", "INFO"), ("WARNING", "WARN"), ("ERROR", "ERROR")):
            b = tk.Button(
                lvl_grp,
                text=label,
                command=lambda k=key: self._set_level_filter(k),
                relief="flat",
                bd=0,
                cursor="hand2",
                font=("Consolas", 8, "bold"),
                padx=8,
                pady=3,
            )
            b.pack(side="left", padx=(0, 4))
            self._level_btns[key] = b

        # Tag filter buttons
        tk.Frame(toolbar, bg=_C["border"], width=1, height=18).pack(side="left", padx=8)
        self._tag_btns: dict[str, Any] = {}
        tag_grp = tk.Frame(toolbar, bg=_C["surface"])
        tag_grp.pack(side="left")
        for key, label in (("all", "全部标签"), ("tool", "工具"), ("mcp", "MCP"), ("subagent", "子代理"), ("plugin", "插件")):
            b = tk.Button(
                tag_grp,
                text=label,
                command=lambda k=key: self._set_tag_filter(k),
                relief="flat",
                bd=0,
                cursor="hand2",
                font=("Microsoft YaHei UI", 8),
                padx=7,
                pady=3,
            )
            b.pack(side="left", padx=(0, 4))
            self._tag_btns[key] = b

        # Right side of toolbar: search + scroll + pause + clear
        right_tb = tk.Frame(toolbar, bg=_C["surface"])
        right_tb.pack(side="right")

        self._search_var = tk.StringVar(value="")
        self._search_var.trace_add("write", lambda *_: self._on_search_changed())
        search_entry = tk.Entry(
            right_tb,
            textvariable=self._search_var,
            bg=_C["card"],
            fg=_C["text"],
            insertbackground=_C["text"],
            relief="flat",
            highlightthickness=1,
            highlightbackground=_C["border"],
            highlightcolor=_C["primary_hover"],
            font=("Microsoft YaHei UI", 9),
            width=18,
        )
        search_entry.pack(side="left", padx=(0, 8), ipady=2)

        self._btn_autoscroll = self._make_btn(
            right_tb,
            "自动滚底: 开",
            self._toggle_autoscroll,
            padx=8,
            pady=3,
            font=("Microsoft YaHei UI", 8),
        )
        self._btn_autoscroll.pack(side="left", padx=(0, 6))

        self._btn_pause = self._make_btn(
            right_tb,
            "暂停",
            self._toggle_pause,
            padx=8,
            pady=3,
            font=("Microsoft YaHei UI", 8),
        )
        self._btn_pause.pack(side="left", padx=(0, 6))

        self._make_btn(
            right_tb,
            "清空显示",
            self._clear_log_view,
            padx=8,
            pady=3,
            font=("Microsoft YaHei UI", 8),
        ).pack(side="left")

        self._refresh_filter_buttons()

        # ===== 4. Real-Time Colored Log Viewer =====
        log_wrap = tk.Frame(self.root, bg=_C["bg"], padx=14, pady=10)
        log_wrap.pack(fill="both", expand=True)

        text_frame = tk.Frame(log_wrap, bg=_C["surface"], highlightbackground=_C["border"], highlightthickness=1)
        text_frame.pack(fill="both", expand=True)

        self._log_text = tk.Text(
            text_frame,
            bg=_C["surface"],
            fg=_C["text_2"],
            insertbackground=_C["text"],
            selectbackground="#1d4ed8",
            selectforeground="#ffffff",
            relief="flat",
            bd=0,
            wrap="word",
            font=("Consolas", 9),
            padx=10,
            pady=8,
            state="disabled",
            undo=False,
        )
        scrollbar = ttk.Scrollbar(text_frame, orient="vertical", command=self._log_text.yview, style="Dark.Vertical.TScrollbar")
        self._log_text.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self._log_text.pack(side="left", fill="both", expand=True)

        # Syntax highlight tags for log lines
        self._log_text.tag_configure("ts", foreground=_C["dim"])
        self._log_text.tag_configure("lvl_info", foreground=_C["ok"])
        self._log_text.tag_configure("lvl_warn", foreground=_C["warn"])
        self._log_text.tag_configure("lvl_err", foreground=_C["err"])
        self._log_text.tag_configure("logger", foreground=_C["muted"])
        self._log_text.tag_configure("msg_info", foreground=_C["text_2"])
        self._log_text.tag_configure("msg_warn", foreground="#fde68a")
        self._log_text.tag_configure("msg_err", foreground="#fecaca")
        self._log_text.tag_configure("tag_tool", foreground=_C["tag_tool"])
        self._log_text.tag_configure("tag_mcp", foreground=_C["tag_mcp"])
        self._log_text.tag_configure("tag_sub", foreground=_C["tag_sub"])
        self._log_text.tag_configure("tag_plug", foreground=_C["tag_plug"])

        # Right-click copy menu
        ctx_menu = tk.Menu(self.root, tearoff=0, bg=_C["card"], fg=_C["text"], activebackground=_C["primary"])
        ctx_menu.add_command(label="复制选中内容", command=self._copy_selected_log)
        ctx_menu.add_command(label="清空显示（不影响日志文件）", command=self._clear_log_view)
        self._log_text.bind("<Button-3>", lambda e: ctx_menu.tk_popup(e.x_root, e.y_root))

        # ===== 5. Footer Status Bar =====
        footer = tk.Frame(self.root, bg=_C["surface"], padx=16, pady=5)
        footer.pack(fill="x", side="bottom")
        tk.Frame(self.root, bg=_C["border"], height=1).pack(fill="x", side="bottom")

        log_hint = str(self._log_file_path) if self._log_file_path else str(self._work_dir / "bot.log")
        self._lbl_footer_left = tk.Label(
            footer,
            text=f"日志文件: {log_hint}",
            bg=_C["surface"],
            fg=_C["dim"],
            font=("Consolas", 8),
        )
        self._lbl_footer_left.pack(side="left")

        self._lbl_footer_right = tk.Label(
            footer,
            text="提示：最小化可放后台运行，直接关闭窗口将停止机器人",
            bg=_C["surface"],
            fg=_C["dim"],
            font=("Microsoft YaHei UI", 8),
        )
        self._lbl_footer_right.pack(side="right")

    def set_runtime_state(self, state: str, error_msg: str = "") -> None:
        """Thread-safe runtime state update from the background bot thread."""
        self._runtime_state = state
        self._runtime_error = error_msg

    def _open_webui(self) -> None:
        try:
            webbrowser.open(self._webui_url)
        except Exception as exc:
            logger.warning("打开浏览器失败: %s", exc)

    def _copy_webui_url(self) -> None:
        with contextlib.suppress(Exception):
            self.root.clipboard_clear()
            self.root.clipboard_append(self._webui_url)
            self._btn_copy_url.configure(text="已复制 ✓")
            self.root.after(1600, lambda: self._btn_copy_url.configure(text="复制地址"))

    def _open_log_dir(self) -> None:
        target = self._log_file_path.parent if self._log_file_path else self._work_dir
        _open_path_in_os(target)

    def _copy_selected_log(self) -> None:
        with contextlib.suppress(Exception):
            sel = self._log_text.get("sel.first", "sel.last")
            if sel:
                self.root.clipboard_clear()
                self.root.clipboard_append(sel)

    def _refresh_filter_buttons(self) -> None:
        for k, btn in self._level_btns.items():
            active = k == self._level_filter
            btn.configure(
                bg=_C["primary"] if active else _C["card"],
                fg="#ffffff" if active else _C["muted"],
            )
        for k, btn in self._tag_btns.items():
            active = k == self._tag_filter
            btn.configure(
                bg=_C["primary"] if active else _C["card"],
                fg="#ffffff" if active else _C["muted"],
            )

    def _set_level_filter(self, level: str) -> None:
        self._level_filter = level
        self._refresh_filter_buttons()
        self._reload_all_logs()

    def _set_tag_filter(self, tag: str) -> None:
        self._tag_filter = tag
        self._refresh_filter_buttons()
        self._reload_all_logs()

    def _on_search_changed(self) -> None:
        self._search_var_text = self._search_var.get()
        self._reload_all_logs()

    def _toggle_autoscroll(self) -> None:
        self._auto_scroll = not self._auto_scroll
        self._btn_autoscroll.configure(text=f"自动滚底: {'开' if self._auto_scroll else '关'}")

    def _toggle_pause(self) -> None:
        self._paused = not self._paused
        self._btn_pause.configure(text="继续" if self._paused else "暂停")

    def _clear_log_view(self) -> None:
        self._log_text.configure(state="normal")
        self._log_text.delete("1.0", "end")
        self._log_text.configure(state="disabled")
        self._visible_lines = 0

    def _append_entries(self, entries: list[dict[str, Any]]) -> None:
        if not entries:
            return
        matched = [
            e
            for e in entries
            if matches_log_filter(
                e,
                level=self._level_filter,
                tag=self._tag_filter,
                keyword=self._search_var_text,
            )
        ]
        if not matched:
            return

        self._log_text.configure(state="normal")
        for e in matched:
            ts = str(e.get("time") or "")
            lvl = str(e.get("level") or "INFO").upper()
            lname = str(e.get("logger") or "")
            msg = str(e.get("message") or "")
            tags = [str(t).lower() for t in (e.get("tags") or [])]

            if lvl in ("ERROR", "CRITICAL"):
                lvl_tag, msg_tag = "lvl_err", "msg_err"
            elif lvl in ("WARNING", "WARN"):
                lvl_tag, msg_tag = "lvl_warn", "msg_warn"
            else:
                lvl_tag, msg_tag = "lvl_info", "msg_info"
                if "mcp" in tags:
                    msg_tag = "tag_mcp"
                elif "subagent" in tags:
                    msg_tag = "tag_sub"
                elif "tool" in tags:
                    msg_tag = "tag_tool"
                elif "plugin" in tags:
                    msg_tag = "tag_plug"

            short_logger = lname.rsplit(".", 1)[-1] if "." in lname else lname
            self._log_text.insert("end", f"{ts} ", "ts")
            self._log_text.insert("end", f"[{lvl:<5}] ", lvl_tag)
            if short_logger:
                self._log_text.insert("end", f"{short_logger}: ", "logger")
            self._log_text.insert("end", f"{msg}\n", msg_tag)
            self._visible_lines += 1

        if self._visible_lines > self.MAX_VISIBLE_LINES:
            overflow = self._visible_lines - self.MAX_VISIBLE_LINES
            self._log_text.delete("1.0", f"{overflow + 1}.0")
            self._visible_lines = self.MAX_VISIBLE_LINES

        self._log_text.configure(state="disabled")
        if self._auto_scroll:
            self._log_text.see("end")

    def _reload_all_logs(self) -> None:
        self._clear_log_view()
        entries = self._log_handler.get_entries(limit=1500)
        if entries:
            self._last_seq = max(self._last_seq, int(entries[-1].get("seq") or 0))
            self._append_entries(entries)

    def _schedule_log_poll(self) -> None:
        if self._closing:
            return
        if not self._paused:
            latest = self._log_handler.latest_seq
            if latest > self._last_seq:
                new_entries = self._log_handler.get_entries(limit=500, since_seq=self._last_seq)
                if new_entries:
                    self._last_seq = int(new_entries[-1].get("seq") or self._last_seq)
                    self._append_entries(new_entries)
        self.root.after(150, self._schedule_log_poll)

    def _schedule_status_poll(self) -> None:
        if self._closing:
            return
        uptime_str = format_uptime(time.time() - self._started_at)
        self._sub_meta.configure(text=f"PID {self._pid}  ·  运行 {uptime_str}")

        # Update status pill
        if self._runtime_state == "running":
            self._status_pill.configure(text="● 运行中", bg=_C["ok_bg"], fg=_C["ok"])
        elif self._runtime_state == "error":
            self._status_pill.configure(text="● 异常退出", bg=_C["err_bg"], fg=_C["err"])
        elif self._runtime_state == "stopped":
            self._status_pill.configure(text="● 已停止", bg=_C["err_bg"], fg=_C["err"])
        else:
            self._status_pill.configure(text="● 启动中", bg=_C["warn_bg"], fg=_C["warn"])

        # Pull live runtime snapshot from BotApplication (read-only, best effort)
        try:
            snap = self._app.get_runtime_status()
            if isinstance(snap, dict):
                cfg_web = getattr(getattr(self._app, "config", None), "webui", None)
                if cfg_web is not None:
                    live_url = build_webui_url(cfg_web.host, cfg_web.port)
                    if live_url != self._webui_url:
                        self._webui_url = live_url
                        self._lbl_url.configure(text=live_url)

                runner_info = snap.get("runner") if isinstance(snap.get("runner"), dict) else {}
                model_name = str(runner_info.get("model") or getattr(getattr(self._app, "config", None), "agy", None).model or "-")
                self._lbl_model.configure(text=model_name)

                plats = snap.get("platforms") if isinstance(snap.get("platforms"), list) else []
                plat_txt, online, total = format_platform_summary(plats)
                self._lbl_platforms.configure(
                    text=plat_txt,
                    fg=_C["ok"] if (total > 0 and online == total) else (_C["warn"] if online > 0 else _C["muted"]),
                )

                ext_txt = (
                    f"插件 {snap.get('plugins_loaded', 0)}/{snap.get('plugins_total', 0)}  ·  "
                    f"Skill {snap.get('skills_enabled', 0)}  ·  "
                    f"MCP {snap.get('mcp_enabled', 0)}"
                )
                self._lbl_ext.configure(text=ext_txt)
        except Exception:
            pass

        self.root.after(1000, self._schedule_status_poll)

    def _handle_close_request(self) -> None:
        if self._closing:
            return
        ok = self._messagebox.askyesno(
            "确认关闭 Agy Chat Bot",
            "确定要停止并退出 Agy Chat Bot 吗？\n\n"
            "• 点击「是」将安全停止机器人与 WebUI 并退出；\n"
            "• 点击「否」保持运行（如需隐藏到任务栏请点右上角最小化）。",
            parent=self.root,
        )
        if not ok:
            return
        self._closing = True
        self._status_pill.configure(text="● 正在关闭...", bg=_C["warn_bg"], fg=_C["warn"])
        self.root.update_idletasks()
        if self._on_request_stop is not None:
            with contextlib.suppress(Exception):
                self._on_request_stop()
        with contextlib.suppress(Exception):
            self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


def run_bot_with_desktop_ui(
    *,
    app: Any,
    log_handler: LogRingBufferHandler,
    run_coro_factory: Callable[[Callable[[Callable[[], None]], None]], Any],
    webui_url: str,
    work_dir: Path,
    log_file_path: Path | None = None,
) -> bool:
    """Run BotApplication in a background asyncio thread while hosting the Tkinter desktop UI on the main thread.

    Returns True if GUI ran normally, or False if GUI could not initialize (caller should fall back to CLI).
    """
    stop_fn_box: list[Callable[[], None]] = []
    stop_lock = threading.Lock()
    stop_requested = threading.Event()
    bot_done = threading.Event()

    def _register_stop(fn: Callable[[], None]) -> None:
        with stop_lock:
            stop_fn_box.append(fn)
            if stop_requested.is_set():
                with contextlib.suppress(Exception):
                    fn()

    def _trigger_stop() -> None:
        stop_requested.set()
        with stop_lock:
            fns = list(stop_fn_box)
        for fn in fns:
            with contextlib.suppress(Exception):
                fn()

    try:
        win = AgyBotDesktopWindow(
            app=app,
            log_handler=log_handler,
            webui_url=webui_url,
            work_dir=work_dir,
            log_file_path=log_file_path,
            on_request_stop=_trigger_stop,
        )
    except Exception as exc:
        logger.warning("无法初始化桌面控制台界面，自动回退到命令行模式: %s", exc)
        return False

    def _bot_thread() -> None:
        try:
            win.set_runtime_state("running")
            asyncio.run(run_coro_factory(_register_stop))
            win.set_runtime_state("stopped")
        except Exception as exc:
            logger.exception("机器人后台线程异常退出: %s", exc)
            win.set_runtime_state("error", str(exc))
        finally:
            bot_done.set()

    t = threading.Thread(target=_bot_thread, name="AgyBotRuntime", daemon=True)
    t.start()
    try:
        win.run()
    finally:
        _trigger_stop()
        bot_done.wait(timeout=4.0)
    return True
