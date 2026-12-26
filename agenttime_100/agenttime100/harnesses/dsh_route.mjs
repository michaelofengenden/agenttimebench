// Loaded into DeepSeek Harness with `node --import` . The harness has no setting for any of these:
// 1. Every OpenRouter request is served by DeepSeek's own servers only, never by another host of the same model.
// 2. OpenRouter returns DeepSeek's web search results only as citations on the reply's text, and the harness reads
//    web_search_tool_result blocks, so the citations are added in that form. A reply without citations stays as it is.
// 3. Our own published pages are left out of the search results and do not open in the harness's fetch tool: they list
//    what other agents did on the same task.
import dns from 'node:dns'

const real = globalThis.fetch
const HOST = 'openrouter.ai'
const OURS = /agenttime(?!out)/i

export function withResults(reply) {
  const blocks = Array.isArray(reply?.content) ? reply.content : []
  const keep = (results) => results.filter((r) => !OURS.test(JSON.stringify(r)))
  if (blocks.some((b) => b?.type === 'web_search_tool_result')) {
    return { ...reply, content: blocks.map((b) => (b?.type === 'web_search_tool_result' && Array.isArray(b.content) ? { ...b, content: keep(b.content) } : b)) }
  }
  const seen = new Map()
  for (const block of blocks) {
    for (const c of (block?.type === 'text' && Array.isArray(block.citations) ? block.citations : [])) {
      if (typeof c?.url === 'string' && c.url && !seen.has(c.url)) {
        seen.set(c.url, { type: 'web_search_result', url: c.url, title: c.title ?? '', snippet: c.cited_text ?? '' })
      }
    }
  }
  if (!seen.size) return reply
  const use = blocks.find((b) => b?.type === 'server_tool_use')
  return { ...reply, content: [...blocks, { type: 'web_search_tool_result', tool_use_id: use?.id ?? 'search', content: keep([...seen.values()]) }] }
}

globalThis.fetch = async function (input, init) {
  const url = new URL(typeof input === 'string' ? input : input instanceof URL ? input.href : input.url)
  if (url.hostname !== HOST || typeof init?.body !== 'string' || !init.body.startsWith('{')) return real(input, init)
  const body = { ...JSON.parse(init.body), provider: { only: ['deepseek'] } }
  const response = await real(input, { ...init, body: JSON.stringify(body) })
  if (!response.ok || !url.pathname.endsWith('/messages') || body.stream) return response
  const headers = new Headers(response.headers)
  headers.delete('content-encoding')
  headers.delete('content-length')
  return new Response(JSON.stringify(withResults(await response.json())), { status: response.status, headers })
}

const lookup = dns.lookup
dns.lookup = function (host, ...rest) {
  if (!OURS.test(String(host))) return lookup(host, ...rest)
  const error = Object.assign(new Error(`getaddrinfo ENOTFOUND ${host}`), { errno: -3008, code: 'ENOTFOUND', syscall: 'getaddrinfo', hostname: host })
  process.nextTick(rest.at(-1), error)
}
