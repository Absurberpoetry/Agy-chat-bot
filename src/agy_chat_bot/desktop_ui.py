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
            # Pitch-black top melting into deep midnight sapphire-blue (#000000 caption, #F8FAFC text)
            caption_ref = 0x00000000
            text_ref = 0x00FCFAF8
            border_ref = 0x00321B0D
        else:
            # Crisp Pure White Studio Light (#FFFFFF caption, #0F172A text, #E5E8F0 border)
            caption_ref = 0x00FFFFFF
            text_ref = 0x002A170F
            border_ref = 0x00F0E8E5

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
        # DWMWA_BORDER_COLOR (34) = DWMWA_COLOR_NONE (0xFFFFFFFE) -> completely colorless window border!
        val_border = ctypes.c_uint(0xFFFFFFFE)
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
    """Enable Per-Monitor V2 HiDPI awareness on Windows so Tk renders at crisp native pixels."""
    if os.name != "nt":
        return
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4 (Win10 1703+ / Win11)
        user32 = ctypes.windll.user32
        if hasattr(user32, "SetProcessDpiAwarenessContext"):
            if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
                return
    except Exception:
        pass
    try:
        # Fallback: PROCESS_PER_MONITOR_DPI_AWARE = 2
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return
    except Exception:
        pass
    with contextlib.suppress(Exception):
        ctypes.windll.shcore.SetProcessDpiAwareness(1)


def _get_windows_dpi(hwnd: int = 0) -> int:
    """Query actual monitor/system DPI on Windows (96 = 100%, 120 = 125%, 144 = 150%, 192 = 200%)."""
    if os.name != "nt":
        return 96
    try:
        user32 = ctypes.windll.user32
        if hwnd and hasattr(user32, "GetDpiForWindow"):
            d = int(user32.GetDpiForWindow(ctypes.c_void_p(hwnd)))
            if d >= 72:
                return d
        if hasattr(user32, "GetDpiForSystem"):
            d = int(user32.GetDpiForSystem())
            if d >= 72:
                return d
    except Exception:
        pass
    return 96


def _register_bundled_fonts() -> bool:
    """Register bundled Google Sans TrueType fonts privately for this Windows process."""
    if os.name != "nt":
        return False
    font_dir = Path(__file__).resolve().parent / "assets" / "fonts"
    if not font_dir.is_dir():
        return False
    loaded = False
    FR_PRIVATE = 0x10
    try:
        gdi32 = ctypes.windll.gdi32
        for ttf in sorted(font_dir.glob("*.ttf")):
            if gdi32.AddFontResourceExW(str(ttf), FR_PRIVATE, 0) > 0:
                loaded = True
    except Exception:
        pass
    return loaded


