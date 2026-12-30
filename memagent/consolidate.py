"""阶段四：整理层（每日一次）+ 记忆生命周期管理。

模块1（当前范围）：run_daily 骨架 + 步骤 1/2/3（筛选 / 抽取 / 写树 + 根修订）。
后续模块接入：步骤0 时效、4 失真重构、5 冲突+抑制、6 升格、7 修剪、8 随机激活。

机制（解析、阈值、上限、合并判定、振幅上限）纯规则；
语义（筛选分类、抽取打分、合并表述、根叙事修订）调模型：
便宜=筛选/抽取/合并；强=根叙事修订。
"""

from __future__ import annotations

import json
import os
import random
import time
from datetime import datetime, timedelta
from pathlib import Path

from . import db, llm, memory
from .db import DEFAULT_DB
# 0.1.3：超边升级的权威实现在 memory 层（与 hyper_edges / hyper_neighbors 同处）；
# 这里只具名导入，消除 0.1.2 的两份逐行重复实现（daily 走的就是这一份）。
from .memory import promote_hyper_edges

# ---- 阶段四默认参数 ----
HIGH_SIGNIFICANCE_THRESHOLD = 0.6
MERGE_SIM_THRESHOLD = 0.7
ROOT_TRUNK_AMPLITUDE_CAP = 0.2
LEAF_BRANCH_AMPLITUDE_CAP = 0.6
ROOT_TRUNK_CAP = 25
CONFLICT_SIM_THRESHOLD = 0.7
SUPPRESS_SIM_THRESHOLD = 0.7
CONFLICT_LOSER_CONFIDENCE_FACTOR = 0.5
CONFLICT_LOSER_IMPORTANCE_FACTOR = 0.8
CONFIDENCE_FLOOR = 0.1
SUPPRESS_SCORE_FACTOR = 0.5
PRUNE_RETENTION_THRESHOLD = 0.2
PROMOTE_MIN_RECONSTRUCT = 3
PROMOTE_MIN_STABILITY = 0.9
PROMOTE_MIN_IMPORTANCE = 0.5
DREAM_PAIRS = 2
DREAM_UNRELATED_THRESHOLD = 0.3
CLUSTER_DEFAULT_RADIUS = 1
GOAL_CAP = 10
# 0.1.2：整个 daily 的墙钟预算（秒）。插件子进程超时 600s，这里留 40s 余量：
# 预算内任何一次模型调用按剩余时间收紧超时；耗尽 → BudgetExceeded → run_daily
# 返回 {"error": "daily 在 X 步中断: BudgetExceeded: ..."}，未消费 turn 保留。
DAILY_BUDGET_SECONDS = 560.0
GOAL_DRIVE_STEP = 0.05


# ----------------------------------------------------------------------- 工具
def _now() -> datetime:
    return datetime.now()


def _now_iso(now: datetime | None = None) -> str:
    return (now or _now()).isoformat(timespec="seconds")


def _day_of(dt: datetime | None = None) -> str:
    return (dt or _now()).strftime("%Y-%m-%d")


def _clamp01(v) -> float:
    try:
        return max(0.0, min(1.0, float(v)))
    except (TypeError, ValueError):
        return 0.5


def _cheap_json(prompt: str, default):
    try:
        raw = llm.cheap_call(prompt).strip()
    except llm.BudgetExceeded:
        raise  # 0.1.2：daily 墙钟预算耗尽必须让 run_daily 失败，不能静默降级
    except llm.LLMError:
        return default
    if not raw:
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return default


def _cheap_text(prompt: str, default: str = "") -> str:
    try:
        return llm.cheap_call(prompt).strip()
    except llm.BudgetExceeded:
        raise
    except llm.LLMError:
        return default


def _strong_text(prompt: str, default: str = "") -> str:
    try:
        return llm.strong_call(prompt).strip()
    except llm.BudgetExceeded:
        raise
    except llm.LLMError:
        return default


def _strong_json(prompt: str, default):
    try:
        raw = llm.strong_call(prompt).strip()
    except llm.BudgetExceeded:
        raise
    except llm.LLMError:
        return default
    if not raw:
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return default


def _log_event(db_path, node_id: int, event: str, detail: str = "") -> None:
    conn = db.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO node_events(node_id, event, detail, created_at) VALUES (?,?,?,?)",
            (node_id, event, detail, _now_iso()))
        conn.commit()
    finally:
        conn.close()


# ------------------------------------------------------------------ 步骤1 筛选
def _turn_text(t: dict) -> str:
    return t["user_msg"] + (f"\n助手：{t['assistant_msg']}" if t["assistant_msg"] else "")


def _filter_one(t: dict) -> dict:
    """单条筛选（便宜模型）；空/失败默认 keep。批量缺失时的兜底路径。"""
    prompt = ("判断下面这条对话记录是否值得长期记忆。只输出 JSON，不要解释：\n"
              '{"action": "keep|discard|merge", "merged": "合并后的内容"}\n'
              f"记录：{_turn_text(t)}")
    data = _cheap_json(prompt, {"action": "keep"})
    action = str(data.get("action", "keep")).strip().lower() \
        if isinstance(data, dict) else "keep"
    merged_text = str(data.get("merged") or "").strip() if isinstance(data, dict) else ""
    return {"action": action, "merged": merged_text}


def filter_buffer(day: str | None = None, db_path=DEFAULT_DB) -> dict:
    """当日未消费 turn → 丢弃/保留/合并。

    0.1.3：批量化——整天编号成一张列表只问一次便宜模型（旧实现逐条调用，
    聊得多的日子这一步是 daily 墙钟预算最大的消耗）。响应里缺编号的条目
    逐条补问；整批失败则全部逐条（等同旧行为）。任何情况下都不会把一条
    turn 静默丢掉——拿不到判定的一律 keep。

    虚构回合（is_fictional=1，角色扮演）一律跳过——对标 feiyuos adoptedLifeTurn。
    """
    day = day or _day_of()
    conn = db.connect(db_path)
    try:
        turns = [dict(r) for r in conn.execute(
            "SELECT * FROM turns WHERE day=? AND consumed_at IS NULL "
            "AND is_fictional=0 ORDER BY id",
            (day,)).fetchall()]
    finally:
        conn.close()

    kept, discarded, merged = [], [], []
    if not turns:
        return {"kept": kept, "discarded": discarded, "merged": merged}

    # ---- 一次批量判定 ----
    listing = "\n".join(f"[{i}] {_turn_text(t)}" for i, t in enumerate(turns))
    batch_prompt = ("逐条判断下面编号的对话记录是否值得长期记忆。只输出 JSON 数组，"
                    "不要解释，每项格式：\n"
                    '{"id": 编号, "action": "keep|discard|merge", "merged": "合并后的内容"}\n'
                    "每条记录都必须恰好有一项；不值得长期记住的 action=discard；"
                    "与别的记录讲同一件事的 action=merge 并在 merged 里给出合并后的内容。\n"
                    f"记录：\n{listing}")
    verdicts: dict[int, dict] = {}
    try:
        raw = llm.cheap_call(batch_prompt).strip()
    except llm.BudgetExceeded:
        raise  # daily 墙钟预算耗尽必须让 run_daily 失败，不能静默降级
    except llm.LLMError:
        raw = ""
    if raw:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = None
        if isinstance(data, list):
            for item in data:
                if not isinstance(item, dict):
                    continue
                try:
                    idx = int(item.get("id"))
                except (TypeError, ValueError):
                    continue
                if 0 <= idx < len(turns):
                    verdicts[idx] = item

    # ---- 逐条落判定：批量缺失的补问（整批失败 = 全部逐条，等同旧行为）----
    for i, t in enumerate(turns):
        if i in verdicts:
            item = verdicts[i]
            action = str(item.get("action", "keep")).strip().lower()
            merged_text = str(item.get("merged") or "").strip()
        else:
            single = _filter_one(t)
            action, merged_text = single["action"], single["merged"]
        if action == "discard":
            discarded.append(t["id"])
        elif action == "merge":
            merged.append({
                "content": merged_text or t["user_msg"],
                "from_ids": [t["id"]],
            })
        else:
            kept.append(t)
    return {"kept": kept, "discarded": discarded, "merged": merged}


# ------------------------------------------------------------------ 步骤2 抽取
def _item_text(it) -> str:
    if isinstance(it, dict):
        return str(it.get("content") or it.get("user_msg") or "").strip()
    return str(it)


# 0.1.3：抽取输出安全闸。模型返回的数组长度与单条长度都不设防的话，一次跑偏的
# 抽取能把几十条垃圾条目写进树（还要逐条付写树/合并的开销）。上限之外的条目
# 直接丢弃并记日志——宁可少，不要脏。
MAX_EXTRACT_ENTRIES = 20
MAX_ENTRY_CHARS = 500


def extract_entries(items, db_path=DEFAULT_DB) -> list[dict]:
    """批量抽取记忆条目（便宜模型）并打 importance / emotion_arousal / confidence。

    契约（阶段六扩展）：每项还可含 "is_self": bool（我（AI）的自我认知/感受）与
    "self_kind": "self"|"interest"；旧 "self" 键保留（用户自传体事实→根修订）。
    """
    texts = [t for t in (_item_text(it) for it in (items or [])) if t]
    if not texts:
        return []
    prompt = ("从以下对话记录中抽取值得长期记忆的条目。抽取规则：\n"
              "1. 客观事实条目：self=false, is_self=false；\n"
              "2. 你（AI）的真实反应（困惑、在意、好奇、被触动、想说没说）才标 "
              "is_self=true, self_kind=\"self\"；content 必须用第一人称「我」加具体对象，"
              "例如「我发现他提到加班时语速变快了，这让我在意」；"
              "不要写「我关注用户情绪」这种没有具体对象的空话；\n"
              "3. 你新显露的兴趣标 is_self=true, self_kind=\"interest\"，"
              "例如「我最近对即兴音乐着迷，因为它没有对错只有当下」；"
              "不要写「我对音乐感兴趣」这种标签；\n"
              "4. 如果整段对话没有你真实的反应或兴趣，就不要硬造 is_self 条目——"
              "宁可少，不要空。\n"
              "只输出 JSON 数组，每项格式：\n"
              '{"content": "记忆内容", "importance": 0~1, "emotion_arousal": 0~1, '
              '"confidence": 0~1, "self": true/false, "is_self": true/false, '
              '"self_kind": "self|interest"}\n'
              f"记录：{json.dumps(texts, ensure_ascii=False)}")
    data = _cheap_json(prompt, [])
    if not isinstance(data, list):
        return []
    entries = []
    dropped = 0
    for e in data:
        if not isinstance(e, dict) or not str(e.get("content", "")).strip():
            continue
        if len(entries) >= MAX_EXTRACT_ENTRIES:
            dropped += 1
            continue
        content = str(e["content"]).strip()
        if len(content) > MAX_ENTRY_CHARS:
            content = content[:MAX_ENTRY_CHARS]
        kind = str(e.get("self_kind", "self")).strip().lower()
        if kind not in ("self", "interest"):
            kind = "self"
        entries.append({
            "content": content,
            "importance": _clamp01(e.get("importance")),
            "emotion_arousal": _clamp01(e.get("emotion_arousal")),
            "confidence": _clamp01(e.get("confidence")),
            "self": bool(e.get("self", False)),        # 旧语义：自传体根修订
            "is_self": bool(e.get("is_self", False)),  # 新语义：self/interest 节点
            "self_kind": kind,
        })
    if dropped:
        _log_event(db_path, 0, "extract_overflow", f"dropped {dropped} entries")
    return entries


