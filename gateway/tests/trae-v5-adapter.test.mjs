// End-to-end: TraeAdapter V5 branch with a mocked fetch → sealed v5 request → v3-style events → consumeSse chunks.
import assert from 'node:assert/strict'
import { createDecipheriv, createHash, randomBytes, randomUUID } from 'node:crypto'
import * as nodeCrypto from 'node:crypto'
import fs from 'node:fs'
import test from 'node:test'

// Path relative to this test file (tests/ -> ../vendor; gateway/tests/ -> ../vendor).
const pack = fs.readFileSync(new URL('../vendor/channel-pack/pack.js', import.meta.url), 'utf8')
const BASE_KEY = Buffer.from('6195f24ca4d430f8a4833de7db8dac37d148a084e7464a351ffa68585c16b955', 'hex')

function findStart(marker) {
  const i = pack.indexOf(marker)
  assert.notEqual(i, -1, `missing marker: ${marker}`)
  return i
}
function extractBalanced(startIdx) {
  const open = pack.indexOf('{', startIdx)
  let depth = 0
  for (let i = open; i < pack.length; i += 1) {
    if (pack[i] === '{') depth += 1
    else if (pack[i] === '}') depth -= 1
    if (depth === 0) return pack.slice(startIdx, i + 1)
  }
  throw new Error('unterminated at ' + startIdx)
}
function extractFunction(name) {
  const asyncStart = pack.indexOf(`async function ${name}(`)
  const syncStart = pack.indexOf(`function ${name}(`)
  let start = asyncStart !== -1 && (syncStart === -1 || asyncStart < syncStart) ? asyncStart : syncStart
  // skip function declarations nested inside another function? none of our names are nested.
  assert.notEqual(start, -1, `${name} must exist`)
  // for "function X(" inside comments or strings, verify the declaration line looks like code
  return extractBalanced(start)
}
function tryExtract(name) {
  try { return extractFunction(name) } catch { return '' }
}

function makeSseResponse(chunks) {
  const encoder = new TextEncoder()
  let idx = 0
  return {
    ok: true, status: 200,
    headers: new Headers({ 'content-type': 'text/event-stream' }),
    body: { getReader() { return { async read() { if (idx >= chunks.length) return { done: true, value: undefined }; return { done: false, value: encoder.encode(chunks[idx++]) } }, async cancel() {}, releaseLock() {} } } },
  }
}
function makeErrorResponse(status, body, ct = 'application/json') {
  return { ok: false, status, headers: new Headers({ 'content-type': ct }), async text() { return body }, body: { cancel() {} } }
}

