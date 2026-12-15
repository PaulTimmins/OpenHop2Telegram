"""Decoder for MCOimg v3 pixel art, the `im3:` payloads MeshCore clients send.

A port of the decode half of the upstream reference codec (MIT, copyright
zjs81): HDDen/meshcore-open `docs/mcoimg-js/mcoimg-v3-codec.global.js`. The
encoder is deliberately absent -- this relay only ever reads these.

The format is not a bitmap. A payload is basE91 text wrapping a bit-packed
body that names one of eight containers and, inside it, one of sixteen block
algorithms (raw, RLE, LZ, quadtree, bitplanes, row-delta, sparse, regions...).
Which one an image uses is the encoder's choice, so there is no useful subset:
decoding "the common case" means decoding all of them.

Structure mirrors the reference function for function, same names in snake
case, so the two can be read side by side when the format moves on. The 39
official decoder fixtures cover every container and algorithm; test_mcoimg.py
runs the lot.

`im4:` is a different format again -- a vector document, no raster -- and is
not decoded here. `classify()` recognises it so callers can say so rather than
posting the raw payload.
"""

from __future__ import annotations

import re
import struct
import zlib
from dataclasses import dataclass
from typing import Callable, Optional, Sequence

from .mcoimg_palettes import (
    DYNAMIC_GLOBAL512_RGB,
    DYNAMIC_GLOBAL_INDICES,
    FIXED_PALETTES,
)

TEXT_PREFIX_V3 = "im3:"
TEXT_PREFIX_V4 = "im4:"

SUBTYPE_VERSION_V3 = 0x13
SUBTYPE_VERSION_V4 = 0x14

# Not a format limit. A mesh text packet cannot approach this, so anything
# longer is junk that happens to start with the prefix, and refusing it early
# keeps a malformed payload from becoming a decode loop.
MAX_PAYLOAD_CHARS = 1024


class MCOImgError(Exception):
    """Any failure to make sense of a payload."""


class InvalidPayload(MCOImgError):
    """The bytes are not a well-formed image."""


class Unsupported(MCOImgError):
    """Well-formed, but this decoder does not implement it (e.g. im4)."""


# --- profile tables -------------------------------------------------------

PROFILE_MONO = 0
PROFILE_MASTER4 = 1
PROFILE_MASTER8 = 2
PROFILE_MASTER16 = 3
PROFILE_MASTER32 = 4
PROFILE_MASTER64 = 5
PROFILE_GRAYSCALE16 = 6
PROFILE_GRAYSCALE32 = 7
PROFILE_GRAYSCALE8 = 8
PROFILE_DYNAMIC8 = 9
PROFILE_DYNAMIC512 = 15

PROFILE_NAMES = (
    "mono", "master4", "master8", "master16", "master32", "master64",
    "grayscale16", "grayscale32", "grayscale8", "dynamicGlobal8",
    "dynamicGlobal16", "dynamicGlobal32", "dynamicGlobal64",
    "dynamicGlobal128", "dynamicGlobal256", "dynamicGlobal512",
)

_PALETTE_SIZE = {
    PROFILE_MONO: 2, PROFILE_MASTER4: 4, PROFILE_MASTER8: 8,
    PROFILE_GRAYSCALE8: 8, PROFILE_DYNAMIC8: 8,
    PROFILE_MASTER16: 16, PROFILE_GRAYSCALE16: 16, 10: 16,
    PROFILE_MASTER32: 32, PROFILE_GRAYSCALE32: 32, 11: 32,
    PROFILE_MASTER64: 64, 12: 64,
    13: 128, 14: 256, PROFILE_DYNAMIC512: 512,
}

_GLOBAL_BITS = {
    PROFILE_MONO: 1, PROFILE_MASTER4: 2, PROFILE_MASTER8: 3,
    PROFILE_GRAYSCALE8: 3, PROFILE_DYNAMIC8: 3,
    PROFILE_MASTER16: 4, PROFILE_GRAYSCALE16: 4, 10: 4,
    PROFILE_MASTER32: 5, PROFILE_GRAYSCALE32: 5, 11: 5,
    PROFILE_MASTER64: 6, 12: 6,
    13: 7, 14: 8, PROFILE_DYNAMIC512: 9,
}

SCAN_H, SCAN_V, SCAN_S, SCAN_SV = 0, 1, 2, 3
SCAN_NAMES = ("h", "v", "s", "sv")

(CONTAINER_BLOCK, CONTAINER_COMPACT_BLOCK, CONTAINER_BOUNDS_BLOCK,
 CONTAINER_COMPACT_BOUNDS_BLOCK, CONTAINER_REGIONS,
 CONTAINER_COMPACT_REGIONS_STREAM, CONTAINER_SOLID_BACKGROUND,
 CONTAINER_SOLID_RECTS) = range(8)

CONTAINER_NAMES = (
    "block", "compactBlock", "boundsBlock", "compactBoundsBlock",
    "regions", "compactRegionsStream", "solidBackground", "solidRects",
)

(ALG_RAW_GLOBAL, ALG_RAW_LOCAL, ALG_COMPACT_RLE, ALG_COMPACT_SPARSE,
 ALG_BICOLOR_MASK, ALG_ROW_REPEAT, ALG_LZ_PIXELS, ALG_QUADTREE,
 ALG_BITPLANES, ALG_ADAPTIVE_BITPLANES, ALG_DIRECT_BITPLANES,
 ALG_COMPACT_ROW_DELTA, ALG_DIRECT_ROW_DELTA, ALG_ROW_DELTA,
 ALG_VARUINT_RLE, ALG_VARUINT_SPARSE) = range(16)

ALGORITHM_NAMES = (
    "rawGlobal", "rawLocal", "compactRle", "compactSparse", "biColorMask",
    "rowRepeat", "lzPixels", "quadtree", "bitplanes", "adaptiveBitplanes",
    "directBitplanes", "compactRowDelta", "directRowDelta", "rowDelta",
    "varUintRle", "varUintSparse",
)

_TRANSPARENT_FLAG = 0x80
_IMPLICIT_WHITE_BACKGROUND_FLAG = 0x40
_SCAN_SHIFT = 4
_SCAN_MASK = 0x30
_PROFILE_MASK = 0x0F
_CONTAINER_SHIFT = 5
_CONTAINER_CONTEXT_MASK = 0x1F
_MIN_SIZE = 1
_MAX_SIZE = 256
_MAX_REGIONS = 32
_MIN_LZ_MATCH_LENGTH = 3
_HYBRID_COMMON_REGION_ALGORITHM_MARKER = 31

_LOCAL_PALETTE_DESCRIPTOR_BITS = 2
_LOCAL_PALETTE_SMALL_LENGTH_LIMIT = 64
_LOCAL_PALETTE_MEDIUM_LENGTH_LIMIT = 128
_DESC_BITMAP = 0
_DESC_SORTED_DELTA = 1
_DESC_RANGE_RUNS = 2
_DESC_BANK_BITMAPS = 3
_BANK_DESC_BITMAPS = 0
_BANK_DESC_ORDERED_8X64 = 1

_ROW_DELTA_OP_BITS = 2
_ROW_DELTA_OP_RAW = 0
_ROW_DELTA_OP_REPEAT = 1
_ROW_DELTA_OP_INDEXED = 2
_ROW_DELTA_OP_EXTENDED = 3
_ROW_DELTA_EXTENDED_BITS = 2
_ROW_DELTA_EXTENDED_MASK = 0
_ROW_DELTA_EXTENDED_SEGMENTS = 1
_ROW_DELTA_EXTENDED_SAME_SCALAR_MASK = 2
_ROW_DELTA_EXTENDED_REPEAT_RUN = 3

_COMPACT_ROW_DELTA_OP_BITS = 3
_CRD_OP_REPEAT = 0
_CRD_OP_RAW = 1
_CRD_OP_INDEXED = 2
_CRD_OP_SAME_SCALAR = 3
_CRD_OP_SEGMENTS = 4
_CRD_OP_TRIMMED_MASK = 5
_CRD_OP_REPEAT_RUN = 6
_CRD_OP_PREDICTED = 7
_PREDICTOR_SAME = 0
_PREDICTOR_LEFT = 1
_PREDICTOR_RIGHT = 2

BASE91_ALPHABET = (
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
    "!#$%&()*+,./:;<=>?@[]^_`{|}~\""
)
_BASE91_DECODE = {ch: i for i, ch in enumerate(BASE91_ALPHABET)}


def base91_decode(text: str) -> bytes:
    """basE91, as the reference encoder writes it. Not base64, not URL-safe."""
    out = bytearray()
    value = -1
    queue = 0
    bits = 0
    for ch in text:
        decoded = _BASE91_DECODE.get(ch)
        if decoded is None:
            raise InvalidPayload(f"Invalid basE91 character {ch!r}")
        if value < 0:
            value = decoded
            continue
        value += decoded * 91
        queue |= value << bits
        bits += 13 if (value & 8191) > 88 else 14
        while bits > 7:
            out.append(queue & 0xFF)
            queue >>= 8
            bits -= 8
        value = -1
    if value >= 0:
        out.append((queue | (value << bits)) & 0xFF)
    return bytes(out)


def _bit_length(value: int) -> int:
    if value < 0:
        raise InvalidPayload("Invalid non-negative integer")
    return value.bit_length()


def _palette_size(profile: int) -> int:
    try:
        return _PALETTE_SIZE[profile]
    except KeyError:
        raise InvalidPayload(f"Unknown MCOimg v3 profile {profile}") from None


def _global_bits(profile: int) -> int:
    try:
        return _GLOBAL_BITS[profile]
    except KeyError:
        raise InvalidPayload(f"Unknown MCOimg v3 profile {profile}") from None


def _is_dynamic_profile(profile: int) -> bool:
    return PROFILE_DYNAMIC8 <= profile <= PROFILE_DYNAMIC512


def _is_grayscale_profile(profile: int) -> bool:
    return profile in (PROFILE_GRAYSCALE8, PROFILE_GRAYSCALE16, PROFILE_GRAYSCALE32)


def _dynamic_profile_palette(profile: int) -> list[int]:
    indices = DYNAMIC_GLOBAL_INDICES.get(profile)
    if indices is None:
        raise InvalidPayload("Not a dynamic palette profile")
    return list(indices)


