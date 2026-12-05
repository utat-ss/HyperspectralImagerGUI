"""
The application shell, and the owner of every camera connection.

Multiple devices may be connected at once; exactly one is *displayed*, and
only that one streams, so per-frame work stays at one camera's worth. The
live toggle therefore follows the display rather than each device.
"""

import numpy as np
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Deque, Dict, Optional

from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QTabWidget,
    QWidget,
)

from core.camera_interface import CameraInterface
from core.controller import ApplicationController, CameraName
from gui import camera_factory
from gui.camera_session import CameraSession
from gui.connect_tab import ConnectTab
from gui.connection_state import ConnectionState
from gui.controls_panel import ControlsPanel
from gui.image_view import LiveImageView
from gui.process_tab import ProcessTab
from gui.spectrum_extraction import extract_spectrum
from gui.spectrum_view import SpectrumView

DEFAULT_BACKEND = "mock"

# Project root is two levels up from src/gui/. Saved experiments live here
# so a launch from another working directory still writes into the repo.
_DEFAULT_STORAGE_ROOT = Path(__file__).resolve().parents[2] / "measurements"

# Measurement folders only have raw/basler and raw/thorlabs. Mock and webcam
# stay display-only so a test pattern is not stored as instrument data.
_SAVABLE_CAMERAS = {name.value for name in CameraName}

# Frames averaged for the achieved-fps readout. Long enough that one slow
# frame does not make the number jump, short enough that a real regression
# shows up while the user is still looking at it.
_FPS_WINDOW_FRAMES = 30

TAB_CONNECT = "Connect to Device"
TAB_LIVE = "Live Data Viewer"


@dataclass
class _Connection:
    """One open camera. The context manager owns its resource lifetime."""

    kind: str
    context: Any
    camera: CameraInterface
    session: CameraSession


