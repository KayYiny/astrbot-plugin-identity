"""按平台渲染回复。

QQ 官方机器人（``qq_official`` / ``qq_official_webhook``）的回复要特别处理：

* ``At`` 组件由 AstrBot 适配器转成 ``<qqbot-at-user id="..." />``，但只有在
  **markdown 模式**下才会被 QQ 正确渲染；
* 一旦消息里出现 ``Image`` 组件，适配器会把整条消息切到富媒体（``msg_type=7``）
  并丢掉 markdown，``<qqbot-at-user>`` 就会变成一串可见的原始文本。
  所以官机头像改用 markdown 图片语法，不塞 ``Image`` 组件；
* 正文里的 markdown 特殊字符要转义，否则群名片里的 ``*`` ``_`` 等会破坏排版。
"""

import re
from urllib.parse import quote

import astrbot.api.message_components as Comp

from .config import get_config_value
from .profiles import is_qq_official

_MARKDOWN_SPECIAL = re.compile(r"([\\`*_{}\[\]()#+\-.!|>~<])")


def escape_markdown(text: str) -> str:
    return _MARKDOWN_SPECIAL.sub(r"\\\1", str(text or ""))


def markdown_enabled(plugin, event) -> bool:
    if not is_qq_official(event):
        return False
    return bool(get_config_value(plugin.config, "qq_official_markdown", True, "qq_official"))


def _markdown_image(url: str, size: int = 224) -> str:
    # URL 中的空白和括号会破坏 Markdown 目标语法，统一百分号编码。
    safe_url = quote(str(url or ""), safe=":/?#[]@!$&'*+,;=%")
    return f"![avatar #{size}px #{size}px]({safe_url})"


def set_result_flags(result, *, use_markdown: bool | None = None, use_t2i: bool | None = None):
    """优先调用 MessageChain 的公开 setter，旧版 AstrBot 再回退到字段赋值。"""
    if use_t2i is not None:
        setter = getattr(result, "use_t2i", None)
        if callable(setter):
            setter(use_t2i)
        else:
            result.use_t2i_ = use_t2i
    if use_markdown is not None:
        setter = getattr(result, "use_markdown", None)
        if callable(setter):
            setter(use_markdown)
        else:
            result.use_markdown_ = use_markdown
    return result


class _MarkdownText(Comp.Plain):
    """已经是 markdown 语法的文本，不再做转义。"""


def text_result(event, text: str):
    """纯文本回复：官机显式关掉 markdown，避免群名片里的特殊字符被当成语法。"""
    result = event.plain_result(text)
    if is_qq_official(event):
        set_result_flags(result, use_markdown=False, use_t2i=False)
    return result


def _official_chain(chain: list) -> list:
    """官机 markdown 化：转义 Plain，Image 换成 markdown 图片链接。"""
    formatted: list = []
    for component in chain:
        if isinstance(component, _MarkdownText):
            formatted.append(Comp.Plain(component.text))
        elif isinstance(component, Comp.Plain):
            formatted.append(Comp.Plain(escape_markdown(component.text)))
        elif isinstance(component, Comp.Image):
            source = component.url or component.file or ""
            if str(source).startswith(("https://", "http://")):
                formatted.append(
                    Comp.Plain(f"\n{_markdown_image(str(source))}\n")
                )
            else:
                formatted.append(component)
        else:
            formatted.append(component)
    return formatted


def chain_result(plugin, event, chain: list):
    """通用消息链出口：官机自动 markdown 化，其余平台原样发出。"""
    if not is_qq_official(event):
        return event.chain_result(chain)
    result = event.chain_result(_official_chain(chain))
    set_result_flags(
        result,
        use_markdown=markdown_enabled(plugin, event),
        use_t2i=False,
    )
    return result


def strike_text(text: str) -> str:
    """使用 Unicode combining long stroke overlay 表示划掉。"""
    return "".join(f"{char}\u0336" for char in str(text or ""))


def current_identity_lines(
    sender_name: str, rows, *, struck: bool = False
) -> list[str]:
    """把同一种身份合并成一行，多个对象按输入顺序用、分隔。"""
    grouped: dict[str, list[str]] = {}
    for row in rows or []:
        if isinstance(row, dict):
            kind = str(row.get("kind", "") or "")
            name = str(row.get("name") or row.get("subject_name") or "")
        else:
            kind, name = (str(row[0]), str(row[1])) if row else ("", "")
        if not kind:
            continue
        name = name or "未知"
        grouped.setdefault(kind, []).append(strike_text(name) if struck else name)
    return [
        f"{sender_name}的{kind}：{'、'.join(names)}"
        for kind, names in grouped.items()
    ]


def _requester_prefix(user_id: str, with_at_requester: bool) -> list:
    if with_at_requester and user_id:
        return [Comp.At(qq=user_id)]
    return []


