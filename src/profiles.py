"""跨平台成员资料缓存 —— QQ 官方机器人取名的核心。

当前 QQ 官方适配器（``qq_official`` / ``qq_official_webhook``）没有「获取群成员列表」
的开放接口，``get_group_member_list`` 这类 OneBot 动作在官方协议上不存在。因此
本模块改为**被动累积**：

1. 监听群里每一条消息，把发送者的 ``member_openid`` / 群名片 / 昵称 / 头像写入缓存；
2. 顺带把消息里被 @ 的成员（``mentions``）也写进缓存；
3. 顺手记下群名与最近活跃时间；
4. 抽取时用这份缓存当成员池，查不到名字的用稳定的「群友-XXXXXXXX」马甲。

缓存在磁盘上按 ``平台ID → 群 → 用户`` 三级存放，进程重启不丢。
"""

import hashlib
import re
import time
from typing import Any
from urllib.parse import quote

from astrbot.api import logger

from .config import get_config_value
from .store import load_json, save_json

QQ_OFFICIAL_PLATFORMS = frozenset({"qq_official", "qq_official_webhook"})
DISCORD_PLATFORMS = frozenset({"discord", "discord_bot"})

# SDK 在拿不到资料时给的占位串，不能当名字用。
_PLACEHOLDER_NAMES = frozenset({"unknown", "none", "null", "nil", "undefined"})

PROFILE_FILE_NAME = "identity_profiles.json"


def platform_name(event) -> str:
    try:
        return str(event.get_platform_name() or "").strip().lower()
    except Exception:
        return ""


def platform_id(event) -> str:
    try:
        return str(event.get_platform_id() or event.get_platform_name() or "unknown")
    except Exception:
        return platform_name(event) or "unknown"


def is_qq_official(event) -> bool:
    return platform_name(event) in QQ_OFFICIAL_PLATFORMS


def is_discord(event) -> bool:
    return platform_name(event) in DISCORD_PLATFORMS


def needs_profile_cache(event) -> bool:
    """官方机器人 / Discord 当前没有可用成员列表接口，必须靠缓存兜底。"""
    return is_qq_official(event) or is_discord(event)


# ---------- 取值小工具 ----------


def _value(source: Any, key: str, default: Any = None) -> Any:
    if source is None:
        return default
    if isinstance(source, dict):
        return source.get(key, default)
    return getattr(source, key, default)


def _text(value: Any) -> str:
    if value is None:
        return ""
    return " ".join(str(value).split())


def valid_name(value: Any, user_id: str) -> str:
    name = _text(value)
    if not name or name.lower() in _PLACEHOLDER_NAMES or name == str(user_id):
        return ""
    return name


def _asset_url(asset: Any, size: int | None = None) -> str:
    if asset is None:
        return ""
    if isinstance(asset, str):
        url = asset.strip()
        return url if url.startswith(("https://", "http://")) else ""
    if size is not None and hasattr(asset, "with_size"):
        try:
            asset = asset.with_size(size)
        except Exception:
            pass
    url = str(getattr(asset, "url", "") or "").strip()
    return url if url.startswith(("https://", "http://")) else ""


def _raw_message(event) -> Any:
    return getattr(getattr(event, "message_obj", None), "raw_message", None)


def _raw_author(event) -> Any:
    raw = _raw_message(event)
    author = _value(raw, "author")
    if author:
        return author
    raw_data = _value(raw, "raw_data")
    return _value(raw_data, "author")


def _iter_mentions(event) -> list:
    """取消息里被 @ 的成员（结构因 SDK 版本而异，全部防御性读取）。"""
    raw = _raw_message(event)
    mentions = _value(raw, "mentions")
    if not isinstance(mentions, (list, tuple)):
        raw_data = _value(raw, "raw_data")
        mentions = _value(raw_data, "mentions")
    if not isinstance(mentions, (list, tuple)):
        return []
    return list(mentions)


# 官机 content 里 @ 会被替换成 <@openid>；mentions 字段在 AT 事件下常被平台裁空，
# 所以再从正文里捞一遍作为兜底。
_CONTENT_MENTION = re.compile(r"<@!?([A-Za-z0-9_\-]{2,})>")


