/**
 * 0.1.4 常驻 worker 测试：短命令复用同一 worker / 中文参数 / workerEnabled=false 回退 /
 * 被杀后自动重拉 / 长任务（daily）仍走 spawn。
 * 运行：node test/worker.test.mjs（在仓库根目录）
 */
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { runCli, getWorkerStats, shutdownWorker } from '../runner.js'

const here = fileURLToPath(new URL('.', import.meta.url))
const root = path.resolve(here, '..')
const bundled = path.join(
  process.env.USERPROFILE || os.homedir(),
  '.dsh', 'dsh-runtimes', 'dsh-primary-runtime',
  'dependencies', 'python', 'python.exe')
const python = fs.existsSync(bundled) ? bundled : 'python'
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'dafeiyu-worker-'))
const dbPath = path.join(tmp, 'w.db')
const cfg = { pythonPath: python, cwd: root, dbPath, workerEnabled: true }

async function main() {
  shutdownWorker()
  const s0 = getWorkerStats()
  const init = await runCli(cfg, ['init'], { python, cwd: root })
  assert.equal(init.ok, true, 'init 应成功: ' + JSON.stringify(init.error))

  // 1) 两次 status 应复用同一个 worker 进程
  const a = await runCli(cfg, ['status'], { python, cwd: root })
  const b = await runCli(cfg, ['status'], { python, cwd: root })
  assert.equal(a.ok, true); assert.equal(b.ok, true)
  assert.equal(a.data.schema_version, 11)
  const s1 = getWorkerStats()
  assert.equal(s1.spawns - s0.spawns, 1, '两次短命令应只启动 1 个 worker 进程')
  assert.equal(s1.requests - s0.requests, 2, '两次请求都应走 worker')
  assert.equal(s1.alive, true)

  // 2) 中文参数经 worker 往返（write + recall）
  const w = await runCli(cfg, ['write', '--session', 's1', '--user', '你好，世界', '--assistant', '收到'],
    { python, cwd: root })
  assert.equal(w.ok, true, 'write 应成功: ' + JSON.stringify(w.error))
  assert.ok(w.data.turn_id > 0)
  const r = await runCli(cfg, ['recall', '你好'], { python, cwd: root })
  assert.equal(r.ok, true)
  assert.ok(Array.isArray(r.data) && r.data.some((it) => String(it.content).includes('你好')),
    'worker 应正确处理中文参数（UTF-8 管道）')

  // 3) workerEnabled=false → 走 spawn，不增加 worker 请求计数
  const s2 = getWorkerStats()
  const c = await runCli({ ...cfg, workerEnabled: false }, ['status'], { python, cwd: root })
  assert.equal(c.ok, true)
  assert.equal(getWorkerStats().requests, s2.requests, 'workerEnabled=false 不应走 worker')

  // 4) 杀掉 worker → 下次调用自动重拉，结果一致
  shutdownWorker()
  assert.equal(getWorkerStats().alive, false)
  const d = await runCli(cfg, ['status'], { python, cwd: root })
  assert.equal(d.ok, true)
  const s3 = getWorkerStats()
  assert.equal(s3.alive, true)
  assert.ok(s3.spawns > s2.spawns, '杀掉后应自动重拉 worker')

  // 5) 长任务仍走 spawn（不进 worker 排队）
  const before = getWorkerStats().requests
  const daily = await runCli(cfg, ['daily', '--no-dream'], { python, cwd: root, timeoutMs: 60000 })
  assert.equal(daily.ok, true, 'daily 应成功: ' + JSON.stringify(daily.error))
  assert.equal(getWorkerStats().requests, before, 'daily 应走 spawn（不进 worker）')

  // 6) 失败命令经 worker 也返回 ok=false 而不是把 worker 弄死（越界参数 → 范围校验拒绝）
  const bad = await runCli(cfg, ['params', 'set', 'recall_limit_max', '99999'], { python, cwd: root })
  assert.equal(bad.ok, false, '越界参数应该失败')
  const after = await runCli(cfg, ['status'], { python, cwd: root })
  assert.equal(after.ok, true, '失败命令后 worker 应仍可用')
  assert.equal(getWorkerStats().alive, true)

  shutdownWorker()
  fs.rmSync(tmp, { recursive: true, force: true })
  console.log('worker 常驻进程测试全部通过 ✓')
}

main().catch((e) => {
  console.error('worker 测试失败:', e)
  shutdownWorker()
  try { fs.rmSync(tmp, { recursive: true, force: true }) } catch { /* ignore */ }
  process.exit(1)
})
