"""Offline query engine over 04_query_index/index.json (CLI + Python API).

Dimensions:
  * keyword / semantic-ish matching: BM25 over English words + CJK unigrams/bigrams, with a small
    bilingual synonym table (no LLM, no network);
  * exact code lookup: any [M-35] / S-05 / CLI-01 in the question pins that feature first;
  * intent boosts: "没反应/不起作用/doesn't work" -> broken features, "风险/risk" -> risky ones,
    "崩溃/crash" -> unhandled faults, deadlocks, leaks;
  * bidirectional impact chain: "改了 [S-05] 会影响哪些功能？" -> states written by S-05 -> every
    downstream feature reading them (+ conflicts / races on those states); upstream writers too.
"""
from __future__ import annotations

import re
from pathlib import Path

from slean.common import STATUS_ZH, out_path, read_json
from slean.query.index_builder import tokenize

CODE_RE = re.compile(r"\b(M|S|D|W|T|CLI|CB|ISR)-(\d{1,3})\b", re.I)
IMPACT_RE = re.compile(r"影响|改了|修改|改变|变更|调整|依赖|波及|连带|affect|impact|change|depend|modif", re.I)
BROKEN_RE = re.compile(r"没起作用|不起作用|没反应|无反应|没有反应|不工作|没用|无效|坏了|不能用|失效|没实现|未实现|点了没|broken|not work|doesn'?t work|dead|does nothing|no effect|useless", re.I)
RISK_RE = re.compile(r"风险|隐患|危险|不安全|risk|unsafe|danger", re.I)
CRASH_RE = re.compile(r"崩溃|闪退|卡死|死锁|挂掉|报错|异常|crash|hang|freeze|deadlock|exception|error", re.I)
OK_RE = re.compile(r"正常|成功|可用|works|working fine|ok\b", re.I)
SYNONYMS = [
    (re.compile(r"保存|存盘|存储|save|store", re.I), "保存 save 存储 写入 文件"),
    (re.compile(r"导出|export", re.I), "导出 export 报告"),
    (re.compile(r"按钮|button", re.I), "按钮 button"),
    (re.compile(r"设置|配置|参数|setting|config|option|parameter", re.I), "设置 setting 参数 配置"),
    (re.compile(r"采集|获取|acquire|acquisition|capture", re.I), "采集 acquisition 后台 任务"),
    (re.compile(r"格式|format", re.I), "格式 format"),
    (re.compile(r"通道|channel", re.I), "通道 channel"),
    (re.compile(r"线程|并发|thread|concurren", re.I), "线程 thread 竞态 后台"),
    (re.compile(r"文件|file", re.I), "文件 file 磁盘"),
    (re.compile(r"脚本|script", re.I), "脚本 script"),
    (re.compile(r"开始|启动|start", re.I), "开始 启动 start"),
    (re.compile(r"停止|stop", re.I), "停止 stop"),
]