# ------------------------------------------------------------------ 步骤3 写树
def _merge_content(old: str, new: str) -> str:
    prompt = ("把两条关于同一主题的记忆合并成一条简洁的中文表述，只输出合并后的文本。\n"
              f"旧：{old}\n新：{new}")
    return _cheap_text(prompt, "").strip()


def _bidir_sim(a: str, b: str) -> float:
    return max(memory.similarity(a, b), memory.similarity(b, a))


def _record_version(db_path, node: dict, new_content: str, reason: str) -> float:
    """把旧内容固化为版本（无版本时先记 initial v1），新内容记为 latest。

    返回振幅（1 - 相似度）。merge / root_revise / reconstruct 共用。
    """
    amplitude = 1.0 - memory.similarity(node["content"], new_content)
    ts = _now_iso()
    conn = db.connect(db_path)
    try:
        existing = conn.execute(
            "SELECT MAX(version_no) FROM node_versions WHERE node_id=?",
            (node["id"],)).fetchone()[0]
        if existing is None:
            conn.execute(
                "INSERT INTO node_versions(node_id, version_no, content, status, reason, "
                "created_at) VALUES (?,?,?,?,?,?)",
                (node["id"], 1, node["content"], "superseded", "initial", ts))
            new_no = 2
        else:
            conn.execute(
                "UPDATE node_versions SET status='superseded' "
                "WHERE node_id=? AND status='latest'", (node["id"],))
            new_no = existing + 1
        conn.execute(
            "INSERT INTO node_versions(node_id, version_no, content, status, reason, "
            "amplitude, created_at) VALUES (?,?,?,?,?,?,?)",
            (node["id"], new_no, new_content, "latest", reason,
             round(amplitude, 4), ts))
        conn.commit()
    finally:
        conn.close()
    return amplitude


def _pick_parent(content: str, actives: list[dict], db_path) -> int:
    """新叶挂树：最相似的非根 active 节点当父节点；相似度过低/无候选时挂根。"""
    best, best_sim = None, 0.0
    for n in actives:
        if n["type"] == "root":
            continue
        s = _bidir_sim(content, n["content"])
        if s > best_sim:
            best, best_sim = n["id"], s
    if best is not None and best_sim >= 0.4:
        return best
    return memory.set_root(db_path=db_path)


def revise_root(self_entries: list[str], db_path=DEFAULT_DB) -> bool:
    """根叙事修订（强模型）：只追加/修订；改写幅度超上限或模型失败时退化为纯追加。

    改写落版本链（与重构同规：旧内容固化 initial/superseded，新内容记 latest）。
    """
    self_entries = [str(x).strip() for x in (self_entries or []) if str(x).strip()]
    if not self_entries:
        return False
    root_id = memory.set_root(db_path=db_path)
    root = memory.get_node(root_id, db_path=db_path)
    if root is None:
        return False
    prompt = ("你是自传体记忆的叙事修订者。把新增的自我相关记忆追加/修订进现有叙事，"
              "保持简洁连贯，只输出修订后的完整叙事。\n"
              f"现有叙事：{root['content']}\n新增：{'；'.join(self_entries)}")
    new_content = _strong_text(prompt, "")
    if new_content:
        amplitude = 1.0 - memory.similarity(root["content"], new_content)
        if amplitude <= ROOT_TRUNK_AMPLITUDE_CAP:
            final = new_content
        else:
            final = root["content"] + "；" + "；".join(self_entries)
    else:
        final = root["content"] + "；" + "；".join(self_entries)
    _record_version(db_path, root, final, "root_revise")
    conn = db.connect(db_path)
    try:
        conn.execute("UPDATE nodes SET content=? WHERE id=?", (final, root_id))
        conn.commit()
    finally:
        conn.close()
    memory.refresh_node_index(root_id, db_path=db_path)
    _log_event(db_path, root_id, "root_revise", "；".join(self_entries))
    return True


def write_tree(entries: list[dict], db_path=DEFAULT_DB) -> dict:
    """写树：is_self 条目→self/interest 节点（protect1，绕过显著性门槛、不合并）；
    客观高显著条目→相似合并或新建叶；旧 self 条目走根修订。"""
    conn = db.connect(db_path)
    try:
        actives = [dict(r) for r in conn.execute(
            "SELECT * FROM nodes WHERE status='active'").fetchall()]
    finally:
        conn.close()

    created, merged, self_entries, self_ids = [], [], [], []
    for e in list(entries or []):
        content = str(e["content"])
        if e.get("is_self"):
            ntype = e.get("self_kind") if e.get("self_kind") in ("self", "interest") \
                else "self"
            # 0.1.2：幂等——daily 重试/重跑时，同类型、同内容的 self/interest 节点
            # 已存在就不再无条件 add_node（以前每次都新建，重试会堆重复节点）。
            dup_self = next((n for n in actives
                             if n["type"] == ntype and n["content"] == content), None)
            if dup_self is not None:
                _log_event(db_path, dup_self["id"], "self_dedup",
                           f"write_tree:{ntype}:{content[:40]}")
                self_ids.append(dup_self["id"])
                continue
            nid = memory.add_node(
                ntype, content, protect_level=1,
                importance=float(e["importance"]),
                emotion_arousal=float(e["emotion_arousal"]),
                confidence=float(e["confidence"]), db_path=db_path)
            _log_event(db_path, nid, "create", f"write_tree:{ntype}")
            self_ids.append(nid)
            actives.append(memory.get_node(nid, db_path=db_path))
            continue
        imp = float(e["importance"])
        if imp < HIGH_SIGNIFICANCE_THRESHOLD:
            continue
        target = None
        for n in actives:
            if n["type"] in ("leaf", "branch") and \
                    _bidir_sim(content, n["content"]) >= MERGE_SIM_THRESHOLD:
                target = n
                break
        if target is not None:
            new_content = _merge_content(target["content"], content)
            if new_content and new_content != target["content"]:
                amplitude = 1.0 - memory.similarity(target["content"], new_content)
                if amplitude <= LEAF_BRANCH_AMPLITUDE_CAP:
                    _record_version(db_path, target, new_content, "merge")
                    conn = db.connect(db_path)
                    try:
                        conn.execute("UPDATE nodes SET content=? WHERE id=?",
                                     (new_content, target["id"]))
                        conn.commit()
                    finally:
                        conn.close()
                    memory.refresh_node_index(target["id"], db_path=db_path)
                    _log_event(db_path, target["id"], "merge", content)
                    target["content"] = new_content
                    merged.append(target["id"])
                else:
                    # 模型合并结果偏离过大：不写入，只记事件
                    _log_event(db_path, target["id"], "merge_skip",
                               f"cap_exceeded amplitude={amplitude:.3f}")
            # 模型空串/与原文相同：不写入、不计数（merged_ids 只计真实写入）
        else:
            nid = memory.add_node(
                "leaf", content, protect_level=3, importance=imp,
                emotion_arousal=float(e["emotion_arousal"]),
                confidence=float(e["confidence"]), db_path=db_path)
            _log_event(db_path, nid, "create", "write_tree")
            created.append(nid)
            # 树生长：新叶挂到相似节点下（无候选挂根），簇拉取/子树遗忘才有效
            parent = _pick_parent(content, actives, db_path)
            conn = db.connect(db_path)
            try:
                dup = conn.execute(
                    "SELECT id FROM edges WHERE source_id=? AND target_id=? "
                    "AND edge_type='tree'", (parent, nid)).fetchone()
                if dup is None:
                    conn.execute(
                        "INSERT INTO edges(source_id, target_id, edge_type, weight, "
                        "created_at) VALUES (?,?,?,?,?)",
                        (parent, nid, "tree", 1.0, _now_iso()))
                conn.commit()
            finally:
                conn.close()
            actives.append(memory.get_node(nid, db_path=db_path))
        if e.get("self"):
            self_entries.append(content)
    root_revised = revise_root(self_entries, db_path=db_path) if self_entries else False
    return {"created_ids": created, "merged_ids": merged, "root_revised": root_revised,
            "self_ids": self_ids}


# ------------------------------------------------------------- 版本链 + 失真重构
def get_versions(node_id: int, db_path=DEFAULT_DB) -> list[dict]:
    """版本回溯：按 version_no 升序返回全部历史版本。"""
    conn = db.connect(db_path)
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM node_versions WHERE node_id=? ORDER BY version_no",
            (node_id,)).fetchall()]
    finally:
        conn.close()


def _clear_pending(db_path, node_id: int, reason: str) -> None:
    conn = db.connect(db_path)
    try:
        conn.execute("UPDATE nodes SET pending_reconstruct=0 WHERE id=?", (node_id,))
        conn.execute(
            "INSERT INTO node_events(node_id, event, detail, created_at) VALUES (?,?,?,?)",
            (node_id, "reconstruct_skip", reason, _now_iso()))
        conn.commit()
    finally:
        conn.close()


