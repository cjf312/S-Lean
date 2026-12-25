"""Python extractor: stdlib `ast` + cross-file symbol table + Qt Designer .ui + PyQt/PySide signal
connections (incl. lambda / functools.partial unwrapping) + Tkinter command=/bind() + CLI entries.

Everything is deterministic; nothing is guessed.  Constructs the parser cannot resolve
(eval/exec, getattr with a non-literal name, dynamic import, undocumented third-party
libraries) are emitted as blind spots.
"""
from __future__ import annotations

import ast
import builtins
import os
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

from slean.common import iter_files, load_stubs, rel, span, text_hash
from slean.extractors.base import INIT_FN_RE, empty_model, merge_symbols, new_func

LOCK_CTORS = {"Lock", "RLock", "QMutex", "QRecursiveMutex", "QReadWriteLock", "Semaphore", "BoundedSemaphore", "Condition"}
LOCK_ACQ = {"acquire", "lock", "tryLock", "lockForWrite", "lockForRead"}
LOCK_REL = {"release", "unlock"}
TIMER_CTORS = {"QTimer"}
THREAD_CTORS = {"threading.Thread", "Thread"}
TIMER_THREAD_CTORS = {"threading.Timer", "Timer"}
MUTATORS = {"append", "extend", "insert", "remove", "pop", "clear", "update", "add", "discard", "setdefault", "put", "popleft", "appendleft"}
QT_FRAMEWORK_SLOTS = {"accept", "reject", "close", "hide", "show", "showMaximized", "showMinimized", "deleteLater", "quit", "update", "repaint", "clear", "selectAll"}
NOTIFY_RE = re.compile(r"log|print|warn|error|critical|information|message|show|emit|raise|abort|exit|notify|status", re.I)
INTERACTIVE_QT = {
    "QPushButton": "button", "QToolButton": "button", "QCommandLinkButton": "button", "QRadioButton": "radio",
    "QCheckBox": "checkbox", "QComboBox": "combobox", "QFontComboBox": "combobox", "QSpinBox": "spinbox",
    "QDoubleSpinBox": "spinbox", "QLineEdit": "lineedit", "QTextEdit": "textedit", "QPlainTextEdit": "textedit",
    "QSlider": "slider", "QDial": "slider", "QListWidget": "list", "QTableWidget": "table", "QTreeWidget": "tree",
    "QDateEdit": "dateedit", "QTimeEdit": "dateedit", "QDateTimeEdit": "dateedit", "QTabWidget": "tabs",
}
TOPLEVEL_QT = {"QMainWindow", "QDialog", "QWidget", "QWizard", "QDockWidget"}
TK_WIDGETS = {"Button": "button", "Checkbutton": "checkbox", "Radiobutton": "radio", "Entry": "lineedit", "Scale": "slider",
              "Spinbox": "spinbox", "Combobox": "combobox", "Listbox": "list", "Text": "textedit", "OptionMenu": "combobox"}
GUI_LIBS = {"PyQt5", "PyQt6", "PySide2", "PySide6", "tkinter", "Tkinter", "sip", "shiboken6"}
KNOWN_SAFE_LIBS = GUI_LIBS | {"numpy", "np", "typing_extensions", "attr", "dataclasses"}


# ---------------------------------------------------------------------------
# Qt Designer .ui parsing
# ---------------------------------------------------------------------------
def _prop(el: ET.Element, name: str):
    for p in el.findall("property"):
        if p.get("name") == name:
            rect = p.find("rect")
            if rect is not None:
                return [int(rect.findtext(k, "0")) for k in ("x", "y", "width", "height")]
            for tag in ("string", "number", "bool", "enum"):
                t = p.find(tag)
                if t is not None:
                    return t.text or ""
    return None


def _line_of(text: str, needle: str) -> int:
    i = text.find(needle)
    return text.count("\n", 0, i) + 1 if i >= 0 else 1


def parse_ui_file(path: Path, relpath: str) -> tuple[dict, list[dict]]:
    text = path.read_text(encoding="utf-8", errors="replace")
    root = ET.fromstring(text)
    top = root.find("widget")
    ui_class = root.findtext("class") or (top.get("name") if top is not None else path.stem)
    geom = _prop(top, "geometry") if top is not None else None
    title = (_prop(top, "windowTitle") or "") if top is not None else ""
    screen = {
        "key": relpath, "kind": top.get("class") if top is not None else "QWidget", "object_name": top.get("name") if top is not None else ui_class,
        "ui_class": ui_class, "title": title, "size": [geom[2], geom[3]] if isinstance(geom, list) else [800, 600],
        "source_span": span(relpath, _line_of(text, f'name="{top.get("name")}"') if top is not None else 1),
    }
    controls, labels = [], []

    def walk(el: ET.Element, ox: int, oy: int):
        for w in el.findall("widget"):
            g = _prop(w, "geometry")
            x, y = (ox + g[0], oy + g[1]) if isinstance(g, list) else (ox, oy)
            cls, name = w.get("class"), w.get("name")
            bbox = [x, y, g[2], g[3]] if isinstance(g, list) else None
            if cls in INTERACTIVE_QT:
                txt = _prop(w, "text") or _prop(w, "title") or _prop(w, "accessibleName") or _prop(w, "placeholderText") or _prop(w, "toolTip") or ""
                ln = _line_of(text, f'name="{name}"')
                controls.append({"screen_key": relpath, "object_name": name, "widget_class": cls, "kind": INTERACTIVE_QT[cls],
                                 "text": txt, "bbox": bbox, "source_span": span(relpath, ln), "ast_hash": text_hash(ET.tostring(w, encoding="unicode")),
                                 "handlers": [], "referenced": False})
            elif cls == "QLabel":
                labels.append((bbox, _prop(w, "text") or ""))
            walk(w, x, y)
            for lay in w.findall("layout"):
                for item in lay.findall("item"):
                    walk(item, x, y)
        for act in el.findall("action"):
            name = act.get("name")
            controls.append({"screen_key": relpath, "object_name": name, "widget_class": "QAction", "kind": "action",
                             "text": _prop(act, "text") or "", "bbox": None, "source_span": span(relpath, _line_of(text, f'name="{name}"')),
                             "ast_hash": text_hash(ET.tostring(act, encoding="unicode")), "handlers": [], "referenced": False})

    if top is not None:
        walk(top, 0, 0)
        for act in top.findall("action"):
            pass
    # nearest-left QLabel provides a readable name for unlabeled inputs (combos, spin boxes ...)
    for c in controls:
        if c["text"] or not c["bbox"]:
            continue
        cx, cy, cw, ch = c["bbox"]
        best = None
        for lb, lt in labels:
            if not lb or not lt:
                continue
            lx, ly, lw, lh = lb
            if ly < cy + ch and cy < ly + lh and lx + lw <= cx + 4:
                d = cx - (lx + lw)
                if best is None or d < best[0]:
                    best = (d, lt)
        if best:
            c["text"] = best[1].rstrip("：: ")
    return screen, controls


# ---------------------------------------------------------------------------
# Module / symbol table
# ---------------------------------------------------------------------------
class ModuleInfo:
    def __init__(self, qname: str, relpath: str, tree: ast.Module, src: str):
        self.qname, self.relpath, self.tree, self.src = qname, relpath, tree, src
        self.imports: dict[str, str] = {}
        self.functions: dict[str, ast.FunctionDef] = {}
        self.classes: dict[str, ast.ClassDef] = {}
        self.constants: dict[str, float] = {}
        self.const_lines: dict[str, int] = {}
        self.globals: dict[str, int] = {}
        self.ext_modules: set[str] = set()


def _module_qname(relpath: str) -> str:
    p = relpath[:-3] if relpath.endswith(".py") else relpath
    parts = p.split("/")
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _safe_num(node: ast.AST, consts: dict):
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return node.value
    if isinstance(node, ast.Name) and node.id in consts:
        return consts[node.id]
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        v = _safe_num(node.operand, consts)
        return -v if v is not None else None
    if isinstance(node, ast.BinOp):
        a, b = _safe_num(node.left, consts), _safe_num(node.right, consts)
        if a is None or b is None:
            return None
        try:
            return {ast.Add: lambda: a + b, ast.Sub: lambda: a - b, ast.Mult: lambda: a * b, ast.Div: lambda: a / b,
                    ast.FloorDiv: lambda: a // b, ast.Pow: lambda: a ** b, ast.LShift: lambda: a << b}[type(node.op)]()
        except Exception:
            return None
    return None


def dotted(node: ast.AST) -> str | None:
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    if isinstance(node, ast.Call):
        inner = dotted(node.func)
        if inner:
            parts.append(inner + "()")
            return ".".join(reversed(parts))
    return None


def _is_self(node: ast.AST) -> bool:
    return isinstance(node, ast.Name) and node.id == "self"


def _handler_names(h: ast.ExceptHandler) -> list[str]:
    if h.type is None:
        return ["*"]
    nodes = h.type.elts if isinstance(h.type, ast.Tuple) else [h.type]
    out = []
    for n in nodes:
        d = dotted(n)
        if d:
            out.append(d)
    return out or ["*"]


def _silent_body(body: list[ast.stmt], handler_names: list[str] | None = None) -> bool:
    # Encoding fallback loops (`except UnicodeDecodeError: continue`) are deliberate
    # multi-encoding probes, not swallowed errors.
    if handler_names == ["UnicodeDecodeError"] and len(body) == 1 and isinstance(body[0], ast.Continue):
        return False
    for s in body:
        if isinstance(s, ast.Pass) or (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant)) or isinstance(s, ast.Continue):
            continue
        if isinstance(s, ast.Return):
            # Explicit boolean predicate return (e.g. `except ValueError: return False`)
            # is an intentional contract, not a silently swallowed error.
            if isinstance(s.value, ast.Constant) and isinstance(s.value.value, bool):
                return False
            if s.value is None or isinstance(s.value, ast.Constant):
                continue
        return False
    return True


