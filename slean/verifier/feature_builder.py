"""Aggregate facts + rule findings into verified_features.json (three-state grading) and bug_report.json."""
from __future__ import annotations

import ast
import time
from collections import Counter
from pathlib import Path

from slean.common import STATUS_ZH, text_hash
from slean.schema import validate_verified
from slean.verifier.common import CATEGORY_ZH, EXT_CATEGORY_ZH, SEVERITY_ORDER, FactIndex, pid_key
from slean.verifier.rules_engine import run_rules

FRAMEWORK_ZH = {"accept": "确认并关闭当前窗口", "reject": "取消并关闭当前窗口", "close": "关闭当前窗口", "hide": "隐藏当前窗口",
                "show": "显示窗口", "quit": "退出程序"}


def _enclosing_function_map(root: Path, relpath: str, cache: dict) -> list:
    """Return [(start, end, qualified_function_name)] for one source file."""
    if relpath in cache:
        return cache[relpath]
    out: list = []
    path = root / relpath
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, SyntaxError):
        cache[relpath] = out
        return out

    def visit(node, prefix=""):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                name = f"{prefix}.{child.name}" if prefix else child.name
                if isinstance(child, ast.ClassDef):
                    visit(child, name)
                else:
                    out.append((child.lineno, child.end_lineno or child.lineno, name))
                    visit(child, name)
            elif isinstance(child, (ast.If, ast.Try, ast.With, ast.For, ast.While)):
                visit(child, prefix)

    visit(tree)
    cache[relpath] = out
    return out


def _enrich_bug_locations(bugs: list, facts: dict) -> None:
    """Fill every bug location with the enclosing qualified function name."""
    root = Path(str(facts.get("meta", {}).get("target_path") or "."))
    cache: dict = {}
    for b in bugs:
        where = b.get("where") or []
        if not where:
            continue
        for loc in where:
            if loc.get("function"):
                continue
            rel = loc.get("file") or ""
            line = int(loc.get("line") or 0)
            best = None
            for start, end, name in _enclosing_function_map(root, rel, cache):
                if start <= line <= end and (best is None or (end - start) < (best[1] - best[0])):
                    best = (start, end, name)
            if best:
                loc["function"] = best[2]
        first = where[0]
        if not first.get("function"):
            first["function"] = "?"
        b["location"] = (f"{first.get('file')}:{first.get('line')}"
                         + (f"（{first.get('function')}）" if first.get("function") else ""))


def grade(port: dict, bugs: list[dict], blind_ids: list[str]) -> str:
    if port["status"] in ("dead_port", "unresolved_slot"):
        return "BROKEN_OR_INCOMPLETE"
    sev = {b["severity"] for b in bugs}
    if "HIGH" in sev:
        return "BROKEN_OR_INCOMPLETE"
    if sev & {"MEDIUM", "LOW"} or blind_ids:
        return "IMPLEMENTED_WITH_RISKS"
    return "VERIFIED_OK"


def effects_zh(ix: FactIndex, port: dict, trs: list[dict]) -> list[str]:
    """Identifier-free, fact-derived description of what the entry does."""
    out = []
    pid = port["port_id"]
    if port["status"] == "dead_port":
        return ["没有绑定任何处理逻辑"]
    if port["status"] == "unresolved_slot":
        return ["绑定的处理逻辑不存在"]
    if port.get("framework_slot"):
        out.append(FRAMEWORK_ZH.get(port["framework_slot"].split(":")[-1], "执行窗口框架自带的动作"))
    if not trs:
        if port.get("passive_input"):
            users = sorted({t["trigger_port"] for t in ix.facts["transitions"] if pid in t.get("widget_reads", []) and t["trigger_port"] != pid}, key=pid_key)
            if users:
                out.append(f"作为输入项，其当前取值会被 {'、'.join(ix.ref(u) for u in users)} 读取使用")
            else:
                out.append("作为输入项供其他功能读取")
        return out
    for t in trs:
        if t.get("entry_is_noop"):
            out.append("处理逻辑为空，不执行任何动作")
        for sp in t.get("spawns", []):
            out.append(f"启动{'定时任务' if sp['kind'] == 'timer' else '后台任务'} {ix.ref(sp['target_port'])}")
        wr = [w for w in t.get("widget_reads", []) if w != pid]
        if wr:
            out.append(f"读取 {'、'.join(ix.ref(w) for w in wr)} 的当前取值")
        cats = sorted({x["category"] for x in t["external_invocations"]})
        for c in cats:
            out.append(EXT_CATEGORY_ZH.get(c, "调用外部接口"))
        users = set()
        for s in t["write_set"]:
            for o in ix.facts["transitions"]:
                if o["tr_id"] != t["tr_id"] and s in o["read_set"]:
                    users.add(o["trigger_port"])
        users.discard(pid)
        if users:
            out.append(f"其修改的数据会被 {'、'.join(ix.ref(u) for u in sorted(users, key=pid_key))} 使用")
        deps = set()
        for s in t["read_set"]:
            for o in ix.facts["transitions"]:
                if o["tr_id"] != t["tr_id"] and s in o["write_set"] and ix.ports[o["trigger_port"]]["screen_category"] != "CLI":
                    deps.add(o["trigger_port"])
        deps.discard(pid)
        if deps:
            out.append(f"其行为依赖 {'、'.join(ix.ref(d) for d in sorted(deps, key=pid_key))} 设置或产生的数据")
        if t["write_set"] and not users:
            out.append(f"更新 {len(t['write_set'])} 项内部状态")
    if not out:
        out.append("执行内部处理逻辑")
    return out


