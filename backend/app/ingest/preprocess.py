"""SPEC §6 step 5: clean a scanned page image before OCR (deskew, denoise, contrast).

Worker only (OpenCV is in the ingest dependency group). The cleaned image is wrapped in a
one-page PDF at its real resolution: Docling sizes a raw image by its pixel count as if it
were points, which over-scales a 200 DPI scan about threefold and badly hurts recognition.
Through a PDF the page has its true size and Docling renders it at its own OCR scale.
"""

import io
from typing import Final

import cv2
import numpy as np
import numpy.typing as npt
from PIL import Image

MAX_SKEW_DEGREES: Final = 5.0
SKEW_STEP_DEGREES: Final = 0.25
_SKEW_PROBE_WIDTH: Final = 800  # skew is measured on a downscaled copy, for speed

Gray = npt.NDArray[np.uint8]


def _gray(array: object) -> Gray:
    # OpenCV's stubs type every result as a generic matrix; these are all 8-bit images.
    return np.asarray(array, dtype=np.uint8)


def decode_gray(png: bytes) -> Gray:
    image = cv2.imdecode(np.frombuffer(png, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
    if image is None:
        raise ValueError("page image could not be decoded")
    return _gray(image)


def _rotate(image: Gray, degrees: float) -> Gray:
    height, width = image.shape
    matrix = cv2.getRotationMatrix2D((width / 2, height / 2), degrees, 1.0)
    return _gray(
        cv2.warpAffine(
            image,
            matrix,
            (width, height),
            flags=cv2.INTER_CUBIC,
            borderMode=cv2.BORDER_CONSTANT,
            borderValue=255,
        )
    )


def skew_angle(image: Gray) -> float:
    """Rotation (degrees) that makes text lines horizontal, within ±MAX_SKEW_DEGREES.

    Projection profile: when lines are level, the row sums of ink are most uneven.
    Returns 0.0 for a blank page.
    """
    scale = min(1.0, _SKEW_PROBE_WIDTH / image.shape[1])
    small = cv2.resize(image, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    _, ink = cv2.threshold(small, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    if not ink.any():
        return 0.0
    best_angle, best_score = 0.0, -1.0
    steps = int(MAX_SKEW_DEGREES / SKEW_STEP_DEGREES)
    for step in range(-steps, steps + 1):
        angle = step * SKEW_STEP_DEGREES
        height, width = ink.shape
        matrix = cv2.getRotationMatrix2D((width / 2, height / 2), angle, 1.0)
        rotated = cv2.warpAffine(ink, matrix, (width, height), flags=cv2.INTER_NEAREST)
        score = float(np.var(rotated.sum(axis=1, dtype=np.float64)))
        if score > best_score:
            best_angle, best_score = angle, score
    return best_angle


def clean_scan(png: bytes) -> Gray:
    image = decode_gray(png)
    angle = skew_angle(image)
    if angle:
        image = _rotate(image, angle)
    image = _gray(
        cv2.fastNlMeansDenoising(image, None, h=10, templateWindowSize=7, searchWindowSize=21)
    )
    clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
    return _gray(clahe.apply(image))


def scan_to_pdf(png: bytes, dpi: int) -> bytes:
    """The cleaned page as a one-page PDF at `dpi` (the resolution it was rendered at)."""
    buffer = io.BytesIO()
    Image.fromarray(clean_scan(png)).save(buffer, format="PDF", resolution=float(dpi))
    return buffer.getvalue()
