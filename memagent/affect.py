"""阶段三：情绪 / 注意力层。

状态（独立于对话轮次，存 affect_state 历史；最新行=当前）：
- 情绪：valence / arousal / inertia_decay，每轮先衰减再更新。
- 注意力负载：parallel_tasks / context_occupancy。

双向回路（纯规则）：
- 情绪→注意力：高唤醒 → breadth=low + focus_core=True。
- 注意力→情绪：聚焦计数达阈值 → 上调节点 emotion_arousal（情绪标签）。

注意力残留：任务切换 → 旧聚焦节点加临时 boost，到期强制重置。
输出调制：规则映射 → tone/verbosity/directness/detail_level；低置信加模糊限定。
情绪输入推断：便宜模型（失败兜底 0）。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta

from . import db, llm
from .db import DEFAULT_DB
# 0.1.4：阈值常量移到零依赖的 consts，affect 不再顶层 import system（消除反向依赖）
from .consts import HIGH_DRIVE as HIGH_DRIVE_THRESHOLD

# ---- 阶段三默认参数 ----
DEFAULT_VALENCE = 0.0
DEFAULT_AROUSAL = 0.3
DEFAULT_INERTIA_DECAY = 0.85
DEFAULT_PARALLEL_TASKS = 1
DEFAULT_CONTEXT_OCCUPANCY = 0.0

FOCUS_TAG_THRESHOLD = 3
FOCUS_AROUSAL_BUMP = 0.2

RESIDUE_BOOST = 1.5
RESIDUE_TTL_MINUTES = 10

LOW_CONFIDENCE_THRESHOLD = 0.4
LOW_CONFIDENCE_QUALIFIER = "（此条记忆置信度较低，仅供参考）"

SWITCH_OVERLAP_THRESHOLD = 0.3

HIGH_AROUSAL = 0.7
LOW_AROUSAL = 0.3
HIGH_LOAD_OCCUPANCY = 0.8


def _now_iso(now: datetime | None = None) -> str:
    return (now or datetime.now()).isoformat(timespec="seconds")


# ------------------------------------------------------------------- 情绪状态
def _default_state() -> dict:
    return {
        "valence": DEFAULT_VALENCE,
        "arousal": DEFAULT_AROUSAL,
        "inertia_decay": DEFAULT_INERTIA_DECAY,
        "parallel_tasks": DEFAULT_PARALLEL_TASKS,
        "context_occupancy": DEFAULT_CONTEXT_OCCUPANCY,
    }


def get_state(db_path=DEFAULT_DB) -> dict:
    """返回最新情绪/注意力状态；无历史时返回默认值。"""
    conn = db.connect(db_path)
    try:
        row = conn.execute(
            "SELECT * FROM affect_state ORDER BY id DESC LIMIT 1").fetchone()
        if row is None:
            return _default_state()
        return {
            "valence": row["valence"],
            "arousal": row["arousal"],
            "inertia_decay": row["inertia_decay"],
            "parallel_tasks": row["parallel_tasks"],
            "context_occupancy": row["context_occupancy"],
        }
    finally:
        conn.close()


def update_affect(valence_delta: float = 0.0, arousal_delta: float = 0.0,
                  parallel_tasks: int | None = None,
                  context_occupancy: float | None = None,
                  now: datetime | None = None, db_path=DEFAULT_DB) -> dict:
    """先衰减再叠加输入增量，追加历史行，返回新状态。

    存在 drive_level > 0.8 的活跃目标时，arousal 额外 +0.1（渴望/焦虑）。
    """
    if _has_high_drive_goal(db_path):
        arousal_delta = float(arousal_delta) + 0.1
    prev = get_state(db_path)
    inertia = float(prev["inertia_decay"])
    valence = prev["valence"] * inertia + float(valence_delta)
    arousal = prev["arousal"] * inertia + float(arousal_delta)
    valence = max(-1.0, min(1.0, valence))
    arousal = max(0.0, min(1.0, arousal))
    pt = prev["parallel_tasks"] if parallel_tasks is None else max(1, int(parallel_tasks))
    co = prev["context_occupancy"] if context_occupancy is None else float(context_occupancy)
    co = max(0.0, min(1.0, co))
    conn = db.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO affect_state(valence, arousal, inertia_decay, parallel_tasks, "
            "context_occupancy, created_at) VALUES (?,?,?,?,?,?)",
            (valence, arousal, inertia, pt, co, _now_iso(now)),
        )
        conn.commit()
    finally:
        conn.close()
    return {"valence": valence, "arousal": arousal, "inertia_decay": inertia,
            "parallel_tasks": pt, "context_occupancy": co}


def infer_input_emotion(text: str) -> dict:
    """输入情绪推断：规则词典优先，混合信号才问便宜模型。

    0.1.3：此前每轮无条件调一次模型，而绝大多数输入是中性文本——模型对它们的
    输出也只是 (0, 0.1) 上下的锚定值。现在词典能确定时直接返回（零模型调用、
    零延迟）；只有正负信号同时出现的歧义文本才走模型。失败/空兜底 (0,0)。"""
    ruled = _lexicon_emotion(text)
    if ruled is not None:
        return ruled
    text = (text or "").strip()
    if not text:
        return {"valence": 0.0, "arousal": 0.0}
    prompt = (
        "判断下面这句话的情绪倾向（valence -1~1，arousal 0~1）。只输出 JSON，不要解释：\n"
        '{"valence": <-1 到 1>, "arousal": <0 到 1>}\n'
        "锚定参考：\n"
        "「今天周三」→ {\"valence\": 0, \"arousal\": 0.1}\n"
        "「算了，没事」→ {\"valence\": -0.4, \"arousal\": 0.3}\n"
        "「我受够了！」→ {\"valence\": -0.8, \"arousal\": 0.9}\n"
        "「你猜怎么着！」→ {\"valence\": 0.7, \"arousal\": 0.8}\n"
        "「嗯……让我想想」→ {\"valence\": 0, \"arousal\": 0.2}\n"
        f"文本：{text}"
    )
    try:
        raw = llm.cheap_call(prompt).strip()
    except llm.LLMError:
        return {"valence": 0.0, "arousal": 0.0}
    if not raw:
        return {"valence": 0.0, "arousal": 0.0}
    start, end = raw.find("{"), raw.rfind("}")
    if start != -1 and end > start:
        raw = raw[start:end + 1]
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            return {"valence": 0.0, "arousal": 0.0}
        v = max(-1.0, min(1.0, float(data.get("valence", 0.0))))
        a = max(0.0, min(1.0, float(data.get("arousal", 0.0))))
        return {"valence": v, "arousal": a}
    except (ValueError, TypeError):
        return {"valence": 0.0, "arousal": 0.0}


# --------------------------------------------------------------- 规则词典
# 0.1.3：情绪推断第一层。覆盖常见口语正/负向词与高唤醒标记；命中即返回，
# 正负混合（阴阳怪气/悲喜交加）返回 None 交给模型。词表宁缺毋滥：漏词只是
# 退回旧行为（问模型），误词会直接给出错误情绪。
_POS_WORDS = ("哈哈", "太好", "开心", "高兴", "喜欢", "真棒", "谢谢", "爱你",
              "期待", "兴奋", "好玩", "有意思", "不错", "顺利", "成功")
_NEG_WORDS = ("难受", "难过", "好烦", "烦死", "好累", "累死", "崩溃", "受够",
              "讨厌", "失望", "焦虑", "压力大", "伤心", "生气", "委屈", "糟糕",
              "失败", "算了")
_HIGH_AROUSAL_MARKS = ("！", "!", "？!", "?!")


def _lexicon_emotion(text: str) -> dict | None:
    """词典推断；不确定（正负混合）返回 None。"""
    text = (text or "").strip()
    if not text:
        return {"valence": 0.0, "arousal": 0.0}
    pos = sum(1 for w in _POS_WORDS if w in text)
    neg = sum(1 for w in _NEG_WORDS if w in text)
    if pos > 0 and neg > 0:
        return None  # 混合信号：规则不裁决，交给模型
    excl = 0
    for mark in _HIGH_AROUSAL_MARKS:
        excl += text.count(mark)
    excl = min(excl, 3)
    if pos == 0 and neg == 0:
        # 无任何情绪词：中性基线（对齐模型锚定「今天周三」→ (0, 0.1)），
        # 感叹号只抬唤醒不动效价。
        return {"valence": 0.0, "arousal": min(1.0, 0.1 + 0.15 * excl)}
    if pos > 0:
        valence = min(1.0, 0.3 + 0.15 * pos)
    else:
        valence = max(-1.0, -(0.3 + 0.15 * neg))
    arousal = min(1.0, 0.3 + 0.1 * (pos + neg) + 0.15 * excl)
    return {"valence": valence, "arousal": arousal}


# --------------------------------------------------------------- 情绪→注意力
def _has_high_drive_goal(db_path=DEFAULT_DB) -> bool:
    """是否存在 drive_level > 0.8 的活跃目标（渴望/焦虑来源）。库未初始化视为无。"""
    try:
        conn = db.connect(db_path)
        try:
            row = conn.execute(
                "SELECT 1 FROM goals WHERE status IN ('pending','active') "
                "AND drive_level > ? LIMIT 1", (HIGH_DRIVE_THRESHOLD,)).fetchone()
            return row is not None
        finally:
            conn.close()
    except sqlite3.OperationalError:
        return False


def emotion_to_attention(state: dict) -> dict:
    """高唤醒窄化注意力：breadth 降低 + focus_core。"""
    arousal = float(state["arousal"])
    if arousal >= HIGH_AROUSAL:
        return {"breadth": "low", "focus_core": True}
    if arousal <= LOW_AROUSAL:
        return {"breadth": "high", "focus_core": False}
    return {"breadth": "med", "focus_core": False}


# --------------------------------------------------------------- 注意力→情绪
def note_focus(node_ids, now: datetime | None = None, db_path=DEFAULT_DB) -> dict:
    """聚焦计数 +1；返回 {node_id: focus_count}。"""
    ids = [int(x) for x in (node_ids or []) if x is not None]
    if not ids:
        return {}
    ts = _now_iso(now)
    conn = db.connect(db_path)
    try:
        for nid in ids:
            conn.execute(
                "INSERT INTO attention_focus(node_id, focus_count, last_focused_at) "
                "VALUES (?, 1, ?) "
                "ON CONFLICT(node_id) DO UPDATE SET "
                "focus_count=focus_count+1, last_focused_at=excluded.last_focused_at",
                (nid, ts),
            )
        conn.commit()
        placeholders = ",".join("?" * len(ids))
        rows = conn.execute(
            f"SELECT node_id, focus_count FROM attention_focus WHERE node_id IN ({placeholders})",
            ids).fetchall()
        return {r["node_id"]: r["focus_count"] for r in rows}
    finally:
        conn.close()


def attention_to_emotion(node_ids=None, now: datetime | None = None,
                         db_path=DEFAULT_DB) -> list[dict]:
    """聚焦计数达阈值的节点上调 emotion_arousal（情绪标签），每节点只标一次。"""
    conn = db.connect(db_path)
    try:
        if node_ids is None:
            rows = conn.execute(
                "SELECT * FROM attention_focus WHERE tagged=0 AND focus_count>=?",
                (FOCUS_TAG_THRESHOLD,)).fetchall()
        else:
            ids = [int(x) for x in (node_ids or []) if x is not None]
            if not ids:
                return []
            placeholders = ",".join("?" * len(ids))
            rows = conn.execute(
                f"SELECT * FROM attention_focus WHERE tagged=0 AND focus_count>=? "
                f"AND node_id IN ({placeholders})",
                [FOCUS_TAG_THRESHOLD] + ids).fetchall()
        tagged = []
        for r in rows:
            nid = r["node_id"]
            node = conn.execute(
                "SELECT emotion_arousal FROM nodes WHERE id=?", (nid,)).fetchone()
            if node is None:
                continue
            new_a = min(1.0, float(node["emotion_arousal"]) + FOCUS_AROUSAL_BUMP)
            conn.execute("UPDATE nodes SET emotion_arousal=? WHERE id=?", (new_a, nid))
            conn.execute("UPDATE attention_focus SET tagged=1 WHERE node_id=?", (nid,))
            tagged.append({"node_id": nid, "emotion_arousal": new_a})
        conn.commit()
        return tagged
    finally:
        conn.close()


# --------------------------------------------------------------- 注意力残留
def on_task_switch(old_node_ids=None, now: datetime | None = None,
                   db_path=DEFAULT_DB) -> list[dict]:
    """任务切换：给旧聚焦节点加临时 boost（到期重置）；清空当前 focus。"""
    conn = db.connect(db_path)
    try:
        if old_node_ids is None:
            old_node_ids = [r["node_id"] for r in
                            conn.execute("SELECT node_id FROM attention_focus").fetchall()]
        ids = [int(x) for x in (old_node_ids or []) if x is not None]
        base = now or datetime.now()
        expires = _now_iso(base + timedelta(minutes=RESIDUE_TTL_MINUTES))
        created = _now_iso(base)
        out = []
        for nid in ids:
            conn.execute(
                "INSERT INTO attention_residue(node_id, boost, expires_at, created_at) "
                "VALUES (?,?,?,?)",
                (nid, RESIDUE_BOOST, expires, created))
            out.append({"node_id": nid, "boost": RESIDUE_BOOST, "expires_at": expires})
        conn.execute("DELETE FROM attention_focus")
        conn.commit()
        return out
    finally:
        conn.close()


def active_residue(now: datetime | None = None, db_path=DEFAULT_DB) -> dict[int, float]:
    """未过期残留的 {node_id: boost}（同节点多条取最大）。"""
    ts = _now_iso(now)
    conn = db.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT node_id, boost FROM attention_residue WHERE expires_at > ?", (ts,)
        ).fetchall()
        out: dict[int, float] = {}
        for r in rows:
            nid = r["node_id"]
            out[nid] = max(out.get(nid, 1.0), float(r["boost"]))
        return out
    finally:
        conn.close()


def reset_residue(now: datetime | None = None, db_path=DEFAULT_DB) -> int:
    """强制重置：删除已过期残留，返回删除条数。"""
    ts = _now_iso(now)
    conn = db.connect(db_path)
    try:
        cur = conn.execute("DELETE FROM attention_residue WHERE expires_at <= ?", (ts,))
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


def detect_task_switch(prev_text: str, new_text: str,
                       threshold: float = SWITCH_OVERLAP_THRESHOLD) -> bool:
    """规则判定任务切换：新文本与旧文本重叠率 < 阈值。"""
    if not prev_text or not new_text:
        return False
    from .memory import similarity
    return similarity(new_text, prev_text) < threshold


# ------------------------------------------------------------------ 输出调制
def modulate_output(state: dict, attention: dict,
                    low_confidence: bool = False, db_path=DEFAULT_DB) -> dict:
    """规则映射：情绪+注意力 → 生成参数；低置信附加模糊限定。

    阈值表来自参数 modulate_map（system.get_param_json），可在线调节+回滚。
    """
    from . import system as _sys
    m = _sys.get_param_json("modulate_map", None, db_path=db_path) or {}
    if not isinstance(m, dict):
        m = {}
    high_arousal = float(m.get("high_arousal", HIGH_AROUSAL))
    low_arousal = float(m.get("low_arousal", LOW_AROUSAL))
    high_valence = float(m.get("high_valence", 0.3))
    low_valence = float(m.get("low_valence", -0.3))
    high_occupancy = float(m.get("high_occupancy", HIGH_LOAD_OCCUPANCY))

    v = float(state["valence"])
    a = float(state["arousal"])
    pt = int(state["parallel_tasks"])
    co = float(state["context_occupancy"])

    if a >= high_arousal:
        tone = "紧迫"
    elif v <= low_valence:
        tone = "低落"
    elif v >= high_valence:
        tone = "兴奋"
    else:
        tone = "平静"

    # 阶段六：存在高驱动力目标时，tone 向兴奋/紧迫偏移
    if tone in ("平静", "低落") and _has_high_drive_goal(db_path):
        tone = "紧迫" if v < 0 else "兴奋"

    verbosity = "低" if (co >= high_occupancy or pt > 1) else "中"
    directness = "高" if a >= high_arousal else "低"
    detail_level = "低" if a >= high_arousal else "中"

    return {
        "tone": tone,
        "verbosity": verbosity,
        "directness": directness,
        "detail_level": detail_level,
        "qualifier": LOW_CONFIDENCE_QUALIFIER if low_confidence else "",
    }