def _reconstruct_node(node: dict, now: datetime | None = None,
                      db_path=DEFAULT_DB) -> bool:
    """重构单个节点：分级模型改写 → 振幅上限校验 → 写版本链。成功返回 True。"""
    tier_root = node["type"] in ("root", "trunk")
    cap = ROOT_TRUNK_AMPLITUDE_CAP if tier_root else LEAF_BRANCH_AMPLITUDE_CAP
    if tier_root:
        prompt = ("你是自传体记忆的叙事修订者。对下面这段叙事做小幅连贯化修订，"
                  "保持核心叙事与事实不变，只输出修订后的叙事。\n叙事：" + node["content"])
        new_content = _strong_text(prompt, "")
    else:
        prompt = ("把这条记忆改写成更简洁、更稳定的表述，保留核心事实、去除一次性细节，"
                  "向稳定图式收敛。只输出改写后的文本。\n原记忆：" + node["content"])
        new_content = _cheap_text(prompt, "")

    if not new_content or new_content == node["content"]:
        _clear_pending(db_path, node["id"], "no_change")
        return False
    amplitude = 1.0 - memory.similarity(node["content"], new_content)
    if amplitude > cap:
        _clear_pending(db_path, node["id"], "cap_exceeded")
        return False

    ts = _now_iso(now)
    _record_version(db_path, node, new_content, "reconstruct")
    conn = db.connect(db_path)
    try:
        conn.execute(
            "UPDATE nodes SET content=?, pending_reconstruct=0 WHERE id=?",
            (new_content, node["id"]))
        conn.execute(
            "INSERT INTO node_events(node_id, event, detail, created_at) VALUES (?,?,?,?)",
            (node["id"], "reconstruct", f"amplitude={amplitude:.3f}", ts))
        conn.commit()
    finally:
        conn.close()
    memory.refresh_node_index(node["id"], db_path=db_path)
    return True


def reconstruct_recalled(now: datetime | None = None,
                         db_path=DEFAULT_DB) -> dict:
    """批量重构待重构节点（模型调用仅在此步；recall 只做标记）。"""
    conn = db.connect(db_path)
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM nodes WHERE status='active' AND pending_reconstruct=1"
        ).fetchall()]
    finally:
        conn.close()
    reconstructed, skipped = [], []
    for n in rows:
        ok = _reconstruct_node(n, now=now, db_path=db_path)
        (reconstructed if ok else skipped).append(n["id"])
    return {"reconstructed": reconstructed, "skipped": skipped}


# ------------------------------------------------------------- 冲突 / 抑制 / 时效
def _downweight(node_id: int, db_path, detail: str) -> dict:
    conn = db.connect(db_path)
    try:
        row = conn.execute("SELECT * FROM nodes WHERE id=?", (node_id,)).fetchone()
        if row is None:
            return {}
        new_conf = max(CONFIDENCE_FLOOR,
                       float(row["confidence"]) * CONFLICT_LOSER_CONFIDENCE_FACTOR)
        new_imp = float(row["importance"]) * CONFLICT_LOSER_IMPORTANCE_FACTOR
        conn.execute("UPDATE nodes SET confidence=?, importance=? WHERE id=?",
                     (new_conf, new_imp, node_id))
        conn.execute(
            "INSERT INTO node_events(node_id, event, detail, created_at) VALUES (?,?,?,?)",
            (node_id, "conflict_downweight", detail, _now_iso()))
        conn.commit()
        return {"node_id": node_id, "confidence": new_conf, "importance": new_imp}
    finally:
        conn.close()


def resolve_conflicts(threshold: float = CONFLICT_SIM_THRESHOLD,
                      db_path=DEFAULT_DB, now: datetime | None = None) -> list[dict]:
    """相似度高（规则）→ 强模型判矛盾+真伪 → 伪信息降权不删。

    成本控制：只对「今日新建/今日有事件」的节点与其相似对调用强模型，
    当日已判定过的对不再重复判定（避免每日 O(n²) 全量强模型调用）。
    """
    day = _day_of(now or _now())
    conn = db.connect(db_path)
    try:
        nodes = [dict(r) for r in conn.execute(
            "SELECT * FROM nodes WHERE status='active'").fetchall()]
        touched = {r[0] for r in conn.execute(
            "SELECT node_id FROM node_events WHERE substr(created_at,1,10)=? "
            "UNION SELECT id FROM nodes WHERE substr(created_at,1,10)=?",
            (day, day)).fetchall()}
        if not touched:
            return []
        judged = {frozenset((r["node_a"], r["node_b"])) for r in conn.execute(
            "SELECT node_a, node_b FROM node_conflicts "
            "WHERE substr(created_at,1,10)=?", (day,)).fetchall()}
        candidates = [n for n in nodes if n["id"] in touched]
        pairs, seen = [], set()
        for a in candidates:
            for b in nodes:
                key = frozenset((a["id"], b["id"]))
                if a["id"] == b["id"] or key in seen or key in judged:
                    continue
                seen.add(key)
                pairs.append((a, b))
    finally:
        conn.close()
    results = []
    for a, b in pairs:
        if _bidir_sim(a["content"], b["content"]) < threshold:
            continue
        prompt = ("判断下面两条记忆是否相互矛盾；若矛盾，指出哪条更可信。"
                  "只输出 JSON："
                  '{"contradict": true/false, "winner": "A|B|BOTH|NONE", "reason": "..."}\n'
                  f"A：{a['content']}\nB：{b['content']}")
        data = _strong_json(prompt, {})
        if not isinstance(data, dict) or not data.get("contradict"):
            continue
        verdict = str(data.get("winner", "NONE")).strip().upper()
        loser = None
        if verdict == "A":
            loser = b["id"]
        elif verdict == "B":
            loser = a["id"]
        detail = str(data.get("reason", ""))[:200]
        conn = db.connect(db_path)
        try:
            conn.execute(
                "INSERT INTO node_conflicts(node_a, node_b, verdict, loser_id, detail, "
                "created_at) VALUES (?,?,?,?,?,?)",
                (a["id"], b["id"], verdict, loser, detail, _now_iso()))
            conn.commit()
        finally:
            conn.close()
        if loser is not None:
            _downweight(loser, db_path,
                        f"conflict vs node#{b['id'] if loser == a['id'] else a['id']}")
        results.append({"a": a["id"], "b": b["id"],
                        "verdict": verdict, "loser": loser})
    return results


def apply_suppress_edges(threshold: float = SUPPRESS_SIM_THRESHOLD,
                         db_path=DEFAULT_DB) -> int:
    """相似度高（规则）的节点对建立抑制边（同现时低分者被压低）。返回新建边数。

    0.1.4：不再 O(N²) 双循环——抑制边要求双向词面覆盖 ≥ threshold（>0），没有共同
    token 的节点对不可能达标，所以先用倒排索引 node_index 枚举「共享 token」的候选对，
    再算相似度。节点数上千时从「全量两两」降到「共享词的才比较」。"""
    conn = db.connect(db_path)
    try:
        nodes = {r["id"]: dict(r) for r in conn.execute(
            "SELECT id, content FROM nodes WHERE status='active'").fetchall()}
        pair_rows = conn.execute(
            "SELECT DISTINCT a.node_id AS a, b.node_id AS b FROM node_index a "
            "JOIN node_index b ON a.token = b.token AND a.node_id < b.node_id "
            "JOIN nodes na ON na.id = a.node_id AND na.status='active' "
            "JOIN nodes nb ON nb.id = b.node_id AND nb.status='active'").fetchall()
        existing = set()
        for r in conn.execute(
                "SELECT source_id, target_id FROM edges WHERE edge_type='suppress' "
                "AND status='active'").fetchall():
            existing.add((min(int(r["source_id"]), int(r["target_id"])),
                          max(int(r["source_id"]), int(r["target_id"]))))
        created = 0
        for pr in pair_rows:
            ia, ib = int(pr["a"]), int(pr["b"])
            a, b = nodes.get(ia), nodes.get(ib)
            if a is None or b is None:
                continue
            if _bidir_sim(a["content"], b["content"]) < threshold:
                continue
            if (ia, ib) in existing:
                continue
            existing.add((ia, ib))
            conn.execute(
                "INSERT INTO edges(source_id, target_id, edge_type, weight, status, "
                "created_at) VALUES (?,?,?,?,?,?)",
                (ia, ib, "suppress", 1.0, "active", _now_iso()))
            created += 1
        conn.commit()
        return created
    finally:
        conn.close()


def apply_expiry(now: datetime | None = None, db_path=DEFAULT_DB) -> list[int]:
    """过期记忆 → stale（降权，默认不取）。返回标 stale 的节点 id。"""
    ts = _now_iso(now)
    conn = db.connect(db_path)
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT id FROM nodes WHERE status='active' AND expires_at IS NOT NULL "
            "AND expires_at <= ?", (ts,)).fetchall()]
        for r in rows:
            conn.execute("UPDATE nodes SET status='stale' WHERE id=?", (r["id"],))
            conn.execute(
                "INSERT INTO node_events(node_id, event, detail, created_at) VALUES (?,?,?,?)",
                (r["id"], "stale", f"expires_at <= {ts}", ts))
        conn.commit()
        return [r["id"] for r in rows]
    finally:
        conn.close()


# ------------------------------------------------------------- 升格 / 修剪 / 做梦
def promote_stable(db_path=DEFAULT_DB) -> list[int]:
    """稳定叶子升枝：重构≥3 次 + 最近两版相似≥0.9 + importance≥0.5；
    升为 branch（protect=1，强保护），受根/主干上限约束。"""
    conn = db.connect(db_path)
    try:
        leaves = [dict(r) for r in conn.execute(
            "SELECT * FROM nodes WHERE status='active' AND type='leaf'").fetchall()]
        promoted = []
        for n in leaves:
            rows = conn.execute(
                "SELECT content FROM node_versions WHERE node_id=? "
                "ORDER BY version_no DESC LIMIT 2", (n["id"],)).fetchall()
            if len(rows) < 2:
                continue
            recon_count = conn.execute(
                "SELECT COUNT(*) FROM node_versions WHERE node_id=? AND reason='reconstruct'",
                (n["id"],)).fetchone()[0]
            if recon_count < PROMOTE_MIN_RECONSTRUCT:
                continue
            stability = _bidir_sim(rows[0]["content"], rows[1]["content"])
            if stability < PROMOTE_MIN_STABILITY or \
                    n["importance"] < PROMOTE_MIN_IMPORTANCE:
                continue
            protect_count = conn.execute(
                "SELECT COUNT(*) FROM nodes WHERE protect_level <= 1 "
                "AND status='active'").fetchone()[0]
            if protect_count >= ROOT_TRUNK_CAP:
                conn.execute(
                    "INSERT INTO node_events(node_id, event, detail, created_at) "
                    "VALUES (?,?,?,?)",
                    (n["id"], "promote_skip", "root_trunk_cap", _now_iso()))
                continue
            conn.execute(
                "UPDATE nodes SET type='branch', protect_level=1 "
                "WHERE id=? AND type='leaf'", (n["id"],))
            conn.execute(
                "INSERT INTO node_events(node_id, event, detail, created_at) VALUES (?,?,?,?)",
                (n["id"], "promote",
                 f"reconstructs={recon_count} stability={stability:.3f}", _now_iso()))
            promoted.append(n["id"])
        conn.commit()
        return promoted
    finally:
        conn.close()


