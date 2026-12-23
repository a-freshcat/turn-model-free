// 弹性图片附件兜底层：包装宿主 @deepseek-ai/dsh-attachment-local，并在 native sharp
// 不可用（例如 DSH 升级切换 app.asar 后原目录消失、或纯 Node 运行时缺少/ABI 不匹配 sharp）
// 时自动降级为纯 JS 图片头解析 + 内容寻址存储，避免带图请求报
// `图片保存失败：Cannot find module 'sharp'`。
import { createHash } from 'node:crypto'
import { mkdirSync, readFileSync, renameSync, unlinkSync, writeFileSync } from 'node:fs'
import path from 'node:path'

const MAX_IMAGE_BYTES = 50 * 1024 * 1024
const CACHE_MAX_ENTRIES = 64
const CACHE_MAX_BYTES = 128 * 1024 * 1024
const ALLOWED_MEDIA_TYPES = new Set(['image/png', 'image/jpeg', 'image/webp', 'image/gif'])
const SHA256_REF_RE = /^sha256:([a-f0-9]{64})$/

export function isSharpUnavailableError(error) {
  if (!error) return false
  const parts = []
  let current = error
  for (let depth = 0; depth < 4 && current; depth += 1) {
    if (typeof current === 'string') {
      parts.push(current)
      break
    }
    if (typeof current.code === 'string') parts.push(current.code)
    if (typeof current.message === 'string') parts.push(current.message)
    current = current.cause
  }
  const text = parts.join(' ')
  return /cannot find module ['"]?sharp|could not load the ["']?sharp|@img\/sharp|libvips|ERR_DLOPEN_FAILED/i.test(text)
    || (/MODULE_NOT_FOUND|ENOENT/i.test(text) && /sharp|dsh-attachment-local/i.test(text))
}

export function parseImageHeader(input) {
  const buf = Buffer.isBuffer(input) ? input : Buffer.from(input.buffer, input.byteOffset, input.byteLength)
  if (buf.length < 4) return null

  // PNG: 89 50 4E 47 0D 0A 1A 0A + IHDR
  if (
    buf.length >= 24
    && buf[0] === 0x89 && buf[1] === 0x50 && buf[2] === 0x4e && buf[3] === 0x47
    && buf[4] === 0x0d && buf[5] === 0x0a && buf[6] === 0x1a && buf[7] === 0x0a
  ) {
    const width = buf.readUInt32BE(16)
    const height = buf.readUInt32BE(20)
    if (width > 0 && height > 0) return { mediaType: 'image/png', width, height }
    return { mediaType: 'image/png', width: 1, height: 1 }
  }

  // GIF: GIF87a / GIF89a
  if (
    buf.length >= 10
    && buf[0] === 0x47 && buf[1] === 0x49 && buf[2] === 0x46 && buf[3] === 0x38
    && (buf[4] === 0x37 || buf[4] === 0x39) && buf[5] === 0x61
  ) {
    const width = buf.readUInt16LE(6)
    const height = buf.readUInt16LE(8)
    return { mediaType: 'image/gif', width: width > 0 ? width : 1, height: height > 0 ? height : 1 }
  }

  // WebP: RIFF....WEBP
  if (
    buf.length >= 12
    && buf[0] === 0x52 && buf[1] === 0x49 && buf[2] === 0x46 && buf[3] === 0x46
    && buf[8] === 0x57 && buf[9] === 0x45 && buf[10] === 0x42 && buf[11] === 0x50
  ) {
    if (buf.length >= 30) {
      const chunk = buf.toString('ascii', 12, 16)
      if (chunk === 'VP8X') {
        const width = 1 + (buf[24] | (buf[25] << 8) | (buf[26] << 16))
        const height = 1 + (buf[27] | (buf[28] << 8) | (buf[29] << 16))
        if (width > 0 && height > 0) return { mediaType: 'image/webp', width, height }
      } else if (chunk === 'VP8L' && buf[20] === 0x2f) {
        const bits = buf.readUInt32LE(21)
        const width = (bits & 0x3fff) + 1
        const height = ((bits >> 14) & 0x3fff) + 1
        if (width > 0 && height > 0) return { mediaType: 'image/webp', width, height }
      } else if (chunk === 'VP8 ' && buf[23] === 0x9d && buf[24] === 0x01 && buf[25] === 0x2a) {
        const width = buf.readUInt16LE(26) & 0x3fff
        const height = buf.readUInt16LE(28) & 0x3fff
        if (width > 0 && height > 0) return { mediaType: 'image/webp', width, height }
      }
    }
    return { mediaType: 'image/webp', width: 1, height: 1 }
  }

  // JPEG: FF D8 ... SOF0..SOF15 (excluding DHT/JPG/DAC)
  if (buf[0] === 0xff && buf[1] === 0xd8) {
    let offset = 2
    while (offset + 1 < buf.length) {
      if (buf[offset] !== 0xff) break
      while (offset < buf.length && buf[offset] === 0xff) offset += 1
      if (offset >= buf.length) break
      const marker = buf[offset]
      offset += 1
      if (marker === 0xd9 || marker === 0xda) break
      if (marker === 0x01 || (marker >= 0xd0 && marker <= 0xd8)) continue
      if (offset + 2 > buf.length) break
      const segLen = buf.readUInt16BE(offset)
      if (segLen < 2 || offset + segLen > buf.length) break
      const isSof = marker >= 0xc0 && marker <= 0xcf && marker !== 0xc4 && marker !== 0xc8 && marker !== 0xcc
      if (isSof && segLen >= 7) {
        const height = buf.readUInt16BE(offset + 3)
        const width = buf.readUInt16BE(offset + 5)
        if (width > 0 && height > 0) return { mediaType: 'image/jpeg', width, height }
      }
      offset += segLen
    }
    return { mediaType: 'image/jpeg', width: 1, height: 1 }
  }

  return null
}

