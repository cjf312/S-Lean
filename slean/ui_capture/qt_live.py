"""Qt runtime live capture.

Launches the target application for real (in-process, same interpreter as the target's
Qt runtime), lets Qt lay out every window normally, grabs each window as a real PNG and
records the geometry of every identifyable control.  Sub-windows that are created on demand
by button clicks are opened by clicking through the running application (or by calling the
constructor) so their real pixels and widget rectangles can be captured too.

The geometry is written next to the PNG as ``<key>.geometry.json`` (same format the
``capture-ui`` step already reads), so a later ``slean capture-ui`` annotates the real
screenshots without inventing anything.
"""
from __future__ import annotations

import importlib
import importlib.util
import json
import os
import sys
import time
from pathlib import Path

# widget class name -> attribute that carries a readable label on that widget
_TEXT_ATTRS = {
    "abstractButton": ("text",),
    "qComboBox": ("currentText", "toolTip", "placeholderText"),
    "qLineEdit": ("placeholderText", "toolTip", "text"),
    "qSpinBox": ("specialValueText", "toolTip", "prefix", "suffix"),
    "qDoubleSpinBox": ("specialValueText", "toolTip", "prefix", "suffix"),
    "qSlider": ("toolTip",),
    "qTableWidget": ("toolTip",),
    "qListWidget": ("toolTip",),
    "qTreeWidget": ("toolTip",),
    "qCheckBox": ("text",),
    "qRadioButton": ("text",),
    "qLabel": ("text",),
}


_binding = None

def _qt():
    """Load whichever Qt binding the target actually uses."""
    for name in ([_binding] if _binding else ("PyQt6", "PySide6", "PyQt5", "PySide2")):
        try:
            importlib.import_module(name)
        except ImportError:
            continue
        return (importlib.import_module(name + ".QtCore"),
                importlib.import_module(name + ".QtGui"),
                importlib.import_module(name + ".QtWidgets"))
    raise ImportError("no Qt binding (PyQt6/PySide6/PyQt5/PySide2) is installed")


def _clickable(ctrl: dict) -> bool:
    return ctrl.get("kind") in ("button", "checkbox", "radio", "combobox")


