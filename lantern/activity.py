#!/usr/bin/env python3
"""LANtern activity oracle — read-only idle detection.

Answers two yes/no questions so maintenance jobs (the Deco WiFi reboot, the
SnapRAID sync) only run when nobody is using anything:

    is_internet_idle(conn)  -> is anyone browsing / streaming right now?
    is_homelab_idle(conn)   -> is anyone hitting my self-hosted services?

Both are *pure* and *read-only*: they open the SQLite DB with ``mode=ro`` and
only SELECT, so they can never block or corrupt the live collectors' writes.
Each returns ``(is_idle: bool, evidence: dict)`` — the evidence explains the
verdict in plain terms ("idle: 0.4 MB, 0 active devices over the last 60 min").

Thresholds here are not guesses: they were calibrated on 2026-07-06 against
~924k flow rows / 29 days of netflow_records. The reasoning behind every number
lives in the spec (lantern-idle-automation-spec.md §5) and the vault note
"LANtern activity oracle — calibrating idle-detection from NetFlow". The short
version is embedded as comments below so this file stands on its own.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import time
from datetime import datetime

from lantern.common import MEDIA_SESSION_PAUSED_GRACE_SEC, media_session_ttl

DEFAULT_DB = "/var/lib/lantern/lantern.db"

# --- Network identities -----------------------------------------------------
# Our LAN. NetFlow gives us raw IPs; "is this endpoint one of ours?" is a
# prefix test.
LAN_LIKE = "10.0.50.%"

# Devices excluded from the "is a *person* browsing?" signal. If we counted
# these, the network would never look idle: sweetpea alone runs a persistent
# WireGuard tunnel + nightly multi-GB VPS backup pulls that dwarf any human.
# The line isn't human-vs-machine, it's attended-interaction vs unattended-
# sensor — which is why the TV/Roku/Tablo are NOT here (someone mid-stream
# must block a reboot).
INFRA_IPS = {
    "10.0.50.47",   # sweetpea (homelab server)
    "10.0.50.83",   # qwerty
    "10.0.50.213",  # sauron
    "10.0.50.1",    # router
}
IOT_IPS = {
    "10.0.50.131", "10.0.50.101", "10.0.50.159",  # Google Nest / Home Mini
    "10.0.50.105", "10.0.50.197",                 # Wyze cameras
    "10.0.50.205", "10.0.50.201",                 # Nest Labs
    "10.0.50.207",                                # Flume water meter
}
EXCLUDED_IPS = INFRA_IPS | IOT_IPS

# Homelab-service usage is read from the nginx reverse-proxy access log
# (ingested into http_requests), NOT from NetFlow: every service sits behind
# one nginx on sweetpea, so local + Tailscale + Cloudflare requests all funnel
# through it. NetFlow can't see this — local client<->server traffic is
# east-west switched and never reaches the router. See the vault note
# "LANtern — data-source vantage points".
#
# Background noise to exclude (the machines, not the people) — the nginx
# equivalent of the infra/IoT exclusion in the NetFlow pass:
HOMELAB_BACKGROUND_UA_LIKE = (
    "COOLWSD%",           # Collabra Online keepalive (Nextcloud office)
    "%Crawler%",          # Nextcloud-Server-Crawler etc.
    "Go-http-client%",    # service-to-service polling
    "connect-go%",         # Gitea Actions runner long-polling FetchTask every
                           # ~2s, 24/7 (43k req/day) -- never a person (2026-11-29)
    "python-requests%",
    "Prometheus%",
    "Uptime-Kuma%",       # our own uptime monitor; public-URL probes arrive via
                          # Cloudflare IPs (like real remote users) so IP-exclusion
                          # cannot catch them — must filter by UA
)
HOMELAB_SERVER_SIDE_IPS = {
    "10.0.50.83",   # qwerty — its own COOLWSD/crawler jobs originate here
    "172.18.0.1",   # docker bridge gateway (internal health/proxy hops)
}

# Whole vhosts that are never "someone using a hosted homelab service" no
# matter what hits them -- found 2026-11-29: git.aaronjanovitch.com's Actions
# CI runner (connect-go UA, excluded above) plus bot crawlers hitting it with
# spoofed real-browser UAs (no "Crawler" substring to filter on) together blew
# past the busy threshold nonstop, leaving an approved Deco reboot stuck
# "waiting for idle" for over a week. A public git/CI server has nothing to do
# with whether anyone is watching Jellyfin or syncing Nextcloud right now, so
# exclude the whole host rather than chasing each new bot UA individually.
HOMELAB_EXCLUDED_HOSTS = {
    "git.aaronjanovitch.com",
    # Homepage (home.home) is a DASHBOARD, so nothing arriving here is someone
    # using a hosted service -- it is widgets describing other services. Added
    # as a host rather than yet another path pattern because this is the third
    # time its polling has pinned the homelab to "busy":
    #   2026-09-29  /api/widgets/resources   cpu/disk/memory, ~6s
    #   2026-12-17  /api/services/proxy?group=System&...   same three widgets,
    #               now every ~2s: 5,227 requests in one hour, 99.98% of all
    #               surviving traffic, one browser (10.0.50.189)
    # The path moved and the old exclusion stopped matching, which is the
    # failure mode of enumerating paths one at a time. The host does not move.
    # Someone glancing at Homepage is not a person a reboot would interrupt;
    # genuine use of the services it links to arrives on those services' own
    # hosts and is still counted.
    "home.home",
}

# LANtern's own UI polls these every 5-30s. When the dashboard is left open in a
# LAN browser its client_ip is NOT one of the server-side IPs above, so that
# self-traffic would otherwise read as "the homelab is busy" — a feedback loop.
# It never touches the media array, so it is never real usage. Matched as path
# prefixes because Immich/Nextcloud also live under /api; we drop only LANtern's
# own routes, not theirs. (2026-07-10)
#
# IMPORTANT: every LANtern page that polls its own API needs its prefix added
# here, or leaving that tab open overnight reads as "busy" and blocks idle-gated
# jobs. Missed twice already (2026-09-29): the Security tab (15s poll) alone
# produced 472 req/30min from one open browser tab and was the actual reason a
# manually-approved Deco reboot sat "waiting for idle" for 3 days straight --
# LANtern itself was the busy signal. Add the new prefix here in the SAME
# change that ships a new self-polling page; don't wait to notice it's missing.
HOMELAB_SELF_PATH_LIKE = (
    "/api/devices%", "/api/dns%", "/api/flows%",
    "/api/stats%", "/api/activity%", "/api/health%",
    "/api/security%", "/api/reboot%", "/api/jellyfin%",
    # The presence-session machinery itself (2026-12-17). The pusher on qwerty
    # writes to /api/ingest/, the Now dashboard polls /api/sessions/active, and
    # it renders posters from /api/media/art/ -- all of which arrive here via
    # nginx and would otherwise be counted as somebody using the homelab. A
    # dashboard built to measure presence must not register as presence; this
    # is the same self-polling exclusion as the rest of this tuple, and it was
    # already measurable (39 requests in 30 minutes) before the push interval
    # dropped to seconds.
    "/api/ingest%", "/api/sessions%", "/api/media%",
)

# Other self-hosted apps' own dashboard/widget auto-refresh -- same "a left-open
# browser tab isn't a person using the homelab" reasoning as HOMELAB_SELF_PATH_LIKE,
# just for services LANtern doesn't own. Found 2026-09-29, investigating why an
# approved Deco reboot sat "waiting for idle" for days:
#   - Homepage's (home.home) system-resource widgets: 888 req/30min (296 each
#     for cpu/disk/memory, refreshing every ~6s) -- a monitoring widget checking
#     machine stats, not anyone using a hosted service.
#   - Homepage's Navidrome "now playing" widget: 43,665 requests over the prior
#     30 DAYS straight, one every ~60s with zero gaps (confirmed via min/max
#     timestamp span vs. count) -- exactly the "constant machine-driven poll,
#     never a person" signature. On its own this already exceeds the busy
#     threshold in EVERY 30-min window, so this single widget alone was very
#     likely the dominant reason the homelab has read "busy" nonstop.
HOMELAB_BACKGROUND_PATH_LIKE = (
    "/api/widgets/resources%",
    "/rest/getNowPlaying%",
    # Nextcloud's own web UI polls its notification bell + "user is active"
    # heartbeat every ~30s whenever a tab is open -- found 2026-10-10: one
    # browser (10.0.50.189) left cloud.janovitch.com open had been doing this
    # continuously since 2026-09-19 (4,814 requests over 3 weeks, still live),
    # alone enough to fail every overnight idle check that whole time. Same
    # "a left-open tab isn't a person" shape as the other entries here.
    "%/apps/notifications/api/v2/notifications%",
    "%/apps/user_status/api/v1/heartbeat%",
    # Jellyfin's web client keeps a /socket WebSocket open (session/now-playing
    # sync) for as long as a browser tab is open, independent of whether
    # anything is actually playing -- found 2026-11-29: ~350 req/hr from one
    # idle tab. Real playback is still caught by HOMELAB_STREAMING_PATH_LIKE
    # (the actual /videos|/Audio segment fetches), so dropping this from the
    # real-request count can't hide genuine streaming.
    "%/socket%",
    # Open WebUI / Janoworks (ai.home) is SvelteKit, whose client polls
    # /_app/version.json to notice a new build. One open tab does it on a
    # metronome regardless of whether anyone is typing -- measured 2026-12-17:
    # 11,889 requests over 26.4 days, MEDIAN GAP 60s, longest gap 70 minutes
    # across the whole period. Real use of the workflows arrives as chat
    # completions on other paths, so this cannot hide anyone actually using it.
    "/_app/version.json%",
    # NOT excluded, recorded here so it is not "fixed" later by mistake:
    # /rest/getScanStatus (Navidrome) looks like a poller at a glance -- 934
    # requests in 26 days -- but its shape is the opposite of one: median gap
    # 2s inside a burst, longest gap 46 HOURS. That is a person pressing "scan"
    # and the UI following progress, and it should keep counting as real use.
)

# WebDAV/CalDAV/CardDAV sync + CORS preflight methods: automated metadata
# chatter (Nextcloud calendar/contacts sync fires from every device every few
# minutes, returning 207 so the 4xx filter misses it). Never content transfer,
# never attended use. GET/PUT/POST still count — real file up/downloads, Immich,
# and Jellyfin all use those. (2026-07-10)
HOMELAB_SYNC_METHODS = ("PROPFIND", "REPORT", "OPTIONS", "PROPPATCH")

# Real content transfer = someone is actively streaming AND reading the disk
# array right now — the thing a SnapRAID sync must not collide with.
# NOTE: the bare /Sessions/Playing* heartbeat was REMOVED here on 2026-07-10.
# A paused or abandoned session keeps POSTing it (~every 10s) with zero disk
# I/O, which made quiet nights read as "busy". A genuinely active stream still
# fetches /videos|/Videos|/Audio segments, so it is still caught; a merely
# paused one is now correctly treated as idle. (Confirmed against a real remote
# session — the overnight streamer was a household user watching via Cloudflare.)
HOMELAB_STREAMING_PATH_LIKE = (
    "%/videos/%", "%/Videos/%", "%/Audio/%",
    "%getTranscodeDecision%", "%/stream%",
)

# The other half of the streaming signal: Jellyfin playback rows pushed from
# qwerty (table jellyfin_playback). The path match above only sees what goes
# THROUGH the reverse proxy, so a LAN client pointed straight at Jellyfin's own
# address -- Kodi on the Firestick DirectPlaying from qwerty:8096 -- never
# touches nginx and was invisible here. Found 2026-12-02: a live Kodi stream
# reported streaming=0 while the Deco-reboot gate was weighing a power-cycle,
# i.e. the one signal meant to protect a stream could not see it.
#
# A row covers [ts_unix, ts_unix + play_duration]. The grace extends that end
# because a row's duration is only as fresh as the last push: qwerty's
# jellyfin-lantern-report.timer fires every 15 min, so an in-progress stream's
# stored duration trails reality by up to one interval, plus a little for timer
# jitter and ingest lag. Deliberately BOUNDED -- once the grace lapses a
# finished or abandoned stream stops holding the gate busy, the same reasoning
# that removed the /Sessions/Playing heartbeat from the path list above.
JELLYFIN_PUSH_INTERVAL_SEC = 15 * 60
HOMELAB_JELLYFIN_GRACE_SEC = JELLYFIN_PUSH_INTERVAL_SEC + 5 * 60

# A third signal, and the one that actually protects a stream in progress:
# media_sessions, qwerty's live pollers (docs/presence-sessions-design.md).
# jellyfin_playback closes the "never touches nginx" gap above but only on a
# 15-minute push cycle, which is itself a gap -- found 2026-12-18: an episode
# that started at 18:15 had no jellyfin_playback row yet (next push 18:40)
# when the 18:30 gate tick read streaming=0 and the SnapRAID sync ran mid-
# episode. media_sessions is pushed within seconds of a session opening, so
# it is the one signal with no meaningful blind window.
#
# It also covers what neither nginx nor jellyfin_playback can see at all: a
# DVR recording is ffmpeg writing a local file, no HTTP request and no
# Playback Reporting row either. Both kinds (human playback, machine
# recording) block here -- a SnapRAID sync stops the Jellyfin container,
# which kills an in-progress recording exactly as it interrupts a viewer, so
# there is no "ignore machine work" reading of homelab-busy that is safe.

# --- Calibrated thresholds (2026-07-06) -------------------------------------
MB = 1_000_000  # decimal MB; the ~4x dead-zone makes MB-vs-MiB immaterial

BUCKET_MIN = 30           # size of each measurement window
LOOKBACK_MIN = 60         # total lookback => 2 consecutive windows ("sustained")

# is_internet_idle: overnight idle floor measured 0.2-0.9 MB / 0 active devices;
# lightest real use jumps to 4-65 MB / 1-3 devices. 3 MB sits in the dead-zone.
INTERNET_MB_PER_WINDOW = 3            # human WAN bytes per 30-min window
INTERNET_ACTIVE_DEVICE_MB = 1        # a device moving > this counts as "active"

# is_homelab_idle: after excluding background, a truly quiet 30-min window has
# ~0 real user requests; browsing bursts a couple dozen. Any streaming-signature
# request means someone is watching/listening now. (First-draft; validate.)
HOMELAB_REAL_REQS_PER_WINDOW = 10   # non-streaming request count that means "in use"


def connect_ro(path: str = DEFAULT_DB) -> sqlite3.Connection:
    """Open the DB strictly read-only, so we can never disturb the writers."""
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _window_bounds(now: int) -> tuple[int, int, int]:
    """Return (start_unix, bucket_seconds, n_windows) for the lookback."""
    bucket_sec = BUCKET_MIN * 60
    n_windows = LOOKBACK_MIN // BUCKET_MIN
    start = now - n_windows * bucket_sec
    return start, bucket_sec, n_windows


def is_internet_idle(conn: sqlite3.Connection, now: int | None = None) -> tuple[bool, dict]:
    """True when no *person* is browsing/streaming over the last LOOKBACK_MIN.

    Signal: human client devices (LAN minus infra/IoT), WAN-facing, counting
    BOTH directions. NetFlow bytes are directional — a download lives in flows
    where dst_addr is the LAN device — so we take whichever side is local and
    sum per device per window. We bucket on received_unix (the collector's
    clock); the exporter's own timestamps are skewed ~1h.

    IDLE requires every window in the lookback to be quiet: < 3 MB human WAN
    bytes AND 0 devices that moved > 1 MB. Two windows must both pass, which
    rejects the isolated ~1.8 MB phone-sync blip that fires a couple times a
    night.
    """
    now = int(time.time()) if now is None else now
    start, bucket_sec, n_windows = _window_bounds(now)

    placeholders = ",".join("?" for _ in EXCLUDED_IPS)
    excluded = sorted(EXCLUDED_IPS)
    # lan_ip: the endpoint on our LAN, whichever side of the flow it's on.
    lan_ip = "CASE WHEN src_addr LIKE ? THEN src_addr ELSE dst_addr END"
    sql = f"""
        SELECT
            CAST((received_unix - ?) / ? AS INTEGER) AS win,
            {lan_ip} AS lan_ip,
            SUM(bytes) AS bytes
        FROM netflow_records
        WHERE received_unix >= ? AND received_unix < ?
          AND bytes IS NOT NULL
          -- WAN-facing: exactly one side is on the LAN (XOR of two 0/1 LIKEs)
          AND (src_addr LIKE ?) <> (dst_addr LIKE ?)
          AND ({lan_ip}) NOT IN ({placeholders})
        GROUP BY win, lan_ip
    """
    params = [start, bucket_sec, LAN_LIKE, start, now,
              LAN_LIKE, LAN_LIKE, LAN_LIKE, *excluded]
    rows = conn.execute(sql, params).fetchall()

    # Fold the per-(window, device) rows into per-window summaries.
    windows = [{"bytes": 0, "active_devices": 0, "top_ip": None, "top_bytes": 0}
               for _ in range(n_windows)]
    for row in rows:
        w = row["win"]
        if w < 0 or w >= n_windows:
            continue
        b = int(row["bytes"] or 0)
        win = windows[w]
        win["bytes"] += b
        if b > INTERNET_ACTIVE_DEVICE_MB * MB:
            win["active_devices"] += 1
        if b > win["top_bytes"]:
            win["top_bytes"] = b
            win["top_ip"] = row["lan_ip"]

    idle = all(
        w["bytes"] < INTERNET_MB_PER_WINDOW * MB and w["active_devices"] == 0
        for w in windows
    )
    evidence = _evidence(
        "internet", idle, now, start, bucket_sec, windows,
        thresholds={
            "bytes_per_window_mb": INTERNET_MB_PER_WINDOW,
            "active_device_mb": INTERNET_ACTIVE_DEVICE_MB,
        },
    )
    return idle, evidence


def is_homelab_idle(conn: sqlite3.Connection, now: int | None = None) -> tuple[bool, dict]:
    """True when nobody is using the self-hosted services over the lookback.

    Signal: nginx access log (table http_requests) — the one reverse proxy every
    service sits behind, so it sees local, Tailscale, and Cloudflare access alike.
    We drop background/non-usage chatter — keepalive UAs, server-side source IPs,
    LANtern's own dashboard polling, and any 4xx/5xx (bot probes + broken polls) —
    then a window is BUSY if anyone is streaming (a content-transfer request) or
    the real user-request count crosses the threshold.

    Second signal: jellyfin_playback, for the streams nginx cannot see at all
    (a LAN client talking straight to Jellyfin). Any playback overlapping a
    window makes it BUSY, on the same "content transfer = a person is watching"
    reasoning as the path match. See HOMELAB_JELLYFIN_GRACE_SEC.

    Third signal: media_sessions, qwerty's live session pushers. Closes the
    15-minute blind window jellyfin_playback leaves, and is the only signal
    that sees a DVR recording at all. active is derived here exactly as
    api.routes.sessions does it -- no ended_unix and last_seen_unix within
    media_session_ttl() -- never trusting a stored flag.

    IDLE requires every window in the lookback to be non-busy.
    """
    now = int(time.time()) if now is None else now
    start, bucket_sec, n_windows = _window_bounds(now)

    ua_filter = " AND ".join("user_agent NOT LIKE ?" for _ in HOMELAB_BACKGROUND_UA_LIKE)
    ip_ph = ",".join("?" for _ in HOMELAB_SERVER_SIDE_IPS)
    host_ph = ",".join("?" for _ in HOMELAB_EXCLUDED_HOSTS)
    # LANtern's own self-polling + other apps' dashboard/widget self-polling --
    # same "not a person using anything" reasoning, so one combined exclusion.
    path_exclusions = HOMELAB_SELF_PATH_LIKE + HOMELAB_BACKGROUND_PATH_LIKE
    self_filter = " AND ".join("path NOT LIKE ?" for _ in path_exclusions)
    method_ph = ",".join("?" for _ in HOMELAB_SYNC_METHODS)
    stream_expr = " OR ".join("path LIKE ?" for _ in HOMELAB_STREAMING_PATH_LIKE)
    sql = f"""
        SELECT
            CAST((ts_unix - ?) / ? AS INTEGER) AS win,
            COUNT(*) AS reqs,
            SUM(CASE WHEN {stream_expr} THEN 1 ELSE 0 END) AS streaming
        FROM http_requests
        WHERE ts_unix >= ? AND ts_unix < ?
          -- successful requests only: a 4xx/5xx is a bot probe or a broken
          -- background poll, not a person using a service (2026-07-10).
          AND (status IS NULL OR status < 400)
          AND (user_agent IS NULL OR ({ua_filter}))
          AND (client_ip IS NULL OR client_ip NOT IN ({ip_ph}))
          AND (host IS NULL OR host NOT IN ({host_ph}))
          AND (path IS NULL OR ({self_filter}))
          -- WebDAV/CalDAV sync + CORS preflights: metadata chatter, not usage.
          AND (method IS NULL OR method NOT IN ({method_ph}))
        GROUP BY win
    """
    params = [start, bucket_sec, *HOMELAB_STREAMING_PATH_LIKE, start, now,
              *HOMELAB_BACKGROUND_UA_LIKE, *sorted(HOMELAB_SERVER_SIDE_IPS),
              *sorted(HOMELAB_EXCLUDED_HOSTS), *path_exclusions, *HOMELAB_SYNC_METHODS]
    rows = conn.execute(sql, params).fetchall()

    windows = [{"real_reqs": 0, "streaming": 0, "jellyfin_streams": 0, "media_sessions": 0}
               for _ in range(n_windows)]
    for row in rows:
        w = row["win"]
        if w < 0 or w >= n_windows:
            continue
        windows[w]["real_reqs"] = int(row["reqs"] or 0)
        windows[w]["streaming"] = int(row["streaming"] or 0)

    # Bucketed in Python, not SQL: one row can span several windows (a movie
    # outlives a 30-min bucket), which a GROUP BY on the start timestamp cannot
    # express. Only rows overlapping the lookback are fetched, so this is a
    # handful of rows at most.
    try:
        jf_rows = conn.execute(
            """
            SELECT ts_unix, COALESCE(play_duration, 0) AS dur
            FROM jellyfin_playback
            WHERE ts_unix < ?
              AND ts_unix + COALESCE(play_duration, 0) + ? >= ?
            """,
            (now, HOMELAB_JELLYFIN_GRACE_SEC, start),
        ).fetchall()
    except sqlite3.OperationalError:
        jf_rows = []  # table not provisioned yet
    for row in jf_rows:
        r_start = int(row["ts_unix"])
        r_end = r_start + int(row["dur"]) + HOMELAB_JELLYFIN_GRACE_SEC
        for i, w in enumerate(windows):
            w_start = start + i * bucket_sec
            if r_start < w_start + bucket_sec and r_end > w_start:
                w["jellyfin_streams"] += 1

    # media_sessions: same per-window overlap bucketing as jellyfin_playback
    # above, but the span is derived at read time rather than stored --
    # [started_unix, ended_unix] once a source reports a stop, otherwise
    # [started_unix, last_seen_unix + ttl], the same "active" rule
    # api.routes.sessions applies for the Now dashboard. A row this stale to
    # already be outside every window is skipped by the WHERE clause, so a
    # dead pusher's last row stops counting here exactly when its TTL lapses.
    try:
        ms_rows = conn.execute(
            """
            SELECT source, kind, paused, started_unix, last_seen_unix, ended_unix
            FROM media_sessions
            WHERE started_unix < ?
              AND COALESCE(ended_unix, last_seen_unix + ?) >= ?
            """,
            # The +? bound only has to be no tighter than the loosest real TTL
            # (a paused human session) -- the per-row media_session_ttl() call
            # below does the precise cutoff. This is a prefilter, not the rule.
            (now, MEDIA_SESSION_PAUSED_GRACE_SEC, start),
        ).fetchall()
    except sqlite3.OperationalError:
        ms_rows = []  # table not provisioned yet
    for row in ms_rows:
        ttl = media_session_ttl(row["source"], bool(row["paused"]))
        r_start = int(row["started_unix"])
        r_end = int(row["ended_unix"]) if row["ended_unix"] is not None else int(row["last_seen_unix"]) + ttl
        r_end = min(r_end, now)
        for i, w in enumerate(windows):
            w_start = start + i * bucket_sec
            if r_start < w_start + bucket_sec and r_end > w_start:
                w["media_sessions"] += 1

    def busy(w):
        return (
            w["streaming"] > 0
            or w["jellyfin_streams"] > 0
            or w["media_sessions"] > 0
            or w["real_reqs"] >= HOMELAB_REAL_REQS_PER_WINDOW
        )

    idle = not any(busy(w) for w in windows)
    evidence = _evidence(
        "homelab", idle, now, start, bucket_sec, windows,
        thresholds={
            "real_reqs_per_window": HOMELAB_REAL_REQS_PER_WINDOW,
            "any_streaming_request": "busy",
            "any_jellyfin_playback": "busy",
            "any_media_session": "busy",
        },
    )
    return idle, evidence


def _evidence(signal, idle, now, start, bucket_sec, windows, thresholds) -> dict:
    """Build a human-readable, machine-parseable explanation of the verdict.

    Neutral to the signal's shape: NetFlow windows carry ``bytes``; nginx
    windows carry ``real_reqs``/``streaming``. We render whichever is present.
    """
    detail = []
    for i, w in enumerate(windows):
        item = {"window_start": _ts(start + i * bucket_sec)}
        if "bytes" in w:
            item["mb"] = round(w["bytes"] / MB, 3)
            item.update({k: v for k, v in w.items() if k != "bytes"})
        else:
            item.update(w)
        detail.append(item)

    if windows and "bytes" in windows[0]:
        total = sum(w["bytes"] for w in windows)
        headline, total_key, total_val = f"{round(total / MB, 2)} MB", "total_mb", round(total / MB, 3)
    else:
        total = sum(w.get("real_reqs", 0) for w in windows)
        headline, total_key, total_val = f"{total} real requests", "total_real_reqs", total

    verdict = "idle" if idle else "busy"
    summary = (
        f"{signal} {verdict}: {headline} over "
        f"{len(windows)} x {BUCKET_MIN}-min windows ending {_ts(now)}"
    )
    return {
        "signal": signal,
        "idle": idle,
        "summary": summary,
        "as_of": _ts(now),
        "lookback_min": LOOKBACK_MIN,
        total_key: total_val,
        "thresholds": thresholds,
        "windows": detail,
    }


def _ts(value: int) -> str:
    return datetime.fromtimestamp(int(value)).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=DEFAULT_DB)
    parser.add_argument("signal", choices=["internet", "homelab", "all"],
                        nargs="?", default="all")
    parser.add_argument("--at-unix", type=int, default=None,
                        help="evaluate as if 'now' were this epoch (for testing history)")
    parser.add_argument("--json", action="store_true", help="emit raw evidence as JSON")
    args = parser.parse_args()

    conn = connect_ro(args.db)
    checks = []
    if args.signal in ("internet", "all"):
        checks.append(is_internet_idle(conn, args.at_unix))
    if args.signal in ("homelab", "all"):
        checks.append(is_homelab_idle(conn, args.at_unix))

    if args.json:
        print(json.dumps([ev for _, ev in checks], indent=2))
        return 0

    for _, ev in checks:
        print(ev["summary"])
        for w in ev["windows"]:
            parts = "  ".join(f"{k}={v}" for k, v in w.items() if k != "window_start")
            print(f"    {w['window_start']}  {parts}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
