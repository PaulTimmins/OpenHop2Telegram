"""MCOimg v4 decoder: the vector drawing format MeshCore clients send as `im4:`.

Where v3 is a compressed bitmap, v4 is a *document*: a paint-ordered list of
figures -- dots, lines, rectangles, ellipses, waves, paths, groups -- drawn on
a canvas of at most 256x256. Decoding it gives you shapes, not pixels, so
`mcoimg_v4_render` turns the result into something a person can look at.

Ported from the reference Dart at tag 9.5.3-mod-1.14.0 of HDDen/meshcore-open
(`lib/helpers/mcoimg_v4_codec.dart`, MIT, copyright zjs81), checked against
`tests/fixtures/mcoimg-v4-vectors.json` -- 166 vectors generated from that
same code by `scripts/generate_mcoimg_v4_vectors.py`, because upstream
publishes no v4 fixture set.

Two things are deliberately not done here:

* **Text figures.** The text travels as an MCOtxt v1 stream -- a separate
  protocol with trained per-language model tables -- and the format
  transmits no font, so drawing it would mean inventing one. A text figure is
  parsed (its bit length is on the wire, so it can be stepped over exactly)
  and kept as a figure with its geometry and an empty string, which keeps
  every figure index, repeat history position and group count correct.
* **Encoding.** Nothing here writes v4.

Failures are sorted the way the reference sorts them, because the two earn
different messages: `InvalidPayload` is damage, `Unsupported` is a format
this build does not implement and the sender should be told so.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from typing import Callable, Optional

from .mcoimg import (
    InvalidPayload,
    MCOImgError,
    Unsupported,
    decode_body as decode_v3_body,
)
from .mcoimg_palettes import (
    DYNAMIC_GLOBAL512_RGB,
    DYNAMIC_GLOBAL_INDICES,
    FIXED_PALETTES,
)

# --- Format constants ---------------------------------------------------

OP_BITS = 4
MODE_BITS = 2
EXT_BITS = 4
EXT2_BITS = 4
TEXT_MASK_BITS = 3
TEXT_ALIGN_BITS = 2

(OP_END, OP_SET_FILL, OP_SET_STROKE, OP_SET_STROKE_WIDTH, OP_DOT, OP_LINE,
 OP_RECT, OP_ELLIPSE, OP_RECT_AXIS, OP_PATH_ABSOLUTE, OP_PATH_DELTA, OP_WAVE,
 OP_REPEAT_LAST, OP_ELLIPSE_AXIS, OP_REPEAT_SHORT, OP_EXTENDED) = range(16)

(EXT_LINE_DELTA, EXT_LINE_AXIS_DELTA, EXT_AREA_DELTA, EXT_WAVE_DELTA,
 EXT_PATH_ORTHOGONAL, EXT_PATH_BOUNDS, EXT_PATH_BOUNDS_DELTA,
 EXT_LINE_AXIS_ABSOLUTE, EXT_ELLIPSE_DEPTH, EXT_REPEAT_BACK, EXT_DOT_RUN,
 EXT_SET_STYLE, EXT_REPEAT_COLOUR_RUN, EXT_GROUP, EXT_RASTER_LAYER,
 EXT_ESCAPE) = range(16)

EXT2_TEXT = 0

DELTA_WIDTHS = (3, 4, 5, 6)

MODE_VECTOR = 0
MODE_MIXED = 1

DIM_SQUARE64 = 0
DIM_SMALL32 = 1
DIM_MEDIUM64 = 2
DIM_EXTENDED = 3

COORDINATE_OVERSCAN_MAX = 16

ALIGN_NAMES = ("left", "center", "right")

PROFILE_NAMES = (
    "mono", "master4", "master8", "master16", "master32", "master64",
    "grayscale16", "grayscale32", "grayscale8",
    "dynamicGlobal8", "dynamicGlobal16", "dynamicGlobal32", "dynamicGlobal64",
    "dynamicGlobal128", "dynamicGlobal256", "dynamicGlobal512",
)

# The profile-local id of white and black in each fixed profile. White is
# always 0; black is wherever that profile happens to put it.
FIXED_BLACK = {0: 1, 1: 3, 2: 2, 3: 2, 4: 3, 5: 7, 6: 15, 7: 31, 8: 7}

MAX_CANVAS = 256


def profile_name(profile: int) -> str:
    return PROFILE_NAMES[profile] if 0 <= profile < 16 else f"profile{profile}"


def is_dynamic(profile: int) -> bool:
    return profile in DYNAMIC_GLOBAL_INDICES


def profile_size(profile: int) -> int:
    if is_dynamic(profile):
        return len(DYNAMIC_GLOBAL_INDICES[profile])
    return len(FIXED_PALETTES[profile])


def profile_colour_bits(profile: int) -> int:
    return max(1, (profile_size(profile) - 1).bit_length())


def colour_from_ref(profile: int, ref: int) -> int:
    """A wire colour reference as the document's own colour number.

    Fixed profiles reference themselves; dynamic ones reference a slot that
    maps into Dynamic Global 512, which is the number the document stores.
    """
    if not 0 <= ref < profile_size(profile):
        raise InvalidPayload(
            f"Colour reference {ref} is outside {profile_name(profile)}")
    if is_dynamic(profile):
        return DYNAMIC_GLOBAL_INDICES[profile][ref]
    return ref


def _anchor_colour(profile: int, rgb: int, label: str) -> int:
    if not is_dynamic(profile):
        return 0 if label == "white" else FIXED_BLACK[profile]
    for index in DYNAMIC_GLOBAL_INDICES[profile]:
        if DYNAMIC_GLOBAL512_RGB[index] == rgb:
            return index
    raise InvalidPayload(f"{profile_name(profile)} has no {label}")


def white_colour(profile: int) -> int:
    return _anchor_colour(profile, 0xFFFFFF, "white")


def black_colour(profile: int) -> int:
    return _anchor_colour(profile, 0x000000, "black")


def coordinate_margin(size: int) -> int:
    """How far outside the canvas a control point may sit.

    Overscan is deliberate: a figure anchored off-canvas is transmitted
    intact and simply clipped when drawn, so the shape survives a round trip
    through a client that never shows those pixels.
    """
    return min(COORDINATE_OVERSCAN_MAX, max(1, -(-size // 8)))


def coordinate_value_count(size: int) -> int:
    return size + coordinate_margin(size) * 2


def coordinate_bits(size: int) -> int:
    return max(1, (coordinate_value_count(size) - 1).bit_length())


def local_coordinate_bits(size: int) -> int:
    return max(1, (size - 1).bit_length())


def scalar_bits(width: int, height: int) -> int:
    return max(1, (max(width, height) - 1).bit_length())


def in_range(value: int, size: int) -> bool:
    margin = coordinate_margin(size)
    return -margin <= value < size + margin


def zigzag_decode(value: int) -> int:
    return value >> 1 if not value & 1 else -((value + 1) >> 1)


# --- Bit reader ---------------------------------------------------------


class BitReader:
    """Least-significant-bit-first, like v3, and with v4's own integers."""

    __slots__ = ("_data", "_limit", "_at")

    def __init__(self, data: bytes, bit_limit: Optional[int] = None) -> None:
        self._data = data
        self._limit = len(data) * 8 if bit_limit is None else bit_limit
        self._at = 0

    @property
    def remaining_bits(self) -> int:
        return self._limit - self._at

    @property
    def byte_offset(self) -> int:
        """How many whole bytes have been consumed, rounding up."""
        return (self._at + 7) >> 3

    def read_bits(self, bits: int) -> int:
        if bits < 0 or bits > 32 or self._at + bits > self._limit:
            raise InvalidPayload("Unexpected end of v4 bits")
        value = 0
        for shift in range(bits):
            byte = self._data[self._at >> 3]
            value |= ((byte >> (self._at & 7)) & 1) << shift
            self._at += 1
        return value

    def read_bit(self) -> bool:
        return self.read_bits(1) != 0

    def read_compact_uint(self) -> int:
        """0+2 bits, 10+4, 110+8, then 111 + a byte varuint.

        Each rung has to be used when it can be: a value written the long way
        that a short way could have held is non-canonical, and rejected, so
        that one document has exactly one encoding.
        """
        if self.read_bits(1) == 0:
            return self.read_bits(2)
        if self.read_bits(1) == 0:
            return self.read_bits(4) + 4
        if self.read_bits(1) == 0:
            return self.read_bits(8) + 20
        value = self.read_canonical_bit_varuint()
        if value <= 275:
            raise InvalidPayload("Non-canonical v4 compact uint")
        return value

    def read_canonical_bit_varuint(self) -> int:
        """Whole bytes read at the current bit position, not byte-aligned."""
        result = 0
        for index in range(5):
            byte = self.read_bits(8)
            result |= (byte & 0x7F) << (7 * index)
            if not byte & 0x80:
                if index > 0 and (byte & 0x7F) == 0:
                    raise InvalidPayload("Non-canonical v4 bit varuint")
                return result
        raise InvalidPayload("V4 bit varuint is too long")

    def read_bytes(self, length: int) -> bytes:
        if length < 0 or length > self.remaining_bits // 8:
            raise InvalidPayload("Unexpected end of v4 bits")
        return bytes(self.read_bits(8) for _ in range(length))

    def finish_byte(self) -> None:
        """Consume the zero padding to the next byte boundary."""
        used = self._at & 7
        if used and self.read_bits(8 - used) != 0:
            raise InvalidPayload("Non-zero MCOimg v4 padding")


