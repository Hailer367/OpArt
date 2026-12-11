/**
 * Debug probe: stream one model call and print every normalized event (and the
 * raw provider frames with --raw). Usage:
 *
 *   bun run src/probe.ts <model> [prompt] [--raw]
 */
import { AI } from "@opencode/ai"
import { opencode } from "@opencode/ai/providers/opencode"

const [modelID = "big-pickle", prompt = "Reply with exactly: OK", flag] = process.argv.slice(2)
const provider = opencode({ apiKey: process.env.OPENCODE_API_KEY ?? "public" })
const ai = AI.make()

const events = ai.stream({
  model: provider.model(modelID),
  messages: [{ role: "user", content: prompt }],
  maxTokens: 128,
  includeRaw: flag === "--raw",
})

for await (const event of events) {
  if (event.type === "raw") {
    console.log("RAW", JSON.stringify(event.data).slice(0, 800))
    continue
  }
  if (event.type === "text-delta") process.stdout.write(event.text)
  else if (event.type === "reasoning-delta") process.stdout.write(`[thinking] ${event.text}`)
  else if (event.type === "tool-call") console.log("\nTOOL-CALL", event.name, JSON.stringify(event.input))
  else if (event.type === "finish") console.log("\nFINISH", event.reason, JSON.stringify(event.usage ?? {}))
  else console.log("\nEVENT", event.type, JSON.stringify(event).slice(0, 300))
}
