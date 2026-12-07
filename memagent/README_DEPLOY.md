# 部署说明（DSH 外部挂接）

成长型记忆 Agent（memagent）：DSH 只负责对话与调工具；记忆 / 钩子 / 情绪 / 整理全部在外部
Python 包 + SQLite。DSH 通过 `python -m memagent ...`（子进程）调用，输出统一 JSON。

## 0. 目录与初始化

- 代码目录：本仓库的 `memagent\`；默认库文件 `memagent\mem.db`（可用 `--db` 指定）
- 首次初始化（可选：所有命令都会对空库自动幂等建库，`init` 只是显式入口）：

```cmd
python -m memagent init
```

- Python 运行时：任意 3.10+。本机无 PATH 时可使用 DSH 捆绑运行时：
  `%USERPROFILE%\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe`

## 1. 模型端点环境变量

默认 `stub`（离线桩，语义功能返回空、机制照常运行）；接入真实模型（OpenAI 兼容
`/chat/completions`）需设置：

| 变量 | 说明 | 示例 |
|---|---|---|
| `MEMAGENT_LLM_BACKEND` | `openai` 或 `stub`（默认 stub）；**任意非空值均按 OpenAI 兼容调用**（只有空/stub/offline 走离线桩） | `openai` |
| `MEMAGENT_LLM_BASE_URL` | 端点根（不含路径） | `https://api.example.com/v1` |
| `MEMAGENT_LLM_API_KEY` | 密钥 | `sk-...` |
| `MEMAGENT_LLM_CHEAP_MODEL` | 便宜模型（筛选/抽取/钩子/做梦/叶枝失真） | `gpt-4o-mini` |
| `MEMAGENT_LLM_STRONG_MODEL` | 强模型（根叙事修订/冲突真伪判定） | `gpt-4o` |
| `MEMAGENT_LLM_MODEL` | 兜底模型（未分设时两级共用） | `gpt-4o-mini` |

Windows 持久化（setx 后需重开终端 / 重启计划任务服务）：

```cmd
setx MEMAGENT_LLM_BACKEND openai
setx MEMAGENT_LLM_BASE_URL "https://api.example.com/v1"
setx MEMAGENT_LLM_API_KEY "sk-xxxx"
setx MEMAGENT_LLM_CHEAP_MODEL "gpt-4o-mini"
setx MEMAGENT_LLM_STRONG_MODEL "gpt-4o"
```

环境变量在首次模型调用时惰性读取：CLI 子进程每次全新进程无影响；若在长驻进程中
内嵌调用，`setx` 后需调用 `llm.reset_backends()` 才会重新读取。

## 2. DSH 每轮调用（turn → 生成 → write）

DSH 每轮：先调 `turn` 拿全上下文要素，拼进 Prompt 生成，再调 `write` 回写短期缓冲。

```python
import json, subprocess

PY = "python"                       # 或捆绑运行时全路径
CWD = r"C:\memagent"

def run(args):
    return subprocess.run([PY, "-m", "memagent", *args], cwd=CWD,
                          capture_output=True, text=True, encoding="utf-8",
                          timeout=60)

# 1) 轮次入口：一次拿全 记忆 / 钩子注入 / 输出调制 / 情绪状态 / 人格底色 / 目标 / 内省
user_msg = "我下周要去上海出差"
data = json.loads(run(["turn", "--query", user_msg,
                       "--context-occupancy", "0.5"]).stdout)

mem_text  = "\n".join(m["content"] for m in data["memories"])
hint_text = "\n".join(i.get("hint") or "" for i in data["injections"])
style     = data["output_params"]
fuzzy     = style.get("qualifier") or ""
persona   = data.get("seed_bias") or {}
goals     = data.get("active_goals") or []
refl      = data.get("latest_reflection") or {}
goal_text = "；".join(g["content"] for g in goals)
prompt = (
    f"【你的人格】你是{persona.get('name', '记忆助手')}，"
    f"秉持{('、'.join(persona.get('values', [])) or '真诚')}。\n"
    f"【记忆】\n{mem_text}\n"
    f"【提示】\n{hint_text}\n"
    f"【你正在想】{refl.get('content', '') if refl else ''}\n"
    f"【你惦记的目标】{goal_text}\n"
    f"【输出风格】tone={style['tone']} verbosity={style['verbosity']} "
    f"directness={style['directness']} detail={style['detail_level']}\n"
    f"{fuzzy}\n"
    f"【用户】\n{user_msg}"
)
# ...把 prompt 交给 DSH 生成 reply...

# 2) 回写短期缓冲（当日整理会消费）
session_id = "dsh-session-1"
run(["write", "--session", session_id,
     "--user", user_msg, "--assistant", reply])     # --user 与 --query 等价
```

