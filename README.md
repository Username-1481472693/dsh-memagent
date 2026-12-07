# dsh-memagent · 大肥鱼的记忆

给 [DeepSeek Harness](https://github.com/deepseek-ai) 的助手一套**会成长的长期记忆**：每轮把记忆、情绪、目标、内省注入上下文，每轮回写，夜间整理成记忆树，必要时主动开口。

底层是一个纯 Python + SQLite 的记忆引擎（[`memagent/`](./memagent/)），本插件负责把它接进 DSH 的对话循环。不依赖向量库、不调用外部记忆服务、不写入任何云端。

> English: a growing long-term memory for DSH agents. Every turn recalls memories/mood/goals/reflections into context, every reply is written back, a night pass consolidates them into a memory tree, and the agent can speak up on its own. Python + SQLite only — no vector DB, no cloud.

## 它做了什么

| 能力 | 说明 |
|---|---|
| **每轮注入** | 用户消息进入第一步时调用 `memagent turn`，把长期记忆、钩子提示、情绪状态、输出风格、人格底色、活跃目标、最新内省、待问意图拼成一段上下文追加进请求，并明确标注「只在心里参考」 |
| **每轮回写** | 助手回复落定后调用 `memagent write`，把本轮用户/助手消息写入短期缓冲，等每日整理消费 |
| **每日整理** | 你写下「睡觉 / 晚安 / 睡了 / 去睡」时，该回合结束时自动跑 `daily`：筛选、抽取、写树、做梦、演化目标、生成内省、更新生长指标 |
| **主动开口** | 进程级定时器（默认 30 分钟）先跑 `pulse`，再对空闲的根会话取 `outbox`；取到开场白就用 `followup` 唤醒对话。静默时段 / 最小间隔 / 日限额 / 去重全部生效 |
| **自动归档** | `daily` 成功后把记忆目录压成 `memory-YYYY-MM-DD_HH-MM-SS.zip`，保留最近 40 份 |
| **模型环回桥** | 插件内起一个只监听 `127.0.0.1` 的 OpenAI 兼容端点，把 memagent 的模型调用转给 DSH **当前选择的模型**——不需要另外填 API Key |
| **`fish` 工具** | 受控读写她的记忆：召回、目标树、内省、生长指标、事实（写操作留痕可回滚）、牵挂、信念审核、参数、`daily`/`backup`/`pulse_every` |

## 依赖

- **Python 3.10+**（本机有 `python` 即可；Windows 上找不到时会自动尝试 DSH 的捆绑运行时）
- **DSH 0.2.0+**
- 不需要 Node 侧任何额外依赖——插件刻意**不 import 任何 `@deepseek-ai/*` 包**，避免宿主包双拷贝与版本漂移

## 安装

```sh
# 从 npm
dsh plugin --profile <profile> add dsh-memagent

# 或从 GitHub 源码
dsh plugin --profile <profile> add github:OWNER/dsh-memagent
```

桌面端也可以在 **Plugins → Add plugin** 里填 `dsh-memagent` 安装，然后重启 DSH。

装完在 **Plugins** 里确认出现 `dafeiyu` 一行，`fiberPhase: active`。

## 数据放在哪里

记忆数据刻意**不写进安装目录**（升级会丢）：

| 内容 | 默认位置 |
|---|---|
| 记忆库 | `~/.dsh/dafeiyu/mem.db`（Windows: `%USERPROFILE%\.dsh\dafeiyu\mem.db`） |
| 归档 zip | `~/.dsh/dafeiyu/backups/` |

两处都可以通过 `dbPath` / `archiveDir` 改。

> 这个数据库里是**你自己的对话与记忆**。`.gitignore` 与 npm `files` 都已排除它——发布包里没有记忆数据。

## 配置

全部有默认值，只在需要时覆盖。

| 字段 | 默认 | 说明 |
|---|---|---|
| `pythonPath` | `python` | Python 解释器；失败时自动尝试 DSH 捆绑运行时 |
| `cwd` | 包内 `memagent/` | `python -m memagent` 的工作目录 |
| `dbPath` | `~/.dsh/dafeiyu/mem.db` | 记忆库路径 |
| `turnEnabled` / `writeEnabled` | `true` | 注入 / 回写开关 |
| `proactiveEnabled` | `true` | 主动开口开关 |
| `pulseEveryMs` | `1800000` | 主动开口间隔（30 分钟）；运行中可用 `fish` 的 `pulse_every` 改（5–1440 分钟） |
| `timeoutMs` | `30000` | 单次子进程超时 |
| `toolEnabled` | `true` | `fish` 工具开关 |
| `bridgeEnabled` / `bridgeMaxTokens` | `true` / `8192` | 模型环回桥；显式配了 `llmBaseUrl` 时不启用 |
| `sleepKeywords` | `睡觉,晚安,睡了,去睡` | 触发 `daily` 的词 |
| `archiveSource` / `archiveDir` / `archiveKeep` | `memagent` / `backups` / `40` | 归档源目录、目标目录、保留份数 |
| `llmBackend` / `llmBaseUrl` / `llmApiKey` / `llmCheapModel` / `llmStrongModel` | 空 | 显式模型端点；留空则用环回桥 |

也可以直接改 profile 补丁：

```yaml
- id: dafeiyu
  name: dsh-memagent
  config:
    pulseEveryMs: 3600000
    archiveKeep: 20
```

## 行为边界

- **只对根会话生效**：子代理会话不注入也不回写，避免工作内容污染记忆。
- 她主动开口产生的消息**不当作**「用户说了什么」回写。
- 子进程失败（Python 缺失、超时）一律**静默降级**：本轮照常回复，只在日志里告警。
- `daily` **不在定时器里跑**，只由触发词或 `fish` 的 `daily` 执行；跑成功后归档一次。普通回写不触发归档。
- 模型不可用时 memagent 走离线桩：机制照常运行，语义功能（筛选/抽取/内省）返回空，属预期行为。

## 开发

```sh
node test/runner.test.mjs      # 纯模块单测
node test/plugin.smoke.mjs     # 接线冒烟（真实调用 memagent，用临时库）
```

两者都不碰真实记忆库。

## 许可

MIT
