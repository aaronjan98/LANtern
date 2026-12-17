"""Live media sessions: ingest from the hosts that own the services, read back
whatever is in use right now.

Model and reasoning: docs/presence-sessions-design.md. The two rules that
matter when reading this file:

  * ACTIVE IS DERIVED, never stored. A session is active when it has no
    ended_unix and its last_seen_unix is within that source's TTL. A stored
    boolean would go stale precisely when a pusher dies, which is when the
    maintenance gates must not conclude "idle".
  * ONE OPEN ROW per (host, source, identity). The upsert below leans on the
    partial unique index in lantern.common; a poll refreshes last_seen_unix
    rather than appending, or a 2-second poll would recreate the false-busy
    signal this whole model exists to remove.

Ingest sits behind the same shared-secret header as the playback ingest, for
the same reason: the pushers run on qwerty, which has no browser to sign into
oauth2-proxy with, and sweetpea's vhost carves out /api/ingest/ for exactly
this path.
"""

import base64
import json
import os
import time

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel

from api.db import get_db, get_db_rw

router = APIRouter()

INGEST_TOKEN_ENV = "LANTERN_INGEST_TOKEN"

# How long a session stays active after its last sighting, per source. Not one
# global value: a polled source re-asserts every tick and can be held to a
# short TTL, while a source discovered by scanning is only noticed as absent on
# the next scan and needs the scan interval plus margin. Too short drops a live
# session mid-show; too long is the "left-open tab" failure in a new costume.
SOURCE_TTL_SEC = {
    "jellyfin": 45,      # pushed every 5s; nine consecutive misses tolerated
    "navidrome": 45,
    "recording": 600,    # scanned, not pushed -- coarse by nature
}
DEFAULT_TTL_SEC = 300

# A paused stream is a person who intends to come back, so it keeps blocking --
# but not forever, or someone pausing and switching the TV off holds the house
# "busy" indefinitely. Resuming re-asserts within one poll, so being wrong here
# is cheap and self-correcting.
PAUSED_GRACE_SEC = 45 * 60

MAX_ART_BYTES = 2 * 1024 * 1024


class SessionIn(BaseModel):
    source: str
    kind: str = "human"
    identity: str
    username: str | None = None
    subject: str | None = None
    subject_id: str | None = None
    subject_kind: str | None = None
    position_sec: int | None = None
    duration_sec: int | None = None
    paused: bool = False
    started_unix: int | None = None
    detail: dict | None = None
    # Sent only when the pusher believes this subject's artwork is new; the
    # bytes come from the host that owns the service, so LANtern never needs a
    # credential for the media server just to show a poster.
    art_b64: str | None = None
    art_content_type: str | None = None
    # The client's logo, as shipped by Jellyfin's own web client. Keyed by icon
    # name rather than by session, so a dozen Firefox sessions share one row
    # and it is uploaded once ever.
    device_icon: str | None = None
    device_icon_b64: str | None = None
    device_icon_content_type: str | None = None


class SessionIngestBody(BaseModel):
    host: str
    sessions: list[SessionIn]
    # Identities the pusher saw end since its last run.
    ended: list[str] = []
    # Sources this push describes COMPLETELY, so anything open under
    # (host, source) and absent from `sessions` has ended.
    #
    # Safe precisely because a push only happens after a successful, complete
    # read of the source: a failed read raises in the pusher and never arrives
    # here, so it cannot be mistaken for "everyone stopped". Without this, any
    # desync strands an open row until its TTL -- and a PAUSED session's TTL is
    # 45 minutes. Found 2026-12-17: a browser tab closed while the pusher was
    # restarting, its in-memory "what was playing" set came back empty, and the
    # card sat there paused long after Jellyfin reported zero sessions.
    authoritative: list[str] = []


def _check_ingest_auth(request: Request) -> None:
    expected = os.environ.get(INGEST_TOKEN_ENV)
    if not expected or request.headers.get("x-lantern-ingest-key") != expected:
        raise HTTPException(401, "Missing or invalid ingest key")


def _ttl_for(source: str) -> int:
    return SOURCE_TTL_SEC.get(source, DEFAULT_TTL_SEC)


