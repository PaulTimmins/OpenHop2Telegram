"""Draw a decoded MCOimg v4 document into a picture.

v3 hands you pixels; v4 hands you a paint-ordered list of shapes, so
something has to turn shapes back into pixels. That is this.

The spec fixes what matters and leaves the rest open: "geometry, non-zero
fill, square caps, and miter joins are normative. Antialiasing is
implementation-dependent." So the geometry here is exact and the edges are
hard. Hard edges are not a shortcut -- the output is a palette image with no
alpha channel, so there is nothing to blend *with*. Instead the drawing is
done straight at the final size, which buys smooth curves the same way a
bigger canvas does.

Strokes are painted as a union of per-segment quads and per-joint wedges
rather than as one outline polygon. The result is identical for the shapes
this format carries, and it stays correct when a path crosses itself, which
an outline-based stroker does not.

Text is the one thing not drawn: see `mcoimg_v4`. A document containing text
renders everything else and says what it left out.
"""

from __future__ import annotations

import math
from typing import Optional

from .mcoimg import Image
from .mcoimg_v4 import (
    Dot,
    Document,
    Ellipse,
    Figure,
    Group,
    Line,
    Path,
    RasterLayer,
    Rect,
    Text,
    Wave,
    white_colour,
)

# Past this, a miter spike is longer than it is useful and the joint is cut
# off square instead. Four is what most renderers settle on.
MITER_LIMIT = 4.0

# Curves are flattened to this many device pixels per segment, so a bigger
# picture automatically gets a smoother circle.
CURVE_TOLERANCE_PX = 1.5
MIN_CURVE_STEPS = 8
MAX_CURVE_STEPS = 720


class Canvas:
    """A palette-indexed pixel grid. Values are profile colour numbers."""

    __slots__ = ("width", "height", "pixels")

    def __init__(self, width: int, height: int, background: int) -> None:
        self.width = width
        self.height = height
        self.pixels = [background] * (width * height)

    def span(self, y: int, x0: float, x1: float, colour: int) -> None:
        """Paint one row between two device x positions, clipped."""
        if y < 0 or y >= self.height or x1 <= x0:
            return
        # A pixel belongs to the span when its centre is inside it, which is
        # the same rule the scanline fill uses to find the span at all.
        start = max(0, int(math.ceil(x0 - 0.5)))
        stop = min(self.width - 1, int(math.floor(x1 - 0.5)))
        if stop < start:
            return
        row = y * self.width
        self.pixels[row + start:row + stop + 1] = [colour] * (stop - start + 1)

    def fill_polygon(self, points: list[tuple[float, float]], colour: int) -> None:
        """Scanline fill with the non-zero winding rule."""
        if len(points) < 3:
            return
        top = max(0, int(math.floor(min(p[1] for p in points) - 0.5)))
        bottom = min(self.height - 1, int(math.ceil(max(p[1] for p in points) + 0.5)))
        count = len(points)
        for y in range(top, bottom + 1):
            centre = y + 0.5
            crossings: list[tuple[float, int]] = []
            for index in range(count):
                ax, ay = points[index]
                bx, by = points[(index + 1) % count]
                if ay == by:
                    continue
                if (ay <= centre < by) or (by <= centre < ay):
                    t = (centre - ay) / (by - ay)
                    crossings.append((ax + t * (bx - ax), 1 if by > ay else -1))
            if not crossings:
                continue
            crossings.sort()
            winding = 0
            for index in range(len(crossings) - 1):
                winding += crossings[index][1]
                if winding:
                    self.span(y, crossings[index][0], crossings[index + 1][0], colour)


def _unit(dx: float, dy: float) -> Optional[tuple[float, float]]:
    length = math.hypot(dx, dy)
    if length == 0:
        return None
    return dx / length, dy / length


def _curve_steps(length: float) -> int:
    return max(MIN_CURVE_STEPS,
               min(MAX_CURVE_STEPS, int(length / CURVE_TOLERANCE_PX) + 1))