def _notifies(nodes: list[ast.stmt]) -> bool:
    for s in nodes:
        for n in ast.walk(s):
            if isinstance(n, ast.Raise):
                return True
            if isinstance(n, ast.Call):
                d = dotted(n.func) or ""
                if NOTIFY_RE.search(d.split(".")[-1]) or NOTIFY_RE.search(d):
                    return True
    return False


class PyProject:
    def __init__(self, root: Path, exclude: Path | None):
        self.root = root
        self.model = empty_model("python")
        self.modules: dict[str, ModuleInfo] = {}
        self.ui_by_base: dict[str, str] = {}
        self.ui_by_class: dict[str, str] = {}
        self.ui_widgets: dict[str, dict[str, dict]] = {}
        self.class_index: dict[str, tuple[ModuleInfo, ast.ClassDef]] = {}
        self.class_info: dict[str, dict] = {}
        self.exclude = exclude
        self.stubs = load_stubs("python")
        self.stub_match: dict[str, dict] = {}
        for st in self.stubs.get("stubs", []) or []:
            for mname in st.get("match", []) or []:
                self.stub_match[mname] = st
        self.tk_screens: dict[str, str] = {}

    # -------------------------------------------------------------- load
    def load(self) -> None:
        m = self.model
        for p in iter_files(self.root, (".ui",), self.exclude):
            r = rel(self.root, p)
            m["files_total"] += 1
            try:
                screen, controls = parse_ui_file(p, r)
            except Exception as exc:  # malformed xml
                m["parse_errors"].append({"file": r, "error": str(exc)})
                continue
            m["files_parsed"] += 1
            m["screens"].append(screen)
            m["controls"].extend(controls)
            self.ui_by_base[p.name] = r
            self.ui_by_class[screen["ui_class"]] = r
            self.ui_widgets[r] = {c["object_name"]: c for c in controls}
            merge_symbols(m, files=[p.name], others=[screen["object_name"]])
            if "QtDesigner" not in m["frameworks"]:
                m["frameworks"].append("QtDesigner")
        for p in iter_files(self.root, (".py", ".pyw"), self.exclude):
            r = rel(self.root, p)
            m["files_total"] += 1
            src = p.read_text(encoding="utf-8", errors="replace")
            try:
                tree = ast.parse(src, filename=r)
            except SyntaxError as exc:
                m["parse_errors"].append({"file": r, "error": f"SyntaxError: {exc.msg} (line {exc.lineno})"})
                continue
            m["files_parsed"] += 1
            mi = ModuleInfo(_module_qname(r), r, tree, src)
            self.modules[mi.qname] = mi
            merge_symbols(m, files=[p.name])
        self.loaded_attrs: set[str] = set()
        for mi in self.modules.values():
            self._index_module(mi)
        self._index_all_classes()
        for mi in self.modules.values():
            for n in ast.walk(mi.tree):
                if isinstance(n, ast.Attribute) and isinstance(n.ctx, ast.Load):
                    self.loaded_attrs.add(n.attr)
                elif (isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "getattr"
                      and len(n.args) >= 2 and isinstance(n.args[1], ast.Constant) and isinstance(n.args[1].value, str)):
                    self.loaded_attrs.add(n.args[1].value)
        for mi in self.modules.values():
            for cname, cnode in mi.classes.items():
                self._class_prepass(mi, cname, cnode)

    def _index_all_classes(self) -> None:
        for mi in self.modules.values():
            for cname, cnode in mi.classes.items():
                self.class_index[f"{mi.qname}.{cname}"] = (mi, cnode)

    @staticmethod
    def import_map(mi: ModuleInfo, node: ast.AST) -> dict[str, str]:
        """Names bound by one import statement (module-level or function-local)."""
        pkg = mi.qname.rsplit(".", 1)[0] if "." in mi.qname else ""
        if mi.relpath.endswith("__init__.py"):
            pkg = mi.qname
        out: dict[str, str] = {}
        if isinstance(node, ast.Import):
            for a in node.names:
                out[a.asname or a.name.split(".")[0]] = a.name if a.asname else a.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parts = pkg.split(".") if pkg else []
                parts = parts[: len(parts) - (node.level - 1)] if node.level > 1 else parts
                base = ".".join([x for x in parts + ([node.module] if node.module else []) if x])
            for a in node.names:
                out[a.asname or a.name] = f"{base}.{a.name}" if base else a.name
        return out

    def _index_module(self, mi: ModuleInfo) -> None:
        for node in mi.tree.body:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                mi.imports.update(self.import_map(mi, node))
                for v in self.import_map(mi, node).values():
                    mi.ext_modules.add(v.split(".")[0])
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                mi.functions[node.name] = node
            elif isinstance(node, ast.ClassDef):
                mi.classes[node.name] = node
                self.class_index[f"{mi.qname}.{node.name}"] = (mi, node)
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for t in targets:
                    if isinstance(t, ast.Name) and node.value is not None:
                        v = _safe_num(node.value, mi.constants)
                        if t.id.isupper() and v is not None:
                            mi.constants[t.id] = v
                            mi.const_lines[t.id] = node.lineno
                        elif not t.id.isupper() and not t.id.startswith("__"):
                            mi.globals[t.id] = node.lineno
        for name, v in mi.constants.items():
            self.model["budgets"].append({"name": name, "value": v, "source_span": span(mi.relpath, mi.const_lines[name]), "origin": "python_constant"})

    # -------------------------------------------------------------- resolution helpers
    def resolve_name(self, mi: ModuleInfo, name: str, local: dict | None = None) -> str | None:
        """Return qualified project symbol (function or class) for a bare name in module mi."""
        full = (local or {}).get(name)
        if full:
            mod, _, sym = full.rpartition(".")
            if mod in self.modules and (sym in self.modules[mod].functions or sym in self.modules[mod].classes):
                return full
        if name in mi.functions or name in mi.classes:
            return f"{mi.qname}.{name}"
        full = mi.imports.get(name)
        if full:
            mod, _, sym = full.rpartition(".")
            if mod in self.modules and (sym in self.modules[mod].functions or sym in self.modules[mod].classes):
                return full
        return None

    def class_mro(self, cq: str) -> list[str]:
        out, todo = [], [cq]
        while todo:
            c = todo.pop(0)
            if c in out or c not in self.class_index:
                continue
            out.append(c)
            mi, node = self.class_index[c]
            for b in node.bases:
                d = dotted(b)
                if d:
                    r = self.resolve_name(mi, d.split(".")[0]) if "." not in d else None
                    if r and r in self.class_index:
                        todo.append(r)
        return out

    def framework_bases(self, cq: str) -> set[str]:
        out = set()
        for c in self.class_mro(cq):
            mi, node = self.class_index[c]
            for b in node.bases:
                d = dotted(b) or ""
                out.add(d.split(".")[-1])
        return out

    def find_method(self, cq: str, name: str) -> str | None:
        for c in self.class_mro(cq):
            mi, node = self.class_index[c]
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == name:
                    return f"{c}.{name}"
        return None

    def class_ui(self, cq: str) -> str | None:
        for c in self.class_mro(cq):
            ci = self.class_info.get(c)
            if ci and ci.get("ui"):
                return ci["ui"]
        return None

    def widgets_of(self, cq: str) -> dict[str, dict]:
        ui = self.class_ui(cq)
        w = dict(self.ui_widgets.get(ui, {})) if ui else {}
        for c in self.class_mro(cq):
            w.update(self.class_info.get(c, {}).get("code_widgets", {}))
        return w

    def owner_of_attr(self, cq: str, attr: str) -> str | None:
        for c in self.class_mro(cq):
            if attr in self.class_info.get(c, {}).get("attrs", {}):
                return c
        return None

    def attr_kind(self, cq: str, attr: str) -> str:
        if attr in self.widgets_of(cq):
            return "widget"
        for c in self.class_mro(cq):
            ci = self.class_info.get(c, {})
            if attr in ci.get("locks", {}):
                return "lock"
            if attr in ci.get("timers", {}):
                return "timer"
        if self.find_method(cq, attr):
            return "method"
        if self.owner_of_attr(cq, attr):
            return "state"
        return "unknown"

    def attr_type(self, cq: str, attr: str) -> str | None:
        for c in self.class_mro(cq):
            t = self.class_info.get(c, {}).get("types", {}).get(attr)
            if t:
                return t
        return None

    # -------------------------------------------------------------- class prepass
    def _class_prepass(self, mi: ModuleInfo, cname: str, cnode: ast.ClassDef) -> None:
        cq = f"{mi.qname}.{cname}"
        info = {"attrs": {}, "locks": {}, "timers": {}, "types": {}, "ui": None, "code_widgets": {}}
        self.class_info[cq] = info
        merge_symbols(self.model, classes=[cname])
        for n in ast.walk(cnode):
            if isinstance(n, ast.Call):
                d = dotted(n.func) or ""
                if d.split(".")[-1] in ("loadUi", "loadUiType"):
                    for s in ast.walk(n):
                        if isinstance(s, ast.Constant) and isinstance(s.value, str) and s.value.endswith(".ui"):
                            info["ui"] = self.ui_by_base.get(Path(s.value).name)
                if d.endswith("setupUi") and isinstance(n.func, ast.Attribute):
                    owner = n.func.value
                    od = dotted(owner) or ""
                    # self.ui = Ui_X(); self.ui.setupUi(self)
                    for a in ast.walk(cnode):
                        if isinstance(a, ast.Assign) and isinstance(a.value, ast.Call):
                            vd = dotted(a.value.func) or ""
                            if vd.split(".")[-1].startswith("Ui_") and any(dotted(t) == od for t in a.targets):
                                info["ui"] = self.ui_by_class.get(vd.split(".")[-1][3:]) or info["ui"]
            if isinstance(n, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                targets = n.targets if isinstance(n, ast.Assign) else [n.target]
                for t in targets:
                    for tt in (t.elts if isinstance(t, ast.Tuple) else [t]):
                        if isinstance(tt, ast.Attribute) and _is_self(tt.value):
                            val = getattr(n, "value", None)
                            vd = (dotted(val.func) or "") if isinstance(val, ast.Call) else ""
                            last = vd.split(".")[-1]
                            if last in LOCK_CTORS:
                                info["locks"][tt.attr] = n.lineno
                            elif last in TIMER_CTORS:
                                info["timers"][tt.attr] = n.lineno
                            elif last in INTERACTIVE_QT or last in TK_WIDGETS:
                                info["code_widgets"][tt.attr] = {"_code": True, "line": n.lineno}
                                self.model["controls"].append({
                                    "_code": True, "screen_key": f"code::{cq}",
                                    "object_name": tt.attr, "widget_class": last,
                                    "kind": INTERACTIVE_QT.get(last, "control"), "text": "",
                                    "bbox": None, "source_span": span(mi.relpath, n.lineno),
                                    "ast_hash": text_hash(f"{cq}.{tt.attr}"),
                                    "handlers": [], "referenced": False, "line": n.lineno,
                                    "attr_line": n.lineno,
                                })
                            elif _widget_kind_of(self, cq, val):
                                wc = _widget_kind_of(self, cq, val)
                                info["code_widgets"][tt.attr] = {"_code": True, "line": n.lineno}
                                self.model["controls"].append({
                                    "_code": True, "screen_key": f"code::{cq}",
                                    "object_name": tt.attr, "widget_class": wc,
                                    "kind": INTERACTIVE_QT.get(wc, "control"), "text": "",
                                    "bbox": None, "source_span": span(mi.relpath, n.lineno),
                                    "ast_hash": text_hash(f"{cq}.{tt.attr}"),
                                    "handlers": [], "referenced": False, "line": n.lineno,
                                    "attr_line": n.lineno,
                                })
                            else:
                                info["attrs"].setdefault(tt.attr, n.lineno)
                                if vd:
                                    r = self.resolve_name(mi, vd.split(".")[0]) if "." not in vd else None
                                    if r and r in self.class_index:
                                        info["types"][tt.attr] = r
        for item in cnode.body:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                info["attrs"].pop(item.name, None)

    # -------------------------------------------------------------- run
    def run(self) -> dict:
        m = self.model
        self.load()
        # register states / locks
        for cq, info in self.class_info.items():
            mi, cnode = self.class_index[cq]
            cname = cq.rsplit(".", 1)[1]
            widgets = self.widgets_of(cq)
            for attr, line in info["attrs"].items():
                if attr in widgets or attr in info["locks"] or attr in info["timers"] or attr in ("ui",):
                    continue
                m["states"][f"{cname}.{attr}"] = {"kind": "instance_attribute", "scope": cname, "source_span": span(mi.relpath, line),
                                                 "ast_hash": text_hash(f"{cq}.{attr}"),
                                                 # conservative flag for R2: the attribute name is loaded somewhere in the repo
                                                 # (self.x in any function, or obj.x through a parameter / returned object)
                                                 "read_elsewhere": attr in self.loaded_attrs}
            for attr, line in info["locks"].items():
                m["locks"][f"{cname}.{attr}"] = {"kind": "threading/Qt lock", "source_span": span(mi.relpath, line)}
        for mi in self.modules.values():
            for g, line in mi.globals.items():
                m["states"][f"{mi.qname}.{g}"] = {"kind": "module_global", "scope": mi.qname, "source_span": span(mi.relpath, line),
                                                 "ast_hash": text_hash(f"{mi.qname}.{g}")}
        # functions
        for mi in self.modules.values():
            for fname, fnode in mi.functions.items():
                self._function(mi, None, fnode)
            for cname, cnode in mi.classes.items():
                for item in cnode.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        self._function(mi, f"{mi.qname}.{cname}", item)
            self._module_main(mi)
            self._blind_imports(mi)
        # unused states (declared but never touched) are dropped from the table only if never written
        if not m["entries"] and not m["controls"]:
            for mi in self.modules.values():
                for fname, fnode in mi.functions.items():
                    if not fname.startswith("_"):
                        q = f"{mi.qname}.{fname}"
                        m["entries"].append({"category": "CLI", "kind": "public_function", "label": "公开调用入口", "entry_symbol": q,
                                             "source_span": span(mi.relpath, fnode.lineno, fnode.end_lineno or fnode.lineno), "ctx": "main_thread"})
        fw = set(m["frameworks"])
        for mi in self.modules.values():
            for mod in mi.ext_modules:
                if mod in ("PyQt5", "PyQt6", "PySide2", "PySide6"):
                    fw.add(mod)
                if mod in ("tkinter", "Tkinter"):
                    fw.add("Tkinter")
                if mod == "argparse":
                    fw.add("argparse")
        m["frameworks"] = sorted(fw)
        return m

    def _blind_imports(self, mi: ModuleInfo) -> None:
        stdlib = set(getattr(sys, "stdlib_module_names", ()))
        project_tops = {q.split(".")[0] for q in self.modules}
        stub_tops = {k.split(".")[0] for k in self.stub_match}
        for node in mi.tree.body:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                if isinstance(node, ast.ImportFrom) and node.level:
                    continue
                names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""]
                for n in names:
                    top = n.split(".")[0]
                    if not top or top in stdlib or top in project_tops or top in KNOWN_SAFE_LIBS or top in stub_tops:
                        continue
                    self.model["blind_spots"].append({"kind": "undocumented_library", "symbol": top,
                                                      "reason": f"third-party library '{top}' has no fault stub; its behaviour is outside the white box",
                                                      "source_span": span(mi.relpath, node.lineno)})

    def _module_main(self, mi: ModuleInfo) -> None:
        for node in mi.tree.body:
            if isinstance(node, ast.If):
                t = node.test
                if (isinstance(t, ast.Compare) and isinstance(t.left, ast.Name) and t.left.id == "__name__"
                        and any(isinstance(c, ast.Constant) and c.value == "__main__" for c in t.comparators)):
                    q = f"{mi.qname}.__main__"
                    seg = ast.get_source_segment(mi.src, node) or ""
                    f = new_func(q, "__main__", mi.relpath, node.lineno, node.end_lineno or node.lineno, seg, "python")
                    w = FuncWalker(self, mi, None, f)
                    w.block(node.body)
                    w.finish()
                    self.model["functions"][q] = f
                    self.model["entries"].append({"category": "CLI", "kind": "cli", "label": "程序启动入口", "entry_symbol": q,
                                                  "source_span": span(mi.relpath, node.lineno, node.end_lineno or node.lineno), "ctx": "main_thread"})

    def _function(self, mi: ModuleInfo, cq: str | None, node: ast.FunctionDef) -> None:
        q = f"{cq}.{node.name}" if cq else f"{mi.qname}.{node.name}"
        seg = ast.get_source_segment(mi.src, node) or node.name
        f = new_func(q, node.name, mi.relpath, node.lineno, node.end_lineno or node.lineno, seg, "python")
        f["ast_hash"] = text_hash(ast.dump(node, include_attributes=False))
        body = node.body
        if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str):
            body = body[1:]
        noop = all(isinstance(s, ast.Pass) or (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))
                   or (isinstance(s, ast.Return) and (s.value is None or (isinstance(s.value, ast.Constant) and s.value.value is None)))
                   for s in body)
        f["is_noop"] = noop
        if noop:
            f["branches"].append({"kind": "noop_body", "line": node.lineno, "detail": "function body is empty / pass / TODO"})
        w = FuncWalker(self, mi, cq, f)
        w.declare_globals(node)
        w.block(node.body)
        w.finish()
        self.model["functions"][q] = f
        merge_symbols(self.model, functions=[node.name])


