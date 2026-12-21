"""Strict schema + foreign-key validation for facts.json, ui_manifest.json,
verified_features.json and bug_report.json (no third-party dependency)."""
from __future__ import annotations

import re
from typing import Any

PORT_ID = re.compile(r"^(M|S|D|W|T|CLI|CB|ISR)-\d{2,3}$")
FMT = {
    "state_id": re.compile(r"^STATE-\d{4}$"),
    "lock_id": re.compile(r"^LOCK-\d{2,}$"),
    "ctx_id": re.compile(r"^CTX-\d{2,}$"),
    "tr_id": re.compile(r"^TR-\d{4}$"),
    "bs_id": re.compile(r"^BS-\d{4}$"),
    "budget_id": re.compile(r"^BGT-\d{2,}$"),
    "ext_id": re.compile(r"^EXT-\d{2,}$"),
    "feature_id": re.compile(r"^F-\d{4}$"),
    "bug_id": re.compile(r"^BUG-\d{4}$"),
}
FACTS_BLOCKS = ["meta", "ports", "states", "concurrency", "transitions", "externals", "blind_spots"]
PORT_STATUS = {"bound", "dead_port", "unresolved_slot"}
FEATURE_STATUS = {"VERIFIED_OK", "IMPLEMENTED_WITH_RISKS", "BROKEN_OR_INCOMPLETE"}
SEVERITIES = {"HIGH", "MEDIUM", "LOW", "INFO"}


class SchemaError(ValueError):
    def __init__(self, where: str, problems: list[str]):
        self.problems = problems
        super().__init__(f"{where}: {len(problems)} schema problem(s):\n  - " + "\n  - ".join(problems[:50]))


def _req(obj: dict, keys: list[str], where: str, errs: list[str]) -> None:
    for k in keys:
        if k not in obj:
            errs.append(f"{where}: missing key '{k}'")


def _span_ok(sp: Any, where: str, errs: list[str]) -> None:
    if not isinstance(sp, dict) or not {"file", "start_line", "end_line"} <= set(sp):
        errs.append(f"{where}: invalid source_span {sp!r}")
    elif not (isinstance(sp["start_line"], int) and isinstance(sp["end_line"], int) and sp["start_line"] <= sp["end_line"]):
        errs.append(f"{where}: bad line range {sp!r}")


def _unique(items: list[dict], key: str, where: str, errs: list[str]) -> set:
    seen = set()
    for it in items:
        v = it.get(key)
        if key in FMT and v is not None and not FMT[key].match(str(v)):
            errs.append(f"{where}: bad {key} format {v!r}")
        if v in seen:
            errs.append(f"{where}: duplicate {key} {v!r}")
        seen.add(v)
    return seen


def validate_facts(f: dict) -> None:
    errs: list[str] = []
    _req(f, FACTS_BLOCKS, "facts", errs)
    if errs:
        raise SchemaError("facts.json", errs)
    _req(f["meta"], ["target_path", "languages", "extracted_at", "coverage", "symbol_table"], "meta", errs)

    port_ids = set()
    for p in f["ports"]:
        w = f"port {p.get('port_id')}"
        _req(p, ["port_id", "screen_category", "visual_anchor", "clone_group", "entry_symbol", "status", "source_span", "ast_hash", "exec_context"], w, errs)
        if not PORT_ID.match(str(p.get("port_id"))):
            errs.append(f"{w}: bad port_id format")
        if p.get("port_id") in port_ids:
            errs.append(f"{w}: duplicate port_id")
        port_ids.add(p.get("port_id"))
        if p.get("status") not in PORT_STATUS:
            errs.append(f"{w}: bad status {p.get('status')}")
        if not str(p.get("port_id", "")).startswith(str(p.get("screen_category")) + "-"):
            errs.append(f"{w}: prefix does not match screen_category")
        _span_ok(p.get("source_span"), w, errs)

    state_ids = _unique(f["states"], "state_id", "states", errs)
    for s in f["states"]:
        _req(s, ["state_id", "name", "source_span", "ast_hash"], f"state {s.get('state_id')}", errs)
        _span_ok(s.get("source_span"), f"state {s.get('state_id')}", errs)
    conc = f["concurrency"]
    lock_ids = _unique(conc.get("locks", []), "lock_id", "locks", errs)
    ctx_ids = _unique(conc.get("contexts", []), "ctx_id", "contexts", errs)
    for lk in conc.get("locks", []):
        _span_ok(lk.get("source_span"), f"lock {lk.get('lock_id')}", errs)
    for p in f["ports"]:
        if p.get("exec_context") not in ctx_ids:
            errs.append(f"port {p['port_id']}: exec_context {p.get('exec_context')} not declared")
    budget_ids = _unique(f["externals"].get("budgets", []), "budget_id", "budgets", errs)
    ext_ids = _unique(f["externals"].get("calls", []), "ext_id", "externals", errs)
    bs_ids = _unique(f["blind_spots"], "bs_id", "blind_spots", errs)
    tr_ids = _unique(f["transitions"], "tr_id", "transitions", errs)

    for t in f["transitions"]:
        w = f"transition {t.get('tr_id')}"
        _req(t, ["tr_id", "trigger_port", "call_chain", "exec_contexts", "read_set", "write_set", "lock_sequence",
                 "resource_ops", "branches", "external_invocations", "normalized_subtree_hash", "source_span", "ast_hash"], w, errs)
        if t.get("trigger_port") not in port_ids:
            errs.append(f"{w}: trigger_port {t.get('trigger_port')} unknown")
        for c in t.get("exec_contexts", []):
            if c not in ctx_ids:
                errs.append(f"{w}: exec_context {c} unknown")
        for sid in t.get("read_set", []) + t.get("write_set", []) + t.get("test_reads", []):
            if sid not in state_ids:
                errs.append(f"{w}: state {sid} unknown")
        for a in t.get("state_access", []):
            if a["state_id"] not in state_ids:
                errs.append(f"{w}: access state {a['state_id']} unknown")
            for l in a["locks"]:
                if l not in lock_ids:
                    errs.append(f"{w}: access lock {l} unknown")
        for l in t.get("lock_sequence", []):
            if l not in lock_ids:
                errs.append(f"{w}: lock {l} unknown")
        for e in t.get("lock_edges", []):
            if e["from"] not in lock_ids or e["to"] not in lock_ids:
                errs.append(f"{w}: lock edge {e} unknown")
        for x in t.get("external_invocations", []):
            if x["ext_id"] not in ext_ids:
                errs.append(f"{w}: ext {x['ext_id']} unknown")
        for b in t.get("budget_refs", []):
            if b not in budget_ids:
                errs.append(f"{w}: budget {b} unknown")
        for b in t.get("blind_spot_ids", []):
            if b not in bs_ids:
                errs.append(f"{w}: blind spot {b} unknown")
        for s in t.get("spawns", []):
            if s.get("target_port") not in port_ids:
                errs.append(f"{w}: spawn target {s.get('target_port')} unknown")
        for pid in t.get("widget_reads", []):
            if pid not in port_ids:
                errs.append(f"{w}: widget port {pid} unknown")
        _span_ok(t.get("source_span"), w, errs)
    for p in f["ports"]:
        for tid in p.get("tr_ids", []):
            if tid not in tr_ids:
                errs.append(f"port {p['port_id']}: tr {tid} unknown")
    for bs in f["blind_spots"]:
        _req(bs, ["bs_id", "kind", "reason", "source_span", "ast_hash", "tr_ids"], f"blind {bs.get('bs_id')}", errs)
        for tid in bs.get("tr_ids", []):
            if tid not in tr_ids:
                errs.append(f"blind {bs['bs_id']}: tr {tid} unknown")
    if errs:
        raise SchemaError("facts.json", errs)


