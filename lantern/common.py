#!/usr/bin/env python3
"""Shared LANtern Phase 1 helpers."""

from __future__ import annotations

import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Iterable


DEFAULT_DB = "/var/lib/lantern/lantern.db"
DEFAULT_OUI_PATHS = (
    "/usr/share/nmap/nmap-mac-prefixes",
    "/usr/share/misc/oui.txt",
    "/usr/share/ieee-data/oui.txt",
    "/var/lib/ieee-data/oui.txt",
)

MAC_RE = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$", re.IGNORECASE)


SCHEMA = """
CREATE TABLE IF NOT EXISTS metadata (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_unix INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS devices (
    mac TEXT PRIMARY KEY,
    hostname TEXT,
    vendor TEXT,
    first_seen_unix INTEGER,
    last_seen_unix INTEGER,
    last_ip TEXT,
    lease_expires_unix INTEGER,
    client_id TEXT,
    source TEXT,
    label TEXT,
    updated_unix INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS lease_observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    observed_unix INTEGER NOT NULL,
    mac TEXT NOT NULL,
    ip TEXT NOT NULL,
    hostname TEXT,
    vendor TEXT,
    lease_expires_unix INTEGER,
    client_id TEXT,
    source TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_lease_observations_mac_time
    ON lease_observations(mac, observed_unix);
CREATE INDEX IF NOT EXISTS idx_lease_observations_ip_time
    ON lease_observations(ip, observed_unix);

CREATE TABLE IF NOT EXISTS dns_queries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_unix INTEGER NOT NULL,
    ts TEXT NOT NULL,
    client_ip TEXT NOT NULL,
    qtype TEXT NOT NULL,
    domain TEXT NOT NULL,
    raw TEXT NOT NULL,
    ingested_unix INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_dns_queries_time
    ON dns_queries(ts_unix);
CREATE INDEX IF NOT EXISTS idx_dns_queries_client_time
    ON dns_queries(client_ip, ts_unix);
CREATE INDEX IF NOT EXISTS idx_dns_queries_domain_time
    ON dns_queries(domain, ts_unix);

CREATE TABLE IF NOT EXISTS dns_resolver_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_unix INTEGER NOT NULL,
    ts TEXT NOT NULL,
    action TEXT NOT NULL,
    domain TEXT,
    result TEXT,
    upstream TEXT,
    raw TEXT NOT NULL,
    ingested_unix INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_dns_resolver_events_time
    ON dns_resolver_events(ts_unix);
CREATE INDEX IF NOT EXISTS idx_dns_resolver_events_domain_time
    ON dns_resolver_events(domain, ts_unix);

CREATE TABLE IF NOT EXISTS dhcp_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_unix INTEGER NOT NULL,
    ts TEXT NOT NULL,
    action TEXT NOT NULL,
    iface TEXT,
    ip TEXT,
    mac TEXT,
    hostname TEXT,
    raw TEXT NOT NULL,
    ingested_unix INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_dhcp_events_time
    ON dhcp_events(ts_unix);
CREATE INDEX IF NOT EXISTS idx_dhcp_events_mac_time
    ON dhcp_events(mac, ts_unix);

CREATE TABLE IF NOT EXISTS netflow_templates (
    exporter_ip TEXT NOT NULL,
    source_id INTEGER NOT NULL,
    template_id INTEGER NOT NULL,
    fields_json TEXT NOT NULL,
    updated_unix INTEGER NOT NULL,
    PRIMARY KEY (exporter_ip, source_id, template_id)
);

CREATE TABLE IF NOT EXISTS netflow_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    received_unix INTEGER NOT NULL,
    exporter_ip TEXT NOT NULL,
    source_id INTEGER NOT NULL,
    src_addr TEXT,
    dst_addr TEXT,
    next_hop TEXT,
    input_snmp INTEGER,
    output_snmp INTEGER,
    packets INTEGER,
    bytes INTEGER,
    first_switched_ms INTEGER,
    last_switched_ms INTEGER,
    first_unix INTEGER,
    last_unix INTEGER,
    src_port INTEGER,
    dst_port INTEGER,
    tcp_flags INTEGER,
    protocol INTEGER,
    tos INTEGER,
    src_as INTEGER,
    dst_as INTEGER,
    src_mask INTEGER,
    dst_mask INTEGER,
    direction INTEGER,
    sampler_id INTEGER,
    raw_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_netflow_records_received
    ON netflow_records(received_unix);
CREATE INDEX IF NOT EXISTS idx_netflow_records_src_time
    ON netflow_records(src_addr, received_unix);
CREATE INDEX IF NOT EXISTS idx_netflow_records_dst_time
    ON netflow_records(dst_addr, received_unix);

-- Reverse-proxy access log (LANtern's service-usage vantage point). Every
-- hosted service sits behind one nginx on sweetpea, so this captures local,
-- Tailscale, and Cloudflare access alike -- traffic NetFlow can't see because
-- local client<->server flows are east-west switched. Fed by
-- lantern.nginx_ingest, read by is_homelab_idle in lantern.activity.
CREATE TABLE IF NOT EXISTS http_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_unix INTEGER NOT NULL,
    client_ip TEXT,
    method TEXT,
    path TEXT,
    status INTEGER,
    bytes INTEGER,
    user_agent TEXT,
    referer TEXT,
    x_forwarded_for TEXT,
    host TEXT,              -- vhost ($host), added 2026-10-08; NULL on rows ingested before then
    raw TEXT NOT NULL,
    ingested_unix INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_http_requests_time ON http_requests(ts_unix);
-- idx_http_requests_host_time is created in _migrate(), not here: on an
-- existing deployment this CREATE TABLE is a no-op (IF NOT EXISTS), so an
-- index on `host` here would run before _migrate()'s ALTER adds that column
-- and fail with "no such column: host". _migrate() creates it unconditionally
-- once the column is guaranteed to exist either way.

-- Shadow-mode log of the activity oracle's verdicts (lantern.activity_shadow).
-- Records what the oracle *would* decide, without acting, so thresholds can be
-- validated against real usage before any maintenance job is gated on them.
CREATE TABLE IF NOT EXISTS activity_verdicts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_unix INTEGER NOT NULL,
    signal TEXT NOT NULL,          -- 'internet' | 'homelab'
    idle INTEGER NOT NULL,         -- 1 = idle, 0 = busy
    headline TEXT,                 -- e.g. '0.42 MB' or '3 real requests'
    evidence_json TEXT NOT NULL,   -- full evidence dict from lantern.activity
    ingested_unix INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_activity_verdicts_time
    ON activity_verdicts(ts_unix);
CREATE INDEX IF NOT EXISTS idx_activity_verdicts_signal_time
    ON activity_verdicts(signal, ts_unix);

-- Security vantage point: SSH auth events (from /var/log/auth.log) and fail2ban
-- ban/unban actions (from /var/log/fail2ban.log), fed by lantern.security_ingest.
-- Together they answer "who is trying to get in, who got in, and is fail2ban
-- actually catching the attackers?" `host` scopes to a machine for future
-- multi-host ingest (v1 is sweetpea only).
CREATE TABLE IF NOT EXISTS ssh_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_unix INTEGER NOT NULL,
    event TEXT NOT NULL,           -- accepted | failed | invalid | preauth
    username TEXT,
    src_ip TEXT,
    port INTEGER,
    method TEXT,                   -- publickey | password | ...
    host TEXT,
    raw TEXT NOT NULL,
    ingested_unix INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ssh_events_time ON ssh_events(ts_unix);
CREATE INDEX IF NOT EXISTS idx_ssh_events_srcip_time ON ssh_events(src_ip, ts_unix);
CREATE INDEX IF NOT EXISTS idx_ssh_events_event_time ON ssh_events(event, ts_unix);

CREATE TABLE IF NOT EXISTS fail2ban_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_unix INTEGER NOT NULL,
    jail TEXT NOT NULL,
    action TEXT NOT NULL,          -- Found | Ban | Unban | Increase Ban | Restore Ban
    ip TEXT,
    host TEXT,
    raw TEXT NOT NULL,
    ingested_unix INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_fail2ban_events_time ON fail2ban_events(ts_unix);
CREATE INDEX IF NOT EXISTS idx_fail2ban_events_ip_time ON fail2ban_events(ip, ts_unix);

-- Internet health: one row per scheduled Ookla speedtest (lantern.speedtest_ingest).
-- ok=0 rows record a failed run (e.g. the WAN was down) so gaps are explicit.
CREATE TABLE IF NOT EXISTS speedtest_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_unix INTEGER NOT NULL,
    ok INTEGER NOT NULL,             -- 1 = completed, 0 = failed
    download_bps REAL,               -- bits/second
    upload_bps REAL,                 -- bits/second
    ping_ms REAL,
    jitter_ms REAL,
    packet_loss REAL,                -- percent
    server_name TEXT,
    server_id INTEGER,
    isp TEXT,
    result_url TEXT,
    error TEXT,
    ingested_unix INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_speedtest_results_time ON speedtest_results(ts_unix);

-- WAN reachability probe every ~30s (lantern.wan_ingest). up=0 with
-- gateway_up=1 is the 'connected but no internet' case; outage windows are
-- derived from these rows at query time.
CREATE TABLE IF NOT EXISTS wan_checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_unix INTEGER NOT NULL,
    up INTEGER NOT NULL,             -- 1 = internet reachable, 0 = down
    gateway_up INTEGER,              -- 1/0/NULL LAN gateway reachable
    rtt_ms REAL,                     -- best RTT of successful probes
    targets_ok INTEGER,
    targets_total INTEGER,
    detail TEXT,                     -- json per-target results
    ingested_unix INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_wan_checks_time ON wan_checks(ts_unix);

-- Folded-in uptime-kuma history (lantern.kuma_ingest). Lets service/WAN
-- outages correlate with DNS/flows/device activity. kuma monitor+heartbeat
-- ids are preserved so re-ingest is idempotent.
CREATE TABLE IF NOT EXISTS kuma_monitors (
    id INTEGER PRIMARY KEY,          -- kuma monitor id
    name TEXT,
    type TEXT,
    url TEXT,
    hostname TEXT,
    port INTEGER,
    active INTEGER,
    updated_unix INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS kuma_heartbeats (
    kuma_id INTEGER PRIMARY KEY,     -- kuma heartbeat id (dedupe)
    monitor_id INTEGER NOT NULL,
    status INTEGER NOT NULL,         -- 0 down, 1 up, 2 pending, 3 maintenance
    ts_unix INTEGER,
    ping_ms REAL,
    important INTEGER,               -- 1 = state-change heartbeat
    msg TEXT,
    ingested_unix INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_kuma_hb_monitor_time ON kuma_heartbeats(monitor_id, ts_unix);
CREATE INDEX IF NOT EXISTS idx_kuma_hb_time ON kuma_heartbeats(ts_unix);
CREATE INDEX IF NOT EXISTS idx_kuma_hb_important ON kuma_heartbeats(important, ts_unix);

-- Device->person identity: a person owns many devices (devices.person_id).
-- Shared/infrastructure devices stay unassigned (NULL). Lets LANtern and the
-- voice assistant answer 'who (a person) is online' rather than just 'what'.
CREATE TABLE IF NOT EXISTS people (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    note TEXT,
    created_unix INTEGER NOT NULL,
    updated_unix INTEGER NOT NULL
);

-- Deco WiFi reboot automation: state machine + audit log (lantern.deco_reboot
-- brain, the host runner, and the /api/reboot endpoints). The recurring Deco
-- X60 5 GHz uptime-degradation fault is only cleared by a power-cycle, so this
-- both schedules the mitigation and records every run. Lifecycle:
--   pending -> approved -> ready -> executing -> succeeded | failed
--   (or canceled / superseded).
-- An 'approved' backstop/manual reboot waits until the activity oracle reports
-- safe_for_deco_reboot (internet_idle && homelab_idle); the brain then flips it
-- to 'ready'. The host runner (it owns the Kasa plug; the containers can't) is
-- the only actor that executes -- it records the result plus an external
-- reachability check just before and after, so we can prove the Cloudflare
-- tunnel / hosted services never blipped when only the WiFi AP was cycled.
CREATE TABLE IF NOT EXISTS deco_reboot_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_unix INTEGER NOT NULL,
    trigger TEXT NOT NULL,            -- scheduled_backstop | manual | degradation
    status TEXT NOT NULL,            -- pending|approved|ready|executing|succeeded|failed|canceled|superseded
    requested_by TEXT,               -- who created it (X-Forwarded-User) or 'scheduler'
    approved_by TEXT,                -- who approved, or 'scheduler' for the backstop
    approved_unix INTEGER,
    scheduled_unix INTEGER,          -- suggested/confirmed run time (overnight slot)
    ready_unix INTEGER,              -- when the idle gate opened
    executed_unix INTEGER,           -- when the host runner began the power-cycle
    finished_unix INTEGER,
    result TEXT,                     -- succeeded | failed
    idle_evidence_json TEXT,         -- oracle evidence captured at ready time
    tunnel_before TEXT,              -- external-reachability check just before
    tunnel_after TEXT,               -- ... and just after
    detail TEXT,                     -- runner notes / error / log tail
    updated_unix INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_deco_reboot_events_status
    ON deco_reboot_events(status, created_unix);
CREATE INDEX IF NOT EXISTS idx_deco_reboot_events_created
    ON deco_reboot_events(created_unix);

-- Tailscale peer presence (lantern.tailscale_ingest -- ONE LocalAPI /status read
-- per interval, no per-device pings). Lets the People page show remote (Tailscale)
-- presence alongside on-LAN presence. Keyed by the stable 100.x tailnet IP;
-- `online` is the live tailnet state.
-- Jellyfin watch history (qwerty). NOT fed by a colocated ingest container
-- like everything else here -- Jellyfin's Playback Reporting plugin db lives
-- on qwerty, a different host, and querying SQLite over the network against a
-- live writer isn't safe. A small script on qwerty
-- (qwerty-scripts/jellyfin-lantern-report) reads it locally and pushes new
-- rows to POST /api/ingest/jellyfin_playback on a timer. host distinguishes
-- a future second Jellyfin/service instance; the UNIQUE constraint makes
-- re-pushing an overlapping window (the push script's own idempotency
-- strategy -- no cursor, just resend a trailing window) a no-op.
CREATE TABLE IF NOT EXISTS jellyfin_playback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_unix INTEGER NOT NULL,        -- playback start (Jellyfin's DateCreated)
    user_id TEXT NOT NULL,           -- normalized Jellyfin UserId (lowercase, no dashes)
    username TEXT,                   -- resolved display name at ingest time
    item_id TEXT,
    item_type TEXT,                  -- Movie | Episode | Audio | ...
    item_name TEXT,
    playback_method TEXT,            -- DirectPlay | DirectStream | Transcode (...)
    client_name TEXT,
    device_name TEXT,
    play_duration INTEGER,           -- seconds
    host TEXT NOT NULL,
    ingested_unix INTEGER NOT NULL,
    UNIQUE(host, ts_unix, user_id, item_id)
);
CREATE INDEX IF NOT EXISTS idx_jellyfin_playback_time ON jellyfin_playback(ts_unix);
CREATE INDEX IF NOT EXISTS idx_jellyfin_playback_user_time ON jellyfin_playback(user_id, ts_unix);

-- Live media sessions: who is using what, right now. The model and the
-- reasoning behind it are in docs/presence-sessions-design.md; the short
-- version is that counting HTTP requests at the proxy cannot tell a poll from
-- a person, cannot see clients that reach Jellyfin directly on :8096, and
-- cannot see a DVR recording at all -- which is the activity most expensive to
-- interrupt.
--
-- Three rules this schema exists to enforce:
--   * `active` is NOT stored. It is derived at read time from last_seen_unix
--     against a per-source TTL, because a stored flag goes stale exactly when
--     a writer dies -- which is when the maintenance gates must not believe
--     "idle".
--   * One open row per (host, source, identity), via the partial unique index
--     below. A poll updates last_seen_unix; it does not append. Without this a
--     2-second poll manufactures the same false-busy signal being removed.
--   * kind is 'human' or 'machine' and both can block: a Deco reboot drops the
--     WAN for ~113s and the DVR records IPTV over that WAN, so a reboot
--     destroys a recording exactly as a container stop does. Each consumer
--     declares which kinds block it rather than assuming.
CREATE TABLE IF NOT EXISTS media_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,            -- jellyfin | navidrome | recording | ...
    kind TEXT NOT NULL,              -- human | machine
    identity TEXT NOT NULL,          -- source-native session key (stable while open)
    person_id INTEGER,               -- -> people.id, resolved at ingest when known
    username TEXT,                   -- source-native display name
    subject TEXT,                    -- what: item / channel / file name
    subject_id TEXT,                 -- source-native item id; also the artwork key
    subject_kind TEXT,               -- Movie | Episode | TvChannel | Audio | recording
    position_sec INTEGER,            -- NULL for live TV and recordings: no meaningful position
    duration_sec INTEGER,            -- NULL when unbounded (live)
    paused INTEGER NOT NULL DEFAULT 0,
    started_unix INTEGER NOT NULL,
    last_seen_unix INTEGER NOT NULL,
    ended_unix INTEGER,              -- set only when a source reports a stop
    detail TEXT,                     -- JSON: client, device, play method, ...
    host TEXT NOT NULL,
    updated_unix INTEGER NOT NULL
);
-- "Unique while open" expressed literally. A closed row is history and may
-- repeat; an open one may not.
CREATE UNIQUE INDEX IF NOT EXISTS idx_media_sessions_open
    ON media_sessions(host, source, identity) WHERE ended_unix IS NULL;
CREATE INDEX IF NOT EXISTS idx_media_sessions_last_seen ON media_sessions(last_seen_unix);
CREATE INDEX IF NOT EXISTS idx_media_sessions_started ON media_sessions(started_unix);

-- Artwork, cached once per subject rather than proxied per render. A dashboard
-- that re-requested posters from the media server on every paint would put
-- load on the exact service the zero-impact constraint protects -- and would
-- pollute the activity signal it is meant to measure. The bytes arrive with
-- the push (qwerty holds the Jellyfin token; sweetpea has no business holding
-- one just to fetch a poster), and only for a subject LANtern has not seen.
CREATE TABLE IF NOT EXISTS media_art (
    source TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    content_type TEXT NOT NULL,
    bytes BLOB NOT NULL,
    fetched_unix INTEGER NOT NULL,
    PRIMARY KEY (source, subject_id)
);

CREATE TABLE IF NOT EXISTS tailscale_peers (
    ts_ip TEXT PRIMARY KEY,          -- 100.x tailnet IP (stable device id)
    dns_name TEXT,                   -- MagicDNS short name, e.g. galaxy-zflip-aj (display)
    hostname TEXT,                   -- device self-reported host (phones report 'localhost')
    os TEXT,
    online INTEGER NOT NULL,         -- 1 = tailnet-online right now
    cur_addr TEXT,                   -- current direct endpoint ('' when relaying via DERP)
    relay TEXT,                      -- DERP region when relayed
    last_seen_unix INTEGER,
    updated_unix INTEGER NOT NULL
);

-- Cached IP enrichment (ASN/ISP/org, coarse geo, reverse DNS) for external
-- visitors surfaced on the domain-detail page -- "who's hitting my Nextcloud
-- share links" (2026-10-09). Looked up on demand (api/routes/ip_intel.py),
-- never eagerly for every client row, and cached indefinitely per IP: ASN/org
-- allocation changes rarely enough that re-querying ip-api.com on every page
-- view would just burn its free-tier rate limit (45 req/min) for no benefit.
-- Ceiling on what this can ever tell you: ISP/carrier + city-level geo, never
-- a person -- mobile carrier IPs especially can geolocate to a regional
-- gateway, not the phone's actual location.
CREATE TABLE IF NOT EXISTS ip_intel (
    ip TEXT PRIMARY KEY,
    asn TEXT,
    org TEXT,
    isp TEXT,
    city TEXT,
    region TEXT,
    country TEXT,
    country_code TEXT,
    lat REAL,
    lon REAL,
    timezone TEXT,
    ptr_hostname TEXT,
    is_private INTEGER NOT NULL DEFAULT 0,  -- RFC1918 etc. -- enrichment is meaningless, don't re-query
    error TEXT,                             -- set + cached on a lookup failure, so we don't retry every click
    looked_up_unix INTEGER NOT NULL
);
"""

