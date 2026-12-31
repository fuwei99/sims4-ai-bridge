"""Minimal Windows screen grab (pure ctypes GDI, no third-party deps).

Usage: python screengrab.py out.bmp [x y w h]
"""
import ctypes
import ctypes.wintypes as wt
import struct
import sys

user32 = ctypes.windll.user32
gdi32 = ctypes.windll.gdi32


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ('biSize', wt.DWORD), ('biWidth', wt.LONG), ('biHeight', wt.LONG),
        ('biPlanes', wt.WORD), ('biBitCount', wt.WORD), ('biCompression', wt.DWORD),
        ('biSizeImage', wt.DWORD), ('biXPelsPerMeter', wt.LONG), ('biYPelsPerMeter', wt.LONG),
        ('biClrUsed', wt.DWORD), ('biClrImportant', wt.DWORD),
    ]


def grab(x=0, y=0, w=None, h=None):
    if w is None:
        w = user32.GetSystemMetrics(0)
    if h is None:
        h = user32.GetSystemMetrics(1)
    hdc = user32.GetDC(0)
    mem = gdi32.CreateCompatibleDC(hdc)
    bmp = gdi32.CreateCompatibleBitmap(hdc, w, h)
    gdi32.SelectObject(mem, bmp)
    gdi32.BitBlt(mem, 0, 0, w, h, hdc, x, y, 0x00CC0020 | 0x40000000)
    bi = BITMAPINFOHEADER()
    bi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bi.biWidth = w
    bi.biHeight = -h  # top-down
    bi.biPlanes = 1
    bi.biBitCount = 32
    bi.biCompression = 0
    buf = ctypes.create_string_buffer(w * h * 4)
    gdi32.GetDIBits(mem, bmp, 0, h, buf, ctypes.byref(bi), 0)
    gdi32.DeleteObject(bmp)
    gdi32.DeleteDC(mem)
    user32.ReleaseDC(0, hdc)
    return w, h, buf.raw


def save_bmp(path, w, h, raw):
    with open(path, 'wb') as fh:
        fh.write(b'BM')
        fh.write(struct.pack('<IHHI', 14 + 40 + len(raw), 0, 0, 14 + 40))
        fh.write(struct.pack('<IiiHHIIiiII', 40, w, -h, 1, 32, 0, len(raw), 0, 0, 0, 0))
        fh.write(raw)


if __name__ == '__main__':
    out = sys.argv[1] if len(sys.argv) > 1 else 'screen.bmp'
    rect = [int(v) for v in sys.argv[2:6]]
    if len(rect) == 4:
        w, h, raw = grab(*rect)
    else:
        w, h, raw = grab()
    save_bmp(out, w, h, raw)
    print('%dx%d -> %s' % (w, h, out))
