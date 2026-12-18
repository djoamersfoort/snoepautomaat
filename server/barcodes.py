"""Read barcodes and QR codes from a photo (phone camera in the admin portal).

Browsers only allow live camera access over HTTPS; the admin portal is plain
HTTP. So the phone takes a normal photo and the server reads the code from it.

Uses pyzbar (Ubuntu: python3-pyzbar) and falls back to zxing-cpp (pip) for
development machines without libzbar.
"""
from __future__ import annotations

import io

from PIL import Image, ImageOps

try:
    from pyzbar import pyzbar
except Exception:   # ImportError, or libzbar missing
    pyzbar = None
try:
    import zxingcpp
except Exception:
    zxingcpp = None


def available() -> bool:
    return pyzbar is not None or zxingcpp is not None


def _read(img: Image.Image) -> list[str]:
    found: list[str] = []
    if pyzbar is not None:
        found += [r.data.decode("utf-8", "replace") for r in pyzbar.decode(img)]
    if not found and zxingcpp is not None:
        found += [r.text for r in zxingcpp.read_barcodes(img)]
    return found


def decode(data: bytes) -> list[str]:
    """All codes found in the photo, most likely first. Empty list if none."""
    if not available():
        raise RuntimeError("No barcode reader installed (apt install python3-pyzbar)")
    try:
        img = Image.open(io.BytesIO(data))
        img = ImageOps.exif_transpose(img).convert("L")
    except Exception:
        raise ValueError("Could not read this picture") from None
    # Phone photos are big; codes read best at a moderate size. Try a few sizes
    # and a quarter turn (a barcode photographed sideways).
    for size in (1600, 1000, 2400):
        trial = img.copy()
        trial.thumbnail((size, size))
        for angle in (0, 90):
            codes = _read(trial.rotate(angle, expand=True) if angle else trial)
            if codes:
                return list(dict.fromkeys(c.strip() for c in codes if c.strip()))
    return []
