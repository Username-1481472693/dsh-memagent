"""成长型记忆 Agent CLI（DSH 外部调用 / 用户手动执行）。输出统一 JSON。

用法（在仓库根目录运行）：
    python -m memagent [--db PATH] <command> [args]

基础：
    init | recall <query> [--limit N] | write --session S --user U [--assistant A] [--round N]
        [--fictional] | consume [--day D]
查看：
    hooks [--type T] [--status S] [--enabled 0|1] | hook show <id>
    nodes [--type T] [--status S] [--protect N] | node show <id> [--versions]
    affect [--limit N] | logs [--hook ID] [--outcome O] [--limit N]
    conflicts [--limit N] | dreams [--limit N]
操作：
    hook create --type T --pattern P [--hint H] [--target ID] [--radius R] [--cooldown M]
                [--weight W] [--implicit] [--enabled 0|1]
    hook enable|disable <id> | hook trigger <id> [--query Q]
    hook weight <id> <v> | hook expires <id> <days|ISO>
    hook approve <id> | hook reject <id> | hook feedback <id> --adopted|--ignored
    forget <node_id> [--subtree] | unforget <node_id> [--subtree]
参数：
    params show | params set <key> <value> [--reason R] [--source manual|ai]
    params history [<key>] [--limit N] | params rollback <key>
高层入口：
    turn --query "用户当前说的话" [--context-occupancy F] [--parallel-tasks N]
         [--valence-delta F] [--arousal-delta F] [--limit N]
    daily [--no-dream]
回放 / 导入导出：
    replay node <id> [--subtree] | export [--out F] [--hooks --tree --params]
    | import <F> [--mode merge|replace]
语义检索（0.1.4）：
    embed status | embed test | reembed [--limit N]
动机引擎：
    pulse | outbox fetch | goal list [--status S] | goal tree
内省 / 生长：
    reflection show [--limit N] | growth show [--days N]
确定性事实 / 意图 / 牵挂 / 信念（对标补强）：
    fact list | fact set <key> <value> [--confidence F] | fact unset <key>
    | fact rollback <key> | fact history [<key>]
    intent list [--status S]
    care list [--status S] | care add --topic T [--expires ISO|--days N]
        [--salience F] [--goal ID] | care resolve <id>
    belief list [--status S] | belief approve <id> | belief reject <id>
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta

from . import consolidate, db, hooks, memory, system

# DSH 用 encoding='utf-8' 解析子进程输出：强制 stdout/stderr 走 UTF-8，
# 保证中文错误信息也不会在管道传输中乱码。
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdin, "reconfigure"):
    try:
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    except (ValueError, OSError):
        pass


def _dump(obj) -> str:
    return json.dumps(obj, ensure_ascii=True)


def _out(obj) -> None:
    print(_dump(obj))


def _hook_by_id(db_path, hook_id):
    for h in hooks.list_hooks(db_path=db_path):
        if h["id"] == hook_id:
            return h
    return None


def _goal_tree(db_path) -> list[dict]:
    """目标树（方案二）：按 parent_id 组装的嵌套树视图。"""
    goals = [dict(g) for g in system.list_goals(db_path=db_path)]
    by_id = {g["id"]: g for g in goals}
    for g in goals:
        g["children"] = []
    roots = []
    for g in goals:
        p = g.get("parent_id")
        if p and p in by_id:
            by_id[p]["children"].append(g)
        else:
            roots.append(g)

    def slim(g):
        return {"id": g["id"], "content": g["content"],
                "drive_level": g["drive_level"], "status": g["status"],
                "children": [slim(c) for c in g["children"]]}

    return [slim(g) for g in roots]


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="memagent", description="成长型记忆 Agent CLI")
    p.add_argument("--db", default=None, help="SQLite 路径（默认 memagent/mem.db）")
    # --db 作为全局参数：子命令前后均可写。子解析器用 SUPPRESS 默认值，
    # 避免覆盖顶层已解析的值。
    _db_parent = argparse.ArgumentParser(add_help=False)
    _db_parent.add_argument("--db", default=argparse.SUPPRESS,
                            help=argparse.SUPPRESS)
    sub = p.add_subparsers(dest="cmd", required=True)

    def sp(name, **kw):
        return sub.add_parser(name, parents=[_db_parent], **kw)

    def nsp(factory, name, **kw):
        return factory.add_parser(name, parents=[_db_parent], **kw)

    sp("init")

    r = sp("recall")
    r.add_argument("query")
    r.add_argument("--limit", type=int, default=None)

    w = sp("write")
    w.add_argument("--session", required=True)
    w.add_argument("--user", "--query", required=True)
    w.add_argument("--assistant")
    w.add_argument("--round", type=int, dest="round_id")
    w.add_argument("--fictional", action="store_true", dest="is_fictional",
                   help="角色扮演/虚构回合：不进每日整理")

    c = sp("consume")
    c.add_argument("--day")

    # ---- 高层入口 ----
    tn = sp("turn")
    tn.add_argument("--query", required=True)
    tn.add_argument("--context-occupancy", type=float, default=None)
    tn.add_argument("--parallel-tasks", type=int, default=None)
    tn.add_argument("--valence-delta", type=float, default=None)
    tn.add_argument("--arousal-delta", type=float, default=None)
    tn.add_argument("--limit", type=int, default=None)

    # ---- 只读状态（插件页状态概览 / 整理触发器）----
    sp("status")
    # 0.1.4：常驻 worker（插件 runner.js 用；stdin/stdout JSON lines，见 _serve）
    sp("serve")

    dly = sp("daily")
    dly.add_argument("--no-dream", action="store_true", dest="no_dream")
    # 0.1.2：整个 daily 的墙钟预算（秒），默认 560（插件子进程超时 600s）
    dly.add_argument("--budget-seconds", type=float, default=None, dest="budget_seconds")

    # ---- 动机引擎（阶段六）----
    sp("pulse")
    nt = sp("notice")
    nt_sub = nt.add_subparsers(dest="notice_cmd", required=True)
    nsp(nt_sub, "clear")
    nt_set = nsp(nt_sub, "set")
    nt_set.add_argument("--reason", default="")
    nt_set.add_argument("--at", default="")

    ob = sp("outbox")
    ob_sub = ob.add_subparsers(dest="outbox_cmd", required=True)
    nsp(ob_sub, "fetch")
    ob_retry = nsp(ob_sub, "retry")
    ob_retry.add_argument("id", type=int)

    gl = sp("goal")
    gl_sub = gl.add_subparsers(dest="goal_cmd", required=True)
    gl_list = nsp(gl_sub, "list")
    gl_list.add_argument("--status", default=None)
    nsp(gl_sub, "tree")

    rf = sp("reflection")
    rf_sub = rf.add_subparsers(dest="reflection_cmd", required=True)
    rf_show = nsp(rf_sub, "show")
    rf_show.add_argument("--limit", type=int, default=10)

    gw = sp("growth")
    gw_sub = gw.add_subparsers(dest="growth_cmd", required=True)
    gw_show = nsp(gw_sub, "show")
    gw_show.add_argument("--days", type=int, default=7)

    # ---- 查看 ----
    h = sp("hooks")
    h.add_argument("--type")
    h.add_argument("--status")
    h.add_argument("--enabled", type=int, choices=(0, 1))

    hs = sp("hook")
    hs_sub = hs.add_subparsers(dest="hook_cmd", required=True)
    hs_show = nsp(hs_sub, "show")
    hs_show.add_argument("id", type=int)
    hc = nsp(hs_sub, "create")
    hc.add_argument("--type", dest="hook_type", required=True)
    hc.add_argument("--pattern", required=True)
    hc.add_argument("--hint")
    hc.add_argument("--target", type=int, dest="target_id")
    hc.add_argument("--radius", type=float, dest="recall_radius")
    hc.add_argument("--cooldown", type=int, dest="cooldown_minutes")
    hc.add_argument("--weight", type=float)
    hc.add_argument("--implicit", action="store_true", dest="is_implicit")
    hc.add_argument("--enabled", type=int, choices=(0, 1), default=1)
    he = nsp(hs_sub, "enable")
    he.add_argument("id", type=int)
    hd = nsp(hs_sub, "disable")
    hd.add_argument("id", type=int)
    ht = nsp(hs_sub, "trigger")
    ht.add_argument("id", type=int)
    ht.add_argument("--query", default="")
    hw = nsp(hs_sub, "weight")
    hw.add_argument("id", type=int)
    hw.add_argument("value", type=float)
    hx = nsp(hs_sub, "expires")
    hx.add_argument("id", type=int)
    hx.add_argument("value")
    ha = nsp(hs_sub, "approve")
    ha.add_argument("id", type=int)
    hr = nsp(hs_sub, "reject")
    hr.add_argument("id", type=int)
    hf = nsp(hs_sub, "feedback")
    hf.add_argument("id", type=int)
    hf.add_argument("--adopted", action="store_true", dest="adopted")
    hf.add_argument("--ignored", action="store_true", dest="ignored")

    n = sp("nodes")
    n.add_argument("--type")
    n.add_argument("--status")
    n.add_argument("--protect", type=int)

    ns = sp("node")
    ns_sub = ns.add_subparsers(dest="node_cmd", required=True)
    ns_show = nsp(ns_sub, "show")
    ns_show.add_argument("id", type=int)
    ns_show.add_argument("--versions", action="store_true")

    af = sp("affect")
    af.add_argument("--limit", type=int, default=50)

    lg = sp("logs")
    lg.add_argument("--hook", type=int)
    lg.add_argument("--outcome")
    lg.add_argument("--limit", type=int, default=50)

    cf = sp("conflicts")
    cf.add_argument("--limit", type=int, default=50)

    dr = sp("dreams")
    dr.add_argument("--limit", type=int, default=50)

    fg = sp("forget")
    fg.add_argument("node_id", type=int)
    fg.add_argument("--subtree", action="store_true")
    uf = sp("unforget")
    uf.add_argument("node_id", type=int)
    uf.add_argument("--subtree", action="store_true")

    ps = sp("params")
    ps_sub = ps.add_subparsers(dest="param_cmd", required=True)
    nsp(ps_sub, "show")
    ps_set = nsp(ps_sub, "set")
    ps_set.add_argument("key")
    ps_set.add_argument("value")
    ps_set.add_argument("--reason", default="")
    ps_set.add_argument("--source", choices=("manual", "ai"), default="manual")
    ps_hist = nsp(ps_sub, "history")
    ps_hist.add_argument("key", nargs="?")
    ps_hist.add_argument("--limit", type=int, default=50)
    ps_rb = nsp(ps_sub, "rollback")
    ps_rb.add_argument("key")

    rp = sp("replay")
    rp_sub = rp.add_subparsers(dest="replay_cmd", required=True)
    rp_node = nsp(rp_sub, "node")
    rp_node.add_argument("node_id", type=int)
    rp_node.add_argument("--subtree", action="store_true")

    ex = sp("export")
    ex.add_argument("--out")
    ex.add_argument("--hooks", action="store_true")
    ex.add_argument("--tree", action="store_true")
    ex.add_argument("--params", action="store_true")
    ex.add_argument("--history", action="store_true",
                    help="连同原始 turns / affect_state 一起导出（默认导出）")

    im = sp("import")
    im.add_argument("path")
    im.add_argument("--mode", choices=("merge", "replace"), default="merge")
    im.add_argument("--yes", action="store_true",
                    help="replace 必须显式确认（非交互环境缺此参数会拒绝）")
    im.add_argument("--dry-run", action="store_true", dest="dry_run",
                    help="只读快照并回报将导入/将清空的表，不做任何写操作")

    # ---- 0.1.4：语义检索（档位由环境变量 MEMAGENT_EMBED_* 决定，见 embed.py）----
    em = sp("embed")
    em_sub = em.add_subparsers(dest="embed_cmd", required=True)
    nsp(em_sub, "status")
    nsp(em_sub, "test")
    em_inst = nsp(em_sub, "install")
    em_inst.add_argument("--dep", default="fastembed")

    re_ = sp("reembed")
    re_.add_argument("--limit", type=int, default=None)

    # ---- 对标补强：确定性事实 / 意图队列 / 牵挂账本 / 信念回灌 ----
    fa = sp("fact")
    fa_sub = fa.add_subparsers(dest="fact_cmd", required=True)
    nsp(fa_sub, "list")
    fs = nsp(fa_sub, "set")
    fs.add_argument("key")
    fs.add_argument("value")
    fs.add_argument("--confidence", type=float, default=1.0)
    fu = nsp(fa_sub, "unset")
    fu.add_argument("key")
    fr = nsp(fa_sub, "rollback")
    fr.add_argument("key")
    fh = nsp(fa_sub, "history")
    fh.add_argument("key", nargs="?")
    fh.add_argument("--limit", type=int, default=50)

    # 0.1.2：召回反馈闭环（采纳 / 忽略 / 纠正）
    fb = sp("feedback")
    fb.add_argument("node_id", type=int)
    fb.add_argument("verdict", choices=("adopted", "ignored", "corrected"))
    fb.add_argument("--detail", default="")

    it = sp("intent")
    it_sub = it.add_subparsers(dest="intent_cmd", required=True)
    it_list = nsp(it_sub, "list")
    it_list.add_argument("--status", default=None)

    ca = sp("care")
    ca_sub = ca.add_subparsers(dest="care_cmd", required=True)
    ca_list = nsp(ca_sub, "list")
    ca_list.add_argument("--status", default=None)
    ca_add = nsp(ca_sub, "add")
    ca_add.add_argument("--topic", required=True)
    ca_add.add_argument("--kind", default="general")
    ca_add.add_argument("--salience", type=float, default=0.5)
    ca_add.add_argument("--expires")
    ca_add.add_argument("--days", type=int)
    ca_add.add_argument("--goal", type=int, dest="goal_id")
    ca_rs = nsp(ca_sub, "resolve")
    ca_rs.add_argument("id", type=int)
    ca_ck = nsp(ca_sub, "check")
    ca_ck.add_argument("--text", required=True)
    ca_ck.add_argument("--id", type=int, dest="care_id", default=None)

    be = sp("belief")
    be_sub = be.add_subparsers(dest="belief_cmd", required=True)
    be_list = nsp(be_sub, "list")
    be_list.add_argument("--status", default="pending")
    be_ap = nsp(be_sub, "approve")
    be_ap.add_argument("id", type=int)
    be_rj = nsp(be_sub, "reject")
    be_rj.add_argument("id", type=int)

    args = p.parse_args(argv)
    dbp = args.db or db.DEFAULT_DB
    try:
        return _dispatch(args, dbp)
    except ValueError as e:
        # 业务错误（非法类型/不存在/参数校验失败等）→ JSON 错误 + 非零退出
        _out({"error": str(e)})
        return 1
    except (sqlite3.Error, OSError) as e:
        _out({"error": f"{type(e).__name__}: {e}"})
        return 1


def _dispatch(args, dbp) -> int:
    if args.cmd == "init":
        db.init_db(dbp)
        _out({"ok": True})
    elif args.cmd == "status":
        _out(system.status_report(db_path=dbp))
    elif args.cmd == "recall":
        _out(memory.recall(args.query, limit=args.limit, db_path=dbp))
    elif args.cmd == "write":
        tid = memory.write_turn(args.session, args.user, args.assistant,
                                args.round_id, is_fictional=args.is_fictional,
                                db_path=dbp)
        _out({"turn_id": tid})
    elif args.cmd == "consume":
        _out(memory.consume_buffer(args.day, db_path=dbp))
    elif args.cmd == "hooks":
        _out(hooks.list_hooks(
            hook_type=args.type, status=args.status,
            enabled=bool(args.enabled) if args.enabled is not None else None,
            db_path=dbp))
    elif args.cmd == "hook":
        if args.hook_cmd == "show":
            hit = _hook_by_id(dbp, args.id)
            if hit is None:
                _out({"error": f"hook #{args.id} not found"})
                return 1
            _out(hit)
        elif args.hook_cmd == "create":
            try:
                hid = hooks.create_hook(
                    args.hook_type, args.pattern, hint=args.hint,
                    target_id=args.target_id, recall_radius=args.recall_radius,
                    cooldown_minutes=args.cooldown_minutes, weight=args.weight,
                    is_implicit=args.is_implicit, enabled=bool(args.enabled),
                    db_path=dbp)
                _out({"hook_id": hid})
            except hooks.DailyCapExceeded as e:
                _out({"error": str(e), "pending_hook_id": e.pending_hook_id})
        elif args.hook_cmd == "enable":
            _out(hooks.set_enabled(args.id, True, db_path=dbp))
        elif args.hook_cmd == "disable":
            _out(hooks.set_enabled(args.id, False, db_path=dbp))
        elif args.hook_cmd == "trigger":
            _out(system.trigger_hook(args.id, args.query, db_path=dbp))
        elif args.hook_cmd == "weight":
            _out(system.set_hook_weight(args.id, args.value, db_path=dbp))
        elif args.hook_cmd == "expires":
            v = args.value.strip()
            if v.isdigit():
                v = (datetime.now() + timedelta(days=int(v))).isoformat(timespec="seconds")
            _out(system.set_hook_expires(args.id, v, db_path=dbp))
        elif args.hook_cmd == "approve":
            _out(system.approve_hook(args.id, db_path=dbp))
        elif args.hook_cmd == "reject":
            _out(system.reject_hook(args.id, db_path=dbp))
        elif args.hook_cmd == "feedback":
            if args.adopted == args.ignored:
                raise ValueError("feedback 需要 --adopted / --ignored 二选一")
            _out(hooks.record_feedback(args.id, adopted=args.adopted, db_path=dbp))
    elif args.cmd == "nodes":
        rows = memory.list_nodes(node_type=args.type, db_path=dbp)
        if args.status:
            rows = [x for x in rows if x["status"] == args.status]
        if args.protect is not None:
            rows = [x for x in rows if x["protect_level"] == args.protect]
        _out(rows)
    elif args.cmd == "node":
        if args.node_cmd == "show":
            node = memory.get_node(args.id, db_path=dbp)
            if node is None:
                _out({"error": f"node #{args.id} not found"})
                return 1
            elif args.versions:
                _out({"node": node,
                      "versions": consolidate.get_versions(args.id, db_path=dbp)})
            else:
                _out(node)
    elif args.cmd == "affect":
        _out(system.affect_history(limit=args.limit, db_path=dbp))
    elif args.cmd == "logs":
        _out(system.list_trigger_logs(hook_id=args.hook, outcome=args.outcome,
                                      limit=args.limit, db_path=dbp))
    elif args.cmd == "conflicts":
        _out(system.list_conflicts(limit=args.limit, db_path=dbp))
    elif args.cmd == "dreams":
        _out(system.list_dream_candidates(limit=args.limit, db_path=dbp))
    elif args.cmd == "forget":
        _out(memory.forget(args.node_id, subtree=args.subtree, db_path=dbp))
    elif args.cmd == "unforget":
        _out(memory.unforget(args.node_id, subtree=args.subtree, db_path=dbp))
    elif args.cmd == "params":
        if args.param_cmd == "show":
            _out(system.list_params(db_path=dbp))
        elif args.param_cmd == "set":
            _out(system.adjust_param(args.key, args.value, reason=args.reason,
                                     source=args.source, db_path=dbp))
        elif args.param_cmd == "history":
            _out(system.param_history(key=args.key, limit=args.limit, db_path=dbp))
        elif args.param_cmd == "rollback":
            _out(system.rollback_param(args.key, db_path=dbp))
    elif args.cmd == "turn":
        db.init_db(dbp)  # 幂等：入口命令自动保证库结构
        res = memory.recall_with_affect(
            args.query, limit=args.limit,
            context_occupancy=args.context_occupancy,
            parallel_tasks=args.parallel_tasks,
            valence_delta=args.valence_delta,
            arousal_delta=args.arousal_delta,
            db_path=dbp)
        # 注入字符预算（对标 fish 的 token 预算，本地化：无 tiktoken 依赖）
        budget = int(system.get_param_int("inject_char_budget", 800, db_path=dbp))
        # 0.1.2：确定性事实也受同一份字符预算约束（最多 20 条、每条最多 120 字），
        # 此前全量返回、无上限，facts 攒多了每轮上下文线性膨胀、预算形同虚设。
        # 事实优先级最高，按顺序先分配：最多 20 条、每条最多 120 字、总计不超过
        # 总预算的 60%（给记忆保底留 40%）；单条超长截断并标记 truncated。
        FACT_MAX_ITEMS = 20
        FACT_MAX_CHARS = 120
        fact_budget = int(budget * 0.6)
        facts_in = res.get("identity_facts", []) or []
        facts_out, fact_used, facts_truncated = [], 0, False
        for f in facts_in:
            if len(facts_out) >= FACT_MAX_ITEMS:
                facts_truncated = True
                break
            key = str(f.get("fact_key", ""))[:40]
            val = str(f.get("value", ""))
            if len(val) > FACT_MAX_CHARS:
                val = val[:FACT_MAX_CHARS] + "…"
                facts_truncated = True
            text = f"{key}：{val}"
            if facts_out and fact_used + len(text) > fact_budget:
                facts_truncated = True
                break
            facts_out.append({**f, "fact_key": key, "value": val})
            fact_used += len(text)
        # 记忆预算 = 总预算 − 事实实际占用（事实已封顶 60%，记忆至少保留 40%）
        mem_budget = max(budget - fact_used, budget - fact_budget)
        used, trimmed = 0, []
        for m in res["memory"]:
            n = len(str(m.get("content", "")))
            if trimmed and used + n > mem_budget:
                break
            trimmed.append(m)
            used += n
        _out({
            "memories": trimmed,
            "inject_truncated": len(trimmed) < len(res["memory"]),
            "inject_chars": used,
            "injections": res["injections"],
            "output_params": res["output"],
            "state": res["state"],
            "attention": res["attention"],
            "low_confidence": res["low_confidence"],
            "suppressions": res["suppressions"],
            "triggers": res["triggers"],
            "tagged": res["tagged"],
            "seed_bias": res.get("seed_bias", {"name": None, "values": [], "voice": {}}),
            "active_goals": res.get("active_goals", []),
            "latest_reflection": res.get("latest_reflection"),
            "pending_intents": res.get("pending_intents", []),
            "identity_facts": facts_out,
            "facts_truncated": facts_truncated,
            "facts_chars": fact_used,
            "pending_notice": res.get("pending_notice"),
        })
        # 0.1.2：不再在这里清 pending_notice——由插件在渲染并构造好注入消息后
        # 调 `notice clear` 消费；若插件中途抛错，提示会留到下一轮。
    elif args.cmd == "daily":
        db.init_db(dbp)  # 幂等
        _out(consolidate.run_daily(do_dream=not args.no_dream, db_path=dbp,
                                   budget_seconds=getattr(args, "budget_seconds", None)))
    elif args.cmd == "pulse":
        db.init_db(dbp)
        _out(system.pulse(db_path=dbp))
    elif args.cmd == "notice":
        # 0.1.2：轻提示落库控制（clear / set --reason R --at T）
        if args.notice_cmd == "clear":
            system.set_pending_notice(None, db_path=dbp)
            _out({"cleared": True})
        else:
            system.set_pending_notice({"reason": args.reason or "", "at": args.at or ""},
                                      db_path=dbp)
            _out({"pending_notice": {"reason": args.reason or "", "at": args.at or ""}})
    elif args.cmd == "outbox":
        db.init_db(dbp)
        if args.outbox_cmd == "fetch":
            _out(system.fetch_outbox(db_path=dbp))
        elif args.outbox_cmd == "retry":
            _out(system.retry_outbox(args.id, db_path=dbp))
    elif args.cmd == "goal":
        db.init_db(dbp)
        if args.goal_cmd == "list":
            _out(system.list_goals(status=args.status, db_path=dbp))
        elif args.goal_cmd == "tree":
            _out(_goal_tree(dbp))
    elif args.cmd == "reflection":
        db.init_db(dbp)
        if args.reflection_cmd == "show":
            _out(system.list_reflections(limit=args.limit, db_path=dbp))
    elif args.cmd == "growth":
        db.init_db(dbp)
        if args.growth_cmd == "show":
            _out(system.growth_report(days=args.days, db_path=dbp))
    elif args.cmd == "replay":
        if args.replay_cmd == "node":
            _out(system.timeline(args.node_id, subtree=args.subtree, db_path=dbp))
    elif args.cmd == "export":
        scope = []
        if args.hooks:
            scope.append("hooks")
        if args.tree:
            scope.append("tree")
        if args.params:
            scope.append("params")
        if args.history:
            scope.append("history")
        scope = scope or ["hooks", "tree", "params", "life", "history"]
        snap = system.export_snapshot(scope=scope, out=args.out, db_path=dbp)
        if args.out:
            _out({"out": args.out,
                  "summary": {k: len(v) for k, v in snap.items()
                              if k in ("hooks", "nodes", "edges", "params")}})
        else:
            _out(snap)
    elif args.cmd == "import":
        _out(system.import_snapshot(args.path, mode=args.mode, db_path=dbp,
                                    yes=bool(args.yes), dry_run=bool(args.dry_run)))
    elif args.cmd == "embed":
        db.init_db(dbp)  # 幂等
        from . import embed as _embed
        if args.embed_cmd == "status":
            _out(_embed.status(db_path=dbp))
        elif args.embed_cmd == "test":
            _out(_embed.test(db_path=dbp))
        else:
            _out(_embed.install_local(dep=args.dep))
    elif args.cmd == "reembed":
        db.init_db(dbp)  # 幂等
        from . import embed as _embed
        _out(_embed.reembed(db_path=dbp, limit=args.limit))
    elif args.cmd == "serve":
        return _serve(dbp)
    elif args.cmd == "fact":
        if args.fact_cmd == "list":
            _out(system.list_facts(db_path=dbp))
        elif args.fact_cmd == "set":
            _out(system.set_fact(args.key, args.value, confidence=args.confidence,
                                 db_path=dbp))
        elif args.fact_cmd == "unset":
            _out(system.unset_fact(args.key, db_path=dbp))
        elif args.fact_cmd == "rollback":
            _out(system.rollback_fact(args.key, db_path=dbp))
        elif args.fact_cmd == "history":
            _out(system.fact_history(key=args.key, limit=args.limit, db_path=dbp))
    elif args.cmd == "feedback":
        _out(memory.record_recall_feedback(args.node_id, args.verdict,
                                           detail=args.detail or "", db_path=dbp))
    elif args.cmd == "intent":
        if args.intent_cmd == "list":
            _out(system.list_intents(status=args.status, db_path=dbp))
    elif args.cmd == "care":
        if args.care_cmd == "list":
            _out(system.list_care(status=args.status, db_path=dbp))
        elif args.care_cmd == "add":
            expires = args.expires
            if expires is None and args.days:
                expires = (datetime.now()
                           + timedelta(days=args.days)).isoformat(timespec="seconds")
            _out(system.add_care(args.topic, kind=args.kind, salience=args.salience,
                                 expires_at=expires, goal_id=args.goal_id,
                                 db_path=dbp))
        elif args.care_cmd == "resolve":
            _out(system.resolve_care(args.id, db_path=dbp))
        elif args.care_cmd == "check":
            _out(system.check_care_response(args.text, care_id=args.care_id,
                                            db_path=dbp))
    elif args.cmd == "belief":
        if args.belief_cmd == "list":
            _out(system.list_beliefs(status=args.status, db_path=dbp))
        elif args.belief_cmd == "approve":
            _out(system.approve_belief(args.id, db_path=dbp))
        elif args.belief_cmd == "reject":
            _out(system.reject_belief(args.id, db_path=dbp))
    else:
        _out({"error": f"unknown command: {args.cmd}"})
        return 1
    return 0


def _serve(dbp: str) -> int:
    """常驻 worker（0.1.4）：stdin 每行一个 JSON 请求，stdout 每行一个 JSON 响应。

    请求：{"id": 1, "cmd": "status", "args": [...], "env": {"MEMAGENT_...": "..."}}
    响应：{"id": 1, "ok": true, "data": ...} / {"id": 1, "ok": false, "error": "..."}
    复用 main(["--db", dbp, cmd, *args])：用 redirect_stdout 捕获 _out 的 JSON 输出，
    不改任何命令实现；单条请求失败不影响后续请求；stdin EOF 即退出。
    MEMAGENT_* 环境变量以「本次请求」为准（每请求先清再写入）——会话级模型路由
    （X-Dafeiyu-* 头）每次请求都跟着当前会话走，不会串。
    """
    import contextlib
    import io
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            if not isinstance(req, dict):
                raise ValueError("not an object")
        except ValueError:
            print(json.dumps({"id": None, "ok": False, "error": "bad request json"}),
                  flush=True)
            continue
        rid = req.get("id")
        cmd = str(req.get("cmd") or "")
        raw_args = req.get("args")
        args = [str(a) for a in raw_args] if isinstance(raw_args, list) else []
        env = req.get("env") if isinstance(req.get("env"), dict) else {}
        for k in [k for k in list(os.environ) if k.startswith("MEMAGENT_")]:
            os.environ.pop(k, None)
        for k, v in env.items():
            if isinstance(k, str) and isinstance(v, str):
                os.environ[k] = v
        buf = io.StringIO()
        code = 1
        try:
            with contextlib.redirect_stdout(buf):
                code = main(["--db", dbp, cmd, *args])
        except SystemExit as e:  # 保险：main 正常情况下不 sys.exit
            code = int(e.code or 0)
        except Exception as e:  # noqa: BLE001 —— 单条请求失败不能拖垮 worker
            code = 1
            buf.write(json.dumps({"error": f"{type(e).__name__}: {e}"}, ensure_ascii=False))
        text = buf.getvalue().strip()
        data = None
        if text:
            try:
                data = json.loads(text)
            except ValueError:
                for ln in reversed(text.splitlines()):
                    try:
                        data = json.loads(ln)
                        break
                    except ValueError:
                        continue
        ok = code == 0 and data is not None
        err = ""
        if not ok:
            err = str(data["error"]) if isinstance(data, dict) and data.get("error") \
                else f"worker command failed (exit {code})"
        print(json.dumps({"id": rid, "ok": ok, "data": data, "error": err},
                         ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
