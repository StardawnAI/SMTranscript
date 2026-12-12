"""Whole YouTube channels and playlists into one library folder.

A collection is a job of its own, beside the video jobs: it lists the videos of
one or more channels or playlists, then works through them one at a time. For
each video it keeps, in the caller's library folder:

  * the transcript from YouTube's own captions (the original language only),
  * the video description,
  * on request, what the pictures show: Gemini reads the public YouTube address
    itself (nothing is downloaded here) and looks at one frame every N seconds,
  * on request, the text of the public pages the description links to, each
    page once per collection, as a text of its own.

Everything a collection does is in this database, so a restart goes on where
it stopped. Paid model calls reserve euros from a daily budget first (per hub
user and in total); a collection whose estimate is over what the caller
allowed waits for a confirmation before it spends anything.
"""

from __future__ import annotations

import datetime as dt
import html
import html.parser
import json
import logging
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

from . import VERSION, guard
from .captions import language as lang_code
from .captions import parse as parse_captions
from .db import Db
from .errors import JobError, classify

LOG = logging.getLogger("smt.collection")

TABLES = """
create table if not exists collection (
  id text primary key,
  tenant text not null,
  member text,
  library text not null,
  library_name text,
  folder text not null,
  sources text not null,
  options text not null,
  status text not null,
  total integer not null default 0,
  estimate_eur real,
  spent_eur real not null default 0,
  warning text,
  error text,
  created_at real not null,
  updated_at real not null,
  finished_at real
);
create table if not exists collection_item (
  collection_id text not null,
  video_id text not null,
  position integer not null,
  status text not null,
  title text,
  duration_s integer,
  attempts integer not null default 0,
  next_at real not null default 0,
  reason text,
  updated_at real not null,
  primary key (collection_id, video_id)
);
create table if not exists collection_link (
  collection_id text not null,
  url text not null,
  status text not null,
  reason text,
  video_id text,
  primary key (collection_id, url)
);
create table if not exists spend (
  day text not null,
  who text not null,
  eur real not null,
  primary key (day, who)
);
"""

ACTIVE = ("listing", "running", "needs_confirmation", "waiting_budget", "paused")
RETRY = ("network", "rate_limited", "route_down", "expired_link")
SKIP = ("unavailable", "private", "login_required", "drm", "too_large", "skipped")
MAX_SOURCES = 10
MAX_VIDEOS = 1000
MAX_ATTEMPTS = 3
MAX_LINKS_PER_VIDEO = 10
MAX_LINKS = 300
PAGE_BYTES = 2 * 1024 * 1024
PAGE_TEXT_CHARS = 200_000
CHUNK_S = 40 * 60  # one Gemini call looks at 40 minutes at most
AUDIO_TOKENS_PER_S = 25  # Gemini 3 family, ai.google.dev media-resolution (read 2026-12-12)
FRAME_TOKENS = {"low": 70, "high": 280}
PROMPT_TOKENS = 600
MAX_OUTPUT_TOKENS = 8192

_URL = re.compile(r"https?://[^\s<>\"'()\[\]{}]+", re.I)
# Profiles and players whose pages are not text without a login or a browser:
# listed as skipped with this reason, never left out silently.
NOT_TEXT_HOSTS = (
    "youtube.com", "youtu.be", "instagram.com", "tiktok.com", "facebook.com", "fb.com", "twitter.com", "x.com",
    "linkedin.com", "t.me", "wa.me", "whatsapp.com", "discord.gg", "discord.com", "spotify.com",
    "music.apple.com", "podcasts.apple.com", "twitch.tv", "snapchat.com", "threads.net",
)
LOGIN_PATH = re.compile(r"/(login|signin|sign-in|sign_in|servicelogin|account/login)\b", re.I)

FRAMES_PROMPT = """You watch a YouTube video for a searchable knowledge base. The spoken words are kept
separately as a transcript - do not repeat them. Say what the pictures add, scene by scene with times
(m:ss): what is shown and done on screen, which buttons, menus and settings are used, values and code
typed, slides, charts, numbers, and every piece of text on screen that matters, word for word.
Facts only, no guesses about intentions. Write in the language spoken in the video."""
NO_TRANSCRIPT = """This video has no transcript: also write down what is said, with times."""


@dataclass
class Prices:
    """What one Gemini call may cost, in euros per million tokens. The defaults
    are the published USD prices of gemini-3.5-flash-lite (ai.google.dev pricing,
    read 2026-12-12) taken as euros, which overstates the cost a little."""
    model: str = "gemini-3.5-flash-lite"
    eur_per_m_in: float = 0.30
    eur_per_m_out: float = 2.50
    daily_eur: float = 5.0
    member_daily_eur: float = 2.0


