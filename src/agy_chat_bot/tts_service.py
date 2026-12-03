from __future__ import annotations

import asyncio
import logging
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import aiohttp

from .config import TTSConfig

logger = logging.getLogger(__name__)

from dataclasses import replace
import json

_VOICE_TAG_RE = re.compile(
    r"<agy_voice(?:\s+([^>]*))?>\s*([\s\S]*?)\s*</agy_voice>",
    re.IGNORECASE,
)
_VOICE_EMO_ATTR_RE = re.compile(r"""(?:emotion|style|instruct)\s*=\s*(?:"([^"]+)"|'([^']+)'|([^\s"'>]+))""", re.IGNORECASE)
_CODE_BLOCK_RE = re.compile(r"```[\s\S]*?```")
_INLINE_CODE_RE = re.compile(r"`([^`]*)`")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_MD_SYNTAX_RE = re.compile(r"[*_~#>|]+")
_VOICE_REQUEST_RE = re.compile(
    r"(?:(?:来|发|给|说|录|回|整)[一两\d]*[句条个段声]?(?:的)?语音|语音(?:回复|说|讲|回我|发|聊聊|叫|播报)|用语音|念出来|读出来|(?:说|讲|念|读)给我听|听听(?:你的)?声音|听你(?:说|讲)话|voice\s*reply|speak\s*this)",
    re.IGNORECASE,
)
_EMOTION_ALIASES: dict[str, str] = {
    "default": "calm",
    "normal": "calm",
    "calm": "calm",
    "neutral": "calm",
    "平静": "calm",
    "默认": "calm",
    "安静": "calm",
    "shy": "shy",
    "embarrassed": "shy",
    "害羞": "shy",
    "腼腆": "shy",
    "脸红": "shy",
    "sad": "sad",
    "depressed": "sad",
    "cry": "sad",
    "grieved": "sad",
    "委屈": "sad",
    "难过": "sad",
    "低落": "sad",
    "伤心": "sad",
    "抑郁": "sad",
    "happy": "happy",
    "glad": "happy",
    "warm": "happy",
    "smile": "happy",
    "开心": "happy",
    "高兴": "happy",
    "温柔": "happy",
    "愉悦": "happy",
    "anxious": "anxious",
    "nervous": "anxious",
    "panic": "anxious",
    "worried": "anxious",
    "慌张": "anxious",
    "紧张": "anxious",
    "焦急": "anxious",
    "担心": "anxious",
}


def normalize_voice_emotion(raw: str) -> str:
    key = (raw or "").strip().lower()
    if not key:
        return ""
    return _EMOTION_ALIASES.get(key, key)


def extract_voice_utterances(text: str) -> tuple[str, list[tuple[str, str]]]:
    """Extract `<agy_voice [emotion="..."]>...</agy_voice>` blocks.

    Returns `(remaining_text, [(utterance_text, normalized_emotion), ...])`.
    """
    if not text or "<agy_voice" not in text.lower():
        return text, []
    voices: list[tuple[str, str]] = []

    def _repl(match: re.Match[str]) -> str:
        attrs = match.group(1) or ""
        inner = (match.group(2) or "").strip()
        emo = ""
        if attrs:
            m_emo = _VOICE_EMO_ATTR_RE.search(attrs)
            if m_emo:
                emo = normalize_voice_emotion(m_emo.group(1) or m_emo.group(2) or m_emo.group(3) or "")
        if inner:
            voices.append((inner, emo))
        return ""

    cleaned = _VOICE_TAG_RE.sub(_repl, text)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, voices


def extract_voice_tags(text: str) -> tuple[str, list[str]]:
    """Extract `<agy_voice>...</agy_voice>` blocks from model output.

    Returns `(remaining_text, voice_segments)`.
    """
    cleaned, pairs = extract_voice_utterances(text)
    return cleaned, [t for t, _ in pairs]


