"""screen_grab.py - GDI 抓取屏幕（整屏或区域），存为 BMP。

用法：
  python screen_grab.py out.bmp [x y w h]   # 坐标为虚拟屏坐标，默认整屏
"""
import ctypes
import sys

u = ctypes.windll.user32
g = ctypes.windll.gdi32
k = ctypes.windll.kernel32


def grab(path: str, x: int, y: int, w: int, h: int) -> None:
    hdc = u.GetDC(0)
    mem = g.CreateCompatibleDC(hdc)
    bmp = g.CreateCompatibleBitmap(hdc, w, h)
    g.SelectObject(mem, bmp)
    g.BitBlt(mem, 0, 0, w, h, hdc, x, y, 0x00CC0020)

    class BMIH(ctypes.Structure):
        _fields_ = [("biSize", ctypes.c_uint32),
                    ("biWidth", ctypes.c_int32),
                    ("biHeight", ctypes.c_int32),
                    ("biPlanes", ctypes.c_uint16),
                    ("biBitCount", ctypes.c_uint16),
                    ("biCompression", ctypes.c_uint32),
                    ("biSizeImage", ctypes.c_uint32),
                    ("biXPelsPerMeter", ctypes.c_int32),
                    ("biYPelsPerMeter", ctypes.c_int32),
                    ("biClrUsed", ctypes.c_uint32),
                    ("biClrImportant", ctypes.c_uint32)]

    bmi = BMIH()
    bmi.biSize = ctypes.sizeof(BMIH)
    bmi.biWidth = w
    bmi.biHeight = -h  # top-down
    bmi.biPlanes = 1
    bmi.biBitCount = 24
    bmi.biCompression = 0
    row = (w * 3 + 3) & ~3
    size = row * h
    buf = ctypes.create_string_buffer(size)
    g.GetDIBits(mem, bmp, 0, h, buf, ctypes.byref(bmi), 0)

    # BMP 文件头
    off = 14 + 40
    hdr = b"BM" + (off + size).to_bytes(4, "little") + b"\0" * 4 + off.to_bytes(4, "little")
    ih = bmi.biSize.to_bytes(4, "little") + (w).to_bytes(4, "little", signed=True) + \
         (h).to_bytes(4, "little", signed=True) + b"\x01\x00\x18\x00" + b"\0" * 16
    with open(path, "wb") as f:
        f.write(hdr + ih)
        # BMP 行序自底向上
        for yy in range(h - 1, -1, -1):
            f.write(buf.raw[yy * row:yy * row + row])
    u.ReleaseDC(0, hdc)
    g.DeleteDC(mem)
    g.DeleteObject(bmp)


def load_bmp(path: str) -> tuple[int, int, bytes, int]:
    """读 24 位 BMP → (w, h, 像素 bytes(BGR, 自顶向下), 行距)。

    抓屏写的 BMP 是自底向上的（文件头高度为正），这里统一翻成自顶向下。
    """
    import struct
    with open(path, "rb") as f:
        data = f.read()
    off = struct.unpack_from("<I", data, 10)[0]
    w, h = struct.unpack_from("<ii", data, 18)
    flip = h > 0
    h = abs(h)
    stride = (w * 3 + 3) & ~3
    px = bytearray(data[off:off + stride * h])
    # 补齐可能被截断的尾部（GDI 偶发少写几个字节）
    if len(px) < stride * h:
        px += b"\x00" * (stride * h - len(px))
    if flip:
        px = b"".join(px[(h - 1 - y) * stride:(h - y) * stride] for y in range(h))
    return w, h, bytes(px), stride


def color_button_center(path: str, pred, min_run: int = 50) -> tuple[int, int] | None:
    """找 pred 色的**最长连续横段**中点——实心按钮的形状特征。

    质心会被同色文字/图标拉偏（实测偏 170px）；「一行里连续 ≥50px 同色」
    只有实心按钮满足，文字/图标/描边都不行。返回 (x, y)。
    """
    w, h, px, stride = load_bmp(path)
    best = None  # (run_len, cx, cy)
    for y in range(0, h, 2):
        row = y * stride
        run = 0
        start = 0
        for x in range(w):
            o = row + x * 3
            if pred(px[o], px[o + 1], px[o + 2]):
                if run == 0:
                    start = x
                run += 1
            else:
                if run and (best is None or run > best[0]):
                    best = (run, (start + x - 1) // 2, y)
                run = 0
        if run and (best is None or run > best[0]):
            best = (run, (start + w - 1) // 2, y)
    if best and best[0] >= min_run:
        return best[1], best[2]
    return None


def color_centroid(path: str, pred, min_count: int = 150) -> tuple[int, int] | None:
    """在 BMP 里找满足 pred(b,g,r) 的**最密色块**，返回其质心 (x, y)。

    不能对全部命中像素取平均：页面上散落的同色文字/边框会把质心拉到
    按钮外的空白处（2026-11-12 实测「确定」按钮被绿色链接拉偏 170px）。
    改用网格密度：找命中像素最密的 32px 格子，再对它 3x3 邻域取质心——
    实心按钮的格子密度远高于文字/描边。
    """
    w, h, px, stride = load_bmp(path)
    CELL = 32
    cells: dict[tuple[int, int], list[tuple[int, int]]] = {}
    total = 0
    for y in range(0, h, 2):
        row = y * stride
        for x in range(0, w, 2):
            o = row + x * 3
            if pred(px[o], px[o + 1], px[o + 2]):
                cells.setdefault((x // CELL, y // CELL), []).append((x, y))
                total += 1
    if total < min_count:
        return None
    if not cells:
        return None
    best = max(cells, key=lambda k: len(cells[k]))
    # 实心按钮一个格子就该有几百个采样点（144/32x32 采样后 ~256）；文字行不行
    if len(cells[best]) < 60:
        return None
    pts: list[tuple[int, int]] = []
    bx, by = best
    for dx in (-1, 0, 1):
        for dy in (-1, 0, 1):
            pts.extend(cells.get((bx + dx, by + dy), []))
    sx = sum(p[0] for p in pts) // len(pts)
    sy = sum(p[1] for p in pts) // len(pts)
    return sx, sy


if __name__ == "__main__":
    path = sys.argv[1]
    if len(sys.argv) >= 5:
        x, y, w, h = map(int, sys.argv[2:6])
    else:
        x = u.GetSystemMetrics(76)
        y = u.GetSystemMetrics(77)
        w = u.GetSystemMetrics(78)
        h = u.GetSystemMetrics(79)
    grab(path, x, y, w, h)
    print("saved", path, x, y, w, h)