def _iter_content_mentions(event) -> list[str]:
    raw = _raw_message(event)
    content = _value(raw, "content")
    if not isinstance(content, str):
        content = _value(_value(raw, "raw_data"), "content")
    if not isinstance(content, str):
        content = getattr(event, "get_message_str", lambda: "")() or ""
    ids = []
    for openid in _CONTENT_MENTION.findall(content or ""):
        if openid and openid.lower() != "all" and openid not in ids:
            ids.append(openid)
    return ids


def _appid_from_event(event) -> str:
    platform = getattr(getattr(event, "bot", None), "platform", None)
    for holder in (platform, getattr(event, "bot", None)):
        if holder is None:
            continue
        appid = str(getattr(holder, "appid", "") or "").strip()
        if appid:
            return appid
        config = getattr(holder, "config", None)
        if config is not None and hasattr(config, "get"):
            appid = str(config.get("appid", "") or "").strip()
            if appid:
                return appid
    return ""


def resolve_appid(plugin, event) -> str:
    """QQ 官方头像地址需要 appid；优先读配置覆盖，其次从平台适配器里挖。"""
    if plugin is not None:
        override = str(get_config_value(plugin.config, "qq_official_appid", "", "qq_official") or "").strip()
        if override:
            return override
    return _appid_from_event(event)


def placeholder_name(group_id: str, user_id: str) -> str:
    """稳定的匿名马甲：同一群同一 openid 永远得到同一个代号。"""
    digest = hashlib.sha256(f"{group_id}\0{user_id}".encode("utf-8")).hexdigest()[:8]
    return f"群友-{digest.upper()}"


# ---------- 缓存主体 ----------


