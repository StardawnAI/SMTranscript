"""Creator watchlist: accounts whose new posts land in a library folder by themselves.

A watch is one Instagram or TikTok account, a hub user's library folder and an
interval (at least one hour, a day by default). Every interval the account's
newest posts are listed through the engine's own profile job; a post whose id
this watch has not seen is transcribed and its text (transcript and caption)
saved to the folder. A post whose transcription failed is tried again on the
next runs, at most MAX_ATTEMPTS times in all; then it is saved with its caption
and the reason, so nothing waits forever and nothing is lost.

Watches are kept in the worker's database and run in their own thread; the
profile and video jobs they start are ordinary jobs with all their route,
budget and retry rules.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
import secrets
import threading
import time

from . import guard
from .errors import JobError

LOG = logging.getLogger("smt.watch")

MIN_EVERY_H = 1.0
DEFAULT_EVERY_H = 24.0
MAX_EVERY_H = 24.0 * 30
MAX_ATTEMPTS = 5
FIRST_DAYS = 14        # a new watch without `since` starts this many days back
OVERLAP_DAYS = 3       # each run lists from a little before the newest post seen
RUN_ITEMS = 300        # posts listed per run at most: a gap of months fits in one run
MAX_WATCHES = 50       # per hub user
DONE = {"completed", "partial", "failed", "cancelled"}

SCHEMA = """
create table if not exists watch (
  id text primary key, tenant text not null, member text, library text not null, library_name text,
  url text not null, platform text not null, account text not null, folder text not null,
  every_h real not null, options text not null, status text not null, next_at real not null,
  run_job text, runs integer not null default 0, newest_at real, last_run_at real, last_error text,
  created_at real not null, updated_at real not null);
create table if not exists watch_post (
  watch_id text not null, post_id text not null, url text not null, job_id text, state text not null,
  attempts integer not null default 0, taken_at real, error text, caption text,
  created_at real not null, updated_at real not null, primary key (watch_id, post_id));