def build_verified(facts: dict, constraints_file=None) -> tuple[dict, dict]:
    ix = FactIndex(facts)
    bugs = run_rules(facts, constraints_file)
    _enrich_bug_locations(bugs, facts)
    by_port: dict[str, list[dict]] = {}
    for b in bugs:
        for pid in b["port_ids"]:
            by_port.setdefault(pid, []).append(b)
    features = []
    for i, p in enumerate(facts["ports"], 1):
        trs = [ix.trs[t] for t in p.get("tr_ids", [])]
        blind = sorted({b for t in trs for b in t.get("blind_spot_ids", [])})
        pbugs = by_port.get(p["port_id"], [])
        status = grade(p, pbugs, blind)
        features.append({
            "feature_id": f"F-{i:04d}",
            "port_id": p["port_id"],
            "label": p.get("label", ""),
            "ref_zh": ix.ref(p["port_id"]),
            "kind": p.get("kind"),
            "screen_category": p["screen_category"],
            "screen_id": p.get("screen_id"),
            "screenshot": p["visual_anchor"].get("screenshot"),
            "status": status,
            "status_zh": STATUS_ZH[status],
            "max_severity": max((b["severity"] for b in pbugs), key=lambda s: SEVERITY_ORDER[s], default=None),
            "tr_ids": p.get("tr_ids", []),
            "bug_ids": [b["bug_id"] for b in pbugs],
            "blind_spot_ids": blind,
            "clone_group": p.get("clone_group"),
            "clone_index": p.get("clone_index"),
            "effects_zh": effects_zh(ix, p, trs),
            "evidence": {
                "port_status": p["status"],
                "entry_symbol": p.get("entry_symbol"),
                "call_chain": [q for t in trs for q in t["call_chain"]],
                "reads": sorted({ix.states[s]["name"] for t in trs for s in t["read_set"]}),
                "writes": sorted({ix.states[s]["name"] for t in trs for s in t["write_set"]}),
                "locks": sorted({ix.locks[l]["name"] for t in trs for l in t["lock_sequence"]}),
                "externals": sorted({x["name"] for t in trs for x in t["external_invocations"]}),
                "source_span": p["source_span"],
            },
        })
    attached = {pid for b in bugs for pid in b["port_ids"]}
    global_bugs = [b["bug_id"] for b in bugs if not b["port_ids"]]
    summary = Counter(f["status"] for f in features)
    verified = {
        "meta": {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "target_path": facts["meta"]["target_path"],
                 "facts_ast_hash": text_hash("".join(t["ast_hash"] for t in facts["transitions"])), "status_legend": STATUS_ZH},
        "summary": {
            "features": len(features),
            "VERIFIED_OK": summary.get("VERIFIED_OK", 0),
            "IMPLEMENTED_WITH_RISKS": summary.get("IMPLEMENTED_WITH_RISKS", 0),
            "BROKEN_OR_INCOMPLETE": summary.get("BROKEN_OR_INCOMPLETE", 0),
            "bugs": len(bugs),
            "bugs_by_severity": dict(Counter(b["severity"] for b in bugs)),
            "bugs_by_category": dict(Counter(b["category"] for b in bugs)),
            "blind_spots": len(facts["blind_spots"]),
        },
        "features": features,
        "global_bug_ids": global_bugs,
    }
    report = {"meta": {"generated_at": verified["meta"]["generated_at"], "category_legend": CATEGORY_ZH},
              "bugs": bugs, "unattached_bug_ids": global_bugs, "_ports_with_bugs": sorted(attached, key=pid_key)}
    from slean.verifier.checklist import checklist
    report["checks"] = checklist(facts, bugs)
    validate_verified(verified, report, facts)
    return verified, report
