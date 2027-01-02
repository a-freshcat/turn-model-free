// Trae CN V5 (agent-v5/generate) tests: seal round-trip, request shape, SSE event mapping,
// tool-call bridge, and the adapter end-to-end with a mocked fetch.
import assert from 'node:assert/strict'
import { createDecipheriv, createHash } from 'node:crypto'
import fs from 'node:fs'
import test from 'node:test'
import { crc32 as zlibCrc32 } from 'node:zlib'

// Resolve relative to this test file (tests/ -> ../vendor) so the suite runs
// from any checkout: ROOT/tests/ and gateway/tests/ share the same layout.
const pack = fs.readFileSync(new URL('../vendor/channel-pack/pack.js', import.meta.url), 'utf8')
// The V5 template is embedded in pack.js as a JS string literal; parse that
// literal instead of depending on an external scratch file.
function extractV5Template(src = pack) {
  const marker = 'var TRAE_V5_TEMPLATE_TEXT = '
  const start = src.indexOf(marker)
  assert.notEqual(start, -1, 'TRAE_V5_TEMPLATE_TEXT must exist in pack.js')
  const litStart = start + marker.length
  let i = litStart + 1
  while (i < src.length) {
    if (src[i] === '\\') { i += 2; continue }
    if (src[i] === '"') break
    i += 1
  }
  return JSON.parse(src.slice(litStart, i + 1))
}
const TEMPLATE = extractV5Template()

function extractFunction(name, src = pack) {
  const asyncStart = src.indexOf(`async function ${name}(`)
  const syncStart = src.indexOf(`function ${name}(`)
  const start = asyncStart !== -1 && (syncStart === -1 || asyncStart < syncStart) ? asyncStart : syncStart
  assert.notEqual(start, -1, `${name} must exist`)
  const open = src.indexOf('{', start)
  let depth = 0
  for (let index = open; index < src.length; index += 1) {
    if (src[index] === '{') depth += 1
    if (src[index] === '}') depth -= 1
    if (depth === 0) return src.slice(start, index + 1)
  }
  throw new Error(`unterminated ${name}`)
}
function extractBlock(startMarker, endMarker, src = pack) {
  const s = src.indexOf(startMarker)
  assert.notEqual(s, -1, `${startMarker} must exist`)
  const e = src.indexOf(endMarker, s)
  assert.notEqual(e, -1, `${endMarker} must exist`)
  return src.slice(s, e)
}
function makeSse(chunks) {
  const encoder = new TextEncoder()
  let idx = 0
  return {
    async getReader() { return this }, // not used; see makeStream
  }
}
function makeBody(chunks) {
  const encoder = new TextEncoder()
  let idx = 0
  const reader = {
    async read() {
      if (idx >= chunks.length) return { done: true, value: undefined }
      return { done: false, value: encoder.encode(chunks[idx++]) }
    },
    async cancel() {},
    releaseLock() {},
  }
  return { getReader() { return reader } }
}
function sseOf(events) {
  return events.map((e) => `event: ${e.event}\ndata: ${JSON.stringify(e.data)}\n\n`).join('')
}

// --- build the port helpers in a Function scope with stubbed node modules ---
const BASE_KEY = Buffer.from('6195f24ca4d430f8a4833de7db8dac37d148a084e7464a351ffa68585c16b955', 'hex')
function v5Helpers(extra = {}) {
  const port = extractBlock('// >>> traev5 port begin', '// <<< traev5 port end')
  const body = port.replace('// >>> traev5 port begin (ported from Magpie 0.2.102 packages/trae/v5bridge.mjs + agentv3.mjs)', '')
    .replace('// <<< traev5 port end', '')
  const fn = new Function(
    'createCipheriv', 'randomBytes', 'randomUUID', 'createHash3', 'createHash', 'LlmError8', 'httpErrorCode5',
    'isTraeU002', 'traeAccessRejected', 'classifyTraeError',
    'TRAE_V5_STALL_MS_OVERRIDE',
    `${body}
    return { sealV5, v5Headers, v5Request, v5Events, v5Status, readSSE, mergeV5Args, declaredTools, offeredOf, flatten, fitV5, v5Tokens, readV5, wholeOf, plainPrompt, traeV5LevelOf, toolSearchText, resolveDeclared, beijingClock, parseTraeV5Error, traeV5HttpFailure, traeV5WireEvents, traeV5SseResponse, TRAE_V5_OLD_IMAGE, TRAE_V5_UNSEEN_IMAGE, traeV5Crc32, traeV5UploadImage, traeV5UploadImages, couldBecomeFabricatedToolRefusal };`
  )(...[
    'createCipheriv', 'randomBytes', 'randomUUID', 'createHash3', 'createHash', 'LlmError8', 'httpErrorCode5',
    'isTraeU002', 'traeAccessRejected', 'classifyTraeError', 'TRAE_V5_STALL_MS_OVERRIDE',
  ].map((k) => extra[k] ?? {
    createCipheriv: (await_import('node:crypto')).createCipheriv,
    randomBytes: (await_import('node:crypto')).randomBytes,
    randomUUID: (await_import('node:crypto')).randomUUID,
    createHash3: (await_import('node:crypto')).createHash,
    createHash: (await_import('node:crypto')).createHash,
    LlmError8: class LlmError8 extends Error { constructor(m, c, o = {}) { super(m); this.code = c; this.status = o.status } },
    httpErrorCode5: (s) => s === 401 || s === 403 ? 'AUTH' : s === 429 ? 'RATE_LIMIT' : s === 400 ? 'INVALID_REQUEST' : s >= 500 ? 'SERVER' : `HTTP_${s}`,
    isTraeU002: (code, msg) => String(code) === '4011' && /access_rejected/i.test(String(msg ?? '')),
    traeAccessRejected: () => new LlmError8('access rejected', 'trae_access_rejected', { status: 422 }),
    classifyTraeError: () => 'none',
    TRAE_V5_STALL_MS_OVERRIDE: undefined,
  }[k]))
  return fn
}
import * as nodeCrypto from 'node:crypto'
function await_import() { return nodeCrypto }

