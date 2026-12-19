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

import astrbot.api.message_components as Comp

from .profiles import is_qq_official

_MARKDOWN_SPECIAL = re.compile(r"([\\`*_{}\[\]()#+\-.!|>~<])")


def escape_markdown(text: str) -> str:
    return _MARKDOWN_SPECIAL.sub(r"\\\1", str(text or ""))


def markdown_enabled(plugin, event) -> bool:
    if not is_qq_official(event):
        return False
    return bool(plugin.config.get("qq_official_markdown", True))


def _markdown_image(url: str, size: int = 224) -> str:
    return f"![avatar #{size}px #{size}px]({url})"


class _MarkdownText(Comp.Plain):
    """已经是 markdown 语法的文本，不再做转义。"""


def text_result(event, text: str):
    """纯文本回复：官机显式关掉 markdown，避免群名片里的特殊字符被当成语法。"""
    result = event.plain_result(text)
    if is_qq_official(event):
        result.use_markdown_ = False
        result.use_t2i_ = False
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
    result.use_markdown_ = markdown_enabled(plugin, event)
    result.use_t2i_ = False
    return result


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
    suffix: str = "",
    sender_name: str = "",
):
    """拼装一次抽取结果。

    ``with_at`` 在官机 markdown 模式下用 ``At`` 组件真正 @ 到人；在不支持
    @ 渲染的场景（文本模式 / 其他平台无 openid）下退化为显示名字。
    """
    official_md = markdown_enabled(plugin, event)
    show_avatar = bool(plugin.config.get("show_avatar", True)) and bool(avatar_url)

    chain: list = [Comp.At(qq=user_id), Comp.Plain(f"\n\n{sender_name}的今日{kind}是：")]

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
        result.use_markdown_ = True
        result.use_t2i_ = False
        return result

    if is_qq_official(event):
        # 文本模式：官机不认 @ 标记，只显示名字；头像仍可作为富媒体发出
        chain = [Comp.Plain(f"{sender_name}的今日{kind}是：{subject_name}")]
        if show_avatar:
            chain.append(Comp.Image.fromURL(avatar_url))
        if suffix:
            chain.append(Comp.Plain(f"\n{suffix}"))
        result = event.chain_result(chain)
        result.use_markdown_ = False
        result.use_t2i_ = False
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
    suffix: str = "",
    sender_name: str = "",
):
    """「来随机吧」的批量结果。"""
    show_avatar = bool(plugin.config.get("show_avatar", True))
    header = "为你一次性抽取的今日身份如下："

    if is_qq_official(event) and markdown_enabled(plugin, event):
        chain: list = [Comp.At(qq=user_id), Comp.Plain(f"\n\n{header}\n")]
        for row in rows:
            chain.append(Comp.Plain(f"\n{sender_name}的{row['kind']}：{row['name']}"))
            if show_avatar and row.get("avatar"):
                chain.append(_MarkdownText(f"\n{_markdown_image(row['avatar'], 120)}"))
        if previous:
            chain.append(Comp.Plain("\n\n你已拥有的身份：\n"))
            for kind, name in previous:
                chain.append(Comp.Plain(f"\n✅ {sender_name}的{kind}：{name}"))
        if suffix:
            chain.append(Comp.Plain(f"\n\n{suffix}"))
        result = event.chain_result(_official_chain(chain))
        result.use_markdown_ = True
        result.use_t2i_ = False
        return result

    if is_qq_official(event):
        # 文本模式：官机不认 @ 标记，拼纯文本
        lines = [header]
        for row in rows:
            lines.append(f"{sender_name}的{row['kind']}：{row['name']}")
        if previous:
            lines.append("")
            lines.append("你已拥有的身份：")
            for kind, name in previous:
                lines.append(f"✅ {sender_name}的{kind}：{name}")
        if suffix:
            lines.append("")
            lines.append(suffix)
        return text_result(event, "\n".join(lines))

    chain = [Comp.At(qq=user_id), Comp.Plain(f"\n\n{header}\n")]
    for row in rows:
        chain.append(Comp.Plain(f"\n{sender_name}的{row['kind']}：{row['name']}"))
        if show_avatar and row.get("avatar"):
            chain.append(Comp.Image.fromURL(row["avatar"]))
    if previous:
        chain.append(Comp.Plain("\n\n你已拥有的身份：\n"))
        for kind, name in previous:
            chain.append(Comp.Plain(f"\n✅ {sender_name}的{kind}：{name}"))
    if suffix:
        chain.append(Comp.Plain(f"\n\n{suffix}"))
    return event.chain_result(chain)