function sanitizeName(value) {
  if (typeof value !== 'string') return undefined
  const clean = value
    .slice(Math.max(value.lastIndexOf('/'), value.lastIndexOf('\\')) + 1)
    .replace(/[\u0000-\u001f\u007f]/g, '')
    .trim()
    .slice(0, 255)
  return clean || undefined
}

export function createPureJsAttachmentStore(dshHome) {
  const root = dshHome ? path.join(dshHome, 'attachments', 'v1') : ''
  const cache = new Map() // sha256 -> { data: Uint8Array, bytes: number }
  let cacheBytes = 0

  const remember = (sha256, data) => {
    const existing = cache.get(sha256)
    if (existing) {
      cache.delete(sha256)
      cache.set(sha256, existing)
      return
    }
    const bytes = data.byteLength
    while ((cache.size >= CACHE_MAX_ENTRIES || cacheBytes + bytes > CACHE_MAX_BYTES) && cache.size > 0) {
      const oldestKey = cache.keys().next().value
      const oldest = cache.get(oldestKey)
      cache.delete(oldestKey)
      if (oldest) cacheBytes -= oldest.bytes
    }
    if (bytes <= CACHE_MAX_BYTES) {
      cache.set(sha256, { data, bytes })
      cacheBytes += bytes
    }
  }

  const objectPath = (sha256) => (root ? path.join(root, 'objects', sha256.slice(0, 2), sha256) : '')

  const persistBestEffort = (sha256, data) => {
    const target = objectPath(sha256)
    if (!target) return
    const dir = path.dirname(target)
    const tmp = `${target}.tmf-${process.pid}-${Date.now()}-${Math.random().toString(36).slice(2, 8)}.tmp`
    try {
      mkdirSync(dir, { recursive: true })
      writeFileSync(tmp, data)
      renameSync(tmp, target)
    } catch {
      try { unlinkSync(tmp) } catch { /* ignore */ }
    }
  }

  const saveImage = async (input) => {
    const raw = input?.data
    if (!(raw instanceof Uint8Array) && !Buffer.isBuffer(raw)) {
      throw new Error('Image data must be bytes.')
    }
    const data = new Uint8Array(raw.buffer, raw.byteOffset, raw.byteLength)
    if (data.byteLength === 0) throw new Error('Image is empty.')
    if (data.byteLength > MAX_IMAGE_BYTES) throw new Error('Image exceeds the configured byte limit.')

    const detected = parseImageHeader(data)
    const declared = typeof input?.mediaType === 'string' ? input.mediaType.trim().toLowerCase() : ''
    if (!detected) {
      throw new Error('Unsupported or malformed image data.')
    }
    if (declared && ALLOWED_MEDIA_TYPES.has(declared) && detected.mediaType !== declared) {
      throw new Error('Declared image type does not match its bytes.')
    }
    const mediaType = detected.mediaType
    const sha256 = createHash('sha256').update(data).digest('hex')
    const copied = new Uint8Array(data)
    remember(sha256, copied)
    persistBestEffort(sha256, copied)
    const name = sanitizeName(input?.name)
    return {
      attachmentId: `sha256:${sha256}`,
      mediaType,
      width: detected.width,
      height: detected.height,
      bytes: copied.byteLength,
      ...(name !== undefined ? { name } : {}),
    }
  }

  const readImage = async (ref, signal) => {
    signal?.throwIfAborted?.()
    const match = SHA256_REF_RE.exec(String(ref?.attachmentId ?? ''))
    if (!match) throw new Error('Attachment reference is invalid.')
    const sha256 = match[1]
    const cached = cache.get(sha256)
    if (cached) {
      cache.delete(sha256)
      cache.set(sha256, cached)
      return { ref, data: cached.data }
    }
    const target = objectPath(sha256)
    if (!target) throw new Error('Attachment object is missing.')
    let raw
    try {
      raw = readFileSync(target)
    } catch (error) {
      if (error && error.code === 'ENOENT') throw new Error('Attachment object is missing.')
      throw new Error(`Unable to read image attachment: ${error instanceof Error ? error.message : String(error)}`)
    }
    const data = new Uint8Array(raw.buffer, raw.byteOffset, raw.byteLength)
    if (createHash('sha256').update(data).digest('hex') !== sha256) {
      throw new Error('Stored attachment failed integrity verification.')
    }
    remember(sha256, data)
    return { ref, data }
  }

  const readImageRequest = async (ref, _target, signal) => {
    const stored = await readImage(ref, signal)
    return {
      attachment: stored.ref,
      data: stored.data,
      mediaType: stored.ref.mediaType,
      bytes: stored.data.byteLength,
      width: stored.ref.width,
      height: stored.ref.height,
    }
  }

  return {
    saveImage,
    readImage,
    readImageRequest,
    hasCached(attachmentId) {
      const match = SHA256_REF_RE.exec(String(attachmentId ?? ''))
      return match ? cache.has(match[1]) : false
    },
  }
}