function buildHarness({ fetchImpl, productOverride = {}, resolveCredential, accountPool, refresh }) {
  class FakeLlmAdapter {}
  class FakeLlmError extends Error {
    constructor(message, code, opts = {}) { super(message); this.code = code; this.status = opts.status; if (opts.cause) this.cause = opts.cause }
  }
  class FakeCatalogGate { async run(fn) { return fn() } }
  const parts = [
    'var SESSION_DEAD_MARKERS = ["login", "token 失效", "token invalid", "token expired", "invalid token", "session", "unauthorized", "401"];',
    'var SESSION_DEAD_EXPLICIT_MARKERS = ["token 失效", "token invalid", "token expired", "invalid token", "unauthorized", "not logged in", "please login", "请先登录"];',
    'var TRAE_SESSION_DEAD_CODES = new Set([1001, 20101]);',
    'var PLAN_LIMIT_MARKERS = [\'"code":1005\', "1005"];',
    'var QUOTA_EXCEEDED_MARKERS = ["4008", \'"code":4008\', "quota", "exceeded the quota"];',
    'var TRAE_RATE_LIMIT_FALLBACK_MS = 36e5;',
    'var TRAE_MAX_ROTATE = 3;',
    'var TRAE_ROTATABLE_STREAM_ERROR = "TRAE_ROTATABLE_STREAM_ERROR";',
    'var TRAE_ROTATABLE_RATE_LIMIT = "TRAE_ROTATABLE_RATE_LIMIT";',
    'var TRAE_ROTATABLE_AUTH_ERROR = "TRAE_ROTATABLE_AUTH_ERROR";',
    'var TRAE_MACHINE_ID_ROTATE_EVERY = 4;',
    'var TRAE_MAX_CONTEXT_TOKENS = 1e6;',
    'var TRAE_DEFAULT_MODEL = "glm-5.2";',
    'var TRAE_FUNCTION = "solo_work_lite";',
    extractFunction('isTraeSessionDeadError'),
    extractFunction('isTraeU002'),
    extractFunction('traeAccessRejected'),
    extractFunction('classifyTraeError'),
    extractFunction('shouldRotateTraeAccount'),
    extractFunction('recordsTraeRateLimit'),
    extractFunction('isTraeTerminalError'),
    extractFunction('isRotatableStreamError'),
    extractFunction('errorDetail5'),
    extractFunction('httpErrorCode5'),
    extractFunction('traeStreamErrorMessage'),
    extractFunction('isTransportError5'),
    extractFunction('errorMessage5'),
    extractFunction('normalizeTraeToolCalls'),
    extractFunction('parseTraeSSELine'),
    extractFunction('hasUsableToolName'),
    extractFunction('normalizeToolArguments'),
    extractFunction('transformToSOLOBody'),
    extractFunction('transformSOLOMessage'),
    extractFunction('normalizeToolChoice'),
    extractFunction('normalizeTools'),
    extractFunction('resolveEmptyResponseReason'),
    extractFunction('readWithIdleTimeout'),
    // the V5 port block (all helpers are module-scope functions/vars in the original)
    pack.slice(pack.indexOf('// >>> traev5 port begin'), pack.indexOf('// <<< traev5 port end') + '// <<< traev5 port end'.length),
    extractBalanced(pack.indexOf('var TraeAdapter = class extends LlmAdapter5 {')),
  ].join('\n')
  const ledger = []
  const TraeAdapter = new Function(
    'LlmAdapter5', 'LlmError8', 'LlmError', 'RemoteCatalogGate', 'TRAE', 'isTraeExpired', 'reportLedgerAccount',
    'clampTraeMaxTokens', 'traeMaxModeFields', 'traeSOLOHeaders', 'isReasoningLoopGuardEnabled',
    'createBlankReasoningSuppressor', 'resolveFirstTokenTimeoutMs5', 'resolveChunkTimeoutMs5', 'readWithIdleTimeout',
    'splitThinkTaggedContent', 'stripBareThinkCloseTagIfEnabled', 'stripCourseLeakIfEnabled', 'isTruncatedArguments',
    'isProseTruncatedByStopString', 'EMPTY_RESPONSE_CODE', 'stripCourseLeakFromHistoryContent', 'ToolCallId5',
    'readImage', 'collectImages4', 'serializeTraeMessages',
    'createCipheriv', 'createHash3', 'randomBytes', 'randomUUID',
    `${parts}
     serializeTraeMessages = (messages) => messages;
     return TraeAdapter;`
  )(
    FakeLlmAdapter, FakeLlmError, FakeLlmError, FakeCatalogGate,
    { id: 'trae', displayName: 'TRAE', agentHost: 'https://trae.example.invalid', appId: 'app', function: 'solo_work_lite', channels: ['solo_work_lite', 'chat_v3'], fallbackModels: [], fallbackMaxOutputTokens: 32000, maxMode: false, v5: { billingHost: 'https://api5-normal.mchost.guru', enabled: true }, ...productOverride },
    () => false, (provider, accountId) => ledger.push({ provider, accountId }),
    (v) => v, () => ({}), (cred) => ({ Authorization: `Bearer ${cred.access_token}` }),
    () => false, () => { let a = ''; return { feed: (s) => { a += s; return s }, text: () => a } },
    () => 5000, () => 5000, async (reader) => reader.read(),
    () => undefined, (s) => s, (s) => s, () => false, () => false, 'EMPTY_RESPONSE', (_r, c) => c, (id) => id,
    async () => undefined,
    (content, refs) => {},
    (messages) => messages,
    nodeCrypto.createCipheriv, nodeCrypto.createHash, nodeCrypto.randomBytes, nodeCrypto.randomUUID,
  )
  const adapter = new TraeAdapter({ fetchImpl, accountPool, resolveCredential: resolveCredential ?? (async () => ({ access_token: 'jwt-1', uid: 'u-1', device_id: '123456789012345', machine_id: 'ab'.repeat(32) })), refresh: refresh ?? (async () => {}), readImage: async () => undefined })
  return { adapter, FakeLlmError, ledger }
}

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
const sse = (events) => events.map((e) => `event: ${e.event}\ndata: ${JSON.stringify(e.data)}\n\n`).join('')

