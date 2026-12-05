"""
Exposure, gain, frame rate, the live toggle, and measurement capture
for the displayed camera.

A section hides itself when its `get_*_range()` returns `None`, which is
how optional capability is handled instead of an isinstance check.
"""

from typing import Optional

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSlider,
    QVBoxLayout,
    QWidget,
)

_DEBOUNCE_MS = 100
# Gain and frame rate ranges are typically much narrower than exposure
# ranges; QSlider is integer-only, so scale them up for finer steps.
_GAIN_SLIDER_SCALE = 100
_FRAME_RATE_SLIDER_SCALE = 10


class ControlsPanel(QWidget):
    live_toggled = Signal(bool)  # True: start live. False: stop live.
    # The window owns the controller; these only report what the user asked for.
    new_measurement_requested = Signal(str)
    load_measurement_requested = Signal(str)
    capture_requested = Signal()

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._controller = None
        self._kind: Optional[str] = None

        self.live_button = QPushButton("Start Live")
        self.live_button.setCheckable(True)
        self.live_button.setEnabled(False)
        self.live_button.toggled.connect(self._on_live_toggled)

        self.exposure_group = QGroupBox("Exposure (µs)")
        self.exposure_slider = QSlider(Qt.Orientation.Horizontal)
        self.exposure_value_label = QLabel("--")
        self.exposure_slider.valueChanged.connect(self._on_exposure_slider_changed)
        self._exposure_debounce = self._debounce(self._apply_exposure)

        self.gain_group = QGroupBox("Gain")
        self.gain_slider = QSlider(Qt.Orientation.Horizontal)
        self.gain_value_label = QLabel("--")
        self.gain_slider.valueChanged.connect(self._on_gain_slider_changed)
        self._gain_debounce = self._debounce(self._apply_gain)

        self.frame_rate_group = QGroupBox("Frame rate (fps)")
        self.frame_rate_slider = QSlider(Qt.Orientation.Horizontal)
        self.frame_rate_value_label = QLabel("--")
        self.frame_rate_slider.valueChanged.connect(self._on_frame_rate_slider_changed)
        self._frame_rate_debounce = self._debounce(self._apply_frame_rate)

        self.measurement_group = QGroupBox("Measurement")
        self.measurement_name_edit = QLineEdit()
        self.measurement_name_edit.setPlaceholderText("Measurement name")
        self.new_measurement_button = QPushButton("New measurement")
        self.new_measurement_button.clicked.connect(self._emit_new_measurement)
        self.capture_button = QPushButton("Capture frame")
        self.capture_button.setEnabled(False)
        self.capture_button.setToolTip(
            "Save one frame from the displayed Basler or Thorlabs camera"
        )
        self.capture_button.clicked.connect(self.capture_requested.emit)
        self.measurement_picker = QComboBox()
        self.measurement_picker.setPlaceholderText("Saved measurements")
        self.load_measurement_button = QPushButton("Load measurement")
        self.load_measurement_button.setEnabled(False)
        self.load_measurement_button.clicked.connect(self._emit_load_measurement)
        self.measurement_status = QLabel("No measurement")
        self.measurement_status.setWordWrap(True)

        self._build_layout()
        self.reset()

    def _debounce(self, slot) -> QTimer:
        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.setInterval(_DEBOUNCE_MS)
        timer.timeout.connect(slot)
        return timer

    def _build_layout(self) -> None:
        for group, slider, value_label in (
            (self.exposure_group, self.exposure_slider, self.exposure_value_label),
            (self.gain_group, self.gain_slider, self.gain_value_label),
            (
                self.frame_rate_group,
                self.frame_rate_slider,
                self.frame_rate_value_label,
            ),
        ):
            row = QHBoxLayout(group)
            row.addWidget(slider)
            row.addWidget(value_label)

        measurement_layout = QVBoxLayout(self.measurement_group)
        measurement_layout.addWidget(self.measurement_name_edit)
        measurement_layout.addWidget(self.new_measurement_button)
        measurement_layout.addWidget(self.measurement_picker)
        measurement_layout.addWidget(self.load_measurement_button)
        measurement_layout.addWidget(self.capture_button)
        measurement_layout.addWidget(self.measurement_status)

        layout = QVBoxLayout(self)
        layout.addWidget(self.live_button)
        layout.addWidget(self.exposure_group)
        layout.addWidget(self.gain_group)
        layout.addWidget(self.frame_rate_group)
        layout.addWidget(self.measurement_group)
        layout.addStretch(1)

    def _emit_new_measurement(self) -> None:
        self.new_measurement_requested.emit(self.measurement_name())

    def _emit_load_measurement(self) -> None:
        measurement_id = self.measurement_picker.currentText().strip()
        if measurement_id:
            self.load_measurement_requested.emit(measurement_id)

    def set_measurement_choices(self, measurement_ids, select: Optional[str] = None) -> None:
        """Replace the saved-measurement list. `select` becomes the current row."""
        current = select or self.measurement_picker.currentText()
        self.measurement_picker.blockSignals(True)
        self.measurement_picker.clear()
        self.measurement_picker.addItems(measurement_ids)
        if current in measurement_ids:
            self.measurement_picker.setCurrentText(current)
        self.measurement_picker.blockSignals(False)
        self.load_measurement_button.setEnabled(bool(measurement_ids))

    def measurement_name(self) -> str:
        return self.measurement_name_edit.text().strip()

    def set_capture_enabled(self, enabled: bool) -> None:
        """Capture writes Basler and Thorlabs frames only."""
        self.capture_button.setEnabled(enabled)

    def set_measurement_status(self, text: str) -> None:
        self.measurement_status.setText(text)

    # -- lifecycle, driven by MainWindow --

    def configure_for_camera(self, controller, kind: str) -> None:
        """
        Point the panel at the displayed camera, or at nothing.

        Sliders call the controller rather than the camera object. The
        controller is what records settings and talks to whichever device
        is attached under `kind`.
        """
        if controller is None or not kind:
            self.reset()
            return

        self._controller = controller
        self._kind = kind

        lo, hi = controller.get_exposure_range_us(kind)
        self.exposure_slider.setEnabled(True)
        self.exposure_slider.blockSignals(True)
        self.exposure_slider.setRange(int(lo), int(hi))
        self.exposure_slider.setValue(int(controller.get_exposure_us(kind)))
        self.exposure_slider.blockSignals(False)
        self._update_exposure_label(controller.get_exposure_us(kind))

        self._configure_optional(
            self.gain_group,
            self.gain_slider,
            controller.get_gain_range(kind),
            controller.get_gain(kind),
            _GAIN_SLIDER_SCALE,
            self._update_gain_label,
        )
        self._configure_optional(
            self.frame_rate_group,
            self.frame_rate_slider,
            controller.get_frame_rate_range_hz(kind),
            controller.get_frame_rate_hz(kind),
            _FRAME_RATE_SLIDER_SCALE,
            self._update_frame_rate_label,
        )

        self.live_button.setEnabled(True)

    @staticmethod
    def _configure_optional(group, slider, value_range, current, scale, update_label):
        group.setVisible(value_range is not None)
        if value_range is None or current is None:
            return
        low, high = value_range
        slider.blockSignals(True)
        slider.setRange(int(low * scale), int(high * scale))
        slider.setValue(int(current * scale))
        slider.blockSignals(False)
        update_label(current)

    def reset(self) -> None:
        """Clear back to the no-camera state."""
        self._controller = None
        self._kind = None

        self.live_button.blockSignals(True)
        self.live_button.setChecked(False)
        self.live_button.blockSignals(False)
        self.live_button.setEnabled(False)
        self.live_button.setText("Start Live")

        self.exposure_slider.setEnabled(False)
        self.exposure_slider.setRange(0, 1)
        self.exposure_value_label.setText("--")

        self.gain_group.setVisible(False)
        self.gain_value_label.setText("--")
        self.frame_rate_group.setVisible(False)
        self.frame_rate_value_label.setText("--")

    # -- live toggle --

    def _on_live_toggled(self, checked: bool) -> None:
        self.live_button.setText("Stop Live" if checked else "Start Live")
        self.live_toggled.emit(checked)

    # -- exposure --

    def _on_exposure_slider_changed(self, raw_value: int) -> None:
        self._update_exposure_label(float(raw_value))
        self._exposure_debounce.start()

    def _apply_exposure(self) -> None:
        if self._controller is None or self._kind is None:
            return
        applied = self._controller.set_exposure_us(
            self._kind, float(self.exposure_slider.value())
        )
        if applied is None:
            return
        self.exposure_slider.blockSignals(True)
        self.exposure_slider.setValue(int(applied))
        self.exposure_slider.blockSignals(False)
        self._update_exposure_label(applied)

    def _update_exposure_label(self, value: float) -> None:
        self.exposure_value_label.setText(f"{value:,.0f}")

    # -- gain --

    def _on_gain_slider_changed(self, raw_value: int) -> None:
        self._update_gain_label(raw_value / _GAIN_SLIDER_SCALE)
        self._gain_debounce.start()

    def _apply_gain(self) -> None:
        if self._controller is None or self._kind is None:
            return
        applied = self._controller.set_gain(
            self._kind, self.gain_slider.value() / _GAIN_SLIDER_SCALE
        )
        if applied is None:
            return
        self.gain_slider.blockSignals(True)
        self.gain_slider.setValue(int(applied * _GAIN_SLIDER_SCALE))
        self.gain_slider.blockSignals(False)
        self._update_gain_label(applied)

    def _update_gain_label(self, value: float) -> None:
        self.gain_value_label.setText(f"{value:.2f}")

    # -- frame rate --

    def _on_frame_rate_slider_changed(self, raw_value: int) -> None:
        self._update_frame_rate_label(raw_value / _FRAME_RATE_SLIDER_SCALE)
        self._frame_rate_debounce.start()

    def _apply_frame_rate(self) -> None:
        if self._controller is None or self._kind is None:
            return
        applied = self._controller.set_frame_rate_hz(
            self._kind, self.frame_rate_slider.value() / _FRAME_RATE_SLIDER_SCALE
        )
        if applied is None:
            return
        self.frame_rate_slider.blockSignals(True)
        self.frame_rate_slider.setValue(int(applied * _FRAME_RATE_SLIDER_SCALE))
        self.frame_rate_slider.blockSignals(False)
        self._update_frame_rate_label(applied)

    def _update_frame_rate_label(self, value: float) -> None:
        self.frame_rate_value_label.setText(f"{value:.1f}")