class SearchEngine:
    def __init__(self, out_dir: str | Path):
        self.out_dir = Path(out_dir)
        self.ix = read_json(out_path(self.out_dir, "index"))
        self.docs = {d["doc_id"]: d for d in self.ix["docs"]}

    def _bm25(self, qtoks: list[str], d: dict) -> float:
        k1, b = self.ix["meta"]["bm25"]["k1"], self.ix["meta"]["bm25"]["b"]
        avgdl = self.ix["avgdl"] or 1
        s = 0.0
        for t in qtoks:
            tf = d["tf"].get(t)
            if not tf:
                continue
            idf = self.ix["idf"].get(t, 0.0)
            w = 1.6 if len(t) >= 2 and not t.isascii() else 1.0
            s += w * idf * tf * (k1 + 1) / (tf + k1 * (1 - b + b * d["len"] / avgdl))
        return s

    def impact(self, pid: str) -> dict:
        imp = self.ix["impact"]
        st = self.ix["states"]
        writes = imp["port_writes"].get(pid, [])
        reads = imp["port_reads"].get(pid, [])
        down: dict[str, set] = {}
        for s in writes:
            for r in imp["state_readers"].get(s, []):
                if r != pid:
                    down.setdefault(r, set()).add(s)
        for u in imp.get("widget_users", {}).get(pid, []):
            down.setdefault(u, set()).add("(direct input value)")
        up: dict[str, set] = {}
        for s in reads:
            for w in imp["state_writers"].get(s, []):
                if w != pid:
                    up.setdefault(w, set()).add(s)
        related = []
        touched = set(writes) | set(reads)
        for b in self.ix["bugs"].values():
            if pid in b["port_ids"] or (set(b.get("state_ids", [])) & touched and b["category"] in ("interaction_conflict", "data_race", "write_only_state")):
                related.append(b)

        def row(p, via):
            d = self.docs.get(self.ix["port_to_doc"].get(p, ""), {})
            return {"port_id": p, "ref_zh": d.get("ref_zh", p), "status": d.get("status"), "status_zh": d.get("status_zh"),
                    "screenshot": d.get("screenshot"), "via_states": sorted(st.get(x, x) for x in via)}

        return {
            "source_port": pid,
            "writes_states": [st.get(s, s) for s in writes],
            "reads_states": [st.get(s, s) for s in reads],
            "downstream": [row(p, v) for p, v in sorted(down.items())],
            "upstream": [row(p, v) for p, v in sorted(up.items())],
            "related_bugs": [{"bug_id": b["bug_id"], "severity": b["severity"], "category_zh": b["category_zh"], "nl_hint_zh": b["nl_hint_zh"],
                              "counterexample": b["counterexample"]} for b in related],
        }

    def search(self, question: str, top_k: int = 8) -> dict:
        q = question
        expanded = q
        for rx, extra in SYNONYMS:
            if rx.search(q):
                expanded += " " + extra
        broken, risk, crash = bool(BROKEN_RE.search(q)), bool(RISK_RE.search(q)), bool(CRASH_RE.search(q))
        if broken:
            expanded += " 尝试实现但未成功 未绑定 空实现 失效 broken dead"
        if crash:
            expanded += " 未处理 异常 崩溃 死锁 卡死 泄漏"
        qtoks = tokenize(expanded)
        codes = [f"{m.group(1).upper()}-{int(m.group(2)):02d}" for m in CODE_RE.finditer(q)]
        scored = []
        for d in self.docs.values():
            s = self._bm25(qtoks, d)
            if d["port_id"] in codes:
                s += 100.0
            if broken and d["status"] == "BROKEN_OR_INCOMPLETE":
                s += 8.0
            if risk and d["status"] == "IMPLEMENTED_WITH_RISKS":
                s += 5.0
            if crash and any(self.ix["bugs"][b]["category"] in ("unhandled_fault", "deadlock_cycle", "resource_leak") for b in d["bug_ids"]):
                s += 6.0
            if OK_RE.search(q) and not broken and d["status"] == "VERIFIED_OK":
                s += 2.0
            if s > 0:
                scored.append((s, d))
        scored.sort(key=lambda x: (-x[0], x[1]["doc_id"]))
        hits = []
        for rank, (s, d) in enumerate(scored[:top_k], 1):
            hits.append({
                "rank": rank, "score": round(s, 3), "feature_id": d["feature_id"], "port_id": d["port_id"], "ref_zh": d["ref_zh"],
                "status": d["status"], "status_zh": d["status_zh"], "screen_id": d["screen_id"], "screenshot": d["screenshot"], "screenshot_available": d.get("screenshot_available",False),
                "effects_zh": d["effects_zh"], "blind_spot": bool(d["blind_spot_ids"]), "blind_spot_ids": d["blind_spot_ids"],
                "bugs": [{**{k: self.ix["bugs"][b].get(k) for k in ("bug_id", "severity", "category_zh", "nl_hint_zh", "counterexample", "title")},
                          "where": self.ix["bugs"][b].get("where", []),
                          "location": self.ix["bugs"][b].get("location", "")} for b in d["bug_ids"]],
                "nl_excerpt": (d.get("nl") or "")[:400],
            })
        result = {"question": question, "codes": codes, "intents": {"broken": broken, "risk": risk, "crash": crash,
                                                                    "impact": bool(IMPACT_RE.search(q) and codes)}, "hits": hits}
        if result["intents"]["impact"]:
            result["impact"] = [self.impact(c) for c in codes if c in self.ix["port_to_doc"]]
        if self.ix.get("global_bug_ids"):
            result["global_bugs"] = [self.ix["bugs"][b] for b in self.ix["global_bug_ids"]]
        return result


def format_text(res: dict) -> str:
    lines = [f"Q: {res['question']}"]
    if res["codes"]:
        lines.append(f"   exact codes: {', '.join(res['codes'])}")
    for h in res["hits"]:
        lines.append(f"#{h['rank']} {h['ref_zh']}  [{h['status_zh']}]  score={h['score']}  feature={h['feature_id']}")
        if h.get("nl_excerpt"):
            lines.append("     说明: "+h["nl_excerpt"].split("\n")[0])
        if h.get("screenshot_available"):
            lines.append(f"     截图: {h['screenshot']}")
        elif h["screenshot"]:
            lines.append("     尚无真实截图")
        lines.append(f"     效果: {'；'.join(h['effects_zh'])}")
        if h["blind_spot"]:
            lines.append("     ⚠ 静态分析盲区：部分路径无法静态确认")
        for b in h["bugs"]:
            lines.append(f"     - {b['bug_id']} {b['severity']} {b['category_zh']}: {b['nl_hint_zh']}")
            loc = b.get("location") or ""
            if not loc and b.get("where"):
                loc = "；".join(f"{w['file']}:{w['line']}" for w in b["where"][:3])
            if loc:
                lines.append(f"       位置: {loc}")
    for imp in res.get("impact", []):
        lines.append(f"== 影响链 {imp['source_port']}: 写入 {len(imp['writes_states'])} 项状态，读取 {len(imp['reads_states'])} 项状态")
        for r in imp["downstream"]:
            lines.append(f"   下游受影响: {r['ref_zh']} [{r['status_zh']}]")
        for r in imp["upstream"]:
            lines.append(f"   上游依赖:   {r['ref_zh']} [{r['status_zh']}]")
        for b in imp["related_bugs"]:
            lines.append(f"   关联缺陷: {b['bug_id']} {b['category_zh']}: {b['nl_hint_zh']}")
    for b in res.get("global_bugs", []):
        lines.append(f"项目提示 {b['bug_id']} {b['nl_hint_zh']}")
    if not res["hits"]:
        lines.append("(no deterministic hit; answer must say the verified artefacts contain no matching feature)")
    return "\n".join(lines)


def query(out_dir: str | Path, question: str, top_k: int = 8) -> dict:
    return SearchEngine(out_dir).search(question, top_k)


STATUS_ZH = STATUS_ZH
