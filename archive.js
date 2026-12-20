/**
 * 记忆数据归档：把「记忆本身」压成带时间戳的 zip，放到指定的备份目录。
 *
 * 设计约束与取舍：
 * - 只归档记忆数据，不归档程序源码：mem.db（含 WAL 附属文件）与
 *   引擎自己导出的 backups/snapshot-*.json。源码从插件包就能取回，
 *   每次备份重复塞进去只会让档案臃肿、且淹没有用数据。
 * - 采用白名单收集而非排除规则：备份目录通常就位于数据目录内
 *   （发布形态：数据根/backups），排除规则很容易把新归档自身、
 *   或本该保留的每日快照一起漏掉；白名单则始终精确。
 * - 先复制到临时目录再压缩，因此归档目录位于数据目录内部也安全，
 *   不会出现「zip 压 zip 自我膨胀」。
 * - WAL 模式下 mem.db-wal 可能仍持有未落盘的最新事务，必须一并归档，
 *   否则备份出来的是旧数据。
 * - 只在 daily 成功后（或用户手动 backup）调用，避开写入中途。
 * - 按文件名（时间戳）保留最近 N 份，旧的自动清理。
 * - 0.1.2：支持多目标目录（主位置 + 副本位置），每个位置独立归档、独立轮转。
 *
 * @module @local/dsh-dafeiyu/archive
 */

import { spawn } from 'node:child_process'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'

