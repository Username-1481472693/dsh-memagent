/**
 * dsh-memagent 插件页可视化配置 UI（0.1.2）
 *
 * 挂两个槽位：
 *  - sidebar.panellist（id = dsh-memagent）→ 左侧栏「大肥鱼记忆」入口
 *  - main（key = dsh-memagent）→ 主区配置页
 * 插件详情页不再挂配置卡，只展示 meta.detail 特性图与组件列表。
 * 配置读写走自建 bridge（页面同源路径 api/dsh-memagent-settings），
 * 不依赖 dsh-web-ui、不 require 任何 @deepseek-ai/dsh-client-ui-* 包。
 */
window.__ModuleLoader__.load({
  id: 'dsh-memagent',
  factory(require) {
    const React = require('react')
    const { useState, useEffect, useRef, useMemo, useCallback } = React
    const h = React.createElement

    const BRIDGE = 'api/dsh-memagent-settings'
    const bridgeUrl = (ep) => {
      try { return new URL(`${BRIDGE}/${ep}`, document.baseURI).toString() }
      catch { return `/${BRIDGE}/${ep}` }
    }
    const post = async (ep, body) => {
      try {
        const r = await fetch(bridgeUrl(ep), {
          method: 'POST',
          headers: { 'content-type': 'application/json' },
          body: JSON.stringify(body || {}),
        })
        const data = await r.json()
        // 桥的鉴权/守卫错误是 {error}，业务错误是 {ok:false,code,message}；
        // 统一成 {ok:false,code,message}，调用方不用猜形状。
        if (data && data.ok === undefined && data.error) {
          return { ok: false, code: 'bridge-' + r.status, message: String(data.error) }
        }
        return data
      } catch (error) {
        return { ok: false, code: 'network', message: String(error) }
      }
    }

    // ---- 极简 i18n（按浏览器语言；中文优先：zh 直接用中文键名，en 查字典）----
    const EN = {
      状态概览: 'Status', 只读由插件实时汇报: 'Read-only, reported live by the plugin',
      常用开关: 'Common switches', 整理节奏: 'Consolidation', 存储与备份: 'Storage & backup',
      主动开口: 'Proactive speech', 记忆检索调优: 'Memory recall tuning',
      记忆机制参数: 'Memory mechanics', 模型端点: 'Model endpoint', 运行环境: 'Runtime',
      全部引擎参数: 'All engine parameters', 帮助说明: 'Help',
      语义检索: 'Semantic recall', 语义来源: 'Semantic source', 可选: 'optional',
      'DSH 模型服务': 'DSH model service', 'OpenAI 兼容端点': 'OpenAI-compatible endpoint',
      本地模型: 'Local model', 语义权重: 'Semantic weight', 测试连接: 'Test',
      重建向量: 'Rebuild vectors', 用当前模型给候选记忆打分: 'Score candidates with the current model',
      打分时机: 'When to score', 候选条数: 'Candidates', 词面不足时: 'When lexical hits are few',
      每轮: 'Every turn', 测试打分: 'Test scoring', 端点地址: 'Endpoint URL', 接口密钥: 'API key',
      'embedding 模型': 'embedding model', 本地模型名: 'local model name', 依赖状态: 'Dependencies',
      一键配置本地模型: 'One-click local setup', 扫描本机: 'Scan this machine',
      扫描本机已部署的模型服务: 'Scan for locally deployed model servers', 用这个: 'Use this',
      疑似对话模型: 'chat model?', 已填入: 'filled in', 没有发现本机服务: 'No local server found',
      没发现疑似: 'No embedding-like model found', 正在扫描: 'Scanning…', 正在安装: 'Installing…',
      本地模型已就绪: 'local model ready', 安装失败: 'install failed',
      '常驻 worker': 'Persistent worker',
      '点底部「保存」生效': 'press Save at the bottom to apply', 扫描失败: 'scan failed',
      档位: 'backend', 已向量化: 'vectored', 维: 'dims', 上次重建: 'last rebuild',
      不产生向量: 'no vectors', 测试通过: 'test passed', 测试失败: 'test failed',
      引擎状态: 'engine', 最近错误: 'last error', 空: 'empty',
      保存: 'Save', 放弃修改: 'Discard', 有未保存的修改: 'Unsaved changes',
      立即导出同步: 'Export / sync now', 添加任务: 'Add task', 添加副本位置: 'Add copy location',
      删除: 'Delete', 启用: 'Enabled', 已锁定: 'Locked', 解锁: 'Unlock',
      锁定: 'Lock', AI可自行调整: 'AI may self-adjust', AI不可调: 'Not AI-adjustable', 任务: 'Task',
      插件状态: 'Plugin', 模型环回桥: 'Model bridge', 记忆库: 'Database',
      结构节点今日对话: 'Schema / nodes / turns', 备份: 'Backups', 上次整理: 'Last consolidation',
      触发词来源: 'Trigger words from', 从未整理: 'never', 运行中: 'running', 未在跑: 'not running',
      已找到: 'found', 未找到: 'not found', 分钟: 'min', 份: 'copies', 项: 'items', 天: 'days',
      默认: 'default', 范围: 'range', 当前值: 'current', 默认值: 'default value',
      搜索参数名说明: 'Search params…', 已保存: 'Saved', 保存失败: 'Save failed',
      正在加载: 'Loading…', 加载失败: 'Failed to load', 重试: 'Retry',
      关闭: 'off', 开启: 'on',
      已保存插件重载中: 'Saved. The plugin is reloading…',
      当前生效值: 'effective now', 保存值: 'saved value',
      说明: 'Note', 刷新: 'Refresh',
    }
    const zh = () => (navigator.language || 'en').toLowerCase().startsWith('zh')
    const t = (k) => (zh() ? k : (EN[k] ?? k))
    /** 触发词输入：按逗号/顿号/分号/空格切分（中文逗号也算）。 */
    const splitKeywordInput = (text) => String(text ?? '').split(/[,，、;；\s]+/u)
      .map((w) => w.trim()).filter((w) => w !== '')

    // ---- 通用控件（只用 --dsw-alias-* token，不 import 宿主组件）----
    function Switch({ checked, onChange, disabled, title }) {
      return h('label', {
        className: 'dm-switch', title: title || '', style: disabled ? { opacity: .45, cursor: 'not-allowed' } : null,
      },
        h('input', { type: 'checkbox', checked: !!checked, disabled: !!disabled, onChange: (e) => onChange && onChange(e.target.checked) }),
        h('span', { className: 'dm-slider' }))
    }

    function LockBtn({ locked, onClick, title }) {
      return h('button', {
        className: `dm-lock${locked ? ' locked' : ''}`, type: 'button',
        title: title || (locked ? t('已锁定') : t('锁定')),
        onClick: () => onClick && onClick(!locked),
      }, locked ? '🔒' : '🔓')
    }

    function Badge({ kind, children }) {
      return h('span', { className: `dm-badge ${kind || ''}` }, children)
    }

    function Section({ title, sub, collapsed: initiallyCollapsed, children }) {
      const [collapsed, setCollapsed] = useState(!!initiallyCollapsed)
      return h('div', { className: 'dm-card' },
        h('div', { className: 'dm-card-head', onClick: () => setCollapsed(!collapsed) },
          h('span', { className: 'dm-title' }, title),
          sub ? h('span', { className: 'dm-sub' }, sub) : null,
          h('span', { className: 'dm-chev' }, collapsed ? '▸' : '▾')),
        collapsed ? null : h('div', { className: 'dm-card-body' }, children))
    }

    function Item({ name, keyName, badges, hint, children, warn }) {
      return h('div', { className: 'dm-item' },
        h('div', { className: 'dm-row1' },
          h('span', { className: 'dm-name' }, name),
          keyName ? h('span', { className: 'dm-key' }, keyName) : null,
          (badges || []).map((b, i) => h(Badge, { kind: b.kind, key: i }, b.text)),
          h('span', { className: 'dm-dot', style: { display: 'none' } })),
        hint ? h('div', { className: `dm-hint${warn ? ' warn' : ''}` }, hint) : null,
        h('div', { className: 'dm-controls' }, children))
    }

    function AiToggle({ checked, onChange, defaultOn }) {
      return h('span', { className: 'dm-ai' },
        h('span', { className: 'dm-ai-badge' }, defaultOn ? `${t('AI可自行调整')}（默认开）` : t('AI可自行调整')),
        h(Switch, { checked, onChange, title: t('AI可自行调整') }))
    }

    function SubRow({ label, locked, onLock, children }) {
      return h('div', { className: `dm-subrow${locked ? ' locked' : ''}` },
        h('span', { className: 'dm-sub-name' }, label),
        children,
        onLock ? h(LockBtn, { locked, onClick: onLock }) : null)
    }

    function Toast({ msg, kind }) {
      if (!msg) return null
      return h('div', { className: `dm-toast ${kind || 'ok'}` }, msg)
    }

    /** 0.1.4：分段选择器（档位这类互斥单选用它，比下拉更直观）。 */
    function Seg({ options, value, onChange, disabled }) {
      return h('div', { className: 'dm-seg' }, options.map((o) => h('button', {
        key: o.value, type: 'button', className: `dm-seg-btn${value === o.value ? ' on' : ''}`,
        disabled: !!disabled, onClick: () => onChange && onChange(o.value),
      }, o.label)))
    }

    /**
     * 0.1.4：语义检索卡（常用开关上方）。四档位 + 按档位显示的字段 + 共用「语义权重」。
     * 文案要求（作者拍板）：DSH 档要讲清「为什么默认是占位」，模型打分要讲清「有什么用」。
     * 档位/端点/模型存 settings.json（保存即生效）；语义权重是引擎参数（留痕可回滚、AI 可调）。
     */
    function EmbedCard({ data, draft, setRt, setParam, paramVal, busy, embedTest, localInstall, scanResult, t, onTest, onReembed, onInstallLocal, onScan, onUseModel }) {
      const embed = draft.runtime.embed || { backend: 'stub', llmCandidates: 30, llmTrigger: 'weak' }
      const setEmbed = (fn) => setRt((r) => { fn(r.embed) })
      const engine = data.embedStatus?.engine || null
      const hostEmbeddings = data.embedStatus?.hostEmbeddings === true
      const deps = engine?.deps || {}
      const engineLine = engine ? [
        `${t('档位')} ${engine.backend}`,
        engine.produces_vectors ? `${t('已向量化')} ${engine.vectored}/${engine.active}${engine.dim ? ` · ${engine.dim} ${t('维')}` : ''}` : t('不产生向量'),
        engine.last_reembed ? `${t('上次重建')} ${String(engine.last_reembed).replace('T', ' ').slice(0, 16)}` : '',
      ].filter(Boolean).join(' · ') : ''
      const testBadge = embedTest ? h(Badge, { kind: embedTest.ok ? 'ok' : 'off' },
        embedTest.ok
          ? `✓ ${t('测试通过')}${embedTest.dim ? ` · ${embedTest.dim} ${t('维')}` : ''} · ${embedTest.ms}ms`
          : `✗ ${embedTest.error || t('测试失败')}`) : null
      // Item.badges 只接受 {kind, text} 纯对象（由 Item 自己渲染成 Badge），不能传元素
      const depBadge = (ok, label) => ({ kind: ok ? 'ok' : 'off', text: `${label} ${ok ? '✓' : '✗'}` })
      const semValue = paramVal('rrf_w_sem') || '0'
      // 语义权重的「AI 可自行调整」开关状态（与 ParamRow 同口径：显式值优先，未设置时取默认）
      const semAiChecked = draft.runtime.aiAdjust.rrf_w_sem === true
        || (draft.runtime.aiAdjust.rrf_w_sem === undefined && aiDefaultOn('rrf_w_sem', data))
      return h(Section, { title: t('语义检索'), sub: '让「换了说法的记忆」也能被想起 · 关闭时与现在完全一致' },
        h(Item, {
          name: t('语义来源'), keyName: 'embed.backend', badges: [{ text: `${t('默认')} ${t('关闭')}` }],
          hint: '决定第 3 路召回信号从哪来。词面（BM25）与价值两路始终保留，这里只是再加一路「语义」信号；它用不用、占多重，由下面的「语义权重」决定，权重为 0 时选任何档位都不改变召回结果。',
        },
          h(Seg, {
            options: [
              { value: 'stub', label: t('关闭') },
              { value: 'dsh', label: t('DSH 模型服务') },
              { value: 'openai', label: t('OpenAI 兼容端点') },
              { value: 'local', label: t('本地模型') },
            ],
            value: embed.backend, disabled: busy,
            onChange: (v) => setEmbed((e) => { e.backend = v }),
          })),
        // ---- 关闭 ----
        embed.backend === 'stub'
          ? h('div', { className: 'dm-hint' }, '仅词面检索（BM25 + 价值分），与当前版本行为完全一致。')
          : null,
        // ---- DSH 模型服务 ----
        embed.backend === 'dsh'
          ? h('div', null,
            h('div', { className: 'dm-hint warn' },
              h('b', null, '为什么这一档默认是「占位」：'),
              'DSH 自己的模型服务（dsh-llm）目前只有对话接口、没有 embedding 接口（已核对安装源码），所以这一档今天拿不到真实向量。插件保留了运行时探测——宿主将来一旦提供 embedding，这档会自动切换为真实向量，不需要改插件。',
              h('br'),
              hostEmbeddings
                ? h(Badge, { kind: 'ok' }, '宿主已提供 embedding：已自动启用真实向量')
                : h(Badge, { kind: 'off' }, '宿主 embedding 接口：未提供')),
            h(Item, {
              name: t('用当前模型给候选记忆打分'), keyName: 'llmScoring',
              badges: [{ text: t('可选'), kind: 'brand' }],
              hint: '不打分时这档只是占位。开启后：把词面/价值两路挑出的候选记忆编号列给 DSH 当前对话模型，让它给每条打 0~1 的「与这句话有没有关系」分，作为第 3 路信号参与排序。它解决的是词面检索的盲点——例如「睡不着」与「失眠」字面不沾边，但模型知道相关。代价：触发时每轮多一次模型调用。',
            },
              h(Switch, { checked: embed.llmScoring === true, onChange: (v) => setEmbed((e) => { e.llmScoring = v }) })),
            h(Item, {
              name: t('打分时机'), keyName: 'llmTrigger',
              hint: '「词面不足时」= 只有词面命中数少于每轮上限时才调用模型，多数轮次零额外开销；「每轮」= 每轮都打分，召回更稳但更慢、更费。',
            },
              h(Seg, {
                options: [{ value: 'weak', label: t('词面不足时') }, { value: 'always', label: t('每轮') }],
                value: embed.llmTrigger, disabled: busy,
                onChange: (v) => setEmbed((e) => { e.llmTrigger = v }),
              })),
            h(Item, {
              name: t('候选条数'), keyName: 'llmCandidates', badges: [{ text: `${t('范围')} 10~100` }],
              hint: '最多拿多少条候选记忆给模型打分。条数越多越全面，也越慢。',
            },
              h('input', {
                className: 'dm-input', type: 'number', min: 10, max: 100, value: embed.llmCandidates,
                onChange: (e) => setEmbed((x) => { x.llmCandidates = Number(e.target.value) || 30 }),
              })),
            h('div', { className: 'dm-controls' },
              h('button', { className: 'dm-btn', type: 'button', disabled: busy, onClick: onTest }, `${embedBusyLabel(busy)}${t('测试打分')}`),
              testBadge),
            engineLine ? h('div', { className: 'dm-hint' }, `${t('引擎状态')}：${engineLine}`) : null,
            engine?.error ? h('div', { className: 'dm-hint warn' }, `${t('最近错误')}：${engine.error}`) : null)
          : null,
        // ---- OpenAI 兼容端点 ----
        embed.backend === 'openai'
          ? h('div', null,
            h(Item, {
              name: t('端点地址'), keyName: 'baseUrl', badges: [{ text: 'Ollama / LM Studio / 兼容服务' }],
              hint: '任何 OpenAI 兼容的 /embeddings 服务。本机 Ollama 填 http://127.0.0.1:11434/v1，LM Studio 填 http://127.0.0.1:1234/v1——CPU 可跑、不出网；也可以填远端服务。',
            },
              h('input', {
                className: 'dm-input dm-mono', type: 'text', placeholder: 'http://127.0.0.1:11434/v1',
                value: embed.baseUrl || '', onChange: (e) => setEmbed((x) => { x.baseUrl = e.target.value }),
              })),
            h(Item, {
              name: t('接口密钥'), keyName: 'apiKey', hint: '本机服务通常留空。',
            },
              h('input', {
                className: 'dm-input', type: 'password', placeholder: embed.apiKey === '****' ? '****（已设置）' : t('空'),
                value: embed.apiKey === '****' ? '' : (embed.apiKey || ''),
                onChange: (e) => setEmbed((x) => { x.apiKey = e.target.value }),
              })),
            h(Item, {
              name: t('embedding 模型'), keyName: 'model', badges: [{ text: '如 bge-m3 / nomic-embed-text' }],
              hint: '服务里的 embedding 模型名。换模型会让已有向量全部失效并在下次整理时重建。',
            },
              h('input', {
                className: 'dm-input dm-mono', type: 'text', placeholder: 'bge-m3',
                value: embed.model || '', onChange: (e) => setEmbed((x) => { x.model = e.target.value }),
              })),
            // ---- 0.1.4：一键扫描本机已部署的模型服务（Ollama / LM Studio / llama.cpp / vLLM …）----
            h(Item, {
              name: t('扫描本机已部署的模型服务'), keyName: 'scan',
              badges: [{ text: 'Ollama 11434 · LM Studio 1234 · llama.cpp 8080 · vLLM 8000', kind: 'brand' }],
              hint: '如果你在本机跑过 Ollama / LM Studio / llama.cpp / vLLM 等兼容服务，点扫描会自动发现它们并列出可用模型；点一个疑似 embedding 模型就会把这档的地址和模型名填好，再点底部「保存」即可连接。',
            },
              h('div', { className: 'dm-controls' },
                h('button', { className: 'dm-btn dm-primary', type: 'button', disabled: busy, onClick: onScan },
                  busy ? `… ${t('正在扫描')}` : `🔍 ${t('扫描本机')}`))),
            scanResult
              ? (scanResult.servers && scanResult.servers.length > 0
                ? h('div', { className: 'dm-scan' }, scanResult.servers.map((sv) => {
                  const emb = (sv.models || []).filter((m) => m.embeddingLike)
                  const other = (sv.models || []).filter((m) => !m.embeddingLike)
                  return h('div', { key: sv.url + sv.kind, className: 'dm-scan-row' },
                    h('div', { className: 'dm-scan-head' },
                      h(Badge, { kind: 'brand' }, sv.kind), h('span', { className: 'dm-mono dm-hint' }, sv.url)),
                    emb.length > 0
                      ? h('div', { className: 'dm-controls' }, emb.map((m) => h('button', {
                        key: m.id, type: 'button', className: 'dm-btn dm-primary',
                        title: `填入 ${sv.url} + ${m.id}`,
                        onClick: () => onUseModel(sv, m.id),
                      }, `${t('用这个')} · ${m.id}`)))
                      : h('div', { className: 'dm-hint warn' },
                        `${t('没发现疑似')} embedding 模型。若是 Ollama，先在命令行执行 ollama pull bge-m3（或 nomic-embed-text）再点扫描。`),
                    other.length > 0
                      ? h('div', { className: 'dm-hint' }, `${t('疑似对话模型')}：`, other.slice(0, 12).map((m) => h('button', {
                        key: m.id, type: 'button', className: 'dm-chip', title: `${t('用这个')} · ${m.id}`,
                        onClick: () => onUseModel(sv, m.id),
                      }, m.id)))
                      : null)
                }))
                : h('div', { className: 'dm-hint warn' },
                  `${t('没有发现本机服务')}：请确认 Ollama / LM Studio 等已启动；或手动填写上面的地址。常见端口：Ollama 11434、LM Studio 1234、llama.cpp 8080、vLLM 8000。`))
              : null,
            h('div', { className: 'dm-controls' },
              h('button', { className: 'dm-btn', type: 'button', disabled: busy, onClick: onTest }, `${embedBusyLabel(busy)}${t('测试连接')}`),
              h('button', { className: 'dm-btn', type: 'button', disabled: busy, onClick: onReembed }, `${embedBusyLabel(busy)}${t('重建向量')}`),
              testBadge),
            engineLine ? h('div', { className: 'dm-hint' }, `${t('引擎状态')}：${engineLine}`) : null,
            engine?.error ? h('div', { className: 'dm-hint warn' }, `${t('最近错误')}：${engine.error}`) : null)
          : null,
        // ---- 本地模型 ----
        embed.backend === 'local'
          ? h('div', null,
            h(Item, {
              name: t('本地模型名'), keyName: 'localModel', badges: [depBadge(!!deps.fastembed, 'fastembed'), depBadge(!!deps.numpy, 'numpy'), depBadge(!!deps.onnxruntime, 'onnxruntime')],
              hint: '进程内 ONNX 模型（CPU 可跑、装好后不出网）。点「一键配置本地模型」会自动 pip install fastembed、首次自检时下载模型文件、并把档位切到本档。若本机 pip 无法联网会失败并逐步显示原因——那就改用「OpenAI 兼容端点」档的「扫描本机」连接 Ollama 等本地服务。',
            },
              h('input', {
                className: 'dm-input dm-mono', type: 'text',
                value: embed.localModel || 'BAAI/bge-small-zh-v1.5',
                onChange: (e) => setEmbed((x) => { x.localModel = e.target.value }),
              })),
            h('div', { className: 'dm-controls' },
              h('button', { className: 'dm-btn dm-primary', type: 'button', disabled: busy, onClick: onInstallLocal },
                busy ? `… ${t('正在安装')}` : `⚡ ${t('一键配置本地模型')}`),
              h('button', { className: 'dm-btn', type: 'button', disabled: busy, onClick: onTest }, `${embedBusyLabel(busy)}${t('测试连接')}`),
              h('button', { className: 'dm-btn', type: 'button', disabled: busy, onClick: onReembed }, `${embedBusyLabel(busy)}${t('重建向量')}`),
              testBadge),
            localInstall
              ? h('div', { className: 'dm-install' },
                (localInstall.steps || []).map((s, i) => h('div', { key: i, className: 'dm-hint' },
                  `${s.ok ? '✓' : '✗'} ${s.name}：${String(s.detail || '').slice(0, 220)}`)),
                (localInstall.ok && localInstall.test && localInstall.test.ok)
                  ? h('div', { className: 'dm-hint' }, `✓ ${t('本地模型已就绪')}${localInstall.test && localInstall.test.ok ? `：${localInstall.test.model} · ${localInstall.test.dim} ${t('维')} · ${localInstall.test.ms}ms` : ''}`)
                  : h('div', { className: 'dm-hint warn' }, `✗ ${localInstall.error || (localInstall.test && localInstall.test.error) || (localInstall.ok ? '自检未通过' : t('安装失败'))}`))
              : null,
            engineLine ? h('div', { className: 'dm-hint' }, `${t('引擎状态')}：${engineLine}`) : null,
            engine?.error ? h('div', { className: 'dm-hint warn' }, `${t('最近错误')}：${engine.error}`) : null)
          : null,
        // ---- 共用：语义权重（引擎参数）----
        h(Item, {
          name: t('语义权重'), keyName: 'rrf_w_sem',
          badges: [{ text: `${t('默认')} 0` }, { text: `${t('范围')} 0~1` }],
          hint: '0 = 不使用语义信号（即使上面选了档位，召回也和现在一样）；0.3~0.5 = 词面为主、语义为辅；大于 0.7 = 更信语义。这是引擎参数：改动留痕、可回滚；打开右侧「AI 可自行调整」后 AI 才可通过 params_set 调整它（默认关）。',
        },
          h('input', {
            className: 'dm-range', type: 'range', min: 0, max: 1, step: 0.05, value: semValue,
            onChange: (e) => setParam('rrf_w_sem', e.target.value),
          }),
          h('span', { className: 'dm-mono' }, semValue),
          h(AiToggle, {
            checked: semAiChecked, defaultOn: aiDefaultOn('rrf_w_sem', data),
            onChange: (v) => setRt((r) => { r.aiAdjust.rrf_w_sem = v }),
          })))
    }

    /** 测试/重建按钮进行中时加个前缀，避免重复点击的误感。 */
    function embedBusyLabel(busy) {
      return busy ? '… ' : ''
    }

    // ---- 参数中文名 / 说明（按 param key）----
    const P = {
      temp_intent_days: ['临时意图有效期', '临时意图钩子默认有效天数（进阶）'],
      match_threshold: ['钩子匹配阈值', '调低 = 钩子更容易触发（也可能过度联想）；调高 = 更严格'],
      cluster_radius: ['情境锚召回半径', '情境锚触发时把关联记忆簇拉几跳进来，调大 = 更发散'],
      sleep_decay_factor: ['钩子衰减系数', '钩子长期不触发时的降权衰减系数（进阶）'],
      cooldown_minutes: ['钩子冷却时间', '钩子默认冷却分钟（进阶）'],
      drive_abandon_days: ['目标放弃天数', 'drive 长期未决的放弃天数（进阶）'],
      inject_char_budget: ['注入字符预算', '每轮注入记忆的字符预算，超出截断。调大 = 带更多记忆（也占上下文），调小 = 更聚焦'],
      intent_inject_count: ['每轮意图条数', '每轮注入「你之前想弄清楚的事」最多几条'],
      intent_daily_cap: ['每日意图上限', '好奇心引擎每天最多生成几条新意图'],
      intent_keep_days: ['意图保留天数', '已注入意图保留天数（超期 dropped）'],
      pulse_quiet_start: ['静默时段开始', '这段时间她不会主动开口（支持跨午夜）'],
      pulse_quiet_end: ['静默时段结束', '静默时段结束时间'],
      pulse_min_gap_minutes: ['开口最小间隔', '两次主动开口最小间隔。调大 = 更安静；0 = 不限制'],
      pulse_daily_cap: ['每日开口上限', '每日主动开口次数上限。0 = 完全关闭主动开口'],
      pulse_recent_turn_gate_minutes: ['刚聊过不打扰', '你刚聊过 N 分钟内她不开口。调大 = 更克制'],
      pulse_dedup_days: ['开场白去重天数', '相同开场白 N 天内不重复'],
      backup_keep_days: ['每日快照保留天数', '每日快照按天轮转（备份类设置不开放 AI 调整）'],
      goal_dormant_days: ['目标休眠天数', '低驱目标 N 天未更新转休眠（进阶）'],
      goal_dormant_drive: ['目标休眠阈值', '转休眠的 drive 上限（进阶）'],
      belief_daily_cap: ['信念候选上限', '每日信念候选上限（人工审核，进阶）'],
      recall_limit_max: ['每轮召回上限', '每轮召回总条数上限（含当日对话席位）'],
      recall_turn_slots: ['当日对话席位', '当日原始对话的固定席位（低/中/高/默认四档）。调大 = 刚聊过的话更多、记忆节点席位变少；0 = 关闭'],
      rrf_k: ['排序平滑常数', '调大 = 名次差距影响变小（排名更均衡）；调小 = 第一名更占优'],
      rrf_w_lex: ['词面权重', '词面通道在融合里的权重：更信「字面对得上」'],
      rrf_w_value: ['价值权重', '价值通道在融合里的权重：更信「记忆本身重要」'],
      bm25_k1: ['词频饱和速度', 'BM25 词频饱和速度（偏专业，默认即可）'],
      bm25_b: ['长度归一', 'BM25 文档长度归一（偏专业，默认即可）'],
      rrf_w_sem: ['语义权重', '第 3 路召回信号（语义）在融合里的权重；0 = 不使用'],
      recall_value_candidates: ['价值候选预筛条数', '价值通道只对预分（value_base）最高的 N 条候选算分，其余不参与；调大更全、调小更快'],
      log_keep_days: ['触发日志保留天数', '钩子触发日志超过 N 天会被每日保洁清理（每钩子仍保底最近若干条）'],
      log_keep_per_hook: ['每钩子保底日志条数', '每个钩子无论多旧，至少保留最近 N 条触发日志；0 = 只按天'],
      affect_keep_rows: ['情绪历史保留行数', 'affect_state 情绪状态历史只保留最近 N 行（引擎只读最新一条）'],
      turns_keep_days: ['原始对话保留天数', '已消费的原始对话超过 N 天删除；0 = 永不删除（未消费的永远不删）'],
      modulate_map: ['输出调制映射', '情绪→语气/输出参数的阈值映射（人格类，AI 不可调）'],
      seed: ['人格种子', 'values/interests/voice 人格底座（人格类，AI 不可调）'],
    }
    const pLabel = (key) => (P[key] ? P[key][0] : key)
    const pHint = (key) => (P[key] ? P[key][1] : '')

    // ---- 分区 → 参数键分组 ----
    const GROUPS = {
      proactive: ['pulse_quiet_start', 'pulse_quiet_end', 'pulse_min_gap_minutes',
        'pulse_daily_cap', 'pulse_recent_turn_gate_minutes', 'pulse_dedup_days'],
      recall: ['inject_char_budget', 'intent_inject_count', 'intent_daily_cap',
        'cluster_radius', 'match_threshold', 'recall_limit_max', 'recall_turn_slots',
        'rrf_k', 'rrf_w_lex', 'rrf_w_value', 'bm25_k1', 'bm25_b', 'recall_value_candidates'],
      mechanics: ['temp_intent_days', 'sleep_decay_factor', 'cooldown_minutes',
        'drive_abandon_days', 'goal_dormant_days', 'goal_dormant_drive',
        'belief_daily_cap', 'intent_keep_days', 'log_keep_days', 'log_keep_per_hook',
        'affect_keep_rows'],
      storage: ['backup_keep_days', 'turns_keep_days'],
    }
    const RANGES = {
      temp_intent_days: [1, 365, 1], match_threshold: [0, 1, 0.05], cluster_radius: [0, 10, 1],
      sleep_decay_factor: [0, 1, 0.05], cooldown_minutes: [0, 10080, 1],
      drive_abandon_days: [1, 3650, 1], inject_char_budget: [100, 10000, 100],
      intent_inject_count: [1, 5, 1], intent_daily_cap: [0, 10, 1],
      intent_keep_days: [1, 90, 1], pulse_min_gap_minutes: [0, 10080, 10],
      pulse_daily_cap: [0, 10, 1], pulse_recent_turn_gate_minutes: [0, 10080, 10],
      pulse_dedup_days: [0, 90, 1], backup_keep_days: [1, 365, 1],
      goal_dormant_days: [1, 365, 1], goal_dormant_drive: [0, 1, 0.05],
      belief_daily_cap: [0, 5, 1], recall_limit_max: [1, 20, 1],
      rrf_k: [1, 1000, 1], rrf_w_lex: [0, 1, 0.1], rrf_w_value: [0, 1, 0.1],
      bm25_k1: [0, 5, 0.1], bm25_b: [0, 1, 0.05],
      recall_value_candidates: [50, 2000, 50],
      log_keep_days: [7, 3650, 1], log_keep_per_hook: [0, 5000, 10],
      affect_keep_rows: [100, 100000, 100], turns_keep_days: [0, 3650, 1],
    }
    const TIME_KEYS = new Set(['pulse_quiet_start', 'pulse_quiet_end'])

    // ---- 可编辑性 / AI 可调标记 ----
    const isAiParam = (key, data) => (data?.runtime?.aiParamKeys || []).includes(key)
    const aiDefaultOn = (key, data) => (data?.runtime?.aiAdjustDefaultOn || []).includes(key)

    function Root({ view }) {
      const [data, setData] = useState(null)
      const [draft, setDraft] = useState(null)
      const [error, setError] = useState('')
      const [toast, setToast] = useState(null)
      const [busy, setBusy] = useState(false)
      // 0.1.4：语义检索卡的自检 / 重建向量状态（非参数，不进草稿）
      const [embedBusy, setEmbedBusy] = useState(false)
      const [embedTest, setEmbedTest] = useState(null)
      const [localInstall, setLocalInstall] = useState(null) // 一键配置本地模型的步骤回显
      const [scanResult, setScanResult] = useState(null) // 本机已部署模型服务的扫描结果
      const dirtyRef = useRef(false)
      // 0.1.2：undefined 表示「还没见过第一份 describe」。首次加载只记录当前
      // lastAutoDaily.at，不对旧记录弹桌面通知；之后只有出现新 at 才弹。
      const seenAutoRef = useRef(undefined)

      // 0.1.2：轮询不能悄悄冲掉用户没保存的编辑，也不能让页面上的只读状态过期。
      // 无未保存修改时整份刷新；有草稿时只刷新「只读状态」字段（status /
      // dataVersions / lastAutoDaily / lastDailyAt），其余保留用户草稿。
      // 保存时 runtime 带 baseRev 做乐观并发检查，冲突由服务端拒绝而不是覆盖。
      const load = useCallback(async () => {
        try {
          const r = await post('describe')
          if (r.ok) {
            const next = r.value
            if (!dirtyRef.current) {
              setData(next)
              setDraft(structuredClone(next))
            } else {
              setData(next)
              setDraft((prev) => {
                if (!prev) return structuredClone(next)
                const merged = structuredClone(prev)
                merged.status = structuredClone(next.status)
                merged.dataVersions = structuredClone(next.dataVersions)
                if (merged.runtime && next.runtime) {
                  merged.runtime.lastAutoDaily = next.runtime.lastAutoDaily ?? null
                  merged.runtime.lastDailyAt = next.runtime.lastDailyAt ?? null
                }
                return merged
              })
            }
            setError('')
          } else {
            setError(r.message || t('加载失败'))
          }
        } catch (e) {
          setError(String(e))
        }
      }, [])

      useEffect(() => { void load(); const id = setInterval(() => { void load() }, 15000); return () => clearInterval(id) }, [load])

      // 桌面通知：检测到新的自动整理记录
      useEffect(() => {
        if (!data) return
        const last = data.runtime?.lastAutoDaily
        if (seenAutoRef.current === undefined) {
          seenAutoRef.current = last?.at || null
          return
        }
        if (!last?.at || !data.runtime?.notices?.desktop) return
        if (seenAutoRef.current === last.at) return
        seenAutoRef.current = last.at
        try {
          if (typeof Notification === 'function' && Notification.permission === 'granted') {
            new Notification('大肥鱼记忆', { body: `${last.reason}整理已完成，记忆已归档` })
          }
        } catch { /* 不支持则静默降级为状态徽标 */ }
      }, [data])

      const showToast = (msg, kind) => {
        setToast({ msg, kind })
        clearTimeout(showToast._t)
        showToast._t = setTimeout(() => setToast(null), 2600)
      }

      // 注意：useMemo 必须在「加载中」提前 return 之前——hook 数量每轮必须一致
      const dirty = useMemo(() => {
        try {
          // 只比较用户可改的部分：运行时设置（去掉只读字段）+ 参数 + 插件配置
          const pickRt = (r) => {
            if (!r) return null
            const c = { ...r }
            delete c.effectiveSleepKeywords
            delete c.defaultSleepKeywords
            delete c.lastDailyAt
            delete c.lastAutoDaily
            delete c.pulseEveryMs
            delete c.pulseSavedMs
            delete c.aiParamKeys
            delete c.aiAdjustDefaultOn
            delete c.aiRuntimeKeys
            delete c.triggerFile
            delete c.keywordFromFile
            delete c.sleepKeywordsSaved
            return c
          }
          return JSON.stringify(pickRt(draft.runtime)) !== JSON.stringify(pickRt(data.runtime))
            || JSON.stringify(draft.runtime.effectiveSleepKeywords || []) !== JSON.stringify(data.runtime.effectiveSleepKeywords || [])
            || JSON.stringify(draft.params) !== JSON.stringify(data.params)
            || JSON.stringify(draft.config) !== JSON.stringify(data.config)
        } catch { return false }
      }, [draft, data])

      if (!data || !draft) {
        return h('div', { className: 'dm-page dm-loading' },
          h('p', null, error ? `${t('加载失败')}：${error} ` : t('正在加载')),
          error ? h('button', { className: 'dm-btn', onClick: () => { setError(''); void load() } }, t('重试')) : null)
      }

      // 0.1.2：dirtyRef 必须是同步的——在 setDraft 的 updater 里赋值要等 React
      // 实际执行渲染才生效，这期间的轮询会以为没有草稿而整份重置 draft。
      const set = (fn) => { dirtyRef.current = true; setDraft((prev) => { const next = structuredClone(prev); fn(next); return next }) }
      const setCfg = (key, val) => set((d) => { d.config[key] = val })
      const setRt = (fn) => set((d) => { fn(d.runtime) })
      const setParam = (key, val) => set((d) => { d.params = d.params.map((p) => (p.key === key ? { ...p, value: String(val) } : p)) })
      const paramVal = (key) => (draft.params.find((p) => p.key === key)?.value ?? '')

      const discard = () => { setDraft(structuredClone(data)); dirtyRef.current = false; showToast(t('放弃修改')) }

      /** 0.1.2：触发词单独保存——写 sleep-keywords.txt（文件优先、立即生效、不重载插件）。 */
      const saveKeywords = async () => {
        if (busy) return
        const words = draft.runtime.effectiveSleepKeywords || []
        setBusy(true)
        const r = await post('mutate', { op: 'set-keywords', value: { words } })
        setBusy(false)
        if (r.ok) {
          dirtyRef.current = false
          showToast('✓ 触发词已保存，立即生效')
          await load()
        } else {
          showToast(`✗ ${r.message || '保存失败'}`, 'err')
        }
      }

      const save = async () => {
        if (busy) return
        // 至少一个触发器
        const tr = draft.runtime.triggers
        const on = [tr.keyword.enabled, tr.idle.enabled, tr.scheduled.enabled].filter(Boolean).length
        if (on === 0) { showToast('⚠️ 三个整理触发器至少必须开启一个，最后一个关不掉', 'err'); return }
        setBusy(true)
        const failures = []
        // 0.1.2：逐项提交、逐项记账。base 是「服务端已确认的状态」，work 是用户
        // 想保存的目标。每个 op 成功后立刻把该项写进 base；失败的项留在 work 里，
        // 下次保存只会重发差异，不会重复写历史或重复触发插件重载。
        const base = structuredClone(data)
        const work = structuredClone(draft)
        const pickRt = (r) => {
          const c = { ...r }
          delete c.effectiveSleepKeywords
          delete c.defaultSleepKeywords
          delete c.lastDailyAt
          delete c.lastAutoDaily
          delete c.pulseEveryMs
          delete c.pulseSavedMs
          delete c.aiParamKeys
          delete c.aiAdjustDefaultOn
          delete c.aiRuntimeKeys
          delete c.triggerFile
          delete c.keywordFromFile
          delete c.sleepKeywordsSaved
          delete c.sleepKeywords
          return c
        }
        try {
          // 1) 触发词单独走 sleep-keywords.txt（不重载插件，立即生效）
          const kwNow = work.runtime.effectiveSleepKeywords || []
          const kwOld = base.runtime.effectiveSleepKeywords || []
          if (JSON.stringify(kwNow) !== JSON.stringify(kwOld)) {
            const r = await post('mutate', { op: 'set-keywords', value: { words: kwNow } })
            if (r.ok) base.runtime.effectiveSleepKeywords = structuredClone(kwNow)
            else failures.push(`${t('触发词')}：${r.message || t('保存失败')}`)
          }
          // 2) 运行时设置（位置/keep/触发器/小提示/aiAdjust/锁）
          if (JSON.stringify(pickRt(work.runtime)) !== JSON.stringify(pickRt(base.runtime))) {
            const r = await post('mutate', {
              op: 'set-runtime', value: pickRt(work.runtime), baseRev: base.settingsRev,
            })
          if (r.ok) {
            // 服务端确认后，把可编辑部分同步进 base，并假定版本号 +1
            base.runtime = { ...base.runtime, ...structuredClone(pickRt(work.runtime)) }
            base.settingsRev = (Number(base.settingsRev) || 0) + 1
            } else {
              failures.push(r.code === 'stale-runtime'
                ? '运行时设置已被其他操作更新：请点「放弃修改」重新加载后再改（已为你保留当前草稿）'
                : (r.message || t('保存失败')))
            }
          }
          // 3) 引擎参数：每个变更键独立提交
          for (const p of work.params) {
            const cur = base.params.find((x) => x.key === p.key)
            if (!cur || String(cur.value) === String(p.value)) continue
            const r = await post('mutate', { op: 'set-param', key: p.key, value: p.value })
            if (r.ok) cur.value = String(p.value)
            else failures.push(`${pLabel(p.key)}: ${r.message || ''}`)
          }
          // 4) 插件配置（最后做：保存会触发插件重载）
          const cfgDiff = {}
          for (const [k, v] of Object.entries(work.config)) {
            if (base.config[k] !== v) cfgDiff[k] = v
          }
          let cfgSaved = false
          if (Object.keys(cfgDiff).length > 0) {
            const r = await post('mutate', { op: 'set-plugin-config', value: cfgDiff })
            if (r.ok) { base.config = structuredClone(work.config); cfgSaved = true }
            else failures.push(r.message || t('保存失败'))
          }
          // 提交前同步一次 data/draft，让已成功的项不再显得 dirty
          setData(base)
          setDraft(structuredClone(work))
          dirtyRef.current = failures.length > 0
          if (cfgSaved) dirtyRef.current = false
        } catch (e) {
          failures.push(String(e))
          setData(base)
          setDraft(structuredClone(work))
          dirtyRef.current = true
        } finally {
          setBusy(false)
        }
        // 刷新只读状态（失败时 load 会保留草稿，只合并 status 等只读字段）
        if (cfgSaved) {
          // 插件重载后本页的旧数据不再可靠，下一次 describe 直接整份刷新
          dirtyRef.current = false
          setTimeout(() => { void load() }, 1200)
        } else {
          await load()
        }
        if (failures.length === 0) {
          showToast(cfgSaved ? t('已保存插件重载中') : `✓ ${t('已保存')}`)
        } else {
          showToast(`✗ ${t('保存失败')}：${failures.join('；')}`, 'err')
        }
      }

      const syncNow = async () => {
        if (busy) return
        setBusy(true)
        const r = await post('mutate', { op: 'sync-now' })
        setBusy(false)
        if (r.ok) {
          showToast(`✓ ${t('已保存')}：${(r.value?.archives?.length ?? 0) + (r.value?.snapshot ? 1 : 0)} 份文件已写入所有保存位置`)
          await load()
        } else showToast(`✗ ${r.message || t('保存失败')}`, 'err')
      }

      /** 0.1.4：语义检索自检——按当前已保存的档位做一次最小调用（未保存的草稿不参与）。 */
      const testEmbed = async () => {
        if (embedBusy) return
        setEmbedBusy(true)
        const r = await post('mutate', { op: 'test-embed' })
        setEmbedBusy(false)
        setEmbedTest(r.ok ? (r.value || { ok: false, error: 'no result' }) : { ok: false, error: r.message || t('保存失败') })
      }
      /** 0.1.4：立即重建向量（仅产生向量的档位有意义；其它档位引擎会直接 skipped）。 */
      const reembedNow = async () => {
        if (embedBusy) return
        setEmbedBusy(true)
        const r = await post('mutate', { op: 'reembed-now' })
        setEmbedBusy(false)
        if (r.ok) {
          const v = r.value || {}
          showToast(v.skipped ? `ℹ ${v.reason || '当前档位不产生向量'}` : `✓ 已向量化 ${v.embedded ?? 0} 条，剩余 ${v.pending ?? 0} 条${v.failed ? `，失败 ${v.failed}` : ''}`)
          await load()
        } else showToast(`✗ ${r.message || t('保存失败')}`, 'err')
      }
      /** 0.1.4：一键配置本地模型——装 fastembed → 切 local 档 → 自检（首次下载模型）；步骤逐条回显。 */
      const installLocalEmbed = async () => {
        if (embedBusy) return
        setEmbedBusy(true); setLocalInstall(null)
        const r = await post('mutate', { op: 'embed-install-local' })
        setEmbedBusy(false)
        if (!r.ok) { setLocalInstall({ ok: false, steps: [], error: r.message || t('安装失败') }); return }
        const v = r.value || {}
        setLocalInstall(v)
        if (v.ok && v.enabled) {
          dirtyRef.current = false
          await load()
          if (v.test && v.test.ok) showToast(`✓ ${t('本地模型已就绪')}：${v.test.model}（${v.test.dim} ${t('维')} · ${v.test.ms}ms）`)
          else showToast(`⚠ 依赖已装，但自检未通过：${(v.test && v.test.error) || '未知原因'}`)
        }
      }
      /** 0.1.4：扫描本机已部署的模型服务（只读探测，不保存任何设置）。 */
      const scanLocalModels = async () => {
        if (embedBusy) return
        setEmbedBusy(true); setScanResult(null)
        const r = await post('mutate', { op: 'scan-local-models' })
        setEmbedBusy(false)
        if (r.ok) setScanResult(r.value || { servers: [] })
        else showToast(`✗ ${r.message || t('扫描失败')}`, 'err')
      }
      /** 0.1.4：点扫描结果里的模型 → 填入 OpenAI 兼容端点档的地址与模型名（点底部「保存」后生效）。 */
      const useDiscoveredModel = (server, modelId) => {
        setRt((r) => { r.embed.backend = 'openai'; r.embed.baseUrl = server.url; r.embed.model = modelId })
        showToast(`✓ ${t('已填入')} ${modelId} @ ${server.url}，${t('点底部「保存」生效')}`)
      }

      const status = draft.status || {}

      return h('div', { className: 'dm-page' },
        // ---- 状态概览 ----
        h(Section, { title: t('状态概览'), sub: t('只读由插件实时汇报') },
          h('div', { className: 'dm-status-grid' },
            h(StatusChip, { label: t('插件状态'), value: h(Badge, { kind: 'ok' }, `● ${t('运行中')}`) }),
            h(StatusChip, { label: t('版本'), value: data.version || '—', mono: true }),
            h(StatusChip, { label: t('模型环回桥'), value: h(Badge, { kind: draft.config.bridgeRunning ? 'ok' : 'off' }, draft.config.bridgeRunning ? `● 127.0.0.1 ${t('运行中')}` : `● ${t('未在跑')}`) }),
            h(StatusChip, { label: 'Python', value: h(Badge, { kind: draft.config.pythonOk ? 'ok' : 'off' }, draft.config.pythonOk ? `● ${t('已找到')}` : `● ${t('未找到')}`) }),
            h(StatusChip, { label: t('记忆库'), value: draft.config.dbPath || '—', mono: true }),
            h(StatusChip, { label: t('结构节点今日对话'), value: `v${status.schema_version} · ${status.counts?.nodes ?? 0} 节点 · ${status.turns_today ?? 0} 条` }),
            h(StatusChip, { label: t('上次整理'), value: (() => {
              // 0.1.2：只读状态取自 data（轮询实时刷新），不再读 draft——旧代码读
              // draft，有未保存草稿时轮询不刷新 draft，徽标会一直停在旧时间。
              const last = data.runtime.lastAutoDaily
              const at = last?.at || status.last_daily
              if (!at) return t('从未整理')
              return `${at.slice(0, 16).replace('T', ' ')}${last?.reason ? `（${last.reason}）` : ''}`
            })() }),
            h(StatusChip, { label: t('触发词来源'), value: draft.runtime.keywordFromFile ? 'sleep-keywords.txt（文件优先）' : '插件配置' }),
          )),
        // ---- 0.1.4 语义检索（常用开关上方）：四档位 + 按档位字段 + 共用语义权重 ----
        h(EmbedCard, {
          data, draft, setRt, setParam, paramVal, busy: busy || embedBusy, embedTest, localInstall, scanResult, t,
          onTest: () => void testEmbed(), onReembed: () => void reembedNow(),
          onInstallLocal: () => void installLocalEmbed(), onScan: () => void scanLocalModels(), onUseModel: useDiscoveredModel,
        }),
        // ---- 常用开关 ----
        h(Section, { title: t('常用开关'), sub: t('AI不可调') },
          h(Item, {
            name: '每轮回忆', keyName: 'turnEnabled', badges: [{ text: `${t('默认')} ${t('开启')}` }],
            hint: '每轮自动召回记忆注入上下文。关掉 = 她「不回忆」，只记不取。',
          }, h(Switch, { checked: !!draft.config.turnEnabled, onChange: (v) => setCfg('turnEnabled', v) })),
          h(Item, {
            name: '每轮记事', keyName: 'writeEnabled', badges: [{ text: `${t('默认')} ${t('开启')}` }],
            hint: '每轮自动回写记忆。关掉 = 她「不记事」，只取不记（说「睡觉」仍会整理）。',
          }, h(Switch, { checked: !!draft.config.writeEnabled, onChange: (v) => setCfg('writeEnabled', v) })),
          h(Item, {
            name: '主动开口', keyName: 'proactiveEnabled', badges: [{ text: `${t('默认')} ${t('开启')}` }],
            hint: '不想她主动找你说话就关掉。',
          }, h(Switch, { checked: !!draft.config.proactiveEnabled, onChange: (v) => setCfg('proactiveEnabled', v) })),
          h(Item, {
            name: '记忆工具', keyName: 'toolEnabled', badges: [{ text: `${t('默认')} ${t('开启')}` }],
            hint: 'fish / fish_admin 工具。关掉 = AI 完全不能读写记忆系统。',
          }, h(Switch, { checked: !!draft.config.toolEnabled, onChange: (v) => setCfg('toolEnabled', v) })),
          h(Item, {
            name: '模型环回桥', keyName: 'bridgeEnabled', badges: [{ text: `${t('默认')} ${t('开启')}` }],
            hint: '她的模型跟随 DSH 当前选择。一般不用关。',
          }, h(Switch, { checked: !!draft.config.bridgeEnabled, onChange: (v) => setCfg('bridgeEnabled', v) })),
        ),
        // ---- 整理节奏 ----
        h(Section, { title: t('整理节奏'), sub: '三个触发器 · 可同时开启 · 必须至少开启一个' },
          h(TriggerChannel, {
            title: '① 说触发词整理', extra: h(Badge, { kind: 'brand' }, '既有功能'),
            desc: '说出下面任意一个触发词，本轮聊完自动整理当天的事。词表来自 sleep-keywords.txt（文件优先）；逗号/空格分隔，留空表示恢复默认。',
            enabled: draft.runtime.triggers.keyword.enabled,
            onToggle: (v) => setRt((r) => { r.triggers.keyword.enabled = v }),
          },
            h('input', {
              className: 'dm-input dm-mono', type: 'text', disabled: busy,
              value: (draft.runtime.effectiveSleepKeywords || draft.config.sleepKeywords || []).join('，'),
              placeholder: (draft.runtime.defaultSleepKeywords || ['睡觉', '晚安', '睡了', '去睡']).join('，'),
              title: '逗号/空格分隔；保存即写入 sleep-keywords.txt，立即生效',
              onChange: (e) => setRt((r) => { r.effectiveSleepKeywords = splitKeywordInput(e.target.value) }),
            }),
            h('button', {
              className: 'dm-btn', type: 'button', disabled: busy,
              onClick: () => void saveKeywords(),
            }, t('保存')),
            h('button', {
              className: 'dm-btn', type: 'button', disabled: busy,
              onClick: () => setRt((r) => { r.effectiveSleepKeywords = [...(r.defaultSleepKeywords || ['睡觉', '晚安', '睡了', '去睡'])] }),
            }, t('恢复默认')),
            h(Badge, { kind: 'warn' }, '当前生效：sleep-keywords.txt（文件优先）'),
            h(AiToggle, {
              checked: draft.runtime.aiAdjust.sleepWords ?? aiDefaultOn('sleepWords', data),
              onChange: (v) => setRt((r) => { r.aiAdjust.sleepWords = v }),
            })),
          h(TriggerChannel, {
            title: '② 空闲自动整理', extra: h(Badge, { kind: 'brand' }, '新增'),
            desc: '距最后一次对话 ≥ 阈值且当天有未整理内容时自动整理一次；每天最多一次。重启后按最后对话时间继续计时。',
            enabled: draft.runtime.triggers.idle.enabled,
            onToggle: (v) => setRt((r) => { r.triggers.idle.enabled = v }),
          },
            `${t('空闲阈值')}`, h('input', {
              className: 'dm-input', type: 'number', min: 30, step: 30,
              value: draft.runtime.triggers.idle.minutes,
              onChange: (e) => setRt((r) => { r.triggers.idle.minutes = Number(e.target.value) || 240 }),
            }), t('分钟'),
            h('label', { className: 'dm-check' }, h('input', {
              type: 'checkbox', checked: !!draft.runtime.triggers.idle.onlyPending,
              onChange: (e) => setRt((r) => { r.triggers.idle.onlyPending = e.target.checked }),
            }), '仅当有未整理内容'),
            h('label', { className: 'dm-check' }, h('input', {
              type: 'checkbox', checked: !!draft.runtime.triggers.idle.maxOncePerDay,
              onChange: (e) => setRt((r) => { r.triggers.idle.maxOncePerDay = e.target.checked }),
            }), '每天最多一次'),
            h(AiToggle, {
              checked: draft.runtime.aiAdjust.idle === true,
              onChange: (v) => setRt((r) => { r.aiAdjust.idle = v }),
            })),
          h(TriggerChannel, {
            title: '③ 定时整理', extra: h(Badge, { kind: 'brand' }, '新增'),
            desc: '每天在指定时间整理一次；错过（DSH 未运行/睡眠）→ 下次启动补跑一次。每个任务单独启用、单独锁定。',
            enabled: draft.runtime.triggers.scheduled.enabled,
            onToggle: (v) => setRt((r) => { r.triggers.scheduled.enabled = v }),
          },
            h(AiToggle, {
              checked: draft.runtime.aiAdjust.schedule === true,
              onChange: (v) => setRt((r) => { r.aiAdjust.schedule = v }),
            }),
            // 0.1.2：锁挂在任务的稳定 id 上（schedule.<id>），不再按下标——删除/重排
            // 任务后锁仍跟着原任务；被锁任务的时间/启用/删除按钮禁用，要改先解锁。
            draft.runtime.triggers.scheduled.tasks.map((task, i) => {
              const lockKey = `schedule.${task.id}`
              const locked = !!draft.runtime.locks[lockKey]
              return h(SubRow, {
              key: task.id,
              label: `${t('任务')} ${i + 1}`,
              locked,
              onLock: (v) => setRt((r) => { if (v) r.locks[lockKey] = true; else delete r.locks[lockKey] }),
            },
              h('input', {
                className: 'dm-input', type: 'time', value: task.time, disabled: locked,
                title: locked ? '已锁定：先解锁才能改时间' : '',
                onChange: (e) => setRt((r) => { r.triggers.scheduled.tasks[i].time = e.target.value }),
              }),
              h(Switch, {
                checked: task.enabled,
                onChange: (v) => setRt((r) => { r.triggers.scheduled.tasks[i].enabled = v }),
                title: t('启用'),
                disabled: locked,
              }),
              h('button', {
                className: 'dm-btn', type: 'button', disabled: locked,
                title: locked ? '已锁定：先解锁才能删除' : '',
                onClick: () => setRt((r) => {
                  r.triggers.scheduled.tasks = r.triggers.scheduled.tasks.filter((_, j) => j !== i)
                  delete r.locks[lockKey]
                }),
              }, t('删除')),
            )}),
            h('button', {
              className: 'dm-btn', type: 'button',
              onClick: () => setRt((r) => {
                // 新任务发一个客户端临时 id（服务端 reconcile 会认它并沿用），
                // 这样刚加的任务马上上锁也能跟着它走。
                const tmpId = 'n' + Math.random().toString(36).slice(2, 10)
                r.triggers.scheduled.tasks.push({ id: tmpId, time: '23:30', enabled: true })
              }),
            }, `＋ ${t('添加任务')}`),
            h('div', { className: 'dm-hint warn' }, '补跑：错过定时后，下次启动自动补一次'),
            h('label', { className: 'dm-check' }, h('input', {
              type: 'checkbox', checked: !!draft.runtime.triggers.scheduled.catchUp,
              onChange: (e) => setRt((r) => { r.triggers.scheduled.catchUp = e.target.checked }),
            }), '错过（DSH 未运行/睡眠）→ 下次启动补跑一次')),
          h('div', { className: 'dm-rule' }, '⚠️ 三个整理触发器至少必须开启一个'),
          h('div', { className: 'dm-hint dm-hint-bold' }, '📣 整理完成后的小提示（默认全开 · 可各自关闭）'),
          h('div', { className: 'dm-notices' },
            h('label', { className: 'dm-check' }, h('input', {
              type: 'checkbox', checked: !!draft.runtime.notices.chat,
              onChange: (e) => setRt((r) => { r.notices.chat = e.target.checked }),
            }), '① 会话轻提示（下一轮自然带一句「今天的事整理好啦」）'),
            h('label', { className: 'dm-check' }, h('input', {
              type: 'checkbox', checked: !!draft.runtime.notices.badge,
              onChange: (e) => setRt((r) => { r.notices.badge = e.target.checked }),
            }), '② 插件页状态徽标（上次整理时间 + 触发原因）'),
            h('label', { className: 'dm-check' }, h('input', {
              type: 'checkbox', checked: !!draft.runtime.notices.desktop,
              onChange: async (e) => {
                const v = e.target.checked
                if (v && typeof Notification === 'function' && Notification.permission === 'default') {
                  try { await Notification.requestPermission() } catch { /* 忽略 */ }
                }
                setRt((r) => { r.notices.desktop = v })
              },
            }), '③ 桌面通知 ', h(Badge, { kind: 'warn' }, '依赖浏览器通知，不可用则降级为②')),
          )),
        // ---- 存储与备份 ----
        h(Section, { title: t('存储与备份'), sub: '管理工具只允许改：保存位置（含副本）+ 保留份数（≥10）' },
          h(Item, {
            name: '保存位置', keyName: 'saveLocations', badges: [{ text: `${t('默认')} 数据目录\\backups`, kind: 'brand' }],
            hint: '快照和归档的主保存位置；可以再添加多个副本位置——每个启用的位置都各存一份（支持跨盘），各自按「归档保留份数」轮转。',
          },
            draft.runtime.saveLocations.map((loc, i) => h(SubRow, {
              label: i === 0 ? '主位置' : `副本 ${i}`,
              onLock: undefined,
            },
              h('input', {
                className: 'dm-input dm-mono', type: 'text', value: loc.path,
                onChange: (e) => setRt((r) => { r.saveLocations[i].path = e.target.value }),
              }),
              h(Switch, {
                checked: loc.enabled, title: t('启用'),
                onChange: (v) => setRt((r) => { r.saveLocations[i].enabled = v }),
              }),
              i === 0 ? null : h('button', {
                className: 'dm-btn', type: 'button',
                onClick: () => setRt((r) => { r.saveLocations = r.saveLocations.filter((_, j) => j !== i) }),
              }, t('删除')),
            )),
            h('button', {
              className: 'dm-btn', type: 'button',
              onClick: () => setRt((r) => { r.saveLocations.push({ path: '', enabled: true }) }),
            }, `＋ ${t('添加副本位置')}`),
            h('button', { className: 'dm-btn dm-primary', type: 'button', onClick: () => void syncNow(), disabled: busy }, `⚡ ${t('立即导出同步')}`),
            h('div', { className: 'dm-hint' }, '把当前记忆库和最新快照立刻各写一份到所有启用的位置；日常整理也会自动写入。')),
          h(Item, {
            name: '归档保留份数', keyName: 'archiveKeep',
            badges: [{ text: `${t('默认')} 40`, kind: 'brand' }, { text: `${t('范围')} 10~500 · 下限 10`, kind: 'warn' }],
            hint: '每个保存位置各自的归档 zip 超过这个份数就删最旧的。最低保留 10 份，不能再少。',
          },
            h('input', {
              className: 'dm-input', type: 'number', min: 10, max: 500,
              value: draft.runtime.archiveKeep,
              onChange: (e) => setRt((r) => { r.archiveKeep = Number(e.target.value) || 40 }),
            })),
          h(Item, {
            name: pLabel('backup_keep_days'), keyName: 'backup_keep_days',
            badges: [{ text: `${t('默认')} 7 ${t('天')}` }, { text: `${t('范围')} 1~365` }],
            hint: pHint('backup_keep_days'),
          },
            h('input', {
              className: 'dm-input', type: 'number', min: 1, max: 365,
              value: paramVal('backup_keep_days'),
              onChange: (e) => setParam('backup_keep_days', e.target.value),
            })),
          h(Item, {
            name: '记忆库位置', keyName: 'dbPath', badges: [{ text: `${t('默认')} ~\\.dsh\\dafeiyu\\mem.db` }, { text: '改路径不会自动搬库', kind: 'warn' }],
            hint: '想放到同步盘可以改；改完旧库留在原地，要自己搬。',
          },
            h('input', {
              className: 'dm-input dm-mono', type: 'text', value: draft.config.dbPath || '',
              onChange: (e) => setCfg('dbPath', e.target.value),
            })),
          h('div', { className: 'dm-danger' },
            h('b', null, '破坏性操作不在这里。'),
            '本页（以及管理工具 fish_admin）无论人还是 AI，都只允许改「保存位置（含副本）」和「归档保留份数（≥10）」。导入、遗忘、覆盖恢复请自己去文件里做：',
            h('br'), '· 记忆文件位置：', h('code', null, draft.config.dbPath || 'C:\\Users\\<你>\\.dsh\\dafeiyu\\mem.db'), '（以及各保存位置下的快照与归档）',
            h('br'), '· 导入：命令行执行 ', h('code', null, 'python -m memagent import 文件.json --mode merge'),
            '（merge 只增不删；', h('b', { className: 'dm-red' }, 'replace 会清空 17 张表且不可逆'), '，务必先看备份）。',
            h('br'), '· 换电脑：整个 dafeiyu 文件夹拷过去即可。',
            h('br'), '能看懂路径、会自己动电脑的用户按上面做就行，工具不会替你动手。'),
        ),
        // ---- 主动开口 ----
        h(Section, { title: t('主动开口'), sub: '决定她多久能主动找你说话一次' },
          h(Item, {
            name: '开口检查频率', keyName: 'pulseEveryMs', badges: [{ text: `${t('默认')} 30 ${t('分钟')}` }, { text: '插件配置', kind: 'brand' }],
            hint: '只是「检查」频率，真正决定多久说一次的是下面几项。',
          },
            h('input', {
              className: 'dm-input', type: 'number', min: 60000, step: 60000, value: draft.config.pulseEveryMs,
              onChange: (e) => setCfg('pulseEveryMs', Number(e.target.value) || 1800000),
            }),
            draft.runtime.pulseEveryMs !== draft.runtime.pulseSavedMs
              ? h(Badge, { kind: 'warn' }, `${t('当前生效值')} ${Math.round(draft.runtime.pulseEveryMs / 60000)} ${t('分钟')}（AI 改的内存值，重启回落）`)
              : null,
            h(Badge, null, `${t('保存值')} ${Math.round(draft.runtime.pulseSavedMs / 60000)} ${t('分钟')}`),
            h(AiToggle, {
              checked: draft.runtime.aiAdjust.pulseEveryMs ?? aiDefaultOn('pulseEveryMs', data),
              onChange: (v) => setRt((r) => { r.aiAdjust.pulseEveryMs = v }),
            })),
          ...GROUPS.proactive.map((key) => ParamRow({ key, data, draft, setParam, setRt, time: TIME_KEYS.has(key) })),
        ),
        // ---- 记忆检索调优 ----
        h(Section, { title: t('记忆检索调优'), sub: '每项都说明含义与调参影响 · 子值可分别锁定' },
          ...GROUPS.recall.map((key) => ParamRow({ key, data, draft, setParam, setRt, slots: key === 'recall_turn_slots' })),
          h('div', { className: 'dm-danger' },
            h('b', null, '实现前必须先做：'), '把 7 个检索参数注册进参数表（含范围校验）——已在 0.1.2 完成；范围无效的值保存时会被拒绝。'),
        ),
        // ---- 0.1.2：设置来源与生效时机对照（配置 / 运行时 / 引擎参数 / 文件 四套存储）----
        h(Section, { title: '设置来源与生效时机', sub: '每个值存在哪、什么时候生效 · 对照表', collapsed: true },
          h('div', { className: 'dm-help' },
            h('ol', null,
              h('li', null, h('b', null, '插件配置（cordis 补丁）：'), '常用开关、模型端点、运行环境、', h('code', null, 'pulseEveryMs'), ' 保存值。点「保存」后写回 profile 的补丁层并重载插件才生效。', h('code', null, 'archiveDir'), ' 与 ', h('code', null, 'archiveKeep'), ' 只在没有 settings.json 时作默认保存位置兜底。'),
              h('li', null, h('b', null, '运行时设置（'), h('code', null, 'dataRoot/settings.json'), h('b', null, '）：'), '整理节奏、保存位置（主+副本）、归档保留份数、小提示、AI 调整开关与锁。保存立即生效、重启不丢；用版本号防止旧草稿覆盖 AI 的修改。'),
              h('li', null, h('b', null, '引擎参数（SQLite params 表）：'), '主动开口门控、检索调优、记忆机制参数。每次调用时实时读取，保存立即生效；每次修改写 param_history，可回滚。'),
              h('li', null, h('b', null, '文件/内存特例：'), h('code', null, 'sleep-keywords.txt'), ' 是触发词唯一生效来源（改文件即生效，删文件回落插件配置）；', h('code', null, 'pulse_every'), ' 是 AI 临时改的检查频率（仅本次运行生效，重启回落到保存值）；「立即导出同步」把快照与归档写到所有启用的保存位置。'))),
        ),
        // ---- 记忆机制参数（折叠） ----
        h(Section, { title: t('记忆机制参数'), sub: '进阶 · 每项 AI 开关默认关', collapsed: true },
          ...GROUPS.mechanics.map((key) => ParamRow({ key, data, draft, setParam, setRt })),
        ),
        // ---- 模型端点（折叠） ----
        h(Section, { title: t('模型端点'), sub: '高级 · 多数人不用填', collapsed: true },
          h(Item, { name: '后端 / 地址', keyName: 'llmBackend / llmBaseUrl', badges: [{ text: '默认 空 = 走环回桥' }], hint: '留空时她的模型自动跟随 DSH 当前选择。' },
            h('input', { className: 'dm-input', type: 'text', placeholder: '空', value: draft.config.llmBackend || '', onChange: (e) => setCfg('llmBackend', e.target.value) }),
            h('input', { className: 'dm-input', type: 'text', placeholder: '空', value: draft.config.llmBaseUrl || '', onChange: (e) => setCfg('llmBaseUrl', e.target.value) })),
          h(Item, { name: '接口密钥', keyName: 'llmApiKey', badges: [{ text: '默认 空' }], hint: '显式端点才需要。掩码显示。' },
            h('input', { className: 'dm-input', type: 'password', value: draft.config.llmApiKey === '****' ? '' : (draft.config.llmApiKey || ''), placeholder: draft.config.llmApiKey === '****' ? '****（已设置）' : '空', onChange: (e) => setCfg('llmApiKey', e.target.value) })),
          h(Item, { name: '便宜模型 / 强模型', keyName: 'llmCheapModel / llmStrongModel', badges: [{ text: '默认 空' }], hint: '便宜模型（筛选/抽取/内省）与强模型（叙事修订/冲突判定）。' },
            h('input', { className: 'dm-input', type: 'text', placeholder: '空', value: draft.config.llmCheapModel || '', onChange: (e) => setCfg('llmCheapModel', e.target.value) }),
            h('input', { className: 'dm-input', type: 'text', placeholder: '空', value: draft.config.llmStrongModel || '', onChange: (e) => setCfg('llmStrongModel', e.target.value) })),
          h(Item, { name: '桥单次上限', keyName: 'bridgeMaxTokens', badges: [{ text: '默认 8192' }], hint: '环回桥单次生成上限，最小 256。' },
            h('input', { className: 'dm-input', type: 'number', min: 256, value: draft.config.bridgeMaxTokens, onChange: (e) => setCfg('bridgeMaxTokens', Number(e.target.value) || 8192) })),
        ),
        // ---- 运行环境（折叠） ----
        h(Section, { title: t('运行环境'), sub: '高级', collapsed: true },
          h(Item, { name: 'Python 路径', keyName: 'pythonPath', badges: [{ text: '默认 python' }], hint: 'Python 不在 PATH 里时填完整路径。' },
            h('input', { className: 'dm-input dm-mono', type: 'text', value: draft.config.pythonPath || '', onChange: (e) => setCfg('pythonPath', e.target.value) })),
          h(Item, { name: '工作目录', keyName: 'cwd', badges: [{ text: '默认 自动' }], hint: '基本不用动。' },
            h('input', { className: 'dm-input dm-mono', type: 'text', placeholder: '自动', value: draft.config.cwd || '', onChange: (e) => setCfg('cwd', e.target.value) })),
          h(Item, { name: t('常驻 worker'), keyName: 'workerEnabled', badges: [{ text: `${t('默认')} ${t('开启')}`, kind: 'brand' }], hint: '短命令（每轮召回 / 回写等）走一个常驻 Python 进程，省掉每次启动开销；关掉 = 每次都新起进程（排查问题时用）。保存后插件重载生效。' },
            h(Switch, { checked: draft.config.workerEnabled !== false, onChange: (v) => setCfg('workerEnabled', v) })),
          h(Item, { name: '单次超时', keyName: 'timeoutMs', badges: [{ text: '默认 30 秒' }], hint: '单次子进程超时，Python 启动特别慢的机器可调大。' },
            h('input', { className: 'dm-input', type: 'number', min: 5000, value: draft.config.timeoutMs, onChange: (e) => setCfg('timeoutMs', Number(e.target.value) || 30000) })),
        ),
        // ---- 全部引擎参数 ----
        h(Section, { title: t('全部引擎参数'), sub: `${draft.params.length} ${t('项')} · 可搜索`, collapsed: true },
          h(ParamsTable, { data: draft, t, pLabel, pHint })),
        // ---- 帮助说明 ----
        h(Section, { title: t('帮助说明'), sub: '替代整篇 README' },
          h('div', { className: 'dm-help' },
            h('ol', null,
              h('li', null, h('b', null, '记忆在哪：'), '全部在你本机的 ', h('code', null, '%USERPROFILE%\\.dsh\\dafeiyu\\'), '，不联网、不传云。'),
              h('li', null, h('b', null, '怎么触发整理：'), '说「睡觉」任一触发词；或等空闲 / 定时自动整理。整理完会给你一个小提示。'),
              h('li', null, h('b', null, '改坏了怎么回退：'), '每个被改过的参数都有历史，可一键回滚 / 恢复默认；备份在各保存位置，保留份数内都可找回。')))),
        // ---- 底部操作条 ----
        h('div', { className: 'dm-actionbar' },
          h('button', { className: 'dm-btn', type: 'button', onClick: discard, disabled: !dirty || busy }, t('放弃修改')),
          h('button', { className: 'dm-btn dm-primary', type: 'button', onClick: () => void save(), disabled: busy }, t('保存')),
          h('span', { className: 'dm-dirty' }, dirty ? t('有未保存的修改') : '')),
        h(Toast, { msg: toast?.msg, kind: toast?.kind }))
    }

    function StatusChip({ label, value, mono }) {
      return h('div', { className: 'dm-status' },
        h('div', { className: 'dm-k' }, label),
        h('div', { className: `dm-v${mono ? ' dm-mono' : ''}` }, value))
    }

    function TriggerChannel({ title, extra, desc, enabled, onToggle, children }) {
      return h('div', { className: `dm-channel${enabled ? '' : ' off'}` },
        h('div', { className: 'dm-c-main' },
          h('div', { className: 'dm-c-title' }, title, h(Badge, null, `默认 ${enabled ? '开' : '关'}`), extra),
          h('div', { className: 'dm-c-desc' }, desc),
          h('div', { className: 'dm-controls' }, children)),
        h('div', { className: 'dm-c-side' },
          h(Switch, { checked: enabled, onChange: onToggle, title: '启用' })))
    }

    function ParamRow({ key, data, draft, setParam, setRt, time, slots }) {
      const val = draft.params.find((p) => p.key === key)?.value ?? ''
      const range = RANGES[key]
      const ai = isAiParam(key, data)
      const locked = !!draft.runtime.locks[key]
      const subLocked = (slot) => !!draft.runtime.locks[`${key}.${slot}`]
      const aiChecked = draft.runtime.aiAdjust[key] === true
        || (draft.runtime.aiAdjust[key] === undefined && aiDefaultOn(key, data))
      let control = null
      if (key === 'recall_turn_slots') {
        let obj
        try { obj = JSON.parse(val) } catch { obj = { low: 1, med: 2, high: 3, default: 2 } }
        const setSlot = (slot, v) => {
          const next = { ...obj, [slot]: Number(v) || 0 }
          setParam(key, JSON.stringify(next))
        }
        control = h('div', { className: 'dm-substack' },
          h(AiToggle, { checked: aiChecked, onChange: (v) => setRt((r) => { r.aiAdjust[key] = v }) }),
          ['low', 'med', 'high', 'default'].map((slot) => {
            const names = { low: '低广度', med: '中广度', high: '高广度', default: '默认' }
            return h(SubRow, {
              label: names[slot], locked: subLocked(slot),
              onLock: (v) => setRt((r) => { if (v) r.locks[`${key}.${slot}`] = true; else delete r.locks[`${key}.${slot}`] }),
            },
              h('input', {
                className: 'dm-input', type: 'number', min: 0, max: 10,
                value: obj[slot] ?? 0,
                onChange: (e) => setSlot(slot, e.target.value),
              }))
          }))
      } else if (ai) {
        control = h(React.Fragment, null,
          time
            ? h('input', {
              className: 'dm-input', type: 'time', value: val,
              onChange: (e) => setParam(key, e.target.value),
            })
            : h('input', {
              className: 'dm-input', type: range ? 'number' : 'text',
              min: range ? range[0] : undefined, max: range ? range[1] : undefined, step: range ? range[2] : undefined,
              value: val,
              onChange: (e) => setParam(key, e.target.value),
            }),
          h(AiToggle, { checked: aiChecked, onChange: (v) => setRt((r) => { r.aiAdjust[key] = v }) }),
          locked ? h(Badge, { kind: 'warn' }, '已锁定') : null)
      } else {
        control = h('input', {
          className: 'dm-input', type: range ? 'number' : 'text', disabled: key === 'seed' || key === 'modulate_map',
          min: range ? range[0] : undefined, max: range ? range[1] : undefined, step: range ? range[2] : undefined,
          value: val,
          onChange: (e) => setParam(key, e.target.value),
        })
      }
      return h(Item, {
        name: pLabel(key), keyName: key,
        badges: [
          { text: `${t('默认')} ${draft.params.find((p) => p.key === key)?.default ?? ''}` },
          ...(range ? [{ text: `${t('范围')} ${range[0]}~${range[1]}` }] : []),
          ...(!ai && !['seed', 'modulate_map'].includes(key) ? [{ text: 'AI 不可调' }] : []),
          ...(['seed', 'modulate_map'].includes(key) ? [{ text: '人格 · AI 不可调', kind: 'warn' }] : []),
        ],
        hint: pHint(key),
        warn: !ai && ai !== false ? false : undefined,
      }, control)
    }

    function ParamsTable({ data, t, pLabel, pHint }) {
      const [q, setQ] = useState('')
      const rows = data.params.filter((p) => !q || p.key.includes(q) || (pLabel(p.key) || '').includes(q) || (p.desc || '').includes(q))
      return h('div', null,
        h('div', { className: 'dm-search' },
          h('input', { className: 'dm-input', type: 'text', placeholder: t('搜索参数名说明'), value: q, onChange: (e) => setQ(e.target.value) }),
          h(Badge, null, `${rows.length} / ${data.params.length}`)),
        h('div', { className: 'dm-tblwrap' },
          h('table', { className: 'dm-table' },
            h('thead', null, h('tr', null,
              h('th', null, '参数名'), h('th', null, '中文名'), h('th', null, t('当前值')),
              h('th', null, t('默认值')), h('th', null, t('说明')))),
            h('tbody', null, rows.map((p) => h('tr', { key: p.key },
              h('td', { className: 'dm-mono' }, p.key),
              h('td', null, pLabel(p.key)),
              h('td', { className: 'dm-mono' }, p.value),
              h('td', { className: 'dm-mono' }, p.default),
              h('td', null, p.desc || pHint(p.key) || '')))))))
    }

    // ---- 样式（只引用 --dsw-alias-* token，控件全部自绘）----
    const CSS = `
.dm-scroll{height:100%;min-height:0;overflow-y:auto;overflow-x:hidden;box-sizing:border-box;scrollbar-gutter:stable;-webkit-overflow-scrolling:touch}
.dm-page{max-width:860px;width:100%;margin:0 auto;padding:12px 16px 64px;font-size:14px;line-height:1.6;box-sizing:border-box}
.dm-page.dm-loading{padding:32px;text-align:center;color:var(--dsw-alias-label-secondary)}
.dm-card{background:var(--dsw-alias-bg-layer-1);border:1px solid var(--dsw-alias-border-l1);border-radius:12px;margin-top:12px;overflow:hidden}
.dm-card-head{display:flex;align-items:center;gap:10px;padding:12px 16px;cursor:pointer;user-select:none}
.dm-title{font-weight:600;font-size:14.5px}
.dm-sub{color:var(--dsw-alias-label-secondary);font-size:12px}
.dm-chev{margin-left:auto;color:var(--dsw-alias-label-secondary)}
.dm-card-body{padding:2px 16px 14px;border-top:1px solid var(--dsw-alias-border-l1)}
.dm-status-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(190px,1fr));gap:10px;padding-top:12px}
.dm-status{background:var(--dsw-alias-bg-layer-2);border:1px solid var(--dsw-alias-border-l1);border-radius:10px;padding:8px 12px}
.dm-k{font-size:11.5px;color:var(--dsw-alias-label-secondary)}
.dm-v{font-size:13px;margin-top:2px;word-break:break-all;font-variant-numeric:tabular-nums}
.dm-item{padding:11px 0;border-bottom:1px solid var(--dsw-alias-border-l1)}
.dm-item:last-child{border-bottom:none}
.dm-row1{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.dm-name{font-weight:550;font-size:13.5px}
.dm-key{font-size:11.5px;color:var(--dsw-alias-state-idle-primary);font-family:ui-monospace,Consolas,monospace}
.dm-hint{color:var(--dsw-alias-label-secondary);font-size:12.5px;margin-top:2px}
.dm-hint.warn{color:var(--dsw-alias-state-warn-primary)}
.dm-hint-bold{font-weight:600;margin-top:14px}
.dm-controls{display:flex;align-items:center;gap:10px;margin-top:8px;flex-wrap:wrap}
.dm-badge{font-size:11.5px;padding:1px 8px;border-radius:999px;font-weight:500;background:var(--dsw-alias-bg-layer-2);color:var(--dsw-alias-label-secondary);border:1px solid var(--dsw-alias-border-l1);white-space:nowrap}
.dm-badge.ok{color:var(--dsw-alias-state-success-primary)}
.dm-badge.off{color:var(--dsw-alias-state-error-primary)}
.dm-badge.warn{color:var(--dsw-alias-state-warn-primary)}
.dm-badge.brand{background:color-mix(in srgb,var(--dsw-alias-brand-primary) 12%,transparent);color:var(--dsw-alias-brand-primary);border-color:transparent}
.dm-input{background:var(--dsw-alias-bg-layer-2);border:1px solid var(--dsw-alias-border-l2);color:var(--dsw-alias-label-primary);border-radius:8px;padding:6px 10px;font-size:13px;min-width:120px;outline:none}
.dm-input:focus{border-color:var(--dsw-alias-brand-primary)}
.dm-input:disabled{opacity:.45}
.dm-mono{font-family:ui-monospace,Consolas,monospace;font-size:12.5px}
.dm-switch{position:relative;display:inline-block;width:38px;height:22px;flex:0 0 auto}
.dm-switch input{opacity:0;width:0;height:0}
.dm-slider{position:absolute;inset:0;border-radius:999px;cursor:pointer;background:var(--dsw-alias-border-l2);transition:.18s}
.dm-slider::before{content:"";position:absolute;width:16px;height:16px;border-radius:50%;left:3px;top:3px;background:#fff;transition:.18s}
.dm-switch input:checked+.dm-slider{background:var(--dsw-alias-brand-primary)}
.dm-switch input:checked+.dm-slider::before{transform:translateX(16px)}
.dm-lock{background:transparent;border:1px solid var(--dsw-alias-border-l2);border-radius:8px;width:30px;height:30px;cursor:pointer;font-size:14px;color:var(--dsw-alias-label-secondary);flex:0 0 auto}
.dm-lock.locked{color:var(--dsw-alias-state-warn-primary);border-color:var(--dsw-alias-state-warn-primary);background:color-mix(in srgb,var(--dsw-alias-state-warn-primary) 10%,transparent)}
.dm-ai{display:inline-flex;align-items:center;gap:6px;font-size:12px;color:var(--dsw-alias-label-secondary)}
.dm-ai-badge{font-size:11px;padding:1px 7px;border-radius:999px;border:1px solid var(--dsw-alias-border-l2)}
.dm-subrow{display:flex;align-items:center;gap:10px;padding:8px 10px;margin-top:8px;background:var(--dsw-alias-bg-layer-2);border:1px solid var(--dsw-alias-border-l1);border-radius:9px;flex-wrap:wrap}
.dm-subrow.locked{border-color:color-mix(in srgb,var(--dsw-alias-state-warn-primary) 45%,transparent);background:color-mix(in srgb,var(--dsw-alias-state-warn-primary) 6%,transparent)}
.dm-sub-name{font-size:12.5px;color:var(--dsw-alias-label-secondary);min-width:56px}
.dm-substack{display:flex;flex-direction:column;align-items:flex-start;gap:0}
.dm-channel{display:flex;gap:12px;align-items:flex-start;padding:12px;border:1px solid var(--dsw-alias-border-l1);border-radius:10px;margin-top:10px;background:var(--dsw-alias-bg-layer-1)}
.dm-channel.off{opacity:.62}
.dm-c-main{flex:1;min-width:0}
.dm-c-title{font-weight:600;font-size:13.5px;display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.dm-c-desc{font-size:12.5px;color:var(--dsw-alias-label-secondary);margin-top:3px}
.dm-c-side{display:flex;flex-direction:column;gap:8px}
.dm-rule{margin-top:10px;padding:9px 12px;border-radius:8px;font-size:12.5px;color:var(--dsw-alias-state-warn-primary);background:color-mix(in srgb,var(--dsw-alias-state-warn-primary) 8%,transparent);border:1px solid color-mix(in srgb,var(--dsw-alias-state-warn-primary) 30%,transparent)}
.dm-notices{display:flex;flex-wrap:wrap;gap:14px;margin-top:8px}
.dm-check{display:flex;gap:6px;align-items:center;font-size:13px;cursor:pointer}
.dm-danger{border:1px solid color-mix(in srgb,var(--dsw-alias-state-warn-primary) 40%,transparent);background:color-mix(in srgb,var(--dsw-alias-state-warn-primary) 7%,transparent);border-radius:10px;padding:12px 14px;font-size:12.5px;margin-top:10px}
.dm-danger b{color:var(--dsw-alias-state-warn-primary)}
.dm-danger code,.dm-help code{font-family:ui-monospace,Consolas,monospace;font-size:12px;background:var(--dsw-alias-bg-layer-2);padding:1px 5px;border-radius:5px}
.dm-red{color:var(--dsw-alias-state-error-primary)!important}
.dm-help{background:var(--dsw-alias-bg-layer-2);border-radius:10px;padding:12px 14px;font-size:13px;margin-top:10px}
.dm-help ol{padding-left:18px}
.dm-search{display:flex;gap:8px;align-items:center;margin:10px 0}
.dm-search .dm-input{flex:1}
.dm-tblwrap{max-height:420px;overflow:auto;border:1px solid var(--dsw-alias-border-l1);border-radius:10px}
.dm-table{width:100%;border-collapse:collapse;font-size:12.5px}
.dm-table th,.dm-table td{text-align:left;padding:7px 8px;border-bottom:1px solid var(--dsw-alias-border-l1);vertical-align:top}
.dm-table th:nth-child(1),.dm-table td:nth-child(1){white-space:nowrap}
.dm-table th:nth-child(2),.dm-table td:nth-child(2){white-space:nowrap;min-width:96px}
.dm-table th{color:var(--dsw-alias-label-secondary);font-weight:550;font-size:12px;position:sticky;top:0;background:var(--dsw-alias-bg-layer-1)}
.dm-actionbar{position:sticky;bottom:0;background:var(--dsw-alias-bg-layer-1);border:1px solid var(--dsw-alias-border-l1);border-radius:12px;padding:12px 16px;display:flex;gap:10px;align-items:center;margin-top:14px;box-shadow:0 -6px 18px color-mix(in srgb,var(--dsw-alias-bg-base) 40%,transparent);z-index:5}
.dm-btn{border-radius:8px;padding:6px 16px;font-size:13px;cursor:pointer;border:1px solid var(--dsw-alias-border-l2);background:var(--dsw-alias-bg-layer-2);color:var(--dsw-alias-label-primary)}
.dm-btn:disabled{opacity:.45;cursor:not-allowed}
.dm-btn.dm-primary{background:var(--dsw-alias-brand-primary);color:#fff;border-color:transparent}
.dm-dirty{font-size:12px;color:var(--dsw-alias-label-secondary);margin-left:auto}
.dm-toast{position:fixed;left:50%;bottom:88px;transform:translateX(-50%);background:var(--dsw-alias-bg-overlay);color:#fff;padding:9px 18px;border-radius:10px;font-size:13px;z-index:60;max-width:80vw}
.dm-toast.err{background:color-mix(in srgb,var(--dsw-alias-state-error-primary) 85%,transparent)}
.dm-dot{display:none}
.dm-seg{display:inline-flex;border:1px solid var(--dsw-alias-border-l2);border-radius:9px;overflow:hidden;background:var(--dsw-alias-bg-layer-2);flex-wrap:wrap}
.dm-seg-btn{border:none;background:transparent;color:var(--dsw-alias-label-secondary);padding:6px 12px;font-size:12.5px;cursor:pointer;white-space:nowrap}
.dm-seg-btn.on{background:var(--dsw-alias-brand-primary);color:#fff}
.dm-seg-btn:disabled{opacity:.5;cursor:not-allowed}
.dm-range{min-width:180px;accent-color:var(--dsw-alias-brand-primary)}
.dm-scan{border:1px solid var(--dsw-alias-border-l1);border-radius:10px;padding:10px 12px;margin-top:8px;background:var(--dsw-alias-bg-layer-2)}
.dm-scan-row{padding:6px 0}
.dm-scan-head{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.dm-chip{display:inline-block;margin:2px 4px 2px 0;padding:2px 8px;border-radius:999px;border:1px solid var(--dsw-alias-border-l2);background:var(--dsw-alias-bg-layer-1);color:var(--dsw-alias-label-secondary);font-size:11.5px;cursor:pointer}
.dm-chip:hover{color:var(--dsw-alias-label-primary);border-color:var(--dsw-alias-brand-primary)}
.dm-install{border:1px dashed var(--dsw-alias-border-l2);border-radius:10px;padding:8px 12px;margin-top:8px}
@media (max-width:640px){.dm-channel{flex-direction:column}.dm-controls{flex-direction:column;align-items:flex-start}}
`.trim()
    const CSS_ID = 'dsh-memagent-ui-css'

    function mountCss() {
      if (document.getElementById(CSS_ID)) return () => {}
      const tag = document.createElement('style')
      tag.id = CSS_ID
      tag.textContent = CSS
      document.head.appendChild(tag)
      return () => { tag.remove() }
    }

    function Summary() {
      return h('div', { className: 'dm-page' }, h('div', { className: 'dm-status' },
        h('div', { className: 'dm-k' }, '大肥鱼记忆'),
        h('div', { className: 'dm-v' }, '打开「大肥鱼记忆」详情页可查看与修改全部设置。')))
    }

    /** 左侧栏入口图标（无文字小鱼，跟插件图标同风格）。 */
    function PanelIcon() {
      return h('svg', { width: 20, height: 20, viewBox: '0 0 24 24', 'aria-hidden': true },
        h('ellipse', { cx: 12, cy: 11.2, rx: 8.5, ry: 5.2, fill: '#6d85f7' }),
        h('path', { d: 'M3.5 11.2 Q5 7.6 8.6 8 Q9.6 11.8 9 13.4 Z', fill: '#5c74e6' }),
        h('circle', { cx: 14.4, cy: 9.9, r: 0.9, fill: '#14171d' }),
        h('path', { d: 'M8.2 13.2 q2.6 1.4 5.4 0', stroke: '#14171d', strokeWidth: 1.2, fill: 'none', 'stroke-linecap': 'round' }))
    }

    /** 左侧栏入口点击后打开的主区页面（配置卡只放这里）。
     *  main 槽位给的是固定高度区域，必须自带滚动容器（free-search 同款做法）。 */
    function PanelPage() {
      return h('div', { className: 'dm-scroll' }, h(Root, { view: 'main' }))
    }

    return {
      inject: ['slots'],
      apply(ctx) {
        ctx.effect(mountCss, 'dsh-memagent: ui css')
        // 左侧栏入口：图标 + 主区配置页（free-search 同款机制）。
        // 插件详情页不再挂配置卡——详情页只展示 meta.detail 特性图与组件列表，
        // 避免长表单把详情页撑死、影响滚动；配置一律走左侧栏「大肥鱼记忆」入口。
        ctx.slots.inject('sidebar.panellist', () => ctx.slots.register({
          name: 'sidebar.panellist',
          id: 'dsh-memagent',
          order: 30,
          label: () => (zh() ? '大肥鱼记忆' : 'Dafeiyu memory'),
        }, PanelIcon))
        ctx.slots.inject('main', () => ctx.slots.register({
          name: 'main',
          key: 'dsh-memagent',
        }, PanelPage))
      },
    }
  },
})
