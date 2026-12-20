"""数据目录解析、JSON 原子读写与旧版数据迁移。"""

import json
import os
import shutil
import tempfile

from astrbot.api import logger

# 沿用旧版目录名，保证升级后抽取记录不丢。
PLUGIN_DATA_DIR_NAME = "astrbot_plugin_identity"
LEGACY_PLUGIN_DATA_DIR_NAME = "随机抽身份"
PROFILE_FILE_NAME = "identity_profiles.json"
SCHEMA_VERSION = 4


def _plugin_data_root() -> str:
    """返回 AstrBot 的插件数据根目录，失败时退回相对路径。"""
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

        return get_astrbot_plugin_data_path()
    except Exception:  # pragma: no cover - 仅在极旧版本上触发
        return os.path.join("data", "plugin_data")


def get_data_dir() -> str:
    data_dir = os.path.join(_plugin_data_root(), PLUGIN_DATA_DIR_NAME)
    os.makedirs(data_dir, exist_ok=True)
    return data_dir


def get_plugin_dir() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# ---------- JSON ----------


def load_json(path: str, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except Exception as exc:
        logger.error(f"读取 JSON 失败，使用默认值: path={path} error={exc}")
        return default


def save_json(path: str, data) -> bool:
    """在原目录写临时文件再替换，避免断电/并发写出半截文件。"""
    temp_path = None
    try:
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)
        fd, temp_path = tempfile.mkstemp(
            prefix=f".{os.path.basename(path)}.",
            suffix=".tmp",
            dir=directory,
        )
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
        temp_path = None
        return True
    except Exception as exc:
        logger.error(f"保存 JSON 失败: path={path} error={exc}")
        return False
    finally:
        if temp_path:
            try:
                os.unlink(temp_path)
            except OSError:
                pass


# ---------- 旧数据迁移 ----------


def _copy_missing(source: str, target: str) -> bool:
    """只复制目标尚不存在的文件，绝不覆盖规范化目录中的新数据。"""
    if os.path.abspath(source) == os.path.abspath(target):
        return False
    if not os.path.isfile(source) or os.path.exists(target):
        return False
    try:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copy2(source, target)
        logger.info(f"已迁移旧数据: {source} -> {target}")
        return True
    except Exception as exc:
        logger.warning(f"迁移旧数据失败: {source} error={exc}")
        return False


def migrate_legacy_data(data_dir: str) -> None:
    """把旧的中文数据目录完整迁移到规范化目录（不覆盖新数据）。"""
    legacy_dir = os.path.join(_plugin_data_root(), LEGACY_PLUGIN_DATA_DIR_NAME)
    for filename in (
        "identity_records.db",
        "identity_records.db-wal",
        "identity_records.db-shm",
        PROFILE_FILE_NAME,
    ):
        _copy_missing(os.path.join(legacy_dir, filename), os.path.join(data_dir, filename))

    plugin_dir = get_plugin_dir()
    legacy_sources = [
        os.path.join("data", "plugins", "random_identity", "identity_records.db"),
        os.path.join(legacy_dir, "identity_records.db"),
        os.path.join(legacy_dir, LEGACY_PLUGIN_DATA_DIR_NAME, "identity_records.db"),
        os.path.join(plugin_dir, "data", "identity_records.db"),
    ]

    for source in legacy_sources:
        if not os.path.isabs(source):
            source = os.path.join(os.getcwd(), source)
        _copy_missing(source, os.path.join(data_dir, os.path.basename(source)))
