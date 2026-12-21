"""End-to-end acceptance tests for S-Lean.

For each of the three fixture projects the full chain is executed through the real CLI:
    extract -> capture-ui -> verify -> draft-nl -> lint-nl -> build-index -> query
and every planted bug must be detected (no false negatives), the NL linter must block bad
documents and pass compliant ones, queries (zh / en / code / impact chain) must return the
right top hits, and index.html must be self-contained and parseable.
"""
from __future__ import annotations

import copy
import json
import re
import shutil
import subprocess
import sys
import zipfile
from html.parser import HTMLParser
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from slean.cli import main as slean  # noqa: E402
from slean.common import mini_yaml_load, out_path, read_json  # noqa: E402
from slean.linter.nl_linter import lint  # noqa: E402
from slean.query.search_engine import query  # noqa: E402
from slean.schema import SchemaError, validate_facts  # noqa: E402

FIX = ROOT / "tests" / "fixtures"
PROJECTS = ["sample_python_qt", "sample_c_app", "sample_matlab_app"]


# --------------------------------------------------------------------------- pipeline
@pytest.fixture(scope="session")
def out(tmp_path_factory):
    if not (FIX / "sample_matlab_app" / "AcqApp.mlapp").exists():
        from build_fixtures import build_mlapp

        build_mlapp()
    dirs = {}
    for name in PROJECTS:
        o = tmp_path_factory.mktemp(name)
        assert slean(["extract", str(FIX / name), "--out", str(o)]) == 0
        if name == "sample_python_qt":
            import os
            subprocess.run([sys.executable,"-m","slean","capture-live",str(o),str(FIX/name)],
                           check=True,env=dict(os.environ,QT_QPA_PLATFORM="offscreen"),timeout=60)
        assert slean(["capture-ui", str(o)]) == 0
        assert slean(["verify", str(o)]) == 0
        assert slean(["draft-nl", str(o)]) == 0
        shutil.copy(out_path(o, "nl_draft"), out_path(o, "nl"))
        assert slean(["lint-nl", str(o)]) == 0, lint(o).to_text()
        assert slean(["build-index", str(o)]) == 0
        dirs[name] = o
    return dirs


def J(o, key):
    return read_json(out_path(o, key))


def port_of(o, object_name=None, entry=None):
    for p in J(o, "facts")["ports"]:
        if object_name and p["visual_anchor"].get("object_name") == object_name:
            return p["port_id"]
        if entry and (p.get("entry_symbol") or "").split(".")[-1] == entry:
            return p["port_id"]
    raise AssertionError(f"port not found: {object_name or entry}")


def bugs(o, category):
    return [b for b in J(o, "bugs")["bugs"] if b["category"] == category]


def feature(o, pid):
    return next(f for f in J(o, "verified")["features"] if f["port_id"] == pid)


# --------------------------------------------------------------------------- artefacts & schema
@pytest.mark.parametrize("name", PROJECTS)
def test_all_artefacts_exist_and_validate(out, name):
    o = out[name]
    for key in ("facts", "manifest", "guide", "verified", "bugs", "nl", "html", "index"):
        assert out_path(o, key).exists(), key
    facts = J(o, "facts")
    assert set(facts) >= {"meta", "ports", "states", "concurrency", "transitions", "externals", "blind_spots"}
    validate_facts(facts)
    assert facts["meta"]["coverage"]["files_parsed"] == facts["meta"]["coverage"]["files_total"]
    for coll in ("ports", "states", "transitions", "blind_spots"):
        for ent in facts[coll]:
            assert ent["source_span"]["file"] and ent["source_span"]["start_line"] >= 1
            assert re.fullmatch(r"[0-9a-f]{16}", ent["ast_hash"])
    reg = J(o, "manifest")["id_registry"]
    assert len(reg) == len(set(reg)), "global numbering must not repeat across screens"
    for s in J(o, "manifest")["screens"]:
        # Wireframes / manual screenshots are gone: a screen is either a real live
        # capture (annotated file exists) or explicitly listed as missing in the guide.
        if s.get("render_mode") == "real_annotated":
            assert (o / s["screenshot"]).exists()
        else:
            assert s.get("render_mode") == "missing_live"
    guide = J(o, "guide")
    assert {g["screen_id"] for g in guide["screens"]} == {
        s["screen_id"] for s in J(o, "manifest")["screens"] if s.get("render_mode") != "real_annotated"}


