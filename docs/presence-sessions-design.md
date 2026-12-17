# 2026-12-17 — Presence sessions: one model for the Now dashboard and both gates

Design note, not a retrospective. Written before any code so the contract is
agreed first: this model is consumed in three places across two hosts, and
getting `active` wrong either blocks a router reboot for days or destroys a
recording.

## The gap this closes

LANtern answers "is a person using the homelab" by **counting HTTP requests at
the reverse proxy and subtracting a hand-maintained blocklist of background
pollers**. That has now failed four times, each time the same way — a new poller
appears, the count never drops below the threshold, and everything gated on
idle stops happening:

| found | poller | scale |
|---|---|---|
| 2026-09-29 | Homepage `/api/widgets/resources` cpu/disk/memory | 888 req/30min |
| 2026-09-29 | Homepage Navidrome now-playing widget | 43,665 req over 30 days, no gaps |
| 2026-10-10 | Nextcloud notification bell + user_status heartbeat | 4,814 req over 3 weeks |
| 2026-11-29 | Jellyfin web client `/socket` from an idle tab | ~350 req/hr |
| 2026-12-17 | Open WebUI `/_app/version.json` | 11,889 req over 26d, median gap 60s |
| 2026-12-17 | Homepage system widgets, moved to `/api/services/proxy` | 5,227 req/hr |

The last row is the argument. Those are the **same three widgets** excluded in
2026-09-29; Homepage moved them behind its services proxy and the pattern
stopped matching. The blocklist did not fail because an entry was forgotten. It
failed because **enumerating paths can only ever describe the pollers that
existed when the list was last edited.**

The cost, measured: Deco reboot request #19 was approved 2026-12-12 11:01 UTC
and logged `approved but busy — waiting` **671 times over 111 hours**. The
house was not busy once in 4.6 days.

Downstream, two consumers read the same `/api/activity/idle`:

- `deco-reboot-runner` — waits for `safe_for_deco_reboot`
- `snapraid-sync-gated.sh` on qwerty — waits for `safe_for_snapraid_sync`,
  then stops Jellyfin, Nextcloud and Immich for ~60s

## Why request counting cannot be repaired

Three reasons, each fatal on its own:

1. **A poll is indistinguishable from a use at the request layer.** The only
   signal separating them is *shape over time* — a 60-second median gap with no
   gaps for 26 days — which a per-window count cannot see.
2. **Half the real usage never reaches the proxy.** Jellyfin publishes
   `8096:8096` and clients connect straight to qwerty; one day's log showed 62
   websocket connections from one LAN client and 4 from the TV stick, none of
   which cross nginx.
3. **The most expensive activity generates no requests at all.** A DVR
   recording is ffmpeg writing a local file: no HTTP, no WAN bytes, no playback
   session. It is invisible to every signal the oracle has, and it is the thing
   both gates most need to avoid interrupting.

## The model

One table of **sessions**. A session is a claim that something was in use,
by whom, on what, and when it was last seen.

```
sessions
  id
  source          'jellyfin' | 'recording' | 'navidrome' | ...
  kind            'human' | 'machine'
  identity        source-native key (jellyfin user_id, ffmpeg pid+path, ...)
  person_id       -> people.id, nullable
  subject         what: item name / channel / file
  subject_id      source-native id, for artwork and linking
  started_unix
  last_seen_unix
  ended_unix      nullable; set when the source reports it stopped
  detail          JSON: position, duration, client, device, transcode, ...
```

Three rules that are the whole contract:

- **`active` is derived at read time, never stored.** A session is active when
  `ended_unix IS NULL AND last_seen_unix >= now - ttl(source)`. A stored boolean
  goes stale the moment a writer dies, and a writer dying is exactly when the
  gates must not believe "idle".
- **TTL is per source, not global.** Jellyfin `/Sessions` is polled and
  re-asserts every tick, so a short TTL is right. A recording is a process whose
  absence is only noticed on the next scan, so its TTL must exceed the scan
  interval plus margin. Navidrome's now-playing lags differently again. One
  global TTL would be simultaneously too eager and too lax.
- **Identity is upserted, not appended.** `(source, identity)` is unique while
  open, so a poll updates `last_seen_unix` rather than creating a second row.
  Without this, a 2-second poll manufactures the same false busy signal we are
  trying to remove.

