"""随机抽身份插件 v2.12.1

最大的变化是**支持 QQ 官方机器人**（``qq_official`` / ``qq_official_webhook``）：
当前 QQ 官方适配器没有「获取群成员列表」接口，本插件改为在群里被动累积成员资料
（群名片、昵称、头像），把这份缓存当成成员池来抽取，因此官机也能正确
显示被抽中群友的名字。

其余改造见 CHANGELOG。
"""

import asyncio
import os
import re
import time
import uuid
from collections import defaultdict

import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star

from .src.config import get_config_value, migrate_legacy_config
from .src.db import RecordStore
from .src.members import build_pool, fetch_roster, pool_snapshot
from .src.picker import describe_pool, pick
from .src.profiles import (
    PROFILE_FILE_NAME,
    ProfileCache,
    is_qq_official,
    platform_name,
    resolve_appid,
)
from .src.render import (
    batch_result,
    draw_result,
    set_result_flags,
    text_result,
)
from .src.store import SCHEMA_VERSION, get_data_dir, migrate_legacy_data

try:  # 渲染模块不可用时插件照常加载，榜单回退文字版
    from .src.graph import render_relation_graph
except Exception as _graph_import_error:  # pragma: no cover - 仅在模块损坏时触发
    render_relation_graph = None
    logger.warning(f"关系图模块加载失败，榜单将使用文字版: {_graph_import_error}")

PLUGIN_VERSION = "v2.12.1"

# 关系图里同一种身份固定同一种颜色；身份多于颜色数时按顺序循环。
GRAPH_COLORS = (
    "#E67E22",
    "#2980B9",
    "#27AE60",
    "#8E44AD",
    "#C0392B",
    "#16A085",
    "#D4AC0D",
    "#7F8C8D",
)

# 官机默认只推送 @机器人 的消息；这条提示会在"池子空"时直接告诉用户怎么改。
MESSAGE_SCOPE_HINT = (
    "解决办法：在群聊里点机器人头像 → 资料页右上角「...」/「设置」→ "
    "把「机器人可获取的群聊消息范围」改为「获取群内全部消息」，然后重启机器人。\n"
    "（需要最新版手机 QQ，通常要群主才能改；Webhook 模式还需在开放平台回调里勾选 GROUP_MESSAGE_CREATE）\n"
    "改不了也没关系：让群友各自 @我 随便说一句话，每个人就会被记录进池子。"
)

# 官机 / 部分适配器会把 @ 变成可见标记，解析指令前先清掉。
_AT_MARKUP = (
    re.compile(r"<qqbot-at-user[^>]*/?>"),
    re.compile(r"<@!?[A-Za-z0-9_\-]+>"),
    re.compile(r"\[CQ:at,qq=[^\]]*\]"),
)


def _register_observer(func):
    """用较高优先级注册消息监听。

    AstrBot 按 ``extras_configs['priority']`` 降序执行 handler，而任意插件调用
    ``event.stop_event()`` 都会让后面的 handler 全部跳过。成员资料是"漏一条就少
    一个人"的数据，因此把监听器排到最前面；顺带兼容不接受 priority 参数的旧版本。
    """
    try:
        return filter.event_message_type(filter.EventMessageType.ALL, priority=100)(func)
    except TypeError:
        return filter.event_message_type(filter.EventMessageType.ALL)(func)