class Renderer:
    def __init__(self, document: Document, scale: int) -> None:
        self.doc = document
        self.scale = scale
        background = document.background
        colour = (document.palette[background] if background is not None
                  else white_colour(document.profile))
        self.canvas = Canvas(document.width * scale, document.height * scale, colour)
        self.skipped_text = 0

    # -- coordinates --

    def device(self, point: tuple[int, int]) -> tuple[float, float]:
        """A control point as a device position.

        The half-cell offset is the format's: a point names a cell, and the
        line goes through the middle of it, not along its edge.
        """
        return ((point[0] + 0.5) * self.scale, (point[1] + 0.5) * self.scale)

    def stroke_width(self, width: int) -> float:
        return max(1.0, width * self.scale)

    # -- stroking --

    def stroke(self, points: list[tuple[float, float]], width: float,
               colour: int, *, closed: bool) -> None:
        """Paint a polyline: square caps at the ends, miter joints inside."""
        half = width / 2
        if len(points) == 1:
            self.disc(points[0], half, colour)
            return

        segments = list(zip(points, points[1:]))
        if closed and points[0] != points[-1]:
            segments.append((points[-1], points[0]))

        drawn = []
        for index, (start, end) in enumerate(segments):
            direction = _unit(end[0] - start[0], end[1] - start[1])
            if direction is None:
                continue
            drawn.append((start, end, direction))
            ux, uy = direction
            # Square caps belong to the ends of an open run, not to joints:
            # extending every segment would push spurious corners out of
            # sharp bends.
            back = half if (not closed and index == 0) else 0.0
            front = half if (not closed and index == len(segments) - 1) else 0.0
            ax, ay = start[0] - ux * back, start[1] - uy * back
            bx, by = end[0] + ux * front, end[1] + uy * front
            nx, ny = -uy * half, ux * half
            self.canvas.fill_polygon(
                [(ax + nx, ay + ny), (bx + nx, by + ny),
                 (bx - nx, by - ny), (ax - nx, ay - ny)], colour)

        joints = len(drawn) if closed else len(drawn) - 1
        for index in range(max(0, joints)):
            _, vertex, first = drawn[index]
            _, _, second = drawn[(index + 1) % len(drawn)]
            self.joint(vertex, first, second, half, colour)

    def joint(self, vertex: tuple[float, float], incoming: tuple[float, float],
              outgoing: tuple[float, float], half: float, colour: int) -> None:
        """Fill the wedge a miter joint leaves open on the outside of a turn."""
        cross = incoming[0] * outgoing[1] - incoming[1] * outgoing[0]
        if abs(cross) < 1e-12:
            return  # straight through, or a reversal: nothing is left open
        # The outside of the turn is the side the corner opens towards.
        sign = -1.0 if cross > 0 else 1.0
        n1 = (-incoming[1] * half * sign, incoming[0] * half * sign)
        n2 = (-outgoing[1] * half * sign, outgoing[0] * half * sign)
        corner1 = (vertex[0] + n1[0], vertex[1] + n1[1])
        corner2 = (vertex[0] + n2[0], vertex[1] + n2[1])

        bisector = _unit(n1[0] + n2[0], n1[1] + n2[1])
        wedge = [vertex, corner1, corner2]
        if bisector is not None:
            # cos of half the angle between the offsets gives the miter's
            # reach; a vanishing cosine is the spike the limit exists for.
            cosine = math.sqrt(max(0.0, (1 + (incoming[0] * outgoing[0]
                                              + incoming[1] * outgoing[1])) / 2))
            if cosine > 1e-6 and 1 / cosine <= MITER_LIMIT:
                reach = half / cosine
                point = (vertex[0] + bisector[0] * reach,
                         vertex[1] + bisector[1] * reach)
                wedge = [vertex, corner1, point, corner2]
        self.canvas.fill_polygon(wedge, colour)

    def disc(self, centre: tuple[float, float], radius: float, colour: int) -> None:
        steps = _curve_steps(2 * math.pi * radius)
        self.canvas.fill_polygon(
            [(centre[0] + radius * math.cos(2 * math.pi * i / steps),
              centre[1] + radius * math.sin(2 * math.pi * i / steps))
             for i in range(steps)], colour)

    # -- figures --

    def paint(self, figure: Figure) -> None:
        if isinstance(figure, Group):
            for child in figure.figures:
                self.paint(child)
            return
        if isinstance(figure, RasterLayer):
            self.blit(figure)
            return
        if isinstance(figure, Text):
            self.skipped_text += 1
            return

        style = figure.style
        fill = None if style.fill is None else self.doc.palette[style.fill]
        stroke = None if style.stroke is None else self.doc.palette[style.stroke]
        width = self.stroke_width(style.width)

        if isinstance(figure, Dot):
            # A dot is a disc whose diameter is the stroke width, so it is
            # the stroke colour that paints it and a fill means nothing.
            if stroke is not None:
                self.disc(self.device(figure.point), width / 2, stroke)
            return

        if isinstance(figure, Line):
            if stroke is not None:
                self.stroke([self.device(figure.start), self.device(figure.end)],
                            width, stroke, closed=False)
            return

        outline, closed = self.outline(figure)
        if not outline:
            return
        # An open filled path or wave is closed for the fill only; its
        # closing edge is drawn only when the figure says it is closed.
        if fill is not None and len(outline) >= 3:
            self.canvas.fill_polygon(outline, fill)
        if stroke is not None:
            self.stroke(outline, width, stroke, closed=closed)

    def outline(self, figure: Figure) -> tuple[list[tuple[float, float]], bool]:
        if isinstance(figure, Rect):
            first, second, third = figure.first, figure.second, figure.third
            # The fourth corner is the one that makes a parallelogram, and
            # the outline visits them in the order that does not cross.
            fourth = (first[0] + second[0] - third[0],
                      first[1] + second[1] - third[1])
            return [self.device(p) for p in (first, third, second, fourth)], True

        if isinstance(figure, Ellipse):
            outline = self.ellipse_outline(figure)
            # An ellipse too flat to show is drawn as its own axis, and an
            # axis is an open line: closing it would cost it its end caps.
            return outline, len(outline) > 2

        if isinstance(figure, Wave):
            return self.wave_outline(figure), figure.closed

        if isinstance(figure, Path):
            return [self.device(p) for p in figure.path_points], figure.closed

        return [], False

    def ellipse_outline(self, figure: Ellipse) -> list[tuple[float, float]]:
        """Centre, axis and the third point's distance from the axis line."""
        first = self.device(figure.first)
        second = self.device(figure.second)
        third = self.device(figure.third)
        centre = ((first[0] + second[0]) / 2, (first[1] + second[1]) / 2)
        axis = _unit(second[0] - first[0], second[1] - first[1])
        if axis is None:
            return []
        semi_major = math.hypot(second[0] - first[0], second[1] - first[1]) / 2
        normal = (-axis[1], axis[0])
        # Only the third point's distance from the axis counts; where it
        # sits along the axis is not part of the shape.
        semi_minor = abs((third[0] - centre[0]) * normal[0]
                         + (third[1] - centre[1]) * normal[1])
        if semi_minor < self.scale / 2:
            # The app draws an ellipse flatter than half a cell as its axis.
            return [first, second]
        steps = _curve_steps(math.pi * (semi_major + semi_minor))
        points = []
        for index in range(steps):
            angle = 2 * math.pi * index / steps
            cos, sin = math.cos(angle), math.sin(angle)
            points.append(
                (centre[0] + axis[0] * semi_major * cos + normal[0] * semi_minor * sin,
                 centre[1] + axis[1] * semi_major * cos + normal[1] * semi_minor * sin))
        return points

    def wave_outline(self, figure: Wave) -> list[tuple[float, float]]:
        """A quadratic Bezier whose arc passes through depth from the chord."""
        start = self.device(figure.start)
        end = self.device(figure.end)
        chord = _unit(end[0] - start[0], end[1] - start[1])
        if chord is None:
            return []  # no chord, no curve: the app draws nothing either
        normal = (-chord[1], chord[0])
        middle = ((start[0] + end[0]) / 2, (start[1] + end[1]) / 2)
        depth = figure.depth * self.scale
        # Twice the depth, because a quadratic curve reaches only halfway to
        # its control point.
        control = (middle[0] + normal[0] * 2 * depth,
                   middle[1] + normal[1] * 2 * depth)
        steps = _curve_steps(math.hypot(end[0] - start[0], end[1] - start[1])
                             + abs(depth) * 2)
        points = []
        for index in range(steps + 1):
            t = index / steps
            inverse = 1 - t
            points.append(
                (inverse * inverse * start[0] + 2 * inverse * t * control[0] + t * t * end[0],
                 inverse * inverse * start[1] + 2 * inverse * t * control[1] + t * t * end[1]))
        return points

    def blit(self, layer: RasterLayer) -> None:
        """Place a v3 image on the canvas, one source pixel per cell."""
        for row in range(layer.height):
            for column in range(layer.width):
                value = layer.pixels[row * layer.width + column]
                if layer.transparent is not None and value == layer.transparent:
                    continue
                x0 = (layer.x + column) * self.scale
                y0 = (layer.y + row) * self.scale
                for y in range(y0, y0 + self.scale):
                    self.canvas.span(y, x0, x0 + self.scale, value)

    def run(self) -> Canvas:
        for figure in self.doc.figures:
            self.paint(figure)
        return self.canvas


def pick_scale(document: Document, min_side: int = 320) -> int:
    """Draw big enough that a 16-cell drawing is not a postage stamp."""
    smallest = max(1, min(document.width, document.height))
    return max(1, min(16, -(-min_side // smallest)))


def render(document: Document, *, scale: Optional[int] = None,
           min_side: int = 320) -> tuple[Image, int]:
    """Draw the document. Returns the picture and how many texts were left out."""
    chosen = scale if scale and scale > 0 else pick_scale(document, min_side)
    renderer = Renderer(document, chosen)
    canvas = renderer.run()
    image = Image(width=canvas.width, height=canvas.height,
                  profile=document.profile, pixels=canvas.pixels)
    return image, renderer.skipped_text