class ProfileCache:
    """``{platform:group}`` 维度的成员资料缓存。"""

    def __init__(
        self,
        path: str,
        *,
        retention_days: int = 60,
        max_users_per_group: int = 500,
        save_interval: float = 5.0,
        collect_mentions: bool = True,
    ):
        self.path = path
        self.retention_days = max(1, int(retention_days or 60))
        self.max_users_per_group = max(20, int(max_users_per_group or 500))
        self.save_interval = max(1.0, float(save_interval or 5.0))
        self.collect_mentions = bool(collect_mentions)

        raw = load_json(path, {})
        self.data: dict[str, Any] = raw if isinstance(raw, dict) else {}
        self.data.setdefault("version", 2)
        self.data.setdefault("groups", {})
        if not isinstance(self.data["groups"], dict):
            self.data["groups"] = {}

        self._dirty = False
        self._last_save = time.time()
        self.prune()

    # ---------- 结构访问 ----------

    @staticmethod
    def key(event) -> str:
        return f"{platform_id(event)}:{event.get_group_id()}"

    def group_entry(self, event, *, create: bool = False) -> dict:
        group_id = str(event.get_group_id() or "")
        if not group_id:
            return {}
        key = self.key(event)
        groups = self.data["groups"]
        entry = groups.get(key)
        if entry is None:
            if not create:
                return {}
            entry = {
                "platform": platform_name(event),
                "group_id": group_id,
                "name": "",
                "updated_at": int(time.time()),
                "users": {},
            }
            groups[key] = entry
        if not isinstance(entry.get("users"), dict):
            entry["users"] = {}
        return entry

    def users(self, event) -> dict[str, dict]:
        return self.group_entry(event).get("users", {})

    def get(self, event, user_id: str) -> dict:
        return self.users(event).get(str(user_id), {})

    def group_name(self, event) -> str:
        entry = self.group_entry(event)
        if entry.get("name"):
            return str(entry["name"])
        # 事件自带的群名（AstrBot 已用 /v2/groups/{openid}/info 补过）
        message = getattr(event, "message_obj", None)
        for source in (
            _value(message, "group"),
            _raw_message(event),
            _value(_raw_message(event), "raw_data"),
        ):
            name = valid_name(_value(source, "group_name"), str(event.get_group_id()))
            if name:
                return name
        return ""

    # ---------- 写入 ----------

    def _remember(self, event, user_id: str, **fields) -> bool:
        user_id = str(user_id or "").strip()
        if not user_id:
            return False
        entry = self.group_entry(event, create=True)
        if not entry:
            return False

        users = entry["users"]
        old = users.get(user_id, {})
        updated = dict(old)
        now = int(time.time())

        name = valid_name(fields.get("name"), user_id)
        card = valid_name(fields.get("card"), user_id)
        avatar = _asset_url(fields.get("avatar"))

        if name:
            updated["name"] = name
        if card:
            updated["card"] = card
        if avatar:
            updated["avatar"] = avatar
        appid = str(fields.get("appid") or "").strip()
        if appid:
            updated["appid"] = appid
        if fields.get("touch", True):
            updated["last_active"] = now
            updated["seen"] = int(old.get("seen", 0)) + 1
        if not old:
            updated.setdefault("first_seen", now)
        updated["updated_at"] = now

        if updated == old:
            return False
        users[user_id] = updated
        entry["updated_at"] = now
        self._dirty = True

        if len(users) > self.max_users_per_group:
            self._trim_group(users)
        return True

    def _trim_group(self, users: dict) -> None:
        overflow = len(users) - self.max_users_per_group
        if overflow <= 0:
            return
        ordered = sorted(
            users.items(),
            key=lambda item: int(
                item[1].get("last_active")
                or item[1].get("updated_at")
                or item[1].get("first_seen")
                or 0
            ),
        )
        for user_id, _ in ordered[:overflow]:
            users.pop(user_id, None)

    def observe(self, event, appid: str = "") -> bool:
        """记录发送者与消息里被 @ 的成员，返回是否有变化。"""
        if event.is_private_chat():
            return False
        if not event.get_group_id():
            return False

        changed = False
        appid = appid or _appid_from_event(event)

        author = _raw_author(event)
        is_bot = bool(_value(author, "bot", False))
        if author and not is_bot:
            sender_id = str(event.get_sender_id() or _value(author, "member_openid") or "")
            sender = getattr(getattr(event, "message_obj", None), "sender", None)
            group_nickname = ""
            get_group_nickname = getattr(event, "get_sender_group_nickname", None)
            if callable(get_group_nickname):
                try:
                    group_nickname = get_group_nickname() or ""
                except Exception:
                    group_nickname = ""
            card = (
                group_nickname
                or _value(author, "member_nickname")
                or _value(author, "card")
                or _value(author, "group_card")
                or _value(sender, "card")
            )
            name = (
                _value(author, "username")
                or _value(author, "nickname")
                or _value(author, "display_name")
                or _value(sender, "nickname")
                or event.get_sender_name()
            )
            avatar = (
                event.get_extra("sender_avatar", "")
                or _value(author, "avatar")
                or _value(author, "avatar_url")
                or getattr(sender, "avatar", None)
            )
            changed = self._remember(
                event,
                sender_id,
                name=name,
                card=card,
                avatar=avatar,
                appid=appid,
            ) or changed

        if self.collect_mentions and needs_profile_cache(event):
            self_id = str(event.get_self_id() or "")
            seen_ids: set[str] = set()
            for mention in _iter_mentions(event):
                if bool(_value(mention, "is_you", False)) or bool(_value(mention, "bot", False)):
                    continue
                mention_id = str(
                    _value(mention, "member_openid")
                    or _value(mention, "id")
                    or _value(mention, "user_openid")
                    or ""
                )
                if not mention_id or mention_id == self_id:
                    continue
                seen_ids.add(mention_id)
                changed = self._remember(
                    event,
                    mention_id,
                    name=_value(mention, "username") or _value(mention, "nickname"),
                    card=_value(mention, "member_nickname") or _value(mention, "card"),
                    avatar=_value(mention, "avatar"),
                    appid=appid,
                    # 被 @ 不等于本人发言，不刷新活跃时间，只进入候选池
                    touch=False,
                ) or changed

            # mentions 被平台裁空时，从正文的 <@openid> 兜底（只知道 id，不知道名字）
            for mention_id in _iter_content_mentions(event):
                if mention_id == self_id or mention_id in seen_ids:
                    continue
                seen_ids.add(mention_id)
                changed = self._remember(
                    event, mention_id, appid=appid, touch=False
                ) or changed

        name = self.group_name(event)
        if name:
            entry = self.group_entry(event, create=True)
            if entry and entry.get("name") != name:
                entry["name"] = name
                entry["updated_at"] = int(time.time())
                self._dirty = True

        return changed

    # ---------- 取名 / 头像 ----------

    async def refresh_user(self, event, user_id: str) -> bool:
        """优先使用 AstrBot 提供的按需用户资料接口刷新昵称/头像。"""
        user_id = str(user_id or "").strip()
        if not user_id or not is_qq_official(event):
            return False
        existing = self.get(event, user_id)
        if valid_name(existing.get("card"), user_id) and _asset_url(existing.get("avatar")):
            return False
        lookup = getattr(event, "get_user_info", None)
        if not callable(lookup):
            return False
        try:
            profile = await lookup(user_id)
        except Exception as exc:
            logger.debug(f"刷新 QQ 用户资料失败: user={user_id} error={exc}")
            return False
        if not isinstance(profile, dict):
            return False
        return self._remember(
            event,
            user_id,
            name=profile.get("username") or profile.get("nickname"),
            card=profile.get("member_nickname") or profile.get("group_nickname"),
            avatar=profile.get("avatar") or profile.get("avatar_url"),
            appid=profile.get("appid") or _appid_from_event(event),
            touch=False,
        )

    def display_name(self, event, user_id: str, fallback: str = "") -> str:
        user_id = str(user_id or "")
        profile = self.get(event, user_id)
        if is_qq_official(event):
            card = valid_name(profile.get("card"), user_id)
            if card:
                return card
        name = valid_name(profile.get("name"), user_id)
        if name:
            return name
        card = valid_name(profile.get("card"), user_id)
        if card:
            return card
        fallback = valid_name(fallback, user_id)
        if fallback:
            return fallback
        return placeholder_name(str(event.get_group_id() or ""), user_id)

    def avatar_url(self, plugin, event, user_id: str, size: int = 640) -> str:
        user_id = str(user_id or "").strip()
        if not user_id:
            return ""

        profile = self.get(event, user_id)
        cached = str(profile.get("avatar", "") or "").strip()
        if user_id == str(event.get_sender_id() or ""):
            cached = str(event.get_extra("sender_avatar", "") or cached).strip()
        if cached.startswith(("https://", "http://")):
            return cached

        if is_qq_official(event):
            appid = str(profile.get("appid", "") or "").strip() or resolve_appid(plugin, event)
            if not appid:
                return ""
            # 官方机器人没有 QQ 号，只能用 openid + appid 拼头像
            return (
                "https://thirdqq.qlogo.cn/qqapp/"
                f"{quote(appid, safe='')}/{quote(user_id, safe='')}/{size}"
            )
        if is_discord(event):
            return ""
        return f"https://q4.qlogo.cn/headimg_dl?dst_uin={quote(user_id, safe='')}&spec={size}"

    # ---------- 持久化 ----------

    def prune(self) -> None:
        """丢掉久未活动的群与成员，避免 json 无限膨胀。"""
        now = time.time()
        limit = self.retention_days * 86400
        groups = self.data.get("groups", {})
        removed = 0
        for key in list(groups.keys()):
            entry = groups.get(key)
            if not isinstance(entry, dict):
                groups.pop(key, None)
                continue
            users = entry.get("users")
            if not isinstance(users, dict):
                groups.pop(key, None)
                continue
            for user_id in list(users.keys()):
                profile = users.get(user_id)
                if not isinstance(profile, dict):
                    users.pop(user_id, None)
                    removed += 1
                    continue
                last = int(profile.get("last_active") or profile.get("updated_at") or 0)
                if last and now - last > limit:
                    users.pop(user_id, None)
                    removed += 1
            if not users and not entry.get("name"):
                groups.pop(key, None)
        if removed:
            self._dirty = True
            logger.info(f"成员资料缓存已清理 {removed} 条过期记录")

    def save(self, force: bool = False) -> bool:
        if not self._dirty:
            return False
        now = time.time()
        if not force and now - self._last_save < self.save_interval:
            return False
        self.data["version"] = 2
        if save_json(self.path, self.data):
            self._dirty = False
            self._last_save = now
            return True
        return False

    def flush(self) -> None:
        self.prune()
        self.save(force=True)

    def group_stats(self) -> tuple[int, int]:
        groups = self.data.get("groups", {})
        users = sum(len(entry.get("users", {})) for entry in groups.values())
        return len(groups), users


def resolve_appid_plugin_free(event) -> str:
    """兼容旧调用名。"""
    return _appid_from_event(event)


__all__ = [
    "DISCORD_PLATFORMS",
    "PROFILE_FILE_NAME",
    "QQ_OFFICIAL_PLATFORMS",
    "ProfileCache",
    "is_discord",
    "is_qq_official",
    "needs_profile_cache",
    "placeholder_name",
    "platform_id",
    "platform_name",
    "resolve_appid",
    "valid_name",
]
