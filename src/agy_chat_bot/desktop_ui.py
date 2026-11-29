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
    """Apply Windows 10/11 immersive dark title bar, rounded corners, and frosted glass border."""
    if os.name != "nt" or not hwnd:
        return False
    applied = False
    try:
        dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
        val_dark = ctypes.c_int(1)
        # 20 = DWMWA_USE_IMMERSIVE_DARK_MODE (Win10 2004+/Win11), 19 = older Win10
        for attr in (20, 19):
            res = dwmapi.DwmSetWindowAttribute(
                ctypes.c_void_p(hwnd),
                ctypes.c_uint(attr),
                ctypes.byref(val_dark),
                ctypes.sizeof(val_dark),
            )
            if res == 0:
                applied = True
                break

        # Win11 rounded corners: DWMWA_WINDOW_CORNER_PREFERENCE (33) = DWMWCP_ROUND (2)
        val_round = ctypes.c_int(2)
        dwmapi.DwmSetWindowAttribute(
            ctypes.c_void_p(hwnd),
            ctypes.c_uint(33),
            ctypes.byref(val_round),
            ctypes.sizeof(val_round),
        )

        # Win11 frosted hairline border color: DWMWA_BORDER_COLOR (34) = RGB(72,72,82) -> 0x00524848 (BGR)
        val_border = ctypes.c_uint(0x00524848)
        dwmapi.DwmSetWindowAttribute(
            ctypes.c_void_p(hwnd),
            ctypes.c_uint(34),
            ctypes.byref(val_border),
            ctypes.sizeof(val_border),
        )

        # Win11 dark caption bar color: DWMWA_CAPTION_COLOR (35) = #101014 -> 0x00141010 (BGR)
        val_caption = ctypes.c_uint(0x00141010)
        dwmapi.DwmSetWindowAttribute(
            ctypes.c_void_p(hwnd),
            ctypes.c_uint(35),
            ctypes.byref(val_caption),
            ctypes.sizeof(val_caption),
        )

        # Win11 Acrylic system backdrop hint (best-effort; safely ignored on Win10)
        val_backdrop = ctypes.c_int(3)  # DWMSBT_TRANSIENTWINDOW (Acrylic)
        dwmapi.DwmSetWindowAttribute(
            ctypes.c_void_p(hwnd),
            ctypes.c_uint(38),
            ctypes.byref(val_backdrop),
            ctypes.sizeof(val_backdrop),
        )
    except Exception:
        pass
    return applied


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


# Strictly Monochrome Black & White Frosted Glass Palette
_C = {
    "bg": "#0e0e12",            # Deep obsidian canvas
    "glass_top": "#18181f",     # Misty frosted header / toolbar surface
    "glass_card": "#202029",    # Frosted charcoal-white tinted glass card
    "glass_card_hi": "#2a2a35", # Brighter frosted hover surface
    "glass_log": "#121217",     # Frosted log viewport
    "specular": "#5a5a6a",      # Crisp white-tinted top glass specular rim
    "border": "#30303c",        # Subtle frosted glass outline
    "border_hi": "#626274",     # Highlighted rim on hover
    "shadow_deep": "#020203",   # Core contact shadow
    "shadow_mid": "#08080c",    # Mid ambient shadow
    "shadow_soft": "#101016",   # Outer feathered drop shadow
    "white": "#f6f6f8",         # Pure crisp white (primary CTA / active pill)
    "white_hover": "#ffffff",   # Brightest white hover
    "white_dim": "#dcdce4",     # Subtle pressed white
    "ink_dark": "#09090b",      # Obsidian text on white buttons
    "text": "#f4f4f5",          # Primary light text
    "text_2": "#d4d4d8",        # Secondary crisp light gray
    "muted": "#a1a1ae",         # Muted silver
    "dim": "#6e6e7c",           # Dim metadata / timestamps
    "ok": "#34d399",            # Minimal status dot only
    "warn": "#e5c07b",          # Champagne warning highlight
    "err": "#f87171",           # Coral error highlight
    "err_glass": "#28171a",     # Subtle frosted crimson on danger hover
    "err_border": "#5c3037",
}