def test_schema_rejects_broken_foreign_keys(out):
    facts = copy.deepcopy(J(out["sample_python_qt"], "facts"))
    facts["transitions"][0]["trigger_port"] = "M-99"
    facts["transitions"][0]["read_set"].append("STATE-9999")
    with pytest.raises(SchemaError) as ei:
        validate_facts(facts)
    assert any("M-99" in p for p in ei.value.problems) and any("STATE-9999" in p for p in ei.value.problems)


def test_extraction_is_deterministic(tmp_path):
    from slean.extractors.base import extract_project

    a, _ = extract_project(FIX / "sample_c_app")
    b, _ = extract_project(FIX / "sample_c_app")
    a["meta"].pop("extracted_at"), b["meta"].pop("extracted_at")
    assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def test_language_detection():
    from slean.extractors.detector import detect

    assert detect(FIX / "sample_python_qt")["languages"] == ["python"]
    assert detect(FIX / "sample_c_app")["languages"] == ["c"]
    assert detect(FIX / "sample_matlab_app")["languages"] == ["matlab"]
    assert "QtDesigner" in detect(FIX / "sample_python_qt")["frameworks"]
    assert "AppDesigner" in detect(FIX / "sample_matlab_app")["frameworks"]


def test_mini_yaml_matches_pyyaml():
    yaml = pytest.importorskip("yaml")
    for f in (ROOT / "stubs").glob("*.yaml"):
        text = f.read_text(encoding="utf-8")
        assert mini_yaml_load(text) == yaml.safe_load(text), f.name


# --------------------------------------------------------------------------- Python / Qt planted bugs
def test_python_dead_button(out):
    o = out["sample_python_qt"]
    pid = port_of(o, "btnExport")
    assert any(pid in b["port_ids"] for b in bugs(o, "dead_port"))
    assert feature(o, pid)["status"] == "BROKEN_OR_INCOMPLETE"


def test_python_write_only_setting_combo(out):
    o = out["sample_python_qt"]
    pid = port_of(o, "comboTheme")
    hit = [b for b in bugs(o, "write_only_state") if pid in b["port_ids"]]
    assert hit and hit[0]["evidence"]["state"].endswith(".theme")
    assert feature(o, pid)["status"] == "BROKEN_OR_INCOMPLETE"


def test_python_clone_channel_mismatch(out):
    o = out["sample_python_qt"]
    ch2, ch3 = port_of(o, "btnCh2Save"), port_of(o, "btnCh3Save")
    hit = bugs(o, "clone_mismatch")
    assert len(hit) == 1 and hit[0]["port_ids"] == [ch3]
    assert "ch2_buffer" in hit[0]["evidence"]["unexpected_tokens"]
    assert hit[0]["evidence"]["suspected_source_ports"] == [ch2]
    assert feature(o, ch3)["status"] == "BROKEN_OR_INCOMPLETE"
    for other in ("btnCh1Save", "btnCh2Save", "btnCh4Save"):
        assert feature(o, port_of(o, other))["status"] == "VERIFIED_OK"


def test_python_unprotected_save_and_silent_except(out):
    o = out["sample_python_qt"]
    save = port_of(o, "btnSave")
    uf = [b for b in bugs(o, "unhandled_fault") if save in b["port_ids"]]
    assert uf and {"PermissionError", "ENOSPC"} <= set(uf[0]["evidence"]["unhandled"])
    # channel saves wrap the same helper in try/except OSError -> handled
    assert not any(port_of(o, "btnCh1Save") in b["port_ids"] for b in bugs(o, "unhandled_fault"))
    load = port_of(o, "btnLoadConfig")
    assert any(load in b["port_ids"] for b in bugs(o, "silent_except"))


