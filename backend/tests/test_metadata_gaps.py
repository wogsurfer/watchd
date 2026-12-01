import os
import unittest
from datetime import date

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from core.metadata_gaps import due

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


if __name__ == "__main__":
    unittest.main()