def _global_index_for_profile_ref(profile: int, ref: int) -> int:
    if ref < 0 or ref >= _palette_size(profile):
        raise InvalidPayload("Palette reference out of range")
    if not _is_dynamic_profile(profile):
        return ref
    return DYNAMIC_GLOBAL_INDICES[profile][ref]


def _white_index_for(profile: int) -> int:
    # Entry 0 is white in every fixed profile, and Dynamic Global 512 index 0
    # is white too, so this holds for both kinds.
    return 0


def _local_bits(colour_count: int) -> int:
    return 0 if colour_count <= 1 else _bit_length(colour_count - 1)


def _geometry_bits(size: int) -> int:
    return 0 if size <= 1 else _bit_length(size - 1)


def _validate_dimensions(width: int, height: int) -> None:
    if not (_MIN_SIZE <= width <= _MAX_SIZE and _MIN_SIZE <= height <= _MAX_SIZE):
        raise InvalidPayload(f"Image size must be {_MIN_SIZE}..{_MAX_SIZE} in both axes")


def _algorithm_from_id(value: int) -> int:
    if not 0 <= value < len(ALGORITHM_NAMES):
        raise InvalidPayload(f"Unknown MCOimg v3 algorithm {value}")
    return value


def _container_from_id(value: int) -> int:
    if not 0 <= value < len(CONTAINER_NAMES):
        raise InvalidPayload(f"Unknown MCOimg v3 container {value}")
    return value


def _scan_from_id(value: int) -> int:
    if not 0 <= value < len(SCAN_NAMES):
        raise InvalidPayload(f"Unknown MCOimg v3 scan {value}")
    return value


def _profile_from_id(value: int) -> int:
    if not 0 <= value < len(PROFILE_NAMES):
        raise InvalidPayload(f"Unknown MCOimg v3 profile {value}")
    return value


def _top_level_algorithm(container: int, context: int) -> int:
    if container in (CONTAINER_BLOCK, CONTAINER_COMPACT_BLOCK,
                     CONTAINER_BOUNDS_BLOCK, CONTAINER_COMPACT_BOUNDS_BLOCK):
        return _algorithm_from_id(context)
    return ALG_RAW_GLOBAL


def _can_use_compact_block_header(algorithm: int) -> bool:
    return algorithm in (ALG_RAW_GLOBAL, ALG_RAW_LOCAL, ALG_BICOLOR_MASK)


def _block_algorithm_uses_background_ref(algorithm: int) -> bool:
    return algorithm in (ALG_COMPACT_SPARSE, ALG_VARUINT_SPARSE, ALG_BICOLOR_MASK)


def _validate_top_level_scan(container: int, algorithm: int, scan: int) -> None:
    if container in (CONTAINER_COMPACT_BLOCK, CONTAINER_REGIONS,
                     CONTAINER_COMPACT_REGIONS_STREAM, CONTAINER_SOLID_BACKGROUND,
                     CONTAINER_SOLID_RECTS):
        requires_horizontal = True
    elif container == CONTAINER_COMPACT_BOUNDS_BLOCK:
        requires_horizontal = _can_use_compact_block_header(algorithm)
    else:
        requires_horizontal = False
    if requires_horizontal and scan != SCAN_H:
        raise InvalidPayload(
            f"{CONTAINER_NAMES[container]} requires horizontal top-level scan"
        )
    if algorithm == ALG_QUADTREE and scan != SCAN_H:
        raise InvalidPayload("Quadtree requires horizontal scan")


def _validate_implicit_white_background(
    container: int, algorithm: int, implicit_white: bool
) -> None:
    if not implicit_white:
        return
    if container in (CONTAINER_BLOCK, CONTAINER_COMPACT_BLOCK):
        allowed = _block_algorithm_uses_background_ref(algorithm)
    else:
        allowed = True
    if not allowed:
        raise InvalidPayload("Implicit white background is not valid for this container")


# --- bit reader -----------------------------------------------------------


class BitReader:
    """LSB-first bit reader over a byte string."""

    __slots__ = ("bytes", "byte_index", "bit_offset")

    def __init__(self, data: bytes, byte_index: int = 0) -> None:
        self.bytes = data
        self.byte_index = byte_index
        self.bit_offset = 0

    def read_bits(self, bits: int) -> int:
        if bits < 0 or bits > 32:
            raise InvalidPayload("Invalid bit length")
        result = 0
        shift = 0
        remaining = bits
        while remaining > 0:
            if self.byte_index >= len(self.bytes):
                raise InvalidPayload("Unexpected end of bits")
            available = 8 - self.bit_offset
            take = min(available, remaining)
            mask = (1 << take) - 1
            result |= ((self.bytes[self.byte_index] >> self.bit_offset) & mask) << shift
            self.bit_offset += take
            if self.bit_offset == 8:
                self.byte_index += 1
                self.bit_offset = 0
            shift += take
            remaining -= take
        return result

    def read_bit_varuint(self) -> int:
        result = 0
        factor = 1
        for _ in range(5):
            byte = self.read_bits(8)
            result += (byte & 0x7F) * factor
            if not byte & 0x80:
                return result
            factor *= 128
        raise InvalidPayload("Varuint is too long")

    def read_range_compact_uint(self, max_value: int) -> int:
        if max_value < 0:
            raise InvalidPayload("Invalid range compact uint limit")
        value = (self.read_bits(_bit_length(max_value)) if max_value <= 7
                 else self.read_compact_uint())
        if value > max_value:
            raise InvalidPayload("Range compact uint exceeds limit")
        return value

    def read_bounded_compact_uint(self, max_value: int) -> int:
        if max_value < 0:
            raise InvalidPayload("Invalid bounded compact uint limit")
        if max_value <= 7:
            return self.read_bits(_bit_length(max_value))
        if self.read_bits(1) == 0:
            value = self.read_bits(2)
        elif self.read_bits(1) == 0:
            value = self.read_bits(4) + 4
        elif self.read_bits(1) == 0:
            value = self.read_bits(8) + 20
        else:
            if max_value < 276:
                raise InvalidPayload("Invalid bounded compact uint escape")
            value = self.read_bits(_bit_length(max_value - 276)) + 276
        if value > max_value:
            raise InvalidPayload("Bounded compact uint exceeds limit")
        return value

    def read_compact_uint(self) -> int:
        if self.read_bits(1) == 0:
            return self.read_bits(2)
        if self.read_bits(1) == 0:
            return self.read_bits(4) + 4
        if self.read_bits(1) == 0:
            return self.read_bits(8) + 20
        return self.read_bit_varuint()

    def read_signed_compact_int(self) -> int:
        encoded = self.read_compact_uint()
        return encoded // 2 if encoded % 2 == 0 else -((encoded + 1) // 2)

    def finish(self) -> None:
        """Assert the payload ended exactly here, with zero padding."""
        if self.bit_offset != 0:
            unused_mask = (0xFF << self.bit_offset) & 0xFF
            if self.bytes[self.byte_index] & unused_mask:
                raise InvalidPayload("Non-zero padding bits")
            self.byte_index += 1
            self.bit_offset = 0
        if self.byte_index != len(self.bytes):
            raise InvalidPayload("Trailing payload bytes")


# --- preamble -------------------------------------------------------------


def _read_dimensions(reader: BitReader) -> tuple[int, int]:
    mode = reader.read_bits(2)
    if mode == 0:  # square, up to 64
        width = reader.read_bits(6) + 1
        height = width
    elif mode == 1:  # non-square, up to 32x32
        width = reader.read_bits(5) + 1
        height = reader.read_bits(5) + 1
        if width == height:
            raise InvalidPayload("Non-canonical small square dimensions")
    elif mode == 2:  # rectangle, up to 64x64
        width = reader.read_bits(6) + 1
        height = reader.read_bits(6) + 1
        if width == height or (width <= 32 and height <= 32):
            raise InvalidPayload("Non-canonical medium dimensions")
    else:  # extended, up to 256
        general_rectangle = reader.read_bits(1) != 0
        if not general_rectangle:
            width = reader.read_bits(8) + 1
            height = width
            if width <= 64:
                raise InvalidPayload("Non-canonical extended square dimensions")
        else:
            width = reader.read_bits(8) + 1
            height = reader.read_bits(8) + 1
            if width == height or (width <= 64 and height <= 64):
                raise InvalidPayload("Non-canonical extended dimensions")
    _validate_dimensions(width, height)
    return width, height


def _read_colour_ref(reader: BitReader, profile: int) -> int:
    return _global_index_for_profile_ref(profile, reader.read_bits(_global_bits(profile)))


def _read_background_ref(reader: BitReader, profile: int, implicit_white: bool) -> int:
    if implicit_white:
        return _white_index_for(profile)
    return _read_colour_ref(reader, profile)


def _read_contextual_colour_ref(reader: BitReader, profile: int, context: int) -> int:
    total_bits = _global_bits(profile)
    low_bits = min(total_bits, 5)
    low_mask = (1 << low_bits) - 1
    if context & ~low_mask:
        raise InvalidPayload("Solid background colour context is out of range")
    remaining_bits = total_bits - low_bits
    colour_ref = (context | (reader.read_bits(remaining_bits) << low_bits)
                  if remaining_bits > 0 else context)
    return _global_index_for_profile_ref(profile, colour_ref)


def _read_solid_background_colour(
    reader: BitReader, profile: int, context: int, implicit_white: bool
) -> int:
    if implicit_white:
        if context != 0:
            raise InvalidPayload("Implicit white solid background must use zero context")
        return _white_index_for(profile)
    return _read_contextual_colour_ref(reader, profile, context)


# --- local palettes -------------------------------------------------------


def _read_local_palette_prefix(reader: BitReader, profile: int) -> tuple[Optional[int], Optional[int]]:
    """Returns (length, descriptor); exactly one is not None."""
    size = _palette_size(profile)
    if size <= _LOCAL_PALETTE_SMALL_LENGTH_LIMIT:
        if reader.read_bits(1) != 0:
            return None, reader.read_bits(_LOCAL_PALETTE_DESCRIPTOR_BITS)
        return reader.read_bits(_global_bits(profile)) + 1, None
    if reader.read_bits(1) == 0:
        return reader.read_bits(6) + 1, None
    if reader.read_bits(1) == 0:
        return reader.read_bits(6) + 65, None
    if reader.read_bits(1) == 0:
        length = reader.read_bits(8) + 129
        if length > size:
            raise InvalidPayload("Invalid local palette size")
        return length, None
    if reader.read_bits(1) == 0:
        length = reader.read_bits(7) + 385
        if length > size:
            raise InvalidPayload("Invalid local palette size")
        return length, None
    return None, reader.read_bits(_LOCAL_PALETTE_DESCRIPTOR_BITS)