# --- Figures ------------------------------------------------------------


@dataclass(frozen=True)
class Style:
    fill: Optional[int] = None
    stroke: Optional[int] = None
    width: int = 1


def _point_text(point: tuple[int, int]) -> str:
    return f"({point[0]},{point[1]})"


@dataclass(frozen=True)
class Figure:
    """Base figure. Subclasses carry geometry; style rides on all of them."""

    style: Style = field(default=Style(), kw_only=True)

    def translated(self, dx: int, dy: int) -> "Figure":
        raise NotImplementedError

    def with_style(self, style: Style) -> "Figure":
        return replace(self, style=style)

    def points(self) -> list[tuple[int, int]]:
        return []

    def _style_text(self, palette: list[int]) -> str:
        def colour(local: Optional[int]) -> str:
            return "-" if local is None else str(palette[local])
        return (f"fill={colour(self.style.fill)} "
                f"stroke={colour(self.style.stroke)} width={self.style.width}")

    def describe(self, palette: list[int]) -> str:
        raise NotImplementedError


@dataclass(frozen=True)
class Dot(Figure):
    point: tuple[int, int]

    def translated(self, dx, dy):
        return replace(self, point=(self.point[0] + dx, self.point[1] + dy))

    def points(self):
        return [self.point]

    def describe(self, palette):
        return f"dot {_point_text(self.point)} {self._style_text(palette)}"


@dataclass(frozen=True)
class Line(Figure):
    start: tuple[int, int]
    end: tuple[int, int]

    def translated(self, dx, dy):
        return replace(self,
                       start=(self.start[0] + dx, self.start[1] + dy),
                       end=(self.end[0] + dx, self.end[1] + dy))

    def points(self):
        return [self.start, self.end]

    def describe(self, palette):
        return (f"line {_point_text(self.start)} {_point_text(self.end)} "
                f"{self._style_text(palette)}")


