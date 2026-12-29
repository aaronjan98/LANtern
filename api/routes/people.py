import sqlite3
import time

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from api.db import get_db, get_db_rw

router = APIRouter()

# Seconds of REAL DNS/netflow traffic that count as "on the LAN". A live DHCP
# lease is NOT presence -- that's the bug this replaces (a device that left days
# ago keeps a valid 7-day lease, so last_seen looked "now").
LAN_WINDOW = 900

# A tailnet peer whose *current* endpoint is a LAN address is sitting on the
# house wifi: tailscaled reports e.g. CurAddr 10.0.50.117:41641 for a peer it
# reaches directly, and only ever names an address it is actually sending to.
# This is what makes "home" detectable for a person with no assigned device at
# all, and unlike the MAC and DHCP-hostname routes below it is immune to iOS
# MAC randomization -- the tailnet IP is stable.
LAN_PREFIX = "10.0.50."

# tailscale_peers is only presence while its collector is actually writing.
# The ingest refreshes every row once a minute; past this, the snapshot is a
# frozen moment, not live state, and must not be reported as either presence
# or absence. (2026-10-25 -> 2026-11-21: tailscaled restarted, the ingest
# container kept a bind mount on the unlinked socket inode, and the People page
# served a 27-day-old online/offline state as if it were current.)
PEER_FRESH = 600


class PersonBody(BaseModel):
    name: str
    note: str | None = None


def _ip_active(db, ip, cutoff) -> bool:
    """Did this IP actually do anything (DNS query or any flow) within the window?"""
    if not ip:
        return False
    if db.execute(
        "SELECT 1 FROM dns_queries WHERE client_ip=? AND ts_unix>=? LIMIT 1",
        (ip, cutoff),
    ).fetchone():
        return True
    for col in ("src_addr", "dst_addr"):
        if db.execute(
            f"SELECT 1 FROM netflow_records WHERE {col}=? AND received_unix>=? LIMIT 1",
            (ip, cutoff),
        ).fetchone():
            return True
    return False


def _tailscale_peer(db, ts_ip):
    if not ts_ip:
        return None
    try:
        return db.execute(
            "SELECT online, dns_name, cur_addr, updated_unix FROM tailscale_peers "
            "WHERE ts_ip=?",
            (ts_ip,),
        ).fetchone()
    except sqlite3.OperationalError:
        return None


def _lan_endpoint(cur_addr):
    """The LAN IP a tailnet peer is currently reached at, if it is on our LAN.

    CurAddr is "ip:port" (v4) or "[v6]:port"; only a v4 host inside LAN_PREFIX
    counts, so the bracketed v6 form falls through to None on its own.
    """
    host = (cur_addr or "").rsplit(":", 1)[0]
    return host if host.startswith(LAN_PREFIX) else None


def _presence(db, person, now):
    """(status, on_lan, on_tailscale, ts_name, ts_lan_ip). status = home|remote|offline.

    home = real LAN traffic from one of their devices, or their tailnet device
    being reached at a LAN address; remote = their tailnet device is online but
    not on the LAN; offline = neither. Fully passive.
    """
    cutoff = now - LAN_WINDOW
    # (a) explicitly-assigned devices (by MAC)
    on_lan = any(
        _ip_active(db, d["last_ip"], cutoff)
        for d in db.execute(
            "SELECT last_ip FROM devices WHERE person_id=?", (person["id"],)
        ).fetchall()
    )
    # (b) any device the phone currently reports under this person's stable DHCP
    #     name -- handles MAC randomization (a new randomized MAC is a new device
    #     record, but the phone keeps advertising the same name).
    lan_hostname = person["lan_hostname"] if "lan_hostname" in person.keys() else None
    if not on_lan and lan_hostname:
        on_lan = any(
            _ip_active(db, d["last_ip"], cutoff)
            for d in db.execute(
                "SELECT last_ip FROM devices WHERE hostname=? AND last_ip LIKE '10.0.50.%'",
                (lan_hostname,),
            ).fetchall()
        )
    ts_ip = person["tailscale_ip"] if "tailscale_ip" in person.keys() else None
    tp = _tailscale_peer(db, ts_ip)
    if tp and now - (tp["updated_unix"] or 0) > PEER_FRESH:
        tp = None  # collector stopped writing -- a stale row is not evidence
    on_tailscale = bool(tp["online"]) if tp else False
    ts_name = tp["dns_name"] if tp else None
    # (c) their tailnet device, reached directly at a LAN address, IS on the
    #     wifi -- no device assignment and no stable DHCP name needed. Gated on
    #     online: an offline peer's CurAddr is a leftover from its last session.
    ts_lan_ip = _lan_endpoint(tp["cur_addr"]) if on_tailscale else None
    if ts_lan_ip:
        on_lan = True
    status = "home" if on_lan else ("remote" if on_tailscale else "offline")
    return status, on_lan, on_tailscale, ts_name, ts_lan_ip