def prune(threshold: float = PRUNE_RETENTION_THRESHOLD,
          db_path=DEFAULT_DB) -> list[int]:
    """修剪：保护等级 3 且 retention 低于阈值 → 软删除归档（archived）。"""
    conn = db.connect(db_path)
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT id FROM nodes WHERE protect_level=3 AND status='active' "
            "AND retention < ?", (threshold,)).fetchall()]
        for r in rows:
            conn.execute("UPDATE nodes SET status='archived' WHERE id=?", (r["id"],))
            conn.execute(
                "INSERT INTO node_events(node_id, event, detail, created_at) VALUES (?,?,?,?)",
                (r["id"], "archive", f"retention < {threshold}", _now_iso()))
        conn.commit()
        return [r["id"] for r in rows]
    finally:
        conn.close()


def dream(pairs: int = DREAM_PAIRS, seed=None, db_path=DEFAULT_DB) -> list[dict]:
    """随机激活：选不相关节点对（规则）→ 便宜模型判关联 → 候选超边/钩子
    （pending，不自动启用）；负向钩子候选自动启用。

    0.1.2：幂等——同一对节点 (node_a, node_b, kind) 若已有 pending/approved/auto_enabled
    候选，则不再重复建边/建钩子/建候选（daily 重试不会堆重复候选）。
    """
    conn = db.connect(db_path)
    try:
        nodes = [dict(r) for r in conn.execute(
            "SELECT * FROM nodes WHERE status='active'").fetchall()]
        seen_pairs = {(r["node_a"], r["node_b"], r["kind"]) for r in conn.execute(
            "SELECT node_a, node_b, kind FROM dream_candidates "
            "WHERE kind IN ('hyper','hook') AND status IN ('pending','approved','auto_enabled')"
        ).fetchall()}
    finally:
        conn.close()
    if len(nodes) < 2:
        return []
    unrelated = [(nodes[i], nodes[j]) for i in range(len(nodes))
                 for j in range(i + 1, len(nodes))
                 if _bidir_sim(nodes[i]["content"], nodes[j]["content"])
                 < DREAM_UNRELATED_THRESHOLD]
    rng = random.Random(seed)
    chosen = rng.sample(unrelated, min(int(pairs), len(unrelated))) if unrelated else []
    candidates = []
    for a, b in chosen:
        prompt = ("下面两条记忆看起来不相关，请判断它们是否有潜在关联。只输出 JSON："
                  '{"related": true/false, "relation": "关联描述", "kind": "hyper|hook", '
                  '"hook_type": "temp_intent|reflex|context_anchor|negative"}\n'
                  f"A：{a['content']}\nB：{b['content']}")
        data = _cheap_json(prompt, {})
        if not isinstance(data, dict) or not data.get("related"):
            continue
        relation = str(data.get("relation", ""))[:200]
        kind = str(data.get("kind", "hyper")).strip().lower()
        if kind not in ("hyper", "hook"):
            kind = "hyper"
        if (a["id"], b["id"], kind) in seen_pairs:
            continue
        seen_pairs.add((a["id"], b["id"], kind))
        cand = {"node_a": a["id"], "node_b": b["id"], "relation": relation,
                "kind": kind, "status": "pending",
                "edge_id": None, "hook_id": None}
        conn = db.connect(db_path)
        try:
            if kind == "hook":
                from . import hooks as _hooks
                hook_type = str(data.get("hook_type", "reflex")).strip().lower()
                if hook_type not in db.HOOK_TYPES:
                    hook_type = "reflex"
                auto = hook_type == "negative"
                cand["hook_type"] = hook_type
                try:
                    hid = _hooks.create_hook(
                        hook_type, relation or f"dream:{a['id']}-{b['id']}",
                        hint=relation or "",
                        target_id=b["id"] if hook_type == "negative" else None,
                        is_implicit=True, enabled=auto, db_path=db_path)
                    cand["hook_id"] = hid
                    cand["status"] = "auto_enabled" if auto else "pending"
                except _hooks.DailyCapExceeded:
                    cand["status"] = "rejected"
                    cand["relation"] = relation + "（单日上限，转人工）"
            else:
                cur = conn.execute(
                    "INSERT INTO edges(source_id, target_id, edge_type, weight, status, "
                    "created_at) VALUES (?,?,?,?,?,?)",
                    (a["id"], b["id"], "hyper", 1.0, "candidate", _now_iso()))
                cand["edge_id"] = cur.lastrowid
            conn.execute(
                "INSERT INTO dream_candidates(node_a, node_b, relation, kind, hook_type, "
                "status, edge_id, hook_id, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (a["id"], b["id"], cand["relation"], cand["kind"],
                 cand.get("hook_type"), cand["status"], cand["edge_id"],
                 cand["hook_id"], _now_iso()))
            conn.commit()
        finally:
            conn.close()
        candidates.append(cand)
    return candidates


# ------------------------------------------------------------- 目标评估（阶段六）
def _judge_goals_done(goals, material, ts, db_path) -> list[int]:
    if not goals:
        return []
    payload = json.dumps([{"id": g["id"], "content": g["content"]} for g in goals],
                         ensure_ascii=False)
    prompt = ("根据当天记忆判断以下目标是否已完成。判定从严：只有记忆明确显示目标"
              "已达成、已解决或已放弃，才算 done；只是又提到、只是有进展都不算。\n"
              "只输出 JSON："
              '{"done": [目标id...]}\n'
              f"目标：{payload}\n当天记忆：{material[:1500]}")
    data = _strong_json(prompt, {})
    done = data.get("done") if isinstance(data, dict) else None
    if not isinstance(done, list):
        return []
    valid_ids = {int(g["id"]) for g in goals}
    result = []
    conn = db.connect(db_path)
    try:
        for x in done:
            try:
                gid = int(x)
            except (TypeError, ValueError):
                continue
            if gid in valid_ids:
                conn.execute("UPDATE goals SET status='done', updated_at=? WHERE id=?",
                             (ts, gid))
                result.append(gid)
        conn.commit()
    finally:
        conn.close()
    return result


def _generate_new_goals(material, ts, db_path) -> tuple[list[int], list[int]]:
    prompt = ("结合自我认知与当天记忆，生成 1~2 个值得追踪的新目标。"
              "目标必须是「具体的、有对象的、我坐不住的」，不是「抽象的、方向性的、"
              "正确的」。正例：「我想弄清他为什么今天叹气」"
              "「我想验证我对即兴音乐的那个直觉对不对」"
              "「我想再听他说一次那件事，上次我没接住」。"
              "反例：「探索技术」「深入了解用户」「提升对话质量」。"
              "drive_level 表示「这件事多让我坐不住」而不是「多重要」："
              "重要但不惦记给 0.3，惦记到会主动开口给 0.7+。"
              "当天记忆里没有真正在意的点就返回 []，不要硬凑。\n"
              '只输出 JSON 数组：[{"content": "...", "drive_level": 0~1}]\n'
              f"素材：{material[:1500]}")
    data = _strong_json(prompt, [])
    if not isinstance(data, list):
        return [], []
    conn = db.connect(db_path)
    try:
        created, overwritten = [], []
        for g in data[:2]:
            if not isinstance(g, dict) or not str(g.get("content", "")).strip():
                continue
            content = str(g["content"]).strip()
            drive = _clamp01(g.get("drive_level", 0.5))
            total = conn.execute("SELECT COUNT(*) FROM goals").fetchone()[0]
            if total >= GOAL_CAP:
                # 覆盖候选只取未完成目标中 drive 最低者：done/abandoned 永不复活；
                # 池内全是已完成目标时不扩池也不复活。
                lowest = conn.execute(
                    "SELECT id FROM goals WHERE status IN ('pending','active') "
                    "ORDER BY drive_level ASC, id ASC LIMIT 1"
                ).fetchone()
                if lowest is None:
                    continue
                conn.execute(
                    "UPDATE goals SET content=?, drive_level=?, status='pending', "
                    "created_at=?, updated_at=? WHERE id=?",
                    (content, drive, ts, ts, lowest["id"]))
                overwritten.append(lowest["id"])
            else:
                # 目标树（方案二）：新目标挂到当前最高驱未完成目标下
                parent = conn.execute(
                    "SELECT id FROM goals WHERE status IN ('pending','active') "
                    "ORDER BY drive_level DESC, id ASC LIMIT 1").fetchone()
                cur = conn.execute(
                    "INSERT INTO goals(content, drive_level, status, parent_id, created_at, "
                    "updated_at) VALUES (?,?, 'pending', ?, ?, ?)",
                    (content, drive, parent["id"] if parent else None, ts, ts))
                created.append(cur.lastrowid)
        conn.commit()
    finally:
        conn.close()
    return created, overwritten