def test_python_cross_entry_state_conflict(out):
    o = out["sample_python_qt"]
    fmt, start = port_of(o, "comboFormat"), port_of(o, "btnStartAcq")
    worker = port_of(o, entry="_acquire_loop")
    hit = bugs(o, "interaction_conflict")
    assert hit and {fmt, start, worker} <= set(hit[0]["port_ids"])
    assert len(hit[0]["counterexample"]) == 3 and "中途" in hit[0]["counterexample"][1]
    assert any(fmt in b["port_ids"] and worker in b["port_ids"] for b in bugs(o, "data_race"))


# --------------------------------------------------------------------------- C planted bugs
def test_c_abba_deadlock(out):
    o = out["sample_c_app"]
    hit = bugs(o, "deadlock_cycle")
    assert len(hit) == 1
    assert set(hit[0]["evidence"]["cycle"]) == {"g_buf_lock", "g_file_lock"}
    assert {port_of(o, entry="acquisition_thread"), port_of(o, entry="writer_thread")} <= set(hit[0]["port_ids"])


def test_c_fopen_leak_path(out):
    o = out["sample_c_app"]
    hit = bugs(o, "resource_leak")
    assert len(hit) == 1 and hit[0]["evidence"]["call"] == "fopen" and hit[0]["evidence"]["leak_lines"] == [11]
    assert hit[0]["source_spans"][0]["file"] == "storage.c"


def test_c_unlocked_global_race(out):
    o = out["sample_c_app"]
    hit = bugs(o, "data_race")
    assert any(b["evidence"]["state"] == "g_frame_count" for b in hit)
    # g_frame_buffer is always accessed under both locks -> no race reported
    assert not any(b["evidence"]["state"] == "g_frame_buffer" for b in hit)


def test_c_function_pointer_blind_spot(out):
    o = out["sample_c_app"]
    bs = [b for b in J(o, "facts")["blind_spots"] if b["kind"].startswith("function_pointer")]
    assert bs and bs[0]["symbol"] == "g_cmd_table" and set(bs[0]["candidates"]) == {"cmd_start", "cmd_stop", "cmd_status"}
    main = feature(o, port_of(o, entry="main"))
    assert main["blind_spot_ids"] and main["status"] == "IMPLEMENTED_WITH_RISKS"


def test_c_budget_violation(out):
    o = out["sample_c_app"]
    hit = bugs(o, "budget_violation")
    assert any(set(b["evidence"]["names"]) == {"FRAME_BUF_SIZE", "FRAME_BYTES"} for b in hit)


# --------------------------------------------------------------------------- MATLAB planted bugs
def test_mlapp_is_real_zip():
    with zipfile.ZipFile(FIX / "sample_matlab_app" / "AcqApp.mlapp") as z:
        assert "matlab/document.xml" in z.namelist() and "[Content_Types].xml" in z.namelist()


def test_matlab_empty_callback(out):
    o = out["sample_matlab_app"]
    pid = port_of(o, "ResetButton")
    assert any(pid in b["port_ids"] for b in bugs(o, "noop_body"))
    assert feature(o, pid)["status"] == "BROKEN_OR_INCOMPLETE"


def test_matlab_write_only_property(out):
    o = out["sample_matlab_app"]
    pid = port_of(o, "ColormapDropDown")
    hit = [b for b in bugs(o, "write_only_state") if pid in b["port_ids"]]
    assert hit and hit[0]["evidence"]["state"] == "AcqApp.Colormap"


def test_matlab_eval_blind_spot_and_uncaught_io(out):
    o = out["sample_matlab_app"]
    run = port_of(o, "RunScriptButton")
    bs = [b for b in J(o, "facts")["blind_spots"] if b["kind"] == "dynamic_eval"]
    assert bs and bs[0]["symbol"] == "eval"
    assert feature(o, run)["blind_spot_ids"] and feature(o, run)["status"] == "IMPLEMENTED_WITH_RISKS"
    exp = port_of(o, "ExportButton")
    uf = [b for b in bugs(o, "unhandled_fault") if exp in b["port_ids"]]
    assert uf and {"INVALID_FID", "IO_ERROR"} <= set(uf[0]["evidence"]["unhandled"])
    # passive input read by the script button is bound, not dead
    assert feature(o, port_of(o, "ScriptEditField"))["status"] == "VERIFIED_OK"


