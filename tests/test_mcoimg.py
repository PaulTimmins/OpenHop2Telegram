#!/usr/bin/env python3
"""Conformance check for the MCOimg v3 decoder.

Run it directly; there is no test framework in this project:

    python3 tests/test_mcoimg.py

`fixtures/mcoimg-v3-decoder-fixtures.json` is the upstream suite, copied
verbatim from HDDen/meshcore-open `docs/mcoimg-js/tests/` (MIT, copyright
zjs81). Between them the 39 cases exercise all eight containers and all
sixteen block algorithms, which is the only reason a port of a format this
size is maintainable: if upstream changes something, this tells us.

Each fixture is decoded by all three routes -- the `im3:` text, the bare body,
and the app payload with its subtype byte -- because they are separate entry
points and only one of them is what arrives over the air.
"""

from __future__ import annotations

import base64
import importlib.util
import json
import sys
import types
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _load_relay_module(name: str):
    """Import one relay module without running the package's __init__.

    `relay/__init__.py` pulls in the Telegram client and so httpx, which the
    decoder does not need. Requiring the daemon's dependencies to check a pure
    bit-twiddling port would mean this never gets run on a laptop.
    """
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


mcoimg = _load_relay_module("mcoimg")
_palettes = _load_relay_module("mcoimg_palettes")
DYNAMIC_GLOBAL512_RGB = _palettes.DYNAMIC_GLOBAL512_RGB
DYNAMIC_GLOBAL_INDICES = _palettes.DYNAMIC_GLOBAL_INDICES
FIXED_PALETTES = _palettes.FIXED_PALETTES

FIXTURES = Path(__file__).parent / "fixtures" / "mcoimg-v3-decoder-fixtures.json"

passed = 0
failed: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    global passed
    if condition:
        passed += 1
    else:
        failed.append(f"{name}: {detail}" if detail else name)


def png_chunks(png: bytes) -> list[str]:
    """Walk a PNG, verifying every CRC, and return the chunk names."""
    assert png[:8] == b"\x89PNG\r\n\x1a\n", "bad signature"
    names: list[str] = []
    index = 8
    while index < len(png):
        length = int.from_bytes(png[index:index + 4], "big")
        kind = png[index + 4:index + 8]
        data = png[index + 8:index + 8 + length]
        crc = int.from_bytes(png[index + 8 + length:index + 12 + length], "big")
        assert crc == zlib.crc32(kind + data) & 0xFFFFFFFF, f"bad CRC on {kind!r}"
        names.append(kind.decode())
        index += 12 + length
    return names