async function collect(adapter, options) {
  const chunks = []
  for await (const c of adapter.stream(options)) chunks.push(c)
  return chunks
}

test('adapter.stream on a V5 product posts a sealed v5/generate request and maps text through consumeSse', async () => {
  const calls = []
  const fetchImpl = async (url, init) => {
    calls.push({ url, init })
    return makeSseResponse([sse([
      { event: 'context_config', data: { context_id: 'ctx' } },
      { event: 'output_text_delta', data: { delta: '你好，我是 TRAE' } },
      { event: 'token_usage', data: { prompt_tokens: 12, completion_tokens: 5 } },
      { event: 'request_completion', data: { status: 'completed', finish_reason: 'stop' } },
    ])])
  }
  const { adapter } = buildHarness({ fetchImpl })
  const chunks = await collect(adapter, { model: 'glm-5.2', messages: [{ role: 'user', content: 'hi' }], signal: new AbortController().signal })
  assert.equal(calls.length, 1)
  assert.equal(calls[0].url, 'https://api5-normal.mchost.guru/api/agent/v5/generate')
  const headers = calls[0].init.headers
  assert.equal(headers.get('Authorization') ?? headers.get('authorization'), 'Cloud-IDE-JWT jwt-1')
  assert.equal(headers.get('x-app-id'), 'app')
  assert.equal(headers.get('app-version'), '3.4.44')
  assert.equal(headers.get('x-ide-version-code'), '20261222')
  assert.equal(headers.get('x-machine-id'), 'ab'.repeat(32))
  assert.equal(headers.get('x-device-id'), '123456789012345')
  const opened = JSON.parse(unseal(calls[0].init.body, headers.get('x-request-pin'), headers.get('x-requested-at')))
  assert.equal(calls[0].init.headers.get('x-requested-at-ms').length >= 13, true)
  assert.equal(opened.run_context.agent.model_name, 'glm-5.2')
  assert.equal(opened.run_context.agent.agent_type, 'solo_agent')
  assert.deepEqual(opened.input.user_message.messages[0].type, 'text')
  const text = chunks.filter((c) => c.type === 'text-delta').map((c) => c.text).join('')
  assert.equal(text, '你好，我是 TRAE')
  const finish = chunks.find((c) => c.type === 'finish')
  assert.deepEqual(finish.reason, { kind: 'stop' })
  assert.ok(chunks.some((c) => c.type === 'usage' && c.usage.inputTokens === 12 && c.usage.outputTokens === 5))
})

test('adapter.stream V5 falls back to a second function on 5900000 and unwraps tool calls', async () => {
  const calls = []
  const fetchImpl = async (url, init) => {
    const opened = JSON.parse(unseal(init.body, init.headers.get('x-request-pin'), init.headers.get('x-requested-at')))
    calls.push(opened.run_context.agent.agent_type)
    if (opened.run_context.agent.agent_type === 'solo_agent') {
      return makeErrorResponse(500, JSON.stringify({ code: 5900000, message: 'V5 request failed' }))
    }
    return makeSseResponse([sse([
      { event: 'tool_call_delta', data: { tool_call_id: 'c9', tool_name: 'DeferExecuteTool', arguments_delta: '{"toolName":"Read","params":{"path":"x.txt"}}' } },
      { event: 'request_completion', data: { status: 'completed', finish_reason: 'tool_calls' } },
    ])])
  }
  const { adapter } = buildHarness({ fetchImpl, productOverride: { channels: ['solo_work_lite'] } })
  const tool = { name: 'Read', description: 'read', parameters: { type: 'object', properties: { path: { type: 'string' } } } }
  const chunks = await collect(adapter, { model: 'glm-5.2', messages: [{ role: 'user', content: 'read x' }], tools: [tool] })
  assert.deepEqual(calls, ['solo_agent', 'solo_work_lite'])
  const end = chunks.find((c) => c.type === 'block-end' && c.block.type === 'tool-call')
  assert.ok(end, 'tool-call block-end expected')
  assert.equal(end.block.name, 'Read')
  assert.equal(end.block.arguments, '{"path":"x.txt"}')
  const finish = chunks.find((c) => c.type === 'finish')
  assert.deepEqual(finish.reason, { kind: 'tool-calls' })
})

