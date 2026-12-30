"""阶段二：钩子层。

四类钩子（统一存 hooks 表，hook_type 区分）：
- temp_intent     临时意图：默认 7 天，触发注入短提示，AI 判断是否保留。
- reflex          反射：独立反射树（parent_id 自引用），匹配情境→动作，不删只降权。
- context_anchor  情境锚：挂 target_id（干/超边），带 recall_radius，触发后拉出记忆簇。
- negative        负向：action='suppress'，压低 target_id 的检索分，不调出内容。

机制（匹配/冷却/优先级/权重反馈/升级/休眠/单日上限）全部纯规则；
语义判断（候选识别、保留判断、隐式启用）走 llm.cheap_call。
"""

from __future__ import annotations

from datetime import datetime, timedelta

from . import db, llm
from .db import DEFAULT_DB
from .memory import similarity

# ---- 规格默认参数（第八节）----
IMPLICIT_INITIAL_WEIGHT = 0.3
DAILY_HOOK_CAP = 5
UPGRADE_MIN_TRIGGER_COUNT = 3
TEMP_INTENT_DEFAULT_DAYS = 7
WEIGHT_FEEDBACK_STEP = 0.05
WEIGHT_MIN = 0.0
WEIGHT_MAX = 1.0
COOLDOWN_DEFAULT_MINUTES = 30
SLEEP_WEIGHT_THRESHOLD = 0.1
SLEEP_IDLE_DAYS = 30
SLEEP_DECAY_FACTOR = 0.5
SUPPRESS_FACTOR = 0.3
MATCH_THRESHOLD = 0.5

# 优先级：数字越小越优先（负向是效果，不参与正向择优）
PRIORITY = {"temp_intent": 0, "reflex": 1, "context_anchor": 2, "negative": 3}


class DailyCapExceeded(ValueError):
    """单日新建钩子超上限，转人工审核（候选已入库为 pending_review）。"""

    def __init__(self, message: str, pending_hook_id: int | None = None):
        super().__init__(message)
        self.pending_hook_id = pending_hook_id


# --------------------------------------------------------------------------- 时间
def _now() -> datetime:
    return datetime.now()


def _now_iso() -> str:
    return _now().isoformat(timespec="seconds")


def _day_of(dt: datetime | None = None) -> str:
    return (dt or _now()).strftime("%Y-%m-%d")