# --------------------------------------------------------------------------- NL linter gate
def _nl(o):
    return out_path(o, "nl").read_text(encoding="utf-8")


def _lint_text(o, text, tmp_path):
    p = tmp_path / "candidate.md"
    p.write_text(text, encoding="utf-8")
    res = lint(o, p)
    rc = slean(["lint-nl", str(o), "--file", str(p)])
    return res, rc


@pytest.mark.parametrize("name", PROJECTS)
def test_linter_passes_compliant_doc(out, name):
    res = lint(out[name])
    assert res.ok, res.to_text()
    assert res.stats["features_covered"] == res.stats["features_total"]


@pytest.mark.parametrize("name,ident", [("sample_python_qt", "on_save"), ("sample_c_app", "save_frame"),
                                        ("sample_matlab_app", "ExportButtonPushed")])
def test_linter_blocks_leaked_function_name(out, name, ident, tmp_path):
    o = out[name]
    bad = _nl(o).replace("- 验证结论：", f"- 内部实现：调用 {ident} 完成处理。\n- 验证结论：", 1)
    res, rc = _lint_text(o, bad, tmp_path)
    assert rc == 1 and any(e["code"] == "LEAK" and e["token"] == ident for e in res.errors)


def test_linter_blocks_code_syntax_and_filenames(out, tmp_path):
    o = out["sample_python_qt"]
    bad = _nl(o) + "\n补充：点击后把 self.save_format 写入 main_window.py，然后执行 write_frame() 。\n"
    res, rc = _lint_text(o, bad, tmp_path)
    codes = {e["code"] for e in res.errors}
    assert rc == 1 and {"LEAK", "CODE_SYNTAX"} <= codes


def test_linter_blocks_omitted_bug(out, tmp_path):
    o = out["sample_python_qt"]
    text = _nl(o)
    bug = bugs(o, "dead_port")[0]["bug_id"]
    bad = re.sub(rf"bugs={bug}", "bugs=", text)
    res, rc = _lint_text(o, bad, tmp_path)
    assert rc == 1 and any(e["code"] == "MISSING_BUG" and bug in e["missing"] for e in res.errors)


def test_linter_blocks_whitewashed_defect(out, tmp_path):
    o = out["sample_python_qt"]
    # keep the metadata but replace the honest disclosure with marketing prose
    bad = "\n".join(l if "未绑定" not in l else "  - 该按钮功能完善，体验流畅。" for l in _nl(o).split("\n"))
    res, rc = _lint_text(o, bad, tmp_path)
    assert rc == 1 and any(e["code"] == "UNDISCLOSED_BUG" for e in res.errors)


def test_linter_blocks_fake_id_and_missing_feature(out, tmp_path):
    o = out["sample_c_app"]
    text = _nl(o) + "\n另见 [M-99]（不存在的按钮）。\n"
    # drop the whole section of the first callback feature
    sec = re.search(r"### \[CB-02\].*?(?=\n### |\n## |\Z)", text, re.S)
    bad = text.replace(sec.group(0), "")
    res, rc = _lint_text(o, bad, tmp_path)
    codes = {e["code"] for e in res.errors}
    assert rc == 1 and {"FAKE_ID", "MISSING_FEATURE"} <= codes


