import { useEffect, useRef, useState } from "react"
import { useNavigate } from "react-router-dom"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import { Badge } from "@/components/ui/badge"

// Status: the state of the house right now, plus the recent activity that
// explains how it got there. Live sessions and presence are present tense;
// activity logs (Nextcloud recent activity is the next one) sit underneath,
// which is why this is "Status" rather than the narrower "Now" it started as.
//
// What does NOT belong here is anything with a selectable time range -- that
// is what the per-service pages are for. The DNS cards, the 24h query chart
// and the recent-query feed that used to live here moved to /dns on
// 2026-12-17: three of the four cards and both panels were DNS, which had made
// this page a smaller copy of that one.
//
// See docs/presence-sessions-design.md: the live media sessions this page is
// built around are the same rows the Deco-reboot and snapraid gates consume,
// so this view doubles as the validator for that model.

interface Stats {
  devices: number
  active_devices: number
  bytes_today: number
}

interface MediaSession {
  source: string
  kind: "human" | "machine"
  identity: string
  person: string | null
  username: string | null
  subject: string | null
  subject_id: string | null
  subject_kind: string | null
  position_sec: number | null
  duration_sec: number | null
  paused: boolean
  started_unix: number
  stale_sec: number
  detail: {
    client?: string
    device?: string
    play_method?: string
    live?: boolean
    icon?: string
    client_version?: string
  } | null
  art_url: string | null
  device_icon_url: string | null
}

function formatClock(sec: number) {
  const h = Math.floor(sec / 3600)
  const m = Math.floor((sec % 3600) / 60)
  const s = Math.floor(sec % 60)
  return h > 0
    ? `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`
    : `${m}:${String(s).padStart(2, "0")}`
}

interface Person {
  id: number
  name: string
  status: "home" | "remote" | "offline"
  on_lan: boolean
  on_tailscale: boolean
  is_guest: boolean
  tailscale_name: string | null
  device_count: number
}

// Mirrors People.tsx so the two pages cannot drift apart visually.
const PRESENCE: Record<Person["status"], { dot: string; badge: string; label: string }> = {
  home:    { dot: "bg-green-500", badge: "bg-green-500/20 text-green-400", label: "🏠 Home" },
  remote:  { dot: "bg-blue-500",  badge: "bg-blue-500/20 text-blue-400",  label: "🌐 Remote" },
  offline: { dot: "bg-zinc-600",  badge: "bg-zinc-600/20 text-zinc-400",  label: "Offline" },
}

function formatBytes(bytes: number) {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  if (bytes < 1024 * 1024 * 1024) return `${(bytes / 1024 / 1024).toFixed(1)} MB`
  return `${(bytes / 1024 / 1024 / 1024).toFixed(2)} GB`
}

function StatCard({
  title, value, sub, onClick,
}: {
  title: string
  value: string | number
  sub?: string
  onClick?: () => void
}) {
  return (
    <Card
      onClick={onClick}
      className={onClick ? "cursor-pointer hover:border-primary/60 transition-colors" : undefined}
    >
      <CardHeader className="pb-1">
        <CardTitle className="text-sm font-medium text-muted-foreground">{title}</CardTitle>
      </CardHeader>
      <CardContent>
        <p className="text-2xl font-bold">{value}</p>
        {sub && <p className="text-xs text-muted-foreground mt-1 truncate">{sub}</p>}
      </CardContent>
    </Card>
  )
}

