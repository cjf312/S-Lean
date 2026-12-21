"""Detect target languages (C / Python / MATLAB) and frameworks deterministically."""
from __future__ import annotations

import re
from pathlib import Path

from slean.common import iter_files, rel

PY_FRAMEWORKS = {
    "PyQt5": re.compile(r"^\s*(from|import)\s+PyQt5", re.M),
    "PyQt6": re.compile(r"^\s*(from|import)\s+PyQt6", re.M),
    "PySide6": re.compile(r"^\s*(from|import)\s+PySide6", re.M),
    "PySide2": re.compile(r"^\s*(from|import)\s+PySide2", re.M),
    "Tkinter": re.compile(r"^\s*(from|import)\s+(tkinter|Tkinter)", re.M),
    "argparse": re.compile(r"^\s*(from|import)\s+argparse", re.M),
}
C_FRAMEWORKS = {
    "pthread": re.compile(r"#\s*include\s*<pthread\.h>"),
    "win32": re.compile(r"#\s*include\s*<windows\.h>", re.I),
    "sockets": re.compile(r"#\s*include\s*<(sys/socket\.h|winsock2?\.h)>", re.I),
}
OBJC_RE = re.compile(r"^\s*(#import|@interface|@implementation)", re.M)


def detect(target: str | Path, exclude: Path | None = None) -> dict:
    root = Path(target)
    counts = {"python": 0, "c": 0, "matlab": 0}
    frameworks: set[str] = set()
    files: dict[str, list[str]] = {"python": [], "c": [], "matlab": []}
    for p in iter_files(root, (".py", ".pyw", ".ui", ".c", ".h", ".m", ".mlapp", ".fig"), exclude):
        ext = p.suffix.lower()
        r = rel(root, p)
        if ext in (".py", ".pyw"):
            counts["python"] += 1
            files["python"].append(r)
            try:
                txt = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for name, rx in PY_FRAMEWORKS.items():
                if rx.search(txt):
                    frameworks.add(name)
        elif ext == ".ui":
            frameworks.add("QtDesigner")
            files["python"].append(r)
        elif ext in (".c", ".h"):
            counts["c"] += 1
            files["c"].append(r)
            try:
                txt = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for name, rx in C_FRAMEWORKS.items():
                if rx.search(txt):
                    frameworks.add(name)
        elif ext == ".m":
            try:
                txt = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if OBJC_RE.search(txt):
                continue  # Objective-C, not MATLAB
            counts["matlab"] += 1
            files["matlab"].append(r)
            if re.search(r"_Callback\s*\(\s*hObject", txt):
                frameworks.add("GUIDE")
            if re.search(r"^\s*classdef\b", txt, re.M):
                frameworks.add("MATLAB-classdef")
        elif ext == ".mlapp":
            counts["matlab"] += 1
            files["matlab"].append(r)
            frameworks.add("AppDesigner")
        elif ext == ".fig":
            files["matlab"].append(r)
            frameworks.add("GUIDE")
    # a .h-only folder next to python is still C; but ignore stray headers alone
    langs = [l for l in ("python", "c", "matlab") if counts[l] > 0]
    if counts["c"] and not any(f.endswith(".c") for f in files["c"]) and langs != ["c"]:
        langs = [l for l in langs if l != "c"]
    primary = max(langs, key=lambda l: counts[l]) if langs else None
    return {"languages": langs, "primary": primary, "file_counts": counts, "frameworks": sorted(frameworks)}
