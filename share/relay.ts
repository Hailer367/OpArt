/**
 * Relay between the agent and a machine that opted in with `./start share`.
 *
 * The machine polls for commands and posts their output; the agent (here)
 * posts commands and reads the output. Every endpoint except /health needs
 * the shared secret, because the tunnel URL is public.
 */
const port = Number(process.env.SHARE_PORT ?? 4099)
const secret = process.env.SHARE_SECRET ?? ""

if (secret === "") {
  console.error("SHARE_SECRET is required")
  process.exit(1)
}

interface Command {
  id: number
  command: string
}
interface Result {
  id: number
  exit: number
  stdout: string
  stderr: string
}

let next = 1
const queue: Command[] = []
const results = new Map<number, Result>()
const waiters: Array<(value: Command) => void> = []

const json = (value: unknown, status = 200) => Response.json(value, { status })
const authorized = (request: Request) => request.headers.get("x-share-secret") === secret

Bun.serve({
  hostname: "127.0.0.1",
  port,
  idleTimeout: 120,
  async fetch(request) {
    const url = new URL(request.url)
    if (url.pathname === "/health") return json({ ok: true })
    if (!authorized(request)) return json({ error: "unauthorized" }, 401)

    if (request.method === "POST" && url.pathname === "/command") {
      const body = (await request.json().catch(() => ({}))) as { command?: unknown }
      const item: Command = { id: next++, command: String(body.command ?? "") }
      const waiter = waiters.shift()
      if (waiter === undefined) queue.push(item)
      else waiter(item)
      return json({ queued: item.id })
    }

    if (request.method === "GET" && url.pathname === "/poll") {
      if (queue.length > 0) return json(queue.shift())
      const item = await new Promise<Command | null>((resolve) => {
        const timer = setTimeout(() => resolve(null), 50_000)
        waiters.push((value) => {
          clearTimeout(timer)
          resolve(value)
        })
      })
      return item === null ? new Response(null, { status: 204 }) : json(item)
    }

    if (request.method === "POST" && url.pathname === "/result") {
      const body = (await request.json().catch(() => ({}))) as Partial<Result>
      if (typeof body.id !== "number") return json({ error: "id required" }, 400)
      results.set(body.id, {
        id: body.id,
        exit: Number(body.exit ?? 0),
        stdout: String(body.stdout ?? ""),
        stderr: String(body.stderr ?? ""),
      })
      return json({ ok: true })
    }

    if (request.method === "GET" && url.pathname === "/results") {
      const since = Number(url.searchParams.get("since") ?? 0)
      const list = [...results.values()].filter((r) => r.id > since).sort((a, b) => a.id - b.id)
      return json(list)
    }

    return json({ error: "not found" }, 404)
  },
})

console.error(`[relay] listening on 127.0.0.1:${port}`)
