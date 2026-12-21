"""Build the offline hybrid retrieval index 04_query_index/index.json.

Sources: verified_features.json + bug_report.json + facts.json + ui_manifest.json + features_nl.md.
Per feature document we store a token bag (English words incl. camel/snake splits, CJK unigrams
+ bigrams) with BM25 statistics, the exact port code, status, screenshot, bugs, and the
state-level read/write graph used for bidirectional impact-chain queries.
No model or network access is needed.
"""
from __future__ import annotations

import math
import re
import time
from collections import Counter
from pathlib import Path

from slean.common import SCREEN_ZH, STATUS_ZH, out_path, read_json, write_json
from slean.linter.nl_linter import parse_sections
from slean.verifier.common import CATEGORY_EN, CATEGORY_ZH

CJK_RE = re.compile(r"[一-鿿]+")
WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9]*|\d+")
STOP_ZH = set("的了是在和与及或吗呢吧啊哪些什么怎么如何会有没请把被对这那个一")
STOP_EN = set("the a an is are be to of in on at for and or what which how does do did will would can could if it this that".split())
STATUS_EN = {"VERIFIED_OK": "verified ok works implemented success", "IMPLEMENTED_WITH_RISKS": "risk risky warning implemented with risks",
             "BROKEN_OR_INCOMPLETE": "broken incomplete failed not working dead"}
KIND_ZH = {"button": "按钮", "combobox": "下拉框 选项", "lineedit": "输入框", "textedit": "文本框", "spinbox": "数值框 参数",
           "slider": "滑块 参数", "checkbox": "复选框", "action": "菜单", "cli": "程序启动 入口", "thread_entry": "后台线程 任务",
           "callback": "回调 任务", "timer": "定时器 任务", "app_start": "程序启动 入口"}


def split_camel(tok: str) -> list[str]:
    parts = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", tok).replace("_", " ").split()
    return [p.lower() for p in parts]


def tokenize(text: str) -> list[str]:
    toks: list[str] = []
    for m in re.finditer(r"[A-Za-z_][A-Za-z0-9_]*", text or ""):
        w = m.group(0)
        low = w.lower()
        if low not in STOP_EN:
            toks.append(low)
        sub = split_camel(w)
        if len(sub) > 1:
            toks.extend(s for s in sub if s not in STOP_EN)
    for run in CJK_RE.findall(text or ""):
        chars = [c for c in run]
        toks.extend(c for c in chars if c not in STOP_ZH)
        toks.extend(run[i:i + 2] for i in range(len(run) - 1))
    return toks


