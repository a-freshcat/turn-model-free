// 跨进程凭据文件同步包装：为 @deepseek-ai/dsh-credentials-local 补齐按文件变更自动重载。
//
// 为什么必须有这一层：
//   dsh-credentials-local 的 `resolve()` / `describe()` 只读进程内存 Map，依赖
//   chokidar 监听单个 `.credentials.yaml` 文件（带 100ms 防抖）。本机同时存在
//   pack_bridge、pack_gateway 与 DSH 桌面端等多个长驻进程读写同一份凭据文件；
//   Windows 下原子 rename 覆盖或系统休眠唤醒后，文件监听容易滞后或丢失。
//   对华为 CodeArts 这类「2 小时短期令牌 + 一次性轮换 refresh_token」的渠道，
//   旧内存缓存会直接把已由他处续期好的新凭据掩盖掉，进而拿旧 refresh_token 撞出
//   STS5.1806，误把健康账号判成「过期需重登」（重启后重读磁盘又恢复正常）。
//
// 做法：
//   在 `resolve()` / `describe()` 前用极轻量的 `statSync` 检查 mtime/ctime/size/ino；
//   仅当磁盘文件发生变化（或显式 `syncFromDisk(true)`）时，才经服务自身的
//   `enqueue(() => refresh())` 串行重载，避免和在途写入竞态，也避免每次读取都扫盘。
import { statSync } from 'node:fs'

export function statCredentialFile(filePath) {
  if (!filePath) return ''
  try {
    const st = statSync(filePath)
    return `${st.mtimeMs}:${st.ctimeMs}:${st.size}:${st.ino}`
  } catch (error) {
    if (error && error.code === 'ENOENT') return 'ENOENT'
    return ''
  }
}

export function wrapFreshCredentials(service, filePath) {
  if (!service || !filePath) return service
  const canRefresh = typeof service.refresh === 'function'
    || typeof service.reconcileFromDisk === 'function'
  if (!canRefresh) return service

  let lastVersion = statCredentialFile(filePath)
  let inFlight = null

  async function syncFromDisk(force = false) {
    const current = statCredentialFile(filePath)
    if (!force && current !== '' && current === lastVersion) return false
    if (inFlight !== null) {
      await inFlight
      if (!force) {
        const after = statCredentialFile(filePath)
        if (after !== '' && after === lastVersion) return false
      }
    }
    const task = (async () => {
      const before = statCredentialFile(filePath)
      try {
        if (typeof service.enqueue === 'function' && typeof service.refresh === 'function') {
          await service.enqueue(() => service.refresh())
        } else if (typeof service.refresh === 'function') {
          await service.refresh()
        } else if (typeof service.reconcileFromDisk === 'function') {
          await service.reconcileFromDisk()
        }
        const after = statCredentialFile(filePath)
        if (after !== '') lastVersion = after
        else if (before !== '') lastVersion = before
      } catch {
        // 磁盘瞬时异常时保留现有快照，避免影响在途请求；下次仍会继续检测。
      }
    })()
    inFlight = task
    try {
      await task
      return true
    } finally {
      if (inFlight === task) inFlight = null
    }
  }

  return new Proxy(service, {
    get(target, prop) {
      if (prop === 'syncFromDisk') return syncFromDisk
      if (prop === 'resolve') {
        return async (ref) => {
          await syncFromDisk(false)
          return await target.resolve(ref)
        }
      }
      if (prop === 'describe') {
        return async (ref) => {
          await syncFromDisk(false)
          return await target.describe(ref)
        }
      }
      if (prop === 'set') {
        return async (ref, value) => {
          const result = await target.set(ref, value)
          const version = statCredentialFile(filePath)
          if (version !== '') lastVersion = version
          return result
        }
      }
      if (prop === 'unset') {
        return async (ref) => {
          const result = await target.unset(ref)
          const version = statCredentialFile(filePath)
          if (version !== '') lastVersion = version
          return result
        }
      }
      const value = Reflect.get(target, prop, target)
      return typeof value === 'function' ? value.bind(target) : value
    },
  })
}
