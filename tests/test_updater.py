from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from agy_chat_bot.updater import (
    UpdateManager,
    classify_archive_path,
    compare_versions,
    detect_archive_prefix,
)


def test_version_comparison_handles_beta_rc_and_stable() -> None:
    assert compare_versions("0.1.0-beta.2", "v0.1.0-beta.3") == -1
    assert compare_versions("v0.1.0-beta.3", "0.1.0-beta.3") == 0
    assert compare_versions("0.1.0-beta.3", "0.1.0-beta.2") == 1
    assert compare_versions("0.1.0-beta.9", "0.1.0-rc.1") == -1
    assert compare_versions("0.1.0-rc.2", "0.1.0") == -1
    assert compare_versions("0.1.0", "0.2.0-beta.1") == -1


def test_classify_archive_path_protects_all_user_data() -> None:
    # Allowed program files
    assert classify_archive_path("src/agy_chat_bot/app.py") == "overwrite"
    assert classify_archive_path("src/agy_chat_bot/webui/static/index.html") == "overwrite"
    assert classify_archive_path("run.py") == "overwrite"
    assert classify_archive_path("templates/config.example.json") == "overwrite"
    assert classify_archive_path("docs/使用说明.md") == "overwrite"
    assert classify_archive_path("scripts/linux/start.sh") == "overwrite"

    # Create-only directories (never overwrite user edits)
    assert classify_archive_path("plugins/example_helper.py") == "create_only"
    assert classify_archive_path("bot_workspace/GEMINI.md") == "create_only"

    # Strictly protected user data & secrets
    assert classify_archive_path("config.json") == "protect"
    assert classify_archive_path("config.local.json") == "protect"
    assert classify_archive_path("data/context.db") == "protect"
    assert classify_archive_path("data/personas.json") == "protect"
    assert classify_archive_path("data/tts/voices/custom_voice.wav") == "protect"
    assert classify_archive_path("skills/my_skill/SKILL.md") == "protect"
    assert classify_archive_path(".venv/Scripts/python.exe") == "protect"
    assert classify_archive_path(".env") == "protect"
    assert classify_archive_path("bot.log") == "protect"
    assert classify_archive_path("src/agy_chat_bot/__pycache__/app.cpython-312.pyc") == "protect"

    # Invalid / Zip-Slip
    assert classify_archive_path("../evil.py") == "invalid"
    assert classify_archive_path("/etc/passwd") == "invalid"
    assert classify_archive_path("C:\\Windows\\win.ini") == "invalid"


def test_detect_archive_prefix() -> None:
    assert detect_archive_prefix(["agy-chat-bot/run.py", "agy-chat-bot/src/agy_chat_bot/app.py"]) == "agy-chat-bot/"
    assert detect_archive_prefix(["run.py", "src/agy_chat_bot/app.py"]) == ""
    assert detect_archive_prefix(["src/agy_chat_bot/app.py", "src/agy_chat_bot/__init__.py"]) == ""