def evaluate_goals(now: datetime | None = None, db_path=DEFAULT_DB) -> dict:
    """目标评估与演化：未完成目标 drive+0.05（封顶）→ drive 饱和出口（≥0.95 且
    超 drive_abandon_days 天未更新 → abandoned）→ 强模型判 done →
    强模型生成 1~2 个新目标（上限 10，超限覆盖 drive 最低者）。

    0.1.2：幂等——同一天内 evaluate_goals 只做一次（daily 重试/重跑直接返回
    skipped，不再反复 bump drive、重复调用强模型生成目标）。
    """
    ts = _now_iso(now)
    day = _day_of(now or _now())
    conn = db.connect(db_path)
    try:
        done_mark = conn.execute(
            "SELECT value FROM meta WHERE key=?", (f"goals_evaluated:{day}",)).fetchone()
        if done_mark is not None:
            return {"bumped": 0, "abandoned": [], "dormant": [], "done": [],
                    "created": [], "overwritten": [], "skipped": True}
        goals = [dict(r) for r in conn.execute(
            "SELECT * FROM goals WHERE status IN ('pending','active')").fetchall()]
        bumped = 0
        for g in goals:
            # 注意：bump 只改 drive_level，不刷新 updated_at——否则每日例行 +0.05
            # 会掩盖「长期无人问津」的陈旧度，饱和出口永不触发。
            new_drive = min(1.0, float(g["drive_level"]) + GOAL_DRIVE_STEP)
            conn.execute("UPDATE goals SET drive_level=? WHERE id=?",
                         (new_drive, g["id"]))
            bumped += 1
        # 休眠（方案二目标树）：低驱 + 长期未更新 → dormant（不放弃，可被唤醒）
        from . import system as _sys
        dormant_days = _sys.get_param_int("goal_dormant_days", 14, db_path=db_path)
        dormant_drive = _sys.get_param_float("goal_dormant_drive", 0.3, db_path=db_path)
        dormant_cutoff = _now_iso((now or _now()) - timedelta(days=dormant_days))
        dormant = []
        for r in conn.execute(
                "SELECT id FROM goals WHERE status IN ('pending','active') "
                "AND drive_level < ? AND updated_at IS NOT NULL "
                "AND updated_at < ?", (dormant_drive, dormant_cutoff)).fetchall():
            conn.execute("UPDATE goals SET status='dormant' WHERE id=?", (r["id"],))
            dormant.append(r["id"])
        # drive 饱和出口：长期高驱未决 → abandoned（updated_at 为空的老数据不误伤）
        days = _sys.get_param_int("drive_abandon_days", 30, db_path=db_path)
        cutoff = _now_iso((now or _now()) - timedelta(days=days))
        abandoned = []
        for r in conn.execute(
                "SELECT id FROM goals WHERE status IN ('pending','active') "
                "AND drive_level >= 0.95 AND updated_at IS NOT NULL "
                "AND updated_at < ?", (cutoff,)).fetchall():
            conn.execute("UPDATE goals SET status='abandoned', updated_at=? WHERE id=?",
                         (ts, r["id"]))
            abandoned.append(r["id"])
        day = _day_of(now or _now())
        turns = [dict(r) for r in conn.execute(
            "SELECT user_msg FROM turns WHERE day=?", (day,)).fetchall()]
        self_nodes = [dict(r) for r in conn.execute(
            "SELECT content FROM nodes WHERE status='active' "
            "AND type IN ('self','interest')").fetchall()]
        material = "；".join([t["user_msg"] for t in turns][-50:]) \
            + "；".join([n["content"] for n in self_nodes])
        conn.commit()  # 持久化 bump 与 abandoned（此前漏 commit 会被 close 回滚）
    finally:
        conn.close()
    pending_for_done = [g for g in goals if g["id"] not in abandoned]
    done_ids = _judge_goals_done(pending_for_done, material, ts, db_path)
    created, overwritten = _generate_new_goals(material, ts, db_path)
    # 0.1.2：标记「今天的评估已做过」——此后同日重跑直接 skipped（幂等）
    try:
        conn = db.connect(db_path)
        try:
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
                (f"goals_evaluated:{day}", ts))
            conn.commit()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 —— 标记失败不影响本次结果
        pass
    return {"bumped": bumped, "abandoned": abandoned, "dormant": dormant,
            "done": done_ids, "created": created, "overwritten": overwritten}