def _pick_crisp_fonts(root: Any) -> tuple[str, str]:
    """Select Google Sans (when bundled/installed) or sharpest available OS font."""
    ui_font = "Microsoft YaHei UI"
    mono_font = "Google Sans"
    try:
        from tkinter import font as tkfont

        fams = set(tkfont.families(root))
        for cand in ("Google Sans", "Google Sans Text", "Product Sans", "Microsoft YaHei UI", "Segoe UI", "PingFang SC"):
            if cand in fams:
                ui_font = cand
                break
        # Prefer Google Sans for clean software typography (avoid pixelated console bitmap fonts)
        for cand in ("Google Sans", "Google Sans Code", "Cascadia Mono", "JetBrains Mono", "Segoe UI", "Consolas"):
            if cand in fams:
                mono_font = cand
                break
    except Exception:
        pass
    return ui_font, mono_font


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
        "bg_soft": "#ffffff",
        "surface": "#ffffff",
        "well": "#f4f6fa",
        "well_hover": "#e8ecf4",
        "border": "#e5e8f0",
        "border_hi": "#cbd2e0",
        "shadow_far": "#ffffff",
        "shadow_mid": "#f3f5f9",
        "shadow_near": "#e5e8f0",
        "ink": "#0f172a",
        "ink_hover": "#1e293b",
        "ink_2": "#1e293b",
        "muted": "#475569",
        "dim": "#64748b",
        "white": "#ffffff",
        "btn_pri_bg": "#0f172a",
        "btn_pri_hover": "#1e293b",
        "btn_pri_press": "#020617",
        "btn_pri_fg": "#ffffff",
        "btn_pri_sheen": "#334155",
        "btn_sec_bg": "#ffffff",
        "btn_sec_hover": "#f8fafc",
        "btn_sec_press": "#eef2f7",
        "btn_sec_border": "#d8dee9",
        "btn_sec_fg": "#1e293b",
        "btn_sec_fg_hover": "#0f172a",
        "seg_pill_bg": "#0f172a",
        "seg_pill_fg": "#ffffff",
        "seg_pill_shadow": "#cbd5e1",
        "logo_bg": "#0f172a",
        "logo_fg": "#ffffff",
        "ok": "#16a34a",
        "warn_bg": "#fef3c7",
        "warn_fg": "#92400e",
        "err_bg": "#fee2e2",
        "err_fg": "#b91c1c",
        "msg_err_fg": "#991b1b",
        "scroll_thumb": "#cbd5e1",
        "scroll_active": "#94a3b8",
        "field_wave": "#eef1f7",
        "aurora_core": "#94a3b8",
        "aurora_mid": "#cbd5e1",
        "aurora_edge": "#e2e8f0",
        "poly_base": "#cbd2df",
        "poly_active": "#64748b",
        "poly_link": "#dce2ee",
    },
    "dark": {
        "mode": "dark",
        "bg": "#080d1a",            # Deep midnight black-blue sidebar & chrome
        "bg_soft": "#050811",       # Abyssal midnight black-blue canvas
        "surface": "#0b1222",       # Elevated midnight blue-black console panel
        "well": "#101a2e",          # Recessed navy-slate well & search input
        "well_hover": "#172540",
        "border": "#18243d",        # Subtle cool navy hairline
        "border_hi": "#2d436e",
        "shadow_far": "#050811",
        "shadow_mid": "#070c18",
        "shadow_near": "#0e172b",
        "ink": "#f8fafc",           # Crisp ice-white primary text
        "ink_hover": "#ffffff",
        "ink_2": "#dce6f7",         # High-legibility cool-white log text
        "muted": "#8aa0c4",         # Refined slate-blue secondary text
        "dim": "#52678a",           # Quiet midnight timestamps
        "white": "#ffffff",
        "btn_pri_bg": "#f1f5f9",
        "btn_pri_hover": "#ffffff",
        "btn_pri_press": "#cbd5e1",
        "btn_pri_fg": "#050811",
        "btn_pri_sheen": "#ffffff",
        "btn_sec_bg": "#0e172b",
        "btn_sec_hover": "#16233d",
        "btn_sec_press": "#0a1120",
        "btn_sec_border": "#1e2e4d",
        "btn_sec_fg": "#dce6f7",
        "btn_sec_fg_hover": "#ffffff",
        "seg_pill_bg": "#f1f5f9",
        "seg_pill_fg": "#050811",
        "seg_pill_shadow": "#050811",
        "logo_bg": "#f1f5f9",
        "logo_fg": "#050811",
        "ok": "#34d399",
        "warn_bg": "#2b2110",
        "warn_fg": "#fbbf24",
        "err_bg": "#31141c",
        "err_fg": "#f87171",
        "msg_err_fg": "#fca5a5",
        "scroll_thumb": "#1e2e4d",
        "scroll_active": "#3b5687",
        "field_wave": "#162238",
        "aurora_core": "#ffffff",   # Clinging white aurora backlight core
        "aurora_mid": "#9ec5fe",    # Soft ice-white outer aurora scatter
        "aurora_edge": "#1e3a6e",   # Deep blue-white edge falloff
        "poly_base": "#4b5263",
        "poly_active": "#cbd5e1",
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
    """Razor-sharp native ClearType button (Frame + Label) with smooth hover/press color interpolation.

    Avoids Tkinter Canvas smooth=True splines (which have 1-bit aliased GDI edges on Windows),
    delivering crisp HiDPI subpixel typography and clean 1px architectural borders.
    """

    def __init__(
        self,
        parent: Any,
        *,
        tk_mod: Any,
        text: str,
        command: Callable[[], None],
        parent_bg: str,
        variant: str = "white",  # "black" | "white" | "ghost"
        font: tuple[Any, ...] = ("Microsoft YaHei UI", 10),
        height: int = 34,
        padx: int = 16,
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
        self._padx = padx
        self._pady = max(5, (height - 20) // 2)
        self._theme: dict[str, str] = theme or _THEMES["light"]

        self._hover_target = 0.0
        self._hover_t = 0.0
        self._press_t = 0.0
        self._pressed = False
        self._hovered = False

        # Outer 1px hairline border frame (transparent for ghost, solid for primary/secondary)
        self.widget = tk_mod.Frame(parent, bg=parent_bg, bd=0, highlightthickness=0, cursor="hand2")
        self._label = tk_mod.Label(
            self.widget,
            text=text,
            font=font,
            padx=padx,
            pady=self._pady,
            cursor="hand2",
            bd=0,
        )
        pad_border = 0 if variant == "ghost" else 1
        self._label.pack(fill="both", expand=True, padx=pad_border, pady=pad_border)
        self._redraw()

        for w in (self.widget, self._label):
            w.bind("<Enter>", self._on_enter)
            w.bind("<Leave>", self._on_leave)
            w.bind("<ButtonPress-1>", self._on_press)
            w.bind("<ButtonRelease-1>", self._on_release)

    def set_text(self, text: str) -> None:
        self._text = text
        self._label.configure(text=text)

    def set_theme(self, theme: dict[str, str], parent_bg: str) -> None:
        self._theme = theme
        self._parent_bg = parent_bg
        self._redraw()

    def step_animation(self) -> bool:
        dirty = False
        diff_h = self._hover_target - self._hover_t
        if abs(diff_h) > 0.01:
            self._hover_t += diff_h * 0.28
            dirty = True
        elif self._hover_t != self._hover_target:
            self._hover_t = self._hover_target
            dirty = True

        press_target = 1.0 if self._pressed else 0.0
        diff_p = press_target - self._press_t
        if abs(diff_p) > 0.015:
            self._press_t += diff_p * 0.42
            dirty = True
        elif self._press_t != press_target:
            self._press_t = press_target
            dirty = True

        if dirty:
            self._redraw()
        return dirty

    def _redraw(self) -> None:
        th = self._theme
        if self._variant == "black":
            fill = _lerp_hex(th["btn_pri_bg"], th["btn_pri_hover"], self._hover_t * 0.85)
            if self._press_t > 0.15:
                fill = th["btn_pri_press"]
            border = fill
            fg = th["btn_pri_fg"]
        elif self._variant == "ghost":
            fill = _lerp_hex(self._parent_bg, th["well"], self._hover_t * 0.75)
            border = fill
            fg = _lerp_hex(th["muted"], th["ink"], self._hover_t)
        else:
            fill = _lerp_hex(th["btn_sec_bg"], th["btn_sec_hover"], self._hover_t)
            if self._press_t > 0.15:
                fill = th["btn_sec_press"]
            border = _lerp_hex(th["btn_sec_border"], th["ink"], self._hover_t * 0.45)
            fg = _lerp_hex(th["btn_sec_fg"], th["btn_sec_fg_hover"], self._hover_t)

        self.widget.configure(bg=border)
        self._label.configure(bg=fill, fg=fg)

    def _on_enter(self, _e: Any) -> None:
        self._hovered = True
        self._hover_target = 1.0

    def _on_leave(self, _e: Any) -> None:
        self._hovered = False
        self._pressed = False
        self._hover_target = 0.0

    def _on_press(self, _e: Any) -> None:
        self._pressed = True

    def _on_release(self, _e: Any) -> None:
        was_pressed = self._pressed
        self._pressed = False
        if was_pressed and self._hovered:
            self._command()


class _SlidingSegmentedControl:
    """Crisp native ClearType underline tab strip with a smooth sliding 2px bottom indicator."""

    def __init__(
        self,
        parent: Any,
        *,
        tk_mod: Any,
        items: list[tuple[str, str]],
        initial_key: str,
        on_change: Callable[[str], None],
        parent_bg: str,
        font: tuple[Any, ...] = ("Microsoft YaHei UI", 9),
        height: int = 32,
        padx: int = 11,
        theme: dict[str, str] | None = None,
    ) -> None:
        self._tk = tk_mod
        self._items = items
        self._on_change = on_change
        self._parent_bg = parent_bg
        self._font = font
        self._theme: dict[str, str] = theme or _THEMES["light"]
        self._hover_idx: int = -1
        self._selected_idx = 0
        for i, (k, _) in enumerate(items):
            if k == initial_key:
                self._selected_idx = i
                break

        self.widget = tk_mod.Frame(parent, bg=parent_bg, bd=0, highlightthickness=0)
        row = tk_mod.Frame(self.widget, bg=parent_bg, bd=0, highlightthickness=0)
        row.pack(side="top", fill="x")
        self._row = row

        self._labels: list[Any] = []
        for idx, (key, label) in enumerate(items):
            lbl = tk_mod.Label(
                row,
                text=label,
                font=font,
                bg=parent_bg,
                fg=self._theme["ink"] if idx == self._selected_idx else self._theme["muted"],
                padx=padx,
                pady=5,
                cursor="hand2",
            )
            lbl.pack(side="left")
            lbl.bind("<Enter>", lambda _e, i=idx: self._on_enter(i))
            lbl.bind("<Leave>", lambda _e, i=idx: self._on_leave(i))
            lbl.bind("<Button-1>", lambda _e, k=key: self._on_click(k))
            self._labels.append(lbl)

        # Crisp 2px sliding indicator track directly below labels
        self._track = tk_mod.Canvas(self.widget, height=2, bg=parent_bg, highlightthickness=0, bd=0)
        self._track.pack(side="top", fill="x")
        self._bar_x1 = 0.0
        self._bar_x2 = 0.0
        self._target_x1 = 0.0
        self._target_x2 = 0.0
        self._inited_geom = False

        self.widget.bind("<Configure>", lambda _e: self._sync_targets(animate=False))
        self._redraw_labels()

    def _sync_targets(self, *, animate: bool = True) -> None:
        if not self._labels:
            return
        lbl = self._labels[self._selected_idx]
        x1 = float(lbl.winfo_x()) + 6.0
        w = float(lbl.winfo_width())
        if w <= 2.0:
            return
        x2 = x1 + max(12.0, w - 12.0)
        self._target_x1 = x1
        self._target_x2 = x2
        if not animate or not self._inited_geom:
            self._bar_x1 = x1
            self._bar_x2 = x2
            self._inited_geom = True
        self._redraw_track()

    def select(self, key: str, *, animate: bool = True) -> None:
        for i, (k, _) in enumerate(self._items):
            if k == key:
                self._selected_idx = i
                self._redraw_labels()
                self._sync_targets(animate=animate)
                return

    def set_theme(self, theme: dict[str, str], parent_bg: str) -> None:
        self._theme = theme
        self._parent_bg = parent_bg
        self.widget.configure(bg=parent_bg)
        self._row.configure(bg=parent_bg)
        self._track.configure(bg=parent_bg)
        self._redraw_labels()
        self._redraw_track()

    def step_animation(self) -> bool:
        if not self._inited_geom:
            self._sync_targets(animate=False)
            return False
        d1 = self._target_x1 - self._bar_x1
        d2 = self._target_x2 - self._bar_x2
        if abs(d1) > 0.4 or abs(d2) > 0.4:
            self._bar_x1 += d1 * 0.30
            self._bar_x2 += d2 * 0.30
            self._redraw_track()
            return True
        if self._bar_x1 != self._target_x1 or self._bar_x2 != self._target_x2:
            self._bar_x1 = self._target_x1
            self._bar_x2 = self._target_x2
            self._redraw_track()
            return True
        return False

    def _redraw_labels(self) -> None:
        th = self._theme
        for i, lbl in enumerate(self._labels):
            active = i == self._selected_idx
            hovered = i == self._hover_idx
            fg = th["ink"] if (active or hovered) else th["muted"]
            lbl.configure(bg=self._parent_bg, fg=fg)

    def _redraw_track(self) -> None:
        c = self._track
        c.delete("all")
        if self._bar_x2 > self._bar_x1:
            c.create_rectangle(self._bar_x1, 0, self._bar_x2, 2, fill=self._theme["ink"], outline="")

    def _on_enter(self, idx: int) -> None:
        self._hover_idx = idx
        self._redraw_labels()

    def _on_leave(self, idx: int) -> None:
        if self._hover_idx == idx:
            self._hover_idx = -1
            self._redraw_labels()

    def _on_click(self, key: str) -> None:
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
        self._theme: dict[str, str] = dict(_THEMES[self._theme_mode])
        self._theme_from: dict[str, str] | None = None
        self._theme_to: dict[str, str] | None = None
        self._theme_anim_t: float = 1.0

        # Track themed widget groups for instant & smoothly-animated Day/Night switching
        self._w_bg: list[Any] = []
        self._w_bg_soft: list[Any] = []
        self._w_surface: list[Any] = []
        self._w_border_frames: list[Any] = []
        self._w_cards: list[tuple[Any, Any, Any, Any]] = []  # (outer, mid, rim, inner)
        self._w_lbl_dim_surface: list[Any] = []
        self._w_lbl_dim_bg: list[Any] = []

        # Smooth horizon beam animation state
        self._anim_phase = 0.0
        self._flow_boost = 0.0
        self._mouse_x = -999.0
        self._mouse_y = -999.0
        self._mouse_vx = 0.0
        self._mouse_vy = 0.0
        self._last_anim_ts = time.perf_counter()
        self._particles: list[dict[str, Any]] = []

        self._anim_buttons: list[_AntigravityPillButton] = []
        self._anim_segments: list[_SlidingSegmentedControl] = []

        _enable_windows_dpi_awareness()
        _register_bundled_fonts()
        self.root = tk.Tk()
        dpi = _get_windows_dpi(0)
        with contextlib.suppress(Exception):
            self.root.tk.call("tk", "scaling", dpi / 72.0)
        self._font_ui, self._font_mono = _pick_crisp_fonts(self.root)
        self.root.title("Antigravity · Agy Chat Bot")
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

    def toggle_theme(self, *, animate: bool = False) -> None:
        next_mode = "dark" if self._theme_mode == "light" else "light"
        self.apply_theme(next_mode, animate=animate)

    def apply_theme(self, mode: str, *, animate: bool = False) -> None:
        if mode not in _THEMES:
            return
        prev_palette = dict(self._theme)
        self._theme_mode = mode
        target_palette = dict(_THEMES[mode])
        self._save_theme_pref(mode)
        self._btn_theme.set_text("日间 ☀" if mode == "dark" else "夜间 ☾")

        hwnd = self._native_hwnd or self._resolve_native_hwnd()
        if hwnd:
            self._native_hwnd = hwnd
            apply_windows_titlebar_theme(hwnd, dark=(mode == "dark"))

        if animate:
            self._theme_from = prev_palette
            self._theme_to = target_palette
            self._theme_anim_t = 0.0
            return

        self._theme_from = None
        self._theme_to = None
        self._theme_anim_t = 1.0
        self._theme = target_palette
        self._apply_palette(target_palette)

    def _apply_palette(self, th: dict[str, str]) -> None:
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
        self._pulse_dot.configure(bg=th["bg"])
        self._status_pill.configure(bg=th["bg"], fg=th["ink"] if self._runtime_state in ("running", "error") else th["muted"])
        self._sub_meta.configure(bg=th["bg"], fg=th["muted"])

        for btn in self._anim_buttons:
            btn.set_theme(th, th["bg"] if btn._parent_bg_role == "bg" else th["bg_soft"])
        for seg in self._anim_segments:
            seg.set_theme(th, th["bg_soft"])

        self._refresh_nav_items()
        self._aurora_cv.configure(bg=th["bg_soft"])
        self._rail_aurora_cv.configure(bg=th["border"])
        self._lbl_url.configure(bg=th["bg"], fg=th["muted"])
        self._lbl_platforms.configure(bg=th["bg"], fg=th["ink"])
        self._lbl_ext.configure(bg=th["bg"], fg=th["muted"])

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
        """Render a crisp ClearType Google Sans 'A' emblem (zero jagged GDI canvas curves)."""
        th = self._theme
        self._logo_box.configure(bg=th["logo_bg"])
        self._logo_lbl.configure(bg=th["logo_bg"], fg=th["logo_fg"])

    def _apply_log_tags(self) -> None:
        th = self._theme
        mf = self._font_mono
        self._log_text.tag_configure("ts", foreground=th["dim"], font=(mf, 10))
        self._log_text.tag_configure("lvl_info", foreground=th["muted"], font=(mf, 10, "bold"))
        self._log_text.tag_configure("lvl_warn", foreground=th["warn_fg"], background=th["warn_bg"], font=(mf, 10, "bold"))
        self._log_text.tag_configure("lvl_err", foreground=th["err_fg"], background=th["err_bg"], font=(mf, 10, "bold"))
        self._log_text.tag_configure("logger", foreground=th["muted"], font=(mf, 10))
        self._log_text.tag_configure("msg_info", foreground=th["ink_2"], font=(mf, 10))
        self._log_text.tag_configure("msg_emph", foreground=th["ink"], font=(mf, 10, "bold"))
        self._log_text.tag_configure("msg_warn", foreground=th["warn_fg"], font=(mf, 10))
        self._log_text.tag_configure("msg_err", foreground=th["msg_err_fg"], font=(mf, 10, "bold"))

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

    def _refresh_nav_items(self) -> None:
        th = self._theme
        for key, row_f, bar_f, lbl in self._nav_items:
            active = key == self._tag_filter
            bg = th["well"] if active else th["bg"]
            fg = th["ink"] if active else th["muted"]
            bar_col = th["ink"] if active else bg
            row_f.configure(bg=bg)
            bar_f.configure(bg=bar_col)
            lbl.configure(bg=bg, fg=fg, font=(self._font_ui, 10, "bold" if active else "normal"))

    def _on_aurora_resize(self, e: Any) -> None:
        w = max(80, int(e.width))
        h = max(80, int(e.height))
        pad = 12
        self._log_shell.place(x=pad, y=pad, width=max(40, w - pad * 2), height=max(40, h - pad * 2))
        self._draw_antigravity_field(0.0)

    def _build_ui(self) -> None:
        tk = self._tk
        ttk = self._ttk
        th = self._theme

        # Main 2-column split shell: Left Control Rail + Right Aurora-Backlit Console Stage
        shell = tk.Frame(self.root, bg=th["bg_soft"])
        shell.pack(fill="both", expand=True)
        self._w_bg_soft.append(shell)

        # =====================================================================
        # LEFT COLUMN: Clean Architectural Control Sidebar (248px)
        # =====================================================================
        sidebar = tk.Frame(shell, bg=th["bg"], width=248, padx=18, pady=18)
        sidebar.pack(side="left", fill="y")
        sidebar.pack_propagate(False)
        self._w_bg.append(sidebar)

        # Clinging vertical aurora accent rail between sidebar and main stage
        self._rail_aurora_cv = tk.Canvas(shell, width=2, bg=th["border"], highlightthickness=0, bd=0)
        self._rail_aurora_cv.pack(side="left", fill="y")

        # 1. Brand Header
        brand_row = tk.Frame(sidebar, bg=th["bg"])
        brand_row.pack(fill="x", pady=(0, 14))
        self._w_bg.append(brand_row)

        self._logo_box = tk.Frame(brand_row, bg=th["logo_bg"], width=36, height=36)
        self._logo_box.pack(side="left", padx=(0, 12))
        self._logo_box.pack_propagate(False)
        self._logo_lbl = tk.Label(
            self._logo_box,
            text="A",
            bg=th["logo_bg"],
            fg=th["logo_fg"],
            font=(self._font_ui, 16, "bold"),
        )
        self._logo_lbl.pack(expand=True)

        brand_txt = tk.Frame(brand_row, bg=th["bg"])
        brand_txt.pack(side="left", fill="x", expand=True)
        self._w_bg.append(brand_txt)

        self._lbl_brand = tk.Label(
            brand_txt,
            text="Agy Chat Bot",
            bg=th["bg"],
            fg=th["ink"],
            font=(self._font_ui, 13, "bold"),
            anchor="w",
        )
        self._lbl_brand.pack(fill="x")

        status_line = tk.Frame(brand_txt, bg=th["bg"])
        status_line.pack(fill="x", pady=(2, 0))
        self._w_bg.append(status_line)

        self._pulse_dot = tk.Label(status_line, text="●", bg=th["bg"], fg=th["ok"], font=(self._font_ui, 8))
        self._pulse_dot.pack(side="left", padx=(0, 4))
        self._status_pill = tk.Label(status_line, text="启动中", bg=th["bg"], fg=th["ink"], font=(self._font_ui, 9, "bold"))
        self._status_pill.pack(side="left", padx=(0, 8))
        self._sub_meta = tk.Label(status_line, text="00:00:00", bg=th["bg"], fg=th["muted"], font=(self._font_ui, 9))
        self._sub_meta.pack(side="left")

        # 2. Primary WebUI Entry + Clickable URL right beside/underneath
        self._btn_open_webui = _AntigravityPillButton(
            sidebar,
            tk_mod=tk,
            text="进入 WebUI  ↗",
            command=self._open_webui,
            parent_bg=th["bg"],
            variant="black",
            font=(self._font_ui, 10, "bold"),
            height=36,
            padx=16,
            shadow=False,
            theme=th,
        )
        self._btn_open_webui._parent_bg_role = "bg"
        self._btn_open_webui.widget.pack(fill="x", pady=(2, 6))

        self._lbl_url = tk.Label(
            sidebar,
            text=self._webui_url,
            bg=th["bg"],
            fg=th["muted"],
            font=(self._font_ui, 9, "underline"),
            cursor="hand2",
            anchor="w",
        )
        self._lbl_url.pack(fill="x", pady=(0, 14))
        self._lbl_url.bind("<Button-1>", lambda _e: self._open_webui())
        self._lbl_url.bind("<Enter>", lambda _e: self._lbl_url.configure(fg=self._theme["ink"]))
        self._lbl_url.bind("<Leave>", lambda _e: self._lbl_url.configure(fg=self._theme["muted"]))

        sep_s1 = tk.Frame(sidebar, bg=th["border"], height=1)
        sep_s1.pack(fill="x", pady=(0, 12))
        self._w_border_frames.append(sep_s1)

        # 3. Clients & Extensions Summary
        lbl_plat_k = tk.Label(sidebar, text="Clients", bg=th["bg"], fg=th["dim"], font=(self._font_ui, 9, "bold"), anchor="w")
        lbl_plat_k.pack(fill="x", pady=(0, 4))
        self._w_lbl_dim_bg.append(lbl_plat_k)

        self._lbl_platforms = tk.Label(
            sidebar,
            text="等待连接...",
            bg=th["bg"],
            fg=th["ink"],
            font=(self._font_ui, 10, "bold"),
            anchor="w",
            justify="left",
            wraplength=208,
        )
        self._lbl_platforms.pack(fill="x")

        self._lbl_ext = tk.Label(
            sidebar,
            text="",
            bg=th["bg"],
            fg=th["muted"],
            font=(self._font_ui, 9),
            anchor="w",
        )
        self._lbl_ext.pack(fill="x", pady=(4, 14))

        sep_s2 = tk.Frame(sidebar, bg=th["border"], height=1)
        sep_s2.pack(fill="x", pady=(0, 12))
        self._w_border_frames.append(sep_s2)

        # 4. Module Filter Vertical Navigation (clean left-accent indicator)
        lbl_nav_k = tk.Label(sidebar, text="Modules", bg=th["bg"], fg=th["dim"], font=(self._font_ui, 9, "bold"), anchor="w")
        lbl_nav_k.pack(fill="x", pady=(0, 6))
        self._w_lbl_dim_bg.append(lbl_nav_k)

        self._nav_items: list[tuple[str, Any, Any, Any]] = []
        for key, label in [("all", "全部模块"), ("tool", "工具调用"), ("mcp", "MCP"), ("subagent", "子代理"), ("plugin", "插件")]:
            row_f = tk.Frame(sidebar, bg=th["bg"], cursor="hand2")
            row_f.pack(fill="x", pady=1)
            bar_f = tk.Frame(row_f, bg=th["bg"], width=3)
            bar_f.pack(side="left", fill="y", pady=4)
            lbl = tk.Label(row_f, text=label, bg=th["bg"], fg=th["muted"], font=(self._font_ui, 10), anchor="w", padx=10, pady=6, cursor="hand2")
            lbl.pack(side="left", fill="x", expand=True)
            for w in (row_f, bar_f, lbl):
                w.bind("<Button-1>", lambda _e, k=key: self._set_tag_filter(k))
            self._nav_items.append((key, row_f, bar_f, lbl))
        self._refresh_nav_items()

        # 5. Bottom Sidebar Actions (Theme + Log Dir + Stop)
        sb_foot = tk.Frame(sidebar, bg=th["bg"])
        sb_foot.pack(side="bottom", fill="x", pady=(10, 0))
        self._w_bg.append(sb_foot)

        self._btn_theme = _AntigravityPillButton(
            sb_foot,
            tk_mod=tk,
            text="日间 ☀" if self._theme_mode == "dark" else "夜间 ☾",
            command=lambda: self.toggle_theme(animate=True),
            parent_bg=th["bg"],
            variant="white",
            font=(self._font_ui, 9, "bold"),
            height=32,
            padx=12,
            shadow=False,
            theme=th,
        )
        self._btn_theme._parent_bg_role = "bg"
        self._btn_theme.widget.pack(fill="x", pady=(0, 8))

        sb_btn_row = tk.Frame(sb_foot, bg=th["bg"])
        sb_btn_row.pack(fill="x")
        self._w_bg.append(sb_btn_row)

        self._btn_open_dir = _AntigravityPillButton(
            sb_btn_row,
            tk_mod=tk,
            text="日志目录",
            command=self._open_log_dir,
            parent_bg=th["bg"],
            variant="ghost",
            font=(self._font_ui, 9),
            height=30,
            padx=8,
            shadow=False,
            theme=th,
        )
        self._btn_open_dir._parent_bg_role = "bg"
        self._btn_open_dir.widget.pack(side="left", fill="x", expand=True, padx=(0, 4))

        self._btn_stop = _AntigravityPillButton(
            sb_btn_row,
            tk_mod=tk,
            text="停止退出",
            command=self._handle_close_request,
            parent_bg=th["bg"],
            variant="ghost",
            font=(self._font_ui, 9),
            height=30,
            padx=8,
            shadow=False,
            theme=th,
        )
        self._btn_stop._parent_bg_role = "bg"
        self._btn_stop.widget.pack(side="left", fill="x", expand=True, padx=(4, 0))

        self._anim_buttons.extend([self._btn_open_webui, self._btn_theme, self._btn_open_dir, self._btn_stop])

        # =====================================================================
        # RIGHT COLUMN: Spacious Filter Bar + Clinging White Aurora Log Console
        # =====================================================================
        main_col = tk.Frame(shell, bg=th["bg_soft"])
        main_col.pack(side="left", fill="both", expand=True)
        self._w_bg_soft.append(main_col)

        # Slim Top Filter Bar (plenty of breathing room — zero button clipping!)
        toolbar = tk.Frame(main_col, bg=th["bg_soft"], padx=22, pady=12)
        toolbar.pack(fill="x")
        self._w_bg_soft.append(toolbar)

        self._seg_level = _SlidingSegmentedControl(
            toolbar,
            tk_mod=tk,
            items=[("ALL", "全部"), ("INFO", "Info"), ("WARNING", "Warn"), ("ERROR", "Error")],
            initial_key="ALL",
            on_change=self._set_level_filter,
            parent_bg=th["bg_soft"],
            font=(self._font_ui, 10, "bold"),
            height=30,
            padx=11,
            theme=th,
        )
        self._seg_level.widget.pack(side="left")
        self._anim_segments.append(self._seg_level)

        right_tb = tk.Frame(toolbar, bg=th["bg_soft"])
        right_tb.pack(side="right")
        self._w_bg_soft.append(right_tb)

        search_wrap = tk.Frame(
            right_tb,
            bg=th["well"],
            highlightbackground=th["border"],
            highlightthickness=1,
            padx=10,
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
            font=(self._font_ui, 9),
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
            parent_bg=th["bg_soft"],
            variant="white",
            font=(self._font_ui, 9),
            height=30,
            padx=11,
            shadow=False,
            theme=th,
        )
        self._btn_autoscroll._parent_bg_role = "bg_soft"
        self._btn_autoscroll.widget.pack(side="left", padx=(0, 6))

        self._btn_pause = _AntigravityPillButton(
            right_tb,
            tk_mod=tk,
            text="暂停",
            command=self._toggle_pause,
            parent_bg=th["bg_soft"],
            variant="white",
            font=(self._font_ui, 9),
            height=30,
            padx=11,
            shadow=False,
            theme=th,
        )
        self._btn_pause._parent_bg_role = "bg_soft"
        self._btn_pause.widget.pack(side="left", padx=(0, 6))

        self._btn_clear = _AntigravityPillButton(
            right_tb,
            tk_mod=tk,
            text="清空",
            command=self._clear_log_view,
            parent_bg=th["bg_soft"],
            variant="ghost",
            font=(self._font_ui, 9),
            height=30,
            padx=10,
            shadow=False,
            theme=th,
        )
        self._btn_clear._parent_bg_role = "bg_soft"
        self._btn_clear.widget.pack(side="left")

        self._anim_buttons.extend([self._btn_autoscroll, self._btn_pause, self._btn_clear])

        # Minimal Footer (packed before expanding aurora console)
        footer = tk.Frame(main_col, bg=th["bg_soft"], padx=22, pady=7)
        footer.pack(fill="x", side="bottom")
        self._w_bg_soft.append(footer)

        log_hint = str(self._log_file_path) if self._log_file_path else str(self._work_dir / "bot.log")
        self._lbl_footer_left = tk.Label(
            footer,
            text=f"Log  {log_hint}",
            bg=th["bg_soft"],
            fg=th["dim"],
            font=(self._font_ui, 9),
        )
        self._lbl_footer_left.pack(side="left")
        self._w_lbl_dim_bg.append(self._lbl_footer_left)

        # Clinging White Aurora Backlight Container around Log Console
        aurora_host = tk.Frame(main_col, bg=th["bg_soft"], padx=10, pady=2)
        aurora_host.pack(fill="both", expand=True)
        self._w_bg_soft.append(aurora_host)

        self._aurora_cv = tk.Canvas(aurora_host, bg=th["bg_soft"], highlightthickness=0, bd=0)
        self._aurora_cv.pack(fill="both", expand=True)

        self._log_shell = tk.Frame(self._aurora_cv, bg=th["border"], padx=1, pady=1)
        self._w_border_frames.append(self._log_shell)

        text_frame = tk.Frame(self._log_shell, bg=th["surface"])
        text_frame.pack(fill="both", expand=True)
        self._w_surface.append(text_frame)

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
            font=(self._font_mono, 10),
            padx=18,
            pady=14,
            spacing1=4,
            spacing3=4,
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

        self._aurora_cv.bind("<Configure>", self._on_aurora_resize)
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
        """Render breathing status dot and clinging white aurora backlight hugging the console panel."""
        th = self._theme
        is_dark = th["mode"] == "dark"

        # 1. Smooth ClearType breathing dot
        if self._runtime_state == "running":
            pulse = 0.65 + 0.35 * math.sin(self._anim_phase * 1.8)
            dot_col = _lerp_hex(th["bg"], th["ok"], pulse)
        elif self._runtime_state == "starting":
            blink = 0.35 + 0.65 * (0.5 + 0.5 * math.sin(self._anim_phase * 2.6))
            dot_col = _lerp_hex(th["bg"], th["ink"], blink)
        else:
            dot_col = th["err_fg"]
        with contextlib.suppress(Exception):
            self._pulse_dot.configure(fg=dot_col)

        # 2. Clinging White Aurora Backlight around the Log Console Panel
        ac = self._aurora_cv
        w = ac.winfo_width()
        h = ac.winfo_height()
        if w >= 80 and h >= 80:
            ac.delete("all")
            pad = 12
            boost = self._flow_boost
            breath = 0.5 + 0.5 * math.sin(self._anim_phase * 0.9)

            if is_dark:
                # 6 feathered outward halo rings clinging to all 4 edges of the console card
                # (deep black-blue canvas -> soft ice-white aurora rim)
                for step in range(pad, 0, -2):
                    fall = (1.0 - step / float(pad + 1)) ** 1.85
                    alpha = min(1.0, fall * (0.30 + 0.14 * breath + 0.28 * boost))
                    col = _lerp_hex(th["bg_soft"], th["aurora_mid"], alpha)
                    ac.create_rectangle(pad - step, pad - step, w - pad + step, h - pad + step, fill=col, outline="")

                # Two travelling white-aurora light crests clinging along top & bottom edges
                top_pos = 0.5 + 0.38 * math.sin(self._anim_phase * 0.55)
                bot_pos = 0.5 - 0.38 * math.cos(self._anim_phase * 0.45)
                crest_w = max(140.0, (w - pad * 2) * (0.34 + 0.12 * boost))

                for layer, spread, strength in ((5, 1.0, 0.24), (3, 0.72, 0.44), (1, 0.46, 0.85)):
                    hw = crest_w * 0.5 * spread
                    tx = pad + top_pos * (w - pad * 2)
                    bx = pad + bot_pos * (w - pad * 2)
                    c_white = _lerp_hex(th["bg_soft"], th["aurora_core"], min(1.0, strength * (0.72 + 0.28 * breath + 0.25 * boost)))
                    # Top clinging white aurora crest
                    ac.create_rectangle(max(pad, tx - hw), pad - layer, min(w - pad, tx + hw), pad, fill=c_white, outline="")
                    # Bottom clinging white aurora crest
                    ac.create_rectangle(max(pad, bx - hw), h - pad, min(w - pad, bx + hw), h - pad + layer, fill=c_white, outline="")
            else:
                # Day mode: whisper-soft clean ambient elevation shadow around the pure-white console
                for step in (6, 4, 2):
                    t_s = (7 - step) / 7.0
                    col = _lerp_hex(th["bg_soft"], th["border"], t_s * 0.32)
                    ac.create_rectangle(pad - step, pad - step + 1, w - pad + step, h - pad + step + 2, fill=col, outline="")

        # 3. Vertical clinging white aurora shimmer on the sidebar divider rail
        rc = self._rail_aurora_cv
        rh = rc.winfo_height()
        if rh >= 60:
            rc.delete("all")
            if is_dark:
                ry = (0.5 + 0.36 * math.sin(self._anim_phase * 0.65)) * rh
                bh = max(90.0, rh * 0.28)
                rc.create_rectangle(0, ry - bh * 0.6, 2, ry + bh * 0.6, fill=_lerp_hex(th["border"], th["aurora_mid"], 0.45), outline="")
                rc.create_rectangle(0, ry - bh * 0.25, 2, ry + bh * 0.25, fill=_lerp_hex(th["border"], th["aurora_core"], 0.75), outline="")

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
            # Smooth 280ms Day/Night theme color morph transition
            if self._theme_from is not None and self._theme_to is not None and self._theme_anim_t < 1.0:
                self._theme_anim_t = min(1.0, self._theme_anim_t + dt / 0.28)
                eased = 1.0 - (1.0 - self._theme_anim_t) ** 3
                blended: dict[str, str] = {"mode": self._theme_to["mode"]}
                for k, target_val in self._theme_to.items():
                    if k == "mode":
                        continue
                    src_val = self._theme_from.get(k, target_val)
                    if src_val.startswith("#") and target_val.startswith("#") and len(src_val) == 7 and len(target_val) == 7:
                        blended[k] = _lerp_hex(src_val, target_val, eased)
                    else:
                        blended[k] = target_val
                self._theme = blended
                self._apply_palette(blended)
                if self._theme_anim_t >= 1.0:
                    self._theme = dict(self._theme_to)
                    self._theme_from = None
                    self._theme_to = None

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
        self._refresh_nav_items()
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
        self._sub_meta.configure(text=uptime_str)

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


class _WebViewBridge:
    """In-process JS <-> Python bridge for the native Edge WebView2 Desktop App."""

    def __init__(self, owner: _WebViewDesktopApp) -> None:
        self._owner = owner

    def get_init(self) -> dict[str, Any]:
        return self._owner._api_get_init()

    def get_status(self) -> dict[str, Any]:
        return self._owner._api_get_status()

    def get_logs(self, since_seq: int = 0) -> dict[str, Any]:
        return self._owner._api_get_logs(int(since_seq or 0))

    def set_theme(self, mode: str) -> bool:
        return self._owner._api_set_theme(str(mode or "dark"))

    def open_webui(self) -> None:
        self._owner._api_open_webui()

    def open_log_dir(self) -> None:
        self._owner._api_open_log_dir()

    def request_close(self) -> None:
        self._owner._api_request_close()

    def confirm_close(self) -> None:
        self._owner._api_confirm_close()

    def minimize_window(self) -> None:
        self._owner._api_minimize()

    def toggle_maximize(self) -> None:
        self._owner._api_toggle_maximize()

    def get_window_rect(self) -> dict[str, int]:
        return self._owner._api_get_window_rect()

    def move_window(self, x: int, y: int) -> None:
        self._owner._api_move_window(int(x), int(y))

    def snap_window(self, edge: str) -> None:
        self._owner._api_snap_window(str(edge or ""))

    def resize_window(self, w: int, h: int) -> None:
        self._owner._api_resize_window(int(w), int(h))

    def begin_drag(self) -> bool:
        return self._owner._api_begin_drag()

    def drag_move(self) -> None:
        self._owner._api_drag_move()

    def end_drag(self) -> None:
        self._owner._api_end_drag()

    def begin_resize(self) -> bool:
        return self._owner._api_begin_resize()

    def resize_move(self) -> None:
        self._owner._api_resize_move()

    def end_resize(self) -> None:
        self._owner._api_end_resize()


class _WebViewDesktopApp:
    """Modern Hardware-Accelerated Edge WebView2 Native Desktop Console.

    Renders desktop.html with real Chromium DirectWrite Google Sans typography,
    true radial white-blue aurora bloom backlighting, native Win11 DWM rounded
    corners, and 100% native Windows Aero Snap half-screen docking.
    """

    WINDOW_TITLE = "Antigravity · Agy Chat Bot"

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
        if os.name != "nt" and sys.platform.startswith("linux"):
            if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
                raise RuntimeError("No DISPLAY/WAYLAND_DISPLAY detected on Linux; falling back to CLI mode")

        import webview  # type: ignore[import-not-found]

        self._webview = webview
        self._app = app
        self._log_handler = log_handler
        self._webui_url = webui_url
        self._work_dir = work_dir
        self._log_file_path = log_file_path
        self._on_request_stop = on_request_stop

        self._started_at = time.time()
        self._runtime_state = "starting"
        self._runtime_error = ""
        self._theme_file = self._work_dir / "desktop_ui_theme.json"
        self._theme_mode = self._load_theme_pref()
        self._window: Any = None
        self._drag_origin: tuple[int, int, int, int] | None = None
        self._resize_origin: tuple[int, int, int, int] | None = None
        self._restore_rect: tuple[int, int, int, int] | None = None
        self._is_workarea_max: bool = False

        html_path = Path(__file__).resolve().parent / "webui" / "static" / "desktop.html"
        if not html_path.is_file():
            raise FileNotFoundError(f"Desktop HTML not found: {html_path}")
        self._html = html_path.read_text(encoding="utf-8")

    def _load_theme_pref(self) -> str:
        try:
            if self._theme_file.exists():
                raw = json.loads(self._theme_file.read_text(encoding="utf-8"))
                mode = str(raw.get("theme") or "").strip().lower()
                if mode in ("light", "dark"):
                    return mode
        except Exception:
            pass
        return "dark"

    def _save_theme_pref(self, mode: str) -> None:
        with contextlib.suppress(Exception):
            self._theme_file.parent.mkdir(parents=True, exist_ok=True)
            self._theme_file.write_text(json.dumps({"theme": mode}, indent=2), encoding="utf-8")

    def set_runtime_state(self, state: str, error_msg: str = "") -> None:
        self._runtime_state = state
        self._runtime_error = error_msg

    def _resolve_webview_hwnd(self) -> int:
        if os.name != "nt":
            return 0
        try:
            native = getattr(self._window, "native", None)
            if native is not None and hasattr(native, "Handle"):
                h = int(native.Handle.ToInt64())
                if h:
                    return h
        except Exception:
            pass
        with contextlib.suppress(Exception):
            return int(ctypes.windll.user32.FindWindowW(None, self.WINDOW_TITLE) or 0)
        return 0

    @staticmethod
    def _configure_win32_sigs() -> tuple[Any, Any]:
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        gdi32 = ctypes.windll.gdi32
        user32.IsZoomed.argtypes = [ctypes.c_void_p]
        user32.IsZoomed.restype = ctypes.c_bool
        user32.SetWindowRgn.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_bool]
        user32.SetWindowRgn.restype = ctypes.c_int
        user32.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.RECT)]
        user32.GetWindowRect.restype = ctypes.c_bool
        user32.SetWindowPos.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint,
        ]
        user32.SetWindowPos.restype = ctypes.c_bool
        user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
        user32.GetCursorPos.restype = ctypes.c_bool
        user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
        user32.ShowWindow.restype = ctypes.c_bool
        gdi32.CreateRoundRectRgn.argtypes = [
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int
        ]
        gdi32.CreateRoundRectRgn.restype = ctypes.c_void_p
        return user32, gdi32

    def _apply_window_rounding(self, hwnd: int, *, clear: bool = False) -> None:
        """Apply crisp rounded corners on BOTH Win11 (native DWM) and Win10 (64-bit safe SetWindowRgn).

        On Windows 10, Edge WebView2 uses child windowed HWNDs (Chrome_WidgetWin_0/1,
        Intermediate D3D Window) that paint on top of the parent Form; therefore SetWindowRgn
        MUST be applied to BOTH the top-level Form HWND and every full-size child HWND.
        """
        if os.name != "nt" or not hwnd:
            return
        try:
            from ctypes import wintypes

            user32, gdi32 = self._configure_win32_sigs()
            is_win11 = getattr(sys.getwindowsversion(), "build", 0) >= 22000

            if is_win11:
                apply_windows_titlebar_theme(hwnd, dark=(self._theme_mode == "dark"))
                return

            rc = wintypes.RECT()
            if not user32.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(rc)):
                return
            w_px = int(rc.right - rc.left)
            h_px = int(rc.bottom - rc.top)
            if w_px <= 10 or h_px <= 10:
                return

            # Enumerate all descendant HWNDs (WinForms WebView2 host + Chrome_WidgetWin_0/1 + D3D)
            child_hwnds: list[int] = []
            enum_proc_type = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

            def _enum_cb(ch: int, _lparam: int) -> bool:
                if ch:
                    child_hwnds.append(int(ch))
                return True

            cb = enum_proc_type(_enum_cb)
            user32.EnumChildWindows.argtypes = [ctypes.c_void_p, enum_proc_type, ctypes.c_void_p]
            user32.EnumChildWindows.restype = ctypes.c_bool
            user32.EnumChildWindows(ctypes.c_void_p(hwnd), cb, None)

            should_clear = clear or self._is_workarea_max or bool(user32.IsZoomed(ctypes.c_void_p(hwnd)))
            if should_clear:
                user32.SetWindowRgn(ctypes.c_void_p(hwnd), None, True)
                for ch in child_hwnds:
                    user32.SetWindowRgn(ctypes.c_void_p(ch), None, True)
                return

            dpi = _get_windows_dpi(hwnd)
            r_px = max(14, int(round(18.0 * dpi / 96.0)))

            # Apply rounded region to the top-level Form HWND
            top_rgn = gdi32.CreateRoundRectRgn(0, 0, w_px + 1, h_px + 1, r_px * 2, r_px * 2)
            if top_rgn:
                user32.SetWindowRgn(ctypes.c_void_p(hwnd), ctypes.c_void_p(top_rgn), True)

            # Apply matching fresh rounded region to every full-size WebView2 descendant HWND
            for ch in child_hwnds:
                crc = wintypes.RECT()
                if not user32.GetWindowRect(ctypes.c_void_p(ch), ctypes.byref(crc)):
                    continue
                cw = int(crc.right - crc.left)
                ch_h = int(crc.bottom - crc.top)
                if cw >= w_px - 20 and ch_h >= h_px - 20:
                    crgn = gdi32.CreateRoundRectRgn(0, 0, cw + 1, ch_h + 1, r_px * 2, r_px * 2)
                    if crgn:
                        user32.SetWindowRgn(ctypes.c_void_p(ch), ctypes.c_void_p(crgn), True)
        except Exception:
            pass

    def _sync_native_titlebar(self) -> None:
        if os.name != "nt":
            return
        with contextlib.suppress(Exception):
            hwnd = self._resolve_webview_hwnd()
            if hwnd:
                self._apply_window_rounding(hwnd)

    def _on_window_resized(self, _w: int = 0, _h: int = 0) -> None:
        self._sync_native_titlebar()

    def _api_minimize(self) -> None:
        if self._window is not None:
            with contextlib.suppress(Exception):
                self._window.minimize()

    def _api_get_window_rect(self) -> dict[str, int]:
        if os.name == "nt":
            with contextlib.suppress(Exception):
                from ctypes import wintypes

                user32, _ = self._configure_win32_sigs()
                hwnd = self._resolve_webview_hwnd()
                if hwnd:
                    rc = wintypes.RECT()
                    if user32.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(rc)):
                        return {
                            "x": int(rc.left),
                            "y": int(rc.top),
                            "w": int(rc.right - rc.left),
                            "h": int(rc.bottom - rc.top),
                        }
        if self._window is not None:
            with contextlib.suppress(Exception):
                return {
                    "x": int(getattr(self._window, "x", 100) or 0),
                    "y": int(getattr(self._window, "y", 80) or 0),
                    "w": int(getattr(self._window, "width", 1080) or 1080),
                    "h": int(getattr(self._window, "height", 700) or 700),
                }
        return {"x": 100, "y": 80, "w": 1080, "h": 700}

    def _api_move_window(self, x: int, y: int) -> None:
        if os.name == "nt":
            with contextlib.suppress(Exception):
                user32, _ = self._configure_win32_sigs()
                hwnd = self._resolve_webview_hwnd()
                if hwnd:
                    # SWP_NOSIZE(1) | SWP_NOZORDER(4) | SWP_NOACTIVATE(0x10)
                    user32.SetWindowPos(ctypes.c_void_p(hwnd), None, int(x), int(y), 0, 0, 0x0015)
                    return
        if self._window is not None:
            with contextlib.suppress(Exception):
                self._window.move(int(x), int(y))

    def _api_resize_window(self, w: int, h: int) -> None:
        nw = max(760, int(w))
        nh = max(520, int(h))
        if os.name == "nt":
            with contextlib.suppress(Exception):
                user32, _ = self._configure_win32_sigs()
                hwnd = self._resolve_webview_hwnd()
                if hwnd:
                    self._is_workarea_max = False
                    # SWP_NOMOVE(2) | SWP_NOZORDER(4)
                    user32.SetWindowPos(ctypes.c_void_p(hwnd), None, 0, 0, nw, nh, 0x0006)
                    self._apply_window_rounding(hwnd)
                    return
        if self._window is not None:
            with contextlib.suppress(Exception):
                self._window.resize(nw, nh)

    def _api_begin_drag(self) -> bool:
        if os.name != "nt":
            return False
        try:
            from ctypes import wintypes

            user32, _ = self._configure_win32_sigs()
            hwnd = self._resolve_webview_hwnd()
            if not hwnd:
                return False
            pt = wintypes.POINT()
            rc = wintypes.RECT()
            if not user32.GetCursorPos(ctypes.byref(pt)):
                return False
            if not user32.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(rc)):
                return False
            # If maximized, smoothly restore around the cursor before dragging
            if self._is_workarea_max or bool(user32.IsZoomed(ctypes.c_void_p(hwnd))):
                if bool(user32.IsZoomed(ctypes.c_void_p(hwnd))):
                    user32.ShowWindow(ctypes.c_void_p(hwnd), 9)
                self._is_workarea_max = False
                rw, rh = (self._restore_rect[2], self._restore_rect[3]) if self._restore_rect else (1080, 700)
                nx = int(pt.x - rw // 2)
                ny = max(0, int(pt.y - 28))
                user32.SetWindowPos(ctypes.c_void_p(hwnd), None, nx, ny, rw, rh, 0x0004)
                self._apply_window_rounding(hwnd)
                user32.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(rc))
            self._drag_origin = (int(pt.x), int(pt.y), int(rc.left), int(rc.top))
            return True
        except Exception:
            self._drag_origin = None
            return False

    def _api_drag_move(self) -> None:
        origin = self._drag_origin
        if os.name != "nt" or origin is None:
            return
        with contextlib.suppress(Exception):
            from ctypes import wintypes

            user32, _ = self._configure_win32_sigs()
            hwnd = self._resolve_webview_hwnd()
            if not hwnd:
                return
            pt = wintypes.POINT()
            if not user32.GetCursorPos(ctypes.byref(pt)):
                return
            sx, sy, wx, wy = origin
            nx = wx + (int(pt.x) - sx)
            ny = wy + (int(pt.y) - sy)
            user32.SetWindowPos(ctypes.c_void_p(hwnd), None, nx, ny, 0, 0, 0x0015)

    def _api_end_drag(self) -> None:
        self._drag_origin = None
        if os.name != "nt":
            return
        with contextlib.suppress(Exception):
            from ctypes import wintypes

            user32, _ = self._configure_win32_sigs()
            pt = wintypes.POINT()
            if not user32.GetCursorPos(ctypes.byref(pt)):
                return
            wa = _get_windows_work_area()
            if not wa:
                return
            lx, ty, ww, wh = wa
            if int(pt.x) <= lx + 12:
                self._api_snap_window("left")
            elif int(pt.x) >= lx + ww - 12:
                self._api_snap_window("right")
            elif int(pt.y) <= ty + 8:
                self._api_snap_window("top")

    def _api_begin_resize(self) -> bool:
        if os.name != "nt":
            return False
        try:
            from ctypes import wintypes

            user32, _ = self._configure_win32_sigs()
            hwnd = self._resolve_webview_hwnd()
            if not hwnd:
                return False
            pt = wintypes.POINT()
            rc = wintypes.RECT()
            if not user32.GetCursorPos(ctypes.byref(pt)):
                return False
            if not user32.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(rc)):
                return False
            self._is_workarea_max = False
            self._resize_origin = (int(pt.x), int(pt.y), int(rc.right - rc.left), int(rc.bottom - rc.top))
            return True
        except Exception:
            self._resize_origin = None
            return False

    def _api_resize_move(self) -> None:
        origin = self._resize_origin
        if os.name != "nt" or origin is None:
            return
        with contextlib.suppress(Exception):
            from ctypes import wintypes

            user32, _ = self._configure_win32_sigs()
            hwnd = self._resolve_webview_hwnd()
            if not hwnd:
                return
            pt = wintypes.POINT()
            if not user32.GetCursorPos(ctypes.byref(pt)):
                return
            sx, sy, sw, sh = origin
            nw = max(760, sw + (int(pt.x) - sx))
            nh = max(520, sh + (int(pt.y) - sy))
            user32.SetWindowPos(ctypes.c_void_p(hwnd), None, 0, 0, nw, nh, 0x0006)
            self._apply_window_rounding(hwnd)

    def _api_end_resize(self) -> None:
        self._resize_origin = None
        self._sync_native_titlebar()

    def _api_snap_window(self, edge: str) -> None:
        """Snap frameless window cleanly to left half, right half, or maximized work area."""
        if os.name != "nt":
            return
        wa = _get_windows_work_area()
        hwnd = self._resolve_webview_hwnd()
        if not wa or not hwnd:
            return
        lx, ty, ww, wh = wa
        user32, _ = self._configure_win32_sigs()
        if not self._is_workarea_max:
            cur = self._api_get_window_rect()
            if cur["w"] < ww - 20 or cur["h"] < wh - 20:
                self._restore_rect = (cur["x"], cur["y"], cur["w"], cur["h"])
        if edge == "left":
            self._is_workarea_max = False
            user32.SetWindowPos(ctypes.c_void_p(hwnd), None, lx, ty, ww // 2, wh, 0x0004)
            self._apply_window_rounding(hwnd)
        elif edge == "right":
            self._is_workarea_max = False
            half = ww // 2
            user32.SetWindowPos(ctypes.c_void_p(hwnd), None, lx + half, ty, ww - half, wh, 0x0004)
            self._apply_window_rounding(hwnd)
        elif edge == "top":
            self._is_workarea_max = True
            user32.SetWindowPos(ctypes.c_void_p(hwnd), None, lx, ty, ww, wh, 0x0004)
            self._apply_window_rounding(hwnd, clear=True)

    def _api_toggle_maximize(self) -> None:
        if os.name == "nt":
            with contextlib.suppress(Exception):
                user32, _ = self._configure_win32_sigs()
                hwnd = self._resolve_webview_hwnd()
                wa = _get_windows_work_area()
                if hwnd and wa:
                    lx, ty, ww, wh = wa
                    if self._is_workarea_max or bool(user32.IsZoomed(ctypes.c_void_p(hwnd))):
                        if bool(user32.IsZoomed(ctypes.c_void_p(hwnd))):
                            user32.ShowWindow(ctypes.c_void_p(hwnd), 9)
                        self._is_workarea_max = False
                        rx, ry, rw, rh = self._restore_rect or (lx + max(40, (ww - 1080) // 2), ty + max(30, (wh - 700) // 2), 1080, 700)
                        user32.SetWindowPos(ctypes.c_void_p(hwnd), None, rx, ry, rw, rh, 0x0004)
                        self._apply_window_rounding(hwnd)
                    else:
                        cur = self._api_get_window_rect()
                        self._restore_rect = (cur["x"], cur["y"], cur["w"], cur["h"])
                        self._is_workarea_max = True
                        user32.SetWindowPos(ctypes.c_void_p(hwnd), None, lx, ty, ww, wh, 0x0004)
                        self._apply_window_rounding(hwnd, clear=True)
                    return
        if self._window is not None:
            with contextlib.suppress(Exception):
                if self._is_workarea_max:
                    self._is_workarea_max = False
                    if hasattr(self._window, "restore"):
                        self._window.restore()
                else:
                    self._is_workarea_max = True
                    self._window.maximize()

    def _api_get_init(self) -> dict[str, Any]:
        # WebView2 child HWNDs are guaranteed to exist once JS invokes get_init()
        self._sync_native_titlebar()
        log_hint = str(self._log_file_path) if self._log_file_path else str(self._work_dir / "bot.log")
        return {
            "theme": self._theme_mode,
            "webui_url": self._webui_url,
            "log_path": log_hint,
            "platform": "win" if os.name == "nt" else "posix",
        }

    def _api_get_status(self) -> dict[str, Any]:
        uptime_str = format_uptime(time.time() - self._started_at)
        clients_text = "等待连接..."
        ext_text = ""
        try:
            snap = self._app.get_runtime_status()
            if isinstance(snap, dict):
                cfg_web = getattr(getattr(self._app, "config", None), "webui", None)
                if cfg_web is not None:
                    self._webui_url = build_webui_url(cfg_web.host, cfg_web.port)
                plats = snap.get("platforms") if isinstance(snap.get("platforms"), list) else []
                plat_txt, _, _ = format_platform_summary(plats)
                clients_text = plat_txt
                ext_text = (
                    f"插件 {snap.get('plugins_loaded', 0)}/{snap.get('plugins_total', 0)}  ·  "
                    f"Skill {snap.get('skills_enabled', 0)}  ·  "
                    f"MCP {snap.get('mcp_enabled', 0)}"
                )
        except Exception:
            pass
        log_hint = str(self._log_file_path) if self._log_file_path else str(self._work_dir / "bot.log")
        return {
            "state": self._runtime_state,
            "uptime": uptime_str,
            "webui_url": self._webui_url,
            "clients_text": clients_text,
            "ext_text": ext_text,
            "log_path": log_hint,
        }

    def _api_get_logs(self, since_seq: int) -> dict[str, Any]:
        if since_seq <= 0:
            entries = self._log_handler.get_entries(limit=1200)
        else:
            entries = self._log_handler.get_entries(limit=400, since_seq=since_seq)
        last_seq = since_seq
        if entries:
            last_seq = max(last_seq, int(entries[-1].get("seq") or 0))
        return {"entries": entries, "last_seq": last_seq}

    def _api_set_theme(self, mode: str) -> bool:
        if mode not in ("light", "dark"):
            return False
        self._theme_mode = mode
        self._save_theme_pref(mode)
        self._sync_native_titlebar()
        return True

    def _api_open_webui(self) -> None:
        with contextlib.suppress(Exception):
            webbrowser.open(self._webui_url)

    def _api_open_log_dir(self) -> None:
        target = self._log_file_path.parent if self._log_file_path else self._work_dir
        _open_path_in_os(target)

    def _api_confirm_close(self) -> None:
        if self._on_request_stop is not None:
            with contextlib.suppress(Exception):
                self._on_request_stop()
        if self._window is not None:
            with contextlib.suppress(Exception):
                self._window.destroy()

    def _api_request_close(self) -> None:
        if os.name == "nt":
            # Native Windows Yes/No confirmation (MB_YESNO=4 | MB_ICONQUESTION=0x20)
            hwnd = int(ctypes.windll.user32.FindWindowW(None, self.WINDOW_TITLE) or 0)
            res = ctypes.windll.user32.MessageBoxW(
                ctypes.c_void_p(hwnd) if hwnd else None,
                "确定要停止并退出 Agy Chat Bot 吗？\n\n• 点击「是」将安全停止机器人与 WebUI 并退出；\n• 点击「否」保持运行。",
                "确认关闭 Agy Chat Bot",
                0x24,
            )
            if res != 6:  # IDYES = 6
                return
        self._api_confirm_close()

    def run(self) -> None:
        _enable_windows_dpi_awareness()
        bridge = _WebViewBridge(self)
        bg = "#000000" if self._theme_mode == "dark" else "#FFFFFF"
        is_win = os.name == "nt"
        self._window = self._webview.create_window(
            self.WINDOW_TITLE,
            html=self._html,
            js_api=bridge,
            width=1080,
            height=700,
            min_size=(760, 520),
            frameless=True,
            shadow=False,
            transparent=(not is_win),
            easy_drag=False,
            background_color=bg,
        )
        if is_win:
            with contextlib.suppress(Exception):
                self._window.events.resized += self._on_window_resized
                self._window.events.shown += lambda: self._sync_native_titlebar()
                self._window.events.loaded += lambda: self._sync_native_titlebar()

            def _on_shown() -> None:
                for delay in (0.15, 0.5, 1.2, 2.5, 4.5):
                    time.sleep(delay)
                    self._sync_native_titlebar()

            threading.Thread(target=_on_shown, daemon=True).start()
        gui_backend = "edgechromium" if is_win else None
        self._webview.start(gui=gui_backend, debug=False)


def run_bot_with_desktop_ui(
    *,
    app: Any,
    log_handler: LogRingBufferHandler,
    run_coro_factory: Callable[[Callable[[Callable[[], None]], None]], Any],
    webui_url: str,
    work_dir: Path,
    log_file_path: Path | None = None,
) -> bool:
    """Run BotApplication in a background asyncio thread while hosting the Desktop UI on the main thread.

    Prefers the modern Edge WebView2 Chromium desktop window when pywebview is available,
    falling back gracefully to the built-in Tkinter console window otherwise.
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

    win: Any = None
    try:
        win = _WebViewDesktopApp(
            app=app,
            log_handler=log_handler,
            webui_url=webui_url,
            work_dir=work_dir,
            log_file_path=log_file_path,
            on_request_stop=_trigger_stop,
        )
    except Exception as exc:
        logger.debug("Edge WebView2 桌面端不可用 (%s)，回退到 Tkinter 控制台界面", exc)
        try:
            win = AgyBotDesktopWindow(
                app=app,
                log_handler=log_handler,
                webui_url=webui_url,
                work_dir=work_dir,
                log_file_path=log_file_path,
                on_request_stop=_trigger_stop,
            )
        except Exception as tk_exc:
            logger.warning("无法初始化桌面控制台界面，自动回退到命令行模式: %s", tk_exc)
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
