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

from . import consts, db, llm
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
    # ---- 0.1.4：语义检索第 3 通道权重（档位/端点/模型属于模型端点配置，存 settings.json，
    #      不进参数表；这里只放排序权重，AI 可调、留痕可回滚）----
    "rrf_w_sem": {"default": "0", "desc": "语义通道权重（0~1；0 = 不使用语义信号）"},
    # ---- 0.1.4：价值通道预筛 + 日志/状态表保洁（housekeeping）----
    "recall_value_candidates": {"default": "200", "desc": "价值通道候选预筛条数（Top-K by value_base）"},
    "log_keep_days": {"default": "90", "desc": "hook_trigger_log 保留天数"},
    "log_keep_per_hook": {"default": "200", "desc": "每个钩子至少保留的最近日志条数（0=只按天）"},
    "affect_keep_rows": {"default": "1000", "desc": "affect_state 情绪历史保留行数"},
    "turns_keep_days": {"default": "0", "desc": "已消费原始对话保留天数（0=永不删除）"},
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
                        "rrf_w_lex", "rrf_w_value", "bm25_k1", "bm25_b", "rrf_w_sem",
                        "recall_value_candidates", "log_keep_days", "log_keep_per_hook",
                        "affect_keep_rows", "turns_keep_days")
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
    "rrf_w_sem": (0.0, 1.0),
    "recall_value_candidates": (50, 2000),
    "log_keep_days": (7, 3650),
    "log_keep_per_hook": (0, 5000),
    "affect_keep_rows": (100, 100000),
    "turns_keep_days": (0, 3650),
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
    # 0.1.4：语义检索后端状态（只读；缺依赖/未配置都归一化为状态字段，不抛错）
    try:
        from . import embed as _embed
        embed_info = _embed.status(db_path=db_path)
    except Exception as e:  # noqa: BLE001 —— 状态读取失败不能拖垮 status 命令
        embed_info = {"backend": "stub", "error": f"{type(e).__name__}: {e}"}
    return {
        "schema_version": int(meta.get("schema_version", 0) or 0),
        "index_tf_pending": int(meta.get("index_tf_pending", 0) or 0),
        "last_daily": meta.get("last_daily"),
        "pending_notice": (json.loads(meta["pending_notice"])
                           if meta.get("pending_notice") else None),
        "counts": counts,
        "turns_today": turns_today,
        "unconsumed_today": unconsumed_today,
        "last_turn_at": last_turn["timestamp"] if last_turn else None,
        "db_path": str(db_path),
        "embed": embed_info,
    }