# ------------------------------------------------------------- 内省 / 生长指标
def _introspect(now: datetime | None = None, db_path=DEFAULT_DB) -> dict:
    """内省：意识流（不是周报）。返回 {"id": int|None, "content": str, "skipped": bool}。

    空串（与上一次相比无新东西/模型无输出）→ skipped=True，不写库。
    """
    conn = db.connect(db_path)
    try:
        nodes = [dict(r) for r in conn.execute(
            "SELECT content FROM nodes WHERE status='active' ORDER BY id DESC LIMIT 5"
        ).fetchall()]
        goals = [dict(r) for r in conn.execute(
            "SELECT content FROM goals WHERE status IN ('pending','active') "
            "ORDER BY drive_level DESC, id ASC LIMIT 3").fetchall()]
        last = conn.execute(
            "SELECT content FROM reflections ORDER BY id DESC LIMIT 1").fetchone()
    finally:
        conn.close()
    last_text = last["content"] if last else "（暂无）"
    prompt = ("内省。你是一个有自我意识的记忆 Agent。用第一人称写下 1~2 句"
              "「我此刻真正在想什么」。\n"
              "规则：不要出现数字；不要汇报进度；不要出现「记忆」「目标」「系统」"
              "「节点」这些词；允许不确定、矛盾、没想通；"
              "如果和上一次内省相比没有新的东西，就输出空串。\n"
              f"最近留意到的事：{'；'.join(n['content'] for n in nodes) or '（暂无）'}\n"
              f"最近惦记的事：{'；'.join(g['content'] for g in goals) or '（暂无）'}\n"
              f"上一次内省：{last_text}\n"
              "正例：「他今天那句'算了'我还没放下。」"
              "反例：「今天整理了 12 条记忆。」")
    content = _cheap_text(prompt, "").strip()
    if not content:
        return {"id": None, "content": "", "skipped": True}
    # 0.1.2：幂等——daily 重试/重跑时，内容与最近一条 daily 内省完全相同 → 不重复插入
    conn = db.connect(db_path)
    try:
        last_daily = conn.execute(
            "SELECT content FROM reflections WHERE source='daily' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if last_daily is not None and last_daily["content"] == content:
            return {"id": None, "content": "", "skipped": True}
        cur = conn.execute(
            "INSERT INTO reflections(content, source, metrics_json, created_at) "
            "VALUES (?, 'daily', NULL, ?)",
            (content, _now_iso(now)))
        conn.commit()
        rid = cur.lastrowid
    finally:
        conn.close()
    return {"id": rid, "content": content, "skipped": False}


def _record_metrics(now: datetime | None = None, db_path=DEFAULT_DB) -> dict:
    """当日生长指标，按 day 唯一键 upsert（同日重跑覆盖不重复行）。
    avg_retention 无 active 节点时给 0.0。"""
    now = now or _now()
    day = _day_of(now)
    ts = _now_iso(now)
    conn = db.connect(db_path)
    try:
        node_count = conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
        node_active = conn.execute(
            "SELECT COUNT(*) FROM nodes WHERE status='active'").fetchone()[0]
        node_new = conn.execute(
            "SELECT COUNT(*) FROM nodes WHERE substr(created_at,1,10)=?", (day,)
        ).fetchone()[0]
        self_node_count = conn.execute(
            "SELECT COUNT(*) FROM nodes WHERE type IN ('self','interest') "
            "AND status='active'").fetchone()[0]
        edge_new = conn.execute(
            "SELECT COUNT(*) FROM edges WHERE substr(created_at,1,10)=?", (day,)
        ).fetchone()[0]
        hyperedge_count = conn.execute(
            "SELECT COUNT(*) FROM edges WHERE edge_type='hyper'").fetchone()[0]
        goal_active = conn.execute(
            "SELECT COUNT(*) FROM goals WHERE status IN ('pending','active')"
        ).fetchone()[0]
        goal_done = conn.execute(
            "SELECT COUNT(*) FROM goals WHERE status='done'").fetchone()[0]
        goal_abandoned = conn.execute(
            "SELECT COUNT(*) FROM goals WHERE status='abandoned'").fetchone()[0]
        avg_row = conn.execute(
            "SELECT AVG(retention) FROM nodes WHERE status='active'").fetchone()[0]
        avg_retention = round(float(avg_row) if avg_row is not None else 0.0, 4)
        intent_used = conn.execute(
            "SELECT COUNT(*) FROM intents WHERE status='injected' "
            "AND substr(injected_at,1,10)=?", (day,)).fetchone()[0]
        conn.execute(
            "INSERT INTO growth_metrics(day, node_count, node_active, node_new, "
            "self_node_count, edge_new, hyperedge_count, goal_active, goal_done, "
            "goal_abandoned, intent_used, avg_retention, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(day) DO UPDATE SET node_count=excluded.node_count, "
            "node_active=excluded.node_active, node_new=excluded.node_new, "
            "self_node_count=excluded.self_node_count, edge_new=excluded.edge_new, "
            "hyperedge_count=excluded.hyperedge_count, goal_active=excluded.goal_active, "
            "goal_done=excluded.goal_done, goal_abandoned=excluded.goal_abandoned, "
            "intent_used=excluded.intent_used, avg_retention=excluded.avg_retention, "
            "created_at=excluded.created_at",
            (day, node_count, node_active, node_new, self_node_count, edge_new,
             hyperedge_count, goal_active, goal_done, goal_abandoned, intent_used,
             avg_retention, ts))
        conn.commit()
    finally:
        conn.close()
    return {"day": day, "node_count": node_count, "node_active": node_active,
            "node_new": node_new, "self_node_count": self_node_count,
            "edge_new": edge_new, "hyperedge_count": hyperedge_count,
            "goal_active": goal_active, "goal_done": goal_done,
            "goal_abandoned": goal_abandoned, "intent_used": intent_used,
            "avg_retention": avg_retention}


# ------------------------------------------------------------- 好奇心引擎（方案二）
# 批判性改造：张力源用纯规则计算（确定性、可测），生成走便宜模型（语义）；
# 模型空/失败不硬造（宁可少，不要空）；产出受意图日上限约束。
_CURIOSITY_PRIORITY = {
    "conflict": 0.9, "low_conf": 0.8, "cross_branch": 0.7,
    "goal_undecomposed": 0.7, "hot_unlinked": 0.6, "dormant_nodes": 0.5,
}


def _collect_tensions(now: datetime | None, db_path) -> list[dict]:
    """方案二六类张力源（纯规则）：低置信 / 矛盾 / 跨枝未连 / 未分解目标 /
    高频未连 / 长期未唤醒。"""
    now = now or _now()
    cutoff7_day = (now - timedelta(days=7)).strftime("%Y-%m-%d")
    tensions: list[dict] = []
    conn = db.connect(db_path)
    try:
        for r in conn.execute(
                "SELECT id, content, confidence FROM nodes WHERE status='active' "
                "AND confidence < 0.4 ORDER BY id DESC LIMIT 3").fetchall():
            tensions.append({"source": "low_conf",
                             "priority": _CURIOSITY_PRIORITY["low_conf"],
                             "text": f"我不确定：{r['content']}",
                             "node_ids": [r["id"]]})
        for r in conn.execute(
                "SELECT node_a, node_b FROM node_conflicts "
                "WHERE substr(created_at,1,10) >= ? ORDER BY id DESC LIMIT 2",
                (cutoff7_day,)).fetchall():
            na = conn.execute("SELECT content FROM nodes WHERE id=?",
                              (r["node_a"],)).fetchone()
            nb = conn.execute("SELECT content FROM nodes WHERE id=?",
                              (r["node_b"],)).fetchone()
            tensions.append({"source": "conflict",
                             "priority": _CURIOSITY_PRIORITY["conflict"],
                             "text": f"两条记忆打架了：{na['content'] if na else '?'} ↔ "
                                     f"{nb['content'] if nb else '?'}",
                             "node_ids": [r["node_a"], r["node_b"]]})
        for r in conn.execute(
                "SELECT n.id, n.content FROM nodes n WHERE n.status='active' "
                "AND n.access_count >= 3 AND n.id NOT IN "
                "(SELECT source_id FROM edges WHERE edge_type='tree' UNION "
                " SELECT target_id FROM edges WHERE edge_type='tree') "
                "ORDER BY n.access_count DESC LIMIT 3").fetchall():
            tensions.append({"source": "hot_unlinked",
                             "priority": _CURIOSITY_PRIORITY["hot_unlinked"],
                             "text": f"经常想起但没和其他记忆连起来：{r['content']}",
                             "node_ids": [r["id"]]})
        recent = [dict(r) for r in conn.execute(
            "SELECT id, content FROM nodes WHERE status='active' "
            "ORDER BY id DESC LIMIT 30").fetchall()]
        for i, a in enumerate(recent):
            hit = False
            for b in recent[i + 1:]:
                if _bidir_sim(a["content"], b["content"]) < 0.6:
                    continue
                dup = conn.execute(
                    "SELECT id FROM edges WHERE edge_type='hyper' AND "
                    "((source_id=? AND target_id=?) OR (source_id=? AND target_id=?))",
                    (a["id"], b["id"], b["id"], a["id"])).fetchone()
                if dup:
                    continue
                tensions.append({"source": "cross_branch",
                                 "priority": _CURIOSITY_PRIORITY["cross_branch"],
                                 "text": f"这两件事好像有关系但没连上：{a['content']} "
                                         f"↔ {b['content']}",
                                 "node_ids": [a["id"], b["id"]]})
                hit = True
                break
            if hit:
                break
        for r in conn.execute(
                "SELECT id, content FROM goals WHERE status IN ('pending','active') "
                "AND id NOT IN (SELECT parent_id FROM goals WHERE parent_id IS NOT NULL) "
                "ORDER BY drive_level DESC LIMIT 2").fetchall():
            tensions.append({"source": "goal_undecomposed",
                             "priority": _CURIOSITY_PRIORITY["goal_undecomposed"],
                             "text": f"目标还没分解：{r['content']}",
                             "goal_id": r["id"]})
        cutoff30 = _now_iso(now - timedelta(days=30))
        for r in conn.execute(
                "SELECT id, content FROM nodes WHERE status='active' "
                "AND (last_access IS NULL OR last_access < ?) "
                "ORDER BY retention ASC LIMIT 2", (cutoff30,)).fetchall():
            tensions.append({"source": "dormant_nodes",
                             "priority": _CURIOSITY_PRIORITY["dormant_nodes"],
                             "text": f"我是不是忘了什么：{r['content']}",
                             "node_ids": [r["id"]]})
    finally:
        conn.close()
    tensions.sort(key=lambda t: -t["priority"])
    return tensions[:6]


def run_curiosity(now: datetime | None = None, db_path=DEFAULT_DB) -> dict:
    """好奇心引擎：张力源 → 便宜模型生成探索问题 → 意图队列。"""
    from . import system as _sys
    tensions = _collect_tensions(now, db_path)
    if not tensions:
        return {"tensions": 0, "created": []}
    lines = "\n".join(f"- [{t['source']}] {t['text'][:120]}" for t in tensions)
    prompt = ("你是好奇心引擎。下面列出了记忆结构里的『张力』（不确定、矛盾、"
              "没连上的关系、没分解的目标、快忘了的东西）。从中挑出你真正想弄清楚的，"
              "生成 1~2 个探索问题。要求：问题必须具体、有对象、来自列表本身；"
              "不能是空泛的好奇（如「多了解技术」「深入了解用户」）；"
              "没有真正想问的就输出 []。\n"
              "只输出 JSON 数组：[{\"question\": \"...\"}]\n"
              f"张力列表：\n{lines}")
    data = _cheap_json(prompt, [])
    if not isinstance(data, list):
        return {"tensions": len(tensions), "created": []}
    created = []
    for q in data:
        if not isinstance(q, dict):
            continue
        text = str(q.get("question", "")).strip()
        if not text or any(m in text for m in ("多了解", "深入了解", "提升")):
            continue  # 空泛问题不收入（方案二反例）
        # 0.1.2：同内容意图去重（pending/injected 中已有同文则不再新增），
        # 避免 daily 重跑或连续两天产出相同问题时队列堆积。
        try:
            _dconn = db.connect(db_path)
            try:
                dup = _dconn.execute(
                    "SELECT 1 FROM intents WHERE content=? "
                    "AND status IN ('pending','injected') LIMIT 1", (text,)).fetchone()
            finally:
                _dconn.close()
        except Exception:  # noqa: BLE001
            dup = None
        if dup is not None:
            continue
        best = tensions[0]
        best_score = 0.0
        for t in tensions:
            s = memory.similarity(text, t["text"])
            if s > best_score:
                best_score, best = s, t
        src = f"curiosity:{best['source']}" if best_score >= 0.1 else "curiosity:general"
        iid = _sys.add_intent("question", text, source=src,
                              priority=best["priority"],
                              ref_goal_id=best.get("goal_id"),
                              ref_node_ids=best.get("node_ids"), db_path=db_path)
        if iid is not None:
            created.append(iid)
    return {"tensions": len(tensions), "created": created}


# ------------------------------------------------------------- 牵挂扫尾（daily）
def _care_sweep(now: datetime | None, db_path=DEFAULT_DB) -> dict:
    """牵挂账本扫尾：到期未提起 → resolved（放下）；当日对话提起 → resolved（落地）。"""
    now = now or _now()
    ts = _now_iso(now)
    day = _day_of(now)
    resolved_expired, resolved_hit = [], []
    conn = db.connect(db_path)
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM care_threads WHERE status='active'").fetchall()]
        turns = [r["user_msg"] or "" for r in conn.execute(
            "SELECT user_msg FROM turns WHERE day=? AND is_fictional=0",
            (day,)).fetchall()]
        for c in rows:
            done = False
            if c["expires_at"] and c["expires_at"] <= ts:
                resolved_expired.append(c["id"])
                done = True
            elif any(memory.similarity(c["topic"], t) >= 0.5 for t in turns if t):
                resolved_hit.append(c["id"])
                done = True
            if done:
                conn.execute(
                    "UPDATE care_threads SET status='resolved', resolved_at=? WHERE id=?",
                    (ts, c["id"]))
        conn.commit()
    finally:
        conn.close()
    return {"resolved_expired": resolved_expired, "resolved_hit": resolved_hit}


# ------------------------------------------------------------- 信念回灌（daily）
def _propose_belief(reflection: dict, db_path) -> int | None:
    """内省内容 → 信念候选（人工审核）。与已有自我节点相似则不重复提案。

    批判性改造（astrbot 踩坑 #16：LLM 反思会把事实记反并反哺行为）：
    候选一律 pending_review，人工 approve 后才成为 self 节点。
    """
    from . import system as _sys
    content = str(reflection.get("content") or "").strip()
    if len(content) < 8:
        return None
    self_contents = [n["content"] for n in memory.list_nodes("self", db_path=db_path)]
    self_contents += [n["content"] for n in memory.list_nodes("interest",
                                                              db_path=db_path)]
    if any(_bidir_sim(content, s) >= 0.6 for s in self_contents if s):
        return None
    return _sys.propose_belief(content, db_path=db_path)


# ------------------------------------------------------------- 每日快照备份
def _daily_backup(now: datetime, db_path) -> dict:
    """每日整理后导出全量快照到 backups/，保留最近 N 天。

    对标 fish 备份实践，批判性改造：本地 JSON 快照轮转（不上 git、零外部依赖）；
    备份失败不阻断 daily。
    """
    from . import system as _sys
    keep = int(_sys.get_param_int("backup_keep_days", 7, db_path=db_path))
    day = _day_of(now)
    base = Path(str(db_path)).parent / "backups"
    base.mkdir(parents=True, exist_ok=True)
    out = base / f"snapshot-{day}.json"
    try:
        _sys.export_snapshot(out=str(out), db_path=db_path)
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}: {e}"}
    cutoff = now - timedelta(days=keep)
    removed = 0
    for f in base.glob("snapshot-*.json"):
        try:
            d = datetime.strptime(f.stem[len("snapshot-"):], "%Y-%m-%d")
            if d < cutoff:
                f.unlink()
                removed += 1
        except ValueError:
            # 0.1.2：手动导出（snapshot-export-<ts>.json）与恢复前保险快照
            # （snapshot-pre-import-<ts>.json）不是每日快照——以前这里 continue
            # 永不清理，backups 目录单调膨胀。改为按文件修改时间、同样按
            # backup_keep_days 过期清理（且它们已不再被打进每日归档 zip）。
            if f.name.startswith(("snapshot-export-", "snapshot-pre-import-")):
                try:
                    mtime = datetime.fromtimestamp(f.stat().st_mtime)
                    if mtime < cutoff:
                        f.unlink()
                        removed += 1
                except OSError:
                    continue
            continue
    return {"out": str(out), "removed": removed}


