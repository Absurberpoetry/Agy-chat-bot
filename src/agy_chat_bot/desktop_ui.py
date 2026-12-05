from __future__ import annotations

import asyncio
import contextlib
import ctypes
import json
import logging
import math
import os
import random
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


def apply_windows_rounded_region(hwnd: int, width: int, height: int, radius: int = 18) -> bool:
    """Clip a native Windows HWND to crisp rounded corners (works on BOTH Windows 10 & Windows 11).

    Pass `radius <= 0` to clear the custom region (e.g. when maximized).
    """
    if os.name != "nt" or not hwnd or width <= 0 or height <= 0:
        return False
    try:
        user32 = ctypes.windll.user32
        gdi32 = ctypes.windll.gdi32
        if radius <= 0:
            return bool(user32.SetWindowRgn(ctypes.c_void_p(hwnd), None, True))
        diam = int(radius) * 2
        rgn = gdi32.CreateRoundRectRgn(0, 0, int(width) + 1, int(height) + 1, diam, diam)
        if not rgn:
            return False
        # Windows takes ownership of rgn upon successful SetWindowRgn
        ok = bool(user32.SetWindowRgn(ctypes.c_void_p(hwnd), ctypes.c_void_p(rgn), True))
        if not ok:
            gdi32.DeleteObject(ctypes.c_void_p(rgn))
        return ok
    except Exception:
        return False


def _configure_frameless_taskbar_window(hwnd: int) -> None:
    """Ensure a borderless (`overrideredirect`) Tkinter window still shows in Windows taskbar & Alt+Tab."""
    if os.name != "nt" or not hwnd:
        return
    try:
        user32 = ctypes.windll.user32
        GWL_STYLE = -16
        GWL_EXSTYLE = -20
        WS_MINIMIZEBOX = 0x00020000
        WS_SYSMENU = 0x00080000
        WS_EX_APPWINDOW = 0x00040000
        WS_EX_TOOLWINDOW = 0x00000080

        style = user32.GetWindowLongW(ctypes.c_void_p(hwnd), GWL_STYLE)
        user32.SetWindowLongW(ctypes.c_void_p(hwnd), GWL_STYLE, style | WS_MINIMIZEBOX | WS_SYSMENU)

        ex_style = user32.GetWindowLongW(ctypes.c_void_p(hwnd), GWL_EXSTYLE)
        new_ex = (ex_style & ~WS_EX_TOOLWINDOW) | WS_EX_APPWINDOW
        user32.SetWindowLongW(ctypes.c_void_p(hwnd), GWL_EXSTYLE, new_ex)

        # Apply frame style change without moving/resizing
        SWP_NOMOVE = 0x0002
        SWP_NOSIZE = 0x0001
        SWP_NOZORDER = 0x0004
        SWP_FRAMECHANGED = 0x0020
        user32.SetWindowPos(
            ctypes.c_void_p(hwnd),
            None,
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_FRAMECHANGED,
        )
    except Exception:
        pass


def _get_windows_work_area() -> tuple[int, int, int, int] | None:
    """Return Windows primary monitor work area (left, top, width, height) excluding taskbar."""
    if os.name != "nt":
        return None
    try:
        from ctypes import wintypes

        rect = wintypes.RECT()
        SPI_GETWORKAREA = 0x0030
        if ctypes.windll.user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rect), 0):
            return (rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top)
    except Exception:
        pass
    return None


def apply_windows_titlebar_theme(hwnd: int, *, dark: bool = False) -> bool:
    """Apply native Windows DWM rounded corners and theme-matched caption/border colors.

    Using a real native Windows window frame + DWM attributes eliminates GDI SetWindowRgn
    corner aliasing/pixel overflow and preserves 100% native Aero Snap (half-screen edge
    docking, Win+Left/Right, Snap Layouts, and smooth multi-edge resizing).
    """
    if os.name != "nt" or not hwnd:
        return False
    applied = False
    try:
        dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
        val_dark = ctypes.c_int(1 if dark else 0)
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

        # Win11 hardware-antialiased rounded corners: DWMWCP_ROUND (2)
        val_round = ctypes.c_int(2)
        dwmapi.DwmSetWindowAttribute(
            ctypes.c_void_p(hwnd),
            ctypes.c_uint(33),
            ctypes.byref(val_round),
            ctypes.sizeof(val_round),
        )

        # COLORREF is 0x00BBGGRR
        if dark:
            # Antigravity Desktop Dark UI (#111216 caption, #F3F4F6 text, #232630 border)
            caption_ref = 0x00161211
            text_ref = 0x00F6F4F3
            border_ref = 0x00302623
        else:
            # Crisp Studio Light UI (#FFFFFF caption, #111318 text, #E2E6EF border)
            caption_ref = 0x00FFFFFF
            text_ref = 0x00181311
            border_ref = 0x00EFE6E2

        val_caption = ctypes.c_uint(caption_ref)
        dwmapi.DwmSetWindowAttribute(
            ctypes.c_void_p(hwnd),
            ctypes.c_uint(35),
            ctypes.byref(val_caption),
            ctypes.sizeof(val_caption),
        )
        val_text = ctypes.c_uint(text_ref)
        dwmapi.DwmSetWindowAttribute(
            ctypes.c_void_p(hwnd),
            ctypes.c_uint(36),
            ctypes.byref(val_text),
            ctypes.sizeof(val_text),
        )
        val_border = ctypes.c_uint(border_ref)
        dwmapi.DwmSetWindowAttribute(
            ctypes.c_void_p(hwnd),
            ctypes.c_uint(34),
            ctypes.byref(val_border),
            ctypes.sizeof(val_border),
        )
    except Exception:
        pass
    return applied


def enable_windows_dark_titlebar(hwnd: int, *, dark: bool = False) -> bool:
    """Apply crisp native DWM title bar & Win11 rounded corners.

    Function name retained for backwards compatibility with existing callers/tests.
    """
    return apply_windows_titlebar_theme(hwnd, dark=dark)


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


def _lerp_hex(c1: str, c2: str, t: float) -> str:
    """Linearly interpolate between two #RRGGBB colors."""
    t = max(0.0, min(1.0, t))
    r1, g1, b1 = int(c1[1:3], 16), int(c1[3:5], 16), int(c1[5:7], 16)
    r2, g2, b2 = int(c2[1:3], 16), int(c2[3:5], 16), int(c2[5:7], 16)
    r = int(round(r1 + (r2 - r1) * t))
    g = int(round(g1 + (g2 - g1) * t))
    b = int(round(b1 + (b2 - b1) * t))
    return f"#{r:02x}{g:02x}{b:02x}"


# Dual Day / Night Palettes
# - Day ("light"): Airy, crisp modern studio light UI with hollow light-gray geometric motion
# - Night ("dark"): Modeled directly after Antigravity Desktop dark UI (#0B0C0F / #111216 / #15171D)
_THEMES: dict[str, dict[str, str]] = {
    "light": {
        "mode": "light",
        "bg": "#ffffff",
        "bg_soft": "#f4f6fa",
        "surface": "#ffffff",
        "well": "#eef1f6",
        "well_hover": "#e2e6ef",
        "border": "#e2e6ef",
        "border_hi": "#cbd2e0",
        "shadow_far": "#edf0f7",
        "shadow_mid": "#e1e5ef",
        "shadow_near": "#d2d8e6",
        "ink": "#111318",
        "ink_hover": "#252936",
        "ink_2": "#2d3240",
        "muted": "#646b7d",
        "dim": "#949cad",
        "white": "#ffffff",
        "btn_pri_bg": "#111318",
        "btn_pri_hover": "#262b38",
        "btn_pri_press": "#07080b",
        "btn_pri_fg": "#ffffff",
        "btn_pri_sheen": "#343a4c",
        "btn_sec_bg": "#ffffff",
        "btn_sec_hover": "#f6f8fc",
        "btn_sec_press": "#ebeff6",
        "btn_sec_border": "#dce1ec",
        "btn_sec_fg": "#242836",
        "btn_sec_fg_hover": "#111318",
        "seg_pill_bg": "#111318",
        "seg_pill_fg": "#ffffff",
        "seg_pill_shadow": "#ccd2df",
        "logo_bg": "#111318",
        "logo_fg": "#ffffff",
        "ok": "#16a34a",
        "warn_bg": "#fef3c7",
        "warn_fg": "#92400e",
        "err_bg": "#fee2e2",
        "err_fg": "#b91c1c",
        "msg_err_fg": "#991b1b",
        "scroll_thumb": "#cdd3e0",
        "scroll_active": "#8d96aa",
        "field_wave": "#e4e8f2",
        "poly_base": "#9ca3b5",
        "poly_active": "#475066",
        "poly_link": "#c5ccdc",
    },
    "dark": {
        "mode": "dark",
        "bg": "#111216",
        "bg_soft": "#0b0c0f",
        "surface": "#15171d",
        "well": "#1a1c24",
        "well_hover": "#232631",
        "border": "#232630",
        "border_hi": "#343948",
        "shadow_far": "#0b0c0f",
        "shadow_mid": "#0e1015",
        "shadow_near": "#14161e",
        "ink": "#f3f4f6",
        "ink_hover": "#ffffff",
        "ink_2": "#d1d5db",
        "muted": "#8e95a5",
        "dim": "#606678",
        "white": "#ffffff",
        "btn_pri_bg": "#eceef2",
        "btn_pri_hover": "#ffffff",
        "btn_pri_press": "#d4d8e2",
        "btn_pri_fg": "#0b0c0f",
        "btn_pri_sheen": "#ffffff",
        "btn_sec_bg": "#181a21",
        "btn_sec_hover": "#20232d",
        "btn_sec_press": "#13151b",
        "btn_sec_border": "#2a2e3b",
        "btn_sec_fg": "#d6dae3",
        "btn_sec_fg_hover": "#ffffff",
        "seg_pill_bg": "#eceef2",
        "seg_pill_fg": "#0b0c0f",
        "seg_pill_shadow": "#090a0d",
        "logo_bg": "#eceef2",
        "logo_fg": "#0b0c0f",
        "ok": "#34d399",
        "warn_bg": "#2e2412",
        "warn_fg": "#fbbf24",
        "err_bg": "#32161a",
        "err_fg": "#f87171",
        "msg_err_fg": "#fca5a5",
        "scroll_thumb": "#2c303d",
        "scroll_active": "#4a5064",
        "field_wave": "#1f222c",
        "poly_base": "#5b6275",
        "poly_active": "#c7d2fe",
        "poly_link": "#2c3140",
    },
}