def set_pending_notice(notice: dict | None, db_path=DEFAULT_DB) -> None:
    """0.1.2：把「整理完成待注入的会话轻提示」落库（meta.pending_notice）。

    旧实现只放在插件进程内存里，插件重启后自动整理的完成提示就丢了。
    现在由 Python 侧随 daily 成功一起写入，turn 注入消费后清掉；不随快照导出。
    """
    conn = db.connect(db_path)
    try:
        if notice is None:
            conn.execute("DELETE FROM meta WHERE key='pending_notice'")
        else:
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('pending_notice', ?)",
                (json.dumps(notice, ensure_ascii=False),))
        conn.commit()
    finally:
        conn.close()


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
    """回滚到上一版事实：以「当前生效值」为锚，撤销最近一次实际改动。

    0.1.2：旧实现只找最近一条 action='set' 的 old_value——如果中间发生过
    unset，会跳过 unset 回到更早的值，而不是回到「已被删除」的状态。
    现在的口径：
      - 当前事实生效（有值 V）：在历史里从新到旧找第一条 new_value 等于 V 的
        实际改动（set/unset 都算），把状态恢复到那条改动的 old_value；
      - 当前事实不存在：最近一次实际改动应当是 unset，恢复被它删掉的值。
    每次回滚都写 fact_history（action='rollback'），所以可以继续回滚到更早版本。
    """
    key = str(fact_key).strip()
    conn = db.connect(db_path)
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM fact_history WHERE fact_key=? ORDER BY id DESC",
            (key,)).fetchall()]
        actual = [r for r in rows if r["action"] in ("set", "unset")]
        cur = conn.execute("SELECT value FROM identity_facts WHERE fact_key=?",
                           (key,)).fetchone()
        current = cur["value"] if cur is not None else None
        target: str | None = None
        found = False
        if current is not None:
            # 当前有值：找最近一条把状态改成 current 的实际改动，恢复它的前态
            for r in actual:
                if r["action"] == "set" and r["new_value"] == current:
                    target = r["old_value"]
                    found = True
                    break
        else:
            # 当前不存在：看最近一条历史。若它是 unset，恢复被删掉的值；
            # 若它是把值删掉的 rollback，说明已经退到最早，不能再来回震荡。
            if rows and rows[0]["action"] == "unset":
                target = rows[0]["old_value"]
                found = True
            elif rows and rows[0]["action"] == "rollback" and rows[0]["new_value"] == "":
                found = False
        if not found:
            raise ValueError(f"事实 {key} 没有可回滚的历史")
        ts = _now_iso()
        if target is None:
            # 恢复到「不存在」
            conn.execute("DELETE FROM identity_facts WHERE fact_key=?", (key,))
            conn.execute(
                "INSERT INTO fact_history(fact_key, old_value, new_value, action, source, "
                "created_at) VALUES (?,?,?,?,?,?)",
                (key, current, "", "rollback", "manual", ts))
            conn.commit()
            return {"fact_key": key, "rolled_back_to": None}
        _fact_gate(key, target)
        conn.execute(
            "INSERT INTO identity_facts(fact_key, value, confidence, source, superseded, "
            "created_at, updated_at) VALUES (?,?,?,?,0,?,?) "
            "ON CONFLICT(fact_key) DO UPDATE SET value=excluded.value, "
            "confidence=excluded.confidence, source=excluded.source, superseded=0, "
            "updated_at=excluded.updated_at",
            (key, target, 1.0, "rollback", ts, ts))
        conn.execute(
            "INSERT INTO fact_history(fact_key, old_value, new_value, action, source, "
            "created_at) VALUES (?,?,?,?,?,?)",
            (key, current, target, "rollback", "manual", ts))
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
    """导出快照。

    0.1.2：快照从「四类逻辑摘要」补全为「整库逻辑备份」——之前只含
    hooks/tree/params/life 四类，缺 turns、affect_state、attention、
    node_versions、node_events、growth_metrics、hook_trigger_log 等，
    拿它恢复会丢历史与状态。现在按 scope 分组导出全部 24 张表：
      - hooks  : hooks, hook_trigger_log
      - tree   : nodes, edges, node_versions, node_events, node_conflicts,
                 dream_candidates, attention_focus, attention_residue,
                 recall_feedback
      - params : params, param_history
      - life   : identity_facts, fact_history, goals, care_threads, intents,
                 proactive_outbox, reflections, growth_metrics
      - history: turns, affect_state
      - meta   : meta（运行态键在导入时按规则处理）
    """
    if isinstance(scope, str):
        scope = (scope,)
    scope = set(scope or ("hooks", "tree", "params", "life", "history"))
    snap: dict = {"version": 2, "exported_at": _now_iso()}
    groups = {
        "hooks": ("hooks", "hook_trigger_log"),
        "tree": ("nodes", "edges", "node_versions", "node_events", "node_conflicts",
                 "dream_candidates", "attention_focus", "attention_residue",
                 "recall_feedback"),
        "params": ("params", "param_history"),
        "life": ("identity_facts", "fact_history", "goals", "care_threads", "intents",
                 "proactive_outbox", "reflections", "growth_metrics"),
        "history": ("turns", "affect_state"),
    }
    conn = db.connect(db_path)
    try:
        for group, tables in groups.items():
            if group not in scope:
                continue
            for table in tables:
                try:
                    snap[table] = [dict(r) for r in conn.execute(
                        f"SELECT * FROM {table} ORDER BY rowid").fetchall()]
                except sqlite3.OperationalError:
                    snap[table] = []  # 老库缺表：导出空列表，不阻断
        if "params" in scope:
            snap["params"] = {r["key"]: r["value"] for r in conn.execute(
                "SELECT * FROM params ORDER BY key").fetchall()}
        # meta 始终导出（很小）；导入时按运行态键规则合并
        snap["meta"] = {r["key"]: r["value"] for r in conn.execute(
            "SELECT * FROM meta ORDER BY key").fetchall()}
    finally:
        conn.close()
    if out:
        with open(out, "w", encoding="utf-8") as f:
            json.dump(snap, f, ensure_ascii=False, indent=2)
    return snap


def _pre_import_backup(db_path) -> str:
    """0.1.4：replace 前把当前库整库导出到 <db目录>/backups/snapshot-pre-import-<ts>.json。
    写不出来（磁盘/权限）就抛错，由 import_snapshot 中止 replace——fail-closed。"""
    from pathlib import Path
    base = Path(str(db_path)).resolve().parent / "backups"
    base.mkdir(parents=True, exist_ok=True)
    out = base / f"snapshot-pre-import-{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    export_snapshot(out=str(out), db_path=db_path)
    if not out.exists() or out.stat().st_size == 0:
        raise OSError(f"备份文件未写出: {out}")
    return str(out)