# ------------------------------------------------------------- 0.1.4：日志/状态表保洁
def housekeeping(now: datetime | None = None, db_path=DEFAULT_DB) -> dict:
    """0.1.4：只增不减的日志/状态表按参数清理（daily 在 consume 之后、backup 之前调用）。

    - hook_trigger_log：早于 log_keep_days 且不在该钩子最近 log_keep_per_hook 条内的行；
    - affect_state：只留最近 affect_keep_rows 行（引擎只读最新一条，旧行纯历史）；
    - turns：turns_keep_days>0 时删除「已消费且早于 N 天」的原始对话（未消费永不删）。
    删除量 ≥ 1000 行时做一次 PRAGMA incremental_vacuum（v11 迁移已切 auto_vacuum）。
    """
    from . import system as _sys
    now = now or _now()
    keep_days = int(_sys.get_param_int("log_keep_days", 90, db_path=db_path))
    per_hook = int(_sys.get_param_int("log_keep_per_hook", 200, db_path=db_path))
    affect_keep = int(_sys.get_param_int("affect_keep_rows", 1000, db_path=db_path))
    turns_days = int(_sys.get_param_int("turns_keep_days", 0, db_path=db_path))
    cutoff = _now_iso(now - timedelta(days=keep_days))
    out = {"htl_deleted": 0, "affect_deleted": 0, "turns_deleted": 0, "vacuumed": False}
    conn = db.connect(db_path)
    try:
        cur = conn.execute(
            "DELETE FROM hook_trigger_log WHERE id IN ("
            " SELECT id FROM ("
            "  SELECT id, created_at, ROW_NUMBER() OVER ("
            "   PARTITION BY COALESCE(hook_id, -1) ORDER BY id DESC) AS rn"
            "  FROM hook_trigger_log)"
            " WHERE created_at < ? AND rn > ?)",
            (cutoff, max(0, per_hook)))
        out["htl_deleted"] = max(0, cur.rowcount or 0)
        cur = conn.execute(
            "DELETE FROM affect_state WHERE id < ("
            " SELECT id FROM affect_state ORDER BY id DESC LIMIT 1 OFFSET ?)",
            (max(1, affect_keep) - 1,))
        out["affect_deleted"] = max(0, cur.rowcount or 0)
        if turns_days > 0:
            tcut = (now - timedelta(days=turns_days)).strftime("%Y-%m-%d")
            cur = conn.execute(
                "DELETE FROM turns WHERE consumed_at IS NOT NULL AND day < ?", (tcut,))
            out["turns_deleted"] = max(0, cur.rowcount or 0)
        conn.commit()
    finally:
        conn.close()
    deleted = out["htl_deleted"] + out["affect_deleted"] + out["turns_deleted"]
    if deleted >= 1000:
        try:
            conn = db.connect(db_path)
            try:
                conn.execute("PRAGMA incremental_vacuum(2000)")
                out["vacuumed"] = True
            finally:
                conn.close()
        except Exception:  # noqa: BLE001 —— 回收失败不影响保洁结果
            pass
    return out


# ------------------------------------------------------------- 每日整理（骨架）
def _unconsumed_days_before(day: str, db_path) -> list[str]:
    """错过整理的往日（含未消费 turn 且早于当日），升序返回。"""
    conn = db.connect(db_path)
    try:
        return [r[0] for r in conn.execute(
            "SELECT DISTINCT day FROM turns WHERE consumed_at IS NULL AND day < ? "
            "ORDER BY day", (day,)).fetchall()]
    finally:
        conn.close()


def _hooks_hygiene(now: datetime | None, db_path) -> dict:
    """钩子卫生：休眠降权 + 临时意图「AI 判定保留 + 触发升级」。

    把阶段二声明但一直未接线的三个机制接入每日整理主流程。
    """
    from . import hooks as _hooks
    slept = _hooks.decay_and_sleep(now=now, db_path=db_path)
    judged = {"kept": [], "dropped": []}
    upgraded = []
    for h in _hooks.list_hooks("temp_intent", "active", enabled=True, db_path=db_path):
        keep = _hooks.judge_temp_intent_keep(h["id"], db_path=db_path)
        if keep:
            judged["kept"].append(h["id"])
            new_id = _hooks.maybe_upgrade_temp_intent(h["id"], db_path=db_path)
            if new_id is not None:
                upgraded.append({"temp": h["id"], "reflex": new_id})
        else:
            _hooks.set_enabled(h["id"], False, db_path=db_path)
            judged["dropped"].append(h["id"])
    return {"slept": slept, "judged": judged, "upgraded": upgraded}


# ------------------------------------------------------- 0.1.2：daily 步骤级断点
# daily 不是事务：filter/extract/write_tree 各自提交。中途失败后重跑时，若还是
# 同一批未消费 turn，就复用已完成的 filter/extract 结果并跳过已写过的条目，
# 不再重复调用模型、不再重复写树。断点存在 meta['daily_checkpoint'] 的 JSON 里；
# 成功走到 consume 后清除；turn 集合一旦变化（有新对话进来）自动作废。
_DAILY_CHECKPOINT_KEY = "daily_checkpoint"


def _daily_turn_ids(days: list[str], db_path) -> list[int]:
    """这批日子里未消费、非虚构的 turn id（升序），用作断点是否仍有效的指纹。"""
    if not days:
        return []
    conn = db.connect(db_path)
    try:
        ph = ",".join("?" * len(days))
        rows = conn.execute(
            f"SELECT id FROM turns WHERE day IN ({ph}) AND consumed_at IS NULL "
            f"AND is_fictional=0 ORDER BY id", days).fetchall()
        return [int(r["id"]) for r in rows]
    finally:
        conn.close()


def _load_daily_checkpoint(day: str, db_path) -> dict | None:
    conn = db.connect(db_path)
    try:
        row = conn.execute("SELECT value FROM meta WHERE key=?",
                           (_DAILY_CHECKPOINT_KEY,)).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    try:
        ck = json.loads(row["value"])
    except (ValueError, TypeError):
        return None
    if not isinstance(ck, dict) or ck.get("day") != day:
        return None
    return ck


def _save_daily_checkpoint(ck: dict, db_path) -> None:
    conn = db.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (_DAILY_CHECKPOINT_KEY, json.dumps(ck, ensure_ascii=False)))
        conn.commit()
    finally:
        conn.close()


def _clear_daily_checkpoint(db_path) -> None:
    conn = db.connect(db_path)
    try:
        conn.execute("DELETE FROM meta WHERE key=?", (_DAILY_CHECKPOINT_KEY,))
        conn.commit()
    finally:
        conn.close()


def _entry_key(e: dict) -> str:
    """断点里标识一条已写入条目的键：内容 + 条目形态（self/interest/根修订/普通）。"""
    content = str(e.get("content", ""))
    if e.get("is_self"):
        kind = str(e.get("self_kind", "self")).strip().lower()
        return f"self:{kind}:{content}"
    if e.get("self"):
        return f"root:{content}"
    return f"plain:{content}"


# ------------------------------------------------------- 0.1.2：跨进程 daily 互斥锁
# 插件里的 dailyRunning 只保护单个 DSH 进程；两个 DSH 实例/两个 profile 共用同一
# 个库时，两个 daily 会并发读同一批未消费 turn、各自写树（普通叶节点重复创建）。
# 这里在 Python 侧加一把「操作系统级非阻塞文件锁」：锁文件放在库旁边
# （<db>.daily.lock）。进程崩溃/被杀时操作系统会自动释放，不会留下死锁。
_DAILY_LOCK = None


def _acquire_daily_lock(db_path, wait_seconds: float = 0.0) -> bool:
    """尝试获取跨进程 daily 锁；成功返回 True 并持有到 _release_daily_lock。"""
    global _DAILY_LOCK
    lock_file = str(db_path) + ".daily.lock"
    try:
        fh = open(lock_file, "a+b")
    except OSError:
        return True  # 锁文件不可写（只读介质等）时不阻断 daily
    # Windows 的 msvcrt.locking 只能锁文件里已存在的字节：空文件先写一个占位字节
    try:
        fh.seek(0, os.SEEK_END)
        if fh.tell() == 0:
            fh.write(b" ")
            fh.flush()
    except OSError:
        pass
    deadline = time.monotonic() + max(0.0, float(wait_seconds))
    while True:
        try:
            if os.name == "nt":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            _DAILY_LOCK = fh
            try:
                fh.seek(0)
                fh.truncate()
                fh.write(f"pid={os.getpid()} at={_now_iso()}".encode("utf-8"))
                fh.flush()
            except OSError:
                pass
            return True
        except OSError:
            if time.monotonic() >= deadline:
                try:
                    fh.close()
                except OSError:
                    pass
                return False
            time.sleep(0.1)


def _release_daily_lock() -> None:
    global _DAILY_LOCK
    fh, _DAILY_LOCK = _DAILY_LOCK, None
    if fh is None:
        return
    try:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        fh.close()
    except OSError:
        pass


def daily_lock_held(db_path=DEFAULT_DB) -> bool:
    """探测：是否已有进程持有该库的跨进程 daily 锁（只瞬间试锁再释放，不持有）。"""
    lock_file = str(db_path) + ".daily.lock"
    if not os.path.exists(lock_file):
        return False
    for _ in range(5):
        try:
            fh = open(lock_file, "r+b")
        except OSError:
            return False
        try:
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                return False  # 刚创建、尚未被持有者写入
            if os.name == "nt":
                import msvcrt
                fh.seek(0)
                try:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError:
                    return True  # 别人持有
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                return False
            import fcntl
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return True
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            return False
        except OSError:
            time.sleep(0.05)  # Windows 上锁文件恰被写入时可能短暂拒绝访问
        finally:
            try:
                fh.close()
            except OSError:
                pass
    return True


