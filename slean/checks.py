"""Supplemental static evidence. Never import or run the target."""
import ast
import ipaddress
import json
import math
import re
from pathlib import Path
from slean.common import iter_files, rel, span

LABELS = {
    "zero_divisor": "除数可能为零，计算可能中断",
    "index_range": "访问的位置超出了数据范围",
    "parse_failure": "文件解析失败，相关操作无法核查",
    "invalid_type": "参与计算的数据类型不兼容",
    "limit_exceeded": "声明的工作条件超出允许范围",
    "network_address": "设备地址格式错误或不在指定网段",
}
UNITS = {"power": "W", "pulse": "us", "bandwidth": "MB/s", "throughput": "fps",
         "compute": "ms/frame", "threads": "workers"}

def limits(root, facts):
    path = root / "slean_limits.json"
    checks = []
    facts["boundary_checks"] = checks
    if not path.exists():
        return
    items = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(items, list):
        raise ValueError("slean_limits.json 应为数组")
    ports = {p["port_id"] for p in facts["ports"]}
    for item in items:
        kind = item["kind"]
        ids = item.get("ports", [])
        if not isinstance(ids, list) or not set(ids) <= ports:
            raise ValueError("边界条件引用了未知编号")
        if kind == "ip":
            network = ipaddress.ip_network(item["network"], strict=False)
            try:
                ok = ipaddress.ip_address(str(item["value"])) in network
            except ValueError:
                ok = False
        else:
            if kind not in UNITS or item["unit"] != UNITS[kind]:
                raise ValueError(f"未知边界或单位不符 {kind}")
            lo, hi, v = item.get("min", 0), item["max"], item["value"]
            if not all(type(x) in (float, int) and math.isfinite(x) for x in (lo, hi, v)) or lo > hi:
                raise ValueError("边界必须为有限数且下限不能超过上限")
            ok = lo <= v <= hi
        checks.append(dict(spec=item, within_limits=ok))

def literal(node):
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, (ast.List, ast.Tuple)):
        return [None] * len(node.elts) if not any(isinstance(x, ast.Starred) for x in node.elts) else None
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        v = literal(node.operand)
        if type(v) in (float, int):
            return -v if isinstance(node.op, ast.USub) else v

def python_ops(source, name):
    try:
        tree = ast.parse(source, filename=name)
    except SyntaxError:
        return
    for node in ast.walk(tree):
        issue = None
        if isinstance(node, ast.BinOp):
            a, b = literal(node.left), literal(node.right)
            if isinstance(node.op, (ast.Div, ast.FloorDiv, ast.Mod)) and b == 0:
                if not (isinstance(node.op, ast.Mod) and isinstance(a, (str, bytes))):
                    issue = "zero_divisor"
            if isinstance(node.op, ast.Add) and (
                isinstance(a, (str, bytes)) and isinstance(b, (float, int)) or
                isinstance(b, (str, bytes)) and isinstance(a, (float, int))
            ):
                issue = "invalid_type"
            op = type(node.op).__name__
        elif isinstance(node, ast.Subscript):
            a, b = literal(node.value), literal(node.slice)
            if isinstance(a, (list, str, bytes)) and type(b) is int and not -len(a) <= b < len(a):
                issue = "index_range"
            op = "Subscript"
        else:
            continue
        yield node.lineno, op, ast.unparse(node)[:240], issue