要点：必须 `text=True, encoding="utf-8"`（中文安全；CLI 已强制 stdout/stderr 走
UTF-8）；`turn` 返回
`{memories, injections, output_params(tone/verbosity/directness/detail_level/qualifier),
state, attention, low_confidence, suppressions, triggers, tagged,
seed_bias{name,values,voice}, active_goals[{id,content,drive_level,status} 至多5条],
latest_reflection{content,created_at}|null, pending_intents[...],
inject_truncated(bool), inject_chars(int)}`；
`low_confidence=True` 时 qualifier 非空，建议原样注入以提示"记忆模糊、仅供参考"；
`active_goals` 为空时为 `[]`，`latest_reflection` 无记录时为 `null`；
`pending_intents` 是好奇心引擎/目标树产出的"她想问的事"（按优先级取前
intent_inject_count 条，取走即标记 injected），DSH 应在回复中自然带出
（"我最近一直在想……"），一次性念头不接也行；
`memories` 受 `inject_char_budget` 字符预算约束（超出截断，inject_truncated=true）。
角色扮演/虚构回合用 `write --session S --user U --fictional` 回写，不参与每日整理。

## 3. 每日整理（daily，23:59）

Windows 计划任务（管理员终端执行一次）：

```cmd
schtasks /Create /TN "MemAgentDaily" /SC DAILY /ST 23:59 /TR "cmd /c cd /d C:\memagent && python -m memagent daily >> C:\memagent\memagent\daily.log 2>&1"
```

- `python` 不在 PATH 时，把 `python` 换成捆绑运行时全路径
- 手动跑一次验证：`python -m memagent daily`
- 摘要 JSON 含：`filter / entries / write_tree / seed / reconstruct / conflicts /
  suppress_edges / promoted / pruned / dream / goals / reflection / metrics /
  consumed / expired`，以及阶段四/补强新增的 `backfilled_days`（往日漏整理的兜底天数）、
  `retention_refreshed`（冷节点衰减刷新数）、`residue_cleared`（过期残留清理数）、
  `hooks_hygiene`（钩子休眠/判定/升级结果）、`index_rebuilt`（倒排索引重建条数）、
  `curiosity`（好奇心引擎：张力数+生成意图）、`care_sweep`（牵挂到期/命中扫尾）、
  `belief`（内省信念候选，人工审核）、`intents_dropped`（超期意图清理）、
  `backup`（每日快照备份路径）；任一步失败时返回
  `{"error": "...", "step": "..."}` 且未消费 turn 保留、下次重试
- 往日错过的 turn（如 23:59 任务因关机没跑）会在下一次 daily 自动兜底整理，
  不会滞留丢失
- 每日整理后自动导出全量快照到 `backups/snapshot-YYYY-MM-DD.json`，
  保留最近 `backup_keep_days` 天（含记忆树/钩子/参数/事实/目标/牵挂/意图），
  可用 `import` 命令随时恢复
- 想跳过做梦：`python -m memagent daily --no-dream`
- 日志追加在 `memagent\daily.log`，可定期查看或清空

## 4. 动机引擎：主动开口（pulse + outbox 轮询）

Agent 有「目标池」（drive 渴望度），`daily` 会演化目标（+0.05 / 判 done / 生成新目标 /
高驱未决自动放弃）；`pulse` 在 drive>0.8 时结合 目标 + 最新内省 + 近期记忆 + 人格语气，
生成一句带上下文的主动开场白，DSH 轮询取走主动发话。

1) 周期脉搏（每 30 分钟，Windows 计划任务，管理员终端执行一次）：

```cmd
schtasks /Create /TN "MemAgentPulse" /SC MINUTE /MO 30 /TR "cmd /c cd /d C:\memagent && python -m memagent pulse >> C:\memagent\memagent\pulse.log 2>&1"
```

2) DSH 轮询取话（对话空闲时调 `outbox fetch`）：

```python
msg = json.loads(run(["outbox", "fetch"]).stdout)
if msg.get("status") == "sent":
    proactive_opener = msg["content"]   # 作为新一轮对话的“用户”输入交给 DSH
```