"""


def _now() -> float:
    return time.time()


def _iso(ts: float | None) -> str | None:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).isoformat().replace("+00:00", "Z") if ts else None


def _ts(iso: str | None) -> float | None:
    if not iso:
        return None
    try:
        value = dt.datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)).timestamp()


class Watches:
    def __init__(self, engine, library, clock=_now):
        self.engine, self.library, self.clock = engine, library, clock
        self.db = engine.db
        self.db.conn.executescript(SCHEMA)
        self._stop = threading.Event()

    # -- what a caller asks -------------------------------------------------

    def add(self, tenant: str, body: dict) -> dict:
        if self.library is None:
            raise JobError("invalid_input", "this worker has no library: a watch has nowhere to save")
        target = guard.parse(str(body.get("url") or ""))
        if target.kind != "profile" or target.platform not in ("instagram", "tiktok"):
            raise JobError("invalid_input", "url: an Instagram or TikTok account, e.g. https://www.instagram.com/name/")
        folder = str(body.get("folder") or "").strip()
        if not folder or len(folder) > 80:
            raise JobError("invalid_input", "folder: the library folder's name, 1 to 80 characters")
        library = body.get("library") or {}
        lib_id = str(library.get("id") or "")
        if not re.fullmatch(r"[a-z0-9]{16}", lib_id):
            raise JobError("invalid_input", "library.id is the hub user's library (16 letters and digits)")
        member = body.get("member")
        if member is not None and not re.fullmatch(r"[\w.:@-]{1,120}", str(member)):
            raise JobError("invalid_input", "member is a hub user id")
        try:
            every = float(body.get("every_hours") or DEFAULT_EVERY_H)
        except (TypeError, ValueError):
            raise JobError("invalid_input", "every_hours is a number of hours") from None
        if not MIN_EVERY_H <= every <= MAX_EVERY_H:
            raise JobError("invalid_input", f"every_hours: from {MIN_EVERY_H:g} to {MAX_EVERY_H:g}")
        since = _ts(body.get("since")) if body.get("since") else None
        if body.get("since") and since is None:
            raise JobError("invalid_input", "since is a date like 2026-10-30")
        language = body.get("language")
        if language is not None and not re.fullmatch(r"[a-z]{2,3}", str(language)):
            raise JobError("invalid_input", "language is a code like de or en")
        now = self.clock()
        options = json.dumps({"language": language})
        existing = self.db.one("select * from watch where tenant = ? and member is ? and url = ? and folder = ?",
                               (tenant, member, target.canonical_url, folder))
        if existing:
            # The same account into the same folder again: its settings change, nothing is listed twice.
            self.db.run("update watch set every_h = ?, options = ?, status = 'active', next_at = min(next_at, ?),"
                        " newest_at = coalesce(?, newest_at), updated_at = ? where id = ?",
                        (every, options, now, since, now, existing["id"]))
            return self.status(self.db.one("select * from watch where id = ?", (existing["id"],)))
        count = self.db.one("select count(*) n from watch where tenant = ? and member is ? and status != 'removed'",
                            (tenant, member))["n"]
        if count >= MAX_WATCHES:
            raise JobError("invalid_input", f"at most {MAX_WATCHES} watched accounts per user")
        wid = "wat_" + secrets.token_hex(12)
        self.db.run(
            "insert into watch (id, tenant, member, library, library_name, url, platform, account, folder, every_h,"
            " options, status, next_at, newest_at, created_at, updated_at)"
            " values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?)",
            (wid, tenant, member, lib_id, str(library.get("name") or "")[:200] or None, target.canonical_url,
             target.platform, target.platform_id, folder, every, options, now,
             since if since is not None else now - FIRST_DAYS * 86400, now, now))
        self.db.audit("watch", tenant, wid, url=target.canonical_url, folder=folder, every_h=every)
        return self.status(self.get(tenant, wid, member))

    def get(self, tenant: str, wid: str, member: str | None = None) -> dict | None:
        return self.db.one("select * from watch where id = ? and tenant = ? and member is ? and status != 'removed'",
                           (wid, tenant, member))

    def mine(self, tenant: str, member: str | None) -> list[dict]:
        rows = self.db.all("select * from watch where tenant = ? and member is ? and status != 'removed'"
                           " order by created_at", (tenant, member))
        return [self.status(r) for r in rows]

    def remove(self, row: dict) -> dict:
        self.db.run("update watch set status = 'removed', updated_at = ? where id = ?", (self.clock(), row["id"]))
        return {**self.status(row), "status": "removed"}

    def run_now(self, row: dict) -> dict:
        self.db.run("update watch set next_at = ?, updated_at = ? where id = ?", (self.clock(), self.clock(), row["id"]))
        return self.status(self.db.one("select * from watch where id = ?", (row["id"],)))

    def status(self, row: dict) -> dict:
        counts = {r["state"]: r["n"] for r in self.db.all(
            "select state, count(*) n from watch_post where watch_id = ? group by state", (row["id"],))}
        failed = self.db.all("select url, error, attempts from watch_post where watch_id = ?"
                             " and state in ('retry', 'given_up') order by updated_at desc limit 5", (row["id"],))
        return {"watch_id": row["id"], "account": row["url"], "folder": row["folder"], "every_hours": row["every_h"],
                "status": row["status"], "next_run": _iso(row["next_at"]), "last_run": _iso(row["last_run_at"]),
                "listing": bool(row["run_job"]), "newest_post": _iso(row["newest_at"]),
                "last_error": row["last_error"],
                "posts": {"saved": counts.get("saved", 0), "working": counts.get("pending", 0),
                          "waiting_to_retry": counts.get("retry", 0), "given_up": counts.get("given_up", 0)},
                **({"problems": failed} if failed else {})}

    # -- the loop -----------------------------------------------------------

    def tick(self) -> bool:
        busy = False
        now = self.clock()
        for row in self.db.all("select * from watch where status = 'active' and next_at <= ? and run_job is null",
                               (now,)):
            busy = self._start_run(row, now) or busy
        for row in self.db.all("select * from watch where status = 'active' and run_job is not null"):
            busy = self._collect(row) or busy
        for post in self.db.all("select p.*, w.tenant, w.member, w.library, w.library_name, w.folder, w.account,"
                                " w.platform, w.options from watch_post p join watch w on w.id = p.watch_id"
                                " where p.state = 'pending' and w.status = 'active'"):
            try:
                busy = self._settle(post) or busy
            except JobError as err:  # the library is away: the post stays pending for the next tick
                LOG.warning("watch %s post %s: %s", post["watch_id"], post["post_id"], err)
        return busy

    def _start_run(self, row: dict, now: float) -> bool:
        opts = json.loads(row["options"])
        since = dt.datetime.fromtimestamp((row["newest_at"] or now) - OVERLAP_DAYS * 86400, dt.timezone.utc)
        try:
            job, _ = self.engine.submit_profile(row["tenant"], row["url"], {
                "max_items": self._run_items(), "since": since.date().isoformat(), "member": row["member"],
                **({"language": opts["language"]} if opts.get("language") else {})},
                idem=f"watch:{row['id']}:{row['runs'] + 1}")
        except JobError as err:
            self._set(row["id"], last_error=f"{err.cls}: {err}"[:500], next_at=now + row["every_h"] * 3600)
            return False
        self._set(row["id"], run_job=job["id"], runs=row["runs"] + 1, last_run_at=now,
                  next_at=now + row["every_h"] * 3600)
        # Posts whose transcription failed get their next try with this run.
        for post in self.db.all("select * from watch_post where watch_id = ? and state = 'retry'", (row["id"],)):
            self._submit_post(row, post)
        return True

    def _run_items(self) -> int:
        return min(RUN_ITEMS, self.engine.s.max_profile_items)

    def _collect(self, row: dict) -> bool:
        job = self.db.one("select * from job where id = ?", (row["run_job"],))
        if job is None:
            self._set(row["id"], run_job=None, last_error="the listing job is gone")
            return False
        result = self.engine.result(job)
        newest = row["newest_at"]
        added = 0
        for video in result.get("videos") or []:
            post_id = str(video.get("id") or "")
            if not post_id or not video.get("job_id"):
                continue
            taken = _ts(video.get("taken_at"))
            if taken and taken > (newest or 0):
                newest = taken
            now = self.clock()
            added += self.db.run(
                "insert or ignore into watch_post (watch_id, post_id, url, job_id, state, taken_at, caption,"
                " created_at, updated_at) values (?, ?, ?, ?, 'pending', ?, ?, ?, ?)",
                (row["id"], post_id, video.get("url") or f"https://www.instagram.com/p/{post_id}/", video["job_id"],
                 taken, (video.get("caption") or "")[:20000] or None, now, now))
        if job["status"] in DONE:
            err = result.get("error") if job["status"] != "completed" else None
            listed = len(result.get("videos") or [])
            cut = (f"the listing stopped at {listed} posts; older ones after the start date were not listed"
                   if listed >= self._run_items() else None)
            self._set(row["id"], run_job=None, newest_at=newest,
                      last_error=(f"{err['class']}: {err['message']}"[:500] if err else cut))
            return True
        if newest != row["newest_at"]:
            self._set(row["id"], newest_at=newest)
        return bool(added)

    def _submit_post(self, watch: dict, post: dict) -> None:
        opts = json.loads(watch["options"])
        try:
            # A failed job of the same video is started again by the engine.
            job, _ = self.engine.submit_video(watch["tenant"], post["url"], {
                "member": watch["member"], **({"language": opts["language"]} if opts.get("language") else {})})
            self._post(post, watch["id"], job_id=job["id"], state="pending")
        except JobError as err:
            self._post(post, watch["id"], state="given_up", error=f"{err.cls}: {err}"[:500])

    def _settle(self, post: dict) -> bool:
        if not post["job_id"]:
            return False
        job = self.db.one("select * from job where id = ?", (post["job_id"],))
        if job is None or job["status"] not in DONE:
            return False
        result = self.engine.result(job)
        transcript = result.get("transcript") or {}
        text = (transcript.get("text") or "").strip()
        if job["status"] == "completed" or text:
            self._save(post, result, transcript, text)
            self._post(post, post["watch_id"], state="saved", error=None)
            return True
        attempts = post["attempts"] + 1
        err = result.get("error") or {}
        reason = f"{err.get('class', job['status'])}: {err.get('message', '')}"[:500]
        if attempts >= MAX_ATTEMPTS:
            # Given up: the caption is still worth keeping, with the reason.
            self._save(post, result, {"status": "failed", "error": reason}, "")
            self._post(post, post["watch_id"], state="given_up", error=reason, attempts=attempts)
        else:
            self._post(post, post["watch_id"], state="retry", error=reason, attempts=attempts)
        return True

    def _save(self, post: dict, result: dict, transcript: dict, text: str) -> None:
        caption = (post["caption"] or "").strip()
        parts = [text] if text else []
        if caption:
            parts.append("Caption:\n" + caption)
        if not parts:
            parts.append(f"(no words: {transcript.get('status') or 'no text'})")
        self.library.save(post["library"], post["library_name"], [{
            "url": post["url"], "platform": post["platform"], "kind": "video", "external_id": post["post_id"],
            "title": f"Video by {post['account']}", "author": post["account"],
            "published_at": _iso(post["taken_at"]), "duration_seconds": result.get("duration_seconds"),
            "language": transcript.get("language"), "text": "\n\n".join(parts),
            **({"segments": transcript["segments"]} if transcript.get("segments") else {}),
            "folder": post["folder"],
            "meta": {"source": "watch", "watch": post["watch_id"], "transcript_status": transcript.get("status"),
                     **({"error": transcript["error"]} if transcript.get("error") else {})},
        }])

    def _post(self, post: dict, watch_id: str, **fields) -> None:
        fields["updated_at"] = self.clock()
        cols = ", ".join(f"{k} = ?" for k in fields)
        self.db.run(f"update watch_post set {cols} where watch_id = ? and post_id = ?",
                    (*fields.values(), watch_id, post["post_id"]))

    def _set(self, wid: str, **fields) -> None:
        fields["updated_at"] = self.clock()
        cols = ", ".join(f"{k} = ?" for k in fields)
        self.db.run(f"update watch set {cols} where id = ?", (*fields.values(), wid))

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                busy = self.tick()
            except Exception:  # noqa: BLE001 - the loop never dies
                LOG.exception("watch tick")
                busy = False
            self._stop.wait(5 if busy else 30)

    def start(self) -> threading.Thread:
        t = threading.Thread(target=self.run, name="watches", daemon=True)
        t.start()
        return t

    def stop(self) -> None:
        self._stop.set()