def _read_local_palette_length(reader: BitReader, profile: int) -> int:
    size = _palette_size(profile)
    if size <= _LOCAL_PALETTE_SMALL_LENGTH_LIMIT:
        return reader.read_bits(_global_bits(profile)) + 1
    if reader.read_bits(1) == 0:
        return reader.read_bits(6) + 1
    if reader.read_bits(1) == 0:
        return reader.read_bits(6) + 65
    if size <= _LOCAL_PALETTE_MEDIUM_LENGTH_LIMIT:
        raise InvalidPayload("Invalid local palette length prefix")
    length = reader.read_bits(_bit_length(size - 129)) + 129
    if length > size:
        raise InvalidPayload("Invalid local palette size")
    return length


def _read_local_palette_bitmap_descriptor(reader: BitReader, profile: int) -> list[int]:
    return [ref for ref in range(_palette_size(profile)) if reader.read_bits(1) != 0]


def _read_local_palette_sorted_delta_descriptor(reader: BitReader, profile: int) -> list[int]:
    count = _read_local_palette_length(reader, profile)
    if count <= 0 or count > _palette_size(profile):
        raise InvalidPayload("Invalid sorted local palette size")
    refs = [reader.read_bits(_global_bits(profile))]
    while len(refs) < count:
        refs.append(refs[-1] + reader.read_compact_uint() + 1)
    return refs


def _read_local_palette_range_runs_descriptor(reader: BitReader, profile: int) -> list[int]:
    size = _palette_size(profile)
    run_count = reader.read_range_compact_uint(size - 1) + 1
    if run_count <= 0 or run_count > size:
        raise InvalidPayload("Invalid local palette range count")
    refs: list[int] = []
    previous_end = -1
    for _ in range(run_count):
        start = reader.read_bits(_global_bits(profile))
        length = reader.read_compact_uint() + 1
        end = start + length - 1
        if start <= previous_end or end >= size or len(refs) + length > size:
            raise InvalidPayload("Invalid local palette range")
        refs.extend(range(start, start + length))
        previous_end = end
    return refs


def _read_local_palette_bank_bitmaps_descriptor(reader: BitReader, profile: int) -> list[int]:
    if profile != PROFILE_DYNAMIC512:
        raise InvalidPayload("Bank bitmap descriptor requires dynamicGlobal512")
    bank_mask = reader.read_bits(8)
    if bank_mask == 0:
        raise InvalidPayload("Empty bank bitmap palette")
    refs: list[int] = []
    for bank in range(8):
        if not bank_mask & (1 << bank):
            continue
        before = len(refs)
        for offset in range(64):
            if reader.read_bits(1) != 0:
                refs.append((bank << 6) | offset)
        if len(refs) == before:
            raise InvalidPayload("Bank bitmap palette contains an empty bank")
    return refs


def _read_local_palette_ordered_banked_descriptor(reader: BitReader, profile: int) -> list[int]:
    if profile != PROFILE_DYNAMIC512:
        raise InvalidPayload("Ordered banked descriptor requires dynamicGlobal512")
    count = _read_local_palette_length(reader, profile)
    multiple_banks = reader.read_bits(1) != 0
    if not multiple_banks:
        if count > 64:
            raise InvalidPayload("Single-bank palette contains too many colours")
        bank = reader.read_bits(3)
        return [(bank << 6) | reader.read_bits(6) for _ in range(count)]
    bank_mask = reader.read_bits(8)
    bank_total = bin(bank_mask).count("1")
    if bank_total <= 1:
        raise InvalidPayload("Invalid ordered banked palette mask")
    if count > bank_total * 64:
        raise InvalidPayload("Ordered banked palette contains too many colours")
    banks = [bank for bank in range(8) if bank_mask & (1 << bank)]
    bank_bits = _bit_length(bank_total - 1)
    refs: list[int] = []
    used: set[int] = set()
    for _ in range(count):
        bank_index = reader.read_bits(bank_bits)
        if bank_index >= len(banks):
            raise InvalidPayload("Invalid ordered banked palette bank index")
        used.add(bank_index)
        refs.append((banks[bank_index] << 6) | reader.read_bits(6))
    if len(used) != bank_total:
        raise InvalidPayload("Ordered banked palette contains an unused bank")
    return refs


def _read_local_palette_bank_descriptor(reader: BitReader, profile: int) -> list[int]:
    if profile != PROFILE_DYNAMIC512:
        raise InvalidPayload("Bank palette descriptor requires dynamicGlobal512")
    subtype = reader.read_bits(1)
    if subtype == _BANK_DESC_BITMAPS:
        return _read_local_palette_bank_bitmaps_descriptor(reader, profile)
    if subtype == _BANK_DESC_ORDERED_8X64:
        return _read_local_palette_ordered_banked_descriptor(reader, profile)
    raise InvalidPayload("Unknown bank palette descriptor")


def _read_local_palette_descriptor_body(
    reader: BitReader, profile: int, descriptor: int
) -> list[int]:
    if descriptor == _DESC_BITMAP:
        refs = _read_local_palette_bitmap_descriptor(reader, profile)
    elif descriptor == _DESC_SORTED_DELTA:
        refs = _read_local_palette_sorted_delta_descriptor(reader, profile)
    elif descriptor == _DESC_RANGE_RUNS:
        refs = _read_local_palette_range_runs_descriptor(reader, profile)
    elif descriptor == _DESC_BANK_BITMAPS:
        refs = _read_local_palette_bank_descriptor(reader, profile)
    else:
        raise InvalidPayload("Unknown local palette descriptor")

    size = _palette_size(profile)
    if not refs or len(refs) > size:
        raise InvalidPayload("Invalid compact local palette size")
    colours: list[int] = []
    seen: set[int] = set()
    for ref in refs:
        if ref < 0 or ref >= size or ref in seen:
            raise InvalidPayload("Invalid compact local palette")
        seen.add(ref)
        colours.append(_global_index_for_profile_ref(profile, ref))
    return colours


def _read_local_palette(reader: BitReader, profile: int) -> list[int]:
    length, descriptor = _read_local_palette_prefix(reader, profile)
    if descriptor is not None:
        return _read_local_palette_descriptor_body(reader, profile, descriptor)
    colours: list[int] = []
    seen: set[int] = set()
    assert length is not None
    for _ in range(length):
        colour = _read_colour_ref(reader, profile)
        if colour in seen:
            raise InvalidPayload("Duplicate local colour")
        seen.add(colour)
        colours.append(colour)
    return colours


# --- geometry and scan ----------------------------------------------------


@dataclass(frozen=True)
class _Bounds:
    x: int
    y: int
    width: int
    height: int


def _read_region_geometry(
    reader: BitReader, image_width: int, image_height: int, compact_geometry: bool
) -> _Bounds:
    x_bits = _geometry_bits(image_width) if compact_geometry else 8
    y_bits = _geometry_bits(image_height) if compact_geometry else 8
    x = reader.read_bits(x_bits)
    y = reader.read_bits(y_bits)
    if x >= image_width or y >= image_height:
        raise InvalidPayload("Invalid v3 region origin")
    width_bits = _geometry_bits(image_width - x) if compact_geometry else x_bits
    height_bits = _geometry_bits(image_height - y) if compact_geometry else y_bits
    width = reader.read_bits(width_bits) + 1
    height = reader.read_bits(height_bits) + 1
    if x + width > image_width or y + height > image_height:
        raise InvalidPayload("Invalid v3 region")
    return _Bounds(x, y, width, height)


def _read_delta_region_geometry(
    reader: BitReader, previous: _Bounds, image_width: int, image_height: int
) -> _Bounds:
    bounds = _Bounds(
        previous.x + reader.read_signed_compact_int(),
        previous.y + reader.read_signed_compact_int(),
        previous.width + reader.read_signed_compact_int(),
        previous.height + reader.read_signed_compact_int(),
    )
    if (bounds.x < 0 or bounds.y < 0 or bounds.width <= 0 or bounds.height <= 0
            or bounds.x + bounds.width > image_width
            or bounds.y + bounds.height > image_height):
        raise InvalidPayload("Invalid v3 delta region")
    return bounds


def _row_length_for_scan(scan: int, width: int, height: int) -> int:
    return width if scan in (SCAN_H, SCAN_S) else height


def _from_scan_order(linear: Sequence[int], width: int, height: int, scan: int) -> list[int]:
    if len(linear) != width * height:
        raise InvalidPayload("Decoded pixel count does not match dimensions")
    if scan == SCAN_H:
        return list(linear)
    result = [0] * (width * height)
    index = 0
    if scan == SCAN_V:
        for x in range(width):
            for y in range(height):
                result[y * width + x] = linear[index]
                index += 1
    elif scan == SCAN_S:
        for y in range(height):
            columns = range(width) if y % 2 == 0 else range(width - 1, -1, -1)
            for x in columns:
                result[y * width + x] = linear[index]
                index += 1
    elif scan == SCAN_SV:
        for x in range(width):
            rows = range(height) if x % 2 == 0 else range(height - 1, -1, -1)
            for y in rows:
                result[y * width + x] = linear[index]
                index += 1
    else:
        raise InvalidPayload(f"Unknown scan mode {scan}")
    return result


# --- block algorithms -----------------------------------------------------