# Per-source TTL for deriving media_sessions.active at read time (see the
# three rules in the schema comment above). Shared by the read API
# (api.routes.sessions) and the idle oracle (lantern.activity) so the two can
# never drift on what "active" means for the same row.
MEDIA_SESSION_TTL_SEC = {
    "jellyfin": 45,      # pushed every ~2-15s; several misses tolerated
    "navidrome": 45,
    "recording": 600,    # scanned every 5 min, not pushed -- coarse by nature
}
MEDIA_SESSION_DEFAULT_TTL_SEC = 300
# A paused stream is a person who intends to come back, so it keeps blocking
# -- but not forever, or pausing and switching the TV off holds the house
# "busy" indefinitely. Resuming re-asserts within one poll, so being wrong
# here is cheap and self-correcting. Never widens a machine session's TTL:
# 'paused' is meaningless for a recording.
MEDIA_SESSION_PAUSED_GRACE_SEC = 45 * 60


def media_session_ttl(source: str, paused: bool = False) -> int:
    ttl = MEDIA_SESSION_TTL_SEC.get(source, MEDIA_SESSION_DEFAULT_TTL_SEC)
    return max(ttl, MEDIA_SESSION_PAUSED_GRACE_SEC) if paused else ttl


def _migrate(conn):
    existing = {row[1] for row in conn.execute("PRAGMA table_info(devices)")}
    if "label" not in existing:
        conn.execute("ALTER TABLE devices ADD COLUMN label TEXT")
    if "person_id" not in existing:
        conn.execute("ALTER TABLE devices ADD COLUMN person_id INTEGER")
    if "reviewed_unix" not in existing:  # acknowledged in the New-devices inbox (guest/known) -> never pruned
        conn.execute("ALTER TABLE devices ADD COLUMN reviewed_unix INTEGER")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_devices_person ON devices(person_id)"
    )
    reboot_cols = {row[1] for row in conn.execute("PRAGMA table_info(deco_reboot_events)")}
    if reboot_cols and "scheduled_unix" not in reboot_cols:
        conn.execute("ALTER TABLE deco_reboot_events ADD COLUMN scheduled_unix INTEGER")
    http_cols = {row[1] for row in conn.execute("PRAGMA table_info(http_requests)")}
    if http_cols and "host" not in http_cols:
        conn.execute("ALTER TABLE http_requests ADD COLUMN host TEXT")
    if http_cols:  # column now exists either way (fresh CREATE TABLE, or just ALTERed)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_http_requests_host_time ON http_requests(host, ts_unix)")
    people_cols = {row[1] for row in conn.execute("PRAGMA table_info(people)")}
    if people_cols:
        if "tailscale_ip" not in people_cols:  # person -> their tailnet device (100.x)
            conn.execute("ALTER TABLE people ADD COLUMN tailscale_ip TEXT")
        if "is_guest" not in people_cols:  # guests only render when currently present
            conn.execute("ALTER TABLE people ADD COLUMN is_guest INTEGER NOT NULL DEFAULT 0")
        if "lan_hostname" not in people_cols:  # stable DHCP name -> survives MAC rotation
            conn.execute("ALTER TABLE people ADD COLUMN lan_hostname TEXT")


