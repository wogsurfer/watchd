import unittest
from datetime import date, datetime

from core.episode_refresh import needs_refresh, stale_air_time

TODAY = date(2026, 10, 27)


class NeedsRefreshTests(unittest.TestCase):
    def test_placeholder_saved_before_airing(self):
        # The Diplomat 4x01: saved on release day as "Episode 1".
        self.assertTrue(needs_refresh("Episode 1", "2026-10-15", date(2026, 10, 15), TODAY))
        # House of the Dragon 3x08: saved a week before it aired, months ago.
        self.assertTrue(needs_refresh("Episode 8", "2026-08-09", date(2026, 8, 3), TODAY))

    def test_title_that_really_is_episode_n_settles(self):
        # Adolescence: checked long after airing, so it's the real title.
        self.assertFalse(needs_refresh("Episode 1", "2025-03-13", date(2026, 8, 3), TODAY))

    def test_recent_and_upcoming_until_settled(self):
        self.assertTrue(needs_refresh("Firewall", "2026-10-27", date(2026, 10, 1), TODAY))
        self.assertTrue(needs_refresh("Immolation", "2026-11-03", date(2026, 10, 27), TODAY))
        self.assertFalse(needs_refresh("Firewall", "2026-10-20", date(2026, 10, 24), TODAY))

    def test_outside_the_window_or_undated(self):
        self.assertFalse(needs_refresh("Pilot", "2026-12-25", date(2026, 10, 1), TODAY))
        self.assertFalse(needs_refresh("Pilot", "2026-09-01", date(2026, 8, 1), TODAY))
        self.assertFalse(needs_refresh("Episode 1", None, date(2026, 8, 1), TODAY))


if __name__ == "__main__":
    unittest.main()


class StaleAirTimeTests(unittest.TestCase):
    SAVED = datetime(2026, 12, 11, 2, 0)

    def test_delayed_episode_is_stale(self):
        self.assertTrue(stale_air_time(self.SAVED, "2026-12-10", "2027-01-15"))

    def test_moved_earlier_is_stale(self):
        self.assertTrue(stale_air_time(self.SAVED, "2026-12-10", "2026-12-03"))

    def test_unchanged_date_keeps_a_streaming_time_days_earlier(self):
        # Dexter: Paramount+ Friday 08:00 UTC, TMDB lists Sunday.
        self.assertFalse(stale_air_time(datetime(2026, 12, 4, 8, 0), "2026-12-06", "2026-12-06"))

    def test_one_day_shift_is_not_stale(self):
        self.assertFalse(stale_air_time(self.SAVED, "2026-12-10", "2026-12-11"))

    def test_missing_values(self):
        self.assertFalse(stale_air_time(None, "2026-12-10", "2027-01-15"))
        self.assertFalse(stale_air_time(self.SAVED, None, "2027-01-15"))
        self.assertFalse(stale_air_time(self.SAVED, "2026-12-10", None))
