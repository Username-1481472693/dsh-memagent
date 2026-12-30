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
import json
import sqlite3
from collections import Counter, deque
from datetime import datetime
from pathlib import Path

from . import consts, db

DEFAULT_DB: Path = Path(__file__).resolve().parent / "mem.db"

_RECALL_LIMIT_MAX = 8  # 每轮注入硬上限
# 低置信节点才标记「待失真重构」（避免每天全量重写 + 版本链膨胀）
PENDING_RECONSTRUCT_CONFIDENCE = consts.PENDING_RECONSTRUCT_CONFIDENCE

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


def value_base(retention: float, anchor_iso: str | None,
               now: datetime | None = None) -> float:
    """0.1.4：价值通道的预计算基础分 = 0.25·retention + 0.15·recency。

    recall 用它对候选做 Top-K 预筛（不再每轮全表算分）。与 recall 里原本的
    价值分公式的前两项完全一致（recency = exp(-Δt_days/7)），anchor 取
    last_access 或 created_at。importance 项只在 focus_core 时按候选集现算。"""
    now = now or datetime.now()
    anchor = _parse_dt(anchor_iso)
    age_days = (now - anchor).total_seconds() / 86400.0 if anchor else 0.0
    recency = math.exp(-max(0.0, age_days) / 7.0)
    return round(0.25 * float(retention) + 0.15 * recency, 6)


def backfill_value_base(db_path=DEFAULT_DB) -> int:
    """0.1.4：v11 迁移后一次性回填 value_base（旧库列默认 0），清 value_base_pending 标记。"""
    now = datetime.now()
    conn = db.connect(db_path)
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT id, retention, last_access, created_at FROM nodes").fetchall()]
        for r in rows:
            conn.execute("UPDATE nodes SET value_base=? WHERE id=?",
                         (value_base(r["retention"], r["last_access"] or r["created_at"], now),
                          r["id"]))
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES('value_base_pending', '0')")
        conn.commit()
        return len(rows)
    finally:
        conn.close()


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
            conn.execute("UPDATE nodes SET retention=?, value_base=? WHERE id=?",
                         (retention, value_base(retention, r["last_access"] or r["created_at"], now),
                          r["id"]))
        conn.commit()
        return len(rows)
    finally:
        conn.close()


# ----------------------------------------------------------------- 相似度（降级）
def tokenize_counts(text: str) -> Counter[str]:
    """无外部依赖的降级分词计数：ASCII 词 + CJK 单字/双字（BM25 需要词频）。"""
    counts: Counter[str] = Counter()
    text = text or ""
    counts.update(_ASCII_WORD.findall(text.lower()))
    cjk = "".join(ch for ch in text if "\u4e00" <= ch <= "\u9fff")
    for i in range(len(cjk) - 1):
        counts[cjk[i:i + 2]] += 1
    counts.update(cjk)
    return counts


def tokenize(text: str) -> set[str]:
    """降级分词（去重集合版，供相似度等集合运算使用）。"""
    return set(tokenize_counts(text))


# ----------------------------------------------------------------- 倒排索引
def _index_node(conn, node_id: int, content: str,
                has_tf: bool | None = None) -> None:
    """刷新单个节点的 token 索引条目（先清后插；tf 记录词频）。

    has_tf=None 时自动探测（v9 迁移前的旧库无 tf 列，退化为存在性索引）。
    """
    conn.execute("DELETE FROM node_index WHERE node_id=?", (node_id,))
    counts = tokenize_counts(content)
    if not counts:
        invalidate_corpus_stats(conn)
        return
    if has_tf is None:
        has_tf = "tf" in {row[1] for row in conn.execute("PRAGMA table_info(node_index)")}
    if has_tf:
        conn.executemany(
            "INSERT OR REPLACE INTO node_index(token, node_id, tf) VALUES (?,?,?)",
            [(t, node_id, c) for t, c in counts.items()])
    else:
        conn.executemany(
            "INSERT OR IGNORE INTO node_index(token, node_id) VALUES (?,?)",
            [(t, node_id) for t in counts])
    # 0.1.2：索引变了 → BM25 语料统计缓存作废（与调用方同一连接/事务，随其提交）
    invalidate_corpus_stats(conn)


