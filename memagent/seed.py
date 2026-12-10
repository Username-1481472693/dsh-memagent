"""阶段七：种子层（人格底座）。

种子走 params 表（键 seed），复用调节日志与回滚（adjust_param / rollback_param）。
- get_seed：返回深拷贝，调用方修改不污染默认常量。
- init_seed：仅当 params 无 seed 键时写入（seed 合并覆盖默认），并确保根节点。
- update_seed：浅合并 patch、version += 1，经 adjust_param(source='manual') 写入。
"""

from __future__ import annotations

import copy
import json
import sqlite3

from . import db, memory, system
from .db import DEFAULT_DB

DEFAULT_SEED = {
    "version": 1,
    "name": "大肥鱼",
    "values": ["真诚", "好奇", "体贴"],
    "interests": ["音乐", "技术", "生活"],
    "voice": {"tone_default": "平静", "verbosity_default": "中"},
}


def get_seed(db_path=DEFAULT_DB) -> dict:
    """当前种子；无值/解析失败返回默认种子的深拷贝（合并已存字段）。"""
    raw = system.get_param("seed", db_path=db_path)
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        data = None
    if not isinstance(data, dict):
        data = {}
    merged = copy.deepcopy(DEFAULT_SEED)
    if data:
        merged.update(data)
    return merged


def init_seed(seed: dict | None = None, reason: str = "seed init",
              db_path=DEFAULT_DB) -> dict:
    """仅当 params 无 seed 键时写入（seed 合并覆盖默认），并调 set_root；
    已有则原样返回，不覆盖。"""
    try:
        conn = db.connect(db_path)
        try:
            row = conn.execute("SELECT 1 FROM params WHERE key='seed'").fetchone()
        finally:
            conn.close()
    except sqlite3.OperationalError:
        row = None  # 库未初始化 → 视为无键
    if row is not None:
        return get_seed(db_path)
    base = copy.deepcopy(DEFAULT_SEED)
    if seed:
        base.update(seed)
    memory.set_root(db_path=db_path)
    system.adjust_param("seed", json.dumps(base, ensure_ascii=False),
                        reason=reason, source="manual", db_path=db_path)
    return get_seed(db_path)


def update_seed(patch: dict, reason: str = "seed update", source: str = "manual",
                db_path=DEFAULT_DB) -> dict:
    """浅合并 patch、version += 1，经 adjust_param 写入（留痕可回滚）。"""
    if not isinstance(patch, dict):
        raise ValueError("seed patch 必须是 dict")
    current = get_seed(db_path)
    if patch:
        current.update(patch)
    try:
        version = int(current.get("version", 1))
    except (TypeError, ValueError):
        version = 1
    current["version"] = version + 1
    system.adjust_param("seed", json.dumps(current, ensure_ascii=False),
                        reason=reason, source=source, db_path=db_path)
    return current