@router.post("/ingest/media_sessions")
def ingest_media_sessions(body: SessionIngestBody, request: Request):
    _check_ingest_auth(request)
    now = int(time.time())
    opened = refreshed = closed = art_stored = 0

    with get_db_rw() as conn:
        for s in body.sessions:
            if s.kind not in ("human", "machine"):
                raise HTTPException(422, f"kind must be human or machine, got {s.kind!r}")
            detail = json.dumps(s.detail) if s.detail else None
            existing = conn.execute(
                """SELECT id FROM media_sessions
                   WHERE host=? AND source=? AND identity=? AND ended_unix IS NULL""",
                (body.host, s.source, s.identity),
            ).fetchone()
            if existing:
                conn.execute(
                    """UPDATE media_sessions
                       SET last_seen_unix=?, subject=?, subject_id=?, subject_kind=?,
                           position_sec=?, duration_sec=?, paused=?, username=?,
                           detail=?, updated_unix=?
                       WHERE id=?""",
                    (now, s.subject, s.subject_id, s.subject_kind, s.position_sec,
                     s.duration_sec, 1 if s.paused else 0, s.username, detail, now,
                     existing["id"]),
                )
                refreshed += 1
            else:
                # person_id is resolved by name against people, best-effort:
                # Jellyfin usernames and household names line up today, and an
                # unmatched session still counts as presence attributed to
                # nobody rather than being dropped.
                person = conn.execute(
                    "SELECT id FROM people WHERE lower(name)=lower(?)", (s.username or "",),
                ).fetchone() if s.username else None
                conn.execute(
                    """INSERT INTO media_sessions
                       (source, kind, identity, person_id, username, subject, subject_id,
                        subject_kind, position_sec, duration_sec, paused, started_unix,
                        last_seen_unix, ended_unix, detail, host, updated_unix)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,?,?,?)""",
                    (s.source, s.kind, s.identity, person["id"] if person else None,
                     s.username, s.subject, s.subject_id, s.subject_kind, s.position_sec,
                     s.duration_sec, 1 if s.paused else 0, s.started_unix or now, now,
                     detail, body.host, now),
                )
                opened += 1

            for src, key, b64, ctype, fallback in (
                (s.source, s.subject_id, s.art_b64, s.art_content_type, "image/jpeg"),
                ("device", s.device_icon, s.device_icon_b64, s.device_icon_content_type, "image/svg+xml"),
            ):
                if not (b64 and key):
                    continue
                try:
                    raw = base64.b64decode(b64, validate=True)
                except Exception:
                    continue
                if raw and len(raw) <= MAX_ART_BYTES:
                    cur = conn.execute(
                        "INSERT OR IGNORE INTO media_art (source, subject_id, content_type, bytes, fetched_unix) VALUES (?,?,?,?,?)",
                        (src, key, ctype or fallback, raw, now),
                    )
                    art_stored += cur.rowcount or 0

        for source in body.authoritative:
            present = [s.identity for s in body.sessions if s.source == source]
            placeholders = ",".join("?" for _ in present)
            sql = ("UPDATE media_sessions SET ended_unix=?, updated_unix=? "
                   "WHERE host=? AND source=? AND ended_unix IS NULL")
            params: list = [now, now, body.host, source]
            if present:
                sql += f" AND identity NOT IN ({placeholders})"
                params.extend(present)
            closed += conn.execute(sql, params).rowcount or 0

        for identity in body.ended:
            cur = conn.execute(
                """UPDATE media_sessions SET ended_unix=?, updated_unix=?
                   WHERE host=? AND identity=? AND ended_unix IS NULL""",
                (now, now, body.host, identity),
            )
            closed += cur.rowcount or 0

    return {"opened": opened, "refreshed": refreshed, "closed": closed,
            "art_stored": art_stored}


@router.get("/sessions/active")
def sessions_active(include_machine: bool = Query(default=True)):
    """Everything in use right now, newest first.

    Active is computed here rather than filtered in SQL on a stored flag, so a
    pusher that died five minutes ago stops counting without anyone having to
    write a row to say so.
    """
    now = int(time.time())
    with get_db() as conn:
        rows = conn.execute(
            """SELECT m.*, p.name AS person_name
               FROM media_sessions m
               LEFT JOIN people p ON p.id = m.person_id
               WHERE m.ended_unix IS NULL
               ORDER BY m.started_unix DESC"""
        ).fetchall()

    out = []
    for r in rows:
        age = now - r["last_seen_unix"]
        ttl = _ttl_for(r["source"])
        if r["paused"]:
            ttl = max(ttl, PAUSED_GRACE_SEC)
        if age > ttl:
            continue
        if not include_machine and r["kind"] != "human":
            continue
        detail = json.loads(r["detail"]) if r["detail"] else {}
        out.append({
            "source": r["source"],
            "kind": r["kind"],
            "identity": r["identity"],
            "person": r["person_name"],
            "username": r["username"],
            "subject": r["subject"],
            "subject_id": r["subject_id"],
            "subject_kind": r["subject_kind"],
            "position_sec": r["position_sec"],
            "duration_sec": r["duration_sec"],
            "paused": bool(r["paused"]),
            "started_unix": r["started_unix"],
            "last_seen_unix": r["last_seen_unix"],
            "stale_sec": age,
            "detail": detail or None,
            "art_url": (f"/api/media/art/{r['source']}/{r['subject_id']}"
                        if r["subject_id"] else None),
            "device_icon_url": (f"/api/media/art/device/{detail['icon']}"
                                if detail.get("icon") else None),
        })
    return out


@router.get("/media/art/{source}/{subject_id}")
def media_art(source: str, subject_id: str):
    """Serve cached artwork. Never reaches out to the media server: if the
    bytes are not here, the pusher has not sent them yet and a placeholder is
    the right answer."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT content_type, bytes FROM media_art WHERE source=? AND subject_id=?",
            (source, subject_id),
        ).fetchone()
    if not row:
        raise HTTPException(404, "no artwork cached for this subject")
    return Response(
        content=row["bytes"],
        media_type=row["content_type"],
        # Immutable per subject: artwork is keyed by the item's own id, so a
        # long cache is safe and keeps the dashboard off this endpoint.
        headers={"Cache-Control": "public, max-age=86400"},
    )
