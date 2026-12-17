// Proves the status bridge does not rewrite the status file on per-token
// events once the dot state is already correct. Run from the repo root:
//
//   node bridges/opencode/write-throttle-selftest.mjs
//
// Exit 0 when every check passes.

import fs from "fs"
import os from "os"
import path from "path"
import vm from "node:vm"
import { createRequire } from "node:module"

const sandbox = fs.mkdtempSync(path.join(os.tmpdir(), "pm-oc-throttle-"))
process.env.HOME = sandbox
os.homedir = () => sandbox

const cwd = "/tmp/pm-throttle-proj"
const statusDir = path.join(sandbox, ".ProjectMan", "status")
const slug = cwd.replace(/[\/\.]/g, "-").replace(/^-+/, "")
const statusPath = path.join(statusDir, slug + ".json")

let failed = 0
function check(name, cond) {
  if (cond) {
    console.log(`  PASS  ${name}`)
  } else {
    failed++
    console.log(`  FAIL  ${name}`)
  }
}

function readRaw() {
  return fs.existsSync(statusPath) ? fs.readFileSync(statusPath, "utf8") : null
}

function readState() {
  const raw = readRaw()
  return raw ? JSON.parse(raw) : null
}

function createBus() {
  const pending = []
  let waiter = null
  return {
    push(event) {
      if (waiter) {
        const resolve = waiter
        waiter = null
        resolve({ value: event, done: false })
      } else {
        pending.push(event)
      }
    },
    subscribe({ signal }) {
      const iterator = {
        next() {
          if (signal.aborted) return Promise.resolve({ done: true })
          if (pending.length) {
            return Promise.resolve({ value: pending.shift(), done: false })
          }
          return new Promise((resolve) => {
            waiter = resolve
          })
        },
        [Symbol.asyncIterator]() {
          return this
        },
      }
      signal.addEventListener("abort", () => {
        if (waiter) {
          const resolve = waiter
          waiter = null
          resolve({ done: true })
        }
      })
      return iterator
    },
  }
}

const bus = createBus()
let toolBefore = null
// projectman.js is the hybrid opencode loads: require() plus `export default`.
// Node will not import that as ESM (`require` is undefined). Strip the one
// export and run it as CommonJS, which is also how the bridge's own loader
// treats the file.
function loadPlugin() {
  const pluginPath = path.join(
    path.dirname(new URL(import.meta.url).pathname), "projectman.js")
  let src = fs.readFileSync(pluginPath, "utf8")
  if (!/^export default /m.test(src)) {
    throw new Error("projectman.js no longer has a single export default")
  }
  src = src.replace(/^export default /m, "module.exports = ")
  const moduleObj = { exports: {} }
  const context = vm.createContext({
    require: createRequire(pluginPath),
    module: moduleObj,
    exports: moduleObj.exports,
    __dirname: path.dirname(pluginPath),
    __filename: pluginPath,
    process,
    console,
    AbortController,
  })
  vm.runInContext(src, context, { filename: pluginPath })
  return moduleObj.exports
}
const plugin = loadPlugin()

const cleanup = plugin.setup({
  location: { directory: cwd, project: { id: "proj-1" } },
  tool: {
    hook(name, fn) {
      if (name === "execute.before") toolBefore = fn
    },
  },
  permission: { hook() {} },
  event: bus,
})

function event(type, sessionID) {
  return {
    type,
    location: { directory: cwd },
    data: { sessionID },
  }
}

async function settle() {
  await new Promise((resolve) => setImmediate(resolve))
  await new Promise((resolve) => setImmediate(resolve))
}

async function send(type, sessionID) {
  bus.push(event(type, sessionID))
  await settle()
}

await send("session.execution.started", "ses_a")
check("turn start writes working", readState() && readState().state === "working")
const afterStart = readRaw()

for (let i = 0; i < 30; i++) {
  bus.push(event(i % 2 ? "session.text.delta" : "session.reasoning.delta", "ses_a"))
}
await settle()
check("token deltas do not rewrite the file", readRaw() === afterStart)

await send("session.text.delta", "ses_b")
check("a second tab's tokens do not rewrite while still working", readRaw() === afterStart)

toolBefore({ sessionID: "ses_a" })
await settle()
check("tool start while already working does not rewrite", readRaw() === afterStart)

await send("permission.created", "ses_a")
check("permission ask writes waiting", readState() && readState().state === "waiting")
const afterWait = readRaw()

await send("permission.asked", "ses_b")
check("repeat waiting does not rewrite", readRaw() === afterWait)

await send("session.execution.succeeded", "ses_a")
check("turn end writes done", readState() && readState().state === "done")

await send("session.deleted", "ses_a")
check("session.deleted removes the file", readRaw() === null)

await send("session.execution.started", "ses_c")
check("a new session writes working again", readState() && readState().state === "working"
  && readState().session === "ses_c")

cleanup()
fs.rmSync(sandbox, { recursive: true, force: true })
if (failed) {
  console.log(`${failed} failed`)
  process.exit(1)
}
console.log("all passed")