# Kept as alias to default Day theme for backwards compatibility
_AG = _THEMES["light"]


def _build_poly_templates() -> list[tuple[list[tuple[float, float, float]], list[tuple[int, int]]]]:
    """Build 3D hollow wireframe polyhedra templates (triangles, rhombuses, pentagons)."""
    def _norm(vs: list[tuple[float, float, float]]) -> list[tuple[float, float, float]]:
        out: list[tuple[float, float, float]] = []
        for x, y, z in vs:
            m = math.sqrt(x * x + y * y + z * z) or 1.0
            out.append((x / m, y / m, z / m))
        return out

    # 1) Tetrahedron (triangles)
    tetra = (
        _norm([(1, 1, 1), (1, -1, -1), (-1, 1, -1), (-1, -1, 1)]),
        [(0, 1), (0, 2), (0, 3), (1, 2), (1, 3), (2, 3)],
    )
    # 2) Octahedron (triangles)
    octa = (
        _norm([(1, 0, 0), (-1, 0, 0), (0, 1, 0), (0, -1, 0), (0, 0, 1), (0, 0, -1)]),
        [(0, 2), (0, 3), (0, 4), (0, 5), (1, 2), (1, 3), (1, 4), (1, 5), (2, 4), (4, 3), (3, 5), (5, 2)],
    )
    # 3) Diamond / Rhombic Bipyramid (rhombus silhouettes)
    diamond = (
        _norm([(0, 1.4, 0), (0, -1.4, 0), (0.9, 0, 0), (0, 0, 0.9), (-0.9, 0, 0), (0, 0, -0.9)]),
        [(0, 2), (0, 3), (0, 4), (0, 5), (1, 2), (1, 3), (1, 4), (1, 5), (2, 3), (3, 4), (4, 5), (5, 2)],
    )
    # 4) Pentagonal Pyramid (pentagon + triangles)
    pp_v: list[tuple[float, float, float]] = [(0.0, 1.05, 0.0)]
    pp_e: list[tuple[int, int]] = []
    for i in range(5):
        a = i * math.tau / 5.0
        pp_v.append((math.cos(a), -0.5, math.sin(a)))
        pp_e.append((0, i + 1))
        pp_e.append((i + 1, ((i + 1) % 5) + 1))
    pent_pyr = (_norm(pp_v), pp_e)

    # 5) Pentagonal Antiprism (2 pentagons + 10 triangles)
    pa_v: list[tuple[float, float, float]] = []
    pa_e: list[tuple[int, int]] = []
    for i in range(5):
        a1 = i * math.tau / 5.0
        a2 = a1 + math.pi / 5.0
        pa_v.append((math.cos(a1) * 0.92, 0.56, math.sin(a1) * 0.92))
        pa_v.append((math.cos(a2) * 0.92, -0.56, math.sin(a2) * 0.92))
    for i in range(5):
        t0, t1 = i * 2, ((i + 1) % 5) * 2
        b0, b1 = i * 2 + 1, ((i + 1) % 5) * 2 + 1
        pa_e.extend([(t0, t1), (b0, b1), (t0, b0), (t1, b0)])
    pent_anti = (_norm(pa_v), pa_e)

    # 6) Rhombic Dodecahedron (12 pure rhombuses)
    rd_v: list[tuple[float, float, float]] = [
        (1, 0, 0), (-1, 0, 0), (0, 1, 0), (0, -1, 0), (0, 0, 1), (0, 0, -1),
        (0.5, 0.5, 0.5), (0.5, 0.5, -0.5), (0.5, -0.5, 0.5), (0.5, -0.5, -0.5),
        (-0.5, 0.5, 0.5), (-0.5, 0.5, -0.5), (-0.5, -0.5, 0.5), (-0.5, -0.5, -0.5),
    ]
    rd_e: list[tuple[int, int]] = []
    for i in range(6, 14):
        cx, cy, cz = rd_v[i]
        rd_e.append((i, 0 if cx > 0 else 1))
        rd_e.append((i, 2 if cy > 0 else 3))
        rd_e.append((i, 4 if cz > 0 else 5))
    rhombic_dodeca = (_norm(rd_v), rd_e)

    return [tetra, octa, diamond, pent_pyr, pent_anti, rhombic_dodeca]


_POLY_TEMPLATES = _build_poly_templates()


def _draw_rounded_rect(
    canvas: Any,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    r: float,
    **kwargs: Any,
) -> int:
    """Draw a smooth pill / rounded rectangle on a Tkinter Canvas."""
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
    return int(canvas.create_polygon(pts, smooth=True, splinesteps=20, **kwargs))


