/**
 * 配置归一化测试：重点验证 pollIntervalMs → pulseEveryMs 的向后兼容兜底，
 * 以及各类非法值是否按文档所述静默回落默认值。
 *
 * 运行：node test/config.test.mjs
 */
import assert from 'node:assert/strict'
import { normalizeConfig } from '../index.js'

const MIN = 60000
const DEFAULT_PULSE = 30 * 60 * 1000

// 1) 旧字段单独出现：应被采纳，老配置不能静默失效
assert.equal(normalizeConfig({ pollIntervalMs: 5 * MIN }).pulseEveryMs, 5 * MIN,
  '只有 pollIntervalMs 时应采纳它')

// 2) 新字段单独出现：正常生效
assert.equal(normalizeConfig({ pulseEveryMs: 9 * MIN }).pulseEveryMs, 9 * MIN,
  '只有 pulseEveryMs 时应采纳它')

// 3) 两者都有：新字段优先（旧字段只是兜底，不是覆盖）
assert.equal(normalizeConfig({ pollIntervalMs: 7 * MIN, pulseEveryMs: 9 * MIN }).pulseEveryMs, 9 * MIN,
  '两者都有时应以 pulseEveryMs 为准')

// 4) 都没写：用默认值
assert.equal(normalizeConfig({}).pulseEveryMs, DEFAULT_PULSE, '都没写时应为默认 30 分钟')

// 5) 旧字段非法时回落默认，而不是留下 NaN
assert.equal(normalizeConfig({ pollIntervalMs: 'abc' }).pulseEveryMs, DEFAULT_PULSE,
  '旧字段非法时应回落默认')
assert.equal(normalizeConfig({ pollIntervalMs: 1000 }).pulseEveryMs, DEFAULT_PULSE,
  '旧字段小于 1 分钟时应回落默认')

// 6) 新字段非法而旧字段合法：应采纳旧字段（兜底的真正意义）
assert.equal(normalizeConfig({ pulseEveryMs: 'nope', pollIntervalMs: 5 * MIN }).pulseEveryMs, 5 * MIN,
  'pulseEveryMs 非法时应回落到合法的 pollIntervalMs')

// 7) 其余数值项的最小值约束
assert.equal(normalizeConfig({ timeoutMs: 100 }).timeoutMs, 30000, 'timeoutMs 低于 5 秒应回落')
assert.equal(normalizeConfig({ bridgeMaxTokens: 10 }).bridgeMaxTokens, 8192, 'bridgeMaxTokens 过小应回落')
assert.equal(normalizeConfig({ archiveKeep: 0 }).archiveKeep, 40, 'archiveKeep 小于 1 应回落')
assert.equal(normalizeConfig({ archiveKeep: 5 }).archiveKeep, 40, 'archiveKeep 小于 10 应回落（0.1.2 下限 10）')
assert.equal(normalizeConfig({ archiveKeep: 10 }).archiveKeep, 10, 'archiveKeep=10 应采纳')
assert.equal(normalizeConfig({ archiveKeep: 120 }).archiveKeep, 120, 'archiveKeep=120 应采纳')

// 8) 类型兜底：非字符串/非布尔的字段应回落默认
const c = normalizeConfig({ pythonPath: 123, turnEnabled: 'yes', dbPath: null })
assert.equal(c.pythonPath, 'python', 'pythonPath 非字符串应回落')
assert.equal(c.turnEnabled, true, 'turnEnabled 非布尔应回落默认 true')
assert.equal(c.dbPath, '', 'dbPath 为 null 应回落空串')

// 9) raw 非对象时整体回落默认（不能抛）
assert.equal(normalizeConfig(null).pulseEveryMs, DEFAULT_PULSE, 'null 配置应可用')
assert.equal(normalizeConfig(undefined).pulseEveryMs, DEFAULT_PULSE, 'undefined 配置应可用')
assert.equal(normalizeConfig('junk').pulseEveryMs, DEFAULT_PULSE, '字符串配置应可用')

// 10) 未声明的字段应原样透传（不丢用户自定义键，便于未来扩展）
assert.equal(normalizeConfig({ someFutureKey: 'x' }).someFutureKey, 'x', '未知字段应透传')

console.log('配置归一化测试全部通过 ✓')
