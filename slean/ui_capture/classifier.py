"""Screen classification (Main / Settings / Dialog / SubWindow / Toolbar) and global unique numbering.

Numbering is fully deterministic:
  * screens are ordered by category (M, S, D, W, T), then source file, then object name;
  * controls inside a screen are ordered top-to-bottom, left-to-right (bbox), then by name;
  * a single counter per prefix runs across *all* screens of that prefix, so two dialogs
    never reuse a number (D-01..D-04 for the first dialog, D-05.. for the second);
  * non-GUI entries use CLI-NN (program entry), CB-NN (thread / callback), ISR-NN (timer / interrupt).
"""
from __future__ import annotations

import re

from slean.common import SCREEN_DIR, text_hash

CAT_ORDER = ["M", "S", "D", "W", "T"]
NONGUI_ORDER = ["CLI", "CB", "ISR"]
SETTINGS_RE = re.compile(r"setting|config|pref|option|param|设置|选项|配置|参数|偏好", re.I)
DIALOG_RE = re.compile(r"dialog|dlg|about|confirm|message|prompt|对话|弹窗|关于|提示|确认", re.I)
TOOLBAR_RE = re.compile(r"toolbar|工具栏", re.I)

PASSIVE_KINDS = {"combobox", "lineedit", "spinbox", "checkbox", "slider", "radio", "textedit", "list", "dateedit",
                 "switch", "table", "tree", "tabs", "control"}
MAIN_KINDS = {"QMainWindow", "Tk", "main_figure", "GUIDE_main"}
DIALOG_KINDS = {"QDialog", "QMessageBox", "QFileDialog", "uiconfirm", "dialog"}


def categorize(screen: dict, has_main: bool) -> str:
    if screen.get("hint_category"):
        return screen["hint_category"]
    kind = screen.get("kind", "")
    blob = f"{screen.get('object_name', '')} {screen.get('title', '')}"
    if kind in MAIN_KINDS and not has_main:
        return "M"
    if TOOLBAR_RE.search(blob) or kind == "QToolBar":
        return "T"
    if SETTINGS_RE.search(blob):
        return "S"
    if kind in DIALOG_KINDS or DIALOG_RE.search(blob):
        return "D"
    return "W"


def _slug(s: str) -> str:
    s = re.sub(r"[^A-Za-z0-9_\-]+", "_", s or "screen").strip("_")
    return s[:40] or "screen"


