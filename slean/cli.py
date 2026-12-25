"""S-Lean command line.

  slean extract     <target_dir> [--out DIR]          step 1: facts.json + ui_manifest.json
  slean capture-ui  <output_dir>                      step 1: annotate live screenshots with IDs
  slean capture-live <output_dir> <target> [--driver FILE] [--screen M#1]  step 1: run the app and capture real windows
  slean verify      <output_dir> [--constraints FILE] step 2: verified_features.json + bug_report.json
  slean dynamic     <output_dir> <target> [--driver FILE] [--no-pytest] [--no-ui]  step 2b (V4): dynamic UI & pytest probe
  slean draft-nl    <output_dir>                      step 3 helper: linter-clean baseline features_nl.draft.md
  slean lint-nl     <output_dir> [--file FILE] [--json]   step 3 hard gate (exit 1 on any violation)
  slean build-index <output_dir>                      step 4: 04_query_index/index.json + index.html
  slean query       <output_dir> "<question>" [--top-k 8] [--json]
  slean run-all     <target_dir> [--out DIR]          steps 1-2 (+ draft) in one go

The output directory defaults to <target_dir>/slean_output.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from slean import __version__
from slean.common import out_path, read_json, write_json


def _default_out(target: str, out: str | None) -> Path:
    return Path(out) if out else Path(target) / "slean_output"


def cmd_extract(a) -> int:
    from slean.extractors.base import extract_project

    out = _default_out(a.target, a.out)
    facts, manifest = extract_project(a.target, out, getattr(a, "exclude", None))
    write_json(out_path(out, "facts"), facts)
    write_json(out_path(out, "manifest"), manifest)
    c = facts["meta"]["coverage"]
    print(f"[extract] languages={facts['meta']['languages']} frameworks={facts['meta']['frameworks']}")
    print(f"[extract] files {c['files_parsed']}/{c['files_total']}  functions={c['functions']}  ports={c['ports']}  "
          f"transitions={c['transitions']}  states={len(facts['states'])}  blind_spots={len(facts['blind_spots'])}")
    print(f"[extract] -> {out_path(out, 'facts')}")
    return 0


def cmd_capture(a) -> int:
    from slean.ui_capture.runtime_capture import capture

    res = capture(a.output_dir)
    for sid, mode, path in res["screens"]:
        print(f"[capture-ui] {sid:5s} {mode:15s} {path}")
    if not res["screens"]:
        print("[capture-ui] no GUI screens (non-GUI project); live-capture guide written")
    missing = [g["screen_id"] for g in res["guide"].get("screens", [])]
    if missing:
        print(f"[capture-ui] {len(missing)} screen(s) have no live screenshot yet: "
              f"{', '.join(missing)}; run `slean capture-live <OUT> <TARGET>` first")
    print(f"[capture-ui] guide -> {out_path(a.output_dir, 'guide')}")
    return 0


def cmd_live(a) -> int:
    from slean.ui_capture.qt_live import capture_live

    res = capture_live(a.output_dir, a.target, driver=a.driver,
                       screens=getattr(a, "screen", None))
    for key, item in res.get("captured", {}).items():
        print(f"[capture-live] {key:6s} {item['size'][0]}x{item['size'][1]}  {item['path']}  widgets={len(item.get('geometry', {}))}")
    for note in res.get("notes", []):
        print("[capture-live] note:", note)
    return 0

def cmd_verify(a) -> int:
    from slean.verifier.feature_builder import build_verified

    facts = read_json(out_path(a.output_dir, "facts"))
    verified, report = build_verified(facts, a.constraints)
    write_json(out_path(a.output_dir, "verified"), verified)
    write_json(out_path(a.output_dir, "bugs"), report)
    from slean.catalog import draft
    draft(a.output_dir)
    s = verified["summary"]
    print(f"[verify] features={s['features']}  NO_FINDINGS={s['VERIFIED_OK']}  RISKS={s['IMPLEMENTED_WITH_RISKS']}  BROKEN={s['BROKEN_OR_INCOMPLETE']}")
    print(f"[verify] bugs={s['bugs']} by severity {s['bugs_by_severity']}")
    for b in report["bugs"]:
        print(f"  {b['bug_id']} {b['severity']:6s} {b['category']:22s} {','.join(b['port_ids']) or '(global)'}  {b['title'][:120]}")
    return 0


def cmd_dynamic(a) -> int:
    from slean.dynamic import run_dynamic

    report = run_dynamic(
        a.output_dir,
        a.target,
        driver=a.driver,
        with_pytest=not a.no_pytest,
        with_ui=not a.no_ui,
        pytest_timeout=a.timeout,
    )
    s = report["summary"]
    print(f"[dynamic] code_defects={s['code_defects']} env_missing={s['env_missing']} "
          f"pytest={s['pytest_passed']}P/{s['pytest_failed']}F "
          f"ui_widgets={s['ui_widgets_discovered']} tabs={s['ui_tabs_switched']} "
          f"clicked={s['ui_buttons_clicked']} exc={s['ui_exceptions']} qt_warn={s['qt_warnings']}")
    print(f"[dynamic] -> {out_path(a.output_dir, 'dynamic')}")
    return 0 if s["code_defects"] == 0 else 1


def cmd_draft(a) -> int:
    from slean.linter.nl_draft import write_draft

    p = write_draft(a.output_dir, also_final_if_missing=a.init_final)
    print(f"[draft-nl] -> {p}")
    return 0


def cmd_lint(a) -> int:
    from slean.linter.nl_linter import lint

    res = lint(a.output_dir, a.file)
    if a.json:
        print(json.dumps({"ok": res.ok, "errors": res.errors, "warnings": res.warnings, "stats": res.stats}, ensure_ascii=False, indent=2))
    else:
        print(res.to_text())
    return 0 if res.ok else 1


def cmd_index(a) -> int:
    from slean.linter.html_viewer_gen import generate_html
    from slean.query.index_builder import build_index

    if not out_path(a.output_dir, "nl").exists():
        print("[build-index] WARNING: features_nl.md missing - index built from verified data only", file=sys.stderr)
    else:
        from slean.linter.nl_linter import lint
        result = lint(a.output_dir)
        if not result.ok:
            print(result.to_text())
            return 1
    html = generate_html(a.output_dir)
    idx = build_index(a.output_dir)
    print(f"[build-index] docs={idx['meta']['docs']} nl_included={idx['meta']['nl_included']} -> {out_path(a.output_dir, 'index')}")
    print(f"[build-index] html -> {html}")
    return 0


def cmd_query(a) -> int:
    from slean.query.search_engine import format_text, query

    res = query(a.output_dir, a.question, a.top_k)
    print(json.dumps(res, ensure_ascii=False, indent=2) if a.json else format_text(res))
    return 0


def cmd_run_all(a) -> int:
    out = _default_out(a.target, a.out)
    a.out = str(out)
    rc = cmd_extract(a)
    a.output_dir = str(out)
    a.driver = getattr(a, "driver", None)
    if a.live:
        rc |= cmd_live(a)
    rc |= cmd_capture(a)
    rc |= cmd_verify(a)
    a.init_final = False
    rc |= cmd_draft(a)
    print("[run-all] Review catalog.draft.json and features_nl.draft.md with skills/SKILL.md, then build-index.")
    return rc or cmd_index(a)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="slean", description="S-Lean deterministic analysis toolkit")
    p.add_argument("--version", action="version", version=f"slean {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("extract", help="step 1: extract facts.json + ui_manifest.json")
    s.add_argument("target")
    s.add_argument("--out")
    s.add_argument("--exclude", action="append", help="sub-directory (relative to target) to skip, e.g. tests/fixtures (repeatable)")
    s.set_defaults(func=cmd_extract)
    s = sub.add_parser("capture-live", help="step 1: run the target GUI for real and capture live screenshots")
    s.add_argument("output_dir")
    s.add_argument("target")
    s.add_argument("--driver", help="Python driver file whose drive(ctx) opens the windows")
    s.add_argument("--screen", action="append", help="only build these screen ids, e.g. M#1")
    s.set_defaults(func=cmd_live)
    s = sub.add_parser("capture-ui", help="step 1: annotate live screenshots with numbered IDs")
    s.add_argument("output_dir")
    s.set_defaults(func=cmd_capture)
    s = sub.add_parser("verify", help="step 2: deterministic verification + three-state grading")
    s.add_argument("output_dir")
    s.add_argument("--constraints", help="constraints.yaml with budget inequalities")
    s.set_defaults(func=cmd_verify)
    s = sub.add_parser("dynamic", help="step 2b (V4): dynamic pytest + safe Qt UI probe")
    s.add_argument("output_dir")
    s.add_argument("target")
    s.add_argument("--driver", help="Python driver file whose drive(ctx) opens the windows")
    s.add_argument("--no-pytest", action="store_true", help="skip running target pytest suite")
    s.add_argument("--no-ui", action="store_true", help="skip Qt dynamic UI probing")
    s.add_argument("--timeout", type=int, default=180, help="pytest timeout in seconds")
    s.set_defaults(func=cmd_dynamic)
    s = sub.add_parser("draft-nl", help="step 3 helper: generate a linter-clean baseline features_nl.draft.md")
    s.add_argument("output_dir")
    s.add_argument("--init-final", action="store_true", help="also copy the draft to features_nl.md if it does not exist")
    s.set_defaults(func=cmd_draft)
    s = sub.add_parser("lint-nl", help="step 3 hard gate on features_nl.md")
    s.add_argument("output_dir")
    s.add_argument("--file")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_lint)
    s = sub.add_parser("build-index", help="step 4: query index + interactive index.html")
    s.add_argument("output_dir")
    s.set_defaults(func=cmd_index)
    s = sub.add_parser("query", help="step 4: natural-language query")
    s.add_argument("output_dir")
    s.add_argument("question")
    s.add_argument("--top-k", type=int, default=8)
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_query)
    s = sub.add_parser("run-all", help="steps 1-2 in one go (+ NL draft)")
    s.add_argument("target")
    s.add_argument("--out")
    s.add_argument("--constraints")
    s.add_argument("--exclude", action="append", help="sub-directory (relative to target) to skip (repeatable)")
    s.add_argument("--live", action="store_true",
                   help="run `capture-live` first so the real application windows are screenshotted")
    s.add_argument("--driver", help="live capture driver file (with --live)")
    s.set_defaults(func=cmd_run_all)
    return p


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except (KeyError, TypeError, ValueError) as exc:
        print(f"[slean] Invalid input: {exc}", file=sys.stderr)
        return 2
    except FileNotFoundError as exc:
        order = "extract -> capture-ui -> verify -> (write features_nl.md) -> lint-nl -> build-index -> query"
        print(f"[slean] missing input: {exc.filename}\n[slean] run the previous step first ({order}; or `slean run-all <target>`)", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
