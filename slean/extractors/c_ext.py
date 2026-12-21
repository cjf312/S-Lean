"""C extractor.

Backend order: libclang (only if importable *and* the shared library loads; used for exact
function extents) -> built-in pure-Python lexical/structural parser (always available).

The built-in parser performs: comment / string stripping (line numbers preserved),
preprocessor handling (#define budgets, function-like macro & conditional-compilation
blind spots), top-level declaration scan (functions, globals, struct members, locks,
function-pointer tables), and per-function token analysis (calls, global reads/writes,
lock primitives, malloc/free & fopen/fclose pairing with path-sensitive early-return
leak detection, return-value checks, function-pointer dynamic calls).
"""
from __future__ import annotations

import re
from pathlib import Path

from slean.common import iter_files, load_stubs, rel, span, text_hash
from slean.extractors.base import empty_model, merge_symbols, new_func

KEYWORDS = {"if", "else", "while", "for", "do", "switch", "case", "default", "return", "break", "continue", "goto", "sizeof",
            "typedef", "struct", "union", "enum", "static", "extern", "const", "volatile", "register", "inline", "auto",
            "signed", "unsigned", "short", "long", "int", "char", "float", "double", "void", "_Bool", "bool", "restrict",
            "__inline", "__forceinline", "__stdcall", "__cdecl", "WINAPI", "_Thread_local", "__thread"}
TYPE_WORDS = {"int", "char", "float", "double", "void", "short", "long", "signed", "unsigned", "_Bool", "bool", "size_t",
              "ssize_t", "FILE", "uint8_t", "uint16_t", "uint32_t", "uint64_t", "int8_t", "int16_t", "int32_t", "int64_t",
              "pthread_t", "HANDLE", "DWORD", "BOOL", "BYTE", "WORD", "LPVOID", "const", "volatile", "static", "struct",
              "unsigned", "register", "enum", "union"}
NOTIFY_RE = re.compile(r"printf|puts|perror|log|warn|error|report|assert|abort|exit", re.I)
TOKEN_RE = re.compile(r"[A-Za-z_]\w*|0[xX][0-9a-fA-F]+[uUlL]*|\d+\.?\d*(?:[eE][+-]?\d+)?[uUlLfF]*|->|\+\+|--|<<=|>>=|<<|>>|<=|>=|==|!=|&&|\|\||[+\-*/%&|^]=|::|\.\.\.|\S")
ASSIGN_OPS = {"=", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "<<=", ">>="}


def strip_c(text: str) -> str:
    """Remove comments and string/char literal contents, preserving offsets & newlines."""
    out = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == "/" and i + 1 < n and text[i + 1] == "/":
            j = text.find("\n", i)
            j = n if j < 0 else j
            out.append(" " * (j - i))
            i = j
        elif c == "/" and i + 1 < n and text[i + 1] == "*":
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            out.append(re.sub(r"[^\n]", " ", text[i:j]))
            i = j
        elif c in "\"'":
            j = i + 1
            while j < n and text[j] != c and text[j] != "\n":
                j += 2 if text[j] == "\\" else 1
            j = min(j + 1, n)
            out.append(c + re.sub(r"[^\n]", " ", text[i + 1:j - 1]) + (c if j - 1 > i else ""))
            i = j
        else:
            out.append(c)
            i += 1
    return "".join(out)


class Tok:
    __slots__ = ("v", "line", "pos")

    def __init__(self, v: str, line: int, pos: int):
        self.v, self.line, self.pos = v, line, pos

    def __repr__(self):
        return f"{self.v}@{self.line}"


def tokenize(clean: str) -> list[Tok]:
    toks = []
    line_starts = [0] + [m.end() for m in re.finditer(r"\n", clean)]
    import bisect

    for m in TOKEN_RE.finditer(clean):
        toks.append(Tok(m.group(0), bisect.bisect_right(line_starts, m.start()), m.start()))
    return toks


def match_close(toks: list[Tok], i: int, o: str = "(", c: str = ")") -> int:
    depth = 0
    for j in range(i, len(toks)):
        if toks[j].v == o:
            depth += 1
        elif toks[j].v == c:
            depth -= 1
            if depth == 0:
                return j
    return len(toks) - 1


