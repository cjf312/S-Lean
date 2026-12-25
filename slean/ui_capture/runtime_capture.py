"""Numbered screenshot annotation for S-Lean.

The ONLY screenshot source is a real capture of the running application:

* ``01_ui_screenshots/_real/<M1|D1|W1...>.png`` plus ``<key>.geometry.json`` written by
  ``slean capture-live`` (Qt runtime ``window.grab()`` of the actual windows), or the
  equivalent live path for MATLAB / C / Tk targets.

Screens that have no live capture are listed in ``manual_screenshot_guide.json`` so they can
be captured (using simulated external devices when a window needs hardware).  S-Lean never
invents pixels, renders wireframes, or accepts manually dropped screenshots.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from slean.common import out_path, read_json, write_json
from slean.ui_capture.annotator import render_screen

LIVE_GUIDE_NOTE = (
    "只有真实运行窗口的截图才会被标注，本工具不生成线框/示意图。 "
    "运行 `slean capture-live <OUT> <TARGET>` 抓取真实窗口，需要外接设备的画面用模拟设备驱动；"
    "然后重新运行 `slean capture-ui <OUT>`。"
)


def display_available() -> bool:
    if os.name == "nt" or sys.platform == "darwin":
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _real_key(screen_id: str) -> str:
    return screen_id.replace("#", "")


def capture(out_dir: str | Path) -> dict:
    out_dir = Path(out_dir)
    facts = read_json(out_path(out_dir, "facts"))
    manifest = read_json(out_path(out_dir, "manifest"))
    ports = {p["port_id"]: p for p in facts["ports"]}
    real_dir = out_dir / "01_ui_screenshots" / "_real"
    guide = {"note": LIVE_GUIDE_NOTE,
             "display_available": display_available(), "real_screenshot_dir": str(real_dir),
             "screens": []}

    # Strip previously synthesized live_discovered ports so capture-ui is 100% idempotent.
    disc_ids = {p["port_id"] for p in facts["ports"] if p.get("live_discovered")}
    if disc_ids:
        facts["ports"] = [p for p in facts["ports"] if not p.get("live_discovered")]
        manifest["controls"] = [c for c in manifest["controls"] if c.get("port_id") not in disc_ids]
        for s in manifest["screens"]:
            s["port_ids"] = [pid for pid in s["port_ids"] if pid not in disc_ids]
            if isinstance(s.get("located_controls"), dict):
                s["located_controls"] = {k: v for k, v in s["located_controls"].items() if k not in disc_ids}
        ports = {p["port_id"]: p for p in facts["ports"]}

    next_ui_num = 1
    existing_ids = set(ports.keys())
    while f"UI-{next_ui_num:02d}" in existing_ids:
        next_ui_num += 1

    for s in manifest["screens"]:
        items = []
        for pid in s["port_ids"]:
            p = ports[pid]
            items.append({"port_id": pid,
                          "bbox": list(p["visual_anchor"]["bbox"]) if p["visual_anchor"].get("bbox") else None,
                          "text": p["visual_anchor"].get("text") or p.get("label"),
                          "object_name": p["visual_anchor"].get("object_name"),
                          "status": p["status"]})
        key = _real_key(s["screen_id"])
        real = None
        for ext in (".png", ".jpg", ".jpeg", ".webp"):
            cand = real_dir / f"{key}{ext}"
            if cand.exists():
                real = cand
                break
        if real is None:
            s["render_mode"] = "missing_live"
            guide["screens"].append({
                "screen_id": s["screen_id"], "category": s["category_name"], "title": s["title"],
                "window_object": s["object_name"], "render_mode": "missing",
                "save_real_screenshot_as": str(real_dir / f"{key}.png"),
                "controls_to_verify": s["port_ids"],
                "how": "Run `slean capture-live <OUT> <TARGET>` while the window can be opened for real "
                       "(use simulated devices for hardware-dependent windows)."})
            continue
        geo = real_dir / f"{key}.geometry.json"
        g = {}
        if geo.exists():
            try:
                g = json.loads(geo.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                g = {}
            for it in items:
                if it["object_name"] in g:
                    it["bbox"] = g[it["object_name"]]
        s["located_controls"] = {it["port_id"]: g[it["object_name"]] for it in items
                                 if it["object_name"] and it["object_name"] in g}
        # Register runtime-discovered visible controls (loops/dynamic/unnamed widgets)
        # so main windows and panels get real blue-box numbers in the annotated PNG & index.html.
        existing_rects = {tuple(r) for r in s["located_controls"].values() if isinstance(r, list) and len(r) == 4}
        for d in g.get("_discovered", []):
            rect = d.get("rect")
            if not (isinstance(rect, list) and len(rect) == 4 and rect[2] > 0 and rect[3] > 0):
                continue
            if tuple(rect) in existing_rects:
                continue
            existing_rects.add(tuple(rect))
            pid = f"UI-{next_ui_num:02d}"
            while pid in existing_ids:
                next_ui_num += 1
                pid = f"UI-{next_ui_num:02d}"
            next_ui_num += 1
            existing_ids.add(pid)
            label = (d.get("label") or d.get("object_name") or d.get("class") or "控件").strip()[:48]
            obj_name = f"live::{d.get('object_name') or pid}"
            src_span = s.get("source_span") or {"file": "", "start_line": 1, "end_line": 1}
            port_rec = {
                "port_id": pid,
                "label": label,
                "screen_category": s["category"],
                "screen_id": s["screen_id"],
                "entry_symbol": f"{s.get('object_name', 'Window')}.{obj_name}",
                "status": "bound",
                "visual_anchor": {
                    "object_name": obj_name,
                    "widget_class": d.get("class", "QWidget"),
                    "text": label,
                    "label": label,
                    "bbox": rect,
                },
                "source_span": src_span,
                "live_discovered": True,
            }
            facts["ports"].append(port_rec)
            ports[pid] = port_rec
            s["port_ids"].append(pid)
            s["located_controls"][pid] = rect
            manifest["controls"].append({
                "port_id": pid,
                "screen_id": s["screen_id"],
                "kind": d.get("kind", "button"),
                "label": label,
                "object_name": obj_name,
                "status": "bound",
            })
            items.append({
                "port_id": pid,
                "bbox": rect,
                "text": label,
                "object_name": obj_name,
                "status": "bound",
            })
        for it in items:
            it["bbox"] = s["located_controls"].get(it["port_id"])
        dest = out_dir / s["screenshot"]
        written, mode = render_screen(s, items, dest, real)
        s["badges"] = {it["port_id"]:it["badge"] for it in items if "badge" in it}
        s["render_mode"] = mode
        new_rel = written.relative_to(out_dir).as_posix()
        s["screenshot"] = new_rel
        for it in items:
            p = ports[it["port_id"]]
            p["visual_anchor"]["screenshot"] = new_rel
            if it.get("bbox") and not it.get("auto_layout"):
                p["visual_anchor"]["bbox"] = list(it["bbox"])
        for c in manifest["controls"]:
            if c["screen_id"] == s["screen_id"]:
                c["screenshot"] = new_rel

    write_json(out_path(out_dir, "guide"), guide)
    write_json(out_path(out_dir, "facts"), facts)
    write_json(out_path(out_dir, "manifest"), manifest)
    return {"screens": [(s["screen_id"], s["render_mode"], s["screenshot"]) for s in manifest["screens"]],
            "guide": guide}
