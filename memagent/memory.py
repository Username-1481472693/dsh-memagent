"""三层记忆 + recall/write（阶段一，阶段二增补 recall 集成）。

- 工作记忆：不落库（存 DSH context window）；recall 返回 <= limit 条供注入。
- 短期缓冲：write_turn 只写原始 turn 日志；consume_buffer 做每日消费标记（不整理）。
- 长期记忆：世界树节点/边显式 CRUD；recall 命中节点写回访问计数与 retention 衰减。

阶段二新增 recall_with_hooks：先钩子层（匹配/优先级/冷却/负向抑制）再 recall。
“机制”均为纯规则；语义判断在 hooks / llm 侧按需调模型。
"""

from __future__ import annotations

import math
import re
import sqlite3
from collections import deque
from datetime import datetime
from pathlib import Path

from . import db

DEFAULT_DB: Path = Path(__file__).resolve().parent / "mem.db"

_RECALL_LIMIT_MAX = 8  # 每轮注入硬上限
# 低置信节点才标记「待失真重构」（避免每天全量重写 + 版本链膨胀）
PENDING_RECONSTRUCT_CONFIDENCE = 0.4

_ASCII_WORD = re.compile(r"[a-zA-Z0-9]+")


# --------------------------------------------------------------------------- 时间
def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _day_of(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d")


def _parse_dt(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


# ----------------------------------------------------------------- 衰减（纯规则）
def effective_lambda(importance: float, emotion_arousal: float, base_lambda: float) -> float:
    """λ 由 importance 与 emotion_arousal 调低。

    因子 = 2.0 - importance - emotion_arousal：
    - importance=emotion=1   -> 因子 0，不衰减
    - importance=emotion=0.5 -> 因子 1.0，基准衰减
    - importance=emotion=0   -> 因子 2.0，加速衰减
    """
    importance = max(0.0, min(1.0, float(importance)))
    emotion_arousal = max(0.0, min(1.0, float(emotion_arousal)))
    return max(0.0, float(base_lambda) * (2.0 - importance - emotion_arousal))


def compute_retention(now: datetime, last_access: datetime | None,
                      created_at: datetime | None, access_count: int,
                      importance: float, emotion_arousal: float,
                      base_lambda: float) -> float:
    """retention = exp(-λ·Δt / (1 + access_count))。"""
    anchor = last_access or created_at
    if anchor is None:
        return 1.0
    delta_days = max(0.0, (now - anchor).total_seconds() / 86400.0)
    lam = effective_lambda(importance, emotion_arousal, base_lambda)
    return math.exp(-lam * delta_days / (1.0 + max(0, int(access_count))))


def refresh_retention(now: datetime | None = None, db_path=DEFAULT_DB) -> int:
    """批量刷新全部 active 节点的 retention（冷节点遗忘）。

    recall 只写回被召回的节点；长期未被访问的节点在这里统一衰减，
    保证「时效性/遗忘」对冷节点同样生效（daily 修剪步骤依赖它）。
    返回刷新条数。
    """
    now = now or datetime.now()
    conn = db.connect(db_path)
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM nodes WHERE status='active'").fetchall()]
        for r in rows:
            retention = compute_retention(
                now, _parse_dt(r["last_access"]), _parse_dt(r["created_at"]),
                r["access_count"], r["importance"], r["emotion_arousal"],
                r["decay_lambda"])
            conn.execute("UPDATE nodes SET retention=? WHERE id=?",
                         (retention, r["id"]))
        conn.commit()
        return len(rows)
    finally:
        conn.close()


# ----------------------------------------------------------------- 相似度（降级）
def tokenize(text: str) -> set[str]:
    """无外部依赖的降级分词：ASCII 词 + CJK 单字/双字。阶段二/四可换 embedding。"""
    tokens: set[str] = set()
    text = text or ""
    tokens.update(_ASCII_WORD.findall(text.lower()))
    cjk = "".join(ch for ch in text if "\u4e00" <= ch <= "\u9fff")
    for i in range(len(cjk) - 1):
        tokens.add(cjk[i:i + 2])
    tokens.update(cjk)
    return tokens


# ----------------------------------------------------------------- 倒排索引
def _index_node(conn, node_id: int, content: str) -> None:
    """刷新单个节点的 token 索引条目（先清后插）。"""
    conn.execute("DELETE FROM node_index WHERE node_id=?", (node_id,))
    tokens = list(tokenize(content))
    if tokens:
        conn.executemany(
            "INSERT OR IGNORE INTO node_index(token, node_id) VALUES (?,?)",
            [(t, node_id) for t in tokens])


def refresh_node_index(node_id: int, db_path=DEFAULT_DB) -> None:
    """节点内容变更后刷新其倒排索引（add/merge/reconstruct/root_revise 共用）。"""
    conn = db.connect(db_path)
    try:
        row = conn.execute("SELECT id, content FROM nodes WHERE id=?", (node_id,)).fetchone()
        if row is not None:
            _index_node(conn, node_id, row["content"])
        conn.commit()
    finally:
        conn.close()


def rebuild_index(db_path=DEFAULT_DB) -> int:
    """全量重建倒排索引（daily 兜底，防增量维护漂移）。返回索引条数。"""
    conn = db.connect(db_path)
    try:
        conn.execute("DELETE FROM node_index")
        rows = conn.execute("SELECT id, content FROM nodes").fetchall()
        for r in rows:
            _index_node(conn, r["id"], r["content"])
        conn.commit()
        return conn.execute("SELECT COUNT(*) FROM node_index").fetchone()[0]
    finally:
        conn.close()


def similarity(query: str, content: str) -> float:
    """查询覆盖率（不对称）：|query_tokens ∩ content_tokens| / |query_tokens|。"""
    q = tokenize(query)
    if not q:
        return 0.0
    c = tokenize(content)
    return len(q & c) / len(q)


# ----------------------------------------------------------------- 长期记忆 CRUD
def add_node(node_type: str, content: str, protect_level: int = 3,
             importance: float = 0.5, emotion_arousal: float = 0.5,
             confidence: float = 0.5, decay_lambda: float = 0.05,
             embedding: str | None = None, expires_at: str | None = None,
             db_path=DEFAULT_DB) -> int:
    """显式创建长期记忆节点（阶段一不自动写树，写树在阶段四）。"""
    if node_type not in db.NODE_TYPES:
        raise ValueError(f"node_type 必须是 {db.NODE_TYPES}")
    if not 0 <= protect_level <= 3:
        raise ValueError("protect_level 必须在 0~3")
    # 评分 clamp [0,1]：调用方（模型/测试）传越界值不污染衰减公式
    importance = max(0.0, min(1.0, float(importance)))
    emotion_arousal = max(0.0, min(1.0, float(emotion_arousal)))
    confidence = max(0.0, min(1.0, float(confidence)))
    decay_lambda = max(0.0, min(1.0, float(decay_lambda)))
    conn = db.connect(db_path)
    try:
        cur = conn.execute(
            "INSERT INTO nodes(type, protect_level, content, embedding, created_at, "
            "importance, emotion_arousal, confidence, decay_lambda, expires_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (node_type, protect_level, content, embedding, _now_iso(),
             importance, emotion_arousal, confidence, decay_lambda, expires_at),
        )
        _index_node(conn, cur.lastrowid, content)
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def get_node(node_id: int, db_path=DEFAULT_DB) -> dict | None:
    conn = db.connect(db_path)
    try:
        row = conn.execute("SELECT * FROM nodes WHERE id=?", (node_id,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def list_nodes(node_type: str | None = None, db_path=DEFAULT_DB) -> list[dict]:
    conn = db.connect(db_path)
    try:
        if node_type:
            rows = conn.execute(
                "SELECT * FROM nodes WHERE type=? ORDER BY id", (node_type,)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM nodes ORDER BY id").fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def set_root(content: str = "（自传体根：内容待填充）", protect_level: int = 0,
             db_path=DEFAULT_DB) -> int:
    """确保存在唯一根节点；已存在则返回现有 id，不重复建。"""
    conn = db.connect(db_path)
    try:
        row = conn.execute("SELECT id FROM nodes WHERE type='root' LIMIT 1").fetchone()
        if row:
            return row["id"]
        return add_node("root", content, protect_level=protect_level,
                        importance=1.0, emotion_arousal=0.5, db_path=db_path)
    finally:
        conn.close()


def add_edge(source_id: int, target_id: int, edge_type: str = "tree",
             weight: float = 1.0, db_path=DEFAULT_DB) -> int:
    if edge_type not in db.EDGE_TYPES:
        raise ValueError(f"edge_type 必须是 {db.EDGE_TYPES}")
    conn = db.connect(db_path)
    try:
        cur = conn.execute(
            "INSERT INTO edges(source_id, target_id, edge_type, weight, created_at) "
            "VALUES (?,?,?,?,?)",
            (source_id, target_id, edge_type, weight, _now_iso()),
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def children_of(node_id: int, db_path=DEFAULT_DB) -> list[dict]:
    conn = db.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT n.* FROM edges e JOIN nodes n ON n.id = e.target_id "
            "WHERE e.source_id=? AND e.edge_type='tree' ORDER BY n.id",
            (node_id,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


# ----------------------------------------------------------------- 定向遗忘
def descendants(conn, node_id: int) -> list[int]:
    """沿 tree 边 BFS 收集全部后代节点 id（公开接口，system.timeline 等使用）。"""
    seen: set[int] = set()
    frontier = [node_id]
    while frontier:
        cur = frontier.pop()
        for r in conn.execute(
                "SELECT target_id FROM edges WHERE source_id=? AND edge_type='tree'", (cur,)):
            t = r["target_id"]
            if t not in seen:
                seen.add(t)
                frontier.append(t)
    return sorted(seen)


# 兼容旧名（历史内部调用）
_descendants = descendants


def forget(node_id: int, subtree: bool = False, db_path=DEFAULT_DB) -> dict:
    """定向遗忘：active → suppressed（不检索）；可 unforget 撤销。

    保护等级铁壁：protect_level <= 1（根/主干/自我）拒绝遗忘，防止误伤骨架。
    """
    node = get_node(node_id, db_path=db_path)
    if node is None:
        raise ValueError(f"node #{node_id} 不存在")
    if int(node["protect_level"]) <= 1:
        raise ValueError(
            f"node #{node_id} protect_level={node['protect_level']}，"
            "根/主干/自我节点不可定向遗忘")
    conn = db.connect(db_path)
    try:
        targets = [node_id] + (_descendants(conn, node_id) if subtree else [])
        done = []
        for t in targets:
            cur = conn.execute(
                "UPDATE nodes SET status='suppressed' WHERE id=? AND status='active'", (t,))
            if cur.rowcount:
                done.append(t)
                conn.execute(
                    "INSERT INTO node_events(node_id, event, detail, created_at) "
                    "VALUES (?,?,?,?)",
                    (t, "forget", "subtree" if subtree else "", _now_iso()))
        conn.commit()
        return {"forgotten": done}
    finally:
        conn.close()


def unforget(node_id: int, subtree: bool = False, db_path=DEFAULT_DB) -> dict:
    """撤销定向遗忘：suppressed → active。"""
    conn = db.connect(db_path)
    try:
        targets = [node_id] + (_descendants(conn, node_id) if subtree else [])
        done = []
        for t in targets:
            cur = conn.execute(
                "UPDATE nodes SET status='active' WHERE id=? AND status='suppressed'", (t,))
            if cur.rowcount:
                done.append(t)
                conn.execute(
                    "INSERT INTO node_events(node_id, event, detail, created_at) "
                    "VALUES (?,?,?,?)",
                    (t, "unforget", "subtree" if subtree else "", _now_iso()))
        conn.commit()
        return {"unforgotten": done}
    finally:
        conn.close()


# ----------------------------------------------------------------- 情境锚簇拉取
def pull_cluster(target_id: int, radius: int | float = 1,
                 db_path=DEFAULT_DB) -> list[dict]:
    """沿 tree 边按半径拉出锚点及其后代（active 节点），返回簇条目列表。"""
    if radius is None:
        radius = 1
    radius = max(0, int(radius))
    conn = db.connect(db_path)
    try:
        depth = {target_id: 0}
        frontier = deque([target_id])
        cluster = []
        while frontier:
            cur = frontier.popleft()
            row = conn.execute(
                "SELECT * FROM nodes WHERE id=? AND status='active'", (cur,)).fetchone()
            if row is not None:
                cluster.append(dict(row))
            if depth[cur] >= radius:
                continue
            for r in conn.execute(
                    "SELECT target_id FROM edges WHERE source_id=? AND edge_type='tree'",
                    (cur,)):
                t = r["target_id"]
                if t not in depth:
                    depth[t] = depth[cur] + 1
                    frontier.append(t)
    finally:
        conn.close()
    return [{
        "id": n["id"], "source": "cluster",
        "content": n["content"],
        "score": round(float(n["retention"]), 4),
        "confidence": float(n["confidence"]),
        "cluster_anchor": target_id,
    } for n in cluster]


def _apply_cluster(items: list[dict], injections: list[dict], limit: int,
                   db_path) -> list[dict]:
    """情境锚触发时把记忆簇并入召回结果（按分排序后截断 limit）。"""
    from . import system as _sys
    default_radius = _sys.get_param_float("cluster_radius", 1, db_path=db_path)
    cluster_items: list[dict] = []
    for inj in (injections or []):
        if inj.get("hook_type") == "context_anchor" and inj.get("target_id") is not None:
            radius = inj.get("recall_radius") or default_radius
            cluster_items.extend(pull_cluster(inj["target_id"], radius=radius,
                                              db_path=db_path))
    if not cluster_items:
        return items
    node_like = {it["id"]: it for it in items if it["source"] in ("node", "cluster")}
    for cit in cluster_items:
        existing = node_like.get(cit["id"])
        if existing is None or cit["score"] > existing["score"]:
            node_like[cit["id"]] = cit
    merged = [it for it in items if it["source"] == "turn"] + list(node_like.values())
    merged.sort(key=lambda x: (-x["score"], x["source"]))
    cap = max(1, min(int(limit), _RECALL_LIMIT_MAX))
    return merged[:cap]


# ----------------------------------------------------------------- recall / write
def recall(query: str, context: list[str] | None = None, limit: int = 8,
           db_path=DEFAULT_DB,
           suppressions: list[dict] | None = None,
           boost_map: dict[int, float] | None = None,
           focus_core: bool = False,
           breadth: str | None = None) -> list[dict]:
    """树检索 + 短期缓冲加权，返回 <= 8 条；命中节点写回访问与衰减。

    - suppressions：负向钩子抑制项 [{target_id, factor}]，命中节点分 ×factor。
    - boost_map：注意力残留 {node_id: boost}，命中节点分 ×boost。
    - focus_core：True 时高 importance 节点加权（窄化注意力偏核心）。
    - breadth：'low'/'med'/'high'，控制短期缓冲取数（low=2, med=10, high=100）。
    """
    limit = max(1, min(int(limit), _RECALL_LIMIT_MAX))
    now = datetime.now()
    sup_map: dict[int, float] = {}
    for s in (suppressions or []):
        try:
            sup_map[int(s["target_id"])] = float(s["factor"])
        except (KeyError, TypeError, ValueError):
            continue
    boost = boost_map or {}
    turn_limit = {"low": 2, "med": 10}.get(breadth or "high", 100)
    conn = db.connect(db_path)
    try:
        # 1) 长期树检索：倒排索引取候选（token 重合数排序取前 200，避免全表扫描）；
        #    索引为空（旧库首次）时退回全表扫描，daily 会全量重建索引
        q_tokens = list(tokenize(query))
        indexed = conn.execute("SELECT COUNT(*) FROM node_index").fetchone()[0]
        if indexed and q_tokens:
            placeholders = ",".join("?" * len(q_tokens))
            candidates = conn.execute(
                f"SELECT n.*, COUNT(*) AS _overlap FROM node_index i "
                f"JOIN nodes n ON n.id = i.node_id AND n.status='active' "
                f"WHERE i.token IN ({placeholders}) "
                f"GROUP BY i.node_id ORDER BY _overlap DESC LIMIT 200",
                q_tokens).fetchall()
        else:
            candidates = conn.execute(
                "SELECT * FROM nodes WHERE status='active'").fetchall()
        node_items: list[dict] = []
        for r in candidates:
            sim = similarity(query, r["content"])
            if sim <= 0.0:
                continue
            last_access = _parse_dt(r["last_access"])
            created_at = _parse_dt(r["created_at"])
            anchor = last_access or created_at
            age_days = (now - anchor).total_seconds() / 86400.0 if anchor else 0.0
            recency = math.exp(-age_days / 7.0)
            score = 0.6 * sim + 0.25 * r["retention"] + 0.15 * recency
            if focus_core:
                score += 0.15 * float(r["importance"])
            b = boost.get(r["id"])
            if b is not None:
                score *= float(b)
            factor = sup_map.get(r["id"])
            if factor is not None:
                score *= factor
            item = {
                "id": r["id"], "source": "node",
                "content": r["content"], "score": round(score, 4),
                "confidence": float(r["confidence"]),
            }
            if b is not None:
                item["boosted"] = True
                item["boost"] = float(b)
            if factor is not None:
                item["suppressed"] = True
                item["suppressed_factor"] = factor
            node_items.append(item)

        # 1.5) 干扰抑制边：同现的低分节点压低（规则，参数见 consolidate.SUPPRESS_SCORE_FACTOR）
        edge_pairs = [(r["source_id"], r["target_id"]) for r in conn.execute(
            "SELECT source_id, target_id FROM edges "
            "WHERE edge_type='suppress' AND status='active'").fetchall()]
        if edge_pairs:
            from . import consolidate as _consolidate
            factor = _consolidate.SUPPRESS_SCORE_FACTOR
            by_id = {it["id"]: it for it in node_items}
            for ea, eb in edge_pairs:
                ia, ib = by_id.get(ea), by_id.get(eb)
                if ia is None or ib is None or ia["score"] == ib["score"]:
                    continue
                loser = ia if ia["score"] < ib["score"] else ib
                loser["score"] = round(loser["score"] * factor, 4)
                loser["edge_suppressed"] = True
                loser["edge_suppress_factor"] = factor

        # 2) 短期缓冲加权：当日原始 turn，按新近度；breadth 控制取数
        turn_items: list[dict] = []
        today = _day_of(now)
        for r in conn.execute(
                "SELECT * FROM turns WHERE day=? ORDER BY id DESC LIMIT ?",
                (today, turn_limit)).fetchall():
            ts = _parse_dt(r["timestamp"])
            age_days = (now - ts).total_seconds() / 86400.0 if ts else 1.0
            recency = math.exp(-age_days)
            turn_items.append({
                "id": r["id"], "source": "turn",
                "content": r["user_msg"], "score": round(recency, 4),
                "confidence": 1.0,
            })

        merged = turn_items + node_items
        merged.sort(key=lambda x: (-x["score"], x["source"]))
        result = merged[:limit]

        # 3) 写回被召回节点的访问计数与 retention 衰减；
        #    仅低置信节点标记「待失真重构」（选择性标记，防每日全量重写）
        for it in result:
            if it["source"] != "node":
                continue
            r = conn.execute("SELECT * FROM nodes WHERE id=?", (it["id"],)).fetchone()
            if r is None:
                continue
            retention = compute_retention(
                now, _parse_dt(r["last_access"]), _parse_dt(r["created_at"]),
                r["access_count"], r["importance"], r["emotion_arousal"], r["decay_lambda"],
            )
            mark = 1 if float(r["confidence"]) < PENDING_RECONSTRUCT_CONFIDENCE else 0
            conn.execute(
                "UPDATE nodes SET last_access=?, access_count=access_count+1, retention=?, "
                "pending_reconstruct=? "
                "WHERE id=?",
                (_now_iso(), retention, mark, it["id"]),
            )
        conn.commit()
        return result
    finally:
        conn.close()


def recall_with_hooks(query: str, context: list[str] | None = None,
                      limit: int = 8, db_path=DEFAULT_DB) -> dict:
    """每轮统一入口：先钩子（匹配/优先级/冷却/负向抑制），再 recall 并施加抑制。

    返回 {memory, injections, suppressions, triggers, suppressed_log}。
    正向注入的 hint 交由 DSH 拼进上下文；情境锚的簇拉取已实现（_apply_cluster）。
    """
    from . import hooks as _hooks  # 局部导入，避免 memory <-> hooks 顶层循环

    effect = _hooks.apply_hooks(query, context, db_path=db_path)
    items = recall(query, context=context, limit=limit,
                   suppressions=effect["suppressions"], db_path=db_path)
    items = _apply_cluster(items, effect["injections"], limit, db_path)
    if effect["triggered"]:
        from . import system as _sys
        _sys.log_recalled(effect["triggered"], query, items, db_path=db_path)
    return {
        "memory": items,
        "injections": effect["injections"],
        "suppressions": effect["suppressions"],
        "triggers": effect["triggered"],
        "suppressed_log": effect["suppressed_log"],
    }


def recall_with_affect(query: str, context: list[str] | None = None,
                       limit: int = 8, db_path=DEFAULT_DB,
                       valence_delta: float | None = None,
                       arousal_delta: float | None = None,
                       parallel_tasks: int | None = None,
                       context_occupancy: float | None = None,
                       now: datetime | None = None) -> dict:
    """阶段三统一入口：情绪更新→注意力约束→钩子→召回→聚焦回写→输出调制。

    valence_delta/arousal_delta 为 None 时用便宜模型推断（失败兜底 0）。
    返回 {memory, injections, suppressions, triggers, suppressed_log,
          state, attention, output, low_confidence, qualifier, residue, tagged}。
    """
    from . import affect as _affect
    from . import hooks as _hooks

    if valence_delta is None or arousal_delta is None:
        inferred = _affect.infer_input_emotion(query)
        if valence_delta is None:
            valence_delta = inferred["valence"]
        if arousal_delta is None:
            arousal_delta = inferred["arousal"]

    state = _affect.update_affect(
        valence_delta=valence_delta, arousal_delta=arousal_delta,
        parallel_tasks=parallel_tasks, context_occupancy=context_occupancy,
        now=now, db_path=db_path)
    attention = _affect.emotion_to_attention(state)

    # 任务切换闭环（阶段四接线）：上轮查询与本轮重叠率低 → 旧聚焦节点转残留 boost，
    # 焦点计数清空；残留 boost 供本轮 recall 使用（切回旧任务时旧记忆易找回）。
    from . import system as _sys
    prev_query = _sys.get_param("_last_query", "", db_path=db_path)
    if prev_query and _affect.detect_task_switch(prev_query, query):
        _affect.on_task_switch(now=now, db_path=db_path)
    residue = _affect.active_residue(now=now, db_path=db_path)

    effect = _hooks.apply_hooks(query, context, now=now, db_path=db_path)
    items = recall(query, context=context, limit=limit,
                   suppressions=effect["suppressions"],
                   boost_map=residue, focus_core=attention["focus_core"],
                   breadth=attention["breadth"], db_path=db_path)
    items = _apply_cluster(items, effect["injections"], limit, db_path)
    if effect["triggered"]:
        from . import system as _sys
        _sys.log_recalled(effect["triggered"], query, items, db_path=db_path)

    node_ids = [it["id"] for it in items if it["source"] == "node"]
    _affect.note_focus(node_ids, now=now, db_path=db_path)
    tagged = _affect.attention_to_emotion(node_ids, now=now, db_path=db_path)
    _sys.set_param_raw("_last_query", query, db_path=db_path)

    low_conf = any(float(it.get("confidence", 1.0)) < _affect.LOW_CONFIDENCE_THRESHOLD
                   for it in items)
    for it in items:
        if float(it.get("confidence", 1.0)) < _affect.LOW_CONFIDENCE_THRESHOLD:
            it["low_confidence"] = True
    output = _affect.modulate_output(state, attention, low_confidence=low_conf,
                                     db_path=db_path)

    # 阶段七：人格底色 / 活跃目标 / 最新内省（追加键，不改原有键）
    from . import seed as _seed
    try:
        sd = _seed.get_seed(db_path=db_path)
        seed_bias = {"name": sd.get("name"), "values": list(sd.get("values", [])),
                     "voice": dict(sd.get("voice", {}))}
    except Exception:
        seed_bias = {"name": None, "values": [], "voice": {}}
    try:
        gconn = db.connect(db_path)
        try:
            grows = gconn.execute(
                "SELECT id, content, drive_level, status FROM goals "
                "WHERE status IN ('pending','active') "
                "ORDER BY drive_level DESC, id ASC LIMIT 5").fetchall()
            active_goals = [{"id": r["id"], "content": r["content"],
                             "drive_level": r["drive_level"], "status": r["status"]}
                            for r in grows]
        finally:
            gconn.close()
    except sqlite3.OperationalError as e:
        if "no such table" not in str(e):
            raise
        active_goals = []
    try:
        rconn = db.connect(db_path)
        try:
            rrow = rconn.execute(
                "SELECT content, created_at FROM reflections "
                "ORDER BY id DESC LIMIT 1").fetchone()
        finally:
            rconn.close()
        latest_reflection = {"content": rrow["content"],
                             "created_at": rrow["created_at"]} if rrow else None
    except sqlite3.OperationalError as e:
        if "no such table" not in str(e):
            raise
        latest_reflection = None

    # 方案二·双模交互：意图队列注入（好奇心引擎/目标树产出，DSH 在回复中自然带出）
    inject_n = 0
    pending_intents: list[dict] = []
    try:
        inject_n = int(_sys.get_param_int("intent_inject_count", 2, db_path=db_path))
        pending_intents = _sys.take_pending_intents(limit=inject_n, db_path=db_path)
    except Exception:
        pending_intents = []

    return {
        "memory": items,
        "injections": effect["injections"],
        "suppressions": effect["suppressions"],
        "triggers": effect["triggered"],
        "suppressed_log": effect["suppressed_log"],
        "state": state,
        "attention": attention,
        "output": output,
        "low_confidence": low_conf,
        "qualifier": output["qualifier"],
        "residue": residue,
        "tagged": tagged,
        "seed_bias": seed_bias,
        "active_goals": active_goals,
        "latest_reflection": latest_reflection,
        "pending_intents": pending_intents,
    }


def write_turn(session_id: str, user_msg: str, assistant_msg: str | None = None,
               round_id: int | None = None, timestamp: str | None = None,
               is_fictional: bool = False, db_path=DEFAULT_DB) -> int:
    """只写原始 turn 日志到短期缓冲，不做任何抽取/打分/合并/写树。

    is_fictional=True：角色扮演/虚构回合（对标 feiyuos adoptedLifeTurn），
    每日整理跳过，不污染长期记忆。
    """
    ts = timestamp or _now_iso()
    dt = _parse_dt(ts) or datetime.now()
    conn = db.connect(db_path)
    try:
        cur = conn.execute(
            "INSERT INTO turns(session_id, round_id, user_msg, assistant_msg, timestamp, "
            "day, is_fictional) VALUES (?,?,?,?,?,?,?)",
            (session_id, round_id, user_msg, assistant_msg, ts, _day_of(dt),
             1 if is_fictional else 0),
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def consume_buffer(day: str | None = None, db_path=DEFAULT_DB) -> list[dict]:
    """取当日未消费 turn 并标记已消费（只标记本次读到的 id，防竞态丢数据）。"""
    day = day or _day_of(datetime.now())
    now = _now_iso()
    conn = db.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT * FROM turns WHERE day=? AND consumed_at IS NULL ORDER BY id", (day,)
        ).fetchall()
        ids = [r["id"] for r in rows]
        if ids:
            placeholders = ",".join("?" * len(ids))
            conn.execute(
                f"UPDATE turns SET consumed_at=? WHERE id IN ({placeholders})",
                [now] + ids)
        conn.commit()
        return [dict(r) for r in rows]
    finally:
        conn.close()
