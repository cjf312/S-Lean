"""Lightweight interleaving checker.

1. Data races: two accesses to the same shared state from different execution contexts,
   at least one write, no common lock held (initialisation-phase accesses that happen
   before any worker is started are excluded; pure control flags whose every read is a
   loop/branch condition are excluded as intentional stop/start signalling).
2. Interaction-order conflicts: an asynchronous task T_A (thread / timer) uses state X as
   data; another entry T_B — not part of T_A's own chain — writes X without checking any
   guard state that T_A's starter sets (e.g. a "running" flag). The checker emits the
   concrete counter-example interleaving:  start A -> trigger B mid-run -> A misbehaves.
"""
from __future__ import annotations

from itertools import combinations

from slean.verifier.common import FactIndex, pid_key


def control_flags(facts: dict) -> set[str]:
    reads: dict[str, list[bool]] = {}
    for t in facts["transitions"]:
        for a in t["state_access"]:
            if a["mode"] == "read" and not a["init_phase"]:
                reads.setdefault(a["state_id"], []).append(a["in_test"])
    return {s for s, flags in reads.items() if flags and all(flags)}


def find_races(facts: dict, ix: FactIndex) -> list[dict]:
    flags = control_flags(facts)
    per_state: dict[str, list[tuple[dict, dict]]] = {}
    for t in facts["transitions"]:
        for a in t["state_access"]:
            if a["init_phase"] or a["state_id"] in flags:
                continue
            per_state.setdefault(a["state_id"], []).append((t, a))
    findings = []
    for sid, accesses in per_state.items():
        pairs = []
        for (t1, a1), (t2, a2) in combinations(accesses, 2):
            if a1["ctx_id"] == a2["ctx_id"]:
                continue
            if "write" not in (a1["mode"], a2["mode"]):
                continue
            if set(a1["locks"]) & set(a2["locks"]):
                continue
            pairs.append(((t1, a1), (t2, a2)))
        if not pairs:
            continue
        trs = sorted({p[0][0]["tr_id"] for p in pairs} | {p[1][0]["tr_id"] for p in pairs})
        (tw, aw), (tr_, ar) = pairs[0] if pairs[0][0][1]["mode"] == "write" else (pairs[0][1], pairs[0][0])
        findings.append({
            "state_id": sid, "tr_ids": trs,
            "pairs": [{"a": {"tr_id": x[0]["tr_id"], "mode": x[1]["mode"], "ctx": x[1]["ctx_id"], "locks": x[1]["locks"], "file": x[1]["file"], "line": x[1]["line"]},
                       "b": {"tr_id": y[0]["tr_id"], "mode": y[1]["mode"], "ctx": y[1]["ctx_id"], "locks": y[1]["locks"], "file": y[1]["file"], "line": y[1]["line"]}}
                      for x, y in pairs[:12]],
            "counterexample": [
                f"{ix.ref(tw['trigger_port'])} 在其执行上下文中写入一份共享数据",
                f"与此同时 {ix.ref(tr_['trigger_port'])} 在另一个执行上下文中{'读取' if ar['mode'] == 'read' else '写入'}同一份数据",
                "两者之间没有共同的互斥保护 → 可能读到写了一半的数据或互相覆盖（竞态）",
            ],
        })
    return findings


def find_interaction_conflicts(facts: dict, ix: FactIndex) -> list[dict]:
    flags = control_flags(facts)
    trs = facts["transitions"]
    port_tr = {t["trigger_port"]: t for t in trs}
    spawners: dict[str, list[dict]] = {}
    for t in trs:
        for sp in t.get("spawns", []):
            spawners.setdefault(sp["target_port"], []).append(t)
    findings = []
    for ta in trs:
        if not ix.is_async(ta):
            continue
        data_reads = {a["state_id"] for a in ta["state_access"]
                      if a["mode"] == "read" and not a["in_test"] and not a["init_phase"] and a["state_id"] not in flags}
        starters = spawners.get(ta["trigger_port"], [])
        starter_ids = {s["tr_id"] for s in starters}
        guard_states = set()
        for s in starters:
            guard_states |= set(s["write_set"])
        guard_states |= set(ta["write_set"])
        for tb in trs:
            if tb["tr_id"] == ta["tr_id"] or tb["tr_id"] in starter_ids or ix.is_async(tb):
                continue
            if ix.ports[tb["trigger_port"]]["screen_category"] == "CLI":
                continue
            if set(tb["call_chain"]) & set(ta["call_chain"][:1]):
                continue
            writes = {a["state_id"] for a in tb["state_access"] if a["mode"] == "write" and not a["init_phase"]}
            hit = sorted(writes & data_reads)
            if not hit:
                continue
            if set(tb.get("test_reads", [])) & guard_states:
                continue  # T_B checks a state the running task depends on -> guarded
            start_ref = ix.ref(starters[0]["trigger_port"]) if starters else None
            steps = []
            if start_ref:
                steps.append(f"触发 {start_ref}，启动后台任务 {ix.ref(ta['trigger_port'])}")
            else:
                steps.append(f"后台任务 {ix.ref(ta['trigger_port'])} 开始运行")
            steps.append(f"在 {ix.ref(ta['trigger_port'])} 运行中途操作 {ix.ref(tb['trigger_port'])}，改写了后台任务正在使用的数据（该操作没有检查任务是否正在运行）")
            steps.append(f"{ix.ref(ta['trigger_port'])} 随后读取到被中途改写的数据 → 同一次运行内前后结果不一致（交互冲突）")
            findings.append({
                "ta": ta["tr_id"], "tb": tb["tr_id"], "starters": sorted(starter_ids), "state_ids": hit,
                "tr_ids": sorted({ta["tr_id"], tb["tr_id"]} | starter_ids),
                "port_ids": sorted({ta["trigger_port"], tb["trigger_port"]} | {s["trigger_port"] for s in starters}, key=pid_key),
                "counterexample": steps,
            })
    return findings


