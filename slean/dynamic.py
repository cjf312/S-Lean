"""S-Lean V4 dynamic verification engine.

Runs inside an isolated environment (temporary app home, offscreen Qt platform)
when explicitly authorized by the user:
1. Optional `pytest` suite discovery & execution with failure classification.
2. Safe Qt dynamic UI exploration: enumerates ALL real visible interactive
   controls (including dynamically generated / unnamed loop widgets), switches
   QTabWidget pages, clicks non-destructive controls, and captures uncaught
   Python exceptions and Qt warning/critical/fatal messages.
3. Separates real `code_defect` issues from expected `env_missing` issues
   (missing motor/camera/DLL/network in an offline test environment).
"""
from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
import tempfile
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from slean.common import out_path, write_json

# Patterns indicating missing physical hardware or offline test dependencies
# rather than a code bug in the application itself.
ENV_MISSING_RE = re.compile(
    r"pypylon|MT_API|Ophir|FilterWheel|zauxdll|zmotion|pyserial|serial\.|COM\d+|"
    r"No module named|DLL load failed|cannot find.*dll|FileNotFoundError|"
    r"ConnectionRefusedError|ConnectionResetError|TimeoutError|timed out|"
    r"未连接|离线|找不到.*设备|无相机|未发现.*设备|未配置凭据|硬件不可用|"
    r"PermissionError|Access is denied|拒绝访问",
    re.IGNORECASE,
)

# Real Python / UI defect signatures.
CODE_DEFECT_RE = re.compile(
    r"AttributeError|TypeError|KeyError|IndexError|ZeroDivisionError|"
    r"NameError|UnboundLocalError|RecursionError|AssertionError|"
    r"SyntaxError|IndentationError|RuntimeError|ValueError",
)

# Control labels skipped during automated safe clicking to avoid quitting the
# app, opening blocking OS file dialogs, deleting data, or commanding hardware.
UNSAFE_CLICK_RE = re.compile(
    r"退出|关闭|删除|移除|清空|卸载|重置|复位|急停|停止|移动|绝对|相对|点动|"
    r"触发|发射|打靶|保存|另存|导出|导入|浏览|打开文件|选择文件|连接|断开|"
    r"配对|解除|重启|确定|应用|运行|开始|执行|quit|exit|close|delete|remove|"
    r"clear|reset|stop|halt|estop|move|fire|trigger|save|export|import|browse|"
    r"connect|disconnect|pair|reboot|restart",
    re.IGNORECASE,
)

_PYTEST_COUNT_RE = re.compile(r"(\d+)\s+(passed|failed|errors?|skipped|xfailed|xpassed)")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def classify_error(text: str) -> str:
    """Classify an error message as ``env_missing`` or ``code_defect``."""
    msg = text or ""
    if ENV_MISSING_RE.search(msg):
        return "env_missing"
    if CODE_DEFECT_RE.search(msg):
        return "code_defect"
    return "code_defect"


def parse_pytest_summary(output: str) -> dict[str, int]:
    """Parse counts from pytest summary output."""
    counts = {"passed": 0, "failed": 0, "error": 0, "skipped": 0}
    lines = [ln.strip() for ln in (output or "").splitlines() if ln.strip()]
    summary_line = ""
    for ln in reversed(lines):
        if _PYTEST_COUNT_RE.search(ln):
            summary_line = ln
            break
    for num_s, kind in _PYTEST_COUNT_RE.findall(summary_line):
        n = int(num_s)
        if kind.startswith("error"):
            counts["error"] += n
        elif kind in counts:
            counts[kind] += n
    return counts


def parse_pytest_failures(output: str) -> list[dict[str, str]]:
    """Extract individual failed/error lines from pytest short output."""
    items: list[dict[str, str]] = []
    for ln in (output or "").splitlines():
        s = ln.strip()
        if s.startswith(("FAILED ", "ERROR ")):
            kind, _, rest = s.partition(" ")
            items.append({
                "status": kind.lower(),
                "test": rest.strip(),
                "classification": classify_error(rest),
            })
    return items


