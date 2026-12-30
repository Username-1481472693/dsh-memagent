"""存储骨架（阶段一~四扩展）。

- nodes / edges / turns：阶段一已有。
- hooks / hook_trigger_log：阶段二钩子层。
- affect_state / attention_focus / attention_residue：阶段三情绪/注意力层。
- node_versions / node_conflicts / dream_candidates / node_events：阶段四生命周期。
- params / param_history：阶段五系统层参数与调节日志（AI 调节可回滚）。
- goals / proactive_outbox：阶段六动机引擎（目标池 / 主动外呼发件箱）。
- reflections / growth_metrics：阶段七内省意识流 / 每日生长指标。
- nodes.type 扩展 self/interest（阶段六，旧库表重建迁移）。
- meta：schema 版本。
- 0.1.4（v11）：nodes 加 embedding_model / embedding_dim（语义检索向量元数据）与
  value_base（价值通道预计算基础分，先占位）；hook_trigger_log 加 created_at 索引
  （日志保洁按天删）；auto_vacuum=INCREMENTAL 并做一次 VACUUM 生效（删行能回收空间）。

幂等 init_db：新库走最新 schema；旧库自动补列迁移。
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

SCHEMA_VERSION = 11

DEFAULT_DB: Path = Path(__file__).resolve().parent / "mem.db"

NODE_TYPES = ("root", "trunk", "branch", "leaf", "self", "interest")
# 方案二目标树：休眠（dormant）入状态机；done/abandoned 永不复活
GOAL_STATUSES = ("pending", "active", "dormant", "done", "abandoned")
OUTBOX_STATUSES = ("pending", "sent", "ignored")
NODE_STATUSES = ("active", "superseded", "suppressed", "archived", "stale")
EDGE_TYPES = ("tree", "suppress", "hyper")  # 阶段一只使用 tree，其余预留
HOOK_TYPES = ("temp_intent", "reflex", "context_anchor", "negative")
# 状态语义约定（hooks.status 无 CHECK，人工审核使用的 pending_review 也在此列）
HOOK_STATUSES = ("active", "dormant", "disabled", "upgraded", "pending_review")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS nodes (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    type            TEXT NOT NULL CHECK (type IN ('root','trunk','branch','leaf','self','interest')),
    protect_level   INTEGER NOT NULL DEFAULT 3 CHECK (protect_level BETWEEN 0 AND 3),
    content         TEXT NOT NULL,
    embedding       TEXT,                -- 预留：向量表示，阶段一为 NULL
    embedding_model TEXT,                -- 0.1.4：向量对应的档位:模型名，换模型即失效
    embedding_dim   INTEGER,             -- 0.1.4：向量维度
    value_base      REAL NOT NULL DEFAULT 0,  -- 0.1.4：价值通道预计算基础分（占位，消费方随后接入）
    created_at      TEXT NOT NULL,
    last_access     TEXT,
    access_count    INTEGER NOT NULL DEFAULT 0,
    importance      REAL NOT NULL DEFAULT 0.5,
    emotion_arousal REAL NOT NULL DEFAULT 0.5,
    confidence      REAL NOT NULL DEFAULT 0.5,   -- 预留：0.5 表示中置信
    decay_lambda    REAL NOT NULL DEFAULT 0.05,
    retention       REAL NOT NULL DEFAULT 1.0,
    status          TEXT NOT NULL DEFAULT 'active'
                    CHECK (status IN ('active','superseded','suppressed','archived','stale')),
    version_chain   TEXT,                -- 预留：JSON 数组，阶段四启用
    expires_at      TEXT,                -- 预留：过期时间，阶段四启用
    pending_reconstruct INTEGER NOT NULL DEFAULT 0   -- 阶段四：待失真重构标记
);

CREATE TABLE IF NOT EXISTS edges (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id  INTEGER NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
    target_id  INTEGER NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
    edge_type  TEXT NOT NULL DEFAULT 'tree' CHECK (edge_type IN ('tree','suppress','hyper')),
    weight     REAL NOT NULL DEFAULT 1.0,
    status     TEXT NOT NULL DEFAULT 'active',   -- 阶段四：active/candidate
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_edges_source ON edges(source_id);
CREATE INDEX IF NOT EXISTS idx_edges_target ON edges(target_id);

CREATE TABLE IF NOT EXISTS turns (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id    TEXT NOT NULL,
    round_id      INTEGER,
    user_msg      TEXT NOT NULL,
    assistant_msg TEXT,
    timestamp     TEXT NOT NULL,
    day           TEXT NOT NULL,          -- 本地日期 YYYY-MM-DD，用于每日消费
    consumed_at   TEXT                    -- 阶段四整理消费标记；阶段一仅标记
);

CREATE INDEX IF NOT EXISTS idx_turns_day ON turns(day);
CREATE INDEX IF NOT EXISTS idx_turns_session ON turns(session_id);

-- 钩子层（阶段二）：四类统一存此表，type 区分；反射树用 parent_id 自引用。
CREATE TABLE IF NOT EXISTS hooks (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    hook_type           TEXT NOT NULL CHECK (hook_type IN ('temp_intent','reflex','context_anchor','negative')),
    pattern             TEXT NOT NULL,
    hint                TEXT,             -- 触发后注入的短提示 / 动作内容
    action              TEXT,             -- 负向钩子 = 'suppress'
    target_id           INTEGER,          -- 负向：压制目标节点/枝；情境锚：挂载干/超边
    recall_radius       REAL,             -- 情境锚召回半径
    cooldown_minutes    INTEGER,
    weight              REAL NOT NULL DEFAULT 0.3,
    status              TEXT NOT NULL DEFAULT 'active',  -- active/dormant/disabled/upgraded
    parent_id           INTEGER,          -- 反射树自引用
    is_implicit         INTEGER NOT NULL DEFAULT 0,      -- 隐式候选
    enabled             INTEGER NOT NULL DEFAULT 1,      -- 启用/停用（观察期）
    last_triggered_at   TEXT,
    trigger_count       INTEGER NOT NULL DEFAULT 0,
    adopted_count       INTEGER NOT NULL DEFAULT 0,
    ignored_count       INTEGER NOT NULL DEFAULT 0,
    expires_at          TEXT,
    created_at          TEXT NOT NULL,
    observation_period  TEXT
);

CREATE INDEX IF NOT EXISTS idx_hooks_type ON hooks(hook_type);
CREATE INDEX IF NOT EXISTS idx_hooks_created ON hooks(created_at);

-- 触发/压制日志：outcome=triggered|suppressed；reason=priority|cooldown|daily_cap...
CREATE TABLE IF NOT EXISTS hook_trigger_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    hook_id     INTEGER,
    query       TEXT,
    outcome     TEXT NOT NULL,
    reason      TEXT,
    detail      TEXT,
    created_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_htl_hook ON hook_trigger_log(hook_id);
CREATE INDEX IF NOT EXISTS idx_htl_outcome ON hook_trigger_log(outcome);
CREATE INDEX IF NOT EXISTS idx_htl_created ON hook_trigger_log(created_at);

-- 情绪/注意力（阶段三）：affect_state 追加历史，最新行=当前状态。
CREATE TABLE IF NOT EXISTS affect_state (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    valence            REAL NOT NULL DEFAULT 0.0,
    arousal            REAL NOT NULL DEFAULT 0.3,
    inertia_decay      REAL NOT NULL DEFAULT 0.85,
    parallel_tasks     INTEGER NOT NULL DEFAULT 1,
    context_occupancy  REAL NOT NULL DEFAULT 0.0,
    session_id         TEXT,
    round_id           INTEGER,
    created_at         TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_affect_created ON affect_state(created_at);

-- 聚焦计数（注意力→情绪回路）
CREATE TABLE IF NOT EXISTS attention_focus (
    node_id         INTEGER PRIMARY KEY REFERENCES nodes(id) ON DELETE CASCADE,
    focus_count     INTEGER NOT NULL DEFAULT 0,
    last_focused_at TEXT,
    tagged          INTEGER NOT NULL DEFAULT 0
);

-- 注意力残留（任务切换的临时检索加成，到期强制重置）
CREATE TABLE IF NOT EXISTS attention_residue (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    node_id    INTEGER NOT NULL,
    boost      REAL NOT NULL DEFAULT 1.5,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_residue_node ON attention_residue(node_id);

-- 版本链（阶段四）：新覆盖旧时旧版标 superseded，默认取最新，可回溯。
CREATE TABLE IF NOT EXISTS node_versions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    node_id     INTEGER NOT NULL,
    version_no  INTEGER NOT NULL DEFAULT 1,
    content     TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'superseded',   -- latest/superseded
    reason      TEXT,               -- initial/reconstruct/root_revise/merge
    amplitude   REAL,               -- 本次改写幅度 = 1 - sim(旧, 新)
    created_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_nv_node ON node_versions(node_id);

-- 冲突日志（阶段四）：判真伪结果落库，伪信息降权不删除。
CREATE TABLE IF NOT EXISTS node_conflicts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    node_a      INTEGER NOT NULL,
    node_b      INTEGER NOT NULL,
    verdict     TEXT NOT NULL,      -- winner: A/B/BOTH/NONE
    loser_id    INTEGER,
    detail      TEXT,
    created_at  TEXT NOT NULL
);

-- 随机激活候选（阶段四）：pending 不自动启用；负向钩子可自动启用。
CREATE TABLE IF NOT EXISTS dream_candidates (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    node_a      INTEGER NOT NULL,
    node_b      INTEGER NOT NULL,
    relation    TEXT,
    kind        TEXT NOT NULL,      -- hyper/hook
    hook_type   TEXT,
    status      TEXT NOT NULL DEFAULT 'pending',   -- pending/approved/rejected
    edge_id     INTEGER,
    hook_id     INTEGER,
    created_at  TEXT NOT NULL
);

-- 生命周期事件（阶段四落日志，阶段五回放用）
CREATE TABLE IF NOT EXISTS node_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    node_id     INTEGER NOT NULL,
    event       TEXT NOT NULL,      -- create/merge/forget/unforget/promote/archive/stale/root_revise...
    detail      TEXT,
    created_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ne_node ON node_events(node_id);

-- 系统层（阶段五）：可调参数 + 调节日志（AI 自主调节必须可回滚）
CREATE TABLE IF NOT EXISTS params (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS param_history (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    key        TEXT NOT NULL,
    old_value  TEXT,
    new_value  TEXT NOT NULL,
    reason     TEXT,
    source     TEXT NOT NULL,          -- manual/ai/rollback
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ph_key ON param_history(key);

-- 动机引擎（阶段六）：目标池
CREATE TABLE IF NOT EXISTS goals (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    content     TEXT NOT NULL,
    drive_level REAL NOT NULL DEFAULT 0.5 CHECK (drive_level BETWEEN 0.0 AND 1.0),
    status      TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending','active','done','abandoned')),
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_goals_status ON goals(status);

-- 主动外呼发件箱（阶段六）：pulse 生成的开场白，DSH 轮询取走
CREATE TABLE IF NOT EXISTS proactive_outbox (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    content    TEXT NOT NULL,
    goal_id    INTEGER,
    care_id    INTEGER,
    status     TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending','sent','ignored')),
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_outbox_status ON proactive_outbox(status);

-- 内省（阶段七）：意识流，source='daily'
CREATE TABLE IF NOT EXISTS reflections (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    content      TEXT NOT NULL,
    source       TEXT NOT NULL DEFAULT 'daily',
    metrics_json TEXT,
    created_at   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reflections_created ON reflections(created_at);

-- 生长指标（阶段七）：每天一行，day 唯一（同日重跑 upsert 覆盖）
CREATE TABLE IF NOT EXISTS growth_metrics (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    day             TEXT NOT NULL UNIQUE,
    node_count      INTEGER NOT NULL DEFAULT 0,
    node_active     INTEGER NOT NULL DEFAULT 0,
    node_new        INTEGER NOT NULL DEFAULT 0,
    self_node_count INTEGER NOT NULL DEFAULT 0,
    edge_new        INTEGER NOT NULL DEFAULT 0,
    hyperedge_count INTEGER NOT NULL DEFAULT 0,
    goal_active     INTEGER NOT NULL DEFAULT 0,
    goal_done       INTEGER NOT NULL DEFAULT 0,
    goal_abandoned  INTEGER NOT NULL DEFAULT 0,
    intent_used     INTEGER NOT NULL DEFAULT 0,
    avg_retention   REAL NOT NULL DEFAULT 0.0,
    created_at      TEXT NOT NULL
);

-- 确定性身份事实（对标补强）：fact_key 唯一、新值取代旧值；旧值进历史可回滚。
-- 设计借鉴 dsh-dafeiyu-life 的 fact_key 通道，但本地只做确定性取代+安全闸，
-- 不额外调模型（"零额外 AI 调用"）。
CREATE TABLE IF NOT EXISTS identity_facts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    fact_key    TEXT NOT NULL UNIQUE,
    value       TEXT NOT NULL,
    confidence  REAL NOT NULL DEFAULT 1.0,
    source      TEXT NOT NULL DEFAULT 'manual',   -- manual/rule/import
    superseded  INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fact_history (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    fact_key   TEXT NOT NULL,
    old_value  TEXT,
    new_value  TEXT NOT NULL,
    action     TEXT NOT NULL,          -- set/unset/rollback/import
    source     TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_fh_key ON fact_history(fact_key);

-- 意图队列（方案二·双模交互）：好奇心引擎/目标树产出，下次 turn 注入
CREATE TABLE IF NOT EXISTS intents (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    kind         TEXT NOT NULL CHECK (kind IN ('question','proposal','explore')),
    content      TEXT NOT NULL,
    source       TEXT NOT NULL,
    priority     REAL NOT NULL DEFAULT 0.5,
    status       TEXT NOT NULL DEFAULT 'pending'
                 CHECK (status IN ('pending','injected','done','dropped')),
    ref_goal_id  INTEGER,
    ref_node_ids TEXT,                 -- JSON 数组
    created_at   TEXT NOT NULL,
    injected_at  TEXT
);

CREATE INDEX IF NOT EXISTS idx_intents_status ON intents(status);

-- 牵挂账本（对标 astrbot care_threads）：有对象、有到期、有次数的惦记。
-- 主题脱敏写入、到期/命中自动 resolve。
CREATE TABLE IF NOT EXISTS care_threads (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    topic        TEXT NOT NULL,
    kind         TEXT NOT NULL DEFAULT 'general',
    salience     REAL NOT NULL DEFAULT 0.5,
    expires_at   TEXT,
    prompt_count INTEGER NOT NULL DEFAULT 0,
    ignored_count INTEGER NOT NULL DEFAULT 0,
    status       TEXT NOT NULL DEFAULT 'active'
                 CHECK (status IN ('active','resolved')),
    goal_id      INTEGER,
    created_at   TEXT NOT NULL,
    resolved_at  TEXT
);

CREATE INDEX IF NOT EXISTS idx_care_status ON care_threads(status);

-- 倒排索引：token -> 节点 + 词频（增量维护 + daily 全量重建兜底），替代 recall 全表扫描
-- v10 起带 tf 列（BM25 词频）；与本文件 _NODE_INDEX_TABLE_DDL 保持同步
CREATE TABLE IF NOT EXISTS node_index (
    token    TEXT NOT NULL,
    node_id  INTEGER NOT NULL,
    tf       INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (token, node_id)
) WITHOUT ROWID;

-- 0.1.2：召回反馈闭环——用户/助手对召回的节点表态（采纳/忽略/纠正），
-- 采纳会轻微提升 importance，忽略会轻微降权，纠正走版本链留痕。
CREATE TABLE IF NOT EXISTS recall_feedback (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    node_id    INTEGER NOT NULL,
    verdict    TEXT NOT NULL CHECK (verdict IN ('adopted','ignored','corrected')),
    detail     TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_rf_node ON recall_feedback(node_id);

-- 0.1.2：快照导入防重——每成功导入一行记录其内容指纹（不含自增 id），
-- merge 模式下同一行再次导入时直接跳过，避免同一快照重复导入导致数据翻倍。
CREATE TABLE IF NOT EXISTS import_dedup (
    table_name TEXT NOT NULL,
    row_hash   TEXT NOT NULL,
    new_id     INTEGER,
    created_at TEXT NOT NULL,
    PRIMARY KEY (table_name, row_hash)
);
"""

