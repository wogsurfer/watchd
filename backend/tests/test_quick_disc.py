import unittest
from collections import Counter

from models.physical import PhysicalItem
from routers.physical import ItemFields, by_use, change_release, over_wish, same_disc


class QuickDiscOptionsTests(unittest.TestCase):
    def test_most_used_first_then_unused_by_name(self):
        self.assertEqual(
            by_use(Counter({"Good": 5, "Poor": 0, "Excellent": 833, "Damaged": 0})),
            ["Excellent", "Good", "Damaged", "Poor"],
        )

    def test_unused_trademark_twin_is_left_out(self):
        self.assertEqual(by_use(Counter({"SteelBook™": 54, "SteelBook": 0})), ["SteelBook™"])
        self.assertEqual(by_use(Counter({"SteelBook": 0})), ["SteelBook"])


class WishMoveTests(unittest.TestCase):
    def wish(self, **k):
        return PhysicalItem(**{"title": "Heat", "format": "Blu-ray", "barcode": "0883929123456", "specs": {}, **k})

    def test_same_disc_by_format_and_barcode(self):
        self.assertTrue(same_disc(self.wish(), "Blu-ray", None))
        self.assertTrue(same_disc(self.wish(), None, "883929123456"))
        self.assertFalse(same_disc(self.wish(), "4K UHD", None))
        self.assertFalse(same_disc(self.wish(), "Blu-ray", "111"))

    def test_blanks_and_film_details_keep_the_wish(self):
        fields = ItemFields(title="heat", release_year=1996, package=None, store="eBay", seen_it=False, cover_url="https://x/y.jpg",
                            specs={"audio": None, "seen_in_cinema": "No"})
        kept = over_wish(fields, self.wish(release_year=1995, cover_front="item-1-front.jpg"))
        self.assertEqual(kept.model_dump(exclude_unset=True), {"store": "eBay", "specs": {"seen_in_cinema": "No"}})


class ChangeSeveralTests(unittest.TestCase):
    def test_only_the_given_details_change(self):
        disc = PhysicalItem(title="Heat", format="Blu-ray", store="eBay", specs={"audio": ["Atmos"], "audience_rating": "MPAAR"})
        change_release(disc, {"store": "HMV", "seen_in_cinema": "No", "status": "wishlist"})
        self.assertEqual((disc.title, disc.format, disc.store, disc.status), ("Heat", "Blu-ray", "HMV", None))
        self.assertEqual(disc.specs, {"audio": ["Atmos"], "audience_rating": "MPAAR", "seen_in_cinema": "No"})


if __name__ == "__main__":
    unittest.main()
