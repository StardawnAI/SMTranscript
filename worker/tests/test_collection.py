"""Whole channels into a library folder (collection.py), without the network:
YouTube, Gemini, the pages and the library are fakes."""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
import urllib.error
from email.message import Message
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from smt import collection, guard  # noqa: E402
from smt.collection import Collections, JobError, Options, Prices  # noqa: E402
from smt.db import Db  # noqa: E402

VTT = """WEBVTT

00:00:00.000 --> 00:00:02.000
Hallo und willkommen

00:00:02.000 --> 00:00:04.000
heute bauen wir einen Workflow
"""


class FakeRoutes:
    def __init__(self):
        self.asked = 0

    def pick(self, platform, route):
        return route

    def proxy(self, route):
        return None

    def request(self, platform, route):
        self.asked += 1
        return contextlib.nullcontext()

    def record(self, platform, route, error):
        pass


def fake_youtube(videos: dict, listing: list[dict], calls: list):
    class FakeYouTube:
        def __init__(self, proxy):
            pass

        def list(self, url, limit):
            calls.append(("list", url, limit))
            return listing[:limit]

        def video(self, vid):
            calls.append(("video", vid))
            v = videos[vid]
            if isinstance(v, Exception):
                raise v
            return v

        def caption(self, url):
            calls.append(("caption", url))
            return VTT

    return FakeYouTube


class FakeLibrary:
    def __init__(self):
        self.saved = []

    def save(self, library, name, items):
        self.saved.append((library, items))
        return {"saved": len(items)}


def info(vid, description="", subs=True, duration=600, language="de"):
    out = {"id": vid, "title": f"Video {vid}", "channel": "Kanal", "duration": duration, "upload_date": "20261201",
           "language": language, "description": description, "subtitles": {}, "automatic_captions": {}}
    if subs:
        out["automatic_captions"] = {
            "de-orig": [{"ext": "vtt", "url": f"https://yt/{vid}/de-orig.vtt"}],
            "en": [{"ext": "vtt", "url": f"https://yt/{vid}/de.vtt?tlang=en"}],
        }
    return out


def ids(n):
    return [f"vid{i:08d}" for i in range(n)]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = Db(Path(self.tmp.name) / "w.db")
        self.calls = []
        self.lib = FakeLibrary()
        self.gemini_calls = []
        self.pages = []

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def make(self, videos, prices=None, gemini_key="g-key", page=None):
        listing = [{"id": v, "title": f"Video {v}", "duration": i.get("duration") if isinstance(i, dict) else None}
                   for v, i in videos.items()]

        def gemini(model, key, vid, duration, opts, has_transcript):
            self.gemini_calls.append((model, vid, opts.frames_every_s, opts.detail, opts.instructions, has_transcript))
            return f"0:05 a dialog opens in {vid}", 20_000, 1_000

        def fetch(url):
            self.pages.append(url)
            if page:
                return page(url)
            return {"title": "Guide", "text": "Step one: open the settings. " * 5, "final_url": url}

        return Collections(self.db, FakeRoutes(), "warp", self.lib, prices or Prices(), gemini_key,
                           youtube=fake_youtube(videos, listing, self.calls), page=fetch, gemini=gemini)

    def run_all(self, col, limit=50):
        for _ in range(limit):
            if not col.step():
                break

    def body(self, **kw):
        return {"sources": ["https://www.youtube.com/@kanal"], "folder": "Tutorials",
                "library": {"id": "a1b2c3d4e5f60718", "name": "Jim"}, "member": "awghub:jim", **kw}


