import unittest

try:
    import PIL  # noqa: F401
except ImportError:
    PIL = None


@unittest.skipUnless(PIL, "Pillow 未安装时关系图会自动回退文字版")
class GraphSmokeTests(unittest.TestCase):
    def test_render_returns_png(self):
        from src.graph import render_relation_graph

        png = render_relation_graph(
            title="测试关系图",
            nodes=[
                {"id": "a", "name": "甲", "avatar": ""},
                {"id": "b", "name": "乙", "avatar": ""},
            ],
            edges=[
                {
                    "source": "b",
                    "target": "a",
                    "label": "身份",
                    "color": "#E67E22",
                }
            ],
            show_avatar=False,
        )
        self.assertIsNotNone(png)
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))


if __name__ == "__main__":
    unittest.main()