test('adapter.stream V5 404 on v5/generate falls back to the v3 path', async () => {
  const calls = []
  const fetchImpl = async (url) => {
    calls.push(url)
    if (url.includes('/v5/generate')) return makeErrorResponse(404, 'not found')
    return makeSseResponse([sse([
      { event: 'output', data: { response: 'v3 answer' } },
      { event: 'done', data: { finish_reason: 'stop' } },
    ])])
  }
  const { adapter } = buildHarness({ fetchImpl })
  const chunks = await collect(adapter, { model: 'glm-5.2', messages: [{ role: 'user', content: 'hi' }] })
  assert.equal(calls[0], 'https://api5-normal.mchost.guru/api/agent/v5/generate')
  assert.equal(calls[1], 'https://trae.example.invalid/api/agent/v3/llm_utils_chat')
  const text = chunks.filter((c) => c.type === 'text-delta').map((c) => c.text).join('')
  assert.equal(text, 'v3 answer')
})

test('adapter.stream V5 4011 access_rejected is terminal with code trae_access_rejected', async () => {
  let count = 0
  const fetchImpl = async () => { count++; return makeErrorResponse(403, JSON.stringify({ code: 4011, message: 'access_rejected [U002]' })) }
  const { adapter } = buildHarness({ fetchImpl })
  await assert.rejects(() => collect(adapter, { model: 'glm-5.2', messages: [{ role: 'user', content: 'hi' }] }), (err) => err.code === 'trae_access_rejected' && err.status === 422)
  assert.equal(count, 1)
})

test('adapter.stream V5 without v5 product config keeps the v3 path (existing tests unaffected)', async () => {
  const calls = []
  const fetchImpl = async (url) => {
    calls.push(url)
    return makeSseResponse([sse([
      { event: 'output', data: { response: 'legacy' } },
      { event: 'done', data: { finish_reason: 'stop' } },
    ])])
  }
  const { adapter } = buildHarness({ fetchImpl, productOverride: { v5: undefined } })
  const chunks = await collect(adapter, { model: 'glm-5.2', messages: [{ role: 'user', content: 'hi' }] })
  assert.equal(calls[0], 'https://trae.example.invalid/api/agent/v3/llm_utils_chat')
  assert.equal(chunks.filter((c) => c.type === 'text-delta').map((c) => c.text).join(''), 'legacy')
})

test('adapter.stream V5 preserves historical assistant tool_calls and tool schemas without in-place SOLO mutation', async () => {
  const openedBodies = []
  const fetchImpl = async (_url, init) => {
    openedBodies.push(JSON.parse(unseal(init.body, init.headers.get('x-request-pin'), init.headers.get('x-requested-at'))))
    return makeSseResponse([sse([
      { event: 'output_text_delta', data: { delta: 'history intact' } },
      { event: 'request_completion', data: { status: 'completed', finish_reason: 'stop' } },
    ])])
  }
  const { adapter } = buildHarness({ fetchImpl })
  const tool = { name: 'Read', description: 'read a file', parameters: { type: 'object', properties: { path: { type: 'string' } } } }
  const messages = [
    { role: 'user', content: 'inspect a.txt' },
    { role: 'assistant', content: null, tool_calls: [{ id: 'call_hist_1', type: 'function', function: { name: 'Read', arguments: '{"path":"a.txt"}' } }] },
    { role: 'tool', tool_call_id: 'call_hist_1', content: 'hello from a.txt' },
  ]
  const chunks = await collect(adapter, { model: 'deepseek-v4.1-flash-1214', messages, tools: [tool] })
  assert.equal(chunks.filter((c) => c.type === 'text-delta').map((c) => c.text).join(''), 'history intact')
  assert.equal(openedBodies.length, 1)
  const prompt = openedBodies[0].input.user_message.messages[0].text_content
  assert.match(prompt, /\[Assistant called tool Read \(call_id=call_hist_1\) with arguments: \{"path":"a\.txt"\}\]/)
  assert.match(prompt, /Tool result \(call_id=call_hist_1, name=Read\):/)
  assert.match(prompt, /"params":\{"path":"\.\.\."\}/)
  // Caller's message and tool objects remain untouched.
  assert.equal(messages[1].tool_calls[0].function.name, 'Read')
  assert.equal(typeof tool.parameters, 'object')
})