# 旧库补列：阶段一的 hooks 表已存在，CREATE TABLE IF NOT EXISTS 不会加列。
_HOOK_MIGRATION_COLUMNS = (
    ("hint", "TEXT"),
    ("target_id", "INTEGER"),
    ("parent_id", "INTEGER"),
    ("ignored_count", "INTEGER NOT NULL DEFAULT 0"),
    ("is_implicit", "INTEGER NOT NULL DEFAULT 0"),
    ("enabled", "INTEGER NOT NULL DEFAULT 1"),
)


def _migrate_hooks(conn: sqlite3.Connection) -> None:
    cols = {row[1] for row in conn.execute("PRAGMA table_info(hooks)")}
    for name, ddl in _HOOK_MIGRATION_COLUMNS:
        if name not in cols:
            conn.execute(f"ALTER TABLE hooks ADD COLUMN {name} {ddl}")


def _migrate_edges(conn: sqlite3.Connection) -> None:
    cols = {row[1] for row in conn.execute("PRAGMA table_info(edges)")}
    if "status" not in cols:
        conn.execute(
            "ALTER TABLE edges ADD COLUMN status TEXT NOT NULL DEFAULT 'active'")


def _migrate_nodes(conn: sqlite3.Connection) -> None:
    cols = {row[1] for row in conn.execute("PRAGMA table_info(nodes)")}
    if "pending_reconstruct" not in cols:
        conn.execute(
            "ALTER TABLE nodes ADD COLUMN "
            "pending_reconstruct INTEGER NOT NULL DEFAULT 0")


