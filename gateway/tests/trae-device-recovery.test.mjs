import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import fs from 'node:fs'
import test from 'node:test'

const pack = fs.readFileSync(new URL('../vendor/channel-pack/pack.js', import.meta.url), 'utf8')

function extractFunction(name) {
  const start = pack.indexOf(`function ${name}(`)
  assert.notEqual(start, -1, `${name} must exist in channel pack`)
  const open = pack.indexOf('{', start)
  let depth = 0
  for (let index = open; index < pack.length; index += 1) {
    if (pack[index] === '{') depth += 1
    if (pack[index] === '}') depth -= 1
    if (depth === 0) return pack.slice(start, index + 1)
  }
  throw new Error(`unterminated ${name}`)
}

function extractTraeAdapterClass() {
  const start = pack.indexOf('var TraeAdapter = class extends LlmAdapter5 {')
  assert.notEqual(start, -1, 'TraeAdapter class must exist in channel pack')
  const open = pack.indexOf('{', start)
  let depth = 0
  for (let index = open; index < pack.length; index += 1) {
    if (pack[index] === '{') depth += 1
    if (pack[index] === '}') depth -= 1
    if (depth === 0) return pack.slice(start, index + 1)
  }
  throw new Error('unterminated TraeAdapter')
}

function makeSseResponse(chunks) {
  const encoder = new TextEncoder()
  let idx = 0
  return {
    ok: true,
    status: 200,
    body: {
      getReader() {
        return {
          async read() {
            if (idx >= chunks.length) return { done: true, value: undefined }
            const value = encoder.encode(chunks[idx++])
            return { done: false, value }
          },
          async cancel() {},
          releaseLock() {},
        }
      },
    },
  }
}

function makeErrorResponse(status, body) {
  return {
    ok: false,
    status,
    async text() {
      return body
    },
  }
}

function buildTraeHarness({ fetchImpl, accountPool, resolveCredential }) {
  class FakeLlmAdapter {}
  class FakeLlmError extends Error {
    constructor(message, code, opts = {}) {
      super(message)
      this.code = code
      this.status = opts.status
    }
  }
  class FakeCatalogGate {
    async run(fn) { return fn() }
  }

  const parts = [
    'var SESSION_DEAD_MARKERS = ["token expired", "invalid token", "unauthorized", "401"];',
    'var PLAN_LIMIT_MARKERS = [\'"code":1005\', "1005"];',
    'var QUOTA_EXCEEDED_MARKERS = ["4008", \'"code":4008\', "quota", "exceeded the quota"];',
    'var TRAE_RATE_LIMIT_FALLBACK_MS = 36e5;',
    'var TRAE_MAX_ROTATE = 3;',
    'var TRAE_ROTATABLE_STREAM_ERROR = "TRAE_ROTATABLE_STREAM_ERROR";',
    'var TRAE_ROTATABLE_RATE_LIMIT = "TRAE_ROTATABLE_RATE_LIMIT";',
    'var TRAE_MACHINE_ID_ROTATE_EVERY = 4;',
    'var TRAE_MAX_CONTEXT_TOKENS = 1e6;',
    'var SESSION_DEAD_EXPLICIT_MARKERS = ["token \\u5931\\u6548", "token invalid", "token expired", "invalid token", "unauthorized", "not logged in", "please login", "\\u8BF7\\u5148\\u767B\\u5F55"];',
    'var TRAE_SESSION_DEAD_CODES = new Set([1001, 20101]);',
    'var TRAE_ROTATABLE_AUTH_ERROR = "TRAE_ROTATABLE_AUTH_ERROR";',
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
    extractFunction('parseTraeSSELine'),
    extractTraeAdapterClass(),
  ].join('\n')

  const ledgerReports = []
  const TraeAdapter = new Function(
    'LlmAdapter5',
    'LlmError8',
    'RemoteCatalogGate',
    'TRAE',
    'isTraeExpired',
    'reportLedgerAccount',
    'serializeTraeMessages',
    'clampTraeMaxTokens',
    'traeMaxModeFields',
    'transformToSOLOBody',
    'traeSOLOHeaders',
    'isReasoningLoopGuardEnabled',
    'createBlankReasoningSuppressor',
    'resolveFirstTokenTimeoutMs5',
    'resolveChunkTimeoutMs5',
    'readWithIdleTimeout',
    'splitThinkTaggedContent',
    'stripBareThinkCloseTagIfEnabled',
    'stripCourseLeakIfEnabled',
    'isTruncatedArguments',
    'isProseTruncatedByStopString',
    'resolveEmptyResponseReason',
    `${parts}\nreturn TraeAdapter;`
  )(
    FakeLlmAdapter,
    FakeLlmError,
    FakeCatalogGate,
    {
      id: 'trae',
      displayName: 'TRAE',
      agentHost: 'https://trae.example.invalid',
      function: 'solo_work_lite',
      fallbackModels: [],
      fallbackMaxOutputTokens: 32000,
      maxMode: false,
    },
    () => false,
    (provider, accountId) => { ledgerReports.push({ provider, accountId }) },
    (messages) => messages,
    (v) => v,
    () => ({}),
    (body) => body,
    (cred) => ({ Authorization: `Bearer ${cred.access_token}`, 'X-Device-Id': cred.device_id }),
    () => false,
    () => ({ feed: (s) => s, text: () => '' }),
    () => 5000,
    () => 5000,
    async (reader) => reader.read(),
    () => undefined,
    (s) => s,
    (s) => s,
    () => false,
    () => false,
    (reason) => reason,
  )

  const adapter = new TraeAdapter({
    fetchImpl,
    accountPool,
    resolveCredential,
    refresh: async () => {},
  })
  return { adapter, FakeLlmError, ledgerReports }
}