class FuncWalker:
    def __init__(self, proj: PyProject, mi: ModuleInfo, cq: str | None, f: dict):
        self.p, self.mi, self.cq, self.f = proj, mi, cq, f
        self.cname = cq.rsplit(".", 1)[1] if cq else None
        self.handlers: list[list[str]] = []
        self.local_types: dict[str, str] = {}
        self.res_vars: dict[str, dict] = {}
        self.file_vars: set[str] = set()
        self.global_decl: set[str] = set()
        self.returned: set[str] = set()
        self.escaped: set[str] = set()
        self.local_imports: dict[str, str] = {}
        self.local_widgets: dict[str, str] = {}
        self.local_vars: set[str] = set()

    # -------------------------------------------------------------- utils

    def local_type_of(self, node: ast.AST) -> str | None:
        """Class of a local variable naming a dialog/window instance."""
        if not isinstance(node, ast.Name):
            return None
        if node.id in self.local_types:
            return self.local_types[node.id]
        if node.id in getattr(self, "_local_widget_types", {}):
            return self._local_widget_types[node.id]
        return None

    def note_local_widget(self, name: str, ctor: str) -> None:
        if not hasattr(self, "_local_widget_types"):
            self._local_widget_types = {}
        clean = (ctor or "").split(".")[-1].split("(")[0]
        if not clean:
            return
        if clean.endswith("Dialog") or clean in ("QDialog", "QMessageBox", "SetDialog", "ProtonDialog", "ElectronDialog"):
            self._local_widget_types[name] = clean
    def ev(self, t: str, line: int, **kw) -> None:
        e = {"t": t, "line": line}
        e.update(kw)
        if t in ("call", "ext"):
            e["handlers"] = sorted({h for hs in self.handlers for h in hs})
        self.f["events"].append(e)

    def declare_globals(self, node: ast.FunctionDef) -> None:
        args = node.args
        for a in (args.posonlyargs + args.args + args.kwonlyargs):
            self.local_vars.add(a.arg)
        if args.vararg:
            self.local_vars.add(args.vararg.arg)
        if args.kwarg:
            self.local_vars.add(args.kwarg.arg)
        for n in ast.walk(node):
            if isinstance(n, ast.Global):
                self.global_decl |= set(n.names)
            elif isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                self.local_vars.add(n.id)

    def state_name_self(self, attr: str) -> str | None:
        if not self.cq:
            return None
        owner = self.p.owner_of_attr(self.cq, attr)
        if not owner:
            return None
        name = f"{owner.rsplit('.', 1)[1]}.{attr}"
        return name if name in self.p.model["states"] else None

    def control_key(self, owner_cq: str | None, attr: str) -> str | None:
        if not owner_cq:
            return None
        ui = self.p.class_ui(owner_cq)
        if ui and attr in self.p.ui_widgets.get(ui, {}):
            return f"{ui}::{attr}"
        for c in self.p.class_mro(owner_cq):
            if attr in self.p.class_info.get(c, {}).get("code_widgets", {}):
                return f"code::{c}::{attr}"
        return None

    def mark_referenced(self, key: str | None, line: int) -> None:
        if not key:
            return
        if not INIT_FN_RE.match(self.f["name"]):  # configuring a widget at construction time is not "using" it
            for c in self.p.model["controls"]:
                if f"{c['screen_key']}::{c['object_name']}" == key:
                    c["referenced"] = True
        self.ev("widget", line, control=key)

    def finish(self) -> None:
        # unmanaged open() never closed in this function and not handed out -> leak candidate
        closed = {e.get("var") for e in self.f["events"] if e["t"] == "close"}
        for e in self.f["events"]:
            if e["t"] == "open" and not e.get("managed"):
                v = e.get("var")
                e["leak"] = bool(v) and v not in closed and v not in self.returned \
                    and v not in self.escaped and not v.startswith("self.")
                if e["leak"]:
                    e["leak_lines"] = [self.f["end"]]

    # -------------------------------------------------------------- statements
    def block(self, stmts: list[ast.stmt]) -> None:
        for i, s in enumerate(stmts):
            next_is_raise = (i + 1 < len(stmts) and isinstance(stmts[i + 1], ast.Raise))
            self._try_followed_by_raise = next_is_raise
            self.stmt(s)
        self._try_followed_by_raise = False

    def stmt(self, s: ast.stmt) -> None:
        if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return
        if isinstance(s, (ast.Assign, ast.AnnAssign)):
            val = s.value
            targets = s.targets if isinstance(s, ast.Assign) else [s.target]
            if val is not None:
                self.expr(val, False, assign_targets=targets)
            for t in targets:
                self.target(t, val)
            return
        if isinstance(s, ast.AugAssign):
            self.expr(s.value, False)
            self.target(s.target, None, aug=True)
            return
        if isinstance(s, ast.Expr):
            self.expr(s.value, False)
            return
        if isinstance(s, ast.Return):
            if s.value is not None:
                self.expr(s.value, False)
                for n in ast.walk(s.value):
                    if isinstance(n, ast.Name):
                        self.returned.add(n.id)
            return
        if isinstance(s, ast.If):
            reads_before = len(self.f["events"])
            self.expr(s.test, True)
            guard = [e["name"] for e in self.f["events"][reads_before:] if e["t"] == "read"]
            # a *silent abort*: bare `return` / `return None` that ends the action without telling the user
            if (s.body and isinstance(s.body[-1], ast.Return) and len(s.body) <= 2 and not _notifies(s.body)
                    and (s.body[-1].value is None or (isinstance(s.body[-1].value, ast.Constant) and s.body[-1].value.value is None))):
                self.f["branches"].append({"kind": "early_return_silent", "line": s.lineno,
                                           "detail": (ast.get_source_segment(self.mi.src, s.test) or "")[:120], "guard_states": guard})
            self.block(s.body)
            self.block(s.orelse)
            return
        if isinstance(s, ast.While):
            self.expr(s.test, True)
            self.block(s.body)
            self.block(s.orelse)
            return
        if isinstance(s, (ast.For, ast.AsyncFor)):
            self.expr(s.iter, False)
            self.target(s.target, None)
            self.block(s.body)
            self.block(s.orelse)
            return
        if isinstance(s, (ast.With, ast.AsyncWith)):
            released = []
            for item in s.items:
                ce = item.context_expr
                lock = self.lock_from_expr(ce)
                if lock:
                    self.ev("lock", s.lineno, name=lock)
                    released.append(lock)
                    continue
                if isinstance(ce, ast.Call):
                    self.expr(ce, False, managed=True, with_var=item.optional_vars)
                else:
                    self.expr(ce, False)
            self.block(s.body)
            for lk in reversed(released):
                self.ev("unlock", s.end_lineno or s.lineno, name=lk)
            return
        if isinstance(s, ast.Try) or s.__class__.__name__ == "TryStar":
            followed_by_raise = getattr(self, "_try_followed_by_raise", False)
            self._try_followed_by_raise = False
            names = []
            for h in s.handlers:
                names.extend(_handler_names(h))
            self.handlers.append(names)
            self.block(s.body)
            self.handlers.pop()
            for h in s.handlers:
                hnames = _handler_names(h)
                if not followed_by_raise and _silent_body(h.body, hnames):
                    self.f["branches"].append({"kind": "silent_except", "line": h.lineno,
                                               "detail": "except " + ",".join(hnames) + ": <silently ignored>"})
                else:
                    self.f["branches"].append({"kind": "error_handling", "line": h.lineno, "detail": "except " + ",".join(hnames)})
                self.block(h.body)
            self.block(s.orelse)
            self.block(s.finalbody)
            return
        if isinstance(s, ast.Raise):
            if s.exc is not None:
                self.expr(s.exc, False)
            return
        if isinstance(s, (ast.Import, ast.ImportFrom)):
            self.local_imports.update(self.p.import_map(self.mi, s))  # function-local imports
            return
        if isinstance(s, (ast.Global, ast.Nonlocal, ast.Pass, ast.Break, ast.Continue)):
            return
        for child in ast.iter_child_nodes(s):
            if isinstance(child, ast.stmt):
                self.stmt(child)
            elif isinstance(child, ast.expr):
                self.expr(child, False)

    def target(self, t: ast.AST, val: ast.AST | None, aug: bool = False) -> None:
        if isinstance(t, (ast.Tuple, ast.List)):
            for e in t.elts:
                self.target(e, None)
            return
        if isinstance(t, ast.Attribute) and _is_self(t.value):
            kind = self.p.attr_kind(self.cq, t.attr) if self.cq else "unknown"
            if kind == "widget":
                self.mark_referenced(self.control_key(self.cq, t.attr), t.lineno)
                return
            sn = self.state_name_self(t.attr)
            if sn:
                if aug:
                    self.ev("read", t.lineno, name=sn, in_test=False)
                self.ev("write", t.lineno, name=sn)
            return
        if isinstance(t, ast.Subscript):
            base = t.value
            if isinstance(base, ast.Attribute) and _is_self(base.value):
                sn = self.state_name_self(base.attr)
                if sn:
                    self.ev("read", t.lineno, name=sn, in_test=False)
                    self.ev("write", t.lineno, name=sn)
            elif isinstance(base, ast.Name) and base.id in self.mi.globals:
                gn = f"{self.mi.qname}.{base.id}"
                self.ev("read", t.lineno, name=gn, in_test=False)
                self.ev("write", t.lineno, name=gn)
            self.expr(t.slice, False)
            return
        if isinstance(t, ast.Attribute):
            # `sys.stdout = stream` / `self.holder = stream`: the handle is handed to another
            # owner for the lifetime of the process -> not a leak of this function.
            if val is not None:
                for n in ast.walk(val):
                    if isinstance(n, ast.Name):
                        self.escaped.add(n.id)
            self.expr(t.value, False)
            return
        if isinstance(t, ast.Name):
            if t.id in self.global_decl and t.id in self.mi.globals:
                if aug:
                    self.ev("read", t.lineno, name=f"{self.mi.qname}.{t.id}", in_test=False)
                self.ev("write", t.lineno, name=f"{self.mi.qname}.{t.id}")
            if isinstance(val, ast.Call):
                d = dotted(val.func) or ""
                r = self.p.resolve_name(self.mi, d, self.local_imports) if d and "." not in d else None
                if r and r in self.p.class_index:
                    self.local_types[t.id] = r
                    self.note_local_widget(t.id, r)
                else:
                    self.note_local_widget(t.id, d)
                if self.cq and re.match(r"^(__init__|_?build\w*|setup\w*|_?init\w*|_?createUi\w*)$", self.f["name"]):
                    wc = _widget_kind_of(self.p, self.cq, val, self.local_types.get(t.id))
                    if wc:
                        self._note_local_widget_control(t.id, wc, t.lineno)

    # -------------------------------------------------------------- expressions
    def lock_from_expr(self, e: ast.AST) -> str | None:
        if isinstance(e, ast.Attribute) and _is_self(e.value) and self.cq and self.p.attr_kind(self.cq, e.attr) == "lock":
            for c in self.p.class_mro(self.cq):
                if e.attr in self.p.class_info[c]["locks"]:
                    return f"{c.rsplit('.', 1)[1]}.{e.attr}"
        if isinstance(e, ast.Call) and (dotted(e.func) or "").split(".")[-1] in ("QMutexLocker", "QReadLocker", "QWriteLocker") and e.args:
            return self.lock_from_expr(e.args[0])
        return None

    def resolve_callable(self, node: ast.AST) -> tuple[str | None, str | None, str | None]:
        """-> (qualified project function, unresolved_name, framework_slot)."""
        if isinstance(node, ast.Lambda):
            # Map lambda parameter names to their default expressions so patterns like
            # `lambda _, fn=self.handler: fn()` resolve the real target while still
            # catching `lambda _, fn=self.missing: fn()` and `lambda: missing()`.
            param_names = {a.arg for a in (node.args.posonlyargs + node.args.args + node.args.kwonlyargs)}
            default_map: dict[str, ast.AST] = {}
            pos_args = node.args.posonlyargs + node.args.args
            if node.args.defaults:
                for a, dv in zip(pos_args[-len(node.args.defaults):], node.args.defaults):
                    default_map[a.arg] = dv
            for a, dv in zip(node.args.kwonlyargs, node.args.kw_defaults):
                if dv is not None:
                    default_map[a.arg] = dv
            for n in ast.walk(node.body):
                if isinstance(n, ast.Call):
                    target = n.func
                    if isinstance(target, ast.Name) and target.id in param_names:
                        if target.id in default_map:
                            r = self.resolve_callable(default_map[target.id])
                            if r[0] or r[1] or r[2]:
                                return r
                        return None, None, "lambda-param"
                    r = self.resolve_callable(target)
                    if r[0] or r[1] or r[2]:
                        return r
            return None, None, "lambda"
        if isinstance(node, ast.Call):
            d = dotted(node.func) or ""
            if d.split(".")[-1] == "partial" and node.args:
                return self.resolve_callable(node.args[0])
            return None, None, f"callable:{d or 'call'}"
        if isinstance(node, ast.Attribute):
            if _is_self(node.value) and self.cq:
                q = self.p.find_method(self.cq, node.attr)
                if q:
                    return q, None, None
                if node.attr in QT_FRAMEWORK_SLOTS:
                    return None, None, f"framework:{node.attr}"
                return None, node.attr, None
            owner = None
            if isinstance(node.value, ast.Name) and node.value.id in self.local_types:
                owner = self.local_types[node.value.id]
            elif isinstance(node.value, ast.Attribute) and _is_self(node.value.value) and self.cq:
                owner = self.p.attr_type(self.cq, node.value.attr)
            if owner:
                q = self.p.find_method(owner, node.attr)
                if q:
                    return q, None, None
                if node.attr in QT_FRAMEWORK_SLOTS:
                    return None, None, f"framework:{node.attr}"
                return None, node.attr, None
            if node.attr in QT_FRAMEWORK_SLOTS:
                return None, None, f"framework:{node.attr}"
            # A method on a module / external object (e.g. conf.put, QSpinBox.setEnabled):
            # the callable definitely exists, it is simply outside the project's sources.
            return None, None, f"callable:{node.attr}"
        if isinstance(node, ast.Name):
            r = self.p.resolve_name(self.mi, node.id, self.local_imports)
            if r and r in self.p.class_index:
                r = self.p.find_method(r, "__init__")
            if r:
                return r, None, None
            if hasattr(builtins, node.id):
                return None, None, f"builtin:{node.id}"
            if node.id in self.local_vars:
                return None, None, f"local:{node.id}"
            return None, node.id, None
        return None, None, None

    def _note_local_widget_control(self, name: str, wc: str, line: int) -> None:
        if not self.cq:
            return
        obj = f"{self.f['name']}::{name}"
        skey = f"code::{self.cq}"
        for c in self.p.model["controls"]:
            if c.get("screen_key") == skey and c.get("object_name") == obj:
                self.local_widgets[name] = obj
                return
        self.p.model["controls"].append({
            "_code": True, "screen_key": skey, "object_name": obj, "widget_class": wc,
            "kind": INTERACTIVE_QT.get(wc, "control"), "text": "",
            "bbox": None, "source_span": span(self.mi.relpath, line),
            "ast_hash": text_hash(f"{self.cq}.{obj}"), "handlers": [], "referenced": False,
            "line": line,
        })
        self.local_widgets[name] = obj

    def receiver_control(self, recv: ast.AST) -> str | None:
        if isinstance(recv, ast.Name) and recv.id in self.local_widgets and self.cq:
            return f"code::{self.cq}::{self.local_widgets[recv.id]}"
        if isinstance(recv, ast.Attribute):
            # self.W / self.ui.W / dlg.W / self.dlg.W
            if _is_self(recv.value):
                return self.control_key(self.cq, recv.attr)
            if isinstance(recv.value, ast.Attribute) and _is_self(recv.value.value):
                if recv.value.attr == "ui":
                    return self.control_key(self.cq, recv.attr)
                t = self.p.attr_type(self.cq, recv.value.attr) if self.cq else None
                return self.control_key(t, recv.attr)
            if isinstance(recv.value, ast.Name) and recv.value.id in self.local_types:
                return self.control_key(self.local_types[recv.value.id], recv.attr)
            if isinstance(recv.value, ast.Name) and self.cq:
                # local dialog variable: dlg = ProtonDialog(...); dlg.btn_bg.clicked.connect(...)
                owner = self.local_types.get(recv.value.id)
                if owner:
                    return self.control_key(owner, recv.attr)
        return None

    def code_control_key(self, recv: ast.AST) -> str | None:
        """<dlg>.btn_ok.clicked.connect(...) with dlg = SettingsDialog(...) inside this class."""
        if not (isinstance(recv, ast.Attribute) and self.cq):
            return None
        if isinstance(recv.value, ast.Attribute) and _is_self(recv.value.value):
            t = self.p.attr_type(self.cq, recv.value.attr)
            if t and t in self.p.class_index:
                return self.control_key(t, recv.attr)
        if isinstance(recv.value, ast.Name):
            t = self.local_types.get(recv.value.id) or getattr(self, "_local_widget_types", {}).get(recv.value.id)
            if t and t in self.p.class_index:
                return self.control_key(t, recv.attr)
        return None

    def handle_connect(self, call: ast.Call) -> None:
        sig = call.func.value  # <recv>.<signal>
        if not isinstance(sig, ast.Attribute) or not call.args:
            return
        recv, signal = sig.value, sig.attr
        q, unres, fw = self.resolve_callable(call.args[0])
        h = {"symbol": q, "signal": signal, "span": span(self.mi.relpath, call.lineno), "unresolved_name": unres, "framework": fw}
        for key in (self.receiver_control(recv), self.code_control_key(recv)):
            if not key:
                continue
            for c in self.p.model["controls"]:
                if f"{c['screen_key']}::{c['object_name']}" == key:
                    c["handlers"].append(h)
            return
        # QTimer.timeout -> timer entry
        if isinstance(recv, ast.Attribute) and _is_self(recv.value) and self.cq and self.p.attr_kind(self.cq, recv.attr) == "timer" and q:
            self.p.model["entries"].append({"category": "ISR", "kind": "timer", "label": "定时触发任务", "entry_symbol": q,
                                            "source_span": span(self.mi.relpath, call.lineno), "ctx": "main_thread"})

    def tk_widget(self, call: ast.Call, ctor: str, assign_targets) -> None:
        kind = TK_WIDGETS[ctor]
        text = ""
        handler = None
        for kw in call.keywords:
            if kw.arg == "text" and isinstance(kw.value, ast.Constant):
                text = str(kw.value.value)
            if kw.arg == "command":
                handler = kw.value
        name = None
        for t in assign_targets or []:
            name = dotted(t)
        name = (name or f"{ctor}_{call.lineno}").replace("self.", "")
        screen_key = f"tk::{self.mi.relpath}"
        if screen_key not in self.p.tk_screens:
            self.p.tk_screens[screen_key] = screen_key
            self.p.model["screens"].append({"key": screen_key, "kind": "Tk", "object_name": Path(self.mi.relpath).stem, "title": "",
                                            "size": [640, 480], "source_span": span(self.mi.relpath, call.lineno)})
        ctrl = {"screen_key": screen_key, "object_name": name, "widget_class": f"tk.{ctor}", "kind": kind, "text": text, "bbox": None,
                "source_span": span(self.mi.relpath, call.lineno), "ast_hash": text_hash(ast.dump(call)), "handlers": [], "referenced": False}
        if handler is not None:
            q, unres, fw = self.resolve_callable(handler)
            ctrl["handlers"].append({"symbol": q, "signal": "command", "span": span(self.mi.relpath, call.lineno), "unresolved_name": unres, "framework": fw})
        self.p.model["controls"].append(ctrl)
        if "Tkinter" not in self.p.model["frameworks"]:
            self.p.model["frameworks"].append("Tkinter")

    def stub_for(self, call: ast.Call) -> tuple[str, dict] | tuple[None, None]:
        d = dotted(call.func)
        if not d:
            return None, None
        cands = [d]
        head, _, rest = d.partition(".")
        if head in self.mi.imports:
            full = self.mi.imports[head]
            cands.append(f"{full}.{rest}" if rest else full)
        if isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Name) and call.func.value.id in self.file_vars:
            cands.append(f"file.{call.func.attr}")
        for c in cands:
            if c in self.p.stub_match:
                return c, self.p.stub_match[c]
        return None, None

    def call(self, node: ast.Call, in_test: bool, managed: bool = False, with_var=None, assign_targets=None) -> None:
        func = node.func
        line = node.lineno
        d = dotted(func) or ""
        last = d.split(".")[-1]
        # signal/slot connections are bindings, not executed behaviour
        if isinstance(func, ast.Attribute) and func.attr == "connect":
            self.handle_connect(node)
            return
        if isinstance(func, ast.Attribute) and func.attr == "bind" and len(node.args) >= 2:
            key = self.receiver_control(func.value) if isinstance(func.value, ast.Attribute) else None
            if key:
                q, unres, fw = self.resolve_callable(node.args[1])
                for c in self.p.model["controls"]:
                    if f"{c['screen_key']}::{c['object_name']}" == key:
                        c["handlers"].append({"symbol": q, "signal": "bind", "span": span(self.mi.relpath, line), "unresolved_name": unres, "framework": fw})
                return
        if last in TK_WIDGETS and (d.startswith(("tk.", "ttk.", "tkinter.")) or self.mi.imports.get(last, "").startswith(("tkinter", "Tkinter"))):
            self.tk_widget(node, last, assign_targets)
        # argparse sub-commands: p = sub.add_parser("name"); p.set_defaults(func=handler)
        if last == "add_parser" and node.args and isinstance(node.args[0], ast.Constant) and assign_targets:
            for t in assign_targets:
                if isinstance(t, ast.Name):
                    self.parsers = getattr(self, "parsers", {})
                    self.parsers[t.id] = str(node.args[0].value)
        if last == "set_defaults" and isinstance(func, ast.Attribute):
            for kw in node.keywords:
                if kw.arg in ("func", "handler", "command"):
                    q, _, _ = self.resolve_callable(kw.value)
                    if q and not any(e["entry_symbol"] == q for e in self.p.model["entries"]):
                        pname = getattr(self, "parsers", {}).get(func.value.id if isinstance(func.value, ast.Name) else "", "")
                        self.p.model["entries"].append({"category": "CLI", "kind": "cli_subcommand",
                                                        "label": f"命令行子命令 {pname}".strip(), "entry_symbol": q,
                                                        "source_span": span(self.mi.relpath, line), "ctx": "main_thread"})
                        if "argparse" not in self.p.model["frameworks"]:
                            self.p.model["frameworks"].append("argparse")
        # thread / timer spawn
        if d in THREAD_CTORS or d in TIMER_THREAD_CTORS or self.mi.imports.get(d, "") in ("threading.Thread", "threading.Timer"):
            tgt = None
            for kw in node.keywords:
                if kw.arg in ("target", "function"):
                    tgt = kw.value
            if tgt is None and (d in TIMER_THREAD_CTORS) and len(node.args) >= 2:
                tgt = node.args[1]
            if tgt is not None:
                q, _, _ = self.resolve_callable(tgt)
                if q:
                    self.ev("spawn", line, target=q, kind="thread")
        # blind spots
        if d in ("eval", "exec", "compile"):
            self.ev("blind", line, kind="dynamic_eval", symbol=d, reason=f"{d}() executes code built at runtime")
        elif d == "getattr" and len(node.args) >= 2:
            if not isinstance(node.args[1], ast.Constant):
                self.ev("blind", line, kind="reflection", symbol="getattr", reason="getattr() with a runtime attribute name (dynamic dispatch)")
            elif isinstance(node.args[1].value, str) and _is_self(node.args[0]):
                sn = self.state_name_self(node.args[1].value)
                if sn:
                    self.ev("read", line, name=sn, in_test=False)
        elif d in ("importlib.import_module", "__import__") and node.args and not isinstance(node.args[0], ast.Constant):
            self.ev("blind", line, kind="dynamic_import", symbol=d, reason="module imported by a runtime-computed name")
        # locks
        if isinstance(func, ast.Attribute) and func.attr in LOCK_ACQ | LOCK_REL:
            lk = self.lock_from_expr(func.value)
            if lk:
                self.ev("lock" if func.attr in LOCK_ACQ else "unlock", line, name=lk)
                return
        # project calls
        resolved = None
        if isinstance(func, ast.Attribute) and _is_self(func.value) and self.cq:
            kind = self.p.attr_kind(self.cq, func.attr)
            if kind == "method":
                resolved = self.p.find_method(self.cq, func.attr)
        elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Attribute) and _is_self(func.value.value) and self.cq:
            attr = func.value.attr
            t = self.p.attr_type(self.cq, attr)
            if t:
                resolved = self.p.find_method(t, func.attr)
                sn = self.state_name_self(attr)
                if sn:
                    self.ev("read", line, name=sn, in_test=in_test)
            else:
                kind = self.p.attr_kind(self.cq, attr)
                if kind == "widget":
                    self.mark_referenced(self.control_key(self.cq, attr), line)
                elif kind == "state":
                    sn = self.state_name_self(attr)
                    if sn:
                        self.ev("read", line, name=sn, in_test=in_test)
                        if func.attr in MUTATORS:
                            self.ev("write", line, name=sn)
            for a in node.args:
                self.expr(a, in_test)
            for kw in node.keywords:
                self.expr(kw.value, in_test)
            if resolved:
                self.ev("call", line, name=resolved)
            return
        elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id in self.local_types:
            resolved = self.p.find_method(self.local_types[func.value.id], func.attr)
        elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Call) and isinstance(func.value.func, ast.Name):
            # ClassName(...).method(...)
            r = self.p.resolve_name(self.mi, func.value.func.id, self.local_imports)
            if r and r in self.p.class_index:
                resolved = self.p.find_method(r, func.attr)
        elif isinstance(func, ast.Name):
            r = self.p.resolve_name(self.mi, func.id, self.local_imports)
            if r and r in self.p.class_index:
                resolved = self.p.find_method(r, "__init__")
            elif r:
                resolved = r
        # file handle close
        if isinstance(func, ast.Attribute) and func.attr == "close" and isinstance(func.value, ast.Name) and func.value.id in self.res_vars:
            self.ev("close", line, var=func.value.id, kind="file", call="close")
        # externals (stubs)
        sname, stub = self.stub_for(node)
        if stub:
            hier_faults = [{"id": f["id"], "zh": f.get("zh", f["id"]), "exc": f.get("exc", f["id"])} for f in stub.get("faults", []) or []]
            self.ev("ext", line, name=sname, stub=stub["name"], category=stub.get("category", ""), faults=hier_faults)
            if stub.get("resource"):
                var = None
                if with_var is not None and isinstance(with_var, ast.Name):
                    var = with_var.id
                elif assign_targets:
                    for t in assign_targets:
                        var = dotted(t)
                if var:
                    self.file_vars.add(var)
                    self.res_vars[var] = {"line": line}
                self.ev("open", line, kind=stub["resource"], call=sname, var=var, managed=managed)
        for a in node.args:
            if not isinstance(a, ast.Lambda):
                self.expr(a, in_test)
        for kw in node.keywords:
            if not isinstance(kw.value, ast.Lambda):
                self.expr(kw.value, in_test)
        if isinstance(func, ast.Attribute):
            self.expr(func.value, in_test)
        if resolved:
            self.ev("call", line, name=resolved)

    def expr(self, node: ast.AST, in_test: bool, managed: bool = False, with_var=None, assign_targets=None) -> None:
        if node is None:
            return
        if isinstance(node, ast.Call):
            self.call(node, in_test, managed=managed, with_var=with_var, assign_targets=assign_targets)
            return
        if isinstance(node, ast.Lambda):
            return
        if isinstance(node, ast.Attribute):
            if _is_self(node.value) and self.cq:
                kind = self.p.attr_kind(self.cq, node.attr)
                if kind == "widget":
                    self.mark_referenced(self.control_key(self.cq, node.attr), node.lineno)
                elif kind == "state" and isinstance(node.ctx, ast.Load):
                    sn = self.state_name_self(node.attr)
                    if sn:
                        self.ev("read", node.lineno, name=sn, in_test=in_test)
                return
            if isinstance(node.value, ast.Attribute) and _is_self(node.value.value) and node.value.attr == "ui" and self.cq:
                self.mark_referenced(self.control_key(self.cq, node.attr), node.lineno)
                return
            if isinstance(node.value, ast.Name) and node.value.id in self.local_types:
                self.mark_referenced(self.control_key(self.local_types[node.value.id], node.attr), node.lineno)
            self.expr(node.value, in_test)
            return
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            if node.id in self.local_widgets:
                obj = self.local_widgets[node.id]
                for c in self.p.model["controls"]:
                    if c.get("object_name") == obj:
                        c["referenced"] = True
            if node.id in self.mi.globals and node.id not in self.mi.functions:
                self.ev("read", node.lineno, name=f"{self.mi.qname}.{node.id}", in_test=in_test)
            if node.id.isupper():
                self.ev("const", node.lineno, name=node.id)
            return
        if isinstance(node, (ast.BoolOp, ast.Compare, ast.UnaryOp)) or in_test:
            for c in ast.iter_child_nodes(node):
                if isinstance(c, ast.expr):
                    self.expr(c, in_test)
            return
        for c in ast.iter_child_nodes(node):
            if isinstance(c, ast.expr):
                self.expr(c, in_test)
            elif isinstance(c, ast.comprehension):
                self.expr(c.iter, in_test)
                for cond in c.ifs:
                    self.expr(cond, in_test)