def refresh_node_index(node_id: int, db_path=DEFAULT_DB) -> None:
    """节点内容变更后刷新其倒排索引（add/merge/reconstruct/root_revise 共用）。

    0.1.4：内容变了向量就失效——同一事务里把 embedding 三列清空，交给 daily 的
    reembed 步骤（或手动「重建向量」）批量重算，不在写树路径上同步调向量后端。
    """
    conn = db.connect(db_path)
    try:
        row = conn.execute("SELECT id, content FROM nodes WHERE id=?", (node_id,)).fetchone()
        if row is not None:
            _index_node(conn, node_id, row["content"])
            conn.execute(
                "UPDATE nodes SET embedding=NULL, embedding_model=NULL, embedding_dim=NULL "
                "WHERE id=?", (node_id,))
        conn.commit()
    finally:
        conn.close()


def rebuild_index(db_path=DEFAULT_DB) -> int:
    """全量重建倒排索引（daily 兜底，防增量维护漂移）。返回索引条数。"""
    conn = db.connect(db_path)
    try:
        conn.execute("DELETE FROM node_index")
        has_tf = "tf" in {row[1] for row in conn.execute("PRAGMA table_info(node_index)")}
        rows = conn.execute("SELECT id, content FROM nodes").fetchall()
        for r in rows:
            _index_node(conn, r["id"], r["content"], has_tf=has_tf)
        if has_tf:
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('index_tf_pending', '0')")
        # 全量重建后清掉语料统计缓存，下一次 recall 按最新索引重算 N/dl/avgdl
        invalidate_corpus_stats(conn)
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
        ts = _now_iso()
        cur = conn.execute(
            "INSERT INTO nodes(type, protect_level, content, embedding, created_at, "
            "importance, emotion_arousal, confidence, decay_lambda, expires_at, value_base) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (node_type, protect_level, content, embedding, ts,
             importance, emotion_arousal, confidence, decay_lambda, expires_at,
             value_base(1.0, ts)),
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


def hyper_edges(conn, node_id: int) -> list[dict]:
    """0.1.2：超边邻居。edges 表没有超边专表：一条 edge_type='hyper' 的边就是
    「两个节点被随机激活（做梦）判定为有关联」的关系。只返回 status='active'
    的超边（候选 candidate 尚未被确认，不参与召回）。

    返回 [{edge_id, source_id, target_id, weight, other_id}]，other_id 是相对
    node_id 的另一端。"""
    rows = conn.execute(
        "SELECT id, source_id, target_id, weight FROM edges "
        "WHERE edge_type='hyper' AND status='active' "
        "AND (source_id=? OR target_id=?) ORDER BY id",
        (node_id, node_id)).fetchall()
    out = []
    for r in rows:
        other = r["target_id"] if r["source_id"] == node_id else r["source_id"]
        out.append({"edge_id": r["id"], "source_id": r["source_id"],
                    "target_id": r["target_id"], "weight": float(r["weight"] or 1.0),
                    "other_id": other})
    return out


def hyper_neighbors(conn, node_ids: list[int], limit: int = 5) -> list[dict]:
    """给定一批已命中的节点，沿 active 超边找到另一端的 active 节点。

    用于混合检索的「超边扩展」：被召回的节点如果有一条 active 超边连着一个
    没被词面/价值通道选中的节点，就把那个节点也拉进来（排在正常命中之后、
    按边权重降序，最多 limit 条）。这样「做梦」产生的关联才真正有用。"""
    seen: set[int] = set()
    found: list[dict] = []
    for nid in node_ids or []:
        for e in hyper_edges(conn, int(nid)):
            other = int(e["other_id"])
            if other in seen or other in (node_ids or []):
                continue
            row = conn.execute(
                "SELECT * FROM nodes WHERE id=? AND status='active'", (other,)).fetchone()
            if row is None:
                continue
            seen.add(other)
            found.append({"id": other, "source": "node",
                          "content": row["content"],
                          "score": round(min(1.0, 0.5 + 0.1 * e["weight"]), 4),
                          "confidence": float(row["confidence"]),
                          "via": "hyper", "hyper_from": int(nid), "hyper_edge": e["edge_id"]})
    found.sort(key=lambda x: (-x["score"], x["id"]))
    return found[:max(0, int(limit))]


