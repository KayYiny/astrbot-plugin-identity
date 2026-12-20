"""插件配置读取工具。

AstrBot 新版配置面板会把同一分类的字段保存到 ``object`` 分组下；为了兼容
旧版扁平配置文件，这里优先读取分组字段，找不到时回退到顶层字段。
"""

from typing import Any

CONFIG_VERSION = 2

LEGACY_CONFIG_MAP = {
    "identities": ("draw", "identities"),
    "excluded_users": ("draw", "excluded_users"),
    "daily_limit": ("draw", "daily_limit"),
    "subject_unique_per_day": ("draw", "subject_unique_per_day"),
    "at_subject_default": ("draw", "at_subject_default"),
    "at_requester_default": ("draw", "at_requester_default"),
    "keyword_trigger_enabled": ("draw", "keyword_trigger_enabled"),
    "active_days": ("activity", "active_days"),
    "active_ratio": ("activity", "active_ratio"),
    "linked_subject_ratio": ("activity", "linked_subject_ratio"),
    "show_avatar": ("display", "show_avatar"),
    "graph_output": ("display", "graph_output"),
    "graph_show_avatar": ("display", "graph_show_avatar"),
    "graph_max_nodes": ("display", "graph_max_nodes"),
    "qq_official_collect_mentions": ("qq_official", "qq_official_collect_mentions"),
    "qq_official_markdown": ("qq_official", "qq_official_markdown"),
    "qq_official_appid": ("qq_official", "qq_official_appid"),
    "profile_retention_days": ("data", "profile_retention_days"),
    "max_members_per_group": ("data", "max_members_per_group"),
}


def get_config_value(config: Any, key: str, default=None, group: str = ""):
    if group:
        section = config.get(group, {})
        if isinstance(section, dict) and key in section:
            return section[key]
    return config.get(key, default)


def migrate_legacy_config(config: Any) -> bool:
    """把 v2.x 扁平配置一次性迁移到新版分组结构。

    AstrBot 在加载 schema 时会保留 ``invisible`` 的旧字段，因此插件启动时可以
    安全地把旧值复制到分组中。迁移完成后写入版本标记，后续不再覆盖面板修改。
    """
    try:
        version = int(config.get("_config_version", 1))
    except (TypeError, ValueError):
        version = 1
    if version >= CONFIG_VERSION:
        return False

    changed = False
    for legacy_key, (group, key) in LEGACY_CONFIG_MAP.items():
        if legacy_key not in config:
            continue
        section = config.setdefault(group, {})
        if not isinstance(section, dict):
            continue
        value = config[legacy_key]
        # v2.7 把旧默认 40 个节点升级为 200；显式设置的其他值保持不变。
        if key == "graph_max_nodes" and value == 40:
            value = 200
        section[key] = value
        changed = True

    config["_config_version"] = CONFIG_VERSION
    save = getattr(config, "save_config", None)
    if callable(save):
        save()
    return True