@dataclass
class Options:
    frames_every_s: int = 0
    detail: str = "low"
    instructions: str = ""
    links: bool = True
    max_videos: int = 50
    include_shorts: bool = False
    language: str | None = None
    max_eur: float = 2.0
    confirmed: bool = False

    @classmethod
    def parse(cls, raw: dict) -> "Options":
        o = cls()
        frames = raw.get("frames_every_s", 0)
        if frames in (None, ""):
            frames = 0
        if isinstance(frames, bool) or not isinstance(frames, (int, float)) or not (frames == 0 or 1 <= frames <= 120):
            raise JobError("invalid_input", "frames_every_s is 0 (no pictures) or 1 to 120 seconds")
        o.frames_every_s = int(frames)
        o.detail = str(raw.get("detail") or "low")
        if o.detail not in FRAME_TOKENS:
            raise JobError("invalid_input", 'detail is "low" or "high" (high reads small text on screen)')
        o.instructions = str(raw.get("instructions") or "").strip()
        if len(o.instructions) > 2000:
            raise JobError("invalid_input", "instructions are 2000 characters at most")
        o.links = raw.get("links", True) is not False
        try:
            o.max_videos = int(50 if raw.get("max_videos") is None else raw["max_videos"])
        except (TypeError, ValueError) as exc:
            raise JobError("invalid_input", f"max_videos is 1 to {MAX_VIDEOS}") from exc
        if not 1 <= o.max_videos <= MAX_VIDEOS:
            raise JobError("invalid_input", f"max_videos is 1 to {MAX_VIDEOS}")
        o.include_shorts = bool(raw.get("include_shorts"))
        lang = raw.get("language")
        if lang and not re.fullmatch(r"[a-zA-Z]{2,3}(-[a-zA-Z0-9]{2,8})?", str(lang)):
            raise JobError("invalid_input", 'language is a code like "de" or "en"')
        o.language = str(lang).lower() if lang else None
        max_eur = raw.get("max_eur", 2.0)
        if isinstance(max_eur, bool) or not isinstance(max_eur, (int, float)) or not 0 <= max_eur <= 100:
            raise JobError("invalid_input", "max_eur is 0 to 100")
        o.max_eur = float(max_eur)
        o.confirmed = bool(raw.get("confirmed"))
        return o


def _now() -> float:
    return time.time()


def _day(ts: float | None = None) -> str:
    return dt.datetime.fromtimestamp(ts or _now(), dt.timezone.utc).strftime("%Y-%m-%d")


def _iso(ts: float | None) -> str | None:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if ts else None


# ---------------------------------------------------------------------------
# Sources and links
# ---------------------------------------------------------------------------

def source_tabs(url: str, include_shorts: bool = False) -> list[str]:
    """The listing addresses of a channel or playlist link, from the link alone."""
    raw = url.strip()
    if not re.match(r"^https?://", raw, re.I):
        raw = "https://" + raw
    parsed = urllib.parse.urlparse(raw)
    host = (parsed.hostname or "").lower()
    if host not in guard.YOUTUBE_HOSTS:
        raise JobError("invalid_input", f"not a YouTube link: {url!r}")
    listed = urllib.parse.parse_qs(parsed.query).get("list", [""])[0]
    if listed:
        if not re.fullmatch(r"[A-Za-z0-9_-]{10,64}", listed):
            raise JobError("invalid_input", f"no playlist id in {url!r}")
        return [f"https://www.youtube.com/playlist?list={listed}"]
    m = re.match(r"^/(@[\w.\-%]+|channel/UC[\w-]{22}|c/[\w.\-%]+|user/[\w.\-%]+)(?:/(videos|shorts|streams|featured))?/?$",
                 parsed.path)
    if not m:
        raise JobError("invalid_input", f"{url!r} is not a channel or playlist link "
                                        "(https://www.youtube.com/@name, /channel/UC..., ?list=...)")
    base = f"https://www.youtube.com/{m.group(1)}"
    tab = m.group(2)
    if tab in ("shorts", "streams"):
        return [f"{base}/{tab}"]
    return [f"{base}/videos"] + ([f"{base}/shorts"] if include_shorts else [])


def description_links(text: str | None) -> list[str]:
    out = []
    for raw in _URL.findall(text or ""):
        link = raw.rstrip(".,;:!?*")
        if link not in out:
            out.append(link)
    return out[:MAX_LINKS_PER_VIDEO]


def not_text_host(url: str) -> bool:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in NOT_TEXT_HOSTS)


def page_key(url: str) -> str:
    """The address a page is kept under: where its links ended, without the
    tracking parameters - a channel's per-video short links to one page then
    keep it once."""
    parsed = urllib.parse.urlparse(url)
    query = [(k, v) for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
             if not k.lower().startswith(("utm_", "fbclid", "gclid", "mc_", "ref", "_hs"))]
    return urllib.parse.urlunparse(parsed._replace(query=urllib.parse.urlencode(query), fragment=""))


def export_url(url: str) -> str:
    """Google's own plain-text export of a public document, else the link itself."""
    m = re.match(r"^https?://docs\.google\.com/(document|presentation|spreadsheets)/d/([\w-]{20,})", url)
    if not m:
        return url
    kind, doc = m.groups()
    if kind == "document":
        return f"https://docs.google.com/document/d/{doc}/export?format=txt"
    if kind == "presentation":
        return f"https://docs.google.com/presentation/d/{doc}/export/txt"
    return f"https://docs.google.com/spreadsheets/d/{doc}/export?format=csv"