`kind` exists because the two gates ask genuinely different questions, and the
answer is not "human = blocks, machine = ignore":

- **A Deco reboot drops the WAN for ~113 seconds** (measured 2026-08-29). The
  DVR records **IPTV over that WAN**, so a reboot destroys a recording exactly
  like a container stop does.
- **A container stop breaks local work** — recordings, transcodes, in-flight
  uploads — and is invisible to anyone merely browsing.

So **each consumer declares which session kinds block it**, over one shared
table. Neither gate gets to assume.

## Idle, restated

    idle_for(consumer) == no active session whose kind is in consumer.blocking_kinds

Request counting is **demoted to a secondary signal, not deleted**. It stays
useful as corroboration and for the Visitors analytics. It stops being the
thing a maintenance job is gated on. A poller never creates a session, so the
blocklist stops being load-bearing — and the Homepage dashboard host, excluded
out of necessity in 33b1d28, can be reconsidered once this lands.

## Sources, and the rule that keeps them honest

| source | kind | how |
|---|---|---|
| Jellyfin | human | `/Sessions` — what Jellyfin's own dashboard renders: `NowPlayingItem` + `PlayState` position. Read-only, no transcode. |
| DVR recordings | machine | the `/proc` cmdline scan `recording_watchdog.py` already relies on, *because* `/LiveTv/Timers` proved untrustworthy for this |
| Navidrome | human | now-playing |
| Nextcloud / Immich | human | later; identity via `oauth2-proxy`, which is log-based |

Pushed from qwerty to LANtern over HTTP, the same shape as
`jellyfin_lantern_push.py` — the reader lives on the host that owns the
resource.

**Invariant, not a guideline: every poll LANtern makes carries a dedicated
user-agent and is excluded from LANtern's own signal.** A live dashboard
polling every few seconds is otherwise the next `/_app/version.json`. Note
Navidrome's `/rest/getNowPlaying` is *already* in the exclusion list because
Homepage polls it, so LANtern's poll must be distinguishable from Homepage's or
it will filter out its own evidence.

**Artwork is cached by `subject_id` and served from LANtern.** Never proxied per
render. Otherwise every open dashboard tab re-requests posters from the media
server — load on the exact service the zero-impact constraint protects.
`jellyfin_playback` already stores `item_id`, so the key exists; there is no
image handling in the API today.

## Degradation, which differs per consumer

Fail-closed is not one behaviour:

- **Machine-work unknown** (cannot reach the recording probe) → assume work is
  in progress and do not cut. Cheap: the job retries in 30 minutes.
- **Human presence unknown** → assuming "someone is here" is what produced 111
  hours of waiting. Needs a bounded fallback, not an indefinite hold.

The existing ladder already has the right shape for this — `DEADLINE_H` then
`HARD_CAP_H` — and sessions should slot into it rather than replace it.

## Rollout: shadow first

`activity_shadow.py` exists for exactly this and states the principle: *"the
safety rung before automation — we watch a few days of verdicts against reality
and adjust the thresholds before a single maintenance job is wired to them."*

1. Ingest sessions. Gate nothing.
2. Log `idle_for(consumer)` per consumer into `activity_verdicts`, beside the
   current request-count verdict. Compare for several days.
3. Ship the **Now** dashboard, which is a rendering of the same rows — and is
   also the cheapest way to eyeball whether the model matches reality.
4. Only then repoint `safe_for_deco_reboot` and `safe_for_snapraid_sync`.

Step 3 before step 4 on purpose: a dashboard someone looks at every day is a
better validator than a verdict log nobody reads.

## Decided (AJ, 2026-12-17)

**Machine work may defer past `HARD_CAP_H`.** A lost recording costs more than
stale parity, so the recording check outranks the 72-hour cap rather than
yielding to it. This is a change to the existing ladder: today `HARD_CAP_H`
sets `run=true` before any other check, and it must instead remain subject to
the machine-work veto.

> **Consequence that must ship with it:** parity can now go stale
> *indefinitely* and silently, which is the failure shape this whole note is
> about. The gate must therefore **report a long defer** — ntfy, the same bus
> and topic `update_epg.py` now publishes to — past some threshold (a week is
> a reasonable starting point). A veto with no voice is how you discover in
> three months that nothing has synced.