class SourceTests(unittest.TestCase):
    def test_channel_links(self):
        self.assertEqual(collection.source_tabs("https://www.youtube.com/@kanal"),
                         ["https://www.youtube.com/@kanal/videos"])
        self.assertEqual(collection.source_tabs("youtube.com/@kanal/videos", include_shorts=True),
                         ["https://www.youtube.com/@kanal/videos", "https://www.youtube.com/@kanal/shorts"])
        self.assertEqual(collection.source_tabs("https://www.youtube.com/channel/UCabcdefghijklmnopqrstuv"),
                         ["https://www.youtube.com/channel/UCabcdefghijklmnopqrstuv/videos"])
        self.assertEqual(collection.source_tabs("https://www.youtube.com/@kanal/shorts"),
                         ["https://www.youtube.com/@kanal/shorts"])

    def test_playlist_link(self):
        self.assertEqual(collection.source_tabs("https://www.youtube.com/watch?v=abcdefghijk&list=PLabcdefghij123"),
                         ["https://www.youtube.com/playlist?list=PLabcdefghij123"])

    def test_refused(self):
        for bad in ("https://www.youtube.com/watch?v=abcdefghijk", "https://vimeo.com/@x", "https://evil.com/@x"):
            with self.assertRaises(JobError):
                collection.source_tabs(bad)

    def test_description_links(self):
        text = "Guide: https://docs.google.com/document/d/1AbCdEfGhIjKlMnOpQrStUv/edit. Insta https://instagram.com/x)"
        links = collection.description_links(text)
        self.assertEqual(links, ["https://docs.google.com/document/d/1AbCdEfGhIjKlMnOpQrStUv/edit",
                                 "https://instagram.com/x"])
        self.assertTrue(collection.not_text_host("https://www.instagram.com/x"))
        self.assertFalse(collection.not_text_host("https://docs.google.com/x"))
        self.assertEqual(collection.export_url(links[0]),
                         "https://docs.google.com/document/d/1AbCdEfGhIjKlMnOpQrStUv/export?format=txt")

    def test_pick_track_never_a_translation(self):
        lang, track, auto = collection.pick_track(info("x"), None)
        self.assertEqual((lang, auto), ("de", True))
        self.assertNotIn("tlang", track["url"])
        manual = info("x")
        manual["subtitles"] = {"de": [{"ext": "vtt", "url": "https://yt/manual.vtt"}]}
        self.assertEqual(collection.pick_track(manual, None)[1]["url"], "https://yt/manual.vtt")
        only_translations = {"language": "de", "automatic_captions": {"en": [{"ext": "vtt", "url": "u?tlang=en"}]}}
        self.assertIsNone(collection.pick_track(only_translations, None))

    def test_pick_track_of_a_dubbed_video(self):
        # As n8n's videos came on 2026-12-12: machine-dubbed sound tracks, each with
        # an "(Original)" caption track; the creator's track has language_preference 10.
        dubbed = {"language": None, "subtitles": {},
                  "automatic_captions": {f"{l}-orig": [{"ext": "vtt", "url": f"https://yt/{l}?lang={l}&kind=asr"}]
                                         for l in ("ar", "de", "en", "ja")},
                  "formats": [{"language": "ar", "language_preference": None},
                              {"language": "en-US", "language_preference": 10}, {"language": None}]}
        lang, track, auto = collection.pick_track(dubbed, None)
        self.assertEqual((lang, auto, track["url"]), ("en", True, "https://yt/en?lang=en&kind=asr"))
        # The creator's own captions come first; their key carries a track id.
        dubbed["subtitles"] = {"en-eEY6OEpapPo": [{"ext": "vtt", "url": "https://yt/manual"}]}
        self.assertEqual(collection.pick_track(dubbed, None), ("en", {"ext": "vtt", "url": "https://yt/manual"}, False))


class OptionsTests(unittest.TestCase):
    def test_limits(self):
        for bad in ({"frames_every_s": 0.5}, {"frames_every_s": 500}, {"frames_every_s": True}, {"detail": "max"},
                    {"max_videos": 0}, {"max_eur": -1}, {"instructions": "x" * 2001}, {"language": "deutsch!"}):
            with self.assertRaises(JobError, msg=str(bad)):
                Options.parse(bad)
        o = Options.parse({"frames_every_s": 10, "detail": "high", "links": False})
        self.assertEqual((o.frames_every_s, o.detail, o.links), (10, "high", False))

    def test_cost_estimate(self):
        o = Options.parse({"frames_every_s": 10})
        # 600 s: 60 frames x 70 + 600 s x 25 audio + 600 prompt = 19,800 in; one answer of 8,192 out at most.
        self.assertAlmostEqual(collection.frame_cost(600, o, Prices()), (19_800 * 0.30 + 8_192 * 2.50) / 1e6)
        self.assertEqual(collection.frame_cost(600, Options.parse({}), Prices()), 0.0)


