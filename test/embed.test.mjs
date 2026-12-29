/**
 * 0.1.4 语义检索测试：四档接线 / rrf_w_sem 权重 / 向量失效 / 模型打分触发策略 / 设置校验。
 * 运行：node test/embed.test.mjs（在仓库根目录）
 */
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { spawnSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'
import { runCli } from '../runner.js'
import { embedEnvOf, validateEmbedSettings, normalizeRuntimeSettings, AI_PARAM_KEYS } from '../index.js'

const here = fileURLToPath(new URL('.', import.meta.url))
const root = path.resolve(here, '..')
const fixture = path.join(here, 'embed-fixture.py')
const bundled = path.join(
  process.env.USERPROFILE || os.homedir(),
  '.dsh', 'dsh-runtimes', 'dsh-primary-runtime',
  'dependencies', 'python', 'python.exe')
const python = fs.existsSync(bundled) ? bundled : 'python'

function py(args) {
  const r = spawnSync(python, args, { cwd: root, encoding: 'utf8' })
  assert.equal(r.status, 0, `python ${args.join(' ')} 失败: ${r.stderr}`)
  return r.stdout.trim()
}

async function main() {
  // ---- Node 侧纯函数 ----
  assert.deepEqual(embedEnvOf(undefined), {
    MEMAGENT_EMBED_BACKEND: 'stub', MEMAGENT_EMBED_LLM_TRIGGER: 'weak', MEMAGENT_EMBED_LLM_CANDIDATES: '30',
  }, '未配置时应只注入 stub 与默认打分参数')
  const dshEnv = embedEnvOf({ backend: 'dsh', llmScoring: true, llmTrigger: 'always', llmCandidates: 50 })
  assert.equal(dshEnv.MEMAGENT_EMBED_BACKEND, 'dsh')
  assert.equal(dshEnv.MEMAGENT_EMBED_LLM_SCORE, '1')
  assert.equal(dshEnv.MEMAGENT_EMBED_LLM_TRIGGER, 'always')
  assert.equal(dshEnv.MEMAGENT_EMBED_LLM_CANDIDATES, '50')
  const oa = embedEnvOf({ backend: 'openai', baseUrl: ' http://x/v1 ', apiKey: 'k', model: ' m ' })
  assert.equal(oa.MEMAGENT_EMBED_BASE_URL, 'http://x/v1', '地址应 trim')
  assert.equal(oa.MEMAGENT_EMBED_MODEL, 'm', '模型名应 trim')
  assert.equal(embedEnvOf({ backend: 'nope' }).MEMAGENT_EMBED_BACKEND, 'stub', '未知档位归一化为 stub')
  assert.equal(embedEnvOf({ apiKey: '****' }).MEMAGENT_EMBED_API_KEY, undefined, '掩码密钥不注入')

  const badUrl = validateEmbedSettings({ backend: 'openai', baseUrl: '127.0.0.1' }, {})
  assert.equal(badUrl.ok, false)
  assert.equal(badUrl.code, 'bad-embed-url')
  const badModel = validateEmbedSettings({ backend: 'openai', baseUrl: 'http://x/v1', model: '' }, {})
  assert.equal(badModel.code, 'bad-embed-model')
  const badCand = validateEmbedSettings({ backend: 'stub', llmCandidates: 5 }, {})
  assert.equal(badCand.code, 'bad-embed-candidates')
  const good = validateEmbedSettings({ backend: 'openai', baseUrl: 'http://x/v1', model: 'm', apiKey: '****', llmCandidates: 30 }, { apiKey: 'secret' })
  assert.equal(good.ok, true)
  assert.equal(good.embed.apiKey, 'secret', "提交 '****' 时沿用当前密钥")
  const norm = normalizeRuntimeSettings({ embed: { backend: 'local', llmCandidates: 999 } }, 'D:/b', 40)
  assert.equal(norm.embed.backend, 'local')
  assert.equal(norm.embed.llmCandidates, 30, '越界候选数回落默认')
  assert.equal(norm.embed.localModel, 'BAAI/bge-small-zh-v1.5')
  assert.equal(AI_PARAM_KEYS.has('rrf_w_sem'), true, '语义权重应在 AI 可调白名单')
  console.log('✓ embed 纯函数：环境变量 / 校验 / 归一化')

  // ---- Python 侧：假向量 + 假打分器走通四档接线 ----
  const r = JSON.parse(py([fixture]))
  const { a, b, c } = r.ids
  assert.equal(r.w0_same, true, '权重 0 时切档位不得改变召回结果')
  assert.equal(r.reembed.skipped, false)
  assert.equal(r.reembed.embedded, 4, 'reembed 应向量化全部 4 个 active 节点（根 + 3 条）')
  assert.equal(r.reembed.dim, 4)
  assert.equal(r.reembed.pending, 0)
  assert.ok(r.sem_scores[a] > r.base_scores[a], '有语义命中的节点 a 应加分')
  assert.ok(r.sem_scores[c] > r.base_scores[c], '有语义命中的节点 c 应加分')
  assert.equal(r.sem_scores[b], r.base_scores[b], '无语义命中的节点 b 分数不变')
  assert.equal(r.vector_cleared_on_refresh, true, '内容变更后向量应失效')
  assert.equal(r.reembed_after_change.embedded, 1, '失效后只重嵌 1 条')
  assert.equal(r.weak_calls, 1, 'weak：词面命中不足时应调用一次打分')
  assert.equal(r.weak_full_calls, 0, 'weak：词面命中已满时不应调用')
  assert.equal(r.always_calls, 1, 'always：每轮都应调用')
  assert.equal(r.score_off_calls, 0, '打分开关关闭时不应调用')
  assert.equal(r.status.vectored, 4)
  assert.equal(r.status.produces_vectors, false, 'dsh 档（宿主无 embedding）不产生向量')
  assert.equal(r.rollback.new_value, '0', '回滚应回到出厂默认 0')
  console.log('✓ embed 接线：权重 0 零变化 / 向量通道加分 / 失效重嵌 / 打分触发策略')

  // ---- CLI：stub 档自检与状态 ----
  const dbPath = path.join(here, '_test_embed.db')
  if (fs.existsSync(dbPath)) fs.unlinkSync(dbPath)
  const cfg = { pythonPath: python, cwd: root, dbPath }
  try {
    const t = await runCli(cfg, ['embed', 'test'], { python, cwd: root })
    assert.equal(t.ok, true)
    assert.equal(t.data.ok, false)
    assert.equal(t.data.backend, 'stub')
    const s = await runCli(cfg, ['embed', 'status'], { python, cwd: root })
    assert.equal(s.ok, true)
    assert.equal(s.data.backend, 'stub')
    assert.equal(s.data.active, 0)
    const p = await runCli(cfg, ['params', 'show'], { python, cwd: root })
    assert.ok(Array.isArray(p.data) && p.data.some((x) => x.key === 'rrf_w_sem' && x.default === '0'))
    // dsh 档占位：无宿主 embedding、未开打分 → test 明确报告占位原因
    const d = await runCli(cfg, ['embed', 'test'], { python, cwd: root, env: { MEMAGENT_EMBED_BACKEND: 'dsh' } })
    assert.equal(d.data.ok, false)
    assert.match(d.data.error, /占位/)
    const re = await runCli(cfg, ['reembed'], { python, cwd: root, env: { MEMAGENT_EMBED_BACKEND: 'dsh' } })
    assert.equal(re.data.skipped, true, 'dsh 占位档 reembed 应直接 skipped')
  } finally {
    if (fs.existsSync(dbPath)) fs.unlinkSync(dbPath)
  }
  console.log('✓ embed CLI：stub 自检 / status / rrf_w_sem 注册 / dsh 占位语义')
  console.log('embed.test.mjs 全部通过')
}

main().catch((e) => { console.error(e); process.exit(1) })
