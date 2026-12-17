import os
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from core import episode_match

MIN = 600_000_000
TMDB = {
    "t1": {"id": 1, "show_id": 1618, "season_number": 1, "episode_number": 1, "name": "Secret Origins", "runtime": 72},
    "t4": {"id": 4, "show_id": 1618, "season_number": 1, "episode_number": 2, "name": "In Blackest Night (1)", "runtime": 24},
    "t5": {"id": 5, "show_id": 1618, "season_number": 1, "episode_number": 3, "name": "In Blackest Night (2)", "runtime": 24},
    "u1": {"id": 9, "show_id": 84200, "season_number": 1, "episode_number": 1, "name": "Initiation", "runtime": 24},
    "odd": {"id": 8, "show_id": 7, "season_number": 9, "episode_number": 9, "name": "Something else", "runtime": 24},
}
FILES = [{"Name": n, "RunTimeTicks": 22 * MIN, "ProviderIds": {"Tvdb": t}} for n, t in (
    ("Secret Origins (1)", "t1"), ("Secret Origins (2)", "t2"), ("Secret Origins (3)", "t3"),
    ("In Blackest Night (1)", "t4"), ("In Blackest Night (2)", "t5"),
)]


class EpisodeMatchTests(IsolatedAsyncioTestCase):
    def setUp(self):
        episode_match._found.clear()

        async def find(value, source, api_key=None):
            return {"tv_episode_results": [TMDB[value]] if value in TMDB else []}

        async def season(series_id, number):
            return FILES

        for target, fake in ((episode_match.tmdb, ("find_by_external_id", find)), (episode_match, ("_season", season))):
            p = patch.object(target, *fake)
            p.start()
            self.addCleanup(p.stop)

    async def play(self, title, tvdb, season=1, episode=1, done=1.0, kind="playback.stop", **more):
        data = {"notification_type": kind, "media_type": "episode", "tmdb_id": None, "series_tmdb_id": None, "title": title,
                "series_id": "s", "series_name": "Justice League", "season_number": season, "episode_number": episode,
                "episode_number_end": None, "provider_ids": {"Tvdb": tvdb}, "progress_percent": done,
                "progress_seconds": round(1320 * done), **more}
        keep = await episode_match.settle_episode(data, None)
        return keep, data

    async def test_each_file_is_its_share_of_the_one_episode(self):
        got = []
        for n in (1, 2, 3):
            _, d = await self.play(f"Secret Origins ({n})", f"t{n}", episode=n)
            got.append((d["season_number"], d["episode_number"], d["progress_percent"], d["progress_seconds"]))
        self.assertEqual(got, [(1, 1, 0.3333, 1320), (1, 1, 0.6667, 2640), (1, 1, 1.0, 3960)])

    async def test_the_episode_isnt_finished_before_its_last_part_is(self):
        _, d = await self.play("Secret Origins (3)", "t3", episode=3, done=0.8)
        self.assertLess(d["progress_percent"], 0.9)

    async def test_marking_one_part_played_isnt_the_whole_episode(self):
        keep = [(await self.play(f"Secret Origins ({n})", f"t{n}", episode=n, kind="item.markplayed"))[0] for n in (1, 2, 3)]
        self.assertEqual(keep, [False, False, True])

    async def test_later_episodes_go_by_id_not_number(self):
        _, d = await self.play("In Blackest Night (1)", "t4", episode=4)
        self.assertEqual((d["tmdb_id"], d["episode_number"], d["progress_percent"]), ("4", 2, 1.0))

    async def test_a_season_tmdb_has_as_another_show(self):
        _, d = await self.play("Initiation", "u1", season=3)
        self.assertEqual((d["series_tmdb_id"], d["season_number"], d["episode_number"]), (84200, 1, 1))

    async def test_unknown_or_doubtful_ids_keep_the_number(self):
        for tvdb in ("nope", "odd"):
            _, d = await self.play("Some Episode", tvdb, season=2, episode=6)
            self.assertEqual((d["tmdb_id"], d["season_number"], d["episode_number"]), (None, 2, 6))

    async def test_a_file_of_several_episodes_is_left_alone(self):
        _, d = await self.play("In Blackest Night (1)", "t4", episode=4, episode_number_end=5)
        self.assertEqual((d["episode_number"], d["episode_number_end"]), (4, 5))
