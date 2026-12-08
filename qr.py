"""纯 Python 零依赖 PNG 解码与终端 Unicode 二维码渲染器."""

from __future__ import annotations

import struct
import zlib
from pathlib import Path


def decode_png_to_bw_matrix(png_bytes: bytes) -> list[list[bool]]:
    """将 PNG 字节流解码为二维布尔矩阵（True 表示黑色模块，False 表示白色）."""
    if png_bytes[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("不是有效的 PNG 图像数据")

    pos = 8
    width = height = bit_depth = color_type = interlace = 0
    palette: list[tuple[int, int, int]] | None = None
    idat = bytearray()

    while pos < len(png_bytes):
        length, ctype = struct.unpack(">I4s", png_bytes[pos : pos + 8])
        chunk = png_bytes[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR":
            width, height, bit_depth, color_type, _comp, _filt, interlace = struct.unpack(
                ">IIBBBBB", chunk
            )
            if interlace != 0:
                raise ValueError("不支持隔行扫描(interlaced) PNG")
        elif ctype == b"PLTE":
            palette = [
                (chunk[i], chunk[i + 1], chunk[i + 2]) for i in range(0, len(chunk), 3)
            ]
        elif ctype == b"IDAT":
            idat.extend(chunk)
        elif ctype == b"IEND":
            break

    raw = zlib.decompress(bytes(idat))

    if color_type == 0 and bit_depth == 1:
        stride = (width + 7) // 8
        bpp = 1
    elif color_type in (0, 3) and bit_depth == 8:
        stride = width
        bpp = 1
    elif color_type == 2 and bit_depth == 8:
        stride = width * 3
        bpp = 3
    elif color_type == 6 and bit_depth == 8:
        stride = width * 4
        bpp = 4
    else:
        raise ValueError(f"暂不支持的 PNG 格式: color_type={color_type}, bit_depth={bit_depth}")

    rows: list[list[bool]] = []
    prev = bytearray(stride)
    idx = 0

    for _ in range(height):
        ftype = raw[idx]
        idx += 1
        line = bytearray(raw[idx : idx + stride])
        idx += stride

        if ftype == 1:  # Sub
            for i in range(bpp, stride):
                line[i] = (line[i] + line[i - bpp]) & 0xFF
        elif ftype == 2:  # Up
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 0xFF
        elif ftype == 3:  # Average
            for i in range(stride):
                a = line[i - bpp] if i >= bpp else 0
                b = prev[i]
                line[i] = (line[i] + ((a + b) >> 1)) & 0xFF
        elif ftype == 4:  # Paeth
            for i in range(stride):
                a = line[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                line[i] = (line[i] + pr) & 0xFF
        elif ftype != 0:
            raise ValueError(f"未知 PNG 行过滤器: {ftype}")

        prev = line
        row: list[bool] = []
        if color_type == 0 and bit_depth == 1:
            for x in range(width):
                bit = (line[x >> 3] >> (7 - (x & 7))) & 1
                row.append(bit == 0)
        elif color_type == 3 and palette is not None:
            for x in range(width):
                r, g, b = palette[line[x]]
                row.append((r + g + b) < 384)
        elif color_type == 0:
            for x in range(width):
                row.append(line[x] < 128)
        else:
            for x in range(width):
                r, g, b = line[x * bpp], line[x * bpp + 1], line[x * bpp + 2]
                row.append((r + g + b) < 384)
        rows.append(row)

    return rows


def extract_qr_modules(rows: list[list[bool]], quiet_zone: int = 2) -> list[list[bool]]:
    """从像素矩阵中自动探测二维码模块缩放比例并还原标准模块矩阵."""
    top = next((y for y, r in enumerate(rows) if any(r)), None)
    if top is None:
        return rows
    bot = len(rows) - 1 - next(y for y, r in enumerate(reversed(rows)) if any(r))
    left = next(x for x, v in enumerate(rows[top]) if v)
    right = max(x for r in rows for x, v in enumerate(r) if v)

    # 左上角定位回字框顶边固定为 7 个模块宽
    run = 0
    while left + run < len(rows[top]) and rows[top][left + run]:
        run += 1
    scale = max(1, round(run / 7))

    core: list[list[bool]] = []
    for y in range(top, bot + 1, scale):
        cy = min(y + scale // 2, len(rows) - 1)
        core.append(
            [rows[cy][min(x + scale // 2, len(rows[cy]) - 1)] for x in range(left, right + 1, scale)]
        )

    width = len(core[0]) + quiet_zone * 2
    padded: list[list[bool]] = [[False] * width for _ in range(quiet_zone)]
    for r in core:
        padded.append([False] * quiet_zone + r + [False] * quiet_zone)
    padded.extend([[False] * width for _ in range(quiet_zone)])
    return padded


def render_qr_terminal(png_bytes: bytes, invert: bool = True) -> str:
    """将 PNG 二维码渲染为紧凑的终端 Unicode 半块字符画.

    默认 invert=True（白底黑块：使用 ANSI 亮白背景或反色块），在深色/浅色终端均可稳定识别。
    """
    rows = decode_png_to_bw_matrix(png_bytes)
    grid = extract_qr_modules(rows, quiet_zone=2)
    if len(grid) % 2 == 1:
        grid.append([False] * len(grid[0]))

    lines: list[str] = []
    for y in range(0, len(grid), 2):
        top_row = grid[y]
        bot_row = grid[y + 1]
        chars: list[str] = []
        for t, b in zip(top_row, bot_row):
            # 在深色终端中，文字颜色是浅色、背景是深色；
            # 若 invert=True，将白色模块用浅色字符绘制，黑色模块留空（或使用 ANSI 白底黑字）
            if invert:
                # 使用黑字白底 ANSI，无论终端主题深浅都呈现标准白底黑码
                if t and b:
                    chars.append("█")
                elif t and not b:
                    chars.append("▀")
                elif not t and b:
                    chars.append("▄")
                else:
                    chars.append(" ")
            else:
                if t and b:
                    chars.append(" ")
                elif t and not b:
                    chars.append("▄")
                elif not t and b:
                    chars.append("▀")
                else:
                    chars.append("█")
        line = "".join(chars)
        if invert:
            # ANSI: 前景黑(30) + 背景亮白(107) + 重置(0)
            lines.append(f"\033[30;107m{line}\033[0m")
        else:
            lines.append(line)
    return "\n".join(lines)


def save_qr_png(png_bytes: bytes, output_path: Path) -> Path:
    """保存原始二维码 PNG 到文件."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(png_bytes)
    return output_path
