from struct import unpack_from
from typing import Final
from xml.parsers import expat
from zlib import crc32

from rotkehlchen.errors.misc import InputError
from rotkehlchen.utils.filetype import raster_icon_extension

MAX_ICON_BYTES: Final = 2 * 1024 * 1024
MAX_ICON_DIMENSION: Final = 2048
ICON_SIZE_ERROR: Final = 'Icon file exceeds the 2 MiB limit'
_ACTIVE_SVG_ELEMENTS: Final = frozenset({
    'script', 'foreignobject', 'animate', 'animatecolor', 'animatemotion', 'animatetransform',
    'discard', 'set',
})


def _validate_svg(data: bytes) -> None:
    """Inspect XML events without building a tree or permitting entity declarations."""
    parser = expat.ParserCreate(namespace_separator='}')
    seen_root = False

    def reject_declaration(*_args: object) -> None:
        raise InputError('Invalid SVG icon')

    def check_element(tag: str, attributes: dict[str, str]) -> None:
        nonlocal seen_root
        if not seen_root:
            if tag not in ('svg', 'http://www.w3.org/2000/svg}svg'):
                raise InputError('Invalid SVG icon')
            seen_root = True

        if tag.rsplit('}', 1)[-1].lower() in _ACTIVE_SVG_ELEMENTS:
            raise InputError('Active content is not allowed in SVG icons')
        for attribute, value in attributes.items():
            name = attribute.rsplit('}', 1)[-1].lower()
            if (
                name.startswith('on') or
                attribute == 'http://www.w3.org/XML/1998/namespace}base' or
                (name == 'href' and not value.strip().startswith('#'))
            ):
                raise InputError('Active content is not allowed in SVG icons')

    parser.StartDoctypeDeclHandler = reject_declaration
    parser.ProcessingInstructionHandler = reject_declaration
    parser.StartElementHandler = check_element
    try:
        parser.Parse(data, True)
    except (expat.ExpatError, LookupError, ValueError) as e:
        raise InputError('Invalid SVG icon') from e


def _png_dimensions(data: bytes) -> tuple[int, int]:
    if data[8:16] != b'\x00\x00\x00\rIHDR':
        raise InputError('Invalid PNG icon')

    offset = 8
    has_pixels = False
    while offset + 12 <= len(data):
        size, kind = unpack_from('>I4s', data, offset)
        end = offset + 8 + size
        if end + 4 > len(data) or crc32(data[offset + 4:end]) != unpack_from('>I', data, end)[0]:
            break
        if kind == b'IHDR' and offset != 8:
            break
        if kind == b'acTL':
            raise InputError('Animated icons are not supported')
        if kind == b'IDAT' and size:
            has_pixels = True
        if kind == b'IEND':
            if has_pixels and size == 0 and end + 4 == len(data):
                return unpack_from('>II', data, 16)
            break
        offset = end + 4

    raise InputError('Invalid PNG icon')


def _jpeg_dimensions(data: bytes) -> tuple[int, int]:
    """Walk length-prefixed JPEG segments up to the start of the first scan."""
    if not data.endswith(b'\xff\xd9'):
        raise InputError('Invalid JPEG icon')

    offset = 2
    dimensions = None
    components = 0
    while offset + 4 <= len(data) and data[offset] == 0xff:
        offset += 1
        if data[offset] == 0xff:  # marker padding
            continue
        marker, size = unpack_from('>BH', data, offset)
        end = offset + 1 + size
        if size < 2 or end > len(data) - 2:
            break
        if marker in (0xc0, 0xc1, 0xc2):  # baseline, extended and progressive frames
            if size < 11 or dimensions is not None:
                break
            height, width, components = unpack_from('>HHB', data, offset + 4)
            if size != 8 + 3 * components:
                break
            dimensions = (width, height)
        if marker == 0xda:
            if size < 8 or dimensions is None or end >= len(data) - 2:
                break
            scan_components = data[offset + 3]
            if not 1 <= scan_components <= min(4, components) or size != 6 + 2 * scan_components:
                break
            return dimensions
        offset = end

    raise InputError('Invalid JPEG icon')


def _webp_dimensions(data: bytes) -> tuple[int, int]:
    """Check both the optional extended canvas and the encoded WebP frame."""
    if unpack_from('<I', data, 4)[0] != len(data) - 8:
        raise InputError('Invalid WebP icon')

    offset = 12
    canvas = frame = None
    while offset + 8 <= len(data):
        kind, size = unpack_from('<4sI', data, offset)
        start = offset + 8
        if start + size > len(data):
            break
        if kind == b'VP8X':
            if offset != 12 or size != 10:
                break
            if data[start] & 2:
                raise InputError('Animated icons are not supported')
            canvas = (
                1 + int.from_bytes(data[start + 4:start + 7], 'little'),
                1 + int.from_bytes(data[start + 7:start + 10], 'little'),
            )
        elif kind in (b'ANIM', b'ANMF'):
            raise InputError('Animated icons are not supported')
        elif kind == b'VP8 ':
            if frame or size <= 10 or data[start] & 1:  # standalone VP8 must be a key frame
                break
            if data[start + 3:start + 6] != b'\x9d\x01\x2a':
                break
            width, height = unpack_from('<HH', data, start + 6)
            frame = (width & 0x3fff, height & 0x3fff)
        elif kind == b'VP8L':
            if frame or size <= 5 or data[start] != 0x2f:
                break
            bits = unpack_from('<I', data, start + 1)[0]
            if bits >> 29:  # VP8L version must be zero
                break
            frame = (1 + (bits & 0x3fff), 1 + ((bits >> 14) & 0x3fff))
        offset = start + size + size % 2

    if offset != len(data) or frame is None or (canvas is not None and canvas != frame):
        raise InputError('Invalid WebP icon')
    return frame


def validate_icon(data: bytes, suffix: str) -> None:
    """Validate the container and declared dimensions without decompressing raster data."""
    if not data:
        raise InputError('Icon file is empty')
    if len(data) > MAX_ICON_BYTES:
        raise InputError(ICON_SIZE_ERROR)
    if suffix == '.svg':
        _validate_svg(data)
        return

    expected = '.jpg' if suffix == '.jpeg' else suffix
    if raster_icon_extension(data) != expected:
        image_type = 'JPEG' if expected == '.jpg' else suffix[1:].upper()
        raise InputError(f'Invalid {image_type} icon')

    if expected == '.png':
        dimensions = _png_dimensions(data)
    elif expected == '.jpg':
        dimensions = _jpeg_dimensions(data)
    else:
        dimensions = _webp_dimensions(data)

    if min(dimensions) == 0 or max(dimensions) > MAX_ICON_DIMENSION:
        raise InputError(f'Icon dimensions must be 1 to {MAX_ICON_DIMENSION} pixels per side')