CODED_QT_TOPS = set(TOPLEVEL_QT) | {"QFrame"}
_ICON_NAMES = {
    "ucbtnimg1_backgroundimage": "关闭",
    "btnrefresh_moveoutimage": "刷新",
    "bntstart_moveoutimage": "单次",
    "btnset_backgroundimage": "设置",
    "连续": "连续",
    "mt-360切图测量页面-200928-32": "连续采集",
}


def _calls_on_attr(cnode, attr):
    out = []
    for n in ast.walk(cnode):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and dotted(n.func.value) == "self." + attr:
            out.append(n)
    return out


def _icon_label(name):
    base = Path(str(name or "")).stem.lower()
    return _ICON_NAMES.get(base, "")


def _func_node(proj, qname):
    if qname in proj.class_index:
        mi, cnode = proj.class_index[qname]
        return cnode
    mod, _, fn = qname.rpartition(".")
    if mod in proj.modules:
        return proj.modules[mod].functions.get(fn)
    if "." in mod:
        mod2, _, cls = mod.rpartition(".")
        cq = mod2 + "." + cls
        if cq in proj.class_index:
            mi, cnode = proj.class_index[cq]
            for item in cnode.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == fn:
                    return item
    return None


def _widget_kind_of(proj, cq, call, local_type=None):
    if not isinstance(call, ast.Call):
        return ""
    d = dotted(call.func) or ""
    last = d.split(".")[-1]
    if last in INTERACTIVE_QT:
        return last
    if cq and isinstance(call.func, ast.Attribute) and _is_self(call.func.value):
        q = proj.find_method(cq, call.func.attr)
        if q:
            node = _func_node(proj, q)
            if node is not None:
                if getattr(node, "returns", None) is not None:
                    ret = (dotted(node.returns) or "").split(".")[-1]
                    if ret in INTERACTIVE_QT:
                        return ret
                if re.search(r"make|build|create|new", call.func.attr, re.I):
                    wc = _method_makes_widget(proj, q)
                    if wc:
                        return wc
    if local_type and cq:
        wc = _class_makes_widget(proj, local_type)
        if wc:
            return wc
    return ""