test('TRAE U002 is a terminal permission error in SSE and collected completions', async () => {
  const section = (start, end) => pack.slice(pack.indexOf(start), pack.indexOf(end, pack.indexOf(start)))
  const { toOpenAiSse, collectOpenAiCompletion } = new Function([
    section('var OpenAiGatewayError = class', 'function normalizeMaxTokens('),
    section('var MISSING_MODEL_PATTERNS =', 'function findCaseInsensitiveSuggestion('),
    section('async function withSuggestion(', '// vendor/channel-pack/src/openai-gateway/responses.ts'),
    'return { toOpenAiSse, collectOpenAiCompletion }',
  ].join('\n'))()
  const denied = '{"code":4011,"message":"access_rejected [U002]"}'
  const event = 'event:error\ndata:' + denied + '\n\n'
  for (const stream of [true, false]) {
    for (const reply of [
      () => makeErrorResponse(403, denied),
      () => makeErrorResponse(429, denied),
      () => makeSseResponse([event]),
      () => makeSseResponse(['event:output\ndata:{"response":"hello"}\n\n', event]),
      () => makeSseResponse(['event:error\ndata:{"code":"4011","msg":"ACCESS_REJECTED [u002]"}\n\n']),
    ]) {
      let sends = 0
      const { adapter } = buildTraeHarness({
        accountPool: {
          findAccountIdByCredential: async () => 'a',
          getAvailableAccount: async () => assert.fail('must not rotate on rejection'),
          updateModelRateLimit: async () => assert.fail('must not write quota cooldown'),
        },
        resolveCredential: async () => ({ access_token: 'fixture' }),
        fetchImpl: async () => { sends++; return reply() },
      })
      adapter.options.refresh = async () => assert.fail('must not refresh on rejection')
      const chunks = adapter.stream({ model: 'demo', messages: [{ role: 'user', content: 'test' }] })
      const verify = error => {
        assert.equal(error.code, 'trae_access_rejected')
        assert.equal(error.status, 422)
        assert.equal(error.type, 'permission_error')
        if (stream) assert.equal(error.retryable, false)
        assert.match(error.message, /U002/)
        // DSH scans the message itself when the stream has already returned HTTP 200.
        assert.doesNotMatch(error.message, /\b(?:401|403|429)\b|rate.?limit/i)
        return true
      }
      if (stream) {
        const frames = []
        for await (const frame of toOpenAiSse(chunks, 'test', 'trae/demo')) frames.push(frame)
        assert.equal(frames.at(-1), 'data: [DONE]\n\n')
        verify(JSON.parse(frames.at(-2).slice(6)).error)
      } else {
        await assert.rejects(collectOpenAiCompletion(chunks, 'test', 'trae/demo'), verify)
      }
      assert.equal(sends, 1)
    }
  }
})

