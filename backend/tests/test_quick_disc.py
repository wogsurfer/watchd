import unittest
from collections import Counter

from routers.physical import by_use


class QuickDiscOptionsTests(unittest.TestCase):
    def test_most_used_first_then_unused_by_name(self):
        self.assertEqual(
            by_use(Counter({"Good": 5, "Poor": 0, "Excellent": 833, "Damaged": 0})),
            ["Excellent", "Good", "Damaged", "Poor"],
        )

    def test_unused_trademark_twin_is_left_out(self):
        self.assertEqual(by_use(Counter({"SteelBook™": 54, "SteelBook": 0})), ["SteelBook™"])
        self.assertEqual(by_use(Counter({"SteelBook": 0})), ["SteelBook"])


if __name__ == "__main__":
    unittest.main()