def resolve_emotion_tts_config(
    cfg: TTSConfig,
    emotion: str,
    *,
    voices_dir: Path | None = None,
) -> TTSConfig:
    """Return an effective TTSConfig overriding ref_audio_path/prompt_text/instruct_text/speed_factor."""
    raw_emo = (emotion or "").strip()
    emo = normalize_voice_emotion(raw_emo)
    if (cfg.provider or "").strip().lower() != "gpt_sovits":
        return cfg

    # Free-form natural-language style instruction (e.g. style="极轻极细、带着委屈哭腔")
    known_keys = {"calm", "shy", "sad", "happy", "anxious"}
    if raw_emo and emo not in known_keys and len(raw_emo) >= 4:
        return replace(cfg, instruct_text=raw_emo)

    target_emo = emo or "calm"

    search_dirs: list[Path] = []
    if voices_dir is not None:
        search_dirs.append(Path(voices_dir))
    if (cfg.ref_audio_path or "").strip():
        ref_parent = Path(cfg.ref_audio_path).parent
        if ref_parent not in search_dirs:
            search_dirs.append(ref_parent)

    for vdir in search_dirs:
        manifest = vdir / "voices.json"
        if not manifest.is_file():
            continue
        try:
            raw = json.loads(manifest.read_text(encoding="utf-8-sig"))
        except Exception:
            continue
        emotions_map = raw.get("emotions") if isinstance(raw, dict) else None
        if not isinstance(emotions_map, dict):
            continue
        entry = emotions_map.get(target_emo)
        if not isinstance(entry, dict):
            continue
        new_ref = cfg.ref_audio_path
        fname = str(entry.get("file") or "").strip()
        if fname and "/" not in fname and "\\" not in fname and ".." not in fname:
            target = (vdir / fname).resolve()
            if target.parent == vdir.resolve() and target.is_file():
                new_ref = str(target)
        new_prompt = str(entry.get("prompt_text") or cfg.prompt_text).strip()
        new_instruct = str(entry.get("instruct_text") or cfg.instruct_text or "").strip()
        new_lang = str(entry.get("prompt_lang") or cfg.prompt_lang or "zh").strip()
        new_speed = float(entry.get("speed_factor") or cfg.speed_factor or 1.0)
        return replace(
            cfg,
            ref_audio_path=new_ref,
            prompt_text=new_prompt,
            instruct_text=new_instruct,
            prompt_lang=new_lang,
            speed_factor=new_speed,
        )
    return cfg