def _read_quadtree_node(
    reader: BitReader, pixels: list[int], stride: int, x: int, y: int,
    width: int, height: int, palette: Sequence[int], bits: int,
) -> None:
    if reader.read_bits(1) != 0:
        colour_index = reader.read_bits(bits)
        if colour_index >= len(palette):
            raise InvalidPayload("Quadtree colour index out of range")
        colour = palette[colour_index]
        for dy in range(height):
            row_start = (y + dy) * stride + x
            for dx in range(width):
                pixels[row_start + dx] = colour
        return
    if width == 1 and height == 1:
        raise InvalidPayload("Quadtree splits a single pixel")
    if width == 1:
        top = height // 2
        _read_quadtree_node(reader, pixels, stride, x, y, width, top, palette, bits)
        _read_quadtree_node(reader, pixels, stride, x, y + top, width, height - top, palette, bits)
        return
    if height == 1:
        left = width // 2
        _read_quadtree_node(reader, pixels, stride, x, y, left, height, palette, bits)
        _read_quadtree_node(reader, pixels, stride, x + left, y, width - left, height, palette, bits)
        return
    left = width // 2
    top = height // 2
    _read_quadtree_node(reader, pixels, stride, x, y, left, top, palette, bits)
    _read_quadtree_node(reader, pixels, stride, x + left, y, width - left, top, palette, bits)
    _read_quadtree_node(reader, pixels, stride, x, y + top, left, height - top, palette, bits)
    _read_quadtree_node(reader, pixels, stride, x + left, y + top, width - left,
                        height - top, palette, bits)


def _read_short_bitplane_run_length(reader: BitReader, remaining: int) -> int:
    if remaining <= 0:
        raise InvalidPayload("Invalid remaining bitplane run length")
    if reader.read_bits(1) == 0:
        return 1
    if remaining < 2:
        raise InvalidPayload("Bitplane run exceeds remaining pixels")
    if reader.read_bits(1) == 0:
        return 2
    if remaining < 3:
        raise InvalidPayload("Bitplane run exceeds remaining pixels")
    if reader.read_bits(1) == 0:
        return 3
    if remaining < 4:
        raise InvalidPayload("Bitplane run exceeds remaining pixels")
    return reader.read_range_compact_uint(remaining - 4) + 4


def _read_adaptive_bitplane_runs(
    reader: BitReader, pixels: list[int], bit: int, pixel_count: int, short_lengths: bool
) -> None:
    value = reader.read_bits(1)
    position = 0
    while position < pixel_count:
        if short_lengths:
            length = _read_short_bitplane_run_length(reader, pixel_count - position)
        else:
            length = reader.read_range_compact_uint(pixel_count - position - 1) + 1
        if length <= 0 or position + length > pixel_count:
            raise InvalidPayload("Adaptive bitplane RLE exceeds pixel count")
        if value != 0:
            for i in range(position, position + length):
                pixels[i] |= 1 << bit
        position += length
        value ^= 1


def _read_sparse_bitplane(
    reader: BitReader, pixels: list[int], bit: int, pixel_count: int, minority_bit: int
) -> None:
    count = reader.read_range_compact_uint(pixel_count - 1) + 1
    if count > pixel_count:
        raise InvalidPayload("Sparse bitplane count exceeds pixel count")
    previous = -1
    for i in range(count):
        remaining_positions = count - i - 1
        max_gap = pixel_count - previous - remaining_positions - 2
        gap = reader.read_range_compact_uint(max_gap)
        position = previous + gap + 1
        if position <= previous or position >= pixel_count:
            raise InvalidPayload("Sparse bitplane position out of range")
        if minority_bit == 0:
            pixels[position] &= ~(1 << bit)
        else:
            pixels[position] |= 1 << bit
        previous = position


def _map_local_pixels(
    local: Sequence[int], palette: Sequence[int],
    label: str = "Shared palette colour index out of range",
) -> list[int]:
    result = []
    for index in local:
        if index >= len(palette):
            raise InvalidPayload(label)
        result.append(palette[index])
    return result


def _decode_adaptive_bitplanes_body(
    reader: BitReader, pixel_count: int, palette: Sequence[int]
) -> list[int]:
    bits = _local_bits(len(palette))
    local = [0] * pixel_count
    for bit in range(bits):
        if reader.read_bits(1) == 0:
            for i in range(pixel_count):
                local[i] |= reader.read_bits(1) << bit
            continue
        if reader.read_bits(1) == 0:
            _read_adaptive_bitplane_runs(reader, local, bit, pixel_count, False)
            continue
        if reader.read_bits(1) == 0:
            _read_adaptive_bitplane_runs(reader, local, bit, pixel_count, True)
            continue
        mode = reader.read_bits(2)
        if mode == 0:
            pass
        elif mode == 1:
            for i in range(pixel_count):
                local[i] |= 1 << bit
        elif mode == 2:
            _read_sparse_bitplane(reader, local, bit, pixel_count, 1)
        else:
            for i in range(pixel_count):
                local[i] |= 1 << bit
            _read_sparse_bitplane(reader, local, bit, pixel_count, 0)
    return _map_local_pixels(local, palette, "Adaptive bitplane colour index out of range")


def _decode_bitplanes_body(
    reader: BitReader, count: int, palette: Sequence[int]
) -> list[int]:
    bits = _local_bits(len(palette))
    local = [0] * count
    for bit in range(bits):
        if reader.read_bits(1) == 0:
            for i in range(count):
                local[i] |= reader.read_bits(1) << bit
            continue
        value = reader.read_bits(1)
        position = 0
        while position < count:
            length = reader.read_range_compact_uint(count - position - 1) + 1
            if position + length > count:
                raise InvalidPayload("Bitplane RLE exceeds pixel count")
            if value != 0:
                for i in range(position, position + length):
                    local[i] |= 1 << bit
            position += length
            value ^= 1
    return _map_local_pixels(local, palette, "Bitplane colour index out of range")


# --- row delta ------------------------------------------------------------


def _read_compact_row_delta_predictor(reader: BitReader) -> int:
    if reader.read_bits(1) == 0:
        return _PREDICTOR_SAME
    return _PREDICTOR_LEFT if reader.read_bits(1) == 0 else _PREDICTOR_RIGHT


def _predicted_value(
    values: list[int], row_length: int, row: int, x: int,
    predictor: int, use_virtual_base_row: bool,
) -> int:
    if row == 0 and use_virtual_base_row:
        return 0
    previous_start = (row - 1) * row_length
    if predictor == _PREDICTOR_LEFT:
        return values[previous_start + (row_length - 1 if x == 0 else x - 1)]
    if predictor == _PREDICTOR_RIGHT:
        return values[previous_start + (0 if x + 1 == row_length else x + 1)]
    return values[previous_start + x]


def _copy_predicted_row(
    values: list[int], row_start: int, row_length: int, row: int,
    predictor: int, use_virtual_base_row: bool,
) -> None:
    for x in range(row_length):
        values[row_start + x] = _predicted_value(
            values, row_length, row, x, predictor, use_virtual_base_row
        )


def _read_row_delta_value(reader: BitReader, value_bits: int, max_value: int) -> int:
    value = reader.read_bits(value_bits)
    if value > max_value:
        raise InvalidPayload("Row-delta value out of range")
    return value


def _read_row_delta_predictor(
    reader: BitReader, row: int, use_virtual_base_row: bool, allow_shift_predictors: bool
) -> int:
    if not allow_shift_predictors:
        return _PREDICTOR_SAME
    predictor = _read_compact_row_delta_predictor(reader)
    if row == 0 and use_virtual_base_row and predictor != _PREDICTOR_SAME:
        raise InvalidPayload("Shifted row-delta predictor cannot use virtual row")
    return predictor


def _read_row_delta_mask(
    reader: BitReader, result: list[int], row_start: int, row_length: int,
    value_bits: int, max_value: int, same_scalar: bool,
) -> None:
    positions = [x for x in range(row_length) if reader.read_bits(1) != 0]
    if not positions:
        raise InvalidPayload("Empty row-delta mask")
    if same_scalar:
        value = _read_row_delta_value(reader, value_bits, max_value)
        for x in positions:
            result[row_start + x] = value
    else:
        for x in positions:
            result[row_start + x] = _read_row_delta_value(reader, value_bits, max_value)


def _read_row_delta_segments(
    reader: BitReader, result: list[int], row_start: int, row_length: int,
    value_bits: int, max_value: int,
) -> None:
    position_bits = _bit_length(row_length - 1)
    segment_count = reader.read_bits(position_bits) + 1
    previous_end = -1
    for _ in range(segment_count):
        start = reader.read_bits(position_bits)
        length = reader.read_bits(position_bits) + 1
        if start <= previous_end or start + length > row_length:
            raise InvalidPayload("Invalid row-delta segment")
        for x in range(start, start + length):
            result[row_start + x] = _read_row_delta_value(reader, value_bits, max_value)
        previous_end = start + length - 1


def _read_row_delta_body(
    reader: BitReader, count: int, row_length: int, value_bits: int, max_value: int
) -> list[int]:
    if row_length <= 0 or count % row_length != 0:
        raise InvalidPayload("Invalid row-delta geometry")
    if count == 0:
        return []
    use_virtual_base_row = reader.read_bits(1) != 0
    allow_shift_predictors = reader.read_bits(1) != 0
    result = [0] * count
    if not use_virtual_base_row:
        for x in range(row_length):
            result[x] = _read_row_delta_value(reader, value_bits, max_value)
    row_count = count // row_length
    row = 0 if use_virtual_base_row else 1
    while row < row_count:
        row_start = row * row_length
        op = reader.read_bits(_ROW_DELTA_OP_BITS)
        if op == _ROW_DELTA_OP_RAW:
            for x in range(row_length):
                result[row_start + x] = _read_row_delta_value(reader, value_bits, max_value)
            row += 1
            continue
        if op == _ROW_DELTA_OP_REPEAT:
            _copy_predicted_row(result, row_start, row_length, row,
                                _PREDICTOR_SAME, use_virtual_base_row)
            row += 1
            continue
        if op == _ROW_DELTA_OP_INDEXED:
            predictor = _read_row_delta_predictor(
                reader, row, use_virtual_base_row, allow_shift_predictors
            )
            _copy_predicted_row(result, row_start, row_length, row,
                                predictor, use_virtual_base_row)
            change_count = reader.read_bits(_bit_length(row_length))
            if change_count > row_length:
                raise InvalidPayload("Row-delta change count exceeds row length")
            position_bits = _bit_length(row_length - 1)
            previous_x = -1
            for _ in range(change_count):
                x = reader.read_bits(position_bits)
                if x >= row_length or x <= previous_x:
                    raise InvalidPayload("Invalid row-delta change position")
                result[row_start + x] = _read_row_delta_value(reader, value_bits, max_value)
                previous_x = x
            row += 1
            continue
        if op != _ROW_DELTA_OP_EXTENDED:
            raise InvalidPayload("Unknown row-delta row op")

        extended_op = reader.read_bits(_ROW_DELTA_EXTENDED_BITS)
        if extended_op == _ROW_DELTA_EXTENDED_REPEAT_RUN:
            if row + 2 > row_count:
                raise InvalidPayload("Invalid row-delta repeat run")
            repeat_count = reader.read_range_compact_uint(row_count - row - 2) + 2
            for repeat in range(repeat_count):
                repeat_row = row + repeat
                _copy_predicted_row(result, repeat_row * row_length, row_length,
                                    repeat_row, _PREDICTOR_SAME, use_virtual_base_row)
            row += repeat_count
            continue
        predictor = _read_row_delta_predictor(
            reader, row, use_virtual_base_row, allow_shift_predictors
        )
        _copy_predicted_row(result, row_start, row_length, row, predictor, use_virtual_base_row)
        if extended_op == _ROW_DELTA_EXTENDED_MASK:
            _read_row_delta_mask(reader, result, row_start, row_length,
                                 value_bits, max_value, False)
        elif extended_op == _ROW_DELTA_EXTENDED_SEGMENTS:
            _read_row_delta_segments(reader, result, row_start, row_length,
                                     value_bits, max_value)
        elif extended_op == _ROW_DELTA_EXTENDED_SAME_SCALAR_MASK:
            _read_row_delta_mask(reader, result, row_start, row_length,
                                 value_bits, max_value, True)
        else:
            raise InvalidPayload("Unknown row-delta extended op")
        row += 1
    return result


