"""Tiny pure-stdlib image helpers for BMP/PNG (used by the auto-clicker, no Pillow needed)."""
import struct
import zlib


def load_bmp(path):
    with open(path, 'rb') as fh:
        data = fh.read()
    if data[:2] != b'BM':
        raise ValueError('not a BMP: %s' % path)
    offset = struct.unpack_from('<I', data, 10)[0]
    width, height = struct.unpack_from('<ii', data, 18)
    bpp = struct.unpack_from('<H', data, 28)[0]
    if bpp not in (24, 32):
        raise ValueError('unsupported BMP bit depth: %d' % bpp)
    top_down = height < 0
    height = abs(height)
    step = bpp // 8
    stride = ((width * step + 3) // 4) * 4
    pixels = bytearray(width * height * 3)
    for row in range(height):
        src_row = row if top_down else height - 1 - row
        base = offset + src_row * stride
        dst = row * width * 3
        for x in range(width):
            b, g, r = data[base + x * step], data[base + x * step + 1], data[base + x * step + 2]
            pixels[dst + x * 3] = r
            pixels[dst + x * 3 + 1] = g
            pixels[dst + x * 3 + 2] = b
    return width, height, bytes(pixels)


def save_png(path, width, height, rgb):
    raw = bytearray()
    for y in range(height):
        raw.append(0)
        raw.extend(rgb[y * width * 3:(y + 1) * width * 3])

    def chunk(tag, payload):
        out = struct.pack('>I', len(payload)) + tag + payload
        return out + struct.pack('>I', zlib.crc32(tag + payload) & 0xFFFFFFFF)

    png = b'\x89PNG\r\n\x1a\n'
    png += chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0))
    png += chunk(b'IDAT', zlib.compress(bytes(raw), 6))
    png += chunk(b'IEND', b'')
    with open(path, 'wb') as fh:
        fh.write(png)


def crop(width, rgb, x, y, w, h):
    out = bytearray()
    for row in range(y, y + h):
        base = (row * width + x) * 3
        out.extend(rgb[base:base + w * 3])
    return w, h, bytes(out)


def downscale(width, height, rgb, factor=2):
    w, h = width // factor, height // factor
    out = bytearray(w * h * 3)
    for y in range(h):
        for x in range(w):
            si = ((y * factor) * width + x * factor) * 3
            di = (y * w + x) * 3
            out[di:di + 3] = rgb[si:si + 3]
    return w, h, bytes(out)


def save_png_scaled(path, width, height, rgb, factor=2):
    w, h, small = downscale(width, height, rgb, factor)
    save_png(path, w, h, small)
    return w, h
