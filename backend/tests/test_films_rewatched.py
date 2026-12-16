import os
import unittest

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from routers.profile import _films_rewatched


class FilmsRewatchedTests(unittest.TestCase):
    def test_counts_films_seen_before_or_played_twice_once_each(self):
        plays = {1: 1, 2: 1, 3: 2, 4: 3}
        # 1 is new; 2 was seen before; 3 was new but played twice; 4 is both.
        self.assertEqual(_films_rewatched(plays, {2, 4, 99}), 3)

    def test_nothing_watched(self):
        self.assertEqual(_films_rewatched({}, {1}), 0)


if __name__ == "__main__":
    unittest.main()