class _AntigravityPillButton:
    """Full-pill Google Antigravity button with floating anti-gravity hover lift,
    multi-layer soft shadow, light-sheen glide, and expanding click ripple."""

    def __init__(
        self,
        parent: Any,
        *,
        tk_mod: Any,
        text: str,
        command: Callable[[], None],
        parent_bg: str,
        variant: str = "white",  # "black" | "white" | "ghost"
        font: tuple[Any, ...] = ("Microsoft YaHei UI", 9),
        height: int = 36,
        padx: int = 18,
        shadow: bool = True,
        min_width: int = 0,
        theme: dict[str, str] | None = None,
    ) -> None:
        self._tk = tk_mod
        self._text = text
        self._command = command
        self._parent_bg = parent_bg
        self._variant = variant
        self._font = font
        self._height = height
        self._padx = padx
        self._radius = height / 2.0  # Full Antigravity pill shape!
        self._shadow = shadow
        self._min_width = min_width
        self._theme: dict[str, str] = theme or _THEMES["light"]

        self._hover_target = 0.0
        self._hover_t = 0.0
        self._press_t = 0.0
        self._pressed = False
        self._hovered = False
        self._sheen_x: float = -1.0
        self._ripple_t: float = -1.0
        self._ripple_cx: float = 0.0
        self._ripple_cy: float = 0.0

        pad_b = 7 if shadow else 3
        pad_t = 3 if shadow else 2
        pad_x_extra = 6 if shadow else 2
        self._pad_l = pad_x_extra // 2
        self._pad_t = pad_t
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

    def set_theme(self, theme: dict[str, str], parent_bg: str) -> None:
        self._theme = theme
        self._parent_bg = parent_bg
        self.widget.configure(bg=parent_bg)
        self._redraw()

    def step_animation(self) -> bool:
        dirty = False
        diff_h = self._hover_target - self._hover_t
        if abs(diff_h) > 0.006:
            self._hover_t += diff_h * 0.24
            dirty = True
        elif self._hover_t != self._hover_target:
            self._hover_t = self._hover_target
            dirty = True

        press_target = 1.0 if self._pressed else 0.0
        diff_p = press_target - self._press_t
        if abs(diff_p) > 0.01:
            self._press_t += diff_p * 0.36
            dirty = True
        elif self._press_t != press_target:
            self._press_t = press_target
            dirty = True

        if self._sheen_x >= 0.0:
            self._sheen_x += 0.075
            if self._sheen_x > 1.35:
                self._sheen_x = -1.0
            dirty = True

        if self._ripple_t >= 0.0:
            self._ripple_t += 0.085
            if self._ripple_t >= 1.0:
                self._ripple_t = -1.0
            dirty = True

        if dirty:
            self._redraw()
        return dirty

    def _redraw(self) -> None:
        c = self.widget
        c.delete("all")
        w = int(c.cget("width"))
        h = int(c.cget("height"))

        lift = -2.0 * self._hover_t + 2.2 * self._press_t
        x1 = self._pad_l + 1
        y1 = self._pad_t + lift
        x2 = w - self._pad_r - 1
        y2 = h - self._pad_b - 1 + lift
        r = (y2 - y1) / 2.0

        th = self._theme
        is_dark = th["mode"] == "dark"

        # Anti-gravity floating shadow beneath pill button
        if self._shadow:
            s_grow = self._hover_t * 1.6 - self._press_t * 1.8
            s1 = max(1.0, 1.8 + s_grow * 0.5)
            s2 = max(1.5, 3.6 + s_grow * 0.9)
            s3 = max(2.0, 5.4 + s_grow * 1.3)
            if is_dark:
                c_far = _lerp_hex(self._parent_bg, "#07080b", 0.55 + 0.25 * self._hover_t)
                c_mid = _lerp_hex(self._parent_bg, "#050608", 0.65 + 0.20 * self._hover_t)
                c_near = _lerp_hex(self._parent_bg, "#020203", 0.72 + 0.18 * self._hover_t)
            elif self._variant == "black":
                c_far = _lerp_hex(self._parent_bg, "#d4d8e2", 0.50 + 0.25 * self._hover_t)
                c_mid = _lerp_hex(self._parent_bg, "#b0b6c4", 0.55 + 0.25 * self._hover_t)
                c_near = _lerp_hex(self._parent_bg, "#848b99", 0.50 + 0.20 * self._hover_t)
            else:
                c_far = _lerp_hex(self._parent_bg, "#eaedf2", 0.65 + 0.25 * self._hover_t)
                c_mid = _lerp_hex(self._parent_bg, "#dadfe8", 0.60 + 0.25 * self._hover_t)
                c_near = _lerp_hex(self._parent_bg, "#c8ced9", 0.55 + 0.20 * self._hover_t)
            _draw_rounded_rect(c, x1 - 1, y1 + s3, x2 + 1, y2 + s3, r, fill=c_far, outline="")
            _draw_rounded_rect(c, x1, y1 + s2, x2, y2 + s2, r, fill=c_mid, outline="")
            _draw_rounded_rect(c, x1 + 0.5, y1 + s1, x2 - 0.5, y2 + s1, r, fill=c_near, outline="")

        if self._variant == "black":
            fill = _lerp_hex(th["btn_pri_bg"], th["btn_pri_hover"], self._hover_t * 0.78)
            if self._press_t > 0.1:
                fill = th["btn_pri_press"]
            outline = fill
            fg = th["btn_pri_fg"]
        elif self._variant == "ghost":
            fill = _lerp_hex(self._parent_bg, th["well"], self._hover_t)
            outline = _lerp_hex(self._parent_bg, th["border"], self._hover_t)
            fg = _lerp_hex(th["muted"], th["ink"], self._hover_t)
        else:
            fill = _lerp_hex(th["btn_sec_bg"], th["btn_sec_hover"], self._hover_t)
            if self._press_t > 0.1:
                fill = th["btn_sec_press"]
            outline = _lerp_hex(th["btn_sec_border"], th["border_hi"], self._hover_t * 0.85)
            fg = _lerp_hex(th["btn_sec_fg"], th["btn_sec_fg_hover"], self._hover_t)

        _draw_rounded_rect(c, x1, y1, x2, y2, r, fill=fill, outline=outline, width=1)

        # Diagonal specular sheen glide on primary pill hover
        if self._variant == "black" and 0.0 <= self._sheen_x <= 1.25:
            bw = x2 - x1
            sx = x1 + bw * self._sheen_x
            sw = 18
            sheen_pts = [
                max(x1 + r * 0.5, sx - sw), y2 - 2,
                min(x2 - r * 0.5, sx - sw + 11), y1 + 2,
                min(x2 - r * 0.5, sx + 11), y1 + 2,
                max(x1 + r * 0.5, sx), y2 - 2,
            ]
            c.create_polygon(sheen_pts, fill=th["btn_pri_sheen"], outline="")

        # Expanding ripple ring on click
        if 0.0 <= self._ripple_t < 1.0:
            max_r = max(x2 - x1, y2 - y1) * 0.6
            rad = 4.0 + max_r * (1.0 - (1.0 - self._ripple_t) ** 2)
            ring_col = _lerp_hex(th["btn_pri_fg"], fill, self._ripple_t) if self._variant == "black" else _lerp_hex(th["ink"], fill, self._ripple_t)
            rx1 = max(x1 + 3, self._ripple_cx - rad)
            ry1 = max(y1 + 3, self._ripple_cy - rad)
            rx2 = min(x2 - 3, self._ripple_cx + rad)
            ry2 = min(y2 - 3, self._ripple_cy + rad)
            if rx2 > rx1 and ry2 > ry1:
                c.create_oval(rx1, ry1, rx2, ry2, outline=ring_col, width=1.2)

        cx = (x1 + x2) / 2.0
        cy = (y1 + y2) / 2.0
        c.create_text(cx, cy, text=self._text, fill=fg, font=self._font)

    def _on_enter(self, _e: Any) -> None:
        self._hovered = True
        self._hover_target = 1.0
        if self._variant == "black":
            self._sheen_x = 0.0

    def _on_leave(self, _e: Any) -> None:
        self._hovered = False
        self._pressed = False
        self._hover_target = 0.0

    def _on_press(self, e: Any) -> None:
        self._pressed = True
        self._ripple_cx = float(getattr(e, "x", 0))
        self._ripple_cy = float(getattr(e, "y", 0))
        self._ripple_t = 0.0

    def _on_release(self, _e: Any) -> None:
        was_pressed = self._pressed
        self._pressed = False
        if was_pressed and self._hovered:
            self._command()