class LiveRunner:
    def __init__(self, out_dir: str | Path, target: str | Path, manifest: dict, facts: dict,
                 driver: str | None = None, screens: list[str] | None = None,
                 keep_open: bool = False):
        self.out = Path(out_dir)
        self.real = self.out / "01_ui_screenshots" / "_real"
        self.target = Path(target).resolve()
        self.manifest = manifest
        self.facts = facts
        self.driver = driver
        self.only = set(screens or [])
        self.keep_open = keep_open
        self.app = None
        self.windows: dict[str, tuple[object, object]] = {}   # key -> (window, screen dict)
        self.by_class: dict[str, dict] = {}
        self.captured: dict[str, dict] = {}
        self.notes: list[str] = []

    # ---------------------------------------------------------------- screens
    def _screen_key(self, screen_id: str) -> str:
        return screen_id.replace("#", "")

    def _controls_of(self, screen_id: str) -> list[dict]:
        return [c for c in self.manifest.get("controls", []) if c.get("screen_id") == screen_id]

    def _screen_meta(self, screen_id: str) -> dict | None:
        for s in self.manifest.get("screens", []):
            if s["screen_id"] == screen_id:
                return s
        return None

    def _match_widget(self, window, ctrl: dict) -> object | None:
        QtCore, QtGui, QtWidgets = _qt()
        full = ctrl.get("object_name") or ""
        obj = full.split("::", 1)[1] if "::" in full else full
        if obj:
            attr = getattr(window, obj, None)
            if isinstance(attr, QtWidgets.QWidget):
                return attr
            found = window.findChild(QtWidgets.QWidget, obj)
            if found is not None:
                return found
            for w in window.findChildren(QtWidgets.QWidget):
                if w.objectName() == obj:
                    return w
        wc = ctrl.get("widget_class") or ""
        if wc:
            cls = getattr(QtWidgets, wc, None)
            if cls is not None:
                matches = [w for w in window.findChildren(cls) if w.isVisible()]
                if len(matches) == 1:
                    return matches[0]
        text = (ctrl.get("text") or "").strip()
        if text:
            for w in window.findChildren(QtWidgets.QWidget):
                if not w.isVisible():
                    continue
                label = None
                try:
                    label = w.text() if hasattr(w, "text") else None
                except Exception:
                    label = None
                if label and label.strip() == text:
                    return w
        return None

    def _geometry(self, window, screen_id: str) -> dict:
        QtCore, QtGui, QtWidgets = _qt()
        geo: dict[str, list] = {}
        for ctrl in self._controls_of(screen_id):
            w = self._match_widget(window, ctrl)
            if w is None:
                continue
            try:
                if not w.isVisible():
                    continue
                p = w.mapTo(window, w.rect().topLeft())
                geo[ctrl.get("object_name") or ""] = [int(p.x()), int(p.y()), int(w.width()), int(w.height())]
            except Exception:
                continue
        return geo

    def _grab(self, window, name: str):
        QtCore, QtGui, QtWidgets = _qt()
        self.app.processEvents()
        for _ in range(3):
            QtCore.QCoreApplication.processEvents()
            time.sleep(0.05)
        grab = getattr(type(window), "grab", None)
        if grab is QtWidgets.QWidget.grab or grab is None:
            pix = window.grab()
        else:
            # The window class has its own grab() (e.g. AlignWindow.grab(ccd)); call Qt's.
            pix = QtWidgets.QWidget.grab(window)
        self.real.mkdir(parents=True, exist_ok=True)
        path = self.real / (name + ".png")
        pix.save(str(path))
        return path, pix.size()

    def _register_window(self, window, screen_id: str, key: str | None = None):
        QtCore, QtGui, QtWidgets = _qt()
        key = key or self._screen_key(screen_id)
        meta = self._screen_meta(screen_id) or {}
        self.by_class[meta.get("object_name", key)] = {"screen_id": screen_id, "key": key,
                                                        "window": window}
        return key

    # ---------------------------------------------------------------- UI helpers
    def _click_button(self, window, text: str) -> bool:
        QtCore, QtGui, QtWidgets = _qt()
        for b in window.findChildren(QtWidgets.QAbstractButton):
            if not b.isVisible():
                continue
            try:
                label = b.text() or ""
            except Exception:
                label = ""
            if label.strip() == text:
                b.click()
                self._pump(0.25)
                return True
        return False

    def _pump(self, seconds: float = 0.15):
        QtCore, QtGui, QtWidgets = _qt()
        end = time.time() + seconds
        while time.time() < end:
            self.app.processEvents()
            time.sleep(0.01)

    # ---------------------------------------------------------------- main entry
    def run(self) -> dict:
        global _binding
        names = [n for n in self.facts["meta"]["frameworks"] if n in ("PyQt6","PySide6","PyQt5","PySide2")]
        _binding = names[0] if len(names)==1 else None
        if str(self.target) not in sys.path:
            sys.path.insert(0, str(self.target))
        for sub in ("source",):
            p = self.target / sub
            if p.is_dir() and str(p) not in sys.path:
                sys.path.insert(0, str(p))
        QtCore, QtGui, QtWidgets = _qt()
        self.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv[:1])
        if os.environ.get("QT_QPA_PLATFORM") == "offscreen":
            font = Path(os.environ.get("WINDIR","C:/Windows")) / "Fonts/msyh.ttc"
            if font.exists():
                fid = QtGui.QFontDatabase.addApplicationFont(str(font))
                families = QtGui.QFontDatabase.applicationFontFamilies(fid) if fid>=0 else []
                if families:
                    self.app.setFont(QtGui.QFont(families[0], 10))
        if self.driver:
            ok = self._run_driver()
            if not ok:
                self.notes.append("driver failed")
                raise RuntimeError(str(self.notes))
        else:
            self._run_generic()
        self._pump(0.2)
        self._save_manifest()
        if not self.keep_open:
            self._close_all()
        return {"captured": self.captured, "notes": self.notes}

    def _run_generic(self):
        for screen in self.manifest.get("screens", []):
            obj = screen.get("object_name") or ""
            if not obj:
                continue
            if self.only and screen["screen_id"] not in self.only:
                continue
            if self._screen_key(screen["screen_id"]) in self.captured:
                continue
            cls = self._find_class(obj)
            if cls is None:
                continue
            try:
                win = self._construct(screen, obj, cls)
            except Exception as exc:
                self.notes.append("cannot build %s: %r" % (obj, exc))
                continue
            win.show()
            self._pump(0.4)
            try:
                self._capture_screen(win, screen)
            except Exception as exc:
                self.notes.append("cannot capture %s: %r" % (obj, exc))

    def _stub(self, param: str, name: str):
        """Return a harmless stand-in for a constructor parameter (simulated device)."""
        QtCore, QtGui, QtWidgets = _qt()
        low = param.lower()
        if low == "parent":
            return None
        if low in ("text", "title", "name", "label", "user", "host"):
            return name if low == "name" else ""
        if low in ("port", "probe_port"):
            return 8790
        if low in ("base_dir", "record_dir"):
            return tempfile_dir()
        if low in ("password", "pwd", "passwd"):
            return "slean-live"
        if low in ("callback", "on_event", "send", "notify", "info_provider", "push"):
            return lambda *a, **k: None
        return None

    def _construct(self, screen: dict, name: str, cls):
        """Construct one window for live capture.

        Parameter names are matched by signature; unknown parameters get harmless
        stand-ins so hardware-dependent windows are built with simulated devices rather
        than skipped.  QTimer / signal-related parameters are left to the default path
        when the plain call works.
        """
        import inspect
        try:
            return cls()
        except TypeError:
            pass
        sig = inspect.signature(cls.__init__)
        kwargs = {}
        for param, p in sig.parameters.items():
            if param == "self" or p.default is not p.empty or p.kind in (
                    p.VAR_POSITIONAL, p.VAR_KEYWORD):
                continue
            kwargs[param] = self._stub(param, name)
        if kwargs:
            try:
                return cls(**kwargs)
            except Exception:
                pass
        try:
            return cls(None)
        except TypeError:
            raise

    def _discover_widgets(self, win, existing_rects: list[list[int]]) -> list[dict]:
        """Enumerate all real visible interactive Qt widgets not yet matched statically."""
        QtCore, QtGui, QtWidgets = _qt()
        found: list[dict] = []
        seen_rects: list[list[int]] = [list(r) for r in existing_rects if len(r) == 4]
        win_w = int(QtWidgets.QWidget.width(win))
        win_h = int(QtWidgets.QWidget.height(win))

        def _overlaps(r):
            x, y, w, h = r
            cx, cy = x + w / 2.0, y + h / 2.0
            for ex, ey, ew, eh in seen_rects:
                if ex <= cx <= ex + ew and ey <= cy <= ey + eh:
                    return True
            return False

        candidates = (
            win.findChildren(QtWidgets.QAbstractButton)
            + win.findChildren(QtWidgets.QComboBox)
            + win.findChildren(QtWidgets.QLineEdit)
            + win.findChildren(QtWidgets.QAbstractSpinBox)
        )
        for ctrl in candidates:
            try:
                if not ctrl.isVisible():
                    continue
                pos = ctrl.mapTo(win, QtCore.QPoint(0, 0))
                x, y = int(pos.x()), int(pos.y())
                w, h = int(ctrl.width()), int(ctrl.height())
                if w < 14 or h < 12 or x < 0 or y < 0 or x + w > win_w + 1 or y + h > win_h + 1:
                    continue
                w = min(w, win_w - x)
                h = min(h, win_h - y)
                rect = [x, y, w, h]
                if _overlaps(rect):
                    continue
                cls_name = ctrl.metaObject().className()
                label = ""
                if hasattr(ctrl, "text") and callable(ctrl.text):
                    label = str(ctrl.text() or "").strip()
                elif hasattr(ctrl, "currentText") and callable(ctrl.currentText):
                    label = str(ctrl.currentText() or "").strip()
                elif hasattr(ctrl, "placeholderText") and callable(ctrl.placeholderText):
                    label = str(ctrl.placeholderText() or "").strip()
                if not label and hasattr(ctrl, "toolTip") and callable(ctrl.toolTip):
                    label = str(ctrl.toolTip() or "").strip()
                obj_name = str(ctrl.objectName() or "").strip()
                kind = ("combobox" if isinstance(ctrl, QtWidgets.QComboBox) else
                        "checkbox" if isinstance(ctrl, QtWidgets.QCheckBox) else
                        "radio" if isinstance(ctrl, QtWidgets.QRadioButton) else
                        "lineedit" if isinstance(ctrl, QtWidgets.QLineEdit) else
                        "spinbox" if isinstance(ctrl, QtWidgets.QAbstractSpinBox) else
                        "button")
                seen_rects.append(rect)
                found.append({
                    "class": cls_name,
                    "kind": kind,
                    "object_name": obj_name,
                    "label": label[:48],
                    "rect": rect,
                })
                if len(found) >= 60:
                    break
            except Exception:
                continue
        return found

    def _capture_screen(self, win, screen: dict):
        key = self._screen_key(screen["screen_id"])
        path, size = self._grab(win, key)
        geo = self._geometry(win, screen["screen_id"])
        QtWidgets = _qt()[2]
        logical = [int(QtWidgets.QWidget.width(win)), int(QtWidgets.QWidget.height(win))]
        geo_out = dict(geo)
        geo_out["_size"] = logical
        discovered = self._discover_widgets(win, list(geo.values()))
        if discovered:
            geo_out["_discovered"] = discovered
        self.captured[key] = {"path": str(path), "size": [int(size.width()), int(size.height())],
                              "geometry": geo, "discovered": discovered}
        (self.real / (key + ".geometry.json")).write_text(
            json.dumps(geo_out, ensure_ascii=False, indent=1), encoding="utf-8")
        screen["live_size"] = logical
        screen["size"] = logical
        screen["render_mode"] = "real"
        screen["live_captured"] = True
        self.windows[key] = (win, screen)

    def capture(self, screen_id: str, win, key: str | None = None) -> dict:
        """Public entry for drivers: register + grab one real window."""
        win.show()
        self._pump(0.45)
        screen = self._screen_meta(screen_id)
        if screen is None:
            raise KeyError("unknown screen id: %s" % screen_id)
        self._capture_screen(win, screen)
        return self.captured.get(key or self._screen_key(screen_id), {})

    def _save_manifest(self):
        (self.out / "01_facts" / "ui_manifest.json").write_text(
            json.dumps(self.manifest, ensure_ascii=False, indent=1), encoding="utf-8")

    def _find_class(self, name: str):
        """Find a window class in the target project.

        Import modules whose file text mentions ``name`` first, then fall back to any
        loaded module.
        """
        seen = set()
        skip_parts = {"slean_output", "slean_report", ".venv", "venv", "build", "dist", "vendor", "third_party"}
        for py in sorted(self.target.rglob("*.py")):
            if skip_parts.intersection(py.parts) or any(p.startswith("slean_out") for p in py.parts):
                continue
            try:
                if name not in py.read_text(encoding="utf-8", errors="replace"):
                    continue
            except OSError:
                continue
            rel = py.relative_to(self.target).with_suffix("").parts
            mod_name = ".".join(rel)
            if mod_name.endswith(".__init__"):
                mod_name = mod_name[:-len(".__init__")]
            if not mod_name or mod_name in seen:
                continue
            seen.add(mod_name)
            try:
                mod = importlib.import_module(mod_name)
            except Exception:
                continue
            if hasattr(mod, name):
                return getattr(mod, name)
        for mod_name in reversed(list(sys.modules)):
            mod = sys.modules.get(mod_name)
            if mod is not None and hasattr(mod, name):
                return getattr(mod, name)
        return None

    def _close_all(self):
        for item in list(self.windows.values()):
            try:
                item[0].hide()
                item[0].deleteLater()
            except Exception:
                pass
        self._pump(0.1)

    # ---------------------------------------------------------------- driver
    def _run_driver(self) -> bool:
        path = Path(self.driver).resolve()
        if not path.is_file():
            self.notes.append("driver not found: %s" % path)
            return False
        spec = importlib.util.spec_from_file_location("slean_live_driver", str(path))
        mod = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(mod)
        except Exception as exc:
            self.notes.append("driver import failed: %r" % exc)
            return False
        ctx = _DriverCtx(self)
        try:
            fn = getattr(mod, "drive")
            fn(ctx)
        except Exception as exc:
            import traceback
            self.notes.append("driver error: %r" % exc)
            self.notes.append(traceback.format_exc())
        self._close_all()
        return True


def tempfile_dir() -> Path:
    import tempfile
    return Path(tempfile.mkdtemp(prefix="slean_live_"))


class _DriverCtx:
    def __init__(self, runner: LiveRunner):
        self.runner = runner

    def pump(self, seconds: float = 0.15):
        return self.runner._pump(seconds)

    def capture(self, screen_id: str, win, key: str | None = None) -> dict:
        return self.runner.capture(screen_id, win, key)

    def __getattr__(self, item):
        return getattr(self.runner, item)


def capture_live(out_dir: str | Path, target: str | Path, *, driver: str | None = None,
                 screens: list[str] | None = None, keep_open: bool = False) -> dict:
    out = Path(out_dir)
    manifest = json.loads((out / "01_facts" / "ui_manifest.json").read_text(encoding="utf-8"))
    facts = json.loads((out / "01_facts" / "facts.json").read_text(encoding="utf-8"))
    runner = LiveRunner(out, target, manifest, facts, driver=driver, screens=screens,
                        keep_open=keep_open)
    return runner.run()
