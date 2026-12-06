import os
import unittest
from datetime import date, timedelta

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from core import metadata_gaps
from core.metadata_gaps import due, rating_due, season_due, season_gaps

TODAY = date(2026, 12, 1)


class DueTests(unittest.TestCase):
    def test_present_key_is_never_due(self):
        self.assertFalse(due({"networks": []}, "networks", TODAY))

    def test_missing_key_is_due(self):
        self.assertTrue(due(None, "credits", TODAY))
        self.assertTrue(due({"imdb_rating": 7.1}, "credits", TODAY))

    def test_failed_lookup_waits_a_week(self):
        self.assertFalse(due({"gaps_checked": "2026-11-28"}, "credits", TODAY))
        self.assertTrue(due({"gaps_checked": "2026-11-24"}, "credits", TODAY))


class RatingDueTests(unittest.TestCase):
    AGE = timedelta(days=30)

    def test_never_checked_is_due(self):
        self.assertTrue(rating_due(7.5, None, self.AGE, TODAY))

    def test_rated_waits_for_age(self):
        self.assertFalse(rating_due(7.5, {"rating_checked": "2026-11-10"}, self.AGE, TODAY))
        self.assertTrue(rating_due(7.5, {"rating_checked": "2026-10-31"}, self.AGE, TODAY))

    def test_missing_rating_retries_weekly(self):
        self.assertTrue(rating_due(None, {"rating_checked": "2026-11-24"}, self.AGE, TODAY))
        self.assertFalse(rating_due(0, {"rating_checked": "2026-11-28"}, self.AGE, TODAY))


class SeasonDueTests(unittest.TestCase):
    def test_unchecked_episode_makes_season_due(self):
        self.assertTrue(season_due([(True, "2020-01-01", date(2026, 11, 30)), (True, "2020-01-08", None)], TODAY))

    def test_complete_season_waits_sixty_days(self):
        eps = [(True, "2020-01-01", date(2026, 10, 10))]
        self.assertFalse(season_due(eps, TODAY))
        self.assertTrue(season_due([(True, "2020-01-01", date(2026, 10, 1))], TODAY))

    def test_aired_gap_retries_weekly(self):
        self.assertTrue(season_due([(False, "2026-10-14", date(2026, 11, 24))], TODAY))
        self.assertFalse(season_due([(False, "2026-10-14", date(2026, 11, 28))], TODAY))

    def test_unaired_gap_is_not_a_gap(self):
        self.assertFalse(season_gaps([(False, "2026-12-20", date(2026, 11, 24))], TODAY))
        self.assertFalse(season_gaps([(False, None, date(2026, 11, 24))], TODAY))


if __name__ == "__main__":
    unittest.main()


class BoxOfficeDueTests(unittest.TestCase):
    today = date(2026, 12, 6)

    def test_never_checked_is_due(self):
        self.assertTrue(metadata_gaps.box_office_due("1999-01-01", {}, self.today))

    def test_recent_film_weekly(self):
        data = {metadata_gaps.BOX_OFFICE: "2026-11-30"}
        self.assertFalse(metadata_gaps.box_office_due("2026-07-29", data, self.today))
        data = {metadata_gaps.BOX_OFFICE: "2026-11-29"}
        self.assertTrue(metadata_gaps.box_office_due("2026-07-29", data, self.today))

    def test_older_film_quarterly(self):
        data = {metadata_gaps.BOX_OFFICE: "2026-10-01"}
        self.assertFalse(metadata_gaps.box_office_due("1997-12-19", data, self.today))
        data = {metadata_gaps.BOX_OFFICE: "2026-09-01"}
        self.assertTrue(metadata_gaps.box_office_due("1997-12-19", data, self.today))

    def test_no_release_date_is_quarterly(self):
        data = {metadata_gaps.BOX_OFFICE: "2026-11-01"}
        self.assertFalse(metadata_gaps.box_office_due(None, data, self.today))