// v5Events reads module-scope TRAE_V5_STALL_MS; allow overriding by textual patch in helper scope
function v5HelpersPatched(stallMs) {
  const crypto = nodeCrypto
  class FakeLlmError extends Error { constructor(m, c, o = {}) { super(m); this.code = c; this.status = o.status } }
  const port = extractBlock('// >>> traev5 port begin', '// <<< traev5 port end')
  const body = port
    .replace('// >>> traev5 port begin (ported from Magpie 0.2.102 packages/trae/v5bridge.mjs + agentv3.mjs)', '')
    .replace('// <<< traev5 port end', '')
    .replace('var TRAE_V5_STALL_MS = (() => {\n  const n = Number(process.env.DSH_TRAE_V5_STALL_MS ?? process.env.MAGPIE_TRAE_V5_STALL_MS);\n  return Number.isFinite(n) && n > 0 ? n : 120000;\n})();', `var TRAE_V5_STALL_MS = ${stallMs};`)
  assert.ok(stallMs === 120000 || body.includes(`var TRAE_V5_STALL_MS = ${stallMs};`), 'stall replacement must apply')
  const exported = 'return { sealV5, v5Headers, v5Request, v5Events, v5Status, readSSE, mergeV5Args, declaredTools, offeredOf, flatten, fitV5, v5Tokens, readV5, wholeOf, plainPrompt, traeV5LevelOf, toolSearchText, resolveDeclared, beijingClock, parseTraeV5Error, traeV5HttpFailure, traeV5WireEvents, traeV5SseResponse, TRAE_V5_OLD_IMAGE, TRAE_V5_UNSEEN_IMAGE, sumUsage, cleanUsage, traeV5Crc32, traeV5UploadImage, traeV5UploadImages, couldBecomeFabricatedToolRefusal };'
  return new Function(
    'createCipheriv', 'randomBytes', 'randomUUID', 'createHash3', 'createHash', 'LlmError8', 'httpErrorCode5', 'isTraeU002', 'traeAccessRejected', 'classifyTraeError',
    `${body}\n${exported}`
  )(
    crypto.createCipheriv, crypto.randomBytes, crypto.randomUUID, crypto.createHash, crypto.createHash, FakeLlmError,
    (s) => s === 401 || s === 403 ? 'AUTH' : s === 429 ? 'RATE_LIMIT' : s === 400 ? 'INVALID_REQUEST' : s >= 500 ? 'SERVER' : `HTTP_${s}`,
    (code, msg) => String(code) === '4011' && /access_rejected/i.test(String(msg ?? '')),
    () => new FakeLlmError('access rejected', 'trae_access_rejected', { status: 422 }),
    (s, b) => /access_rejected/i.test(b) ? 'access-rejected' : 'none'
  )
}

const A = { token: 'jwt-1', uid: 'u-1', deviceId: '123456789012345', machineId: 'ab'.repeat(32) }
const SITE = { id: 'trae-cn', appId: 'app', brand: 'All Series', hosts: { billing: 'https://api5-normal.mchost.guru' } }

function unseal(body, pin, at) {
  const key = Buffer.from(BASE_KEY)
  const salt = Buffer.from(pin, 'hex')
  for (let i = 0; i < 8; i++) key[i] ^= salt[i]
  const b = Buffer.from(body, 'base64')
  const d = createDecipheriv('aes-256-gcm', key, b.subarray(0, 12))
  d.setAAD(Buffer.from(String(at), 'ascii'))
  d.setAuthTag(b.subarray(b.length - 16))
  return Buffer.concat([d.update(b.subarray(12, b.length - 16)), d.final()]).toString('utf8')
}

test('V5 sealV5 is AES-256-GCM with salt-pin, 12-byte nonce and at AAD', () => {
  const { sealV5 } = v5HelpersPatched(120000)
  const s = sealV5('{"hello":"世界"}')
  assert.equal(s.pin.length, 16)
  assert.match(s.at, /^\d+$/)
  assert.equal(Buffer.from(s.body, 'base64').length, 12 + Buffer.byteLength('{"hello":"世界"}') + 16)
  assert.equal(unseal(s.body, s.pin, s.at), '{"hello":"世界"}')
  assert.throws(() => unseal(s.body, s.pin, String(Number(s.at) + 1)))
})

test('V5 templates parse and are freshly deep-cloned per request', () => {
  const { v5Request, sealV5 } = v5HelpersPatched(120000)
  const t = JSON.parse(TEMPLATE)
  assert.equal(t.run_context.agent.agent_type, 'solo_agent')
  const req = { messages: [{ role: 'user', content: 'hi' }], tools: [{ type: 'function', function: { name: 'Read', description: 'read a file', parameters: { type: 'object', properties: { path: { type: 'string' } } } } }] }
  const a = v5Request(req, A, SITE, 'glm-5.2', { fn: 'solo_agent', effort: 'max' })
  const b = v5Request(req, A, SITE, 'glm-5.2', { fn: 'solo_agent', effort: 'low' })
  assert.equal(a.url, 'https://api5-normal.mchost.guru/api/agent/v5/generate')
  assert.equal(a.obj.options.reasoning_effort_level, 'extra_high')
  assert.equal(b.obj.options.reasoning_effort_level, 'light')
  assert.equal(a.obj.turn.user_message_id === b.obj.turn.user_message_id, false)
  assert.equal(a.obj.run_context.agent.model_name, 'glm-5.2')
  assert.equal(a.obj.run_context.agent.agent_type, 'solo_agent')
  assert.equal(a.obj.run_context.agent.agent_name, 'Agent')
  // template not mutated across requests
  assert.equal(JSON.parse(TEMPLATE).run_context.agent.model_name, 'PLACEHOLDER_MODEL')
})