def split_top(toks: list[Tok], sep: str = ",") -> list[list[Tok]]:
    parts, cur, d = [], [], 0
    for t in toks:
        if t.v in "([{":
            d += 1
        elif t.v in ")]}":
            d -= 1
        if t.v == sep and d == 0:
            parts.append(cur)
            cur = []
        else:
            cur.append(t)
    if cur:
        parts.append(cur)
    return parts


class CProject:
    def __init__(self, root: Path, exclude: Path | None):
        self.root, self.exclude = root, exclude
        self.model = empty_model("c")
        st = load_stubs("c")
        self.lock_acq = set(st.get("locks", {}).get("acquire", []))
        self.lock_rel = set(st.get("locks", {}).get("release", []))
        self.lock_types = set(st.get("locks", {}).get("types", []))
        self.spawn = set(st.get("spawn", []))
        self.res_open, self.res_close = {}, {}
        for r in st.get("resources", []) or []:
            for o in r.get("open", []) or []:
                self.res_open[o] = r["kind"]
            for c in r.get("close", []) or []:
                self.res_close[c] = r["kind"]
        self.stub_match = {}
        for s in st.get("stubs", []) or []:
            for mname in s.get("match", []) or []:
                self.stub_match[mname] = s
        self.files: list[tuple[str, str, list[Tok], str]] = []
        self.func_defs: dict[str, dict] = {}
        self.globals: dict[str, dict] = {}
        self.fp_vars: dict[str, list[str]] = {}
        self.fp_types: set[str] = set()
        self.typedef_names: set[str] = set()
        self.address_taken: dict[str, tuple[str, int]] = {}
        self.backend = "builtin"

    # ------------------------------------------------------------------ preprocessor
    def preprocess(self, relpath: str, raw: str, clean: str) -> str:
        lines = clean.split("\n")
        raw_lines = raw.split("\n")
        out = list(lines)
        i = 0
        guard_candidates = {}
        while i < len(lines):
            s = lines[i].strip()
            if s.startswith("#"):
                start = i
                full = s
                while out[i].rstrip().endswith("\\") and i + 1 < len(lines):
                    i += 1
                    full += " " + lines[i].strip()
                for k in range(start, i + 1):
                    out[k] = ""
                d = re.match(r"#\s*(\w+)\s*(.*)", full.replace("\\", " "))
                if d:
                    kw, rest = d.group(1), d.group(2).strip()
                    if kw == "define":
                        mm = re.match(r"([A-Za-z_]\w*)(\([^)]*\))?\s*(.*)", rest)
                        if mm:
                            name, args, body = mm.group(1), mm.group(2), mm.group(3).strip()
                            if guard_candidates.get(name) is not None:
                                guard_candidates[name] = None
                            elif args:
                                if re.search(r"\w\s*\(|##|#\w", body):
                                    self.model["blind_spots"].append({"kind": "complex_macro", "symbol": name,
                                                                      "reason": f"function-like macro {name}{args} expands to code invisible to the parser",
                                                                      "source_span": span(relpath, start + 1, i + 1)})
                            else:
                                num = re.match(r"^\(?\s*(-?(?:0[xX][0-9a-fA-F]+|\d+\.?\d*))[uUlLfF]*\s*\)?$", body)
                                if num:
                                    v = num.group(1)
                                    val = int(v, 16) if v.lower().startswith(("0x", "-0x")) else (float(v) if "." in v else int(v))
                                    self.model["budgets"].append({"name": name, "value": val, "source_span": span(relpath, start + 1), "origin": "c_define"})
                            merge_symbols(self.model, others=[name])
                    elif kw in ("ifndef",):
                        guard_candidates[rest.split()[0] if rest else ""] = start + 1
                        nxt = next((lines[k].strip() for k in range(start + 1, min(start + 3, len(lines))) if lines[k].strip()), "")
                        if not re.match(rf"#\s*define\s+{re.escape(rest.split()[0] if rest else '')}\b", nxt):
                            self._cond_blind(relpath, kw, rest, start + 1)
                    elif kw in ("if", "ifdef", "elif"):
                        if not re.match(r"^(0|1|defined\s*\(?\s*__cplusplus\s*\)?)$", rest):
                            self._cond_blind(relpath, kw, rest, start + 1)
            i += 1
        return "\n".join(out)

    def _cond_blind(self, relpath: str, kw: str, cond: str, line: int) -> None:
        self.model["blind_spots"].append({"kind": "conditional_compilation", "symbol": cond[:60],
                                          "reason": f"#{kw} {cond}: code inside depends on build-time configuration; only the textual union is analysed",
                                          "source_span": span(relpath, line)})

    # ------------------------------------------------------------------ libclang (optional)
    def try_libclang(self) -> dict[str, list[tuple[str, int, int]]] | None:
        try:
            from clang import cindex  # type: ignore

            idx = cindex.Index.create()
        except Exception:
            return None
        extents: dict[str, list[tuple[str, int, int]]] = {}
        try:
            for relpath, raw, _, _ in self.files:
                tu = idx.parse(str(self.root / relpath), args=["-I" + str(self.root)])
                for cur in tu.cursor.get_children():
                    if cur.kind == cindex.CursorKind.FUNCTION_DECL and cur.is_definition() and cur.location.file \
                            and Path(str(cur.location.file)).name == Path(relpath).name:
                        extents.setdefault(relpath, []).append((cur.spelling, cur.extent.start.line, cur.extent.end.line))
        except Exception:
            return None
        self.backend = "libclang+builtin"
        return extents

    # ------------------------------------------------------------------ load & top-level scan
    def load(self) -> None:
        m = self.model
        for p in iter_files(self.root, (".c", ".h"), self.exclude):
            r = rel(self.root, p)
            m["files_total"] += 1
            try:
                raw = p.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                m["parse_errors"].append({"file": r, "error": str(exc)})
                continue
            clean = self.preprocess(r, raw, strip_c(raw))
            toks = tokenize(clean)
            self.files.append((r, raw, toks, clean))
            m["files_parsed"] += 1
            merge_symbols(m, files=[p.name])
        for r, raw, toks, clean in self.files:
            self.scan_top(r, raw, toks)
        # libclang can confirm extents; the token analysis is shared
        ext = self.try_libclang()
        if ext:
            for r, lst in ext.items():
                for name, s, e in lst:
                    if name in self.func_defs:
                        self.func_defs[name]["start"], self.func_defs[name]["end"] = s, e

    def scan_top(self, relpath: str, raw: str, toks: list[Tok]) -> None:
        i, n = 0, len(toks)
        decl: list[Tok] = []
        while i < n:
            t = toks[i]
            if t.v == "{":
                if decl and decl[0].v in ("struct", "union", "enum") or (decl and decl[0].v == "typedef"):
                    j = match_close(toks, i, "{", "}")
                    # struct/union definition: skip body, keep collecting declarators until ';'
                    decl.append(Tok("{...}", t.line, t.pos))
                    i = j + 1
                    continue
                if any(d.v == "=" for d in decl):
                    j = match_close(toks, i, "{", "}")
                    init = toks[i + 1:j]
                    decl.append(Tok("{init}", t.line, t.pos))
                    decl_init = init
                    self._record_init(decl, decl_init, relpath)
                    i = j + 1
                    continue
                if decl and any(d.v == "(" for d in decl):
                    j = match_close(toks, i, "{", "}")
                    self._record_function(relpath, raw, decl, toks[i + 1:j], t, toks[j])
                    decl = []
                    i = j + 1
                    continue
                j = match_close(toks, i, "{", "}")
                i = j + 1
                decl = []
                continue
            if t.v == ";":
                if decl:
                    self._record_decl(relpath, raw, decl)
                decl = []
                i += 1
                continue
            decl.append(t)
            i += 1

    def _record_init(self, decl: list[Tok], init: list[Tok], relpath: str) -> None:
        names = [t.v for t in init if re.match(r"[A-Za-z_]\w*$", t.v)]
        # name of the variable being initialised = identifier before '[' or '='
        var = None
        for k, d in enumerate(decl):
            if d.v in ("[", "="):
                var = next((x.v for x in reversed(decl[:k]) if re.match(r"[A-Za-z_]\w*$", x.v) and x.v not in KEYWORDS), None)
                break
        if var:
            self._init_lists = getattr(self, "_init_lists", {})
            self._init_lists[var] = (names, decl[0].line, relpath)

    def _record_function(self, relpath: str, raw: str, decl: list[Tok], body: list[Tok], lb: Tok, rb: Tok) -> None:
        k = next(idx for idx, d in enumerate(decl) if d.v == "(")
        if k == 0:
            return
        name = decl[k - 1].v
        if name in KEYWORDS or not re.match(r"[A-Za-z_]\w*$", name):
            return
        pclose = match_close(decl, k)
        params = []
        for part in split_top(decl[k + 1:pclose]):
            ids = [x.v for x in part if re.match(r"[A-Za-z_]\w*$", x.v) and x.v not in KEYWORDS and x.v not in TYPE_WORDS]
            if ids:
                params.append(ids[-1])
        start_line = decl[0].line
        lines = raw.split("\n")
        src = "\n".join(lines[start_line - 1: rb.line])
        self.func_defs[name] = {"name": name, "file": relpath, "start": start_line, "end": rb.line, "body": body, "params": params,
                                "static": any(d.v == "static" for d in decl[:k]), "src": src}

    def _record_decl(self, relpath: str, raw: str, decl: list[Tok]) -> None:
        vals = [d.v for d in decl]
        if vals[0] == "typedef":
            if "(" in vals and "*" in vals:
                i = vals.index("*")
                if i + 1 < len(vals) and re.match(r"[A-Za-z_]\w*$", vals[i + 1]):
                    self.fp_types.add(vals[i + 1])
            ids = [v for v in vals if re.match(r"[A-Za-z_]\w*$", v) and v not in KEYWORDS]
            if ids:
                self.typedef_names.add(ids[-1])
            return
        is_extern = "extern" in vals
        # function prototype: ident '(' ... ')' with no '(*'
        if "(" in vals:
            k = vals.index("(")
            if not (k + 1 < len(vals) and vals[k + 1] == "*"):
                return
        for part in split_top(decl):
            pv = [d.v for d in part]
            fp_decl = "(" in pv and "*" in pv
            if fp_decl:
                star = pv.index("*")
                name = pv[star + 1] if star + 1 < len(pv) else None
            else:
                cut = len(pv)
                for sym in ("=", "["):
                    if sym in pv:
                        cut = min(cut, pv.index(sym))
                ids = [v for v in pv[:cut] if re.match(r"[A-Za-z_]\w*$", v) and v not in KEYWORDS]
                name = ids[-1] if ids else None
            if not name or name in KEYWORDS:
                continue
            type_tokens = set(vals)
            line = part[0].line if part else decl[0].line
            if any(t in self.fp_types for t in type_tokens) or fp_decl:
                self.fp_vars.setdefault(name, [])
            if name in self.globals and is_extern:
                continue
            if name in self.globals and not is_extern and self.globals[name].get("extern"):
                pass
            elif name in self.globals:
                continue
            kind = "lock" if type_tokens & self.lock_types else ("static" if "static" in type_tokens else "global")
            const = "const" in type_tokens and "*" not in pv
            self.globals[name] = {"kind": kind, "file": relpath, "line": line, "extern": is_extern, "const": const,
                                  "src": raw.split("\n")[line - 1] if line - 1 < len(raw.split("\n")) else name}

    # ------------------------------------------------------------------ run
    def run(self) -> dict:
        m = self.model
        self.load()
        init_lists = getattr(self, "_init_lists", {})
        for var, (names, line, relpath) in init_lists.items():
            if var not in self.globals:
                self.globals[var] = {"kind": "global", "file": relpath, "line": line, "extern": False, "const": False, "src": var}
            funcs_in = [x for x in names if x in self.func_defs]
            if funcs_in:
                self.fp_vars[var] = funcs_in
                for fn in funcs_in:
                    self.address_taken.setdefault(fn, (relpath, line))
        for name, g in self.globals.items():
            sp = span(g["file"], g["line"])
            if g["kind"] == "lock":
                m["locks"][name] = {"kind": "mutex", "source_span": sp, "ast_hash": text_hash(g["src"])}
            elif name in self.fp_vars:
                continue
            elif not g["const"]:
                m["states"][name] = {"kind": g["kind"] + "_variable", "scope": g["file"], "source_span": sp, "ast_hash": text_hash(g["src"])}
        for name, fd in self.func_defs.items():
            self.analyze(fd)
            merge_symbols(m, functions=[name])
        # entries
        if "main" in self.func_defs or "WinMain" in self.func_defs or "wmain" in self.func_defs:
            mn = next(x for x in ("main", "WinMain", "wmain") if x in self.func_defs)
            fd = self.func_defs[mn]
            m["entries"].append({"category": "CLI", "kind": "cli", "label": "程序启动入口", "entry_symbol": mn,
                                 "source_span": span(fd["file"], fd["start"], fd["end"]), "ctx": "main_thread"})
        spawned = {e["target"] for f in m["functions"].values() for e in f["events"] if e["t"] == "spawn"}
        for fn, (relpath, line) in sorted(self.address_taken.items()):
            if fn in spawned or fn not in self.func_defs:
                continue
            fd = self.func_defs[fn]
            m["entries"].append({"category": "CB", "kind": "callback", "label": "回调函数", "entry_symbol": fn,
                                 "source_span": span(fd["file"], fd["start"], fd["end"]), "ctx": "callback"})
        if not m["entries"]:
            for fn, fd in self.func_defs.items():
                if not fd["static"]:
                    m["entries"].append({"category": "CLI", "kind": "public_function", "label": "公开调用入口", "entry_symbol": fn,
                                         "source_span": span(fd["file"], fd["start"], fd["end"]), "ctx": "main_thread"})
        fw = set()
        for r, raw, _, _ in self.files:
            if "<pthread.h>" in raw:
                fw.add("pthread")
            if re.search(r"<windows\.h>", raw, re.I):
                fw.add("win32")
        m["frameworks"] = sorted(fw)
        m["parser_backend"] = self.backend
        return m

    # ------------------------------------------------------------------ function body analysis
    def analyze(self, fd: dict) -> None:
        body: list[Tok] = fd["body"]
        f = new_func(fd["name"], fd["name"], fd["file"], fd["start"], fd["end"], fd["src"], "c")
        f["ast_hash"] = text_hash(" ".join(t.v for t in body))
        f["norm_text"] = " ".join(t.v for t in body)
        self.model["functions"][fd["name"]] = f
        vals = [t.v for t in body]
        # locals: params + declared identifiers
        locals_: set[str] = set(fd["params"])
        for i, t in enumerate(body):
            if t.v in TYPE_WORDS or t.v in self.typedef_names or t.v in self.fp_types:
                j = i + 1
                while j < len(body) and body[j].v in ("*", "const", "volatile") or (j < len(body) and body[j].v in TYPE_WORDS):
                    j += 1
                if j < len(body) and re.match(r"[A-Za-z_]\w*$", body[j].v) and body[j].v not in KEYWORDS:
                    if j + 1 < len(body) and body[j + 1].v in ("=", ";", ",", "[", ")"):
                        if not (i > 0 and body[i - 1].v == "("):  # cast
                            locals_.add(body[j].v)
                            # comma separated declarators
                            k = j + 1
                            depth = 0
                            while k < len(body) and not (body[k].v == ";" and depth == 0):
                                if body[k].v in "([{":
                                    depth += 1
                                elif body[k].v in ")]}":
                                    depth -= 1
                                elif body[k].v == "," and depth == 0 and k + 1 < len(body):
                                    kk = k + 1
                                    while kk < len(body) and body[kk].v == "*":
                                        kk += 1
                                    if kk < len(body) and re.match(r"[A-Za-z_]\w*$", body[kk].v):
                                        locals_.add(body[kk].v)
                                if depth < 0:
                                    break
                                k += 1
        # test regions: parens after if/while/for/switch
        test_ranges: list[tuple[int, int]] = []
        for i, t in enumerate(body):
            if t.v in ("if", "while", "switch", "for") and i + 1 < len(body) and body[i + 1].v == "(":
                test_ranges.append((i + 1, match_close(body, i + 1)))
        in_test = [False] * len(body)
        for a, b in test_ranges:
            for k in range(a, b + 1):
                in_test[k] = True
        if all(v in (";", "return", "(", ")", "void") or v in fd["params"] for v in vals):
            f["is_noop"] = True
            f["branches"].append({"kind": "noop_body", "line": fd["start"], "detail": "function body is empty"})

        assigned_from: dict[int, str] = {}  # token idx of call name -> variable receiving its result
        for i in range(2, len(body)):
            if body[i - 1].v == "=" and re.match(r"[A-Za-z_]\w*$", body[i].v):
                k = i - 2
                if body[k].v == "]":
                    while k > 0 and body[k].v != "[":
                        k -= 1
                    k -= 1
                if k >= 0 and re.match(r"[A-Za-z_]\w*$", body[k].v):
                    assigned_from[i] = body[k].v
            # cast in between: x = (T *)malloc(...)
            if body[i - 1].v == ")" and re.match(r"[A-Za-z_]\w*$", body[i].v) and i + 1 < len(body) and body[i + 1].v == "(":
                k = i - 1
                depth = 0
                while k >= 0:
                    if body[k].v == ")":
                        depth += 1
                    elif body[k].v == "(":
                        depth -= 1
                        if depth == 0:
                            break
                    k -= 1
                if k >= 2 and body[k - 1].v == "=" and re.match(r"[A-Za-z_]\w*$", body[k - 2].v):
                    assigned_from[i] = body[k - 2].v

        def var_tested(var: str, after: int) -> bool:
            for a, b in test_ranges:
                if a > after and any(body[k].v == var for k in range(a, b + 1)):
                    return True
            return False

        returns = [i for i, t in enumerate(body) if t.v == "return"]
        events = f["events"]
        i = 0
        while i < len(body):
            t = body[i]
            v = t.v
            nxt = body[i + 1].v if i + 1 < len(body) else ""
            prv = body[i - 1].v if i > 0 else ""
            # (*fp)(...)
            if v == "(" and nxt == "*" and i + 3 < len(body) and body[i + 3].v == ")" and i + 4 < len(body) and body[i + 4].v == "(":
                sym = body[i + 2].v
                events.append({"t": "blind", "line": t.line, "kind": "function_pointer", "symbol": sym,
                               "reason": f"indirect call through function pointer '{sym}'", "candidates": self.fp_vars.get(sym, [])})
                i += 4
                continue
            if not re.match(r"[A-Za-z_]\w*$", v) or v in KEYWORDS:
                i += 1
                continue
            if nxt == "(":
                close = match_close(body, i + 1)
                args = split_top(body[i + 2:close])
                if prv in (".", "->"):
                    events.append({"t": "blind", "line": t.line, "kind": "function_pointer", "symbol": v,
                                   "reason": f"indirect call through struct member function pointer '{v}'", "candidates": []})
                elif v in self.lock_acq or v in self.lock_rel:
                    lk = next((x.v for x in (args[0] if args else []) if re.match(r"[A-Za-z_]\w*$", x.v)), None)
                    if lk:
                        events.append({"t": "lock" if v in self.lock_acq else "unlock", "line": t.line, "name": lk})
                elif v in self.func_defs:
                    events.append({"t": "call", "line": t.line, "name": v, "handlers": []})
                elif v in self.fp_vars or (v in locals_ and v not in self.func_defs and any(p == v for p in fd["params"]) and False):
                    events.append({"t": "blind", "line": t.line, "kind": "function_pointer", "symbol": v,
                                   "reason": f"call through function pointer variable '{v}'", "candidates": self.fp_vars.get(v, [])})
                if v in self.spawn and len(args) >= 3:
                    tgt_toks = [x.v for x in args[2] if re.match(r"[A-Za-z_]\w*$", x.v)]
                    tgt = tgt_toks[-1] if tgt_toks else None
                    if tgt in self.func_defs:
                        events.append({"t": "spawn", "line": t.line, "target": tgt, "kind": "thread"})
                elif v not in self.lock_acq and v not in self.lock_rel:
                    for a in args:
                        for x in a:
                            if x.v in self.func_defs and x.v != fd["name"]:
                                idx = body.index(x) if x in body else -1
                                if idx >= 0 and (idx + 1 >= len(body) or body[idx + 1].v != "("):
                                    self.address_taken.setdefault(x.v, (fd["file"], x.line))
                # externals
                stub = self.stub_match.get(v)
                if stub and v not in self.func_defs:
                    first_arg = [x.v for x in args[0]] if args else []
                    if not (v in ("fprintf", "fputs", "fflush", "fputc") and any(a in ("stderr", "stdout") for a in first_arg)):
                        recv = assigned_from.get(i)
                        checked = in_test[i] or (recv is not None and var_tested(recv, i))
                        faults = [{"id": x["id"], "zh": x.get("zh", x["id"]), "exc": None, "local": checked} for x in stub.get("faults", []) or []]
                        events.append({"t": "ext", "line": t.line, "name": v, "stub": stub["name"], "category": stub.get("category", ""),
                                       "faults": faults, "handlers": [], "checked": checked})
                if v in self.res_open and v not in self.func_defs:
                    recv = assigned_from.get(i)
                    leak_lines = self._leak_paths(body, i, close, recv, returns, test_ranges) if recv else []
                    no_close = recv is not None and not self._has_close(body, recv, close) and not self._escapes(body, recv, close)
                    events.append({"t": "open", "line": t.line, "kind": self.res_open[v], "call": v, "var": recv, "managed": False,
                                   "leak": bool(leak_lines) or no_close, "leak_lines": leak_lines or ([fd["end"]] if no_close else [])})
                if v in self.res_close and v not in self.func_defs:
                    var = next((x.v for x in (args[0] if args else []) if re.match(r"[A-Za-z_]\w*$", x.v)), None)
                    events.append({"t": "close", "line": t.line, "kind": self.res_close[v], "call": v, "var": var})
                i += 1
                continue
            # fp table call: name [ ... ] (
            if nxt == "[":
                cb = match_close(body, i + 1, "[", "]")
                if cb + 1 < len(body) and body[cb + 1].v == "(" and (v in self.fp_vars or v not in self.globals or True):
                    if v in self.fp_vars or v not in locals_:
                        events.append({"t": "blind", "line": t.line, "kind": "function_pointer_table", "symbol": v,
                                       "reason": f"dynamic dispatch through function-pointer table '{v}[...]'",
                                       "candidates": self.fp_vars.get(v, [])})
                        i = cb + 1
                        continue
            # budgets
            if v.isupper() and len(v) > 1:
                events.append({"t": "const", "line": t.line, "name": v})
            # globals
            if v in self.globals and v not in locals_ and prv not in (".", "->") and v not in self.fp_vars:
                g = self.globals[v]
                if g["kind"] == "lock" or g["const"]:
                    i += 1
                    continue
                name = v
                j = i + 1
                if j < len(body) and body[j].v in (".", "->") and j + 1 < len(body):
                    member = f"{v}.{body[j + 1].v}"
                    if member not in self.model["states"]:
                        gs = self.model["states"].get(v)
                        if gs:
                            self.model["states"][member] = dict(gs, kind="struct_member")
                    name = member
                    j += 2
                while j < len(body) and body[j].v == "[":
                    j = match_close(body, j, "[", "]") + 1
                op = body[j].v if j < len(body) else ""
                if op in ASSIGN_OPS:
                    if op != "=":
                        events.append({"t": "read", "line": t.line, "name": name, "in_test": in_test[i]})
                    events.append({"t": "write", "line": t.line, "name": name})
                elif op in ("++", "--") or prv in ("++", "--"):
                    events.append({"t": "read", "line": t.line, "name": name, "in_test": in_test[i]})
                    events.append({"t": "write", "line": t.line, "name": name})
                elif prv == "&" and not in_test[i]:
                    events.append({"t": "read", "line": t.line, "name": name, "in_test": False})
                    events.append({"t": "write", "line": t.line, "name": name})
                else:
                    events.append({"t": "read", "line": t.line, "name": name, "in_test": in_test[i]})
            i += 1
        # memset/memcpy destination writes: memcpy(g, ...) -> write g
        for e_i, t in enumerate(body):
            if t.v in ("memcpy", "memset", "memmove", "strcpy", "strncpy", "sprintf", "snprintf", "fread") and e_i + 1 < len(body) and body[e_i + 1].v == "(":
                close = match_close(body, e_i + 1)
                args = split_top(body[e_i + 2:close])
                if args:
                    dest_idx = 0 if t.v != "fread" else 0
                    ids = [x.v for x in args[dest_idx] if x.v in self.globals and x.v not in locals_]
                    for g in ids[:1]:
                        if g in self.model["states"]:
                            events.append({"t": "write", "line": t.line, "name": g})
        events.sort(key=lambda e: e["line"])
        # branches: early returns & error handling
        checked_vars = {e2.get("var") for e2 in events if e2["t"] == "open"} | set(assigned_from.values())
        for a, b in test_ranges:
            kw = body[a - 1].v
            if kw != "if":
                continue
            cond_ids = {body[k].v for k in range(a, b + 1)}
            # body of the if
            s = b + 1
            if s < len(body) and body[s].v == "{":
                e_ = match_close(body, s, "{", "}")
            else:
                e_ = s
                while e_ < len(body) and body[e_].v != ";":
                    e_ += 1
            blk = [x.v for x in body[s:e_ + 1]]
            if "return" in blk and len([x for x in blk if x == ";"]) <= 2:
                notifies = any(NOTIFY_RE.search(x) for x in blk if re.match(r"[A-Za-z_]\w*$", x))
                is_err = bool(cond_ids & checked_vars) and ("NULL" in cond_ids or "!" in cond_ids or "0" in cond_ids or "<" in cond_ids or "!=" in cond_ids or "==" in cond_ids)
                guard = [x for x in cond_ids if x in self.model["states"]]
                if is_err or notifies:
                    f["branches"].append({"kind": "error_handling", "line": body[a].line, "detail": " ".join(body[k].v for k in range(a, b + 1))[:120]})
                else:
                    f["branches"].append({"kind": "early_return_silent", "line": body[a].line,
                                          "detail": " ".join(body[k].v for k in range(a, b + 1))[:120], "guard_states": guard})

    @staticmethod
    def _has_close(body: list[Tok], var: str, after: int) -> bool:
        for k in range(after, len(body) - 2):
            if body[k].v in ("fclose", "free", "close", "closesocket", "CloseHandle", "closedir", "pclose") and body[k + 1].v == "(" \
                    and body[k + 2].v == var:
                return True
        return False

    @staticmethod
    def _escapes(body: list[Tok], var: str, after: int) -> bool:
        for k in range(after, len(body) - 1):
            if body[k].v == "return" and body[k + 1].v == var:
                return True
            if body[k].v == var and k + 1 < len(body) and body[k - 1].v == "=" and k >= 2 and body[k - 2].v not in ("(",):
                # stored somewhere else: x->fp = var / g = var
                return True
        return False

    def _leak_paths(self, body, open_i, open_close, var, returns, test_ranges) -> list[int]:
        close_i = None
        for k in range(open_close, len(body) - 2):
            if body[k].v in ("fclose", "free", "close", "closesocket", "CloseHandle", "closedir", "pclose") and body[k + 1].v == "(" and body[k + 2].v == var:
                close_i = k
                break
        # null-check blocks protect returns inside them
        protected: list[tuple[int, int]] = []
        for a, b in test_ranges:
            ids = [body[k].v for k in range(a, b + 1)]
            if var in ids and ("NULL" in ids or "!" in ids or "0" in ids or "nullptr" in ids):
                s = b + 1
                if s < len(body) and body[s].v == "{":
                    protected.append((s, match_close(body, s, "{", "}")))
                else:
                    e = s
                    while e < len(body) and body[e].v != ";":
                        e += 1
                    protected.append((s, e))
        # blocks that close the resource before returning are fine
        leaks = []
        for r in returns:
            if r <= open_i:
                continue
            if close_i is not None and r > close_i:
                continue
            if any(a <= r <= b for a, b in protected):
                continue
            # a close of var between the enclosing block start and the return?
            k = r - 1
            closed_here = False
            while k > open_close and body[k].v not in ("{", "}"):
                if body[k].v in self.res_close and k + 2 < len(body) and body[k + 2].v == var:
                    closed_here = True
                k -= 1
            if k > open_close and body[k].v == "{":
                kk = k
                while kk < r:
                    if body[kk].v in self.res_close and kk + 2 < len(body) and body[kk + 2].v == var:
                        closed_here = True
                    kk += 1
            if closed_here or (r + 1 < len(body) and body[r + 1].v == var):
                continue
            leaks.append(body[r].line)
        return leaks


def extract_c(target: Path, exclude: Path | None = None) -> dict:
    return CProject(Path(target), exclude).run()
