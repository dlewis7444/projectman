// projectman.js — ProjectMan status bridge for opencode (event → status file)
//
// Drop into ~/.config/opencode/plugins/ (install.sh does this idempotently).
// It is the opencode half of ProjectMan's *status contract*: it translates
// opencode's lifecycle events into the same per-cwd JSON schema that Claude
// Code's hook.js writes, so the sidebar status dots light up identically for
// either agent.
//
// Schema written (one file per cwd-slug under ~/.ProjectMan/status/):
//   { state: "working"|"waiting"|"done", event, cwd, ts, session }
// (idle/stopped are derived by ProjectMan from process/zellij liveness.)
//
// THIS IS THE V2 PLUGIN API (opencode >= 2.x). opencode 2.1.x hard-requires a
// default export `{ id, setup(ctx) }`; V1-style `export const Name = async
// ({directory, project}) => ({...})` plugins are REJECTED at load ("Plugin
// must export a default definition") and never run — the 2026-10 status-dot
// outage was exactly that: the logic below was fine, the entrypoint never
// loaded. Hooks are registered through the plugin context; the event handler
// became `ctx.event.subscribe()`.
//
// V2 EVENT VOCABULARY (live-captured 2026-10-27, opencode 2.1.3): the 1.x bus
// event names are GONE. A turn is now: session.inbox.enqueued (prompt
// admitted) → session.execution.started → session.step.started /
// session.reasoning.* / session.text.* / session.tool.* → session.step.ended
// → session.execution.succeeded|failed|interrupted. The class sets below
// accept every spelling we've seen; anything unrecognised is ignored (and
// logged once per type, so the next rename surfaces in the server log).
//
// PER-DIRECTORY ATTRIBUTION (2026-10-27): one shared background service hosts
// EVERY project's sessions, and every plugin instance receives the WHOLE bus.
// A handler that stamps its own dot for every event it sees makes all opencode
// projects light up together (the "dots move together" bug). So a write only
// happens when the event is PROVABLY ours:
//   1. the event carries location.directory → it must equal this instance's
//      directory; and/or
//   2. the event carries a sessionID this instance has already mapped to a
//      directory (learned from any event carrying both sessionID and
//      location.directory).
// Foreign or unattributable events are skipped — never stamped blind. The
// typed hooks (tool/permission) carry only a sessionID and resolve the same
// way. Trade-off: the first event of a session must be one carrying both
// sessionID and location (session.inbox.enqueued is) or it is skipped.

const fs = require("fs")
const path = require("path")
const os = require("os")

const STATUS_DIR = path.join(os.homedir(), ".ProjectMan", "status")

// Event classes (multiple spellings per class on purpose — version drift).
//
// STICKY DONE — TWO-LAYER DEFENSE keeping the dot on `done` after a turn ends.
// opencode emits post-idle noise on two distinct timescales, and a flat
// event→state map turned all of it back into `working` (knock-on: closing an
// idle project raised a false "Interrupt Active Work?"). Each layer kills one:
//
//   LAYER 1 — CLASS DEMOTION (any timescale). Session-METADATA events
//   (`session.updated`, `session.renamed`, `session.instructions.updated`,
//   `session.usage.updated`) are not turn activity. opencode titles a NEW
//   session in a background LLM call after its first turn — no fixed time
//   window can cover a minute-scale event, so these are simply NOT working
//   signals at any offset — they fall through to ignored, no write.
//
//   LAYER 2 — TIME WINDOW (ms-scale only). Turn-activity events DO mark real
//   turns, but opencode also dribbles some out as a post-idle bookkeeping
//   tail (e.g. a trailing `message.updated` at +20ms after idle on 1.x).
//   Idle-class events stamp `lastIdleAt`; activity events inside
//   IDLE_STICKY_MS of that stamp are the tail and are ignored. A genuine new
//   turn arrives seconds-to-minutes later, well past the window.
//
// STRONG signals — execution start / prompt admission, a tool hook firing, or
// a permission gate — bypass both layers and clear the stamp.
const IDLE_EVENTS = new Set([
  "session.idle",
  "session.compacted",
  "session.error",
  // V2 execution lifecycle: per-turn end boundaries (a turn that finished,
  // failed, or was interrupted). Idle-class: the agent stopped.
  "session.execution.succeeded",
  "session.execution.failed",
  "session.execution.interrupted",
])
// NOTE the deliberate ABSENCE of session.updated/renamed/usage.updated/
// instructions.updated here: layer-1 class-demoted (async title-gen etc.).
const WEAK_WORKING_EVENTS = new Set([
  // 1.x message-class.
  "message.updated",
  "message.part.updated",
  "message.part.delta",
  // V2 turn activity: steps, streaming chunks, tool lifecycle.
  "session.step.started",
  "session.step.chunk",
  "session.reasoning.started",
  "session.reasoning.delta",
  "session.text.started",
  "session.text.delta",
  "session.tool.input.started",
  "session.tool.input.ended",
  "session.tool.called",
  "session.tool.progress",
  "session.tool.success",
  "session.step.ended",
])
const STRONG_WORKING_EVENTS = new Set([
  // V2 authoritative turn-start boundaries.
  "session.execution.started",
  "session.inbox.enqueued",
  // 1.x turn-start spellings (defensive; not observed on 2.x).
  "message.created",
])
const STRONG_WAITING_EVENTS = new Set([
  "permission.asked",
  "permission.updated",
  // 2.x permission gate opened.
  "permission.created",
])
// A permission gate RESOLVED — turn continues; back to working.
const STRONG_WORKING_PERMISSION_EVENTS = new Set([
  "permission.replied",
  "permission.rejected",
])
const IDLE_STICKY_MS = 2000
// SessionID → directory memory cap (FIFO); fresh sessions arrive far more
// often than this in a day, so the cap only bounds memory.
const SESSION_MAP_CAP = 512

