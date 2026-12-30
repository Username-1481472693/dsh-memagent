/**
 * 0.1.4 语义检索测试：四档接线 / rrf_w_sem 权重 / 向量失效 / 模型打分触发策略 / 设置校验。
 * 运行：node test/embed.test.mjs（在仓库根目录）
 */
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { spawnSync } from 'node:child_process'
import http from 'node:http'
import { fileURLToPath } from 'node:url'
import { runCli } from '../runner.js'
import {
  embedEnvOf, validateEmbedSettings, normalizeRuntimeSettings, AI_PARAM_KEYS,
  scanLocalServers, looksLikeEmbeddingModel,
} from '../index.js'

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

  // ---- 0.1.4b：一键配置本地模型（install_local）----
  assert.equal(r.install_present.ok, true, '依赖已存在时应直接成功')
  assert.equal(r.install_present.steps.length, 1)
  assert.equal(r.install_fail.ok, false, 'pip 两次都失败时应 ok=false')
  assert.equal(r.install_fail_calls, 2, '默认源失败后应换镜像重试一次')
  assert.ok(r.install_fail.steps.some((s) => !s.ok), '失败步骤应回传')
  assert.ok(r.install_fail.error.length > 0, '失败原因应回传')
  assert.equal(r.install_ok.ok, true, 'pip 成功后复查可导入应 ok=true')
  console.log('✓ 一键配置本地模型：已在 / pip 失败换镜像重试 / 成功复查')

  // ---- 0.1.4b：本地已部署模型服务扫描 ----
  for (const [id, want] of [
    ['nomic-embed-text:latest', true], ['bge-m3', true], ['mxbai-embed-large', true],
    ['qwen3-embedding:0.6b', true], ['all-minilm', true], ['multilingual-e5-large', true],
    ['text-embedding-3-small', true], ['snowflake-arctic-embed2', true],
    ['llama3.2:3b', false], ['deepseek-r1:7b', false], ['qwen2.5:14b', false], ['llama3.1:8b', false],
  ]) {
    assert.equal(looksLikeEmbeddingModel(id), want, `looksLikeEmbeddingModel(${id}) 应为 ${want}`)
  }
  const ollamaSrv = http.createServer((req, res) => {
    if (req.url === '/api/tags') {
      res.writeHead(200, { 'content-type': 'application/json' })
      res.end(JSON.stringify({ models: [{ name: 'nomic-embed-text:latest' }, { name: 'qwen2.5:3b' }, { name: 'mxbai-embed-large' }] }))
    } else { res.writeHead(404); res.end('{}') }
  })
  const oaiSrv = http.createServer((req, res) => {
    if (req.url === '/v1/models') {
      res.writeHead(200, { 'content-type': 'application/json' })
      res.end(JSON.stringify({ object: 'list', data: [{ id: 'bge-m3' }, { id: 'llama3.1:8b' }] }))
    } else { res.writeHead(404); res.end('{}') }
  })
  await new Promise((resolve) => ollamaSrv.listen(0, '127.0.0.1', resolve))
  await new Promise((resolve) => oaiSrv.listen(0, '127.0.0.1', resolve))
  try {
    const p1 = ollamaSrv.address().port
    const p2 = oaiSrv.address().port
    const found = await scanLocalServers({
      probes: [
        { kind: 'ollama', modelsPath: '/api/tags', openaiBase: `http://127.0.0.1:${p1}/v1` },
        { kind: 'lm-studio', modelsPath: '/v1/models', openaiBase: `http://127.0.0.1:${p2}/v1` },
        { kind: 'closed', modelsPath: '/v1/models', openaiBase: 'http://127.0.0.1:1/v1' },
      ],
    })
    assert.equal(found.length, 2, '两个可达服务应被发现，关闭端口应被忽略')
    const o = found.find((s) => s.kind === 'ollama')
    assert.ok(o, '应发现模拟 Ollama')
    assert.equal(o.url, `http://127.0.0.1:${p1}/v1`, '应给 OpenAI 兼容 base URL')
    assert.ok(o.models.find((m) => m.id === 'nomic-embed-text:latest' && m.embeddingLike === true), 'nomic-embed-text 应标为 embedding')
    assert.ok(o.models.find((m) => m.id === 'qwen2.5:3b' && m.embeddingLike === false), '对话模型不应标为 embedding')
    const b = found.find((s) => s.kind === 'lm-studio')
    assert.ok(b && b.models.find((m) => m.id === 'bge-m3' && m.embeddingLike === true)
      && b.models.find((m) => m.id === 'llama3.1:8b' && m.embeddingLike === false), 'OpenAI 兼容 /v1/models 应被解析')
    // extraUrls：用户当前填的地址也会被探测
    const extra = await scanLocalServers({
      probes: [], extraUrls: [`http://127.0.0.1:${p2}/v1`],
    })
    assert.equal(extra.length, 1)
    assert.equal(extra[0].kind, 'custom')
    assert.equal(extra[0].url, `http://127.0.0.1:${p2}/v1`)
  } finally {
    ollamaSrv.close(); oaiSrv.close()
  }
  console.log('✓ 本地模型扫描：Ollama /api/tags、OpenAI /v1/models、extraUrls、embedding 启发式')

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
    // 一键配置的 CLI 形态：已安装的模块（stdlib json）直接成功，不走网络
    const inst = await runCli(cfg, ['embed', 'install', '--dep', 'json'], { python, cwd: root })
    assert.equal(inst.ok, true)
    assert.equal(inst.data.ok, true)
    assert.equal(inst.data.steps[0].ok, true)
  } finally {
    if (fs.existsSync(dbPath)) fs.unlinkSync(dbPath)
  }
  console.log('✓ embed CLI：stub 自检 / status / rrf_w_sem 注册 / dsh 占位语义')

  // ---- 客户端静态检查：语义权重行必须带真正的 AI 可自行调整开关（不是写死的徽标）----
  const clientSrc = fs.readFileSync(path.join(root, 'client.js'), 'utf8')
  assert.ok(clientSrc.includes('r.aiAdjust.rrf_w_sem = v'),
    '语义权重行应有绑定 aiAdjust.rrf_w_sem 的 AiToggle 开关')
  assert.ok(!clientSrc.includes("badges: [{ text: `${t('默认')} 0` }, { text: `${t('范围')} 0~1` }, { text: t('AI可自行调整') }]"),
    '语义权重行不应再用写死的「AI可自行调整」徽标')
  console.log('✓ 客户端：语义权重行带 AI 可自行调整开关')
  console.log('embed.test.mjs 全部通过')
}

main().catch((e) => { console.error(e); process.exit(1) })