def connect_db(path: str = DEFAULT_DB) -> sqlite3.Connection:
    db_path = Path(path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    _migrate(conn)
    conn.commit()
    _chmod_if_possible(db_path, 0o664)
    return conn


def _chmod_if_possible(path: Path, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def get_metadata(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM metadata WHERE key = ?", (key,)).fetchone()
    return None if row is None else str(row["value"])


def set_metadata(conn: sqlite3.Connection, key: str, value: str) -> None:
    now = int(time.time())
    conn.execute(
        """
        INSERT INTO metadata(key, value, updated_unix)
        VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET
            value = excluded.value,
            updated_unix = excluded.updated_unix
        """,
        (key, value, now),
    )


def normalize_mac(mac: str | None) -> str | None:
    if not mac:
        return None
    cleaned = mac.strip().lower().replace("-", ":")
    if MAC_RE.match(cleaned):
        return cleaned
    hex_only = re.sub(r"[^0-9a-fA-F]", "", mac)
    if len(hex_only) == 12:
        return ":".join(hex_only[i : i + 2] for i in range(0, 12, 2)).lower()
    return None


def clean_value(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    if not value or value == "*":
        return None
    return value


def mac_prefix(mac: str) -> str:
    return mac.replace(":", "").upper()[:6]


def is_local_administered(mac: str) -> bool:
    first_octet = int(mac.split(":", 1)[0], 16)
    return bool(first_octet & 0x02)


def load_oui(paths: Iterable[str] = DEFAULT_OUI_PATHS) -> dict[str, str]:
    vendors: dict[str, str] = {}
    for path in paths:
        if not path or not os.path.exists(path):
            continue
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parsed = _parse_oui_line(line)
                if parsed:
                    prefix, vendor = parsed
                    vendors.setdefault(prefix, vendor)
    return vendors


def _parse_oui_line(line: str) -> tuple[str, str] | None:
    # nmap format: "AABBCC Vendor Name"
    if re.match(r"^[0-9A-Fa-f]{6}\s+", line):
        prefix, vendor = line.split(None, 1)
        return prefix.upper(), vendor.strip()

    # IEEE oui.txt format: "AA-BB-CC   (hex)        Vendor Name"
    match = re.match(r"^([0-9A-Fa-f]{2})-([0-9A-Fa-f]{2})-([0-9A-Fa-f]{2})\s+\(hex\)\s+(.+)$", line)
    if match:
        prefix = "".join(match.group(i) for i in range(1, 4)).upper()
        return prefix, match.group(4).strip()

    return None


def vendor_for_mac(mac: str, oui: dict[str, str]) -> str | None:
    normalized = normalize_mac(mac)
    if normalized is None:
        return None
    if is_local_administered(normalized):
        return "Locally administered"
    return oui.get(mac_prefix(normalized))


def upsert_device(
    conn: sqlite3.Connection,
    *,
    mac: str,
    ip: str | None = None,
    hostname: str | None = None,
    vendor: str | None = None,
    observed_unix: int | None = None,
    lease_expires_unix: int | None = None,
    client_id: str | None = None,
    source: str | None = None,
) -> None:
    mac = normalize_mac(mac) or mac
    observed_unix = observed_unix or int(time.time())
    existing = conn.execute(
        "SELECT * FROM devices WHERE mac = ?",
        (mac,),
    ).fetchone()

    if existing is None:
        conn.execute(
            """
            INSERT INTO devices(
                mac, hostname, vendor, first_seen_unix, last_seen_unix, last_ip,
                lease_expires_unix, client_id, source, updated_unix
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                mac,
                clean_value(hostname),
                clean_value(vendor),
                observed_unix,
                observed_unix,
                clean_value(ip),
                lease_expires_unix,
                clean_value(client_id),
                clean_value(source),
                int(time.time()),
            ),
        )
        return

    first_seen = existing["first_seen_unix"]
    if first_seen is None or observed_unix < first_seen:
        first_seen = observed_unix

    last_seen = existing["last_seen_unix"]
    if last_seen is None or observed_unix > last_seen:
        last_seen = observed_unix

    conn.execute(
        """
        UPDATE devices SET
            hostname = COALESCE(?, hostname),
            vendor = COALESCE(?, vendor),
            first_seen_unix = ?,
            last_seen_unix = ?,
            last_ip = COALESCE(?, last_ip),
            lease_expires_unix = COALESCE(?, lease_expires_unix),
            client_id = COALESCE(?, client_id),
            source = COALESCE(?, source),
            updated_unix = ?
        WHERE mac = ?
        """,
        (
            clean_value(hostname),
            clean_value(vendor),
            first_seen,
            last_seen,
            clean_value(ip),
            lease_expires_unix,
            clean_value(client_id),
            clean_value(source),
            int(time.time()),
            mac,
        ),
    )