def clean_text_for_tts(text: str) -> str:
    """Strip Markdown/code/URLs so TTS speaks clean natural sentences."""
    s = (text or "").strip()
    if not s:
        return ""
    s = _CODE_BLOCK_RE.sub(" ", s)
    s = _MD_LINK_RE.sub(r"\1", s)
    s = _INLINE_CODE_RE.sub(r"\1", s)
    s = _URL_RE.sub(" ", s)
    s = _MD_SYNTAX_RE.sub(" ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def user_requested_voice(text: str) -> bool:
    return bool(_VOICE_REQUEST_RE.search(text or ""))


def should_auto_voice_reply(
    *,
    cfg: TTSConfig,
    trigger_text: str,
    trigger_has_audio: bool,
    reply_text: str,
    explicit_voice_tags: list[str],
) -> tuple[list[str], bool]:
    """Decide what utterances (if any) should be spoken as voice.

    Returns `(utterances_to_speak, suppress_plain_text)`.
    """
    if not cfg.enabled:
        return [], False

    if explicit_voice_tags:
        cleaned = [clean_text_for_tts(v) for v in explicit_voice_tags]
        cleaned = [v for v in cleaned if v]
        return cleaned, False

    mode = (cfg.trigger_mode or "smart").strip().lower()
    if mode == "tag_only":
        return [], False

    plain = clean_text_for_tts(reply_text)
    if not plain:
        return [], False

    max_chars = max(20, int(cfg.max_chars or 120))
    if mode == "always_short":
        if len(plain) <= max_chars:
            return [plain], (not cfg.also_send_text)
        return [], False

    # Default: "smart" mode — trigger on incoming audio message or explicit user request
    if trigger_has_audio or user_requested_voice(trigger_text):
        if len(plain) <= max_chars:
            return [plain], (not cfg.also_send_text)
        # If user explicitly asked for voice on a slightly longer reply, speak the first max_chars cleanly
        if user_requested_voice(trigger_text):
            return [plain[:max_chars]], False
    return [], False


async def _synthesize_gpt_sovits(text: str, cfg: TTSConfig) -> tuple[bytes, str]:
    api_base = (cfg.api_base or "http://127.0.0.1:9880").rstrip("/")
    url = f"{api_base}/tts" if not api_base.endswith("/tts") else api_base
    ref_audio = (cfg.ref_audio_path or "").strip()
    if not ref_audio:
        raise ValueError("GPT-SoVITS 未配置参考音频路径 (tts.ref_audio_path)")

    # Avoid cut5 splitting on every comma (which runs 5+ sequential passes and triggers timeouts on 4GB GPUs).
    # Use cut0 (single pass) for short replies <= 65 chars, cut1 (every 4 sentences) for longer text.
    split_method = "cut0" if len(text) <= 65 else "cut1"
    payload: dict[str, Any] = {
        "text": text,
        "text_lang": (cfg.text_lang or "auto").strip() or "auto",
        "ref_audio_path": ref_audio,
        "prompt_text": (cfg.prompt_text or "").strip(),
        "instruct_text": (cfg.instruct_text or "").strip(),
        "prompt_lang": (cfg.prompt_lang or "zh").strip() or "zh",
        "text_split_method": split_method,
        "batch_size": 1,
        "parallel_infer": True,
        "repetition_penalty": 1.35,
        "speed_factor": float(cfg.speed_factor or 1.0),
        "media_type": "wav",
        "streaming_mode": False,
    }
    timeout = aiohttp.ClientTimeout(total=max(60.0, float(cfg.timeout_seconds or 60.0)))
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(url, json=payload) as resp:
            if resp.status >= 400:
                detail = (await resp.text())[:300]
                raise RuntimeError(f"GPT-SoVITS HTTP {resp.status}: {detail}")
            data = await resp.read()
            if not data:
                raise RuntimeError("GPT-SoVITS 返回空音频")
            ctype = (resp.headers.get("Content-Type") or "").lower()
            ext = "mp3" if "mpeg" in ctype or "mp3" in ctype else ("ogg" if "ogg" in ctype else "wav")
            return data, ext


async def _synthesize_openai_compatible(text: str, cfg: TTSConfig) -> tuple[bytes, str]:
    api_base = (cfg.api_base or "").rstrip("/")
    if not api_base:
        raise ValueError("OpenAI 兼容 TTS 未配置 api_base")
    url = api_base if api_base.endswith("/audio/speech") else f"{api_base}/audio/speech"
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if (cfg.api_key or "").strip():
        headers["Authorization"] = f"Bearer {cfg.api_key.strip()}"
    payload: dict[str, Any] = {
        "model": (cfg.model or "tts-1").strip(),
        "input": text,
        "voice": (cfg.voice or "alloy").strip(),
        "response_format": "mp3",
        "speed": float(cfg.speed_factor or 1.0),
    }
    timeout = aiohttp.ClientTimeout(total=max(10.0, float(cfg.timeout_seconds or 45.0)))
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(url, json=payload, headers=headers) as resp:
            if resp.status >= 400:
                detail = (await resp.text())[:300]
                raise RuntimeError(f"TTS API HTTP {resp.status}: {detail}")
            data = await resp.read()
            if not data:
                raise RuntimeError("TTS API 返回空音频")
            return data, "mp3"


async def _synthesize_edge_tts(text: str, cfg: TTSConfig) -> tuple[bytes, str]:
    try:
        import edge_tts  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError("缺少依赖 edge-tts，请先执行: pip install edge-tts") from exc

    voice = (cfg.voice or "zh-CN-XiaoyiNeural").strip() or "zh-CN-XiaoyiNeural"
    spd = float(cfg.speed_factor or 1.0)
    pct = int(round((spd - 1.0) * 100))
    rate = f"{pct:+d}%"
    comm = edge_tts.Communicate(text, voice=voice, rate=rate)
    chunks: list[bytes] = []
    async for chunk in comm.stream():
        if chunk.get("type") == "audio" and chunk.get("data"):
            chunks.append(chunk["data"])
    audio = b"".join(chunks)
    if not audio:
        raise RuntimeError("Edge-TTS 未返回有效音频数据")
    return audio, "mp3"


async def synthesize_speech(text: str, cfg: TTSConfig) -> tuple[bytes, str]:
    """Synthesize speech bytes according to `cfg.provider`.

    Returns `(audio_bytes, ext)` where `ext` is `"wav"`, `"mp3"`, or `"ogg"`.
    """
    clean = clean_text_for_tts(text)
    if not clean:
        raise ValueError("待合成语音文本为空")

    provider = (cfg.provider or "gpt_sovits").strip().lower()
    if provider == "gpt_sovits":
        return await _synthesize_gpt_sovits(clean, cfg)
    if provider == "openai_compatible":
        return await _synthesize_openai_compatible(clean, cfg)
    if provider == "edge_tts":
        return await _synthesize_edge_tts(clean, cfg)
    raise ValueError(f"不支持的 TTS 引擎: {provider}")


async def convert_audio_to_ogg_opus(audio_bytes: bytes, src_ext: str = "wav") -> bytes | None:
    """Convert WAV/MP3 bytes to Telegram-friendly OGG/OPUS using ffmpeg if available."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None

    def _run() -> bytes | None:
        with tempfile.TemporaryDirectory(prefix="agy_tts_") as tmp:
            src = Path(tmp) / f"in.{src_ext.lstrip('.') or 'wav'}"
            dst = Path(tmp) / "out.ogg"
            src.write_bytes(audio_bytes)
            proc = subprocess.run(
                [ffmpeg, "-y", "-i", str(src), "-c:a", "libopus", "-b:a", "48k", "-vn", str(dst)],
                capture_output=True,
                timeout=30,
            )
            if proc.returncode == 0 and dst.is_file() and dst.stat().st_size > 0:
                return dst.read_bytes()
            return None

    return await asyncio.to_thread(_run)
