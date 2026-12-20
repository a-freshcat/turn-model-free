// 定位宿主 DSH 的 node_modules（`@deepseek-ai/*` 在这里）。
//
// pack.js 用裸包名 import 这些包，但它们只随 DSH 应用本体安装，不在用户目录的
// 插件树里。bridge 与 loader 都要用它，逻辑只能有一份——两处各写一份的结果是
// 「bridge 找得到、loader 找不到」，实测已经踩过一次。
import { createRequire } from 'node:module'
import { execFileSync } from 'node:child_process'
import { pathToFileURL } from 'node:url'
import { homedir } from 'node:os'
import path from 'node:path'
import fs from 'node:fs'

const PROBE = path.join('@deepseek-ai', 'cordis')

function has(dir) {
  try {
    return [
      '@deepseek-ai/cordis',
      '@deepseek-ai/dsh-credentials-local',
      '@deepseek-ai/dsh-attachment-local',
    ].every(packageName => fs.existsSync(path.join(dir, packageName, 'package.json')))
  } catch { return false }
}

function registryLocations() {
  if (process.platform !== 'win32') return []
  // `reg query /f X /d` 的 /d 只搜「数据」，且不理解反斜杠路径，实测返回空。
  // 改成全量 dump 再按「同一个键块里既有 DeepSeek Harness 又有 InstallLocation」解析。
  try {
    const out = execFileSync('reg', ['query',
      'HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall', '/s'],
      { encoding: 'utf8', timeout: 8000, windowsHide: true })
    const found = []
    for (const block of out.split(/\r?\n\r?\n/)) {
      if (!/DeepSeek\s+Harness/i.test(block)) continue
      const location = block.match(/InstallLocation\s+REG_\w+\s+(.+)/)?.[1].trim()
      const icon = block.match(/DisplayIcon\s+REG_\w+\s+"?([^"\r\n]+?\.exe)(?:"|,|\s*$)/im)?.[1]
      if (location) found.push(location)
      if (icon && path.isAbsolute(icon)) found.push(path.dirname(icon))
    }
    return found
  } catch {
    return []
  }
}

const RELATIVE_LAYOUTS = [
  ['resources', 'app', 'dsh', 'node_modules'],  // Electron 打包布局
  ['resources', 'app', 'node_modules'],
  ['node_modules'],                              // 未打包的安装
]

function staticInstallationLocations() {
  const roots = [
    process.env.LOCALAPPDATA && path.join(process.env.LOCALAPPDATA, 'Programs'),
    process.env.ProgramFiles,
    process.env['ProgramFiles(x86)'],
    '/usr/lib', '/usr/local/lib', '/Applications',
  ].filter(Boolean)
  const names = ['dsh', 'DSH', 'DeepSeek Harness', 'deepseek-harness']
  return roots.flatMap(root => names.map(name => path.join(root, name)))
}

// Portable Electron installs are common for DSH and may not register an
// uninstall entry.  Inspect only drive roots and their immediate children for
// the well-known executable.  This stays bounded while avoiding a user-specific
// drive letter in the source tree.
function portableInstallationLocations() {
  if (process.platform !== 'win32') return []
  const found = []
  for (let code = 65; code <= 90; code += 1) {
    const drive = `${String.fromCharCode(code)}:${path.sep}`
    try {
      if (!fs.existsSync(drive)) continue
      if (fs.existsSync(path.join(drive, 'DeepSeek Harness.exe'))) found.push(drive)
      for (const entry of fs.readdirSync(drive, { withFileTypes: true })) {
        if (!entry.isDirectory()) continue
        const location = path.join(drive, entry.name)
        if (/deepseek|dsh/i.test(entry.name)
          || fs.existsSync(path.join(location, 'DeepSeek Harness.exe'))) {
          found.push(location)
        }
      }
    } catch { /* inaccessible drive or directory */ }
  }
  return found
}

export function findDshElectron() {
  if (process.platform !== 'win32' || process.env.DSH_NODE_MODULES) return ''
  // 先查静态安装目录，命中后直接短路，避免冷启动拉起昂贵的 reg.exe 全量扫描。
  for (const group of [staticInstallationLocations,
    portableInstallationLocations, registryLocations]) {
    for (const location of group()) {
      const executable = path.join(location, 'DeepSeek Harness.exe')
      if (fs.existsSync(executable) && fs.existsSync(path.join(location, 'resources', 'app.asar'))) {
        return executable
      }
    }
  }
  return ''
}

let detectedModules

export function findDshModules() {
  if (process.env.DSH_NODE_MODULES) return process.env.DSH_NODE_MODULES
  if (detectedModules !== undefined) return detectedModules

  const checkCandidates = (dirs) => dirs.find(has) || ''

  // 1. Electron 宿主自身内置路径（零子进程开销）
  if (process.versions.electron) {
    const resources = path.join(path.dirname(process.execPath), 'resources')
    const hit = checkCandidates([
      path.join(resources, 'app.asar', 'dsh', 'node_modules'),
      path.join(resources, 'app.asar', 'node_modules'),
    ])
    if (hit) {
      detectedModules = hit
      return detectedModules
    }
  }

  // 2. 常见静态安装路径 + 从插件目录向上逐级查找（零子进程开销）
  const fastCandidates = []
  for (const location of [...staticInstallationLocations(), ...portableInstallationLocations()]) {
    for (const rel of RELATIVE_LAYOUTS) fastCandidates.push(path.join(location, ...rel))
  }
  let cursor = process.env.DSH_PACK_HOME
    || path.join(homedir(), '.dsh', 'profiles', 'desktop', 'node_modules', 'dsh-our-free-model')
  for (let i = 0; i < 6; i += 1) {
    cursor = path.dirname(cursor)
    fastCandidates.push(path.join(cursor, 'node_modules'))
    fastCandidates.push(cursor)
  }
  const fastHit = checkCandidates(fastCandidates)
  if (fastHit) {
    detectedModules = fastHit
    return detectedModules
  }

  // 3. 仅当静态与相对路径都未命中时，才回退到 Windows 注册表查询。
  const registryCandidates = []
  for (const location of registryLocations()) {
    for (const rel of RELATIVE_LAYOUTS) registryCandidates.push(path.join(location, ...rel))
  }
  detectedModules = checkCandidates(registryCandidates)
  return detectedModules
}

/** 指向 DSH node_modules 的 require；找不到时退回自身，让 require 报出真实缺失。 */
export function dshRequire() {
  const modules = findDshModules()
  const base = modules
    ? pathToFileURL(modules.endsWith(path.sep) ? modules : modules + path.sep).href
    : import.meta.url
  return createRequire(base)
}