def _parse_dt(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def _sort_ts(s: str | None) -> float:
    dt = _parse_dt(s)
    return dt.timestamp() if dt else 0.0


def _log(conn, hook_id, query, outcome, reason=None, detail=None) -> None:
    conn.execute(
        "INSERT INTO hook_trigger_log(hook_id, query, outcome, reason, detail, created_at) "
        "VALUES (?,?,?,?,?,?)",
        (hook_id, query, outcome, reason, detail, _now_iso()),
    )


# --------------------------------------------------------------------- 匹配（规则）
def _compose_text(query: str, context: list[str] | None) -> str:
    parts = [query or ""]
    if context:
        parts.extend(str(x) for x in context if x)
    return " ".join(parts)


def _matches(pattern: str, text: str, threshold: float = MATCH_THRESHOLD) -> bool:
    """规则匹配：pattern 在 text 中的 token 覆盖率达标，或原样包含。"""
    if not pattern or not text:
        return False
    if similarity(pattern, text) >= threshold:
        return True
    return pattern.strip() in text


# --------------------------------------------------------------------- 创建/枚举
def create_hook(hook_type: str, pattern: str, hint: str | None = None,
                target_id: int | None = None, recall_radius: float | None = None,
                cooldown_minutes: int | None = None,   # None → 读参数 cooldown_minutes
                expires_at: str | None = None, parent_id: int | None = None,
                is_implicit: bool = False, weight: float | None = None,
                enabled: bool = True, db_path=DEFAULT_DB) -> int:
    """显式创建钩子（含单日新建上限）。超限抛 DailyCapExceeded（转人工审核）。"""
    if hook_type not in db.HOOK_TYPES:
        raise ValueError(f"hook_type 必须是 {db.HOOK_TYPES}")
    if not pattern or not str(pattern).strip():
        raise ValueError("pattern 不能为空")
    if hook_type == "negative" and target_id is None:
        raise ValueError("负向钩子必须提供 target_id")
    if target_id is not None:
        from . import memory as _memory
        if _memory.get_node(int(target_id), db_path=db_path) is None:
            raise ValueError(f"target_id #{target_id} 节点不存在")

    if weight is None:
        weight = IMPLICIT_INITIAL_WEIGHT if is_implicit else 1.0
    weight = max(WEIGHT_MIN, min(WEIGHT_MAX, float(weight)))

    if cooldown_minutes is None:
        from . import system as _sys
        cooldown_minutes = _sys.get_param_int("cooldown_minutes",
                                              COOLDOWN_DEFAULT_MINUTES, db_path=db_path)

    conn = db.connect(db_path)
    try:
        today = _day_of()
        created_today = conn.execute(
            "SELECT COUNT(*) FROM hooks WHERE substr(created_at,1,10)=? "
            "AND status != 'pending_review'", (today,)).fetchone()[0]
        capped = created_today >= DAILY_HOOK_CAP

        if expires_at is None and hook_type == "temp_intent":
            from . import system as _sys
            days = _sys.get_param_int("temp_intent_days", TEMP_INTENT_DEFAULT_DAYS,
                                      db_path=db_path)
            expires_at = (_now() + timedelta(days=days)).isoformat(timespec="seconds")

        status = "pending_review" if capped else "active"
        enabled_flag = 0 if capped else (1 if enabled else 0)
        cur = conn.execute(
            "INSERT INTO hooks(hook_type, pattern, hint, action, target_id, recall_radius, "
            "cooldown_minutes, weight, status, parent_id, is_implicit, enabled, "
            "expires_at, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (hook_type, pattern.strip(), hint,
             "suppress" if hook_type == "negative" else None,
             target_id, recall_radius, cooldown_minutes, weight,
             status, parent_id, 1 if is_implicit else 0, enabled_flag,
             expires_at, _now_iso()),
        )
        if capped:
            _log(conn, cur.lastrowid, None, "suppressed", "daily_cap",
                 f"当日已建 {created_today} 条，上限 {DAILY_HOOK_CAP}，候选转人工审核")
            conn.commit()
            raise DailyCapExceeded(
                f"单日新建钩子已达上限 {DAILY_HOOK_CAP}，需人工审核",
                pending_hook_id=cur.lastrowid)
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def list_hooks(hook_type: str | None = None, status: str | None = None,
               enabled: bool | None = None, db_path=DEFAULT_DB) -> list[dict]:
    sql = "SELECT * FROM hooks"
    conds, args = [], []
    if hook_type:
        conds.append("hook_type=?"); args.append(hook_type)
    if status:
        conds.append("status=?"); args.append(status)
    if enabled is not None:
        conds.append("enabled=?"); args.append(1 if enabled else 0)
    if conds:
        sql += " WHERE " + " AND ".join(conds)
    sql += " ORDER BY id"
    conn = db.connect(db_path)
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def set_enabled(hook_id: int, enabled: bool, db_path=DEFAULT_DB) -> dict:
    """手动/观察期结束启用或停用钩子。"""
    conn = db.connect(db_path)
    try:
        row = conn.execute("SELECT * FROM hooks WHERE id=?", (hook_id,)).fetchone()
        if row is None:
            raise ValueError(f"hook #{hook_id} 不存在")
        conn.execute("UPDATE hooks SET enabled=? WHERE id=?",
                     (1 if enabled else 0, hook_id))
        conn.commit()
        return dict(conn.execute("SELECT * FROM hooks WHERE id=?", (hook_id,)).fetchone())
    finally:
        conn.close()


def create_implicit_candidate(hook_type: str, pattern: str, hint: str | None = None,
                              target_id: int | None = None,
                              recall_radius: float | None = None,
                              expires_at: str | None = None,
                              db_path=DEFAULT_DB) -> int:
    """隐式候选：初始权重 0.3、默认停用（观察期），待 AI 判断启用。"""
    return create_hook(hook_type, pattern, hint=hint, target_id=target_id,
                       recall_radius=recall_radius, expires_at=expires_at,
                       is_implicit=True, weight=IMPLICIT_INITIAL_WEIGHT,
                       enabled=False, db_path=db_path)


# ----------------------------------------------------------------- 匹配/触发/优先级
def match_hooks(query: str, context: list[str] | None = None,
                now: datetime | None = None, threshold: float | None = None,
                db_path=DEFAULT_DB) -> list[dict]:
    """规则匹配：启用+active+未过期，返回按优先级排序的候选钩子。"""
    now = now or _now()
    if threshold is None:
        from . import system as _sys
        threshold = _sys.get_param_float("match_threshold", MATCH_THRESHOLD,
                                         db_path=db_path)
    text = _compose_text(query, context)
    conn = db.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT * FROM hooks WHERE enabled=1 AND status='active'").fetchall()
        out = []
        for r in rows:
            exp = _parse_dt(r["expires_at"])
            if exp is not None and exp <= now:
                continue
            if not _matches(r["pattern"], text, threshold):
                continue
            out.append(dict(r))
        out.sort(key=lambda h: (PRIORITY.get(h["hook_type"], 9),
                                -h["weight"], _sort_ts(h["last_triggered_at"])))
        return out
    finally:
        conn.close()


