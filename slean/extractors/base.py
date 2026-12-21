"""Language-neutral extraction core.

Every language extractor produces a *LanguageModel* (plain dict) made of
function IRs (ordered event lists) plus UI screens/controls, entry points,
shared states, locks, budgets and global blind spots.  `FactsBuilder` turns one
or more models into the 7-block facts.json:

    meta, ports, states, concurrency, transitions, externals, blind_spots

Event vocabulary inside a FuncIR (all deterministic, produced by parsers):
    read / write      {name, line, in_test}
    call              {name (qualified function), line, handlers}
    ext               {name, stub, category, faults[{id,zh,exc,local}], handlers, line}
    lock / unlock     {name, line}
    open / close      {kind, call, var, managed, leak, leak_lines, line}
    spawn             {target, kind(thread|timer), line}
    blind             {kind, symbol, reason, line, candidates}
    const             {name, line}
    widget            {control, line}          (control = "<screen_key>::<object_name>")

The white-box / black-box boundary is decided here: a call is white-box when the
callee is a project function (descend), black-box when it matches a stub (record
as external invocation with handled / unhandled faults), and otherwise ignored
(framework/UI calls) unless the extractor flagged it as a blind spot.
"""
from __future__ import annotations

import re
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any

from slean import SCHEMA_VERSION
from slean.common import load_stubs, span, text_hash

MAX_DEPTH = 10
MAX_EVENTS = 20000
INIT_FN_RE = re.compile(r"^(__init__|init\w*|_init\w*|setup\w*|_setup\w*|setupUi|startupFcn|createComponents|\w*_OpeningFcn|\w*_CreateFcn)$", re.I)
IDENT_RE = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*|\d+|\S")


def empty_model(lang: str) -> dict:
    return {
        "lang": lang, "frameworks": [], "files_total": 0, "files_parsed": 0, "parse_errors": [],
        "parser_backend": "builtin",
        "functions": {}, "screens": [], "controls": [], "entries": [], "states": {}, "locks": {},
        "budgets": [], "blind_spots": [], "symbols": {"functions": [], "classes": [], "files": [], "others": []},
    }


def new_func(qname: str, name: str, file: str, start: int, end: int, src: str, lang: str) -> dict:
    return {"qname": qname, "name": name, "file": file, "start": start, "end": end, "lang": lang,
            "ast_hash": text_hash(src), "norm_text": src, "events": [], "branches": [], "is_noop": False}


# ---------------------------------------------------------------------------
# exception catching semantics
# ---------------------------------------------------------------------------
def _ancestors(exc: str, hierarchy: dict) -> set[str]:
    seen, todo = set(), [exc]
    while todo:
        cur = todo.pop()
        for parent in hierarchy.get(cur, []) or []:
            if parent not in seen:
                seen.add(parent)
                todo.append(parent)
    if "." in exc:
        seen |= _ancestors(exc.split(".")[-1], hierarchy)
    return seen


def catches(handlers: list[str] | set[str], exc: str | None, hierarchy: dict) -> bool:
    if not handlers:
        return False
    hs = set(handlers)
    if "*" in hs or "BaseException" in hs:
        return True
    if not exc:
        return False
    names = {exc, exc.split(".")[-1]} | _ancestors(exc, hierarchy)
    return bool(hs & names) or bool({h.split(".")[-1] for h in hs} & {n.split(".")[-1] for n in names})


# ---------------------------------------------------------------------------
# normalisation for clone (multi-channel) comparison
# ---------------------------------------------------------------------------
def normalize_tokens(text: str, idx: int | None) -> list[str]:
    toks = IDENT_RE.findall(text)
    if idx is None:
        return toks
    pat = re.compile(rf"(?<!\d){idx}(?!\d)")
    out = []
    for i, t in enumerate(toks):
        if t[0].isalpha() or t[0] == "_":
            out.append(pat.sub("$N", t))
        elif t.isdigit() and int(t) == idx and 0 < i < len(toks) - 1 and toks[i - 1] == "[" and toks[i + 1] == "]":
            out.append("$N")
        else:
            out.append(t)
    return out