def _migrate_nodes_v11(conn: sqlite3.Connection) -> None:
    """0.1.4：nodes 加向量元数据列与价值基础分列（加列迁移，数据无损）。"""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(nodes)")}
    added = False
    for name, ddl in (("embedding_model", "TEXT"),
                      ("embedding_dim", "INTEGER"),
                      ("value_base", "REAL NOT NULL DEFAULT 0")):
        if name not in cols:
            conn.execute(f"ALTER TABLE nodes ADD COLUMN {name} {ddl}")
            if name == "value_base":
                added = True
    if added:
        # 旧库 value_base 列默认 0，需由 memory.backfill_value_base 一次性回填（recall 懒触发）
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES('value_base_pending', '1')")


def _migrate_autovacuum_v11(conn: sqlite3.Connection) -> None:
    """0.1.4：日志保洁会大量删行，SQLite 默认不把空间还给文件；切到
    incremental vacuum 并 VACUUM 一次生效。必须在事务外调用；只读介质/
    被其他进程占用等失败一律跳过（不影响功能，只是空间不回收）。"""
    try:
        if conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 2:
            return
        conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
        conn.execute("VACUUM")
    except sqlite3.Error:
        pass


def _migrate_turns(conn: sqlite3.Connection) -> None:
    """对标补强：turns.is_fictional（角色扮演/虚构回合不进记忆，adoptedLifeTurn 本地化）。"""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(turns)")}
    if "is_fictional" not in cols:
        conn.execute(
            "ALTER TABLE turns ADD COLUMN is_fictional INTEGER NOT NULL DEFAULT 0")


