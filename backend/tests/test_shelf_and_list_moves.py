import os
import unittest

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from core.show_list_moves import FOLLOWING, WATCHLIST_TV, target_list
from routers.watchlist import best_formats


class TargetListTests(unittest.TestCase):
    def test_finished_shows_leave_following(self):
        self.assertEqual(target_list("Ended", FOLLOWING), WATCHLIST_TV)
        self.assertEqual(target_list("Canceled", FOLLOWING), WATCHLIST_TV)

    def test_airing_shows_leave_watchlist_tv(self):
        self.assertEqual(target_list("Returning Series", WATCHLIST_TV), FOLLOWING)
        self.assertEqual(target_list("In Production", WATCHLIST_TV), FOLLOWING)

    def test_shows_on_the_right_list_or_unknown_stay(self):
        self.assertIsNone(target_list("Returning Series", FOLLOWING))
        self.assertIsNone(target_list("Ended", WATCHLIST_TV))
        self.assertIsNone(target_list(None, FOLLOWING))
        self.assertIsNone(target_list("Something new", WATCHLIST_TV))


class BestFormatTests(unittest.TestCase):
    def test_best_owned_format_wins(self):
        rows = [(1, "DVD"), (1, "4K UHD"), (1, "Blu-ray"), (2, "Blu-ray"), (2, "DVD"), (3, None)]
        self.assertEqual(best_formats(rows), {1: "4K UHD", 2: "Blu-ray", 3: "Disc"})


if __name__ == "__main__":
    unittest.main()