class FactsBuilder:
    def __init__(self, target: Path, models: list[dict], detection: dict):
        self.target = Path(target)
        self.models = models
        self.detection = detection
        self.funcs: dict[str, dict] = {}
        self.func_lang: dict[str, str] = {}
        for m in models:
            for q, f in m["functions"].items():
                self.funcs[q] = f
                self.func_lang[q] = m["lang"]
        self.hierarchy: dict[str, dict] = {m["lang"]: (load_stubs(m["lang"]).get("exception_hierarchy") or {}) for m in models}

    # ------------------------------------------------------------------
    def build(self) -> tuple[dict, dict]:
        from slean.ui_capture.classifier import classify_and_number

        # 1. auto-register spawn targets (threads / timers) as entry ports
        for m in self.models:
            known = {e["entry_symbol"] for e in m["entries"]}
            for f in m["functions"].values():
                for ev in f["events"]:
                    if ev["t"] == "spawn" and ev["target"] in m["functions"] and ev["target"] not in known:
                        tf = m["functions"][ev["target"]]
                        timer = ev.get("kind") == "timer"
                        m["entries"].append({
                            "category": "ISR" if timer else "CB",
                            "kind": "timer" if timer else "thread_entry",
                            "label": "定时触发任务" if timer else "后台线程任务",
                            "entry_symbol": ev["target"],
                            "source_span": span(tf["file"], tf["start"], tf["end"]),
                            "ctx": ("timer:" if timer else "thread:") + tf["name"],
                        })
                        known.add(ev["target"])

        manifest, ports = classify_and_number(self.models)
        self.ports = ports
        self._clone_groups()

        # 2. states / locks / contexts
        self.state_ids: dict[str, str] = {}
        states = []
        for m in self.models:
            for name, st in sorted(m["states"].items(), key=lambda kv: (kv[1]["source_span"]["file"], kv[1]["source_span"]["start_line"], kv[0])):
                sid = f"STATE-{len(states) + 1:04d}"
                self.state_ids[name] = sid
                states.append({"state_id": sid, "name": name, "lang": m["lang"], "kind": st.get("kind", "attribute"),
                               "scope": st.get("scope", ""), "source_span": st["source_span"],
                               "read_elsewhere": bool(st.get("read_elsewhere", False)),
                               "ast_hash": st.get("ast_hash") or text_hash(name)})
        self.lock_ids: dict[str, str] = {}
        locks = []
        for m in self.models:
            for name, lk in sorted(m["locks"].items()):
                lid = f"LOCK-{len(locks) + 1:02d}"
                self.lock_ids[name] = lid
                locks.append({"lock_id": lid, "name": name, "kind": lk.get("kind", "mutex"), "source_span": lk["source_span"],
                              "ast_hash": lk.get("ast_hash") or text_hash(name)})
        self.budget_ids: dict[str, str] = {}
        budgets = []
        for m in self.models:
            for b in m["budgets"]:
                if b["name"] in self.budget_ids:
                    continue
                bid = f"BGT-{len(budgets) + 1:02d}"
                self.budget_ids[b["name"]] = bid
                budgets.append({"budget_id": bid, "name": b["name"], "value": b["value"], "origin": b.get("origin", "source"),
                                "source_span": b["source_span"], "ast_hash": text_hash(f"{b['name']}={b['value']}")})

        ctx_names = OrderedDict()
        for p in ports:
            ctx_names.setdefault(p["_ctx"], []).append(p["port_id"])
        self.ctx_ids = {}
        contexts = []
        for i, (name, pids) in enumerate(ctx_names.items(), 1):
            cid = f"CTX-{i:02d}"
            self.ctx_ids[name] = cid
            kind = "main" if name == "main_thread" else name.split(":")[0]
            contexts.append({"ctx_id": cid, "name": name, "kind": kind, "ports": pids})

        # 3. transitions
        self.blind_index: dict[tuple, dict] = OrderedDict()
        self.ext_catalog: dict[str, dict] = OrderedDict()
        transitions = []
        for p in ports:
            if p["status"] != "bound" or not p["entry_symbol"] or p["entry_symbol"] not in self.funcs:
                continue
            tr = self._build_transition(p, f"TR-{len(transitions) + 1:04d}")
            transitions.append(tr)
            p["tr_ids"] = [tr["tr_id"]]
        # spawn edges -> target port ids
        entry_to_port = {p["entry_symbol"]: p["port_id"] for p in ports if p["entry_symbol"]}
        for tr in transitions:
            for sp in tr["spawns"]:
                sp["target_port"] = entry_to_port.get(sp.pop("_target"), None)
            tr["spawns"] = [s for s in tr["spawns"] if s["target_port"]]

        blind_spots = []
        for i, ((_, _, _), bs) in enumerate(self.blind_index.items(), 1):
            bs["bs_id"] = f"BS-{i:04d}"
            blind_spots.append(bs)
        for m in self.models:
            for g in m["blind_spots"]:
                blind_spots.append({"bs_id": f"BS-{len(blind_spots) + 1:04d}", "kind": g["kind"], "symbol": g.get("symbol", ""),
                                    "reason": g["reason"], "source_span": g["source_span"], "ast_hash": text_hash(g["reason"] + g.get("symbol", "")),
                                    "tr_ids": [], "candidates": g.get("candidates", []), "_key": None})
        key_to_bs = {}
        for bs in blind_spots:
            if bs.get("_key"):
                key_to_bs[bs["_key"]] = bs["bs_id"]
            bs.pop("_key", None)
        for tr in transitions:
            tr["blind_spot_ids"] = sorted({key_to_bs[k] for k in tr.pop("_blind_keys")})

        # 4. clean ports
        for p in ports:
            p["exec_context"] = self.ctx_ids[p.pop("_ctx")]
            p.setdefault("tr_ids", [])
            p.pop("_control_key", None)

        meta = self._meta(ports, transitions)
        facts = {
            "schema_version": SCHEMA_VERSION,
            "meta": meta,
            "ports": ports,
            "states": states,
            "concurrency": {"contexts": contexts, "locks": locks},
            "transitions": transitions,
            "externals": {"calls": list(self.ext_catalog.values()), "budgets": budgets},
            "blind_spots": blind_spots,
        }
        return facts, manifest

    # ------------------------------------------------------------------
    def _clone_groups(self) -> None:
        groups: dict[tuple, list[dict]] = {}
        for p in self.ports:
            base = p["visual_anchor"].get("object_name") or (self.funcs.get(p["entry_symbol"] or "", {}).get("name") or "")
            runs = re.findall(r"\d+", base)
            if len(runs) != 1:
                continue
            key = re.sub(r"\d+", "$N", base)
            groups.setdefault((p["screen_category"], key), []).append((int(runs[0]), p))
        for (cat, key), members in groups.items():
            idxs = {i for i, _ in members}
            if len(members) >= 2 and len(idxs) == len(members):
                for i, p in members:
                    p["clone_group"] = key
                    p["clone_index"] = i

    # ------------------------------------------------------------------
    def _resolve_faults(self, lang: str, ev: dict, handlers: set[str]) -> tuple[list, list]:
        hier = self.hierarchy.get(lang, {})
        handled, unhandled = [], []
        for f in ev.get("faults", []):
            if f.get("local") or catches(handlers, f.get("exc"), hier):
                handled.append(f["id"])
            else:
                unhandled.append({"id": f["id"], "zh": f.get("zh", f["id"])})
        return handled, unhandled

    def _build_transition(self, port: dict, tr_id: str) -> dict:
        entry = port["entry_symbol"]
        ctx_name = port["_ctx"]
        ctx_id = self.ctx_ids[ctx_name]
        is_cli = port["screen_category"] == "CLI"
        chain: list[str] = []
        access, lock_seq, lock_edges, res_ops, branches, exts, spawns, widgets, consts = [], [], [], [], [], [], [], [], []
        blind_keys: set = set()
        held: list[str] = []
        budget = [0]
        spawned_yet = [False]
        lang = self.func_lang.get(entry, "")

        def gap(kind, ev, f):
            key = (f["file"], ev.get("line", f["start"]), kind)
            bs = self.blind_index.setdefault(key, dict(kind=kind, symbol=ev.get("name",""),
                reason="调用链未完整展开", source_span=span(key[0], key[1]), ast_hash=text_hash(str(key)),
                tr_ids=[], candidates=[], _key=key))
            if tr_id not in bs["tr_ids"]:
                bs["tr_ids"].append(tr_id)
            blind_keys.add(key)

        def walk(q: str, depth: int, inherited: set[str], stack: tuple):
            f = self.funcs[q]
            chain.append(q)
            init_fn = bool(INIT_FN_RE.match(f["name"]))
            for br in f["branches"]:
                b = dict(br)
                b["file"] = f["file"]
                b["guard_states"] = [self.state_ids[s] for s in br.get("guard_states", []) if s in self.state_ids]
                branches.append(b)
            for ev in f["events"]:
                budget[0] += 1
                if budget[0] > MAX_EVENTS:
                    gap("event_limit", ev, f)
                    return
                t = ev["t"]
                h = inherited | set(ev.get("handlers", []))
                if t in ("read", "write"):
                    sid = self.state_ids.get(ev["name"])
                    if sid:
                        access.append({"state_id": sid, "mode": t, "ctx_id": ctx_id, "locks": [self.lock_ids[x] for x in held if x in self.lock_ids],
                                       "file": f["file"], "line": ev["line"], "in_test": bool(ev.get("in_test")),
                                       "init_phase": init_fn or (is_cli and not spawned_yet[0]), "function": f["name"]})
                elif t == "lock":
                    lid = ev["name"]
                    for hl in held:
                        if hl != lid and hl in self.lock_ids and lid in self.lock_ids:
                            lock_edges.append({"from": self.lock_ids[hl], "to": self.lock_ids[lid], "file": f["file"], "line": ev["line"]})
                    held.append(lid)
                    if lid in self.lock_ids:
                        lock_seq.append(self.lock_ids[lid])
                elif t == "unlock":
                    if ev["name"] in held:
                        idx = len(held) - 1 - held[::-1].index(ev["name"])
                        held.pop(idx)
                elif t == "call":
                    callee = ev["name"]
                    if callee in self.funcs and callee not in stack and depth < MAX_DEPTH:
                        walk(callee, depth + 1, h, stack + (callee,))
                    elif callee in self.funcs:
                        gap("recursive_call" if callee in stack else "depth_limit", ev, f)
                elif t == "ext":
                    flang = self.func_lang.get(q, lang)
                    handled, unhandled = self._resolve_faults(flang, ev, h)
                    cat = self.ext_catalog.setdefault(ev["stub"], {"ext_id": f"EXT-{len(self.ext_catalog) + 1:02d}", "name": ev["stub"],
                                                                   "lang": flang, "category": ev.get("category", ""), "call_sites": []})
                    site = f"{f['file']}:{ev['line']}"
                    if site not in cat["call_sites"]:
                        cat["call_sites"].append(site)
                    exts.append({"ext_id": cat["ext_id"], "name": ev["name"], "stub": ev["stub"], "category": ev.get("category", ""),
                                 "file": f["file"], "line": ev["line"], "function": f["name"],
                                 "handled_faults": handled, "unhandled_faults": unhandled})
                elif t == "open":
                    res_ops.append({"op": "open", "kind": ev.get("kind", "file"), "call": ev.get("call", ""), "var": ev.get("var"),
                                    "file": f["file"], "line": ev["line"], "function": f["name"], "managed": bool(ev.get("managed")),
                                    "leak": bool(ev.get("leak")), "leak_lines": ev.get("leak_lines", [])})
                elif t == "close":
                    res_ops.append({"op": "close", "kind": ev.get("kind", "file"), "call": ev.get("call", ""), "var": ev.get("var"),
                                    "file": f["file"], "line": ev["line"], "function": f["name"]})
                elif t == "spawn":
                    spawned_yet[0] = True
                    spawns.append({"_target": ev["target"], "kind": ev.get("kind", "thread"), "file": f["file"], "line": ev["line"]})
                elif t == "blind":
                    key = (f["file"], ev["line"], ev["kind"])
                    if key not in self.blind_index:
                        self.blind_index[key] = {"kind": ev["kind"], "symbol": ev.get("symbol", ""), "reason": ev["reason"],
                                                 "source_span": span(f["file"], ev["line"]), "ast_hash": text_hash(f"{key}"),
                                                 "tr_ids": [], "candidates": ev.get("candidates", []), "_key": key}
                    if tr_id not in self.blind_index[key]["tr_ids"]:
                        self.blind_index[key]["tr_ids"].append(tr_id)
                    blind_keys.add(key)
                elif t == "widget":
                    widgets.append(ev["control"])
                elif t == "const":
                    if ev["name"] in self.budget_ids:
                        consts.append(self.budget_ids[ev["name"]])

        walk(entry, 0, set(), (entry,))

        # contexts touched (spawn targets are their own ports / contexts)
        reads = sorted({a["state_id"] for a in access if a["mode"] == "read"})
        writes = sorted({a["state_id"] for a in access if a["mode"] == "write"})
        ctrl_to_port = {p.get("_control_key"): p["port_id"] for p in self.ports if p.get("_control_key")}
        widget_ports = sorted({ctrl_to_port[c] for c in widgets if c in ctrl_to_port})
        idx = port.get("clone_index")
        norm_toks: list[str] = []
        for q in chain:
            norm_toks.extend(normalize_tokens(self.funcs[q]["norm_text"], idx))
        fp = list(OrderedDict.fromkeys(t for t in norm_toks if (t[0].isalpha() or t[0] == "_") and (re.search(r"\d", t) or "$N" in t)))
        ef = self.funcs[entry]
        return {
            "tr_id": tr_id,
            "trigger_port": port["port_id"],
            "entry_symbol": entry,
            "call_chain": chain,
            "exec_contexts": [ctx_id],
            "read_set": reads,
            "write_set": writes,
            "state_access": access,
            "test_reads": sorted({a["state_id"] for a in access if a["in_test"] and not a["init_phase"]}),
            "lock_sequence": lock_seq,
            "lock_edges": lock_edges,
            "resource_ops": res_ops,
            "branches": branches,
            "external_invocations": exts,
            "spawns": spawns,
            "widget_reads": widget_ports,
            "budget_refs": sorted(set(consts)),
            "entry_is_noop": bool(ef.get("is_noop")),
            "normalized_subtree_hash": text_hash(" ".join(norm_toks)),
            "clone_fingerprint": fp,
            "source_span": span(ef["file"], ef["start"], ef["end"]),
            "ast_hash": text_hash("|".join(self.funcs[q]["ast_hash"] for q in chain)),
            "_blind_keys": blind_keys,
        }

    # ------------------------------------------------------------------
    def _meta(self, ports: list, transitions: list) -> dict:
        sym = {"functions": set(), "classes": set(), "files": set(), "states": set(), "objects": set(), "others": set()}
        for m in self.models:
            for k in ("functions", "classes", "files", "others"):
                sym[k] |= set(m["symbols"].get(k, []))
            for q, f in m["functions"].items():
                sym["functions"].add(f["name"])
            for s in m["states"]:
                sym["states"].add(s)
                sym["states"].add(re.split(r"[.:]", s)[-1])
            sym["others"] |= set(m["locks"].keys())
            sym["others"] |= {b["name"] for b in m["budgets"]}
        for p in ports:
            if p["visual_anchor"].get("object_name"):
                sym["objects"].add(p["visual_anchor"]["object_name"])
        commit = None
        head = self.target / ".git" / "HEAD"
        try:
            if head.exists():
                ref = head.read_text().strip()
                if ref.startswith("ref:"):
                    rp = self.target / ".git" / ref.split(" ", 1)[1]
                    commit = rp.read_text().strip() if rp.exists() else None
                else:
                    commit = ref
        except OSError:
            commit = None
        files_total = sum(m["files_total"] for m in self.models)
        files_parsed = sum(m["files_parsed"] for m in self.models)
        bound = sum(1 for p in ports if p["status"] == "bound")
        return {
            "target_path": str(self.target.resolve()),
            "languages": [m["lang"] for m in self.models],
            "frameworks": sorted({fw for m in self.models for fw in m["frameworks"]}),
            "parser_backends": {m["lang"]: m.get("parser_backend", "builtin") for m in self.models},
            "detection": self.detection,
            "git_commit": commit,
            "extracted_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "coverage": {
                "files_total": files_total, "files_parsed": files_parsed,
                "file_parse_rate": round(files_parsed / files_total, 4) if files_total else 1.0,
                "functions": len(self.funcs), "ports": len(ports), "ports_bound": bound,
                "transitions": len(transitions),
                "functions_reached": len({q for t in transitions for q in t["call_chain"]}),
                "parse_errors": [e for m in self.models for e in m["parse_errors"]],
            },
            "symbol_table": {k: sorted(v) for k, v in sym.items()},
        }


