"""脱离 AstrBot 运行纯 Python 单元测试时使用的最小 API stub。"""

import sys
import types


class _Logger:
    def debug(self, *args, **kwargs):
        pass

    def info(self, *args, **kwargs):
        pass

    def warning(self, *args, **kwargs):
        pass

    def error(self, *args, **kwargs):
        pass


class Plain:
    def __init__(self, text=""):
        self.text = text
        self.type = "plain"


class At:
    def __init__(self, qq=""):
        self.qq = str(qq)
        self.type = "at"


class Image:
    def __init__(self, *, file="", url=""):
        self.file = file
        self.url = url
        self.type = "image"

    @classmethod
    def fromURL(cls, url, **_):
        return cls(url=url)

    @classmethod
    def fromFileSystem(cls, path, **_):
        return cls(file=path)


class Result:
    def __init__(self, chain=None):
        self.chain = list(chain or [])
        self.use_t2i_ = None
        self.use_markdown_ = None

    def use_t2i(self, value):
        self.use_t2i_ = value
        return self

    def use_markdown(self, value):
        self.use_markdown_ = value
        return self


class FakeEvent:
    def __init__(
        self,
        *,
        platform="aiocqhttp",
        platform_id="aiocqhttp",
        group_id="group-1",
        sender_id="user-1",
        sender_name="发起者",
        self_id="bot-1",
        raw_message=None,
    ):
        self._platform = platform
        self._platform_id = platform_id
        self._group_id = group_id
        self._sender_id = sender_id
        self._sender_name = sender_name
        self._self_id = self_id
        self._extras = {}
        self.message_obj = types.SimpleNamespace(
            raw_message=raw_message,
            sender=types.SimpleNamespace(
                user_id=sender_id, nickname=sender_name, card=""
            ),
        )

    def get_platform_name(self):
        return self._platform

    def get_platform_id(self):
        return self._platform_id

    def get_group_id(self):
        return self._group_id

    def get_sender_id(self):
        return self._sender_id

    def get_sender_name(self):
        return self._sender_name

    def get_self_id(self):
        return self._self_id

    def is_private_chat(self):
        return False

    def get_message_str(self):
        return ""

    def get_extra(self, key=None, default=None):
        if key is None:
            return dict(self._extras)
        return self._extras.get(key, default)

    def set_extra(self, key, value):
        self._extras[key] = value

    def plain_result(self, text):
        return Result([Plain(text)])

    def chain_result(self, chain):
        return Result(chain)


def install():
    if "astrbot.api" in sys.modules:
        return
    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    components = types.ModuleType("astrbot.api.message_components")
    components.Plain = Plain
    components.At = At
    components.Image = Image
    api.logger = _Logger()
    api.message_components = components
    astrbot.api = api
    sys.modules["astrbot"] = astrbot
    sys.modules["astrbot.api"] = api
    sys.modules["astrbot.api.message_components"] = components
