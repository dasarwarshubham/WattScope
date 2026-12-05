"""
generate_icon.py
Generates a multi-resolution Windows .ico file (16, 32, 48, 64, 256 px)
for PC Power Tracker using PySide6 without requiring external image libraries.
"""

from __future__ import annotations

import struct
from pathlib import Path

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QGuiApplication, QIcon, QImage, QPainter, QPen, QPolygonF


def _render_icon_frame(size: int) -> QImage:
    img = QImage(size, size, QImage.Format.Format_ARGB32)
    img.fill(Qt.GlobalColor.transparent)

    painter = QPainter(img)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

    margin = max(1.0, size * 0.06)
    radius = size * 0.22
    border_w = max(1.2, size * 0.055)

    # Dark slate rounded background with emerald border
    rect = QRectF(margin, margin, size - 2 * margin, size - 2 * margin)
    painter.setBrush(QColor("#0F172A"))
    painter.setPen(QPen(QColor("#22C55E"), border_w))
    painter.drawRoundedRect(rect, radius, radius)

    # Crisp electric-cyan lightning bolt polygon
    s = float(size)
    bolt = QPolygonF(
        [
            QPointF(s * 0.56, s * 0.17),
            QPointF(s * 0.30, s * 0.54),
            QPointF(s * 0.49, s * 0.54),
            QPointF(s * 0.43, s * 0.83),
            QPointF(s * 0.70, s * 0.46),
            QPointF(s * 0.51, s * 0.46),
        ]
    )
    painter.setBrush(QColor("#38BDF8"))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.drawPolygon(bolt)
    painter.end()
    return img


def build_ico_file(output_path: Path, sizes: tuple[int, ...] = (16, 32, 48, 64, 256)) -> None:
    dib_blobs: list[tuple[int, bytes]] = []

    for sz in sizes:
        img = _render_icon_frame(sz)
        raw = bytes(img.constBits())
        row_stride = sz * 4

        # Windows ICO DIB stores 32-bit BGRA rows bottom-up
        xor_rows = [
            raw[y * row_stride : (y + 1) * row_stride]
            for y in range(sz - 1, -1, -1)
        ]
        xor_mask = b"".join(xor_rows)

        # 1-bit AND mask padded to 4-byte DWORD boundary per row
        and_row_bytes = ((sz + 31) // 32) * 4
        and_mask = b"\x00" * (and_row_bytes * sz)

        # BITMAPINFOHEADER (biHeight is doubled for XOR + AND masks)
        bmp_header = struct.pack(
            "<IIIHHIIiiII",
            40,                         # biSize
            sz,                         # biWidth
            sz * 2,                     # biHeight
            1,                          # biPlanes
            32,                         # biBitCount
            0,                          # biCompression (BI_RGB)
            len(xor_mask) + len(and_mask),
            0,
            0,
            0,
            0,
        )
        dib_blobs.append((sz, bmp_header + xor_mask + and_mask))

    # ICONDIR header (6 bytes) + ICONDIRENTRY table (16 bytes each)
    header = struct.pack("<HHH", 0, 1, len(dib_blobs))
    offset = 6 + (16 * len(dib_blobs))
    entries = []
    for sz, blob in dib_blobs:
        w_byte = 0 if sz >= 256 else sz
        h_byte = 0 if sz >= 256 else sz
        entries.append(
            struct.pack("<BBBBHHII", w_byte, h_byte, 0, 0, 1, 32, len(blob), offset)
        )
        offset += len(blob)

    output_path.write_bytes(header + b"".join(entries) + b"".join(b for _, b in dib_blobs))


if __name__ == "__main__":
    app = QGuiApplication([])
    out = Path(__file__).resolve().parent / "app.ico"
    build_ico_file(out)
    icon = QIcon(str(out))
    if icon.isNull():
        raise RuntimeError("Generated app.ico failed QIcon validation.")
    print(f"Generated valid multi-resolution icon: {out} ({out.stat().st_size} bytes)")