def classify_and_number(models: list[dict]) -> tuple[dict, list[dict]]:
    screens = []
    for m in models:
        for s in m["screens"]:
            s = dict(s)
            s["_lang"] = m["lang"]
            screens.append(s)
    # main window first: explicit main kinds, else first screen
    has_main = False
    screens.sort(key=lambda s: (0 if s.get("kind") in MAIN_KINDS else 1, s["source_span"]["file"], s.get("object_name", "")))
    for s in screens:
        s["category"] = categorize(s, has_main)
        if s["category"] == "M":
            has_main = True
    if screens and not has_main:
        screens[0]["category"] = "M"
    screens.sort(key=lambda s: (CAT_ORDER.index(s["category"]), s["source_span"]["file"], s.get("object_name", "")))

    counters: dict[str, int] = {}
    per_cat_screen: dict[str, int] = {}
    ports: list[dict] = []
    manifest_screens = []
    controls_by_screen: dict[str, list] = {}
    for m in models:
        for c in m["controls"]:
            cc = dict(c)
            cc["_model"] = m
            controls_by_screen.setdefault(c["screen_key"], []).append(cc)

    for s in screens:
        cat = s["category"]
        per_cat_screen[cat] = per_cat_screen.get(cat, 0) + 1
        screen_id = f"{cat}#{per_cat_screen[cat]}"
        shot = f"01_ui_screenshots/{SCREEN_DIR[cat]}/{cat}{per_cat_screen[cat]}_{_slug(s.get('object_name') or s.get('title'))}.png"
        ctrls = controls_by_screen.get(s["key"], [])
        ctrls.sort(key=lambda c: ((c.get("bbox") or [0, 10 ** 6, 0, 0])[1], (c.get("bbox") or [10 ** 6])[0], c.get("object_name", "")))
        pids = []
        for c in ctrls:
            counters[cat] = counters.get(cat, 0) + 1
            pid = f"{cat}-{counters[cat]:02d}"
            pids.append(pid)
            ports.append(_control_port(pid, cat, screen_id, shot, s, c))
        manifest_screens.append({
            "screen_id": screen_id, "category": cat, "category_name": SCREEN_DIR[cat],
            "title": s.get("title") or "", "object_name": s.get("object_name") or "", "widget_class": s.get("kind", ""),
            "size": s.get("size") or [800, 600], "source_span": s["source_span"], "screenshot": shot,
            "render_mode": "pending", "port_ids": pids, "lang": s["_lang"],
        })

    entries = []
    for m in models:
        for e in m["entries"]:
            entries.append((m, e))
    entries.sort(key=lambda me: (NONGUI_ORDER.index(me[1]["category"]), me[1]["source_span"]["file"], me[1]["source_span"]["start_line"]))
    for m, e in entries:
        cat = e["category"]
        counters[cat] = counters.get(cat, 0) + 1
        pid = f"{cat}-{counters[cat]:02d}"
        ports.append({
            "port_id": pid, "screen_category": cat, "screen_id": None, "kind": e.get("kind", "cli"),
            "label": e.get("label", ""),
            "visual_anchor": {"screenshot": None, "object_name": None, "text": e.get("label", ""), "bbox": None, "widget_class": None},
            "clone_group": None, "clone_index": None,
            "entry_symbol": e["entry_symbol"], "signal": None, "status": "bound",
            "source_span": e["source_span"], "binding_span": e["source_span"],
            "ast_hash": text_hash(f"{cat}:{e['entry_symbol']}"), "lang": m["lang"], "_ctx": e.get("ctx", "main_thread"),
        })

    manifest = {
        "screens": manifest_screens,
        "controls": [
            {"port_id": p["port_id"], "screen_id": p["screen_id"], "object_name": p["visual_anchor"]["object_name"],
             "widget_class": p["visual_anchor"]["widget_class"], "text": p["visual_anchor"]["text"], "bbox": p["visual_anchor"]["bbox"],
             "kind": p["kind"], "status": p["status"]}
            for p in ports if p["screen_id"]
        ],
        "non_gui_ports": [{"port_id": p["port_id"], "category": p["screen_category"], "label": p["label"]} for p in ports if not p["screen_id"]],
        "id_registry": [p["port_id"] for p in ports],
    }
    return manifest, ports


def _control_port(pid: str, cat: str, screen_id: str, shot: str, screen: dict, c: dict) -> dict:
    model = c["_model"]
    funcs = model["functions"]
    status, entry, signal, binding = "dead_port", None, None, c["source_span"]
    framework = None
    for h in c.get("handlers", []):
        signal = h.get("signal")
        binding = h.get("span", binding)
        if h.get("symbol") and h["symbol"] in funcs:
            status, entry = "bound", h["symbol"]
            break
        if h.get("framework"):
            status, framework = "bound", h.get("framework")
            break
        status = "unresolved_slot"
        entry = h.get("unresolved_name")
    if status == "dead_port" and c.get("referenced") and c.get("kind") in PASSIVE_KINDS:
        status = "bound"  # passive input whose value is consumed by other features
    kind = c.get("kind", "control")
    if status == "bound" and not entry and not framework:
        kind = f"{kind}"
    label = (c.get("text") or "").strip() or c.get("object_name", "")
    return {
        "port_id": pid, "screen_category": cat, "screen_id": screen_id, "kind": kind, "label": label,
        "visual_anchor": {"screenshot": shot, "object_name": c.get("object_name"), "text": c.get("text") or "",
                          "bbox": c.get("bbox"), "widget_class": c.get("widget_class"), "screen_title": screen.get("title") or ""},
        "clone_group": None, "clone_index": None,
        "entry_symbol": entry, "signal": signal, "status": status,
        "passive_input": bool(c.get("referenced") and not c.get("handlers")),
        "framework_slot": framework,
        "source_span": c["source_span"], "binding_span": binding,
        "ast_hash": c.get("ast_hash") or text_hash(f"{c.get('widget_class')}:{c.get('object_name')}"),
        "lang": model["lang"], "_ctx": c.get("ctx", "main_thread"),
        "_control_key": f"{c['screen_key']}::{c.get('object_name')}",
    }