/** 本地时间戳：2026-12-06_21-50-03（文件名安全，可直接排序）。 */
export function timestamp(date = new Date()) {
  const pad = (value) => String(value).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`
    + `_${pad(date.getHours())}-${pad(date.getMinutes())}-${pad(date.getSeconds())}`
}

/** 运行一个子进程，只关心退出码与 stderr。 */
function run(command, args, timeoutMs = 120000) {
  return new Promise((resolve, reject) => {
    const child = spawn(command, args, { windowsHide: true })
    let err = ''
    const timer = setTimeout(() => {
      try { child.kill() } catch { /* already gone */ }
      reject(new Error(`${command} timed out after ${timeoutMs}ms`))
    }, timeoutMs)
    child.stderr.on('data', (data) => { err += data })
    child.on('error', (error) => {
      clearTimeout(timer)
      reject(error)
    })
    child.on('close', (code) => {
      clearTimeout(timer)
      if (code === 0) resolve()
      else reject(new Error(`${command} exited ${code}: ${err.trim()}`))
    })
  })
}

/** 运行一个子进程并收集 stdout。 */
function capture(command, args, timeoutMs = 120000) {
  return new Promise((resolve, reject) => {
    const child = spawn(command, args, { windowsHide: true })
    let out = ''
    let err = ''
    const timer = setTimeout(() => {
      try { child.kill() } catch { /* already gone */ }
      reject(new Error(`${command} timed out after ${timeoutMs}ms`))
    }, timeoutMs)
    child.stdout.on('data', (data) => { out += data })
    child.stderr.on('data', (data) => { err += data })
    child.on('error', (error) => {
      clearTimeout(timer)
      reject(error)
    })
    child.on('close', (code) => {
      clearTimeout(timer)
      if (code === 0) resolve(out)
      else reject(new Error(`${command} exited ${code}: ${err.trim()}`))
    })
  })
}

// 手动导出 / import replace 前的自动备份（snapshot-export-*.json /
// snapshot-pre-import-*.json）也进每日归档：统一以 snapshot- 开头即可。
const SNAPSHOT_RE = /^snapshot-.*\.json$/u
const DB_SIDECARS = ['', '-wal', '-shm']

function isFile(abs) {
  try {
    return fs.statSync(abs).isFile()
  } catch {
    return false
  }
}

/**
 * 收集要归档的文件（原始绝对路径 + 归档内的相对路径）。
 *
 * 库可以放在数据目录之外（自定义 dbPath，例如放到同步盘）：这时归档内的
 * 路径退化成按文件名（避免 .. 逃出归档根），但**读取始终用原始绝对路径**，
 * 不能拿相对路径回拼数据目录——那会读到一个不存在的文件（ENOENT）。
 *
 * @param source 数据目录
 * @param dbFile 明确指定的库文件（可空；为空则在目录里找 mem.db）
 * @param extraDirs 额外的快照目录（例如 dbPath 所在目录的 backups/），可为空
 * @returns {{ abs: string, rel: string }[]} 按 rel 排序
 */
function collect(source, dbFile, extraDirs = []) {
  const entries = new Map() // rel -> abs（同一 rel 只收一次）
  const add = (abs, rel) => {
    const clean = rel.split(path.sep).join('/')
    if (!entries.has(clean)) entries.set(clean, abs)
  }
  const databases = []
  if (dbFile) {
    databases.push(path.resolve(dbFile))
  } else {
    for (const name of fs.readdirSync(source)) {
      if (name === 'mem.db') databases.push(path.join(source, name))
    }
  }
  for (const database of databases) {
    for (const suffix of DB_SIDECARS) {
      const abs = `${database}${suffix}`
      if (!isFile(abs)) continue
      const rel = path.relative(source, abs)
      // 库在数据目录外：归档内用裸文件名；库在数据目录内：保留相对路径
      add(abs, rel.startsWith('..') || path.isAbsolute(rel) ? path.basename(abs) : rel)
    }
  }
  const snapshotDirs = [path.join(source, 'backups'), ...extraDirs.filter(Boolean)]
  const seenDirs = new Set()
  for (const backupDir of snapshotDirs) {
    const resolvedDir = path.resolve(backupDir)
    if (seenDirs.has(resolvedDir)) continue
    seenDirs.add(resolvedDir)
    try {
      if (!fs.statSync(resolvedDir).isDirectory()) continue
      for (const name of fs.readdirSync(resolvedDir)) {
        if (SNAPSHOT_RE.test(name) && isFile(path.join(resolvedDir, name))) {
          add(path.join(resolvedDir, name), `backups/${name}`)
        }
      }
    } catch {
      /* 没有快照目录也算正常 */
    }
  }
  return [...entries.entries()]
    .map(([rel, abs]) => ({ abs, rel }))
    .sort((a, b) => a.rel.localeCompare(b.rel))
}

/** 把白名单文件复制到临时目录，返回 { root, inner }。读取用原始绝对路径。 */
function stage(source, entries) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'dafeiyu-archive-'))
  const inner = path.join(root, path.basename(source))
  fs.mkdirSync(inner, { recursive: true })
  for (const entry of entries) {
    const dest = path.join(inner, entry.rel)
    fs.mkdirSync(path.dirname(dest), { recursive: true })
    fs.copyFileSync(entry.abs, dest)
  }
  return { root, inner }
}

/** 只保留最近 keep 份归档。 */
function prune(directory, keep) {
  if (!Number.isInteger(keep) || keep <= 0) return []
  const files = fs.readdirSync(directory)
    .filter((name) => /^memory-\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}\.zip$/u.test(name))
    .sort()
  const removed = []
  while (files.length > keep) {
    const victim = files.shift()
    try {
      fs.unlinkSync(path.join(directory, victim))
      removed.push(victim)
    } catch {
      /* 删除失败不影响本次归档 */
    }
  }
  return removed
}

/**
 * 归档一个记忆数据目录。
 * @param source 数据目录（绝对路径或相对 cwd）
 * @param outDir 备份目录（或目录数组，0.1.2 多目标）；允许位于数据目录内部，
 *               白名单收集天然避开自身
 * @param options.keep 每个目标位置的保留份数，默认 40（下限 10）
 * @param options.dbFile 明确的库文件路径（config.dbPath），缺省时在 source 里找 mem.db
 * @param options.extraSnapshotDirs 额外的快照目录（如 dbPath 所在目录的 backups/）
 * @param options.logger 宿主 logger
 * @returns {{ files: {file,removed,entryCount}[], file: string, removed: string[], entryCount: number }}
 */
export async function archiveFolder(source, outDir, { keep = 40, logger, dbFile, extraSnapshotDirs = [] } = {}) {
  const resolvedSource = path.resolve(source)
  if (!fs.existsSync(resolvedSource)) throw new Error(`archive source does not exist: ${resolvedSource}`)
  if (!fs.statSync(resolvedSource).isDirectory()) throw new Error(`archive source is not a directory: ${resolvedSource}`)
  const dirs = (Array.isArray(outDir) ? outDir : [outDir])
    .filter((dir) => typeof dir === 'string' && dir.trim() !== '')
    .map((dir) => path.resolve(dir))
    .filter((dir) => dir !== resolvedSource)
  if (dirs.length === 0) {
    throw new Error('no enabled save location（没有启用的保存位置，或保存位置与数据目录相同）')
  }

  const entries = collect(resolvedSource, dbFile ? path.resolve(dbFile) : '', extraSnapshotDirs)
  if (entries.length === 0) {
    throw new Error(`no memory data found in ${resolvedSource}（需要 mem.db 或 backups/snapshot-*.json）`)
  }

  const staged = stage(resolvedSource, entries)
  const files = []
  try {
    for (const resolvedOut of dirs) {
      fs.mkdirSync(resolvedOut, { recursive: true })
      const file = path.join(resolvedOut, `memory-${timestamp()}.zip`)
      try {
        await run('tar', ['-a', '-c', '-f', file, '-C', staged.root, path.basename(staged.inner)])
      } catch (tarError) {
        if (typeof logger?.warn === 'function') {
          logger.warn(`[dafeiyu/archive] tar 失败，改用 Compress-Archive: ${String(tarError)}`)
        }
        const escapedInner = staged.inner.replace(/'/gu, "''")
        const escapedFile = file.replace(/'/gu, "''")
        await run('powershell', [
          '-NoProfile', '-NonInteractive', '-Command',
          `Compress-Archive -Path '${escapedInner}' -DestinationPath '${escapedFile}' -Force`,
        ])
      }
      let entryCount = 0
      try {
        const listing = await capture('tar', ['-tf', file])
        entryCount = listing.split(/\r?\n/u).filter((line) => line.trim() !== '').length
      } catch {
        entryCount = -1 // 无法核对时按「已生成文件」处理
      }
      if (entryCount === 0) {
        try { fs.unlinkSync(file) } catch { /* ignore */ }
        throw new Error(`archive contains no entries: ${file}`)
      }
      const removed = prune(resolvedOut, keep)
      files.push({ file, removed, entryCount })
      if (typeof logger?.info === 'function') {
        logger.info(`[dafeiyu/archive] ${path.basename(file)}（${entries.length} 个记忆文件）`
          + `${removed.length === 0 ? '' : `，清理 ${removed.length} 份旧归档`}`)
      }
    }
  } finally {
    try { fs.rmSync(staged.root, { recursive: true, force: true }) } catch { /* 临时目录清理失败可忽略 */ }
  }
  const flatRemoved = files.flatMap((entry) => entry.removed)
  return {
    files,
    file: files[0]?.file ?? '',
    removed: flatRemoved,
    entryCount: files[0]?.entryCount ?? -1,
  }
}