test('adapter.stream V5 rotates to another account and recovers seamlessly on an empty completed turn', async () => {
  const accounts = [
    { entry: { id: 'trae-a' }, credential: { access_token: 'jwt-a', uid: 'u-a', device_id: '123456789012345', machine_id: 'aa'.repeat(32) } },
    { entry: { id: 'trae-b' }, credential: { access_token: 'jwt-b', uid: 'u-b', device_id: '223456789012345', machine_id: 'bb'.repeat(32) } },
  ]
  const rateLimitWrites = []
  const sentAuths = []
  const accountPool = {
    async findAccountIdByCredential(_provider, token) {
      return accounts.find((a) => a.credential.access_token === token)?.entry.id ?? ''
    },
    async getAvailableAccount(_provider, _model, exclude) {
      return accounts.find((a) => !exclude?.has(a.entry.id)) ?? null
    },
    async updateModelRateLimit(accountId, model, resetAtMs) {
      rateLimitWrites.push({ accountId, model, resetAtMs })
    },
  }
  const fetchImpl = async (_url, init) => {
    const auth = init.headers.get('Authorization')
    sentAuths.push(auth)
    if (auth === 'Cloud-IDE-JWT jwt-a') {
      return makeSseResponse([sse([
        { event: 'context_config', data: { context_id: 'ctx-empty' } },
        { event: 'request_completion', data: { status: 'completed' } },
      ])])
    }
    return makeSseResponse([sse([
      { event: 'output_text_delta', data: { delta: 'recovered on b' } },
      { event: 'token_usage', data: { prompt_tokens: 100, completion_tokens: 20 } },
      { event: 'request_completion', data: { status: 'completed', finish_reason: 'stop' } },
    ])])
  }
  const { adapter, ledger } = buildHarness({
    fetchImpl,
    accountPool,
    resolveCredential: async () => accounts[0].credential,
  })
  const chunks = await collect(adapter, { model: 'deepseek-v4.1-flash-1214', messages: [{ role: 'user', content: 'hi' }] })
  assert.deepEqual(sentAuths, ['Cloud-IDE-JWT jwt-a', 'Cloud-IDE-JWT jwt-b'])
  assert.equal(rateLimitWrites.length, 0, 'transient empty completion must not write 1-hour modelRateLimits')
  assert.equal(chunks.filter((c) => c.type === 'text-delta').map((c) => c.text).join(''), 'recovered on b')
  assert.deepEqual(chunks.find((c) => c.type === 'finish')?.reason, { kind: 'stop' })
  assert.equal(ledger.at(-1)?.accountId, 'trae-b')
})

test('adapter.stream V5 retries empty completion on single account and throws DSH-retryable EMPTY_RESPONSE when exhausted', async () => {
  const prevDelay = process.env.DSH_TRAE_V5_EMPTY_RETRY_MS
  process.env.DSH_TRAE_V5_EMPTY_RETRY_MS = '1'
  try {
    // 1) Recovers on second attempt for single account
    let calls1 = 0
    const { adapter: a1 } = buildHarness({
      fetchImpl: async () => {
        calls1 += 1
        if (calls1 === 1) {
          return makeSseResponse([sse([
            { event: 'request_completion', data: { status: 'completed' } },
          ])])
        }
        return makeSseResponse([sse([
          { event: 'output_text_delta', data: { delta: 'recovered single' } },
          { event: 'request_completion', data: { status: 'completed', finish_reason: 'stop' } },
        ])])
      },
    })
    const okChunks = await collect(a1, { model: 'deepseek-v4.1-flash-1214', messages: [{ role: 'user', content: 'hi' }] })
    assert.equal(calls1, 2)
    assert.equal(okChunks.filter((c) => c.type === 'text-delta').map((c) => c.text).join(''), 'recovered single')

    // 2) Exhausted empty completions throw EMPTY_RESPONSE matching DSH dsh-llm-pi-ai classifier
    let calls2 = 0
    const { adapter: a2 } = buildHarness({
      fetchImpl: async () => {
        calls2 += 1
        return makeSseResponse([sse([
          { event: 'context_config', data: { context_id: `ctx-${calls2}` } },
          { event: 'request_completion', data: { status: 'completed', finish_reason: 'stop' } },
        ])])
      },
    })
    let thrown = null
    try {
      await collect(a2, { model: 'deepseek-v4.1-flash-1214', messages: [{ role: 'user', content: 'hi' }] })
    } catch (err) {
      thrown = err
    }
    assert.equal(calls2, 3, 'initial attempt + 2 retries')
    assert.ok(thrown, 'must throw after retries are exhausted')
    assert.equal(thrown.code, 'EMPTY_RESPONSE')
    assert.equal(thrown.status, 502)
    // DSH @deepseek-ai/dsh-llm-pi-ai classifyPiAiError matches /returned an empty response/i.
    assert.match(thrown.message, /returned an empty response/i)
    assert.doesNotMatch(thrown.message, /\b(?:401|403|429|400|413|5\d\d)\b|rate.?limit/i)
  } finally {
    if (prevDelay === undefined) delete process.env.DSH_TRAE_V5_EMPTY_RETRY_MS
    else process.env.DSH_TRAE_V5_EMPTY_RETRY_MS = prevDelay
  }
})