def import_snapshot(path: str, mode: str = "merge",
                    db_path=DEFAULT_DB, yes: bool = False,
                    dry_run: bool = False) -> dict:
    """导入快照：merge 追加（id 重映射，可重复导入不翻倍）；replace 按范围清空后导入。

    0.1.4 安全闸（CLI 层，见 __main__.py 的 --yes / --dry-run）：
    - replace 必须显式 yes=True，或在交互终端里输入 YES 确认；非交互环境缺 --yes 直接拒绝。
    - replace 清表之前自动把当前库备份为 snapshot-pre-import-<时间戳>.json；备份失败中止
      （fail-closed），返回值带 pre_import_backup 路径。
    - dry_run=True 只读快照并回报 would_import / would_clear，不做任何写操作。

    0.1.2 防重：merge 模式对每一行（去掉自增 id 后）算内容指纹，记进
    import_dedup(table_name, row_hash, new_id)。同一快照或包含相同行的快照
    再次 merge 时，已有指纹的行直接跳过，不再插入；replace 会清空
    import_dedup（整库按快照替换，之后重新记账）。"""
    if mode not in ("merge", "replace"):
        raise ValueError("mode 必须是 merge/replace")
    with open(path, encoding="utf-8") as f:
        snap = json.load(f)
    if not isinstance(snap, dict) or "nodes" not in snap:
        raise ValueError("快照文件格式不对（缺少 nodes 分区）")
    # 0.1.4：replace 会清空的表（与下面 DELETE 分支保持一致；供 dry-run 与确认提示用）
    replace_clear = ("node_versions", "node_events", "node_conflicts",
                     "dream_candidates", "attention_focus", "attention_residue",
                     "edges", "nodes", "hook_trigger_log", "hooks",
                     "param_history", "params", "intents", "care_threads", "goals",
                     "fact_history", "identity_facts", "turns", "affect_state",
                     "reflections", "growth_metrics", "proactive_outbox",
                     "recall_feedback", "import_dedup")
    if dry_run:
        counts = {}
        for k, v in snap.items():
            if k in ("version", "exported_at", "meta"):
                continue
            counts[k] = len(v) if isinstance(v, (list, dict)) else 0
        return {"mode": mode, "dry_run": True, "would_import": counts,
                "would_clear": list(replace_clear) if mode == "replace" else [],
                "pre_import_backup": None}
    pre_backup = None
    if mode == "replace":
        if not yes:
            import sys as _sys
            if not _sys.stdin.isatty():
                raise ValueError(
                    "replace 会清空 20+ 张表且不可逆：请显式加 --yes，或在交互终端里输入 YES 确认")
            ans = input(
                f"⚠ replace 会清空 {len(replace_clear)} 张表且不可逆，并先自动备份当前库。输入 YES 继续: ")
            if ans.strip().upper() != "YES":
                raise ValueError("已取消 replace（未做任何修改）")
        try:
            pre_backup = _pre_import_backup(db_path)
        except Exception as e:  # noqa: BLE001 —— 备份失败必须中止，不能继续清表
            raise ValueError(
                f"pre-import 备份失败，已中止 replace（未清空任何表）: {type(e).__name__}: {e}") from e

    def _row_hash(table: str, row: dict) -> str:
        payload = json.dumps({k: v for k, v in row.items() if k != "id"},
                             ensure_ascii=False, sort_keys=True, default=str)
        return hashlib.sha256((table + "\x00" + payload).encode("utf-8")).hexdigest()[:40]

    def _seen(table: str, row: dict) -> bool:
        h = _row_hash(table, row)
        return conn.execute(
            "SELECT 1 FROM import_dedup WHERE table_name=? AND row_hash=?",
            (table, h)).fetchone() is not None

    def _mark(table: str, row: dict, new_id) -> None:
        conn.execute(
            "INSERT OR IGNORE INTO import_dedup(table_name, row_hash, new_id, created_at) "
            "VALUES (?,?,?,?)",
            (table, _row_hash(table, row), new_id, _now_iso()))

    conn = db.connect(db_path)
    try:
        if mode == "replace":
            conn.execute("DELETE FROM import_dedup")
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
            # 0.1.2：v2 快照新增分区，replace 时同样先清空（旧快照没带这些键则不动）
            if "turns" in snap:
                conn.execute("DELETE FROM turns")
            if "affect_state" in snap:
                conn.execute("DELETE FROM affect_state")
            if "reflections" in snap:
                conn.execute("DELETE FROM reflections")
            if "growth_metrics" in snap:
                conn.execute("DELETE FROM growth_metrics")
            if "proactive_outbox" in snap:
                conn.execute("DELETE FROM proactive_outbox")
            if "recall_feedback" in snap:
                conn.execute("DELETE FROM recall_feedback")
            if "hook_trigger_log" in snap:
                conn.execute("DELETE FROM hook_trigger_log")

        stats = {"nodes": 0, "edges": 0, "hooks": 0, "params": 0, "mode": mode}
        stats["pre_import_backup"] = pre_backup
        stats["skipped"] = 0
        node_map: dict[int, int] = {}
        ncols = ",".join(_IMPORT_NODE_FIELDS)
        nph = ",".join("?" * len(_IMPORT_NODE_FIELDS))
        for n in snap.get("nodes", []):
            # merge 模式：同内容节点已导入过 → 不重复插入，沿用其 id 做映射。
            # 指纹先按原样（不含 id）算并查；查不到再按「去掉 created_at 的宽松
            # 指纹」查一次——同一快照第二次导入时原指纹必然命中，所以这里的
            # 宽松匹配只用于同内容节点在两次导出间 created_at 不同等边缘情况。
            if mode == "merge":
                prev = conn.execute(
                    "SELECT new_id FROM import_dedup WHERE table_name='nodes' AND row_hash=?",
                    (_row_hash("nodes", n),)).fetchone()
                if prev is None or prev["new_id"] is None:
                    loose = {k: v for k, v in n.items() if k not in ("id", "created_at")}
                    prev = conn.execute(
                        "SELECT new_id FROM import_dedup WHERE table_name='nodes' AND row_hash=?",
                        (_row_hash("nodes", loose),)).fetchone()
                if prev is not None and prev["new_id"] is not None:
                    node_map[int(n["id"])] = int(prev["new_id"])
                    stats["skipped"] += 1
                    continue
            cur = conn.execute(
                f"INSERT INTO nodes({ncols}) VALUES ({nph})",
                [n.get(f) for f in _IMPORT_NODE_FIELDS])
            node_map[int(n["id"])] = cur.lastrowid
            _mark("nodes", n, cur.lastrowid)
            # 宽松指纹也记一条，供之后跨版本导出的同内容节点去重
            _mark("nodes", {k: v for k, v in n.items() if k not in ("id", "created_at")}, cur.lastrowid)
            stats["nodes"] += 1

        ecols = ",".join(_IMPORT_EDGE_FIELDS)
        eph = ",".join("?" * len(_IMPORT_EDGE_FIELDS))
        for e in snap.get("edges", []):
            src = node_map.get(int(e["source_id"]))
            tgt = node_map.get(int(e["target_id"]))
            if src is None or tgt is None:
                continue
            # 指纹按重映射后的值算：同一对节点第二次导入时能撞上
            e_hash_row = {**e, "source_id": src, "target_id": tgt}
            if mode == "merge" and _seen("edges", e_hash_row):
                stats["skipped"] += 1
                continue
            conn.execute(f"INSERT INTO edges({ecols}) VALUES ({eph})",
                         [src, tgt] + [e.get(f) for f in _IMPORT_EDGE_FIELDS[2:]])
            _mark("edges", e_hash_row, None)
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
            h_map = dict(zip(_IMPORT_HOOK_FIELDS, vals))
            if mode == "merge" and _seen("hooks", h_map):
                stats["skipped"] += 1
                continue
            cur = conn.execute(f"INSERT INTO hooks({hcols}) VALUES ({hph})", vals)
            hook_map[int(h["id"])] = cur.lastrowid
            _mark("hooks", h_map, cur.lastrowid)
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
            g_map = {"content": g.get("content"), "drive_level": g.get("drive_level"),
                     "status": g.get("status"), "created_at": g.get("created_at"),
                     "updated_at": g.get("updated_at")}
            if mode == "merge" and _seen("goals", g_map):
                stats["skipped"] += 1
                continue
            cur = conn.execute(
                "INSERT INTO goals(content, drive_level, status, parent_id, created_at, "
                "updated_at) VALUES (?,?,?,?,?,?)",
                (g.get("content"), g.get("drive_level"), g.get("status"),
                 None, g.get("created_at"), g.get("updated_at")))
            goal_map[int(g["id"])] = cur.lastrowid
            _mark("goals", g_map, cur.lastrowid)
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
            c_map = {"topic": c.get("topic"), "kind": c.get("kind", "general"),
                     "salience": c.get("salience", 0.5), "expires_at": c.get("expires_at"),
                     "prompt_count": c.get("prompt_count", 0), "status": c.get("status", "active"),
                     "created_at": c.get("created_at"), "resolved_at": c.get("resolved_at")}
            if mode == "merge" and _seen("care_threads", c_map):
                stats["skipped"] += 1
                continue
            conn.execute(
                "INSERT INTO care_threads(topic, kind, salience, expires_at, "
                "prompt_count, status, goal_id, created_at, resolved_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (c.get("topic"), c.get("kind", "general"), c.get("salience", 0.5),
                 c.get("expires_at"), c.get("prompt_count", 0), c.get("status", "active"),
                 goal_map.get(int(c["goal_id"])) if c.get("goal_id") is not None else None,
                 c.get("created_at"), c.get("resolved_at")))
            _mark("care_threads", c_map, None)
        for it in snap.get("intents", []):
            ref_ids = it.get("ref_node_ids")
            if isinstance(ref_ids, str):
                try:
                    ref_ids = json.loads(ref_ids)
                except json.JSONDecodeError:
                    ref_ids = []
            remapped = [node_map.get(int(x)) for x in (ref_ids or [])
                        if node_map.get(int(x)) is not None] if isinstance(ref_ids, list) else []
            it_map = {"kind": it.get("kind"), "content": it.get("content"),
                      "source": it.get("source"), "priority": it.get("priority", 0.5),
                      "status": it.get("status", "pending"), "created_at": it.get("created_at"),
                      "injected_at": it.get("injected_at")}
            if mode == "merge" and _seen("intents", it_map):
                stats["skipped"] += 1
                continue
            conn.execute(
                "INSERT INTO intents(kind, content, source, priority, status, ref_goal_id, "
                "ref_node_ids, created_at, injected_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (it.get("kind"), it.get("content"), it.get("source"),
                 it.get("priority", 0.5), it.get("status", "pending"),
                 goal_map.get(int(it["ref_goal_id"])) if it.get("ref_goal_id") is not None else None,
                 json.dumps(remapped), it.get("created_at"), it.get("injected_at")))
            _mark("intents", it_map, None)
        stats["goals"] = len(snap.get("goals", []))
        stats["facts"] = len(snap.get("identity_facts", []))
        stats["care"] = len(snap.get("care_threads", []))
        stats["intents"] = len(snap.get("intents", []))
        # ---- 0.1.2：完整快照新增分区（v2）----
        # 下面这些表旧快照里没有：缺省时按空列表处理，老快照依然可导入。
        # 新自增 id；merge 模式下用内容指纹去重（已导入过的行跳过），replace 已清空。
        # 只有真正插入成功才计数；唯一键冲突（如 growth_metrics.day）不算新增。
        def _insert_rows(table: str, rows, remap: dict | None = None) -> int:
            cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
            count = 0
            for row in rows or []:
                if not isinstance(row, dict):
                    continue
                use = {k: v for k, v in row.items() if k in cols and k != "id"}
                if remap:
                    for k, fn in remap.items():
                        if k in use and use[k] is not None:
                            use[k] = fn(use[k])
                if not use:
                    continue
                if mode == "merge" and _seen(table, use):
                    stats["skipped"] += 1
                    continue
                keys = list(use.keys())
                try:
                    cur = conn.execute(
                        f"INSERT OR IGNORE INTO {table}({','.join(keys)}) "
                        f"VALUES ({','.join('?' * len(keys))})",
                        [use[k] for k in keys])
                    if cur.rowcount > 0:
                        count += 1
                        _mark(table, use, cur.lastrowid)
                    else:
                        stats["skipped"] += 1
                except sqlite3.Error:
                    continue
            return count

        stats["turns"] = _insert_rows("turns", snap.get("turns"))
        stats["affect_state"] = _insert_rows("affect_state", snap.get("affect_state"))
        stats["node_versions"] = _insert_rows("node_versions", snap.get("node_versions"),
                                              {"node_id": lambda x: node_map.get(int(x), int(x))})
        stats["node_events"] = _insert_rows("node_events", snap.get("node_events"),
                                            {"node_id": lambda x: node_map.get(int(x), int(x))})
        stats["node_conflicts"] = _insert_rows("node_conflicts", snap.get("node_conflicts"),
                                               {"node_a": lambda x: node_map.get(int(x), int(x)),
                                                "node_b": lambda x: node_map.get(int(x), int(x)),
                                                "loser_id": lambda x: node_map.get(int(x))})
        stats["dream_candidates"] = _insert_rows("dream_candidates", snap.get("dream_candidates"))
        stats["hook_trigger_log"] = _insert_rows("hook_trigger_log", snap.get("hook_trigger_log"),
                                                 {"hook_id": lambda x: hook_map.get(int(x), int(x))})
        stats["attention_focus"] = _insert_rows("attention_focus", snap.get("attention_focus"),
                                                {"node_id": lambda x: node_map.get(int(x), int(x))})
        stats["attention_residue"] = _insert_rows("attention_residue", snap.get("attention_residue"),
                                                  {"node_id": lambda x: node_map.get(int(x), int(x))})
        stats["reflections"] = _insert_rows("reflections", snap.get("reflections"))
        stats["growth_metrics"] = _insert_rows("growth_metrics", snap.get("growth_metrics"))
        stats["fact_history"] = _insert_rows("fact_history", snap.get("fact_history"))
        stats["param_history"] = _insert_rows("param_history", snap.get("param_history"))
        stats["proactive_outbox"] = _insert_rows("proactive_outbox", snap.get("proactive_outbox"),
                                                 {"goal_id": lambda x: goal_map.get(int(x), int(x)),
                                                  "care_id": lambda x: x})
        stats["recall_feedback"] = _insert_rows("recall_feedback", snap.get("recall_feedback"),
                                                {"node_id": lambda x: node_map.get(int(x), int(x))})
        # meta 里的 daily_checkpoint 引用旧库的 turn id，导入后必然失效，清掉。
        conn.execute("DELETE FROM meta WHERE key='daily_checkpoint'")
        # 0.1.2：meta 合并。导出时把 meta 整表带出，但导入时不能原样覆盖：
        #  - replace：以快照为准，恢复除运行态/派生键以外的所有键（含 last_daily，
        #    这样恢复快照后不会因 last_daily 丢失而被定时触发器误判为「今天没整理」）；
        #  - merge：本地已有键保留，快照里本地没有的键补进来（不覆盖本机状态）。
        # 始终排除：schema_version（由本机迁移管理）、index_tf_pending / bm25_corpus_stats
        # （由本机索引派生，已随导入后的 rebuild_index 重置）、daily_checkpoint（已清）。
        _META_SKIP = {"schema_version", "index_tf_pending", "bm25_corpus_stats", "daily_checkpoint"}
        snap_meta = snap.get("meta") or {}
        if isinstance(snap_meta, dict):
            for mk, mv in snap_meta.items():
                if mk in _META_SKIP or not isinstance(mk, str):
                    continue
                if mode == "replace":
                    conn.execute(
                        "INSERT INTO meta(key, value) VALUES(?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (mk, str(mv)))
                else:
                    conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES(?, ?)",
                                 (mk, str(mv)))
            stats["meta"] = len([k for k in snap_meta if k not in _META_SKIP])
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
HIGH_DRIVE = consts.HIGH_DRIVE            # pulse 触发阈值（与 affect 侧共用一个常量）
PULSE_RESET_DRIVE = consts.PULSE_RESET_DRIVE  # 发出开场白后目标驱动力回落值（防连发）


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
            # 0.1.2：write 回写是 turn-stopping 之后异步执行的，慢时 turns 表里还没有
            # 最近一条；插件在 pre-step/assistant-stream 同步记录活动时间到活动文件，
            # 门控取两者里更近的那个。
            try:
                import os as _os
                act_file = _os.environ.get("MEMAGENT_PULSE_ACTIVITY_FILE", "")
                if act_file:
                    from pathlib import Path as _Path
                    act = json.loads(_Path(act_file).read_text(encoding="utf-8"))
                    at = _parse_ts(act.get("at")) if isinstance(act, dict) else None
                    if at is not None and (lt is None or at > lt):
                        lt = at
            except (OSError, ValueError, TypeError):
                pass
            if lt is not None and (now - lt) < timedelta(minutes=gate_m):
                return _silent("recent_conversation")

        # 说明（0.1.2 修复）：这里曾有一道「用户此刻忙/情绪差」门控，读取最新一条
        # affect_state 来拦主动开口。但 affect_state 只在用户每轮说话时更新，是一条
        # 静态的「最近一次对话情绪」快照：等走到这里时早已通过「近 N 分钟没聊过」的
        # 门控，读到的必然是几十分钟前的旧情绪；一次兴奋或低落的对话会把之后所有
        # pulse 无限期拦下，恰好压制了最该主动开口的场景。插件也不上报真实的忙碌
        # 状态，没有可靠信号可用，所以整道门控已移除——「刚聊过不打扰」由门控 2
        # 负责，主动开口是否合适由静默时段/每日上限/最小间隔/选题决定。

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
            "INSERT INTO proactive_outbox(content, goal_id, care_id, status, content_hash, "
            "created_at) VALUES (?,?,?,'pending',?,?)",
            (opener, goal_id, care_id, opener_hash, ts))
        outbox_id = cur.lastrowid
        # 0.1.2：把「被改动前的原值」快照下来，唤醒失败时 retry_outbox 据此回滚。
        rollback: dict = {}
        if target_goal is not None:
            rollback["goal"] = {"id": target_goal["id"],
                                "drive_level": float(target_goal["drive_level"]),
                                "updated_at": target_goal.get("updated_at")}
            conn.execute("UPDATE goals SET drive_level=?, updated_at=? WHERE id=?",
                         (PULSE_RESET_DRIVE, ts, target_goal["id"]))
        if target_care is not None:
            rollback["care"] = {"id": target_care["id"],
                                "prompt_count": int(target_care["prompt_count"]),
                                "ignored_count": int(target_care.get("ignored_count") or 0),
                                "status": target_care.get("status", "active"),
                                "resolved_at": target_care.get("resolved_at")}
            new_count = int(target_care["prompt_count"]) + 1
            ignored = int(target_care.get("ignored_count") or 0)
            # 0.1.2：不再无条件提醒到 3 次就 resolved。被无视得越多，越早放下：
            # ignored_count ≥ 2（已连续两次没回应）时，本次提醒后即落地，不再硬提醒。
            if new_count >= 3 or ignored >= 2:
                conn.execute(
                    "UPDATE care_threads SET prompt_count=?, ignored_count=?, "
                    "status='resolved', resolved_at=? WHERE id=?",
                    (new_count, ignored + 1, ts, target_care["id"]))
            else:
                conn.execute(
                    "UPDATE care_threads SET prompt_count=?, ignored_count=? WHERE id=?",
                    (new_count, ignored + 1, target_care["id"]))
        if rollback:
            conn.execute("UPDATE proactive_outbox SET rollback_json=? WHERE id=?",
                         (json.dumps(rollback, ensure_ascii=False), outbox_id))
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
    必须调用 retry_outbox(id) 把它放回 pending（0.1.2 接线），否则这条开场白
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
        # 0.1.3：带出牵挂话题——插件用它做「开场白是否被接住」的闭环判定。
        topic = None
        care_id = row["care_id"] if "care_id" in row.keys() else None
        if care_id is not None:
            crow = conn.execute("SELECT topic FROM care_threads WHERE id=?",
                                (care_id,)).fetchone()
            topic = crow["topic"] if crow is not None else None
        return {"id": row["id"], "content": row["content"],
                "goal_id": row["goal_id"], "care_id": care_id,
                "care_topic": topic, "status": "sent"}
    finally:
        conn.close()


