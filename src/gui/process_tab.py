"""
Run saved-frame processing and the other measurement products.

The tab reports which operations the user ticked. MainWindow asks the
controller to run them and to write thumbnails and datacubes.
"""

from typing import Optional

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QGroupBox,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)


class ProcessTab(QWidget):
    process_requested = Signal(object, str)  # operation names, product id
    thumbnail_requested = Signal()
    datacube_requested = Signal()
    calibration_frame_requested = Signal()
    calibration_file_requested = Signal()

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._frame_ready = False

        self.normalize_box = QCheckBox("Normalize (scale the brightest value to 1)")
        self.row_mean_box = QCheckBox("Row mean (collapse the frame to a trace)")
        self.normalize_box.toggled.connect(self._refresh_run)
        self.row_mean_box.toggled.connect(self._refresh_run)

        self.product_name = QLineEdit()
        self.product_name.setPlaceholderText("Product name")
        self.run_button = QPushButton("Run processing")
        self.run_button.clicked.connect(self._emit_run)

        self.thumbnail_button = QPushButton("Save thumbnail")
        self.thumbnail_button.setEnabled(False)
        self.thumbnail_button.clicked.connect(self.thumbnail_requested.emit)
        self.datacube_button = QPushButton("Build datacube")
        self.datacube_button.clicked.connect(self.datacube_requested.emit)
        self.calibration_frame_button = QPushButton("Save frame as calibration")
        self.calibration_frame_button.setEnabled(False)
        self.calibration_frame_button.clicked.connect(self.calibration_frame_requested.emit)
        self.calibration_file_button = QPushButton("Add calibration file")
        self.calibration_file_button.clicked.connect(self.calibration_file_requested.emit)

        self.status = QLabel("No processed product")
        self.status.setWordWrap(True)

        steps = QGroupBox("Operations")
        steps_layout = QVBoxLayout(steps)
        steps_layout.addWidget(self.normalize_box)
        steps_layout.addWidget(self.row_mean_box)
        steps_layout.addWidget(self.product_name)
        steps_layout.addWidget(self.run_button)

        products = QGroupBox("Measurement products")
        products_layout = QVBoxLayout(products)
        products_layout.addWidget(self.thumbnail_button)
        products_layout.addWidget(self.datacube_button)
        products_layout.addWidget(self.calibration_frame_button)
        products_layout.addWidget(self.calibration_file_button)
        products_layout.addWidget(self.status)

        layout = QVBoxLayout(self)
        layout.addWidget(steps)
        layout.addWidget(products)
        layout.addStretch(1)
        self._refresh_run()

    def set_frame_ready(self, ready: bool) -> None:
        self._frame_ready = ready
        self.thumbnail_button.setEnabled(ready)
        self.calibration_frame_button.setEnabled(ready)
        self._refresh_run()

    def set_status(self, text: str) -> None:
        self.status.setText(text)

    def selected_operations(self) -> list[str]:
        names = []
        if self.normalize_box.isChecked():
            names.append("normalize")
        if self.row_mean_box.isChecked():
            names.append("row_mean")
        return names

    def _refresh_run(self) -> None:
        self.run_button.setEnabled(self._frame_ready and bool(self.selected_operations()))

    def _emit_run(self) -> None:
        self.process_requested.emit(self.selected_operations(), self.product_name.text().strip())