def _migrate_outbox(conn: sqlite3.Connection) -> None:
    """对标补强：proactive_outbox.content_hash（主动消息内容去重）。

    0.1.2：增加 rollback_json / rolled_back 两列——pulse 发出开场白时把被改动的
    目标 drive_level、牵挂 prompt_count/status/resolved_at 的「原值」快照存进
    rollback_json；唤醒失败调用 retry_outbox 时据此回滚（反复失败不会把牵挂
    提前推到 3 次 resolved、不会把目标 drive 反复清零）。
    """
    cols = {row[1] for row in conn.execute("PRAGMA table_info(proactive_outbox)")}
    if "content_hash" not in cols:
        conn.execute("ALTER TABLE proactive_outbox ADD COLUMN content_hash TEXT")
    if "rollback_json" not in cols:
        conn.execute("ALTER TABLE proactive_outbox ADD COLUMN rollback_json TEXT")
    if "rolled_back" not in cols:
        conn.execute("ALTER TABLE proactive_outbox ADD COLUMN rolled_back INTEGER NOT NULL DEFAULT 0")
    if "care_id" not in cols:
        conn.execute("ALTER TABLE proactive_outbox ADD COLUMN care_id INTEGER")


def _migrate_care(conn: sqlite3.Connection) -> None:
    """0.1.2：牵挂账本增加 ignored_count（连续被无视后自动降权，不再硬提醒到 3 次）。"""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(care_threads)")}
    if "ignored_count" not in cols:
        conn.execute(
            "ALTER TABLE care_threads ADD COLUMN ignored_count INTEGER NOT NULL DEFAULT 0")


