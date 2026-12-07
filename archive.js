/**
 * 记忆目录归档：把记忆数据目录整包压成带时间戳的 zip，放到指定的 b 目录。
 *
 * 设计约束：
 * - 只在 daily 成功之后（或用户手动 backup）调用，避开 SQLite 正在写的中途；
 * - 源目录与目标目录不能互相包含，避免把自己压进自己；
 * - 按文件名（时间戳）保留最近 N 份，旧的自动清理；
 * - 优先用 Windows 自带的 bsdtar（tar.exe -a 会按 .zip 后缀选择 zip 格式），
 *   失败再退回 PowerShell Compress-Archive。
 *
 * @module @local/dsh-dafeiyu/archive
 */

import { spawn } from 'node:child_process'
import fs from 'node:fs'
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
 * 归档一个目录。
 * @param source 记忆目录（绝对路径或相对 cwd）
 * @param outDir 归档目录（b）
 * @param options.keep 保留份数，默认 40
 * @param options.logger 宿主 logger
 * @returns {{ file: string, removed: string[] }}
 */
export async function archiveFolder(source, outDir, { keep = 40, logger } = {}) {
  const resolvedSource = path.resolve(source)
  if (!fs.existsSync(resolvedSource)) throw new Error(`archive source does not exist: ${resolvedSource}`)
  if (!fs.statSync(resolvedSource).isDirectory()) throw new Error(`archive source is not a directory: ${resolvedSource}`)
  const resolvedOut = path.resolve(outDir)
  if (resolvedOut === resolvedSource || resolvedOut.startsWith(resolvedSource + path.sep)) {
    throw new Error('archive directory must not be inside the memory directory')
  }
  fs.mkdirSync(resolvedOut, { recursive: true })
  const file = path.join(resolvedOut, `memory-${timestamp()}.zip`)
  const parent = path.dirname(resolvedSource)
  const base = path.basename(resolvedSource)
  try {
    await run('tar', [
      '-a', '-c', '-f', file,
      '--exclude', '__pycache__',
      '--exclude', '*.pyc',
      '--exclude', '*.log',
      '-C', parent, base,
    ])
  } catch (tarError) {
    if (typeof logger?.warn === 'function') logger.warn(`[dafeiyu/archive] tar 失败，改用 Compress-Archive: ${String(tarError)}`)
    const escapedSource = resolvedSource.replace(/'/gu, "''")
    const escapedFile = file.replace(/'/gu, "''")
    await run('powershell', [
      '-NoProfile', '-NonInteractive', '-Command',
      `Compress-Archive -LiteralPath '${escapedSource}' -DestinationPath '${escapedFile}' -Force`,
    ])
  }
  const removed = prune(resolvedOut, keep)
  if (typeof logger?.info === 'function') {
    logger.info(`[dafeiyu/archive] ${file}${removed.length === 0 ? '' : `（清理 ${removed.length} 份旧归档）`}`)
  }
  return { file, removed }
}