/**
 * Egress rotation through OP (https://github.com/Hailer367/OP).
 *
 * OP owns the hard part: it swaps the exit IP, checks the new route can reach
 * the gateway, proves it with a throwaway session and only then accepts it.
 * This module only decides *when* to call it and runs `OP start rotate`.
 *
 * The sidecar runs on the host next to the OP checkout, so rotation affects the
 * route its own provider requests use. Nothing here opens the OP TUI.
 */

const DEFAULT_OP = new URL("../../repos/OP/start", import.meta.url).pathname

const envInt = (name: string, fallback: number): number => {
  const value = Number(process.env[name])
  return Number.isFinite(value) && value > 0 ? value : fallback
}

const state = { lastAskRotation: 0 }

/**
 * What a provider failure means, following OP's three classes:
 * - `noop`: a context/compaction problem that rotation cannot fix;
 * - `rotate`: a used-up quota or free tier;
 * - `ask`: a transient rate limit, rotated at most once per cooldown.
 */
export const classifyLimit = (status: number | undefined, message: string): "noop" | "rotate" | "ask" | undefined => {
  const text = message.toLowerCase()
  const noop = /compact|compaction|context length|context window|maximum context|invalid model|model not found/
  if (noop.test(text)) return "noop"
  if (status === 402) return "rotate"
  const rotate = /free[- ]?limit|free usage|usage limit|out of usage|insufficient credits|payment required|quota exceeded|quota exhausted|limit reached/
  if (rotate.test(text)) return "rotate"
  const ask = /rate limit|too many requests|429/
  if (status === 429 || ask.test(text)) return "ask"
  return undefined
}

export interface RotationResult {
  rotated: boolean
  output: string
}

/**
 * Rotate the host exit IP by running OP. A transient rate limit rotates at most
 * once per `OP_ASK_COOLDOWN` seconds (OP's own default is 600).
 */
export const rotateEgress = async (kind: "rotate" | "ask", reason: string): Promise<RotationResult> => {
  if ((process.env.OP_ROTATE_ENABLED ?? "1") === "0") {
    return { rotated: false, output: "rotation disabled (OP_ROTATE_ENABLED=0)" }
  }
  if (kind === "ask") {
    const cooldown = envInt("OP_ASK_COOLDOWN", 600) * 1000
    if (Date.now() - state.lastAskRotation < cooldown) {
      return { rotated: false, output: "rate-limit rotation on cooldown" }
    }
    state.lastAskRotation = Date.now()
  }
  const command = process.env.OP_ROTATE_CMD ?? `bash ${JSON.stringify(DEFAULT_OP)} rotate`
  const timeout = envInt("OP_ROTATE_TIMEOUT_MS", 180_000)
  console.error(`[rotate] ${kind}: ${reason} -> ${command}`)
  const proc = Bun.spawn(["bash", "-lc", command], {
    stdout: "pipe",
    stderr: "pipe",
    env: process.env,
  })
  const timer = setTimeout(() => proc.kill("SIGKILL"), timeout)
  const [stdout, stderr] = await Promise.all([new Response(proc.stdout).text(), new Response(proc.stderr).text()])
  const code = await proc.exited
  clearTimeout(timer)
  const output = `${stdout}${stderr}`.trim()
  const rotated = code === 0
  console.error(`[rotate] exit ${code}${rotated ? "" : " (rotation failed)"}: ${output.slice(0, 500)}`)
  if (rotated) await Bun.sleep(envInt("OP_ROTATE_SETTLE_MS", 1500))
  return { rotated, output }
}