@router.get("/people")
def list_people():
    """People with real presence — home (LAN) / remote (Tailscale) / offline.
    Guests are hidden unless currently present."""
    now = int(time.time())
    with get_db() as db:
        people = db.execute(
            "SELECT id, name, note, tailscale_ip, is_guest, lan_hostname FROM people "
            "ORDER BY name COLLATE NOCASE"
        ).fetchall()
        out = []
        for p in people:
            device_count = db.execute(
                "SELECT COUNT(*) c FROM devices WHERE person_id=?", (p["id"],)
            ).fetchone()["c"]
            status, on_lan, on_tailscale, ts_name, ts_lan_ip = _presence(db, p, now)
            present = on_lan or on_tailscale
            if p["is_guest"] and not present:
                continue
            out.append({
                "id": p["id"], "name": p["name"], "note": p["note"],
                "device_count": device_count,
                "status": status, "on_lan": on_lan, "on_tailscale": on_tailscale,
                "online": present, "is_guest": bool(p["is_guest"]),
                "tailscale_name": ts_name, "tailscale_lan_ip": ts_lan_ip,
            })
    return out


@router.get("/people/online")
def people_online():
    """Who — as a person — is present right now (home or remote), for the voice
    assistant's 'who's online' question."""
    now = int(time.time())
    with get_db() as db:
        people = db.execute(
            "SELECT id, name, tailscale_ip, is_guest, lan_hostname FROM people "
            "ORDER BY name COLLATE NOCASE"
        ).fetchall()
        out = []
        for p in people:
            status, on_lan, on_tailscale, _, _ = _presence(db, p, now)
            if on_lan or on_tailscale:
                out.append({"id": p["id"], "name": p["name"], "status": status})
    return out


@router.get("/people/{person_id}")
def get_person(person_id: int):
    now = int(time.time())
    cutoff = now - LAN_WINDOW
    with get_db() as db:
        p = db.execute(
            "SELECT id, name, note, tailscale_ip, is_guest, lan_hostname FROM people WHERE id = ?",
            (person_id,),
        ).fetchone()
        if p is None:
            raise HTTPException(status_code=404, detail="Person not found")
        devs = db.execute(
            """
            SELECT mac, hostname, label, last_ip, vendor, last_seen_unix
            FROM devices WHERE person_id = ?
            ORDER BY last_seen_unix DESC
            """,
            (person_id,),
        ).fetchall()
        status, on_lan, on_tailscale, ts_name, ts_lan_ip = _presence(db, p, now)
        devices = []
        for r in devs:
            dd = dict(r)
            dd["active"] = _ip_active(db, dd["last_ip"], cutoff)  # real traffic, not lease
            devices.append(dd)
    person = {
        "id": p["id"], "name": p["name"], "note": p["note"],
        "status": status, "on_lan": on_lan, "on_tailscale": on_tailscale,
        "tailscale_name": ts_name, "tailscale_lan_ip": ts_lan_ip,
        "is_guest": bool(p["is_guest"]),
    }
    return {"person": person, "devices": devices}


@router.post("/people")
def create_person(body: PersonBody):
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Name is required")
    now = int(time.time())
    with get_db_rw() as db:
        cur = db.execute(
            "INSERT INTO people(name, note, created_unix, updated_unix) VALUES (?, ?, ?, ?)",
            (name, body.note or None, now, now),
        )
        pid = cur.lastrowid
    return {"id": pid, "name": name, "note": body.note or None}


@router.put("/people/{person_id}")
def update_person(person_id: int, body: PersonBody):
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Name is required")
    with get_db_rw() as db:
        if db.execute("SELECT id FROM people WHERE id = ?", (person_id,)).fetchone() is None:
            raise HTTPException(status_code=404, detail="Person not found")
        db.execute(
            "UPDATE people SET name = ?, note = ?, updated_unix = ? WHERE id = ?",
            (name, body.note or None, int(time.time()), person_id),
        )
    return {"id": person_id, "name": name, "note": body.note or None}


@router.delete("/people/{person_id}")
def delete_person(person_id: int):
    """Delete a person; their devices are unassigned, not deleted."""
    with get_db_rw() as db:
        db.execute("UPDATE devices SET person_id = NULL WHERE person_id = ?", (person_id,))
        db.execute("DELETE FROM people WHERE id = ?", (person_id,))
    return {"deleted": person_id}