def _mark_triggered(conn, hook_id: int, now: datetime) -> None:
    conn.execute(
        "UPDATE hooks SET last_triggered_at=?, trigger_count=trigger_count+1 WHERE id=?",
        (now.isoformat(timespec="seconds"), hook_id))


def apply_hooks(query: str, context: list[str] | None = None,
                now: datetime | None = None, db_path=DEFAULT_DB) -> dict:
    """每轮钩子生效：匹配→冷过滤→正向按优先级取 1 个→负向全部抑制→写日志。"""
    now = now or _now()
    matched = match_hooks(query, context, now=now, db_path=db_path)
    conn = db.connect(db_path)
    try:
        injections: list[dict] = []
        suppressions: list[dict] = []
        triggered: list[int] = []
        suppressed_log: list[dict] = []

        eligible: list[dict] = []
        for h in matched:
            last = _parse_dt(h["last_triggered_at"])
            cd = h["cooldown_minutes"]
            if last is not None and cd is not None and (now - last) < timedelta(minutes=cd):
                suppressed_log.append({"hook_id": h["id"], "reason": "cooldown"})
                _log(conn, h["id"], query, "suppressed", "cooldown")
                continue
            eligible.append(h)

        positives = [h for h in eligible if h["hook_type"] != "negative"]
        negatives = [h for h in eligible if h["hook_type"] == "negative"]

        if positives:
            positives.sort(key=lambda h: (PRIORITY.get(h["hook_type"], 9),
                                          -h["weight"], _sort_ts(h["last_triggered_at"])))
            chosen = positives[0]
            for h in positives[1:]:
                suppressed_log.append({"hook_id": h["id"], "reason": "priority"})
                _log(conn, h["id"], query, "suppressed", "priority",
                     f"被更高优先级 hook#{chosen['id']}({chosen['hook_type']}) 压制")
            _mark_triggered(conn, chosen["id"], now)
            _log(conn, chosen["id"], query, "triggered", "priority")
            triggered.append(chosen["id"])
            injections.append({
                "hook_id": chosen["id"], "hook_type": chosen["hook_type"],
                "hint": chosen["hint"], "recall_radius": chosen["recall_radius"],
                "target_id": chosen["target_id"], "weight": chosen["weight"],
            })

        for h in negatives:
            _mark_triggered(conn, h["id"], now)
            _log(conn, h["id"], query, "triggered", "suppress")
            triggered.append(h["id"])
            if h["target_id"] is not None:
                suppressions.append({
                    "hook_id": h["id"], "target_id": h["target_id"],
                    "factor": SUPPRESS_FACTOR,
                })

        conn.commit()
        return {
            "injections": injections,
            "suppressions": suppressions,
            "triggered": triggered,
            "suppressed_log": suppressed_log,
        }
    finally:
        conn.close()


# --------------------------------------------------------------------- 反馈/升级
def record_feedback(hook_id: int, adopted: bool, db_path=DEFAULT_DB) -> dict:
    """采纳/忽略 → 权重 ±step（clamp [0,1]），计数器 ±1。"""
    conn = db.connect(db_path)
    try:
        row = conn.execute("SELECT * FROM hooks WHERE id=?", (hook_id,)).fetchone()
        if row is None:
            raise ValueError(f"hook #{hook_id} 不存在")
        step = WEIGHT_FEEDBACK_STEP if adopted else -WEIGHT_FEEDBACK_STEP
        new_w = max(WEIGHT_MIN, min(WEIGHT_MAX, row["weight"] + step))
        conn.execute(
            "UPDATE hooks SET weight=?, adopted_count=adopted_count+?, "
            "ignored_count=ignored_count+? WHERE id=?",
            (new_w, 1 if adopted else 0, 0 if adopted else 1, hook_id))
        _log(conn, hook_id, None, "feedback", "adopted" if adopted else "ignored",
             f"weight {row['weight']:.3f} -> {new_w:.3f}")
        conn.commit()
        return dict(conn.execute("SELECT * FROM hooks WHERE id=?", (hook_id,)).fetchone())
    finally:
        conn.close()