def merge_symbols(model: dict, **kw: Any) -> None:
    for k, v in kw.items():
        model["symbols"].setdefault(k, [])
        for x in v:
            if x not in model["symbols"][k]:
                model["symbols"][k].append(x)


def extract_project(target: str | Path, out_dir: str | Path | None = None, excludes: list[str] | None = None) -> tuple[dict, dict]:
    from slean import common
    from slean.extractors.detector import detect
    from slean.schema import validate_facts, validate_manifest

    target = Path(target)
    common.EXTRA_EXCLUDES[:] = [(target / e) if not Path(e).is_absolute() else Path(e) for e in (excludes or [])]
    try:
        det = detect(target, exclude=Path(out_dir) if out_dir else None)
        models = []
        for lang in det["languages"]:
            if lang == "python":
                from slean.extractors.python_ext import extract_python as fn
            elif lang == "c":
                from slean.extractors.c_ext import extract_c as fn
            elif lang == "matlab":
                from slean.extractors.matlab_ext import extract_matlab as fn
            else:
                continue
            models.append(fn(target, exclude=Path(out_dir) if out_dir else None))
        from slean.checks import enrich
        builder = FactsBuilder(target, models, det)
        facts, manifest = builder.build()
        enrich(target, out_dir, facts, builder.funcs)
        facts["meta"]["excluded_paths"] = [str(e) for e in excludes or []]
    finally:
        common.EXTRA_EXCLUDES[:] = []
    validate_facts(facts)
    validate_manifest(manifest, facts)
    return facts, manifest