- `pulse` 输出：`{"status":"pulsed", outbox_id, content, goal_id, care_id, evidence}`
  （触发后目标 drive 回落 0.6、牵挂提醒计数 +1，防连发）或
  `{"status":"silent","reason":...}`；reason 可能为 `quiet_hours`（静默时段）/
  `recent_conversation`（刚聊过不打扰）/`daily_cap`/`min_gap`/`dedup`（相同开场白
  不重复）/`nothing_pressing`（没有值得开口的事）/`empty_opener`
- 选题优先级：**到期牵挂 > 高显著性牵挂 > 高驱目标**——`care add` 记的"惦记"
  优先于目标池开口；所有门控走可调参数（`pulse_*` 系列），AI 可调但必须走
  `params set` 留痕
- `outbox fetch`：有 pending → 取最早一条并标记 `sent`；无 → `{"status":"empty"}`
- 钩子生命周期由 `daily` 自动维护（阶段四接线）：长期不触发的钩子降权/休眠；
  临时意图由便宜模型判定保留（默认保守保留），触发 ≥3 次自动升级为反射钩子
  （反射树 parent_id 指向原临时意图）；DSH 可在每轮后用
  `hook feedback <id> --adopted|--ignored` 回传采纳反馈
- 调试三件套：`goal list`（目标池+drive_level）、`reflection show`（内省意识流）、
  `growth show`（每日生长指标）
- 人格种子可调：`params set seed '{"values": ["真诚","好奇","体贴"], ...}'`
  （走调节日志，`params rollback seed` 一键回滚）

## 5. CLI 速查

| 命令 | 用途 |
|---|---|
| `init` | 建库（幂等，其实所有命令都会自动建库） |
| `turn --query "..." [--context-occupancy 0.5]` | 每轮入口（自动初始化，含人格/目标/内省/意图） |
| `daily [--no-dream]` | 每日整理：筛选/抽取/写树/种子/重构/冲突/升格/修剪/做梦/好奇心/目标/内省/指标/备份 |
| `write --session S --user U [--assistant A] [--fictional]` | 回写短期缓冲（--fictional 角色扮演回合不进记忆） |
| `pulse` | 脉搏：打扰门控 → 牵挂/目标选题 → 生成主动开场白入箱 |
| `outbox fetch` | 轮询取主动开场白（pending→sent） |
| `goal list [--status S]` / `goal tree` | 目标池 + drive_level / 嵌套目标树视图 |
| `reflection show [--limit N]` | 内省意识流 |
| `growth show [--days N]` | 每日生长指标（intent_used 为真实注入计数） |
| `fact list` / `fact set <key> <value> [--confidence F]` / `fact unset <key>` / `fact rollback <key>` / `fact history [<key>]` | 确定性身份事实：同 key 新值取代旧值、疑问句拒绝、留痕可回滚 |
| `intent list [--status S]` | 意图队列（好奇心引擎/目标树产出，turn 注入） |
| `care list [--status S]` / `care add --topic T [--expires ISO\|--days N] [--salience F] [--goal ID]` / `care resolve <id>` | 牵挂账本：有对象有到期的惦记，pulse 优先开口、对话命中自动落地 |
| `belief list [--status S]` / `belief approve <id>` / `belief reject <id>` | 内省信念候选人工审核（过审成为自我节点，防止 LLM 反思写错反哺行为） |
| `recall "查询"` / `consume [--day D]` | 基础读写（recall 走倒排索引，daily 自动重建兜底） |
| `hooks` / `hook show|create|enable|disable|trigger|weight|expires|approve|reject` | 钩子查看/操作/人工审核 |
| `hook feedback <id> --adopted\|--ignored` | 钩子采纳/忽略反馈（权重闭环，DSH 判断后回传） |
| `nodes` / `node show <id> [--versions]` | 树查看 |
| `forget <node_id> [--subtree]` / `unforget <node_id> [--subtree]` | 定向遗忘（根/主干/自我节点受保护，不可遗忘） |
| `affect` / `logs` / `conflicts` / `dreams` | 状态与日志 |
| `params show|set|history|rollback` | 参数与种子调节 + 回滚（AI 调节必须走 set 留痕；数值/JSON/时间值写入前校验） |
| `replay node <id> [--subtree]` | 演化时间线回放 |
| `export [--out f.json]` / `import f.json [--mode merge|replace]` | 快照导入导出（含记忆树/钩子/参数/事实/目标/牵挂/意图；import 可导入全新库；replace 只清空快照范围内的表；参数导入写调节日志可回滚） |

所有命令输出均为 JSON（错误也输出 `{"error": ...}` 并返回非零退出码）；加全局
`--db PATH` 可指向自定义库文件（子命令前/后均可写）。