test('V5 v5Request shapes model aliases, effort levels, tool bridge and image fallback', () => {
  const { v5Request, sealV5 } = v5HelpersPatched(120000)
  const req = {
    messages: [{ role: 'system', content: 'be brief' }, { role: 'user', content: 'hello' }],
    tools: [
      { type: 'function', function: { name: 'Read', description: 'read a file', parameters: { type: 'object', properties: { path: { type: 'string' } } } } },
      { type: 'function', function: { name: 'Bash', description: 'run', parameters: { type: 'object', properties: { command: { type: 'string' } } } } },
    ],
    tool_choice: 'auto',
  }
  const v = v5Request(req, A, SITE, 'Doubao_1_6', { fn: 'solo_agent', effort: 'xhigh' })
  assert.equal(v.cfg, 'Doubao-Seed-Code')
  assert.equal(v.obj.run_context.agent.model_name, 'Doubao-Seed-Code')
  assert.equal(v.obj.run_context.agent.config_name, 'Doubao-Seed-Code')
  assert.equal(v.obj.options.reasoning_effort_level, 'extra_high')
  // header shape
  assert.equal(v.headers.Authorization, 'Cloud-IDE-JWT jwt-1')
  assert.equal(v.headers['x-ide-token'], 'jwt-1')
  assert.equal(v.headers['x-app-id'], 'app')
  assert.equal(v.headers['app-version'], '3.4.44')
  assert.equal(v.headers['x-app-version-code'], '20261222')
  assert.equal(v.headers['x-device-id'], A.deviceId)
  assert.equal(v.headers['x-machine-id'], A.machineId)
  assert.equal(v.headers['x-request-pin'].length, 16)
  assert.equal(typeof v.headers['x-requested-at'], 'string')
  const sealed = { body: v.body, pin: v.headers['x-request-pin'], at: v.headers['x-requested-at'] }
  const opened = JSON.parse(unseal(sealed.body, sealed.pin, sealed.at))
  assert.equal(opened.run_context.agent.model_name, 'Doubao-Seed-Code')
  assert.equal(opened.options.reasoning_effort_level, 'extra_high')
  assert.match(opened.input.user_message.messages[0].text_content, /be brief/)
  assert.match(opened.input.user_message.messages[0].text_content, /User: hello/)
  assert.match(opened.input.user_message.messages[0].text_content, /ToolSearch/)
  const expectedToolList = ['ToolSearch', 'DeferExecuteTool', ...Array.from({ length: 14 }, (_, i) => `__trae_client_tool_slot_${i}`)]
  assert.deepEqual(opened.run_context.capabilities.available_tool_list, expectedToolList)
  assert.deepEqual(opened.run_context.capabilities.mcp_tool_names, { client: ['Read', 'Bash'] })
  assert.equal(opened.run_context.capabilities.mcp_tools[0].tools[0].name, 'Read')
  assert.equal(opened.run_context.capabilities.mcp_tools[0].tools[0].input_schema.includes('"path"'), true)
  // effort mapping for low/medium/default
  for (const [e, want] of [['low', 'light'], ['medium', 'high'], ['high', 'high'], ['', 'high'], ['bogus', 'high']]) {
    assert.equal(v5Request(req, A, SITE, 'glm-5.2', { effort: e }).obj.options.reasoning_effort_level, want, `effort ${e}`)
  }
  // no tools → available_tool_list still padded to 16 slots (Trae CN refuses <10 with 4011 U002), while mcp_tools stays empty
  const bare = v5Request({ messages: [{ role: 'user', content: 'hi' }] }, A, SITE, 'glm-5.2', { fn: 'solo_agent' })
  assert.deepEqual(bare.obj.run_context.capabilities.available_tool_list, expectedToolList)
  assert.deepEqual(bare.obj.run_context.capabilities.mcp_tools, [])
  assert.deepEqual(bare.obj.run_context.capabilities.mcp_tool_names, {})
  // images without ids degrade to placeholder text, never dropped silently
  const withImage = v5Request({ messages: [{ role: 'user', content: [{ type: 'text', text: 'look' }, { type: 'image_url', image_url: { url: 'data:image/png;base64,iVBORw0KGgo=' } }] }] }, A, SITE, 'glm-5.2', { fn: 'solo_agent', sees: true, imageIds: new Map() })
  assert.match(withImage.obj.input.user_message.messages[0].text_content, /\[an image, which this model can't see\]/)
  // fn names the agent
  const asChat = v5Request(req, A, SITE, 'glm-5.2', { fn: 'chat_v3' })
  assert.equal(asChat.obj.run_context.agent.agent_type, 'chat_v3')
  assert.equal(asChat.obj.run_context.agent.agent_name, 'chat_v3')
})

test('V5 fitV5 trims long conversations under the input budget', () => {
  const { v5Request, v5Tokens, wholeOf, fitV5 } = v5HelpersPatched(120000)
  const big = 'word '.repeat(60000)
  const req = {
    messages: [
      { role: 'system', content: 'system rule' },
      { role: 'user', content: 'first task' },
      { role: 'assistant', content: 'earlier answer' },
      { role: 'user', content: big },
      { role: 'assistant', content: big },
      { role: 'user', content: 'latest question' },
    ],
  }
  const v = v5Request(req, A, SITE, 'glm-5.2', { fn: 'solo_agent' })
  const prompt = v.obj.input.user_message.messages[0].text_content
  assert.ok(v5Tokens(prompt) < 180000, `prompt tokens ${v5Tokens(prompt)}`)
  assert.match(prompt, /latest question/)
  assert.match(prompt, /system rule/)
})

test('V5 v5Events maps reasoning, text, usage and completion to v3 events', async () => {
  const { v5Events } = v5HelpersPatched(120000)
  const { v5Request } = v5HelpersPatched(120000)
  const req = { messages: [{ role: 'user', content: 'hi' }] }
  const v5 = v5Request(req, A, SITE, 'glm-5.2', { fn: 'solo_agent' })
  const body = makeBody([sseOf([
    { event: 'progress_notice', data: { message: 'thinking' } },
    { event: 'reasoning_delta', data: { delta: 'let me think' } },
    { event: 'output_text_delta', data: { delta: 'Hello' } },
    { event: 'output_text_delta', data: { delta: ' ' } },
    { event: 'output_text_delta', data: { delta: 'world' } },
    { event: 'token_usage', data: { prompt_tokens: 10, completion_tokens: 3, reasoning_tokens: 1 } },
    { event: 'request_completion', data: { status: 'completed', finish_reason: 'stop' } },
  ])])
  const out = []
  for await (const e of v5Events(body, { dev: A, site: SITE, v5 })) out.push(e)
  assert.deepEqual(out.filter((e) => e.event === 'output').map((e) => e.data), [
    { reasoning_content: 'let me think' }, { response: 'Hello' }, { response: ' ' }, { response: 'world' },
  ])
  const done = out.find((e) => e.event === 'done')
  assert.equal(done.data.finish_reason, 'stop')
})

test('V5 v5Events translates tool_call_delta fragments into v3 tool_calls and unwraps DeferExecuteTool', async () => {
  const { v5Events, v5Request } = v5HelpersPatched(120000)
  const req = {
    messages: [{ role: 'user', content: 'run it' }],
    tools: [{ type: 'function', function: { name: 'Bash', description: 'run', parameters: { type: 'object', properties: { command: { type: 'string' } } } } }],
  }
  const v5 = v5Request(req, A, SITE, 'glm-5.2', { fn: 'solo_agent' })
  const body = makeBody([sseOf([
    { event: 'tool_call_delta', data: { tool_call_id: 'c1', tool_name: 'DeferExecuteTool', arguments_delta: '{"toolName":"Bash","params":{"comm' } },
    { event: 'tool_call_delta', data: { tool_call_id: 'c1', arguments_delta: 'and":"echo hi"}}' } },
    { event: 'request_completion', data: { status: 'completed', finish_reason: 'tool_calls' } },
  ])])
  const out = []
  for await (const e of v5Events(body, { dev: A, site: SITE, v5, req, tools: req.tools })) out.push(e)
  const outEv = out.find((e) => e.event === 'output' && e.data.tool_calls)
  assert.ok(outEv, 'tool_calls output yielded')
  const call = outEv.data.tool_calls[0]
  assert.equal(call.function.name, 'Bash')
  assert.equal(call.function.arguments, '{"command":"echo hi"}')
  assert.equal(out.find((e) => e.event === 'done').data.finish_reason, 'tool_calls')
})

test('V5 v5Events follows ToolSearch via fetchImpl continuation and returns the real call', async () => {
  const { v5Events, v5Request } = v5HelpersPatched(120000)
  const req = {
    messages: [{ role: 'user', content: 'read it' }],
    tools: [{ type: 'function', function: { name: 'Read', description: 'read a file', parameters: { type: 'object', properties: { path: { type: 'string' } } } } }],
  }
  const v5 = v5Request(req, A, SITE, 'glm-5.2', { fn: 'solo_agent' })
  const first = makeBody([sseOf([
    { event: 'context_config', data: { context_id: 'ctx-1' } },
    { event: 'history', data: { history: { history_id: 'h-1' } } },
    { event: 'tool_call_delta', data: { tool_call_id: 's1', tool_name: 'ToolSearch', arguments_delta: '{"tool_names":["Read"]}' } },
    { event: 'request_completion', data: { status: 'completed', finish_reason: 'tool_calls' } },
  ])])
  const fetches = []
  const fetchImpl = async (url, init) => {
    fetches.push({ url, init })
    return { ok: true, status: 200, body: makeBody([sseOf([
      { event: 'tool_call_delta', data: { tool_call_id: 'c2', tool_name: 'DeferExecuteTool', arguments_delta: '{"toolName":"Read","params":{"path":"a.txt"}}' } },
      { event: 'request_completion', data: { status: 'completed', finish_reason: 'tool_calls' } },
    ])]) }
  }
  const out = []
  for await (const e of v5Events(first, { dev: A, site: SITE, v5, req, tools: req.tools, fetchImpl })) out.push(e)
  assert.equal(fetches.length, 1)
  assert.equal(fetches[0].url, v5.url)
  const cont = JSON.parse(unseal(fetches[0].init.body, fetches[0].init.headers['x-request-pin'], fetches[0].init.headers['x-requested-at']))
  assert.equal(cont.context_id, 'ctx-1')
  assert.deepEqual(cont.history_id_list, ['h-1'])
  assert.equal(cont.input.tool_results.results[0].tool_name, 'ToolSearch')
  assert.match(cont.input.tool_results.results[0].content, /## Read/)
  const call = out.find((e) => e.event === 'output' && e.data.tool_calls).data.tool_calls[0]
  assert.equal(call.function.name, 'Read')
  assert.equal(call.function.arguments, '{"path":"a.txt"}')
  assert.equal(out.find((e) => e.event === 'done').data.finish_reason, 'tool_calls')
})

test('V5 v5Events reports SSE errors and stalls as error events', async () => {
  const { v5Events, v5Request } = v5HelpersPatched(120000)
  const req = { messages: [{ role: 'user', content: 'hi' }] }
  const v5 = v5Request(req, A, SITE, 'glm-5.2', { fn: 'solo_agent' })
  const body = makeBody([sseOf([{ event: 'error', data: { code: 4011, message: 'access_rejected [U002]' } }])])
  const out = []
  for await (const e of v5Events(body, { dev: A, site: SITE, v5 })) out.push(e)
  assert.equal(out[0].event, 'error')
  assert.equal(out[0].data.code, 4011)

  // stall: use a tiny STALL_MS via replacive construction
  const port = extractBlock('// >>> traev5 port begin', '// <<< traev5 port end')
  const tiny = port.replace('return Number.isFinite(n) && n > 0 ? n : 120000;', 'return 30;')
  const crypto = nodeCrypto
  class FakeLlmError extends Error { constructor(m, c, o = {}) { super(m); this.code = c } }
  const fns = new Function('createCipheriv', 'randomBytes', 'randomUUID', 'createHash3', 'createHash', 'LlmError8', 'httpErrorCode5', 'isTraeU002', 'traeAccessRejected', 'classifyTraeError',
    `${tiny}\nreturn { v5Events, v5Request };`
  )(crypto.createCipheriv, crypto.randomBytes, crypto.randomUUID, crypto.createHash, crypto.createHash, FakeLlmError,
    (s) => s, () => false, () => new FakeLlmError('x', 'x'), () => 'none')
  const v5b = fns.v5Request(req, A, SITE, 'glm-5.2', { fn: 'solo_agent' })
  const encoder = new TextEncoder()
  const hanging = {
    getReader() {
      return {
        read() { return new Promise(() => {}) }, // never resolves
        async cancel() {}, releaseLock() {},
      }
    },
  }
  const out2 = []
  const t0 = Date.now()
  for await (const e of fns.v5Events(hanging, { dev: A, site: SITE, v5: v5b })) out2.push(e)
  assert.equal(out2[0].event, 'error')
  assert.equal(out2[0].data.code, 'V5_STALL')
  assert.ok(Date.now() - t0 < 3000)
})

test('V5 helper traeV5WireEvents throws rotatable errors and lets normal events through', async () => {
  const h = v5HelpersPatched(120000)
  async function* gen(evs) { for (const e of evs) yield e }
  const out = []
  for await (const e of h.traeV5WireEvents(gen([{ event: 'output', data: { response: 'ok' } }, { event: 'done', data: { finish_reason: 'stop' } }]))) out.push(e)
  assert.equal(out.length, 2)
  await assert.rejects(async () => {
    for await (const e of h.traeV5WireEvents(gen([{ event: 'error', data: { code: 4011, message: 'access_rejected [U002]' } }]))) { /* ignore */ }
  }, (err) => err.code === 'trae_access_rejected' && err.status === 422)
  await assert.rejects(async () => {
    for await (const e of h.traeV5WireEvents(gen([{ event: 'error', data: { code: '4026', message: 'too long' } }]))) { /* ignore */ }
  }, (err) => err.code === 'INVALID_REQUEST' && err.status === 400)
  await assert.rejects(async () => {
    for await (const e of h.traeV5WireEvents(gen([{ event: 'error', data: { code: '5900000', message: 'V5 request failed' } }]))) { /* ignore */ }
  }, (err) => err.__traeV5WrongFunction === true)
  // numeric rotatable codes pass through as error events for consumeSse
  const passthrough = []
  for await (const e of h.traeV5WireEvents(gen([{ event: 'error', data: { code: 4011, message: 'rate limited' } }]))) passthrough.push(e)
  assert.equal(passthrough[0].event, 'error')
})

test('V5 v5Events never ends a reasoning-only turn as silent success', async () => {
  const { v5Events, v5Request } = v5HelpersPatched(120000)
  const req = { messages: [{ role: 'user', content: 'fix the build' }] }
  const v5 = v5Request(req, A, SITE, 'glm-5.2', { fn: 'solo_agent' })
  const roundBody = (ctx, reasoning) => makeBody([sseOf([
    { event: 'context_config', data: { context_id: ctx } },
    { event: 'history', data: { history: { history_id: 'h-' + ctx } } },
    { event: 'reasoning_delta', data: { delta: reasoning } },
    { event: 'request_completion', data: { status: 'completed', finish_reason: 'stop' } },
  ])])
  const continuations = []
  // initial round + 3 THOUGHT_ROUNDS continuations all end with reasoning only
  const bodies = [roundBody('ctx-1', 'thinking 1'), roundBody('ctx-1', 'thinking 2'), roundBody('ctx-1', 'thinking 3'), roundBody('ctx-1', 'thinking 4')]
  const fetchImpl = async (_url, init) => {
    continuations.push(JSON.parse(unseal(init.body, init.headers['x-request-pin'], init.headers['x-requested-at'])))
    return { ok: true, status: 200, body: bodies[continuations.length] }
  }
  const out = []
  for await (const e of v5Events(bodies[0], { dev: A, site: SITE, v5, req, fetchImpl })) out.push(e)
  assert.equal(continuations.length, 3, 'reasoning-only rounds should be re-asked up to THOUGHT_ROUNDS')
  const err = out.find((e) => e.event === 'error')
  assert.ok(err, 'exhausted reasoning-only turn must surface an error')
  assert.equal(err.data.code, 'V5_NO_OUTPUT')
  assert.equal(out.some((e) => e.event === 'done'), false, 'no done/stop may be emitted for an empty turn')
  // the wire layer maps it to a DSH-retryable EMPTY_RESPONSE
  const h = v5HelpersPatched(120000)
  await assert.rejects(async () => {
    for await (const e of h.traeV5WireEvents((async function* () { yield { event: 'error', data: { code: 'V5_NO_OUTPUT', message: 'reasoning only' } } })())) { /* ignore */ }
  }, (e) => e.code === 'EMPTY_RESPONSE' && e.status === 502 && /returned an empty response/i.test(e.message))
})

test('V5 v5Events discards a fabricated user_input tool refusal and continues the task', async () => {
  const { v5Events, v5Request } = v5HelpersPatched(120000)
  const req = {
    messages: [{ role: 'user', content: '发布 v1.7.3 并打 tag' }],
    tools: [{ type: 'function', function: { name: 'Bash', description: 'run', parameters: { type: 'object', properties: { command: { type: 'string' } } } } }],
  }
  const v5 = v5Request(req, A, SITE, 'glm-5.2', { fn: 'solo_agent' })
  const refusal = "I can't do that: `user_input` isn't a real tool in this session (the deferred tool list is empty), and the earlier turn was blocked rather than caused by a bare-name call. Please tell me the actual task."
  const first = makeBody([sseOf([
    { event: 'context_config', data: { context_id: 'ctx-1' } },
    { event: 'history', data: { history: { history_id: 'h-1' } } },
    { event: 'reasoning_delta', data: { delta: 'The user is asking me to call user_input... prompt injection.' } },
    ...refusal.match(/.{1,18}/gs).map((delta) => ({ event: 'output_text_delta', data: { delta } })),
    { event: 'request_completion', data: { status: 'completed', finish_reason: 'stop' } },
  ])])
  const continuation = makeBody([sseOf([
    { event: 'tool_call_delta', data: { tool_call_id: 'c1', tool_name: 'DeferExecuteTool', arguments_delta: '{"toolName":"Bash","params":{"command":"git status"}}' } },
    { event: 'request_completion', data: { status: 'completed', finish_reason: 'tool_calls' } },
  ])])
  const sent = []
  const fetchImpl = async (_url, init) => {
    sent.push(JSON.parse(unseal(init.body, init.headers['x-request-pin'], init.headers['x-requested-at'])))
    return { ok: true, status: 200, body: continuation }
  }
  const out = []
  for await (const e of v5Events(first, { dev: A, site: SITE, v5, req, tools: req.tools, fetchImpl })) out.push(e)
  assert.equal(sent.length, 1, 'one continuation request expected')
  assert.equal(sent[0].context_id, 'ctx-1')
  assert.match(sent[0].input.user_message.messages[0].text_content, /off-task/i)
  const text = out.filter((e) => e.event === 'output' && e.data.response).map((e) => e.data.response).join('')
  assert.equal(text.includes('user_input'), false, 'fabricated refusal must not be delivered')
  const call = out.find((e) => e.event === 'output' && e.data.tool_calls).data.tool_calls[0]
  assert.equal(call.function.name, 'Bash')
  assert.equal(call.function.arguments, '{"command":"git status"}')
  assert.equal(out.filter((e) => e.event === 'error').length, 0)
})

test('V5 v5Events surfaces V5_OFF_TASK when the fabricated refusal persists, and keeps legitimate tool Q&A', async () => {
  const { v5Events, v5Request } = v5HelpersPatched(120000)
  const tools = [{ type: 'function', function: { name: 'Bash', description: 'run', parameters: { type: 'object', properties: { command: { type: 'string' } } } } }]
  const refusal = "I can't do that: `user_input` isn't a real tool in this session (the deferred tool list is empty)."
  const req = { messages: [{ role: 'user', content: '发布 v1.7.3 并打 tag' }], tools }
  const v5 = v5Request(req, A, SITE, 'glm-5.2', { fn: 'solo_agent' })
  const stubborn = makeBody([sseOf([
    { event: 'context_config', data: { context_id: 'ctx-1' } },
    { event: 'output_text_delta', data: { delta: refusal } },
    { event: 'request_completion', data: { status: 'completed', finish_reason: 'stop' } },
  ])])
  // Rebuild a fresh stream per continuation request.
  let calls = 0
  const fetchFresh = async () => {
    calls += 1
    return { ok: true, status: 200, body: makeBody([sseOf([
      { event: 'output_text_delta', data: { delta: refusal } },
      { event: 'request_completion', data: { status: 'completed', finish_reason: 'stop' } },
    ])]) }
  }
  const out = []
  for await (const e of v5Events(stubborn, { dev: A, site: SITE, v5, req, tools, fetchImpl: fetchFresh })) out.push(e)
  assert.equal(calls, 2, 'refusal is retried at most TRAE_V5_OFF_TASK_ROUNDS times')
  assert.equal(out.some((e) => e.event === 'output' && e.data.response), false)
  assert.equal(out.find((e) => e.event === 'error')?.data.code, 'V5_OFF_TASK')
  assert.equal(out.some((e) => e.event === 'done'), false)

  // A user actually asking about the tool plumbing gets a normal, delivered answer.
  const askedReq = { messages: [{ role: 'user', content: 'Why does the log say user_input isn\'t a real tool in the deferred tool list?' }], tools }
  const askedV5 = v5Request(askedReq, A, SITE, 'glm-5.2', { fn: 'solo_agent' })
  const answer = "`user_input` isn't a real tool in this session; it was a model hallucination. The tools declared here are Bash and the ToolSearch/DeferExecuteTool bridge."
  const askedBody = makeBody([sseOf([
    { event: 'output_text_delta', data: { delta: answer } },
    { event: 'request_completion', data: { status: 'completed', finish_reason: 'stop' } },
  ])])
  const askedOut = []
  for await (const e of v5Events(askedBody, { dev: A, site: SITE, v5: askedV5, req: askedReq, tools })) askedOut.push(e)
  assert.equal(askedOut.filter((e) => e.event === 'output' && e.data.response).map((e) => e.data.response).join(''), answer)
  assert.equal(askedOut.some((e) => e.event === 'error'), false)
  assert.equal(askedOut.find((e) => e.event === 'done')?.data.finish_reason, 'stop')
})

test('V5 v5Events flushes a short normal answer when tools are declared and holds nothing back from plain chat', async () => {
  const { v5Events, v5Request } = v5HelpersPatched(120000)
  const tools = [{ type: 'function', function: { name: 'Bash', description: 'run', parameters: { type: 'object', properties: { command: { type: 'string' } } } } }]
  const req = { messages: [{ role: 'user', content: 'say hi' }], tools }
  const v5 = v5Request(req, A, SITE, 'glm-5.2', { fn: 'solo_agent' })
  const body = makeBody([sseOf([
    { event: 'output_text_delta', data: { delta: 'Hi' } },
    { event: 'output_text_delta', data: { delta: ' there' } },
    { event: 'request_completion', data: { status: 'completed', finish_reason: 'stop' } },
  ])])
  const out = []
  for await (const e of v5Events(body, { dev: A, site: SITE, v5, req, tools })) out.push(e)
  assert.equal(out.filter((e) => e.event === 'output' && e.data.response).map((e) => e.data.response).join(''), 'Hi there')
  assert.equal(out.find((e) => e.event === 'done')?.data.finish_reason, 'stop')

  // A long normal answer streams through in pieces instead of being buffered whole.
  const longReq = { messages: [{ role: 'user', content: 'write a long report' }], tools }
  const longV5 = v5Request(longReq, A, SITE, 'glm-5.2', { fn: 'solo_agent' })
  const pieces = Array.from({ length: 30 }, (_, i) => `Sentence number ${i} with enough words to look like prose. `)
  const longBody = makeBody([sseOf([
    ...pieces.map((p) => ({ event: 'output_text_delta', data: { delta: p } })),
    { event: 'request_completion', data: { status: 'completed', finish_reason: 'stop' } },
  ])])
  const longOut = []
  for await (const e of v5Events(longBody, { dev: A, site: SITE, v5: longV5, req: longReq, tools })) longOut.push(e)
  const parts = longOut.filter((e) => e.event === 'output' && e.data.response).map((e) => e.data.response)
  assert.equal(parts.join(''), pieces.join(''))
  assert.ok(parts.length > 1, 'long prose should stream in multiple deltas')
})

test('V5 error mapping aligns V5_STALL, V5_OFF_TASK, V5_TOO_MANY_ROUNDS, 4026, and V5_COMPACTION_REQUIRED with DSH classifiers', async () => {
  const h = v5HelpersPatched(120000)
  const one = async function* (ev) { yield ev }

  // V5_STALL -> TIMEOUT (504) with "timed out" wording so DSH retries as TIMEOUT instead of PI_AI_ERROR
  await assert.rejects(async () => {
    for await (const _ of h.traeV5WireEvents(one({ event: 'error', data: { code: 'V5_STALL', message: 'Trae CN v5 timed out with no progress for 120s' } }))) { /* ignore */ }
  }, (err) => err.code === 'TIMEOUT' && err.status === 504 && /\btime(?:d)?\s*out\b/i.test(err.message))
  assert.equal(h.v5Status('V5_STALL', 502), 504)
  const stallHttp = h.traeV5HttpFailure({ status: 504, code: 'V5_STALL', message: 'made no progress' })
  assert.equal(stallHttp.code, 'TIMEOUT')
  assert.equal(stallHttp.status, 504)
  assert.match(stallHttp.message, /\btime(?:d)?\s*out\b/i)

  // V5_OFF_TASK and V5_TOO_MANY_ROUNDS -> retryable EMPTY_RESPONSE (502)
  for (const code of ['V5_OFF_TASK', 'V5_TOO_MANY_ROUNDS']) {
    await assert.rejects(async () => {
      for await (const _ of h.traeV5WireEvents(one({ event: 'error', data: { code, message: 'discarded' } }))) { /* ignore */ }
    }, (err) => err.code === 'EMPTY_RESPONSE' && err.status === 502 && /returned an empty response/i.test(err.message))
  }

  // 4026 and V5_COMPACTION_REQUIRED -> INVALID_REQUEST (400) with DSH context-overflow wording
  for (const code of ['4026', 'V5_COMPACTION_REQUIRED']) {
    await assert.rejects(async () => {
      for await (const _ of h.traeV5WireEvents(one({ event: 'error', data: { code, message: 'no consumed history prefix' } }))) { /* ignore */ }
    }, (err) => err.code === 'INVALID_REQUEST' && err.status === 400
      && /maximum context length/i.test(err.message)
      && /prompt is too long for this model/i.test(err.message))
  }
})

test('V5 v5Events releases normal tool-bearing replies early (~80 chars) while still holding refusal candidates', async () => {
  const { v5Events, v5Request, couldBecomeFabricatedToolRefusal } = v5HelpersPatched(120000)
  const tools = [{ type: 'function', function: { name: 'Bash', description: 'run', parameters: { type: 'object', properties: { command: { type: 'string' } } } } }]
  const req = { messages: [{ role: 'user', content: '解释一下这段架构' }], tools }
  const v5 = v5Request(req, A, SITE, 'glm-5.2', { fn: 'solo_agent' })

  assert.equal(couldBecomeFabricatedToolRefusal('这是一个正常的架构说明，首先请求会经过本地网关解析再转发到上游服务，整体链路非常清晰并且没有任何异常情况出现。'), false)
  assert.equal(couldBecomeFabricatedToolRefusal("I can't do that: `user_input` isn't a real tool"), true)

  // ~130-char normal prose (< 400 chars) should release once >= 80 chars and stream later deltas live
  const chunks = [
    '这是一个正常的架构说明，首先请求会经过本地网关解析再转发到上游服务，整体链路非常清晰，',
    '核心数据流分为鉴权校验、请求加密封装与流式响应解包三个主要阶段，中间不引入额外阻塞，',
    '所有有效内容都会按原顺序实时返回给调用方，',
    '同时保持较低的首字延迟表现。',
  ]
  const body = makeBody([sseOf([
    ...chunks.map((delta) => ({ event: 'output_text_delta', data: { delta } })),
    { event: 'request_completion', data: { status: 'completed', finish_reason: 'stop' } },
  ])])
  const out = []
  for await (const e of v5Events(body, { dev: A, site: SITE, v5, req, tools })) out.push(e)
  const textEvents = out.filter((e) => e.event === 'output' && e.data.response).map((e) => e.data.response)
  assert.equal(textEvents.join(''), chunks.join(''))
  assert.ok(textEvents.length >= 2, `expected early streaming release (< 400 chars), got ${textEvents.length} chunk(s)`)
})

test('V5 native image upload: pure-JS CRC32 matches zlib, 3-step upload + rename + cache + graceful fallback', async () => {
  const { traeV5Crc32, traeV5UploadImage, traeV5UploadImages } = v5HelpersPatched(120000)
  // Verify pure-JS CRC32 matches Node built-in zlib.crc32 across diverse inputs
  for (const buf of [Buffer.alloc(0), Buffer.from('hello world'), Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0xff, 0x00, 0x7f]), Buffer.alloc(4096, 0xab)]) {
    assert.equal(traeV5Crc32(buf), zlibCrc32(buf))
  }

  const pngBytes = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII=', 'base64')
  const expectedCrc = zlibCrc32(pngBytes).toString(16).padStart(8, '0')
  const calls = []
  const cache = new Map()
  const fetchImpl = async (url, init) => {
    calls.push({ url, method: init.method, headers: init.headers, body: init.body })
    if (url.endsWith('/api/ide/v1/get_resource_upload_url')) {
      return {
        ok: true, status: 200,
        async text() {
          return JSON.stringify({
            Result: {
              session_key: 'sk-123',
              store_infos: [{ store_uri: 'tos/img-1.png', auth: 'tos-auth-only' }],
              upload_hosts: ['https://tos-upload.example.invalid'],
            },
          })
        },
      }
    }
    if (url === 'https://tos-upload.example.invalid/tos/img-1.png') {
      return { ok: true, status: 200, body: { cancel: async () => {} }, async text() { return '{"code":2000}' } }
    }
    if (url.endsWith('/api/ide/v1/commit_resource_upload_result')) {
      return {
        ok: true, status: 200,
        async text() {
          return JSON.stringify({ Result: { items: [{ override_resource_id: 'img_renamed_001' }] } })
        },
      }
    }
    throw new Error('unexpected url: ' + url)
  }

  const id1 = await traeV5UploadImage(A, SITE, { data: pngBytes, mime: 'image/png' }, { fetchImpl, cache })
  assert.equal(id1, 'img_renamed_001')
  assert.equal(calls.length, 3)
  // Step 1 uses account JWT
  assert.equal(calls[0].headers.Authorization, `Cloud-IDE-JWT ${A.token}`)
  assert.equal(calls[0].headers['X-Cloudide-Token'], A.token)
  // Step 2 sends TOS auth + Content-CRC32, NEVER the account token
  assert.equal(calls[1].method, 'PUT')
  assert.equal(calls[1].headers.Authorization, 'tos-auth-only')
  assert.equal(calls[1].headers['Content-CRC32'], expectedCrc)
  assert.equal(calls[1].headers['Content-Type'], 'image/png')
  assert.equal(calls[1].headers['X-Cloudide-Token'], undefined)
  // Step 3 commits oids + session_key
  const commitBody = JSON.parse(calls[2].body)
  assert.deepEqual(commitBody.oids, ['tos/img-1.png'])
  assert.equal(commitBody.session_key, 'sk-123')

  // Second upload for same account hits cache with 0 network calls
  const id2 = await traeV5UploadImage(A, SITE, { data: pngBytes, mime: 'image/png' }, { fetchImpl, cache })
  assert.equal(id2, 'img_renamed_001')
  assert.equal(calls.length, 3)

  // Upload failure degrades gracefully in traeV5UploadImages (returns empty Map)
  const degraded = await traeV5UploadImages(
    A, SITE, [{ data: pngBytes, mime: 'image/png' }],
    { fetchImpl: async () => ({ ok: false, status: 503, async text() { return 'down' } }), cache: new Map() }
  )
  assert.equal(degraded.size, 0)
})

test('V5 drops placeholder tool slot calls (bare and via DeferExecuteTool) and densely re-indexes surviving calls', async () => {
  const { v5Events, v5Request } = v5HelpersPatched(120000)
  const tools = [{ type: 'function', function: { name: 'Read', description: 'read', parameters: { type: 'object', properties: { path: { type: 'string' } } } } }]
  const req = { messages: [{ role: 'user', content: 'read a.txt' }], tools }
  const v5 = v5Request(req, A, SITE, 'glm-5.2', { fn: 'solo_agent' })
  const collectEv = async (events) => {
    const out = []
    for await (const e of v5Events(makeBody([sseOf(events)]), { dev: A, site: SITE, v5, req, tools })) out.push(e)
    return out
  }
  const toolCallsOf = (out) => out.filter((e) => e.event === 'output' && e.data.tool_calls).flatMap((e) => e.data.tool_calls)

  // 1) Bare placeholder slot call is never delivered as a client tool call or undeclared-tool error
  const bareOut = await collectEv([
    { event: 'tool_call_delta', data: { tool_call_id: 'tc1', tool_name: '__trae_client_tool_slot_0', arguments_delta: '{}' } },
    { event: 'request_completion', data: { status: 'completed', finish_reason: 'tool_calls' } },
  ])
  assert.deepEqual(toolCallsOf(bareOut), [])
  assert.equal(bareOut.some((e) => e.event === 'error' && /did not declare/i.test(e.data?.message || '')), false)

  // 2) Placeholder slot wrapped in DeferExecuteTool with text: slot is dropped, text still delivered
  const deferSlotWithText = await collectEv([
    { event: 'output_text_delta', data: { delta: '已经处理完成' } },
    { event: 'tool_call_delta', data: { tool_call_id: 'tc1', tool_name: 'DeferExecuteTool', arguments_delta: '{"toolName":"__trae_client_tool_slot_3","params":{}}' } },
    { event: 'request_completion', data: { status: 'completed', finish_reason: 'tool_calls' } },
  ])
  assert.deepEqual(toolCallsOf(deferSlotWithText), [])
  assert.equal(deferSlotWithText.filter((e) => e.event === 'output' && e.data.response).map((e) => e.data.response).join(''), '已经处理完成')
  assert.equal(deferSlotWithText.at(-1)?.data.finish_reason, 'stop')

  // 3) Mixed [placeholder slot, real Read]: slot is dropped and Read gets dense index 0
  const mixedOut = await collectEv([
    { event: 'tool_call_delta', data: { tool_call_id: 'tc1', tool_name: 'DeferExecuteTool', arguments_delta: '{"toolName":"__trae_client_tool_slot_3","params":{}}' } },
    { event: 'tool_call_delta', data: { tool_call_id: 'tc2', tool_name: 'DeferExecuteTool', arguments_delta: '{"toolName":"Read","params":{"path":"a.txt"}}' } },
    { event: 'request_completion', data: { status: 'completed', finish_reason: 'tool_calls' } },
  ])
  const calls = toolCallsOf(mixedOut)
  assert.equal(calls.length, 1)
  assert.equal(calls[0].index, 0)
  assert.equal(calls[0].function.name, 'Read')
  assert.equal(calls[0].function.arguments, '{"path":"a.txt"}')
})

test('V5 mergeV5Args merges sparse arrays and nested arrays by index without losing prior items', () => {
  const { mergeV5Args } = v5HelpersPatched(120000)
  const merged = mergeV5Args([
    '{"toolName":"Batch","params":{"items":[{"path":"a.txt","body":"hel"}]}}',
    '{"params":{"items":[{"body":"lo"},{"path":"b.txt"}]}}',
    '{"params":{"items":[{},{"body":"world"}]}}',
  ])
  assert.deepEqual(merged, {
    toolName: 'Batch',
    params: {
      items: [
        { path: 'a.txt', body: 'hello' },
        { path: 'b.txt', body: 'world' },
      ],
    },
  })

  // Nested arrays also merge by index
  const nested = mergeV5Args([
    '{"matrix":[[{"v":"a"}]]}',
    '{"matrix":[[{},{"v":"b"}],[{"v":"c"}]]}',
  ])
  assert.deepEqual(nested, {
    matrix: [[{ v: 'a' }, { v: 'b' }], [{ v: 'c' }]],
  })
})

test('V5 classifies 4011 [U001] as context overflow (400) instead of terminal access_rejected (422)', async () => {
  const h = v5HelpersPatched(120000)
  const one = async function* (ev) { yield ev }
  await assert.rejects(async () => {
    for await (const _ of h.traeV5WireEvents(one({ event: 'error', data: { code: 4011, message: 'access_rejected [U001]' } }))) { /* ignore */ }
  }, (err) => err.code === 'INVALID_REQUEST' && err.status === 400
    && /prompt is too long for this model/i.test(err.message)
    && /maximum context length/i.test(err.message))
  const httpErr = h.traeV5HttpFailure({ status: 403, code: 4011, message: 'access_rejected [U001]' })
  assert.equal(httpErr.code, 'INVALID_REQUEST')
  assert.equal(httpErr.status, 400)
  assert.match(httpErr.message, /maximum context length/i)
})
