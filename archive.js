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
 * - 0.1.2：不再直接 copy mem.db/-wal/-shm 三件套。WAL 模式下并发写入的
 *   turn/pulse/fish 可能在我们复制主库与 WAL 之间做 checkpoint，逐文件拷贝
 *   会得到互相不一致的「旧主库 + 不匹配的 WAL/SHM」，恢复后丢事务甚至损坏。
 *   改为用 SQLite 在线 backup API（sqlite3.connect(src).backup(dst)）生成一份
 *   事务一致的独立单文件快照（.backup-tmp），再把它重命名为 mem.db 打包；
 *   归档里不再带 -wal/-shm。源库若是纯文本/非 SQLite 测试夹具或 backup 失败，
 *   退回旧的三件套拷贝并在日志里告警。
 * - 只在 daily 成功后（或用户手动 backup）调用，避开写入中途。
 * - 按文件名（时间戳）保留最近 N 份，旧的自动清理。
 * - 0.1.2：支持多目标目录（主位置 + 副本位置），每个位置独立归档、独立轮转。
 *
 * @module @local/dsh-dafeiyu/archive
 */

import { spawn } from 'node:child_process'
import { spawnSync } from 'node:child_process'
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

// 归档只收引擎自己的每日快照 snapshot-YYYY-MM-DD.json。
// 0.1.2：手动导出 / 立即同步写的 snapshot-export-*.json 是「导出件」，不是记忆备份——
// 以前 ^snapshot-.*\.json$ 把它们全部收进每次归档，而 Python 的每日快照清理只认
// snapshot-YYYY-MM-DD.json，导致 backups 目录单调膨胀、每份归档越来越大。
// 同时每日快照清理也不再对 export 文件做 strptime 失败 continue，见 consolidate._daily_backup。
const SNAPSHOT_RE = /^snapshot-\d{4}-\d{2}-\d{2}\.json$/u
const DB_SIDECARS = ['', '-wal', '-shm']
const SQLITE_MAGIC = 'SQLite format 3\0'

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
    // 归档内路径：库在数据目录外退化成裸文件名；在目录内保留相对路径
    const rel0 = path.relative(source, database)
    const relDb = rel0.startsWith('..') || path.isAbsolute(rel0) ? path.basename(database) : rel0
    add(database, relDb)
    for (const suffix of DB_SIDECARS) {
      const abs = `${database}${suffix}`
      if (!isFile(abs)) continue
      const rel = path.relative(source, abs)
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

/** 源库是否是 SQLite 数据库文件（按文件头判断；测试里的纯文本夹具不是）。 */
function isSqliteFile(file) {
  try {
    const fd = fs.openSync(file, 'r')
    try {
      const buf = Buffer.alloc(16)
      const n = fs.readSync(fd, buf, 0, 16, 0)
      return n === 16 && buf.toString('latin1') === SQLITE_MAGIC
    } finally {
      fs.closeSync(fd)
    }
  } catch {
    return false
  }
}

/**
 * 0.1.2：用 SQLite 在线 backup API 把源库复制成一份事务一致的独立单文件。
 * 通过 Python 子进程执行（插件不引入 sqlite 原生依赖）；读取用只读 URI 打开，
 * 不会修改源库。backup 在 SQLite 的读事务里完成，与并发写入的 checkpoint
 * 互不撕裂；输出文件是自包含的（journal_mode=DELETE），不需要 -wal/-shm。
 * 返回 true=成功写入 dst；false=失败（调用方回退到旧拷贝）。
 */
function sqliteBackup(python, srcFile, dstFile, logger) {
  const code = [
    'import sqlite3, sys, pathlib',
    'src, dst = sys.argv[1], sys.argv[2]',
    'uri = pathlib.Path(src).resolve().as_uri() + "?mode=ro"',
    's = sqlite3.connect(uri, uri=True, timeout=10.0)',
    'd = sqlite3.connect(dst)',
    'try:',
    '    s.backup(d)',
    '    d.execute("PRAGMA journal_mode=DELETE")',
    '    d.commit()',
    'finally:',
    '    d.close()',
    '    s.close()',
  ].join('\n')
  try {
    const r = spawnSync(python, ['-c', code, srcFile, dstFile], {
      windowsHide: true, timeout: 120000, encoding: 'utf8',
    })
    if (r.error) throw r.error
    if (r.status !== 0) throw new Error((r.stderr || '').trim() || `python exited ${r.status}`)
    return isFile(dstFile) && isSqliteFile(dstFile)
  } catch (error) {
    if (typeof logger?.warn === 'function') {
      logger.warn(`[dafeiyu/archive] SQLite backup 失败，回退为逐文件拷贝: ${String(error)}`)
    }
    try { fs.unlinkSync(dstFile) } catch { /* ignore */ }
    return false
  }
}

/** 把白名单文件复制到临时目录，返回 { root, inner }。读取用原始绝对路径。
 *  database = 要归档的源库路径；python = 用于 SQLite backup 的解释器。 */
function stage(source, entries, { database = '', python = 'python', logger } = {}) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'dafeiyu-archive-'))
  const inner = path.join(root, path.basename(source))
  fs.mkdirSync(inner, { recursive: true })
  let consistent = false
  if (database && isSqliteFile(database)) {
    const relDb = entries.find((e) => e.abs === database)?.rel || path.basename(database)
    const dst = path.join(inner, relDb)
    fs.mkdirSync(path.dirname(dst), { recursive: true })
    consistent = sqliteBackup(python, database, dst, logger)
  }
  for (const entry of entries) {
    // 一致快照模式下跳过原始主库及 -wal/-shm（单文件已包含全部已提交事务）
    if (consistent && (entry.abs === database || entry.abs === `${database}-wal` || entry.abs === `${database}-shm`)) continue
    const dest = path.join(inner, entry.rel)
    fs.mkdirSync(path.dirname(dest), { recursive: true })
    fs.copyFileSync(entry.abs, dest)
  }
  return { root, inner, consistent }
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
 * @param options.python Python 解释器（用于 SQLite 在线 backup 生成一致快照），默认 'python'
 * @returns {{ files: {file,removed,entryCount}[], file: string, removed: string[], entryCount: number }}
 */
export async function archiveFolder(source, outDir, { keep = 40, logger, dbFile, extraSnapshotDirs = [], python = 'python' } = {}) {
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

  // 要归档的源库：优先显式 dbFile；否则取收集到的 mem.db
  const database = dbFile ? path.resolve(dbFile) : (entries.find((e) => path.basename(e.rel) === 'mem.db')?.abs || '')
  const staged = stage(resolvedSource, entries, { database, python, logger })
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
        // 0.1.2：tar 半途失败可能留下半截/损坏的目标文件——先删掉再回退，
        // 回退失败也要清掉残留，不能让「坏 zip」冒充归档。
        try { fs.unlinkSync(file) } catch { /* 不存在也没关系 */ }
        const escapedInner = staged.inner.replace(/'/gu, "''")
        const escapedFile = file.replace(/'/gu, "''")
        try {
          await run('powershell', [
            '-NoProfile', '-NonInteractive', '-Command',
            `Compress-Archive -Path '${escapedInner}' -DestinationPath '${escapedFile}' -Force`,
          ])
        } catch (psError) {
          try { fs.unlinkSync(file) } catch { /* ignore */ }
          throw new Error(`归档失败：tar 与 Compress-Archive 回退均失败（${String(tarError)}；${String(psError)}）`)
        }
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
          + `${staged.consistent ? '，库为 SQLite 一致快照' : ''}`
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