def _grayscale_delta_from_code(code: int) -> int:
    if code <= 0:
        raise InvalidPayload("Invalid grayscale delta")
    return (code + 1) // 2 if code % 2 else -(code // 2)


def _read_compact_row_delta_value(
    reader: BitReader, values: list[int], row_length: int, row: int, x: int,
    value_bits: int, predictor: int, use_virtual_base_row: bool,
    use_residual: bool, max_value: int,
) -> int:
    if use_residual:
        value = (_predicted_value(values, row_length, row, x, predictor, use_virtual_base_row)
                 + _grayscale_delta_from_code(reader.read_compact_uint() + 1))
    else:
        value = reader.read_bits(value_bits)
    if value < 0 or value > max_value:
        raise InvalidPayload("Compact row-delta value out of range")
    return value


def _read_compact_change_positions(reader: BitReader, count: int, row_length: int) -> list[int]:
    positions: list[int] = []
    previous_x = -1
    for i in range(count):
        remaining_positions = count - i - 1
        max_gap = row_length - previous_x - remaining_positions - 2
        x = previous_x + 1 + reader.read_range_compact_uint(max_gap)
        if x >= row_length:
            raise InvalidPayload("Compact row-delta position out of range")
        positions.append(x)
        previous_x = x
    return positions


def _read_compact_row_delta_body(
    reader: BitReader, count: int, row_length: int, value_bits: int,
    direct_grayscale: bool, max_value: int,
) -> list[int]:
    if row_length <= 0 or count % row_length != 0:
        raise InvalidPayload("Invalid compact row-delta geometry")
    use_virtual_base_row = reader.read_bits(1) != 0
    result = [0] * count
    if not use_virtual_base_row:
        for x in range(row_length):
            value = reader.read_bits(value_bits)
            if value > max_value:
                raise InvalidPayload("Compact row-delta first row value out of range")
            result[x] = value
    row_count = count // row_length
    row = 0 if use_virtual_base_row else 1
    while row < row_count:
        row_start = row * row_length
        op = reader.read_bits(_COMPACT_ROW_DELTA_OP_BITS)
        if op in (_CRD_OP_REPEAT, _CRD_OP_REPEAT_RUN):
            if op == _CRD_OP_REPEAT:
                repeat_count = 1
            else:
                repeat_count = reader.read_range_compact_uint(row_count - row - 2) + 2
            if row + repeat_count > row_count:
                raise InvalidPayload("Compact row-delta repeat exceeds row count")
            for repeat in range(repeat_count):
                repeat_row = row + repeat
                _copy_predicted_row(result, repeat_row * row_length, row_length,
                                    repeat_row, _PREDICTOR_SAME, use_virtual_base_row)
            row += repeat_count
            continue
        if op == _CRD_OP_RAW:
            for x in range(row_length):
                value = reader.read_bits(value_bits)
                if value > max_value:
                    raise InvalidPayload("Compact row-delta raw value out of range")
                result[row_start + x] = value
            row += 1
            continue

        predictor = _read_compact_row_delta_predictor(reader)
        if row == 0 and use_virtual_base_row and predictor != _PREDICTOR_SAME:
            raise InvalidPayload("Shifted compact predictor cannot use virtual row")
        _copy_predicted_row(result, row_start, row_length, row, predictor, use_virtual_base_row)
        if op == _CRD_OP_PREDICTED:
            row += 1
            continue

        use_residual = direct_grayscale and reader.read_bits(1) != 0
        if op in (_CRD_OP_INDEXED, _CRD_OP_SAME_SCALAR):
            change_count = reader.read_range_compact_uint(row_length - 1) + 1
            if change_count > row_length:
                raise InvalidPayload("Compact row-delta change count exceeds row length")
            positions = _read_compact_change_positions(reader, change_count, row_length)
            if op == _CRD_OP_SAME_SCALAR:
                value = _read_compact_row_delta_value(
                    reader, result, row_length, row, positions[0], value_bits,
                    predictor, use_virtual_base_row, use_residual, max_value,
                )
                for x in positions:
                    result[row_start + x] = value
            else:
                for x in positions:
                    result[row_start + x] = _read_compact_row_delta_value(
                        reader, result, row_length, row, x, value_bits,
                        predictor, use_virtual_base_row, use_residual, max_value,
                    )
            row += 1
            continue

        if op in (_CRD_OP_SEGMENTS, _CRD_OP_TRIMMED_MASK):
            positions = []
            if op == _CRD_OP_SEGMENTS:
                segment_count = reader.read_range_compact_uint(row_length - 1) + 1
                if segment_count > row_length:
                    raise InvalidPayload(
                        "Compact row-delta segment count exceeds row length"
                    )
                previous_end = 0
                for i in range(segment_count):
                    remaining_segments = segment_count - i - 1
                    max_gap = row_length - previous_end - remaining_segments - 1
                    gap = reader.read_range_compact_uint(max_gap)
                    start = previous_end + gap
                    max_length = row_length - start - remaining_segments
                    length = reader.read_range_compact_uint(max_length - 1) + 1
                    if start < previous_end or start + length > row_length:
                        raise InvalidPayload("Invalid compact row-delta segment")
                    positions.extend(range(start, start + length))
                    previous_end = start + length
            else:
                start = reader.read_range_compact_uint(row_length - 1)
                span = reader.read_range_compact_uint(row_length - start - 1) + 1
                if start + span > row_length:
                    raise InvalidPayload("Invalid compact row-delta mask bounds")
                for offset in range(span):
                    if reader.read_bits(1) != 0:
                        positions.append(start + offset)
                if not positions:
                    raise InvalidPayload("Empty compact row-delta mask")
            for x in positions:
                result[row_start + x] = _read_compact_row_delta_value(
                    reader, result, row_length, row, x, value_bits,
                    predictor, use_virtual_base_row, use_residual, max_value,
                )
            row += 1
            continue

        raise InvalidPayload("Unsupported compact row-delta op")
    return result


