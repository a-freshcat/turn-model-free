import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'

const paths = process.argv.slice(2)
if (paths.length === 0) throw new Error('pass one or more pack.js paths')

for (const path of paths) {
  const source = readFileSync(path, 'utf8')
  const quotaStart = source.indexOf('function isSseQuotaExhaustedErrorCode(')
  const quotaEnd = source.indexOf('function errorDetail(', quotaStart)
  assert.ok(quotaStart >= 0 && quotaEnd > quotaStart, path)
  const classify = new Function(source.slice(quotaStart, quotaEnd) + '\nreturn isSseQuotaExhaustedErrorCode')()

  assert.equal(classify('ModelArts.4401', 'free quota exhausted'), true)
  assert.equal(classify('', '额度已用完'), true)
  assert.equal(classify('', 'invalid model name'), false)
  assert.equal(classify('', 'bad request parameter'), false)

  const rateStart = source.indexOf('var RATE_LIMIT_BUSINESS_CODE =')
  const rateEnd = source.indexOf('function parseRateLimitError(', rateStart)
  assert.ok(rateStart >= 0 && rateEnd > rateStart, path)
  const rate = new Function(source.slice(rateStart, rateEnd) + '\nreturn { isRateLimited }')()
  assert.equal(rate.isRateLimited('{"code":6004,"msg":"频率限制"}', 400), true)
  assert.equal(rate.isRateLimited('{"error_code":"INVALID_PARAMETER","error_msg":"invalid model"}', 400), false)

  assert.match(
    source,
    /getAvailableAccount\(\s*"codearts",\s*options\.model,\s*rateLimitTried\s*\)/,
  )
  assert.match(source, /codeartsAllQuotaExhaustedMessage\(options\.model, nextUtc8DayStartMs\(\)/)
  console.log(path + ': CodeArts quota detection and tried-account routing PASS')
}