def retry_outbox(outbox_id: int, db_path=DEFAULT_DB) -> dict:
    """0.1.2：唤醒失败补偿——把已标记 sent 的开场白放回 pending，下次轮询重新取走。

    0.1.2：同时回滚 pulse 在发出这条开场白时改动的计数：
      - care_threads.prompt_count / status / resolved_at → 原值
      - goals.drive_level / updated_at → 原值
    回滚只做一次（rolled_back 标记），不会把后来别的 pulse 的改动覆盖掉。
    返回 {"id", "requeued", "rollback": {...} | None}。
    """
    conn = db.connect(db_path)
    try:
        cur = conn.execute(
            "UPDATE proactive_outbox SET status='pending' WHERE id=? AND status='sent'",
            (int(outbox_id),))
        requeued = cur.rowcount
        rollback_report = None
        if requeued > 0:
            row = conn.execute(
                "SELECT rollback_json, rolled_back FROM proactive_outbox WHERE id=?",
                (int(outbox_id),)).fetchone()
            snapshot = None
            if row is not None and not int(row["rolled_back"] or 0):
                try:
                    snapshot = json.loads(row["rollback_json"] or "null")
                except (ValueError, TypeError):
                    snapshot = None
            if isinstance(snapshot, dict):
                report = {"error": None}
                try:
                    goal = snapshot.get("goal")
                    if isinstance(goal, dict) and goal.get("id") is not None:
                        conn.execute(
                            "UPDATE goals SET drive_level=?, updated_at=? WHERE id=?",
                            (float(goal.get("drive_level", 0.5)),
                             goal.get("updated_at"), goal["id"]))
                        report["goal_restored"] = goal["id"]
                    care = snapshot.get("care")
                    if isinstance(care, dict) and care.get("id") is not None:
                        conn.execute(
                            "UPDATE care_threads SET prompt_count=?, ignored_count=?, "
                            "status=?, resolved_at=? "
                            "WHERE id=?",
                            (int(care.get("prompt_count", 0)),
                             int(care.get("ignored_count", 0)),
                             care.get("status", "active"), care.get("resolved_at"),
                             care["id"]))
                        report["care_restored"] = care["id"]
                    conn.execute(
                        "UPDATE proactive_outbox SET rolled_back=1 WHERE id=?",
                        (int(outbox_id),))
                except Exception as e:  # noqa: BLE001 —— 回滚失败保留错误信息
                    report["error"] = f"{type(e).__name__}: {e}"
                rollback_report = report
        conn.commit()
        return {"id": int(outbox_id), "requeued": requeued, "rollback": rollback_report}
    finally:
        conn.close()