def _method_makes_widget(proj, qname):
    node = _func_node(proj, qname)
    if node is None:
        return ""
    targets = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute):
            wc = _widget_from_call(proj, n, qname)
            if wc:
                targets.add(wc)
        if isinstance(n, (ast.Assign, ast.AnnAssign)) and getattr(n, "value", None) is not None:
            if isinstance(n.value, ast.Call):
                wc = _widget_from_call(proj, n.value, qname)
                if wc:
                    tgts = n.targets if isinstance(n, ast.Assign) else [n.target]
                    names = {a.attr for t in tgts for a in (t.elts if isinstance(t, ast.Tuple) else [t])
                             if isinstance(a, ast.Attribute)}
                    for c in ast.walk(node):
                        if isinstance(c, ast.Attribute) and _is_self(c.value) and c.attr in names:
                            targets.add(wc)
    return next(iter(targets), "")


def _widget_from_call(proj, call, owner_q=None):
    last = (dotted(call.func) or "").split(".")[-1]
    if last in INTERACTIVE_QT:
        return last
    if last == "append" and getattr(call, "args", None):
        for a in call.args:
            wc = _widget_from_call(proj, a, owner_q) if isinstance(a, ast.Call) else ""
            if wc:
                return wc
    return ""


def _class_makes_widget(proj, cq):
    if cq not in proj.class_index:
        return ""
    mi, cnode = proj.class_index[cq]
    top = _topmost_qt_base(proj, cq)
    if top in INTERACTIVE_QT:
        return top
    return ""