class MainWindow(QMainWindow):
    def __init__(
        self,
        backend: Optional[str] = DEFAULT_BACKEND,
        storage_root: Optional[Path] = None,
    ):
        super().__init__()
        self.setWindowTitle("Hyperspectral Imager")

        self._controller = ApplicationController(storage_root or _DEFAULT_STORAGE_ROOT)
        self._connections: Dict[str, _Connection] = {}
        self._displayed: Optional[str] = None
        self._latest_frame: Optional[np.ndarray] = None

        self.image_view = LiveImageView()
        self.spectrum_view = SpectrumView()
        self.controls = ControlsPanel()
        self.process_tab = ProcessTab()
        self.connect_tab = ConnectTab()

        self.tabs = QTabWidget()
        self.tabs.addTab(self.connect_tab, TAB_CONNECT)
        self.tabs.addTab(self._build_live_tab(), TAB_LIVE)
        self.tabs.addTab(self.process_tab, "Process")
        self.setCentralWidget(self.tabs)

        self.connect_tab.connect_requested.connect(self.connect_device)
        self.connect_tab.disconnect_requested.connect(self.disconnect_device)
        self.connect_tab.display_requested.connect(self.display_device)

        self.controls.live_toggled.connect(self._on_live_toggled)
        self.controls.new_measurement_requested.connect(self._on_new_measurement)
        self.controls.load_measurement_requested.connect(self._on_load_measurement)
        self.controls.capture_requested.connect(self._on_capture)
        self.process_tab.process_requested.connect(self._on_process)
        self.process_tab.thumbnail_requested.connect(self._on_thumbnail)
        self.process_tab.datacube_requested.connect(self._on_datacube)
        self.process_tab.calibration_frame_requested.connect(self._on_calibration_frame)
        self.process_tab.calibration_file_requested.connect(self._on_calibration_file)
        self._refresh_measurement_list()

        # Achieved frame rate, measured at the display end rather than
        # requested from the camera: exposure caps the real rate regardless
        # of the request, and the work done per frame costs time the camera
        # knows nothing about.
        self._fps_label = QLabel("-- fps")
        self.statusBar().addPermanentWidget(self._fps_label)
        self._frame_times: Deque[float] = deque(maxlen=_FPS_WINDOW_FRAMES)

        self.statusBar().showMessage("No device connected")

        if backend:
            self.connect_device(backend)
            self.tabs.setCurrentIndex(1)  # land on the live view for a demo

    # -- layout --

    def _build_live_tab(self) -> QWidget:
        tab = QWidget()
        layout = QHBoxLayout(tab)
        layout.addWidget(self.image_view, 2)
        layout.addWidget(self.spectrum_view, 2)
        layout.addWidget(self.controls, 1)
        return tab

    # -- connection lifecycle --

    def connect_device(self, kind: str) -> bool:
        """Open a device. Several may be open at once; returns success."""
        if kind in self._connections:
            return True

        self.connect_tab.set_state(kind, ConnectionState.CONNECTING, "opening...")
        context = camera_factory.open_backend(kind)
        try:
            camera = context.__enter__()
        except Exception as error:  # a backend can fail in many ways
            self.connect_tab.set_state(kind, ConnectionState.ERROR, str(error))
            return False

        session = CameraSession(
            camera, parent=self, controller=self._controller, kind=kind
        )
        session.stream_stalled.connect(self._on_stream_stalled)
        self._connections[kind] = _Connection(kind, context, camera, session)
        # The factory already called connect(). attach() only hands the
        # open device to the controller; a second connect() would raise.
        self._controller.attach(kind, camera)

        self.connect_tab.set_state(
            kind, ConnectionState.READY, f"connected: {camera.name}"
        )
        if self._displayed is None:
            self.display_device(kind)
        return True

    def disconnect_device(self, kind: str) -> None:
        connection = self._connections.pop(kind, None)
        if connection is None:
            return

        if self._displayed == kind:
            self._detach_display()

        connection.session.stop()
        self._controller.attach(kind, None)
        connection.session.stream_stalled.disconnect(self._on_stream_stalled)
        connection.session.deleteLater()
        connection.context.__exit__(None, None, None)

        self.connect_tab.set_state(kind, ConnectionState.DISCONNECTED, "disconnected")

        # Fall back to another open device so the viewer is not left blank
        # while something is still connected.
        if self._displayed is None and self._connections:
            self.display_device(next(iter(self._connections)))
        elif not self._connections:
            self.statusBar().showMessage("No device connected")

    def display_device(self, kind: str) -> None:
        """Route a connected device's frames to the live viewer."""
        if kind not in self._connections or self._displayed == kind:
            return

        self._detach_display()
        connection = self._connections[kind]
        self._displayed = kind

        connection.session.frame_ready.connect(self._on_frame)

        bit_depth = self._controller.get_bit_depth(kind)
        self.image_view.set_bit_depth(bit_depth)
        self.spectrum_view.set_bit_depth(bit_depth)
        self.controls.configure_for_camera(self._controller, kind)

        self.connect_tab.set_displayed(kind)
        self.controls.set_capture_enabled(kind in _SAVABLE_CAMERAS)
        self.statusBar().showMessage(f"Displaying: {connection.camera.name}")

    def _detach_display(self) -> None:
        """Stop and unhook whatever is currently displayed."""
        if self._displayed is None:
            return
        connection = self._connections.get(self._displayed)
        if connection is not None:
            connection.session.stop()
            connection.session.frame_ready.disconnect(self._on_frame)

        self._displayed = None
        self._latest_frame = None
        self.process_tab.set_frame_ready(False)
        self.controls.reset()
        self.controls.set_capture_enabled(False)
        self._frame_times.clear()
        self._fps_label.setText("-- fps")

    def connected_kinds(self):
        return tuple(self._connections)

    def displayed_kind(self) -> Optional[str]:
        return self._displayed

    def displayed_camera(self) -> Optional[CameraInterface]:
        if self._displayed is None:
            return None
        return self._connections[self._displayed].camera

    # -- live view --

    def _on_live_toggled(self, checked: bool) -> None:
        if self._displayed is None:
            return
        connection = self._connections[self._displayed]
        if checked:
            connection.session.start()
            self.statusBar().showMessage(
                f"Displaying: {connection.camera.name} -- live"
            )
        else:
            connection.session.stop()
            self.statusBar().showMessage(f"Displaying: {connection.camera.name}")

    def _on_frame(self, frame) -> None:
        self._latest_frame = np.array(frame, copy=True)
        self.process_tab.set_frame_ready(True)
        self.image_view.show_frame(frame)
        self.spectrum_view.show_spectrum(extract_spectrum(frame))
        self._record_frame_time()

    def _record_frame_time(self) -> None:
        self._frame_times.append(time.perf_counter())
        if len(self._frame_times) < 2:
            return
        elapsed = self._frame_times[-1] - self._frame_times[0]
        if elapsed <= 0:
            return
        fps = (len(self._frame_times) - 1) / elapsed
        self._fps_label.setText(f"{fps:.1f} fps")

    def _on_new_measurement(self, name: str) -> None:
        try:
            measurement = self._controller.create_measurement(name=name)
        except Exception as error:  # disk and id errors are both user-visible
            self.statusBar().showMessage(f"Could not create measurement: {error}")
            self.connect_tab.append_log(f"Could not create measurement: {error}")
            return
        self._show_measurement()
        self._refresh_measurement_list()
        self.statusBar().showMessage(f"Measurement {measurement.id}")
        self.connect_tab.append_log(f"Measurement {measurement.id}")

    def _on_capture(self) -> None:
        """
        Grab one frame through the controller and write it into the active
        measurement.

        Live view and a still grab share one camera grab path. Basler
        rejects get_frame() while its live thread is running, and Thorlabs
        cannot be armed twice, so a running stream is paused for the snap
        and started again afterward.
        """
        kind = self._displayed
        if kind is None or kind not in _SAVABLE_CAMERAS:
            self.statusBar().showMessage(
                "Capture saves the displayed Basler or Thorlabs camera"
            )
            return

        connection = self._connections[kind]
        resume_live = connection.session.is_running()
        self.controls.set_capture_enabled(False)
        self.statusBar().showMessage("Capturing...")
        QApplication.processEvents()
        if resume_live:
            connection.session.stop()

        try:
            if self._controller.measurement is None:
                measurement = self._controller.create_measurement(
                    name=self.controls.measurement_name()
                )
                self._show_measurement()
            result = self._controller.capture_frame(kind)
        except Exception as error:
            self.statusBar().showMessage(f"Capture failed: {error}")
            self.connect_tab.append_log(f"Capture failed: {error}")
            return
        finally:
            if resume_live:
                connection.session.start()
            if self._displayed in _SAVABLE_CAMERAS:
                self.controls.set_capture_enabled(True)

        self._show_measurement(result.relative_path)
        self._refresh_measurement_list()
        self.statusBar().showMessage(f"Saved {result.relative_path}")
        self.connect_tab.append_log(
            f"Saved {result.relative_path} in {result.measurement_id}"
        )

    def _on_load_measurement(self, measurement_id: str) -> None:
        try:
            measurement = self._controller.load_measurement(measurement_id)
        except Exception as error:  # missing folder and bad metadata both land here
            self.statusBar().showMessage(f"Could not load measurement: {error}")
            self.connect_tab.append_log(f"Could not load measurement: {error}")
            return
        self._show_measurement()
        self._refresh_measurement_list()
        self.statusBar().showMessage(f"Loaded {measurement.id}")
        self.connect_tab.append_log(f"Loaded {measurement.id}")

    def _ensure_measurement(self):
        if self._controller.measurement is None:
            self._controller.create_measurement(name=self.controls.measurement_name())
            self._show_measurement()
            self._refresh_measurement_list()
        return self._controller.measurement

    def _on_process(self, operation_names, product_id: str) -> None:
        if self._latest_frame is None:
            self.statusBar().showMessage("Show a frame before running processing")
            return
        try:
            self._ensure_measurement()
            result = self._controller.run_processing(
                self._latest_frame, list(operation_names), product_id
            )
        except Exception as error:
            self.statusBar().showMessage(f"Processing failed: {error}")
            self.connect_tab.append_log(f"Processing failed: {error}")
            return
        if result.array.ndim == 1:
            self.spectrum_view.show_spectrum(result.array)
        else:
            self.image_view.show_frame(result.array)
        self.process_tab.set_status(f"{result.product_id} ({result.kind})")
        self._show_measurement(result.product_id)
        self.statusBar().showMessage(f"Saved product {result.product_id}")
        self.connect_tab.append_log(
            f"Saved product {result.product_id} in {result.measurement_id}"
        )

    def _on_thumbnail(self) -> None:
        if self._latest_frame is None:
            self.statusBar().showMessage("Show a frame before saving a thumbnail")
            return
        try:
            self._ensure_measurement()
            relative = self._controller.set_thumbnail(self._latest_frame)
        except Exception as error:
            self.statusBar().showMessage(f"Thumbnail failed: {error}")
            self.connect_tab.append_log(f"Thumbnail failed: {error}")
            return
        self.process_tab.set_status(relative)
        self.statusBar().showMessage(f"Saved {relative}")
        self.connect_tab.append_log(f"Saved {relative}")

    def _on_datacube(self) -> None:
        try:
            relative = self._controller.build_datacube()
        except Exception as error:
            self.statusBar().showMessage(f"Datacube failed: {error}")
            self.connect_tab.append_log(f"Datacube failed: {error}")
            return
        self.process_tab.set_status(relative)
        self._show_measurement(relative)
        self.statusBar().showMessage(f"Saved {relative}")
        self.connect_tab.append_log(f"Saved {relative}")

    def _on_calibration_frame(self) -> None:
        if self._latest_frame is None:
            self.statusBar().showMessage("Show a frame before saving calibration")
            return
        try:
            self._ensure_measurement()
            relative = self._controller.save_calibration_frame(self._latest_frame)
        except Exception as error:
            self.statusBar().showMessage(f"Calibration failed: {error}")
            self.connect_tab.append_log(f"Calibration failed: {error}")
            return
        self.process_tab.set_status(relative)
        self.statusBar().showMessage(f"Saved {relative}")
        self.connect_tab.append_log(f"Saved {relative}")

    def _on_calibration_file(self) -> None:
        path, _selected = QFileDialog.getOpenFileName(
            self, "Add calibration file", "", "Calibration files (*.png *.npy *.tif *.tiff *.json *.csv);;All files (*.*)"
        )
        if not path:
            return
        try:
            self._ensure_measurement()
            relative = self._controller.add_calibration_file(path)
        except Exception as error:
            self.statusBar().showMessage(f"Calibration failed: {error}")
            self.connect_tab.append_log(f"Calibration failed: {error}")
            return
        self.process_tab.set_status(relative)
        self.statusBar().showMessage(f"Saved {relative}")
        self.connect_tab.append_log(f"Saved {relative}")

    def _show_measurement(self, extra: str = "") -> None:
        measurement = self._controller.measurement
        if measurement is None:
            self.controls.set_measurement_status("No measurement")
            return
        lines = [measurement.id]
        if measurement.name:
            lines.append(measurement.name)
        lines.append(
            f"{len(measurement.raw.basler_frames)} Basler, "
            f"{len(measurement.raw.thorlabs_frames)} Thorlabs"
        )
        if extra:
            lines.append(extra)
        self.controls.set_measurement_status("\n".join(lines))

    def _refresh_measurement_list(self) -> None:
        active = self._controller.measurement
        self.controls.set_measurement_choices(
            self._controller.list_measurements(),
            select=None if active is None else active.id,
        )

    def _on_stream_stalled(self) -> None:
        message = "STREAM STALLED"
        self.statusBar().showMessage(message, 5000)
        self.connect_tab.append_log(message)

    # -- shutdown --

    def closeEvent(self, event) -> None:
        for kind in tuple(self._connections):
            self.disconnect_device(kind)
        super().closeEvent(event)
