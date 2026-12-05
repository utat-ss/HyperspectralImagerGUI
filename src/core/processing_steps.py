"""Concrete processing operations the GUI can ask the controller to run."""

from __future__ import annotations

import numpy as np

from core.processing_operation import ProcessingData, ProcessingOperation


class NormalizeOperation(ProcessingOperation):
    """Divide by the brightest finite value so the peak is 1."""

    parameters: dict = {}

    def process(self, data: ProcessingData) -> ProcessingData:
        array = np.asarray(data.array, dtype=np.float64)
        finite = array[np.isfinite(array)]
        peak = float(finite.max()) if finite.size else 0.0
        if peak == 0.0:
            scaled = np.zeros_like(array)
        else:
            scaled = array / peak
        scaled = np.nan_to_num(scaled, nan=0.0, posinf=0.0, neginf=0.0)
        return ProcessingData(scaled)


class RowMeanOperation(ProcessingOperation):
    """Collapse a frame to a 1D trace: mean down the rows.

    Colour frames are averaged across channels first, so the result stays
    one number per column.
    """

    parameters: dict = {}

    def process(self, data: ProcessingData) -> ProcessingData:
        array = np.asarray(data.array, dtype=np.float64)
        if array.ndim == 3:
            array = array.mean(axis=2)
        if array.ndim <= 1:
            reduced = array
        else:
            reduced = array.mean(axis=0)
        return ProcessingData(reduced)


OPERATIONS = {
    "normalize": NormalizeOperation,
    "row_mean": RowMeanOperation,
}


def build_operation(name: str) -> ProcessingOperation:
    try:
        return OPERATIONS[name]()
    except KeyError:
        known = ", ".join(OPERATIONS)
        raise KeyError(f"unknown processing operation {name!r} (known: {known})") from None
