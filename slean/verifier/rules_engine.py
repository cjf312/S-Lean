"""Deterministic defect rules (9 hard rules + informational early-return disclosure).

R1 dead control / broken binding / empty handler
R2 write-only state (setting written but never read by any transition)
R3 multi-channel clone diff (normalized_subtree_hash majority vote)
R4 AB-BA deadlock cycles (cycle search on the global lock-acquisition graph)
R5 shared-state data races and interaction-order conflicts (state_checker)
R6 unhandled external faults (stubs) and silently swallowed errors
R7 resource leaks (open/alloc without close/free on some path)
R8 numeric / resource budgets (budget_checker)
R9 thread congestion (shared state / lock contention across concurrent tasks)
INFO silent early returns (must be disclosed in the NL catalogue, do not downgrade status)
"""
from __future__ import annotations

import re
from collections import Counter, OrderedDict

from slean.common import span
from slean.verifier.budget_checker import check_budgets
from slean.verifier.common import EXT_CATEGORY_ZH, RESOURCE_ZH, FactIndex, pid_key
from slean.verifier.state_checker import (find_interaction_conflicts, find_races,
                                          find_thread_congestion)


class BugSink:
    def __init__(self):
        self.bugs: list[dict] = []

    def add(self, rule: str, category: str, severity: str, title: str, nl: str, port_ids, tr_ids, spans,
            state_ids=(), lock_ids=(), counterexample=None, evidence=None, blind_spot_ids=()) -> dict:
        b = OrderedDict(
            bug_id=f"BUG-{len(self.bugs) + 1:04d}", rule=rule, category=category, severity=severity, title=title,
            nl_hint_zh=nl, port_ids=sorted(set(port_ids), key=pid_key), tr_ids=sorted(set(tr_ids)),
            state_ids=sorted(set(state_ids)), lock_ids=sorted(set(lock_ids)), blind_spot_ids=sorted(set(blind_spot_ids)),
            source_spans=list(spans), counterexample=counterexample or [], evidence=evidence or {},
        )
        # Human-readable "where": every distinct location (file / line / function) so that each
        # finding says exactly which place is failing instead of the same generic sentence
        # for every occurrence.
        fn = ""
        if isinstance(evidence, dict):
            fn = str(evidence.get("function") or "")
        if not fn:
            for key in ("handler", "entry"):
                if isinstance(evidence, dict) and evidence.get(key):
                    fn = str(evidence[key]).rsplit(".", 1)[-1]
                    break
        where = []
        for sp in list(spans):
            loc = {"file": sp.get("file", ""), "line": int(sp.get("start_line") or 0)}
            if fn:
                loc["function"] = fn
            if loc not in where:
                where.append(loc)
        b["where"] = where
        b["location"] = (f"{where[0]['file']}:{where[0]['line']}"
                         + (f"（{where[0]['function']}）" if where and where[0].get("function") else "")) if where else ""
        self.bugs.append(b)
        return b