// Same slug rule as Claude's hook.js so a cwd maps to one stable filename.
// KNOWN COLLISION (M-P3.4, deferred): mapping both '.' and '/' to '-' conflates
// `/p/a.b` with `/p/a/b` (same filename → sibling projects clobber each other's
// dot). A collision-safe scheme is a cross-writer contract change (this bridge +
// hook.js + a future grok hook + StatusWatcher must move in lockstep), so it has
// its own design round; until then this MUST stay byte-identical to hook.js's
// rule (the two share the status dir).
function slugFor(cwd) {
  return cwd.replace(/[\/\.]/g, "-").replace(/^-+/, "")
}

export default {
  id: "projectman-status",
  setup(ctx) {
    // The cwd this opencode location runs in. `ctx.location.directory` FIRST:
    // ProjectMan always spawns the agent at the project root, so it IS the
    // project path StatusWatcher maps dots by. A "/" degenerates to an empty
    // slug → a ".json" status file no project could ever map to; fall back to
    // process.cwd() as a last resort (same hard guard in write()/remove()).
    const loc = ctx.location || {}
    const cwd = loc.directory && loc.directory !== "/" ? loc.directory : process.cwd()
    const ownSlug = slugFor(cwd)
    const slugPath = path.join(STATUS_DIR, ownSlug + ".json")
    // A stable per-session id if opencode hands us one (project.id is per-cwd);
    // events also carry sessionID where available (preferred when present).
    const projectSession = (loc.project && loc.project.id) || ""
    // When the last idle-class event landed (epoch ms; 0 = never). Activity
    // events within IDLE_STICKY_MS of this are bookkeeping tail, not a new
    // turn — see the sticky-done comment above the event classes.
    let lastIdleAt = 0
    // sessionID → directory, learned from any event carrying both. The typed
    // hooks (tool/permission) carry only a sessionID and resolve through
    // this map. Per-instance state — every instance builds its own from the
    // same shared bus, so no cross-runtime sharing is needed.
    const sessionDir = new Map()
    // One-shot drift log: the first unrecognised session/message/permission
    // event of each type goes to the server log, so the next opencode rename
    // surfaces here instead of silently dropping dots.
    const loggedUnknown = new Set()

    // Last state successfully written by this instance. OpenCode emits
    // session.text.delta / session.reasoning.delta once per token, and both
    // tabs of one project share this file. Rewriting it on every token makes
    // ProjectMan rescan the status directory on the GTK thread until the
    // window stops answering. The dot only moves when `state` changes.
    let lastWrittenState = null

    function write(state, event, session) {
      // Hard guard: an empty slug means cwd degenerated to "/" or "" — a bare
      // ".json" would be unmappable garbage. Never write it.
      if (!ownSlug) return
      if (state === lastWrittenState) return
      try {
        fs.mkdirSync(STATUS_DIR, { recursive: true })
        fs.writeFileSync(
          slugPath,
          JSON.stringify({
            state,
            event,
            cwd,
            ts: Math.floor(Date.now() / 1000),
            session: session || projectSession,
          })
        )
        lastWrittenState = state
      } catch (_) {
        // Never throw into opencode's event loop. Leave lastWrittenState
        // unset so the next event retries the write.
      }
    }

    function remove() {
      if (!ownSlug) return // same empty-slug guard as write()
      lastWrittenState = null
      try {
        fs.unlinkSync(slugPath)
      } catch (e) {
        if (e && e.code !== "ENOENT") {
          /* swallow — best-effort cleanup */
        }
      }
    }

    // Which directory an event (or hook input) belongs to, or null when it
    // cannot be proven. NEVER guess: an unattributable event is skipped, not
    // stamped onto this instance's dot.
    function directoryOf(sessionID, event) {
      const dir =
        (event && event.location && event.location.directory) || ""
      if (dir) return dir
      if (sessionID && sessionDir.has(sessionID)) return sessionDir.get(sessionID)
      return null
    }

    function learn(sessionID, dir) {
      if (!sessionID || !dir) return
      if (sessionDir.get(sessionID) === dir) return
      if (sessionDir.size >= SESSION_MAP_CAP) {
        // Map preserves insertion order: drop the oldest entry.
        sessionDir.delete(sessionDir.keys().next().value)
      }
      sessionDir.set(sessionID, dir)
    }

    // STRONG working — a tool starting means a turn is genuinely in flight
    // (often before any streaming chunk lands). Bypasses done-stickiness and
    // clears the stamp. Typed hooks carry no location: attribute via the
    // session map, and skip when unknown (never stamp a foreign dot).
    ctx.tool.hook("execute.before", (event) => {
      const session = (event && event.sessionID) || ""
      const dir = directoryOf(session, null)
      if (!dir || slugFor(dir) !== ownSlug) return
      lastIdleAt = 0
      write("working", "tool.execute.before", session)
    })

    // STRONG waiting — the permission gate. The V2 `evaluate` hook runs for
    // BOTH allow and ask decisions (and not for explicit denies), so only an
    // `ask` verdict is a waiting signal; an allow is ordinary turn traffic.
    ctx.permission.hook("evaluate", (event) => {
      if (!event || event.effect !== "ask") return
      const session = event.sessionID || ""
      const dir = directoryOf(session, null)
      if (!dir || slugFor(dir) !== ownSlug) return
      lastIdleAt = 0
      write("waiting", "permission.evaluate.ask", session)
    })

    // The lifecycle bus: the primary signal source. Abort the subscription
    // when the plugin unloads (cleanup returned below).
    const controller = new AbortController()
    void (async () => {
      for await (const raw of ctx.event.subscribe({ signal: controller.signal })) {
        handleEvent(raw)
      }
    })()

    function handleEvent(raw) {
      try {
        // The stream decodes to objects; tolerate a raw JSON string payload.
        const event = typeof raw === "string" ? JSON.parse(raw) : raw
        if (!event || !event.type) return
        const type = event.type
        // Payload location varies (V2: event.data; legacy: event.properties).
        const props = event.data || event.properties || {}
        const session =
          props.sessionID ||
          (props.info && props.info.id) ||
          event.sessionID ||
          ""
        // Attribution FIRST (and learn), before any skip decision.
        const dir = directoryOf(session, event)
        learn(session, dir)
        if (!dir || slugFor(dir) !== ownSlug) return // foreign/unattributable

        if (type === "session.deleted") {
          remove()
          return
        }

        // Idle-class → done, and stamp the sticky window.
        if (IDLE_EVENTS.has(type)) {
          lastIdleAt = Date.now()
          write("done", type, session)
          return
        }
        // Strong working — turn start boundaries. Bypass the sticky window +
        // clear the stamp.
        if (STRONG_WORKING_EVENTS.has(type)) {
          lastIdleAt = 0
          write("working", type, session)
          return
        }
        // A permission gate resolved → turn continues; strong working.
        if (STRONG_WORKING_PERMISSION_EVENTS.has(type)) {
          lastIdleAt = 0
          write("working", type, session)
          return
        }
        // Strong waiting (permission gate via the bus) → bypass + clear stamp.
        if (STRONG_WAITING_EVENTS.has(type)) {
          lastIdleAt = 0
          write("waiting", type, session)
          return
        }
        // Weak working-class → layer-2 time window: ignored inside the
        // post-idle bookkeeping tail, otherwise a genuine turn signal.
        // Metadata events (session.updated/rennamed/usage) are NOT here —
        // they are layer-1 class-demoted and never reach this branch.
        if (WEAK_WORKING_EVENTS.has(type)) {
          if (Date.now() - lastIdleAt < IDLE_STICKY_MS) return
          write("working", type, session)
          return
        }
        // Anything else: unrecognised — ignored, no write, no file touch.
        // Log the type once so genuine drift is visible in the server log.
        if (
          /^(session|message|permission)\./.test(type) &&
          !loggedUnknown.has(type)
        ) {
          loggedUnknown.add(type)
          console.log(`[projectman-status] unmapped event type: ${type}`)
        }
      } catch (_) {
        // Never throw into opencode's event loop.
      }
    }

    return () => controller.abort()
  },
}
