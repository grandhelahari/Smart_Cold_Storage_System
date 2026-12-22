"""QR code images for batches. The QR encodes only an unguessable token URL; opening it still
requires login AND ownership of the batch (see routes/qr.py), so the token alone leaks nothing."""
from __future__ import annotations

import io


def make_qr_png(url: str) -> bytes:
    import qrcode      # imported lazily so the rest of the app can load without it
    img = qrcode.make(url)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()