@dataclass(frozen=True)
class Area(Figure):
    """A rectangle or an ellipse: three control points either way."""

    first: tuple[int, int]
    second: tuple[int, int]
    third: tuple[int, int]

    def translated(self, dx, dy):
        return replace(self,
                       first=(self.first[0] + dx, self.first[1] + dy),
                       second=(self.second[0] + dx, self.second[1] + dy),
                       third=(self.third[0] + dx, self.third[1] + dy))

    def points(self):
        return [self.first, self.second, self.third]


@dataclass(frozen=True)
class Rect(Area):
    def describe(self, palette):
        return (f"rect {_point_text(self.first)} {_point_text(self.second)} "
                f"{_point_text(self.third)} {self._style_text(palette)}")


@dataclass(frozen=True)
class Ellipse(Area):
    def describe(self, palette):
        return (f"ellipse {_point_text(self.first)} {_point_text(self.second)} "
                f"{_point_text(self.third)} {self._style_text(palette)}")


@dataclass(frozen=True)
class Path(Figure):
    path_points: tuple[tuple[int, int], ...]
    closed: bool

    def translated(self, dx, dy):
        return replace(self, path_points=tuple(
            (x + dx, y + dy) for x, y in self.path_points))

    def points(self):
        return list(self.path_points)

    def describe(self, palette):
        shape = " ".join(_point_text(p) for p in self.path_points)
        return (f"path {'closed' if self.closed else 'open'} {shape} "
                f"{self._style_text(palette)}")


@dataclass(frozen=True)
class Wave(Figure):
    start: tuple[int, int]
    end: tuple[int, int]
    depth: int
    closed: bool

    def translated(self, dx, dy):
        return replace(self,
                       start=(self.start[0] + dx, self.start[1] + dy),
                       end=(self.end[0] + dx, self.end[1] + dy))

    def points(self):
        return [self.start, self.end]

    def describe(self, palette):
        return (f"wave {'closed' if self.closed else 'open'} "
                f"{_point_text(self.start)} {_point_text(self.end)} "
                f"depth={self.depth} {self._style_text(palette)}")


@dataclass(frozen=True)
class Text(Figure):
    """A text figure, kept for its place in the stream rather than its words.

    The string is always empty here: reading it would mean a whole second
    protocol and a font this format never sends. The geometry is real, and
    so is the figure's position in the repeat history and its group's count,
    which is what keeps everything after it decoding correctly.
    """

    origin: tuple[int, int]
    area_width: Optional[int]
    font_size: int
    align: int
    text: str = ""

    def translated(self, dx, dy):
        return replace(self, origin=(self.origin[0] + dx, self.origin[1] + dy))

    def points(self):
        return [self.origin]

    def describe(self, palette):
        width = "null" if self.area_width is None else str(self.area_width)
        return (f"text {_point_text(self.origin)} width={width} "
                f"font={self.font_size} align={ALIGN_NAMES[self.align]} "
                f'"{self.text}" {self._style_text(palette)}')


@dataclass(frozen=True)
class RasterLayer(Figure):
    """A v3 image placed on the canvas. Takes no style and never repeats."""

    x: int
    y: int
    width: int
    height: int
    pixels: tuple[int, ...]
    transparent: Optional[int]

    def translated(self, dx, dy):
        return replace(self, x=self.x + dx, y=self.y + dy)

    def points(self):
        return [(self.x, self.y)]

    def describe(self, palette):
        pixels = ",".join(str(p) for p in self.pixels)
        transparent = "null" if self.transparent is None else str(self.transparent)
        return (f"raster ({self.x},{self.y}) {self.width}x{self.height} "
                f"{pixels} transparent={transparent}")


@dataclass(frozen=True)
class Group(Figure):
    figures: tuple[Figure, ...]

    def translated(self, dx, dy):
        return replace(self, figures=tuple(
            f.translated(dx, dy) for f in self.figures))

    def points(self):
        return [p for f in self.figures for p in f.points()]

    def describe(self, palette):
        # A group's own style never reaches the wire; its children carry it.
        children = "; ".join(f.describe(palette) for f in self.figures)
        return f"group[{children}]"


@dataclass
class Document:
    mode: int
    width: int
    height: int
    profile: int
    palette: list[int]
    background: Optional[int]
    figures: list[Figure]
    nonce: int = 0
    target_name: Optional[str] = None
    reply_timestamp: Optional[int] = None

    @property
    def is_mixed(self) -> bool:
        return self.mode == MODE_MIXED

    def rgb(self, colour: int) -> int:
        """A document colour number as 0xRRGGBB."""
        if is_dynamic(self.profile):
            return DYNAMIC_GLOBAL512_RGB[colour]
        return FIXED_PALETTES[self.profile][colour]

    def describe(self) -> list[str]:
        return [figure.describe(self.palette) for figure in self.figures]

    def summary(self) -> str:
        kinds: dict[str, int] = {}
        for figure in self.figures:
            name = type(figure).__name__.lower()
            kinds[name] = kinds.get(name, 0) + 1
        parts = ", ".join(f"{count} {name}" for name, count in kinds.items())
        return (f"{self.width}x{self.height} {profile_name(self.profile)} "
                f"{'mixed' if self.is_mixed else 'vector'}"
                f"{' (' + parts + ')' if parts else ''}")