test('ordinary HTTP 4011 remains retryable, but a later U002 ends the request', async () => {
  for (const denied of [false, true]) {
    let sends = 0
    const { adapter } = buildTraeHarness({
      accountPool: {
        findAccountIdByCredential: async () => 'a',
        getAvailableAccount: async (_, __, tried) => tried.has('b') ? null
          : { entry: { id: 'b' }, credential: { access_token: 'b' } },
        updateModelRateLimit: async () => assert.fail('unexpected cooldown'),
      },
      resolveCredential: async () => ({ access_token: 'a' }),
      fetchImpl: async () => {
        sends++
        const message = denied && sends === 2 ? 'access_rejected [U002]' : 'rate limit exceeded'
        return makeErrorResponse(403, JSON.stringify({ code: 4011, message }))
      },
    })
    adapter.options.refresh = async () => assert.fail('4011 does not require a refresh')
    await assert.rejects(adapter.stream({ model: 'demo', messages: [] }).next(),
      { code: denied ? 'trae_access_rejected' : 'RATE_LIMIT', status: denied ? 422 : 429 })
    assert.equal(sends, 2)
  }
})

test('deriveDeviceId15 always produces a deterministic 15-digit id without leading zero', () => {
  const seededStreamSrc = extractFunction('seededStream')
  const deriveSrc = extractFunction('deriveDeviceId15')
  const deriveDeviceId15 = new Function(
    'createHash3',
    `${seededStreamSrc}\n${deriveSrc}\nreturn deriveDeviceId15;`
  )(createHash)

  let sawRawZeroFirstByte = 0
  for (let i = 0; i < 500; i += 1) {
    const uid = `user-uid-${i}`
    const id = deriveDeviceId15(uid)
    assert.match(id, /^[1-9]\d{14}$/, `uid=${uid} produced invalid device_id=${id}`)
    assert.equal(deriveDeviceId15(uid), id, `uid=${uid} must be deterministic`)
    const digest = createHash('sha256').update(`devid:${uid}`, 'utf8').update(Buffer.from([0, 0, 0, 0])).digest()
    if (digest[0] % 10 === 0) sawRawZeroFirstByte += 1
  }
  assert.ok(sawRawZeroFirstByte > 20, 'sample should exercise uids whose raw sha256[0] % 10 === 0')
})

