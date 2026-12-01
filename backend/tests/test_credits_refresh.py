import os
import unittest
from datetime import datetime, timedelta

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from routers.profile import _CREDITS_CACHE_VERSION as V, _credits_seasons_due

NOW = datetime(2026, 12, 1, 12)
OLD = NOW - timedelta(days=30)
CREW = {"g": [], "c": [[1, "Karen Gaviola", None, "Director"]]}


class SeasonsDueTests(unittest.TestCase):
    def test_never_fetched_is_due(self):
        self.assertEqual(_credits_seasons_due({(1, 1): {1}}, {}, NOW), [(1, 1)])

    def test_complete_season_is_left(self):
        cached = {(1, 1): ({"v": V, "eps": {"1": CREW}}, OLD)}
        self.assertEqual(_credits_seasons_due({(1, 1): {1}}, cached, NOW), [])

    def test_missing_or_crewless_episode_is_refetched_weekly(self):
        cached = {(1, 1): ({"v": V, "eps": {"1": CREW, "2": {"g": [], "c": []}}}, OLD)}
        self.assertEqual(_credits_seasons_due({(1, 1): {2}}, cached, NOW), [(1, 1)])
        self.assertEqual(_credits_seasons_due({(1, 1): {3}}, cached, NOW), [(1, 1)])
        fresh = {(1, 1): (cached[(1, 1)][0], NOW - timedelta(days=1))}
        self.assertEqual(_credits_seasons_due({(1, 1): {2}}, fresh, NOW), [])

    def test_old_format_is_due(self):
        cached = {(1, 1): ({"v": V - 1, "eps": {"1": CREW}}, NOW)}
        self.assertEqual(_credits_seasons_due({(1, 1): {1}}, cached, NOW), [(1, 1)])


if __name__ == "__main__":
    unittest.main()