class CollectionTests(Base):
    def test_channel_into_folder_without_pictures(self):
        videos = {v: info(v, description="Mehr: https://example.org/anleitung") for v in ids(2)}
        col = self.make(videos)
        out = col.submit("awghub", self.body())
        self.assertEqual(out["status"], "listing")
        self.run_all(col)
        status = col.status(col.get("awghub", out["import_id"], "awghub:jim"))
        self.assertEqual((status["status"], status["videos"], status["done"]), ("completed", 2, 2))
        self.assertEqual(self.gemini_calls, [])
        videos_saved = [i for _, items in self.lib.saved for i in items if i["kind"] == "video"]
        pages_saved = [i for _, items in self.lib.saved for i in items if i["kind"] == "page"]
        self.assertEqual(len(videos_saved), 2)
        first = videos_saved[0]
        self.assertEqual(first["folder"], "Tutorials")
        self.assertTrue(first["text"].startswith("Hallo und willkommen heute bauen wir einen Workflow"))
        self.assertIn("Description:\nMehr: https://example.org/anleitung", first["text"])
        self.assertEqual(first["segments"][0], {"start_ms": 0, "end_ms": 2000, "text": "Hallo und willkommen"})
        self.assertEqual(first["meta"]["source"], "youtube_auto_captions")
        self.assertEqual(first["language"], "de")
        # The same link in both descriptions is read and kept once.
        self.assertEqual(self.pages, ["https://example.org/anleitung"])
        self.assertEqual(len(pages_saved), 1)
        self.assertEqual(pages_saved[0]["folder"], "Tutorials")
        self.assertEqual(status["links"], {"read": 1, "skipped": 0})
        self.assertTrue(all(lib == "a1b2c3d4e5f60718" for lib, _ in self.lib.saved))

    def test_pictures_over_the_allowed_amount_wait_for_a_yes(self):
        videos = {v: info(v, duration=3600) for v in ids(3)}
        col = self.make(videos)
        out = col.submit("awghub", self.body(frames_every_s=1, detail="high", max_eur=0.05,
                                             instructions="Notiere jeden Klick", confirmed=True))
        self.run_all(col)
        row = col.get("awghub", out["import_id"], "awghub:jim")
        status = col.status(row)
        self.assertEqual(status["status"], "needs_confirmation")
        self.assertGreater(status["estimate_eur"], 0.05)
        self.assertIn("Ask the person", status["next"])
        self.assertEqual(self.gemini_calls, [])
        self.assertEqual(self.lib.saved, [])
        col.confirm(row)
        self.run_all(col)
        status = col.status(col.get("awghub", out["import_id"], "awghub:jim"))
        self.assertEqual((status["status"], status["done"]), ("completed", 3))
        self.assertEqual(len(self.gemini_calls), 3)
        self.assertEqual(self.gemini_calls[0][2:5], (1, "high", "Notiere jeden Klick"))
        # 20,000 in + 1,000 out per video, as Gemini reported.
        self.assertAlmostEqual(status["spent_eur"], 3 * (20_000 * 0.30 + 1_000 * 2.50) / 1e6, places=6)
        saved = self.lib.saved[0][1][0]
        self.assertIn("On screen (one picture every 1 s):\n0:05 a dialog opens", saved["text"])
        self.assertEqual(saved["meta"]["frames_every_s"], 1)
        # What was reserved and not used is given back.
        self.assertAlmostEqual(col.budget.today("awghub:jim")["spent_eur"], round(status["spent_eur"], 4), places=4)

    def test_used_up_budget_pauses_without_a_call(self):
        videos = {v: info(v) for v in ids(2)}
        col = self.make(videos, prices=Prices(daily_eur=0.001, member_daily_eur=0.001))
        out = col.submit("awghub", self.body(frames_every_s=10))
        self.run_all(col)
        status = col.status(col.get("awghub", out["import_id"], "awghub:jim"))
        self.assertEqual(status["status"], "waiting_budget")
        self.assertIn("budget", status["warning"])
        self.assertEqual(self.gemini_calls, [])
        self.assertEqual(status["waiting"], 2)

    def test_member_share_is_separate(self):
        prices = Prices(daily_eur=10.0, member_daily_eur=0.03)
        col = self.make({}, prices=prices)
        self.assertTrue(col.budget.reserve("awghub:a", 0.02)[0])
        self.assertFalse(col.budget.reserve("awghub:a", 0.02)[0])
        self.assertTrue(col.budget.reserve("awghub:b", 0.02)[0])

    def test_video_without_captions_is_skipped_and_others_go_on(self):
        videos = {"vid00000000": info("vid00000000", subs=False), "vid00000001": info("vid00000001"),
                  "vid00000002": JobError("private", "Private video")}
        col = self.make(videos)
        out = col.submit("awghub", self.body(links=False))
        self.run_all(col)
        status = col.status(col.get("awghub", out["import_id"], "awghub:jim"))
        self.assertEqual((status["done"], status["skipped"], status["status"]), (1, 2, "completed"))
        reasons = {p["video_id"]: p["reason"] for p in status["recent_problems"]}
        self.assertIn("no captions", reasons["vid00000000"])
        self.assertIsNone(status["links"])

    def test_network_trouble_is_tried_again_later(self):
        videos = {"vid00000000": JobError("network", "timed out")}
        col = self.make(videos)
        out = col.submit("awghub", self.body())
        self.run_all(col)
        item = self.db.one("select * from collection_item where collection_id = ?", (out["import_id"],))
        self.assertEqual((item["status"], item["attempts"]), ("queued", 1))
        self.assertGreater(item["next_at"], 0)

    def test_short_links_to_one_page_keep_it_once(self):
        videos = {"vid00000000": info("vid00000000", description="https://go.example/a1"),
                  "vid00000001": info("vid00000001", description="https://go.example/b2")}

        def page(url):
            return {"title": "Update", "text": "How to update. " * 10,
                    "final_url": "https://docs.example/update?utm_source=yt&utm_medium=x&v=2"}

        col = self.make(videos, page=page)
        col.submit("awghub", self.body())
        self.run_all(col)
        pages = [i for _, items in self.lib.saved for i in items if i["kind"] == "page"]
        self.assertEqual([p["url"] for p in pages], ["https://docs.example/update?v=2"])
        self.assertEqual(pages[0]["meta"]["linked_as"], "https://go.example/a1")
        second = self.db.one("select status, reason from collection_link where url = 'https://go.example/b2'")
        self.assertEqual(second["status"], "saved")
        self.assertIn("the same page", second["reason"])

    def test_a_bot_check_is_the_route_not_the_video(self):
        from smt.errors import classify
        err = classify(Exception("ERROR: [youtube] x: Sign in to confirm you\u2019re not a bot. This helps"))
        self.assertEqual(err.cls, "challenge")
        col = self.make({"vid00000000": err})
        out = col.submit("awghub", self.body())
        self.run_all(col)
        item = self.db.one("select * from collection_item where collection_id = ?", (out["import_id"],))
        self.assertEqual((item["status"], item["attempts"]), ("queued", 1))
        self.assertIn("refuses this server's route", col.status(col.get("awghub", out["import_id"], "awghub:jim"))["warning"])
        # The route passes again: the video is done and the warning is gone.
        col.youtube = fake_youtube({"vid00000000": info("vid00000000")}, [], self.calls)
        self.db.run("update collection_item set next_at = 0")
        self.run_all(col)
        status = col.status(col.get("awghub", out["import_id"], "awghub:jim"))
        self.assertEqual(status["done"], 1)
        self.assertNotIn("warning", status)

    def test_profile_links_are_listed_as_skipped(self):
        videos = {"vid00000000": info("vid00000000", description="https://www.instagram.com/kanal und "
                                                                  "https://intern.example/geheim")}

        def page(url):
            return collection.fetch_page(url, opener=None, check_host=lambda host: (_ for _ in ()).throw(
                guard.InputError(f"{host} resolves to 10.0.0.5")))

        col = self.make(videos, page=page)
        col.submit("awghub", self.body())
        self.run_all(col)
        links = self.db.all("select url, status, reason from collection_link order by url")
        self.assertEqual([(l["url"], l["status"]) for l in links],
                         [("https://intern.example/geheim", "skipped"), ("https://www.instagram.com/kanal", "skipped")])
        self.assertIn("not a public address", links[0]["reason"])
        self.assertIn("a profile or player page", links[1]["reason"])

    def test_another_user_sees_nothing(self):
        col = self.make({})
        out = col.submit("awghub", self.body())
        self.assertIsNone(col.get("awghub", out["import_id"], "awghub:someone-else"))
        self.assertIsNone(col.get("other-tenant", out["import_id"], "awghub:jim"))
        self.assertEqual(col.mine("awghub", "awghub:someone-else"), [])
        self.assertEqual(len(col.mine("awghub", "awghub:jim")), 1)

    def test_refused_orders(self):
        col = self.make({})
        for bad in (self.body(folder=""), self.body(sources=[]), self.body(library={"id": "x"}),
                    self.body(sources=["https://www.youtube.com/watch?v=abcdefghijk"])):
            with self.assertRaises(JobError):
                col.submit("awghub", bad)
        no_key = self.make({}, gemini_key=None)
        with self.assertRaises(JobError):
            no_key.submit("awghub", self.body(frames_every_s=5))
        no_lib = Collections(self.db, FakeRoutes(), "warp", None)
        with self.assertRaises(JobError):
            no_lib.submit("awghub", self.body())

    def test_cancel_stops_the_rest(self):
        videos = {v: info(v) for v in ids(3)}
        col = self.make(videos)
        out = col.submit("awghub", self.body())
        col.step()  # listed
        col.step()  # one video
        status = col.cancel(col.get("awghub", out["import_id"], "awghub:jim"))
        self.assertEqual(status["status"], "cancelled")
        self.assertFalse(col.step())
        self.assertEqual(status["done"], 1)