test('legacy Trae device ids are normalized stably and missing machine_id is safe', () => {
  const source = extractFunction('traeRequestDeviceId')
  const helper = new Function(
    'deriveDeviceId15',
    'generateDeviceId',
    `${source}; return traeRequestDeviceId;`
  )((uid) => `7${String(uid).padEnd(14, '0').slice(0, 14)}`, () => '912345678901234')

  assert.equal(helper({ device_id: '123456789012345', uid: 'u1' }), '123456789012345')
  assert.equal(helper({ device_id: '012345678901234', uid: 'u1' }), '7u1000000000000')
  assert.equal(helper({ device_id: '0123456789abcdef0123456789abcdef', uid: 'u1' }), '7u1000000000000')
  assert.equal(helper({ uid: 'u1' }), '7u1000000000000')
  assert.equal(helper({}), '912345678901234')

  const rotateSrc = extractFunction('deriveRotatingMachineId')
  const deriveRotatingMachineId = new Function(
    'createHash3',
    `${rotateSrc}; return deriveRotatingMachineId;`
  )(createHash)
  const base64Hex = 'a'.repeat(64)
  assert.equal(deriveRotatingMachineId(base64Hex, 0), base64Hex)
  assert.match(deriveRotatingMachineId(base64Hex, 1), /^[0-9a-f]{64}$/)
  assert.notEqual(deriveRotatingMachineId(base64Hex, 1), deriveRotatingMachineId(base64Hex, 2))

  const headersSrc = extractFunction('traeSOLOHeaders')
  const traeSOLOHeaders = new Function(
    'deriveRotatingMachineId',
    'traeRequestDeviceId',
    `${headersSrc}; return traeSOLOHeaders;`
  )(deriveRotatingMachineId, () => '123456789012345')
  const headers = traeSOLOHeaders(
    { access_token: 'tok', uid: 'u1' },
    { userAgent: 'ua', appId: 'app', ideVersion: '1', ideVersionCode: '1', osVersion: 'mac', deviceBrand: 'apple' },
    true,
    0,
  )
  assert.equal(headers['X-Device-Id'], '123456789012345')
  assert.equal(headers['X-Machine-Id'], undefined)
})

test('Trae 4011 SSE message classifies as retryable RATE_LIMIT in DSH pi-ai, never AUTH', () => {
  const msgSrc = extractFunction('traeStreamErrorMessage')
  const traeStreamErrorMessage = new Function(`${msgSrc}; return traeStreamErrorMessage;`)()

  const raw4011 = "We're sorry, your requests have exceeded the rate limit. Please wait and try again later."
  const formatted = traeStreamErrorMessage(4011, raw4011, 'deepseek-v4.1-flash-1214')

  assert.match(formatted, /code=4011/)
  assert.match(formatted, /rate limit/i)
  assert.doesNotMatch(formatted, /\bHTTP 401\b|\b401\b|invalid.*api.?key|已停止重复重试/i)

  // Mirror DSH @deepseek-ai/dsh-llm-pi-ai/src/stream.ts classifyPiAiError order.
  const classifyPiAiError = (message) => {
    if (/\b(?:401|403)\b|unauthorized|forbidden|invalid.*api.?key|authentication/i.test(message)) return 'AUTH'
    if (/\b429\b|rate.?limit|too many requests|quota/i.test(message)) return 'RATE_LIMIT'
    if (/context.*(?:length|window|limit)|too many tokens|maximum context|max_tokens/i.test(message)) return 'CONTEXT_LENGTH_EXCEEDED'
    if (/\b5\d\d\b|internal server error|bad gateway|service unavailable|overloaded/i.test(message)) return 'SERVER'
    if (/timeout|timed out|ETIMEDOUT|ECONNRESET|ENOTFOUND|network|fetch failed/i.test(message)) return 'TRANSPORT'
    return 'PI_AI_ERROR'
  }
  const dshCode = classifyPiAiError(formatted)
  assert.equal(dshCode, 'RATE_LIMIT')

  const defaultRetryableCodes = new Set([
    'EMPTY_RESPONSE', 'INVALID_TOOL_ARGUMENTS', 'RATE_LIMIT', 'SERVER', 'TIMEOUT', 'TRANSPORT',
  ])
  assert.equal(defaultRetryableCodes.has(dshCode), true)
})

