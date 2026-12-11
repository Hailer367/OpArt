/**
 * Translation between the OpenAI Chat Completions wire format (what ARTEX speaks)
 * and the provider-neutral request types of @opencode/ai.
 *
 * This module carries no prompts and no tools of its own: system text, messages
 * and tool definitions all come from the caller (ARTEX).
 */
import { Message, ToolDefinition, type ToolChoice } from "@opencode/ai"

export interface OpenAIToolCall {
  id: string
  type?: "function"
  function: { name: string; arguments: string }
}

export type OpenAIContent =
  | string
  | null
  | ReadonlyArray<{ type: string; text?: string; [key: string]: unknown }>

export interface OpenAIMessage {
  role: "system" | "developer" | "user" | "assistant" | "tool"
  content?: OpenAIContent
  name?: string
  tool_call_id?: string
  tool_calls?: OpenAIToolCall[]
}

export interface OpenAITool {
  type: "function"
  function: { name: string; description?: string; parameters?: unknown }
}

export interface OpenAIChatRequest {
  model: string
  messages: OpenAIMessage[]
  tools?: OpenAITool[]
  tool_choice?: "auto" | "none" | "required" | { type: "function"; function: { name: string } }
  stream?: boolean
  max_tokens?: number
  max_completion_tokens?: number
  temperature?: number
  top_p?: number
  top_k?: number
  stop?: string | string[]
  seed?: number
  presence_penalty?: number
  frequency_penalty?: number
  reasoning_effort?: string
  [key: string]: unknown
}

/** Raised for a request the sidecar cannot faithfully translate. */
export class BadRequest extends Error {}

const textOf = (content: OpenAIContent | undefined, where: string): string => {
  if (content === undefined || content === null) return ""
  if (typeof content === "string") return content
  const parts: string[] = []
  for (const part of content) {
    if (part.type === "text" && typeof part.text === "string") parts.push(part.text)
    else throw new BadRequest(`${where}: unsupported content part "${part.type}" (only text is supported)`)
  }
  return parts.join("\n")
}

const parseArguments = (raw: string): unknown => {
  if (raw.trim() === "") return {}
  try {
    return JSON.parse(raw)
  } catch {
    return { _raw: raw }
  }
}

/** Split an OpenAI conversation into @opencode/ai messages plus the system text. */
export const convertMessages = (
  input: ReadonlyArray<OpenAIMessage>,
): { system: string | undefined; messages: Message[] } => {
  const system: string[] = []
  const messages: Message[] = []
  for (const [index, message] of input.entries()) {
    const where = `messages[${index}]`
    switch (message.role) {
      case "system":
      case "developer":
        system.push(textOf(message.content, where))
        break
      case "user":
        messages.push(Message.user(textOf(message.content, where)))
        break
      case "assistant": {
        const parts: Array<Record<string, unknown>> = []
        const text = textOf(message.content, where)
        if (text !== "") parts.push({ type: "text", text })
        for (const call of message.tool_calls ?? []) {
          parts.push({
            type: "tool-call",
            id: call.id,
            name: call.function.name,
            input: parseArguments(call.function.arguments),
          })
        }
        if (parts.length > 0) messages.push(Message.assistant(parts as never))
        break
      }
      case "tool":
        messages.push(
          Message.tool({
            id: message.tool_call_id ?? "",
            name: message.name ?? "",
            result: textOf(message.content, where),
          }),
        )
        break
      default:
        throw new BadRequest(`${where}: unsupported role "${(message as OpenAIMessage).role}"`)
    }
  }
  return { system: system.length > 0 ? system.join("\n\n") : undefined, messages }
}

/** OpenAI function tools -> @opencode/ai tool definitions (schemas untouched). */
export const convertTools = (tools: ReadonlyArray<OpenAITool> | undefined): ToolDefinition[] =>
  (tools ?? [])
    .filter((tool) => tool.type === "function")
    .map((tool) =>
      ToolDefinition.make({
        name: tool.function.name,
        description: tool.function.description ?? "",
        inputSchema: (tool.function.parameters ?? { type: "object", properties: {} }) as never,
      }),
    )

/** OpenAI tool_choice -> @opencode/ai tool choice. */
export const convertToolChoice = (
  choice: OpenAIChatRequest["tool_choice"],
): ToolChoice.Input | undefined => {
  if (choice === undefined) return undefined
  if (typeof choice === "string") return choice
  return { type: "tool", name: choice.function.name }
}

/** Sampling knobs and provider-native options ARTEX may send. */
export const convertOptions = (body: OpenAIChatRequest) => ({
  maxTokens: body.max_tokens ?? body.max_completion_tokens,
  temperature: body.temperature,
  topP: body.top_p,
  topK: body.top_k,
  stop: typeof body.stop === "string" ? [body.stop] : body.stop,
  seed: body.seed,
  presencePenalty: body.presence_penalty,
  frequencyPenalty: body.frequency_penalty,
  ...(body.reasoning_effort === undefined
    ? {}
    : { native: { reasoningEffort: body.reasoning_effort } as Record<string, unknown> }),
})

/** The OpenAI finish reason for one normalized @opencode/ai finish reason. */
export const finishReason = (reason: string | undefined): string => {
  switch (reason) {
    case "length":
      return "length"
    case "tool-calls":
      return "tool_calls"
    case "content-filter":
      return "content_filter"
    case "error":
      return "stop"
    default:
      return "stop"
  }
}
