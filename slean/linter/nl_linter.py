"""Step-3 hard gate for the natural-language feature catalogue (features_nl.md).

Checks (all deterministic, any error => exit code 1):
  LEAK              a real source identifier (function / class / state / widget object name /
                    lock / budget constant / file name) appears in the prose
  CODE_SYNTAX       code-like syntax in the prose (backticks, self./app./handles., foo(), ==, #include ...)
  FAKE_ID           a [XX-NN] code that is not registered in ui_manifest.json / facts.json
  MISSING_FEATURE   a feature_id of verified_features.json is not covered by any section
  UNKNOWN_FEATURE / UNKNOWN_BUG / UNKNOWN_TR / PORT_MISMATCH   metadata refers to non-existent / wrong ids
  MISSING_BUG       a bug attached to a covered feature is not listed in the section metadata
  UNDISCLOSED_BUG   the section prose does not plainly disclose a listed bug (category keywords)
  STATUS_MISMATCH / MISSING_STATUS_TAG   verification status not stated faithfully
  MISSING_PORT_REF  a covered port's [XX-NN] code does not appear in its section
  CLONE_COLLAPSE_INVALID   an anomalous clone channel was folded into a "symmetric" summary
  UNDISCLOSED_BLIND_SPOT   a feature touching a static-analysis blind spot does not say so
  MISSING_GLOBAL_BUG       a bug attached to no port is not disclosed in a `global` section

Section metadata format (HTML comment, invisible when rendered):
  <!-- slean: feature=F-0003; ports=M-03; tr=TR-0003; bugs=BUG-0007,BUG-0010; status=IMPLEMENTED_WITH_RISKS -->
  <!-- slean: global; bugs=BUG-0012 -->
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from slean.common import BRACKET_ID_RE, STATUS_TAG, out_path, read_json

META_RE = re.compile(r"<!--\s*slean:\s*(.*?)\s*-->", re.S)
COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
IDENT_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z_][A-Za-z0-9_]*(?![A-Za-z0-9_])")
FILE_RE = re.compile(r"\b[\w\-]+\.(py|pyw|c|h|cpp|hpp|m|mlapp|ui|fig|mat)\b")
CODE_PATTERNS = [
    (re.compile(r"`"), "backtick / inline code"),
    (re.compile(r"\b(self|app|handles|this)\.[A-Za-z_]"), "object member access"),
    (re.compile(r"\b[A-Za-z_][A-Za-z0-9_]*\s*\(\s*\)"), "function call syntax"),
    (re.compile(r"[A-Za-z0-9_\]\)]\s*(==|!=|&&|\|\||\+=|-=|::)\s*[A-Za-z0-9_\(\[]"), "operator expression"),
    (re.compile(r"#\s*include|\bdef\s+\w+\s*\(|\breturn\s+\w+\s*;|\bimport\s+[A-Za-z_]"), "source statement"),
]
DISCLOSURE = {
    "dead_port": ["未绑定", "没有任何反应", "无响应", "不起作用", "没有反应"],
    "unresolved_slot": ["断链", "不存在", "找不到"],
    "noop_body": ["空实现", "什么也不做", "不执行任何动作", "没有任何实际动作"],
    "write_only_state": ["从未被读取", "不会产生任何", "不会生效", "失效"],
    "clone_mismatch": ["错绑", "串用", "误用", "不一致"],
    "deadlock_cycle": ["死锁", "卡死", "互相等待"],
    "data_race": ["竞态", "无保护", "同时读写"],
    "interaction_conflict": ["中途", "交互冲突", "冲突", "干扰"],
    "unhandled_fault": ["未处理", "未捕获", "崩溃"],
    "silent_except": ["静默", "吞掉", "不提示", "没有任何提示", "不会给出任何提示"],
    "resource_leak": ["泄漏", "未关闭", "未释放"],
    "budget_violation": ["预算", "容量不足", "超出", "不合理"],
    "silent_early_return": ["直接返回", "提前结束", "静默退出", "不给出任何提示"],
}
BLIND_WORDS = ["盲区", "无法静态确认", "无法静态分析", "动态调用"]

COMMON_WORDS = set("""
a an the and or not no yes of to in on at by for from with as is are be was were it this that these those
main start stop run save load open close reset export import data value values status state config settings setting
file files path name names text button buttons window dialog menu tool help about ok cancel apply exit quit
input output read write error errors info warn warning debug test tests list item items set get update new old
time timer delay timeout size count max min mode type format color theme gain scale level image images frame frames
channel channels plot view show hide enable disable clear init begin end next prev back home edit copy paste cut
log report result results script command commands process run running stop stopped busy ready idle done true false
none null void int char float double string bool byte bytes buffer buffers table chart graph panel tab page sample
samples rate fps id key keys user users device port ports serial network socket server client host local remote
cpu gpu ram usb uart spi visa tcp udp http https json xml csv yaml ini txt png jpg tiff raw bmp pdf html csv
camera capture record playback live preview acquire acquisition calibration calib filter mask roi zoom pan
""".split())


@dataclass
class LintResult:
    errors: list[dict] = field(default_factory=list)
    warnings: list[dict] = field(default_factory=list)
    stats: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.errors

    def err(self, code: str, msg: str, line: int | None = None, **kw) -> None:
        d = {"code": code, "line": line, "message": msg}
        d.update(kw)
        self.errors.append(d)

    def to_text(self) -> str:
        lines = [f"nl_linter: {'PASS' if self.ok else 'FAIL'}  errors={len(self.errors)} warnings={len(self.warnings)}  {json.dumps(self.stats, ensure_ascii=False)}"]
        for e in self.errors:
            loc = f"L{e['line']}" if e.get("line") else "-"
            lines.append(f"  [{e['code']}] {loc}: {e['message']}")
        for w in self.warnings:
            lines.append(f"  (warn) {w['message']}")
        return "\n".join(lines)


def _is_identifier_like(tok: str) -> bool:
    if len(tok) < 3 and not re.search(r"\d|_", tok):
        return False
    if tok.lower() in COMMON_WORDS and tok == tok.lower():
        return False
    if tok.lower() in COMMON_WORDS and re.fullmatch(r"[A-Z][a-z]+", tok):
        return False  # "Save", "Start" are ordinary words, not leaked identifiers
    return True


def forbidden_dictionary(facts: dict) -> set[str]:
    sym = facts["meta"].get("symbol_table", {})
    raw: set[str] = set()
    for k in ("functions", "classes", "states", "objects", "others"):
        raw |= set(sym.get(k, []))
    for f in sym.get("files", []):
        raw.add(f)
        stem = f.rsplit(".", 1)[0]
        if stem.lower() not in COMMON_WORDS:
            raw.add(stem)
    for p in facts["ports"]:
        if p.get("entry_symbol"):
            raw |= set(re.split(r"[.>:]", p["entry_symbol"]))
        if p["visual_anchor"].get("object_name"):
            raw.add(p["visual_anchor"]["object_name"])
    for s in facts["states"]:
        raw |= set(re.split(r"[.:]", s["name"]))
    for t in facts["transitions"]:
        for q in t["call_chain"]:
            raw |= set(re.split(r"[.>:]", q))
    for l in facts["concurrency"]["locks"]:
        raw |= set(re.split(r"[.:]", l["name"]))
    for b in facts["externals"]["budgets"]:
        raw.add(b["name"])
    # words the end user actually sees (button captions, CLI sub-command names) are user vocabulary,
    # not code jargon, even when a function happens to share the spelling
    visible = set()
    for p in facts["ports"]:
        visible |= set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", p["visual_anchor"].get("text") or ""))
    raw -= visible
    out = set()
    for tok in raw:
        tok = tok.strip()
        if not tok or not re.fullmatch(r"[A-Za-z_][\w.\-]*", tok):
            continue
        if "." in tok or "-" in tok:  # file names: checked via FILE_RE and stems
            out.add(tok)
            continue
        if tok.startswith("__") and tok.endswith("__") and tok not in ("__init__", "__main__"):
            continue
        if _is_identifier_like(tok):
            out.add(tok)
    return out


def parse_sections(text: str) -> tuple[list[dict], list[str]]:
    lines = text.split("\n")
    sections: list[dict] = []
    cur = None
    preamble: list[str] = []
    for i, line in enumerate(lines, 1):
        for m in META_RE.finditer(line):
            meta = {}
            flags = set()
            for part in m.group(1).split(";"):
                part = part.strip()
                if not part:
                    continue
                if "=" in part:
                    k, v = part.split("=", 1)
                    meta[k.strip()] = [x.strip() for x in v.split(",") if x.strip()]
                else:
                    flags.add(part)
            # the heading line right above the metadata belongs to the section
            start_line = i
            if cur is not None and cur["body"] and cur["body"][-1][1].lstrip().startswith("#"):
                head = cur["body"].pop()
                start_line = head[0]
                pre_head = [head]
            else:
                pre_head = []
                if cur is None and preamble and preamble[-1].lstrip().startswith("#"):
                    pre_head = [(i - 1, preamble.pop())]
                    start_line = i - 1
            cur = {"meta": meta, "flags": flags, "line": start_line, "body": pre_head}
            sections.append(cur)
        clean = COMMENT_RE.sub(lambda mm: " " * len(mm.group(0)), line)
        if cur is None:
            preamble.append(clean)
        else:
            cur["body"].append((i, clean))
    return sections, preamble


def lint(out_dir: str | Path, nl_file: str | Path | None = None) -> LintResult:
    out_dir = Path(out_dir)
    facts = read_json(out_path(out_dir, "facts"))
    verified = read_json(out_path(out_dir, "verified"))
    bugs = {b["bug_id"]: b for b in read_json(out_path(out_dir, "bugs"))["bugs"]}
    manifest = read_json(out_path(out_dir, "manifest"))
    path = Path(nl_file) if nl_file else out_path(out_dir, "nl")
    res = LintResult()
    if not path.exists():
        res.err("NO_FILE", f"{path} does not exist")
        return res
    text = path.read_text(encoding="utf-8")
    registry = set(manifest["id_registry"]) | {p["port_id"] for p in facts["ports"]}
    other_ids = {f["feature_id"] for f in verified["features"]} | set(bugs) | {t["tr_id"] for t in facts["transitions"]} | {b["bs_id"] for b in facts["blind_spots"]}
    features = {f["feature_id"]: f for f in verified["features"]}
    trs = {t["tr_id"] for t in facts["transitions"]}
    forbidden = forbidden_dictionary(facts)
    forbidden_lower = {t.lower(): t for t in forbidden if "_" in t or re.search(r"[a-z][A-Z]", t)}

    # ---------------- leak / syntax / fake id scan (prose only, metadata comments blanked)
    in_comment = False
    for i, line in enumerate(text.split("\n"), 1):
        clean = COMMENT_RE.sub(lambda m: " " * len(m.group(0)), line)
        if "<!--" in clean:
            in_comment = True
            clean = clean[:clean.index("<!--")]
        elif in_comment:
            if "-->" in clean:
                in_comment = False
                clean = clean[clean.index("-->") + 3:]
            else:
                continue
        scan = BRACKET_ID_RE.sub(" ", clean)
        for m in FILE_RE.finditer(scan):
            res.err("LEAK", f"file name '{m.group(0)}' leaked into prose", i, token=m.group(0))
        for m in IDENT_RE.finditer(scan):
            tok = m.group(0)
            if tok in forbidden or forbidden_lower.get(tok.lower()) and len(tok) > 3:
                res.err("LEAK", f"source identifier '{tok}' leaked into prose", i, token=tok)
        for rx, what in CODE_PATTERNS:
            mm = rx.search(scan)
            if mm:
                res.err("CODE_SYNTAX", f"code syntax ({what}): '{mm.group(0).strip()}'", i, token=mm.group(0))
        for m in BRACKET_ID_RE.finditer(clean):
            code = f"{m.group(1)}-{m.group(2)}"
            if code not in registry and code not in other_ids:
                res.err("FAKE_ID", f"[{code}] is not registered in ui_manifest.json / facts.json", i, token=code)

    # ---------------- coverage
    sections, _ = parse_sections(text)
    covered: set[str] = set()
    global_disclosed: set[str] = set()
    for sec in sections:
        body = "\n".join(b for _, b in sec["body"])
        meta = sec["meta"]
        listed_bugs = meta.get("bugs", [])
        for b in listed_bugs:
            if b not in bugs:
                res.err("UNKNOWN_BUG", f"section metadata lists unknown bug {b}", sec["line"])
        if "global" in sec["flags"]:
            for b in listed_bugs:
                if b in bugs:
                    global_disclosed.add(b)
                    _check_disclosure(res, bugs[b], body, sec["line"])
            continue
        fids = meta.get("feature", [])
        if not fids:
            res.err("BAD_META", "section metadata without feature=...", sec["line"])
            continue
        unknown = [f for f in fids if f not in features]
        for f in unknown:
            res.err("UNKNOWN_FEATURE", f"section metadata lists unknown feature {f}", sec["line"])
        fs = [features[f] for f in fids if f in features]
        if not fs:
            continue
        covered |= {f["feature_id"] for f in fs}
        ports_listed = meta.get("ports", [])
        expected_ports = {f["port_id"] for f in fs}
        for p in ports_listed:
            if p not in expected_ports:
                res.err("PORT_MISMATCH", f"ports={p} does not belong to features {fids}", sec["line"])
        for t in meta.get("tr", []):
            if t not in trs:
                res.err("UNKNOWN_TR", f"tr={t} does not exist", sec["line"])
            elif not any(t in f["tr_ids"] for f in fs):
                res.err("PORT_MISMATCH", f"tr={t} does not belong to features {fids}", sec["line"])
        required = sorted({b for f in fs for b in f["bug_ids"]})
        missing = [b for b in required if b not in listed_bugs]
        if missing:
            res.err("MISSING_BUG", f"features {fids} omit bug(s) {missing} in metadata (defects must not be hidden)", sec["line"], missing=missing)
        statuses = {f["status"] for f in fs}
        meta_status = (meta.get("status") or [None])[0]
        if len(statuses) > 1:
            res.err("STATUS_MISMATCH", f"one section mixes statuses {sorted(statuses)}", sec["line"])
        st = next(iter(statuses))
        if meta_status and meta_status != st:
            res.err("STATUS_MISMATCH", f"metadata status {meta_status} != verified status {st}", sec["line"])
        if STATUS_TAG[st] not in body:
            res.err("MISSING_STATUS_TAG", f"section for {fids} must state {STATUS_TAG[st]}", sec["line"])
        for p in expected_ports:
            if f"[{p}]" not in body:
                res.err("MISSING_PORT_REF", f"section must reference [{p}] in its prose", sec["line"])
        if len(fs) > 1:
            groups = {f.get("clone_group") for f in fs}
            if None in groups or len(groups) > 1:
                res.err("CLONE_COLLAPSE_INVALID", f"features {fids} are not one clone group and cannot share a section", sec["line"])
            if any(bugs[b]["category"] == "clone_mismatch" for f in fs for b in f["bug_ids"] if b in bugs):
                res.err("CLONE_COLLAPSE_INVALID", "an anomalous clone channel must be expanded in its own section", sec["line"])
        for b in listed_bugs:
            if b in bugs:
                _check_disclosure(res, bugs[b], body, sec["line"])
        if any(f["blind_spot_ids"] for f in fs) and not any(w in body for w in BLIND_WORDS):
            res.err("UNDISCLOSED_BLIND_SPOT", f"features {fids} reach static-analysis blind spots; prose must say so ({'/'.join(BLIND_WORDS)})", sec["line"])
    for fid in features:
        if fid not in covered:
            res.err("MISSING_FEATURE", f"{fid} ({features[fid]['port_id']}) is not described", None)
    for b in verified.get("global_bug_ids", []):
        if b not in global_disclosed:
            res.err("MISSING_GLOBAL_BUG", f"{b} is attached to no port and must be disclosed in a `<!-- slean: global; bugs=... -->` section")
    res.stats = {"sections": len(sections), "features_total": len(features), "features_covered": len(covered & set(features)),
                 "bugs_total": len(bugs), "forbidden_identifiers": len(forbidden)}
    return res


def _check_disclosure(res: LintResult, bug: dict, body: str, line: int) -> None:
    words = DISCLOSURE.get(bug["category"], [])
    if words and not any(w in body for w in words):
        res.err("UNDISCLOSED_BUG", f"{bug['bug_id']} ({bug['category']}) is listed but not plainly disclosed; prose needs one of {words}", line,
                bug_id=bug["bug_id"])