def text_ops(source, matlab):
    from slean.extractors.c_ext import strip_c
    if matlab:
        source = re.sub(r"'(?:''|[^'\n])*'|%[^\n]*", " ", source)
        for match in re.finditer(r"\b(\w+)\s*=\s*\[\s*(-?\d+(?:[ ,]+-?\d+)*)\s*\]\s*;\s*(?:\w+\s*=\s*)?\1\(\s*(\d+)\s*\)", source):
            size = len(re.findall(r"-?\d+", match[2]))
            if not 1 <= int(match[3]) <= size:
                yield source.count("\n", 0, match.end()) + 1, "index", match[0][:240], "index_range"
    else:
        source = strip_c(source)
        for match in re.finditer(r"\bint\s+(\w+)\s*=\s*0\s*;\s*return\s+\d+\s*[/%%]\s*\1\s*;", source):
            yield source.count("\n", 0, match.end()) + 1, "division", match[0][:240], "zero_divisor"
    for match in re.finditer(r"(?<!/)/(?!/)\s*0(?![\w.])" if matlab else r"[/%%]\s*0(?![\w.])", source):
        yield source.count("\n", 0, match.start()) + 1, "division", match[0], "zero_divisor"

def enrich(root, out, facts, funcs):
    coverage = facts["meta"]["coverage"]
    reached = {q for t in facts["transitions"] for q in t["call_chain"]}
    coverage["unreached"] = sorted(set(funcs) - reached)
    coverage["unsupported_sources"] = []
    if not coverage["files_total"]:
        coverage["file_parse_rate"] = None
    ops = facts["operations"] = []
    limits(root, facts)
    by_file = {}
    for q, fn in funcs.items():
        by_file.setdefault(fn["file"], []).append((fn["start"], fn["end"], q))
    for path in iter_files(root, (".py",".m",".c",".h",".cpp",".cc",".hpp",".js",".ts",".tsx",".rs",".java",".go",".cs",".v",".vhd",".sv",".jsx",".cu"), exclude=out):
        name = rel(root, path)
        ext = path.suffix.lower()
        if ext not in (".py", ".m", ".c", ".h"):
            coverage["unsupported_sources"].append(name)
            continue
        try:
            src = path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError as e:
            coverage["parse_errors"].append(dict(file=name, error=str(e)))
            continue
        stream = python_ops(src, name) if ext == ".py" else text_ops(src, ext == ".m")
        for line, op, expr, issue in stream:
            owners = [(end-start, q) for start, end, q in by_file.get(name, []) if start <= line <= end]
            owner = min(owners)[1] if owners else None
            ops.append(dict(operation=op, expression=expr, issue=issue, owner=owner,
                            source_span=span(name, line)))
    coverage["missing_entries"] = not facts["ports"]
    coverage["truncated"] = sum(b["kind"] in ("depth_limit", "event_limit", "recursive_call") for b in facts["blind_spots"])
    coverage["scope_incomplete"] = bool(coverage["missing_entries"] or coverage["unsupported_sources"]
        or coverage["unreached"] or coverage["parse_errors"] or facts["blind_spots"]
        or coverage["files_parsed"] != coverage["files_total"])

def findings(facts, ix, sink):
    for op in facts.get("operations", []):
        issue = op["issue"]
        if issue:
            tids = [tid for tid,t in ix.trs.items() if op["owner"] in t["call_chain"]]
            sink.add("R10", issue, "MEDIUM", LABELS[issue], "如果执行到这一步，"+LABELS[issue]+"。",
                     ix.ports_of(tids), tids, [op["source_span"]], evidence=op)
    for err in facts["meta"]["coverage"]["parse_errors"]:
        line = re.search(r"line (\d+)", err["error"])
        sink.add("R11", "parse_failure", "HIGH", LABELS["parse_failure"], LABELS["parse_failure"],
                 [], [], [span(err["file"], int(line[1]) if line else 1)], evidence=err)
    for i, check in enumerate(facts.get("boundary_checks", [])):
        if check["within_limits"]:
            continue
        item = check["spec"]
        issue = "network_address" if item["kind"] == "ip" else "limit_exceeded"
        ids = item.get("ports", [])
        sink.add("R12", issue, "MEDIUM", LABELS[issue], LABELS[issue]+"。",
                 ids, [tid for tid,t in ix.trs.items() if t["trigger_port"] in ids],
                 [span("slean_limits.json", 1)], evidence=dict(index=i, **check))