test('TraeAdapter.consumeSse throws TRAE_ROTATABLE_RATE_LIMIT before content and RATE_LIMIT after content on 4011', async () => {
  const { adapter, FakeLlmError } = buildTraeHarness({
    fetchImpl: async () => { throw new Error('unused') },
    accountPool: undefined,
    resolveCredential: async () => undefined,
  })

  const sse4011 = 'event:error\ndata:{"code":4011,"message":"We\'re sorry, your requests have exceeded the rate limit. Please wait and try again later."}\n\n'
  let errBefore = null
  try {
    for await (const _chunk of adapter.consumeSse(makeSseResponse([sse4011]), { model: 'deepseek-v4.1-flash-1214' })) {
      // throws before yielding
    }
  } catch (err) {
    errBefore = err
  }
  assert.ok(errBefore instanceof FakeLlmError)
  assert.equal(errBefore.code, 'TRAE_ROTATABLE_RATE_LIMIT')
  assert.equal(errBefore.status, 429)

  const ssePartialThen4011 = [
    'event:output\ndata:{"response":"hello"}\n\n',
    sse4011,
  ]
  const chunks = []
  let errAfter = null
  try {
    for await (const chunk of adapter.consumeSse(makeSseResponse(ssePartialThen4011), { model: 'deepseek-v4.1-flash-1214' })) {
      chunks.push(chunk)
    }
  } catch (err) {
    errAfter = err
  }
  assert.ok(chunks.some((c) => c.type === 'text-delta' && c.text === 'hello'))
  assert.ok(errAfter instanceof FakeLlmError)
  assert.equal(errAfter.code, 'RATE_LIMIT')
  assert.equal(errAfter.status, 429)
})

test('TraeAdapter.stream silently rotates to second Trae account on SSE 4011 without writing 1-hour modelRateLimits', async () => {
  const accounts = [
    { entry: { id: 'trae-acc-1' }, credential: { access_token: 'tok-1', device_id: '608551662840582' } },
    { entry: { id: 'trae-acc-2' }, credential: { access_token: 'tok-2', device_id: '851475049135302' } },
  ]
  const rateLimitWrites = []
  const sentTokens = []
  const sse4011 = 'event:error\ndata:{"code":4011,"message":"We\'re sorry, your requests have exceeded the rate limit. Please wait and try again later."}\n\n'
  const sseOk = 'event:output\ndata:{"response":"recovered-from-acc-2"}\n\nevent:done\ndata:{"finish_reason":"stop"}\n\n'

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

  const { adapter, ledgerReports } = buildTraeHarness({
    accountPool,
    resolveCredential: async () => accounts[0].credential,
    fetchImpl: async (_url, init) => {
      const auth = init.headers.get('Authorization')
      sentTokens.push(auth)
      if (auth === 'Bearer tok-1') return makeSseResponse([sse4011])
      return makeSseResponse([sseOk])
    },
  })

  const emitted = []
  for await (const chunk of adapter.stream({ model: 'deepseek-v4.1-flash-1214', messages: [{ role: 'user', content: 'hi' }] })) {
    emitted.push(chunk)
  }

  assert.deepEqual(sentTokens, ['Bearer tok-1', 'Bearer tok-2'])
  assert.equal(rateLimitWrites.length, 0, '4011 transient rate limit must NOT poison 1-hour modelRateLimits')
  assert.ok(emitted.some((c) => c.type === 'text-delta' && c.text === 'recovered-from-acc-2'))
  assert.ok(emitted.some((c) => c.type === 'finish' && c.reason.kind === 'stop'))
  assert.equal(ledgerReports.at(-1)?.accountId, 'trae-acc-2')
})

test('TraeAdapter.stream throws retryable RATE_LIMIT (429) when all Trae accounts hit SSE 4011, and never leaks sentinel', async () => {
  const accounts = [
    { entry: { id: 'trae-acc-1' }, credential: { access_token: 'tok-1', device_id: '608551662840582' } },
    { entry: { id: 'trae-acc-2' }, credential: { access_token: 'tok-2', device_id: '851475049135302' } },
  ]
  const rateLimitWrites = []
  const sentTokens = []
  const sse4011 = 'event:error\ndata:{"code":4011,"message":"We\'re sorry, your requests have exceeded the rate limit. Please wait and try again later."}\n\n'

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

  const { adapter, FakeLlmError } = buildTraeHarness({
    accountPool,
    resolveCredential: async () => accounts[0].credential,
    fetchImpl: async (_url, init) => {
      sentTokens.push(init.headers.get('Authorization'))
      return makeSseResponse([sse4011])
    },
  })

  let caught = null
  try {
    for await (const _chunk of adapter.stream({ model: 'deepseek-v4.1-flash-1214', messages: [{ role: 'user', content: 'hi' }] })) {
      // should exhaust and throw RATE_LIMIT
    }
  } catch (err) {
    caught = err
  }

  assert.deepEqual(sentTokens, ['Bearer tok-1', 'Bearer tok-2'])
  assert.equal(rateLimitWrites.length, 0, '4011 must NOT write 1-hour modelRateLimits')
  assert.ok(caught instanceof FakeLlmError)
  assert.equal(caught.code, 'RATE_LIMIT')
  assert.equal(caught.status, 429)
  assert.match(caught.message, /code=4011/)
  assert.match(caught.message, /rate limit/i)
})