def nl_sections_by_feature(nl_text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    sections, _ = parse_sections(nl_text)
    for s in sections:
        body = "\n".join(b for _, b in s["body"]).strip()
        for fid in s["meta"].get("feature", []):
            out[fid] = body
    return out


def build_index(out_dir: str | Path) -> dict:
    out_dir = Path(out_dir)
    facts = read_json(out_path(out_dir, "facts"))
    verified = read_json(out_path(out_dir, "verified"))
    bugs = {b["bug_id"]: b for b in read_json(out_path(out_dir, "bugs"))["bugs"]}
    nlp = out_path(out_dir, "nl")
    nl_map = nl_sections_by_feature(nlp.read_text(encoding="utf-8")) if nlp.exists() else {}
    ports = {p["port_id"]: p for p in facts["ports"]}
    trs = {t["tr_id"]: t for t in facts["transitions"]}
    states = {s["state_id"]: s["name"] for s in facts["states"]}

    from slean.catalog import search_copy
    copy = search_copy(out_dir)
    live = {s["screen_id"] for s in read_json(out_path(out_dir,"manifest"))["screens"]
            if s.get("render_mode")=="real_annotated" and (out_dir/s["screenshot"]).is_file()}
    docs = []
    for f in verified["features"]:
        p = ports[f["port_id"]]
        fb = [bugs[b] for b in f["bug_ids"]]
        text_parts = [copy.get(f["port_id"],""), f["port_id"], f["label"], f["ref_zh"], SCREEN_ZH.get(f["screen_category"], ""), KIND_ZH.get(f.get("kind") or "", f.get("kind") or ""),
                      STATUS_ZH[f["status"]], STATUS_EN[f["status"]], " ".join(f["effects_zh"]), nl_map.get(f["feature_id"], "")]
        for b in fb:
            text_parts += [b["nl_hint_zh"], b.get("title", ""), b.get("location", ""),
                           CATEGORY_ZH.get(b["category"], ""), CATEGORY_EN.get(b["category"], ""),
                           " ".join(b.get("counterexample", []))]
        if f["blind_spot_ids"]:
            text_parts.append("盲区 动态调用 无法静态确认 blind spot dynamic")
        code_parts = [p.get("entry_symbol") or "", p["visual_anchor"].get("object_name") or ""] + f["evidence"]["reads"] + f["evidence"]["writes"]
        toks = tokenize(" ".join(text_parts)) + tokenize(" ".join(code_parts))
        docs.append({
            "doc_id": f["feature_id"], "type": "feature", "feature_id": f["feature_id"], "port_id": f["port_id"], "label": f["label"],
            "ref_zh": f["ref_zh"], "status": f["status"], "status_zh": f["status_zh"], "screen_id": f.get("screen_id"),
            "screen_category": f["screen_category"], "screenshot": f.get("screenshot"), "screenshot_available": f.get("screen_id") in live,
            "bug_ids": f["bug_ids"], "blind_spot_ids": f["blind_spot_ids"], "effects_zh": f["effects_zh"],
            "nl": (copy.get(f["port_id"],"")+"\n"+nl_map.get(f["feature_id"], "")).strip(), "tf": dict(Counter(toks)), "len": len(toks),
        })
    # BM25 statistics
    df: Counter = Counter()
    for d in docs:
        df.update(d["tf"].keys())
    n = len(docs) or 1
    idf = {t: math.log(1 + (n - c + 0.5) / (c + 0.5)) for t, c in df.items()}
    avgdl = sum(d["len"] for d in docs) / n if docs else 0

    # impact graph (state level)
    port_writes, port_reads, readers, writers = {}, {}, {}, {}
    for t in trs.values():
        pid = t["trigger_port"]
        w = {a["state_id"] for a in t["state_access"] if a["mode"] == "write" and not a["init_phase"]}
        r = {a["state_id"] for a in t["state_access"] if a["mode"] == "read" and not a["init_phase"]}
        port_writes.setdefault(pid, set()).update(w)
        port_reads.setdefault(pid, set()).update(r)
        for s in w:
            writers.setdefault(s, set()).add(pid)
        for s in r:
            readers.setdefault(s, set()).add(pid)
    # passive inputs: the port's value flows into the features that read the widget
    widget_users: dict[str, set] = {}
    for t in trs.values():
        for wp in t.get("widget_reads", []):
            if wp != t["trigger_port"]:
                widget_users.setdefault(wp, set()).add(t["trigger_port"])
    index = {
        "meta": {"built_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "target_path": facts["meta"]["target_path"], "docs": len(docs),
                 "nl_included": bool(nl_map), "bm25": {"k1": 1.5, "b": 0.75}},
        "docs": docs, "idf": idf, "avgdl": avgdl,
        "port_to_doc": {d["port_id"]: d["doc_id"] for d in docs},
        "bugs": {b["bug_id"]: {"bug_id": b["bug_id"], "severity": b["severity"], "category": b["category"], "category_zh": CATEGORY_ZH.get(b["category"]),
                               "nl_hint_zh": b["nl_hint_zh"], "counterexample": b.get("counterexample", []), "port_ids": b["port_ids"],
                               "state_ids": b.get("state_ids", []), "title": b["title"],
                               "where": b.get("where", []), "location": b.get("location", ""),
                               "source_spans": b.get("source_spans", []), "evidence": b.get("evidence", {})} for b in bugs.values()},
        "states": states,
        "impact": {
            "port_writes": {k: sorted(v) for k, v in port_writes.items()},
            "port_reads": {k: sorted(v) for k, v in port_reads.items()},
            "state_readers": {k: sorted(v) for k, v in readers.items()},
            "state_writers": {k: sorted(v) for k, v in writers.items()},
            "widget_users": {k: sorted(v) for k, v in widget_users.items()},
        },
        "global_bug_ids": verified.get("global_bug_ids", []),
    }
    write_json(out_path(out_dir, "index"), index)
    return index