# 阶段六：nodes.type 扩展 self/interest。SQLite 无法修改 CHECK，采用表重建迁移。
_NODES_TABLE_DDL = """
CREATE TABLE nodes (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    type            TEXT NOT NULL CHECK (type IN ('root','trunk','branch','leaf','self','interest')),
    protect_level   INTEGER NOT NULL DEFAULT 3 CHECK (protect_level BETWEEN 0 AND 3),
    content         TEXT NOT NULL,
    embedding       TEXT,
    embedding_model TEXT,
    embedding_dim   INTEGER,
    value_base      REAL NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL,
    last_access     TEXT,
    access_count    INTEGER NOT NULL DEFAULT 0,
    importance      REAL NOT NULL DEFAULT 0.5,
    emotion_arousal REAL NOT NULL DEFAULT 0.5,
    confidence      REAL NOT NULL DEFAULT 0.5,
    decay_lambda    REAL NOT NULL DEFAULT 0.05,
    retention       REAL NOT NULL DEFAULT 1.0,
    status          TEXT NOT NULL DEFAULT 'active'
                    CHECK (status IN ('active','superseded','suppressed','archived','stale')),
    version_chain   TEXT,
    expires_at      TEXT,
    pending_reconstruct INTEGER NOT NULL DEFAULT 0
)"""

