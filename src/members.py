"""成员表获取与成员池构建。

- ``aiocqhttp``（NapCat / LLOneBot 等）：直接调用 ``get_group_member_list``；
- ``discord``：从 guild 成员列表取；
- ``qq_official`` / ``qq_official_webhook``：**没有接口**，只能用
  :class:`profiles.ProfileCache` 累积出来的成员当池子。
"""

from typing import Any

from astrbot.api import logger

from .profiles import (
    ProfileCache,
    is_discord,
    is_qq_official,
    platform_name,
    valid_name,
)


def _to_timestamp(value: Any) -> float | None:
    """把秒/毫秒/字符串时间戳统一成秒。"""
    try:
        ts = float(value)
    except (TypeError, ValueError):
        return None
    if ts <= 0:
        return None
    while ts > 1e11:  # 毫秒级
        ts /= 1000.0
    return ts


def _normalize(user_id: Any, *, name: Any = "", card: Any = "", avatar: Any = "", last_active=None, is_bot=False):
    uid = str(user_id or "").strip()
    if not uid:
        return None
    return {
        "user_id": uid,
        "name": valid_name(name, uid),
        "card": valid_name(card, uid),
        "avatar": str(avatar or "").strip(),
        "last_active": _to_timestamp(last_active),
        "is_bot": bool(is_bot),
    }


# ---------- 真实成员表 ----------


async def fetch_roster(event) -> list[dict]:
    """尽力获取真实群成员表；不支持的平台返回空列表。"""
    group_id = str(event.get_group_id() or "")
    if not group_id:
        return []

    platform = platform_name(event)
    if platform == "aiocqhttp":
        return await _fetch_onebot_roster(event, group_id)
    if is_discord(event):
        return _fetch_discord_roster(event, group_id)
    return []


async def _fetch_onebot_roster(event, group_id: str) -> list[dict]:
    api = getattr(getattr(event, "bot", None), "api", None)
    if api is None:
        return []
    try:
        group_arg: Any = int(group_id) if group_id.isdigit() else group_id
    except (TypeError, ValueError):
        group_arg = group_id

    payload = None
    try:
        payload = await api.call_action(
            "get_group_member_list", group_id=group_arg, no_cache=True
        )
    except Exception as exc:
        logger.debug(f"get_group_member_list(no_cache) 失败，改为普通调用: {exc}")
        try:
            payload = await api.call_action("get_group_member_list", group_id=group_arg)
        except Exception as exc2:
            logger.warning(f"获取群成员列表失败: {exc2}")
            return []

    if isinstance(payload, dict) and isinstance(payload.get("data"), list):
        payload = payload["data"]
    if not isinstance(payload, list):
        logger.warning(f"群成员列表返回结构异常: {type(payload)}")
        return []

    roster = []
    for member in payload:
        if not isinstance(member, dict):
            continue
        entry = _normalize(
            member.get("user_id"),
            name=member.get("nickname"),
            card=member.get("card"),
            last_active=member.get("last_sent_time"),
        )
        if entry:
            roster.append(entry)
    return roster


def _fetch_discord_roster(event, group_id: str) -> list[dict]:
    client = getattr(event, "client", None) or getattr(event, "bot", None)
    if client is None:
        return []
    if not hasattr(client, "get_channel"):
        for attr in ("client", "_client", "discord_client", "_discord_client"):
            candidate = getattr(client, attr, None)
            if candidate is not None and hasattr(candidate, "get_channel"):
                client = candidate
                break
    try:
        channel = client.get_channel(int(group_id))
    except Exception:
        return []
    guild = getattr(channel, "guild", None)
    if guild is None:
        return []

    roster = []
    for member in getattr(guild, "members", []) or []:
        display = (
            getattr(member, "display_name", "")
            or getattr(member, "nick", "")
            or getattr(member, "global_name", "")
            or getattr(member, "name", "")
        )
        entry = _normalize(
            getattr(member, "id", ""),
            name=getattr(member, "name", ""),
            card=display,
            is_bot=getattr(member, "bot", False),
        )
        if entry:
            roster.append(entry)
    return roster


# ---------- 成员池 ----------


def build_pool(
    cache: ProfileCache,
    event,
    roster: list[dict],
    excluded: set[str],
) -> list[dict]:
    """把真实成员表与资料缓存合并成候选池。

    有真实成员表时以它为准（顺带剔除退群的人）；没有时（QQ 官方）只能
    使用缓存里说过的那些人。
    """
    group_id = str(event.get_group_id() or "")
    excluded = {str(item) for item in excluded if str(item).strip()}

    pool: dict[str, dict] = {}
    roster_ids: set[str] = set()

    for member in roster:
        uid = str(member.get("user_id") or "")
        if not uid or member.get("is_bot") or uid in excluded:
            continue
        roster_ids.add(uid)
        pool[uid] = {
            "user_id": uid,
            "name": member.get("card") or member.get("name") or "",
            "last_active": member.get("last_active"),
            "source": "roster",
        }

    cached_users = cache.users(event)
    for uid, profile in cached_users.items():
        uid = str(uid)
        if uid in excluded or uid == "0":
            continue
        if roster_ids and uid not in roster_ids:
            # 有成员表时以成员表为准：缓存里但已不在群的人不参与抽取
            continue
        entry = pool.get(uid)
        if entry is None:
            entry = {
                "user_id": uid,
                "name": "",
                "last_active": None,
                "source": "cache",
            }
            pool[uid] = entry
        profile_name = valid_name(profile.get("card"), uid) or valid_name(
            profile.get("name"), uid
        )
        if not entry.get("name"):
            entry["name"] = profile_name
        cached_active = _to_timestamp(profile.get("last_active"))
        if cached_active and (not entry.get("last_active") or cached_active > entry["last_active"]):
            entry["last_active"] = cached_active

    candidates = list(pool.values())
    if not candidates and is_qq_official(event):
        logger.info(
            f"QQ官方群 {group_id} 成员缓存为空：需要有人先在群里说过话才能抽取"
        )
    return candidates


def pool_snapshot(cache: ProfileCache, event, limit: int = 20) -> tuple[int, list[str]]:
    """给管理指令用的成员池快照。"""
    users = cache.users(event)
    names = []
    for uid, profile in users.items():
        name = valid_name(profile.get("card"), uid) or valid_name(
            profile.get("name"), uid
        )
        names.append(f"{name or '未命名'}({uid})")
    return len(users), names[:limit]
