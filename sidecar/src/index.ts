/**
 * ARTEX <-> OpenCode sidecar.
 *
 * ARTEX is the operator: it owns the prompts, the tools, the planner/worker
 * loop and the task state. This process is only a model provider: it exposes
 * an OpenAI-compatible endpoint backed by @opencode/ai, so ARTEX can reach the
 * models OpenCode knows about (including OpenCode's free tier, which needs no
 * API key: the app itself uses the literal key "public" when none is set).
 *
 * No OpenCode agent loop, system prompt or tool runs here.
 */
import { AI } from "@opencode/ai"
import { opencode } from "@opencode/ai/providers/opencode"
import {
  BadRequest,
  convertMessages,
  convertOptions,
  convertToolChoice,
  convertTools,
  finishReason,
  type OpenAIChatRequest,
} from "./openai"
import { classifyLimit, rotateEgress } from "./rotate"

const PORT = Number(process.env.SIDECAR_PORT ?? 4095)
const HOST = process.env.SIDECAR_HOST ?? "127.0.0.1"
const API_KEY = process.env.OPENCODE_API_KEY ?? "public"
const GATEWAY = (process.env.OPENCODE_BASE_URL ?? "https://opencode.ai/inference/openai/v1").replace(/\/+$/, "")
const ROTATE_RETRIES = Number(process.env.SIDECAR_ROTATE_RETRIES ?? 2)

/**
 * Egress proxy of the current OP route. OP rotates the exit IP behind this
 * proxy; requests that bypass it keep the old, limited IP. Bun's fetch does not
 * read the *_PROXY environment on its own, so it is applied explicitly here.
 */
const EGRESS_PROXY =
  process.env.SIDECAR_EGRESS_PROXY ?? process.env.HTTPS_PROXY ?? process.env.https_proxy ?? process.env.HTTP_PROXY ?? process.env.http_proxy

const egressFetch: typeof fetch =
  EGRESS_PROXY === undefined || EGRESS_PROXY === ""
    ? fetch
    : ((input, init) => fetch(input, { ...init, proxy: EGRESS_PROXY } as RequestInit)) as typeof fetch

const provider = opencode({ apiKey: API_KEY })
const ai = AI.make({ fetch: egressFetch })

const errorMessage = (error: unknown): string => (error instanceof Error ? error.message : String(error))

const errorStatus = (error: unknown): number | undefined => {
  const value = error as { status?: unknown; reason?: { http?: { status?: unknown } }; cause?: { status?: unknown } }
  for (const candidate of [value?.status, value?.reason?.http?.status, value?.cause?.status]) {
    if (typeof candidate === "number") return candidate
  }
  return undefined
}

/**
 * One model call, retried after an OP egress rotation when the provider
 * answers with a limit and nothing has been delivered to the client yet.
 */
const run = async (body: OpenAIChatRequest, onEvent: (event: Record<string, any>) => void): Promise<void> => {
  const { system, messages } = convertMessages(body.messages)
  const tools = convertTools(body.tools)
  const toolChoice = convertToolChoice(body.tool_choice)
  const options = convertOptions(body)
  const model = provider.model(body.model)
  let attempt = 0
  for (;;) {
    let delivered = false
    try {
      const events = ai.stream({
        model,
        system,
        messages,
        tools,
        ...(toolChoice === undefined ? {} : { toolChoice }),
        ...options,
      })
      for await (const event of events) {
        if (event.type === "text-delta" || event.type === "reasoning-delta" || event.type === "tool-call" || event.type === "finish") {
          delivered = true
        }
        onEvent(event as unknown as Record<string, any>)
      }
      return
    } catch (error) {
      const status = errorStatus(error)
      const message = errorMessage(error)
      const kind = classifyLimit(status, message)
      if (!delivered && attempt < ROTATE_RETRIES && kind !== undefined && kind !== "noop") {
        const rotation = await rotateEgress(kind, message)
        if (rotation.rotated) {
          attempt++
          continue
        }
      }
      throw error
    }
  }
}

const usageOf = (usage: Record<string, any>) => ({
  prompt_tokens: usage.inputTokens ?? 0,
  completion_tokens: usage.outputTokens ?? 0,
  total_tokens: usage.totalTokens ?? (usage.inputTokens ?? 0) + (usage.outputTokens ?? 0),
})

const completionID = () => `chatcmpl-${crypto.randomUUID().replaceAll("-", "").slice(0, 24)}`

const badRequest = (message: string) => Response.json({ error: { message, type: "invalid_request_error" } }, { status: 400 })

