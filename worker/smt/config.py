"""Settings, all from the environment, read once at start.

Every limit has a default, because a job service without a size, duration or
profile limit is one long video or one large account away from a full disk.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

PLATFORMS = ("tiktok", "instagram", "vimeo", "youtube")


def _int(name: str, default: int) -> int:
    return int(os.environ.get(name) or default)


def _float(name: str, default: float) -> float:
    return float(os.environ.get(name) or default)


@dataclass
class Key:
    tenant: str
    admin: bool


@dataclass
class Settings:
    data: Path
    keys: dict[str, Key]
    port: int
    bind: str
    routes: dict[str, str | None]  # route name -> proxy URL (None = direct)
    share_direct: tuple[str, ...]  # further routes that take turns with direct
    direct_off: bool  # this machine's own line is never used: direct jobs go out on share_direct only
    default_route: dict[str, str]  # platform -> route name
    gap_seconds: dict[str, float]  # platform -> minimum gap between its requests on one route
    fetch_workers: int
    asr_workers: int
    max_video_mb: int
    max_duration_s: int
    max_profile_items: int
    min_free_mb: int
    asr_model: str
    asr_device: str
    cookies_dir: Path | None
    instaloader_session: Path | None
    instagram_user: str | None
    info_ttl_s: int = 3600
    # Models a caller may ask for besides asr_model. Each one asked for stays
    # loaded, so the list is the memory budget, not a menu.
    asr_models: tuple = ()
    # Off on a server: only the audio is fetched, and it is deleted as soon as the
    # transcript exists. What stays is the link and the text.
    keep_media: bool = True
    # Video fetches wait while this many files already wait for Whisper.
    asr_backlog: int = 3
    # What an "openai:" model falls back to when OpenAI cannot answer.
    asr_fallback: str = "large-v3-turbo"
    # Downloads (kind "download"): the library worker that holds a file for one
    # hour behind a link, its upload token, and the largest file fetched for it.
    download_url: str | None = None
    download_token: str | None = None
    download_max_mb: int = 2048
    # Whole channels into a library folder (collection.py): the library worker,
    # the operator token it knows (one library per hub user), and what picture
    # descriptions may cost per UTC day - for everybody and per hub user.
    library_url: str | None = None
    library_token: str | None = None
    video_model: str = "gemini-3.5-flash-lite"
    video_eur_per_m_in: float = 0.30
    video_eur_per_m_out: float = 2.50
    video_daily_eur: float = 5.0
    video_member_daily_eur: float = 2.0
    # Jim's ServerView (serverview.py): where the imports' status goes, its push token,
    # and whose imports it shows (`tenant:member,...`).
    serverview_url: str | None = None
    serverview_token: str | None = None
    serverview_members: str = ""
    # <dir>/<tenant_member>/<platform>.txt: a hub user's own logged-in session,
    # used for that user's jobs only (decision SA-D9/SA-D10).
    member_cookies_dir: Path | None = None

    @property
    def db_path(self) -> Path:
        return self.data / "smt.db"

    @property
    def media_dir(self) -> Path:
        return self.data / "media"

    @property
    def tmp_dir(self) -> Path:
        return self.data / "tmp"

    @property
    def models_dir(self) -> Path:
        return self.data / "models"


def parse_keys(raw: str) -> dict[str, Key]:
    """`name:key[:admin]`, comma-separated. The name is the tenant."""
    keys = {}
    for part in (p.strip() for p in raw.split(",")):
        if not part:
            continue
        bits = part.split(":")
        if len(bits) < 2 or not bits[0] or len(bits[1]) < 16:
            raise ValueError("SMT_API_KEYS entries are name:key[:admin], keys at least 16 characters")
        keys[bits[1]] = Key(tenant=bits[0], admin=len(bits) > 2 and bits[2] == "admin")
    return keys


def load() -> Settings:
    keys = parse_keys(os.environ.get("SMT_API_KEYS", ""))
    if not keys:
        raise SystemExit("SMT_API_KEYS is empty: set at least one name:key")
    routes: dict[str, str | None] = {"direct": None}
    if os.environ.get("SMT_WARP_PROXY"):
        routes["warp"] = os.environ["SMT_WARP_PROXY"]
    # More ways out, each a proxy on a machine of its own: "name=url,name=url".
    for item in filter(None, (p.strip() for p in os.environ.get("SMT_EXTRA_ROUTES", "").split(","))):
        name, _, url = item.partition("=")
        if not name or not url or name in routes:
            raise SystemExit(f"SMT_EXTRA_ROUTES: {name or item!r} is not name=proxy-url, or the name is taken")
        routes[name] = url
    # Routes that take turns with direct: a job on direct goes out on whichever
    # of them is free soonest, so two addresses ask the platform side by side.
    share_direct = tuple(r for r in (p.strip() for p in os.environ.get("SMT_SHARE_DIRECT", "").split(",")) if r)
    for route in share_direct:
        if route not in routes:
            raise SystemExit(f"SMT_SHARE_DIRECT names {route!r}, which is not a configured route")
    # The machine's own line is not for platform requests (stardawneg64 is the
    # founder's home network: tests only, never production). Then a job on
    # direct goes out on the routes of SMT_SHARE_DIRECT only, and waits for them.
    direct_off = os.environ.get("SMT_DIRECT_OFF", "").strip().lower() in ("1", "true", "yes")
    if direct_off and not share_direct:
        raise SystemExit("SMT_DIRECT_OFF needs SMT_SHARE_DIRECT: the routes that take direct's jobs")
    fallback = os.environ.get("SMT_DEFAULT_ROUTE", "direct")
    default_route = {p: os.environ.get(f"SMT_ROUTE_{p.upper()}", fallback) for p in PLATFORMS}
    for platform, route in default_route.items():
        if route not in routes:
            raise SystemExit(f"route {route!r} for {platform} is not configured (set SMT_WARP_PROXY for warp)")
    cookies = os.environ.get("SMT_COOKIES_DIR")
    session = os.environ.get("SMT_INSTALOADER_SESSION")
    download_url = (os.environ.get("SMT_DOWNLOAD_URL") or "").strip().rstrip("/") or None
    if download_url and not download_url.startswith(("https://", "http://")):
        raise SystemExit("SMT_DOWNLOAD_URL is the library worker's address, starting with https://")
    return Settings(
        data=Path(os.environ.get("SMT_DATA", "/data")),
        keys=keys,
        port=_int("SMT_PORT", 8765),
        bind=os.environ.get("SMT_BIND", "0.0.0.0"),
        routes=routes,
        share_direct=share_direct,
        direct_off=direct_off,
        default_route=default_route,
        # Not platform limits — nobody publishes those. Starting values that a
        # measured run may lower or raise.
        gap_seconds={
            "tiktok": _float("SMT_GAP_TIKTOK", 2.0),
            "instagram": _float("SMT_GAP_INSTAGRAM", 5.0),
            "vimeo": _float("SMT_GAP_VIMEO", 2.0),
            "youtube": _float("SMT_GAP_YOUTUBE", 2.0),
        },
        fetch_workers=_int("SMT_FETCH_WORKERS", 2),
        asr_workers=_int("SMT_ASR_WORKERS", 1),
        max_video_mb=_int("SMT_MAX_VIDEO_MB", 500),
        max_duration_s=_int("SMT_MAX_DURATION", 1800),
        max_profile_items=_int("SMT_MAX_PROFILE_ITEMS", 1000),
        min_free_mb=_int("SMT_MIN_FREE_MB", 2048),
        asr_model=os.environ.get("SMT_ASR_MODEL", "large-v3-turbo"),
        asr_device=os.environ.get("SMT_ASR_DEVICE", "auto"),
        asr_models=tuple(m.strip() for m in os.environ.get("SMT_ASR_MODELS", "small").split(",") if m.strip()),
        keep_media=os.environ.get("SMT_KEEP_MEDIA", "1") != "0",
        asr_backlog=_int("SMT_ASR_BACKLOG", 3),
        asr_fallback=os.environ.get("SMT_ASR_FALLBACK", "large-v3-turbo"),
        cookies_dir=Path(cookies) if cookies else None,
        instaloader_session=Path(session) if session else None,
        instagram_user=os.environ.get("SMT_INSTAGRAM_USER") or None,
        download_url=download_url,
        download_token=os.environ.get("SMT_DOWNLOAD_TOKEN") or None,
        download_max_mb=_int("SMT_DOWNLOAD_MAX_MB", 2048),
        library_url=(os.environ.get("SMT_LIBRARY_URL") or "").strip().rstrip("/") or None,
        library_token=os.environ.get("SMT_LIBRARY_OPERATOR_TOKEN") or None,
        video_model=os.environ.get("SMT_VIDEO_MODEL") or "gemini-3.5-flash-lite",
        video_eur_per_m_in=_float("SMT_VIDEO_EUR_PER_M_IN", 0.30),
        video_eur_per_m_out=_float("SMT_VIDEO_EUR_PER_M_OUT", 2.50),
        video_daily_eur=_float("SMT_VIDEO_DAILY_EUR", 5.0),
        video_member_daily_eur=_float("SMT_VIDEO_MEMBER_DAILY_EUR", 2.0),
        serverview_url=(os.environ.get("SMT_SERVERVIEW_URL") or "").strip() or None,
        serverview_token=(os.environ.get("SMT_SERVERVIEW_TOKEN") or "").strip() or None,
        serverview_members=os.environ.get("SMT_SERVERVIEW_MEMBERS", ""),
        member_cookies_dir=Path(os.environ["SMT_MEMBER_COOKIES_DIR"]) if os.environ.get("SMT_MEMBER_COOKIES_DIR") else None,
    )