def _code_controls_in_class(proj, cq):
    out = []
    for c in proj.model["controls"]:
        if not c.get("_code"):
            continue
        sk = c.get("screen_key") or ""
        if sk.startswith("code::") and sk.count("::") == 1 and sk[6:] == cq:
            out.append(c)
    return out


def _code_window_title(proj, cq):
    mi, cnode = proj.class_index[cq]
    for n in ast.walk(cnode):
        if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                and _is_self(n.func.value) and n.func.attr == "setWindowTitle" and n.args
                and isinstance(n.args[0], ast.Constant) and isinstance(n.args[0].value, str)):
            return n.args[0].value
    return cq.rsplit(".", 1)[1]


def _code_receiver_method(proj, cq, obj, methods):
    """Call like self.cb_fmt.addItem(...) / self.tb_name.setText(...) -> first string arg."""
    mi, cnode = proj.class_index[cq]
    for n in ast.walk(cnode):
        if not isinstance(n, ast.Call) or not isinstance(n.func, ast.Attribute):
            continue
        if n.func.attr not in methods:
            continue
        if dotted(n.func.value) != "self." + obj:
            continue
        for a in n.args:
            if isinstance(a, ast.Constant) and isinstance(a.value, str) and a.value.strip():
                return a.value.strip()
            if isinstance(a, ast.Tuple):
                for e in a.elts:
                    if isinstance(e, ast.Constant) and isinstance(e.value, str) and e.value.strip():
                        return e.value.strip()
    return ""