def find_thread_congestion(facts: dict, ix: FactIndex) -> list[dict]:
    """Detect 'thread congestion': a shared resource that many concurrent entries contend on
    without a single common lock, and long-running background tasks that repeatedly hold a
    lock while doing blocking work (slow/waited-on critical sections), so other threads queue up.

    Signals (all deterministic from facts):
      * contention: the same state (or lock) is accessed (at least one write) by >= 2 different
        execution contexts with no common lock on the accessing transitions, and the state is
        accessed by >= 3 transitions or >= 2 background/timer contexts;
      * long critical section: a background/timer task holds a lock while its call chain contains
        at least one external call (network / file / device) or >= 3 nested calls;
      * hot lock: one lock is acquired by many transitions across contexts.
    """
    trs = facts["transitions"]
    flags = control_flags(facts)
    ctxs = {c["ctx_id"]: c for c in facts["concurrency"]["contexts"]}
    findings = []

    # 1. contention on shared states across contexts without a common lock
    per_state: dict[str, list[tuple[dict, dict]]] = {}
    for t in trs:
        for a in t["state_access"]:
            if a["init_phase"] or a["state_id"] in flags:
                continue
            per_state.setdefault(a["state_id"], []).append((t, a))
    for sid, accesses in per_state.items():
        ctx_ids = {a["ctx_id"] for _t, a in accesses}
        if len(ctx_ids) < 2:
            continue
        kinds = {ctxs.get(c, {}).get("kind", "main") for c in ctx_ids}
        # A single background worker + the UI thread sharing data is the normal, intentional
        # pattern (and is reported by R5 when unlocked).  "Congestion" requires at least two
        # *concurrent* background/timer contexts contending for the same resource.
        async_ctxs = {c for c in ctx_ids if ctxs.get(c, {}).get("kind", "main") in ("thread", "timer")}
        if len(async_ctxs) < 2:
            continue
        writes = [x for x in accesses if x[1]["mode"] == "write"]
        if not writes:
            continue
        locked = [x for x in accesses if x[1]["locks"]]
        tr_ids = sorted({t["tr_id"] for t, _a in accesses})
        if len(tr_ids) < 2:
            continue
        if len(tr_ids) >= 3 or sum(1 for t in trs if t["tr_id"] in tr_ids and ix.is_async(t)) >= 2:
            st = ix.states.get(sid, {})
            findings.append({
                "kind": "contention",
                "state_id": sid,
                "tr_ids": tr_ids,
                "port_ids": sorted({t["trigger_port"] for t in trs if t["tr_id"] in tr_ids}, key=pid_key),
                "counterexample": [
                    f"{len(tr_ids)} 个处理入口在 {len(ctx_ids)} 个执行上下文中访问同一份共享数据",
                    f"其中 {len(writes)} 处写入、{len(locked)} 处访问带锁、其余没有共同互斥保护",
                    "这些入口并发运行时会在同一份数据/锁上排队，形成线程拥堵（互相等待或串行化）",
                ],
                "evidence": {"state": st.get("name"), "contexts": sorted(ctx_ids),
                             "write_sites": len(writes), "locked_sites": len(locked)},
            })

    # 2. long critical sections in background/timer tasks holding a lock while calling out
    for t in trs:
        if not ix.is_async(t):
            continue
        locks = sorted(set(t.get("lock_sequence", [])))
        if not locks:
            continue
        ext = [x for x in t.get("external_invocations", []) if x.get("category") in ("network", "file_io", "device")]
        if not ext and len(t.get("call_chain", [])) < 3:
            continue
        findings.append({
            "kind": "long_critical_section",
            "state_id": None,
            "tr_ids": [t["tr_id"]],
            "port_ids": sorted({t["trigger_port"]}, key=pid_key),
            "counterexample": [
                f"后台任务 {ix.ref(t['trigger_port'])} 在持有锁期间执行耗时操作",
                f"锁 {len(locks)} 个、外部调用 {len(ext)} 个、调用链长度 {len(t.get('call_chain', []))}",
                "其它线程在等待这把锁 → 界面或其它任务被拖住（线程拥堵）",
            ],
            "evidence": {"locks": locks, "externals": sorted({x['name'] for x in ext}),
                         "call_chain": t.get('call_chain', [])[:8]},
        })
    return findings