export default function Overview() {
  const navigate = useNavigate()
  const [stats, setStats] = useState<Stats | null>(null)
  const [people, setPeople] = useState<Person[]>([])
  const [sessions, setSessions] = useState<MediaSession[]>([])
  // Per-session interpolation anchor: the local clock time at which the
  // reported position was true.
  //
  // The naive version -- anchoring to when the payload was fetched -- produced
  // a sawtooth. The UI polls every 3s but the pusher only sends a new position
  // every 15s unless something changes, so two polls out of three return the
  // SAME position; re-anchoring on each of them threw the clock backwards by
  // however far it had just advanced. Hence: re-anchor only when the reported
  // position actually changes, and offset by the payload's own stale_sec so
  // the anchor lands where the measurement really happened.
  const anchors = useRef<Map<string, { pos: number; at: number }>>(new Map())
  // Drives the interpolation repaint. Jellyfin's own dashboard advances its bar
  // locally between updates for the same reason: a bar that only moves when new
  // data lands reads as broken, however often the data lands.
  const [, setTick] = useState(0)

  useEffect(() => {
    const load = async () => {
      const [s, p] = await Promise.all([
        fetch("/api/stats").then((r) => r.json()),
        fetch("/api/people").then((r) => r.json()),
      ])
      setStats(s)
      setPeople(p)
    }
    load()
    const interval = setInterval(load, 15000)
    return () => clearInterval(interval)
  }, [])

  useEffect(() => {
    const loadSessions = async () => {
      const m: MediaSession[] = await fetch("/api/sessions/active").then((r) => r.json())
      const list = Array.isArray(m) ? m : []
      const now = Date.now()
      const next = new Map<string, { pos: number; at: number }>()
      for (const s of list) {
        if (s.position_sec == null) continue
        const prev = anchors.current.get(s.identity)
        // Where the server says playback is *right now*, not where it was when
        // the reading was taken.
        const serverNow = s.position_sec + (s.paused ? 0 : (s.stale_sec ?? 0))
        const localNow = prev ? prev.pos + (now - prev.at) / 1000 : null
        // Tolerate small disagreement rather than snapping to it. stale_sec is
        // whole seconds, so every re-anchor would otherwise nudge the clock by
        // up to a second -- visible as a twitch. Beyond the tolerance it is a
        // seek or a pause, and the correct answer is to resync immediately.
        const drifting = localNow != null && Math.abs(serverNow - localNow) <= 2
        next.set(
          s.identity,
          prev && drifting && !s.paused
            ? prev
            : { pos: s.position_sec, at: now - (s.paused ? 0 : (s.stale_sec ?? 0)) * 1000 },
        )
      }
      anchors.current = next // sessions that ended drop out with it
      setSessions(list)
    }
    loadSessions()
    // 3s: the pusher is on 2s, so this is the remaining latency on a pause or
    // a stop appearing. Motion between polls is interpolated, so this interval
    // only governs state changes, not smoothness. A long-lived SSE stream
    // would remove the polling entirely -- it is one request per tab instead of
    // 1,200/hour -- and is the right answer if this ever needs to be instant.
    const interval = setInterval(loadSessions, 3000)
    return () => clearInterval(interval)
  }, [])

  useEffect(() => {
    const id = setInterval(() => setTick((t) => t + 1), 1000)
    return () => clearInterval(id)
  }, [])

  if (!stats) return <p className="text-muted-foreground">Loading…</p>

  // Present first, and never hide someone who is actually here behind a
  // sort order: home, then remote, then offline, alphabetical within each.
  const order: Record<Person["status"], number> = { home: 0, remote: 1, offline: 2 }
  const sorted = [...people].sort(
    (a, b) => order[a.status] - order[b.status] || a.name.localeCompare(b.name),
  )
  const present = sorted.filter((p) => p.status !== "offline")

  return (
    <div className="space-y-6">
      <div className="flex items-baseline justify-between flex-wrap gap-2">
        <h1 className="text-2xl font-semibold">Status</h1>
        <p className="text-xs text-muted-foreground">
          {present.length === 0
            ? "nobody connected"
            : `${present.length} ${present.length === 1 ? "person" : "people"} connected`}
          {sessions.length > 0 && ` · ${sessions.length} playing`}
        </p>
      </div>

      {/* ── Who's here, and by which path ── */}
      <Card>
        <CardHeader className="pb-2">
          <CardTitle className="text-sm font-medium">Who's connected</CardTitle>
        </CardHeader>
        <CardContent>
          {sorted.length === 0 ? (
            <p className="text-sm text-muted-foreground">No people configured yet.</p>
          ) : (
            <div className="flex flex-wrap gap-2">
              {sorted.map((p) => (
                <button
                  key={p.id}
                  onClick={() => navigate("/people")}
                  className={`flex items-center gap-2 rounded-md border px-3 py-2 text-left transition-colors hover:border-primary/60 ${
                    p.status === "offline" ? "opacity-50" : ""
                  }`}
                >
                  <span className={`h-2 w-2 shrink-0 rounded-full ${PRESENCE[p.status].dot}`} />
                  <span className="text-sm font-medium">{p.name}</span>
                  {p.is_guest && (
                    <Badge className="bg-amber-500/20 text-amber-400 border-0 text-[10px]">guest</Badge>
                  )}
                  <span className="text-xs text-muted-foreground">
                    {/* on_lan and on_tailscale are not exclusive -- someone can
                        be on the LAN with Tailscale up. Say what is true. */}
                    {p.status === "offline"
                      ? "—"
                      : [p.on_lan ? "LAN" : null, p.on_tailscale ? "Tailscale" : null]
                          .filter(Boolean)
                          .join(" + ")}
                  </span>
                </button>
              ))}
            </div>
          )}
        </CardContent>
      </Card>

      {/* ── Playing now ── */}
      <Card>
        <CardHeader className="pb-2">
          <CardTitle className="text-sm font-medium">Playing now</CardTitle>
        </CardHeader>
        <CardContent>
          {sessions.length === 0 ? (
            <p className="text-sm text-muted-foreground">Nothing playing.</p>
          ) : (
            // Laid out after Jellyfin's own dashboard cards: the artwork IS the
            // card, with the client's logo and name overlaid top-left, the
            // title and elapsed time bottom-right, the progress bar sitting on
            // the image's bottom edge, and who is watching in a footer strip.
            <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-3">
              {sessions.map((s) => {
                const live = Boolean(s.detail?.live)
                // Advance the reported position by however long ago this
                // payload arrived, unless paused. Clamped to the duration so a
                // stalled pusher cannot run the bar past the end.
                // Paused means frozen: show the reported position untouched.
                // Otherwise advance from the anchor, which only moves when a
                // genuinely new reading arrives -- so this is monotonic.
                const anchor = anchors.current.get(s.identity)
                const position =
                  s.position_sec == null
                    ? null
                    : s.paused || !anchor
                      ? s.position_sec
                      : Math.min(
                          anchor.pos + Math.max(0, (Date.now() - anchor.at) / 1000),
                          s.duration_sec ?? Infinity,
                        )
                const pct =
                  !live && position != null && s.duration_sec
                    ? Math.min(100, (position / s.duration_sec) * 100)
                    : null
                const who = s.person ?? s.username ?? "unknown"
                return (
                  <div key={s.identity} className="overflow-hidden rounded-lg border bg-card">
                    <div className="relative aspect-video w-full bg-accent">
                      {s.art_url && (
                        <img
                          src={s.art_url}
                          alt=""
                          loading="lazy"
                          className="absolute inset-0 h-full w-full object-cover"
                        />
                      )}

                      {/* Scrims, so overlaid text stays legible over any frame */}
                      <div className="absolute inset-x-0 top-0 h-20 bg-gradient-to-b from-black/80 to-transparent" />
                      <div className="absolute inset-x-0 bottom-0 h-24 bg-gradient-to-t from-black/90 to-transparent" />

                      {/* Device, top-left */}
                      <div className="absolute left-3 top-2.5 flex items-center gap-2">
                        {s.device_icon_url && (
                          <img
                            src={s.device_icon_url}
                            alt=""
                            className="h-7 w-7 shrink-0 object-contain"
                          />
                        )}
                        <div className="min-w-0 leading-tight">
                          <p className="truncate text-sm font-medium text-white">
                            {s.detail?.device ?? "Unknown device"}
                          </p>
                          <p className="truncate text-[11px] text-white/70">
                            {s.detail?.client_version ?? s.detail?.client ?? ""}
                          </p>
                        </div>
                      </div>

                      <div className="absolute right-3 top-2.5 flex gap-1.5">
                        {live && (
                          <Badge className="border-0 bg-red-500/90 text-[10px] text-white">LIVE</Badge>
                        )}
                        {s.paused && (
                          <Badge className="border-0 bg-black/70 text-[10px] text-white">paused</Badge>
                        )}
                        {s.kind === "machine" && (
                          <Badge className="border-0 bg-purple-500/90 text-[10px] text-white">recording</Badge>
                        )}
                      </div>

                      {/* Title and clock, bottom */}
                      <div className="absolute inset-x-0 bottom-0 flex items-end justify-between gap-3 px-3 pb-2">
                        <p className="min-w-0 truncate text-sm font-medium text-white" title={s.subject ?? ""}>
                          {s.subject ?? "(unknown)"}
                        </p>
                        <p className="shrink-0 text-xs tabular-nums text-white/80">
                          {live
                            ? "live"
                            : position != null && s.duration_sec
                              ? `${formatClock(position)} / ${formatClock(s.duration_sec)}`
                              : ""}
                        </p>
                      </div>

                      {/* Progress sits on the image's own bottom edge */}
                      {pct != null && (
                        <div className="absolute inset-x-0 bottom-0 h-[3px] bg-white/25">
                          <div className="h-full bg-amber-400" style={{ width: `${pct}%` }} />
                        </div>
                      )}
                    </div>

                    <div className="px-3 py-2 text-center text-sm">{who}</div>
                  </div>
                )
              })}
            </div>
          )}
        </CardContent>
      </Card>

      <div className="grid grid-cols-2 gap-4">
        <StatCard
          title="Active Devices"
          value={stats.active_devices}
          sub={`${stats.devices} total`}
          onClick={() => navigate("/devices")}
        />
        <StatCard title="Traffic Today" value={formatBytes(stats.bytes_today)} />
      </div>
    </div>
  )
}