export function patchResilientAttachments(nativeStore, { dshHome, warn } = {}) {
  const fallback = createPureJsAttachmentStore(dshHome)
  if (!nativeStore || typeof nativeStore.saveImage !== 'function') {
    return fallback
  }
  const origSaveImage = nativeStore.saveImage.bind(nativeStore)
  const origReadImage = typeof nativeStore.readImage === 'function'
    ? nativeStore.readImage.bind(nativeStore)
    : null
  const origReadImageRequest = typeof nativeStore.readImageRequest === 'function'
    ? nativeStore.readImageRequest.bind(nativeStore)
    : null

  let nativeBroken = false
  let warned = false
  const markBroken = (error) => {
    nativeBroken = true
    if (!warned) {
      warned = true
      const detail = error instanceof Error ? error.message : String(error)
      warn?.(`[attachments] native sharp unavailable, falling back to pure-JS image store: ${detail}`)
    }
  }

  nativeStore.saveImage = async (input) => {
    if (!nativeBroken) {
      try {
        return await origSaveImage(input)
      } catch (error) {
        if (!isSharpUnavailableError(error)) throw error
        markBroken(error)
      }
    }
    return await fallback.saveImage(input)
  }

  nativeStore.readImage = async (ref, signal) => {
    if (nativeBroken || fallback.hasCached(ref?.attachmentId) || !origReadImage) {
      return await fallback.readImage(ref, signal)
    }
    try {
      return await origReadImage(ref, signal)
    } catch (error) {
      if (!isSharpUnavailableError(error)) throw error
      markBroken(error)
      return await fallback.readImage(ref, signal)
    }
  }

  nativeStore.readImageRequest = async (ref, target, signal) => {
    if (!nativeBroken && !fallback.hasCached(ref?.attachmentId) && origReadImageRequest) {
      try {
        return await origReadImageRequest(ref, target, signal)
      } catch (error) {
        if (!isSharpUnavailableError(error)) throw error
        markBroken(error)
      }
    }
    return await fallback.readImageRequest(ref, target, signal)
  }

  return nativeStore
}