def _read_row_repeat(reader: BitReader, count: int, row_length: int, bits: int) -> list[int]:
    if row_length <= 0 or count % row_length != 0:
        raise InvalidPayload("Invalid row-repeat geometry")
    result = [0] * count
    for x in range(row_length):
        result[x] = reader.read_bits(bits)
    for row in range(1, count // row_length):
        row_start = row * row_length
        previous_start = row_start - row_length
        if reader.read_bits(1) != 0:
            result[row_start:row_start + row_length] = \
                result[previous_start:previous_start + row_length]
        else:
            for x in range(row_length):
                result[row_start + x] = reader.read_bits(bits)
    return result


# --- containers -----------------------------------------------------------


def _decode_block_body(
    reader: BitReader, width: int, height: int, profile: int, algorithm: int,
    scan: int, implicit_white: bool, inherited_background: Optional[int] = None,
) -> list[int]:
    count = width * height

    if algorithm == ALG_RAW_GLOBAL:
        return [_read_colour_ref(reader, profile) for _ in range(count)]

    if algorithm == ALG_RAW_LOCAL:
        palette = _read_local_palette(reader, profile)
        bits = _local_bits(len(palette))
        result = []
        for _ in range(count):
            index = reader.read_bits(bits)
            if index >= len(palette):
                raise InvalidPayload("Local colour index out of range")
            result.append(palette[index])
        return result

    if algorithm in (ALG_VARUINT_RLE, ALG_COMPACT_RLE):
        palette = _read_local_palette(reader, profile)
        bits = _local_bits(len(palette))
        result = []
        while len(result) < count:
            colour_index = reader.read_bits(bits)
            if colour_index >= len(palette):
                raise InvalidPayload(
                    "Varuint RLE colour index out of range"
                    if algorithm == ALG_VARUINT_RLE
                    else "Compact RLE colour index out of range"
                )
            length = (reader.read_bit_varuint() if algorithm == ALG_VARUINT_RLE
                      else reader.read_bounded_compact_uint(count - len(result) - 1) + 1)
            if length <= 0 or len(result) + length > count:
                raise InvalidPayload("Invalid RLE length")
            result.extend([palette[colour_index]] * length)
        return result

    if algorithm == ALG_LZ_PIXELS:
        palette = _read_local_palette(reader, profile)
        bits = _local_bits(len(palette))
        result: list[int] = []
        while len(result) < count:
            if reader.read_bits(1) != 0:
                remaining = count - len(result)
                if not result or remaining < _MIN_LZ_MATCH_LENGTH:
                    raise InvalidPayload("Invalid LZ pixel match")
                distance = reader.read_range_compact_uint(len(result) - 1) + 1
                length = (reader.read_range_compact_uint(remaining - _MIN_LZ_MATCH_LENGTH)
                          + _MIN_LZ_MATCH_LENGTH)
                if distance > len(result) or len(result) + length > count:
                    raise InvalidPayload("Invalid LZ pixel match")
                for _ in range(length):
                    result.append(result[-distance])
            else:
                length = reader.read_range_compact_uint(count - len(result) - 1) + 1
                if len(result) + length > count:
                    raise InvalidPayload("Invalid LZ pixel literal length")
                for _ in range(length):
                    colour_index = reader.read_bits(bits)
                    if colour_index >= len(palette):
                        raise InvalidPayload("LZ pixel colour index out of range")
                    result.append(palette[colour_index])
        return result

    if algorithm == ALG_QUADTREE:
        if scan != SCAN_H:
            raise InvalidPayload("Quadtree requires horizontal scan")
        palette = _read_local_palette(reader, profile)
        result = [palette[0]] * count
        _read_quadtree_node(reader, result, width, 0, 0, width, height,
                            palette, _local_bits(len(palette)))
        return result

    if algorithm == ALG_BITPLANES:
        return _decode_bitplanes_body(reader, count, _read_local_palette(reader, profile))

    if algorithm == ALG_ADAPTIVE_BITPLANES:
        return _decode_adaptive_bitplanes_body(
            reader, count, _read_local_palette(reader, profile)
        )

    if algorithm == ALG_DIRECT_BITPLANES:
        if _is_grayscale_profile(profile):
            return _decode_adaptive_bitplanes_body(
                reader, count, list(range(_palette_size(profile)))
            )
        if _is_dynamic_profile(profile):
            return _decode_adaptive_bitplanes_body(
                reader, count, _dynamic_profile_palette(profile)
            )
        raise InvalidPayload("Direct bitplanes require a grayscale or dynamic profile")

    if algorithm == ALG_ROW_DELTA:
        palette = _read_local_palette(reader, profile)
        local = _read_row_delta_body(
            reader, count, _row_length_for_scan(scan, width, height),
            _local_bits(len(palette)), len(palette) - 1,
        )
        return _map_local_pixels(local, palette, "Row-delta colour index out of range")

    if algorithm == ALG_COMPACT_ROW_DELTA:
        palette = _read_local_palette(reader, profile)
        local = _read_compact_row_delta_body(
            reader, count, _row_length_for_scan(scan, width, height),
            _local_bits(len(palette)), False, len(palette) - 1,
        )
        return _map_local_pixels(local, palette,
                                 "Compact row-delta colour index out of range")

    if algorithm == ALG_DIRECT_ROW_DELTA:
        if _is_grayscale_profile(profile):
            return _read_compact_row_delta_body(
                reader, count, _row_length_for_scan(scan, width, height),
                _global_bits(profile), True, _palette_size(profile) - 1,
            )
        if _is_dynamic_profile(profile):
            profile_pixels = _read_compact_row_delta_body(
                reader, count, _row_length_for_scan(scan, width, height),
                _global_bits(profile), False, _palette_size(profile) - 1,
            )
            palette = _dynamic_profile_palette(profile)
            return [palette[index] for index in profile_pixels]
        raise InvalidPayload("Direct row-delta requires a grayscale or dynamic profile")

    if algorithm in (ALG_VARUINT_SPARSE, ALG_COMPACT_SPARSE):
        background = (_read_background_ref(reader, profile, implicit_white)
                      if inherited_background is None else inherited_background)
        palette = _read_local_palette(reader, profile)
        if background in palette:
            raise InvalidPayload("Sparse palette contains background")
        bits = _local_bits(len(palette))
        result = [background] * count
        segment_count = (reader.read_bit_varuint() if algorithm == ALG_VARUINT_SPARSE
                         else reader.read_bounded_compact_uint(count - 1) + 1)
        if segment_count <= 0 or segment_count > count:
            raise InvalidPayload("Invalid sparse segment count")
        pos = 0
        for _ in range(segment_count):
            if algorithm == ALG_VARUINT_SPARSE:
                skip = reader.read_bit_varuint()
                if skip > count - pos:
                    raise InvalidPayload("Invalid varuint sparse skip")
                pos += skip
                if pos >= count:
                    raise InvalidPayload("Invalid varuint sparse segment start")
            else:
                if pos >= count:
                    raise InvalidPayload("Invalid compact sparse segment count")
                pos += reader.read_bounded_compact_uint(count - pos - 1)
            colour_index = reader.read_bits(bits)
            if colour_index >= len(palette):
                raise InvalidPayload("Sparse colour index out of range")
            length = (reader.read_bit_varuint() if algorithm == ALG_VARUINT_SPARSE
                      else reader.read_bounded_compact_uint(count - pos - 1) + 1)
            if length <= 0 or pos + length > count:
                raise InvalidPayload("Invalid sparse segment length")
            for j in range(length):
                result[pos + j] = palette[colour_index]
            pos += length
        return result

    if algorithm == ALG_BICOLOR_MASK:
        background = (_read_background_ref(reader, profile, implicit_white)
                      if inherited_background is None else inherited_background)
        foreground = _read_colour_ref(reader, profile)
        return [foreground if reader.read_bits(1) != 0 else background
                for _ in range(count)]

    if algorithm == ALG_ROW_REPEAT:
        palette = _read_local_palette(reader, profile)
        local = _read_row_repeat(
            reader, count, _row_length_for_scan(scan, width, height),
            _local_bits(len(palette)),
        )
        return _map_local_pixels(local, palette, "Row-repeat colour index out of range")

    raise InvalidPayload(f"Unsupported MCOimg v3 algorithm {algorithm}")


def _decode_block_body_with_shared_palette(
    reader: BitReader, width: int, height: int, algorithm: int, scan: int,
    palette: Sequence[int], background: int,
) -> list[int]:
    count = width * height
    bits = _local_bits(len(palette))

    if algorithm == ALG_RAW_LOCAL:
        local = [reader.read_bits(bits) for _ in range(count)]
        return _map_local_pixels(local, palette)

    if algorithm in (ALG_VARUINT_RLE, ALG_COMPACT_RLE):
        result: list[int] = []
        while len(result) < count:
            colour_index = reader.read_bits(bits)
            if colour_index >= len(palette):
                raise InvalidPayload("Shared RLE palette index out of range")
            length = (reader.read_bit_varuint() if algorithm == ALG_VARUINT_RLE
                      else reader.read_bounded_compact_uint(count - len(result) - 1) + 1)
            if length <= 0 or len(result) + length > count:
                raise InvalidPayload("Invalid shared RLE length")
            result.extend([palette[colour_index]] * length)
        return result

    if algorithm in (ALG_VARUINT_SPARSE, ALG_COMPACT_SPARSE):
        segment_count = (reader.read_bit_varuint() if algorithm == ALG_VARUINT_SPARSE
                         else reader.read_bounded_compact_uint(count - 1) + 1)
        if segment_count <= 0 or segment_count > count:
            raise InvalidPayload("Invalid shared sparse segment count")
        result = [background] * count
        pos = 0
        for _ in range(segment_count):
            if algorithm == ALG_VARUINT_SPARSE:
                skip = reader.read_bit_varuint()
                if skip > count - pos:
                    raise InvalidPayload("Invalid shared varuint sparse skip")
                pos += skip
                if pos >= count:
                    raise InvalidPayload("Invalid shared varuint sparse segment start")
            else:
                if pos >= count:
                    raise InvalidPayload("Invalid shared compact sparse segment count")
                pos += reader.read_bounded_compact_uint(count - pos - 1)
            colour_index = reader.read_bits(bits)
            if colour_index >= len(palette) or palette[colour_index] == background:
                raise InvalidPayload("Invalid shared sparse colour")
            length = (reader.read_bit_varuint() if algorithm == ALG_VARUINT_SPARSE
                      else reader.read_bounded_compact_uint(count - pos - 1) + 1)
            if length <= 0 or pos + length > count:
                raise InvalidPayload("Invalid shared sparse segment length")
            for j in range(length):
                result[pos + j] = palette[colour_index]
            pos += length
        return result

    if algorithm == ALG_LZ_PIXELS:
        result = []
        while len(result) < count:
            if reader.read_bits(1) != 0:
                remaining = count - len(result)
                if not result or remaining < _MIN_LZ_MATCH_LENGTH:
                    raise InvalidPayload("Invalid LZ pixel match")
                distance = reader.read_range_compact_uint(len(result) - 1) + 1
                length = (reader.read_range_compact_uint(remaining - _MIN_LZ_MATCH_LENGTH)
                          + _MIN_LZ_MATCH_LENGTH)
                if distance > len(result) or len(result) + length > count:
                    raise InvalidPayload("Invalid LZ pixel match")
                for _ in range(length):
                    result.append(result[-distance])
            else:
                length = reader.read_range_compact_uint(count - len(result) - 1) + 1
                for _ in range(length):
                    colour_index = reader.read_bits(bits)
                    if colour_index >= len(palette):
                        raise InvalidPayload("LZ shared palette index out of range")
                    result.append(palette[colour_index])
        return result

    if algorithm == ALG_QUADTREE:
        if scan != SCAN_H:
            raise InvalidPayload("Quadtree requires horizontal scan")
        result = [palette[0]] * count
        _read_quadtree_node(reader, result, width, 0, 0, width, height, palette, bits)
        return result

    if algorithm == ALG_BITPLANES:
        return _decode_bitplanes_body(reader, count, palette)

    if algorithm == ALG_ADAPTIVE_BITPLANES:
        return _decode_adaptive_bitplanes_body(reader, count, palette)

    if algorithm == ALG_ROW_DELTA:
        return _map_local_pixels(
            _read_row_delta_body(reader, count,
                                 _row_length_for_scan(scan, width, height),
                                 bits, len(palette) - 1),
            palette,
        )

    if algorithm == ALG_COMPACT_ROW_DELTA:
        return _map_local_pixels(
            _read_compact_row_delta_body(reader, count,
                                         _row_length_for_scan(scan, width, height),
                                         bits, False, len(palette) - 1),
            palette,
        )

    if algorithm == ALG_BICOLOR_MASK:
        foreground_index = reader.read_bits(bits)
        if foreground_index >= len(palette):
            raise InvalidPayload("Invalid shared bi-colour foreground")
        foreground = palette[foreground_index]
        if foreground == background:
            raise InvalidPayload("Shared bi-colour foreground equals background")
        return [foreground if reader.read_bits(1) != 0 else background
                for _ in range(count)]

    if algorithm == ALG_ROW_REPEAT:
        return _map_local_pixels(
            _read_row_repeat(reader, count,
                             _row_length_for_scan(scan, width, height), bits),
            palette,
        )

    raise InvalidPayload("MCOimg v3 algorithm cannot use a shared region palette")


def _blit(pixels: list[int], width: int, bounds: _Bounds, source: Sequence[int]) -> None:
    for row in range(bounds.height):
        src = row * bounds.width
        dst = (bounds.y + row) * width + bounds.x
        pixels[dst:dst + bounds.width] = source[src:src + bounds.width]


def _decode_bounds_block_body(
    reader: BitReader, width: int, height: int, profile: int, algorithm: int,
    scan: int, compact_geometry: bool, implicit_white: bool,
) -> list[int]:
    background = _read_background_ref(reader, profile, implicit_white)
    bounds = _read_region_geometry(reader, width, height, compact_geometry)
    cropped_linear = _decode_block_body(
        reader, bounds.width, bounds.height, profile, algorithm, scan,
        implicit_white, background,
    )
    cropped = _from_scan_order(cropped_linear, bounds.width, bounds.height, scan)
    pixels = [background] * (width * height)
    _blit(pixels, width, bounds, cropped)
    return pixels


def _decode_regions_body(
    reader: BitReader, width: int, height: int, profile: int,
    region_count_context: int, compact_geometry: bool, implicit_white: bool,
) -> list[int]:
    background = _read_background_ref(reader, profile, implicit_white)
    region_count = region_count_context + 1
    if region_count > _MAX_REGIONS:
        raise InvalidPayload("Invalid v3 region count")

    has_common_block_header = compact_geometry and reader.read_bits(1) != 0
    has_delta_geometry = compact_geometry and reader.read_bits(1) != 0
    has_shared_local_palette = compact_geometry and reader.read_bits(1) != 0

    has_hybrid_common_header = False
    common_algorithm: Optional[int] = None
    common_scan: Optional[int] = None
    if has_common_block_header:
        common_algorithm_id = reader.read_bits(5)
        has_hybrid_common_header = (
            common_algorithm_id == _HYBRID_COMMON_REGION_ALGORITHM_MARKER
        )
        common_algorithm = _algorithm_from_id(
            reader.read_bits(5) if has_hybrid_common_header else common_algorithm_id
        )
        common_scan = (SCAN_H if _can_use_compact_block_header(common_algorithm)
                       else _scan_from_id(reader.read_bits(2)))

    shared_palette = (_read_local_palette(reader, profile)
                      if has_shared_local_palette else None)

    pixels = [background] * (width * height)
    previous_bounds: Optional[_Bounds] = None
    for i in range(region_count):
        if has_delta_geometry and i > 0:
            assert previous_bounds is not None
            bounds = _read_delta_region_geometry(reader, previous_bounds, width, height)
        else:
            bounds = _read_region_geometry(reader, width, height, compact_geometry)
        previous_bounds = bounds

        if has_hybrid_common_header:
            has_individual_header = reader.read_bits(1) != 0
        else:
            has_individual_header = not has_common_block_header

        if has_individual_header:
            algorithm = _algorithm_from_id(reader.read_bits(5))
            scan = (SCAN_H if _can_use_compact_block_header(algorithm)
                    else _scan_from_id(reader.read_bits(2)))
        else:
            assert common_algorithm is not None and common_scan is not None
            algorithm = common_algorithm
            scan = common_scan

        if shared_palette is None:
            linear = _decode_block_body(
                reader, bounds.width, bounds.height, profile, algorithm, scan,
                implicit_white, background,
            )
        else:
            linear = _decode_block_body_with_shared_palette(
                reader, bounds.width, bounds.height, algorithm, scan,
                shared_palette, background,
            )
        _blit(pixels, width,
              bounds, _from_scan_order(linear, bounds.width, bounds.height, scan))
    return pixels


def _decode_solid_rects_body(
    reader: BitReader, width: int, height: int, profile: int,
    rect_count_context: int, implicit_white: bool,
) -> list[int]:
    background = _read_background_ref(reader, profile, implicit_white)
    palette = _read_local_palette(reader, profile)
    bits = _local_bits(len(palette))
    rect_count = rect_count_context + (reader.read_bits(1) << 5) + 1
    if rect_count > 64:
        raise InvalidPayload("Invalid solid rect count")
    pixels = [background] * (width * height)
    for _ in range(rect_count):
        bounds = _read_region_geometry(reader, width, height, True)
        colour_index = reader.read_bits(bits)
        if colour_index >= len(palette):
            raise InvalidPayload("Solid rect colour index out of range")
        colour = palette[colour_index]
        for row in range(bounds.height):
            start = (bounds.y + row) * width + bounds.x
            pixels[start:start + bounds.width] = [colour] * bounds.width
    return pixels


# --- the image ------------------------------------------------------------


@dataclass
class Image:
    """A decoded image: palette references, not colours. Use `rgb()`."""

    width: int
    height: int
    profile: int
    pixels: list[int]
    transparent_colour: Optional[int] = None
    container: int = CONTAINER_BLOCK
    algorithm: int = ALG_RAW_GLOBAL
    scan: int = SCAN_H

    @property
    def profile_name(self) -> str:
        return PROFILE_NAMES[self.profile]

    def rgb(self, value: int) -> int:
        """Resolve one pixel value to 0xRRGGBB."""
        if _is_dynamic_profile(self.profile):
            if not 0 <= value < len(DYNAMIC_GLOBAL512_RGB):
                raise InvalidPayload("Dynamic palette index out of range")
            return DYNAMIC_GLOBAL512_RGB[value]
        palette = FIXED_PALETTES.get(self.profile)
        if palette is None or not 0 <= value < len(palette):
            raise InvalidPayload("Palette index out of range")
        return palette[value]

    def describe(self) -> str:
        return (f"{self.width}x{self.height} {self.profile_name} "
                f"{CONTAINER_NAMES[self.container]}/"
                f"{ALGORITHM_NAMES[self.algorithm]}")

    def to_png(self, scale: Optional[int] = None, min_side: int = 320) -> bytes:
        """Render to PNG bytes.

        Pixel art is tiny -- a 16x16 image is a speck in a chat window -- so by
        default it is scaled up by a whole number with nearest-neighbour, which
        keeps the pixels square and hard-edged. `scale=1` turns that off.
        """
        if scale is None:
            longest = max(self.width, self.height)
            scale = max(1, min(16, -(-min_side // longest)))
        if scale < 1:
            raise ValueError("scale must be at least 1")
        return _write_png(self, scale)


def _write_png(image: Image, scale: int) -> bytes:
    """A minimal PNG writer: indexed when it fits, truecolour otherwise."""
    transparent = image.transparent_colour
    distinct = sorted(set(image.pixels) | ({transparent} if transparent is not None else set()))

    rows: list[bytes] = []
    chunks: list[tuple[bytes, bytes]] = []

    if len(distinct) <= 256:
        index_of = {value: i for i, value in enumerate(distinct)}
        palette = bytearray()
        for value in distinct:
            rgb = image.rgb(value)
            palette += bytes(((rgb >> 16) & 0xFF, (rgb >> 8) & 0xFF, rgb & 0xFF))
        chunks.append((b"PLTE", bytes(palette)))
        if transparent is not None:
            # One tRNS entry per palette slot up to the transparent one; the
            # rest are opaque by omission.
            alpha = bytearray(255 for _ in distinct)
            alpha[index_of[transparent]] = 0
            while len(alpha) > 1 and alpha[-1] == 255:
                alpha.pop()
            chunks.append((b"tRNS", bytes(alpha)))
        colour_type, depth = 3, 8
        for y in range(image.height):
            row = image.pixels[y * image.width:(y + 1) * image.width]
            line = bytes(index_of[value] for value in row)
            if scale > 1:
                line = b"".join(bytes([b]) * scale for b in line)
            rows.extend([b"\x00" + line] * scale)
    else:
        colour_type, depth = 2, 8
        for y in range(image.height):
            row = image.pixels[y * image.width:(y + 1) * image.width]
            line = bytearray()
            for value in row:
                rgb = image.rgb(value)
                pixel = bytes(((rgb >> 16) & 0xFF, (rgb >> 8) & 0xFF, rgb & 0xFF))
                line += pixel * scale
            rows.extend([b"\x00" + bytes(line)] * scale)

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", image.width * scale, image.height * scale,
                       depth, colour_type, 0, 0, 0)
    out = [b"\x89PNG\r\n\x1a\n", chunk(b"IHDR", ihdr)]
    out.extend(chunk(kind, data) for kind, data in chunks)
    out.append(chunk(b"IDAT", zlib.compress(b"".join(rows), 9)))
    out.append(chunk(b"IEND", b""))
    return b"".join(out)


# --- entry points ---------------------------------------------------------


def decode_body(body: bytes) -> Image:
    """Decode a v3 body: everything after the 0x13 subtype byte."""
    if len(body) < 4:
        raise InvalidPayload("MCOimg v3 payload too short")
    header = body[1]
    scan = _scan_from_id((header & _SCAN_MASK) >> _SCAN_SHIFT)
    has_transparent = bool(header & _TRANSPARENT_FLAG)
    implicit_white = bool(header & _IMPLICIT_WHITE_BACKGROUND_FLAG)
    profile = _profile_from_id(header & _PROFILE_MASK)

    reader = BitReader(body, 2)
    width, height = _read_dimensions(reader)
    container_byte = reader.read_bits(8)
    container = _container_from_id(container_byte >> _CONTAINER_SHIFT)
    container_context = container_byte & _CONTAINER_CONTEXT_MASK
    algorithm = _top_level_algorithm(container, container_context)

    if container == CONTAINER_BLOCK and _can_use_compact_block_header(algorithm):
        raise InvalidPayload("Scan-independent v3 block must use compactBlock")
    if container == CONTAINER_COMPACT_BLOCK and not _can_use_compact_block_header(algorithm):
        raise InvalidPayload("compactBlock cannot be used with scan-dependent algorithms")
    _validate_top_level_scan(container, algorithm, scan)
    _validate_implicit_white_background(container, algorithm, implicit_white)

    transparent_colour = _read_colour_ref(reader, profile) if has_transparent else None

    if container == CONTAINER_BLOCK:
        pixels = _from_scan_order(
            _decode_block_body(reader, width, height, profile, algorithm, scan,
                               implicit_white),
            width, height, scan,
        )
    elif container == CONTAINER_COMPACT_BLOCK:
        pixels = _from_scan_order(
            _decode_block_body(reader, width, height, profile, algorithm, SCAN_H,
                               implicit_white),
            width, height, SCAN_H,
        )
    elif container == CONTAINER_BOUNDS_BLOCK:
        pixels = _decode_bounds_block_body(reader, width, height, profile, algorithm,
                                           scan, False, implicit_white)
    elif container == CONTAINER_COMPACT_BOUNDS_BLOCK:
        pixels = _decode_bounds_block_body(reader, width, height, profile, algorithm,
                                           scan, True, implicit_white)
    elif container == CONTAINER_REGIONS:
        pixels = _decode_regions_body(reader, width, height, profile,
                                      container_context, False, implicit_white)
    elif container == CONTAINER_COMPACT_REGIONS_STREAM:
        pixels = _decode_regions_body(reader, width, height, profile,
                                      container_context, True, implicit_white)
    elif container == CONTAINER_SOLID_BACKGROUND:
        pixels = [_read_solid_background_colour(reader, profile, container_context,
                                                implicit_white)] * (width * height)
    elif container == CONTAINER_SOLID_RECTS:
        pixels = _decode_solid_rects_body(reader, width, height, profile,
                                          container_context, implicit_white)
    else:
        raise InvalidPayload("Unknown MCOimg v3 container")

    reader.finish()
    return Image(width=width, height=height, profile=profile, pixels=pixels,
                 transparent_colour=transparent_colour, container=container,
                 algorithm=algorithm, scan=scan)


def decode_app_payload(payload: bytes) -> Image:
    """Decode an app payload: the subtype byte followed by the body."""
    if len(payload) < 2 or payload[0] != SUBTYPE_VERSION_V3:
        actual = "empty" if not payload else f"0x{payload[0]:02x}"
        if payload and payload[0] == SUBTYPE_VERSION_V4:
            raise Unsupported("MCOimg v4 is a vector format and is not decoded here")
        raise InvalidPayload(f"Unsupported MCOimg app subtype/version {actual}")
    return decode_body(payload[1:])


def decode_text(text: str) -> Image:
    """Decode a whole `im3:...` message."""
    if not text.startswith(TEXT_PREFIX_V3):
        raise InvalidPayload("Missing im3: prefix")
    if len(text) > MAX_PAYLOAD_CHARS:
        raise InvalidPayload("Payload is implausibly long")
    return decode_app_payload(base91_decode(text[len(TEXT_PREFIX_V3):]))


@dataclass(frozen=True)
class Payload:
    """A message that is nothing but an MCOimg payload."""

    version: int  # 3 or 4
    text: str
    sender: Optional[str] = None

    @property
    def label(self) -> str:
        return f"im{self.version}"


# "<name>: " in front of a payload, as MeshCore group text carries the sender.
# Bounded so a long line of prose with a colon in it cannot look like a name.
_SENDER_PREFIX_RE = re.compile(r"^(?P<name>[^\s:][^:]{0,62}):[ \t]*(?P<rest>\S+)$")


def classify(text: str, *, allow_sender_prefix: bool = False) -> Optional[Payload]:
    """Is this whole message one MCOimg payload?

    The rule every client follows: the entire trimmed message is the payload
    and nothing else. A bridge tag like "MC@Alice: im3:..." stays text, which
    is why nothing must be glued onto a message before this is decided. The
    prefix is lower case; `IM3:` is not an image anywhere in the ecosystem.

    `allow_sender_prefix` relaxes that by one step, for MeshCore group text,
    which carries the sender's name in the body. Strictly read, pixel art can
    therefore never render on a channel -- which is why the drawing apps send
    channel pictures as binary app data instead. Since this relay only ever
    reads these and never puts one back on the air, taking the name off and
    showing the picture is strictly better for the person reading Telegram.
    The name comes back on the caption.
    """
    stripped = text.strip()
    if len(stripped) > MAX_PAYLOAD_CHARS:
        return None

    sender: Optional[str] = None
    # basE91 has no whitespace in its alphabet, so anything with a space or a
    # newline left in it is a payload with something else attached -- a caption,
    # a sender tag -- and the whole message is therefore text.
    if any(character.isspace() for character in stripped):
        if not allow_sender_prefix:
            return None
        match = _SENDER_PREFIX_RE.match(stripped)
        if match is None:
            return None
        sender = match.group("name").strip()
        stripped = match.group("rest")
        if not sender:
            return None

    for version, prefix in ((3, TEXT_PREFIX_V3), (4, TEXT_PREFIX_V4)):
        if stripped.startswith(prefix) and len(stripped) > len(prefix):
            return Payload(version=version, text=stripped, sender=sender)
    return None


def _render_v4(body: bytes, *, scale: Optional[int]) -> tuple[Optional[bytes], str]:
    """Decode and draw a v4 vector document.

    Imported here rather than at the top of the file because the v4 decoder
    is built on this module's v3 one -- it needs `decode_body` for raster
    layers -- so importing it the other way round at module level would be a
    cycle. Deferring it also keeps the v3 path free of the drawing code.
    """
    from . import mcoimg_v4, mcoimg_v4_render

    try:
        document = mcoimg_v4.decode_body(body)
    except Unsupported as exc:
        # Not damage: the sender used something this build does not have.
        return None, f"im4 drawing this build cannot read ({exc})"
    except MCOImgError as exc:
        return None, f"im4 drawing, undecodable ({exc})"

    image, skipped_text = mcoimg_v4_render.render(document, scale=scale)
    note = f"{document.width}x{document.height} drawing"
    if skipped_text:
        # Say what was left out rather than quietly showing a drawing with
        # holes in it; the words are a whole second format we do not read.
        note += (f" ({skipped_text} text label"
                 f"{'s' if skipped_text != 1 else ''} not drawn)")
    # The renderer has already drawn at the size we want, so nothing is
    # scaled a second time on the way out.
    return image.to_png(scale=1), note


def render(
    payload: Payload, *, scale: Optional[int] = None
) -> tuple[Optional[bytes], str]:
    """Turn a payload into (png, description).

    `png` is None when there is nothing to show -- a body this decoder choked
    on, or one using a feature it lacks -- and the description says which, so
    the caller can post something honest instead of the raw basE91.
    """
    if len(payload.text) > MAX_PAYLOAD_CHARS:
        return None, f"{payload.label} image, undecodable (payload is implausibly long)"
    prefix = TEXT_PREFIX_V3 if payload.version == 3 else TEXT_PREFIX_V4
    try:
        decoded = base91_decode(payload.text[len(prefix):])
    except MCOImgError as exc:
        return None, f"{payload.label} image, undecodable ({exc})"

    # The two text forms are not framed alike, which is easy to get wrong and
    # produces garbage rather than an error when you do. `im3:` carries a
    # whole app payload -- subtype byte and all, the same bytes the binary
    # route sends. `im4:` carries the bare body, starting at the nonce, with
    # no subtype byte in front of it. Confirmed against the reference codecs:
    # v3's textFromBody wraps the body in appPayloadWithoutSender first, and
    # v4's encodes `body` directly.
    if payload.version == 4:
        return _render_v4(decoded, scale=scale)
    return render_app_payload(decoded, scale=scale)


# --- The binary channel route -------------------------------------------
#
# Drawing apps send pictures as channel app data rather than as text, because
# basE91 costs a third more airtime and a channel has little to spare. Same
# image, same decoder; only the wrapper differs.

APP_DATA_TYPE = 0x0120  # the MCO Advanced channel app data namespace


def _read_leb128(data: bytes, offset: int = 0) -> tuple[int, int]:
    """Unsigned LEB128 at `offset`, returning (value, offset just past it).

    This is the envelope's own integer format and has nothing to do with the
    bit-packed integers inside the image body; they are read by a different
    reader and must not be swapped. The reference decoder stops at five
    bytes, so this does too.
    """
    value = 0
    for index in range(5):
        if offset + index >= len(data):
            raise InvalidPayload("Truncated length in the channel envelope")
        byte = data[offset + index]
        value |= (byte & 0x7F) << (7 * index)
        if not byte & 0x80:
            return value, offset + index + 1
    raise InvalidPayload("Over-long length in the channel envelope")


def split_channel_payload(data: bytes) -> tuple[Optional[str], bytes]:
    """Split a 0x0120 app payload into (sender name, payload under it).

    The envelope is `senderNameLen(LEB128) | senderName(UTF-8) | app payload`,
    and what remains is byte for byte what the text route carries once basE91
    has been undone -- so everything past this point is shared with `im3:`.

    Unlike the text route the name here is a real field, not something parsed
    out of the message, so it can be trusted as far as the sender is.
    """
    name_len, offset = _read_leb128(data)
    end = offset + name_len
    if end > len(data):
        raise InvalidPayload("Sender name runs past the end of the envelope")
    # "replace" rather than "strict": a mangled name should cost us the name,
    # not the picture.
    name = data[offset:end].decode("utf-8", "replace").strip() or None
    return name, data[end:]


def is_mcoimg(app_payload: bytes) -> bool:
    """Is this app payload a picture, rather than another app's data?

    0x0120 is a namespace shared with whatever else MCO Advanced carries, so
    the subtype byte is the only thing that says a payload is ours. Anything
    else belongs to someone else and is not ours to complain about.
    """
    return bool(app_payload) and app_payload[0] in (
        SUBTYPE_VERSION_V3,
        SUBTYPE_VERSION_V4,
    )


def render_app_payload(
    app_payload: bytes, *, scale: Optional[int] = None
) -> tuple[Optional[bytes], str]:
    """`render`, for a payload that arrived over the binary route.

    Both routes meet here: once basE91 is undone the text route carries these
    same bytes, so the subtype byte is the only thing that picks the format.
    """
    if app_payload[:1] == bytes([SUBTYPE_VERSION_V4]):
        return _render_v4(app_payload[1:], scale=scale)
    try:
        image = decode_app_payload(app_payload)
    except MCOImgError as exc:
        return None, f"im3 image, undecodable ({exc})"
    return image.to_png(scale=scale), f"{image.width}x{image.height} pixel art"