_NODE_COPY_COLS = ("id", "type", "protect_level", "content", "embedding", "created_at",
                   "last_access", "access_count", "importance", "emotion_arousal",
                   "confidence", "decay_lambda", "retention", "status", "version_chain",
                   "expires_at", "pending_reconstruct", "embedding_model",
                   "embedding_dim", "value_base")


# 方案二目标树：goals.status 扩展 dormant + 新增 parent_id（表重建迁移 v9）
_GOALS_TABLE_DDL = """
CREATE TABLE goals (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    content     TEXT NOT NULL,
    drive_level REAL NOT NULL DEFAULT 0.5 CHECK (drive_level BETWEEN 0.0 AND 1.0),
    status      TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending','active','dormant','done','abandoned')),
    parent_id   INTEGER,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
)"""

_GOAL_COPY_COLS = ("id", "content", "drive_level", "status", "created_at", "updated_at")


def _migrate_goals_v9(conn: sqlite3.Connection) -> None:
    """旧库 goals 表重建：status 加 dormant、加 parent_id（数据无损）。

    与 nodes v7 相同的重建配方（建新表→拷贝→删旧→换名），事务外执行。
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='goals'").fetchone()
    if row is None or "'dormant'" in row[0]:
        return
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.execute("BEGIN")
        conn.execute("DROP TABLE IF EXISTS goals_new")
        conn.execute(_GOALS_TABLE_DDL.replace("CREATE TABLE goals",
                                              "CREATE TABLE goals_new"))
        cols = ",".join(_GOAL_COPY_COLS)
        conn.execute(f"INSERT INTO goals_new({cols}) SELECT {cols} FROM goals")
        conn.execute("DROP TABLE goals")
        conn.execute("ALTER TABLE goals_new RENAME TO goals")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


# 倒排索引 v10 表定义（迁移重建用；与 _SCHEMA 里的 CREATE TABLE 保持同步）
_NODE_INDEX_TABLE_DDL = """CREATE TABLE node_index (
    token    TEXT NOT NULL,
    node_id  INTEGER NOT NULL,
    tf       INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (token, node_id)
) WITHOUT ROWID"""


def _migrate_node_index_v10(conn: sqlite3.Connection) -> bool:
    """旧库 node_index 加 tf 列（表重建，数据无损；tf 先按 1 占位）。

    真实词频回填由 memory.rebuild_index 完成（db 层不能 import memory，
    否则 db <-> memory 循环导入）；迁移时写 meta 键 index_tf_pending=1，
    rebuild_index 完成后清 0。返回是否发生了迁移。
    """
    cols = {row[1] for row in conn.execute("PRAGMA table_info(node_index)")}
    if "tf" in cols:
        return False
    # 0.1.2：可能在 _ensure_schema 的写锁事务里被调用（已有事务），也可能被
    # 旧调用方单独调用（无事务）——只在自己开的事务里才负责 BEGIN/commit。
    own_tx = not conn.in_transaction
    if own_tx:
        conn.execute("BEGIN")
    try:
        conn.execute("DROP TABLE IF EXISTS node_index_new")
        conn.execute(_NODE_INDEX_TABLE_DDL.replace(
            "CREATE TABLE node_index", "CREATE TABLE node_index_new"))
        conn.execute("INSERT INTO node_index_new(token, node_id) "
                     "SELECT token, node_id FROM node_index")
        conn.execute("DROP TABLE node_index")
        conn.execute("ALTER TABLE node_index_new RENAME TO node_index")
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES('index_tf_pending', '1')")
        if own_tx:
            conn.commit()
        return True
    except Exception:
        if own_tx:
            conn.rollback()
        raise


def _migrate_nodes_v7(conn: sqlite3.Connection) -> None:
    """旧库 nodes 的 type CHECK 放开到 6 类（表重建，数据无损）。

    必须在事务外调用（PRAGMA foreign_keys 只能在事务外生效）。
    采用官方重建配方（建新表→拷贝→删旧→换名），避免 RENAME 旧表导致
    子表 FK 引用被改写为旧表名。
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='nodes'").fetchone()
    if row is None or "'self'" in row[0]:
        return  # 新库已含 self/interest，无需重建
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.execute("BEGIN")
        conn.execute("DROP TABLE IF EXISTS nodes_new")
        conn.execute(_NODES_TABLE_DDL.replace("CREATE TABLE nodes",
                                              "CREATE TABLE nodes_new"))
        # 只拷贝旧表实际存在的列（兼容不同年代 schema 的旧库）
        existing = {r[1] for r in conn.execute("PRAGMA table_info(nodes)")}
        copy_cols = [c for c in _NODE_COPY_COLS if c in existing]
        cols = ",".join(copy_cols)
        conn.execute(f"INSERT INTO nodes_new({cols}) SELECT {cols} FROM nodes")
        conn.execute("DROP TABLE nodes")
        conn.execute("ALTER TABLE nodes_new RENAME TO nodes")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