class _Text(html.parser.HTMLParser):
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "pre", "table"}
    SKIP = {"script", "style", "noscript", "svg", "template", "nav", "footer"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.title = ""
        self._skip = 0
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self._skip += 1
        if tag == "title":
            self._in_title = True
        if tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self._skip:
            self._skip -= 1
        if tag == "title":
            self._in_title = False
        if tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif not self._skip:
            self.parts.append(data)


def html_text(page: str) -> tuple[str, str]:
    parser = _Text()
    parser.feed(page)
    text = re.sub(r"[ \t\r\f\v]+", " ", "".join(parser.parts))
    text = re.sub(r"\n\s*\n+", "\n\n", text).strip()
    return parser.title.strip(), text


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_PAGE_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
TEXT_TYPES = ("text/html", "text/plain", "text/csv", "application/xhtml+xml", "text/markdown")


def fetch_page(url: str, opener=None, check_host=guard.public_host, timeout: int = 20) -> dict:
    """The text of one public page. Raises JobError("skipped", reason) when it
    is not one: a login, a private address, a file that is not text."""
    opener = opener or _PAGE_OPENER
    target = export_url(url)
    for _ in range(6):
        parsed = urllib.parse.urlparse(target)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise JobError("skipped", "not an http(s) address")
        host = parsed.hostname.lower()
        if host == "accounts.google.com" or LOGIN_PATH.search(parsed.path):
            raise JobError("skipped", "needs a login")
        if not_text_host(target):
            raise JobError("skipped", f"leads to {host}: a profile or player page, not text without a login")
        try:
            check_host(host)
        except guard.InputError as exc:
            raise JobError("skipped", f"not a public address ({exc})") from exc
        req = urllib.request.Request(target, headers={"User-Agent": f"Mozilla/5.0 (compatible; smtranscript/{VERSION})",
                                                       "Accept": "text/html,text/plain,text/csv;q=0.9,*/*;q=0.1"})
        try:
            resp = opener.open(req, timeout=timeout)
        except urllib.error.HTTPError as exc:
            if exc.code in (301, 302, 303, 307, 308) and exc.headers.get("Location"):
                target = urllib.parse.urljoin(target, exc.headers["Location"])
                continue
            if exc.code in (401, 403):
                raise JobError("skipped", f"needs a login or refuses the request (HTTP {exc.code})") from exc
            raise JobError("skipped", f"HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise JobError("skipped", f"unreachable ({exc})") from exc
        with resp:
            kind = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if kind not in TEXT_TYPES:
                raise JobError("skipped", f"a {kind or 'file'} is not read as text yet")
            body = resp.read(PAGE_BYTES + 1)
            if len(body) > PAGE_BYTES:
                raise JobError("skipped", "larger than 2 MB")
            charset = resp.headers.get_content_charset() or "utf-8"
        page = body.decode(charset, errors="replace")
        title, text = html_text(page) if kind in ("text/html", "application/xhtml+xml") else ("", page.strip())
        if len(text) < 40:
            raise JobError("skipped", "no readable text (a page that runs in the browser, or a login)")
        return {"title": title or None, "text": text[:PAGE_TEXT_CHARS], "final_url": target}
    raise JobError("skipped", "too many redirects")


# ---------------------------------------------------------------------------
# YouTube through yt-dlp
# ---------------------------------------------------------------------------

def _ydl(proxy: str | None):
    import yt_dlp

    from .fetch import _impersonate
    opts = {"quiet": True, "no_warnings": True, "noprogress": True, "proxy": proxy or "", "socket_timeout": 30,
            "retries": 2, "extractor_retries": 1, "cachedir": False, "skip_download": True,
            "allowed_extractors": ["youtube", "youtube:tab", "youtube:playlist"]}
    target = _impersonate()
    if target:
        opts["impersonate"] = target
    return yt_dlp.YoutubeDL(opts)


class YouTube:
    """The three things a collection asks YouTube for. A test gives a fake."""

    def __init__(self, proxy: str | None):
        self.proxy = proxy

    def list(self, url: str, limit: int) -> list[dict]:
        ydl = _ydl(self.proxy)
        ydl.params.update(extract_flat="in_playlist", playlistend=limit)
        try:
            info = ydl.extract_info(url, download=False)
        except Exception as exc:  # noqa: BLE001 - classified
            raise classify(exc) from exc
        out = []
        for e in (info or {}).get("entries") or []:
            if e and re.fullmatch(r"[A-Za-z0-9_-]{11}", str(e.get("id") or "")):
                out.append({"id": e["id"], "title": e.get("title"), "duration": e.get("duration")})
        return out[:limit]

    def video(self, video_id: str) -> dict:
        ydl = _ydl(self.proxy)
        try:
            # process=False: the captions and the description, without choosing formats.
            return ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False, process=False)
        except Exception as exc:  # noqa: BLE001
            raise classify(exc) from exc

    def caption(self, url: str) -> str:
        ydl = _ydl(self.proxy)
        try:
            with ydl.urlopen(url) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except Exception as exc:  # noqa: BLE001
            raise classify(exc) from exc


def original_language(info: dict) -> str | None:
    """The language spoken in the video. YouTube dubs many videos into other
    languages by machine and gives every dubbed sound track captions of its
    own, each called "(Original)"; the creator's sound track is the format
    yt-dlp gives language_preference 10 (measured 2026-12-12, n8n's channel)."""
    if info.get("language"):
        return lang_code(info["language"])
    best = None
    for f in info.get("formats") or []:
        pref = f.get("language_preference")
        if f.get("language") and isinstance(pref, (int, float)) and pref >= 10 and (best is None or pref > best[0]):
            best = (pref, f["language"])
    return lang_code(best[1]) if best else None


def pick_track(info: dict, prefer: str | None) -> tuple[str, dict, bool] | None:
    """(language, track, auto) of the captions in the video's own language:
    the creator's first, else YouTube's speech recognition of the creator's
    sound track - never a machine translation, never a dubbed track's."""
    subs = {k: v for k, v in (info.get("subtitles") or {}).items() if k != "live_chat"}
    auto = info.get("automatic_captions") or {}
    original = original_language(info)

    def vtt(tracks):
        return next((t for t in tracks or [] if t.get("ext") == "vtt" and t.get("url")), None)

    wanted = [lang_code(l) for l in (prefer, original) if l]
    for lang in wanted:
        for key, tracks in subs.items():
            if lang_code(key) == lang and vtt(tracks):
                return lang, vtt(tracks), False
    origs = {lang_code(k[:-5]): k for k in auto if k.endswith("-orig") and vtt(auto[k])}
    for lang in ([original] if original else []) + ([] if original else wanted):
        if lang in origs:
            return lang, vtt(auto[origs[lang]]), True
    if not original and len(origs) == 1:
        lang, key = next(iter(origs.items()))
        return lang, vtt(auto[key]), True
    if original and original in auto and vtt(auto[original]) and "tlang=" not in vtt(auto[original])["url"]:
        return original, vtt(auto[original]), True
    for key, tracks in subs.items():
        if vtt(tracks):
            return lang_code(key), vtt(tracks), False
    return None


# ---------------------------------------------------------------------------
# Gemini, with a euro budget
# ---------------------------------------------------------------------------

def frame_tokens(duration_s: float, every_s: int, detail: str) -> int:
    return int(duration_s / every_s * FRAME_TOKENS[detail] + duration_s * AUDIO_TOKENS_PER_S + PROMPT_TOKENS)


def frame_cost(duration_s: float | None, opts: Options, prices: Prices) -> float:
    """Euros the picture description of one video may cost at most (every
    answer at its longest). An unknown length counts as half an hour."""
    if not opts.frames_every_s:
        return 0.0
    duration = duration_s or 30 * 60
    chunks = max(1, -(-int(duration) // CHUNK_S))
    tokens_in = frame_tokens(duration, opts.frames_every_s, opts.detail) + (chunks - 1) * PROMPT_TOKENS
    return (tokens_in * prices.eur_per_m_in + chunks * MAX_OUTPUT_TOKENS * prices.eur_per_m_out) / 1e6


def _gemini_call(post, url: str, body: dict, headers: dict, timeout: int) -> dict:
    """One Gemini request. A refusal that concerns the account (no credit, a
    refused key) is class "provider": the import pauses, no video is blamed.
    Any other refusal concerns this video: its words are kept without pictures."""
    try:
        return post(url, body, headers, timeout)
    except JobError as exc:
        text = str(exc)
        if exc.cls == "internal" and ("credit" in text or "refused the key" in text):
            raise JobError("provider", f"Gemini: {text}") from exc
        if exc.cls == "internal":
            raise JobError("skipped", f"Gemini could not read this video ({text[:200]})") from exc
        raise


def gemini_frames(model: str, key: str, video_id: str, duration_s: float | None, opts: Options,
                  has_transcript: bool, post=None, timeout: int = 900) -> tuple[str, int, int]:
    """What the pictures show, and the tokens in and out it took."""
    from .understand import _post
    post = post or _post
    prompt = FRAMES_PROMPT + ("" if has_transcript else "\n" + NO_TRANSCRIPT)
    if opts.instructions:
        prompt += "\n\nThe person who collects these videos asks for this:\n" + opts.instructions
    spans: list[tuple[int, int | None]] = [(0, None)]
    if duration_s and duration_s > CHUNK_S:
        spans = [(s, min(s + CHUNK_S, int(duration_s) + 1)) for s in range(0, int(duration_s) + 1, CHUNK_S)]
    texts, tokens_in, tokens_out = [], 0, 0
    for start, end in spans:
        meta: dict = {"fps": round(1 / opts.frames_every_s, 4)}
        if end is not None:
            meta.update(start_offset=f"{start}s", end_offset=f"{end}s")
        out = _gemini_call(post, f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent", {
            "contents": [{"parts": [
                {"file_data": {"file_uri": f"https://www.youtube.com/watch?v={video_id}"}, "video_metadata": meta},
                {"text": prompt}]}],
            "generationConfig": {"mediaResolution": f"MEDIA_RESOLUTION_{opts.detail.upper()}",
                                 "maxOutputTokens": MAX_OUTPUT_TOKENS},
        }, {"x-goog-api-key": key}, timeout)
        usage = out.get("usageMetadata") or {}
        tokens_in += int(usage.get("promptTokenCount") or 0)
        tokens_out += int(usage.get("candidatesTokenCount") or 0) + int(usage.get("thoughtsTokenCount") or 0)
        candidates = out.get("candidates") or []
        if not candidates:
            reason = (out.get("promptFeedback") or {}).get("blockReason") or "no answer"
            raise JobError("skipped", f"Gemini gave no description ({reason})")
        text = "".join(p.get("text", "") for p in candidates[0].get("content", {}).get("parts", [])).strip()
        if text:
            texts.append(text if len(spans) == 1 else f"[from {start // 60}:{start % 60:02d}]\n{text}")
    return "\n\n".join(texts), tokens_in, tokens_out


class Budget:
    """Euros per UTC day, for everybody together and per hub user, kept in the
    worker's database so every thread and process of the worker sees the same sums."""

    def __init__(self, db: Db, prices: Prices):
        self.db, self.prices = db, prices

    def _spent(self, day: str, who: str) -> float:
        row = self.db.one("select eur from spend where day = ? and who = ?", (day, who))
        return row["eur"] if row else 0.0

    def reserve(self, member: str | None, eur: float) -> tuple[bool, str | None]:
        """(granted, warning). Atomic: begin immediate holds the database's write lock."""
        day = _day()
        conn = self.db.conn
        conn.execute("begin immediate")
        try:
            total = self._spent(day, "*")
            mine = self._spent(day, member) if member else 0.0
            if total + eur > self.prices.daily_eur or (member and mine + eur > self.prices.member_daily_eur):
                conn.execute("rollback")
                return False, None
            for who in ["*"] + ([member] if member else []):
                conn.execute("insert into spend (day, who, eur) values (?, ?, ?) on conflict (day, who)"
                             " do update set eur = eur + excluded.eur", (day, who, eur))
            conn.execute("commit")
        except Exception:
            conn.execute("rollback")
            raise
        warning = None
        if total < self.prices.daily_eur / 2 <= total + eur:
            warning = f"half of today's EUR {self.prices.daily_eur:.2f} for picture descriptions is used"
            LOG.warning("budget: %s", warning)
        if member and mine < self.prices.member_daily_eur / 2 <= mine + eur:
            warning = f"half of this user's EUR {self.prices.member_daily_eur:.2f} for today is used"
            LOG.warning("budget %s: %s", member, warning)
        return True, warning

    def settle(self, member: str | None, reserved: float, actual: float) -> None:
        """Gives back what a call did not use."""
        back = max(0.0, reserved - actual)
        if not back:
            return
        day = _day()
        for who in ["*"] + ([member] if member else []):
            self.db.run("update spend set eur = max(0, eur - ?) where day = ? and who = ?", (back, day, who))

    def today(self, member: str | None) -> dict:
        day = _day()
        return {"spent_eur": round(self._spent(day, member) if member else self._spent(day, "*"), 4),
                "limit_eur": self.prices.member_daily_eur if member else self.prices.daily_eur}


# ---------------------------------------------------------------------------
# The library
# ---------------------------------------------------------------------------

class Library:
    """Writes texts into a hub user's library with the operator token."""

    def __init__(self, url: str, token: str, opener=None):
        self.url, self.token = url.rstrip("/"), token
        self.opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def save(self, library: str, name: str | None, items: list[dict]) -> dict:
        req = urllib.request.Request(
            f"{self.url}/v1/items", data=json.dumps({"items": items}).encode(), method="POST",
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json",
                     "x-library-customer": library, "x-library-name": (name or f"member {library}")[:200],
                     "User-Agent": f"smtranscript/{VERSION}"})
        try:
            with self.opener.open(req, timeout=60) as resp:
                out = json.loads(resp.read(256 * 1024) or b"{}")
        except urllib.error.HTTPError as exc:
            detail = exc.read(2000).decode(errors="replace")
            if exc.code == 429 or exc.code >= 500:
                raise JobError("network", f"library HTTP {exc.code}: {detail[:200]}") from exc
            raise JobError("internal", f"the library refused the text (HTTP {exc.code}): {detail[:200]}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise JobError("network", f"library unreachable: {exc}") from exc
        if out.get("rejected"):
            raise JobError("internal", f"the library refused the text: {out['rejected'][0].get('reason')}")
        return out


# ---------------------------------------------------------------------------
# Collections
# ---------------------------------------------------------------------------

@dataclass
class Collections:
    db: Db
    routes: object  # routes.Routes
    route: str
    library: Library | None
    prices: Prices = field(default_factory=Prices)
    gemini_key: str | None = None
    youtube: object = None  # callable(proxy) -> YouTube; a test gives a fake
    page: object = None  # callable(url) -> dict
    gemini: object = None  # callable(...) -> (text, tokens in, tokens out)

    def __post_init__(self):
        self.db.conn.executescript(TABLES)
        self.budget = Budget(self.db, self.prices)
        self.youtube = self.youtube or YouTube
        self.page = self.page or fetch_page
        self.gemini = self.gemini or gemini_frames
        self._stop = threading.Event()

    # -- requests from the API -------------------------------------------------

    def submit(self, tenant: str, body: dict) -> dict:
        if not self.library:
            raise JobError("invalid_input", "this worker has no library to write into (SMT_LIBRARY_URL, "
                                            "SMT_LIBRARY_OPERATOR_TOKEN)")
        sources = body.get("sources")
        if isinstance(sources, str):
            sources = [sources]
        if not isinstance(sources, list) or not 1 <= len(sources) <= MAX_SOURCES:
            raise JobError("invalid_input", f"sources: 1 to {MAX_SOURCES} channel or playlist links")
        opts = Options.parse(body)
        opts.confirmed = False  # a confirmation comes after the estimate, never with the order
        tabs: list[str] = []
        for s in sources:
            for tab in source_tabs(str(s), opts.include_shorts):
                if tab not in tabs:
                    tabs.append(tab)
        folder = str(body.get("folder") or "").strip()
        if not folder or len(folder) > 80:
            raise JobError("invalid_input", "folder: the library folder's name, 1 to 80 characters")
        library = body.get("library") or {}
        lib_id = str(library.get("id") or "")
        if not re.fullmatch(r"[a-z0-9]{16}", lib_id):
            raise JobError("invalid_input", "library.id is the hub user's library (16 letters and digits)")
        if opts.frames_every_s and not self.gemini_key:
            raise JobError("invalid_input", "this worker has no Gemini key: pictures cannot be described")
        member = body.get("member")
        if member is not None and not re.fullmatch(r"[\w.:@-]{1,120}", str(member)):
            raise JobError("invalid_input", "member is a hub user id")
        cid = "col_" + secrets.token_hex(12)
        now = _now()
        self.db.run(
            "insert into collection (id, tenant, member, library, library_name, folder, sources, options, status,"
            " created_at, updated_at) values (?, ?, ?, ?, ?, ?, ?, ?, 'listing', ?, ?)",
            (cid, tenant, member, lib_id, str(library.get("name") or "")[:200] or None, folder,
             json.dumps(tabs), json.dumps(opts.__dict__), now, now))
        self.db.audit("collection", tenant, cid, sources=tabs, folder=folder, frames=opts.frames_every_s)
        return self.status(self.db.one("select * from collection where id = ?", (cid,)))

    def get(self, tenant: str, cid: str, member: str | None = None) -> dict | None:
        row = self.db.one("select * from collection where id = ? and tenant = ?", (cid, tenant))
        if row and (row["member"] or None) != (member or None):
            return None
        return row

    def mine(self, tenant: str, member: str | None, limit: int = 20) -> list[dict]:
        rows = self.db.all("select * from collection where tenant = ? and coalesce(member, '') = ?"
                           " order by created_at desc limit ?", (tenant, member or "", limit))
        return [self.status(r) for r in rows]

    def confirm(self, row: dict, max_eur: float | None = None) -> dict:
        if row["status"] == "paused":
            self._set(row["id"], status="running", error=None)
        elif row["status"] == "needs_confirmation":
            opts = json.loads(row["options"])
            opts["confirmed"] = True
            if max_eur is not None:
                opts["max_eur"] = float(max_eur)
            self._set(row["id"], status="running", options=json.dumps(opts), warning=None)
        return self.status(self.db.one("select * from collection where id = ?", (row["id"],)))

    def cancel(self, row: dict) -> dict:
        if row["status"] in ACTIVE:
            now = _now()
            self._set(row["id"], status="cancelled", finished_at=now)
            self.db.run("update collection_item set status = 'cancelled', updated_at = ? where collection_id = ?"
                        " and status = 'queued'", (now, row["id"]))
        return self.status(self.db.one("select * from collection where id = ?", (row["id"],)))

    def status(self, row: dict) -> dict:
        counts = {r["status"]: r["n"] for r in self.db.all(
            "select status, count(*) n from collection_item where collection_id = ? group by status", (row["id"],))}
        links = {r["status"]: r["n"] for r in self.db.all(
            "select status, count(*) n from collection_link where collection_id = ? group by status", (row["id"],))}
        problems = self.db.all("select video_id, title, status, reason from collection_item where collection_id = ?"
                               " and status in ('failed', 'skipped') order by updated_at desc limit 5", (row["id"],))
        opts = json.loads(row["options"])
        out = {
            "import_id": row["id"], "status": row["status"], "folder": row["folder"],
            "sources": json.loads(row["sources"]), "videos": row["total"],
            "done": counts.get("done", 0), "skipped": counts.get("skipped", 0), "failed": counts.get("failed", 0),
            "waiting": counts.get("queued", 0),
            "frames_every_s": opts.get("frames_every_s") or None,
            "links": {"read": links.get("saved", 0), "skipped": links.get("skipped", 0)} if opts.get("links") else None,
            "spent_eur": round(row["spent_eur"], 4),
            "created_at": _iso(row["created_at"]), "finished_at": _iso(row["finished_at"]),
        }
        if opts.get("frames_every_s"):
            out["detail"] = opts.get("detail")
        if row["estimate_eur"] is not None:
            out["estimate_eur"] = round(row["estimate_eur"], 4)
        if row["status"] == "needs_confirmation":
            out["next"] = (f"The picture descriptions may cost up to EUR {row['estimate_eur']:.2f}, more than the "
                           f"EUR {opts.get('max_eur'):.2f} allowed for this import. Ask the person; confirm to "
                           "start, or cancel.")
        if row["status"] == "paused":
            out["next"] = ("Paused: the model provider refused the account (see error); nothing was charged for it. "
                           "Once that is fixed, confirm to go on.")
        if row["warning"]:
            out["warning"] = row["warning"]
        if row["error"]:
            out["error"] = row["error"]
        if problems:
            out["recent_problems"] = problems
        return out

    # -- the work ---------------------------------------------------------------

    def _set(self, cid: str, **fields) -> None:
        fields["updated_at"] = _now()
        cols = ", ".join(f"{k} = ?" for k in fields)
        self.db.run(f"update collection set {cols} where id = ?", (*fields.values(), cid))

    def step(self) -> bool:
        """Does one piece of work. False when there was nothing to do."""
        row = self.db.one("select * from collection where status = 'listing' and updated_at <= ?"
                          " order by created_at limit 1", (_now(),))
        if row:
            self._list(row)
            return True
        self._wake_budget()
        item = self.db.one(
            "select i.* from collection_item i join collection c on c.id = i.collection_id"
            " where c.status = 'running' and i.status = 'queued' and i.next_at <= ?"
            " order by c.updated_at, i.position limit 1", (_now(),))
        if item:
            self._video(self.db.one("select * from collection where id = ?", (item["collection_id"],)), item)
            return True
        for row in self.db.all("select id from collection where status = 'running'"):
            left = self.db.one("select count(*) n from collection_item where collection_id = ? and status = 'queued'",
                               (row["id"],))["n"]
            if not left:
                self._set(row["id"], status="completed", finished_at=_now())
        return False

    def _wake_budget(self) -> None:
        for row in self.db.all("select id, updated_at from collection where status = 'waiting_budget'"):
            if _day(row["updated_at"]) != _day():
                self._set(row["id"], status="running", warning=None)

    def _yt(self):
        route = self.routes.pick("youtube", self.route)
        return route, self.youtube(self.routes.proxy(route))

    def _ask(self, route: str, fn, *args):
        """One YouTube request, paced and counted on its route."""
        with self.routes.request("youtube", route):
            try:
                out = fn(*args)
                self.routes.record("youtube", route, None)
                return out
            except JobError as exc:
                self.routes.record("youtube", route, exc)
                raise

    def _list(self, row: dict) -> None:
        opts = Options.parse(json.loads(row["options"]))
        found: list[dict] = []
        try:
            route, yt = self._yt()
            for tab in json.loads(row["sources"]):
                left = opts.max_videos - len(found)
                if left <= 0:
                    break
                seen = {f["id"] for f in found}
                found += [v for v in self._ask(route, yt.list, tab, left) if v["id"] not in seen]
        except JobError as exc:
            if exc.cls in ("rate_limited", "network") and row["created_at"] > _now() - 3600:
                # Tried again in a minute, for an hour at most.
                self.db.run("update collection set warning = ?, updated_at = ? where id = ?",
                            (f"listing waits: {exc}"[:300], _now() + 60, row["id"]))
                return
            self._set(row["id"], status="failed", error=f"the channel could not be listed: {exc}"[:500],
                      finished_at=_now())
            return
        now = _now()
        if not found:
            self._set(row["id"], status="failed", total=0, error="no videos found at these links", finished_at=now)
            return
        for pos, v in enumerate(found):
            self.db.run("insert or ignore into collection_item (collection_id, video_id, position, status, title,"
                        " duration_s, updated_at) values (?, ?, ?, 'queued', ?, ?, ?)",
                        (row["id"], v["id"], pos, v.get("title"), v.get("duration"), now))
        estimate = sum(frame_cost(v.get("duration"), opts, self.prices) for v in found)
        status = "needs_confirmation" if opts.frames_every_s and estimate > opts.max_eur else "running"
        self._set(row["id"], status=status, total=len(found), estimate_eur=estimate, warning=None)

    def _item(self, row: dict, item: dict, **fields) -> None:
        fields["updated_at"] = _now()
        cols = ", ".join(f"{k} = ?" for k in fields)
        self.db.run(f"update collection_item set {cols} where collection_id = ? and video_id = ?",
                    (*fields.values(), row["id"], item["video_id"]))

    def _video(self, row: dict, item: dict) -> None:
        opts = Options.parse(json.loads(row["options"]))
        vid = item["video_id"]
        try:
            route, yt = self._yt()
            info = self._ask(route, yt.video, vid)
            segments, language, auto = [], None, False
            picked = pick_track(info, opts.language)
            if picked:
                language, track, auto = picked
                segments = parse_captions(self._ask(route, yt.caption, track["url"]), "vtt")
            duration = info.get("duration") or item["duration_s"]
            frames, model = "", None
            if opts.frames_every_s:
                frames, model = self._frames(row, item, vid, duration, opts, bool(segments))
                if frames is None:
                    return  # waits for tomorrow's budget, or the import is paused; the video stays queued
            if not segments and not frames:
                self._item(row, item, status="skipped", title=info.get("title"),
                           reason="no captions (with pictures on, Gemini writes down what is said)")
                return
            links = self._links(row, vid, info.get("description")) if opts.links else []
            record = self._record(info, vid, segments, language, auto, frames, model, opts, links, row)
            self.library.save(row["library"], row["library_name"], [record])
            if (row["warning"] or "").startswith(("YouTube refuses", "listing waits")):
                self._set(row["id"], warning=None)  # it works again: the old warning would mislead
            self._item(row, item, status="done", title=info.get("title"), duration_s=duration,
                       reason=item["reason"] if item["reason"] and item["reason"].startswith("no picture") else None)
        except JobError as exc:
            attempts = item["attempts"] + 1
            if exc.cls == "challenge" and attempts < MAX_ATTEMPTS:
                # YouTube distrusts the route, not this video: try again later.
                self._set(row["id"], warning=f"YouTube refuses this server's route for now: {exc}"[:300])
                self._item(row, item, attempts=attempts, next_at=_now() + 15 * 60, reason=str(exc)[:300])
                return
            if exc.cls in RETRY and attempts < MAX_ATTEMPTS:
                wait = exc.retry_after or 60 * attempts
                self._item(row, item, attempts=attempts, next_at=_now() + wait, reason=str(exc)[:300])
                return
            final = "skipped" if exc.cls in SKIP else "failed"
            self._item(row, item, status=final, attempts=attempts, reason=str(exc)[:300])
            LOG.info("collection %s video %s %s: %s", row["id"], vid, final, exc)
        except Exception as exc:  # noqa: BLE001 - one video never stops the others
            LOG.exception("collection %s video %s", row["id"], vid)
            self._item(row, item, status="failed", attempts=item["attempts"] + 1,
                       reason=f"{type(exc).__name__}: {exc}"[:300])

    def _frames(self, row: dict, item: dict, vid: str, duration, opts: Options, has_transcript: bool):
        reserved = frame_cost(duration, opts, self.prices)
        granted, warning = self.budget.reserve(row["member"], reserved)
        if not granted:
            self._set(row["id"], status="waiting_budget",
                      warning="today's budget for picture descriptions is used up; the import goes on tomorrow (UTC)")
            return None, None
        if warning:
            self._set(row["id"], warning=warning)
        actual = reserved
        text = ""
        try:
            text, tin, tout = self.gemini(self.prices.model, self.gemini_key, vid, duration, opts, has_transcript)
            actual = (tin * self.prices.eur_per_m_in + tout * self.prices.eur_per_m_out) / 1e6
        except JobError as exc:
            # A request refused or never answered is not billed; one that timed out
            # may have been worked on, so its reservation stays spent.
            if exc.cls != "network":
                actual = 0.0
            if exc.cls == "provider":
                self._set(row["id"], status="paused", error=str(exc)[:300])
                return None, None
            if exc.cls != "skipped":
                raise
            # Gemini could not see this video (not public, or refused): the words still count.
            actual = 0.0
            self._item(row, item, reason=f"no picture description: {exc}"[:300])
            item["reason"] = f"no picture description: {exc}"[:300]
        finally:
            self.budget.settle(row["member"], reserved, actual)
            self.db.run("update collection set spent_eur = spent_eur + ? where id = ?", (actual, row["id"]))
        return text, self.prices.model

    def _links(self, row: dict, vid: str, description: str | None) -> list[dict]:
        out = []
        for link in description_links(description):
            seen = self.db.one("select status, reason from collection_link where collection_id = ? and url = ?",
                               (row["id"], link))
            if seen:
                out.append({"url": link, "status": seen["status"], **({"reason": seen["reason"]} if seen["reason"] else {})})
                continue
            if self.db.one("select count(*) n from collection_link where collection_id = ?", (row["id"],))["n"] >= MAX_LINKS:
                break
            status, reason = "skipped", None
            try:
                page = self.page(link)
                # A Google export address is not where a person reads the document.
                key = link if export_url(link) != link else page_key(page.get("final_url") or link)
                if self.db.one("select 1 from collection_link where collection_id = ? and url = ? and status in ('saved', 'kept')",
                               (row["id"], key)):
                    status, reason = "saved", f"the same page as {key}"
                else:
                    self.library.save(row["library"], row["library_name"], [{
                        "url": key, "platform": "web", "kind": "page", "title": page.get("title") or key,
                        "text": page["text"], "folder": row["folder"],
                        "meta": {"source": "video_description", "linked_from": f"https://www.youtube.com/watch?v={vid}",
                                 **({"linked_as": link} if key != link else {})},
                    }])
                    status = "saved"
                    if key != link:
                        self.db.run("insert or ignore into collection_link (collection_id, url, status, reason, video_id)"
                                    " values (?, ?, 'kept', null, ?)", (row["id"], key, vid))
            except JobError as exc:
                if exc.cls == "network":
                    raise
                reason = str(exc)[:200]
            self.db.run("insert or ignore into collection_link (collection_id, url, status, reason, video_id)"
                        " values (?, ?, ?, ?, ?)", (row["id"], link, status, reason, vid))
            out.append({"url": link, "status": status, **({"reason": reason} if reason else {})})
        return out

    def _record(self, info: dict, vid: str, segments: list[dict], language, auto: bool, frames: str, model,
                opts: Options, links: list[dict], row: dict) -> dict:
        transcript = " ".join(s["text"] for s in segments).strip()
        parts = [transcript] if transcript else []
        if info.get("description"):
            parts.append("Description:\n" + info["description"].strip())
        if frames:
            parts.append(f"On screen (one picture every {opts.frames_every_s} s):\n" + frames)
        upload = info.get("upload_date")
        published = f"{upload[:4]}-{upload[4:6]}-{upload[6:8]}" if upload and len(upload) == 8 else None
        source = ("youtube_auto_captions" if auto else "youtube_captions") if segments else "gemini"
        return {
            "url": f"https://www.youtube.com/watch?v={vid}", "platform": "youtube", "kind": "video",
            "external_id": vid, "title": info.get("title"), "author": info.get("channel") or info.get("uploader"),
            "published_at": published, "duration_seconds": info.get("duration"),
            "language": lang_code(language) if language else None,
            "text": "\n\n".join(parts),
            **({"segments": segments} if segments else {}),
            "folder": row["folder"],
            "meta": {"source": source, "import": row["id"],
                     **({"frames_every_s": opts.frames_every_s, "frames_model": model, "detail": opts.detail}
                        if frames else {}),
                     **({"links": links} if links else {})},
        }

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                busy = self.step()
            except Exception:  # noqa: BLE001 - the loop never dies
                LOG.exception("collection step")
                busy = False
            if not busy:
                self._stop.wait(5)

    def start(self) -> threading.Thread:
        t = threading.Thread(target=self.run, name="collections", daemon=True)
        t.start()
        return t

    def stop(self) -> None:
        self._stop.set()