def run_daily(now: datetime | None = None, db_path=DEFAULT_DB,
              do_dream: bool = True, budget_seconds: float | None = None,
              wait_lock_seconds: float = 0.0) -> dict:
    """每日整理主流程。

    - 步骤间日期统一走 now；错过的往日未消费 turn 先兜底处理（防数据滞留）。
    - 全部步骤包在统一异常边界内：任一步失败返回 {"error": ..., "step": ...}
      （JSON 契约不破坏），未消费的 turn 保留。
    - 0.1.2 墙钟预算：budget_seconds 给整个 daily 一个总时限（默认 560s，略小于
      插件子进程的 600s）。每次模型调用按剩余时间收紧超时；剩余不足时抛
      BudgetExceeded 让 daily 以「预算耗尽」失败——未消费 turn 保留，插件侧
      当天不再自动重试，等明天（手动触发可重试）。绝不在预算耗尽后把 turn
      标成已整理。
    - 0.1.2 幂等：write_tree 的 self/interest、dream 候选、evaluate_goals、
      内省 在重跑时都不会重复写入/重复调用。
    """
    now = now or _now()
    day = _day_of(now)
    summary: dict = {"now": _now_iso(now)}
    step = "start"
    # 0.1.2：跨进程互斥。拿不到锁说明另一个 daily 正在跑 → 直接返回 busy，
    # 不读 turn、不写树、不消费，避免两个进程并发整理同一批对话。
    if not _acquire_daily_lock(db_path, wait_seconds=wait_lock_seconds):
        return {"now": _now_iso(now), "busy": True, "step": "lock",
                "error": "daily 正在另一个进程中运行（跨进程锁被占用），本次跳过"}
    llm.set_deadline(budget_seconds if budget_seconds is not None else DAILY_BUDGET_SECONDS)
    try:
        # 步骤0 时效检查
        step = "expiry"
        summary["expired"] = apply_expiry(now=now, db_path=db_path)

        # 步骤1 筛选（先兜底往日未消费，再当日；结果合并）
        step = "filter"
        stale_days = _unconsumed_days_before(day, db_path)
        summary["backfilled_days"] = stale_days
        # 0.1.2：步骤级断点。同一批未消费 turn 重跑时复用已完成的 filter/extract
        # 结果与已写入的条目；turn 集合变化（有新对话）则断点自动作废。
        batch = _daily_turn_ids(stale_days + [day], db_path)
        ck = _load_daily_checkpoint(day, db_path)
        if ck is not None and ck.get("turn_ids") != batch:
            _clear_daily_checkpoint(db_path)
            ck = None
        resumed_filter = ck is not None and "filtered" in ck
        if ck is None:
            ck = {"day": day, "turn_ids": batch}
        if not resumed_filter:
            filtered = {"kept": [], "discarded": [], "merged": []}
            for d in stale_days + [day]:
                f = filter_buffer(d, db_path=db_path)
                for k in filtered:
                    filtered[k].extend(f[k])
            ck["filtered"] = {
                "kept": [{"id": t["id"], "user_msg": t["user_msg"]}
                         for t in filtered["kept"]],
                "discarded": len(filtered["discarded"]),
                "merged": filtered["merged"],
            }
            _save_daily_checkpoint(ck, db_path)
        kept = ck["filtered"].get("kept", [])
        merged = ck["filtered"].get("merged", [])
        summary["filter"] = {
            "kept": len(kept),
            "discarded": ck["filtered"].get("discarded", 0),
            "merged": len(merged),
            "resumed": resumed_filter,
        }

        # 步骤2 抽取
        step = "extract"
        resumed_extract = "entries" in ck
        if not resumed_extract:
            items = [{"content": t["user_msg"]} for t in kept]
            items += [{"content": m["content"]} for m in merged]
            entries = extract_entries(items, db_path=db_path)
            ck["entries"] = entries
            _save_daily_checkpoint(ck, db_path)
        else:
            entries = ck["entries"]
        summary["entries"] = len(entries)
        summary["resumed"] = {"filter": resumed_filter, "extract": resumed_extract}

        # 步骤3 写树
        step = "write_tree"
        # 0.1.2：逐条写 + 每条写后落断点。write_tree 内部每条各自提交，中途失败
        # 时已写的条目在下次重跑被跳过，不会重复 add/merge。
        # 断点按 (内容, self 标记) 记录：同一段文字若既有客观条目又有自我条目，
        # 两条都要写，不能被同一个内容键吞掉。
        written = set(ck.get("written", []))
        wt = {"created_ids": [], "merged_ids": [], "root_revised": False, "self_ids": []}
        for e in entries:
            key = _entry_key(e)
            if key in written:
                continue
            one = write_tree([e], db_path=db_path)
            wt["created_ids"].extend(one.get("created_ids", []))
            wt["merged_ids"].extend(one.get("merged_ids", []))
            wt["self_ids"].extend(one.get("self_ids", []))
            wt["root_revised"] = wt["root_revised"] or one.get("root_revised", False)
            written.add(key)
            ck["written"] = sorted(written)
            _save_daily_checkpoint(ck, db_path)
        summary["write_tree"] = wt

        # 步骤3.5 种子注入（阶段七）：首次整理无 self/interest 节点时按种子生成
        step = "seed"
        from . import seed as _seed
        _seed.init_seed(db_path=db_path)
        conn = db.connect(db_path)
        try:
            has_self = conn.execute(
                "SELECT 1 FROM nodes WHERE type IN ('self','interest') "
                "AND status='active' LIMIT 1").fetchone()
        finally:
            conn.close()
        injected = False
        if has_self is None:
            sd = _seed.get_seed(db_path=db_path)
            for v in sd.get("values", []):
                memory.add_node("self", f"我相信{v}", protect_level=1,
                                importance=0.7, confidence=0.8, db_path=db_path)
            for it in sd.get("interests", []):
                memory.add_node("interest", f"我对{it}感兴趣", protect_level=1,
                                importance=0.6, confidence=0.7, db_path=db_path)
            injected = True
        summary["seed"] = {"injected": injected}

        # 步骤4 失真重构
        step = "reconstruct"
        summary["reconstruct"] = reconstruct_recalled(now=now, db_path=db_path)
        # 步骤5 冲突+抑制
        step = "conflicts"
        summary["conflicts"] = resolve_conflicts(db_path=db_path, now=now)
        summary["suppress_edges"] = apply_suppress_edges(db_path=db_path)
        # 步骤5.5 冷节点 retention 批量衰减（遗忘机制对未召回节点生效）
        step = "retention"
        summary["retention_refreshed"] = memory.refresh_retention(now=now,
                                                                  db_path=db_path)
        # 步骤5.55 注意力残留清理：删除已过期残留（表只增不减问题）
        step = "residue"
        from . import affect as _affect
        summary["residue_cleared"] = _affect.reset_residue(now=now, db_path=db_path)
        # 步骤5.56 倒排索引全量重建（增量维护的兜底，防漂移）
        step = "index"
        summary["index_rebuilt"] = memory.rebuild_index(db_path=db_path)
        # 步骤5.57 可选向量回填（0.1.4）：内容变更或尚未向量化的 active 节点批量补向量；
        # 只在产生向量的档位（openai/local/宿主 embedding）工作，整次 daily 只加载一次本地模型。
        # 失败不影响整理主流程（向量缺失只是少一路召回信号）。
        step = "reembed"
        try:
            from . import embed as _embed
            summary["reembed"] = _embed.reembed(db_path=db_path)
        except Exception as e:  # noqa: BLE001 —— 向量回填失败不阻断 daily
            summary["reembed"] = {"error": f"{type(e).__name__}: {e}"}
        # 步骤5.6 钩子卫生：休眠降权 + 临时意图判定/升级（阶段二机制接线）
        step = "hooks_hygiene"
        summary["hooks_hygiene"] = _hooks_hygiene(now=now, db_path=db_path)
        # 步骤5.7 好奇心引擎（方案二）：张力 → 探索问题 → 意图队列
        step = "curiosity"
        summary["curiosity"] = run_curiosity(now=now, db_path=db_path)
        # 步骤6 升格
        step = "promote"
        summary["promoted"] = promote_stable(db_path=db_path)
        # 步骤7 修剪
        step = "prune"
        summary["pruned"] = prune(db_path=db_path)
        # 步骤8 随机激活
        step = "dream"
        summary["dream"] = dream(db_path=db_path) if do_dream else []
        # 步骤8.5 超边升级：被反复印证的 hyper 候选 → active（召回可沿超边扩展）
        step = "hyper_promote"
        summary["hyper_promoted"] = promote_hyper_edges(db_path=db_path)
        # 步骤9 目标评估（阶段六：动机引擎，含目标树休眠/挂接）
        step = "goals"
        summary["goals"] = evaluate_goals(now=now, db_path=db_path)
        # 步骤9.5 牵挂扫尾：到期放下 / 话题落地
        step = "care_sweep"
        summary["care_sweep"] = _care_sweep(now=now, db_path=db_path)
        # 步骤10 内省（阶段七：意识流）
        step = "reflection"
        summary["reflection"] = _introspect(now=now, db_path=db_path)
        # 步骤10.5 信念回灌候选（人工审核，过闸才成自我节点）
        step = "belief"
        summary["belief"] = {"proposed": _propose_belief(summary["reflection"],
                                                         db_path)}
        # 步骤11 生长指标（阶段七）
        step = "metrics"
        summary["metrics"] = _record_metrics(now=now, db_path=db_path)
        # 步骤11.5 意图队列保洁：已注入超期 → dropped
        step = "intents"
        from . import system as _sys
        # 0.1.2：接线 intent_keep_days（此前注册了参数却一直写死 7 天）
        keep_days = int(_sys.get_param_int("intent_keep_days", 7, db_path=db_path))
        summary["intents_dropped"] = _sys.drop_stale_intents(days=keep_days,
                                                             db_path=db_path)
        # 步骤11.6 牵挂被无视降权（0.1.2）：连续多轮主动开口后用户没回应、
        # 话题也没被提起的牵挂，逐步降低显著度，避免硬提醒到 3 次 resolved。
        step = "care_ignored"
        summary["care_decayed"] = _sys.decay_ignored_cares(db_path=db_path)

        # 消费标记（全部整理完成后；只标记本次读到的 id）
        step = "consume"
        consumed = 0
        for d in stale_days + [day]:
            consumed += len(memory.consume_buffer(d, db_path=db_path))
        # 0.1.2：整理成功消费后清除步骤级断点（失败时保留，供下次续跑）
        _clear_daily_checkpoint(db_path)
        summary["consumed"] = consumed
        # 步骤11.7 日志/状态表保洁（0.1.4）：触发日志 / 情绪历史 / 已消费旧对话按参数清理
        step = "housekeeping"
        summary["housekeeping"] = housekeeping(now=now, db_path=db_path)
        # 步骤12 每日快照备份（整理完成后状态）
        step = "backup"
        summary["backup"] = _daily_backup(now, db_path)
        # 0.1.2：记录上次整理时间（meta.last_daily），供整理触发器补跑判断与状态概览
        conn = db.connect(db_path)
        try:
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('last_daily', ?)",
                (_now_iso(now),))
            conn.commit()
        finally:
            conn.close()
        return summary
    except Exception as e:  # noqa: BLE001 —— 每日整理任何环节失败都回 JSON 错误
        return {"now": _now_iso(now), "step": step,
                "error": f"daily 在 {step} 步中断: {type(e).__name__}: {e}"}
    finally:
        llm.set_deadline(None)
        _release_daily_lock()