def promote_hyper_edges(threshold: float = 0.7, db_path=DEFAULT_DB) -> list[int]:
    """0.1.2：把「已经足够确定」的 hyper 候选升级为 active 超边。

    做梦（dream）只会生成 status='candidate' 的 hyper 边。如果两端节点此后的
    词面相似度仍然 ≥ threshold，或者两端都被反复召回（access_count 都 ≥ 3），
    说明这个关联不是一次随机联想，daily 里把它升级为 active，之后召回就能沿
    超边扩展。返回升级的 edge id 列表。"""
    conn = db.connect(db_path)
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM edges WHERE edge_type='hyper' AND status='candidate'"
        ).fetchall()]
        promoted: list[int] = []
        for e in rows:
            a = conn.execute("SELECT id, content, access_count, status FROM nodes WHERE id=?",
                             (e["source_id"],)).fetchone()
            b = conn.execute("SELECT id, content, access_count, status FROM nodes WHERE id=?",
                             (e["target_id"],)).fetchone()
            if a is None or b is None or a["status"] != "active" or b["status"] != "active":
                continue
            sim = max(similarity(a["content"], b["content"]),
                      similarity(b["content"], a["content"]))
            both_hot = int(a["access_count"] or 0) >= 3 and int(b["access_count"] or 0) >= 3
            if sim >= threshold or both_hot:
                conn.execute(
                    "UPDATE edges SET status='active', weight=? WHERE id=?",
                    (round(max(0.5, min(1.0, sim if sim > 0 else 0.6)), 4), e["id"]))
                conn.execute(
                    "INSERT INTO node_events(node_id, event, detail, created_at) "
                    "VALUES (?,?,?,?)",
                    (e["source_id"], "hyper_promote",
                     f"edge#{e['id']} -> #{e['target_id']} sim={sim:.2f}", _now_iso()))
                promoted.append(e["id"])
        conn.commit()
        return promoted
    finally:
        conn.close()


def record_recall_feedback(node_id: int, verdict: str, detail: str = "",
                           db_path=DEFAULT_DB) -> dict:
    """0.1.2：召回反馈闭环。verdict ∈ adopted / ignored / corrected。

    - adopted：importance 上调（×1.05，封顶 1.0），写 recall_feedback 事件；
    - ignored：importance 下调（×0.95，下限 0.05），节点保留但以后更难被价值通道选中；
    - corrected：必须带 detail（纠正后的内容）。旧内容固化进版本链（reason='correct'),
      新内容写回 nodes 并刷新倒排索引，同时把 importance 恢复为至少原值。
    """
    from . import consolidate as _consolidate
    verdict = str(verdict or "").strip().lower()
    if verdict not in ("adopted", "ignored", "corrected"):
        raise ValueError("verdict 必须是 adopted/ignored/corrected")
    node = get_node(node_id, db_path=db_path)
    if node is None:
        raise ValueError(f"node #{node_id} 不存在")
    if verdict == "corrected":
        new_content = str(detail or "").strip()
        if not new_content:
            raise ValueError("corrected 反馈必须提供 detail（纠正后的内容）")
        if new_content == node["content"]:
            raise ValueError("纠正内容与原内容相同，无需纠正")
        _consolidate._record_version(db_path, node, new_content, "correct")
        conn = db.connect(db_path)
        try:
            conn.execute("UPDATE nodes SET content=?, confidence=? WHERE id=?",
                         (new_content, min(1.0, float(node["confidence"]) + 0.1), node_id))
            conn.execute(
                "INSERT INTO node_events(node_id, event, detail, created_at) "
                "VALUES (?,?,?,?)",
                (node_id, "correct", f"user correction: {new_content[:80]}", _now_iso()))
            conn.commit()
        finally:
            conn.close()
        refresh_node_index(node_id, db_path=db_path)
        new_imp = float(node["importance"])
    else:
        factor = 1.05 if verdict == "adopted" else 0.95
        new_imp = max(0.05, min(1.0, float(node["importance"]) * factor))
        conn = db.connect(db_path)
        try:
            conn.execute("UPDATE nodes SET importance=? WHERE id=?", (new_imp, node_id))
            conn.execute(
                "INSERT INTO node_events(node_id, event, detail, created_at) "
                "VALUES (?,?,?,?)",
                (node_id, f"feedback_{verdict}", str(detail or "")[:200], _now_iso()))
            conn.commit()
        finally:
            conn.close()
    conn = db.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO recall_feedback(node_id, verdict, detail, created_at) "
            "VALUES (?,?,?,?)",
            (node_id, verdict, str(detail or "")[:500], _now_iso()))
        conn.commit()
    finally:
        conn.close()
    return {"node_id": node_id, "verdict": verdict, "importance": round(new_imp, 4)}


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
    """情境锚触发时把记忆簇并入召回结果（按分排序后截断 limit）。

    limit 为 None 时按参数 recall_limit_max 兜底（0.1.2：调用方默认值参数化）。"""
    from . import system as _sys
    default_radius = _sys.get_param_float("cluster_radius", 1, db_path=db_path)
    limit_max = _sys.get_param_int("recall_limit_max", _RECALL_LIMIT_MAX,
                                   db_path=db_path)
    if limit is None:
        limit = limit_max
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
    cap = max(1, min(int(limit), limit_max))
    return merged[:cap]


