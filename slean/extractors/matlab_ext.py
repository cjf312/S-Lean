"""MATLAB extractor: .m scripts / functions / classdef, App Designer .mlapp (OPC zip ->
matlab/document.xml -> code + component tree from createComponents), programmatic
uicontrol/uifigure GUIs and GUIDE-style `<tag>_Callback(hObject, eventdata, handles)`.

Reads/writes of app.<Property>, handles.<field>, global and persistent variables are
tracked; empty catch blocks, eval/feval/str2func blind spots, file/serial/instrument I/O
(with try/catch and fid-check awareness) are recorded.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from slean.common import iter_files, load_stubs, rel, span, text_hash
from slean.extractors.base import INIT_FN_RE, empty_model, merge_symbols, new_func

BLOCK_OPEN = {"if", "for", "parfor", "while", "switch", "try", "spmd", "function", "classdef"}
CLASS_BLOCKS = {"properties", "methods", "events", "enumeration", "arguments"}
UI_CTORS = {
    "uibutton": "button", "uidropdown": "combobox", "uieditfield": "lineedit", "uicheckbox": "checkbox",
    "uislider": "slider", "uispinner": "spinbox", "uiswitch": "switch", "uistatebutton": "button",
    "uilistbox": "list", "uitextarea": "textedit", "uiknob": "slider", "uitogglebutton": "button",
    "uiradiobutton": "radio", "uimenu": "action", "uitable": "table", "uidatepicker": "dateedit",
    "uicontrol": "control",
}
FIG_CTORS = {"uifigure", "figure"}
CONTAINERS = {"uipanel", "uitab", "uitabgroup", "uigridlayout", "uibuttongroup"}
NOTIFY_RE = re.compile(r"\b(disp|fprintf|warning|error|uialert|msgbox|errordlg|warndlg|uiconfirm|logger|log)\b")
KEYWORDS = {"if", "elseif", "else", "end", "for", "parfor", "while", "switch", "case", "otherwise", "try", "catch",
            "function", "return", "break", "continue", "global", "persistent", "classdef", "properties", "methods",
            "events", "enumeration", "true", "false", "nargin", "nargout", "app", "varargin", "varargout"}


# ---------------------------------------------------------------------------
# lexical helpers
# ---------------------------------------------------------------------------
def _is_string_start(code: str, i: int) -> bool:
    """A quote directly after an identifier / closing bracket / dot / quote is the transpose operator."""
    if i == 0:
        return True
    prev = code[i - 1]
    return not (prev.isalnum() or prev in "_)]}.'\"")


def blank_strings(code: str) -> tuple[str, list[str]]:
    """Replace string literal contents with spaces (keeps quotes). Returns (code, strings)."""
    out, strs = [], []
    i, n = 0, len(code)
    while i < n:
        c = code[i]
        if c == '"' or (c == "'" and _is_string_start(code, i)):
            j = i + 1
            buf = []
            while j < n:
                if code[j] == c:
                    if j + 1 < n and code[j + 1] == c:
                        buf.append(c)
                        j += 2
                        continue
                    break
                buf.append(code[j])
                j += 1
            strs.append("".join(buf))
            out.append(c + " " * (j - i - 1) + (c if j < n else ""))
            i = j + 1
        elif c == "%":
            break
        else:
            out.append(c)
            i += 1
    return "".join(out), strs


def logical_lines(text: str) -> list[tuple[int, str, str]]:
    """-> [(line_no, code_without_comments_with_strings_blanked, raw_code_without_comments)]"""
    raw_lines = text.replace("\r\n", "\n").split("\n")
    out = []
    in_block = 0
    pending = None
    for idx, raw in enumerate(raw_lines, 1):
        s = raw.strip()
        if s in ("%{", "%{ "):
            in_block += 1
            continue
        if s == "%}" and in_block:
            in_block -= 1
            continue
        if in_block:
            continue
        blanked, _ = blank_strings(raw)
        # raw code without comment (cut at the same position as blanked)
        raw_code = raw[:len(blanked)]
        cont = blanked.rstrip().endswith("...")
        if cont:
            cut = blanked.rstrip().rfind("...")
            blanked, raw_code = blanked[:cut], raw_code[:cut]
        if pending:
            pending = (pending[0], pending[1] + " " + blanked.strip(), pending[2] + " " + raw_code.strip())
        else:
            pending = (idx, blanked, raw_code)
        if not cont:
            if pending[1].strip():
                out.append(pending)
            pending = None
    if pending and pending[1].strip():
        out.append(pending)
    return out


def split_statements(lines: list[tuple[int, str, str]]) -> list[tuple[int, str, str]]:
    """Split on top-level ';' and on top-level ',' (statement separator outside brackets).
    `if x, return, end` therefore becomes three statements."""
    out = []
    for ln, code, raw in lines:
        depth, start = 0, 0
        parts = []
        for i, ch in enumerate(code):
            if ch in "([{":
                depth += 1
            elif ch in ")]}":
                depth -= 1
            elif depth == 0 and ch in ";,":
                parts.append((start, i))
                start = i + 1
        parts.append((start, len(code)))
        for a, b in parts:
            c = code[a:b]
            if c.strip():
                out.append((ln, c.strip(), raw[a:b].strip()))
    return out


def first_word(stmt: str) -> str:
    m = re.match(r"\s*([A-Za-z_]\w*)", stmt)
    return m.group(1) if m else ""


def has_index_end(stmt: str) -> bool:
    return False


class MFile:
    def __init__(self, relpath: str, text: str, display: str | None = None):
        self.relpath = relpath
        self.display = display or relpath
        self.text = text
        self.stmts = split_statements(logical_lines(text))
        self.classname: str | None = None
        self.functions: list[dict] = []
        self.props: dict[str, dict] = {}
        self.is_script = False


def parse_structure(mf: MFile) -> None:
    stmts = mf.stmts
    # balance check to know whether functions are terminated with `end`
    openers, ends = 0, 0
    for _, s, _ in stmts:
        w = first_word(s)
        if w in BLOCK_OPEN or w in CLASS_BLOCKS and mf.classname is None and False:
            openers += 1
        if w in CLASS_BLOCKS:
            openers += 1
        if re.fullmatch(r"\s*end\s*", s):
            ends += 1
    first = first_word(stmts[0][1]) if stmts else ""
    if first == "classdef":
        m = re.match(r"\s*classdef\s*(\([^)]*\))?\s*([A-Za-z_]\w*)", stmts[0][1])
        mf.classname = m.group(2) if m else Path(mf.relpath).stem
    if first not in ("function", "classdef"):
        mf.is_script = True
    func_end_style = openers == ends
    stack: list[dict] = []
    cur_props_attr = None
    for k, (ln, s, raw) in enumerate(stmts):
        w = first_word(s)
        if w == "function":
            if not func_end_style and stack and stack[-1]["type"] == "function":
                f = stack.pop()
                f["end"] = ln - 1
            sig = s[len(s) - len(s.lstrip()) + 8:].strip()
            m = re.match(r"(?:\[?([\w\s,~]*)\]?\s*=\s*)?([A-Za-z_][\w.]*)\s*(?:\(([^)]*)\))?", sig)
            name = m.group(2) if m else f"anon_{ln}"
            args = [a.strip() for a in (m.group(3) or "").split(",") if a.strip()] if m else []
            fdict = {"type": "function", "name": name, "args": args, "start": ln, "end": ln, "body": [], "tries": [],
                     "in_methods": bool(stack and stack[-1]["type"] == "methods"), "nested": any(x["type"] == "function" for x in stack)}
            mf.functions.append(fdict)
            stack.append(fdict)
            continue
        if w in CLASS_BLOCKS and mf.classname and (not stack or stack[-1]["type"] in ("classdef",)):
            attrs = re.search(r"\((.*)\)", s)
            stack.append({"type": w, "attrs": attrs.group(1) if attrs else "", "start": ln})
            continue
        if w == "classdef":
            stack.append({"type": "classdef", "start": ln})
            continue
        if re.fullmatch(r"end", s.strip()):
            if stack:
                blk = stack.pop()
                if blk["type"] == "function":
                    blk["end"] = ln
                elif blk["type"] == "try":
                    blk["end"] = ln
                    _attach_try(stack, blk, ln)
                    continue
                elif blk["type"] in ("if", "for", "while", "switch", "parfor", "spmd"):
                    _append_body(stack, ln, s, raw, closing=blk)
                continue
            continue
        if stack and stack[-1]["type"] == "properties":
            pm = re.match(r"\s*([A-Za-z_]\w*)\s*(?:\(([^)]*)\))?\s*([A-Za-z_][\w.]*)?\s*(?:=\s*(.*))?$", raw)
            if pm:
                name, typ, default = pm.group(1), pm.group(3) or "", (pm.group(4) or "").strip()
                attrs = stack[-1]["attrs"]
                mf.props[name] = {"type": typ, "default": default, "line": ln, "constant": "Constant" in attrs,
                                  "component": typ.startswith("matlab.ui.")}
            continue
        if w == "try":
            tb = {"type": "try", "start": ln, "catch": None, "catch_stmts": 0, "end": None}
            _append_body(stack, ln, s, raw)
            stack.append(tb)
            continue
        if w == "catch" and stack and stack[-1]["type"] == "try":
            stack[-1]["catch"] = ln
            continue
        if stack and stack[-1]["type"] == "try" and stack[-1]["catch"] is not None:
            stack[-1]["catch_stmts"] += 1
        if w in ("if", "for", "parfor", "while", "switch", "spmd"):
            _append_body(stack, ln, s, raw)
            # one-line block: "if x, y, end" already split into statements; the final 'end' closes it
            stack.append({"type": w, "start": ln})
            continue
        _append_body(stack, ln, s, raw)
    while stack:
        blk = stack.pop()
        if blk["type"] == "function":
            blk["end"] = stmts[-1][0] if stmts else blk["start"]


def _enclosing_function(stack: list[dict]) -> dict | None:
    for blk in reversed(stack):
        if blk["type"] == "function":
            return blk
    return None


def _append_body(stack: list[dict], ln: int, s: str, raw: str, closing: dict | None = None) -> None:
    f = _enclosing_function(stack)
    if f is not None:
        f["body"].append((ln, s, raw))


def _attach_try(stack: list[dict], blk: dict, ln: int) -> None:
    f = _enclosing_function(stack)
    if f is not None:
        f["tries"].append(blk)


# ---------------------------------------------------------------------------
class MatlabProject:
    def __init__(self, root: Path, exclude: Path | None):
        self.root, self.exclude = root, exclude
        self.model = empty_model("matlab")
        st = load_stubs("matlab")
        self.stub_match = {}
        for s in st.get("stubs", []) or []:
            for mname in s.get("match", []) or []:
                self.stub_match.setdefault(mname, s)
        self.blind_calls = set(st.get("blind_calls", []) or [])
        self.files: list[MFile] = []
        self.file_funcs: dict[str, str] = {}  # function name -> qname (global .m functions)
        self.components: dict[str, dict] = {}

    def load(self) -> None:
        m = self.model
        for p in iter_files(self.root, (".m", ".mlapp"), self.exclude):
            r = rel(self.root, p)
            m["files_total"] += 1
            try:
                if p.suffix.lower() == ".mlapp":
                    text = self.read_mlapp(p)
                    mf = MFile(r, text)
                    if "AppDesigner" not in m["frameworks"]:
                        m["frameworks"].append("AppDesigner")
                else:
                    text = p.read_text(encoding="utf-8", errors="replace")
                    if re.search(r"^\s*(#import|@interface)", text, re.M):
                        continue
                    mf = MFile(r, text)
                parse_structure(mf)
            except Exception as exc:
                m["parse_errors"].append({"file": r, "error": f"{type(exc).__name__}: {exc}"})
                continue
            m["files_parsed"] += 1
            self.files.append(mf)
            merge_symbols(m, files=[p.name, p.stem])
            if mf.classname:
                merge_symbols(m, classes=[mf.classname])
            if mf.functions and not mf.classname and not mf.is_script:
                self.file_funcs[Path(r).stem] = Path(r).stem
        for p in iter_files(self.root, (".fig",), self.exclude):
            if "GUIDE" not in m["frameworks"]:
                m["frameworks"].append("GUIDE")

    @staticmethod
    def read_mlapp(p: Path) -> str:
        with zipfile.ZipFile(p) as z:
            names = z.namelist()
            doc = next((n for n in names if n.lower() == "matlab/document.xml"), None)
            if doc is None:
                raise ValueError("matlab/document.xml missing in .mlapp archive")
            xml = z.read(doc).decode("utf-8", errors="replace")
        root = ET.fromstring(xml)
        texts = [t.text or "" for t in root.iter() if t.tag.endswith("}t") or t.tag == "t"]
        return "".join(texts) if texts else (root.text or "")

    # ------------------------------------------------------------------
    def qname(self, mf: MFile, fname: str, primary: bool) -> str:
        stem = Path(mf.relpath).stem
        if mf.classname:
            return f"{mf.classname}.{fname}"
        return stem if primary and fname == stem or primary else f"{stem}>{fname}"

    def run(self) -> dict:
        m = self.model
        self.load()
        # register functions (qualified names) first
        self.fmap: dict[tuple[str, str], str] = {}
        for mf in self.files:
            for i, f in enumerate(mf.functions):
                q = self.qname(mf, f["name"], i == 0)
                self.fmap[(mf.relpath, f["name"])] = q
                f["q"] = q
            if mf.is_script:
                q = Path(mf.relpath).stem
                body = [(ln, s, r) for (ln, s, r) in mf.stmts]
                mf.functions.insert(0, {"type": "function", "name": q, "args": [], "start": 1, "end": mf.stmts[-1][0] if mf.stmts else 1,
                                        "body": body, "tries": [], "q": q, "script": True, "in_methods": False, "nested": False})
                self.fmap[(mf.relpath, q)] = q
        for mf in self.files:
            if mf.classname:
                for name, pr in mf.props.items():
                    if pr["component"]:
                        continue
                    if pr["constant"]:
                        v = _num(pr["default"])
                        if v is not None:
                            m["budgets"].append({"name": name, "value": v, "source_span": span(mf.relpath, pr["line"]), "origin": "matlab_constant"})
                        continue
                    m["states"][f"{mf.classname}.{name}"] = {"kind": "app_property", "scope": mf.classname,
                                                            "source_span": span(mf.relpath, pr["line"]), "ast_hash": text_hash(f"{mf.classname}.{name}")}
            self.components_from(mf)
        for mf in self.files:
            for f in mf.functions:
                self.analyze(mf, f)
        self.entries()
        return m

    # ------------------------------------------------------------------ UI component tree
    def components_from(self, mf: MFile) -> None:
        comps: dict[str, dict] = {}
        for f in mf.functions:
            for ln, s, raw in f["body"]:
                mm = re.match(r"\s*app\.(\w+)\s*=\s*(\w+)\s*\((.*)\)\s*$", raw)
                if mm and (mm.group(2) in UI_CTORS or mm.group(2) in FIG_CTORS or mm.group(2) in CONTAINERS or mm.group(2) == "uilabel"):
                    prop, ctor, args = mm.group(1), mm.group(2), mm.group(3)
                    parent = re.match(r"\s*app\.(\w+)", args)
                    comps[prop] = {"ctor": ctor, "parent": parent.group(1) if parent else None, "line": ln, "props": {}, "handlers": []}
                    if ctor in UI_CTORS or ctor in FIG_CTORS:
                        self._nv_pairs(comps[prop], args, mf)
                    continue
                pm = re.match(r"\s*app\.(\w+)\.(\w+)\s*=\s*(.*?)\s*;?\s*$", raw)
                if pm and pm.group(1) in comps:
                    prop, key, val = pm.group(1), pm.group(2), pm.group(3)
                    if key.endswith("Fcn") or key == "Callback":
                        h = self._handler(val, mf)
                        if h:
                            h["signal"] = key
                            h["span"] = span(mf.relpath, ln)
                            comps[prop]["handlers"].append(h)
                    else:
                        comps[prop]["props"][key] = val
            # programmatic: h = uicontrol(fig, 'Style', 'pushbutton', 'String', 'Go', 'Callback', @onGo)
            for ln, s, raw in f["body"]:
                um = re.match(r"\s*(?:(\w+)\s*=\s*)?(uicontrol|uibutton|uimenu)\s*\((.*)\)\s*;?\s*$", raw)
                if um and not raw.strip().startswith("app."):
                    var = um.group(1) or f"{um.group(2)}_{ln}"
                    c = {"ctor": um.group(2), "parent": None, "line": ln, "props": {}, "handlers": []}
                    self._nv_pairs(c, um.group(3), mf)
                    comps[f"{f['name']}.{var}"] = c
        if not comps:
            return
        figs = [p for p, c in comps.items() if c["ctor"] in FIG_CTORS]
        if not figs and any(c["ctor"] in UI_CTORS for c in comps.values()):
            comps["__fig__"] = {"ctor": "figure", "parent": None, "line": 1, "props": {}, "handlers": []}
            figs = ["__fig__"]
        for p, c in comps.items():
            if c["ctor"] not in FIG_CTORS and (c["parent"] is None or c["parent"] not in comps):
                c["parent"] = figs[0]

        def root_fig(p: str) -> str:
            seen = set()
            while comps[p]["ctor"] not in FIG_CTORS and comps[p]["parent"] in comps and p not in seen:
                seen.add(p)
                p = comps[p]["parent"]
            return p

        def pos(p: str):
            v = _vec(comps[p]["props"].get("Position", ""))
            return v if v and len(v) == 4 else None

        for i, fp in enumerate(figs):
            c = comps[fp]
            size = pos(fp)
            key = f"{mf.relpath}::{fp}"
            title = _str(c["props"].get("Name", "")) or _str(c["props"].get("Title", ""))
            self.model["screens"].append({"key": key, "kind": "main_figure" if i == 0 else "figure", "object_name": fp if fp != "__fig__" else Path(mf.relpath).stem,
                                          "title": title, "size": [int(size[2]), int(size[3])] if size else [640, 480],
                                          "source_span": span(mf.relpath, c["line"])})
            c["_size"] = size or [0, 0, 640, 480]
        labels: dict[str, list] = {}
        for p, c in comps.items():
            if c["ctor"] == "uilabel":
                fig = root_fig(p)
                b = self._abs_bbox(comps, p, pos)
                if b:
                    labels.setdefault(fig, []).append((b, _str(c["props"].get("Text", ""))))
        for p, c in comps.items():
            if c["ctor"] not in UI_CTORS:
                continue
            fig = root_fig(p)
            key = f"{mf.relpath}::{fig}"
            bbox = self._abs_bbox(comps, p, pos)
            text = _str(c["props"].get("Text", "")) or _str(c["props"].get("String", "")) or _str(c["props"].get("Title", "")) or _str(c["props"].get("Placeholder", ""))
            if not text and bbox:
                best = None
                for lb, lt in labels.get(fig, []):
                    if lb[1] < bbox[1] + bbox[3] and bbox[1] < lb[1] + lb[3] and lb[0] + lb[2] <= bbox[0] + 4 and lt:
                        d = bbox[0] - (lb[0] + lb[2])
                        if best is None or d < best[0]:
                            best = (d, lt)
                if best:
                    text = best[1].rstrip("：: ")
            obj = p.split(".")[-1]
            ctrl = {"screen_key": key, "object_name": obj, "widget_class": c["ctor"], "kind": UI_CTORS[c["ctor"]], "text": text,
                    "bbox": bbox, "source_span": span(mf.relpath, c["line"]), "ast_hash": text_hash(f"{c['ctor']}:{obj}:{c['props']}"),
                    "handlers": c["handlers"], "referenced": False}
            self.model["controls"].append(ctrl)
            self.components[obj] = {"key": f"{key}::{obj}", "ctrl": ctrl}
        # GUIDE callbacks without a component tree: tag_Callback(hObject, eventdata, handles)
        merge_symbols(self.model, objects=list(self.components))

    def _abs_bbox(self, comps, p, pos):
        b = pos(p)
        if not b:
            return None
        x, y, w, h = b
        cur = comps[p]["parent"]
        while cur in comps and comps[cur]["ctor"] not in FIG_CTORS:
            pb = pos(cur)
            if pb:
                x += pb[0]
                y += pb[1]
            cur = comps[cur]["parent"]
        figh = (comps[cur].get("_size") or [0, 0, 640, 480])[3] if cur in comps else 480
        if cur in comps and not comps[cur].get("_size"):
            fpos = pos(cur)
            figh = fpos[3] if fpos else 480
        return [int(x), int(figh - y - h), int(w), int(h)]

    def _nv_pairs(self, c: dict, args: str, mf: MFile) -> None:
        parts = _split_args(args)
        for i in range(len(parts) - 1):
            k = _str(parts[i])
            if not k:
                continue
            v = parts[i + 1]
            if k.lower() in ("callback", "buttonpushedfcn", "valuechangedfcn", "menuselectedfcn"):
                h = self._handler(v, mf)
                if h:
                    h["signal"] = k
                    c["handlers"].append(h)
            elif k.lower() in ("position", "string", "text", "name", "tag", "title"):
                c["props"][k[0].upper() + k[1:].lower() if k.lower() != "string" else "String"] = v

    def _handler(self, val: str, mf: MFile) -> dict | None:
        m = re.search(r"createCallbackFcn\s*\(\s*app\s*,\s*@(\w+)", val) or re.match(r"\s*@\s*(\w+)\s*$", val) \
            or re.search(r"@\s*\([^)]*\)\s*(?:app\.)?(\w+)\s*\(", val) or re.match(r"\s*@app\.(\w+)", val)
        if not m:
            sm = re.match(r"\s*['\"](\w+)", val)
            if sm:
                m = sm
        if not m:
            return None
        name = m.group(1)
        q = self.fmap.get((mf.relpath, name)) or (f"{mf.classname}.{name}" if mf.classname and (mf.relpath, name) in self.fmap else None) \
            or (name if name in self.file_funcs else None)
        if q:
            return {"symbol": q, "unresolved_name": None, "framework": None}
        return {"symbol": None, "unresolved_name": name, "framework": None}

    # ------------------------------------------------------------------ function analysis
    def resolve_call(self, mf: MFile, name: str) -> str | None:
        if (mf.relpath, name) in self.fmap:
            return self.fmap[(mf.relpath, name)]
        if name in self.file_funcs:
            return self.file_funcs[name]
        return None

    def analyze(self, mf: MFile, fd: dict) -> None:
        q = fd["q"]
        src_lines = mf.text.replace("\r\n", "\n").split("\n")
        src = "\n".join(src_lines[fd["start"] - 1: fd["end"]])
        f = new_func(q, fd["name"], mf.relpath, fd["start"], fd["end"], src, "matlab")
        f["norm_text"] = " ".join(s for _, s, _ in fd["body"])
        f["ast_hash"] = text_hash(f["norm_text"] + "|" + fd["name"])
        self.model["functions"][q] = f
        merge_symbols(self.model, functions=[fd["name"]])
        body = fd["body"]
        if not body and not fd.get("script"):
            f["is_noop"] = True
            f["branches"].append({"kind": "noop_body", "line": fd["start"], "detail": "callback / function body is empty"})
        tries = fd["tries"]
        for tb in tries:
            if tb["catch"] is not None and tb["catch_stmts"] == 0:
                f["branches"].append({"kind": "silent_except", "line": tb["catch"], "detail": "catch block is empty: error silently ignored"})
            elif tb["catch"] is not None:
                f["branches"].append({"kind": "error_handling", "line": tb["catch"], "detail": "try/catch"})
        globals_: set[str] = set()
        fid_vars: dict[str, int] = {}
        for ln, s, raw in body:
            w = first_word(s)
            if w in ("global", "persistent"):
                for g in s.split()[1:]:
                    globals_.add(g)
                    key = f"{'global' if w == 'global' else q}:{g}"
                    self.model["states"].setdefault(key, {"kind": f"{w}_variable", "scope": q, "source_span": span(mf.relpath, ln),
                                                          "ast_hash": text_hash(key)})
        fid_checks = set()
        for ln, s, raw in body:
            if first_word(s) in ("if", "elseif", "while"):
                for fv in re.findall(r"\b(\w+)\s*(?:<|==|~=|<=)\s*-?\d", s) + re.findall(r"isempty\s*\(\s*(\w+)", s):
                    fid_checks.add(fv)
        cls = mf.classname
        stmts = list(body)
        for idx, (ln, s, raw) in enumerate(stmts):
            w = first_word(s)
            in_try = any(tb["start"] < ln < (tb["catch"] or tb["end"] or 10 ** 9) for tb in tries if tb["catch"] is not None)
            handlers = ["*"] if in_try else []
            in_test = w in ("if", "elseif", "while", "switch", "case")
            if w in ("global", "persistent", "end", "else", "otherwise", "try", "catch", "return", "break", "continue"):
                continue
            # early silent return: if <cond> ; return ; end
            if w == "if" and idx + 2 < len(stmts) and first_word(stmts[idx + 1][1]) == "return":
                nxt2 = stmts[idx + 2][1].strip() if idx + 2 < len(stmts) else ""
                guard = [f"{cls}.{x}" for x in re.findall(r"\bapp\.(\w+)", s) if cls and f"{cls}.{x}" in self.model["states"]]
                f["branches"].append({"kind": "early_return_silent", "line": ln, "detail": s.strip()[:120], "guard_states": guard})
            # --- writes
            write_target = None
            wm = re.match(r"\s*app\.(\w+)\s*(\([^=]*\))?\s*=(?!=)", s)
            if wm:
                write_target = wm.group(1)
            cw = re.match(r"\s*app\.(\w+)\.[\w.]+\s*(\([^=]*\))?\s*=(?!=)", s)
            if cw and not wm:
                # app.<Component>.<Prop> = value  -> configuring a widget, not reading it
                s_eff = s.split("=", 1)[1]
                for mm in re.finditer(r"\bapp\.(\w+)(\s*\()?", s_eff):
                    self._app_ref(f, mf, mm.group(1), bool(mm.group(2)), ln, False)
                for cm in re.finditer(r"(?<![\w.@])([A-Za-z_]\w*)\s*\(", s_eff):
                    tgt = self.resolve_call(mf, cm.group(1))
                    if tgt and tgt != q:
                        f["events"].append({"t": "call", "line": ln, "name": tgt, "handlers": handlers})
                continue
            gm = re.match(r"\s*(\w+)\s*(\([^=]*\))?\s*=(?!=)", s)
            local_target = gm.group(1) if gm and not wm else None
            multi = re.match(r"\s*\[([^\]]*)\]\s*=(?!=)", s)
            multi_targets = re.findall(r"app\.(\w+)", multi.group(1)) if multi else []
            rhs = s.split("=", 1)[1] if (wm or gm or multi) and "=" in s else s
            if in_test:
                rhs = s
            # --- reads of app.X on the right side
            for mm in re.finditer(r"\bapp\.(\w+)(\s*\()?", rhs):
                name, call = mm.group(1), mm.group(2)
                self._app_ref(f, mf, name, bool(call), ln, in_test)
            for t in [write_target] + multi_targets:
                if not t:
                    continue
                if wm and wm.group(2):
                    self._app_ref(f, mf, t, False, ln, False)
                if cls and f"{cls}.{t}" in self.model["states"]:
                    f["events"].append({"t": "write", "line": ln, "name": f"{cls}.{t}"})
            # --- global / persistent
            for g in globals_:
                key = f"global:{g}" if f"global:{g}" in self.model["states"] else f"{q}:{g}"
                if local_target == g:
                    f["events"].append({"t": "write", "line": ln, "name": key})
                for _ in re.finditer(rf"(?<![\w.]){re.escape(g)}\b", rhs):
                    f["events"].append({"t": "read", "line": ln, "name": key, "in_test": in_test})
            # --- handles.field (GUIDE)
            hm = re.match(r"\s*handles\.(\w+)\s*=(?!=)", s)
            if hm:
                key = f"handles.{hm.group(1)}"
                self.model["states"].setdefault(key, {"kind": "guide_handles_field", "scope": mf.relpath, "source_span": span(mf.relpath, ln),
                                                      "ast_hash": text_hash(key)})
                f["events"].append({"t": "write", "line": ln, "name": key})
            for hf in re.findall(r"\bhandles\.(\w+)", rhs if hm else s):
                key = f"handles.{hf}"
                if key in self.model["states"]:
                    f["events"].append({"t": "read", "line": ln, "name": key, "in_test": in_test})
            # --- calls / externals / blind
            for cm in re.finditer(r"(?<![\w.@])([A-Za-z_]\w*)\s*(\()?", s):
                name, paren = cm.group(1), cm.group(2)
                if name in KEYWORDS:
                    continue
                if name in self.blind_calls and paren:
                    args = s[cm.end():]
                    lit = re.match(r"\s*['\"](\w+)['\"]", args)
                    if name == "feval" and lit and self.resolve_call(mf, lit.group(1)):
                        f["events"].append({"t": "call", "line": ln, "name": self.resolve_call(mf, lit.group(1)), "handlers": handlers})
                        continue
                    f["events"].append({"t": "blind", "line": ln, "kind": "dynamic_eval" if name.startswith("eval") else "dynamic_dispatch",
                                        "symbol": name, "reason": f"{name}() evaluates code / resolves a function chosen at runtime", "candidates": []})
                    continue
                target = self.resolve_call(mf, name)
                if target and (paren or cm.start() == len(s) - len(s.lstrip())):
                    if target != q:
                        f["events"].append({"t": "call", "line": ln, "name": target, "handlers": handlers})
                    continue
                if paren and name in self.stub_match:
                    stub = self.stub_match[name]
                    recv = local_target
                    faults = []
                    for flt in stub.get("faults", []) or []:
                        local = bool(stub.get("check") == "fid" and flt["id"] == "INVALID_FID" and recv and recv in fid_checks)
                        faults.append({"id": flt["id"], "zh": flt.get("zh", flt["id"]), "exc": None, "local": local})
                    f["events"].append({"t": "ext", "line": ln, "name": name, "stub": stub["name"], "category": stub.get("category", ""),
                                        "faults": faults, "handlers": handlers})
                    if name == "fopen" and recv:
                        fid_vars[recv] = len(f["events"])
                        f["events"].append({"t": "open", "line": ln, "kind": "file", "call": "fopen", "var": recv, "managed": False, "leak": False, "leak_lines": []})
                    if name == "fclose":
                        am = re.match(r"\s*\(\s*(\w+)", s[cm.end() - 1:])
                        f["events"].append({"t": "close", "line": ln, "kind": "file", "call": "fclose", "var": am.group(1) if am else None})
            # function handles used to start other code: runStartupFcn(app, @f), timer(... 'TimerFcn', @f)
            for hm2 in re.finditer(r"@\s*(?:\([^)]*\)\s*)?(?:app\.)?(\w+)", s):
                tgt = self.resolve_call(mf, hm2.group(1))
                if not tgt:
                    continue
                if re.search(r"\btimer\s*\(", s) or "TimerFcn" in raw:
                    f["events"].append({"t": "spawn", "line": ln, "target": tgt, "kind": "timer"})
                elif "runStartupFcn" in s:
                    f["events"].append({"t": "call", "line": ln, "name": tgt, "handlers": handlers})
        # fopen without fclose in the same function
        closed = {e.get("var") for e in f["events"] if e["t"] == "close"}
        for e in f["events"]:
            if e["t"] == "open" and e["var"] not in closed:
                e["leak"] = True
                e["leak_lines"] = [fd["end"]]

    def _app_ref(self, f: dict, mf: MFile, name: str, is_call: bool, ln: int, in_test: bool) -> None:
        cls = mf.classname
        if not cls:
            return
        if (mf.relpath, name) in self.fmap and is_call:
            f["events"].append({"t": "call", "line": ln, "name": self.fmap[(mf.relpath, name)], "handlers": []})
            return
        if name in self.components:
            f["events"].append({"t": "widget", "line": ln, "control": self.components[name]["key"]})
            if f["name"] not in ("createComponents",) and not INIT_FN_RE.match(f["name"]):
                self.components[name]["ctrl"]["referenced"] = True
            return
        pr = mf.props.get(name)
        if pr and pr["constant"]:
            f["events"].append({"t": "const", "line": ln, "name": name})
            return
        if f"{cls}.{name}" in self.model["states"]:
            f["events"].append({"t": "read", "line": ln, "name": f"{cls}.{name}", "in_test": in_test})

    # ------------------------------------------------------------------ entries
    def entries(self) -> None:
        m = self.model
        for mf in self.files:
            if mf.classname:
                ctor = next((f for f in mf.functions if f["name"] == mf.classname), None)
                if ctor:
                    m["entries"].append({"category": "CLI", "kind": "app_start", "label": "程序启动入口", "entry_symbol": ctor["q"],
                                         "source_span": span(mf.relpath, ctor["start"], ctor["end"]), "ctx": "main_thread"})
            elif mf.is_script:
                q = Path(mf.relpath).stem
                m["entries"].append({"category": "CLI", "kind": "script", "label": "脚本入口", "entry_symbol": q,
                                     "source_span": span(mf.relpath, 1, mf.stmts[-1][0] if mf.stmts else 1), "ctx": "main_thread"})
            # GUIDE: tag_Callback functions are UI entries
            guide = [f for f in mf.functions if re.match(r"\w+_Callback$", f["name"]) and "hObject" in ",".join(f["args"])]
            if guide:
                key = f"{mf.relpath}::guide"
                if not any(s["key"] == key for s in m["screens"]):
                    m["screens"].append({"key": key, "kind": "GUIDE_main", "object_name": Path(mf.relpath).stem, "title": Path(mf.relpath).stem,
                                         "size": [640, 480], "source_span": span(mf.relpath, 1)})
                for gf in guide:
                    tag = gf["name"][: -len("_Callback")]
                    m["controls"].append({"screen_key": key, "object_name": tag, "widget_class": "uicontrol", "kind": "control",
                                          "text": tag, "bbox": None, "source_span": span(mf.relpath, gf["start"]),
                                          "ast_hash": text_hash(gf["name"]), "referenced": False,
                                          "handlers": [{"symbol": gf["q"], "signal": "Callback", "span": span(mf.relpath, gf["start"]),
                                                        "unresolved_name": None, "framework": None}]})
        if not m["entries"] and not m["controls"]:
            for mf in self.files:
                if mf.functions and not mf.classname:
                    f0 = mf.functions[0]
                    m["entries"].append({"category": "CLI", "kind": "public_function", "label": "公开调用入口", "entry_symbol": f0["q"],
                                         "source_span": span(mf.relpath, f0["start"], f0["end"]), "ctx": "main_thread"})


def _split_args(s: str) -> list[str]:
    parts, cur, d, q = [], "", 0, None
    for ch in s:
        if q:
            cur += ch
            if ch == q:
                q = None
            continue
        if ch in "'\"":
            q = ch
        elif ch in "([{":
            d += 1
        elif ch in ")]}":
            d -= 1
        if ch == "," and d == 0:
            parts.append(cur.strip())
            cur = ""
        else:
            cur += ch
    if cur.strip():
        parts.append(cur.strip())
    return parts


def _str(v: str) -> str:
    m = re.match(r"""\s*['"](.*)['"]\s*;?\s*$""", v or "")
    return m.group(1) if m else ""


def _vec(v: str):
    m = re.search(r"\[([^\]]*)\]", v or "")
    if not m:
        return None
    try:
        return [float(x) for x in re.split(r"[\s,]+", m.group(1).strip()) if x]
    except ValueError:
        return None


def _num(v: str):
    try:
        return int(v)
    except (TypeError, ValueError):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None


def extract_matlab(target: Path, exclude: Path | None = None) -> dict:
    return MatlabProject(Path(target), exclude).run()