def connect(db_path: str | Path) -> sqlite3.Connection:
    """打开连接；开启外键与 Row 工厂。

    库文件为空/不存在时自动幂等初始化 schema——保证任何入口
    （recall/import/查看类命令）在全新库上都不会因缺表崩溃。
    """
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # DSH turn 与计划任务 daily/pulse 可能并发写同一库：容忍短暂锁
    conn.execute("PRAGMA busy_timeout = 5000")
    # 0.1.2：schema 初始化改为「串行化 + 完成后才可见」。
    # 旧实现只看 nodes 表是否存在，然后 executescript(_SCHEMA)（非原子，逐条
    # 自动提交）——全新库上两个进程同时首次连接时（插件启动时的 status 回填
    # 与第一轮 turn 很容易撞上），另一个进程看到 nodes 已建就跳过初始化，随后
    # 报 no such table；或者两个进程同时跑迁移/建索引，报 duplicate column。
    # 现在：先抢 BEGIN IMMEDIATE 写锁（busy_timeout 内等对方完成），再在锁内
    # 重新检查；建表/迁移全部在一个事务里完成，commit 之后别的连接才看得到表。
    _ensure_schema(conn)
    return conn


def _schema_ready(conn) -> bool:
    """建库/迁移完成的标记：schema_version 达标，且最后一张表已存在。"""
    try:
        row = conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'").fetchone()
    except sqlite3.OperationalError:
        return False
    if row is None or str(row[0]) != str(SCHEMA_VERSION):
        return False
    last = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='recall_feedback'"
    ).fetchone()
    if last is None:
        return False
    dedup = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='import_dedup'"
    ).fetchone()
    return dedup is not None