def decay_ignored_cares(db_path=DEFAULT_DB, max_ignored: int = 2) -> list[int]:
    """0.1.2：被无视的牵挂逐步降权（daily 调用）。

    ignored_count 在每次 pulse 发出牵挂开场白时 +1；若用户之后回应了（daily 的
    care_sweep 命中话题，或手动 care resolve），牵挂就 resolved。所以一个仍
    active、ignored_count ≥ max_ignored 的牵挂，说明连续多次开口都没被接住。
    对它按 0.7 衰减 salience（下限 0.05），让它不再够格触发主动开口
    （pulse 选题要求 salience ≥ 0.7），而不是硬提醒到 3 次才放下。
    返回被降权的 care id 列表。"""
    conn = db.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT id, salience, ignored_count FROM care_threads "
            "WHERE status='active' AND ignored_count >= ?", (int(max_ignored),)).fetchall()
        decayed = []
        for r in rows:
            new_s = max(0.05, round(float(r["salience"] or 0.5) * 0.7, 4))
            if new_s >= float(r["salience"] or 0.5):
                continue
            conn.execute("UPDATE care_threads SET salience=? WHERE id=?", (new_s, r["id"]))
            decayed.append(r["id"])
        conn.commit()
        return decayed
    finally:
        conn.close()