**A paused stream blocks, but on a bounded grace.** Playing always blocks.
Paused keeps blocking for ~45–60 minutes and then stops counting as human
presence. The reason is the whole point of this note: someone pausing on the
Fire TV and switching the TV off leaves a session Jellyfin may keep reporting,
and "paused forever" is `/_app/version.json` in a different costume — a
left-open session standing in for a person who left. Resuming re-asserts it
within one poll, so the cost of being wrong is small and self-correcting.

**An unattributed device still blocks.** If something is using the services it
counts as presence, whether or not we can name the person. `people.is_guest`
exists for the ones we can label; the rest block attributed to nobody. Presence
is about whether an interruption would be noticed, not about identity — the
Now dashboard can show "unknown device" and that is a useful thing to see.

## Three mechanisms, not one adapter per service

Raised while building it: does every service need its own integration? No, and
the answer splits along what each one is actually asked.

| mechanism | covers | cost |
|---|---|---|
| **rich session adapter** | Jellyfin, Navidrome | ~50 lines each, pushed from the host that owns the service |
| **proxy-derived session** | Nextcloud, Immich, audiobookshelf, calibre, linkwarden, anything behind nginx | none — `http_requests` already has host, client_ip and time |
| **machine probe** | DVR recordings | one scan on qwerty |

Only media services need a title, a position and artwork. For everything else
"who is using this right now" is a name, a service and a timestamp — which the
proxy log already carries, once identity is resolved through
`devices.person_id` and the pollers are excluded. A new service behind nginx
then appears automatically, with no integration at all.

That reframes what is being replaced. **The request stream was never the wrong
data source; counting it against a threshold was the wrong question.** A count
cannot separate a poll from a person, but "which person touched which service
in the last N minutes" is answered well by the same rows. So the thing this
note sets out to replace returns as a *source* within it — and it is the same
stream the Visitors analytics will read.

## What implementation changed (2026-12-17)

Shipped: `media_sessions` + `media_art`, `POST /api/ingest/media_sessions`,
`GET /api/sessions/active`, `GET /api/media/art/{source}/{id}`, a loop pusher
on qwerty, and the Status page that renders it.

Four things the design did not anticipate:

- **Artwork travels with the push.** The note assumed LANtern would fetch
  posters; it has no Jellyfin credential and should not acquire one just to
  show an image. qwerty already holds the token, so the bytes ride along on
  first sighting of a title. Device icons likewise — Jellyfin ships 22 client
  logos at `/web/assets/img/devices/` and serves them without auth, so the
  household sees the same icons it knows from movies.home.
- **Prefer a wide backdrop over the poster.** The card *is* the image, so a 2:3
  poster letterboxes. An episode rarely has its own backdrop but its series
  does, via `ParentBackdropItemId` — which is what makes Jellyfin's own cards
  look the way they do.
- **A push is authoritative for its source.** The original "absence does not
  close a session" rule was too cautious. A failed read raises in the pusher
  and never arrives, so absence in a push that *did* arrive is real. Without
  this, any desync strands an open row until TTL — and a paused session's TTL
  is 45 minutes, which is how a closed browser tab left a card up long after
  Jellyfin reported zero sessions.
- **Poll fast, send rarely.** Reading `/Sessions` over loopback is nearly free;
  POSTing is not, since it crosses nginx, writes `http_requests` and upserts a
  6 GB database. Polling every 2s but sending only on change, on a detected
  seek, or as a 15s heartbeat — and never when nothing is playing — is both
  more responsive and ~90% fewer requests than a 5s unconditional loop.

And one the note did warn about and the build still nearly broke: the
dashboard's own endpoints were being counted as homelab activity until
`/api/ingest%`, `/api/sessions%` and `/api/media%` were excluded. The invariant
was written down two hours before it was violated, which is an argument for
checking invariants rather than trusting that writing them down is enough.

## Open questions

- **Identity for non-Jellyfin services.** `http_requests` has no authenticated
  user column — only `client_ip`, `user_agent`, `x_forwarded_for`. Proxy-level
  identity is IP-based today, resolved through `devices.person_id`
  (49 devices, 4 people). Real usernames need `oauth2-proxy`.