def _ensure_schema(conn) -> None:
    """0.1.2：串行、原子的 schema 初始化/迁移（详见 connect 的注释）。"""
    if _schema_ready(conn):
        return
    # 先确保库文件已创建并处于 WAL（并发读写友好；journal_mode 不能在事务里改）
    try:
        conn.execute("PRAGMA journal_mode = WAL")
    except sqlite3.OperationalError:
        pass
    deadline = time.monotonic() + 15.0
    while True:
        try:
            conn.execute("BEGIN IMMEDIATE")
            break
        except sqlite3.OperationalError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)
    try:
        # 拿到写锁后重新检查：可能别的连接刚刚完成了初始化
        if _schema_ready(conn):
            conn.rollback()
            return
        # executescript 会先隐式 commit 当前事务——所以建表不用它，逐条 execute
        for stmt in _SCHEMA.split(";"):
            if stmt.strip():
                conn.execute(stmt)
        _migrate_hooks(conn)
        _migrate_edges(conn)
        _migrate_nodes(conn)
        _migrate_turns(conn)
        _migrate_outbox(conn)
        _migrate_care(conn)
        _migrate_node_index_v10(conn)
        _migrate_nodes_v11(conn)
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    # 表重建迁移必须在事务外（PRAGMA foreign_keys 只能在事务外生效）
    _migrate_nodes_v7(conn)
    _migrate_goals_v9(conn)
    _migrate_autovacuum_v11(conn)


def _apply_schema(conn: sqlite3.Connection) -> None:
    """显式建表/迁移（幂等；供 init_db 调用）。"""
    _ensure_schema(conn)


def init_db(db_path: str | Path) -> bool:
    """幂等建表/迁移（connect 已自动初始化，此函数供显式 init 命令调用）。"""
    conn = connect(db_path)
    try:
        _ensure_schema(conn)
    finally:
        conn.close()
    return True