def run_pytest(target: str | Path, *, timeout: int = 180) -> dict[str, Any]:
    """Run target project's pytest suite in an isolated offline environment."""
    root = Path(target).resolve()
    tests_dir = root / "tests"
    if not tests_dir.is_dir():
        return {"ran": False, "reason": "目标目录无 tests/", "counts": {}, "failures": []}

    tmp_home = tempfile.mkdtemp(prefix="slean_v4_pytest_")
    env = os.environ.copy()
    env.setdefault("PLAB_HOME", tmp_home)
    env.setdefault("PLAB_MOTION_DIR", str(Path(tmp_home) / "motion"))
    env.setdefault("QT_QPA_PLATFORM", "offscreen")

    started = time.monotonic()
    cmd = [sys.executable, "-B", "-m", "pytest", "--tb=short", "-q", "--no-header"]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(root),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        raw = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
        counts = parse_pytest_summary(raw)
        failures = parse_pytest_failures(raw)
        return {
            "ran": True,
            "exit_code": proc.returncode,
            "duration_s": round(time.monotonic() - started, 2),
            "counts": counts,
            "failures": failures,
            "tail": raw.splitlines()[-30:],
        }
    except subprocess.TimeoutExpired:
        return {
            "ran": True,
            "exit_code": -1,
            "duration_s": round(time.monotonic() - started, 2),
            "reason": f"pytest 超时（>{timeout}s）",
            "counts": {},
            "failures": [],
        }
    except OSError as exc:
        return {"ran": False, "reason": str(exc), "counts": {}, "failures": []}


def _load_qt():
    for name in ("PySide6", "PyQt6", "PySide2", "PyQt5"):
        try:
            QtCore = importlib.import_module(name + ".QtCore")
            QtWidgets = importlib.import_module(name + ".QtWidgets")
            return name, QtCore, QtWidgets
        except ImportError:
            continue
    return None, None, None


import importlib  # noqa: E402


def _pump(app, QtCore, seconds: float = 0.08) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        app.processEvents(QtCore.QEventLoop.ProcessEventsFlag.AllEvents, 20)
        time.sleep(0.01)