class _SlidingSegmentedControl:
    """Full-pill fluid segmented control where a jet-black pill glides smoothly between items."""

    def __init__(
        self,
        parent: Any,
        *,
        tk_mod: Any,
        items: list[tuple[str, str]],
        initial_key: str,
        on_change: Callable[[str], None],
        parent_bg: str,
        font: tuple[Any, ...] = ("Microsoft YaHei UI", 8),
        height: int = 32,
        padx: int = 13,
        theme: dict[str, str] | None = None,
    ) -> None:
        self._tk = tk_mod
        self._items = items
        self._on_change = on_change
        self._parent_bg = parent_bg
        self._font = font
        self._height = height
        self._padx = padx
        self._hover_idx: int = -1
        self._theme: dict[str, str] = theme or _THEMES["light"]

        from tkinter import font as tkfont

        f = tkfont.Font(font=font)
        self._rects: list[tuple[float, float, str, str]] = []
        cur_x = 4.0
        for key, label in items:
            w = max(46.0, float(f.measure(label)) + padx * 2)
            self._rects.append((cur_x, cur_x + w, key, label))
            cur_x += w + 2.0
        self._total_w = int(cur_x + 2.0)

        self._selected_idx = 0
        for i, (_, _, k, _) in enumerate(self._rects):
            if k == initial_key:
                self._selected_idx = i
                break

        x1, x2, _, _ = self._rects[self._selected_idx]
        self._pill_x1 = x1
        self._pill_x2 = x2
        self._target_x1 = x1
        self._target_x2 = x2

        self.widget = tk_mod.Canvas(
            parent,
            width=self._total_w,
            height=height + 4,
            bg=parent_bg,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        self._redraw()
        self.widget.bind("<Motion>", self._on_motion)
        self.widget.bind("<Leave>", self._on_leave)
        self.widget.bind("<Button-1>", self._on_click)

    def select(self, key: str, *, animate: bool = True) -> None:
        for i, (x1, x2, k, _) in enumerate(self._rects):
            if k == key:
                self._selected_idx = i
                self._target_x1 = x1
                self._target_x2 = x2
                if not animate:
                    self._pill_x1 = x1
                    self._pill_x2 = x2
                self._redraw()
                return

    def step_animation(self) -> bool:
        d1 = self._target_x1 - self._pill_x1
        d2 = self._target_x2 - self._pill_x2
        if abs(d1) > 0.35 or abs(d2) > 0.35:
            self._pill_x1 += d1 * 0.28
            self._pill_x2 += d2 * 0.28
            self._redraw()
            return True
        if self._pill_x1 != self._target_x1 or self._pill_x2 != self._target_x2:
            self._pill_x1 = self._target_x1
            self._pill_x2 = self._target_x2
            self._redraw()
            return True
        return False

    def set_theme(self, theme: dict[str, str], parent_bg: str) -> None:
        self._theme = theme
        self._parent_bg = parent_bg
        self.widget.configure(bg=parent_bg)
        self._redraw()

    def _redraw(self) -> None:
        c = self.widget
        c.delete("all")
        w = self._total_w
        h = self._height
        tr = h / 2.0
        th = self._theme

        # Full-pill recessed Antigravity track
        _draw_rounded_rect(c, 1, 2, w - 1, h + 2, tr, fill=th["well"], outline=th["border"], width=1)

        if 0 <= self._hover_idx < len(self._rects) and self._hover_idx != self._selected_idx:
            hx1, hx2, _, _ = self._rects[self._hover_idx]
            _draw_rounded_rect(c, hx1, 5, hx2, h - 1, (h - 6) / 2.0, fill=th["well_hover"], outline="")

        # Floating active pill with subtle shadow
        pr = (h - 5) / 2.0
        _draw_rounded_rect(c, self._pill_x1, 6, self._pill_x2, h + 1, pr, fill=th["seg_pill_shadow"], outline="")
        _draw_rounded_rect(c, self._pill_x1, 4, self._pill_x2, h - 1, pr, fill=th["seg_pill_bg"], outline=th["seg_pill_bg"], width=1)

        cy = (4 + h - 1) / 2.0
        for i, (x1, x2, _, label) in enumerate(self._rects):
            cx = (x1 + x2) / 2.0
            in_pill = self._pill_x1 <= cx <= self._pill_x2
            fg = th["seg_pill_fg"] if in_pill else (th["ink"] if i == self._hover_idx else th["muted"])
            c.create_text(cx, cy, text=label, fill=fg, font=self._font)

    def _hit_index(self, x: float) -> int:
        for i, (x1, x2, _, _) in enumerate(self._rects):
            if x1 <= x <= x2:
                return i
        return -1

    def _on_motion(self, e: Any) -> None:
        idx = self._hit_index(float(e.x))
        if idx != self._hover_idx:
            self._hover_idx = idx
            self._redraw()

    def _on_leave(self, _e: Any) -> None:
        if self._hover_idx != -1:
            self._hover_idx = -1
            self._redraw()

    def _on_click(self, e: Any) -> None:
        idx = self._hit_index(float(e.x))
        if idx >= 0:
            _, _, key, _ = self._rects[idx]
            self.select(key, animate=True)
            self._on_change(key)


class AgyBotDesktopWindow:
    """Solid Opaque Google Antigravity Style Desktop Console for Agy Chat Bot.

    Features pure opaque white surfaces, floating anti-gravity kinetic particle banner
    (gently drifting upward & reacting to pointer proximity), full-pill shadow buttons,
    and smooth sliding segmented log filters.
    """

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
        self._runtime_state = "starting"
        self._runtime_error = ""
        self._level_filter = "ALL"
        self._tag_filter = "all"
        self._search_var_text = ""
        self._search_has_placeholder = True

        # Theme state (default Day "light", persisted to desktop_ui_theme.json)
        self._theme_file = self._work_dir / "desktop_ui_theme.json"
        self._theme_mode = self._load_theme_pref()
        self._theme: dict[str, str] = _THEMES[self._theme_mode]

        # Track themed widget groups for instant live Day/Night switching
        self._w_bg: list[Any] = []
        self._w_bg_soft: list[Any] = []
        self._w_surface: list[Any] = []
        self._w_border_frames: list[Any] = []
        self._w_cards: list[tuple[Any, Any, Any, Any]] = []  # (outer, mid, rim, inner)
        self._w_lbl_dim_surface: list[Any] = []
        self._w_lbl_dim_bg: list[Any] = []

        # Antigravity 3D hollow wireframe polyhedra simulation state (top kinetic field)
        self._anim_phase = 0.0
        self._flow_boost = 0.0
        self._mouse_x = -999.0
        self._mouse_y = -999.0
        self._mouse_vx = 0.0
        self._mouse_vy = 0.0
        self._last_anim_ts = time.perf_counter()
        self._particles: list[dict[str, Any]] = []
        self._init_particles()

        self._anim_buttons: list[_AntigravityPillButton] = []
        self._anim_segments: list[_SlidingSegmentedControl] = []

        _enable_windows_dpi_awareness()
        self.root = tk.Tk()
        self.root.title(f"Antigravity · Agy Chat Bot  (PID {self._pid})")
        self._corner_radius = 18
        self._is_maximized = False
        self._restore_geom = ""
        self._last_rgn_size: tuple[int, int] = (0, 0)
        self._drag_offset: tuple[int, int] = (0, 0)
        self._resize_origin: tuple[int, int, int, int] = (0, 0, 0, 0)

        # Center initial window nicely on screen
        init_w, init_h = 1120, 720
        try:
            sw = self.root.winfo_screenwidth()
            sh = self.root.winfo_screenheight()
            ix = max(40, (sw - init_w) // 2)
            iy = max(30, (sh - init_h) // 2)
            self.root.geometry(f"{init_w}x{init_h}+{ix}+{iy}")
        except Exception:
            self.root.geometry(f"{init_w}x{init_h}")
        # Compact minsize so native Windows Aero Snap (half-screen drag / Win+Left/Right) works smoothly!
        self.root.minsize(680, 500)
        self.root.configure(bg=self._theme["bg_soft"])
        self.root.protocol("WM_DELETE_WINDOW", self._handle_close_request)

        # Always use a real native OS window (NO overrideredirect / NO SetWindowRgn clipping!)
        # so Windows 11 DWM renders crisp hardware-antialiased rounded corners and native Aero Snap works 100%.
        self._frameless = False

        # Explicitly 100% solid opaque (NO transparency!)
        with contextlib.suppress(Exception):
            self.root.attributes("-alpha", 1.0)

        self._icon_img = self._build_window_icon()
        if self._icon_img is not None:
            with contextlib.suppress(Exception):
                self.root.iconphoto(True, self._icon_img)

        self._setup_styles()
        self._build_ui()

        self.root.update_idletasks()
        self._native_hwnd = self._resolve_native_hwnd()
        if self._native_hwnd:
            apply_windows_titlebar_theme(self._native_hwnd, dark=(self._theme_mode == "dark"))

        self.root.bind("<Configure>", self._on_root_configure)

        self._schedule_log_poll()
        self._schedule_status_poll()
        self._schedule_anim_frame()

    def _load_theme_pref(self) -> str:
        try:
            if self._theme_file.exists():
                raw = json.loads(self._theme_file.read_text(encoding="utf-8"))
                mode = str(raw.get("theme") or "").strip().lower()
                if mode in _THEMES:
                    return mode
        except Exception:
            pass
        return "light"

    def _save_theme_pref(self, mode: str) -> None:
        with contextlib.suppress(Exception):
            self._theme_file.parent.mkdir(parents=True, exist_ok=True)
            self._theme_file.write_text(json.dumps({"theme": mode}, indent=2), encoding="utf-8")

    def toggle_theme(self) -> None:
        next_mode = "dark" if self._theme_mode == "light" else "light"
        self.apply_theme(next_mode)

    def apply_theme(self, mode: str) -> None:
        if mode not in _THEMES:
            return
        self._theme_mode = mode
        self._theme = _THEMES[mode]
        self._save_theme_pref(mode)
        th = self._theme

        self.root.configure(bg=th["bg_soft"])
        self._setup_styles()

        for w in self._w_bg:
            with contextlib.suppress(Exception):
                w.configure(bg=th["bg"])
        for w in self._w_bg_soft:
            with contextlib.suppress(Exception):
                w.configure(bg=th["bg_soft"])
        for w in self._w_surface:
            with contextlib.suppress(Exception):
                w.configure(bg=th["surface"])
        for w in self._w_border_frames:
            with contextlib.suppress(Exception):
                w.configure(bg=th["border"])
        for outer, mid, rim, inner in self._w_cards:
            with contextlib.suppress(Exception):
                outer.configure(bg=th["shadow_far"])
                mid.configure(bg=th["shadow_mid"])
                rim.configure(bg=th["border"])
                inner.configure(bg=th["surface"])
        for lbl in self._w_lbl_dim_surface:
            with contextlib.suppress(Exception):
                lbl.configure(bg=th["surface"], fg=th["dim"])
        for lbl in self._w_lbl_dim_bg:
            with contextlib.suppress(Exception):
                lbl.configure(bg=th["bg"], fg=th["dim"])

        self._draw_logo_emblem()
        self._lbl_brand.configure(bg=th["bg"], fg=th["ink"])
        self._pill_wrap.configure(bg=th["well"], highlightbackground=th["border"])
        self._pulse_cv.configure(bg=th["well"])
        self._status_pill.configure(bg=th["well"], fg=th["ink"] if self._runtime_state in ("running", "error") else th["muted"])
        self._sub_meta.configure(bg=th["bg"], fg=th["muted"])

        self._btn_theme.set_text("日间 ☀" if mode == "dark" else "夜间 ☾")
        for btn in self._anim_buttons:
            btn.set_theme(th, th["bg"])
        for seg in self._anim_segments:
            seg.set_theme(th, th["bg"])

        self._field_cv.configure(bg=th["bg"])
        self._lbl_url.configure(bg=th["surface"], fg=th["ink"])
        self._lbl_model.configure(bg=th["surface"], fg=th["ink_2"])
        self._lbl_platforms.configure(bg=th["surface"], fg=th["ink"])
        self._lbl_ext.configure(bg=th["surface"], fg=th["muted"])

        search_bg = th["well"] if self._search_has_placeholder else th["surface"]
        self._search_wrap.configure(bg=search_bg, highlightbackground=th["border"])
        self._search_entry.configure(
            bg=search_bg,
            fg=th["dim"] if self._search_has_placeholder else th["ink"],
            insertbackground=th["ink"],
        )

        self._log_text.configure(
            bg=th["surface"],
            fg=th["ink_2"],
            insertbackground=th["ink"],
            selectbackground=th["ink"],
            selectforeground=th["bg"],
        )
        self._apply_log_tags()
        self._ctx_menu.configure(
            bg=th["surface"],
            fg=th["ink"],
            activebackground=th["ink"],
            activeforeground=th["bg"],
        )

        hwnd = self._native_hwnd or self._resolve_native_hwnd()
        if hwnd:
            self._native_hwnd = hwnd
            apply_windows_titlebar_theme(hwnd, dark=(mode == "dark"))

        self._draw_antigravity_field(0.0)

    def _resolve_native_hwnd(self) -> int:
        if os.name != "nt":
            return 0
        try:
            wid = self.root.winfo_id()
            parent = ctypes.windll.user32.GetParent(ctypes.c_void_p(wid))
            return int(parent or wid)
        except Exception:
            return 0

    def _sync_window_region(self, *, force: bool = False) -> None:
        if not self._frameless:
            return
        w = self.root.winfo_width()
        h = self.root.winfo_height()
        if w <= 1 or h <= 1:
            return
        if not force and (w, h) == self._last_rgn_size:
            return
        self._last_rgn_size = (w, h)
        hwnd = self._native_hwnd or self._resolve_native_hwnd()
        if hwnd:
            self._native_hwnd = hwnd
            r = 0 if self._is_maximized else self._corner_radius
            apply_windows_rounded_region(hwnd, w, h, radius=r)

    def _on_root_configure(self, _e: Any) -> None:
        self._sync_window_region(force=False)

    def _start_drag(self, e: Any) -> None:
        if self._is_maximized:
            return
        self._drag_offset = (int(e.x_root - self.root.winfo_x()), int(e.y_root - self.root.winfo_y()))

    def _do_drag(self, e: Any) -> None:
        if self._is_maximized:
            return
        nx = int(e.x_root - self._drag_offset[0])
        ny = int(e.y_root - self._drag_offset[1])
        self.root.geometry(f"+{nx}+{ny}")

    def _minimize_window(self) -> None:
        if self._frameless and os.name == "nt":
            hwnd = self._native_hwnd or self._resolve_native_hwnd()
            if hwnd:
                # SW_MINIMIZE = 6 works seamlessly with WS_EX_APPWINDOW + overrideredirect
                ctypes.windll.user32.ShowWindow(ctypes.c_void_p(hwnd), 6)
                return
        with contextlib.suppress(Exception):
            self.root.iconify()

    def _toggle_maximize(self) -> None:
        if self._is_maximized:
            self._is_maximized = False
            if self._restore_geom:
                self.root.geometry(self._restore_geom)
            self._btn_win_max.set_text("□")
            self.root.update_idletasks()
            self._sync_window_region(force=True)
            return

        self._restore_geom = self.root.geometry()
        self._is_maximized = True
        wa = _get_windows_work_area()
        if wa is not None:
            lx, ty, ww, wh = wa
            self.root.geometry(f"{ww}x{wh}+{lx}+{ty}")
        else:
            sw = self.root.winfo_screenwidth()
            sh = self.root.winfo_screenheight()
            self.root.geometry(f"{sw}x{sh}+0+0")
        self._btn_win_max.set_text("❐")
        self.root.update_idletasks()
        self._sync_window_region(force=True)

    def _start_resize(self, e: Any) -> None:
        if self._is_maximized:
            return
        self._resize_origin = (int(e.x_root), int(e.y_root), self.root.winfo_width(), self.root.winfo_height())

    def _do_resize(self, e: Any) -> None:
        if self._is_maximized:
            return
        ox, oy, ow, oh = self._resize_origin
        nw = max(860, ow + int(e.x_root - ox))
        nh = max(540, oh + int(e.y_root - oy))
        self.root.geometry(f"{nw}x{nh}")
        self._sync_window_region(force=False)

    def _init_particles(self) -> None:
        """Seed 3D hollow wireframe polyhedra (triangles, rhombuses, pentagons) that gently rise against gravity."""
        rng = random.Random(42)
        self._particles = []
        for i in range(26):
            tpl_idx = i % len(_POLY_TEMPLATES)
            depth = rng.uniform(0.55, 1.0)
            self._particles.append(
                {
                    "tpl": tpl_idx,
                    "nx": rng.random(),
                    "y": rng.uniform(2.0, 40.0),
                    "ox": 0.0,
                    "oy": 0.0,
                    "ovx": 0.0,
                    "ovy": 0.0,
                    "vy": rng.uniform(7.5, 15.0) * (0.7 + depth * 0.4),
                    "sway_amp": rng.uniform(0.002, 0.006),
                    "sway_freq": rng.uniform(0.4, 0.9),
                    "size": rng.uniform(4.8, 8.2) * (0.8 + depth * 0.28),
                    "phase": rng.uniform(0.0, math.tau),
                    "rx": rng.uniform(0.0, math.tau),
                    "ry": rng.uniform(0.0, math.tau),
                    "rz": rng.uniform(0.0, math.tau),
                    "vrx": rng.uniform(-0.7, 0.7),
                    "vry": rng.uniform(-0.85, 0.85),
                    "vrz": rng.uniform(-0.45, 0.45),
                    "spin_boost": 0.0,
                    "excite": 0.0,
                    "depth": depth,
                }
            )

    def _build_window_icon(self) -> Any:
        """Draw crisp 32x32 Antigravity 'A' arch icon (pure black on white)."""
        tk = self._tk
        try:
            size = 32
            img = tk.PhotoImage(width=size, height=size)
            img.put("#121317", to=(0, 0, size, size))
            cx = 15.5
            for y in range(6, 26):
                t = (y - 6) / 19.0
                outer_half = 1.5 + 8.8 * (t ** 1.15)
                inner_half = max(0.0, (t - 0.44) * 10.6) if t > 0.44 else -1.0
                for x in range(5, 27):
                    dx = abs(x - cx)
                    if dx <= outer_half and (inner_half < 0 or dx >= inner_half):
                        img.put("#ffffff", (x, y))
            return img
        except Exception:
            return None

    def _setup_styles(self) -> None:
        ttk = self._ttk
        th = self._theme
        style = ttk.Style(self.root)
        with contextlib.suppress(Exception):
            style.theme_use("clam")
        with contextlib.suppress(Exception):
            style.layout(
                "AG.Vertical.TScrollbar",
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
            "AG.Vertical.TScrollbar",
            background=th["scroll_thumb"],
            troughcolor=th["surface"],
            bordercolor=th["surface"],
            lightcolor=th["scroll_thumb"],
            darkcolor=th["scroll_thumb"],
            relief="flat",
            width=8,
        )
        style.map(
            "AG.Vertical.TScrollbar",
            background=[("active", th["scroll_active"]), ("pressed", th["ink"])],
        )

    def _draw_logo_emblem(self) -> None:
        th = self._theme
        logo_cv = self._logo_cv
        logo_cv.configure(bg=th["bg"])
        logo_cv.delete("all")
        _draw_rounded_rect(logo_cv, 4, 7, 42, 45, 13, fill=th["shadow_mid"], outline="")
        _draw_rounded_rect(logo_cv, 3, 5, 41, 43, 13, fill=th["shadow_near"], outline="")
        _draw_rounded_rect(logo_cv, 2, 2, 40, 40, 13, fill=th["logo_bg"], outline=th["logo_bg"], width=1)
        logo_cv.create_polygon(
            21, 9,
            31, 32,
            26, 32,
            21, 22,
            16, 32,
            11, 32,
            fill=th["logo_fg"],
            smooth=False,
        )

    def _apply_log_tags(self) -> None:
        th = self._theme
        self._log_text.tag_configure("ts", foreground=th["dim"])
        self._log_text.tag_configure("lvl_info", foreground=th["muted"], font=("Consolas", 9, "bold"))
        self._log_text.tag_configure("lvl_warn", foreground=th["warn_fg"], background=th["warn_bg"], font=("Consolas", 9, "bold"))
        self._log_text.tag_configure("lvl_err", foreground=th["err_fg"], background=th["err_bg"], font=("Consolas", 9, "bold"))
        self._log_text.tag_configure("logger", foreground=th["muted"])
        self._log_text.tag_configure("msg_info", foreground=th["ink_2"])
        self._log_text.tag_configure("msg_emph", foreground=th["ink"], font=("Consolas", 9, "bold"))
        self._log_text.tag_configure("msg_warn", foreground=th["warn_fg"])
        self._log_text.tag_configure("msg_err", foreground=th["msg_err_fg"], font=("Consolas", 9, "bold"))

    def _make_ag_card(self, parent: Any, *, padx: int = 16, pady: int = 9) -> tuple[Any, Any]:
        """Build a crisp elevated Antigravity card (adapts automatically to Day/Night)."""
        tk = self._tk
        th = self._theme
        outer = tk.Frame(parent, bg=th["shadow_far"])
        mid = tk.Frame(outer, bg=th["shadow_mid"])
        mid.pack(fill="both", expand=True, padx=(0, 1), pady=(0, 2))
        rim = tk.Frame(mid, bg=th["border"], padx=1, pady=1)
        rim.pack(fill="both", expand=True, padx=(0, 1), pady=(0, 1))
        inner = tk.Frame(rim, bg=th["surface"], padx=padx, pady=pady)
        inner.pack(fill="both", expand=True)
        self._w_cards.append((outer, mid, rim, inner))
        return outer, inner

    def _build_ui(self) -> None:
        tk = self._tk
        ttk = self._ttk
        th = self._theme

        # Main window container (native OS border & DWM rounded corners — zero clipping!)
        shell = tk.Frame(self.root, bg=th["bg_soft"])
        shell.pack(fill="both", expand=True)
        self._w_bg_soft.append(shell)

        # ===== 1. Crisp Antigravity Header =====
        header = tk.Frame(shell, bg=th["bg"], padx=22, pady=13)
        header.pack(fill="x")
        self._w_bg.append(header)

        left_hdr = tk.Frame(header, bg=th["bg"])
        left_hdr.pack(side="left", fill="y")
        self._w_bg.append(left_hdr)

        # Iconic Antigravity rounded-squircle emblem with soft floating shadow
        self._logo_cv = tk.Canvas(left_hdr, width=46, height=46, bg=th["bg"], highlightthickness=0)
        self._logo_cv.pack(side="left", padx=(0, 14))
        self._draw_logo_emblem()

        title_col = tk.Frame(left_hdr, bg=th["bg"])
        title_col.pack(side="left")
        self._w_bg.append(title_col)

        title_row = tk.Frame(title_col, bg=th["bg"])
        title_row.pack(anchor="w")
        self._w_bg.append(title_row)

        self._lbl_brand = tk.Label(
            title_row,
            text="Agy Chat Bot",
            bg=th["bg"],
            fg=th["ink"],
            font=("Microsoft YaHei UI", 14, "bold"),
        )
        self._lbl_brand.pack(side="left")

        # Antigravity minimal pill badge with breathing sonar pulse dot
        pill_wrap = tk.Frame(
            title_row,
            bg=th["well"],
            highlightbackground=th["border"],
            highlightthickness=1,
            padx=10,
            pady=3,
        )
        pill_wrap.pack(side="left", padx=(12, 0))
        self._pill_wrap = pill_wrap
        self._pulse_cv = tk.Canvas(pill_wrap, width=16, height=16, bg=th["well"], highlightthickness=0)
        self._pulse_cv.pack(side="left", padx=(0, 4))
        self._status_pill = tk.Label(
            pill_wrap,
            text="启动中",
            bg=th["well"],
            fg=th["ink"],
            font=("Microsoft YaHei UI", 8, "bold"),
        )
        self._status_pill.pack(side="left")

        self._sub_meta = tk.Label(
            title_col,
            text=f"ANTIGRAVITY ENGINE  ·  PID {self._pid}  ·  运行 00:00:00",
            bg=th["bg"],
            fg=th["muted"],
            font=("Consolas", 9),
        )
        self._sub_meta.pack(anchor="w", pady=(3, 0))

        # Full-Pill Floating Antigravity Action Buttons
        right_hdr = tk.Frame(header, bg=th["bg"])
        right_hdr.pack(side="right", fill="y", pady=(2, 0))
        self._w_bg.append(right_hdr)

        self._btn_theme = _AntigravityPillButton(
            right_hdr,
            tk_mod=tk,
            text="日间 ☀" if self._theme_mode == "dark" else "夜间 ☾",
            command=self.toggle_theme,
            parent_bg=th["bg"],
            variant="ghost",
            font=("Microsoft YaHei UI", 8, "bold"),
            height=34,
            padx=13,
            shadow=False,
            theme=th,
        )
        self._btn_theme.widget.pack(side="left", padx=(0, 8))

        self._btn_open_webui = _AntigravityPillButton(
            right_hdr,
            tk_mod=tk,
            text="进入 WebUI  ↗",
            command=self._open_webui,
            parent_bg=th["bg"],
            variant="black",
            font=("Microsoft YaHei UI", 9, "bold"),
            height=34,
            padx=18,
            shadow=True,
            theme=th,
        )
        self._btn_open_webui.widget.pack(side="left", padx=(0, 8))

        self._btn_copy_url = _AntigravityPillButton(
            right_hdr,
            tk_mod=tk,
            text="复制地址",
            command=self._copy_webui_url,
            parent_bg=th["bg"],
            variant="white",
            height=34,
            padx=14,
            shadow=True,
            min_width=84,
            theme=th,
        )
        self._btn_copy_url.widget.pack(side="left", padx=(0, 8))

        self._btn_open_dir = _AntigravityPillButton(
            right_hdr,
            tk_mod=tk,
            text="日志目录",
            command=self._open_log_dir,
            parent_bg=th["bg"],
            variant="white",
            height=34,
            padx=14,
            shadow=True,
            theme=th,
        )
        self._btn_open_dir.widget.pack(side="left", padx=(0, 8))

        self._btn_stop = _AntigravityPillButton(
            right_hdr,
            tk_mod=tk,
            text="停止退出",
            command=self._handle_close_request,
            parent_bg=th["bg"],
            variant="white",
            height=34,
            padx=14,
            shadow=True,
            theme=th,
        )
        self._btn_stop.widget.pack(side="left")

        self._anim_buttons.extend([self._btn_theme, self._btn_open_webui, self._btn_copy_url, self._btn_open_dir, self._btn_stop])

        # ===== Interactive 3D Anti-Gravity Wireframe Polyhedra Horizon Band =====
        self._field_cv = tk.Canvas(shell, height=40, bg=th["bg"], highlightthickness=0, bd=0)
        self._field_cv.pack(fill="x")
        self._field_cv.bind("<Motion>", self._on_field_motion)
        self._field_cv.bind("<Leave>", self._on_field_leave)
        sep1 = tk.Frame(shell, bg=th["border"], height=1)
        sep1.pack(fill="x")
        self._w_border_frames.append(sep1)

        # ===== 2. Airy Antigravity Elevated Status Cards =====
        strip = tk.Frame(shell, bg=th["bg_soft"], padx=22, pady=12)
        strip.pack(fill="x")
        self._w_bg_soft.append(strip)

        url_wrap, url_box = self._make_ag_card(strip, padx=14, pady=8)
        url_wrap.pack(side="left", padx=(0, 12))
        lbl_url_k = tk.Label(url_box, text="WEBUI", bg=th["surface"], fg=th["dim"], font=("Consolas", 8, "bold"))
        lbl_url_k.pack(side="left", padx=(0, 8))
        self._w_lbl_dim_surface.append(lbl_url_k)
        self._lbl_url = tk.Label(
            url_box,
            text=self._webui_url,
            bg=th["surface"],
            fg=th["ink"],
            font=("Consolas", 9, "underline"),
            cursor="hand2",
        )
        self._lbl_url.pack(side="left")
        self._lbl_url.bind("<Button-1>", lambda _e: self._open_webui())
        self._lbl_url.bind("<Enter>", lambda _e: self._lbl_url.configure(fg=self._theme["muted"]))
        self._lbl_url.bind("<Leave>", lambda _e: self._lbl_url.configure(fg=self._theme["ink"]))

        model_wrap, model_box = self._make_ag_card(strip, padx=14, pady=8)
        model_wrap.pack(side="left", padx=(0, 12))
        lbl_model_k = tk.Label(model_box, text="MODEL", bg=th["surface"], fg=th["dim"], font=("Consolas", 8, "bold"))
        lbl_model_k.pack(side="left", padx=(0, 8))
        self._w_lbl_dim_surface.append(lbl_model_k)
        self._lbl_model = tk.Label(model_box, text="-", bg=th["surface"], fg=th["ink_2"], font=("Consolas", 9))
        self._lbl_model.pack(side="left")

        plat_wrap, plat_box = self._make_ag_card(strip, padx=14, pady=8)
        plat_wrap.pack(side="left", fill="x", expand=True)
        lbl_plat_k = tk.Label(plat_box, text="CLIENTS", bg=th["surface"], fg=th["dim"], font=("Consolas", 8, "bold"))
        lbl_plat_k.pack(side="left", padx=(0, 8))
        self._w_lbl_dim_surface.append(lbl_plat_k)
        self._lbl_platforms = tk.Label(
            plat_box,
            text="等待连接...",
            bg=th["surface"],
            fg=th["ink"],
            font=("Microsoft YaHei UI", 9, "bold"),
            anchor="w",
        )
        self._lbl_platforms.pack(side="left", fill="x", expand=True)

        self._lbl_ext = tk.Label(
            plat_box,
            text="",
            bg=th["surface"],
            fg=th["muted"],
            font=("Microsoft YaHei UI", 8),
        )
        self._lbl_ext.pack(side="right", padx=(10, 0))

        # ===== 3. Full-Pill Sliding Filter Toolbar =====
        toolbar = tk.Frame(shell, bg=th["bg"], padx=22, pady=9)
        toolbar.pack(fill="x")
        self._w_bg.append(toolbar)
        sep2 = tk.Frame(shell, bg=th["border"], height=1)
        sep2.pack(fill="x")
        self._w_border_frames.append(sep2)

        self._seg_level = _SlidingSegmentedControl(
            toolbar,
            tk_mod=tk,
            items=[("ALL", "全部"), ("INFO", "INFO"), ("WARNING", "WARN"), ("ERROR", "ERROR")],
            initial_key="ALL",
            on_change=self._set_level_filter,
            parent_bg=th["bg"],
            font=("Consolas", 8, "bold"),
            height=30,
            padx=12,
            theme=th,
        )
        self._seg_level.widget.pack(side="left", padx=(0, 10))

        self._seg_tag = _SlidingSegmentedControl(
            toolbar,
            tk_mod=tk,
            items=[("all", "全部标签"), ("tool", "工具"), ("mcp", "MCP"), ("subagent", "子代理"), ("plugin", "插件")],
            initial_key="all",
            on_change=self._set_tag_filter,
            parent_bg=th["bg"],
            font=("Microsoft YaHei UI", 8),
            height=30,
            padx=11,
            theme=th,
        )
        self._seg_tag.widget.pack(side="left")

        self._anim_segments.extend([self._seg_level, self._seg_tag])

        right_tb = tk.Frame(toolbar, bg=th["bg"])
        right_tb.pack(side="right")
        self._w_bg.append(right_tb)

        search_wrap = tk.Frame(
            right_tb,
            bg=th["well"],
            highlightbackground=th["border"],
            highlightthickness=1,
            padx=12,
            pady=4,
        )
        search_wrap.pack(side="left", padx=(0, 8))
        self._search_wrap = search_wrap
        self._search_var = tk.StringVar(value=self._SEARCH_PLACEHOLDER)
        self._search_entry = tk.Entry(
            search_wrap,
            textvariable=self._search_var,
            bg=th["well"],
            fg=th["dim"],
            insertbackground=th["ink"],
            relief="flat",
            bd=0,
            font=("Microsoft YaHei UI", 8),
            width=18,
        )
        self._search_entry.pack(side="left", ipady=2)
        self._search_entry.bind("<FocusIn>", self._on_search_focus_in)
        self._search_entry.bind("<FocusOut>", self._on_search_focus_out)
        self._search_var.trace_add("write", lambda *_: self._on_search_changed())

        self._btn_autoscroll = _AntigravityPillButton(
            right_tb,
            tk_mod=tk,
            text="滚底: 开",
            command=self._toggle_autoscroll,
            parent_bg=th["bg"],
            variant="white",
            font=("Microsoft YaHei UI", 8),
            height=30,
            padx=12,
            shadow=True,
            theme=th,
        )
        self._btn_autoscroll.widget.pack(side="left", padx=(0, 6))

        self._btn_pause = _AntigravityPillButton(
            right_tb,
            tk_mod=tk,
            text="暂停",
            command=self._toggle_pause,
            parent_bg=th["bg"],
            variant="white",
            font=("Microsoft YaHei UI", 8),
            height=30,
            padx=12,
            shadow=True,
            theme=th,
        )
        self._btn_pause.widget.pack(side="left", padx=(0, 6))

        self._btn_clear = _AntigravityPillButton(
            right_tb,
            tk_mod=tk,
            text="清空",
            command=self._clear_log_view,
            parent_bg=th["bg"],
            variant="ghost",
            font=("Microsoft YaHei UI", 8),
            height=30,
            padx=12,
            shadow=False,
            theme=th,
        )
        self._btn_clear.widget.pack(side="left")

        self._anim_buttons.extend([self._btn_autoscroll, self._btn_pause, self._btn_clear])

        # ===== 4. Clean Opaque Footer (packed before expanding log card) =====
        footer = tk.Frame(shell, bg=th["bg"], padx=22, pady=8)
        footer.pack(fill="x", side="bottom")
        self._w_bg.append(footer)
        sep3 = tk.Frame(shell, bg=th["border"], height=1)
        sep3.pack(fill="x", side="bottom")
        self._w_border_frames.append(sep3)

        log_hint = str(self._log_file_path) if self._log_file_path else str(self._work_dir / "bot.log")
        self._lbl_footer_left = tk.Label(
            footer,
            text=f"LOG  {log_hint}",
            bg=th["bg"],
            fg=th["dim"],
            font=("Consolas", 8),
        )
        self._lbl_footer_left.pack(side="left")
        self._w_lbl_dim_bg.append(self._lbl_footer_left)

        self._lbl_footer_right = tk.Label(
            footer,
            text="支持系统边缘半屏吸附  ·  最小化可后台常驻  ·  关闭将安全停止服务",
            bg=th["bg"],
            fg=th["dim"],
            font=("Microsoft YaHei UI", 8),
        )
        self._lbl_footer_right.pack(side="right")
        self._w_lbl_dim_bg.append(self._lbl_footer_right)

        # ===== 5. Elevated Log Console Card =====
        log_outer = tk.Frame(shell, bg=th["bg_soft"], padx=22, pady=13)
        log_outer.pack(fill="both", expand=True)
        self._w_bg_soft.append(log_outer)

        log_sh1, text_frame = self._make_ag_card(log_outer, padx=0, pady=0)
        log_sh1.pack(fill="both", expand=True)

        self._log_text = tk.Text(
            text_frame,
            bg=th["surface"],
            fg=th["ink_2"],
            insertbackground=th["ink"],
            selectbackground=th["ink"],
            selectforeground=th["bg"],
            relief="flat",
            bd=0,
            wrap="word",
            font=("Consolas", 9),
            padx=18,
            pady=14,
            spacing1=3,
            spacing3=3,
            state="disabled",
            undo=False,
        )
        scrollbar = ttk.Scrollbar(
            text_frame,
            orient="vertical",
            command=self._log_text.yview,
            style="AG.Vertical.TScrollbar",
        )
        self._log_text.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y", padx=(0, 3), pady=8)
        self._log_text.pack(side="left", fill="both", expand=True)

        self._apply_log_tags()

        self._ctx_menu = tk.Menu(
            self.root,
            tearoff=0,
            bg=th["surface"],
            fg=th["ink"],
            activebackground=th["ink"],
            activeforeground=th["bg"],
        )
        self._ctx_menu.add_command(label="复制选中内容", command=self._copy_selected_log)
        self._ctx_menu.add_command(label="清空显示（不影响日志文件）", command=self._clear_log_view)
        self._log_text.bind("<Button-3>", lambda e: self._ctx_menu.tk_popup(e.x_root, e.y_root))

    def _on_field_motion(self, e: Any) -> None:
        nx, ny = float(e.x), float(e.y)
        if self._mouse_x > -100:
            self._mouse_vx = self._mouse_vx * 0.5 + max(-32.0, min(32.0, nx - self._mouse_x)) * 0.5
            self._mouse_vy = self._mouse_vy * 0.5 + max(-32.0, min(32.0, ny - self._mouse_y)) * 0.5
        self._mouse_x = nx
        self._mouse_y = ny

    def _on_field_leave(self, _e: Any) -> None:
        self._mouse_x = -999.0
        self._mouse_y = -999.0
        self._mouse_vx = 0.0
        self._mouse_vy = 0.0

    def _draw_antigravity_field(self, dt: float = 0.024) -> None:
        """Render the breathing status dot and interactive 3D hollow wireframe polyhedra horizon field."""
        th = self._theme
        # 1. Breathing Antigravity sonar pulse dot
        pc = self._pulse_cv
        pc.delete("all")
        if self._runtime_state == "running":
            ring_t = (self._anim_phase * 0.42) % 1.0
            ring_r = 3.0 + 4.8 * ring_t
            dot_col = th["ok"]
            ring_col = _lerp_hex(dot_col, th["well"], ring_t ** 0.72)
            pc.create_oval(8 - ring_r, 8 - ring_r, 8 + ring_r, 8 + ring_r, outline=ring_col, width=1.2)
            pc.create_oval(5.2, 5.2, 10.8, 10.8, fill=dot_col, outline="")
        elif self._runtime_state == "starting":
            blink = 0.5 + 0.5 * math.sin(self._anim_phase * 3.0)
            pc.create_oval(5.2, 5.2, 10.8, 10.8, fill=_lerp_hex(th["dim"], th["ink"], blink), outline="")
        else:
            pc.create_oval(5.2, 5.2, 10.8, 10.8, outline=th["err_fg"], width=1.4, fill=th["well"])

        # 2. Interactive 3D hollow wireframe polyhedra rising against gravity
        fc = self._field_cv
        w = fc.winfo_width()
        if w < 60:
            return
        fc.delete("all")
        h = 40.0
        boost = 1.0 + self._flow_boost * 2.0

        # Subtle horizon sine wave
        pts: list[float] = []
        step = max(22, w // 42)
        for x in range(0, w + step, step):
            nx = x / max(1.0, float(w))
            y = h * 0.56 + math.sin(nx * math.tau * 1.5 + self._anim_phase * 0.9) * (2.6 + self._flow_boost * 2.2)
            pts.extend((float(x), y))
        if len(pts) >= 4:
            fc.create_line(*pts, fill=th["field_wave"], width=1.1, smooth=True)

        damp_vel = math.exp(-3.8 * dt) if dt > 0 else 1.0
        damp_pos = math.exp(-2.6 * dt) if dt > 0 else 1.0
        damp_spin = math.exp(-3.0 * dt) if dt > 0 else 1.0
        damp_excite = math.exp(-4.0 * dt) if dt > 0 else 1.0
        if dt > 0:
            p_dec = math.exp(-9.0 * dt)
            self._mouse_vx *= p_dec
            self._mouse_vy *= p_dec

        excited_pts: list[tuple[float, float, float]] = []
        for p in self._particles:
            if dt > 0:
                p["y"] = float(p["y"]) - float(p["vy"]) * boost * dt
                if float(p["y"]) < -10.0:
                    p["y"] = h + 10.0
                    p["ox"] = 0.0
                    p["oy"] = 0.0
                    p["ovx"] = 0.0
                    p["ovy"] = 0.0

                base_x = (float(p["nx"]) + math.sin(self._anim_phase * float(p["sway_freq"]) + float(p["phase"])) * float(p["sway_amp"])) % 1.0 * w
                cur_x = base_x + float(p["ox"])
                cur_y = float(p["y"]) + float(p["oy"])

                if self._mouse_x > -100:
                    dx = cur_x - self._mouse_x
                    dy = cur_y - self._mouse_y
                    dist = math.hypot(dx, dy)
                    if 0.8 < dist < 96.0:
                        fall = 1.0 - dist / 96.0
                        sm = fall * fall * (3.0 - 2.0 * fall)
                        rep = 120.0 * sm * dt
                        p["ovx"] = float(p["ovx"]) + (dx / dist) * rep + self._mouse_vx * sm * 1.8 * dt
                        p["ovy"] = float(p["ovy"]) + (dy / dist) * rep + self._mouse_vy * sm * 1.8 * dt
                        p["spin_boost"] = min(3.2, float(p["spin_boost"]) + sm * 4.0 * dt)
                        p["excite"] = max(float(p["excite"]), sm)

                p["ox"] = (float(p["ox"]) + float(p["ovx"]) * dt) * damp_pos
                p["oy"] = (float(p["oy"]) + float(p["ovy"]) * dt) * damp_pos
                p["ovx"] = float(p["ovx"]) * damp_vel
                p["ovy"] = float(p["ovy"]) * damp_vel

                sp = 1.0 + float(p["spin_boost"]) + self._flow_boost * 0.8
                p["rx"] = float(p["rx"]) + float(p["vrx"]) * sp * dt
                p["ry"] = float(p["ry"]) + float(p["vry"]) * sp * dt
                p["rz"] = float(p["rz"]) + float(p["vrz"]) * sp * dt
                p["spin_boost"] = float(p["spin_boost"]) * damp_spin
                p["excite"] = float(p["excite"]) * damp_excite

            draw_x = (float(p["nx"]) + math.sin(self._anim_phase * float(p["sway_freq"]) + float(p["phase"])) * float(p["sway_amp"])) % 1.0 * w + float(p["ox"])
            draw_y = float(p["y"]) + float(p["oy"])
            edge_fade = max(0.0, min(1.0, min(draw_y + 8.0, h - draw_y + 8.0) / 14.0))
            if edge_fade <= 0.02:
                continue

            excite = float(p["excite"])
            if excite > 0.16:
                excited_pts.append((draw_x, draw_y, excite))

            verts, edges = _POLY_TEMPLATES[int(p["tpl"])]
            cx, sx = math.cos(float(p["rx"])), math.sin(float(p["rx"]))
            cy, sy = math.cos(float(p["ry"])), math.sin(float(p["ry"]))
            cz, sz = math.cos(float(p["rz"])), math.sin(float(p["rz"]))
            r_scale = float(p["size"]) * (1.0 + excite * 0.16)

            proj: list[tuple[float, float, float]] = []
            for vx, vy, vz in verts:
                y1 = vy * cx - vz * sx
                z1 = vy * sx + vz * cx
                x2 = vx * cy + z1 * sy
                z2 = -vx * sy + z1 * cy
                x3 = x2 * cz - y1 * sz
                y3 = x2 * sz + y1 * cz
                persp = 3.0 / (3.0 - z2 * 0.6)
                proj.append((draw_x + x3 * r_scale * persp, draw_y + y3 * r_scale * persp, z2))

            base_col = _lerp_hex(th["poly_base"], th["poly_active"], excite * 0.85)
            for i0, i1 in edges:
                a, b = proj[i0], proj[i1]
                z_avg = (a[2] + b[2]) * 0.5
                vis = max(0.18, min(0.95, (0.42 + (z_avg + 1.0) * 0.24 + excite * 0.26) * edge_fade))
                col = _lerp_hex(th["bg"], base_col, vis)
                fc.create_line(a[0], a[1], b[0], b[1], fill=col, width=1.0)

        # Delicate proximity tether lines between cursor-excited polyhedra
        for i in range(len(excited_pts)):
            ax, ay, ae = excited_pts[i]
            for j in range(i + 1, len(excited_pts)):
                bx, by, be = excited_pts[j]
                d = math.hypot(ax - bx, ay - by)
                if d < 92.0:
                    al = (1.0 - d / 92.0) * min(ae, be) * 0.65
                    fc.create_line(ax, ay, bx, by, fill=_lerp_hex(th["bg"], th["poly_link"], al), width=1.0)

    def _schedule_anim_frame(self) -> None:
        if self._closing:
            return
        now = time.perf_counter()
        dt = min(0.05, max(0.004, now - self._last_anim_ts))
        self._last_anim_ts = now
        try:
            minimized = self.root.state() == "iconic"
        except Exception:
            minimized = False

        if not minimized:
            self._anim_phase += (1.75 + self._flow_boost * 2.2) * dt
            if self._flow_boost > 0.005:
                self._flow_boost *= math.exp(-3.2 * dt)
            else:
                self._flow_boost = 0.0

            for btn in self._anim_buttons:
                btn.step_animation()
            for seg in self._anim_segments:
                seg.step_animation()
            self._draw_antigravity_field(dt)

        self.root.after(24, self._schedule_anim_frame)

    def set_runtime_state(self, state: str, error_msg: str = "") -> None:
        """Thread-safe runtime state update from the background bot thread."""
        self._runtime_state = state
        self._runtime_error = error_msg

    def _on_search_focus_in(self, _e: Any) -> None:
        th = self._theme
        self._search_wrap.configure(bg=th["surface"], highlightbackground=th["ink"])
        self._search_entry.configure(bg=th["surface"])
        if self._search_has_placeholder:
            self._search_has_placeholder = False
            self._search_var.set("")
            self._search_entry.configure(fg=th["ink"])

    def _on_search_focus_out(self, _e: Any) -> None:
        th = self._theme
        self._search_wrap.configure(bg=th["well"], highlightbackground=th["border"])
        self._search_entry.configure(bg=th["well"])
        if not self._search_var.get().strip():
            self._search_has_placeholder = True
            self._search_var.set(self._SEARCH_PLACEHOLDER)
            self._search_entry.configure(fg=th["dim"])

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

    def _set_level_filter(self, level: str) -> None:
        self._level_filter = level
        self._seg_level.select(level, animate=True)
        self._reload_all_logs()

    def _set_tag_filter(self, tag: str) -> None:
        self._tag_filter = tag
        self._seg_tag.select(tag, animate=True)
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

        # Lift anti-gravity particles briefly when fresh log lines arrive
        self._flow_boost = min(1.0, self._flow_boost + 0.6)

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
                msg_tag = "msg_emph" if tags else "msg_info"

            short_logger = lname.rsplit(".", 1)[-1] if "." in lname else lname
            self._log_text.insert("end", f"{ts}  ", "ts")
            self._log_text.insert("end", f" {lvl:<5} ", lvl_tag)
            self._log_text.insert("end", " ", "ts")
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
        self._sub_meta.configure(text=f"ANTIGRAVITY ENGINE  ·  PID {self._pid}  ·  运行 {uptime_str}")

        th = self._theme
        if self._runtime_state == "running":
            self._status_pill.configure(text="运行中", fg=th["ink"])
        elif self._runtime_state == "error":
            self._status_pill.configure(text="异常退出", fg=th["err_fg"])
        elif self._runtime_state == "stopped":
            self._status_pill.configure(text="已停止", fg=th["muted"])
        else:
            self._status_pill.configure(text="启动中", fg=th["muted"])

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
                    fg=th["ink"] if online > 0 else th["muted"],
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
        self._status_pill.configure(text="正在关闭...", fg=self._theme["muted"])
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
