"""Decode the fixed RGB565 previews in ELEGOO's published GOO format."""

import struct


class PreviewError(ValueError):
    pass


def decode_preview(data: bytes) -> bytes:
    """Return 290x290 PPM bytes for Tk; reads no layers or print parameters."""
    offset, width = 27108, 290
    end = offset + width * width * 2
    if len(data) < end + 2:
        raise PreviewError("文件为空或不完整，没有可用缩略图")
    if data[4:12] != b'\x07\x00\x00\x00DLP\x00':
        raise PreviewError("文件不是支持的 GOO 格式")
    if data[offset-2:offset] != b'\r\n' or data[end:end+2] != b'\r\n':
        raise PreviewError("文件预览区格式不支持")
    pixels = bytearray(width * width * 3)
    for index, (color,) in enumerate(struct.iter_unpack('>H', data[offset:end])):
        red, green, blue = (color >> 11) & 31, (color >> 5) & 63, color & 31
        pixels[index*3:index*3+3] = bytes(((red << 3) | (red >> 2), (green << 2) | (green >> 4), (blue << 3) | (blue >> 2)))
    return b'P6\n290 290\n255\n' + bytes(pixels)
