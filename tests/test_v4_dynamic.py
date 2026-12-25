"""Unit tests for S-Lean V4 dynamic verification engine."""
from pathlib import Path
from slean import __version__
from slean.common import IGNORED_DIRS
from slean.dynamic import classify_error, parse_pytest_failures, parse_pytest_summary, run_dynamic


def test_v4_version_and_ignores():
    assert __version__ == "4.0.0"
    for d in ("vendor", "third_party", "build", "dist", "slean_report"):
        assert d in IGNORED_DIRS


def test_classify_error():
    assert classify_error("FileNotFoundError: MT_API.dll not found") == "env_missing"
    assert classify_error("ModuleNotFoundError: No module named 'pypylon'") == "env_missing"
    assert classify_error("设备未连接，请检查网线") == "env_missing"
    assert classify_error("AttributeError: 'NoneType' object has no attribute 'hosts'") == "code_defect"
    assert classify_error("ZeroDivisionError: division by zero") == "code_defect"


def test_parse_pytest_output():
    out = """
FAILED tests/test_math.py::test_div - ZeroDivisionError: division by zero
FAILED tests/test_hw.py::test_camera - FileNotFoundError: pypylon DLL missing
2 failed, 15 passed, 1 skipped in 1.23s
"""
    assert parse_pytest_summary(out) == {"passed": 15, "failed": 2, "error": 0, "skipped": 1}
    failures = parse_pytest_failures(out)
    assert len(failures) == 2
    assert failures[0]["classification"] == "code_defect"
    assert failures[1]["classification"] == "env_missing"


def test_run_dynamic_writes_report(tmp_path):
    target = tmp_path / "proj"
    (target / "tests").mkdir(parents=True)
    (target / "tests" / "test_ok.py").write_text("def test_one():\n    assert 1 + 1 == 2\n", encoding="utf-8")
    out = tmp_path / "out"
    report = run_dynamic(out, target, with_pytest=True, with_ui=False)
    assert report["version"] == "4.0.0"
    assert report["summary"]["pytest_passed"] == 1
    assert report["summary"]["code_defects"] == 0
    assert (out / "02_slean_verified" / "dynamic_report.json").is_file()


def test_lambda_default_param_resolution(tmp_path):
    """Ensure `lambda _, fn=action: fn()` is not flagged, while missing slots still are."""
    from slean.extractors.base import extract_project
    from slean.verifier.feature_builder import build_verified

    src = tmp_path / "app.py"
    src.write_text(
        "from PySide6.QtWidgets import QWidget, QPushButton\n"
        "class Win(QWidget):\n"
        "    def __init__(self):\n"
        "        super().__init__()\n"
        "        for label, action in (('A', self.ok), ('B', self.ok)):\n"
        "            b = QPushButton(label)\n"
        "            b.clicked.connect(lambda _, fn=action: fn())\n"
        "        self.bad_btn = QPushButton('Bad')\n"
        "        self.bad_btn.clicked.connect(lambda _, fn=self.missing: fn())\n"
        "    def ok(self):\n"
        "        return 1\n",
        encoding="utf-8",
    )
    facts, _ = extract_project(tmp_path, tmp_path / "out")
    _, report = build_verified(facts)
    unresolved = [b for b in report["bugs"] if b["category"] == "unresolved_slot"]
    missing_names = [b["evidence"].get("missing_handler") for b in unresolved]
    assert "fn" not in missing_names
    assert "missing" in missing_names


def test_getattr_read_elsewhere_prevents_write_only_false_positive(tmp_path):
    """Ensure `getattr(self, '_used', None)` prevents R2 false positive while `_never` is still flagged."""
    from slean.extractors.base import extract_project
    from slean.verifier.feature_builder import build_verified

    src = tmp_path / "view.py"
    src.write_text(
        "from PySide6.QtWidgets import QWidget, QPushButton\n"
        "class View(QWidget):\n"
        "    def __init__(self):\n"
        "        super().__init__()\n"
        "        self.btn = QPushButton('Go')\n"
        "        self.btn.clicked.connect(self.go)\n"
        "    def go(self):\n"
        "        self._used = 1\n"
        "        self._never = 2\n"
        "    def other(self):\n"
        "        return getattr(self, '_used', None)\n",
        encoding="utf-8",
    )
    facts, _ = extract_project(tmp_path, tmp_path / "out")
    _, report = build_verified(facts)
    wo = [b["evidence"].get("state", "") for b in report["bugs"] if b["category"] == "write_only_state"]
    assert not any("_used" in s for s in wo)
    assert any("_never" in s for s in wo)


