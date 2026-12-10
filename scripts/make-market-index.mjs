/**
 * 生成 market-index.json（插件市场 format 1 索引）。
 *
 * 为什么不手写：`source.commit` 必须是**真实存在**的 40 位 SHA，
 * 手写一次就再也不对（改了代码忘了改索引，市场安装会因为
 * `git clone` 找不到该对象而失败）。这里直接读 `git rev-parse HEAD`，
 * 保证索引与代码永远同源。
 *
 * 用法（在仓库根目录）：
 *   node scripts/make-market-index.mjs
 *   node scripts/make-market-index.mjs --commit <sha>   # 指定已推送的 commit
 *
 * 注意：GitHub 上的 commit 必须**已经推送**。本地 HEAD 但没 push 的
 * commit，市场端 clone 一样取不到——发布前先 `git push`，再跑本脚本。
 */
import { execFileSync } from 'node:child_process'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const root = path.resolve(fileURLToPath(new URL('.', import.meta.url)), '..')
const manifest = JSON.parse(fs.readFileSync(path.join(root, 'package.json'), 'utf8'))

function git(args) {
  return execFileSync('git', args, { cwd: root, encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'] }).trim()
}

const argCommit = (() => {
  const at = process.argv.indexOf('--commit')
  return at >= 0 ? process.argv[at + 1] : ''
})()

let commit = argCommit
if (commit === '') {
  try {
    commit = git(['rev-parse', 'HEAD'])
  } catch {
    console.error('当前目录不是 git 仓库，拿不到 commit。')
    console.error('请在仓库根目录运行，或显式指定：node scripts/make-market-index.mjs --commit <40位SHA>')
    process.exit(1)
  }
}
if (!/^[0-9a-f]{40}$/u.test(commit)) {
  console.error(`commit 不合法：${JSON.stringify(commit)}（需要 40 位小写十六进制）`)
  process.exit(1)
}

// 已推送校验：本地没有远端或没推送时给出警告，而不是静默生成坏索引
try {
  if (!argCommit) {
    const branches = git(['branch', '-r', '--contains', commit]).split('\n').filter(Boolean)
    if (branches.length === 0) {
      console.warn(`⚠ ${commit.slice(0, 12)} 不在任何远端分支上——市场端 clone 取不到它。先 git push。`)
    }
  }
} catch {
  console.warn('⚠ 无法读取远端分支（没有 remote？），跳过已推送校验。')
}

const repoUrl = (manifest.repository?.url || '')
  .replace(/^git\+/u, '')
  .replace(/\.git$/u, '')
if (repoUrl === '') {
  console.error('package.json 缺少 repository.url')
  process.exit(1)
}

const publishTimestamp = Math.floor(Date.now() / 1000)

const index = {
  format: 1,
  title: { en: 'dafeiyu plugins', zh: '大肥鱼插件' },
  description: {
    en: 'Growing long-term memory for DeepSeek Harness.',
    zh: 'DeepSeek Harness 的成长型长期记忆。',
  },
  metadata: {
    categories: { memory: { title: { en: 'Memory', zh: '记忆' } } },
  },
  plugins: [
    {
      name: manifest.name,
      title: { en: 'dafeiyu memory', zh: '大肥鱼记忆' },
      description: {
        en: 'Every turn recalls memories, mood, goals and reflections into context, writes each reply back, consolidates at night, and can speak up on its own. Python + SQLite only.',
        zh: '每轮召回记忆、情绪、目标与内省并注入上下文，每轮回写，夜间整理成记忆树，必要时主动开口。仅需 Python + SQLite。',
      },
      icon: './icon.svg',
      repository: { url: repoUrl },
      metadata: { category: 'memory', keywords: ['memory', 'long-term-memory', 'sqlite'] },
      versions: [
        {
          version: manifest.version,
          publishTimestamp,
          source: { type: 'git', url: `${repoUrl}.git`, commit },
          engines: { dsh: manifest.engines?.dsh ?? '>=0.2.0' },
        },
      ],
    },
  ],
}

const out = path.join(root, 'market-index.json')
fs.writeFileSync(out, `${JSON.stringify(index, null, 2)}\n`, 'utf8')
console.log(`已写入 ${path.relative(root, out)}`)
console.log(`  name    ${manifest.name}@${manifest.version}`)
console.log(`  commit  ${commit}`)
console.log(`  repo    ${repoUrl}`)
