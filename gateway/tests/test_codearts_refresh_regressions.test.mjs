import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, readFileSync, renameSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import path from 'node:path'

import { wrapFreshCredentials } from '../scripts/credential_sync.mjs'

test('wrapFreshCredentials syncs on external atomic rename and skips redundant reads when unchanged', async () => {
  const dir = mkdtempSync(path.join(tmpdir(), 'tmf-cred-sync-'))
  try {
    const file = path.join(dir, '.credentials.yaml')
    writeFileSync(file, "version: 1\nrefs:\n  CODEARTS_ACCOUNT_A: '{\"access_key_id\":\"ak1\",\"refresh_token\":\"rt1\"}'\n", 'utf8')

    let diskText = readFileSync(file, 'utf8')
    let refreshCount = 0
    let enqueueCount = 0
    const values = new Map([['CODEARTS_ACCOUNT_A', '{"access_key_id":"ak1","refresh_token":"rt1"}']])

    const fakeService = {
      operations: Promise.resolve(),
      enqueue(op) {
        enqueueCount += 1
        const next = this.operations.then(op)
        this.operations = next.then(() => undefined, () => undefined)
        return next
      },
      async refresh() {
        refreshCount += 1
        diskText = readFileSync(file, 'utf8')
        const match = diskText.match(/CODEARTS_ACCOUNT_A:\s*'([^']+)'/)
        if (match) values.set('CODEARTS_ACCOUNT_A', match[1])
      },
      async resolve(ref) {
        const value = values.get(ref)
        return value === undefined ? undefined : { value, source: 'file' }
      },
      async describe(ref) {
        return { configured: values.has(ref), source: 'file', writable: true }
      },
      async set(ref, value) {
        values.set(ref, value)
        writeFileSync(file, `version: 1\nrefs:\n  ${ref}: '${value}'\n`, 'utf8')
      },
      async unset(ref) {
        values.delete(ref)
      },
    }

    const wrapped = wrapFreshCredentials(fakeService, file)

    // 1. 文件未变时 resolve 不触发磁盘重载
    const first = await wrapped.resolve('CODEARTS_ACCOUNT_A')
    assert.equal(JSON.parse(first.value).refresh_token, 'rt1')
    assert.equal(refreshCount, 0)

    // 2. 模拟另一进程（如 DSH 或 pack_bridge）通过原子 rename 轮换了 refresh_token
    const tmp = `${file}.atomic`
    writeFileSync(tmp, "version: 1\nrefs:\n  CODEARTS_ACCOUNT_A: '{\"access_key_id\":\"ak2\",\"refresh_token\":\"rt2\"}'\n", 'utf8')
    renameSync(tmp, file)

    // 并发 resolve 应合并成单次重载，并立刻拿到最新轮换后的 rt2
    const [r1, r2] = await Promise.all([
      wrapped.resolve('CODEARTS_ACCOUNT_A'),
      wrapped.resolve('CODEARTS_ACCOUNT_A'),
    ])
    assert.equal(JSON.parse(r1.value).refresh_token, 'rt2')
    assert.equal(JSON.parse(r2.value).access_key_id, 'ak2')
    assert.equal(refreshCount, 1)
    assert.equal(enqueueCount, 1)

    // 3. 再次读取（文件未再变化）不再重复刷盘
    await wrapped.describe('CODEARTS_ACCOUNT_A')
    assert.equal(refreshCount, 1)

    // 4. 显式 syncFromDisk(true) 必须强制触发一次重载（用于 STS5.1806 兜底恢复）
    await wrapped.syncFromDisk(true)
    assert.equal(refreshCount, 2)
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

test('console.mjs does not misclassify refreshable APIG.0602 as tokenDead/reauth', () => {
  const consoleSrc = readFileSync(new URL('../web/console.mjs', import.meta.url), 'utf8')
  const match = consoleSrc.match(/const terminalAuthError\s*=\s*(\/[^;]+\/i)\.test\(balanceError\)\s*const shortTokenExpired\s*=\s*(\/[^;]+\/i)\.test\(balanceError\)/)
  assert.ok(match, 'console.mjs should separate terminalAuthError from shortTokenExpired')
  const terminalRe = eval(match[1])
  const shortRe = eval(match[2])

  const evalTokenDead = (balanceError, refreshable, expiresAt) => {
    const terminalAuthError = terminalRe.test(balanceError)
    const shortTokenExpired = shortRe.test(balanceError)
    return terminalAuthError || (!refreshable && (shortTokenExpired || (expiresAt > 0 && expiresAt <= Date.now())))
  }

  // 2 小时短期 security_token 到期（APIG.0602），只要账号可续期，绝不能误标需重登
  assert.equal(
    evalTokenDead('账户信息查询失败：HTTP 401：APIG.0602 The security token has expired', true, Date.now() - 60_000),
    false,
  )
  // 不可续期账号遇到 APIG.0602 时应标需重登
  assert.equal(
    evalTokenDead('账户信息查询失败：HTTP 401：APIG.0602 The security token has expired', false, Date.now() - 60_000),
    true,
  )
  // 真正的 refresh_token 失效（STS5.1806 / ExpiredRefreshToken）无论 refreshable 如何都应标需重登
  assert.equal(
    evalTokenDead('CodeArts token request failed: 400 {"error_code":"STS5.1806","error_msg":"the refresh token has been used"}', true, Date.now() + 3600_000),
    true,
  )
})

test('pack_bridge, pack_gateway, and pack.js wire disk sync, APIG.0602 auto-refresh, and per-account CodeArts refresh', () => {
  const bridgeSrc = readFileSync(new URL('../scripts/pack_bridge.mjs', import.meta.url), 'utf8')
  const gatewaySrc = readFileSync(new URL('../scripts/pack_gateway.mjs', import.meta.url), 'utf8')
  const packSrc = readFileSync(new URL('../vendor/channel-pack/pack.js', import.meta.url), 'utf8')

  assert.match(bridgeSrc, /wrapFreshCredentials\(service,\s*CREDENTIALS_FILE\)/)
  assert.match(gatewaySrc, /wrapFreshCredentials\(service,\s*credentialsFile\)/)
  assert.match(bridgeSrc, /async 'credits\.balances'\(payload\)/)
  assert.match(bridgeSrc, /account\.refresh', \{ accountId: row\.accountId, force: true \}/)

  // pack.js CodeArtsAdapter 必须把 currentAccountId 传给 refresh()，避免 2 号账号 401 错刷 1 号账号
  assert.match(packSrc, /this\.options\.refresh\(currentAccountId \|\| void 0,\s*\{\s*force:\s*true,\s*failedCredential:\s*credential\s*\}\)/)
  assert.match(packSrc, /refresh:\s*async \(accountId,\s*opts\) => \{/)
  assert.match(packSrc, /pool\.listAccountsByProvider\("codearts"\)\.find\(\(account\) => account\.id === accountId\)/)
  assert.match(packSrc, /syncFromDisk\?\.\(true\)/)
  assert.match(packSrc, /codearts\.refreshAccountCredential\(entry\.credentialRef, pool, entry\.id, \{\s*force: req\.force === true\s*\}\)/)
})
