"""Shared helpers: hashing, output layout, JSON IO, YAML loading with a dependency-free fallback."""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent

# ---------------------------------------------------------------------------
# Output layout
# ---------------------------------------------------------------------------
LAYOUT = {
    "facts": "01_facts/facts.json",
    "manifest": "01_facts/ui_manifest.json",
    "screens_dir": "01_ui_screenshots",
    "guide": "01_ui_screenshots/manual_screenshot_guide.json",
    "verified": "02_slean_verified/verified_features.json",
    "bugs": "02_slean_verified/bug_report.json",
    "dynamic": "02_slean_verified/dynamic_report.json",
    "nl": "03_natural_language/features_nl.md",
    "nl_draft": "03_natural_language/features_nl.draft.md",
    "html": "03_natural_language/index.html",
    "index": "04_query_index/index.json",
}


def out_path(out_dir: str | Path, key: str) -> Path:
    return Path(out_dir) / LAYOUT[key]


def write_json(path: str | Path, data: Any) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def read_json(path: str | Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Hashing
# ---------------------------------------------------------------------------
_WS = re.compile(r"\s+")


def text_hash(text: str) -> str:
    """Whitespace-insensitive structural hash (sha1, 16 hex chars)."""
    return hashlib.sha1(_WS.sub(" ", text).strip().encode("utf-8")).hexdigest()[:16]


def span(file: str, start: int, end: int | None = None) -> dict:
    return {"file": file.replace("\\", "/"), "start_line": int(start), "end_line": int(end if end is not None else start)}


# ---------------------------------------------------------------------------
# YAML: PyYAML if available, else a small YAML-subset parser
# (block mappings, block sequences, inline [a, b] lists, scalars, comments)
# ---------------------------------------------------------------------------
def _scalar(tok: str) -> Any:
    tok = tok.strip()
    if tok == "":
        return None
    if (tok[0] == tok[-1]) and tok[0] in "'\"" and len(tok) >= 2:
        return tok[1:-1]
    if tok.startswith("[") and tok.endswith("]"):
        inner = tok[1:-1].strip()
        if not inner:
            return []
        return [_scalar(x) for x in _split_inline(inner)]
    low = tok.lower()
    if low in ("true", "yes"):
        return True
    if low in ("false", "no"):
        return False
    if low in ("null", "~"):
        return None
    try:
        return int(tok)
    except ValueError:
        pass
    try:
        return float(tok)
    except ValueError:
        return tok


def _split_inline(s: str) -> list[str]:
    parts, cur, q = [], "", None
    for ch in s:
        if q:
            cur += ch
            if ch == q:
                q = None
        elif ch in "'\"":
            q = ch
            cur += ch
        elif ch == ",":
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    if cur.strip():
        parts.append(cur)
    return parts


def _strip_comment(line: str) -> str:
    q = None
    for i, ch in enumerate(line):
        if q:
            if ch == q:
                q = None
        elif ch in "'\"":
            q = ch
        elif ch == "#" and (i == 0 or line[i - 1] in " \t"):
            return line[:i].rstrip()
    return line.rstrip()


def mini_yaml_load(text: str) -> Any:
    lines = []
    for raw in text.splitlines():
        s = _strip_comment(raw)
        if s.strip() and s.strip() != "---":
            lines.append((len(s) - len(s.lstrip(" ")), s.strip()))
    pos = 0

    def parse_block(indent: int) -> Any:
        nonlocal pos
        if pos >= len(lines):
            return None
        if lines[pos][1].startswith("- ") or lines[pos][1] == "-":
            return parse_seq(lines[pos][0])
        return parse_map(lines[pos][0])

    def parse_map(indent: int) -> dict:
        nonlocal pos
        out: dict = {}
        while pos < len(lines) and lines[pos][0] == indent and not lines[pos][1].startswith("- "):
            key, _, rest = lines[pos][1].partition(":")
            pos += 1
            key = _scalar(key)
            if rest.strip():
                out[key] = _scalar(rest)
            elif pos < len(lines) and (lines[pos][0] > indent or (lines[pos][0] == indent and lines[pos][1].startswith("- "))):
                out[key] = parse_block(lines[pos][0])
            else:
                out[key] = None
        return out

    def parse_seq(indent: int) -> list:
        nonlocal pos
        out: list = []
        while pos < len(lines) and lines[pos][0] == indent and (lines[pos][1].startswith("- ") or lines[pos][1] == "-"):
            item = lines[pos][1][1:].strip()
            if not item:
                pos += 1
                out.append(parse_block(lines[pos][0]) if pos < len(lines) and lines[pos][0] > indent else None)
                continue
            m = re.match(r"^([A-Za-z_][\w\-]*|'[^']*'|\"[^\"]*\")\s*:(\s|$)", item)
            if m and not item.startswith("["):
                # mapping item: rewrite current line as a map line at indent+2
                lines[pos] = (indent + 2, item)
                out.append(parse_map(indent + 2))
            else:
                pos += 1
                out.append(_scalar(item))
        return out

    return parse_block(0) if lines else None


def load_yaml(path: str | Path) -> Any:
    text = Path(path).read_text(encoding="utf-8")
    try:
        import yaml  # type: ignore

        return yaml.safe_load(text)
    except ImportError:
        return mini_yaml_load(text)


def stubs_dir() -> Path:
    env = os.environ.get("SLEAN_STUBS_DIR")
    return Path(env) if env else REPO_ROOT / "stubs"


_STUB_CACHE: dict[str, dict] = {}


def load_stubs(lang: str) -> dict:
    if lang not in _STUB_CACHE:
        p = stubs_dir() / f"{lang}_stubs.yaml"
        _STUB_CACHE[lang] = load_yaml(p) if p.exists() else {"stubs": []}
    return _STUB_CACHE[lang]


# ---------------------------------------------------------------------------
# Status vocabulary
# ---------------------------------------------------------------------------
STATUS_ZH = {
    "VERIFIED_OK": "当前规则未发现问题",
    "IMPLEMENTED_WITH_RISKS": "存在风险",
    "BROKEN_OR_INCOMPLETE": "尝试实现但未成功",
}
STATUS_TAG = {k: f"【{v}】" for k, v in STATUS_ZH.items()}

SCREEN_ZH = {
    "M": "主界面", "S": "设置界面", "D": "弹窗", "W": "子窗口", "T": "工具栏",
    "CLI": "程序入口", "CB": "后台/回调任务", "ISR": "定时/硬件触发任务",
}
SCREEN_DIR = {"M": "Main", "S": "Settings", "D": "Dialog", "W": "SubWindow", "T": "Toolbar"}

PORT_ID_RE = re.compile(r"\b([A-Z]{1,3})-(\d{2,3})\b")
BRACKET_ID_RE = re.compile(r"\[([A-Z]{1,4})-(\d{2,4})\]")

CJK_FONT_CANDIDATES = [
    "C:/Windows/Fonts/msyh.ttc", "C:/Windows/Fonts/msyh.ttf", "C:/Windows/Fonts/simhei.ttf",
    "C:/Windows/Fonts/simsun.ttc", "/System/Library/Fonts/PingFang.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc", "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/arphic/uming.ttc",
]

IGNORED_DIRS = {".git", ".svn", "__pycache__", ".venv", "venv", "env", "node_modules", "build", "dist",
                "vendor", "third_party", "slean_report", ".idea", ".vscode", "slean_output", ".pytest_cache", ".mypy_cache"}


EXTRA_EXCLUDES: list[Path] = []  # set by extract_project from --exclude


def iter_files(root: Path, exts: tuple[str, ...], exclude=None):
    root = Path(root)
    if exclude is None:
        excl = set()
    elif isinstance(exclude, (list, tuple, set)):
        excl = {Path(e).resolve() for e in exclude}
    else:
        excl = {Path(exclude).resolve()}
    excl |= {e.resolve() for e in EXTRA_EXCLUDES}
    for dirpath, dirnames, filenames in os.walk(root):
        dp = Path(dirpath)
        dirnames[:] = sorted(d for d in dirnames if d not in IGNORED_DIRS and not d.startswith("slean_out")
                             and (dp / d).resolve() not in excl)
        for fn in sorted(filenames):
            if fn.lower().endswith(exts):
                yield dp / fn


def rel(root: Path, p: Path) -> str:
    try:
        return Path(p).resolve().relative_to(Path(root).resolve()).as_posix()
    except ValueError:
        return Path(p).as_posix()