class RouteTests(unittest.TestCase):
    def test_a_youtube_bot_check_pauses_the_route_and_never_blocks_it(self):
        from smt.routes import Routes
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db = Db(Path(tmp) / "r.db")
            routes = Routes(db, {"direct": None, "warp": "socks5://x"}, {"youtube": 2.0, "instagram": 5.0})
            routes.record("youtube", "warp", JobError("challenge", "Sign in to confirm you're not a bot"))
            state = routes._state("youtube:warp")
            self.assertEqual(state["blocked"], 0)
            self.assertGreater(state["cooldown_until"], 0)
            routes.record("instagram", "warp", JobError("challenge", "checkpoint"))
            self.assertEqual(routes._state("instagram:warp")["blocked"], 1)
            db.conn.close()


class ProviderTests(Base):
    def test_no_credit_pauses_the_import_and_costs_nothing(self):
        videos = {v: info(v) for v in ids(3)}
        col = self.make(videos)

        def broke(model, key, vid, duration, opts, has_transcript):
            self.gemini_calls.append(vid)
            raise JobError("provider", "Gemini: the model provider's credit is used up")

        col.gemini = broke
        out = col.submit("awghub", self.body(frames_every_s=10))
        self.run_all(col)
        row = col.get("awghub", out["import_id"], "awghub:jim")
        status = col.status(row)
        self.assertEqual((status["status"], status["waiting"], status["failed"]), ("paused", 3, 0))
        self.assertEqual(status["spent_eur"], 0.0)
        self.assertEqual(col.budget.today("awghub:jim")["spent_eur"], 0.0)
        self.assertEqual(len(self.gemini_calls), 1, "one refusal pauses, the rest are not tried")
        self.assertIn("credit", status["error"])
        col.gemini = self.make({}).gemini
        col.confirm(row)
        self.run_all(col)
        self.assertEqual(col.status(col.get("awghub", out["import_id"], "awghub:jim"))["done"], 3)

    def test_gemini_refusal_kinds(self):
        def post_with(code_text):
            def post(url, body, headers, timeout):
                raise JobError("internal", code_text)
            return post

        opts = Options.parse({"frames_every_s": 5})
        for text, cls in (("the model provider's credit is used up - top it up", "provider"),
                          ("the model API refused the key (HTTP 403): x", "provider"),
                          ("model API HTTP 400: video not accessible", "skipped")):
            with self.assertRaises(JobError) as ctx:
                collection.gemini_frames("m", "k", "abcdefghijk", 60, opts, True, post=post_with(text))
            self.assertEqual(ctx.exception.cls, cls, text)