def judge_temp_intent_keep(hook_id: int, context: str | list[str] | None = None,
                           db_path=DEFAULT_DB) -> bool:
    """临时意图触发后：便宜模型判断是否保留（空/失败时保守保留）。"""
    conn = db.connect(db_path)
    try:
        row = conn.execute("SELECT * FROM hooks WHERE id=?", (hook_id,)).fetchone()
    finally:
        conn.close()
    if row is None or row["hook_type"] != "temp_intent":
        return False
    ctx = context if isinstance(context, str) else " ".join(context or [])
    prompt = (
        "判断一个临时意图钩子是否仍应保留。\n"
        f"钩子内容：{row['pattern']}\n触发提示：{row['hint'] or ''}\n"
        f"最近情境：{ctx}\n触发次数：{row['trigger_count']}\n只回答 KEEP 或 DROP。"
    )
    try:
        ans = llm.cheap_call(prompt).strip().upper()
    except llm.BudgetExceeded:
        raise  # 0.1.2：daily 墙钟预算耗尽必须让 run_daily 失败，不能静默降级
    except llm.LLMError:
        return True
    if not ans:
        return True  # stub/空响应：保守保留（与 LLMError 一致）
    # 保守语义：只有明确出现 DROP（且无 KEEP）才丢弃；无关文本一律保留
    keep = ("KEEP" in ans) or ("DROP" not in ans)
    conn = db.connect(db_path)
    try:
        _log(conn, hook_id, ctx, "judged", "keep" if keep else "drop")
        conn.commit()
    finally:
        conn.close()
    return keep


def maybe_upgrade_temp_intent(hook_id: int, db_path=DEFAULT_DB) -> int | None:
    """触发次数 ≥ 阈值 → 升级为反射钩子；临时意图标 upgraded。返回新 reflex id。

    反射树：新 reflex 的 parent_id 指向原 temp_intent，形成升级谱系。
    """
    conn = db.connect(db_path)
    try:
        row = conn.execute("SELECT * FROM hooks WHERE id=?", (hook_id,)).fetchone()
        if (row is None or row["hook_type"] != "temp_intent"
                or row["status"] != "active" or not row["enabled"]
                or row["trigger_count"] < UPGRADE_MIN_TRIGGER_COUNT):
            return None
        cur = conn.execute(
            "INSERT INTO hooks(hook_type, pattern, hint, weight, status, enabled, "
            "parent_id, created_at) "
            "VALUES ('reflex', ?, ?, ?, 'active', 1, ?, ?)",
            (row["pattern"], row["hint"], row["weight"], row["id"], _now_iso()))
        new_id = cur.lastrowid
        conn.execute("UPDATE hooks SET status='upgraded' WHERE id=?", (hook_id,))
        _log(conn, hook_id, None, "upgraded", "temp->reflex", f"new reflex #{new_id}")
        _log(conn, new_id, None, "created", "upgraded_from", f"from temp #{hook_id}")
        conn.commit()
        return new_id
    finally:
        conn.close()


# --------------------------------------------------------------------- 休眠降权
def decay_and_sleep(now: datetime | None = None, db_path=DEFAULT_DB) -> list[int]:
    """长期不触发 → 权重衰减；权重<0.1 且 30 天未触发 → 休眠。返回休眠 hook_id。"""
    now = now or _now()
    slept: list[int] = []
    conn = db.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT * FROM hooks WHERE status='active' AND enabled=1").fetchall()
        from . import system as _sys
        decay = _sys.get_param_float("sleep_decay_factor", SLEEP_DECAY_FACTOR,
                                     db_path=db_path)
        for r in rows:
            last = _parse_dt(r["last_triggered_at"]) or _parse_dt(r["created_at"])
            if last is None:
                continue
            idle_days = (now - last).total_seconds() / 86400.0
            if idle_days <= SLEEP_IDLE_DAYS:
                continue
            new_w = r["weight"] * decay
            if new_w < SLEEP_WEIGHT_THRESHOLD:
                conn.execute("UPDATE hooks SET weight=?, status='dormant' WHERE id=?",
                             (new_w, r["id"]))
                _log(conn, r["id"], None, "dormant", "idle",
                     f"idle {idle_days:.1f}d, weight {r['weight']:.3f}->{new_w:.3f}")
                slept.append(r["id"])
            else:
                conn.execute("UPDATE hooks SET weight=? WHERE id=?", (new_w, r["id"]))
        conn.commit()
        return slept
    finally:
        conn.close()