# ----------------------------------------------------------------- recall / write
def _lexical_rank(conn, q_counts: Counter[str], k1: float, b: float,
                  top_k: int = 50) -> list[tuple[int, float]]:
    """BM25 词面通道：返回按 BM25 降序的 (node_id, score) Top-K。

    兼容旧库（node_index 尚无 tf 列时按词频 1 退化），迁移前的库也能安全查询。
    0.1.2：语料统计（N / dl / avgdl）优先读 meta 里的缓存，没有缓存才全表扫
    一次并写回；节点增删改时缓存会被 invalidate_corpus_stats 清掉。
    """
    q_tokens = [t for t in q_counts if q_counts[t] > 0]
    if not q_tokens:
        return []
    cols = {row[1] for row in conn.execute("PRAGMA table_info(node_index)")}
    has_tf = "tf" in cols
    stats = _load_corpus_stats(conn)
    if stats is None:
        N = conn.execute("SELECT COUNT(DISTINCT node_id) FROM node_index").fetchone()[0] or 1
        if has_tf:
            dl_rows = conn.execute(
                "SELECT node_id, SUM(tf) AS dl FROM node_index GROUP BY node_id").fetchall()
        else:
            dl_rows = conn.execute(
                "SELECT node_id, COUNT(*) AS dl FROM node_index GROUP BY node_id").fetchall()
        dl = {row["node_id"]: int(row["dl"]) for row in dl_rows}
        avgdl = sum(dl.values()) / len(dl) if dl else 1.0
        _save_corpus_stats(conn, {"N": N, "avgdl": avgdl, "dl": dl})
    else:
        N = int(stats.get("N") or 1)
        dl = stats.get("dl") or {}
        avgdl = float(stats.get("avgdl") or 1.0)
    ph = ",".join("?" * len(q_tokens))
    df = {row["token"]: row["df"] for row in conn.execute(
        f"SELECT token, COUNT(*) AS df FROM node_index WHERE token IN ({ph}) "
        f"GROUP BY token", q_tokens).fetchall()}
    if not df:
        return []
    tf_col = "i.tf" if has_tf else "1"
    cand_rows = conn.execute(
        f"SELECT i.node_id, i.token, {tf_col} AS tf FROM node_index i "
        f"JOIN nodes n ON n.id = i.node_id AND n.status='active' "
        f"WHERE i.token IN ({ph})", q_tokens).fetchall()
    scores: dict[int, float] = {}
    for row in cand_rows:
        tf = max(1, int(row["tf"]))
        idf = math.log(1 + (N - df[row["token"]] + 0.5) / (df[row["token"]] + 0.5))
        doc = tf * (k1 + 1) / (tf + k1 * (1 - b + b * dl.get(row["node_id"], 1) / avgdl))
        qtf = q_counts.get(row["token"], 1)
        qpart = qtf * (k1 + 1) / (qtf + k1)
        scores[row["node_id"]] = scores.get(row["node_id"], 0.0) + idf * doc * qpart
    return sorted(scores.items(), key=lambda x: -x[1])[:top_k]


# ---- 0.1.2：BM25 语料统计缓存（meta['bm25_corpus_stats']）----
# 旧实现每次查询都 GROUP BY node_id 全表扫 node_index 算 dl/avgdl；节点多时
# 每轮 recall 都要重复付这笔 O(索引行数) 的开销。缓存写入 meta，索引变化时清掉。
_CORPUS_STATS_KEY = "bm25_corpus_stats"


def _load_corpus_stats(conn) -> dict | None:
    try:
        row = conn.execute("SELECT value FROM meta WHERE key=?",
                           (_CORPUS_STATS_KEY,)).fetchone()
    except sqlite3.OperationalError:
        return None
    if row is None:
        return None
    try:
        data = json.loads(row["value"])
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("dl"), dict):
        return None
    return data


def _save_corpus_stats(conn, stats: dict) -> None:
    try:
        conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (_CORPUS_STATS_KEY, json.dumps(stats, ensure_ascii=False)))
    except sqlite3.OperationalError:
        pass  # meta 缺失（极老库）时缓存不可用，退化为每次重算


def invalidate_corpus_stats(conn=None, db_path=None) -> None:
    """索引/节点变化后让 BM25 语料统计缓存失效（下次查询重算）。"""
    own = conn is None
    if own:
        conn = db.connect(db_path or DEFAULT_DB)
    try:
        conn.execute("DELETE FROM meta WHERE key=?", (_CORPUS_STATS_KEY,))
        if own:
            conn.commit()
    except sqlite3.OperationalError:
        pass
    finally:
        if own:
            conn.close()