class RandomIdentityPlugin(Star):
    """配置驱动式随机抽身份插件。"""

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        migrate_legacy_config(self.config)

        data_dir = get_data_dir()
        migrate_legacy_data(data_dir)
        self.data_dir = data_dir
        self.db_path = os.path.join(data_dir, "identity_records.db")
        self.profile_path = os.path.join(data_dir, PROFILE_FILE_NAME)

        self.store = RecordStore(self.db_path)
        self.store.set_meta("schema_version", SCHEMA_VERSION)
        purged = self.store.purge_inactive_relations()
        if purged:
            logger.info(f"已清理 {purged} 条被替换的旧身份关系")
        seeded = self.store.seed_active_relations(self._identity_capacities())
        if seeded:
            logger.info(f"已从历史抽取记录初始化 {seeded} 条当前有效身份关系")

        self.profiles = ProfileCache(
            self.profile_path,
            retention_days=self._int_config("profile_retention_days", 60, "data"),
            max_users_per_group=self._int_config("max_members_per_group", 500, "data"),
            collect_mentions=self._bool_config("qq_official_collect_mentions", True, "qq_official"),
        )
        self._last_prune = time.time()

        groups, users = self.profiles.group_stats()
        logger.info(
            f"随机抽身份插件已加载 {PLUGIN_VERSION} "
            f"(SQLite + 成员资料缓存: {groups} 群 / {users} 人) 数据目录: {data_dir}"
        )

    # ---------- 配置 ----------

    def config_value(self, key: str, default=None, group: str = ""):
        """读取分组配置，并兼容 v2.x 的扁平配置文件。"""
        return get_config_value(self.config, key, default, group)

    def _int_config(self, key: str, default: int, group: str = "") -> int:
        try:
            return int(self.config_value(key, default, group))
        except (TypeError, ValueError):
            return default

    def _bool_config(self, key: str, default: bool, group: str = "") -> bool:
        return bool(self.config_value(key, default, group))

    def _identities(self) -> list[str]:
        raw = self.config_value("identities", [], "draw") or []
        identities: list[str] = []
        for item in raw:
            name = str(item).strip()
            if name and name not in identities:
                identities.append(name)
        return identities

    def _identity_capacities(self) -> dict[str, int]:
        capacities: dict[str, int] = {}
        raw = self.config_value("identity_slot_rules", [], "draw") or []
        for item in raw:
            if not isinstance(item, dict):
                continue
            kind = str(item.get("identity") or item.get("name") or "").strip()
            if not kind:
                continue
            try:
                capacity = int(item.get("capacity", 1) or 1)
            except (TypeError, ValueError):
                capacity = 1
            capacities[kind] = max(1, min(20, capacity))
        return capacities

    def _capacity_for(self, kind: str) -> int:
        return max(1, min(20, self._identity_capacities().get(kind, 1)))

    def _total_leaderboard_limit(self) -> int:
        value = self._int_config("total_leaderboard_limit", 100, "display")
        return 0 if value == 0 else max(1, min(1000, value))

    def _current_identity_rows(self, event: AstrMessageEvent, user_id: str) -> list[dict]:
        group_id, platform = self._scope(event)
        rows = self.store.active_relations(group_id, platform, user_id=user_id)
        return [
            {
                "kind": str(row["kind"]),
                "name": self._resolve_name(event, str(row["subject_id"]), str(row["subject_name"])),
                "subject_id": str(row["subject_id"]),
                "user_name": str(row["user_name"] or ""),
            }
            for row in rows
        ]

    def _my_identity_text(self, event, user_id: str, sender_name: str) -> str:
        """「我的身份」命令的正文；抽卡次数用完时也用它。"""
        identities = self._identities()
        if not identities:
            return "暂无配置身份。"
        by_kind: dict[str, list[str]] = {kind: [] for kind in identities}
        for row in self._current_identity_rows(event, user_id):
            by_kind.setdefault(row["kind"], []).append(row["name"])

        lines = ["当前拥有的有效身份："]
        for kind in identities:
            names = by_kind.get(kind, [])
            if names:
                lines.append(f"✅ {sender_name}的{kind}：{'、'.join(names)}")
            else:
                lines.append(f"⬜ {kind}：未拥有")
        return "\n".join(lines)

    def _active_days(self) -> int:
        return max(0, self._int_config("active_days", 7, "activity"))

    def _active_ratio(self) -> int:
        return min(100, max(0, self._int_config("active_ratio", 90, "activity")))

    def _daily_limit(self) -> int:
        # 每种身份每天固定只能抽取一次。
        return 1

    def _graph_max_nodes(self) -> int:
        # 0 表示不限制；正数时限制为 1~1000。
        value = self._int_config("graph_max_nodes", 200, "display")
        return 0 if value == 0 else max(1, min(1000, value))

    def _linked_subject_ratio(self) -> int:
        return min(100, max(0, self._int_config("linked_subject_ratio", 40, "activity")))

    def _at_requester_default(self) -> bool:
        return self._bool_config("at_requester_default", True, "draw")

    def _unique_subject(self) -> bool:
        return self._bool_config("subject_unique_per_day", False, "draw")

    def _keyword_allowed(self, event: AstrMessageEvent) -> bool:
        if self._bool_config("keyword_trigger_enabled", True, "draw"):
            return True
        return bool(getattr(event, "is_at_or_wake_command", False))

    @staticmethod
    def _scope(event: AstrMessageEvent) -> tuple[str, str]:
        """返回当前记录作用域：群 ID + 平台适配器名称。"""
        platform = platform_name(event) or str(event.get_platform_id() or "").strip()
        return str(event.get_group_id() or ""), platform

    def _excluded_ids(self, *extra: str) -> set[str]:
        excluded = {
            str(item).strip()
            for item in (self.config_value("excluded_users", [], "draw") or [])
            if str(item).strip()
        }
        excluded.update({"0"})
        for item in extra:
            text = str(item or "").strip()
            if text:
                excluded.add(text)
        return excluded

    # ---------- 消息监听：累积成员资料 ----------

    @_register_observer
    async def observe_members(self, event: AstrMessageEvent) -> None:
        """记录群成员资料与活跃时间；官机取名完全依赖这一步。"""
        if event.is_private_chat() or not event.get_group_id():
            return
        try:
            changed = self.profiles.observe(event, appid=resolve_appid(self, event))
            event.set_extra("_identity_profiles_observed", True)
            if changed:
                self.profiles.save()
            if time.time() - self._last_prune > 3600:
                self._last_prune = time.time()
                self.profiles.prune()
        except Exception as exc:
            logger.debug(f"成员资料记录失败: {exc}")

    # ---------- 工具 ----------

    @staticmethod
    def _normalize_text(text: str) -> str:
        text = str(text or "")
        for pattern in _AT_MARKUP:
            text = pattern.sub(" ", text)
        return " ".join(text.split())

    @staticmethod
    def _after_keyword(text: str, keyword: str) -> str:
        """取命令关键字之后的参数（兼容唤醒前缀与 @ 标记）。"""
        index = text.find(keyword)
        return text[index + len(keyword) :].strip() if index >= 0 else ""

    def _resolve_name(self, event: AstrMessageEvent, user_id: str, fallback: str = "") -> str:
        group_id, platform = self._scope(event)
        fallback = fallback or self.store.latest_known_name(
            group_id, platform, str(user_id)
        )
        return self.profiles.display_name(event, user_id, fallback=fallback)

    def _empty_pool_hint(self, event: AstrMessageEvent, user_id: str = "") -> str:
        """候选为空时给出准确原因，而不是笼统的"没数据"。"""
        if not is_qq_official(event):
            return "暂时无法获取群成员列表，请确保 Bot 有相应权限（如 OneBot 的群成员读取权限）。"

        users = self.profiles.users(event)
        if not users:
            return (
                "本群还没有记录到任何成员。\n"
                "当前 QQ 官方适配器没有群成员列表接口，插件只能记录「平台推送给机器人的消息」。\n"
                + MESSAGE_SCOPE_HINT
            )

        excluded = self._excluded_ids(user_id, str(event.get_self_id() or ""))
        others = [
            uid for uid in users if str(uid) != str(user_id or "") and str(uid) not in excluded
        ]
        if not others:
            return (
                "本群目前只记录到你自己（和机器人本身），没有其他群友可以抽。\n"
                "原因：机器人现在只收到了「@机器人」的消息，其他群友的普通发言没有被推送给机器人"
                "（QQ 官方机器人的默认档位）。\n\n" + MESSAGE_SCOPE_HINT + "\n"
                "改好并重启机器人后，群友正常聊天就会被自动记录。\n"
                "临时办法：让大家发消息时 @ 一下我，或发「@我 + @某个群友」的消息。"
            )

        return (
            f"本群已记录 {len(users)} 人，但当前没有可用候选"
            "（可能都被排除用户列表挡住了）。可用「成员池」指令查看明细。"
        )

    # ---------- 核心抽取 ----------

    async def _candidates(self, event: AstrMessageEvent, user_id: str, kind: str) -> list[dict]:
        """构造本次抽取的候选池。"""
        group_id, platform = self._scope(event)
        bot_id = str(event.get_self_id() or "")

        # 抽的人自己也进池子（下一次就可能被别人抽到）
        if not event.get_extra("_identity_profiles_observed", False):
            self.profiles.observe(event, appid=resolve_appid(self, event))
            event.set_extra("_identity_profiles_observed", True)

        roster = await fetch_roster(event)
        pool = build_pool(self.profiles, event, roster, self._excluded_ids(user_id, bot_id))
        logger.debug(
            f"抽取候选 group={group_id} kind={kind} "
            f"{describe_pool(pool, self._active_days())}"
        )
        return pool

    async def _draw_one(self, event: AstrMessageEvent, kind: str, with_at: bool):
        if event.is_private_chat():
            yield text_result(event, "该功能仅在群聊中可用哦~")
            return

        group_id, platform = self._scope(event)
        user_id = str(event.get_sender_id() or "")
        if not group_id:
            yield text_result(event, "无法获取群组信息")
            return

        sender_name = self._resolve_name(event, user_id)
        if self.store.count_today(group_id, platform, user_id, kind) >= self._daily_limit():
            yield text_result(event, self._my_identity_text(event, user_id, sender_name))
            return

        fresh_drawer = not self.store.today_user_records(group_id, platform, user_id) and not self.store.active_relations(
            group_id, platform, user_id=user_id
        )
        pool = await self._candidates(event, user_id, kind)
        if not pool:
            yield text_result(event, self._empty_pool_hint(event, user_id))
            return

        normal_pool = pool
        if self._unique_subject():
            used = self.store.subject_used_today(group_id, platform, kind)
            filtered = [item for item in pool if item["user_id"] not in used]
            if filtered:
                normal_pool = filtered

        linked_ids = (
            self.store.active_subject_ids(group_id, platform)
            if fresh_drawer
            else set()
        )
        linked_candidates = [
            item for item in pool if str(item.get("user_id")) in linked_ids
        ] if fresh_drawer else []
        target = pick(
            pool,
            active_days=self._active_days(),
            active_ratio=self._active_ratio(),
            linked_candidates=linked_candidates,
            fallback_candidates=normal_pool,
            linked_ratio=self._linked_subject_ratio(),
            use_link_bias=fresh_drawer,
        )
        if target is None:
            yield text_result(event, self._empty_pool_hint(event, user_id))
            return

        subject_id = str(target["user_id"])
        await self.profiles.refresh_user(event, subject_id)
        subject_name = self._resolve_name(event, subject_id, target.get("name") or "")
        avatar_url = self.profiles.avatar_url(self, event, subject_id)
        _record_id, _replaced_rows = self.store.add_and_activate(
            group_id=group_id,
            user_id=user_id,
            subject_id=subject_id,
            subject_name=subject_name,
            with_at=with_at,
            kind=kind,
            platform=platform,
            user_name=sender_name,
            capacity=self._capacity_for(kind),
        )
        logger.info(
            f"用户 {user_id} 在群 {group_id} 抽取了 {kind}: {subject_name}({subject_id})"
        )

        yield draw_result(
            self,
            event,
            kind=kind,
            user_id=user_id,
            subject_id=subject_id,
            subject_name=subject_name,
            avatar_url=avatar_url,
            with_at=with_at,
            with_at_requester=self._at_requester_default(),
            sender_name=sender_name,
        )

    # ---------- 动态指令：今日{身份} / 抽{身份} ----------

    @filter.regex(r"^(?:今日(?!身份榜单|身份帮助|关系图)|抽)")
    async def on_dynamic_draw(self, event: AstrMessageEvent):
        text = self._normalize_text(event.get_message_str())
        match = re.match(r"^(?:今日|抽)(.+?)(@?)$", text)
        if not match:
            return
        identity = match.group(1).strip()
        if not identity:
            return
        if identity not in self._identities():
            return
        if not self._keyword_allowed(event):
            return

        with_at = bool(match.group(2))
        if not with_at and self._bool_config("at_subject_default", False, "draw"):
            with_at = True

        async for result in self._draw_one(event, identity, with_at):
            yield result
        event.stop_event()

    # ---------- 一次性抽取所有身份 ----------

    @filter.command("来随机吧", alias={"抽取全部身份", "lssjb"})
    async def roll_all_identities(self, event: AstrMessageEvent):
        if event.is_private_chat():
            yield text_result(event, "该功能仅在群聊中可用哦~")
            return

        group_id, platform = self._scope(event)
        user_id = str(event.get_sender_id() or "")
        if not group_id:
            yield text_result(event, "无法获取群组信息")
            return

        identities = self._identities()
        if not identities:
            yield text_result(event, "暂无配置身份，请在插件面板中添加身份角色。")
            return

        sender_name = self._resolve_name(event, user_id)
        drawn = self.store.today_user_records(group_id, platform, user_id)
        to_draw = [
            kind
            for kind in identities
            if self.store.count_today(group_id, platform, user_id, kind) < self._daily_limit()
        ]
        current_rows = self._current_identity_rows(event, user_id)
        if not to_draw:
            yield text_result(event, self._my_identity_text(event, user_id, sender_name))
            return

        pool = await self._candidates(event, user_id, to_draw[0])
        if not pool:
            yield text_result(event, self._empty_pool_hint(event, user_id))
            return

        fresh_drawer = not drawn and not current_rows
        linked_ids = (
            self.store.active_subject_ids(group_id, platform)
            if fresh_drawer
            else set()
        )
        rows: list[dict] = []
        for index, kind in enumerate(to_draw):
            normal_pool = pool
            if self._unique_subject():
                used = self.store.subject_used_today(group_id, platform, kind)
                filtered = [item for item in pool if item["user_id"] not in used]
                if filtered:
                    normal_pool = filtered
            linked_candidates = (
                [
                    item
                    for item in pool
                    if str(item.get("user_id")) in linked_ids
                ]
                if fresh_drawer and index == 0
                else []
            )
            target = pick(
                pool,
                active_days=self._active_days(),
                active_ratio=self._active_ratio(),
                linked_candidates=linked_candidates,
                fallback_candidates=normal_pool,
                linked_ratio=self._linked_subject_ratio(),
                use_link_bias=fresh_drawer and index == 0,
            )
            if target is None:
                continue
            subject_id = str(target["user_id"])
            await self.profiles.refresh_user(event, subject_id)
            subject_name = self._resolve_name(event, subject_id, target.get("name") or "")
            _record_id, _replaced = self.store.add_and_activate(
                group_id=group_id,
                user_id=user_id,
                subject_id=subject_id,
                subject_name=subject_name,
                with_at=False,
                kind=kind,
                platform=platform,
                user_name=sender_name,
                capacity=self._capacity_for(kind),
            )
            rows.append(
                {
                    "kind": kind,
                    "name": subject_name,
                    "avatar": self.profiles.avatar_url(self, event, subject_id),
                }
            )

        if not rows:
            yield text_result(event, "这次没抽到人，稍后再试试吧~")
            return

        yield batch_result(
            self,
            event,
            user_id=user_id,
            rows=rows,
            with_at_requester=self._at_requester_default(),
            sender_name=sender_name,
        )
        event.stop_event()

    # ---------- 今日身份概览 ----------

    @filter.command("我的身份", alias={"查看身份", "wdsf", "myidentity"})
    async def show_today_identities(self, event: AstrMessageEvent):
        if event.is_private_chat():
            yield text_result(event, "此功能仅在群聊中可用哦~")
            return

        group_id, platform = self._scope(event)
        user_id = str(event.get_sender_id() or "")
        if not group_id:
            yield text_result(event, "无法获取群组信息")
            return

        sender_name = self._resolve_name(event, user_id)
        yield text_result(event, self._my_identity_text(event, user_id, sender_name))

    # ---------- 今日关系图（/今日关系图）----------

    def _graph_color(self, target: str) -> str:
        """同一种身份固定同一种颜色；身份数超过调色板时按顺序循环。"""
        identities = self._identities()
        index = identities.index(target) if target in identities else 0
        return GRAPH_COLORS[index % len(GRAPH_COLORS)]

    def _leaderboard_section(
        self, event: AstrMessageEvent, rows: list, target: str, names: dict
    ) -> list[str]:
        """单个身份的文字版榜单行（与 v2.1.0 逐字符一致）。"""
        grouped: dict[str, list[str]] = defaultdict(list)
        for row in rows:
            subject_id = str(row["subject_id"])
            subject_name = self._resolve_name(event, subject_id, str(row["subject_name"]))
            drawer_name = str(row["user_name"] or "").strip()
            if not drawer_name:
                drawer_name = self._resolve_name(
                    event, str(row["user_id"]), names.get(str(row["user_id"]), "")
                )
            grouped[subject_name].append(drawer_name)

        ordered = sorted(grouped.items(), key=lambda item: -len(item[1]))
        lines = [f"🏆 {target} 榜单", ""]
        for subject_name, drawers in ordered:
            lines.append(f"{'、'.join(drawers)} 的{target}是 {subject_name}")
        return lines

    def _leaderboard_text(self, event: AstrMessageEvent, rows: list, target: str) -> str:
        """文字版榜单，也是出图失败时的回退。

        ``target`` 非空时保持 v2.1.0 的单身份输出逐字符不变；为空时按身份
        分组输出，每个身份一个小节。
        """
        group_id, platform = self._scope(event)
        names = self.store.names_in_group(group_id, platform)
        if target:
            return "\n".join(self._leaderboard_section(event, rows, target, names))

        by_kind: dict[str, list] = {}
        for row in rows:
            by_kind.setdefault(str(row["kind"]), []).append(row)

        blocks: list[str] = []
        for kind, kind_rows in by_kind.items():
            blocks.append("\n".join(self._leaderboard_section(event, kind_rows, kind, names)))
        return "\n\n".join(blocks)

    def _relation_graph_payload(self, event: AstrMessageEvent, rows: list, target: str = ""):
        """把抽取记录转成关系图的 nodes / edges（多对多，不去重不合并）。

        颜色与标签按每条记录自己的 ``kind`` 取，多身份时一种身份一种颜色；
        箭头从被抽中者指向发起者，读作「X 是 Y 的{身份}」。
        """
        group_id, platform = self._scope(event)
        names = self.store.names_in_group(group_id, platform)
        nodes: list[dict] = []
        seen: set[str] = set()
        edges: list[dict] = []

        def add_node(user_id: str, fallback: str) -> None:
            user_id = str(user_id or "").strip()
            if not user_id or user_id in seen:
                return
            seen.add(user_id)
            nodes.append(
                {
                    "id": user_id,
                    "name": self._resolve_name(event, user_id, fallback),
                    "avatar": self.profiles.avatar_url(self, event, user_id),
                }
            )

        for row in rows:
            drawer = str(row["user_id"])
            subject = str(row["subject_id"])
            kind = str(row["kind"])
            drawer_fallback = str(row["user_name"] or "").strip() or names.get(drawer, "")
            add_node(drawer, drawer_fallback)
            add_node(subject, str(row["subject_name"]))
            edges.append(
                {
                    "source": subject,
                    "target": drawer,
                    "label": kind,
                    "color": self._graph_color(kind),
                }
            )
        return nodes, edges

    def _all_identities_hint(self) -> str:
        """无参数调用时附带的一句提示（示例身份取配置里的第一个）。"""
        identities = self._identities()
        if identities:
            return (
                "想只看某一个身份？在指令后面加上身份名就行，"
                f"例如：/今日关系图 {identities[0]}"
            )
        return "想只看某一个身份？在指令后面加上身份名就行。"

    async def _send_graph_image(self, event: AstrMessageEvent, png: bytes) -> bool:
        """把 PNG 写成临时文件并单独发出；成功返回 True，失败返回 False。

        官机下一旦链里出现 Image 组件就会切到富媒体并丢掉 markdown，所以整条
        只发这一张图（榜单不 @ 任何人，单独发图是安全的）；临时文件名用随机串
        避免并发覆盖，发完（或失败）在 finally 里清理。
        """
        tmp_dir = os.path.join(self.data_dir, "tmp")
        path = os.path.join(tmp_dir, f"relation_{uuid.uuid4().hex}.png")
        try:
            os.makedirs(tmp_dir, exist_ok=True)
            with open(path, "wb") as handle:
                handle.write(png)

            image = Comp.Image.fromFileSystem(path)
            result = event.chain_result([image])
            set_result_flags(
                result,
                use_t2i=False,
                use_markdown=False if is_qq_official(event) else None,
            )

            sender = getattr(event, "send", None)
            if not callable(sender):
                logger.warning("关系图发送失败：当前事件对象不支持 send()，回退文字版")
                return False
            await sender(result)
            return True
        except Exception as exc:
            logger.warning(f"关系图发送失败，回退文字版: {exc}")
            return False
        finally:
            try:
                os.remove(path)
            except OSError:
                pass

    @filter.command("今日关系图")
    async def show_leaderboard(self, event: AstrMessageEvent):
        if event.is_private_chat():
            yield text_result(event, "此功能仅在群聊中可用哦~")
            return

        text = self._normalize_text(event.get_message_str())
        target = self._after_keyword(text, "今日关系图")

        identities = self._identities()

        # 「/今日关系图 文字 XX」强制走文字版（出图不可用时的保底入口）
        # 「/今日关系图 文字」则强制走全部身份的文字版。
        force_text = False
        if target.startswith("文字") and not (identities and target in identities):
            rest = target[len("文字") :].strip()
            force_text = True
            target = rest

        group_id, platform = self._scope(event)
        if not group_id or not platform:
            yield text_result(event, "无法获取群组信息")
            return
        if target and identities and target not in identities:
            yield text_result(event, f"「{target}」不在已配置的身份列表中。")
            return

        all_identities = not target
        if all_identities:
            rows = self.store.today_group_all_records(group_id, platform)
        else:
            rows = self.store.today_group_records(group_id, platform, target)

        if not rows:
            if all_identities:
                yield text_result(event, "今日暂无记录")
                yield text_result(event, self._all_identities_hint())
            else:
                yield text_result(event, f"🏆 {target} 榜单\n\n今日暂无记录")
            return

        text_body = self._leaderboard_text(event, rows, target)
        hint = self._all_identities_hint() if all_identities else ""

        if force_text or not self._bool_config("graph_output", True, "display"):
            yield text_result(event, f"{text_body}\n\n{hint}" if hint else text_body)
            return

        if render_relation_graph is None:
            logger.warning("关系图模块不可用，回退文字版")
            yield text_result(event, f"{text_body}\n\n{hint}" if hint else text_body)
            return

        nodes, edges = self._relation_graph_payload(event, rows)
        title = "今日身份关系图" if all_identities else f"今日{target}关系图"
        graph_max_nodes = self._graph_max_nodes()
        try:
            png = await asyncio.to_thread(
                render_relation_graph,
                title=title,
                nodes=nodes,
                edges=edges,
                show_avatar=self._bool_config("graph_show_avatar", True, "display"),
                max_nodes=graph_max_nodes if graph_max_nodes > 0 else max(1, len(nodes)),
            )
        except Exception as exc:
            logger.warning(f"关系图渲染异常，回退文字版: {exc}")
            png = None

        if not png:
            logger.warning("关系图未生成（渲染模块返回 None），回退文字版")
            yield text_result(event, f"{text_body}\n\n{hint}" if hint else text_body)
            return

        notices = []
        if graph_max_nodes > 0 and len(nodes) > graph_max_nodes:
            notices.append(
                f"关系图最多展示 {graph_max_nodes} 个节点，本图省略了 "
                f"{len(nodes) - graph_max_nodes} 人；文字版仍包含完整记录。"
            )
        if hint:
            notices.append(hint)
        notice = "\n\n".join(notices)

        if await self._send_graph_image(event, png):
            if notice:
                # 图片必须单独成条（官机链里出现 Image 会丢 markdown），提示另发一条。
                yield text_result(event, notice)
            return

        yield text_result(event, f"{text_body}\n\n{notice}" if notice else text_body)

    # ---------- 群关系图（/群关系图，管理员）----------

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("群关系图")
    async def show_group_identity_leaderboard(self, event: AstrMessageEvent):
        if event.is_private_chat():
            yield text_result(event, "此功能仅在群聊中可用哦~")
            return

        text = self._normalize_text(event.get_message_str())
        target = self._after_keyword(text, "群关系图")

        force_text = False
        if target.startswith("文字") and not (
            self._identities() and target in self._identities()
        ):
            target = target[len("文字") :].strip()
            force_text = True

        group_id, platform = self._scope(event)
        if not group_id or not platform:
            yield text_result(event, "无法获取群组信息")
            return
        identities = self._identities()
        if target and identities and target not in identities:
            yield text_result(event, f"「{target}」不在已配置的身份列表中。")
            return

        all_identities = not target
        rows = self.store.active_relations(group_id, platform, kind=target)
        total_count = len(rows)
        limit = self._total_leaderboard_limit()
        if limit and len(rows) > limit:
            # 取「最新的 limit 条」：id 越大越新。active_relations 是按 kind 分组排序的，
            # 直接切片会留下靠前的身份、丢掉后面身份里最新的记录，所以先按 id 取新再排回展示顺序。
            newest = sorted(rows, key=lambda row: -int(row["id"]))[:limit]
            rows = sorted(newest, key=lambda row: (str(row["kind"]), -int(row["id"])))

        if not rows:
            yield text_result(event, "群关系图暂无有效关系")
            return

        text_body = self._leaderboard_text(event, rows, target)
        if force_text or not self._bool_config("graph_output", True, "display"):
            notice = (
                f"（仅显示前 {len(rows)} 条，共 {total_count} 条）"
                if limit and total_count > len(rows)
                else ""
            )
            yield text_result(event, f"{text_body}\n\n{notice}" if notice else text_body)
            return

        if render_relation_graph is None:
            yield text_result(event, text_body)
            return

        nodes, edges = self._relation_graph_payload(event, rows)
        title = "群身份关系图" if all_identities else f"群{target}身份关系图"
        graph_max_nodes = self._graph_max_nodes()
        try:
            png = await asyncio.to_thread(
                render_relation_graph,
                title=title,
                nodes=nodes,
                edges=edges,
                show_avatar=self._bool_config("graph_show_avatar", True, "display"),
                max_nodes=graph_max_nodes if graph_max_nodes > 0 else max(1, len(nodes)),
            )
        except Exception as exc:
            logger.warning(f"群身份关系图渲染异常，回退文字版: {exc}")
            png = None

        if not png:
            yield text_result(event, text_body)
            return

        notices = []
        if limit and total_count > len(rows):
            notices.append(f"榜单仅显示前 {len(rows)} 条，共 {total_count} 条有效关系。")
        if graph_max_nodes > 0 and len(nodes) > graph_max_nodes:
            notices.append(
                f"关系图最多展示 {graph_max_nodes} 个节点，本图省略了 "
                f"{len(nodes) - graph_max_nodes} 人；文字版仍包含完整记录。"
            )
        notice = "\n\n".join(notices)
        if await self._send_graph_image(event, png):
            if notice:
                yield text_result(event, notice)
            return
        yield text_result(event, f"{text_body}\n\n{notice}" if notice else text_body)

    # ---------- 成员池诊断（官机取名排障用） ----------

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("刷新关系")
    async def refresh_relations(self, event: AstrMessageEvent):
        """把本群的有效身份关系裁剪到当前容量上限，保留最新的。"""
        if event.is_private_chat():
            yield text_result(event, "此功能仅在群聊中可用哦~")
            return

        group_id, platform = self._scope(event)
        if not group_id or not platform:
            yield text_result(event, "无法获取群组信息")
            return

        capacities = {kind: self._capacity_for(kind) for kind in self._identities()}
        removed, users = self.store.trim_active_relations(group_id, platform, capacities)
        if not removed:
            yield text_result(event, "本群有效关系都在容量之内，无需刷新。")
            return
        logger.info(f"刷新关系：群 {group_id} 清理 {removed} 条超容量的旧关系，涉及 {users} 人")
        yield text_result(
            event,
            f"已刷新本群关系：清理 {removed} 条超出容量的旧关系，涉及 {users} 人（保留每种身份最新的那几条）。",
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("成员池", alias={"查看成员池", "群友池"})
    async def show_member_pool(self, event: AstrMessageEvent):
        if event.is_private_chat():
            yield text_result(event, "此功能仅在群聊中可用哦~")
            return

        platform = platform_name(event)
        total, samples = pool_snapshot(self.profiles, event)
        group_name = self.profiles.group_name(event) or "（未获取到群名）"

        lines = [
            "📋 成员资料缓存",
            f"平台：{platform}",
            f"群：{group_name}",
            f"已记录成员：{total} 人",
        ]
        if is_qq_official(event):
            excluded = self._excluded_ids(
                str(event.get_sender_id() or ""), str(event.get_self_id() or "")
            )
            usable = len([uid for uid in self.profiles.users(event) if uid not in excluded])
            lines.append(f"可用于抽取：{usable} 人（已排除发起者/Bot/配置项）")
            if total <= 1:
                lines.append("")
                lines.append("⚠️ 只记录到很少的成员，说明机器人还没收到其他群友的普通发言。")
                lines.append(MESSAGE_SCOPE_HINT)
            else:
                lines.append("说明：机器人只能记录平台推送给它的消息。")
        if samples:
            lines.append("")
            lines.append("最近记录：")
            lines.extend(f"• {item}" for item in samples)
        else:
            lines.append("")
            lines.append("还没有记录到任何成员，让大家先聊几句吧~")
        yield text_result(event, "\n".join(lines))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("重置成员池", alias={"清空成员池"})
    async def reset_member_pool(self, event: AstrMessageEvent):
        if event.is_private_chat():
            yield text_result(event, "此功能仅在群聊中可用哦~")
            return
        entry = self.profiles.group_entry(event)
        if not entry:
            yield text_result(event, "本群还没有成员资料缓存。")
            return
        count = len(entry.get("users", {}))
        entry["users"] = {}
        self.profiles.flush()
        yield text_result(event, f"已清空本群成员资料缓存（{count} 人）。")

    # ---------- 管理 ----------

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("重置记录", alias={"重置今日记录"})
    async def reset_records(self, event: AstrMessageEvent):
        group_id, platform = self._scope(event)
        if not group_id or not platform:
            yield text_result(event, "无法确定当前群聊/平台，未执行重置。")
            return
        deleted = self.store.reset_today(group_id, platform)
        yield text_result(
            event, f"本群今日抽取记录已重置！（清理 {deleted} 条，不影响其他群）"
        )

    @filter.command("今日身份帮助", alias={"身份帮助"})
    async def show_help(self, event: AstrMessageEvent):
        identities = self._identities()
        active_days = self._active_days()
        active_ratio = self._active_ratio()
        excluded_count = len(self.config_value("excluded_users", [], "draw") or [])
        platform = platform_name(event)

        identity_cmds = "\n".join(
            f"    • 今日{name} / 抽{name} - 抽取{name}（默认不 @ 被抽中者）\n"
            f"    • 今日{name}@ / 抽{name}@ - 抽取{name}并 @ 被抽中者"
            for name in identities
        )
        active_text = (
            f"已启用（近 {active_days} 天，{active_ratio}% 概率优先抽活跃群友）"
            if active_days > 0 and active_ratio > 0
            else "已关闭（纯随机）"
        )
        linked_text = (
            f"{self._linked_subject_ratio()}% 概率优先连接当前有效身份关系中的人"
            if self._linked_subject_ratio() > 0
            else "已关闭"
        )

        help_text = f"""=== 随机抽身份 帮助 {PLUGIN_VERSION} ===

🎯 已配置身份（{len(identities)} 个）：
{identity_cmds if identity_cmds else "    （暂无配置，请在插件面板中添加身份角色）"}

📋 其他指令：
    • 我的身份 - 查看你当前拥有的全部有效身份
    • 来随机吧 - 一次性抽取所有尚未抽取的身份
    • /今日关系图 - 查看今日全部身份的关系图（附提示）
    • /今日关系图 XX - 查看指定身份今日抽取关系
    • /今日关系图 文字 / 文字 XX - 强制用文字版查看今日关系图
    • /群关系图 - [管理员] 查看长期保留的当前有效身份关系
    • /群关系图 XX - [管理员] 只看指定身份
    • /群关系图 文字 / 文字 XX - [管理员] 强制用文字版查看
    • 成员池 - 管理员查看本群已记录的成员资料
    • 重置成员池 - 管理员清空本群成员资料缓存
    • 重置记录 - 管理员重置当前群今日记录（不影响其他群）
    • 刷新关系 - 管理员把本群有效身份裁剪到当前容量上限（保留最新的）

📝 使用说明：
    • 每人每天每个身份最多抽取 1 次
    • 结果会附带被抽中成员的头像
    • 自动排除 Bot、发起者本人以及配置中指定的排除用户
    • 是否 @ 发起者由「默认 @ 发起者」配置控制，与是否 @ 被抽中者相互独立

⚙️ 当前配置：
    • 身份列表：{'、'.join(identities) if identities else '（空）'}
    • 活跃抽取：{active_text}
    • 关系连结：{linked_text}
    • 身份容量：{self._identity_capacities() or "全部默认 1 个"}
    • 排除用户：{excluded_count} 个
    • 关系图节点上限：{"不限制" if self._graph_max_nodes() == 0 else f"{self._graph_max_nodes()} 个"}
    • 默认 @ 发起者：{'开启' if self._at_requester_default() else '关闭'}
    • 当前平台：{platform}"""

        if is_qq_official(event):
            help_text += f"""

💡 QQ 官方机器人说明：
    • 当前官方适配器没有「获取群成员列表」接口，插件只能被动记录发过言的群友
    • 默认档位下机器人只收到「@机器人」的消息，别的群友说话它收不到
    • {MESSAGE_SCOPE_HINT}
    • 用「成员池」指令可以查看目前收集到的成员"""
        yield text_result(event, help_text)

    # ---------- 生命周期 ----------

    async def terminate(self):
        try:
            self.profiles.flush()
        except Exception as exc:
            logger.warning(f"保存成员资料缓存失败: {exc}")
        try:
            self.store.close()
        except Exception as exc:
            logger.warning(f"关闭数据库失败: {exc}")
        logger.info("随机抽身份插件资源已清理完毕")


__all__ = ["RandomIdentityPlugin"]