def test_linter_blocks_hiding_anomalous_clone(out, tmp_path):
    o = out["sample_python_qt"]
    text = _nl(o)
    ch3 = feature(o, port_of(o, "btnCh3Save"))
    m = re.search(r"<!-- slean: feature=(F-\d+,F-\d+,F-\d+); ports=([^;]+); tr=([^;]+); bugs=; status=VERIFIED_OK -->", text)
    assert m, "draft must fold the symmetric channels"
    folded = m.group(0).replace(m.group(1), m.group(1) + "," + ch3["feature_id"]).replace(m.group(2), m.group(2) + "," + ch3["port_id"])
    bad = text.replace(m.group(0), folded)
    res, rc = _lint_text(o, bad, tmp_path)
    assert rc == 1 and any(e["code"] in ("CLONE_COLLAPSE_INVALID", "STATUS_MISMATCH") for e in res.errors)


def test_linter_requires_blind_spot_disclosure(out, tmp_path):
    o = out["sample_matlab_app"]
    bad = "\n".join(l for l in _nl(o).split("\n") if "盲区" not in l or l.startswith(">"))
    res, rc = _lint_text(o, bad, tmp_path)
    assert rc == 1 and any(e["code"] == "UNDISCLOSED_BLIND_SPOT" for e in res.errors)


def test_linter_accepts_enriched_rewrite(out, tmp_path):
    """An AI rewrite that adds plain-language causality but keeps metadata + disclosures passes."""
    o = out["sample_python_qt"]
    save = port_of(o, "btnSave")
    fmt = port_of(o, "comboFormat")
    text = _nl(o).replace(f"- 操作方式：点击主界面上的 [{save}]（保存图像）。",
                          f"- 操作方式：点击主界面上的 [{save}]（保存图像），把后台采集到的最新一帧按 [{fmt}]（保存格式）决定的文件名写入磁盘。")
    res, rc = _lint_text(o, text, tmp_path)
    assert rc == 0 and res.ok, res.to_text()


# --------------------------------------------------------------------------- query engine
def test_query_zh_save(out):
    o = out["sample_python_qt"]
    r = query(o, "点击保存会发生什么", 5)
    assert r["hits"][0]["port_id"] == port_of(o, "btnSave")
    assert r["hits"][0]["screenshot"] and r["hits"][0]["bugs"]


def test_query_zh_not_working(out):
    o = out["sample_python_qt"]
    r = query(o, "有哪些按钮没起作用", 5)
    assert r["hits"][0]["port_id"] == port_of(o, "btnExport")
    assert all(h["status"] == "BROKEN_OR_INCOMPLETE" for h in r["hits"][:3])


def test_query_en_not_working(out):
    o = out["sample_python_qt"]
    r = query(o, "which buttons do not work?", 5)
    assert r["hits"][0]["port_id"] == port_of(o, "btnExport")


def test_query_exact_code(out):
    o = out["sample_python_qt"]
    ch3 = port_of(o, "btnCh3Save")
    r = query(o, f"{ch3} 是做什么的", 3)
    assert r["hits"][0]["port_id"] == ch3 and r["codes"] == [ch3]


def test_query_impact_chain(out):
    o = out["sample_python_qt"]
    fmt = port_of(o, "comboFormat")
    worker = port_of(o, entry="_acquire_loop")
    r = query(o, f"改了 [{fmt}] 会影响哪些功能？", 5)
    assert r["intents"]["impact"] and r["hits"][0]["port_id"] == fmt
    imp = r["impact"][0]
    assert worker in {d["port_id"] for d in imp["downstream"]}
    assert any(b["category_zh"] == "交互顺序冲突" for b in imp["related_bugs"])


def test_query_c_deadlock_and_crash(out):
    o = out["sample_c_app"]
    for q in ("会不会死锁卡死", "can it deadlock?"):
        r = query(o, q, 3)
        assert any(b["category_zh"] == "死锁环" for b in r["hits"][0]["bugs"]), q


def test_query_matlab_setting_and_script(out):
    o = out["sample_matlab_app"]
    r = query(o, "修改色彩映射有效吗", 3)
    assert r["hits"][0]["port_id"] == port_of(o, "ColormapDropDown")
    r = query(o, "运行脚本有什么风险", 3)
    assert r["hits"][0]["port_id"] == port_of(o, "RunScriptButton") and r["hits"][0]["blind_spot"]


