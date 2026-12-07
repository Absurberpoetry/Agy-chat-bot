"""In-app self-updater for Agy Chat Bot (GitHub Releases + local ZIP sideload).

Behaves like a mobile app package upgrade:
- Checks GitHub Releases (including prereleases such as v0.1.0-beta.x)
- Downloads release ZIP with real-time progress reporting
- Strictly updates ONLY program files (`src/`, `run.py`, `docs/`, `templates/`,
  `scripts/`, root launcher scripts/manifests)
- NEVER overwrites or deletes user data: `config.json`, `data/` (SQLite chats,
  long-term memories, RAG index, voices, personas, token logs), `plugins/`,
  `skills/`, `bot_workspace/`, `.venv/`, `.git/`
- Automatically creates a rollback backup before writing and restores it if any
  error occurs mid-upgrade
- Supports detached breakaway restart so the WebUI smoothly reconnects to the
  upgraded process
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal

from . import __version__

logger = logging.getLogger(__name__)

DEFAULT_UPDATE_REPO = "Absurberpoetry/Agy-chat-bot"
_USER_AGENT = f"Agy-Chat-Bot/{__version__}"
_CHECK_CACHE_SECONDS = 300.0
_MAX_BACKUPS = 3
_MAX_UPLOAD_ZIP_BYTES = 120 * 1024 * 1024  # 120 MB safety cap

ArchiveAction = Literal["overwrite", "create_only", "protect", "invalid"]

_ROOT_PROGRAM_FILES = frozenset(
    {
        "run.py",
        "pyproject.toml",
        "requirements.txt",
        "README.md",
        "LICENSE",
        "NOTICE",
        ".gitignore",
        "install.bat",
        "start.bat",
        "start_gui.bat",
        "start_background.bat",
        "stop.bat",
    }
)

_OVERWRITE_TOP_DIRS = frozenset({"src", "docs", "templates", "scripts"})
_CREATE_ONLY_TOP_DIRS = frozenset({"plugins", "bot_workspace"})
_PROTECTED_TOP_NAMES = frozenset(
    {
        "data",
        "skills",
        ".venv",
        "venv",
        ".git",
        "dist",
        "logs",
        "__pycache__",
        ".pytest_cache",
        "config.json",
        ".env",
        "bot.log",
        "bot.pid",
    }
)
_PROTECTED_SUFFIXES = (".db", ".sqlite", ".sqlite3", ".log", ".pid", ".pyc", ".pyo", ".env")

_SEMVER_RE = re.compile(
    r"^\s*v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:[-._]?(alpha|a|beta|b|rc|pre|dev)[-._]?(\d+)?)?",
    re.IGNORECASE,
)
_PRE_ORDER = {"dev": 0, "alpha": 1, "a": 1, "beta": 2, "b": 2, "pre": 3, "rc": 4}


def normalize_version_str(raw: str) -> str:
    s = (raw or "").strip()
    if s.lower().startswith("v"):
        s = s[1:].strip()
    return s


def parse_version_tuple(raw: str) -> tuple[int, int, int, int, int, int]:
    """Parse version string into a sortable tuple.

    Tuple layout: (major, minor, patch, is_stable, pre_rank, pre_num).
    Stable releases have is_stable=1 so 0.1.0 > 0.1.0-rc.1 > 0.1.0-beta.3 > 0.1.0-beta.2.
    """
    s = (raw or "").strip()
    m = _SEMVER_RE.match(s)
    if not m:
        return (0, 0, 0, 0, 0, 0)
    major = int(m.group(1) or 0)
    minor = int(m.group(2) or 0)
    patch = int(m.group(3) or 0)
    pre_tag = (m.group(4) or "").lower()
    pre_num = int(m.group(5) or 0)
    if not pre_tag:
        return (major, minor, patch, 1, 99, 0)
    return (major, minor, patch, 0, _PRE_ORDER.get(pre_tag, 0), pre_num)


def compare_versions(current: str, candidate: str) -> int:
    """Return -1 if candidate > current, 0 if equal, 1 if current > candidate."""
    cur_t = parse_version_tuple(current)
    cand_t = parse_version_tuple(candidate)
    if cand_t > cur_t:
        return -1
    if cand_t < cur_t:
        return 1
    return 0


def detect_archive_prefix(names: list[str]) -> str:
    """Detect a single common top-level directory prefix in a ZIP archive."""
    file_parts: list[list[str]] = []
    for raw in names:
        clean = raw.replace("\\", "/").strip("/")
        if not clean or clean.startswith("__MACOSX"):
            continue
        parts = [p for p in clean.split("/") if p]
        if parts:
            file_parts.append(parts)
    if not file_parts:
        return ""
    first = file_parts[0][0]
    # Only strip top folder if every entry lives under it AND the top folder is not itself a known repo root dir
    known_roots = _OVERWRITE_TOP_DIRS | _CREATE_ONLY_TOP_DIRS | _PROTECTED_TOP_NAMES | {"tests"}
    if first in known_roots:
        return ""
    if all(len(p) >= 2 and p[0] == first for p in file_parts):
        return first + "/"
    return ""


def classify_archive_path(rel_path: str) -> ArchiveAction:
    """Classify a normalized archive-relative path for safe zero-data-loss overlay."""
    norm = rel_path.replace("\\", "/").strip()
    if not norm or norm.startswith("/") or "\x00" in norm:
        return "invalid"
    if re.match(r"^[A-Za-z]:", norm):
        return "invalid"
    parts = [p for p in norm.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        return "invalid"

    lower_parts = [p.lower() for p in parts]
    top = parts[0]
    top_lower = lower_parts[0]
    leaf_lower = lower_parts[-1]

    if "__pycache__" in lower_parts or ".git" in lower_parts:
        return "protect"
    if top_lower in {x.lower() for x in _PROTECTED_TOP_NAMES}:
        return "protect"
    if leaf_lower.endswith(_PROTECTED_SUFFIXES):
        return "protect"
    # Protect any config*.json outside templates/
    if top_lower != "templates" and leaf_lower.startswith("config") and leaf_lower.endswith(".json"):
        return "protect"

    if len(parts) == 1:
        if top in _ROOT_PROGRAM_FILES:
            return "overwrite"
        return "protect"

    if top in _OVERWRITE_TOP_DIRS:
        return "overwrite"
    if top in _CREATE_ONLY_TOP_DIRS:
        return "create_only"

    # Fail-closed: anything else (e.g. unknown root folders, tests/, personal files) is not touched
    return "protect"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _build_urllib_opener(proxy_url: str = "") -> urllib.request.OpenerDirector:
    px = (
        (proxy_url or "").strip()
        or os.environ.get("HTTPS_PROXY", "").strip()
        or os.environ.get("HTTP_PROXY", "").strip()
        or os.environ.get("https_proxy", "").strip()
        or os.environ.get("http_proxy", "").strip()
    )
    handlers: list[Any] = []
    if px:
        handlers.append(urllib.request.ProxyHandler({"http": px, "https": px}))
    return urllib.request.build_opener(*handlers)


def _adapt_legacy_pkg_content(rel_path: str, data: bytes, active_pkg_name: str) -> tuple[str, bytes]:
    """Remap src/agy_chat_bot/* to src/<active_pkg_name>/* when running in a legacy package tree."""
    if active_pkg_name == "agy_chat_bot":
        return rel_path, data
    norm = rel_path.replace("\\", "/")
    out_path = norm
    if norm.startswith("src/agy_chat_bot/"):
        out_path = f"src/{active_pkg_name}/" + norm[len("src/agy_chat_bot/") :]
    if out_path.endswith(".py"):
        try:
            text = data.decode("utf-8")
            text = re.sub(r"\bagy_chat_bot\b", active_pkg_name, text)
            return out_path, text.encode("utf-8")
        except UnicodeDecodeError:
            return out_path, data
    return out_path, data


@dataclass
class UpdateManager:
    """Manages GitHub Release checks, package downloads, safe overlay installs, and restarts."""

    project_root: Path
    data_dir: Path
    proxy_url_getter: Callable[[], str] = lambda: ""
    repo: str = ""
    current_version: str = field(default_factory=lambda: __version__)
    active_pkg_name: str = field(default_factory=lambda: __name__.split(".")[0])

    def __post_init__(self) -> None:
        self.project_root = Path(self.project_root).resolve()
        self.data_dir = Path(self.data_dir).resolve()
        self.repo = (self.repo or os.environ.get("AGY_UPDATE_REPO", "").strip() or DEFAULT_UPDATE_REPO)
        self._lock = threading.Lock()
        self._worker: threading.Thread | None = None
        self._state: dict[str, Any] = {
            "phase": "idle",  # idle | checking | downloading | applying | ready_restart | restarting | error
            "progress_percent": 0,
            "downloaded_bytes": 0,
            "total_bytes": 0,
            "message": "",
            "error": "",
            "current_version": self.current_version,
            "repo": self.repo,
            "active_pkg_name": self.active_pkg_name,
            "latest_release": None,
            "has_update": False,
            "checked_at": 0.0,
            "restart_required": False,
            "last_apply_result": None,
        }

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return json.loads(json.dumps(self._state, ensure_ascii=False))

    def _set_state(self, **kwargs: Any) -> None:
        with self._lock:
            self._state.update(kwargs)

    def _updates_dir(self) -> Path:
        d = self.data_dir / "updates"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _get_proxy_url(self) -> str:
        try:
            return str(self.proxy_url_getter() or "").strip()
        except Exception:
            return ""

    def check_for_updates(self, *, force: bool = False) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            cached = self._state.get("latest_release")
            checked_at = float(self._state.get("checked_at") or 0.0)
            phase = self._state.get("phase")
            if phase in ("downloading", "applying", "restarting"):
                return json.loads(json.dumps(self._state, ensure_ascii=False))
            if not force and cached is not None and (now - checked_at) < _CHECK_CACHE_SECONDS:
                return json.loads(json.dumps(self._state, ensure_ascii=False))
            self._state["phase"] = "checking"
            self._state["error"] = ""
            self._state["message"] = "正在向 GitHub 检查最新版本..."

        api_url = f"https://api.github.com/repos/{self.repo}/releases?per_page=10"
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": _USER_AGENT,
        }
        gh_token = os.environ.get("GITHUB_TOKEN", "").strip()
        if gh_token:
            headers["Authorization"] = f"Bearer {gh_token}"

        try:
            opener = _build_urllib_opener(self._get_proxy_url())
            req = urllib.request.Request(api_url, headers=headers, method="GET")
            with opener.open(req, timeout=20) as resp:
                raw_list = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            msg = f"GitHub API 返回 HTTP {exc.code}"
            if exc.code == 403:
                msg = "GitHub API 访问频率受限（HTTP 403），可稍后重试或直接上传本地更新包 (.zip)"
            elif exc.code == 404:
                msg = f"未找到更新仓库 {self.repo} 的 Release 发布记录"
            self._set_state(phase="error", error=msg, message=msg)
            return self.get_status()
        except Exception as exc:
            msg = f"检查更新失败（请确认网络或代理配置可用）：{exc}"
            self._set_state(phase="error", error=msg, message=msg)
            return self.get_status()

        if not isinstance(raw_list, list):
            msg = "GitHub Releases 返回数据格式异常"
            self._set_state(phase="error", error=msg, message=msg)
            return self.get_status()

        candidates = [r for r in raw_list if isinstance(r, dict) and not r.get("draft")]
        if not candidates:
            self._set_state(
                phase="idle",
                checked_at=now,
                latest_release=None,
                has_update=False,
                message="当前仓库暂无已发布的 Release 版本",
                error="",
            )
            return self.get_status()

        # Pick highest version (preferring newest semver, then publish order)
        best = max(
            candidates,
            key=lambda r: (
                parse_version_tuple(str(r.get("tag_name") or "")),
                str(r.get("published_at") or ""),
            ),
        )
        tag = str(best.get("tag_name") or "").strip()
        assets = best.get("assets") if isinstance(best.get("assets"), list) else []
        zip_asset = None
        for a in assets:
            if isinstance(a, dict) and str(a.get("name") or "").lower().endswith(".zip"):
                zip_asset = a
                break

        download_url = ""
        asset_name = ""
        asset_size = 0
        if zip_asset is not None:
            download_url = str(zip_asset.get("browser_download_url") or "").strip()
            asset_name = str(zip_asset.get("name") or "").strip()
            asset_size = int(zip_asset.get("size") or 0)
        else:
            download_url = str(best.get("zipball_url") or "").strip()
            asset_name = f"agy-chat-bot-{tag or 'latest'}.zip"

        release_info = {
            "tag_name": tag,
            "version": normalize_version_str(tag),
            "name": str(best.get("name") or tag).strip(),
            "body": str(best.get("body") or "").strip(),
            "html_url": str(best.get("html_url") or "").strip(),
            "published_at": str(best.get("published_at") or "").strip(),
            "prerelease": bool(best.get("prerelease")),
            "asset_name": asset_name,
            "asset_size": asset_size,
            "download_url": download_url,
        }
        has_update = compare_versions(self.current_version, tag) < 0
        msg = (
            f"发现新版本 {tag}（当前 v{normalize_version_str(self.current_version)}）"
            if has_update
            else f"当前已是最新版本（v{normalize_version_str(self.current_version)}）"
        )
        self._set_state(
            phase="idle",
            checked_at=now,
            latest_release=release_info,
            has_update=has_update,
            message=msg,
            error="",
        )
        return self.get_status()

    def start_download_and_apply(self, *, force_reinstall: bool = False) -> dict[str, Any]:
        with self._lock:
            if self._state.get("phase") in ("downloading", "applying", "restarting"):
                return {"ok": False, "error": "已有更新任务正在进行中", "status": dict(self._state)}
            rel = self._state.get("latest_release")

        if not rel:
            st = self.check_for_updates(force=True)
            rel = st.get("latest_release")
            if not rel:
                return {"ok": False, "error": st.get("error") or "未获取到可安装的更新版本", "status": st}

        if not force_reinstall and compare_versions(self.current_version, str(rel.get("tag_name") or "")) >= 0:
            return {
                "ok": False,
                "error": f"当前版本 v{normalize_version_str(self.current_version)} 已是最新（如需重新覆盖安装可开启强制重装）",
                "status": self.get_status(),
            }

        download_url = str(rel.get("download_url") or "").strip()
        if not download_url:
            return {"ok": False, "error": "该 Release 未提供可下载的 .zip 更新包", "status": self.get_status()}

        self._set_state(
            phase="downloading",
            progress_percent=1,
            downloaded_bytes=0,
            total_bytes=int(rel.get("asset_size") or 0),
            message=f"正在下载更新包 {rel.get('asset_name') or rel.get('tag_name')}...",
            error="",
        )
        t = threading.Thread(
            target=self._download_and_apply_worker,
            args=(dict(rel),),
            name="agy-updater",
            daemon=True,
        )
        self._worker = t
        t.start()
        return {"ok": True, "status": self.get_status()}

    def _download_and_apply_worker(self, rel: dict[str, Any]) -> None:
        tag = str(rel.get("tag_name") or "latest").strip()
        safe_tag = re.sub(r"[^A-Za-z0-9._-]+", "_", tag) or "latest"
        asset_name = re.sub(r"[^A-Za-z0-9._-]+", "_", str(rel.get("asset_name") or f"{safe_tag}.zip"))
        if not asset_name.lower().endswith(".zip"):
            asset_name += ".zip"
        dest_dir = self._updates_dir() / safe_tag
        dest_dir.mkdir(parents=True, exist_ok=True)
        tmp_zip = dest_dir / f"{asset_name}.part"
        final_zip = dest_dir / asset_name

        headers = {"User-Agent": _USER_AGENT}
        gh_token = os.environ.get("GITHUB_TOKEN", "").strip()
        if gh_token and "github.com" in str(rel.get("download_url") or ""):
            headers["Authorization"] = f"Bearer {gh_token}"

        try:
            opener = _build_urllib_opener(self._get_proxy_url())
            req = urllib.request.Request(str(rel["download_url"]), headers=headers, method="GET")
            with opener.open(req, timeout=60) as resp:
                cl = resp.headers.get("Content-Length")
                total = int(cl) if cl and cl.isdigit() else int(rel.get("asset_size") or 0)
                downloaded = 0
                with tmp_zip.open("wb") as fh:
                    while True:
                        chunk = resp.read(64 * 1024)
                        if not chunk:
                            break
                        downloaded += len(chunk)
                        if downloaded > _MAX_UPLOAD_ZIP_BYTES:
                            raise ValueError("更新包体积超过安全限制（120 MB）")
                        fh.write(chunk)
                        pct = int(min(85, (downloaded * 85) / total)) if total > 0 else 40
                        self._set_state(
                            phase="downloading",
                            downloaded_bytes=downloaded,
                            total_bytes=total,
                            progress_percent=max(2, pct),
                            message=f"正在下载更新包... {downloaded / (1024 * 1024):.2f} MB"
                            + (f" / {total / (1024 * 1024):.2f} MB" if total > 0 else ""),
                        )
            os.replace(tmp_zip, final_zip)
        except Exception as exc:
            with contextlib.suppress(OSError):
                tmp_zip.unlink(missing_ok=True)
            msg = f"下载更新包失败：{exc}"
            logger.exception("下载更新包失败")
            self._set_state(phase="error", error=msg, message=msg)
            return

        try:
            self.apply_local_zip(final_zip, target_version=tag)
        except Exception as exc:
            msg = f"应用更新失败：{exc}"
            logger.exception("应用更新失败")
            self._set_state(phase="error", error=msg, message=msg)

    def apply_local_zip(self, zip_path: Path, *, target_version: str = "") -> dict[str, Any]:
        """Validate and apply a local release ZIP with strict user-data preservation & rollback."""
        zip_path = Path(zip_path).resolve()
        if not zip_path.is_file():
            raise FileNotFoundError(f"找不到更新包文件: {zip_path}")

        self._set_state(
            phase="applying",
            progress_percent=88,
            message="正在校验更新包完整性...",
            error="",
        )

        with zipfile.ZipFile(zip_path, "r") as zf:
            bad = zf.testzip()
            if bad is not None:
                raise ValueError(f"更新包损坏，校验失败文件: {bad}")
            infos = [info for info in zf.infolist() if not info.is_dir()]
            prefix = detect_archive_prefix([info.filename for info in infos])

            planned: list[tuple[zipfile.ZipInfo, str, ArchiveAction]] = []
            skipped_protected = 0
            has_program_src = False

            for info in infos:
                raw_name = info.filename.replace("\\", "/")
                if prefix and raw_name.startswith(prefix):
                    rel = raw_name[len(prefix) :]
                else:
                    rel = raw_name
                rel = rel.lstrip("/")
                if not rel:
                    continue
                action = classify_archive_path(rel)
                if action == "invalid":
                    raise ValueError(f"更新包包含不安全路径，已拒绝安装: {raw_name}")
                if action == "protect":
                    skipped_protected += 1
                    continue
                if rel.startswith("src/"):
                    has_program_src = True
                planned.append((info, rel, action))

            if not planned or not has_program_src:
                raise ValueError("该压缩包不是有效的 Agy Chat Bot 程序更新包（缺少 src/ 程序代码）")

            self._set_state(
                phase="applying",
                progress_percent=92,
                message=f"正在无损覆盖 {len(planned)} 个程序文件（个人数据与配置保持不变）...",
            )

            ts = time.strftime("%Y%m%d_%H%M%S")
            cur_tag = re.sub(r"[^A-Za-z0-9._-]+", "_", normalize_version_str(self.current_version) or "unknown")
            backup_dir = self._updates_dir() / f"backup_{cur_tag}_{ts}"
            backup_dir.mkdir(parents=True, exist_ok=True)

            old_req_path = self.project_root / "requirements.txt"
            old_req_hash = _sha256_bytes(old_req_path.read_bytes()) if old_req_path.is_file() else ""

            updated_files: list[str] = []
            created_files: list[str] = []
            backed_up: list[tuple[Path, Path]] = []  # (target, backup_copy)
            newly_created_targets: list[Path] = []

            try:
                for info, rel, action in planned:
                    raw_data = zf.read(info)
                    target_rel, final_data = _adapt_legacy_pkg_content(rel, raw_data, self.active_pkg_name)
                    target = (self.project_root / target_rel).resolve()
                    # Double check containment inside project_root
                    target.relative_to(self.project_root)

                    if action == "create_only" and target.exists():
                        skipped_protected += 1
                        continue

                    target.parent.mkdir(parents=True, exist_ok=True)
                    if target.exists():
                        if target.is_file() and target.read_bytes() == final_data:
                            continue
                        bcopy = backup_dir / target_rel
                        bcopy.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(target, bcopy)
                        backed_up.append((target, bcopy))
                        tmp_target = target.with_name(f".{target.name}.agy_upd_tmp")
                        tmp_target.write_bytes(final_data)
                        os.replace(tmp_target, target)
                        updated_files.append(target_rel)
                    else:
                        tmp_target = target.with_name(f".{target.name}.agy_upd_tmp")
                        tmp_target.write_bytes(final_data)
                        os.replace(tmp_target, target)
                        newly_created_targets.append(target)
                        created_files.append(target_rel)
            except Exception:
                # Rollback everything cleanly!
                logger.exception("覆盖程序文件时出错，正在自动回滚至更新前备份")
                for tgt in newly_created_targets:
                    with contextlib.suppress(OSError):
                        tgt.unlink(missing_ok=True)
                for tgt, bcopy in backed_up:
                    with contextlib.suppress(OSError):
                        shutil.copy2(bcopy, tgt)
                raise

        # Sync pip dependencies only if requirements.txt actually changed
        deps_synced = False
        deps_note = ""
        new_req_hash = _sha256_bytes(old_req_path.read_bytes()) if old_req_path.is_file() else ""
        if new_req_hash and new_req_hash != old_req_hash:
            self._set_state(
                phase="applying",
                progress_percent=96,
                message="检测到依赖清单变化，正在同步 Python 依赖...",
            )
            try:
                creationflags = 0x08000000 if os.name == "nt" else 0
                proc = subprocess.run(
                    [sys.executable, "-m", "pip", "install", "-r", str(old_req_path), "--quiet"],
                    cwd=str(self.project_root),
                    capture_output=True,
                    text=True,
                    timeout=180,
                    creationflags=creationflags,
                )
                if proc.returncode == 0:
                    deps_synced = True
                    deps_note = "已自动同步新增依赖"
                else:
                    deps_note = f"依赖同步返回非零状态（可手动执行 pip install -r requirements.txt）"
            except Exception as exc:
                deps_note = f"依赖自动同步跳过：{exc}"

        self._prune_old_backups()

        # Detect newly installed version string from disk
        installed_ver = target_version
        init_file = self.project_root / "src" / self.active_pkg_name / "__init__.py"
        if init_file.is_file():
            m = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', init_file.read_text(encoding="utf-8", errors="ignore"))
            if m:
                installed_ver = m.group(1)

        result = {
            "ok": True,
            "target_version": installed_ver or target_version,
            "updated_count": len(updated_files),
            "created_count": len(created_files),
            "skipped_protected_count": skipped_protected,
            "backup_dir": str(backup_dir),
            "deps_synced": deps_synced,
            "deps_note": deps_note,
            "applied_at": time.time(),
        }
        msg = (
            f"更新已安装就绪（更新 {len(updated_files)} 个、新增 {len(created_files)} 个程序文件，"
            f"已保护 {skipped_protected} 项个人配置/数据）— 点击「立即重启」即可生效"
        )
        self._set_state(
            phase="ready_restart",
            progress_percent=100,
            message=msg,
            error="",
            restart_required=True,
            last_apply_result=result,
        )
        logger.info("自更新完成: %s", result)
        return result

    def _prune_old_backups(self) -> None:
        udir = self._updates_dir()
        backups = sorted(
            [p for p in udir.iterdir() if p.is_dir() and p.name.startswith("backup_")],
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for old in backups[_MAX_BACKUPS:]:
            with contextlib.suppress(OSError):
                shutil.rmtree(old, ignore_errors=True)

    def schedule_restart(
        self,
        *,
        on_shutdown: Callable[[], Any] | None = None,
        delay_seconds: float = 0.45,
    ) -> dict[str, Any]:
        """Spawn a detached breakaway relauncher and cleanly exit the current process."""
        self._set_state(
            phase="restarting",
            message="正在重启 Agy Chat Bot 以加载新版本，页面将在几秒内自动重连...",
            error="",
        )

        old_pid = os.getpid()
        cmd = [sys.executable, *sys.argv]
        cwd = str(self.project_root)

        # Tiny cross-platform relauncher script: waits for old PID to exit, then launches the exact same command
        relaunch_code = (
            "import os, subprocess, sys, time\n"
            f"old_pid = {old_pid}\n"
            f"cmd = {json.dumps(cmd, ensure_ascii=False)}\n"
            f"cwd = {json.dumps(cwd, ensure_ascii=False)}\n"
            "def _alive(pid):\n"
            "    if os.name == 'nt':\n"
            "        import ctypes\n"
            "        h = ctypes.windll.kernel32.OpenProcess(0x100000, False, pid)\n"
            "        if not h:\n"
            "            return False\n"
            "        code = ctypes.c_ulong(0)\n"
            "        ok = ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code))\n"
            "        ctypes.windll.kernel32.CloseHandle(h)\n"
            "        return bool(ok and code.value == 259)\n"
            "    try:\n"
            "        os.kill(pid, 0)\n"
            "        return True\n"
            "    except OSError:\n"
            "        return False\n"
            "deadline = time.time() + 15.0\n"
            "while time.time() < deadline and _alive(old_pid):\n"
            "    time.sleep(0.25)\n"
            "time.sleep(0.4)\n"
            "kw = {'cwd': cwd, 'close_fds': True}\n"
            "if os.name == 'nt':\n"
            "    kw['creationflags'] = 0x00000008 | 0x00000200 | 0x08000000\n"
            "else:\n"
            "    kw['start_new_session'] = True\n"
            "subprocess.Popen(cmd, **kw)\n"
        )

        # Spawn helper detached AND broken away from Windows Job Object (KILL_ON_JOB_CLOSE)
        spawn_kw: dict[str, Any] = {
            "cwd": cwd,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
        }
        if os.name == "nt":
            # DETACHED_PROCESS (0x8) | CREATE_NEW_PROCESS_GROUP (0x200) | CREATE_NO_WINDOW (0x08000000) | CREATE_BREAKAWAY_FROM_JOB (0x01000000)
            spawn_kw["creationflags"] = 0x00000008 | 0x00000200 | 0x08000000 | 0x01000000
        else:
            spawn_kw["start_new_session"] = True

        # Use python.exe / pythonw.exe (prefer current executable)
        try:
            subprocess.Popen([sys.executable, "-c", relaunch_code], **spawn_kw)
        except OSError:
            # Fallback without CREATE_BREAKAWAY_FROM_JOB if OS policy disallows breakaway
            if os.name == "nt":
                spawn_kw["creationflags"] = 0x00000008 | 0x00000200 | 0x08000000
                subprocess.Popen([sys.executable, "-c", relaunch_code], **spawn_kw)
            else:
                raise

        def _exit_soon() -> None:
            time.sleep(max(0.2, delay_seconds))
            if callable(on_shutdown):
                with contextlib.suppress(Exception):
                    on_shutdown()
            time.sleep(1.5)
            os._exit(0)

        threading.Thread(target=_exit_soon, name="agy-update-exit", daemon=True).start()
        return {"ok": True, "restarting": True, "old_pid": old_pid}