test('resolveEmptyResponseReason message classifies as EMPTY_RESPONSE in DSH dsh-llm-pi-ai', () => {
  const fn = new Function('EMPTY_RESPONSE_CODE', `${extractFunction('resolveEmptyResponseReason')}\nreturn resolveEmptyResponseReason;`)('EMPTY_RESPONSE')
  const res = fn({ kind: 'stop' }, 0)
  assert.equal(res.kind, 'error')
  assert.equal(res.failure.code, 'EMPTY_RESPONSE')
  assert.match(res.failure.message, /returned an empty response/i)
  assert.doesNotMatch(res.failure.message, /\b(?:401|403|429|400|413|5\d\d)\b|rate.?limit/i)
})

test('adapter.stream V5 isolates credentials across concurrent calls on the same adapter instance', async () => {
  let resolveAFirst
  const aFirstGate = new Promise((r) => { resolveAFirst = r })
  const continuationAuths = new Map()
  let credIdx = 0
  const creds = [
    { access_token: 'jwt-concurrent-a', uid: 'ua', device_id: '111111111111111', machine_id: '11'.repeat(32) },
    { access_token: 'jwt-concurrent-b', uid: 'ub', device_id: '222222222222222', machine_id: '22'.repeat(32) },
  ]
  const readHeader = (headers, name) => {
    if (headers instanceof Headers || typeof headers?.get === 'function') return headers.get(name)
    const lower = name.toLowerCase()
    for (const [k, v] of Object.entries(headers ?? {})) {
      if (k.toLowerCase() === lower) return v
    }
    return undefined
  }
  const fetchImpl = async (_url, init) => {
    const auth = readHeader(init.headers, 'Authorization')
    const opened = JSON.parse(unseal(init.body, readHeader(init.headers, 'x-request-pin'), readHeader(init.headers, 'x-requested-at')))
    if (opened.context_id) {
      continuationAuths.set(opened.context_id, auth)
      return makeSseResponse([sse([
        { event: 'tool_call_delta', data: { tool_call_id: 'd1', tool_name: 'DeferExecuteTool', arguments_delta: '{"toolName":"Read","params":{"path":"ok"}}' } },
        { event: 'request_completion', data: { status: 'completed', finish_reason: 'tool_calls' } },
      ])])
    }
    if (auth === 'Cloud-IDE-JWT jwt-concurrent-a') {
      await aFirstGate
      return makeSseResponse([sse([
        { event: 'context_config', data: { context_id: 'ctx-a' } },
        { event: 'tool_call_delta', data: { tool_call_id: 's1', tool_name: 'ToolSearch', arguments_delta: '{"tool_names":["Read"]}' } },
        { event: 'request_completion', data: { status: 'completed', finish_reason: 'tool_calls' } },
      ])])
    }
    resolveAFirst()
    return makeSseResponse([sse([
      { event: 'context_config', data: { context_id: 'ctx-b' } },
      { event: 'tool_call_delta', data: { tool_call_id: 's2', tool_name: 'ToolSearch', arguments_delta: '{"tool_names":["Read"]}' } },
      { event: 'request_completion', data: { status: 'completed', finish_reason: 'tool_calls' } },
    ])])
  }
  const { adapter } = buildHarness({
    fetchImpl,
    resolveCredential: async () => creds[credIdx++],
  })
  const tool = { name: 'Read', description: 'read', parameters: { type: 'object', properties: { path: { type: 'string' } } } }
  const [chunksA, chunksB] = await Promise.all([
    collect(adapter, { model: 'deepseek-v4.1-flash-1214', messages: [{ role: 'user', content: 'a' }], tools: [tool] }),
    collect(adapter, { model: 'deepseek-v4.1-flash-1214', messages: [{ role: 'user', content: 'b' }], tools: [tool] }),
  ])
  assert.equal(chunksA.find((c) => c.type === 'block-end' && c.block.type === 'tool-call')?.block.name, 'Read')
  assert.equal(chunksB.find((c) => c.type === 'block-end' && c.block.type === 'tool-call')?.block.name, 'Read')
  assert.equal(continuationAuths.get('ctx-a'), 'Cloud-IDE-JWT jwt-concurrent-a')
  assert.equal(continuationAuths.get('ctx-b'), 'Cloud-IDE-JWT jwt-concurrent-b')
})