const streaming = (body: OpenAIChatRequest): Response => {
  const id = completionID()
  const created = Math.floor(Date.now() / 1000)
  const encoder = new TextEncoder()
  const stream = new ReadableStream({
    async start(controller) {
      let open = true
      const send = (payload: unknown) => {
        if (open) controller.enqueue(encoder.encode(`data: ${JSON.stringify(payload)}\n\n`))
      }
      const chunk = (delta: unknown, finish: string | null = null, extra: object = {}) =>
        send({
          id,
          object: "chat.completion.chunk",
          created,
          model: body.model,
          choices: [{ index: 0, delta, finish_reason: finish }],
          ...extra,
        })
      let finish: string | undefined
      let usage: Record<string, any> | undefined
      let toolIndex = -1
      try {
        chunk({ role: "assistant", content: "" })
        await run(body, (event) => {
          switch (event.type) {
            case "text-delta":
              chunk({ content: event.text })
              break
            case "reasoning-delta":
              chunk({ reasoning_content: event.text })
              break
            case "tool-call":
              toolIndex++
              chunk({
                tool_calls: [
                  {
                    index: toolIndex,
                    id: event.id,
                    type: "function",
                    function: { name: event.name, arguments: JSON.stringify(event.input ?? {}) },
                  },
                ],
              })
              break
            case "finish":
              finish = event.reason
              usage = event.usage
              break
          }
        })
        chunk({}, finishReason(finish), usage === undefined ? {} : { usage: usageOf(usage) })
        if (open) controller.enqueue(encoder.encode("data: [DONE]\n\n"))
      } catch (error) {
        send({ error: { message: errorMessage(error), type: "provider_error", code: String(errorStatus(error) ?? 500) } })
      } finally {
        open = false
        controller.close()
      }
    },
  })
  return new Response(stream, {
    headers: {
      "content-type": "text/event-stream; charset=utf-8",
      "cache-control": "no-cache",
      connection: "keep-alive",
      "x-accel-buffering": "no",
    },
  })
}

const complete = async (body: OpenAIChatRequest): Promise<Response> => {
  let text = ""
  let reasoning = ""
  const calls: Array<Record<string, unknown>> = []
  let finish: string | undefined
  let usage: Record<string, any> | undefined
  await run(body, (event) => {
    switch (event.type) {
      case "text-delta":
        text += event.text
        break
      case "reasoning-delta":
        reasoning += event.text
        break
      case "tool-call":
        calls.push({
          id: event.id,
          type: "function",
          function: { name: event.name, arguments: JSON.stringify(event.input ?? {}) },
        })
        break
      case "finish":
        finish = event.reason
        usage = event.usage
        break
    }
  })
  return Response.json({
    id: completionID(),
    object: "chat.completion",
    created: Math.floor(Date.now() / 1000),
    model: body.model,
    choices: [
      {
        index: 0,
        message: {
          role: "assistant",
          content: calls.length > 0 && text === "" ? null : text,
          ...(reasoning === "" ? {} : { reasoning_content: reasoning }),
          ...(calls.length === 0 ? {} : { tool_calls: calls }),
        },
        finish_reason: finishReason(finish),
      },
    ],
    ...(usage === undefined ? {} : { usage: usageOf(usage) }),
  })
}

/** The live model list of the gateway, so a changing free catalog needs no redeploy. */
const models = async (): Promise<Response> => {
  try {
    const response = await egressFetch(`${GATEWAY}/models`, {
      headers: { authorization: `Bearer ${API_KEY}`, accept: "application/json" },
      signal: AbortSignal.timeout(20_000),
    })
    const body = await response.text()
    return new Response(body, {
      status: response.status,
      headers: { "content-type": response.headers.get("content-type") ?? "application/json" },
    })
  } catch (error) {
    return Response.json({ error: { message: `model list unavailable: ${errorMessage(error)}` } }, { status: 502 })
  }
}

const server = Bun.serve({
  hostname: HOST,
  port: PORT,
  idleTimeout: 255,
  async fetch(request) {
    const url = new URL(request.url)
    if (request.method === "GET" && (url.pathname === "/" || url.pathname === "/health")) {
      return Response.json({ ok: true, service: "artex-opencode-sidecar", gateway: GATEWAY, provider: "opencode" })
    }
    if (request.method === "GET" && (url.pathname === "/v1/models" || url.pathname === "/models")) {
      return models()
    }
    if (request.method === "POST" && (url.pathname === "/v1/chat/completions" || url.pathname === "/chat/completions")) {
      let body: OpenAIChatRequest
      try {
        body = (await request.json()) as OpenAIChatRequest
      } catch {
        return badRequest("invalid JSON body")
      }
      if (typeof body?.model !== "string" || body.model === "" || !Array.isArray(body?.messages)) {
        return badRequest("model and messages are required")
      }
      try {
        return body.stream ? streaming(body) : await complete(body)
      } catch (error) {
        if (error instanceof BadRequest) return badRequest(error.message)
        return Response.json(
          { error: { message: errorMessage(error), type: "provider_error", code: String(errorStatus(error) ?? 500) } },
          { status: 502 },
        )
      }
    }
    return Response.json({ error: { message: `not found: ${request.method} ${url.pathname}` } }, { status: 404 })
  },
})

console.error(
  `[sidecar] listening on http://${HOST}:${server.port} (provider: opencode, key: ${API_KEY === "public" ? "public (free tier)" : "from OPENCODE_API_KEY"}, gateway: ${GATEWAY})`,
)
