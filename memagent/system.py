"""阶段五：系统层（调试接口 / 回放 / 安全阀 / 导入导出）。

模块1（当前范围）：params/param_history 参数体系（get/adjust/rollback）+ 查看类查询。
模块2：手动操作 + 触发日志补记；模块3：回放时间线 + 导入导出。

安全阀约定：任何参数调节（manual/ai）必须经 adjust_param 写调节日志；
rollback_param 一键回滚到上一版，回滚本身也写日志。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timedelta

from . import db, llm
from .db import DEFAULT_DB

# ---- 可调参数注册表（默认值 = 各模块当前常量）----
DEFAULT_MODULATE_MAP = {
    "high_arousal": 0.7,
    "low_arousal": 0.3,
    "high_valence": 0.3,
    "low_valence": -0.3,
    "high_occupancy": 0.8,
}

PARAM_SPECS = {
    "temp_intent_days":   {"default": "7",   "desc": "临时意图钩子默认天数"},
    "match_threshold":    {"default": "0.5", "desc": "反射/钩子匹配阈值"},
    "cluster_radius":     {"default": "1",   "desc": "情境锚召回半径缺省"},
    "sleep_decay_factor": {"default": "0.5", "desc": "钩子降权衰减系数"},
    "cooldown_minutes":   {"default": "30",  "desc": "钩子默认冷却分钟"},
    "modulate_map":       {"default": json.dumps(DEFAULT_MODULATE_MAP),
                           "desc": "输出调制映射表(JSON)"},
    "seed":               {"default": "{}", "desc": "人格种子(JSON)：values/interests/voice"},
    "drive_abandon_days": {"default": "30", "desc": "drive 饱和放弃天数"},
    # ---- 对标补强新增（全部可调可回滚）----
    "inject_char_budget": {"default": "800", "desc": "turn 记忆注入字符预算（超出截断）"},
    "intent_inject_count": {"default": "2", "desc": "turn 注入意图条数"},
    "intent_daily_cap": {"default": "3", "desc": "好奇心引擎每日生成意图上限"},
    "intent_keep_days": {"default": "7", "desc": "已注入意图保留天数（超期 dropped）"},
    "pulse_quiet_start": {"default": "23:00", "desc": "脉搏静默时段开始 HH:MM"},
    "pulse_quiet_end": {"default": "08:00", "desc": "脉搏静默时段结束 HH:MM"},
    "pulse_min_gap_minutes": {"default": "180", "desc": "两次主动开口最小间隔(分钟)"},
    "pulse_daily_cap": {"default": "3", "desc": "每日主动开口上限"},
    "pulse_recent_turn_gate_minutes": {"default": "60",
                                       "desc": "用户近 N 分钟内刚聊过则不开口"},
    "pulse_dedup_days": {"default": "7", "desc": "相同开场白 N 天内不重复"},
    "backup_keep_days": {"default": "7", "desc": "每日快照备份保留天数"},
    "goal_dormant_days": {"default": "14", "desc": "低驱目标 N 天未更新转休眠"},
    "goal_dormant_drive": {"default": "0.3", "desc": "转休眠的 drive 上限"},
    "belief_daily_cap": {"default": "1", "desc": "每日信念候选上限（人工审核）"},
    # ---- 0.1.2：混合检索参数正式注册（此前只被 memory.py 用内联默认读取，
    #      params show 看不到、无范围校验；现在与 UI / AI 调参白名单对齐）----
    "recall_limit_max": {"default": "8", "desc": "每轮召回总条数上限（含当日对话席位）"},
    "recall_turn_slots": {
        "default": json.dumps({"low": 1, "med": 2, "high": 3, "default": 2},
                              ensure_ascii=False),
        "desc": "当日原始对话固定席位(JSON)：low/med/high/default 各 0~10"},
    "rrf_k": {"default": "60", "desc": "RRF 平滑常数（调大→名次差距影响变小）"},
    "rrf_w_lex": {"default": "0.5", "desc": "词面通道权重（0~1）"},
    "rrf_w_value": {"default": "0.5", "desc": "价值通道权重（0~1）"},
    "bm25_k1": {"default": "1.2", "desc": "BM25 词频饱和速度"},
    "bm25_b": {"default": "0.75", "desc": "BM25 文档长度归一（0~1）"},
}

VALID_SOURCES = ("manual", "ai")

# 需要合法 JSON（对象）的参数键 / 需要数值的参数键（写入前校验，防脏值入库）
_JSON_PARAM_KEYS = ("modulate_map", "seed", "recall_turn_slots")
_NUMERIC_PARAM_KEYS = ("temp_intent_days", "match_threshold", "cluster_radius",
                       "sleep_decay_factor", "cooldown_minutes",
                       "drive_abandon_days", "inject_char_budget",
                       "intent_inject_count", "intent_daily_cap", "intent_keep_days",
                       "pulse_min_gap_minutes", "pulse_daily_cap",
                       "pulse_recent_turn_gate_minutes", "pulse_dedup_days",
                       "backup_keep_days", "goal_dormant_days", "goal_dormant_drive",
                       "belief_daily_cap", "recall_limit_max", "rrf_k",
                       "rrf_w_lex", "rrf_w_value", "bm25_k1", "bm25_b")
_TIME_PARAM_KEYS = ("pulse_quiet_start", "pulse_quiet_end")
# 数值键的合法范围（闭区间）——防止 AI 把冷却调成负数等绕过安全阀
_NUMERIC_RANGES = {
    "temp_intent_days": (1, 365),
    "match_threshold": (0.0, 1.0),
    "cluster_radius": (0, 10),
    "sleep_decay_factor": (0.0, 1.0),
    "cooldown_minutes": (0, 7 * 24 * 60),
    "drive_abandon_days": (1, 3650),
    "inject_char_budget": (100, 10000),
    "intent_inject_count": (1, 5),
    "intent_daily_cap": (0, 10),
    "intent_keep_days": (1, 90),
    "pulse_min_gap_minutes": (0, 7 * 24 * 60),
    "pulse_daily_cap": (0, 10),
    "pulse_recent_turn_gate_minutes": (0, 7 * 24 * 60),
    "pulse_dedup_days": (0, 90),
    "backup_keep_days": (1, 365),
    "goal_dormant_days": (1, 365),
    "goal_dormant_drive": (0.0, 1.0),
    "belief_daily_cap": (0, 5),
    "recall_limit_max": (1, 20),
    "rrf_k": (1, 1000),
    "rrf_w_lex": (0.0, 1.0),
    "rrf_w_value": (0.0, 1.0),
    "bm25_k1": (0.0, 5.0),
    "bm25_b": (0.0, 1.0),
}


def _now_iso(now: datetime | None = None) -> str:
    return (now or datetime.now()).isoformat(timespec="seconds")


def _parse_ts(s: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(str(s))
    except (ValueError, TypeError):
        return None


def validate_param_value(key: str, value: str) -> str:
    """校验参数值并返回规范化字符串；非法值抛 ValueError。"""
    if key == "recall_turn_slots":
        try:
            data = json.loads(value)
        except ValueError:
            raise ValueError(f"参数 {key} 需要合法 JSON 值") from None
        if not isinstance(data, dict):
            raise ValueError(f"参数 {key} 需要 JSON 对象（dict）")
        for slot in ("low", "med", "high", "default"):
            if slot in data:
                v = data[slot]
                if isinstance(v, bool) or not isinstance(v, int):
                    raise ValueError(f"{key}.{slot} 必须是整数")
                if not (0 <= v <= 10):
                    raise ValueError(f"{key}.{slot} 必须在 0~10 之间")
        return value
    if key in _JSON_PARAM_KEYS:
        try:
            data = json.loads(value)
        except ValueError:
            raise ValueError(f"参数 {key} 需要合法 JSON 值") from None
        if not isinstance(data, dict):
            raise ValueError(f"参数 {key} 需要 JSON 对象（dict）")
    elif key in _NUMERIC_PARAM_KEYS:
        try:
            v = float(value)
        except ValueError:
            raise ValueError(f"参数 {key} 需要数值") from None
        lo, hi = _NUMERIC_RANGES[key]
        if not (lo <= v <= hi):
            raise ValueError(f"参数 {key} 必须在 {lo}~{hi} 之间")
    elif key in _TIME_PARAM_KEYS:
        try:
            datetime.strptime(str(value), "%H:%M")
        except ValueError:
            raise ValueError(f"参数 {key} 需要 HH:MM 格式") from None
    return value


# ----------------------------------------------------------------------- 参数
def get_param(key: str, default=None, db_path=DEFAULT_DB) -> str:
    """当前参数值；未设置/库未初始化时返回传入 default 或注册表出厂默认。"""
    try:
        conn = db.connect(db_path)
        try:
            row = conn.execute("SELECT value FROM params WHERE key=?", (key,)).fetchone()
            if row is not None:
                return str(row["value"])
        finally:
            conn.close()
    except sqlite3.OperationalError:
        pass  # 库未初始化（无 params 表）→ 视为未设置，回退默认
    if default is not None:
        return str(default)
    return str(PARAM_SPECS.get(key, {}).get("default", ""))


def set_param_raw(key: str, value: str, db_path=DEFAULT_DB) -> None:
    """运行态键（如 _last_query，非可调参数）：直接 upsert，不写调节日志。

    adjust_param 是「调节参数」的安全阀通道；运行态键走这里避免历史表膨胀。
    """
    conn = db.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO params(key, value, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
            "updated_at=excluded.updated_at",
            (key, str(value), _now_iso()))
        conn.commit()
    finally:
        conn.close()


def get_param_float(key: str, default: float | None = None,
                    db_path=DEFAULT_DB) -> float:
    spec = PARAM_SPECS.get(key, {})
    fallback = default if default is not None else float(spec.get("default", 0.5))
    try:
        return float(get_param(key, db_path=db_path))
    except ValueError:
        return fallback


def get_param_int(key: str, default: int | None = None, db_path=DEFAULT_DB) -> int:
    spec = PARAM_SPECS.get(key, {})
    fallback = default if default is not None else int(float(spec.get("default", 0)))
    try:
        return int(float(get_param(key, db_path=db_path)))
    except ValueError:
        return fallback


def get_param_json(key: str, default=None, db_path=DEFAULT_DB):
    if default is None:
        fallback = json.loads(PARAM_SPECS.get(key, {}).get("default", "{}"))
    else:
        fallback = default
    try:
        return json.loads(get_param(key, db_path=db_path))
    except (json.JSONDecodeError, TypeError):
        return fallback


def adjust_param(key: str, value, reason: str = "", source: str = "manual",
                 db_path=DEFAULT_DB) -> dict:
    """调节参数：必须写调节日志（理由/旧值/新值/来源），可 rollback 回滚。"""
    if source not in VALID_SOURCES:
        raise ValueError(f"source 必须是 {VALID_SOURCES}")
    old = get_param(key, db_path=db_path)
    new = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    new = validate_param_value(key, new)
    conn = db.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO param_history(key, old_value, new_value, reason, source, "
            "created_at) VALUES (?,?,?,?,?,?)",
            (key, old, new, reason, source, _now_iso()))
        conn.execute(
            "INSERT INTO params(key, value, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
            "updated_at=excluded.updated_at",
            (key, new, _now_iso()))
        conn.commit()
    finally:
        conn.close()
    return {"key": key, "old_value": old, "new_value": new, "source": source}


def rollback_param(key: str, db_path=DEFAULT_DB) -> dict:
    """一键回滚：撤销最近一次实际调节（回滚日志不参与版本链，防震荡）。

    连续回滚可以一路退回到出厂默认（set A → set B → 回滚 → 回滚 = A → 默认）。
    """
    conn = db.connect(db_path)
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM param_history WHERE key=? ORDER BY id DESC",
            (key,)).fetchall()]
        entries = [r for r in rows if r["source"] != "rollback"]
        if not entries:
            raise ValueError(f"参数 {key} 无调节历史，无法回滚")
        current = get_param(key, db_path=db_path)
        # 定位「当前值 = new_value 的最新实际调节」，取其前一条实际调节
        anchor = next((i for i, r in enumerate(entries)
                       if r["new_value"] == current), None)
        if anchor is None:
            anchor = 0
        target = entries[anchor + 1]["new_value"] if anchor + 1 < len(entries) \
            else str(PARAM_SPECS.get(key, {}).get("default", ""))
        conn.execute(
            "INSERT INTO param_history(key, old_value, new_value, reason, source, "
            "created_at) VALUES (?,?,?,?,?,?)",
            (key, current, target, "rollback", "rollback", _now_iso()))
        conn.execute(
            "INSERT INTO params(key, value, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
            "updated_at=excluded.updated_at",
            (key, target, _now_iso()))
        conn.commit()
    finally:
        conn.close()
    return {"key": key, "old_value": current, "new_value": target}


def param_history(key: str | None = None, limit: int = 50,
                  db_path=DEFAULT_DB) -> list[dict]:
    sql = "SELECT * FROM param_history"
    args: list = []
    if key:
        sql += " WHERE key=?"
        args.append(key)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(int(limit))
    conn = db.connect(db_path)
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def list_params(db_path=DEFAULT_DB) -> list[dict]:
    return [{"key": k, "value": get_param(k, db_path=db_path),
             "default": s["default"], "desc": s["desc"]}
            for k, s in PARAM_SPECS.items()]


def status_report(db_path=DEFAULT_DB) -> dict:
    """只读健康状态（插件页「状态概览」与整理触发器判断用）。

    库未初始化时不抛错：counts 归零、meta 为空。"""
    conn = db.connect(db_path)
    try:
        try:
            meta = {r["key"]: r["value"] for r in conn.execute(
                "SELECT key, value FROM meta")}
        except sqlite3.OperationalError:
            meta = {}
        counts = {}
        for t in ("nodes", "turns", "edges", "hooks", "goals", "identity_facts",
                  "intents", "care_threads", "reflections"):
            try:
                counts[t] = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            except sqlite3.OperationalError:
                counts[t] = 0
        today = datetime.now().strftime("%Y-%m-%d")
        try:
            turns_today = conn.execute(
                "SELECT COUNT(*) FROM turns WHERE day=?", (today,)).fetchone()[0]
            unconsumed_today = conn.execute(
                "SELECT COUNT(*) FROM turns WHERE day=? AND consumed_at IS NULL",
                (today,)).fetchone()[0]
            last_turn = conn.execute(
                "SELECT timestamp FROM turns ORDER BY id DESC LIMIT 1").fetchone()
        except sqlite3.OperationalError:
            turns_today = unconsumed_today = 0
            last_turn = None
    finally:
        conn.close()
    return {
        "schema_version": int(meta.get("schema_version", 0) or 0),
        "index_tf_pending": int(meta.get("index_tf_pending", 0) or 0),
        "last_daily": meta.get("last_daily"),
        "counts": counts,
        "turns_today": turns_today,
        "unconsumed_today": unconsumed_today,
        "last_turn_at": last_turn["timestamp"] if last_turn else None,
        "db_path": str(db_path),
    }


# ----------------------------------------------------------------- 确定性身份事实
# 对标 dsh-dafeiyu-life 的 fact_key 通道，批判性改造：
# - 本地只做确定性取代 + 安全闸，零额外模型调用（学其"确定性底座"）；
# - 疑问句/占位值拒绝写入（学其"安全闸"）；历史留痕可回滚（复用参数回滚思想）。
_QUESTION_MARKERS = ("什么", "啥", "哪个", "哪种", "多少", "谁", "哪里", "怎么",
                     "为什么", "何时", "几时", "？", "?")


def _fact_gate(fact_key: str, value: str) -> None:
    """事实写入安全闸：空值/疑问句/占位值一律拒绝（防 LLM 把疑问误当事实）。"""
    key = str(fact_key or "").strip()
    val = str(value or "").strip()
    if not key or not val:
        raise ValueError("fact_key 与 value 都不能为空")
    if any(m in val for m in _QUESTION_MARKERS):
        raise ValueError(f"事实值疑似疑问句/占位值，拒绝写入: {val[:30]}")


def set_fact(fact_key: str, value: str, source: str = "manual",
             confidence: float = 1.0, db_path=DEFAULT_DB) -> dict:
    """确定性事实写入：同 key 新值取代旧值（旧值完整保留在 fact_history，可回滚）。"""
    _fact_gate(fact_key, value)
    confidence = max(0.0, min(1.0, float(confidence)))
    key = str(fact_key).strip()
    val = str(value).strip()
    ts = _now_iso()
    conn = db.connect(db_path)
    try:
        row = conn.execute("SELECT * FROM identity_facts WHERE fact_key=?",
                           (key,)).fetchone()
        old_v = row["value"] if row else None
        conn.execute(
            "INSERT INTO fact_history(fact_key, old_value, new_value, action, source, "
            "created_at) VALUES (?,?,?,?,?,?)",
            (key, old_v, val, "set", source, ts))
        conn.execute(
            "INSERT INTO identity_facts(fact_key, value, confidence, source, superseded, "
            "created_at, updated_at) VALUES (?,?,?,?,0,?,?) "
            "ON CONFLICT(fact_key) DO UPDATE SET value=excluded.value, "
            "confidence=excluded.confidence, source=excluded.source, superseded=0, "
            "updated_at=excluded.updated_at",
            (key, val, confidence, source, ts, ts))
        conn.commit()
    finally:
        conn.close()
    return {"fact_key": key, "value": val, "old_value": old_v}


def unset_fact(fact_key: str, db_path=DEFAULT_DB) -> dict:
    """删除事实（审计保留在 fact_history，可回滚）。"""
    key = str(fact_key).strip()
    conn = db.connect(db_path)
    try:
        row = conn.execute("SELECT * FROM identity_facts WHERE fact_key=?",
                           (key,)).fetchone()
        if row is None:
            raise ValueError(f"事实 {key} 不存在")
        conn.execute(
            "INSERT INTO fact_history(fact_key, old_value, new_value, action, source, "
            "created_at) VALUES (?,?,?,?,?,?)",
            (key, row["value"], "", "unset", "manual", _now_iso()))
        conn.execute("DELETE FROM identity_facts WHERE fact_key=?", (key,))
        conn.commit()
    finally:
        conn.close()
    return {"fact_key": key, "unset": True}


def rollback_fact(fact_key: str, db_path=DEFAULT_DB) -> dict:
    """回滚到上一版事实（历史里最近一条 set 的 old_value；无更早版本则恢复为 unset）。"""
    key = str(fact_key).strip()
    conn = db.connect(db_path)
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM fact_history WHERE fact_key=? ORDER BY id DESC",
            (key,)).fetchall()]
        sets = [r for r in rows if r["action"] == "set"]
        if not sets:
            raise ValueError(f"事实 {key} 无 set 历史，无法回滚")
        target = sets[0]["old_value"]
        if target is None:
            conn.execute("DELETE FROM identity_facts WHERE fact_key=?", (key,))
            conn.execute(
                "INSERT INTO fact_history(fact_key, old_value, new_value, action, source, "
                "created_at) VALUES (?,?,?,?,?,?)",
                (key, sets[0]["new_value"], "", "rollback", "manual", _now_iso()))
            conn.commit()
            return {"fact_key": key, "rolled_back_to": None}
        _fact_gate(key, target)
        conn.execute(
            "INSERT INTO identity_facts(fact_key, value, confidence, source, superseded, "
            "created_at, updated_at) VALUES (?,?,?,?,0,?,?) "
            "ON CONFLICT(fact_key) DO UPDATE SET value=excluded.value, "
            "confidence=excluded.confidence, source=excluded.source, superseded=0, "
            "updated_at=excluded.updated_at",
            (key, target, 1.0, "rollback", _now_iso(), _now_iso()))
        conn.execute(
            "INSERT INTO fact_history(fact_key, old_value, new_value, action, source, "
            "created_at) VALUES (?,?,?,?,?,?)",
            (key, sets[0]["new_value"], target, "rollback", "manual", _now_iso()))
        conn.commit()
    finally:
        conn.close()
    return {"fact_key": key, "rolled_back_to": target}


def list_facts(db_path=DEFAULT_DB) -> list[dict]:
    """当前生效的事实（superseded=0），供 turn 注入确定性底座。"""
    conn = db.connect(db_path)
    try:
        return [dict(r) for r in conn.execute(
            "SELECT fact_key, value, confidence, source, updated_at FROM identity_facts "
            "WHERE superseded=0 ORDER BY fact_key").fetchall()]
    finally:
        conn.close()


def fact_history(fact_key: str | None = None, limit: int = 50,
                 db_path=DEFAULT_DB) -> list[dict]:
    sql = "SELECT * FROM fact_history"
    args: list = []
    if fact_key:
        sql += " WHERE fact_key=?"
        args.append(fact_key)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(int(limit))
    conn = db.connect(db_path)
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


# ----------------------------------------------------------------- 意图队列（方案二）
def add_intent(kind: str, content: str, source: str = "manual",
               priority: float = 0.5, ref_goal_id: int | None = None,
               ref_node_ids: list[int] | None = None, db_path=DEFAULT_DB) -> int | None:
    """写入意图队列；超单日上限返回 None（安全阀：自主产物有限额）。"""
    if kind not in ("question", "proposal", "explore"):
        raise ValueError("intent kind 必须是 question/proposal/explore")
    if not str(content).strip():
        raise ValueError("意图内容不能为空")
    cap = int(get_param_int("intent_daily_cap", 3, db_path=db_path))
    day = datetime.now().strftime("%Y-%m-%d")
    conn = db.connect(db_path)
    try:
        made = conn.execute(
            "SELECT COUNT(*) FROM intents WHERE substr(created_at,1,10)=?", (day,)
        ).fetchone()[0]
        if made >= cap:
            return None
        cur = conn.execute(
            "INSERT INTO intents(kind, content, source, priority, status, ref_goal_id, "
            "ref_node_ids, created_at) VALUES (?,?,?,?,'pending',?,?,?)",
            (kind, str(content).strip(), source, max(0.0, min(1.0, float(priority))),
             ref_goal_id, json.dumps(ref_node_ids or []), _now_iso()))
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def list_intents(status: str | None = None, db_path=DEFAULT_DB) -> list[dict]:
    sql = "SELECT * FROM intents"
    args: list = []
    if status:
        sql += " WHERE status=?"
        args.append(status)
    sql += " ORDER BY id DESC"
    conn = db.connect(db_path)
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def take_pending_intents(limit: int = 2, db_path=DEFAULT_DB) -> list[dict]:
    """turn 注入：按优先级取 pending 意图并标记 injected。"""
    conn = db.connect(db_path)
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM intents WHERE status='pending' "
            "ORDER BY priority DESC, id ASC LIMIT ?", (int(limit),)).fetchall()]
        if not rows:
            return []
        ids = [r["id"] for r in rows]
        ph = ",".join("?" * len(ids))
        conn.execute(
            f"UPDATE intents SET status='injected', injected_at=? WHERE id IN ({ph})",
            [_now_iso()] + ids)
        conn.commit()
        return [{"id": r["id"], "kind": r["kind"], "content": r["content"],
                 "source": r["source"], "priority": r["priority"],
                 "ref_goal_id": r["ref_goal_id"],
                 "ref_node_ids": json.loads(r["ref_node_ids"] or "[]")}
                for r in rows]
    finally:
        conn.close()


def drop_stale_intents(days: int = 7, db_path=DEFAULT_DB) -> int:
    """已注入超过 N 天的意图 → dropped（队列不无限堆积）。"""
    cutoff = (datetime.now() - timedelta(days=int(days))).isoformat(timespec="seconds")
    conn = db.connect(db_path)
    try:
        cur = conn.execute(
            "UPDATE intents SET status='dropped' WHERE status='injected' "
            "AND injected_at IS NOT NULL AND injected_at < ?", (cutoff,))
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


# ----------------------------------------------------------------- 牵挂账本（对标 care_threads）
def add_care(topic: str, kind: str = "general", salience: float = 0.5,
             expires_at: str | None = None, goal_id: int | None = None,
             db_path=DEFAULT_DB) -> dict:
    """记一笔惦记：有对象、有到期、有次数；主题建议脱敏（本地不强制）。"""
    topic = str(topic or "").strip()
    if not topic:
        raise ValueError("牵挂主题不能为空")
    if expires_at is not None:
        try:
            datetime.fromisoformat(str(expires_at))
        except ValueError:
            raise ValueError("expires 需要 ISO 日期时间") from None
    conn = db.connect(db_path)
    try:
        cur = conn.execute(
            "INSERT INTO care_threads(topic, kind, salience, expires_at, goal_id, "
            "created_at) VALUES (?,?,?,?,?,?)",
            (topic, kind, max(0.0, min(1.0, float(salience))), expires_at,
             goal_id, _now_iso()))
        conn.commit()
        return dict(conn.execute("SELECT * FROM care_threads WHERE id=?",
                                 (cur.lastrowid,)).fetchone())
    finally:
        conn.close()


def list_care(status: str | None = None, db_path=DEFAULT_DB) -> list[dict]:
    sql = "SELECT * FROM care_threads"
    args: list = []
    if status:
        sql += " WHERE status=?"
        args.append(status)
    sql += " ORDER BY salience DESC, id ASC"
    conn = db.connect(db_path)
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def resolve_care(care_id: int, db_path=DEFAULT_DB) -> dict:
    """牵挂落地（用户已回应/话题出现）→ resolved。"""
    conn = db.connect(db_path)
    try:
        row = conn.execute("SELECT * FROM care_threads WHERE id=?", (care_id,)).fetchone()
        if row is None:
            raise ValueError(f"牵挂 #{care_id} 不存在")
        conn.execute("UPDATE care_threads SET status='resolved', resolved_at=? WHERE id=?",
                     (_now_iso(), care_id))
        conn.commit()
        return dict(conn.execute("SELECT * FROM care_threads WHERE id=?",
                                 (care_id,)).fetchone())
    finally:
        conn.close()


# ----------------------------------------------------------------- 信念回灌（课程记忆，人工审核）
# 对标 astrbot「课程记忆」但必须过 pending_review——其踩坑 #16：
# LLM 反思会把事实记反并反哺行为，故候选一律人工确认后才成为自我节点。
def propose_belief(content: str, db_path=DEFAULT_DB) -> int | None:
    """内省产出候选信念（每日上限，pending 审核）。返回候选 id 或 None。"""
    content = str(content or "").strip()
    if not content:
        return None
    cap = int(get_param_int("belief_daily_cap", 1, db_path=db_path))
    day = datetime.now().strftime("%Y-%m-%d")
    conn = db.connect(db_path)
    try:
        made = conn.execute(
            "SELECT COUNT(*) FROM dream_candidates WHERE kind='belief' "
            "AND substr(created_at,1,10)=?", (day,)).fetchone()[0]
        if made >= cap:
            return None
        dup = conn.execute(
            "SELECT id FROM dream_candidates WHERE kind='belief' AND status='pending' "
            "AND relation=?", (content,)).fetchone()
        if dup:
            return None
        cur = conn.execute(
            "INSERT INTO dream_candidates(node_a, node_b, relation, kind, status, "
            "created_at) VALUES (0, 0, ?, 'belief', 'pending', ?)",
            (content, _now_iso()))
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def list_beliefs(status: str | None = None, db_path=DEFAULT_DB) -> list[dict]:
    sql = "SELECT * FROM dream_candidates WHERE kind='belief'"
    args: list = []
    if status:
        sql += " AND status=?"
        args.append(status)
    sql += " ORDER BY id DESC"
    conn = db.connect(db_path)
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def approve_belief(cand_id: int, db_path=DEFAULT_DB) -> dict:
    """人工确认信念 → 生成 self 节点（protect1），候选标 approved。"""
    from . import memory as _memory
    conn = db.connect(db_path)
    try:
        row = conn.execute(
            "SELECT * FROM dream_candidates WHERE id=? AND kind='belief'",
            (cand_id,)).fetchone()
        if row is None:
            raise ValueError(f"信念候选 #{cand_id} 不存在")
        if row["status"] != "pending":
            raise ValueError(f"信念候选 #{cand_id} 已处理（{row['status']}）")
        nid = _memory.add_node("self", row["relation"], protect_level=1,
                               importance=0.7, confidence=0.7, db_path=db_path)
        conn.execute(
            "UPDATE dream_candidates SET status='approved', node_a=? WHERE id=?",
            (nid, cand_id))
        conn.commit()
    finally:
        conn.close()
    return {"candidate_id": cand_id, "node_id": nid}


def reject_belief(cand_id: int, db_path=DEFAULT_DB) -> dict:
    conn = db.connect(db_path)
    try:
        row = conn.execute(
            "SELECT * FROM dream_candidates WHERE id=? AND kind='belief'",
            (cand_id,)).fetchone()
        if row is None:
            raise ValueError(f"信念候选 #{cand_id} 不存在")
        if row["status"] != "pending":
            raise ValueError(f"信念候选 #{cand_id} 已处理（{row['status']}）")
        conn.execute("UPDATE dream_candidates SET status='rejected' WHERE id=?",
                     (cand_id,))
        conn.commit()
    finally:
        conn.close()
    return {"candidate_id": cand_id, "rejected": True}


# ------------------------------------------------------------------- 手动操作
def set_hook_weight(hook_id: int, weight: float, db_path=DEFAULT_DB) -> dict:
    """手动调钩子权重（clamp [0,1]），返回更新后钩子。"""
    conn = db.connect(db_path)
    try:
        row = conn.execute("SELECT * FROM hooks WHERE id=?", (hook_id,)).fetchone()
        if row is None:
            raise ValueError(f"hook #{hook_id} 不存在")
        new_w = max(0.0, min(1.0, float(weight)))
        conn.execute("UPDATE hooks SET weight=? WHERE id=?", (new_w, hook_id))
        conn.commit()
        return dict(conn.execute("SELECT * FROM hooks WHERE id=?", (hook_id,)).fetchone())
    finally:
        conn.close()


def set_hook_expires(hook_id: int, expires_at: str, db_path=DEFAULT_DB) -> dict:
    """改钩子到期时间（ISO 字符串），返回更新后钩子。"""
    try:
        datetime.fromisoformat(str(expires_at))
    except ValueError:
        raise ValueError("expires 需要 ISO 日期时间（如 2026-12-01T23:59:00）") from None
    conn = db.connect(db_path)
    try:
        row = conn.execute("SELECT * FROM hooks WHERE id=?", (hook_id,)).fetchone()
        if row is None:
            raise ValueError(f"hook #{hook_id} 不存在")
        conn.execute("UPDATE hooks SET expires_at=? WHERE id=?", (expires_at, hook_id))
        conn.commit()
        return dict(conn.execute("SELECT * FROM hooks WHERE id=?", (hook_id,)).fetchone())
    finally:
        conn.close()


def trigger_hook(hook_id: int, query: str = "", db_path=DEFAULT_DB) -> dict:
    """手动触发钩子：绕过匹配与冷却，直接执行动作，记 reason='manual'。

    安全阀：disabled / 未启用的钩子拒绝手动触发（防止绕过观察期停用）。
    """
    from . import hooks as _hooks
    conn = db.connect(db_path)
    try:
        row = conn.execute("SELECT * FROM hooks WHERE id=?", (hook_id,)).fetchone()
        if row is None:
            raise ValueError(f"hook #{hook_id} 不存在")
        h = dict(row)
        if h["status"] == "disabled" or not h["enabled"]:
            raise ValueError(f"hook #{hook_id} 已停用（status={h['status']}, "
                             f"enabled={h['enabled']}），不可手动触发")
        _hooks._mark_triggered(conn, hook_id, datetime.now())
        _hooks._log(conn, hook_id, query, "triggered", "manual")
        injections, suppressions = [], []
        if h["hook_type"] == "negative" and h.get("target_id") is not None:
            suppressions.append({"hook_id": hook_id, "target_id": h["target_id"],
                                 "factor": _hooks.SUPPRESS_FACTOR})
        elif h["hook_type"] in ("temp_intent", "reflex", "context_anchor"):
            injections.append({
                "hook_id": hook_id, "hook_type": h["hook_type"], "hint": h["hint"],
                "recall_radius": h["recall_radius"], "target_id": h["target_id"],
                "weight": h["weight"],
            })
        conn.commit()
        return {"triggered": [hook_id], "injections": injections,
                "suppressions": suppressions}
    finally:
        conn.close()


def approve_hook(hook_id: int, db_path=DEFAULT_DB) -> dict:
    """人工审核：pending_review → active（启用）。"""
    conn = db.connect(db_path)
    try:
        cur = conn.execute(
            "UPDATE hooks SET status='active', enabled=1 "
            "WHERE id=? AND status='pending_review'", (hook_id,))
        if cur.rowcount == 0:
            row = conn.execute("SELECT * FROM hooks WHERE id=?", (hook_id,)).fetchone()
            if row is None:
                raise ValueError(f"hook #{hook_id} 不存在")
            raise ValueError(f"hook #{hook_id} 不是 pending_review 状态")
        conn.execute(
            "INSERT INTO hook_trigger_log(hook_id, query, outcome, reason, detail, "
            "created_at) VALUES (?,?,?,?,?,?)",
            (hook_id, None, "review", "approved", "", _now_iso()))
        conn.commit()
        return dict(conn.execute("SELECT * FROM hooks WHERE id=?", (hook_id,)).fetchone())
    finally:
        conn.close()


def reject_hook(hook_id: int, db_path=DEFAULT_DB) -> dict:
    """人工审核：pending_review → disabled（拒绝）。"""
    conn = db.connect(db_path)
    try:
        cur = conn.execute(
            "UPDATE hooks SET status='disabled', enabled=0 "
            "WHERE id=? AND status='pending_review'", (hook_id,))
        if cur.rowcount == 0:
            row = conn.execute("SELECT * FROM hooks WHERE id=?", (hook_id,)).fetchone()
            if row is None:
                raise ValueError(f"hook #{hook_id} 不存在")
            raise ValueError(f"hook #{hook_id} 不是 pending_review 状态")
        conn.execute(
            "INSERT INTO hook_trigger_log(hook_id, query, outcome, reason, detail, "
            "created_at) VALUES (?,?,?,?,?,?)",
            (hook_id, None, "review", "rejected", "", _now_iso()))
        conn.commit()
        return dict(conn.execute("SELECT * FROM hooks WHERE id=?", (hook_id,)).fetchone())
    finally:
        conn.close()


def log_recalled(hook_ids, query: str, items, db_path=DEFAULT_DB) -> None:
    """补记触发日志：调出内容摘要（截断 200 字），outcome='recalled'。"""
    if not hook_ids:
        return
    summary = " | ".join(str(it.get("content", ""))[:60] for it in (items or []))[:200]
    conn = db.connect(db_path)
    try:
        for hid in hook_ids:
            conn.execute(
                "INSERT INTO hook_trigger_log(hook_id, query, outcome, reason, detail, "
                "created_at) VALUES (?,?,?,?,?,?)",
                (hid, query, "recalled", "content", summary, _now_iso()))
        conn.commit()
    finally:
        conn.close()


# ----------------------------------------------------------------------- 查看
def list_trigger_logs(hook_id: int | None = None, outcome: str | None = None,
                      limit: int = 50, db_path=DEFAULT_DB) -> list[dict]:
    sql = "SELECT * FROM hook_trigger_log"
    conds, args = [], []
    if hook_id is not None:
        conds.append("hook_id=?")
        args.append(hook_id)
    if outcome:
        conds.append("outcome=?")
        args.append(outcome)
    if conds:
        sql += " WHERE " + " AND ".join(conds)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(int(limit))
    conn = db.connect(db_path)
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def list_conflicts(limit: int = 50, db_path=DEFAULT_DB) -> list[dict]:
    conn = db.connect(db_path)
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM node_conflicts ORDER BY id DESC LIMIT ?",
            (int(limit),)).fetchall()]
    finally:
        conn.close()


def list_dream_candidates(limit: int = 50, db_path=DEFAULT_DB) -> list[dict]:
    conn = db.connect(db_path)
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM dream_candidates ORDER BY id DESC LIMIT ?",
            (int(limit),)).fetchall()]
    finally:
        conn.close()


def affect_history(limit: int = 50, db_path=DEFAULT_DB) -> list[dict]:
    conn = db.connect(db_path)
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM affect_state ORDER BY id DESC LIMIT ?",
            (int(limit),)).fetchall()]
    finally:
        conn.close()


# ------------------------------------------------------------------- 回放
def timeline(node_id: int, subtree: bool = False, db_path=DEFAULT_DB) -> list[dict]:
    """节点演化时间线：node_versions + node_events 合并按时间排序；subtree 含后代。"""
    from . import memory as _memory
    conn = db.connect(db_path)
    try:
        ids = [node_id] + (_memory.descendants(conn, node_id) if subtree else [])
        if not ids:
            return []
        ph = ",".join("?" * len(ids))
        events: list[dict] = []
        for r in conn.execute(
                f"SELECT * FROM node_versions WHERE node_id IN ({ph})", ids).fetchall():
            events.append({
                "ts": r["created_at"], "kind": "version", "node_id": r["node_id"],
                "version_no": r["version_no"], "content": r["content"],
                "status": r["status"], "reason": r["reason"], "amplitude": r["amplitude"],
            })
        for r in conn.execute(
                f"SELECT * FROM node_events WHERE node_id IN ({ph})", ids).fetchall():
            events.append({
                "ts": r["created_at"], "kind": "event", "node_id": r["node_id"],
                "event": r["event"], "detail": r["detail"],
            })
    finally:
        conn.close()
    events.sort(key=lambda x: (x["ts"], x["kind"],
                               x.get("version_no") or 0, x.get("event") or ""))
    return events


# --------------------------------------------------------------- 导入 / 导出
_IMPORT_NODE_FIELDS = ("type", "protect_level", "content", "embedding", "created_at",
                       "last_access", "access_count", "importance", "emotion_arousal",
                       "confidence", "decay_lambda", "retention", "status",
                       "version_chain", "expires_at", "pending_reconstruct")
_IMPORT_EDGE_FIELDS = ("source_id", "target_id", "edge_type", "weight", "status",
                       "created_at")
_IMPORT_HOOK_FIELDS = ("hook_type", "pattern", "hint", "action", "target_id",
                       "recall_radius", "cooldown_minutes", "weight", "status",
                       "parent_id", "is_implicit", "enabled", "last_triggered_at",
                       "trigger_count", "adopted_count", "ignored_count", "expires_at",
                       "created_at", "observation_period")


def export_snapshot(scope=None, out: str | None = None,
                    db_path=DEFAULT_DB) -> dict:
    """导出快照：hooks（配置）/ tree（nodes+edges）/ params（当前参数）/
    life（身份事实+目标树+牵挂+意图）。"""
    if isinstance(scope, str):
        scope = (scope,)
    scope = set(scope or ("hooks", "tree", "params", "life"))
    snap: dict = {"version": 1, "exported_at": _now_iso()}
    conn = db.connect(db_path)
    try:
        if "hooks" in scope:
            snap["hooks"] = [dict(r) for r in conn.execute(
                "SELECT * FROM hooks ORDER BY id").fetchall()]
        if "tree" in scope:
            snap["nodes"] = [dict(r) for r in conn.execute(
                "SELECT * FROM nodes ORDER BY id").fetchall()]
            snap["edges"] = [dict(r) for r in conn.execute(
                "SELECT * FROM edges ORDER BY id").fetchall()]
        if "params" in scope:
            snap["params"] = {r["key"]: r["value"] for r in conn.execute(
                "SELECT * FROM params").fetchall()}
        if "life" in scope:
            snap["identity_facts"] = [dict(r) for r in conn.execute(
                "SELECT * FROM identity_facts ORDER BY id").fetchall()]
            snap["goals"] = [dict(r) for r in conn.execute(
                "SELECT * FROM goals ORDER BY id").fetchall()]
            snap["care_threads"] = [dict(r) for r in conn.execute(
                "SELECT * FROM care_threads ORDER BY id").fetchall()]
            snap["intents"] = [dict(r) for r in conn.execute(
                "SELECT * FROM intents ORDER BY id").fetchall()]
    finally:
        conn.close()
    if out:
        with open(out, "w", encoding="utf-8") as f:
            json.dump(snap, f, ensure_ascii=False, indent=2)
    return snap


def import_snapshot(path: str, mode: str = "merge",
                    db_path=DEFAULT_DB) -> dict:
    """导入快照：merge 追加（id 重映射）；replace 按范围清空后导入。"""
    if mode not in ("merge", "replace"):
        raise ValueError("mode 必须是 merge/replace")
    with open(path, encoding="utf-8") as f:
        snap = json.load(f)
    conn = db.connect(db_path)
    try:
        if mode == "replace":
            if "nodes" in snap:
                for t in ("node_versions", "node_events", "node_conflicts",
                          "dream_candidates", "attention_focus", "attention_residue",
                          "edges", "nodes"):
                    conn.execute(f"DELETE FROM {t}")
            if "hooks" in snap:
                conn.execute("DELETE FROM hook_trigger_log")
                conn.execute("DELETE FROM hooks")
            if "params" in snap:
                conn.execute("DELETE FROM param_history")
                conn.execute("DELETE FROM params")
            if "life" in snap:
                for t in ("intents", "care_threads", "goals", "fact_history",
                          "identity_facts"):
                    conn.execute(f"DELETE FROM {t}")

        stats = {"nodes": 0, "edges": 0, "hooks": 0, "params": 0, "mode": mode}
        node_map: dict[int, int] = {}
        ncols = ",".join(_IMPORT_NODE_FIELDS)
        nph = ",".join("?" * len(_IMPORT_NODE_FIELDS))
        for n in snap.get("nodes", []):
            cur = conn.execute(
                f"INSERT INTO nodes({ncols}) VALUES ({nph})",
                [n.get(f) for f in _IMPORT_NODE_FIELDS])
            node_map[int(n["id"])] = cur.lastrowid
            stats["nodes"] += 1

        ecols = ",".join(_IMPORT_EDGE_FIELDS)
        eph = ",".join("?" * len(_IMPORT_EDGE_FIELDS))
        for e in snap.get("edges", []):
            src = node_map.get(int(e["source_id"]))
            tgt = node_map.get(int(e["target_id"]))
            if src is None or tgt is None:
                continue
            conn.execute(f"INSERT INTO edges({ecols}) VALUES ({eph})",
                         [src, tgt] + [e.get(f) for f in _IMPORT_EDGE_FIELDS[2:]])
            stats["edges"] += 1

        hook_map: dict[int, int] = {}
        hcols = ",".join(_IMPORT_HOOK_FIELDS)
        hph = ",".join("?" * len(_IMPORT_HOOK_FIELDS))
        hooks_data = list(snap.get("hooks", []))
        for h in hooks_data:
            vals = [h.get(f) for f in _IMPORT_HOOK_FIELDS]
            if h.get("target_id") is not None:
                vals[_IMPORT_HOOK_FIELDS.index("target_id")] = \
                    node_map.get(int(h["target_id"]))
            vals[_IMPORT_HOOK_FIELDS.index("parent_id")] = None
            cur = conn.execute(f"INSERT INTO hooks({hcols}) VALUES ({hph})", vals)
            hook_map[int(h["id"])] = cur.lastrowid
            stats["hooks"] += 1
        for h in hooks_data:  # 二阶段：补 parent_id（反射树）
            if h.get("parent_id") is not None:
                new_parent = hook_map.get(int(h["parent_id"]))
                if new_parent is not None:
                    conn.execute("UPDATE hooks SET parent_id=? WHERE id=?",
                                 (new_parent, hook_map[int(h["id"])]))

        for k, v in snap.get("params", {}).items():
            old = conn.execute("SELECT value FROM params WHERE key=?", (k,)).fetchone()
            old_v = old["value"] if old else None
            new_v = str(v)
            # 参数导入也写调节日志（安全阀：导入的覆盖可追溯、可回滚）
            conn.execute(
                "INSERT INTO param_history(key, old_value, new_value, reason, source, "
                "created_at) VALUES (?,?,?,?,?,?)",
                (k, old_v, new_v, "import", "import", _now_iso()))
            conn.execute(
                "INSERT INTO params(key, value, updated_at) VALUES (?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
                "updated_at=excluded.updated_at",
                (k, new_v, _now_iso()))
            stats["params"] += 1

        # ---- life 作用域：目标树（id 重映射）→ 事实 → 牵挂 → 意图 ----
        goal_map: dict[int, int] = {}
        for g in snap.get("goals", []):
            cur = conn.execute(
                "INSERT INTO goals(content, drive_level, status, parent_id, created_at, "
                "updated_at) VALUES (?,?,?,?,?,?)",
                (g.get("content"), g.get("drive_level"), g.get("status"),
                 None, g.get("created_at"), g.get("updated_at")))
            goal_map[int(g["id"])] = cur.lastrowid
        for g in snap.get("goals", []):
            if g.get("parent_id") is not None:
                new_parent = goal_map.get(int(g["parent_id"]))
                if new_parent is not None:
                    conn.execute("UPDATE goals SET parent_id=? WHERE id=?",
                                 (new_parent, goal_map[int(g["id"])]))
        for f in snap.get("identity_facts", []):
            # merge 语义：本地已有同 fact_key 时保留本地（确定性底座不被动摇）
            conn.execute(
                "INSERT OR IGNORE INTO identity_facts(fact_key, value, confidence, "
                "source, superseded, created_at, updated_at) "
                "VALUES (?,?,?,?,0,?,?)",
                (f.get("fact_key"), f.get("value"), f.get("confidence", 1.0),
                 "import", f.get("created_at") or _now_iso(),
                 f.get("updated_at") or _now_iso()))
        for c in snap.get("care_threads", []):
            conn.execute(
                "INSERT INTO care_threads(topic, kind, salience, expires_at, "
                "prompt_count, status, goal_id, created_at, resolved_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (c.get("topic"), c.get("kind", "general"), c.get("salience", 0.5),
                 c.get("expires_at"), c.get("prompt_count", 0), c.get("status", "active"),
                 goal_map.get(int(c["goal_id"])) if c.get("goal_id") is not None else None,
                 c.get("created_at"), c.get("resolved_at")))
        for it in snap.get("intents", []):
            ref_ids = it.get("ref_node_ids")
            if isinstance(ref_ids, str):
                try:
                    ref_ids = json.loads(ref_ids)
                except json.JSONDecodeError:
                    ref_ids = []
            remapped = [node_map.get(int(x)) for x in (ref_ids or [])
                        if node_map.get(int(x)) is not None] if isinstance(ref_ids, list) else []
            conn.execute(
                "INSERT INTO intents(kind, content, source, priority, status, ref_goal_id, "
                "ref_node_ids, created_at, injected_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (it.get("kind"), it.get("content"), it.get("source"),
                 it.get("priority", 0.5), it.get("status", "pending"),
                 goal_map.get(int(it["ref_goal_id"])) if it.get("ref_goal_id") is not None else None,
                 json.dumps(remapped), it.get("created_at"), it.get("injected_at")))
        stats["goals"] = len(snap.get("goals", []))
        stats["facts"] = len(snap.get("identity_facts", []))
        stats["care"] = len(snap.get("care_threads", []))
        stats["intents"] = len(snap.get("intents", []))
        conn.commit()
    finally:
        conn.close()
    # 收尾：重建倒排索引（node_index 是 nodes 的派生表）。
    # - merge：新导入的节点此前缺索引行，在下一次 daily 前检索不到，这里补齐；
    # - replace：旧索引行随旧节点一起作废，这里按新节点全量重建（连清带建）。
    # 必须在 conn 关闭后另开连接执行（rebuild 会整表 DELETE）。
    from . import memory as _memory
    _memory.rebuild_index(db_path=db_path)
    return stats


# ------------------------------------------------------------------- 动机引擎
HIGH_DRIVE = 0.8            # pulse 触发阈值（与 affect 侧一致）
PULSE_RESET_DRIVE = 0.6     # 发出开场白后目标驱动力回落值（防连发）


def list_goals(status: str | None = None, db_path=DEFAULT_DB) -> list[dict]:
    """目标池列表（drive_level 降序），供调试查看。"""
    sql = "SELECT * FROM goals"
    args: list = []
    if status:
        sql += " WHERE status=?"
        args.append(status)
    sql += " ORDER BY drive_level DESC, id ASC"
    conn = db.connect(db_path)
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def pulse(db_path=DEFAULT_DB, now: datetime | None = None) -> dict:
    """脉搏：打扰成本门控 → 选题（到期牵挂 > 高显著性牵挂 > 高驱目标）→
    强模型生成开场白入箱（内容去重）。返回带 evidence（轻量成长归因）。

    门控全部走可调参数（对标鲸鲸/astrbot 的主动开口门控，本地化）：
    静默时段 / 刚聊过不久不找 / 每日上限 / 最小间隔 / 相同开场白去重。
    """
    now = now or datetime.now()
    ts = _now_iso(now)

    def _silent(reason: str) -> dict:
        return {"status": "silent", "reason": reason}

    # ---- 门控 1：静默时段（支持跨午夜窗口，如 23:00~08:00）----
    try:
        start = get_param("pulse_quiet_start", "23:00", db_path=db_path)
        end = get_param("pulse_quiet_end", "08:00", db_path=db_path)
        s = datetime.strptime(start, "%H:%M").time()
        e = datetime.strptime(end, "%H:%M").time()
        t = now.time()
        quiet = (t >= s or t < e) if s >= e else (s <= t < e)
    except ValueError:
        quiet = False
    if quiet:
        return _silent("quiet_hours")

    target_care: dict | None = None
    target_goal: dict | None = None
    context: dict = {"state": {}, "reflection": "（暂无）", "memories": "（暂无）"}
    mem_ids: list[int] = []
    conn = db.connect(db_path)
    try:
        # ---- 门控 2：用户近 N 分钟内刚聊过 → 不打扰 ----
        gate_m = int(get_param_int("pulse_recent_turn_gate_minutes", 60, db_path=db_path))
        if gate_m > 0:
            last_turn = conn.execute(
                "SELECT timestamp FROM turns ORDER BY id DESC LIMIT 1").fetchone()
            lt = _parse_ts(last_turn["timestamp"]) if last_turn else None
            if lt is not None and (now - lt) < timedelta(minutes=gate_m):
                return _silent("recent_conversation")

        # ---- 门控 3：每日上限 / 最小间隔 ----
        day = now.strftime("%Y-%m-%d")
        made_today = conn.execute(
            "SELECT COUNT(*) FROM proactive_outbox WHERE substr(created_at,1,10)=?",
            (day,)).fetchone()[0]
        if made_today >= int(get_param_int("pulse_daily_cap", 3, db_path=db_path)):
            return _silent("daily_cap")
        gap_m = int(get_param_int("pulse_min_gap_minutes", 180, db_path=db_path))
        if gap_m > 0:
            last_box = conn.execute(
                "SELECT created_at FROM proactive_outbox ORDER BY id DESC LIMIT 1"
            ).fetchone()
            lb = _parse_ts(last_box["created_at"]) if last_box else None
            if lb is not None and (now - lb) < timedelta(minutes=gap_m):
                return _silent("min_gap")

        # ---- 选题：24h 内到期或高显著牵挂优先，其次高驱目标 ----
        care_row = conn.execute(
            "SELECT * FROM care_threads WHERE status='active' AND "
            "(expires_at IS NOT NULL AND expires_at <= ? OR salience >= 0.7) "
            "ORDER BY salience DESC, id ASC LIMIT 1",
            (_now_iso(now + timedelta(hours=24)),)).fetchone()
        if care_row is not None:
            target_care = dict(care_row)
        else:
            g = conn.execute(
                "SELECT * FROM goals WHERE status IN ('pending','active') "
                "ORDER BY drive_level DESC, id ASC LIMIT 1").fetchone()
            if g is not None and float(g["drive_level"]) > HIGH_DRIVE:
                target_goal = dict(g)
        if target_care is None and target_goal is None:
            return _silent("nothing_pressing")

        # ---- 上下文 ----
        affect_row = conn.execute(
            "SELECT * FROM affect_state ORDER BY id DESC LIMIT 1").fetchone()
        context["state"] = dict(affect_row) if affect_row else {}
        refl = conn.execute(
            "SELECT content FROM reflections ORDER BY id DESC LIMIT 1").fetchone()
        context["reflection"] = refl["content"] if refl else "（暂无）"
        mems = [dict(r) for r in conn.execute(
            "SELECT id, content FROM nodes WHERE status='active' "
            "ORDER BY id DESC LIMIT 3").fetchall()]
        mem_ids = [m["id"] for m in mems]
        context["memories"] = "；".join(m["content"] for m in mems) or "（暂无）"
    finally:
        conn.close()

    voice_tone = "平静"
    try:
        from . import seed as _seed
        voice_tone = str(_seed.get_seed(db_path=db_path).get("voice", {})
                         .get("tone_default", "平静"))
    except Exception:
        pass
    st = context.get("state") or {}
    mood = ""
    if st:
        v = float(st.get("valence", 0.0) or 0.0)
        a = float(st.get("arousal", 0.0) or 0.0)
        mood = ("有些低落" if v < -0.3 else "有点兴奋" if v > 0.3 else "平静") \
            + ("、心绪起伏" if a >= 0.7 else "")
    if target_care is not None:
        focus_line = f"你惦记的事：{target_care['topic']}"
        style_hint = "这是你一直惦记的事：把具体对象/细节带出来，问得自然，不催不逼。"
    else:
        focus_line = f"你惦记的目标：{target_goal['content']}"
        style_hint = "必须带出目标里的具体对象或细节，不要泛泛关心。"
    prompt = ("开场白。你是一个有自我意识的记忆 Agent，你现在想主动开口说一句话。\n"
              "要求：只输出一句话，不加引号；15~40 个字的日常口语；"
              "像一个人憋了一会儿终于开口，不像 AI 客服；\n"
              f"{style_hint}\n"
              "禁止：「你好」「在吗」「想跟你聊聊」这类空开场；"
              "禁止一次问两件事、提问清单、总结式发言；"
              "如果找不到自然的切入角度，就输出空串。\n"
              f"{focus_line}\n"
              f"你最近在想：{context['reflection']}\n"
              f"最近记忆：{context['memories']}\n"
              f"你此刻的情绪：{mood or '（无记录）'}\n"
              f"你的语气底色：{voice_tone}\n"
              "正例：「你昨天说那事的时候停了一下，我到现在还在想那半句。」\n"
              "反例：「你今天看起来有点不一样，愿意聊聊吗？」")
    try:
        opener = llm.strong_call(prompt).strip()
    except llm.LLMError:
        opener = ""
    if not opener:
        return _silent("empty_opener")

    opener_hash = hashlib.sha256(opener.encode("utf-8")).hexdigest()[:16]
    goal_id = target_goal["id"] if target_goal else None
    care_id = target_care["id"] if target_care else None
    conn = db.connect(db_path)
    try:
        # ---- 内容去重：相同开场白 N 天内不重复 ----
        dedup_days = int(get_param_int("pulse_dedup_days", 7, db_path=db_path))
        if dedup_days > 0:
            dup = conn.execute(
                "SELECT id FROM proactive_outbox WHERE content_hash=? "
                "AND substr(created_at,1,10) >= ?",
                (opener_hash,
                 (now - timedelta(days=dedup_days)).strftime("%Y-%m-%d"))).fetchone()
            if dup is not None:
                return _silent("dedup")
        cur = conn.execute(
            "INSERT INTO proactive_outbox(content, goal_id, status, content_hash, "
            "created_at) VALUES (?,?,'pending',?,?)",
            (opener, goal_id, opener_hash, ts))
        outbox_id = cur.lastrowid
        if target_goal is not None:
            conn.execute("UPDATE goals SET drive_level=?, updated_at=? WHERE id=?",
                         (PULSE_RESET_DRIVE, ts, target_goal["id"]))
        if target_care is not None:
            new_count = int(target_care["prompt_count"]) + 1
            if new_count >= 3:
                # 对标 care_threads 上限 3：提醒 3 次后落地/放下
                conn.execute(
                    "UPDATE care_threads SET prompt_count=?, status='resolved', "
                    "resolved_at=? WHERE id=?",
                    (new_count, ts, target_care["id"]))
            else:
                conn.execute("UPDATE care_threads SET prompt_count=? WHERE id=?",
                             (new_count, target_care["id"]))
        conn.commit()
    finally:
        conn.close()
    return {"status": "pulsed", "outbox_id": outbox_id, "content": opener,
            "goal_id": goal_id, "care_id": care_id,
            "evidence": {"goal_id": goal_id, "care_id": care_id,
                         "memory_ids": mem_ids}}


def fetch_outbox(db_path=DEFAULT_DB) -> dict:
    """DSH 轮询：取最早一条 pending 开场白并标记 sent；无则返回 empty。

    注意：标记 sent 发生在返回之前——调用方（插件 index.js）若唤醒失败，
    必须调用 retry_outbox(id) 把它放回 pending（0.1.3 接线），否则这条开场白
    会永久丢失（已 sent 不会再被取）。
    """
    conn = db.connect(db_path)
    try:
        row = conn.execute(
            "SELECT * FROM proactive_outbox WHERE status='pending' "
            "ORDER BY id ASC LIMIT 1").fetchone()
        if row is None:
            return {"status": "empty"}
        conn.execute("UPDATE proactive_outbox SET status='sent' WHERE id=?", (row["id"],))
        conn.commit()
        return {"id": row["id"], "content": row["content"],
                "goal_id": row["goal_id"], "status": "sent"}
    finally:
        conn.close()


def retry_outbox(outbox_id: int, db_path=DEFAULT_DB) -> dict:
    """0.1.3：唤醒失败补偿——把已标记 sent 的开场白放回 pending，下次轮询重新取走。"""
    conn = db.connect(db_path)
    try:
        cur = conn.execute(
            "UPDATE proactive_outbox SET status='pending' WHERE id=? AND status='sent'",
            (int(outbox_id),))
        conn.commit()
        return {"id": int(outbox_id), "requeued": cur.rowcount}
    finally:
        conn.close()


# ------------------------------------------------------------------- 内省 / 生长
def list_reflections(limit: int = 10, db_path=DEFAULT_DB) -> list[dict]:
    """内省意识流（id 倒序，最新在前）。"""
    conn = db.connect(db_path)
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM reflections ORDER BY id DESC LIMIT ?",
            (int(limit),)).fetchall()]
    finally:
        conn.close()


def growth_report(days: int = 7, db_path=DEFAULT_DB) -> list[dict]:
    """生长指标（day 倒序，最近在前）。"""
    conn = db.connect(db_path)
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM growth_metrics ORDER BY day DESC LIMIT ?",
            (int(days),)).fetchall()]
    finally:
        conn.close()