def probe_qt_dynamic(
    target: str | Path,
    *,
    driver: str | None = None,
    max_clicks: int = 40,
    max_seconds: float = 25.0,
) -> dict[str, Any]:
    """Safely enumerate real visible Qt controls, switch tabs, and click safe buttons."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    tmp_home = tempfile.mkdtemp(prefix="slean_v4_ui_")
    os.environ.setdefault("PLAB_HOME", tmp_home)
    os.environ.setdefault("PLAB_MOTION_DIR", str(Path(tmp_home) / "motion"))

    binding, QtCore, QtWidgets = _load_qt()
    if binding is None:
        return {"ran": False, "reason": "未安装 Qt 绑定（PySide6/PyQt6）"}

    root = Path(target).resolve()
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(["slean-v4-probe"])

    exceptions: list[dict[str, str]] = []
    qt_messages: list[dict[str, str]] = []
    current_action = {"label": "startup"}

    prev_hook = sys.excepthook

    def _excepthook(etype, exc, tb):
        msg = "".join(traceback.format_exception(etype, exc, tb))
        exceptions.append({
            "action": current_action["label"],
            "type": etype.__name__,
            "message": str(exc)[:300],
            "classification": classify_error(msg),
        })

    def _qt_handler(mode, ctx, message):
        level = str(mode).split(".")[-1]
        if any(k in level for k in ("Warning", "Critical", "Fatal")):
            qt_messages.append({
                "action": current_action["label"],
                "level": level,
                "message": str(message)[:300],
                "classification": classify_error(str(message)),
            })

    sys.excepthook = _excepthook
    prev_handler = QtCore.qInstallMessageHandler(_qt_handler)

    # Prevent modal OS/Qt dialogs opened by dynamic clicks from blocking the probe,
    # returning values that match Qt's real API contracts.
    _modal_patches: list[tuple[Any, str, Any]] = []
    def _patch(obj, attr, repl):
        if hasattr(obj, attr):
            _modal_patches.append((obj, attr, getattr(obj, attr)))
            setattr(obj, attr, repl)
    try:
        QtGui = importlib.import_module(binding + ".QtGui")
    except ImportError:
        QtGui = None
    _returns = {
        "getOpenFileName": lambda *a, **k: ("", ""),
        "getSaveFileName": lambda *a, **k: ("", ""),
        "getExistingDirectory": lambda *a, **k: "",
        "getText": lambda *a, **k: ("", False),
        "getInt": lambda *a, **k: (0, False),
        "getDouble": lambda *a, **k: (0.0, False),
        "getItem": lambda *a, **k: ("", False),
        "getColor": (lambda *a, **k: QtGui.QColor()) if QtGui else (lambda *a, **k: None),
    }
    for _cls_name in ("QDialog", "QMessageBox", "QFileDialog", "QInputDialog", "QColorDialog"):
        _cls = getattr(QtWidgets, _cls_name, None)
        if _cls is None:
            continue
        _patch(_cls, "exec", lambda self=None, *a, **k: 0)
        for _fn in ("information", "warning", "critical", "question", "about",
                    "getOpenFileName", "getSaveFileName", "getExistingDirectory",
                    "getText", "getInt", "getDouble", "getItem", "getColor"):
            if hasattr(_cls, _fn):
                _patch(_cls, _fn, _returns.get(_fn, lambda *a, **k: 0))

    discovered: list[dict[str, Any]] = []
    clicked: list[dict[str, str]] = []
    skipped: list[dict[str, str]] = []
    tabs_switched = 0
    started = time.monotonic()

    class _ProbeCtx:
        def __init__(self):
            self.notes: list[str] = []

        def pump(self, seconds: float = 0.08):
            _pump(app, QtCore, seconds)

        def capture(self, screen_id: str, win, key: str | None = None):
            nonlocal tabs_switched
            if time.monotonic() - started > max_seconds:
                return {}
            current_action["label"] = f"open:{screen_id}"
            try:
                win.show()
                _pump(app, QtCore, 0.12)
            except Exception as exc:
                exceptions.append({
                    "action": current_action["label"],
                    "type": type(exc).__name__,
                    "message": str(exc)[:300],
                    "classification": classify_error(traceback.format_exc()),
                })
                return {}

            # Switch every QTabWidget page and enumerate visible interactive widgets.
            for tab in win.findChildren(QtWidgets.QTabWidget):
                if time.monotonic() - started > max_seconds:
                    break
                for idx in range(tab.count()):
                    try:
                        current_action["label"] = f"tab:{screen_id}[{idx}]"
                        tab.setCurrentIndex(idx)
                        _pump(app, QtCore, 0.06)
                        tabs_switched += 1
                    except Exception as exc:
                        exceptions.append({
                            "action": current_action["label"],
                            "type": type(exc).__name__,
                            "message": str(exc)[:300],
                            "classification": classify_error(traceback.format_exc()),
                        })

            controls = win.findChildren(QtWidgets.QAbstractButton) + win.findChildren(QtWidgets.QComboBox)
            win_count = 0
            for ctrl in controls:
                try:
                    if not ctrl.isVisible() or not ctrl.isEnabled():
                        continue
                    cls_name = ctrl.metaObject().className()
                    label = ""
                    if hasattr(ctrl, "text") and callable(ctrl.text):
                        label = str(ctrl.text() or "").strip()
                    elif hasattr(ctrl, "currentText") and callable(ctrl.currentText):
                        label = str(ctrl.currentText() or "").strip()
                    obj_name = str(ctrl.objectName() or "").strip()
                    rect = ctrl.geometry()
                    pos = ctrl.mapTo(win, QtCore.QPoint(0, 0))
                    discovered.append({
                        "screen_id": screen_id,
                        "class": cls_name,
                        "object_name": obj_name,
                        "label": label[:48],
                        "rect": [int(pos.x()), int(pos.y()), int(rect.width()), int(rect.height())],
                    })
                    win_count += 1
                    if isinstance(ctrl, QtWidgets.QAbstractButton) and len(clicked) < max_clicks:
                        if time.monotonic() - started > max_seconds:
                            continue
                        if UNSAFE_CLICK_RE.search(label or obj_name):
                            skipped.append({"screen_id": screen_id, "label": label or obj_name, "reason": "unsafe_label"})
                            continue
                        current_action["label"] = f"click:{screen_id}:{label or obj_name or cls_name}"
                        try:
                            ctrl.click()
                            _pump(app, QtCore, 0.04)
                            clicked.append({"screen_id": screen_id, "label": label or obj_name or cls_name})
                        except Exception as exc:
                            exceptions.append({
                                "action": current_action["label"],
                                "type": type(exc).__name__,
                                "message": str(exc)[:300],
                                "classification": classify_error(traceback.format_exc()),
                            })
                except Exception:
                    continue
            return {"widgets": win_count}

    pctx = _ProbeCtx()
    try:
        if driver:
            dpath = Path(driver).resolve()
            spec = importlib.util.spec_from_file_location("slean_v4_driver", str(dpath))
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            mod.drive(pctx)
    except Exception as exc:
        exceptions.append({
            "action": "driver",
            "type": type(exc).__name__,
            "message": str(exc)[:300],
            "classification": classify_error(traceback.format_exc()),
        })
    finally:
        for obj, attr, orig in reversed(_modal_patches):
            try:
                setattr(obj, attr, orig)
            except Exception:
                pass
        sys.excepthook = prev_hook
        QtCore.qInstallMessageHandler(prev_handler)

    return {
        "ran": True,
        "binding": binding,
        "duration_s": round(time.monotonic() - started, 2),
        "widgets_discovered_count": len(discovered),
        "tabs_switched": tabs_switched,
        "clicked_count": len(clicked),
        "skipped_count": len(skipped),
        "discovered_sample": discovered[:200],
        "clicked": clicked,
        "skipped": skipped[:60],
        "runtime_exceptions": exceptions,
        "qt_messages": qt_messages[:100],
        "notes": pctx.notes,
    }


def run_dynamic(
    out_dir: str | Path,
    target: str | Path,
    *,
    driver: str | None = None,
    with_pytest: bool = True,
    with_ui: bool = True,
    pytest_timeout: int = 180,
) -> dict[str, Any]:
    """Execute V4 dynamic checks and save ``02_slean_verified/dynamic_report.json``."""
    out = Path(out_dir)
    pytest_res = run_pytest(target, timeout=pytest_timeout) if with_pytest else {"ran": False, "counts": {}, "failures": []}
    ui_res = probe_qt_dynamic(target, driver=driver) if with_ui else {"ran": False, "runtime_exceptions": [], "qt_messages": []}

    code_defects = sum(1 for e in pytest_res.get("failures", []) if e.get("classification") == "code_defect")
    code_defects += sum(1 for e in ui_res.get("runtime_exceptions", []) if e.get("classification") == "code_defect")
    env_missing = sum(1 for e in pytest_res.get("failures", []) if e.get("classification") == "env_missing")
    env_missing += sum(1 for e in ui_res.get("runtime_exceptions", []) if e.get("classification") == "env_missing")

    report = {
        "version": "4.0.0",
        "generated_at": _utc_now(),
        "target": str(Path(target).resolve()),
        "summary": {
            "code_defects": code_defects,
            "env_missing": env_missing,
            "pytest_passed": pytest_res.get("counts", {}).get("passed", 0),
            "pytest_failed": pytest_res.get("counts", {}).get("failed", 0),
            "ui_widgets_discovered": ui_res.get("widgets_discovered_count", 0),
            "ui_tabs_switched": ui_res.get("tabs_switched", 0),
            "ui_buttons_clicked": ui_res.get("clicked_count", 0),
            "ui_exceptions": len(ui_res.get("runtime_exceptions", [])),
            "qt_warnings": len(ui_res.get("qt_messages", [])),
        },
        "pytest": pytest_res,
        "ui_probe": ui_res,
    }
    write_json(out_path(out, "dynamic"), report)
    return report
