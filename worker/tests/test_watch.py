"""The creator watchlist: new posts of a watched account land in the folder, once.

The case behind it: immo.dommi (2026-12-19) had 276 posts in the library from
a one-off import on 2026-11-18, and the three reels after it were missing.
"""
import datetime as dt
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from smt import watch as watch_mod  # noqa: E402
from smt.engine import Engine  # noqa: E402
from smt.errors import JobError  # noqa: E402
from test_worker import FakeAsr, FakeFetch, FakeUnderstand, fake_ocr, make_clip, settings  # noqa: E402

ACCOUNT = "https://www.tiktok.com/@immo.dommi"
LIB = {"id": "qa368d4e3u5gr2ip", "name": "Jim"}


class FakeLibrary:
    def __init__(self):
        self.saved = []
        self.down = 0

    def save(self, library, name, items):
        if self.down:
            self.down -= 1
            raise JobError("network", "library unreachable")
        self.saved.extend((library, item) for item in items)
        return {"saved": len(items)}


def post(n, days_ago, caption=None):
    return {"id": str(n), "url": f"https://www.tiktok.com/@immo.dommi/video/{n}", "caption": caption or f"Caption {n}",
            "taken_at": dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days_ago)}


class WatchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp())
        cls.clip = cls.root / "clip.mp4"
        make_clip(cls.clip)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root, ignore_errors=True)

    def setUp(self):
        self.data = Path(tempfile.mkdtemp(dir=self.root))
        self.fake = FakeFetch(self.clip)
        self.asr = FakeAsr()
        self.engine = Engine(settings(self.data), asr_factory=lambda _m: self.asr, ocr=fake_ocr)
        self.engine.fetch = self.fake
        self.engine.understand = FakeUnderstand()
        self.library = FakeLibrary()
        self.watches = watch_mod.Watches(self.engine, self.library)

    def tearDown(self):
        self.engine.db.conn.close()

    def settle(self):
        """Runs the watch loop and the engine until nothing moves."""
        for _ in range(400):
            moved = self.watches.tick()
            moved = self.engine.run_once(("fetch", "profile")) or moved
            moved = self.engine.run_once(("asr",)) or moved
            if not moved:
                return

    def due(self, wid):
        self.engine.db.run("update watch set next_at = 0 where id = ?", (wid,))

    def add(self, **over):
        return self.watches.add("awghub", {"url": ACCOUNT, "folder": "Immobilien-Tipps", "library": LIB,
                                           "member": "user:jim", **over})

    def test_new_posts_land_in_the_folder_once_and_later_ones_on_the_next_run(self):
        self.fake.profile_items = [post(3, 1), post(2, 2)]
        w = self.add(every_hours=24)
        self.settle()
        saved = [item for _, item in self.library.saved]
        self.assertEqual(sorted(i["external_id"] for i in saved), ["2", "3"])
        first = next(i for i in saved if i["external_id"] == "3")
        self.assertEqual(first["folder"], "Immobilien-Tipps")
        self.assertEqual(first["author"], "immo.dommi")
        self.assertIn("Hallo und willkommen.", first["text"])
        self.assertIn("Caption:\nCaption 3", first["text"])
        self.assertEqual({lib for lib, _ in self.library.saved}, {"qa368d4e3u5gr2ip"})

        # Not due yet: nothing is listed again.
        self.fake.profile_items = [post(4, 0)] + self.fake.profile_items
        self.settle()
        self.assertEqual(len(self.library.saved), 2)

        self.due(w["watch_id"])
        self.settle()
        self.assertEqual(sorted(i["external_id"] for _, i in self.library.saved), ["2", "3", "4"],
                         "only the new post id is transcribed and saved")
        status = self.watches.status(self.watches.get("awghub", w["watch_id"], "user:jim"))
        self.assertEqual(status["posts"]["saved"], 3)

    def test_a_failed_transcription_is_tried_again_and_at_last_kept_with_its_caption(self):
        self.fake.profile_items = [post(7, 1, "Zins allein entscheidet nichts")]
        self.fake.download_errors = [JobError("parser", "broken media")] * 50  # it never works
        w = self.add()
        self.settle()
        status = self.watches.status(self.watches.get("awghub", w["watch_id"], "user:jim"))
        self.assertEqual(status["posts"]["waiting_to_retry"], 1)
        self.assertEqual(self.library.saved, [])
        for _ in range(watch_mod.MAX_ATTEMPTS - 1):
            self.due(w["watch_id"])
            self.settle()
        status = self.watches.status(self.watches.get("awghub", w["watch_id"], "user:jim"))
        self.assertEqual(status["posts"]["given_up"], 1)
        (_, item), = self.library.saved
        self.assertIn("Zins allein entscheidet nichts", item["text"])
        self.assertIn("parser", item["meta"]["error"])

    def test_a_retry_that_works_saves_the_transcript(self):
        self.fake.profile_items = [post(8, 1)]
        self.fake.download_errors = [JobError("parser", "broken media")]
        w = self.add()
        self.settle()
        self.assertEqual(self.library.saved, [])
        self.due(w["watch_id"])
        self.settle()
        (_, item), = self.library.saved
        self.assertIn("Hallo und willkommen.", item["text"])

    def test_a_library_that_is_away_loses_nothing(self):
        self.fake.profile_items = [post(9, 1)]
        self.library.down = 2
        self.add()
        self.settle()
        self.assertEqual(self.library.saved, [])
        for _ in range(3):  # the loop ticks on every 30 s
            self.watches.tick()
        self.assertEqual([i["external_id"] for _, i in self.library.saved], ["9"])

    def test_a_long_gap_is_filled_in_one_run_not_cut_at_a_page(self):
        # immo.dommi: 50 days since the last import, a reel a day; the first run kept only 30.
        self.engine.s = self.engine.s.__class__(**{**self.engine.s.__dict__, "max_profile_items": 1000})
        self.fake.profile_items = [post(n, n * 0.9) for n in range(1, 61)]
        self.add(since=(dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=60)).date().isoformat())
        self.settle()
        self.assertEqual(len(self.library.saved), 60)

    def test_the_same_account_and_folder_is_one_watch(self):
        a = self.add(every_hours=24)
        b = self.add(every_hours=6)
        self.assertEqual(a["watch_id"], b["watch_id"])
        self.assertEqual(b["every_hours"], 6)
        self.assertEqual(len(self.watches.mine("awghub", "user:jim")), 1)

    def test_limits_and_other_users(self):
        with self.assertRaises(JobError):
            self.add(every_hours=0.5)  # nothing recurring faster than hourly
        with self.assertRaises(JobError):
            self.add(url="https://www.tiktok.com/@immo.dommi/video/1")
        w = self.add()
        self.assertIsNone(self.watches.get("awghub", w["watch_id"], "user:other"))
        self.assertEqual(self.watches.mine("awghub", "user:other"), [])


if __name__ == "__main__":
    unittest.main()
