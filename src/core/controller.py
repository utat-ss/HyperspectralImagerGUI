"""
Application controller: GUI-facing intents over cameras and measurement storage.

The GUI names what the user wants. This class decides which backend objects
to call. The GUI should not import CameraInterface or MeasurementStorage; it
only knows CameraName and these methods.

Rule: if a GUI action needs backend work, it belongs here. Simple methods
are one-liners (connect -> camera.connect()). Coordinated methods talk to
more than one object (capture_frame -> camera + measurement + disk).

Method groups (foundation):

- Session: create_measurement, load_measurement, list_measurements, measurement
- Cameras (thin): attach, connect, disconnect, exposure, gain, frame rate, live
- Coordinated: capture_frame, run_processing, set_thumbnail, build_datacube

This is a small working foundation, not the full app. Add a method on this
same class when a GUI action exists and a backend already exists (for
example thumbnail, calibration file, datacube, processed product). Scan /
stage / processing wait until those backends exist. Widget layout and Qt
signals stay in the GUI.

Camera objects are created by the app entry point and passed in. This class
does not construct BaslerCamera or ThorlabsCamera.

Typical GUI flow (no widgets here)::

    controller = ApplicationController(storage_root="measurements")
    controller.attach(CameraName.BASLER, basler_camera)  # already opened
    controller.create_measurement(name="bench capture")
    result = controller.capture_frame(CameraName.BASLER)
    controller.attach(CameraName.BASLER, None)

``attach`` is for a GUI that opened the device itself. ``connect`` is for
callers that hand over a camera that is not open yet. Basler and Thorlabs
both reject a second ``connect()``, so the window uses ``attach``.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Callable, Optional, Union

import numpy as np

from core.camera_interface import CameraInterface
from core.measurement import CameraCaptureConfig, Measurement, ProcessingStep
from core.measurement_storage import MeasurementStorage, PathLike
from core.processing_operation import ProcessingData
from core.processing_pipeline import ProcessingPipeline
from core.processing_steps import build_operation


class CameraName(str, Enum):
    """Camera labels used by the controller and by measurement folders on disk."""

    BASLER = "basler"
    THORLABS = "thorlabs"

    def __str__(self) -> str:
        return self.value


class ControllerError(RuntimeError):
    """Controller refused the action (missing measurement, camera not connected, ...).

    Not a wrapper for camera-SDK or storage errors; those still propagate as-is.
    """


@dataclass
class CaptureResult:
    """Return value of capture_frame() so the GUI can display and log the grab."""

    camera: CameraName
    frame: np.ndarray
    relative_path: str
    measurement_id: str


@dataclass
class ProcessingResult:
    """Return value of run_processing() so the GUI can show what was saved."""

    product_id: str
    kind: str
    array: np.ndarray
    measurement_id: str


class ApplicationController:
    """
    Intermediary between a future GUI and backend objects.

    Cameras are optional so a machine with only one rig (or tests with fakes)
    still works. Pass CameraInterface instances from the app entry point;
    this class does not construct them.
    """

    def __init__(
        self,
        storage_root: PathLike,
        *,
        basler: Optional[CameraInterface] = None,
        thorlabs: Optional[CameraInterface] = None,
    ):
        self._storage = MeasurementStorage(storage_root)
        self._cameras: dict[CameraName, Optional[CameraInterface]] = {
            CameraName.BASLER: basler,
            CameraName.THORLABS: thorlabs,
        }
        # Mock and webcam are not measurement cameras. Settings and live view
        # still go through this class; capture_frame keeps rejecting them.
        self._extras: dict[str, Optional[CameraInterface]] = {}
        self._measurement: Optional[Measurement] = None

    # ------------------------------------------------------------------
    # Measurement session
    # ------------------------------------------------------------------

    @property
    def measurement(self) -> Optional[Measurement]:
        """Active measurement, or None if create_measurement / load_measurement has not run."""
        return self._measurement

    def create_measurement(
        self,
        measurement_id: Optional[str] = None,
        name: str = "",
        comments: str = "",
    ) -> Measurement:
        """Create a new on-disk measurement folder and make it the active session."""
        self._measurement = self._storage.create(
            measurement_id=measurement_id,
            name=name,
            comments=comments,
        )
        return self._measurement

    def load_measurement(self, measurement_id: str) -> Measurement:
        """Load an existing measurement folder and make it the active session."""
        self._measurement = self._storage.load(measurement_id)
        return self._measurement

    def list_measurements(self) -> list[str]:
        """Ids on disk under the storage root, newest first."""
        return self._storage.list_ids()

    # ------------------------------------------------------------------
    # Camera connection
    # ------------------------------------------------------------------

    def attach(
        self,
        camera: Union[CameraName, str],
        cam: Optional[CameraInterface],
    ) -> None:
        """
        Register a camera the caller already constructed, or clear it.

        Does not call connect() or disconnect(). The GUI opens devices
        through its own factory and then registers them here so
        capture_frame, settings, and live view can use them. Pass None
        to drop the slot when the window closes the device.
        Names other than basler and thorlabs are remembered for settings
        and live view only.
        """
        try:
            self._cameras[self._camera_name(camera)] = cam
        except ControllerError:
            self._extras[str(camera).strip().lower()] = cam

    def connect(self, camera: Union[CameraName, str]) -> bool:
        """Open the named camera. Returns True on success."""
        return self._require_camera(camera).connect()

    def disconnect(self, camera: Union[CameraName, str]) -> None:
        """Close the named camera (no-op if that camera was never wired in)."""
        cam = self._cameras[self._camera_name(camera)]
        if cam is not None:
            cam.disconnect()

    def disconnect_all(self) -> None:
        """Close every camera that is currently attached."""
        for name in CameraName:
            self.disconnect(name)

    def is_connected(self, camera: Union[CameraName, str]) -> bool:
        cam = self._cameras[self._camera_name(camera)]
        return cam is not None and cam.is_connected()

    # ------------------------------------------------------------------
    # Camera settings (thin wrappers)
    # ------------------------------------------------------------------

    def set_exposure_us(self, camera: Union[CameraName, str], exposure_us: float) -> float:
        """Returns the exposure the camera holds after the write."""
        return self._resolve_camera(camera).set_exposure_us(exposure_us)

    def get_exposure_us(self, camera: Union[CameraName, str]) -> float:
        return self._resolve_camera(camera).get_exposure_us()

    def get_exposure_range_us(self, camera: Union[CameraName, str]):
        return self._resolve_camera(camera).get_exposure_range_us()

    def set_gain(self, camera: Union[CameraName, str], gain: float) -> Optional[float]:
        return self._resolve_camera(camera).set_gain(gain)

    def get_gain(self, camera: Union[CameraName, str]) -> Optional[float]:
        return self._resolve_camera(camera).get_gain()

    def get_gain_range(self, camera: Union[CameraName, str]):
        return self._resolve_camera(camera).get_gain_range()

    def set_frame_rate_hz(
        self, camera: Union[CameraName, str], frame_rate_hz: float
    ) -> Optional[float]:
        return self._resolve_camera(camera).set_frame_rate_hz(frame_rate_hz)

    def get_frame_rate_hz(self, camera: Union[CameraName, str]) -> Optional[float]:
        return self._resolve_camera(camera).get_frame_rate_hz()

    def get_frame_rate_range_hz(self, camera: Union[CameraName, str]):
        return self._resolve_camera(camera).get_frame_rate_range_hz()

    def get_bit_depth(self, camera: Union[CameraName, str]) -> int:
        return self._resolve_camera(camera).get_bit_depth()

    # ------------------------------------------------------------------
    # Acquisition
    # ------------------------------------------------------------------

    def capture_frame(self, camera: Union[CameraName, str]) -> CaptureResult:
        """
        Grab one frame from the named camera, record it on the active
        measurement, and write it under raw/<camera>/.
        """
        key = self._camera_name(camera)
        cam = self._require_camera(key)
        measurement = self._require_measurement()

        if not cam.is_connected():
            raise ControllerError(f"{key} camera is not connected")

        frame = cam.get_frame()
        if frame is None:
            raise ControllerError(f"{key} camera returned no frame")

        relative = self._storage.add_raw_frame(
            measurement, key.value, frame, save_metadata=False
        )
        self._record_capture_config(measurement, key, cam)
        self._storage.save(measurement)
        return CaptureResult(
            camera=key,
            frame=frame,
            relative_path=relative,
            measurement_id=measurement.id,
        )

    def start_live(
        self,
        camera: Union[CameraName, str],
        on_frame: Callable[[np.ndarray], None],
    ) -> None:
        """Start continuous acquisition; on_frame is called from a camera thread."""
        self._resolve_camera(camera).start_live(on_frame)

    def stop_live(self, camera: Union[CameraName, str]) -> None:
        self._resolve_camera(camera).stop_live()

    def measurement_dir(self) -> Path:
        """Absolute folder of the active measurement."""
        measurement = self._require_measurement()
        return self._storage.measurement_dir(measurement.id)

    # ------------------------------------------------------------------
    # Products
    # ------------------------------------------------------------------

    def run_processing(
        self,
        frame: np.ndarray,
        operation_names: list[str],
        product_id: str = "",
    ) -> ProcessingResult:
        """
        Run the named operations on a frame and store the result under
        processed/<product_id>/ on the active measurement.
        """
        measurement = self._require_measurement()
        names = [str(name) for name in operation_names]
        if not names:
            raise ControllerError("Choose at least one processing operation")
        try:
            operations = [build_operation(name) for name in names]
        except KeyError as error:
            raise ControllerError(str(error)) from error

        result = ProcessingPipeline(operations).process(
            ProcessingData(np.array(frame, copy=True))
        )
        steps = [
            ProcessingStep(operation=type(operation).__name__, parameters=dict(operation.parameters))
            for operation in operations
        ]
        kind = "spectrum" if result.array.ndim == 1 else "image"
        preview = result.array if result.array.ndim >= 2 else None
        chosen_id = product_id.strip() or f"product_{len(measurement.processed) + 1:03d}"
        product = self._storage.add_processed_product(
            measurement,
            chosen_id,
            kind,
            result.array,
            steps=steps,
            preview=preview,
        )
        return ProcessingResult(
            product_id=product.product_id,
            kind=product.kind,
            array=result.array,
            measurement_id=measurement.id,
        )

    def save_calibration_frame(self, frame: np.ndarray) -> str:
        """Store the displayed frame as the next calibration file."""
        measurement = self._require_measurement()
        stem = f"calibration_{len(measurement.raw.calibration_files):03d}"
        return self._storage.add_calibration_array(
            measurement, np.array(frame, copy=True), stem=stem
        )

    def add_calibration_file(self, source: PathLike) -> str:
        """Copy an existing calibration file into the active measurement."""
        measurement = self._require_measurement()
        return self._storage.add_calibration_file(measurement, source)

    def set_thumbnail(self, frame: np.ndarray) -> str:
        """Write thumbnail.png for the active measurement from a frame."""
        measurement = self._require_measurement()
        return self._storage.set_thumbnail(measurement, np.array(frame, copy=True))

    def build_datacube(self) -> str:
        """
        Stack the active measurement's saved frames into raw/datacube.npy.

        Thorlabs frames are the linescan record, so they win when both
        cameras have frames. Every frame in the chosen set must share a shape.
        """
        measurement = self._require_measurement()
        relative_paths = list(measurement.raw.thorlabs_frames) or list(
            measurement.raw.basler_frames
        )
        if not relative_paths:
            raise ControllerError("No saved frames to stack into a datacube")
        arrays = [self._load_saved_frame(measurement, relative) for relative in relative_paths]
        shape = arrays[0].shape
        if any(array.shape != shape for array in arrays):
            raise ControllerError("Saved frames do not share a shape, so they cannot be stacked")
        return self._storage.set_datacube(measurement, np.stack(arrays, axis=0))

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _camera_name(self, camera: Union[CameraName, str]) -> CameraName:
        if isinstance(camera, CameraName):
            return camera
        try:
            return CameraName(str(camera).strip().lower())
        except ValueError:
            names = ", ".join(member.value for member in CameraName)
            raise ControllerError(
                f"camera must be one of: {names}; got {camera!r}"
            ) from None

    def _require_camera(self, camera: Union[CameraName, str]) -> CameraInterface:
        key = self._camera_name(camera)
        cam = self._cameras[key]
        if cam is None:
            raise ControllerError(
                f"No {key} camera attached. Pass a CameraInterface to "
                f"ApplicationController({key.value}=...)."
            )
        return cam

    def _resolve_camera(self, camera: Union[CameraName, str]) -> CameraInterface:
        """Basler/Thorlabs from the instrument slots, anything else from extras."""
        text = camera.value if isinstance(camera, CameraName) else str(camera).strip().lower()
        try:
            key = CameraName(text)
        except ValueError:
            cam = self._extras.get(text)
        else:
            cam = self._cameras[key]
        if cam is None:
            raise ControllerError(
                f"No {text} camera attached. Pass a CameraInterface to "
                f"ApplicationController or attach() it."
            )
        return cam

    def _load_saved_frame(self, measurement: Measurement, relative: str) -> np.ndarray:
        path = self._storage.resolve(measurement, relative)
        if path.suffix.lower() == ".npy":
            return np.load(path)
        from PIL import Image

        return np.asarray(Image.open(path))

    def _require_measurement(self) -> Measurement:
        if self._measurement is None:
            raise ControllerError(
                "No active measurement. Call create_measurement() or load_measurement() first."
            )
        return self._measurement

    def _record_capture_config(
        self,
        measurement: Measurement,
        camera: CameraName,
        cam: CameraInterface,
    ) -> None:
        config = CameraCaptureConfig(
            name=getattr(cam, "name", camera.value),
            exposure_us=float(cam.get_exposure_us()),
        )
        if camera is CameraName.BASLER:
            measurement.acquisition.basler = config
        else:
            measurement.acquisition.thorlabs = config