def default_font_size(width: int) -> int:
    return max(1, (width * 12) // 100)


# --- Decoder ------------------------------------------------------------


class _Decoder:
    """One decode. Carries the derived widths so nothing recomputes them."""

    def __init__(self, reader: BitReader) -> None:
        self.r = reader
        self.palette: list[int] = []
        self._by_colour: dict[int, int] = {}

    # -- colours --

    def local(self, colour: int) -> int:
        """The document-local index of a colour, registering it on first use.

        There is no palette table on the wire: the order colours are first
        mentioned *is* the table, which is why white and black are registered
        before any command is read.
        """
        existing = self._by_colour.get(colour)
        if existing is not None:
            return existing
        index = len(self.palette)
        self.palette.append(colour)
        self._by_colour[colour] = index
        return index

    def read_colour_ref(self) -> int:
        ref = self.r.read_bits(self.colour_bits)
        return self.local(colour_from_ref(self.profile, ref))

    def read_optional_colour(self) -> Optional[int]:
        return self.read_colour_ref() if self.r.read_bit() else None

    # -- geometry --

    def read_coordinate(self, bits: int, size: int) -> int:
        value = self.r.read_bits(bits)
        if value >= coordinate_value_count(size):
            raise InvalidPayload("MCOimg v4 coordinate is out of range")
        return value - coordinate_margin(size)

    def read_point(self) -> tuple[int, int]:
        return (self.read_coordinate(self.x_bits, self.width),
                self.read_coordinate(self.y_bits, self.height))

    def check_point(self, point: tuple[int, int]) -> None:
        if not in_range(point[0], self.width) or not in_range(point[1], self.height):
            raise InvalidPayload("MCOimg v4 coordinate is out of range")

    def read_local_coordinate(self, bits: int, size: int) -> int:
        value = self.r.read_bits(bits)
        if value >= size:
            raise InvalidPayload("MCOimg v4 coordinate is out of range")
        return value

    def read_delta_sequence(self, count: int) -> list[tuple[int, int]]:
        short = DELTA_WIDTHS[self.r.read_bits(2)]
        points = [self.read_point()]
        while len(points) < count:
            px, py = points[-1]
            point = (px + zigzag_decode(self.r.read_bits(short)),
                     py + zigzag_decode(self.r.read_bits(short)))
            self.check_point(point)
            points.append(point)
        return points

    # -- validation --

    def validate(self, figure: Figure) -> None:
        """Everything the reference checks before a figure is accepted.

        Split out because a repeat produces a figure that was never on the
        wire as one, and it has to clear the same bar -- a translation that
        pushes a shape out of range is as invalid as writing it there.
        """
        style = figure.style
        for ref, label in ((style.fill, "fill"), (style.stroke, "stroke")):
            if ref is not None and not 0 <= ref < len(self.palette):
                raise InvalidPayload(f"Invalid v4 {label} palette index")
        if not 1 <= style.width <= max(self.width, self.height):
            raise InvalidPayload("Invalid MCOimg v4 stroke width")

        for point in figure.points():
            self.check_point(point)

        if isinstance(figure, Dot):
            if style.stroke is None:
                raise InvalidPayload("MCOimg v4 dot requires a stroke colour")
        elif isinstance(figure, Area):
            if (figure.first == figure.second or figure.first == figure.third
                    or figure.second == figure.third):
                raise InvalidPayload(
                    "MCOimg v4 area figure has duplicate control points")
        elif isinstance(figure, Path):
            if len(figure.path_points) < (3 if figure.closed else 2):
                raise InvalidPayload("MCOimg v4 path has too few points")
        elif isinstance(figure, Wave):
            if figure.depth == 0 or abs(figure.depth) > max(self.width, self.height):
                raise InvalidPayload("Invalid MCOimg v4 wave depth")
        elif isinstance(figure, Text):
            if figure.area_width is not None and not 1 <= figure.area_width <= self.width:
                raise InvalidPayload("Invalid MCOimg v4 text area width")
            if not 1 <= figure.font_size <= max(self.width, self.height):
                raise InvalidPayload("Invalid MCOimg v4 text font size")
        elif isinstance(figure, RasterLayer):
            if not (1 <= figure.width <= MAX_CANVAS
                    and 1 <= figure.height <= MAX_CANVAS):
                raise InvalidPayload("Invalid MCOimg v4 raster layer size")
            if len(figure.pixels) != figure.width * figure.height:
                raise InvalidPayload("Invalid MCOimg v4 raster layer pixels")
        elif isinstance(figure, Group):
            if not figure.figures:
                raise InvalidPayload("MCOimg v4 group is empty")
            for child in figure.figures:
                if isinstance(child, RasterLayer):
                    raise InvalidPayload(
                        "MCOimg v4 raster layer cannot be nested in a group")
                self.validate(child)

    # -- the document --

    def read_document(self) -> Document:
        mode = self.r.read_bits(MODE_BITS)
        if mode not in (MODE_VECTOR, MODE_MIXED):
            # Reserved for a future format rather than broken, so the reader
            # is told to update rather than that the picture is damaged.
            raise Unsupported(f"Unsupported MCOimg v4 mode {mode}")
        self.mode = mode

        profile = self.r.read_bits(4)
        if profile >= 16:
            raise InvalidPayload("Invalid v4 palette profile")
        self.profile = profile
        self.colour_bits = profile_colour_bits(profile)

        self.width, self.height = self.read_dimensions()
        self.x_bits = coordinate_bits(self.width)
        self.y_bits = coordinate_bits(self.height)
        self.scalar_bits = scalar_bits(self.width, self.height)

        # White first, so local index 0 is always the profile white; then the
        # background if the override names a new colour; then black, which
        # the fixed initial style points at.
        default_background = self.local(white_colour(profile))
        background = (self.read_optional_colour() if self.r.read_bit()
                      else default_background)
        style = Style(stroke=self.local(black_colour(profile)))

        figures: list[Figure] = []
        history: list[Figure] = []
        style = self.read_stream(
            style, figures, history,
            allow_raster=mode == MODE_MIXED, stop_at_end=True)

        if mode == MODE_MIXED and not any(
                isinstance(f, RasterLayer) for f in figures):
            raise InvalidPayload("MCOimg v4 mixed document has no raster layers")

        return Document(mode=mode, width=self.width, height=self.height,
                        profile=profile, palette=self.palette,
                        background=background, figures=figures)

    def read_dimensions(self) -> tuple[int, int]:
        """Four modes, each rejecting what a shorter one could have said."""
        mode = self.r.read_bits(2)
        if mode == DIM_SQUARE64:
            width = self.r.read_bits(6) + 1
            return width, width
        if mode == DIM_SMALL32:
            width = self.r.read_bits(5) + 1
            height = self.r.read_bits(5) + 1
            if width == height:
                raise InvalidPayload("Non-canonical v4 small square dimensions")
            return width, height
        if mode == DIM_MEDIUM64:
            width = self.r.read_bits(6) + 1
            height = self.r.read_bits(6) + 1
            if width == height or (width <= 32 and height <= 32):
                raise InvalidPayload("Non-canonical v4 medium dimensions")
            return width, height
        if self.r.read_bit():
            width = self.r.read_bits(8) + 1
            height = self.r.read_bits(8) + 1
            if width == height or (width <= 64 and height <= 64):
                raise InvalidPayload("Non-canonical v4 extended dimensions")
            return width, height
        width = self.r.read_bits(8) + 1
        if width <= 64:
            raise InvalidPayload("Non-canonical v4 extended square dimensions")
        return width, width

    def read_stream(self, style: Style, figures: list[Figure],
                    history: list[Figure], *, allow_raster: bool,
                    stop_at_end: bool, limit: Optional[int] = None,
                    text_align: int = 0,
                    text_font: Optional[int] = None) -> Style:
        """The command loop, shared by the document and by every group.

        A group is the same loop with its own style, history and text state,
        ending on a figure count instead of on `END` -- so sharing it is the
        only way the two can't drift apart.
        """
        if text_font is None:
            text_font = default_font_size(self.width)

        def add(new: list[Figure]) -> None:
            if limit is not None and len(figures) + len(new) > limit:
                raise InvalidPayload("MCOimg v4 group contains too many figures")
            for figure in new:
                self.validate(figure)
                figures.append(figure)
                if not isinstance(figure, RasterLayer):
                    history.append(figure)

        def repeat(source: Figure, dx: int, dy: int) -> Figure:
            return source.translated(dx, dy).with_style(style)

        while limit is None or len(figures) < limit:
            opcode = self.r.read_bits(OP_BITS)
            if opcode == OP_END:
                if stop_at_end:
                    return style
                raise InvalidPayload("Unexpected MCOimg v4 end inside group")

            if opcode == OP_SET_FILL:
                style = replace(style, fill=self.read_optional_colour())
            elif opcode == OP_SET_STROKE:
                style = replace(style, stroke=self.read_optional_colour())
            elif opcode == OP_SET_STROKE_WIDTH:
                style = replace(style, width=self.r.read_bits(self.scalar_bits) + 1)
            elif opcode in (OP_REPEAT_LAST, OP_REPEAT_SHORT):
                if not history:
                    raise InvalidPayload("MCOimg v4 repeat has no previous figure")
                if opcode == OP_REPEAT_LAST:
                    dx = zigzag_decode(self.r.read_bits(self.x_bits + 1))
                    dy = zigzag_decode(self.r.read_bits(self.y_bits + 1))
                else:
                    short = DELTA_WIDTHS[self.r.read_bits(2)]
                    dx = zigzag_decode(self.r.read_bits(short))
                    dy = zigzag_decode(self.r.read_bits(short))
                add([repeat(history[-1], dx, dy)])
            elif opcode == OP_EXTENDED:
                style, text_align, text_font, produced = self.read_extended(
                    style, history, allow_raster=allow_raster,
                    text_align=text_align, text_font=text_font)
                add(produced)
            else:
                add([self.read_figure(opcode, style)])

        return style

    def read_figure(self, opcode: int, style: Style) -> Figure:
        if opcode == OP_DOT:
            return Dot(point=self.read_point(), style=style)
        if opcode == OP_LINE:
            return Line(start=self.read_point(), end=self.read_point(), style=style)
        if opcode in (OP_RECT, OP_ELLIPSE):
            first, second, third = (self.read_point(), self.read_point(),
                                    self.read_point())
            kind = Rect if opcode == OP_RECT else Ellipse
            return kind(first=first, second=second, third=third, style=style)
        if opcode in (OP_RECT_AXIS, OP_ELLIPSE_AXIS):
            # The third corner is implied, so only a bit says which one.
            swapped = self.r.read_bit()
            first, second = self.read_point(), self.read_point()
            third = (second[0], first[1]) if swapped else (first[0], second[1])
            kind = Rect if opcode == OP_RECT_AXIS else Ellipse
            return kind(first=first, second=second, third=third, style=style)
        if opcode in (OP_PATH_ABSOLUTE, OP_PATH_DELTA):
            return self.read_path(opcode, style)
        if opcode == OP_WAVE:
            closed = self.r.read_bit()
            start, end = self.read_point(), self.read_point()
            negative = self.r.read_bit()
            depth = self.r.read_bits(self.scalar_bits) + 1
            return Wave(start=start, end=end, depth=-depth if negative else depth,
                        closed=closed, style=style)
        raise InvalidPayload(f"Unknown MCOimg v4 opcode: {opcode}")

    def read_extended(self, style: Style, history: list[Figure], *,
                      allow_raster: bool, text_align: int,
                      text_font: int) -> tuple[Style, int, int, list[Figure]]:
        sub = self.r.read_bits(EXT_BITS)

        if sub == EXT_SET_STYLE:
            mask = self.r.read_bits(3)
            if mask == 0:
                raise InvalidPayload("Empty MCOimg v4 style change")
            if mask & 0x01:
                style = replace(style, fill=self.read_optional_colour())
            if mask & 0x02:
                style = replace(style, stroke=self.read_optional_colour())
            if mask & 0x04:
                style = replace(style, width=self.r.read_bits(self.scalar_bits) + 1)
            return style, text_align, text_font, []

        if sub == EXT_LINE_DELTA:
            start, end = self.read_delta_sequence(2)
            return style, text_align, text_font, [
                Line(start=start, end=end, style=style)]

        if sub == EXT_LINE_AXIS_DELTA:
            vertical = self.r.read_bit()
            short = DELTA_WIDTHS[self.r.read_bits(2)]
            start = self.read_point()
            delta = zigzag_decode(self.r.read_bits(short))
            end = ((start[0], start[1] + delta) if vertical
                   else (start[0] + delta, start[1]))
            self.check_point(end)
            return style, text_align, text_font, [
                Line(start=start, end=end, style=style)]

        if sub == EXT_LINE_AXIS_ABSOLUTE:
            if self.r.read_bit():
                x = self.read_coordinate(self.x_bits, self.width)
                y0 = self.read_coordinate(self.y_bits, self.height)
                y1 = self.read_coordinate(self.y_bits, self.height)
                line = Line(start=(x, y0), end=(x, y1), style=style)
            else:
                y = self.read_coordinate(self.y_bits, self.height)
                x0 = self.read_coordinate(self.x_bits, self.width)
                x1 = self.read_coordinate(self.x_bits, self.width)
                line = Line(start=(x0, y), end=(x1, y), style=style)
            return style, text_align, text_font, [line]

        if sub == EXT_AREA_DELTA:
            is_ellipse = self.r.read_bit()
            first, second, third = self.read_delta_sequence(3)
            kind = Ellipse if is_ellipse else Rect
            return style, text_align, text_font, [
                kind(first=first, second=second, third=third, style=style)]

        if sub == EXT_WAVE_DELTA:
            closed = self.r.read_bit()
            negative = self.r.read_bit()
            depth = self.r.read_bits(self.scalar_bits) + 1
            start, end = self.read_delta_sequence(2)
            return style, text_align, text_font, [
                Wave(start=start, end=end, depth=-depth if negative else depth,
                     closed=closed, style=style)]

        if sub == EXT_ELLIPSE_DEPTH:
            first, second = self.read_point(), self.read_point()
            negative = self.r.read_bit()
            depth = self.r.read_bits(self.scalar_bits) + 1
            third = ellipse_third_from_depth(
                first, second, -depth if negative else depth)
            if third is None:
                raise InvalidPayload("Invalid MCOimg v4 ellipse depth")
            return style, text_align, text_font, [
                Ellipse(first=first, second=second, third=third, style=style)]

        if sub == EXT_REPEAT_BACK:
            distance = self.r.read_bits(3) + 1
            if distance < 2 or distance > len(history):
                raise InvalidPayload("MCOimg v4 repeat back has no matching figure")
            dx, dy = self.read_repeat_offset()
            return style, text_align, text_font, [
                history[-distance].translated(dx, dy).with_style(style)]

        if sub == EXT_REPEAT_COLOUR_RUN:
            if not history:
                raise InvalidPayload(
                    "MCOimg v4 repeat colour run has no previous figure")
            stroke_run = self.r.read_bit()
            dx, dy = self.read_repeat_offset()
            count = self.r.read_compact_uint() + 2
            has_changes = self.r.read_bit()
            produced: list[Figure] = []
            previous = history[-1]
            run_style = style
            for index in range(count):
                if index > 0 and has_changes:
                    colour = self.read_optional_colour()
                    # Each colour replaces that field of the style the run
                    # started with; they do not accumulate.
                    run_style = (replace(style, stroke=colour) if stroke_run
                                 else replace(style, fill=colour))
                figure = previous.translated(dx, dy).with_style(run_style)
                produced.append(figure)
                previous = figure
            return run_style, text_align, text_font, produced

        if sub == EXT_DOT_RUN:
            return style, text_align, text_font, self.read_dot_run(style)

        if sub == EXT_PATH_ORTHOGONAL:
            return style, text_align, text_font, [self.read_orthogonal_path(style)]
        if sub == EXT_PATH_BOUNDS:
            return style, text_align, text_font, [self.read_bounds_path(style)]
        if sub == EXT_PATH_BOUNDS_DELTA:
            return style, text_align, text_font, [
                self.read_bounds_delta_path(style)]

        if sub == EXT_ESCAPE:
            extended = self.r.read_bits(EXT2_BITS)
            if extended != EXT2_TEXT:
                raise Unsupported(
                    f"Unknown MCOimg v4 extended command: {extended}")
            text = self.read_text(style, text_align, text_font)
            return style, text.align, text.font_size, [text]

        if sub == EXT_RASTER_LAYER:
            if not allow_raster:
                raise InvalidPayload(
                    "MCOimg v4 raster layer is only valid in mixed mode")
            return style, text_align, text_font, [self.read_raster_layer()]

        if sub == EXT_GROUP:
            count = self.r.read_compact_uint() + 1
            nested: list[Figure] = []
            self.read_stream(style, nested, [], allow_raster=False,
                             stop_at_end=False, limit=count,
                             text_align=text_align, text_font=text_font)
            # A group's own style is never written; the outer stream keeps
            # the style it had, and so does the text state.
            return style, text_align, text_font, [
                Group(figures=tuple(nested), style=style)]

        raise Unsupported(f"Unknown MCOimg v4 extended opcode: {sub}")

    def read_repeat_offset(self) -> tuple[int, int]:
        if self.r.read_bit():
            short = DELTA_WIDTHS[self.r.read_bits(2)]
            return (zigzag_decode(self.r.read_bits(short)),
                    zigzag_decode(self.r.read_bits(short)))
        return (zigzag_decode(self.r.read_bits(self.x_bits + 1)),
                zigzag_decode(self.r.read_bits(self.y_bits + 1)))

    def read_dot_run(self, style: Style) -> list[Figure]:
        delta = self.r.read_bit()
        short = DELTA_WIDTHS[self.r.read_bits(2)] if delta else None
        count = self.r.read_compact_uint() + 2
        points = [self.read_point()]
        while len(points) < count:
            if short is None:
                points.append(self.read_point())
                continue
            px, py = points[-1]
            point = (px + zigzag_decode(self.r.read_bits(short)),
                     py + zigzag_decode(self.r.read_bits(short)))
            self.check_point(point)
            points.append(point)
        return [Dot(point=p, style=style) for p in points]

    def _path_count(self, closed: bool) -> int:
        return self.r.read_compact_uint() + (3 if closed else 2)

    def read_path(self, opcode: int, style: Style) -> Path:
        closed = self.r.read_bit()
        short = (DELTA_WIDTHS[self.r.read_bits(2)]
                 if opcode == OP_PATH_DELTA else None)
        count = self._path_count(closed)
        # A count far beyond what the remaining bits could hold is damage;
        # catching it here avoids building a huge list before finding out.
        per_point = self.x_bits + self.y_bits if short is None else 2 * (short + 1)
        if count - 1 > self.r.remaining_bits // max(1, per_point):
            raise InvalidPayload("MCOimg v4 path point count exceeds payload")
        points = [self.read_point()]
        while len(points) < count:
            if short is None:
                points.append(self.read_point())
                continue
            px, py = points[-1]
            points.append((self.read_path_component(px, short, self.x_bits, self.width),
                           self.read_path_component(py, short, self.y_bits, self.height)))
        return Path(path_points=tuple(points), closed=closed, style=style)

    def read_path_component(self, previous: int, short: int, absolute_bits: int,
                            size: int) -> int:
        """PATH_DELTA is the only form that may escape to an absolute value."""
        value = (self.read_coordinate(absolute_bits, size) if self.r.read_bit()
                 else previous + zigzag_decode(self.r.read_bits(short)))
        if not in_range(value, size):
            raise InvalidPayload("MCOimg v4 path coordinate is out of range")
        return value

    def read_orthogonal_path(self, style: Style) -> Path:
        closed = self.r.read_bit()
        short = DELTA_WIDTHS[self.r.read_bits(2)]
        count = self._path_count(closed)
        points = [self.read_point()]
        while len(points) < count:
            px, py = points[-1]
            vertical = self.r.read_bit()
            delta = zigzag_decode(self.r.read_bits(short))
            point = (px, py + delta) if vertical else (px + delta, py)
            self.check_point(point)
            points.append(point)
        return Path(path_points=tuple(points), closed=closed, style=style)

    def read_bounds(self) -> tuple[tuple[int, int], int, int, int, int]:
        """Origin and box, plus the bit widths points inside it will use."""
        origin = self.read_point()
        bounds_width = self.r.read_bits(self.x_bits) + 1
        bounds_height = self.r.read_bits(self.y_bits) + 1
        if (not in_range(origin[0] + bounds_width - 1, self.width)
                or not in_range(origin[1] + bounds_height - 1, self.height)):
            raise InvalidPayload(
                "MCOimg v4 path bounds are outside the coordinate range")
        return (origin, bounds_width, bounds_height,
                local_coordinate_bits(bounds_width),
                local_coordinate_bits(bounds_height))

    def read_bounds_path(self, style: Style) -> Path:
        closed = self.r.read_bit()
        count = self._path_count(closed)
        origin, bw, bh, lx, ly = self.read_bounds()
        points = [(origin[0] + self.read_local_coordinate(lx, bw),
                   origin[1] + self.read_local_coordinate(ly, bh))
                  for _ in range(count)]
        return Path(path_points=tuple(points), closed=closed, style=style)

    def read_bounds_delta_path(self, style: Style) -> Path:
        closed = self.r.read_bit()
        short = DELTA_WIDTHS[self.r.read_bits(2)]
        count = self._path_count(closed)
        origin, bw, bh, lx, ly = self.read_bounds()
        local = [(self.read_local_coordinate(lx, bw),
                  self.read_local_coordinate(ly, bh))]
        while len(local) < count:
            px, py = local[-1]
            point = (px + zigzag_decode(self.r.read_bits(short)),
                     py + zigzag_decode(self.r.read_bits(short)))
            if not (0 <= point[0] < bw and 0 <= point[1] < bh):
                raise InvalidPayload("MCOimg v4 coordinate is out of range")
            local.append(point)
        points = tuple((origin[0] + x, origin[1] + y) for x, y in local)
        return Path(path_points=points, closed=closed, style=style)

    def read_text(self, style: Style, align: int, font: int) -> Text:
        origin = self.read_point()
        mask = self.r.read_bits(TEXT_MASK_BITS)
        area_width = self.r.read_bits(self.x_bits) + 1 if mask & 0x01 else None
        if mask & 0x02:
            align = self.r.read_bits(TEXT_ALIGN_BITS)
            if align >= len(ALIGN_NAMES):
                raise InvalidPayload("Invalid MCOimg v4 text alignment")
        if mask & 0x04:
            font = self.r.read_bits(self.scalar_bits) + 1
        # The bit count travels ahead of the stream precisely because MCOtxt
        # is not self-terminating -- which is also what lets this build step
        # over the words it cannot read without losing its place.
        bit_length = self.r.read_compact_uint()
        if bit_length > self.r.remaining_bits:
            raise InvalidPayload("Unexpected end of v4 bits")
        bits = [self.r.read_bits(1) for _ in range(bit_length)]
        check_mcotxt_header(bits)
        return Text(origin=origin, area_width=area_width, font_size=font,
                    align=align, style=style)

    def read_raster_layer(self) -> RasterLayer:
        origin = self.read_point()
        header_high = self.r.read_bits(4)
        length = self.r.read_compact_uint()
        if length < 2:
            raise InvalidPayload("MCOimg v4 raster layer payload too short")
        payload = self.r.read_bytes(length)
        # The v3 header's low nibble is the palette profile, which the
        # document already states, so only the high nibble travels. The v3
        # decoder wants a nonce byte it never reads, so it gets a zero.
        body = bytes([0, (header_high << 4) | self.profile]) + payload
        try:
            image = decode_v3_body(body)
        except MCOImgError as exc:
            raise InvalidPayload(f"MCOimg v4 raster layer: {exc}") from exc
        if image.profile != self.profile:
            raise InvalidPayload(
                "MCOimg v4 raster layer palette profile mismatch")
        return RasterLayer(x=origin[0], y=origin[1], width=image.width,
                           height=image.height, pixels=tuple(image.pixels),
                           transparent=image.transparent_colour)


def _mcotxt_escaped_field(bits: list[int], at: int) -> tuple[int, int]:
    """One of MCOtxt's two escaped header fields: 3 bits, or 7 plus 8 more.

    MCOtxt packs most significant bit first while v4 packs least significant
    bit first, which is why its stream is embedded one bit at a time and why
    these are reassembled the other way round from everything else here.
    """
    if at + 3 > len(bits):
        raise InvalidPayload("Truncated MCOtxt header")
    value = 0
    for index in range(3):
        value = (value << 1) | bits[at + index]
    at += 3
    if value == 7:
        if at + 8 > len(bits):
            raise InvalidPayload("Truncated MCOtxt header")
        extra = 0
        for index in range(8):
            extra = (extra << 1) | bits[at + index]
        at += 8
        value = extra + 7
    return value, at


def check_mcotxt_header(bits: list[int]) -> None:
    """Reject a text stream this build could never read, as unsupported.

    The words are not decoded here, but the first two header fields still
    have to be looked at. A stream from a newer codec, or written against
    model tables that did not exist when this was written, is a missing
    feature rather than a damaged payload, and the sender deserves to be
    told which -- so the reference sorts them apart and so does this.
    """
    version, at = _mcotxt_escaped_field(bits, 0)
    if version != 1:
        raise Unsupported(f"MCOtxt: unknown codec version {version}")
    generation, _ = _mcotxt_escaped_field(bits, at)
    if generation != 0:
        raise Unsupported(f"MCOtxt: unsupported model generation {generation}")


def ellipse_third_from_depth(first: tuple[int, int], second: tuple[int, int],
                             depth: int) -> Optional[tuple[int, int]]:
    """Rebuild an ellipse's third control point from a signed depth.

    Integer arithmetic throughout, which the reference recommends over its
    own floating-point check: with `L` the axis length, the point exists
    only when `L` is a whole number and both numerators divide by `2L`.
    Floating point would have to pick a tolerance, and a tolerance is a
    decision two implementations can make differently.
    """
    dx = second[0] - first[0]
    dy = second[1] - first[1]
    square = dx * dx + dy * dy
    if square == 0:
        return None
    length = math.isqrt(square)
    if length * length != square:
        return None
    x_numerator = (first[0] + second[0]) * length - 2 * dy * depth
    y_numerator = (first[1] + second[1]) * length + 2 * dx * depth
    divisor = 2 * length
    if x_numerator % divisor or y_numerator % divisor:
        return None
    return (x_numerator // divisor, y_numerator // divisor)


def _read_byte_varuint7(data: bytes, offset: int) -> tuple[int, int]:
    """The tail's own integer: whole bytes, shortest form, at most five."""
    result = 0
    for index in range(5):
        if offset + index >= len(data):
            raise InvalidPayload("Truncated v4 transport tail")
        byte = data[offset + index]
        result |= (byte & 0x7F) << (7 * index)
        if not byte & 0x80:
            if index > 0 and (byte & 0x7F) == 0:
                raise InvalidPayload("Non-canonical v4 transport length")
            return result, offset + index + 1
    raise InvalidPayload("Over-long v4 transport length")


def decode_body(body: bytes) -> Document:
    """Decode a v4 body: nonce, canonical document, optional transport tail."""
    if not body:
        raise InvalidPayload("MCOimg v4 payload too short")
    reader = BitReader(body[1:])
    decoder = _Decoder(reader)
    document = decoder.read_document()
    reader.finish_byte()
    document.nonce = body[0]

    # Whatever follows the document's byte boundary is the tail. There is no
    # length for the document itself; you find its end by parsing it.
    tail = body[1 + reader.byte_offset:]
    if tail:
        flags = tail[0]
        if flags & ~0x03:
            raise InvalidPayload("Unknown v4 transport flags")
        offset = 1
        if flags & 0x01:
            length, offset = _read_byte_varuint7(tail, offset)
            if length <= 0:
                raise InvalidPayload("Empty v4 target name")
            if offset + length > len(tail):
                raise InvalidPayload("Truncated v4 target name")
            document.target_name = tail[offset:offset + length].decode(
                "utf-8", "replace")
            offset += length
        if flags & 0x02:
            if offset + 4 > len(tail):
                raise InvalidPayload("Truncated v4 reply timestamp")
            document.reply_timestamp = int.from_bytes(
                tail[offset:offset + 4], "little")
            offset += 4
        if offset != len(tail):
            raise InvalidPayload("Trailing v4 transport bytes")

    return document