def draw_result(
    plugin,
    event,
    *,
    kind: str,
    user_id: str,
    subject_name: str,
    subject_id: str = "",
    avatar_url: str = "",
    with_at: bool = False,
    with_at_requester: bool = True,
    suffix: str = "",
    sender_name: str = "",
    current_rows: list[dict] | None = None,
    replaced_rows: list[dict] | None = None,
):
    """拼装一次抽取结果。

    ``with_at`` 控制是否 @ 被抽中者；``with_at_requester`` 独立控制是否 @ 发起者。
    """
    official_md = markdown_enabled(plugin, event)
    show_avatar = bool(get_config_value(plugin.config, "show_avatar", True, "display")) and bool(avatar_url)
    sections = []
    if replaced_rows:
        replaced_lines = "\n".join(
            current_identity_lines(sender_name, replaced_rows, struck=True)
        )
        sections.append(f"本次被替换的身份：\n{replaced_lines}")
    if current_rows:
        current_lines = "\n".join(current_identity_lines(sender_name, current_rows))
        sections.append(f"当前拥有的身份：\n{current_lines}")
    if suffix:
        sections.append(suffix)
    suffix = "\n\n".join(sections)

    prefix = _requester_prefix(user_id, with_at_requester)
    headline = f"{sender_name}的今日{kind}是："
    chain: list = [*prefix, Comp.Plain(f"\n\n{headline}" if prefix else headline)]

    if official_md:
        if with_at and subject_id:
            chain.append(Comp.Plain("\n"))
            chain.append(Comp.At(qq=subject_id))
            chain.append(Comp.Plain(" "))
        else:
            chain.append(Comp.Plain(subject_name))
        if show_avatar:
            chain.append(_MarkdownText(f"\n\n{_markdown_image(avatar_url)}\n"))
        if suffix:
            chain.append(Comp.Plain(f"\n{suffix}"))
        result = event.chain_result(_official_chain(chain))
        set_result_flags(result, use_markdown=True, use_t2i=False)
        return result

    if is_qq_official(event):
        # 文本模式：官机不认 @ 标记，只显示名字；头像仍可作为富媒体发出。
        chain = [Comp.Plain(f"{headline}{subject_name}")]
        if show_avatar:
            chain.append(Comp.Image.fromURL(avatar_url))
        if suffix:
            chain.append(Comp.Plain(f"\n{suffix}"))
        result = event.chain_result(chain)
        set_result_flags(result, use_markdown=False, use_t2i=False)
        return result

    if with_at and subject_id:
        chain.append(Comp.Plain("\n"))
        chain.append(Comp.At(qq=subject_id))
        chain.append(Comp.Plain(" "))
    else:
        chain.append(Comp.Plain(subject_name))
    if show_avatar:
        chain.append(Comp.Image.fromURL(avatar_url))
    if suffix:
        chain.append(Comp.Plain(f"\n{suffix}"))
    return event.chain_result(chain)


def batch_result(
    plugin,
    event,
    *,
    user_id: str,
    rows: list[dict],
    previous: list[tuple[str, str]],
    replaced: list[dict] | None = None,
    suffix: str = "",
    with_at_requester: bool = True,
    sender_name: str = "",
):
    """「来随机吧」的批量结果。"""
    show_avatar = bool(get_config_value(plugin.config, "show_avatar", True, "display"))
    header = "为你一次性抽取的今日身份如下："
    prefix = _requester_prefix(user_id, with_at_requester)

    if is_qq_official(event) and markdown_enabled(plugin, event):
        chain: list = [*prefix, Comp.Plain(f"\n\n{header}\n" if prefix else f"{header}\n")]
        for row in rows:
            chain.append(Comp.Plain(f"\n{sender_name}的{row['kind']}：{row['name']}"))
            if show_avatar and row.get("avatar"):
                chain.append(_MarkdownText(f"\n{_markdown_image(row['avatar'], 120)}"))
        if replaced:
            chain.append(Comp.Plain("\n\n本次被替换的身份：\n"))
            for line in current_identity_lines(sender_name, replaced, struck=True):
                chain.append(Comp.Plain(f"\n{line}"))
        if previous:
            chain.append(Comp.Plain("\n\n当前拥有的身份：\n"))
            for line in current_identity_lines(sender_name, previous):
                chain.append(Comp.Plain(f"\n{line}"))
        if suffix:
            chain.append(Comp.Plain(f"\n\n{suffix}"))
        result = event.chain_result(_official_chain(chain))
        set_result_flags(result, use_markdown=True, use_t2i=False)
        return result

    if is_qq_official(event):
        # 文本模式：官机不认 @ 标记，拼纯文本。
        lines = [header]
        for row in rows:
            lines.append(f"{sender_name}的{row['kind']}：{row['name']}")
        if replaced:
            lines.append("")
            lines.append("本次被替换的身份：")
            lines.extend(current_identity_lines(sender_name, replaced, struck=True))
        if previous:
            lines.append("")
            lines.append("当前拥有的身份：")
            lines.extend(current_identity_lines(sender_name, previous))
        if suffix:
            lines.append("")
            lines.append(suffix)
        return text_result(event, "\n".join(lines))

    chain = [*prefix, Comp.Plain(f"\n\n{header}\n" if prefix else f"{header}\n")]
    for row in rows:
        chain.append(Comp.Plain(f"\n{sender_name}的{row['kind']}：{row['name']}"))
        if show_avatar and row.get("avatar"):
            chain.append(Comp.Image.fromURL(row["avatar"]))
    if replaced:
        chain.append(Comp.Plain("\n\n本次被替换的身份：\n"))
        for line in current_identity_lines(sender_name, replaced, struck=True):
            chain.append(Comp.Plain(f"\n{line}"))
    if previous:
        chain.append(Comp.Plain("\n\n当前拥有的身份：\n"))
        for line in current_identity_lines(sender_name, previous):
            chain.append(Comp.Plain(f"\n{line}"))
    if suffix:
        chain.append(Comp.Plain(f"\n\n{suffix}"))
    return event.chain_result(chain)
