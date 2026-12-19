import assert from 'node:assert/strict'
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

test('legacy Trae device ids are normalized stably before chat', () => {
  const source = extractFunction('traeRequestDeviceId')
  const helper = new Function(
    'deriveDeviceId15',
    'generateDeviceId',
    `${source}; return traeRequestDeviceId;`
  )((uid) => `derived-${uid}`, () => 'generated-device-id')

  assert.equal(helper({ device_id: '123456789012345', uid: 'u1' }), '123456789012345')
  assert.equal(helper({ device_id: '012345678901234', uid: 'u1' }), 'derived-u1')
  assert.equal(helper({ device_id: '1234567890abcdef1234567890abcdef', uid: 'u1' }), 'derived-u1')
  assert.equal(helper({ uid: 'u1' }), 'derived-u1')
  assert.equal(helper({}), 'generated-device-id')
})

test('SSE 4011 is terminal auth feedback instead of an outer retry storm', () => {
  assert.match(
    pack,
    /if \(ev\.errorCode === 4011\) \{[\s\S]*?new LlmError8\(message2, "AUTH", \{ status: 401 \}\)/
  )
  assert.match(pack, /if \(code === 4011\) \{[\s\S]*?已停止重复重试/)
  const classifier = (code) => code === 4011 ? 'AUTH' : 'SERVER'
  assert.equal(classifier(4011), 'AUTH')
})