test('TraeAdapter.stream does not leak TRAE_ROTATABLE_RATE_LIMIT after HTTP rotation into SSE 4011', async () => {
  const accounts = [
    { entry: { id: 'trae-acc-1' }, credential: { access_token: 'tok-1', device_id: '608551662840582' } },
    { entry: { id: 'trae-acc-2' }, credential: { access_token: 'tok-2', device_id: '851475049135302' } },
  ]
  const sse4011 = 'event:error\ndata:{"code":4011,"message":"We\'re sorry, your requests have exceeded the rate limit. Please wait and try again later."}\n\n'

  const accountPool = {
    async findAccountIdByCredential(_provider, token) {
      return accounts.find((a) => a.credential.access_token === token)?.entry.id ?? ''
    },
    async getAvailableAccount(_provider, _model, exclude) {
      return accounts.find((a) => !exclude?.has(a.entry.id)) ?? null
    },
    async updateModelRateLimit() {},
  }

  const { adapter, FakeLlmError } = buildTraeHarness({
    accountPool,
    resolveCredential: async () => accounts[0].credential,
    fetchImpl: async (_url, init) => {
      if (init.headers.get('Authorization') === 'Bearer tok-1') {
        return makeErrorResponse(500, '{"message":"upstream glitch"}')
      }
      return makeSseResponse([sse4011])
    },
  })

  let caught = null
  try {
    for await (const _chunk of adapter.stream({ model: 'deepseek-v4.1-flash-1214', messages: [{ role: 'user', content: 'hi' }] })) {
      // throws RATE_LIMIT
    }
  } catch (err) {
    caught = err
  }

  assert.ok(caught instanceof FakeLlmError)
  assert.equal(caught.code, 'RATE_LIMIT')
  assert.equal(caught.status, 429)
})

test('TraeAdapter.stream still records modelRateLimits and throws QUOTA_EXCEEDED on real quota code 4008', async () => {
  const accounts = [
    { entry: { id: 'trae-acc-1' }, credential: { access_token: 'tok-1', device_id: '608551662840582' } },
    { entry: { id: 'trae-acc-2' }, credential: { access_token: 'tok-2', device_id: '851475049135302' } },
  ]
  const rateLimitWrites = []
  const sse4008 = 'event:error\ndata:{"code":4008,"message":"quota exceeded"}\n\n'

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

  const { adapter, FakeLlmError } = buildTraeHarness({
    accountPool,
    resolveCredential: async () => accounts[0].credential,
    fetchImpl: async () => makeSseResponse([sse4008]),
  })

  let caught = null
  try {
    for await (const _chunk of adapter.stream({ model: 'deepseek-v4.1-flash-1214', messages: [{ role: 'user', content: 'hi' }] })) {
      // throws QUOTA_EXCEEDED
    }
  } catch (err) {
    caught = err
  }

  assert.ok(caught instanceof FakeLlmError)
  assert.equal(caught.code, 'QUOTA_EXCEEDED')
  assert.deepEqual(rateLimitWrites.map((w) => w.accountId), ['trae-acc-1', 'trae-acc-2'])
})