def _draw_rounded_rect(
    canvas: Any,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    r: float,
    **kwargs: Any,
) -> int:
    """Draw a smooth rounded rectangle on a Tkinter Canvas."""
    r = max(1.0, min(r, (x2 - x1) / 2.0, (y2 - y1) / 2.0))
    pts = [
        x1 + r, y1,
        x2 - r, y1,
        x2, y1,
        x2, y1 + r,
        x2, y2 - r,
        x2, y2,
        x2 - r, y2,
        x1 + r, y2,
        x1, y2,
        x1, y2 - r,
        x1, y1 + r,
        x1, y1,
    ]
    return int(canvas.create_polygon(pts, smooth=True, splinesteps=16, **kwargs))


class _GlassButton:
    """Rounded frosted-glass button rendered on a Tkinter Canvas with soft multi-layer drop shadow."""

    def __init__(
        self,
        parent: Any,
        *,
        tk_mod: Any,
        text: str,
        command: Callable[[], None],
        parent_bg: str,
        variant: str = "glass",  # "white" | "glass" | "danger" | "pill"
        font: tuple[Any, ...] = ("Microsoft YaHei UI", 9),
        height: int = 32,
        padx: int = 16,
        radius: int = 9,
        shadow: bool = True,
        min_width: int = 0,
    ) -> None:
        self._tk = tk_mod
        self._text = text
        self._command = command
        self._parent_bg = parent_bg
        self._variant = variant
        self._font = font
        self._height = height
        self._padx = padx
        self._radius = radius
        self._shadow = shadow
        self._min_width = min_width
        self._hovered = False
        self._pressed = False
        self._active = False

        pad_b = 7 if shadow else 2
        pad_x_extra = 6 if shadow else 2
        self._pad_l = pad_x_extra // 2
        self._pad_t = 1
        self._pad_r = pad_x_extra - self._pad_l
        self._pad_b = pad_b

        width = self._measure_width(text)
        self.widget = tk_mod.Canvas(
            parent,
            width=width,
            height=height + self._pad_t + self._pad_b,
            bg=parent_bg,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        self._redraw()
        self.widget.bind("<Enter>", self._on_enter)
        self.widget.bind("<Leave>", self._on_leave)
        self.widget.bind("<ButtonPress-1>", self._on_press)
        self.widget.bind("<ButtonRelease-1>", self._on_release)

    def _measure_width(self, text: str) -> int:
        from tkinter import font as tkfont

        try:
            f = tkfont.Font(font=self._font)
            tw = f.measure(text)
        except Exception:
            tw = len(text) * 10
        w = max(self._min_width, tw + self._padx * 2)
        return int(w + self._pad_l + self._pad_r)

    def set_text(self, text: str) -> None:
        self._text = text
        new_w = self._measure_width(text)
        if int(self.widget.cget("width")) != new_w:
            self.widget.configure(width=new_w)
        self._redraw()

    def set_active(self, active: bool) -> None:
        self._active = bool(active)
        self._redraw()

    def _resolve_colors(self) -> tuple[str, str, str, str]:
        """Return (fill, outline, top_specular, fg)."""
        v = self._variant
        if v == "white" or (v == "pill" and self._active):
            if self._pressed:
                return _C["white_dim"], _C["white"], "#ffffff", _C["ink_dark"]
            if self._hovered:
                return _C["white_hover"], "#ffffff", "#ffffff", _C["ink_dark"]
            return _C["white"], "#e4e4ec", "#ffffff", _C["ink_dark"]

        if v == "danger":
            if self._pressed:
                return "#2d181b", _C["err_border"], "#6e3b42", _C["err"]
            if self._hovered:
                return _C["err_glass"], _C["err_border"], "#783f47", _C["err"]
            return _C["glass_card"], _C["border"], _C["specular"], _C["text_2"]

        # Default frosted dark glass ("glass" or inactive "pill")
        if self._pressed:
            return "#131318", _C["border_hi"], _C["specular"], _C["text"]
        if self._hovered:
            return _C["glass_card_hi"], _C["border_hi"], "#686878", _C["white"]
        return _C["glass_card"], _C["border"], _C["specular"], (_C["text"] if v == "glass" else _C["muted"])

    def _redraw(self) -> None:
        c = self.widget
        c.delete("all")
        w = int(c.cget("width"))
        h = int(c.cget("height"))

        dy = 1 if self._pressed else 0
        x1 = self._pad_l + 1
        y1 = self._pad_t + dy
        x2 = w - self._pad_r - 1
        y2 = h - self._pad_b - 1 + dy
        r = self._radius

        fill, outline, spec, fg = self._resolve_colors()

        # Multi-layer soft floating drop shadow beneath the button
        if self._shadow and not self._pressed:
            _draw_rounded_rect(c, x1 - 1, y1 + 5, x2 + 2, y2 + 5, r + 1, fill=_C["shadow_soft"], outline="")
            _draw_rounded_rect(c, x1, y1 + 3, x2 + 1, y2 + 3, r, fill=_C["shadow_mid"], outline="")
            _draw_rounded_rect(c, x1, y1 + 2, x2, y2 + 2, r, fill=_C["shadow_deep"], outline="")
            if self._variant == "white":
                # Subtle bright white-glass glow rim around elevated white primary CTA
                _draw_rounded_rect(c, x1 - 1, y1 - 1, x2 + 1, y2 + 1, r + 1, fill="", outline="#525260", width=1)

        # Main rounded frosted glass body
        _draw_rounded_rect(c, x1, y1, x2, y2, r, fill=fill, outline=outline, width=1)

        # Crisp 1px frosted glass top specular reflection line
        c.create_line(x1 + r, y1 + 1, x2 - r, y1 + 1, fill=spec, width=1)

        # Centered label
        cx = (x1 + x2) / 2.0
        cy = (y1 + y2) / 2.0
        c.create_text(cx, cy, text=self._text, fill=fg, font=self._font)

    def _on_enter(self, _e: Any) -> None:
        self._hovered = True
        self._redraw()

    def _on_leave(self, _e: Any) -> None:
        self._hovered = False
        self._pressed = False
        self._redraw()

    def _on_press(self, _e: Any) -> None:
        self._pressed = True
        self._redraw()

    def _on_release(self, _e: Any) -> None:
        was_pressed = self._pressed
        self._pressed = False
        self._redraw()
        if was_pressed and self._hovered:
            self._command()


class AgyBotDesktopWindow:
    """Monochrome Black & White Frosted-Glass Desktop Console for Agy Chat Bot."""

    MAX_VISIBLE_LINES = 2000
    _SEARCH_PLACEHOLDER = "搜索日志关键词..."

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
        self._search_has_placeholder = True

        _enable_windows_dpi_awareness()
        self.root = tk.Tk()
        self.root.title(f"Agy Chat Bot 控制台  ·  PID {self._pid}")
        self.root.geometry("1080x700")
        self.root.minsize(820, 500)
        self.root.configure(bg=_C["bg"])
        self.root.protocol("WM_DELETE_WINDOW", self._handle_close_request)

        # Subtle frosted-glass window translucency so desktop wallpaper softly bleeds through
        with contextlib.suppress(Exception):
            self.root.attributes("-alpha", 0.91)

        self._icon_img = self._build_window_icon()
        if self._icon_img is not None:
            with contextlib.suppress(Exception):
                self.root.iconphoto(True, self._icon_img)

        self._setup_styles()
        self._build_ui()

        # Apply native Windows dark titlebar + rounded corners + hairline border
        self.root.update_idletasks()
        with contextlib.suppress(Exception):
            hwnd = ctypes.windll.user32.GetParent(self.root.winfo_id()) if os.name == "nt" else 0
            if not enable_windows_dark_titlebar(hwnd):
                enable_windows_dark_titlebar(self.root.winfo_id())

        self._schedule_log_poll()
        self._schedule_status_poll()

    def _build_window_icon(self) -> Any:
        """Draw a crisp 32x32 monochrome Agy 'A' emblem using stdlib PhotoImage."""
        tk = self._tk
        try:
            size = 32
            img = tk.PhotoImage(width=size, height=size)
            img.put(_C["bg"], to=(0, 0, size, size))
            for x in range(2, size - 2):
                img.put(_C["specular"], (x, 2))
                img.put(_C["border"], (x, size - 3))
            for y in range(2, size - 2):
                img.put(_C["border"], (2, y))
                img.put(_C["border"], (size - 3, y))
            cx = 15.5
            for y in range(6, 26):
                t = (y - 6) / 19.0
                outer_half = 1.6 + 8.6 * (t ** 1.15)
                inner_half = max(0.0, (t - 0.42) * 10.5) if t > 0.42 else -1.0
                for x in range(5, 27):
                    dx = abs(x - cx)
                    if dx <= outer_half and (inner_half < 0 or dx >= inner_half):
                        color = "#ffffff" if t < 0.45 else "#dcdce2"
                        img.put(color, (x, y))
            return img
        except Exception:
            return None

    def _setup_styles(self) -> None:
        ttk = self._ttk
        style = ttk.Style(self.root)
        with contextlib.suppress(Exception):
            style.theme_use("clam")
        # Minimal monochrome flat scrollbar (no clunky grey arrow buttons)
        with contextlib.suppress(Exception):
            style.layout(
                "Glass.Vertical.TScrollbar",
                [
                    (
                        "Vertical.Scrollbar.trough",
                        {
                            "sticky": "ns",
                            "children": [
                                ("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"}),
                            ],
                        },
                    )
                ],
            )
        style.configure(
            "Glass.Vertical.TScrollbar",
            background="#32323d",
            troughcolor=_C["glass_log"],
            bordercolor=_C["glass_log"],
            lightcolor="#3f3f4c",
            darkcolor="#23232b",
            relief="flat",
            width=9,
        )
        style.map(
            "Glass.Vertical.TScrollbar",
            background=[("active", "#525260"), ("pressed", "#d4d4d8")],
        )

    def _make_glass_card(self, parent: Any, *, padx: int = 12, pady: int = 6) -> tuple[Any, Any]:
        """Build a frosted-glass panel with subtle bottom drop shadow and crisp 1px top specular edge."""
        tk = self._tk
        shadow_wrap = tk.Frame(parent, bg=_C["shadow_deep"], padx=0, pady=0)
        card_border = tk.Frame(shadow_wrap, bg=_C["border"], padx=1, pady=1)
        card_border.pack(fill="both", expand=True, padx=(0, 1), pady=(0, 2))
        # Specular highlight bar along the very top inside edge
        tk.Frame(card_border, bg=_C["specular"], height=1).pack(fill="x", side="top")
        inner = tk.Frame(card_border, bg=_C["glass_card"], padx=padx, pady=pady)
        inner.pack(fill="both", expand=True)
        return shadow_wrap, inner

    def _build_ui(self) -> None:
        tk = self._tk
        ttk = self._ttk

        # Subtle top glass specular highlight across the whole window
        tk.Frame(self.root, bg=_C["specular"], height=1).pack(fill="x")

        # ===== 1. Frosted Monochrome Header Bar =====
        header = tk.Frame(self.root, bg=_C["glass_top"], padx=18, pady=13)
        header.pack(fill="x")
        tk.Frame(self.root, bg=_C["border"], height=1).pack(fill="x")

        left_hdr = tk.Frame(header, bg=_C["glass_top"])
        left_hdr.pack(side="left", fill="y")

        # Glass framed Agy 'A' logo with soft shadow
        logo_cv = tk.Canvas(left_hdr, width=40, height=40, bg=_C["glass_top"], highlightthickness=0)
        logo_cv.pack(side="left", padx=(0, 12))
        _draw_rounded_rect(logo_cv, 3, 5, 37, 39, 9, fill=_C["shadow_deep"], outline="")
        _draw_rounded_rect(logo_cv, 2, 2, 36, 36, 9, fill=_C["glass_card"], outline=_C["border_hi"], width=1)
        logo_cv.create_line(10, 3, 28, 3, fill="#686878", width=1)
        logo_cv.create_polygon(19, 8, 28, 29, 23, 29, 19, 20, 15, 29, 10, 29, fill=_C["white"], smooth=False)

        title_col = tk.Frame(left_hdr, bg=_C["glass_top"])
        title_col.pack(side="left")

        title_row = tk.Frame(title_col, bg=_C["glass_top"])
        title_row.pack(anchor="w")
        tk.Label(
            title_row,
            text="Agy Chat Bot",
            bg=_C["glass_top"],
            fg=_C["white"],
            font=("Microsoft YaHei UI", 13, "bold"),
        ).pack(side="left")

        # Frosted monochrome status capsule
        pill_frame = tk.Frame(
            title_row,
            bg=_C["glass_card"],
            highlightbackground=_C["border_hi"],
            highlightthickness=1,
            padx=8,
            pady=2,
        )
        pill_frame.pack(side="left", padx=(12, 0))
        self._status_dot = tk.Label(
            pill_frame,
            text="●",
            bg=_C["glass_card"],
            fg=_C["warn"],
            font=("Microsoft YaHei UI", 8),
        )
        self._status_dot.pack(side="left", padx=(0, 4))
        self._status_pill = tk.Label(
            pill_frame,
            text="启动中",
            bg=_C["glass_card"],
            fg=_C["text"],
            font=("Microsoft YaHei UI", 8, "bold"),
        )
        self._status_pill.pack(side="left")

        self._sub_meta = tk.Label(
            title_col,
            text=f"PID {self._pid}  ·  运行 00:00:00",
            bg=_C["glass_top"],
            fg=_C["muted"],
            font=("Consolas", 9),
        )
        self._sub_meta.pack(anchor="w", pady=(3, 0))

        # Header Right Action Buttons (White elevated primary CTA + frosted glass shadow buttons)
        right_hdr = tk.Frame(header, bg=_C["glass_top"])
        right_hdr.pack(side="right", fill="y", pady=(2, 0))

        self._btn_open_webui = _GlassButton(
            right_hdr,
            tk_mod=tk,
            text="进入 WebUI  ↗",
            command=self._open_webui,
            parent_bg=_C["glass_top"],
            variant="white",
            font=("Microsoft YaHei UI", 9, "bold"),
            height=34,
            padx=18,
            radius=9,
            shadow=True,
        )
        self._btn_open_webui.widget.pack(side="left", padx=(0, 8))

        self._btn_copy_url = _GlassButton(
            right_hdr,
            tk_mod=tk,
            text="复制地址",
            command=self._copy_webui_url,
            parent_bg=_C["glass_top"],
            variant="glass",
            height=34,
            padx=13,
            radius=9,
            shadow=True,
            min_width=82,
        )
        self._btn_copy_url.widget.pack(side="left", padx=(0, 8))

        self._btn_open_dir = _GlassButton(
            right_hdr,
            tk_mod=tk,
            text="日志目录",
            command=self._open_log_dir,
            parent_bg=_C["glass_top"],
            variant="glass",
            height=34,
            padx=13,
            radius=9,
            shadow=True,
        )
        self._btn_open_dir.widget.pack(side="left", padx=(0, 8))

        self._btn_stop = _GlassButton(
            right_hdr,
            tk_mod=tk,
            text="停止并退出",
            command=self._handle_close_request,
            parent_bg=_C["glass_top"],
            variant="danger",
            height=34,
            padx=13,
            radius=9,
            shadow=True,
        )
        self._btn_stop.widget.pack(side="left")

        # ===== 2. Frosted Glass Runtime Status Cards =====
        strip = tk.Frame(self.root, bg=_C["bg"], padx=18, pady=10)
        strip.pack(fill="x")

        url_wrap, url_box = self._make_glass_card(strip, padx=12, pady=6)
        url_wrap.pack(side="left", padx=(0, 10))
        tk.Label(url_box, text="WEBUI", bg=_C["glass_card"], fg=_C["dim"], font=("Consolas", 8, "bold")).pack(side="left", padx=(0, 8))
        self._lbl_url = tk.Label(
            url_box,
            text=self._webui_url,
            bg=_C["glass_card"],
            fg=_C["white"],
            font=("Consolas", 9, "underline"),
            cursor="hand2",
        )
        self._lbl_url.pack(side="left")
        self._lbl_url.bind("<Button-1>", lambda _e: self._open_webui())
        self._lbl_url.bind("<Enter>", lambda _e: self._lbl_url.configure(fg=_C["white_hover"]))
        self._lbl_url.bind("<Leave>", lambda _e: self._lbl_url.configure(fg=_C["white"]))

        model_wrap, model_box = self._make_glass_card(strip, padx=12, pady=6)
        model_wrap.pack(side="left", padx=(0, 10))
        tk.Label(model_box, text="MODEL", bg=_C["glass_card"], fg=_C["dim"], font=("Consolas", 8, "bold")).pack(side="left", padx=(0, 8))
        self._lbl_model = tk.Label(model_box, text="-", bg=_C["glass_card"], fg=_C["text_2"], font=("Consolas", 9))
        self._lbl_model.pack(side="left")

        plat_wrap, plat_box = self._make_glass_card(strip, padx=12, pady=6)
        plat_wrap.pack(side="left", fill="x", expand=True)
        tk.Label(plat_box, text="CLIENTS", bg=_C["glass_card"], fg=_C["dim"], font=("Consolas", 8, "bold")).pack(side="left", padx=(0, 8))
        self._lbl_platforms = tk.Label(
            plat_box,
            text="等待连接...",
            bg=_C["glass_card"],
            fg=_C["text_2"],
            font=("Microsoft YaHei UI", 9),
            anchor="w",
        )
        self._lbl_platforms.pack(side="left", fill="x", expand=True)

        self._lbl_ext = tk.Label(
            plat_box,
            text="",
            bg=_C["glass_card"],
            fg=_C["muted"],
            font=("Microsoft YaHei UI", 8),
        )
        self._lbl_ext.pack(side="right", padx=(10, 0))

        # ===== 3. Monochrome Filter & Action Toolbar =====
        toolbar_outer = tk.Frame(self.root, bg=_C["glass_top"], padx=18, pady=7)
        toolbar_outer.pack(fill="x")
        tk.Frame(self.root, bg=_C["border"], height=1).pack(fill="x")

        self._level_btns: dict[str, _GlassButton] = {}
        lvl_grp = tk.Frame(toolbar_outer, bg=_C["glass_top"])
        lvl_grp.pack(side="left")
        for key, label in (("ALL", "全部"), ("INFO", "INFO"), ("WARNING", "WARN"), ("ERROR", "ERROR")):
            gb = _GlassButton(
                lvl_grp,
                tk_mod=tk,
                text=label,
                command=lambda k=key: self._set_level_filter(k),
                parent_bg=_C["glass_top"],
                variant="pill",
                font=("Consolas", 8, "bold"),
                height=26,
                padx=10,
                radius=7,
                shadow=True,
            )
            gb.widget.pack(side="left", padx=(0, 5))
            self._level_btns[key] = gb

        tk.Frame(toolbar_outer, bg=_C["border"], width=1, height=18).pack(side="left", padx=8)

        self._tag_btns: dict[str, _GlassButton] = {}
        tag_grp = tk.Frame(toolbar_outer, bg=_C["glass_top"])
        tag_grp.pack(side="left")
        for key, label in (("all", "全部标签"), ("tool", "工具"), ("mcp", "MCP"), ("subagent", "子代理"), ("plugin", "插件")):
            gb = _GlassButton(
                tag_grp,
                tk_mod=tk,
                text=label,
                command=lambda k=key: self._set_tag_filter(k),
                parent_bg=_C["glass_top"],
                variant="pill",
                font=("Microsoft YaHei UI", 8),
                height=26,
                padx=9,
                radius=7,
                shadow=False,
            )
            gb.widget.pack(side="left", padx=(0, 5))
            self._tag_btns[key] = gb

        # Right side of toolbar: frosted search box + compact shadow buttons
        right_tb = tk.Frame(toolbar_outer, bg=_C["glass_top"])
        right_tb.pack(side="right")

        search_wrap = tk.Frame(
            right_tb,
            bg=_C["glass_card"],
            highlightbackground=_C["border"],
            highlightthickness=1,
            padx=8,
            pady=2,
        )
        search_wrap.pack(side="left", padx=(0, 8))
        self._search_var = tk.StringVar(value=self._SEARCH_PLACEHOLDER)
        self._search_entry = tk.Entry(
            search_wrap,
            textvariable=self._search_var,
            bg=_C["glass_card"],
            fg=_C["dim"],
            insertbackground=_C["white"],
            relief="flat",
            bd=0,
            font=("Microsoft YaHei UI", 8),
            width=18,
        )
        self._search_entry.pack(side="left", ipady=2)
        self._search_entry.bind("<FocusIn>", self._on_search_focus_in)
        self._search_entry.bind("<FocusOut>", self._on_search_focus_out)
        self._search_var.trace_add("write", lambda *_: self._on_search_changed())

        self._btn_autoscroll = _GlassButton(
            right_tb,
            tk_mod=tk,
            text="滚底: 开",
            command=self._toggle_autoscroll,
            parent_bg=_C["glass_top"],
            variant="glass",
            font=("Microsoft YaHei UI", 8),
            height=26,
            padx=10,
            radius=7,
            shadow=True,
        )
        self._btn_autoscroll.widget.pack(side="left", padx=(0, 6))

        self._btn_pause = _GlassButton(
            right_tb,
            tk_mod=tk,
            text="暂停",
            command=self._toggle_pause,
            parent_bg=_C["glass_top"],
            variant="glass",
            font=("Microsoft YaHei UI", 8),
            height=26,
            padx=10,
            radius=7,
            shadow=True,
        )
        self._btn_pause.widget.pack(side="left", padx=(0, 6))

        self._btn_clear = _GlassButton(
            right_tb,
            tk_mod=tk,
            text="清空",
            command=self._clear_log_view,
            parent_bg=_C["glass_top"],
            variant="glass",
            font=("Microsoft YaHei UI", 8),
            height=26,
            padx=10,
            radius=7,
            shadow=False,
        )
        self._btn_clear.widget.pack(side="left")

        self._refresh_filter_buttons()

        # ===== 4. Frosted Glass Log Panel =====
        log_outer = tk.Frame(self.root, bg=_C["bg"], padx=18, pady=12)
        log_outer.pack(fill="both", expand=True)

        # Shadow + frosted glass frame around log area
        log_shadow = tk.Frame(log_outer, bg=_C["shadow_deep"])
        log_shadow.pack(fill="both", expand=True)
        log_rim = tk.Frame(log_shadow, bg=_C["border"], padx=1, pady=1)
        log_rim.pack(fill="both", expand=True, padx=(0, 1), pady=(0, 2))
        tk.Frame(log_rim, bg=_C["specular"], height=1).pack(fill="x", side="top")

        text_frame = tk.Frame(log_rim, bg=_C["glass_log"])
        text_frame.pack(fill="both", expand=True)

        self._log_text = tk.Text(
            text_frame,
            bg=_C["glass_log"],
            fg=_C["text_2"],
            insertbackground=_C["white"],
            selectbackground="#e4e4e7",
            selectforeground="#09090b",
            relief="flat",
            bd=0,
            wrap="word",
            font=("Consolas", 9),
            padx=14,
            pady=10,
            spacing1=2,
            spacing3=2,
            state="disabled",
            undo=False,
        )
        scrollbar = ttk.Scrollbar(
            text_frame,
            orient="vertical",
            command=self._log_text.yview,
            style="Glass.Vertical.TScrollbar",
        )
        self._log_text.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y", padx=(0, 2), pady=4)
        self._log_text.pack(side="left", fill="both", expand=True)

        # Clean monochrome-dominant log typography (warnings/errors softly distinguished)
        self._log_text.tag_configure("ts", foreground=_C["dim"])
        self._log_text.tag_configure("lvl_info", foreground=_C["white"])
        self._log_text.tag_configure("lvl_warn", foreground=_C["warn"])
        self._log_text.tag_configure("lvl_err", foreground=_C["err"])
        self._log_text.tag_configure("logger", foreground=_C["muted"])
        self._log_text.tag_configure("msg_info", foreground=_C["text_2"])
        self._log_text.tag_configure("msg_warn", foreground="#f3d9a4")
        self._log_text.tag_configure("msg_err", foreground="#fecaca")
        self._log_text.tag_configure("tag_emph", foreground=_C["white"])

        ctx_menu = tk.Menu(
            self.root,
            tearoff=0,
            bg=_C["glass_card"],
            fg=_C["text"],
            activebackground=_C["white"],
            activeforeground=_C["ink_dark"],
        )
        ctx_menu.add_command(label="复制选中内容", command=self._copy_selected_log)
        ctx_menu.add_command(label="清空显示（不影响日志文件）", command=self._clear_log_view)
        self._log_text.bind("<Button-3>", lambda e: ctx_menu.tk_popup(e.x_root, e.y_root))

        # ===== 5. Minimal Frosted Footer =====
        footer = tk.Frame(self.root, bg=_C["glass_top"], padx=18, pady=6)
        footer.pack(fill="x", side="bottom")
        tk.Frame(self.root, bg=_C["border"], height=1).pack(fill="x", side="bottom")

        log_hint = str(self._log_file_path) if self._log_file_path else str(self._work_dir / "bot.log")
        self._lbl_footer_left = tk.Label(
            footer,
            text=f"LOG  {log_hint}",
            bg=_C["glass_top"],
            fg=_C["dim"],
            font=("Consolas", 8),
        )
        self._lbl_footer_left.pack(side="left")

        self._lbl_footer_right = tk.Label(
            footer,
            text="最小化可后台常驻  ·  关闭窗口将安全停止服务",
            bg=_C["glass_top"],
            fg=_C["dim"],
            font=("Microsoft YaHei UI", 8),
        )
        self._lbl_footer_right.pack(side="right")

    def set_runtime_state(self, state: str, error_msg: str = "") -> None:
        """Thread-safe runtime state update from the background bot thread."""
        self._runtime_state = state
        self._runtime_error = error_msg

    def _on_search_focus_in(self, _e: Any) -> None:
        if self._search_has_placeholder:
            self._search_has_placeholder = False
            self._search_var.set("")
            self._search_entry.configure(fg=_C["white"])

    def _on_search_focus_out(self, _e: Any) -> None:
        if not self._search_var.get().strip():
            self._search_has_placeholder = True
            self._search_var.set(self._SEARCH_PLACEHOLDER)
            self._search_entry.configure(fg=_C["dim"])

    def _open_webui(self) -> None:
        try:
            webbrowser.open(self._webui_url)
        except Exception as exc:
            logger.warning("打开浏览器失败: %s", exc)

    def _copy_webui_url(self) -> None:
        with contextlib.suppress(Exception):
            self.root.clipboard_clear()
            self.root.clipboard_append(self._webui_url)
            self._btn_copy_url.set_text("已复制 ✓")
            self.root.after(1600, lambda: self._btn_copy_url.set_text("复制地址"))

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
            btn.set_active(k == self._level_filter)
        for k, btn in self._tag_btns.items():
            btn.set_active(k == self._tag_filter)

    def _set_level_filter(self, level: str) -> None:
        self._level_filter = level
        self._refresh_filter_buttons()
        self._reload_all_logs()

    def _set_tag_filter(self, tag: str) -> None:
        self._tag_filter = tag
        self._refresh_filter_buttons()
        self._reload_all_logs()

    def _on_search_changed(self) -> None:
        if self._search_has_placeholder:
            self._search_var_text = ""
            return
        self._search_var_text = self._search_var.get()
        self._reload_all_logs()

    def _toggle_autoscroll(self) -> None:
        self._auto_scroll = not self._auto_scroll
        self._btn_autoscroll.set_text(f"滚底: {'开' if self._auto_scroll else '关'}")

    def _toggle_pause(self) -> None:
        self._paused = not self._paused
        self._btn_pause.set_text("继续" if self._paused else "暂停")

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
                lvl_tag = "lvl_info"
                msg_tag = "tag_emph" if tags else "msg_info"

            short_logger = lname.rsplit(".", 1)[-1] if "." in lname else lname
            self._log_text.insert("end", f"{ts}  ", "ts")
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

        if self._runtime_state == "running":
            self._status_dot.configure(fg=_C["ok"])
            self._status_pill.configure(text="运行中", fg=_C["white"])
        elif self._runtime_state == "error":
            self._status_dot.configure(fg=_C["err"])
            self._status_pill.configure(text="异常退出", fg=_C["err"])
        elif self._runtime_state == "stopped":
            self._status_dot.configure(fg=_C["err"])
            self._status_pill.configure(text="已停止", fg=_C["muted"])
        else:
            self._status_dot.configure(fg=_C["warn"])
            self._status_pill.configure(text="启动中", fg=_C["text_2"])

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
                    fg=_C["white"] if (total > 0 and online == total) else (_C["text_2"] if online > 0 else _C["muted"]),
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
        self._status_dot.configure(fg=_C["warn"])
        self._status_pill.configure(text="正在关闭...", fg=_C["text_2"])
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
    """Run BotApplication in a background asyncio thread while hosting the Tkinter desktop UI on the main thread."""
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