def validate_manifest(m: dict, facts: dict) -> None:
    errs: list[str] = []
    _req(m, ["screens", "controls", "id_registry"], "ui_manifest", errs)
    port_ids = {p["port_id"] for p in facts["ports"]}
    screen_ids = set()
    for s in m.get("screens", []):
        _req(s, ["screen_id", "category", "screenshot", "port_ids", "source_span"], f"screen {s.get('screen_id')}", errs)
        if s.get("screen_id") in screen_ids:
            errs.append(f"duplicate screen {s.get('screen_id')}")
        screen_ids.add(s.get("screen_id"))
        for pid in s.get("port_ids", []):
            if pid not in port_ids:
                errs.append(f"screen {s['screen_id']}: port {pid} unknown")
    for c in m.get("controls", []):
        if c["port_id"] not in port_ids:
            errs.append(f"control {c['port_id']} unknown")
        if c["screen_id"] not in screen_ids:
            errs.append(f"control {c['port_id']}: screen {c['screen_id']} unknown")
    reg = m.get("id_registry", [])
    if len(reg) != len(set(reg)):
        errs.append("id_registry contains duplicate ids (cross-screen renumbering violation)")
    if set(reg) != port_ids:
        errs.append("id_registry does not match facts.ports")
    if errs:
        raise SchemaError("ui_manifest.json", errs)


def validate_verified(v: dict, bugs: dict, facts: dict) -> None:
    errs: list[str] = []
    port_ids = {p["port_id"] for p in facts["ports"]}
    tr_ids = {t["tr_id"] for t in facts["transitions"]}
    bs_ids = {b["bs_id"] for b in facts["blind_spots"]}
    state_ids = {s["state_id"] for s in facts["states"]}
    bug_ids = _unique(bugs.get("bugs", []), "bug_id", "bugs", errs)
    for b in bugs.get("bugs", []):
        w = f"bug {b.get('bug_id')}"
        _req(b, ["bug_id", "rule", "category", "severity", "title", "nl_hint_zh", "port_ids", "tr_ids", "source_spans"], w, errs)
        if b.get("severity") not in SEVERITIES:
            errs.append(f"{w}: bad severity")
        for pid in b.get("port_ids", []):
            if pid not in port_ids:
                errs.append(f"{w}: port {pid} unknown")
        for tid in b.get("tr_ids", []):
            if tid not in tr_ids:
                errs.append(f"{w}: tr {tid} unknown")
        for sid in b.get("state_ids", []):
            if sid not in state_ids:
                errs.append(f"{w}: state {sid} unknown")
    _unique(v.get("features", []), "feature_id", "features", errs)
    covered_ports = set()
    for ft in v.get("features", []):
        w = f"feature {ft.get('feature_id')}"
        _req(ft, ["feature_id", "port_id", "status", "tr_ids", "bug_ids", "blind_spot_ids"], w, errs)
        if ft.get("status") not in FEATURE_STATUS:
            errs.append(f"{w}: bad status")
        if ft.get("port_id") not in port_ids:
            errs.append(f"{w}: port unknown")
        covered_ports.add(ft.get("port_id"))
        for tid in ft.get("tr_ids", []):
            if tid not in tr_ids:
                errs.append(f"{w}: tr {tid} unknown")
        for bid in ft.get("bug_ids", []):
            if bid not in bug_ids:
                errs.append(f"{w}: bug {bid} unknown")
        for bid in ft.get("blind_spot_ids", []):
            if bid not in bs_ids:
                errs.append(f"{w}: blind spot {bid} unknown")
    if covered_ports != port_ids:
        errs.append(f"features do not cover all ports: missing {sorted(port_ids - covered_ports)}")
    if errs:
        raise SchemaError("verified_features.json", errs)