def _sim_map_from_index(conn, q_tokens: set[str]) -> dict[int, float] | None:
    """0.1.3：用倒排索引批量算查询对 active 节点的覆盖率（sim）。

    替代「每个节点各调一次 similarity(query, content)」——旧实现每次调用都重新
    分词 query 与节点内容，价值通道因此对 N 个节点做 N 次分词。node_index 与
    similarity 同源（都由 tokenize_counts 产出），重叠词数 / |查询词集合| 即等价
    于 similarity 的覆盖率。返回：
      - dict(node_id -> sim)：正常（含空 dict = 索引存在但无任何重叠，全部 sim=0）；
      - None：索引尚未建立（空表），调用方退回按内容分词的旧路径。
    """
    if not q_tokens:
        return {}
    toks = list(q_tokens)
    ph = ",".join("?" * len(toks))
    rows = conn.execute(
        f"SELECT i.node_id, COUNT(DISTINCT i.token) AS ov "
        f"FROM node_index i JOIN nodes n ON n.id = i.node_id AND n.status='active' "
        f"WHERE i.token IN ({ph}) GROUP BY i.node_id", toks).fetchall()
    if rows:
        qn = len(q_tokens)
        return {row["node_id"]: row["ov"] / qn for row in rows}
    # 无命中：区分「无重叠」与「索引未建」
    n_indexed = conn.execute("SELECT COUNT(*) FROM node_index").fetchone()[0]
    if n_indexed:
        return {}
    return None


