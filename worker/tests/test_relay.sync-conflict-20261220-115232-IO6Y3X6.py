"""The remote transcription path must never download a local media file."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from smt.engine import Engine
from smt.errors import JobError
import shutil
import subprocess
import urllib.error
import struct
from smt.relay import HEAD_BYTES, NO_SINGLE_FILE, TAIL_BYTES, RemoteAsr, head_duration, select_source, sidx_duration
from test_worker import FakeFetch, settings, TT


def info():
    return {"id": "remote", "duration": 30, "title": "Remote clip", "formats": [
        {"url": "https://video.cdninstagram.com/video.mp4", "ext": "mp4", "acodec": "aac", "vcodec": "h264", "tbr": 300},
        {"url": "https://video.cdninstagram.com/audio.m4a", "ext": "m4a", "acodec": "aac", "vcodec": "none", "tbr": 64}]}


class RelayTest(unittest.TestCase):
    def test_audio_only_is_preferred_and_manifests_are_rejected(self):
        self.assertEqual(select_source(info())["ext"], "m4a")
        data = info()
        data["formats"] = [{"url": "https://cdn.example/master.m3u8", "ext": "mp4", "protocol": "m3u8_native"}]
        with self.assertRaises(JobError):
            select_source(data)

    def test_no_local_download_or_media_artifact(self):
        with tempfile.TemporaryDirectory() as root:
            engine = Engine(settings(Path(root), keep_media=False, asr_model="groq:whisper-large-v3-turbo"))
            remote = Mock()
            remote.transcribe.return_value = {"text": "Hello world", "language": "en",
                "model": "groq:whisper-large-v3-turbo", "model_revision": None, "params": {"transport": "cloudflare-stream"},
                "segments": [{"start_ms": 0, "end_ms": 2000, "text": "Hello world"}],
                "status": "available", "quality": {"flags": []}}
            engine.relay = remote
            session = Mock()
            session.resolve.return_value = [info()]
            session.remote_source.return_value = select_source(info())
            engine.fetch = Mock()
            engine.fetch.cookie_copy.return_value = None
            engine.fetch.session.return_value.__enter__ = Mock(return_value=session)
            engine.fetch.session.return_value.__exit__ = Mock(return_value=False)
            job, _ = engine.submit_video("alice", TT)
            engine.run_once(("fetch",))
            row = engine.db.one("select * from job where id = ?", (job["id"],))
            self.assertEqual(row["status"], "completed")
            session.download.assert_not_called()
            self.assertEqual(engine.result(row)["transcript"]["text"], "Hello world")
            self.assertFalse(list(Path(root, "media").rglob("*")))
            self.assertFalse(list(Path(root, "tmp").rglob("*")))
            engine.db.conn.close()

    def test_relay_mode_rejects_media_retention(self):
        with tempfile.TemporaryDirectory() as root:
            engine = Engine(settings(Path(root), asr_model="groq:whisper-large-v3-turbo"))
            engine.relay = Mock()
            with self.assertRaises(JobError):
                engine.submit_video("alice", TT)
            engine.db.conn.close()

    def test_native_captions_do_not_call_the_paid_relay(self):
        with tempfile.TemporaryDirectory() as root:
            engine = Engine(settings(Path(root), keep_media=False, asr_model="groq:whisper-large-v3-turbo"))
            engine.relay = Mock()
            fake = FakeFetch(Path(root, "must-not-be-read.mp4"))
            fake.listed_subtitles = {"en": [{"ext": "vtt"}]}
            fake.captions = [("en", "vtt", "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nHello\n")]
            engine.fetch = fake
            job, _ = engine.submit_video("alice", TT)
            engine.run_once(("fetch",))
            row = engine.db.one("select * from job where id = ?", (job["id"],))
            self.assertEqual(row["status"], "completed")
            engine.relay.transcribe.assert_not_called()
            self.assertEqual(fake.calls, ["resolve", "captions"])
            engine.db.conn.close()

    def test_paid_provider_errors_never_fall_back_to_local_downloads(self):
        with patch.dict(os.environ, {"SMT_TRANSCRIPT_RELAY_URL": "https://relay.example",
             "SMT_TRANSCRIPT_RELAY_TOKEN": "test-token", "SMT_GROQ_API_KEY": "gsk_test"}):
            client = RemoteAsr.from_env()
            with patch("smt.relay.urllib.request.urlopen", side_effect=OSError("connection lost")) as call:
                with self.assertRaises(JobError):
                    client.transcribe(select_source(info()), "a" * 64, None)
                self.assertEqual(call.call_count, 1)


class DurationAndBudgetTest(unittest.TestCase):
    def test_a_missing_duration_is_read_from_the_file_head(self):
        asked = []
        data = info()
        data.pop("duration")
        source = select_source(data, lambda url, headers: asked.append((url, headers)) or 41.5)
        self.assertEqual(source["duration"], 41.5)
        self.assertEqual(asked, [("https://video.cdninstagram.com/audio.m4a", {})])

    def test_a_duration_nobody_knows_stops_before_any_paid_call(self):
        data = info()
        data.pop("duration")
        with self.assertRaises(JobError) as caught:
            select_source(data, lambda url, headers: 0.0)
        self.assertEqual(caught.exception.cls, NO_SINGLE_FILE)

    def test_a_file_without_a_stated_duration_gives_way_to_the_next_one(self):
        # immo.dommi DhInESyBRlt (2026-12-19): the audio-only DASH file did not
        # say its length in its head, the progressive mp4 of the same reel did.
        data = info()
        data.pop("duration")
        lengths = {"https://video.cdninstagram.com/audio.m4a": 0.0, "https://video.cdninstagram.com/video.mp4": 140.9}
        source = select_source(data, lambda url, headers: lengths[url])
        self.assertEqual((source["url"], source["duration"]), ("https://video.cdninstagram.com/video.mp4", 140.9))

    def test_a_post_without_any_sound_file_asks_for_the_audio_in_pieces(self):
        # immo.dommi DhFt7PlhgQs: logged out, every file was picture only.
        data = {"id": "x", "formats": [{"url": "https://video.cdninstagram.com/v.mp4", "ext": "mp4", "acodec": "none",
                                         "vcodec": "vp9"}]}
        with self.assertRaises(JobError) as caught:
            select_source(data, lambda url, headers: 66.6)
        self.assertEqual(caught.exception.cls, NO_SINGLE_FILE)

    def test_a_video_over_the_relay_limit_asks_for_pieces_too(self):
        data = info()
        data["duration"] = 1800
        with self.assertRaises(JobError) as caught:
            select_source(data)
        self.assertEqual(caught.exception.cls, NO_SINGLE_FILE)

    def test_the_dash_segment_index_tells_the_duration(self):
        refs = b"".join(struct.pack(">III", 1000, d, 0x90000000) for d in (44100 * 100, 44100 * 40, 34446))
        sidx = struct.pack(">I4sBxxxIIIIHH", 32 + len(refs), b"sidx", 0, 1, 44100, 0, 0, 0, 3) + refs
        moov = struct.pack(">I4s", 8 + 28, b"moov") + struct.pack(">I4sBxxxIIII", 28, b"mvhd", 0, 0, 0, 1000, 0)
        head = b"\x00\x00\x00\x18ftypdash" + b"\x00" * 16 + moov + sidx
        self.assertAlmostEqual(sidx_duration(head), 140.78, places=2)

        class Opener:
            def open(self, request, timeout):
                class Response:
                    def __enter__(self):
                        return self

                    def __exit__(self, *exc):
                        return False

                    def read(self, n):
                        return head[:n]
                return Response()
        with patch("smt.relay._probe_bytes", return_value=0.0):
            self.assertAlmostEqual(head_duration("https://video.cdninstagram.com/a.m4a", {}, opener=Opener()), 140.78, places=2)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg")
    def test_only_the_head_or_the_tail_is_fetched_and_it_tells_the_duration(self):
        for faststart in (True, False):
            with tempfile.TemporaryDirectory() as tmp:
                clip = Path(tmp) / "clip.m4a"
                subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=95",
                                "-c:a", "aac", "-b:a", "48k", *(["-movflags", "+faststart"] if faststart else []),
                                str(clip)], check=True)
                whole = clip.read_bytes()
            self.assertGreater(len(whole), HEAD_BYTES + TAIL_BYTES, "the clip must be longer than head and tail")
            ranges = []

            class Opener:
                def open(self, request, timeout):
                    wanted = request.get_header("Range")
                    ranges.append(wanted)
                    body = whole[-TAIL_BYTES:] if wanted.startswith("bytes=-") else whole[:HEAD_BYTES]

                    class Response:
                        def __enter__(self):
                            return self

                        def __exit__(self, *exc):
                            return False

                        def read(self, n):
                            return body[:n]
                    return Response()

            seconds = head_duration("https://video.cdninstagram.com/a.m4a", {"User-Agent": "UA"}, opener=Opener())
            self.assertAlmostEqual(seconds, 95, delta=1, msg=f"faststart={faststart}")
            expected = [f"bytes=0-{HEAD_BYTES - 1}"] + ([] if faststart else [f"bytes=-{TAIL_BYTES}"])
            self.assertEqual(ranges, expected, f"faststart={faststart}")

    def test_an_unreachable_head_answers_zero(self):
        class Opener:
            def open(self, request, timeout):
                raise OSError("Network is unreachable")
        self.assertEqual(head_duration("https://video.cdninstagram.com/a.m4a", {}, opener=Opener()), 0.0)

    def test_a_used_up_budget_waits_for_the_next_day_instead_of_failing(self):
        with patch.dict(os.environ, {"SMT_TRANSCRIPT_RELAY_URL": "https://relay.example",
             "SMT_TRANSCRIPT_RELAY_TOKEN": "test-token", "SMT_GROQ_API_KEY": "gsk_test"}):
            client = RemoteAsr.from_env()
            refused = urllib.error.HTTPError("https://relay.example/v1/transcribe", 429, "Too Many Requests", {}, None)
            refused.read = lambda n=None: b'{"error": "Daily transcription budget reached.", "budget_alert": true}'
            with patch("smt.relay.urllib.request.urlopen", side_effect=refused):
                with self.assertRaises(JobError) as caught:
                    client.transcribe(select_source(info()), "a" * 64, None)
        self.assertEqual(caught.exception.cls, "rate_limited")
        self.assertGreater(caught.exception.retry_after, 60)
        self.assertLessEqual(caught.exception.retry_after, 86400 + 60)


class MemberTest(unittest.TestCase):
    """One user of a caller (a hub user) spends from their own share of the budget."""

    def test_the_relay_is_told_whose_share_pays(self):
        with tempfile.TemporaryDirectory() as root:
            engine = Engine(settings(Path(root), keep_media=False, asr_model="groq:whisper-large-v3-turbo"))
            remote = Mock()
            remote.transcribe.return_value = {"text": "Hallo", "language": "de",
                "model": "groq:whisper-large-v3-turbo", "model_revision": None, "params": {},
                "segments": [{"start_ms": 0, "end_ms": 1000, "text": "Hallo"}],
                "status": "available", "quality": {"flags": []}}
            engine.relay = remote
            session = Mock()
            session.resolve.return_value = [info()]
            session.remote_source.return_value = select_source(info())
            engine.fetch = Mock()
            engine.fetch.cookie_copy.return_value = None
            engine.fetch.session.return_value.__enter__ = Mock(return_value=session)
            engine.fetch.session.return_value.__exit__ = Mock(return_value=False)
            job, _ = engine.submit_video("awghub", TT, {"member": "user:ann"})
            again, existing = engine.submit_video("awghub", TT, {"member": "user:bob"})
            self.assertEqual((again["id"], existing), (job["id"], True), "one video is one job for everybody")
            engine.run_once(("fetch",))
            self.assertEqual(remote.transcribe.call_args.args[3], "awghub:user:ann", "the first asker's share pays")
            engine.db.conn.close()

    def test_the_member_goes_to_the_relay_and_its_own_limit_is_named(self):
        with patch.dict(os.environ, {"SMT_TRANSCRIPT_RELAY_URL": "https://relay.example",
             "SMT_TRANSCRIPT_RELAY_TOKEN": "test-token", "SMT_GROQ_API_KEY": "gsk_test"}):
            client = RemoteAsr.from_env()
            refused = urllib.error.HTTPError("https://relay.example/v1/transcribe", 429, "Too Many Requests", {}, None)
            refused.read = lambda n=None: b'{"error": "budget reached", "member_budget": true}'
            with patch("smt.relay.urllib.request.urlopen", side_effect=refused) as sent:
                with self.assertRaises(JobError) as caught:
                    client.transcribe(select_source(info()), "a" * 64, None, "awghub:user:ann")
        self.assertEqual(json.loads(sent.call_args.args[0].data)["member"], "awghub:user:ann")
        self.assertEqual(caught.exception.cls, "rate_limited")
        self.assertIn("this user's daily transcription budget", str(caught.exception))


def _relay_answer(text, seconds):
    return {"text": text, "language": "de", "model": "groq:whisper-large-v3-turbo", "model_revision": None,
            "params": {"transport": "cloudflare-stream", "reserved_eur": 0.001},
            "segments": [{"start_ms": 0, "end_ms": int(seconds * 1000), "text": text}] if text else [],
            "status": "available" if text else "no_speech", "quality": {"flags": []}}


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg")
class PiecesTest(unittest.TestCase):
    """A video the platform has no single file for (immo.dommi, 2026-12-19)."""

    def _engine(self, root, clip, member_dir=None):
        engine = Engine(settings(Path(root), keep_media=False, asr_model="groq:whisper-large-v3-turbo",
                                 download_url="https://smtranscript-library.jim-presting.workers.dev",
                                 download_token="t" * 32, member_cookies_dir=member_dir))
        engine.PIECE_S = 10
        engine.relay = Mock()
        sent = []

        def transcribe(source, identity, language, member):
            sent.append((source, identity, member))
            return _relay_answer(f"piece {len(sent)}", source["duration"])
        engine.relay.transcribe.side_effect = transcribe
        session = Mock()
        session.resolve.return_value = [{"id": "x", "title": "Reel", "formats": [
            {"url": "https://video.cdninstagram.com/v.mp4", "ext": "mp4", "acodec": "none", "vcodec": "vp9"}]}]
        session.remote_source.side_effect = lambda info: select_source(info)

        def download(info, tmp, captions_only=False):
            target = Path(tmp) / "media.m4a"
            shutil.copyfile(clip, target)
            return {"video": target, "captions": []}
        session.download.side_effect = download
        engine.fetch = Mock()
        engine.fetch.cookie_copy.side_effect = lambda folder, platform, tmp: folder and (
            shutil.copyfile(Path(folder) / f"{platform}.txt", Path(tmp) / "cookies.txt") and Path(tmp) / "cookies.txt")
        engine.fetch.session.return_value.__enter__ = Mock(return_value=session)
        engine.fetch.session.return_value.__exit__ = Mock(return_value=False)
        return engine, sent

    def test_the_audio_goes_to_the_relay_in_pieces_through_the_download_store(self):
        with tempfile.TemporaryDirectory() as root:
            clip = Path(root, "clip.m4a")
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=300:duration=25",
                            "-c:a", "aac", str(clip)], check=True)
            engine, sent = self._engine(root, clip)
            links = []
            with patch("smt.engine.upload.upload", side_effect=lambda path, *a, **k: links.append(path.name) or
                       {"url": f"https://smtranscript-library.jim-presting.workers.dev/d/{path.name}",
                        "expires_at": "x", "filename": path.name}):
                job, _ = engine.submit_video("awghub", "https://www.instagram.com/reel/DhFt7PlhgQs/", {"member": "user:ann"})
                engine.run_once(("fetch",))
            row = engine.db.one("select * from job where id = ?", (job["id"],))
            self.assertEqual(row["status"], "completed", row["error"])
            self.assertEqual(links, ["piece000.m4a", "piece001.m4a", "piece002.m4a"])
            self.assertEqual([round(src["duration"]) for src, _, _ in sent], [10, 10, 5])
            self.assertEqual(len({identity for _, identity, _ in sent}), 3, "each piece is its own paid call")
            self.assertEqual({member for _, _, member in sent}, {"awghub:user:ann"})
            transcript = engine.result(row)["transcript"]
            self.assertEqual(transcript["text"], "piece 1 piece 2 piece 3")
            # Each piece starts where the measured length of the ones before ends (AAC frames add a few ms).
            for got, want in zip([seg["start_ms"] for seg in transcript["segments"]], [0, 10000, 20000]):
                self.assertAlmostEqual(got, want, delta=50)
            self.assertFalse(list(Path(root, "tmp").rglob("*")), "pieces and the file are gone")
            engine.db.conn.close()

    def test_a_video_without_sound_is_said_so_and_nothing_is_paid(self):
        with tempfile.TemporaryDirectory() as root:
            clip = Path(root, "clip.mp4")
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=duration=3:size=64x64:rate=5",
                            str(clip)], check=True)
            engine, sent = self._engine(root, clip)
            job, _ = engine.submit_video("awghub", "https://www.instagram.com/reel/DhFt7PlhgQs/", {"member": "user:ann"})
            engine.run_once(("fetch",))
            row = engine.db.one("select * from job where id = ?", (job["id"],))
            self.assertEqual(row["status"], "completed", row["error"])
            self.assertEqual(sent, [])
            self.assertEqual(engine.result(row)["transcript"]["status"], "no_audio")
            self.assertIn("no_sound", row["warnings"] or "")
            engine.db.conn.close()

    def test_a_users_own_session_serves_only_that_users_jobs(self):
        with tempfile.TemporaryDirectory() as root:
            clip = Path(root, "clip.m4a")
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=3", "-c:a", "aac", str(clip)],
                           check=True)
            members = Path(root, "members")
            (members / "awghub_user_ann").mkdir(parents=True)
            (members / "awghub_user_ann" / "instagram.txt").write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
            engine, _ = self._engine(root, clip, members)
            with patch("smt.engine.upload.upload", return_value={
                    "url": "https://smtranscript-library.jim-presting.workers.dev/d/p.mp3", "expires_at": "x", "filename": "p"}):
                engine.submit_video("awghub", "https://www.instagram.com/reel/AAA/", {"member": "user:ann"})
                engine.submit_video("awghub", "https://www.instagram.com/reel/BBB/", {"member": "user:bob"})
                engine.run_once(("fetch",))
                engine.run_once(("fetch",))
            used = [call.args[1] for call in engine.fetch.session.call_args_list]
            self.assertEqual(len(used), 2)
            self.assertIsNotNone(used[0], "ann's job runs with ann's session")
            self.assertIsNone(used[1], "bob's job never gets ann's session")
            engine.db.conn.close()


if __name__ == "__main__":
    unittest.main()