def _coded_control_text(proj, cq, obj, line, wc):
    mi, cnode = proj.class_index[cq]
    var = obj.split("::", 1)[1] if "::" in obj else obj
    method = _enclosing_method(cnode, line)
    if method is None:
        method = next((x for x in cnode.body if isinstance(x, (ast.FunctionDef, ast.AsyncFunctionDef)) and x.name == "__init__"), None)
    attr_method = method if method is not None and method.name != "__init__" else None
    if method is not None and wc in ("QPushButton", "QToolButton") and "::" not in obj:
        for n in ast.walk(method):
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in ("addRow", "addWidget", "addLayout") \
                    and n.args and any((dotted(a) or "") in ("self." + var, var) for a in n.args):
                for a in n.args:
                    if isinstance(a, ast.Constant) and isinstance(a.value, str) and a.value.strip():
                        return a.value.strip()
    if wc in ("QPushButton", "QToolButton"):
        for n in ast.walk(cnode):
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "setText" \
                    and dotted(n.func.value) == "self." + obj and n.args \
                    and isinstance(n.args[0], ast.Constant) and isinstance(n.args[0].value, str):
                return n.args[0].value.strip()
        for n in _calls_on_attr(cnode, var):
            if n.func.attr == "setIcon":
                for a in n.args:
                    for s in ast.walk(a):
                        if isinstance(s, ast.Constant) and isinstance(s.value, str):
                            lab = _icon_label(s.value)
                            if lab:
                                return lab
            if n.func.attr == "setToolTip":
                for a in n.args:
                    if isinstance(a, ast.Constant) and isinstance(a.value, str) and a.value.strip() \
                            and "\n" not in a.value and len(a.value.strip()) <= 12 \
                            and var.startswith(("btn_", "bnt_")) and False:
                        return a.value.strip()
        for n in ast.walk(cnode):
            if not isinstance(n, (ast.Assign, ast.AnnAssign)) or n.lineno != line or n.value is None:
                continue
            vals = [s.value for s in ast.walk(n.value) if isinstance(s, ast.Constant) and isinstance(s.value, str)]
            for s in vals:
                lab = _icon_label(s)
                if lab:
                    return lab
            if isinstance(n.value, ast.Call) and (dotted(n.value.func) or "").split(".")[-1] in ("QPushButton", "setText"):
                for s in vals:
                    if s.strip():
                        return s.strip()
        if attr_method is not None:
            return _label_near_in_method(proj, mi, cq, attr_method, var, line)
        return ""
    # form/layout labels: only look directly at addRow / addWidget rows inside the same method
    own = None
    for item in cnode.body:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.lineno <= line <= (item.end_lineno or item.lineno):
            own = item
            break
    if own is not None:
        for n in ast.walk(own):
            if not isinstance(n, ast.Call) or not isinstance(n.func, ast.Attribute):
                continue
            if n.func.attr not in ("addRow", "addWidget", "addLayout") or not n.args:
                continue
            refs = [dotted(a) or "" for a in n.args]
            if ("self." + var in refs) or (var and var in refs):
                for a in n.args:
                    if isinstance(a, ast.Constant) and isinstance(a.value, str) and a.value.strip():
                        return a.value.strip()
    if wc in ("QLineEdit", "QTextEdit", "QPlainTextEdit"):
        for n in ast.walk(cnode):
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "setPlaceholderText" \
                    and dotted(n.func.value) == "self." + var and n.args and isinstance(n.args[0], ast.Constant):
                sv = n.args[0].value
                if isinstance(sv, str) and sv.strip():
                    return sv.strip()
    if wc in ("QCheckBox", "QRadioButton"):
        for n in ast.walk(cnode):
            if isinstance(n, (ast.Assign, ast.AnnAssign)) and n.lineno == line and n.value is not None:
                for s in ast.walk(n.value):
                    if isinstance(s, ast.Constant) and isinstance(s.value, str) and s.value.strip():
                        return s.value.strip()
        return ""
    return ""


def _enclosing_method(cnode, line):
    best = None
    for item in cnode.body:
        if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        end = item.end_lineno or item.lineno
        if item.lineno <= line <= end:
            return item
        if item.lineno <= line and (best is None or item.lineno > best.lineno):
            best = item
    return best


def _label_near_in_method(proj, mi, cq, method, var, line):
    """Find the QLabel created closest above the widget inside the same method."""
    best = None
    if method is None:
        return ""
    local_labels = []
    for n in ast.walk(method):
        if not isinstance(n, ast.Assign) or not isinstance(n.value, ast.Call):
            continue
        last = (dotted(n.value.func) or "").split(".")[-1]
        if last != "QLabel" or not n.value.args:
            continue
        a = n.value.args[0]
        if not (isinstance(a, ast.Constant) and isinstance(a.value, str) and a.value.strip()):
            continue
        txt = a.value.strip()
        local_labels.append((n.lineno, txt))
        local_labels.append((n.lineno, txt))
    named = {}
    for n in ast.walk(method):
        if isinstance(n, (ast.Assign, ast.AnnAssign)) and isinstance(n.value, ast.Call) \
                and (dotted(n.value.func) or "").split(".")[-1] == "QLabel" and n.value.args:
            a = n.value.args[0]
            if isinstance(a, ast.Constant) and isinstance(a.value, str) and a.value.strip():
                tgts = n.targets if isinstance(n, ast.Assign) else [n.target]
                for t in tgts:
                    if isinstance(t, ast.Name):
                        named[t.id] = a.value.strip()
                    elif isinstance(t, ast.Attribute):
                        named["self." + t.attr] = a.value.strip()
    # layout addRow("文字", widget)
    for n in ast.walk(method):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in ("addRow", "addWidget"):
            for a in n.args:
                if isinstance(a, ast.Constant) and isinstance(a.value, str) and a.value.strip():
                    if any((dotted(x) or "") in ("self." + var, var) for x in n.args):
                        return a.value.strip()
    cands = []
    for ln, txt in local_labels:
        if ln <= line:
            cands.append((line - ln, txt))
    for ln, txt in local_labels:
        if ln > line:
            cands.append((ln - line + 1000, txt))
    for k, txt in named.items():
        src = ""
        for n in ast.walk(method):
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and dotted(n.func.value) == k:
                src = txt
                break
    if cands:
        cands.sort()
        if cands[0][0] < 60:
            return cands[0][1]
    return ""