def check_care_response(text: str, care_id: int | None = None,
                        db_path=DEFAULT_DB) -> dict:
    """0.1.3：主动开口闭环——判断用户刚说的话是否接住了某条牵挂。

    此前「是否被回应」只能等 daily 的 care_sweep 用词面相似度撞，用户换了
    说法回应就永远算「被无视」。现在插件在主动开口后的第一条真实用户消息上
    调这里：
      - 规则优先：话题与用户话语词面相似 ≥0.5 → 接住（与 care_sweep 同口径）；
      - 词面不中：便宜模型判一次（空/失败 → 未接住，保守）；
      - 接住 → resolved（落地），返回被落地的 care id。
    care_id 给定时只查那一条（插件按 outbox.care_id 定向）；否则查全部 active。
    """
    text = str(text or "").strip()
    if not text:
        return {"resolved": [], "checked": 0}
    conn = db.connect(db_path)
    try:
        if care_id is not None:
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM care_threads WHERE id=? AND status='active'",
                (int(care_id),)).fetchall()]
        else:
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM care_threads WHERE status='active'").fetchall()]
    finally:
        conn.close()
    if not rows:
        return {"resolved": [], "checked": 0}

    from . import memory as _memory
    resolved: list[int] = []
    uncertain: list[dict] = []
    for c in rows:
        topic = str(c.get("topic") or "").strip()
        if topic and _memory.similarity(topic, text) >= 0.5:
            resolved.append(c["id"])
        elif topic:
            uncertain.append(c)

    if uncertain:
        listing = "\n".join(f"[{c['id']}] {c['topic']}" for c in uncertain)
        prompt = ("用户刚说了下面这句话。此前助手惦记着这些事（编号列出）。"
                  "判断用户的话是否回应/提到了其中哪些（换了说法也算，完全没提不算）。\n"
                  "只输出 JSON 数组：被回应的编号，如 [3]；一个都没有就输出 []。\n"
                  f"惦记的事：\n{listing}\n用户的话：{text}")
        try:
            raw = llm.cheap_call(prompt).strip()
        except llm.LLMError:
            raw = ""
        if raw:
            start, end = raw.find("["), raw.rfind("]")
            if start != -1 and end > start:
                try:
                    ids = json.loads(raw[start:end + 1])
                except ValueError:
                    ids = []
                valid = {c["id"] for c in uncertain}
                for x in ids if isinstance(ids, list) else []:
                    try:
                        cid = int(x)
                    except (TypeError, ValueError):
                        continue
                    if cid in valid and cid not in resolved:
                        resolved.append(cid)

    if resolved:
        ts = _now_iso()
        conn = db.connect(db_path)
        try:
            ph = ",".join("?" * len(resolved))
            conn.execute(
                f"UPDATE care_threads SET status='resolved', resolved_at=? "
                f"WHERE id IN ({ph}) AND status='active'", [ts] + resolved)
            conn.commit()
        finally:
            conn.close()
    return {"resolved": resolved, "checked": len(rows)}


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