class GeminiTests(unittest.TestCase):
    def test_request_body(self):
        sent = []

        def post(url, body, headers, timeout):
            sent.append((url, body, headers))
            return {"candidates": [{"content": {"parts": [{"text": "0:01 code"}]}}],
                    "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 10, "thoughtsTokenCount": 5}}

        opts = Options.parse({"frames_every_s": 10, "detail": "high", "instructions": "Achte auf Code"})
        text, tin, tout = collection.gemini_frames("gemini-3.5-flash-lite", "k", "abcdefghijk", 5400, opts, True,
                                                   post=post)
        self.assertEqual(len(sent), 3)  # 90 minutes in 40-minute pieces
        url, body, headers = sent[0]
        self.assertIn("gemini-3.5-flash-lite:generateContent", url)
        self.assertEqual(headers, {"x-goog-api-key": "k"})
        part = body["contents"][0]["parts"][0]
        self.assertEqual(part["file_data"]["file_uri"], "https://www.youtube.com/watch?v=abcdefghijk")
        self.assertEqual(part["video_metadata"], {"fps": 0.1, "start_offset": "0s", "end_offset": "2400s"})
        self.assertEqual(sent[2][1]["contents"][0]["parts"][0]["video_metadata"]["start_offset"], "4800s")
        self.assertEqual(body["generationConfig"]["mediaResolution"], "MEDIA_RESOLUTION_HIGH")
        self.assertIn("Achte auf Code", body["contents"][0]["parts"][1]["text"])
        self.assertEqual((tin, tout), (300, 45))
        self.assertIn("[from 40:00]", text)

    def test_no_answer_is_a_skip(self):
        def post(url, body, headers, timeout):
            return {"promptFeedback": {"blockReason": "OTHER"}}

        with self.assertRaises(JobError) as ctx:
            collection.gemini_frames("m", "k", "abcdefghijk", 60, Options.parse({"frames_every_s": 5}), True, post=post)
        self.assertEqual(ctx.exception.cls, "skipped")


class _Resp(io.BytesIO):
    def __init__(self, body: bytes, kind: str):
        super().__init__(body)
        self.headers = Message()
        self.headers["Content-Type"] = kind


class PageTests(unittest.TestCase):
    def opener(self, answers):
        asked = []

        class Opener:
            def open(self, req, timeout):
                asked.append(req.full_url)
                answer = answers[req.full_url]
                if isinstance(answer, Exception):
                    raise answer
                return answer

        return Opener(), asked

    @staticmethod
    def public(host):
        if host.startswith("10.") or host == "intern.example":
            raise guard.InputError(f"{host} is private")

    def test_html_page(self):
        html = b"<html><head><title>Anleitung</title><style>x{}</style></head><body><nav>menu</nav>" \
               b"<p>Schritt 1: Einstellungen &ouml;ffnen und speichern.</p><script>evil()</script></body></html>"
        opener, _ = self.opener({"https://example.org/a": _Resp(html, "text/html; charset=utf-8")})
        out = collection.fetch_page("https://example.org/a", opener, self.public)
        self.assertEqual(out["title"], "Anleitung")
        self.assertIn("Schritt 1: Einstellungen öffnen", out["text"])
        self.assertNotIn("evil", out["text"])
        self.assertNotIn("menu", out["text"])

    def test_google_doc_through_its_export(self):
        export = "https://docs.google.com/document/d/1AbCdEfGhIjKlMnOpQrStUv/export?format=txt"
        opener, asked = self.opener({export: _Resp(b"Die ganze Anleitung als Text, lang genug zum Lesen.", "text/plain")})
        out = collection.fetch_page("https://docs.google.com/document/d/1AbCdEfGhIjKlMnOpQrStUv/edit", opener, self.public)
        self.assertEqual(asked, [export])
        self.assertTrue(out["text"].startswith("Die ganze Anleitung"))

    def test_login_and_private_addresses_are_skipped(self):
        login = urllib.error.HTTPError("https://example.org/doc", 302, "Found",
                                       {"Location": "https://accounts.google.com/ServiceLogin?x=1"}, None)
        opener, _ = self.opener({"https://example.org/doc": login})
        with self.assertRaises(JobError) as ctx:
            collection.fetch_page("https://example.org/doc", opener, self.public)
        self.assertEqual((ctx.exception.cls, str(ctx.exception)), ("skipped", "needs a login"))
        # A redirect to a private address is checked like the first address.
        inside = urllib.error.HTTPError("https://example.org/r", 302, "Found", {"Location": "http://intern.example/"}, None)
        opener, asked = self.opener({"https://example.org/r": inside})
        with self.assertRaises(JobError) as ctx:
            collection.fetch_page("https://example.org/r", opener, self.public)
        self.assertIn("not a public address", str(ctx.exception))
        self.assertEqual(asked, ["https://example.org/r"])

    def test_a_short_link_to_a_profile_is_skipped(self):
        hop = urllib.error.HTTPError("https://go.example/x", 302, "Found",
                                     {"Location": "https://www.youtube.com/playlist?list=PLx"}, None)
        opener, asked = self.opener({"https://go.example/x": hop})
        with self.assertRaises(JobError) as ctx:
            collection.fetch_page("https://go.example/x", opener, self.public)
        self.assertIn("www.youtube.com", str(ctx.exception))
        self.assertEqual(asked, ["https://go.example/x"])

    def test_files_are_not_read(self):
        opener, _ = self.opener({"https://example.org/f.pdf": _Resp(b"%PDF", "application/pdf")})
        with self.assertRaises(JobError) as ctx:
            collection.fetch_page("https://example.org/f.pdf", opener, self.public)
        self.assertIn("application/pdf", str(ctx.exception))


class ServerViewTests(Base):
    """The imports' status reaches ServerView's Courses tab: on change, else hourly, never in a burst."""

    def setUp(self):
        super().setUp()
        self.sent, self.now, self.answer = [], 1_000_000.0, 204

    def board(self, col, members=(("awghub", "awghub:jim"),)):
        from smt.serverview import ServerView

        test = self

        class Resp:
            def __init__(self):
                self.status = test.answer

            def __enter__(self):
                if test.answer >= 400:
                    raise urllib.error.HTTPError("u", test.answer, "down", Message(), None)
                return self

            def __exit__(self, *a):
                return False

        def opener(req, timeout):
            self.sent.append((req.full_url, dict(req.header_items()), json.loads(req.data)))
            return Resp()

        return ServerView(col, "https://sv.example/", "tok", list(members), opener=opener, clock=lambda: self.now)

    def test_status_goes_out_on_change_and_hourly_only(self):
        col = self.make({v: info(v) for v in ids(2)})
        sv = self.board(col)
        out = col.submit("awghub", self.body())
        col.submit("awghub", {**self.body(), "member": "awghub:somebody-else"})
        self.assertTrue(sv.tick())
        url, headers, body = self.sent[-1]
        self.assertEqual(url, "https://sv.example/agent/v1/push/pipeline")
        self.assertEqual(headers["Authorization"], "Bearer tok")
        self.assertEqual(body["kind"], "smtranscript-imports")
        self.assertEqual([i["import_id"] for i in body["imports"]], [out["import_id"]])  # only the shown hub user
        self.assertEqual(body["imports"][0]["folder"], "Tutorials")
        self.run_all(col)
        self.now += 10
        self.assertFalse(sv.tick())  # changed, but within a minute of the last send
        self.now += 60
        self.assertTrue(sv.tick())
        self.assertEqual(self.sent[-1][2]["imports"][0]["status"], "completed")
        self.now += 120
        self.assertFalse(sv.tick())  # nothing changed
        self.now += 3479
        self.assertFalse(sv.tick())
        self.now += 2
        self.assertTrue(sv.tick())  # the hourly heartbeat
        self.assertEqual(len(self.sent), 3)

    def test_a_hub_that_is_down_is_retried_a_minute_later_not_at_once(self):
        col = self.make({v: info(v) for v in ids(1)})
        col.submit("awghub", self.body())
        sv = self.board(col)
        self.answer = 502
        with self.assertLogs("smt.serverview", "WARNING"):
            self.assertFalse(sv.tick())
        self.now += 15
        self.assertFalse(sv.tick())
        self.assertEqual(len(self.sent), 1)
        self.answer = 204
        self.now += 60
        self.assertTrue(sv.tick())

    def test_members_setting(self):
        from smt.serverview import members_from
        self.assertEqual(members_from(" awghub:user:abc , starbase:user:x,bad,"),
                         [("awghub", "user:abc"), ("starbase", "user:x")])


if __name__ == "__main__":
    unittest.main()