def recall(query: str, context: list[str] | None = None, limit: int | None = None,
           db_path=DEFAULT_DB,
           suppressions: list[dict] | None = None,
           boost_map: dict[int, float] | None = None,
           focus_core: bool = False,
           breadth: str | None = None) -> list[dict]:
    """混合检索：词面（BM25）/ 价值 / 当日 turns 三通道 → RRF 融合 → 名额截断。

    - 通道一 词面：倒排索引 + BM25（k1/b 可调）取 Top-50，按名次参与融合。
    - 通道二 价值：全体 active 节点按 0.6·sim + 0.25·retention + 0.15·recency
      （focus_core 时 +0.15·importance）排序；sim=0 不再整条丢弃（价值兜底）；
      suppress 边惩罚与 boost/suppressions 作用于此通道。
    - 通道三 turns：当日原始回合为**独立固定名额通道**（默认 2 席，
      breadth low/med/high = 1/2/3；席位内按新近度，名额调 0 即关闭），
      其余席位全部留给记忆节点——刚说过的话始终保底可见。
    - RRF：词面/价值两通道按名次融合，score = Σ w/(k+rank)；w 与 k、
      BM25 参数、turns 名额、总上限全部读 params 表，
      未设置时用出厂默认（与旧版行为一致的数值）。

    - suppressions：负向钩子抑制项 [{target_id, factor}]，命中节点价值分 ×factor。
    - boost_map：注意力残留 {node_id: boost}，命中节点价值分 ×boost。
    - focus_core：True 时高 importance 节点加权（窄化注意力偏核心）。
    - breadth：'low'/'med'/'high'，控制当日 turns 的名额（1/2/3）。
    """
    from . import system as _sys  # 局部导入：system 不 import memory，无循环

    limit_max = _sys.get_param_int("recall_limit_max", 8, db_path=db_path)
    # 0.1.2：limit=None 时按参数（默认 8）；显式传值仍受参数上限钳制
    limit = limit_max if limit is None else max(1, min(int(limit), limit_max))
    k1 = _sys.get_param_float("bm25_k1", 1.2, db_path=db_path)
    b = _sys.get_param_float("bm25_b", 0.75, db_path=db_path)
    rrf_k = _sys.get_param_float("rrf_k", 60.0, db_path=db_path)
    w_lex = _sys.get_param_float("rrf_w_lex", 0.5, db_path=db_path)
    w_value = _sys.get_param_float("rrf_w_value", 0.5, db_path=db_path)
    # 0.1.4：语义通道权重（默认 0 = 关闭；档位/端点由环境变量 MEMAGENT_EMBED_* 决定）
    w_sem = _sys.get_param_float("rrf_w_sem", 0.0, db_path=db_path)
    # 0.1.4：价值通道候选预筛条数（Top-K by value_base），默认 200（沿 0.1.1 的 LIMIT 200 口径）
    value_k = _sys.get_param_int("recall_value_candidates", 200, db_path=db_path)
    slots_cfg = _sys.get_param_json(
        "recall_turn_slots", {"low": 1, "med": 2, "high": 3, "default": 2},
        db_path=db_path) or {}
    if not isinstance(slots_cfg, dict):
        slots_cfg = {"low": 1, "med": 2, "high": 3, "default": 2}
    try:
        turn_slots = max(0, int(slots_cfg.get(
            breadth or "default", slots_cfg.get("default", 2))))
    except (TypeError, ValueError):
        turn_slots = 2

    now = datetime.now()
    sup_map: dict[int, float] = {}
    for s in (suppressions or []):
        try:
            sup_map[int(s["target_id"])] = float(s["factor"])
        except (KeyError, TypeError, ValueError):
            continue
    boost = boost_map or {}
    conn = db.connect(db_path)
    try:
        # 旧库迁移后的词频回填标记：未回填前先补一次（幂等，rebuild 清标记）
        pending = conn.execute(
            "SELECT value FROM meta WHERE key='index_tf_pending'").fetchone()
        if pending is not None and pending[0] == "1":
            rebuild_index(db_path=db_path)
        # 0.1.4：旧库迁移后 value_base 一次性回填标记（幂等）
        pending_vb = conn.execute(
            "SELECT value FROM meta WHERE key='value_base_pending'").fetchone()
        if pending_vb is not None and pending_vb[0] == "1":
            backfill_value_base(db_path=db_path)

        # ---- 通道一：词面 BM25 ----
        q_counts = tokenize_counts(query)
        lexical = _lexical_rank(conn, q_counts, k1, b, top_k=50)
        # 语料统计缓存首次写入（_save_corpus_stats 只写不提交）在这里落盘，
        # 与后面的访问计数写回共用一次 commit。
        conn.commit()

        # ---- 通道二：价值（候选集预筛，0.1.4）----
        # 只对「词面命中 ∪ 预分 Top-K ∪ focus_core 高重要度 ∪ boost/suppress 目标 ∪ 语义命中」
        # 这些候选算价值分，不再每轮全表扫：value_base = 0.25·retention + 0.15·recency
        # 已预先算好存列（add_node / recall 写回 / daily refresh_retention 时更新），
        # 候选按它排序。被截掉的节点在价值通道的名次本就远离前列，对 RRF 前 8 席无竞争力。
        q_set = set(q_counts.keys())
        sim_map = _sim_map_from_index(conn, q_set)
        sem_vec_hits: list[tuple[int, float]] = []
        if w_sem > 0:
            from . import embed as _embed
            if _embed.produces_vectors():
                q_vecs = _embed.embed_texts([query], db_path=db_path)
                q_vec = q_vecs[0] if q_vecs and q_vecs[0] else None
                if q_vec is not None:
                    sem_vec_hits = [(h["id"], h["score"]) for h in _embed.cosine_top_k(conn, q_vec, k=50)
                                    if float(h["score"]) > 0]
        candidate_ids: set[int] = {nid for nid, _ in lexical} | set(boost.keys()) | \
            set(sup_map.keys()) | {nid for nid, _ in sem_vec_hits}
        for r in conn.execute(
                "SELECT id FROM nodes WHERE status='active' ORDER BY value_base DESC, id ASC LIMIT ?",
                (max(1, int(value_k)),)):
            candidate_ids.add(int(r["id"]))
        if focus_core:
            for r in conn.execute(
                    "SELECT id FROM nodes WHERE status='active' ORDER BY importance DESC, id ASC LIMIT 20"):
                candidate_ids.add(int(r["id"]))
        value_items: list[dict] = []
        value_rows: list[sqlite3.Row] = []
        if candidate_ids:
            ph = ",".join("?" * len(candidate_ids))
            value_rows = conn.execute(
                f"SELECT * FROM nodes WHERE status='active' AND id IN ({ph})",
                tuple(candidate_ids)).fetchall()
        for r in value_rows:
            sim = sim_map.get(r["id"], 0.0) if sim_map is not None \
                else similarity(query, r["content"])
            last_access = _parse_dt(r["last_access"])
            created_at = _parse_dt(r["created_at"])
            anchor = last_access or created_at
            age_days = (now - anchor).total_seconds() / 86400.0 if anchor else 0.0
            recency = math.exp(-age_days / 7.0)
            score = 0.6 * sim + 0.25 * r["retention"] + 0.15 * recency
            if focus_core:
                score += 0.15 * float(r["importance"])
            bb = boost.get(r["id"])
            if bb is not None:
                score *= float(bb)
            factor = sup_map.get(r["id"])
            if factor is not None:
                score *= factor
            item = {
                "id": r["id"], "source": "node",
                "content": r["content"], "score": round(score, 4),
                "confidence": float(r["confidence"]),
                # 0.1.3：带上显著度字段，供超边联想锚点判定（不影响原有键）
                "importance": float(r["importance"]),
                "emotion_arousal": float(r["emotion_arousal"]),
            }
            if bb is not None:
                item["boosted"] = True
                item["boost"] = float(bb)
            if factor is not None:
                item["suppressed"] = True
                item["suppressed_factor"] = factor
            value_items.append(item)

        # 干扰抑制边：同现的低分节点压低（规则，参数见 consolidate.SUPPRESS_SCORE_FACTOR）
        edge_pairs = [(r["source_id"], r["target_id"]) for r in conn.execute(
            "SELECT source_id, target_id FROM edges "
            "WHERE edge_type='suppress' AND status='active'").fetchall()]
        if edge_pairs:
            from . import consolidate as _consolidate
            factor = _consolidate.SUPPRESS_SCORE_FACTOR
            by_id = {it["id"]: it for it in value_items}
            for ea, eb in edge_pairs:
                ia, ib = by_id.get(ea), by_id.get(eb)
                if ia is None or ib is None or ia["score"] == ib["score"]:
                    continue
                loser = ia if ia["score"] < ib["score"] else ib
                loser["score"] = round(loser["score"] * factor, 4)
                loser["edge_suppressed"] = True
                loser["edge_suppress_factor"] = factor

        value_items.sort(key=lambda x: -x["score"])
        node_by_id = {it["id"]: it for it in value_items}

        # ---- 通道三：当日 turns（按新近度排名）----
        turn_items: list[dict] = []
        today = _day_of(now)
        for r in conn.execute(
                "SELECT * FROM turns WHERE day=? ORDER BY id DESC LIMIT 50",
                (today,)).fetchall():
            ts = _parse_dt(r["timestamp"])
            age_days = (now - ts).total_seconds() / 86400.0 if ts else 1.0
            turn_items.append({
                "id": r["id"], "source": "turn",
                "content": r["user_msg"], "score": round(math.exp(-age_days), 4),
                "confidence": 1.0,
            })

        # ---- RRF 融合（按名次）：score = Σ w/(k+rank) ----
        # 词面/价值/（可选）语义三通道融合；turns 是独立固定名额通道，不参与名次竞争。
        lex_ranked = [node_by_id[nid] for nid, _ in lexical if nid in node_by_id]
        # ---- 0.1.4：可选语义通道（第 3 通道）----
        # 向量档（openai / local / 宿主提供 embedding 的 dsh）：查询向量化 → 对有向量的
        # active 节点做余弦 Top-50。dsh 档的「模型打分」：把词面/价值两路挑出的候选编号
        # 列给当前模型打 0~1 相关分（weak 策略：词面命中已满则不调用）。任何失败都只是
        # 没有这一路信号，recall 退回两通道；权重为 0 时连后端都不碰。
        sem_ranked: list[dict] = []
        if w_sem > 0:
            from . import embed as _embed
            sem_backend = _embed.backend()
            sem_hits: list[tuple[int, float]] = []
            if _embed.produces_vectors(sem_backend):
                sem_hits = sem_vec_hits
            elif sem_backend == "dsh" and _embed.llm_scoring_enabled():
                need = _embed.llm_trigger() == "always" or len(lexical) < limit_max
                if need:
                    cap = _embed.llm_candidates()
                    pool: dict[int, str] = {}
                    for it in lex_ranked + value_items:
                        pool.setdefault(it["id"], str(it["content"]))
                    cands = [{"id": i, "content": c} for i, c in list(pool.items())[:cap]]
                    scores = _embed.semantic_scores(query, cands, db_path=db_path)
                    if scores:
                        sem_hits = sorted(
                            ((nid, float(s)) for nid, s in scores.items() if float(s) > 0),
                            key=lambda x: -x[1])[:50]
            sem_ranked = [node_by_id[nid] for nid, _ in sem_hits if nid in node_by_id]
        channels = [(lex_ranked, w_lex), (value_items, w_value)]
        if sem_ranked:
            channels.append((sem_ranked, w_sem))
        fused_score: dict[str, float] = {}
        fused_item: dict[str, dict] = {}
        for ranked, w in channels:
            for rank, it in enumerate(ranked, start=1):
                key = f"n{it['id']}"
                fused_score[key] = fused_score.get(key, 0.0) + w / (rrf_k + rank)
                if key not in fused_item:
                    fused_item[key] = it
        ordered = sorted(fused_score.items(), key=lambda x: -x[1])

        # ---- 名额与截断：turns 固定 recall_turn_slots 席，其余留给记忆节点 ----
        reserved = turn_items[:min(turn_slots, len(turn_items))]
        nodes_ordered: list[dict] = []
        for key, score in ordered:
            item = dict(fused_item[key])
            item["score"] = round(score, 4)
            nodes_ordered.append(item)
        # ---- 0.1.2：超边扩展（做梦产出的 active 超边第一次有了消费者）----
        # 锚点是「词面通道命中了的节点」：只有查询确实打中某个记忆时才带出它的
        # 超边邻居，而不是对任何一次召回的高价值常驻节点都无条件联想。
        # 没被正常通道选中的 active 邻居作为「联想」占位：最多 2 席，从正常
        # 节点席位的末尾借（不挤掉 turns 的固定席位）。候选超边不参与。
        capacity = max(0, limit - len(reserved))
        normal_nodes = nodes_ordered[:capacity]
        anchor_ids = [nid for nid, _ in lexical if nid in node_by_id]
        # 0.1.3：锚点放宽——高显著节点（importance≥0.8 或 emotion_arousal≥0.8）
        # 即使没被词面打中也作为联想锚点。做梦连起来的「重要的事」不该只靠查询
        # 恰好撞上词面才有机会被带出；锚点上限 3，只沿 active 超边扩展，开销有界。
        if len(anchor_ids) < 3:
            _seen_anchor = set(anchor_ids)
            for it in value_items:
                if len(anchor_ids) >= 3:
                    break
                if it["id"] in _seen_anchor:
                    continue
                if it["importance"] >= 0.8 or it["emotion_arousal"] >= 0.8:
                    anchor_ids.append(it["id"])
                    _seen_anchor.add(it["id"])
        hyper_add: list[dict] = []
        if anchor_ids and capacity > 0:
            try:
                hyper_hits = hyper_neighbors(conn, anchor_ids, limit=2)
            except sqlite3.OperationalError:
                hyper_hits = []
            have = set(it["id"] for it in normal_nodes)
            hyper_add = [h for h in hyper_hits if h["id"] not in have][:2]
            if hyper_add:
                # 借位：给联想腾出席位（优先保留排名靠前的正常节点）
                normal_nodes = normal_nodes[:max(0, capacity - len(hyper_add))]
        result = (reserved + normal_nodes + hyper_add)[:limit]

        # 0.1.2：写回被召回节点的访问计数与 retention 衰减（仅 source='node'）。
        # 不再对每个命中节点单独 SELECT 一次：直接用 value_rows 里已有的节点行
        # 重算 retention，消除 N+1 查询。
        # 仅低置信节点标记「待失真重构」（选择性标记，防每日全量重写）。
        row_by_id = {r["id"]: r for r in value_rows}
        now_iso = _now_iso()
        for it in result:
            if it["source"] != "node":
                continue
            r = row_by_id.get(it["id"])
            if r is None:
                continue
            retention = compute_retention(
                now, _parse_dt(r["last_access"]), _parse_dt(r["created_at"]),
                r["access_count"], r["importance"], r["emotion_arousal"], r["decay_lambda"],
            )
            mark = 1 if float(r["confidence"]) < PENDING_RECONSTRUCT_CONFIDENCE else 0
            conn.execute(
                "UPDATE nodes SET last_access=?, access_count=access_count+1, retention=?, "
                "pending_reconstruct=?, value_base=? "
                "WHERE id=?",
                (now_iso, retention, mark, value_base(retention, now_iso, now), it["id"]),
            )
        conn.commit()
        return result
    finally:
        conn.close()


def recall_with_hooks(query: str, context: list[str] | None = None,
                      limit: int | None = None, db_path=DEFAULT_DB) -> dict:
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
                       limit: int | None = None, db_path=DEFAULT_DB,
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
    # 0.1.2：确定性身份事实进入每轮上下文（此前只存库、只有 fish facts 能查，
    # 从没被注入过）。它们优先级最高，由插件渲染在记忆之前单列。
    try:
        identity_facts = _sys.list_facts(db_path=db_path)
    except Exception:
        identity_facts = []
    # 0.1.2：整理完成待注入的轻提示（meta.pending_notice）。由 daily 成功时写入，
    # 随 turn 返回给插件；插件渲染成功后调 notice clear 消费。落库后插件重启不丢。
    pending_notice = None
    try:
        _nconn = db.connect(db_path)
        try:
            _nrow = _nconn.execute(
                "SELECT value FROM meta WHERE key='pending_notice'").fetchone()
        finally:
            _nconn.close()
        if _nrow is not None:
            pending_notice = json.loads(_nrow["value"])
    except Exception:
        pending_notice = None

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
        "identity_facts": identity_facts,
        "pending_notice": pending_notice,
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