def test_query_cli_subprocess(out):
    o = out["sample_python_qt"]
    p = subprocess.run([sys.executable, "-m", "slean", "query", str(o), "保存图像", "--top-k", "2", "--json"], cwd=ROOT,
                       capture_output=True, text=True, encoding="utf-8")
    assert p.returncode == 0, p.stderr
    assert json.loads(p.stdout)["hits"][0]["port_id"] == port_of(o, "btnSave")


# --------------------------------------------------------------------------- HTML viewer
class _Refs(HTMLParser):
    def __init__(self):
        super().__init__()
        self.refs, self.tags, self.data_json = [], [], None
        self._in_data = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        self.tags.append(tag)
        for k in ("src", "href"):
            if a.get(k):
                self.refs.append(a[k])
        if tag == "link":
            self.refs.append(a.get("href", "<link>"))
        if tag == "script" and a.get("id") == "slean-data":
            self._in_data = True

    def handle_endtag(self, tag):
        if tag == "script":
            self._in_data = False

    def handle_data(self, data):
        if self._in_data:
            self.data_json = (self.data_json or "") + data


@pytest.mark.parametrize("name", PROJECTS)
def test_html_self_contained(out, name):
    o = out[name]
    html = out_path(o, "html").read_text(encoding="utf-8")
    p = _Refs()
    p.feed(html)
    p.close()
    assert "html" in p.tags and "script" in p.tags
    for r in p.refs:
        assert r.startswith(("data:", "#")), f"external / missing resource reference: {r}"
    assert "http://" not in html.replace("http://www.w3.org", "") and "https://" not in html
    data = json.loads(p.data_json.replace("<\\/", "</"))
    assert len(data["features"]) == len(J(o, "verified")["features"])
    live = {s["screen_id"] for s in J(o, "manifest")["screens"]
            if s.get("render_mode") == "real_annotated"}
    assert len(data["screens"]) == len(live)
    for s in data["screens"]:
        assert s["img"].startswith("data:image/")
        assert s["boxes"], "every screen exposes clickable [XX-NN] overlays"
    assert any('class="pid"' in f["html"] for f in data["features"])
def test_python_code_qt_screens(tmp_path):
    """Pure-code Qt builders (no .ui file) still yield numbered screens and controls."""
    app = tmp_path / "code_qt_app"
    app.mkdir()
    (app / "win.py").write_text(
        "from PySide6.QtWidgets import QMainWindow, QPushButton, QLineEdit, QComboBox, QApplication\n"
        "class MainWindow(QMainWindow):\n"
        "    def __init__(self):\n"
        "        super().__init__()\n"
        "        self.btn_go = QPushButton('运行', self)\n"
        "        self.tb_name = QLineEdit(self)\n"
        "        self.cb_mode = QComboBox(self)\n"
        "        self.btn_go.clicked.connect(self.on_go)\n"
        "        self.tb_name.textChanged.connect(self.on_name)\n"
        "    def on_go(self):\n"
        "        print('go')\n"
        "    def on_name(self, text):\n"
        "        print(text)\n"
        "if __name__ == '__main__':\n"
        "    a = QApplication([])\n"
        "    w = MainWindow()\n"
        "    w.show()\n"
        "    a.exec()\n", encoding="utf-8")
    o = tmp_path / "out"
    assert slean(["extract", str(app), "--out", str(o)]) == 0
    m = J(o, "manifest")
    f = J(o, "facts")
    assert len(m["screens"]) == 1 and m["screens"][0]["category"] == "M"
    by_obj = {c["visual_anchor"]["object_name"]: c for c in f["ports"] if c["visual_anchor"].get("object_name")}
    assert by_obj["btn_go"]["status"] == "bound"
    assert by_obj["btn_go"]["label"] == "运行"
    assert by_obj["tb_name"]["status"] == "bound"
    assert by_obj["cb_mode"]["status"] in ("bound", "dead_port")
    assert len(m["id_registry"]) == len(set(m["id_registry"]))