def _coded_bbox_from_geom(proj, cq, obj):
    mi, cnode = proj.class_index[cq]
    for n in ast.walk(cnode):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute):
            if dotted(n.func.value) != "self." + obj:
                continue
            vals = [int(a.value) for a in n.args
                    if isinstance(a, ast.Constant) and isinstance(a.value, (int, float))]
            if n.func.attr == "setGeometry" and len(vals) >= 4:
                return vals[:4]
            if n.func.attr == "move" and len(vals) >= 2:
                return [vals[0], vals[1], 120, 26]
    return None


def _resolve_param(proj, mi, cq, node):
    """Return list of handler dicts for a callback expression."""
    if isinstance(node, ast.Lambda):
        for inner in ast.walk(node.body):
            if isinstance(inner, ast.Call):
                r = _resolve_param(proj, mi, cq, inner.func)
                if r:
                    return r
        return [{"symbol": None, "unresolved_name": "<lambda>", "framework": None}]
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Attribute) and node.func.attr == "partial" and node.args:
            return _resolve_param(proj, mi, cq, node.args[0])
        return [{"symbol": None, "unresolved_name": None, "framework": None}]
    if isinstance(node, ast.Attribute) and _is_self(node.value):
        q = proj.find_method(cq, node.attr)
        if q:
            return [{"symbol": q, "unresolved_name": None, "framework": None}]
        if node.attr in QT_FRAMEWORK_SLOTS:
            return [{"symbol": None, "unresolved_name": None, "framework": "framework:" + node.attr}]
        return [{"symbol": None, "unresolved_name": node.attr, "framework": None}]
    if isinstance(node, ast.Name):
        r = proj.resolve_name(mi, node.id)
        if r:
            if r in proj.class_index:
                r = proj.find_method(r, "__init__") or r
            return [{"symbol": r, "unresolved_name": None, "framework": None}]
        return [{"symbol": None, "unresolved_name": node.id, "framework": None}]
    return []


def _code_bindings_for(proj, cq, obj, wc):
    mi, cnode = proj.class_index[cq]
    out = []
    for n in ast.walk(cnode):
        if not isinstance(n, ast.Call) or not isinstance(n.func, ast.Attribute):
            continue
        if n.func.attr != "connect" or not n.args or not isinstance(n.func.value, ast.Attribute):
            continue
        recv = n.func.value
        if dotted(recv.value) != "self." + obj:
            continue
        signal = recv.attr
        for cand in _resolve_param(proj, mi, cq, n.args[0])[:1]:
            h = dict(cand)
            h["signal"] = signal
            h["span"] = span(mi.relpath, n.lineno)
            out.append(h)
    return out


_GENERIC_LABELS = {
    "button": "按钮", "combobox": "下拉框", "lineedit": "输入框",
    "spinbox": "数值输入框", "slider": "滑块", "checkbox": "复选框",
    "radio": "单选框", "table": "表格", "list": "列表", "tree": "树形列表",
    "textedit": "文本框", "tabs": "选项卡",
}


def _code_label_for_input(proj, cq, obj, line):
    mi, cnode = proj.class_index[cq]
    method = None
    for item in cnode.body:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.lineno <= line <= (item.end_lineno or item.lineno):
            method = item
            break
    if method is None:
        return ""
    var = ""
    if "::" in obj:
        var = obj.split("::", 1)[1]
    for n in ast.walk(method):
        if not isinstance(n, ast.Call) or not isinstance(n.func, ast.Attribute):
            continue
        if n.func.attr not in ("addRow", "addWidget", "addLayout", "addWidget") or not n.args:
            continue
        refs = [dotted(a) or "" for a in n.args]
        if ("self." + var in refs) or (var and var in refs):
            for a in n.args:
                if isinstance(a, ast.Constant) and isinstance(a.value, str) and a.value.strip():
                    return a.value.strip()
    best = None
    for n in ast.walk(method):
        if not isinstance(n, ast.Call):
            continue
        last = (dotted(n.func) or "").split(".")[-1]
        if last != "QLabel" or not n.args:
            continue
        a = n.args[0]
        if not (isinstance(a, ast.Constant) and isinstance(a.value, str) and a.value.strip()):
            continue
        if n.lineno <= line and (best is None or n.lineno > best[0]):
            best = (n.lineno, a.value.strip())
    return best[1] if best else ""


def _code_label_for_new_button(proj, cq, var):
    if "::" in var:
        var = var.split("::", 1)[1]
    mi, cnode = proj.class_index[cq]
    for n in ast.walk(cnode):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "setText" \
                and isinstance(n.func.value, ast.Name) and n.func.value.id == var and n.args \
                and isinstance(n.args[0], ast.Constant) and isinstance(n.args[0].value, str):
            return n.args[0].value
    return ""


def _extract_code_qt(proj, ctrls_by_cq=None):
    screens = []
    controls = []
    for cq, info in proj.class_info.items():
        ctrls = (ctrls_by_cq or {}).get(cq) or _code_controls_in_class(proj, cq)
        if not ctrls:
            continue
        mi, cnode = proj.class_index[cq]
        cname = cq.rsplit(".", 1)[1]
        top = _topmost_qt_base(proj, cq)
        if top not in CODED_QT_TOPS:
            continue
        s = {"key": "code::" + cq, "kind": top, "object_name": cname,
             "title": _code_window_title(proj, cq),
             "size": [1222, 817] if top == "QMainWindow" else [900, 640],
             "source_span": span(mi.relpath, cnode.lineno)}
        if top == "QMainWindow":
            s["hint_category"] = "M"
        elif re.search(r"SetDialog|Setting|Config|Pref|Option", cname):
            s["hint_category"] = "S"
        elif top == "QDialog" or re.search(r"Dialog", cname):
            s["hint_category"] = "D"
        screens.append(s)
        seen = set()
        for ctrl in ctrls:
            obj = ctrl["object_name"]
            if obj in seen:
                continue
            seen.add(obj)
            wc = ctrl.get("widget_class") or ""
            if wc not in INTERACTIVE_QT:
                continue
            text = _coded_control_text(proj, cq, obj, ctrl.get("line", 0), wc)
            if not text and wc in ("QPushButton", "QToolButton"):
                text = _code_label_for_new_button(proj, cq, obj)
            if not text and wc not in ("QTableWidget", "QListWidget", "QTreeWidget"):
                text = _code_label_for_input(proj, cq, obj, ctrl.get("line", cnode.lineno))
            if not text:
                text = _GENERIC_LABELS.get(INTERACTIVE_QT.get(wc, ""), "控件")
            text = text.strip().rstrip("：:")
            handlers = _code_bindings_for(proj, cq, obj, wc) or list(ctrl.get("handlers", []))
            cc = {"screen_key": s["key"], "object_name": obj, "widget_class": wc,
                  "kind": INTERACTIVE_QT[wc], "text": text,
                  "bbox": _coded_bbox_from_geom(proj, cq, obj),
                  "source_span": span(mi.relpath, ctrl.get("line", cnode.lineno)),
                  "ast_hash": text_hash(cq + "." + obj), "handlers": handlers,
                  "referenced": bool(ctrl.get("referenced"))}
            controls.append(cc)
    for s in screens:
        _assign_code_bbox(proj, s, controls)
    return {"screens": screens, "controls": controls}


def _widget_class_from_call(proj, cq, call):
    d = dotted(call.func) or ""
    last = d.split(".")[-1]
    if last in INTERACTIVE_QT:
        return last
    if isinstance(call.func, ast.Attribute) and _is_self(call.func.value):
        q = proj.find_method(cq, call.func.attr)
        node = _func_node(proj, q) if q else None
        if node is not None and getattr(node, "returns", None) is not None:
            ret = (dotted(node.returns) or "").split(".")[-1]
            if ret in INTERACTIVE_QT:
                return ret
    return ""


def _assign_code_bbox(proj, s, controls):
    x, y = 16, 16
    for i, c in enumerate(controls):
        if c.get("screen_key") != s["key"]:
            continue
        if not c.get("bbox"):
            c["bbox"] = [x + (i % 4) * 190, y + (i // 4) * 44, 180, 34]


def _topmost_qt_base(proj, cq):
    for c in proj.class_mro(cq):
        mi, node = proj.class_index[c]
        for b in node.bases:
            last = (dotted(b) or "").split(".")[-1]
            if last in CODED_QT_TOPS:
                return last
    return "QWidget"


def extract_python(target, exclude=None):
    proj = PyProject(Path(target), exclude)
    model = proj.run()
    coded = _extract_code_qt(proj)
    for s in coded["screens"]:
        if not any(x.get("key") == s["key"] for x in model["screens"]):
            model["screens"].append(s)
    by_key = {(c["screen_key"], c["object_name"]): c for c in coded["controls"]}
    for c in model["controls"]:
        if not c.get("_code"):
            continue
        src = by_key.get((c.get("screen_key"), c.get("object_name")))
        if src:
            c["text"] = src.get("text") or c.get("text", "")
            c["bbox"] = src.get("bbox")
            if not c.get("handlers") and src.get("handlers"):
                c["handlers"] = list(src.get("handlers", []))
        c.pop("_code", None)
        c.pop("attr_line", None)
    if coded["controls"]:
        if "PySide6Code" not in model["frameworks"]:
            model["frameworks"].append("PySide6Code")
    return model