test('adapter.stream V5 treats reasoning-only turns as empty completions (rotates / retries / EMPTY_RESPONSE)', async () => {
  const prevDelay = process.env.DSH_TRAE_V5_EMPTY_RETRY_MS
  process.env.DSH_TRAE_V5_EMPTY_RETRY_MS = '1'
  try {
    const accounts = [
      { entry: { id: 'trae-a' }, credential: { access_token: 'jwt-a', uid: 'u-a', device_id: '123456789012345', machine_id: 'aa'.repeat(32) } },
      { entry: { id: 'trae-b' }, credential: { access_token: 'jwt-b', uid: 'u-b', device_id: '223456789012345', machine_id: 'bb'.repeat(32) } },
    ]
    const sentAuths = []
    const accountPool = {
      async findAccountIdByCredential(_provider, token) {
        return accounts.find((a) => a.credential.access_token === token)?.entry.id ?? ''
      },
      async getAvailableAccount(_provider, _model, exclude) {
        return accounts.find((a) => !exclude?.has(a.entry.id)) ?? null
      },
      async updateModelRateLimit() {},
    }
    const reasoningOnly = (ctx) => makeSseResponse([sse([
      { event: 'context_config', data: { context_id: ctx } },
      { event: 'reasoning_delta', data: { delta: 'thinking only' } },
      { event: 'request_completion', data: { status: 'completed', finish_reason: 'stop' } },
    ])])

    // 1) Account A only reasons; the adapter rotates to B and recovers with a real answer.
    const fetchImpl = async (_url, init) => {
      const auth = init.headers.get('Authorization')
      sentAuths.push(auth)
      if (auth === 'Cloud-IDE-JWT jwt-a') return reasoningOnly('ctx-a')
      return makeSseResponse([sse([
        { event: 'output_text_delta', data: { delta: 'recovered from reasoning-only' } },
        { event: 'request_completion', data: { status: 'completed', finish_reason: 'stop' } },
      ])])
    }
    const { adapter } = buildHarness({ fetchImpl, accountPool, resolveCredential: async () => accounts[0].credential })
    const chunks = await collect(adapter, { model: 'deepseek-v4.1-flash-1214', messages: [{ role: 'user', content: 'hi' }] })
    assert.deepEqual(sentAuths, ['Cloud-IDE-JWT jwt-a', 'Cloud-IDE-JWT jwt-b'])
    assert.equal(chunks.filter((c) => c.type === 'text-delta').map((c) => c.text).join(''), 'recovered from reasoning-only')
    assert.deepEqual(chunks.find((c) => c.type === 'finish')?.reason, { kind: 'stop' })

    // 2) Every attempt is reasoning-only on a single account: retried twice, then EMPTY_RESPONSE.
    let calls = 0
    const { adapter: a2 } = buildHarness({
      fetchImpl: async () => { calls += 1; return reasoningOnly(`ctx-${calls}`) },
    })
    let thrown = null
    try {
      await collect(a2, { model: 'deepseek-v4.1-flash-1214', messages: [{ role: 'user', content: 'hi' }] })
    } catch (err) {
      thrown = err
    }
    // Each outer attempt lets v5Events re-ask inside the same turn up to
    // THOUGHT_ROUNDS (3) times: 1 open + 3 continuations = 4 upstream calls,
    // and the adapter makes 3 outer attempts (initial + 2 retries).
    assert.equal(calls, 12, 'three outer attempts, each with the in-turn reasoning retries')
    assert.ok(thrown, 'reasoning-only turns must not finish as a successful stop')
    assert.equal(thrown.code, 'EMPTY_RESPONSE')
    assert.equal(thrown.status, 502)
    assert.match(thrown.message, /returned an empty response/i)
  } finally {
    if (prevDelay === undefined) delete process.env.DSH_TRAE_V5_EMPTY_RETRY_MS
    else process.env.DSH_TRAE_V5_EMPTY_RETRY_MS = prevDelay
  }
})
