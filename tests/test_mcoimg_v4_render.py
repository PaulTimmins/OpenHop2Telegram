"""Checks the MCOimg v4 rasteriser.

The vector suite proves the decoder reads the format; this proves the shapes
end up in the right pixels. Documents are built straight from the dataclasses
rather than from wire bytes, so a failure here points at the drawing and not
at the parsing.

Every document in the generated vector set is also drawn, which is the only
cheap way to find the shape that divides by zero.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

VECTORS = ROOT / "tests" / "fixtures" / "mcoimg-v4-vectors.json"

passed = 0
failed: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    global passed
    if condition:
        passed += 1
    else:
        failed.append(f"{label}{': ' + detail if detail else ''}")


def _load_relay_module(name: str):
    """Import one relay module without running the package's __init__."""
    if "relay" not in sys.modules:
        package = types.ModuleType("relay")
        package.__path__ = [str(ROOT / "relay")]
        sys.modules["relay"] = package
    full = f"relay.{name}"
    if full in sys.modules:
        return sys.modules[full]
    spec = importlib.util.spec_from_file_location(full, ROOT / "relay" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[full] = module
    spec.loader.exec_module(module)
    return module


_load_relay_module("mcoimg_palettes")
_load_relay_module("mcoimg")
v4 = _load_relay_module("mcoimg_v4")
render = _load_relay_module("mcoimg_v4_render")

# Two numberings meet in this format and mixing them up is the easiest
# mistake to make: a style names a *local* palette index, while a raster
# layer's pixels and the rendered image carry *profile* colours. These
# documents use a palette that keeps the two visibly apart, so a test that
# confused them would fail rather than pass by luck.
PROFILE = 2  # master8
WHITE, BLACK, RED, GREEN = 0, 2, 3, 4          # profile colours
PALETTE = [WHITE, BLACK, RED, GREEN]
L_WHITE, L_BLACK, L_RED, L_GREEN = 0, 1, 2, 3  # the same four, locally


def document(figures, *, width=16, height=16, background=0, palette=None):
    return v4.Document(
        mode=v4.MODE_VECTOR, width=width, height=height, profile=PROFILE,
        palette=palette if palette is not None else list(PALETTE),
        background=background, figures=list(figures))


def style(*, fill=None, stroke=None, width=1):
    return v4.Style(fill=fill, stroke=stroke, width=width)


def draw(doc, scale=4):
    """Render and return a reader for the cell at (x, y)."""
    image, skipped = render.render(doc, scale=scale)

    def cell(x: int, y: int) -> int:
        # Sample the middle of the cell, away from any boundary rounding.
        px = x * scale + scale // 2
        py = y * scale + scale // 2
        return image.pixels[py * image.width + px]

    return image, cell, skipped


def main() -> int:
    # --- the canvas itself ---

    image, cell, skipped = draw(document([]))
    check("an empty document is all background",
          set(image.pixels) == {WHITE} and skipped == 0)
    check("the canvas is the document scaled",
          (image.width, image.height) == (64, 64),
          f"{image.width}x{image.height}")

    image, cell, _ = draw(document([], background=L_BLACK))
    check("the background colour is painted", set(image.pixels) == {BLACK})

    image, _, _ = draw(document([], background=None))
    check("a transparent background falls back to white",
          set(image.pixels) == {WHITE})

    # --- dots ---

    doc = document([v4.Dot(point=(3, 5), style=style(stroke=L_BLACK))])
    _, cell, _ = draw(doc)
    check("a dot lands on its own cell", cell(3, 5) == BLACK)
    check("a dot leaves its neighbours alone",
          cell(2, 5) == WHITE and cell(4, 5) == WHITE and cell(3, 4) == WHITE)

    doc = document([v4.Dot(point=(5, 5), style=style(stroke=L_BLACK, width=3))])
    _, cell, _ = draw(doc)
    check("a wide dot covers three cells across",
          all(cell(x, 5) == BLACK for x in (4, 5, 6)) and cell(3, 5) == WHITE)

    doc = document([v4.Dot(point=(3, 3), style=style(fill=L_BLACK))])
    image, _, _ = draw(doc)
    check("a dot with no stroke draws nothing", set(image.pixels) == {WHITE})

    # --- lines ---

    doc = document([v4.Line(start=(2, 8), end=(13, 8), style=style(stroke=L_BLACK))])
    _, cell, _ = draw(doc)
    check("a horizontal line covers its run",
          all(cell(x, 8) == BLACK for x in range(2, 14)))
    check("a line stops where it ends",
          cell(1, 8) == WHITE and cell(14, 8) == WHITE)
    check("a line stays on its row", cell(7, 7) == WHITE and cell(7, 9) == WHITE)

    doc = document([v4.Line(start=(2, 2), end=(5, 2), style=style(fill=L_BLACK))])
    image, _, _ = draw(doc)
    check("a line with no stroke draws nothing", set(image.pixels) == {WHITE})

    # --- filled areas ---

    rect = v4.Rect(first=(2, 2), second=(9, 7), third=(9, 2),
                   style=style(fill=L_BLACK))
    _, cell, _ = draw(document([rect]))
    check("a filled rectangle covers its inside",
          all(cell(x, y) == BLACK for x in range(3, 9) for y in range(3, 7)))
    check("a filled rectangle stops at its edge",
          cell(1, 4) == WHITE and cell(10, 4) == WHITE and cell(5, 1) == WHITE)

    # The fourth corner is the one that completes the parallelogram, which is
    # what makes a sheared rectangle come out sheared instead of crossed.
    sheared = v4.Rect(first=(2, 2), second=(12, 8), third=(10, 2),
                      style=style(fill=L_RED))
    _, cell, _ = draw(document([sheared]))
    check("a sheared rectangle leans", cell(7, 3) == RED and cell(3, 7) == WHITE)

    # --- paint order ---

    doc = document([
        v4.Rect(first=(1, 1), second=(14, 14), third=(14, 1), style=style(fill=L_BLACK)),
        v4.Rect(first=(4, 4), second=(11, 11), third=(11, 4), style=style(fill=L_RED)),
    ])
    _, cell, _ = draw(doc)
    check("later figures paint over earlier ones",
          cell(7, 7) == RED and cell(2, 2) == BLACK)

    # --- stroke and fill together ---

    doc = document([v4.Rect(first=(2, 2), second=(9, 9), third=(9, 2),
                            style=style(fill=L_RED, stroke=L_BLACK))])
    _, cell, _ = draw(doc)
    check("a shape is filled and then outlined",
          cell(5, 5) == RED and cell(2, 5) == BLACK)

    # --- non-zero winding ---

    # A pentagram is the test that tells the two fill rules apart: its
    # outline winds twice around the middle, so the non-zero rule fills the
    # centre and the even-odd rule would leave a pentagon-shaped hole.
    pentagram = v4.Path(
        path_points=((8, 2), (12, 13), (2, 6), (14, 6), (4, 13)),
        closed=True, style=style(fill=L_BLACK))
    _, cell, _ = draw(document([pentagram]))
    check("a doubly-wound path fills its middle, not just its points",
          cell(8, 8) == BLACK)
    check("a point of the star is filled", cell(8, 4) == BLACK)
    check("the gap between two points is not", cell(1, 2) == WHITE)

    # A bowtie's two lobes wind opposite ways and meet at a single point.
    bowtie = v4.Path(path_points=((2, 2), (12, 12), (12, 2), (2, 12)),
                     closed=True, style=style(fill=L_BLACK))
    _, cell, _ = draw(document([bowtie]))
    check("both lobes of a self-crossing path fill",
          cell(3, 7) == BLACK and cell(11, 7) == BLACK)
    check("a bowtie leaves the space above the crossing empty",
          cell(7, 3) == WHITE)

    # --- open shapes ---

    open_path = v4.Path(path_points=((2, 2), (12, 2), (12, 12)),
                        closed=False, style=style(stroke=L_BLACK))
    _, cell, _ = draw(document([open_path]))
    check("an open path is not closed up",
          cell(7, 2) == BLACK and cell(12, 7) == BLACK and cell(7, 7) == WHITE)

    closed_path = v4.Path(path_points=((2, 2), (12, 2), (12, 12)),
                          closed=True, style=style(stroke=L_BLACK))
    _, cell, _ = draw(document([closed_path]))
    check("a closed path draws its closing edge", cell(7, 7) == BLACK)

    filled_open = v4.Path(path_points=((2, 2), (12, 2), (12, 12)),
                          closed=False, style=style(fill=L_BLACK))
    _, cell, _ = draw(document([filled_open]))
    check("an open path is closed for the fill only", cell(9, 5) == BLACK)

    # --- ellipses ---

    ellipse = v4.Ellipse(first=(2, 8), second=(13, 8), third=(7, 3),
                         style=style(fill=L_BLACK))
    _, cell, _ = draw(document([ellipse]))
    check("an ellipse fills its middle", cell(7, 8) == BLACK)
    check("an ellipse leaves its corners alone",
          cell(2, 3) == WHITE and cell(13, 13) == WHITE)

    flat = v4.Ellipse(first=(2, 8), second=(13, 8), third=(7, 8),
                      style=style(stroke=L_BLACK))
    _, cell, _ = draw(document([flat]))
    check("an ellipse too flat to see is drawn as its axis",
          cell(7, 8) == BLACK and cell(7, 6) == WHITE)

    # --- waves ---

    wave = v4.Wave(start=(2, 12), end=(13, 12), depth=-4, closed=False,
                   style=style(stroke=L_BLACK))
    _, cell, _ = draw(document([wave]))
    check("a wave bows towards its depth",
          cell(7, 8) == BLACK and cell(7, 12) == WHITE)

    mirrored = v4.Wave(start=(2, 4), end=(13, 4), depth=4, closed=False,
                       style=style(stroke=L_BLACK))
    _, cell, _ = draw(document([mirrored]))
    check("a wave bows the other way for a positive depth", cell(7, 8) == BLACK)

    # --- groups ---

    group = v4.Group(figures=(
        v4.Dot(point=(3, 3), style=style(stroke=L_BLACK)),
        v4.Dot(point=(12, 12), style=style(stroke=L_GREEN)),
    ), style=style())
    _, cell, _ = draw(document([group]))
    check("every figure in a group is drawn",
          cell(3, 3) == BLACK and cell(12, 12) == GREEN)

    # --- raster layers ---

    layer = v4.RasterLayer(x=4, y=4, width=2, height=2,
                           pixels=(BLACK, RED, RED, BLACK), transparent=None,
                           style=style())
    _, cell, _ = draw(document([layer]))
    check("a raster layer lands at its origin",
          cell(4, 4) == BLACK and cell(5, 4) == RED
          and cell(4, 5) == RED and cell(5, 5) == BLACK)
    check("a raster layer does not spill", cell(6, 4) == WHITE)

    see_through = v4.RasterLayer(x=4, y=4, width=2, height=2,
                                 pixels=(BLACK, RED, RED, BLACK),
                                 transparent=RED, style=style())
    _, cell, _ = draw(document([see_through], background=0))
    check("a raster layer's transparent colour shows the background",
          cell(4, 4) == BLACK and cell(5, 4) == WHITE)

    # --- text ---

    text = v4.Text(origin=(2, 8), area_width=12, font_size=5, align=0,
                   style=style(stroke=L_BLACK))
    image, _, skipped = draw(document([text]))
    check("a text figure is counted as left out", skipped == 1)
    check("a text figure draws nothing", set(image.pixels) == {WHITE})

    _, _, skipped = draw(document([text, text, v4.Dot(point=(1, 1),
                                                      style=style(stroke=L_BLACK))]))
    check("every skipped text is counted", skipped == 2)

    # --- clipping ---

    # Overscan is part of the format: a figure may be anchored outside the
    # canvas, and what falls off the edge is dropped rather than wrapped.
    outside = v4.Dot(point=(-3, -3), style=style(stroke=L_BLACK))
    image, cell, _ = draw(document([outside]))
    check("a figure off the canvas paints nothing", set(image.pixels) == {WHITE})

    straddling = v4.Rect(first=(-4, 6), second=(6, 10), third=(6, 6),
                         style=style(fill=L_BLACK))
    _, cell, _ = draw(document([straddling]))
    check("a figure straddling the edge keeps the part that fits",
          cell(0, 8) == BLACK and cell(5, 8) == BLACK and cell(8, 8) == WHITE)

    # --- scaling ---

    check("a small drawing is scaled up",
          render.pick_scale(document([], width=16, height=16), 320) == 16)
    check("scale is capped so a big canvas stays sane",
          render.pick_scale(document([], width=256, height=256), 320) == 2)
    check("a wide canvas scales on its short side",
          render.pick_scale(document([], width=200, height=10), 320) == 16)

    image, _, _ = draw(document([]), scale=1)
    check("an explicit scale is obeyed", (image.width, image.height) == (16, 16))

    doc = document([v4.Dot(point=(3, 5), style=style(stroke=L_BLACK))])
    big, _ = render.render(doc, scale=8)
    check("scaling draws bigger rather than blockier",
          big.width == 128 and big.pixels[(5 * 8 + 4) * 128 + 3 * 8 + 4] == BLACK)

    # --- a non-square canvas, where the two axes could be confused ---

    doc = document([v4.Dot(point=(1, 9), style=style(stroke=L_BLACK))],
                   width=4, height=12)
    image, cell, _ = draw(doc, scale=3)
    check("a tall canvas is not transposed",
          (image.width, image.height) == (12, 36) and cell(1, 9) == BLACK)

    # --- every generated document draws ---

    vectors = json.loads(VECTORS.read_text())["vectors"]
    drawn = texts = 0
    for vector in vectors:
        if vector["kind"] == "reject":
            continue
        body = (bytes.fromhex(vector["body"]) if "body" in vector
                else bytes([0]) + bytes.fromhex(vector["canonicalDocument"]))
        try:
            decoded = v4.decode_body(body)
            image, skipped = render.render(decoded)
            png = image.to_png(scale=1)
        except Exception as exc:  # noqa: BLE001
            check(f"draws {vector['name']}", False, f"{type(exc).__name__}: {exc}")
            continue
        if png[:4] != b"\x89PNG":
            check(f"draws {vector['name']}", False, "not a PNG")
            continue
        drawn += 1
        texts += skipped
    expected = sum(1 for v in vectors if v["kind"] != "reject")
    check(f"all {expected} generated documents draw to a PNG",
          drawn == expected, f"{drawn} did")
    check("the generated set exercises a skipped text", texts > 0)

    print(f"{passed} checks passed, {len(failed)} failed")
    for line in failed:
        print(f"  FAIL {line}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
