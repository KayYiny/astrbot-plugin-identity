import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from tests._stubs import FakeEvent, install

install()

from src.profiles import ProfileCache  # noqa: E402


class ProfileCacheTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tempdir.name) / "profiles.json")

    def tearDown(self):
        self.tempdir.cleanup()

    def test_observe_prefers_standard_sender_extras(self):
        raw = SimpleNamespace(
            author=SimpleNamespace(
                member_openid="user-1",
                username="全局昵称",
                member_nickname="群名片",
                avatar="https://example.invalid/raw.png",
            )
        )
        event = FakeEvent(platform="qq_official", raw_message=raw)
        event.set_extra("sender_avatar", "https://example.invalid/real.png")
        cache = ProfileCache(self.path)
        cache.observe(event, appid="123")
        self.assertEqual(cache.display_name(event, "user-1"), "群名片")
        self.assertEqual(
            cache.avatar_url(None, event, "user-1"), "https://example.invalid/real.png"
        )

    def test_refresh_user_uses_astrbot_profile_api(self):
        event = FakeEvent(platform="qq_official")

        async def get_user_info(user_id):
            return {
                "username": "资料昵称",
                "avatar": "https://example.invalid/profile.png",
            }

        event.get_user_info = get_user_info
        cache = ProfileCache(self.path)
        self.assertTrue(asyncio.run(cache.refresh_user(event, "user-2")))
        self.assertEqual(cache.display_name(event, "user-2"), "资料昵称")
        self.assertEqual(
            cache.avatar_url(None, event, "user-2"),
            "https://example.invalid/profile.png",
        )

    def test_trim_uses_timestamps_not_seen_count(self):
        cache = ProfileCache(self.path, max_users_per_group=20)
        event = FakeEvent()
        entry = cache.group_entry(event, create=True)
        for index in range(25):
            entry["users"][f"u{index}"] = {
                "last_active": 0,
                "seen": index,
                "updated_at": index + 1,
                "first_seen": index + 1,
            }
        cache._trim_group(entry["users"])
        self.assertEqual(len(entry["users"]), 20)
        self.assertNotIn("u0", entry["users"])
        self.assertIn("u24", entry["users"])


if __name__ == "__main__":
    unittest.main()
