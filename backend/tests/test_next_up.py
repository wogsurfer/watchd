import os
import unittest

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from routers.history import _compute_next_episode, _resume_point, _skips_ahead


class ComputeNextEpisodeTests(unittest.TestCase):
    """Regression tests for #64: Kodi has no library sync, so the next episode's
    Media row often doesn't exist locally yet. _compute_next_episode is the pure
    logic get_next_up uses to figure out what that next episode is from the
    show's TMDB season metadata, so it can be created/enriched on demand."""

    def test_next_episode_within_same_season(self):
        seasons = [{"season_number": 1, "episode_count": 12}, {"season_number": 2, "episode_count": 10}]
        self.assertEqual(_compute_next_episode(seasons, 1, 11), (1, 12))

    def test_rolls_over_into_next_season(self):
        seasons = [{"season_number": 1, "episode_count": 12}, {"season_number": 2, "episode_count": 10}]
        self.assertEqual(_compute_next_episode(seasons, 1, 12), (2, 1))

    def test_skips_empty_seasons_when_rolling_over(self):
        # A season with 0 known episodes (e.g. announced but not yet aired) must
        # not be returned as "next" — the real next episode is one season further.
        seasons = [
            {"season_number": 1, "episode_count": 12},
            {"season_number": 2, "episode_count": 0},
            {"season_number": 3, "episode_count": 8},
        ]
        self.assertEqual(_compute_next_episode(seasons, 1, 12), (3, 1))

    def test_returns_none_at_series_end(self):
        seasons = [{"season_number": 1, "episode_count": 12}]
        self.assertIsNone(_compute_next_episode(seasons, 1, 12))

    def test_specials_season_zero_is_never_returned_and_never_used_as_current(self):
        seasons = [{"season_number": 0, "episode_count": 5}, {"season_number": 1, "episode_count": 12}]
        self.assertEqual(_compute_next_episode(seasons, 0, 3), (1, 1))


class SkipsAheadTests(unittest.TestCase):
    """Episode rows are shared between accounts, so the next stored row can
    belong to someone else's further-on episode."""

    SEASONS = [{"season_number": 1, "episode_count": 22}, {"season_number": 2, "episode_count": 21}]

    def test_a_row_past_the_real_next_episode_skips_ahead(self):
        # Watched 1x21; the only later row is another account's 2x03.
        self.assertTrue(_skips_ahead(self.SEASONS, (1, 21), (2, 3)))

    def test_the_real_next_episode_does_not(self):
        self.assertFalse(_skips_ahead(self.SEASONS, (1, 21), (1, 22)))
        self.assertFalse(_skips_ahead(self.SEASONS, (1, 22), (2, 1)))

    def test_no_season_list_keeps_the_stored_row(self):
        self.assertFalse(_skips_ahead([], (1, 21), (2, 3)))


class ResumePointTests(unittest.TestCase):
    """Justice League: 1x16 and 1x17 were watched before going back to 1x06."""

    SEASONS = [{"season_number": 1, "episode_count": 24}, {"season_number": 2, "episode_count": 26}]
    EARLY = {(1, 16), (1, 17)}

    def test_continues_from_the_latest_episode_not_the_furthest(self):
        self.assertEqual(_resume_point(self.SEASONS, self.EARLY | {(1, 7)}, (1, 7)), (1, 7))

    def test_moves_past_episodes_already_seen(self):
        self.assertEqual(_resume_point(self.SEASONS, self.EARLY | {(1, 15)}, (1, 15)), (1, 17))

    def test_a_rewatch_of_a_finished_show_ends_at_its_last_episode(self):
        seen = {(1, e) for e in range(1, 25)} | {(2, e) for e in range(1, 27)}
        self.assertEqual(_resume_point(self.SEASONS, seen, (1, 3)), (2, 26))


if __name__ == "__main__":
    unittest.main()
