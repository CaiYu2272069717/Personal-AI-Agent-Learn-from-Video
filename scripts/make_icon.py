"""纯 Python 生成拾零（Shiling）Windows .ico 图标（无外部依赖）。

视觉对齐 static/img/logo-shiling.svg：
- 深灰圆角底色 #1E2228
- 琥珀色 #FFB454 终端提示符 `>_`
- 右上角在线绿/琥珀小圆点
"""

from __future__ import annotations

import struct
import zlib
from pathlib import Path


def _encode_png(width: int, height: int, rgba: bytearray) -> bytes:
    """将 RGBA 像素缓冲编码为标准 PNG 字节流。"""
    raw = bytearray()
    stride = width * 4
    for y in range(height):
        raw.append(0)  # filter type 0
        raw.extend(rgba[y * stride : (y + 1) * stride])

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=9)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", idat)
        + chunk(b"IEND", b"")
    )


def _dist_to_segment(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> float:
    dx, dy = x2 - x1, y2 - y1
    l2 = dx * dx + dy * dy
    if l2 == 0:
        return ((px - x1) ** 2 + (py - y1) ** 2) ** 0.5
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / l2))
    proj_x, proj_y = x1 + t * dx, y1 + t * dy
    return ((px - proj_x) ** 2 + (py - proj_y) ** 2) ** 0.5


def _render_icon(size: int) -> bytes:
    """按归一化坐标 [0, 1] 渲染抗锯齿拾零图标并返回 PNG 字节。"""
    buf = bytearray(size * size * 4)
    bg = (0x1E, 0x22, 0x28)
    amber = (0xFF, 0xB4, 0x54)
    dot = (0x38, 0xD3, 0x9F)

    margin = 0.05
    radius = 0.22
    stroke = 0.068
    aa = 1.5 / size

    for y in range(size):
        ny = (y + 0.5) / size
        for x in range(size):
            nx = (x + 0.5) / size

            # 圆角矩形 SDF
            rx = abs(nx - 0.5) - (0.5 - margin - radius)
            ry = abs(ny - 0.5) - (0.5 - margin - radius)
            qx, qy = max(rx, 0.0), max(ry, 0.0)
            sd_box = (qx * qx + qy * qy) ** 0.5 + min(max(rx, ry), 0.0) - radius
            alpha_bg = max(0.0, min(1.0, 0.5 - sd_box / aa))

            if alpha_bg <= 0.0:
                continue

            r, g, b = bg

            # `>` 两条线段
            d1 = _dist_to_segment(nx, ny, 0.25, 0.34, 0.45, 0.50)
            d2 = _dist_to_segment(nx, ny, 0.45, 0.50, 0.25, 0.66)
            # `_` 下划线
            d3 = _dist_to_segment(nx, ny, 0.51, 0.67, 0.76, 0.67)
            d_glyph = min(d1, d2, d3) - stroke * 0.55
            a_glyph = max(0.0, min(1.0, 0.5 - d_glyph / aa))

            # 右上角状态圆点
            d_dot = ((nx - 0.76) ** 2 + (ny - 0.25) ** 2) ** 0.5 - 0.062
            a_dot = max(0.0, min(1.0, 0.5 - d_dot / aa))

            if a_glyph > 0:
                r = int(r * (1 - a_glyph) + amber[0] * a_glyph)
                g = int(g * (1 - a_glyph) + amber[1] * a_glyph)
                b = int(b * (1 - a_glyph) + amber[2] * a_glyph)

            if a_dot > 0:
                r = int(r * (1 - a_dot) + dot[0] * a_dot)
                g = int(g * (1 - a_dot) + dot[1] * a_dot)
                b = int(b * (1 - a_dot) + dot[2] * a_dot)

            idx = (y * size + x) * 4
            buf[idx] = r
            buf[idx + 1] = g
            buf[idx + 2] = b
            buf[idx + 3] = int(alpha_bg * 255)

    return _encode_png(size, size, buf)


def build_ico(output_path: Path) -> None:
    sizes = [16, 32, 48, 64, 128, 256]
    pngs = [_render_icon(s) for s in sizes]

    header = struct.pack("<HHH", 0, 1, len(sizes))
    entries = bytearray()
    offset = 6 + 16 * len(sizes)
    for size, png in zip(sizes, pngs):
        dim = 0 if size >= 256 else size
        entries.extend(struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(png), offset))
        offset += len(png)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(header + bytes(entries) + b"".join(pngs))


if __name__ == "__main__":
    out = Path(__file__).resolve().parent / "shiling.ico"
    build_ico(out)
    print(f"Generated icon: {out}")
