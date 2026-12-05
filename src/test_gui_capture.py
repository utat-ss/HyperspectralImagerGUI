r"""
Connect tab + capture path, with no camera hardware.

A stand-in Basler satisfies CameraInterface. The window must register it
with ApplicationController (not connect it a second time) and write the
grabbed frame under measurements/raw/basler/.

    .\.venv\Scripts\python.exe src\test_gui_capture.py
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Optional

# Set before PySide6 is imported (MainWindow imports it).
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))

from PySide6.QtWidgets import QApplication

from core.camera_interface import CameraInterface
from gui import camera_factory
from gui.main_window import MainWindow
from gui.spectrum_extraction import extract_spectrum


_failures = []


def check(label, actual, expected):
    passed = actual == expected
    print(f"[{'ok  ' if passed else 'FAIL'}] {label}: {actual!r}")
    if not passed:
        _failures.append(label)


def check_true(label, condition):
    print(f"[{'ok  ' if condition else 'FAIL'}] {label}: {condition!r}")
    if not condition:
        _failures.append(label)


class GuiCamera(CameraInterface):
    """Enough of a Basler for the window to connect, display, and capture."""

    name = "Basler GUI fake"

    def __init__(self, frame: np.ndarray):
        self._frame = frame
        self._connected = False
        self._live = False
        self._exposure_us = 10000.0
        self.events = []

    def connect(self) -> bool:
        if self._connected:
            raise RuntimeError("Camera is already connected")
        self._connected = True
        self.events.append("connect")
        return True

    def disconnect(self) -> None:
        self._connected = False
        self._live = False
        self.events.append("disconnect")

    def is_connected(self) -> bool:
        return self._connected

    def set_exposure_us(self, exposure_us: float) -> float:
        self._exposure_us = float(exposure_us)
        return self._exposure_us

    def get_exposure_us(self) -> float:
        return self._exposure_us

    def get_exposure_range_us(self):
        return (10.0, 1_000_000.0)

    def get_bit_depth(self) -> int:
        return 8

    def get_frame(self) -> Optional[np.ndarray]:
        # Same rule as BaslerCamera: a snap during live view is an error,
        # so the window has to pause the stream first.
        if self._live:
            raise RuntimeError("Cannot snap a frame while live view is running")
        self.events.append("frame")
        return self._frame.copy()

    def start_live(self, on_frame: Callable[[np.ndarray], None]) -> None:
        self._live = True
        self.events.append("start")

    def stop_live(self) -> None:
        self._live = False
        self.events.append("stop")


def main() -> None:
    frame = np.zeros((6, 8, 3), dtype=np.uint8)
    frame[:, :, 1] = 180
    camera = GuiCamera(frame)
    real_open = camera_factory.open_backend

    @contextmanager
    def open_backend(kind):
        if kind != "basler":
            with real_open(kind) as opened:
                yield opened
            return
        camera.connect()
        try:
            yield camera
        finally:
            camera.disconnect()

    camera_factory.open_backend = open_backend

    app = QApplication([])
    tmp = Path(tempfile.mkdtemp(prefix="gui_capture_"))
    try:
        print("--- mock cannot be saved ---")
        mock_root = tmp / "mock"
        mock_window = MainWindow(backend="mock", storage_root=mock_root)
        check("mock capture disabled", mock_window.controls.capture_button.isEnabled(), False)
        check("mock has no measurement", mock_window._controller.measurement, None)
        mock_window.close()

        print("--- basler connect, display, capture ---")
        window = MainWindow(backend="basler", storage_root=tmp / "basler")
        check("displaying basler", window.displayed_kind(), "basler")
        check("capture enabled", window.controls.capture_button.isEnabled(), True)
        check(
            "factory connect, not a second one",
            camera.events.count("connect"),
            1,
        )
        check(
            "controller holds the open camera",
            window._controller.is_connected("basler"),
            True,
        )

        spectrum = extract_spectrum(frame)
        check("colour trace is 1D", spectrum.ndim, 1)
        check("colour trace follows columns", spectrum.shape, (frame.shape[1],))
        window.image_view.show_frame(frame)
        window.spectrum_view.show_spectrum(spectrum)

        window.controls.measurement_name_edit.setText("bench capture")
        window.controls.live_button.setChecked(True)
        window.controls.capture_button.click()

        measurement = window._controller.measurement
        check("measurement name", measurement.name, "bench capture")
        check(
            "first frame path",
            measurement.raw.basler_frames,
            ["raw/basler/frame_000.png"],
        )
        saved = window._controller.measurement_dir() / "raw" / "basler" / "frame_000.png"
        check_true("frame file exists", saved.is_file())
        check(
            "live paused before the snap, then resumed",
            camera.events,
            ["connect", "start", "stop", "frame", "start"],
        )
        check("status names the file", "frame_000.png" in window.controls.measurement_status.text(), True)

        window.controls.capture_button.click()
        check(
            "second frame appended",
            measurement.raw.basler_frames,
            ["raw/basler/frame_000.png", "raw/basler/frame_001.png"],
        )

        saved_id = measurement.id
        window.controls.measurement_name_edit.setText("next")
        window.controls.new_measurement_button.click()
        check("new measurement is active", window._controller.measurement.name, "next")
        check("new measurement has no frames yet", window._controller.measurement.raw.basler_frames, [])
        check_true(
            "picker lists the saved measurement",
            window.controls.measurement_picker.findText(saved_id) >= 0,
        )

        window.controls.measurement_picker.setCurrentText(saved_id)
        window.controls.load_measurement_button.click()
        loaded = window._controller.measurement
        check("loaded id", loaded.id, saved_id)
        check("loaded name", loaded.name, "bench capture")
        check(
            "loaded frames",
            loaded.raw.basler_frames,
            ["raw/basler/frame_000.png", "raw/basler/frame_001.png"],
        )

        from PySide6.QtTest import QTest

        window.controls.exposure_slider.setValue(20000)
        QTest.qWait(200)
        check("exposure goes through the controller", camera._exposure_us, 20000.0)

        window._on_frame(frame)
        window.process_tab.product_name.setText("trace")
        window.process_tab.normalize_box.setChecked(True)
        window.process_tab.row_mean_box.setChecked(True)
        window.process_tab.run_button.click()
        check("processed product id", window._controller.measurement.processed[-1].product_id, "trace")
        check("processed product kind", window._controller.measurement.processed[-1].kind, "spectrum")

        window.process_tab.datacube_button.click()
        check("datacube recorded", window._controller.measurement.raw.datacube, "raw/datacube.npy")
        window.process_tab.calibration_frame_button.click()
        check(
            "calibration frame recorded",
            window._controller.measurement.raw.calibration_files,
            ["raw/calibration/calibration_000.png"],
        )

        window.close()
        check("close dropped the camera", window._controller.is_connected("basler"), False)

        print()
        if _failures:
            sys.exit(f"ERR: {len(_failures)} check(s) failed: {', '.join(_failures)}")
        print("GUI capture testing successful!")
    finally:
        camera_factory.open_backend = real_open
        shutil.rmtree(tmp, ignore_errors=True)
        app.quit()


if __name__ == "__main__":
    main()
