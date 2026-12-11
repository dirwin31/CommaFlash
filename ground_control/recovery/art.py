"""Turn openpilot's PNG art into raw pixels the screen library can draw."""

import struct
import zlib

MAGIC = b"GCI1"
CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}  # PNG color type to samples per pixel


def chunks(data):
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("Expected a PNG image")
    offset = 8
    while offset + 8 <= len(data):
        length, kind = struct.unpack_from(">I4s", data, offset)
        yield kind, data[offset + 8:offset + 8 + length]
        offset += length + 12


def unfilter(raw, height, stride, step):
    rows, previous, offset = [], bytearray(stride), 0
    for _ in range(height):
        kind = raw[offset]
        row = bytearray(raw[offset + 1:offset + 1 + stride])
        offset += stride + 1
        for index in range(stride):
            left = row[index - step] if index >= step else 0
            up = previous[index]
            if kind == 1:
                row[index] = (row[index] + left) & 255
            elif kind == 2:
                row[index] = (row[index] + up) & 255
            elif kind == 3:
                row[index] = (row[index] + (left + up) // 2) & 255
            elif kind == 4:
                corner = previous[index - step] if index >= step else 0
                guess = left + up - corner
                distances = abs(guess - left), abs(guess - up), abs(guess - corner)
                nearest = (left, up, corner)[distances.index(min(distances))]
                row[index] = (row[index] + nearest) & 255
        rows.append(row)
        previous = row
    return rows


# Adam7 passes: first column, first row, column step, row step. A plain image is one pass.
ADAM7 = ((0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8), (2, 0, 4, 4), (0, 2, 2, 4), (1, 0, 2, 2), (0, 1, 1, 2))


def pixel(row, column, depth, color, palette, transparency):
    if color == 3:
        index = row[column * depth // 8] >> (8 - depth - column * depth % 8) & ((1 << depth) - 1)
        red, green, blue = palette[3 * index:3 * index + 3]
        return bytes((blue, green, red, transparency[index] if index < len(transparency) else 255))
    samples, size = CHANNELS[color], depth // 8  # Keep the high byte of 16-bit samples.
    values = row[column * samples * size:(column + 1) * samples * size:size]
    if color in (0, 4):
        return bytes((values[0], values[0], values[0], values[1] if color == 4 else 255))
    return bytes((values[2], values[1], values[0], values[3] if color == 6 else 255))


def decode_png(data):
    """Return width, height and little-endian 0xAARRGGBB pixels."""
    header, palette, transparency, compressed = None, b"", b"", bytearray()
    for kind, body in chunks(data):
        if kind == b"IHDR":
            header = struct.unpack(">IIBBBBB", body)
        elif kind == b"PLTE":
            palette = body
        elif kind == b"tRNS":
            transparency = body
        elif kind == b"IDAT":
            compressed += body
    width, height, depth, color, _, _, interlace = header
    if color not in CHANNELS or (depth < 8 and color != 3) or interlace > 1:
        raise ValueError("Unsupported PNG layout")
    raw = zlib.decompress(bytes(compressed))
    pixels = bytearray(width * height * 4)
    bits = CHANNELS[color] * depth
    offset = 0
    for x0, y0, x_step, y_step in ADAM7 if interlace else ((0, 0, 1, 1),):
        columns, lines = range(x0, width, x_step), range(y0, height, y_step)
        if not columns or not lines:
            continue
        stride = (len(columns) * bits + 7) // 8
        rows = unfilter(raw[offset:], len(lines), stride, max(1, bits // 8))
        offset += len(lines) * (stride + 1)
        for row, y in zip(rows, lines):
            for column, x in enumerate(columns):
                at = (y * width + x) * 4
                pixels[at:at + 4] = pixel(row, column, depth, color, palette, transparency)
    return width, height, bytes(pixels)


def pack(source, destination):
    for image in sorted(source.glob("*.png")):
        width, height, pixels = decode_png(image.read_bytes())
        (destination / f"{image.stem}.gci").write_bytes(MAGIC + struct.pack("<HH", width, height) + zlib.compress(pixels, 9))


def load(path):
    data = path.read_bytes()
    if data[:4] != MAGIC:
        raise ValueError(f"Invalid screen image: {path.name}")
    width, height = struct.unpack_from("<HH", data, 4)
    pixels = zlib.decompress(data[8:])
    if len(pixels) != width * height * 4:
        raise ValueError(f"Invalid screen image: {path.name}")
    return width, height, pixels