def test_apply_local_zip_preserves_personal_data_and_updates_code(tmp_path: Path) -> None:
    root = tmp_path / "bot"
    data_dir = root / "data"
    (root / "src" / "agy_chat_bot").mkdir(parents=True)
    (data_dir / "tts" / "voices").mkdir(parents=True)
    (root / "plugins").mkdir(parents=True)
    (root / "skills" / "custom_skill").mkdir(parents=True)
    (root / "bot_workspace").mkdir(parents=True)

    # Personal files that MUST NEVER be overwritten or deleted
    (root / "config.json").write_text('{"secret": "my-personal-key"}', encoding="utf-8")
    (data_dir / "context.db").write_bytes(b"SQLITE_CHAT_HISTORY_12345")
    (data_dir / "personas.json").write_text('{"active": "my_persona"}', encoding="utf-8")
    (data_dir / "tts" / "voices" / "my_voice.wav").write_bytes(b"RIFF_MY_VOICE")
    (root / "plugins" / "my_custom_plugin.py").write_text("# user plugin\n", encoding="utf-8")
    (root / "plugins" / "example_helper.py").write_text("# user edited helper\n", encoding="utf-8")
    (root / "skills" / "custom_skill" / "SKILL.md").write_text("# my skill\n", encoding="utf-8")
    (root / "bot_workspace" / "GEMINI.md").write_text("# my personal persona\n", encoding="utf-8")

    # Old program files
    (root / "src" / "agy_chat_bot" / "__init__.py").write_text('__version__ = "0.1.0-beta.2"\n', encoding="utf-8")
    (root / "run.py").write_text("# old run.py\n", encoding="utf-8")

    # Build simulated release zip (including some protected files to prove they are ignored!)
    zip_path = tmp_path / "release.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("agy-chat-bot/src/agy_chat_bot/__init__.py", '__version__ = "0.1.0-beta.3"\n')
        zf.writestr("agy-chat-bot/src/agy_chat_bot/new_module.py", "VALUE = 42\n")
        zf.writestr("agy-chat-bot/run.py", "# new run.py\n")
        zf.writestr("agy-chat-bot/config.json", '{"secret": "OVERWRITTEN"}')
        zf.writestr("agy-chat-bot/data/context.db", b"WIPED")
        zf.writestr("agy-chat-bot/plugins/example_helper.py", "# default helper\n")
        zf.writestr("agy-chat-bot/plugins/brand_new_official.py", "# new official plugin\n")
        zf.writestr("agy-chat-bot/bot_workspace/GEMINI.md", "# default persona\n")

    mgr = UpdateManager(
        project_root=root,
        data_dir=data_dir,
        current_version="0.1.0-beta.2",
        active_pkg_name="agy_chat_bot",
    )
    res = mgr.apply_local_zip(zip_path, target_version="v0.1.0-beta.3")

    assert res["ok"] is True
    assert res["target_version"] == "0.1.0-beta.3"
    assert res["updated_count"] == 2  # __init__.py + run.py
    assert res["created_count"] == 2  # new_module.py + brand_new_official.py
    assert res["skipped_protected_count"] >= 4  # config.json, context.db, example_helper.py, GEMINI.md

    # Verify program files updated
    assert '__version__ = "0.1.0-beta.3"' in (root / "src" / "agy_chat_bot" / "__init__.py").read_text(encoding="utf-8")
    assert (root / "src" / "agy_chat_bot" / "new_module.py").read_text(encoding="utf-8") == "VALUE = 42\n"
    assert (root / "run.py").read_text(encoding="utf-8") == "# new run.py\n"

    # Verify ALL personal files untouched byte-for-byte
    assert (root / "config.json").read_text(encoding="utf-8") == '{"secret": "my-personal-key"}'
    assert (data_dir / "context.db").read_bytes() == b"SQLITE_CHAT_HISTORY_12345"
    assert (data_dir / "personas.json").read_text(encoding="utf-8") == '{"active": "my_persona"}'
    assert (data_dir / "tts" / "voices" / "my_voice.wav").read_bytes() == b"RIFF_MY_VOICE"
    assert (root / "plugins" / "my_custom_plugin.py").read_text(encoding="utf-8") == "# user plugin\n"
    assert (root / "plugins" / "example_helper.py").read_text(encoding="utf-8") == "# user edited helper\n"
    assert (root / "plugins" / "brand_new_official.py").read_text(encoding="utf-8") == "# new official plugin\n"
    assert (root / "skills" / "custom_skill" / "SKILL.md").read_text(encoding="utf-8") == "# my skill\n"
    assert (root / "bot_workspace" / "GEMINI.md").read_text(encoding="utf-8") == "# my personal persona\n"

    # Verify backup created with previous __init__.py
    backup_dir = Path(res["backup_dir"])
    assert (backup_dir / "src" / "agy_chat_bot" / "__init__.py").read_text(encoding="utf-8") == '__version__ = "0.1.0-beta.2"\n'


def test_apply_local_zip_adapts_legacy_agy_bot_package(tmp_path: Path) -> None:
    root = tmp_path / "legacy_bot"
    data_dir = root / "data"
    (root / "src" / "agy_bot").mkdir(parents=True)
    (root / "src" / "agy_bot" / "__init__.py").write_text('__version__ = "0.1.0-beta.2"\n', encoding="utf-8")

    zip_path = tmp_path / "release.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("agy-chat-bot/src/agy_chat_bot/__init__.py", '__version__ = "0.1.0-beta.3"\n')
        zf.writestr("agy-chat-bot/src/agy_chat_bot/helper.py", "from agy_chat_bot import __version__\n")

    mgr = UpdateManager(
        project_root=root,
        data_dir=data_dir,
        current_version="0.1.0-beta.2",
        active_pkg_name="agy_bot",
    )
    res = mgr.apply_local_zip(zip_path)
    assert res["ok"] is True
    assert res["target_version"] == "0.1.0-beta.3"
    assert (root / "src" / "agy_bot" / "helper.py").read_text(encoding="utf-8") == "from agy_bot import __version__\n"


def test_apply_local_zip_rejects_zip_slip(tmp_path: Path) -> None:
    root = tmp_path / "bot"
    (root / "src" / "agy_chat_bot").mkdir(parents=True)
    zip_path = tmp_path / "bad.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("src/agy_chat_bot/app.py", "ok\n")
        zf.writestr("../escape.txt", "evil\n")

    mgr = UpdateManager(project_root=root, data_dir=root / "data")
    with pytest.raises(ValueError, match="不安全路径"):
        mgr.apply_local_zip(zip_path)
    assert not (tmp_path / "escape.txt").exists()
