"""Numeric / resource budget checks.

Built-in deterministic rules over budgets extracted from source & config:
  * timeouts / periods / intervals / delays must be > 0
  * sizes / lengths / counts / capacities / rates / frequencies must be > 0
  * a buffer capacity must be >= the per-frame / per-packet size it receives
Optional user constraints (constraints.yaml in the target root or passed with
--constraints) are inequalities over budget names, e.g. "FRAME_BUF_SIZE >= FRAME_BYTES".
Known symbols are evaluated with a safe AST evaluator; when a constraint mentions
unknown symbols and z3 is installed, satisfiability of the whole system is checked.
"""
from __future__ import annotations

import ast
import operator
import re
from pathlib import Path

from slean.common import load_yaml

TIME_RE = re.compile(r"TIMEOUT|PERIOD|INTERVAL|DELAY|_MS$|_S$|_SEC", re.I)
POS_RE = re.compile(r"SIZE|LEN|COUNT|CAPACITY|RATE|FPS|FREQ|DEPTH|MAX_|_MAX|LIMIT|NUM_|SAMPLES", re.I)
BUF_RE = re.compile(r"BUF", re.I)
FRAME_RE = re.compile(r"FRAME|PACKET|PKT|CHUNK|BLOCK|SAMPLE", re.I)
BYTES_RE = re.compile(r"SIZE|BYTES|LEN", re.I)

OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
       ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod, ast.Pow: operator.pow, ast.USub: operator.neg}
CMP = {ast.Lt: operator.lt, ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge, ast.Eq: operator.eq, ast.NotEq: operator.ne}


def _eval(node, env):
    if isinstance(node, ast.Expression):
        return _eval(node.body, env)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return node.value
    if isinstance(node, ast.Name):
        if node.id not in env:
            raise KeyError(node.id)
        return env[node.id]
    if isinstance(node, ast.BinOp) and type(node.op) in OPS:
        return OPS[type(node.op)](_eval(node.left, env), _eval(node.right, env))
    if isinstance(node, ast.UnaryOp) and type(node.op) in OPS:
        return OPS[type(node.op)](_eval(node.operand, env))
    if isinstance(node, ast.Compare):
        left = _eval(node.left, env)
        for op, comp in zip(node.ops, node.comparators):
            right = _eval(comp, env)
            if not CMP[type(op)](left, right):
                return False
            left = right
        return True
    if isinstance(node, ast.BoolOp):
        vals = [_eval(v, env) for v in node.values]
        return all(vals) if isinstance(node.op, ast.And) else any(vals)
    raise ValueError(f"unsupported expression element {type(node).__name__}")


def _z3_check(exprs: list[str], env: dict) -> bool | None:
    try:
        import z3  # type: ignore
    except ImportError:
        return None
    syms = {}

    def conv(node):
        if isinstance(node, ast.Expression):
            return conv(node.body)
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            if node.id in env:
                return env[node.id]
            return syms.setdefault(node.id, z3.Real(node.id))
        if isinstance(node, ast.BinOp):
            return OPS[type(node.op)](conv(node.left), conv(node.right))
        if isinstance(node, ast.UnaryOp):
            return -conv(node.operand)
        if isinstance(node, ast.Compare):
            parts, left = [], conv(node.left)
            for op, c in zip(node.ops, node.comparators):
                r = conv(c)
                parts.append(CMP[type(op)](left, r))
                left = r
            return z3.And(*parts)
        raise ValueError("unsupported")

    s = z3.Solver()
    for e in exprs:
        s.add(conv(ast.parse(e, mode="eval")))
    return s.check() == z3.sat


def check_budgets(facts: dict, constraints_file: str | Path | None = None) -> list[dict]:
    budgets = facts["externals"]["budgets"]
    env = {b["name"]: b["value"] for b in budgets if isinstance(b["value"], (int, float))}
    by_name = {b["name"]: b for b in budgets}
    out = []
    for b in budgets:
        v, n = b["value"], b["name"]
        if not isinstance(v, (int, float)):
            continue
        # A name ending in _COUNT that is a running counter / statistic (not a capacity) is
        # legitimately allowed to start at 0: it is the "0 items so far" initial value.
        if re.search(r"COUNT$", n) and not re.search(r"(MAX|LIMIT|CAPACITY|DEPTH|SIZE).*COUNT", n):
            continue
        if TIME_RE.search(n) and v <= 0:
            out.append({"rule": "non_positive_time", "budget_ids": [b["budget_id"]], "names": [n], "values": [v],
                        "detail": f"{n} = {v} <= 0", "detail_zh": f"超时/周期类参数取值为 {v}，小于等于 0，等待或轮询逻辑会立即失效或忙等"})
        elif POS_RE.search(n) and v <= 0:
            out.append({"rule": "non_positive_size", "budget_ids": [b["budget_id"]], "names": [n], "values": [v],
                        "detail": f"{n} = {v} <= 0", "detail_zh": f"容量/数量类参数取值为 {v}，小于等于 0，相关功能无法正常工作"})
    bufs = [b for b in budgets if BUF_RE.search(b["name"]) and isinstance(b["value"], (int, float))]
    frames = [b for b in budgets if FRAME_RE.search(b["name"]) and BYTES_RE.search(b["name"]) and not BUF_RE.search(b["name"])
              and isinstance(b["value"], (int, float))]
    for bb in bufs:
        for fb in frames:
            if bb["value"] < fb["value"]:
                out.append({"rule": "buffer_smaller_than_frame", "budget_ids": [bb["budget_id"], fb["budget_id"]],
                            "names": [bb["name"], fb["name"]], "values": [bb["value"], fb["value"]],
                            "detail": f"{bb['name']} ({bb['value']}) < {fb['name']} ({fb['value']})",
                            "detail_zh": f"缓冲区容量（{bb['value']}）小于单帧/单包数据量（{fb['value']}），数据会被截断或越界"})
    # user constraints
    cfile = Path(constraints_file) if constraints_file else Path(facts["meta"]["target_path"]) / "constraints.yaml"
    if cfile.exists():
        data = load_yaml(cfile) or {}
        exprs = [str(x) for x in (data.get("constraints") or [])]
        unknown = []
        for i, e in enumerate(exprs, 1):
            try:
                ok = _eval(ast.parse(e, mode="eval"), env)
            except KeyError:
                unknown.append(e)
                continue
            except (ValueError, SyntaxError, ZeroDivisionError) as exc:
                out.append({"rule": "constraint_error", "budget_ids": [], "names": [], "values": [], "detail": f"constraint #{i} '{e}' invalid: {exc}",
                            "detail_zh": f"第 {i} 条用户约束无法解析"})
                continue
            if ok is False:
                names = [n for n in re.findall(r"[A-Za-z_]\w*", e) if n in by_name]
                if any(o["rule"] == "buffer_smaller_than_frame" and set(o["names"]) == set(names) for o in out):
                    continue  # already reported by the built-in rule
                out.append({"rule": "user_constraint", "budget_ids": [by_name[n]["budget_id"] for n in names], "names": names,
                            "values": [env[n] for n in names], "detail": f"constraint #{i} violated: {e}",
                            "detail_zh": f"第 {i} 条用户约束不满足（当前取值：{'、'.join(str(env[n]) for n in names)}）"})
        if unknown:
            sat = _z3_check(unknown, env)
            if sat is False:
                out.append({"rule": "user_constraint_unsat", "budget_ids": [], "names": [], "values": [],
                            "detail": f"constraints with unknown symbols are unsatisfiable: {unknown}",
                            "detail_zh": "包含未知参数的用户约束组互相矛盾，无论如何取值都无法同时满足"})
    return out