def run_rules(facts: dict, constraints_file=None) -> list[dict]:
    ix = FactIndex(facts)
    sink = BugSink()
    trs = facts["transitions"]

    # ---------------- R1 dead / unresolved / noop
    for p in facts["ports"]:
        name = p["visual_anchor"].get("object_name") or p.get("entry_symbol")
        if p["status"] == "dead_port":
            sink.add("R1", "dead_port", "HIGH", f"Dead control '{name}' ({p['port_id']}) is not bound to any handler",
                     f"{ix.ref(p['port_id'])} 在界面上存在，但没有绑定任何处理逻辑，点击或操作后没有任何反应（未绑定）。",
                     [p["port_id"]], [], [p["source_span"]], evidence={"object_name": name, "widget_class": p["visual_anchor"].get("widget_class")})
        elif p["status"] == "unresolved_slot":
            sink.add("R1", "unresolved_slot", "HIGH", f"Control '{name}' ({p['port_id']}) is bound to missing handler '{p.get('entry_symbol')}'",
                     f"{ix.ref(p['port_id'])} 绑定的处理逻辑在程序中不存在（断链），操作后不会生效，部分环境下还会直接报错。",
                     [p["port_id"]], [], [p.get("binding_span") or p["source_span"]], evidence={"missing_handler": p.get("entry_symbol")})
    for t in trs:
        if t.get("entry_is_noop"):
            sink.add("R1", "noop_body", "HIGH", f"Handler '{t['entry_symbol']}' of {t['trigger_port']} has an empty body",
                     f"{ix.ref(t['trigger_port'])} 已绑定处理逻辑，但该处理逻辑是空实现，操作后什么也不做。",
                     [t["trigger_port"]], [t["tr_id"]], [t["source_span"]], evidence={"handler": t["entry_symbol"]})

    # ---------------- R2 write-only states
    readers, writers = {}, {}
    for t in trs:
        for a in t["state_access"]:
            (readers if a["mode"] == "read" else writers).setdefault(a["state_id"], set()).add(t["tr_id"])
    for sid, wtrs in writers.items():
        if sid in readers:
            continue
        st = ix.states[sid]
        if st.get("read_elsewhere"):
            continue  # a read exists outside the resolved call chains -> not provably write-only
        non_cli = [x for x in wtrs if ix.ports[ix.tr_port[x]]["screen_category"] != "CLI"]
        use = non_cli or list(wtrs)
        sites = [span(a["file"], a["line"]) for t in trs if t["tr_id"] in use for a in t["state_access"] if a["state_id"] == sid][:6]
        init_only = all(a["init_phase"] for t in trs for a in t["state_access"] if a["state_id"] == sid and a["mode"] == "write")
        if init_only:
            # only assigned while constructing an object: an unused field, not a setting that silently fails
            sink.add("R2", "write_only_state", "LOW", f"Field '{st['name']}' is only assigned during initialisation and never read",
                     "该功能内部有一项数据只在初始化时被赋值、之后从未被读取（多余的失效数据），目前不影响功能结果。",
                     ix.ports_of(use), use, [st["source_span"]] + sites, state_ids=[sid],
                     evidence={"state": st["name"], "writers": sorted(wtrs), "init_only": True})
            continue
        sink.add("R2", "write_only_state", "HIGH", f"State '{st['name']}' is written but never read by any transition",
                 "该操作写入的设置/数据从未被程序中任何功能读取，修改后不会产生任何实际效果（失效配置，从未被读取）。",
                 ix.ports_of(use), use, [st["source_span"]] + sites, state_ids=[sid], evidence={"state": st["name"], "writers": sorted(wtrs)})

    # ---------------- R3 clone diff
    groups: dict[str, list[dict]] = {}
    for t in trs:
        p = ix.ports[t["trigger_port"]]
        if p.get("clone_group"):
            groups.setdefault(p["clone_group"], []).append(t)
    for g, members in groups.items():
        if len(members) < 2:
            continue
        cnt = Counter(t["normalized_subtree_hash"] for t in members)
        top, n = cnt.most_common(1)[0]
        majority = [t for t in members if t["normalized_subtree_hash"] == top]
        if n * 2 <= len(members):
            if len(cnt) == 1:
                continue
            odd = members  # no majority: report every inconsistent member (medium)
            sev = "MEDIUM"
        else:
            odd = [t for t in members if t["normalized_subtree_hash"] != top]
            sev = "HIGH"
        ref_fp = majority[0]["clone_fingerprint"] if n * 2 > len(members) else []
        for t in odd:
            p = ix.ports[t["trigger_port"]]
            extra = [x for x in t["clone_fingerprint"] if x not in ref_fp]
            missing = [x for x in ref_fp if x not in t["clone_fingerprint"]]
            others = []
            for tok in extra:
                for num in re.findall(r"\d+", tok):
                    k = int(num)
                    if k != p.get("clone_index"):
                        for q in ix.ports.values():
                            if q.get("clone_group") == g and q.get("clone_index") == k:
                                others.append(q["port_id"])
            others = sorted(set(others), key=pid_key)
            if others:
                nl = (f"{ix.ref(p['port_id'])} 与其他同类通道的实现不一致：疑似错绑/串用了 {'、'.join(ix.ref(o) for o in others)} "
                      f"对应通道的数据（复制粘贴错误），实际处理的是别的通道的数据，与其他通道不一致。")
            else:
                nl = f"{ix.ref(p['port_id'])} 与其他同类通道的实现不一致（疑似复制粘贴错绑），其行为与其他通道不一致，结果不可信。"
            sink.add("R3", "clone_mismatch", sev,
                     f"Channel {p.get('clone_index')} of clone group '{g}' differs from the majority (unexpected tokens: {', '.join(extra) or '-'}; expected: {', '.join(missing) or '-'})",
                     nl, [p["port_id"]] + others[:0], [t["tr_id"]], [t["source_span"]],
                     evidence={"clone_group": g, "clone_index": p.get("clone_index"), "majority_hash": top, "member_hash": t["normalized_subtree_hash"],
                               "unexpected_tokens": extra, "expected_tokens": missing, "suspected_source_ports": others,
                               "majority_ports": [m["trigger_port"] for m in majority]})

    # ---------------- R4 deadlock cycles
    edges: dict[tuple, list] = OrderedDict()
    for t in trs:
        for e in t.get("lock_edges", []):
            edges.setdefault((e["from"], e["to"]), []).append({"tr_id": t["tr_id"], "file": e["file"], "line": e["line"]})
    adj: dict[str, set] = {}
    for a, b in edges:
        adj.setdefault(a, set()).add(b)
    cycles, seen = [], set()

    def dfs(start, node, path):
        for nxt in sorted(adj.get(node, ())):
            if nxt == start:
                cyc = path[:]
                k = cyc.index(min(cyc))
                canon = tuple(cyc[k:] + cyc[:k])
                if canon not in seen:
                    seen.add(canon)
                    cycles.append(list(canon))
            elif nxt not in path and nxt > start:
                dfs(start, nxt, path + [nxt])

    for s in sorted(adj):
        dfs(s, s, [s])
    for cyc in cycles:
        pairs = [(cyc[i], cyc[(i + 1) % len(cyc)]) for i in range(len(cyc))]
        tr_ids = sorted({w["tr_id"] for pr in pairs for w in edges.get(pr, [])})
        ports = ix.ports_of(tr_ids)
        spans_ = [span(w["file"], w["line"]) for pr in pairs for w in edges.get(pr, [])]
        names = [ix.locks[l]["name"] for l in cyc]
        steps = []
        for (a, b) in pairs:
            w = edges[(a, b)][0]
            steps.append(f"{ix.ref(ix.tr_port[w['tr_id']])} 持有第 {cyc.index(a) + 1} 把锁后再请求第 {cyc.index(b) + 1} 把锁")
        steps.append("若两者同时运行，各自持有对方需要的锁并互相等待 → 程序永久卡死（死锁）")
        sink.add("R4", "deadlock_cycle", "HIGH", f"Lock-order cycle {' -> '.join(names + names[:1])} (AB-BA deadlock)",
                 f"{'、'.join(ix.ref(p) for p in ports)} 以相反的顺序获取同一组互斥锁，同时运行时可能互相等待导致程序卡死（死锁）。",
                 ports, tr_ids, spans_, lock_ids=cyc, counterexample=steps,
                 evidence={"cycle": names, "edges": [{"from": ix.locks[a]["name"], "to": ix.locks[b]["name"], "sites": edges[(a, b)]} for a, b in pairs]})

    # ---------------- R5 races & interaction conflicts
    for r in find_races(facts, ix):
        st = ix.states[r["state_id"]]
        ports = ix.ports_of(r["tr_ids"])
        sink.add("R5", "data_race", "MEDIUM", f"Data race on '{st['name']}': accessed from different execution contexts without a common lock",
                 f"{'、'.join(ix.ref(p) for p in ports)} 在不同线程/执行上下文中同时读写同一份数据且无保护（竞态），结果可能错乱或不一致。",
                 ports, r["tr_ids"], [span(x["a"]["file"], x["a"]["line"]) for x in r["pairs"][:3]] + [span(x["b"]["file"], x["b"]["line"]) for x in r["pairs"][:3]],
                 state_ids=[r["state_id"]], counterexample=r["counterexample"], evidence={"state": st["name"], "pairs": r["pairs"]})
    for c in find_interaction_conflicts(facts, ix):
        names = [ix.states[s]["name"] for s in c["state_ids"]]
        tb_port = ix.tr_port[c["tb"]]
        ta_port = ix.tr_port[c["ta"]]
        sink.add("R5", "interaction_conflict", "MEDIUM",
                 f"Interaction conflict: {tb_port} modifies {', '.join(names)} used by running task {ta_port} without a running-state guard",
                 f"在后台任务 {ix.ref(ta_port)} 运行中途操作 {ix.ref(tb_port)}，会改写该任务正在使用的数据，导致同一次运行内前后结果不一致（交互冲突）。",
                 c["port_ids"], c["tr_ids"], [ix.trs[c["tb"]]["source_span"], ix.trs[c["ta"]]["source_span"]],
                 state_ids=c["state_ids"], counterexample=c["counterexample"], evidence={"states": names, "task": c["ta"], "interferer": c["tb"]})

    # ---------------- R6 unhandled faults (grouped per function) & silent excepts
    groups6: dict[tuple, dict] = OrderedDict()
    for t in trs:
        for x in t["external_invocations"]:
            if not x["unhandled_faults"]:
                continue
            key = (x["file"], x["function"])
            g = groups6.setdefault(key, {"trs": set(), "calls": OrderedDict(), "faults": OrderedDict(), "cats": set(), "spans": []})
            g["trs"].add(t["tr_id"])
            g["calls"][f"{x['name']}@{x['line']}"] = x["name"]
            for f in x["unhandled_faults"]:
                g["faults"][f["id"]] = f["zh"]
            g["cats"].add(x["category"])
            sp = span(x["file"], x["line"])
            if sp not in g["spans"]:
                g["spans"].append(sp)
    for (file, fn), g in groups6.items():
        cats = "、".join(sorted({EXT_CATEGORY_ZH.get(c, "外部调用") for c in g["cats"]}))
        faults = "、".join(g["faults"].values())
        ports = ix.ports_of(g["trs"])
        sink.add("R6", "unhandled_fault", "MEDIUM", f"Unhandled external faults in {fn} ({file}): {', '.join(sorted(set(g['calls'].values())))} -> {', '.join(g['faults'])}",
                 f"该功能会{cats}，但未处理以下异常情况：{faults}；一旦发生，操作会中断且程序可能直接崩溃（未处理异常）。",
                 ports, g["trs"], g["spans"], evidence={"function": fn, "calls": list(g["calls"].values()), "unhandled": list(g["faults"])})
    silent: dict[tuple, dict] = OrderedDict()
    for t in trs:
        for b in t["branches"]:
            if b["kind"] == "silent_except":
                silent.setdefault((b["file"], b["line"]), {"trs": set(), "detail": b["detail"]})["trs"].add(t["tr_id"])
    for (file, line), g in silent.items():
        ports = ix.ports_of(g["trs"])
        sink.add("R6", "silent_except", "MEDIUM", f"Error silently swallowed at {file}:{line} ({g['detail']})",
                 "执行过程中如果出错，错误会被静默吞掉，界面不会给出任何提示，用户无法得知操作其实失败了（静默吞错）。",
                 ports, g["trs"], [span(file, line)], evidence={"detail": g["detail"]})

    # ---------------- R7 resource leaks
    leaks: dict[tuple, dict] = OrderedDict()
    for t in trs:
        for r in t["resource_ops"]:
            if r["op"] == "open" and r.get("leak"):
                g = leaks.setdefault((r["file"], r["line"]), {"trs": set(), "r": r})
                g["trs"].add(t["tr_id"])
    for (file, line), g in leaks.items():
        r = g["r"]
        kind = RESOURCE_ZH.get(r["kind"], "资源")
        ports = ix.ports_of(g["trs"])
        sink.add("R7", "resource_leak", "HIGH", f"Resource leak: {r['call']} at {file}:{line} not released on path(s) returning at line(s) {r.get('leak_lines')}",
                 f"该功能打开的{kind}在某些提前结束的分支上没有被关闭/释放（资源泄漏，未关闭），反复执行会耗尽系统资源。",
                 ports, g["trs"], [span(file, line)] + [span(file, x) for x in r.get("leak_lines", [])],
                 evidence={"call": r["call"], "var": r.get("var"), "leak_lines": r.get("leak_lines", [])})

    # ---------------- R8 budgets
    for v in check_budgets(facts, constraints_file):
        tr_ids = sorted({t["tr_id"] for t in trs if set(t.get("budget_refs", [])) & set(v["budget_ids"])})
        spans_ = [ix.budgets[b]["source_span"] for b in v["budget_ids"]] or [span(facts["meta"]["target_path"], 1)]
        sink.add("R8", "budget_violation", "MEDIUM", f"Budget violation ({v['rule']}): {v['detail']}",
                 f"数值参数预算不合理：{v['detail_zh']}（预算超出/容量不足）。", ix.ports_of(tr_ids), tr_ids, spans_,
                 evidence={"rule": v["rule"], "names": v["names"], "values": v["values"], "budget_ids": v["budget_ids"]})

    # ---------------- R9 thread congestion
    for c in find_thread_congestion(facts, ix):
        kind = c.get("kind")
        if kind == "contention":
            st = ix.states.get(c.get("state_id") or "", {})
            sink.add("R9", "thread_congestion", "MEDIUM",
                     f"Thread congestion: shared state '{st.get('name')}' contended by {len(c['port_ids'])} entries across contexts without a common lock",
                     f"{'、'.join(ix.ref(p) for p in c['port_ids'])} 并发访问同一份共享数据，存在多线程争用/排队（线程拥堵），处理会变慢或互相阻塞。",
                     c["port_ids"], c["tr_ids"], c.get("spans") or [ix.states[c["state_id"]]["source_span"]],
                     state_ids=[c["state_id"]], counterexample=c.get("counterexample", []),
                     evidence={**c.get("evidence", {}), "kind": kind})
        else:
            sink.add("R9", "thread_congestion", "MEDIUM",
                     f"Thread congestion: background task {c['port_ids'][0]} holds lock(s) while doing blocking work",
                     f"后台任务 {'、'.join(ix.ref(p) for p in c['port_ids'])} 持锁执行耗时操作，其它线程会排队等待（线程拥堵）。",
                     c["port_ids"], c["tr_ids"], c.get("spans") or [ix.trs[c["tr_ids"][0]]["source_span"]],
                     counterexample=c.get("counterexample", []),
                     evidence={**c.get("evidence", {}), "kind": kind})

    # ---------------- INFO silent early returns
    early: dict[tuple, dict] = OrderedDict()
    for t in trs:
        for b in t["branches"]:
            if b["kind"] == "early_return_silent":
                g = early.setdefault((b["file"], b["line"]), {"trs": set(), "b": b})
                g["trs"].add(t["tr_id"])
    for (file, line), g in early.items():
        b = g["b"]
        cond = "某项运行状态已满足时（例如任务已在运行）" if b.get("guard_states") else "前置条件不满足时（例如数据为空或参数超限）"
        sink.add("INFO", "silent_early_return", "INFO", f"Silent early return at {file}:{line} when ({b['detail']})",
                 f"在{cond}，该操作会直接返回、提前结束，不给出任何提示。", ix.ports_of(g["trs"]), g["trs"], [span(file, line)],
                 state_ids=b.get("guard_states", []), evidence={"condition": b["detail"]})
    from slean.checks import findings
    findings(facts, ix, sink)
    return sink.bugs
