"""Main window of the multi-channel image acquisition demo (test fixture with planted bugs).

Planted defects (S-Lean must find all of them):
  (1) btnExport exists in the .ui but is never connected            -> dead_port
  (2) Settings "theme" combo writes self.theme which nobody reads   -> write_only_state
  (3) channel 3 save handler copies channel 2's buffer               -> clone_mismatch
  (4) on_save writes a file with no exception handling               -> unhandled_fault
      (config_loader.load_config swallows every error silently)     -> silent_except
  (5) changing the save format while acquisition runs is unguarded  -> interaction_conflict
"""
import os
import threading
import time

from PyQt6 import uic
from PyQt6.QtWidgets import QMainWindow

from app.about_dialog import AboutDialog
from app.config_loader import load_config
from app.constants import ACQ_INTERVAL_S, FRAME_BYTES
from app.settings_dialog import SettingsDialog
from app.storage import write_frame

UI_DIR = os.path.join(os.path.dirname(__file__), "..", "ui")


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        uic.loadUi(os.path.join(UI_DIR, "main_window.ui"), self)
        self.acquiring = False
        self.worker = None
        self.frame = None
        self.frame_count = 0
        self.pending_name = ""
        self.save_format = "png"
        self.theme = "light"
        self.config = {}
        self.buf_lock = threading.Lock()
        self.ch1_buffer = b""
        self.ch2_buffer = b""
        self.ch3_buffer = b""
        self.ch4_buffer = b""

        self.btnStartAcq.clicked.connect(self.start_acquisition)
        self.btnStopAcq.clicked.connect(self.stop_acquisition)
        self.btnSave.clicked.connect(self.on_save)
        self.btnSettings.clicked.connect(self.open_settings)
        self.btnAbout.clicked.connect(lambda: self.show_about())
        self.btnCh1Save.clicked.connect(self.save_ch1)
        self.btnCh2Save.clicked.connect(self.save_ch2)
        self.btnCh3Save.clicked.connect(self.save_ch3)
        self.btnCh4Save.clicked.connect(self.save_ch4)
        # NOTE: btnExport is never connected (planted bug 1)

    # ------------------------------------------------------------------ acquisition
    def start_acquisition(self):
        if self.acquiring:
            return
        self.acquiring = True
        self.worker = threading.Thread(target=self._acquire_loop, daemon=True)
        self.worker.start()

    def stop_acquisition(self):
        self.acquiring = False
        if self.worker is not None:
            self.worker.join(timeout=1.0)

    def _grab_frame(self):
        return bytes(FRAME_BYTES)

    def _acquire_loop(self):
        while self.acquiring:
            frame = self._grab_frame()
            quarter = FRAME_BYTES // 4
            with self.buf_lock:
                self.frame = frame
                self.ch1_buffer = frame[0:quarter]
                self.ch2_buffer = frame[quarter:2 * quarter]
                self.ch3_buffer = frame[2 * quarter:3 * quarter]
                self.ch4_buffer = frame[3 * quarter:]
                self.frame_count += 1
                # the format is re-read for every frame (planted bug 5: settings can change it mid-run)
                self.pending_name = "frame_%05d.%s" % (self.frame_count, self.save_format)
            time.sleep(ACQ_INTERVAL_S)

    # ------------------------------------------------------------------ saving
    def output_dir(self):
        return os.path.expanduser("~/captures")

    def on_save(self):
        with self.buf_lock:
            frame = self.frame
            name = self.pending_name
        if frame is None:
            return
        path = os.path.join(self.output_dir(), name)
        write_frame(path, frame)  # planted bug 4: no try/except around disk IO

    def save_ch1(self):
        with self.buf_lock:
            data = self.ch1_buffer
        try:
            write_frame(os.path.join(self.output_dir(), "ch1.raw"), data)
        except OSError as exc:
            self.statusBar().showMessage("ch1 save failed: %s" % exc)

    def save_ch2(self):
        with self.buf_lock:
            data = self.ch2_buffer
        try:
            write_frame(os.path.join(self.output_dir(), "ch2.raw"), data)
        except OSError as exc:
            self.statusBar().showMessage("ch2 save failed: %s" % exc)

    def save_ch3(self):
        with self.buf_lock:
            data = self.ch2_buffer  # planted bug 3: copy-paste, should be ch3_buffer
        try:
            write_frame(os.path.join(self.output_dir(), "ch3.raw"), data)
        except OSError as exc:
            self.statusBar().showMessage("ch3 save failed: %s" % exc)

    def save_ch4(self):
        with self.buf_lock:
            data = self.ch4_buffer
        try:
            write_frame(os.path.join(self.output_dir(), "ch4.raw"), data)
        except OSError as exc:
            self.statusBar().showMessage("ch4 save failed: %s" % exc)

    # ------------------------------------------------------------------ settings
    def open_settings(self):
        dlg = SettingsDialog(self)
        dlg.comboFormat.setCurrentText(self.save_format)
        dlg.comboFormat.currentTextChanged.connect(self.on_format_changed)
        dlg.comboTheme.currentTextChanged.connect(self.on_theme_changed)
        dlg.btnLoadConfig.clicked.connect(self.on_load_config)
        dlg.exec()

    def on_format_changed(self, text):
        self.save_format = text  # planted bug 5: no "if self.acquiring" guard

    def on_theme_changed(self, text):
        self.theme = text  # planted bug 2: nobody ever reads self.theme

    def on_load_config(self):
        self.config = load_config(os.path.expanduser("~/.acq_config.json"))
        self.statusBar().showMessage("loaded %d settings" % len(self.config))

    def show_about(self):
        dlg = AboutDialog(self)
        dlg.exec()
