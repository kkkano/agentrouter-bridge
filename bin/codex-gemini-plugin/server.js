import { appendFile, readFile } from "node:fs/promises"

export default {
  id: "local.codex-gemini-stream",
  async setup(ctx) {
    const bodyPath = process.env.CODEX_GEMINI_REQUEST_FILE
    const eventPath = process.env.CODEX_GEMINI_EVENT_FILE
    if (!bodyPath || !eventPath) return
    const relay = (event) => appendFile(eventPath, JSON.stringify(event) + "\n")
    const provider = { providerID: "agentrouter-gemini" }
    await ctx.session.hook("http.request", async (event) => {
      if (event.kind !== "primary") return
      const request = event.request
      const original = await request.clone().json()
      const payload = JSON.parse(await readFile(bodyPath, "utf8"))
      const generationConfig = { ...original.generationConfig, ...payload.generationConfig }
      if (original.generationConfig?.thinkingConfig && !payload.generationConfig?.thinkingConfig) {
        generationConfig.thinkingConfig = { ...original.generationConfig.thinkingConfig, includeThoughts: false }
      }
      event.request = new Request(request, { body: JSON.stringify({ ...payload, generationConfig }) })
    }, provider)
    await ctx.session.hook("http.response", async (event) => {
      if (event.kind !== "primary") return
      const response = event.response
      if (!response.ok || !response.body) {
        const body = await response.clone().text()
        let message
        try {
          const parsed = JSON.parse(body)
          message = parsed.error?.message || parsed.message
        } catch {}
        const key = process.env.AGENTROUTER_OPENCODE_API_KEY
        if (typeof message === "string" && key) message = message.replaceAll(key, "[redacted]")
        await relay({ httpStatus: response.status, message: typeof message === "string" ? message.slice(0, 500) : undefined })
        return
      }
      const reader = response.body.getReader()
      const decoder = new TextDecoder()
      let buffer = ""
      try {
        for (;;) {
          const { done, value } = await reader.read()
          buffer += decoder.decode(value, { stream: !done })
          for (;;) {
            const boundary = /\r?\n\r?\n/.exec(buffer)
            if (!boundary) break
            const frame = buffer.slice(0, boundary.index)
            buffer = buffer.slice(boundary.index + boundary[0].length)
            const data = frame.split(/\r?\n/).filter(line => line.startsWith("data:")).map(line => line.slice(5).trimStart()).join("\n")
            if (data && data !== "[DONE]") await relay({ chunk: JSON.parse(data) })
          }
          if (done) break
        }
        await relay({ end: true })
      } catch {
        await relay({ interrupted: true })
      } finally {
        reader.releaseLock()
      }
      // The caller owns the tool loop. Finish OpenCode's transport session without giving it any tool calls.
      event.response = new Response('data: {"candidates":[{"index":0,"content":{"role":"model","parts":[{"text":" " }]},"finishReason":"STOP"}]}\n\n', {
        status: 200,
        headers: { "content-type": "text/event-stream" },
      })
    }, provider)
  },
}
