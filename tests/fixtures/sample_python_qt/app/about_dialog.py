import os

from PyQt6 import uic
from PyQt6.QtWidgets import QDialog


class AboutDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        uic.loadUi(os.path.join(os.path.dirname(__file__), "..", "ui", "about_dialog.ui"), self)
        self.btnOk.clicked.connect(self.accept)
