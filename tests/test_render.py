import unittest

from tests._stubs import At, FakeEvent, install

install()

from src.render import current_identity_lines, draw_result, escape_markdown  # noqa: E402


class RenderTests(unittest.TestCase):
    class Plugin:
        config = {"show_avatar": False, "qq_official_markdown": True}

    def test_requester_at_can_be_disabled_independently(self):
        event = FakeEvent()
        result = draw_result(
            self.Plugin(),
            event,
            kind="身份",
            user_id="requester",
            subject_id="subject",
            subject_name="被抽中者",
            with_at=False,
            with_at_requester=False,
            sender_name="发起者",
        )
        self.assertFalse(any(isinstance(item, At) for item in result.chain))

    def test_subject_at_is_independent_from_requester_at(self):
        event = FakeEvent()
        result = draw_result(
            self.Plugin(),
            event,
            kind="身份",
            user_id="requester",
            subject_id="subject",
            subject_name="被抽中者",
            with_at=True,
            with_at_requester=False,
            sender_name="发起者",
        )
        ats = [item.qq for item in result.chain if isinstance(item, At)]
        self.assertEqual(ats, ["subject"])

    def test_markdown_special_chars_are_escaped(self):
        self.assertEqual(escape_markdown("a_b*c"), r"a\_b\*c")

    def test_current_identity_lines_group_same_kind(self):
        lines = current_identity_lines(
            "发起者",
            [
                {"kind": "主人", "name": "A"},
                {"kind": "狗狗", "name": "B"},
                {"kind": "主人", "name": "C"},
            ],
        )
        self.assertEqual(
            lines,
            [
                "发起者的主人：A、C",
                "发起者的狗狗：B",
            ],
        )

    def test_current_identity_lines_can_strike_replaced_names(self):
        lines = current_identity_lines(
            "发起者",
            [{"kind": "主人", "name": "A"}],
            struck=True,
        )
        self.assertEqual(lines, ["发起者的主人：A\u0336"])


if __name__ == "__main__":
    unittest.main()