def main() -> int:
    fixtures = json.loads(FIXTURES.read_text())["fixtures"]

    for fixture in fixtures:
        name = fixture["name"]
        try:
            image = mcoimg.decode_text(fixture["text"])
        except Exception as exc:  # noqa: BLE001 - a failure is the result
            failed.append(f"{name}: decode_text raised {type(exc).__name__}: {exc}")
            continue

        check(f"{name} width", image.width == fixture["width"])
        check(f"{name} height", image.height == fixture["height"])
        check(f"{name} profile", image.profile_name == fixture["paletteProfile"],
              f"{image.profile_name} != {fixture['paletteProfile']}")
        check(f"{name} pixels", image.pixels == fixture["pixels"])
        check(f"{name} transparent",
              image.transparent_colour == fixture["transparentColor"])
        check(f"{name} container",
              mcoimg.CONTAINER_NAMES[image.container] == fixture["container"],
              f"{mcoimg.CONTAINER_NAMES[image.container]} != {fixture['container']}")
        if fixture.get("algorithm"):
            check(f"{name} algorithm",
                  mcoimg.ALGORITHM_NAMES[image.algorithm] == fixture["algorithm"],
                  f"{mcoimg.ALGORITHM_NAMES[image.algorithm]} != {fixture['algorithm']}")

        body = mcoimg.decode_body(base64.b64decode(fixture["bodyBase64"]))
        check(f"{name} via body", body.pixels == image.pixels)
        payload = mcoimg.decode_app_payload(base64.b64decode(fixture["appPayloadBase64"]))
        check(f"{name} via app payload", payload.pixels == image.pixels)

        # Every colour must resolve; an out-of-range index would raise here.
        try:
            for value in set(image.pixels):
                image.rgb(value)
            check(f"{name} colours resolve", True)
        except Exception as exc:  # noqa: BLE001
            check(f"{name} colours resolve", False, str(exc))

        try:
            check(f"{name} png", png_chunks(image.to_png())[:1] == ["IHDR"])
        except AssertionError as exc:
            check(f"{name} png", False, str(exc))

    # --- palette tables ---------------------------------------------------
    # Fixed profile sizes must match what the decoder's bit widths assume.
    for profile, palette in FIXED_PALETTES.items():
        check(f"palette size {mcoimg.PROFILE_NAMES[profile]}",
              len(palette) == mcoimg._palette_size(profile))
        check(f"palette white {mcoimg.PROFILE_NAMES[profile]}",
              palette[0] == 0xFFFFFF)
    check("global512 length", len(DYNAMIC_GLOBAL512_RGB) == 512)
    check("global512 white", DYNAMIC_GLOBAL512_RGB[0] == 0xFFFFFF)
    for profile, indices in DYNAMIC_GLOBAL_INDICES.items():
        check(f"dynamic size {mcoimg.PROFILE_NAMES[profile]}",
              len(indices) == mcoimg._palette_size(profile))
        check(f"dynamic distinct {mcoimg.PROFILE_NAMES[profile]}",
              len(set(indices)) == len(indices))
        check(f"dynamic in range {mcoimg.PROFILE_NAMES[profile]}",
              all(0 <= i < 512 for i in indices))
    # The 8-entry dynamic window is master8 by another name. If either table
    # were transcribed wrong this would almost certainly break.
    check("dynamic8 matches master8",
          [DYNAMIC_GLOBAL512_RGB[i] for i in DYNAMIC_GLOBAL_INDICES[9]]
          == list(FIXED_PALETTES[mcoimg.PROFILE_MASTER8]))

    # --- classify ---------------------------------------------------------
    sample = fixtures[0]["text"]
    check("classify im3", (p := mcoimg.classify(sample)) is not None and p.version == 3)
    check("classify im4", (p := mcoimg.classify("im4:AAAA")) is not None and p.version == 4)
    check("classify trims", mcoimg.classify(f"  {sample}  ") is not None)
    check("classify rejects prefixed", mcoimg.classify(f"MC@Alice: {sample}") is None)
    check("classify rejects uppercase", mcoimg.classify(sample.replace("im3:", "IM3:")) is None)
    check("classify rejects trailing text", mcoimg.classify(f"{sample} hi") is None)
    check("classify rejects bare prefix", mcoimg.classify("im3:") is None)
    check("classify rejects plain text", mcoimg.classify("hello everyone") is None)
    check("classify rejects overlong",
          mcoimg.classify("im3:" + "A" * mcoimg.MAX_PAYLOAD_CHARS) is None)
    check("classify keeps sender None", mcoimg.classify(sample).sender is None)

    # --- sender prefix, for MeshCore group text ---------------------------
    named = mcoimg.classify(f"Alice: {sample}", allow_sender_prefix=True)
    check("sender prefix parsed", named is not None and named.sender == "Alice")
    check("sender prefix strips name", named is not None and named.text == sample)
    check("sender prefix decodes", named is not None
          and mcoimg.decode_text(named.text).width > 0)
    check("sender prefix off by default",
          mcoimg.classify(f"Alice: {sample}") is None)
    check("sender prefix allows spaces in name",
          (p := mcoimg.classify(f"Paul - Boston Edison: {sample}",
                                allow_sender_prefix=True)) is not None
          and p.sender == "Paul - Boston Edison")
    check("sender prefix rejects two colons",
          mcoimg.classify(f"a: b: {sample}", allow_sender_prefix=True) is None)
    check("sender prefix rejects trailing text",
          mcoimg.classify(f"Alice: {sample} hi", allow_sender_prefix=True) is None)
    check("sender prefix rejects empty name",
          mcoimg.classify(f": {sample}", allow_sender_prefix=True) is None)
    check("sender prefix rejects long name",
          mcoimg.classify(f"{'n' * 80}: {sample}", allow_sender_prefix=True) is None)
    check("sender prefix rejects plain chatter",
          mcoimg.classify("Alice: morning all", allow_sender_prefix=True) is None)
    check("sender prefix still rejects uppercase",
          mcoimg.classify(f"Alice: {sample.replace('im3:', 'IM3:')}",
                          allow_sender_prefix=True) is None)
    check("sender prefix works for im4",
          (p := mcoimg.classify("Bob: im4:AAAA", allow_sender_prefix=True)) is not None
          and p.version == 4 and p.sender == "Bob")

    # --- render -----------------------------------------------------------
    png, description = mcoimg.render(mcoimg.classify(sample))
    check("render returns png", png is not None and png[:4] == b"\x89PNG")
    check("render describes size", "x" in description)
    png, description = mcoimg.render(mcoimg.Payload(version=4, text="im4:AAAA"))
    check("render calls a truncated im4 undecodable",
          png is None and "undecodable" in description, description)
    png, description = mcoimg.render(mcoimg.Payload(version=3, text="im3:!!!!!!!!"))
    check("render survives junk", png is None and "undecodable" in description)

    # --- scaling ----------------------------------------------------------
    image = mcoimg.decode_text(sample)
    unscaled = image.to_png(scale=1)
    check("scale 1 keeps size",
          int.from_bytes(unscaled[16:20], "big") == image.width)
    scaled = image.to_png(scale=4)
    check("scale 4 multiplies",
          int.from_bytes(scaled[16:20], "big") == image.width * 4
          and int.from_bytes(scaled[20:24], "big") == image.height * 4)
    check("default scale is an upscale",
          int.from_bytes(image.to_png()[16:20], "big") >= image.width)

    # --- malformed input --------------------------------------------------
    for bad, label in [
        ("im3:", "empty payload"),
        ("im3:AB", "truncated"),
        ("im3:" + sample[4:] + "AA", "trailing bytes"),
        ("not a payload", "missing prefix"),
    ]:
        try:
            mcoimg.decode_text(bad)
            check(f"rejects {label}", False, "decoded without error")
        except mcoimg.MCOImgError:
            check(f"rejects {label}", True)
        except Exception as exc:  # noqa: BLE001
            check(f"rejects {label}", False, f"raised {type(exc).__name__}: {exc}")

    # An im4 app payload must say so rather than claim corruption.
    try:
        mcoimg.decode_app_payload(bytes([mcoimg.SUBTYPE_VERSION_V4, 0, 0, 0]))
        check("im4 payload is Unsupported", False, "decoded without error")
    except mcoimg.Unsupported:
        check("im4 payload is Unsupported", True)
    except Exception as exc:  # noqa: BLE001
        check("im4 payload is Unsupported", False, f"raised {type(exc).__name__}")

    # --- the binary channel route ---------------------------------------
    #
    # The envelope is built here rather than captured, because the fixtures
    # are app payloads: an envelope is a length, a name and one of those.

    def leb128(value: int) -> bytes:
        out = bytearray()
        while True:
            byte, value = value & 0x7F, value >> 7
            out.append(byte | 0x80 if value else byte)
            if not value:
                return bytes(out)

    envelope_ok = True
    for fixture in fixtures:
        app = base64.b64decode(fixture["appPayloadBase64"])
        # An ASCII name, one needing multi-byte UTF-8, and one long enough to
        # push the length varuint to two bytes.
        for name in ("Alice", "", "\u03a9\u03bc\u03ad\u03b3\u03b1 \U0001f6f0", "x" * 200):
            raw = name.encode()
            got_name, got_app = mcoimg.split_channel_payload(leb128(len(raw)) + raw + app)
            if got_app != app or got_name != (name or None):
                envelope_ok = False
                check(f"envelope round-trip {fixture['name']!r} as {name!r}", False)
                break
        if not envelope_ok:
            break
    check(f"envelope round-trips all {len(fixtures)} fixtures under four names",
          envelope_ok)
    check("a 200-byte name needs a two-byte length", len(leb128(200)) == 2)

    for label, raw in (
        ("an empty envelope", b""),
        ("a name running past the end", leb128(10) + b"ab"),
        ("an over-long length", b"\x80\x80\x80\x80\x80\x01"),
    ):
        try:
            mcoimg.split_channel_payload(raw)
            check(f"rejects {label}", False, "parsed without error")
        except mcoimg.MCOImgError:
            check(f"rejects {label}", True)

    # 0x0120 is a namespace shared with other apps, so the subtype byte is
    # what says a payload is a picture. Getting this wrong means announcing
    # someone else's telemetry as a broken image.
    check("v3 subtype is ours", mcoimg.is_mcoimg(bytes([mcoimg.SUBTYPE_VERSION_V3, 0])))
    check("v4 subtype is ours", mcoimg.is_mcoimg(bytes([mcoimg.SUBTYPE_VERSION_V4, 0])))
    check("another app's subtype is not", not mcoimg.is_mcoimg(b"\x42\x00"))
    check("an empty payload is not", not mcoimg.is_mcoimg(b""))

    png, description = mcoimg.render_app_payload(
        base64.b64decode(fixtures[0]["appPayloadBase64"]))
    check("render_app_payload draws a picture",
          png is not None and png[:4] == b"\x89PNG", description)
    png, description = mcoimg.render_app_payload(bytes([mcoimg.SUBTYPE_VERSION_V4, 0, 0]))
    check("render_app_payload calls truncated v4 undecodable",
          png is None and "undecodable" in description, description)
    # A real v4 document, over the binary route, end to end. The bytes are a
    # 16x16 master8 drawing from the generated conformance vectors: two dots.
    v4_body = bytes.fromhex("00080f22248ee003")
    png, description = mcoimg.render_app_payload(
        bytes([mcoimg.SUBTYPE_VERSION_V4]) + v4_body)
    check("render_app_payload draws a v4 document",
          png is not None and png[:4] == b"\x89PNG", description)
    check("a v4 drawing is described as one",
          "drawing" in description and "16x16" in description, description)
    png, description = mcoimg.render_app_payload(
        bytes([mcoimg.SUBTYPE_VERSION_V3, 0xFF, 0xFF]))
    check("render_app_payload calls junk undecodable",
          png is None and "undecodable" in description, description)

    print(f"{passed} checks passed, {len(failed)} failed "
          f"(over {len(fixtures)} upstream fixtures)")
    for failure in failed:
        print(f"  FAIL {failure}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
