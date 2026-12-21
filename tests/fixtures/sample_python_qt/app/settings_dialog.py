import os

from PyQt6 import uic
from PyQt6.QtWidgets import QDialog


class SettingsDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        uic.loadUi(os.path.join(os.path.dirname(__file__), "..", "ui", "settings_dialog.ui"), self)
        self.comboFormat.addItems(["png", "tiff", "raw"])
        self.comboTheme.addItems(["light", "dark"])
        self.btnClose.clicked.connect(self.accept)
