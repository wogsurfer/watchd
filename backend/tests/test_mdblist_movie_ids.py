import unittest
from types import SimpleNamespace

from routers.mdblist import movie_ids


def film(tmdb_id=None, **data):
    return SimpleNamespace(tmdb_id=tmdb_id, tmdb_data=data)


class MovieIdsTests(unittest.TestCase):
    def test_plain_film_uses_tmdb(self):
        self.assertEqual(movie_ids(film(120)), {"tmdb": 120})

    def test_edition_counts_as_its_theatrical_film(self):
        self.assertEqual(movie_ids(film(329367, edition_of=120, imdb_id="tt0120737")), {"tmdb": 120})

    def test_film_without_tmdb_goes_by_imdb(self):
        self.assertEqual(movie_ids(film(None, imdb_id="tt2280378")), {"imdb": "tt2280378"})

    def test_nothing_to_go_by(self):
        self.assertIsNone(movie_ids(film(None)))
