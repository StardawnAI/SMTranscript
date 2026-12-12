"""Tells Jim's ServerView how the YouTube channel imports stand (its Courses tab).

The hub takes one JSON status per job at POST /agent/v1/push/pipeline (job
"smtranscript-imports", its own bearer token). A status goes out when an
import changes - state or progress - and otherwise at most once an hour as a
heartbeat, never more often than once a minute.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import threading
import time
import urllib.request

LOG = logging.getLogger("smt.serverview")

MIN_GAP_S = 60
HEARTBEAT_S = 3600
MAX_IMPORTS = 50


class ServerView:
    def __init__(self, collections, url: str, token: str, members: list[tuple[str, str]], opener=None,
                 clock=time.time):
        self.collections = collections
        self.url = url.rstrip("/") + "/agent/v1/push/pipeline"
        self.token = token
        self.members = members  # (tenant, hub user) whose imports are shown
        self.opener = opener or urllib.request.urlopen
        self.clock = clock
        self.last_sent = 0.0
        self.last_seen: str | None = None
        self._stop = threading.Event()

    def body(self) -> dict:
        imports = []
        for tenant, member in self.members:
            imports += self.collections.mine(tenant, member, MAX_IMPORTS)
        imports.sort(key=lambda i: i.get("created_at") or "", reverse=True)
        return {"kind": "smtranscript-imports",
                "generated_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "imports": imports[:MAX_IMPORTS]}

    def tick(self) -> bool:
        """Sends the status when it changed (at most once a minute) or an hour has passed. True if sent."""
        now = self.clock()
        if now - self.last_sent < MIN_GAP_S:
            return False
        body = self.body()
        seen = json.dumps(body["imports"], sort_keys=True)
        if seen == self.last_seen and now - self.last_sent < HEARTBEAT_S:
            return False
        req = urllib.request.Request(self.url, data=json.dumps(body).encode(), method="POST", headers={
            "authorization": f"Bearer {self.token}", "content-type": "application/json",
            "user-agent": "smtranscript-worker"})
        self.last_sent = now  # a failed send also waits a minute: no hammering a hub that is down
        try:
            with self.opener(req, timeout=20) as resp:
                if resp.status >= 300:
                    raise RuntimeError(f"HTTP {resp.status}")
        except Exception as exc:  # noqa: BLE001 - the status board never stops the worker
            LOG.warning("serverview push failed: %s", exc)
            return False
        self.last_seen = seen
        return True

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:  # noqa: BLE001
                LOG.exception("serverview tick")
            self._stop.wait(15)

    def start(self) -> threading.Thread:
        t = threading.Thread(target=self.run, name="serverview", daemon=True)
        t.start()
        return t

    def stop(self) -> None:
        self._stop.set()


def members_from(text: str) -> list[tuple[str, str]]:
    """`tenant:member,...`, e.g. `awghub:user:abc` -> [("awghub", "user:abc")]."""
    out = []
    for part in filter(None, (p.strip() for p in (text or "").split(","))):
        tenant, _, member = part.partition(":")
        if tenant and member:
            out.append((tenant, member))
    return out
