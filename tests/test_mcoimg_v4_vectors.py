#!/usr/bin/env python3
"""Runs the MCOimg v4 decoder against the generated conformance vectors.

Two jobs. First the fixture set itself is checked for shape and coverage:
it is generated rather than written, by
`scripts/generate_mcoimg_v4_vectors.py` against a moving upstream, so a
regeneration that quietly produced half the vectors would otherwise look like
success. Then every vector is decoded and compared with what the reference
Dart produced from the same bytes.

The comparison is the reference's own document dump, figure for figure, which
is why the port's `describe()` reproduces that format exactly rather than
inventing a prettier one.

Two fields are compared only on `decode` vectors. An `encode` vector records
the encoder's *input* document, whose palette may hold colours the drawing
never uses and whose mode is the one the encoder is about to overwrite; both
legitimately differ from anything a decoder can produce.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
import types
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

VECTORS = ROOT / "tests" / "fixtures" / "mcoimg-v4-vectors.json"


def _load_relay_module(name: str):
    """Import one relay module without running the package's __init__.

    Same reason as the other suites: `relay/__init__.py` pulls in httpx, and
    a pure decoder should be checkable on a laptop without the daemon's
    dependencies installed.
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

# What the suite covered when it was generated from tag 9.5.3-mod-1.14.0.
# A later tag may legitimately add more; losing any of these is a regression.
EXPECT_KINDS = {"decode", "encode", "reject"}
EXPECT_FIGURES = {"dot", "line", "rect", "ellipse", "wave", "path", "group",
                  "raster", "text"}
EXPECT_PROFILES = {"mono", "master4", "master8", "master16", "master32",
                   "master64", "grayscale8", "grayscale16", "grayscale32",
                   "dynamicGlobal8", "dynamicGlobal16", "dynamicGlobal32",
                   "dynamicGlobal64", "dynamicGlobal128", "dynamicGlobal256",
                   "dynamicGlobal512"}
EXPECT_MODES = {"vector", "mixed"}
EXPECT_FAILURES = {"MCOImageInvalidPayloadException",
                   "MCOImageUnsupportedFormatException"}

passed = 0
failed: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    global passed
    if condition:
        passed += 1
    else:
        failed.append(f"{name}{(': ' + detail) if detail else ''}")


# A text figure's words are not decoded here -- that would mean MCOtxt and a
# font the format never sends -- so the quoted string is blanked on both
# sides before comparing. Everything else about a text figure is checked.
_QUOTED = re.compile(r'"(?:[^"\\]|\\.)*"')


def _without_words(line: str) -> str:
    return _QUOTED.sub('""', line)


def check_decoder(vectors: list[dict]) -> None:
    mcoimg_v4 = _load_relay_module("mcoimg_v4")
    mcoimg = sys.modules["relay.mcoimg"]

    decoded = rejected = 0
    for vector in vectors:
        name = vector["name"]
        # An encode vector has no body; the canonical document is a body
        # once a nonce is in front of it, which is what the format says.
        body = (bytes.fromhex(vector["body"]) if "body" in vector
                else bytes([0]) + bytes.fromhex(vector["canonicalDocument"]))

        if vector["kind"] == "reject":
            wanted = (mcoimg_v4.Unsupported
                      if vector["failure"] == "MCOImageUnsupportedFormatException"
                      else mcoimg.InvalidPayload)
            try:
                mcoimg_v4.decode_body(body)
                check(f"rejects {name}", False, "decoded without error")
            except wanted:
                rejected += 1
            except Exception as exc:  # noqa: BLE001
                check(f"rejects {name}", False,
                      f"wanted {vector['failure']}, got {type(exc).__name__}: {exc}")
            continue

        try:
            document = mcoimg_v4.decode_body(body)
        except Exception as exc:  # noqa: BLE001
            check(f"decodes {name}", False, f"{type(exc).__name__}: {exc}")
            continue

        problems = []
        if (document.width, document.height) != (vector["width"], vector["height"]):
            problems.append(f"{document.width}x{document.height} "
                            f"vs {vector['width']}x{vector['height']}")
        if mcoimg_v4.profile_name(document.profile) != vector["paletteProfile"]:
            problems.append(f"profile {mcoimg_v4.profile_name(document.profile)}")
        background = (None if document.background is None
                      else document.palette[document.background])
        if background != vector["background"]:
            problems.append(f"background {background} vs {vector['background']}")
        if vector["kind"] == "decode":
            mode = "mixed" if document.is_mixed else "vector"
            if mode != vector["mode"]:
                problems.append(f"mode {mode} vs {vector['mode']}")
            if document.palette != vector["palette"]:
                problems.append(f"palette {document.palette} vs {vector['palette']}")

        got = [_without_words(line) for line in document.describe()]
        want = [_without_words(line) for line in vector["figures"]]
        if got != want:
            for index, (left, right) in enumerate(zip(got, want)):
                if left != right:
                    problems.append(f"figure {index}: {left!r} vs {right!r}")
                    break
            else:
                problems.append(f"{len(got)} figures vs {len(want)}")

        if problems:
            check(f"decodes {name}", False, "; ".join(problems))
        else:
            decoded += 1

    expected_decodes = sum(1 for v in vectors if v["kind"] != "reject")
    expected_rejects = len(vectors) - expected_decodes
    check(f"all {expected_decodes} drawings match the reference, figure for figure",
          decoded == expected_decodes, f"{decoded} did")
    check(f"all {expected_rejects} bad payloads fail the same way",
          rejected == expected_rejects, f"{rejected} did")


def main() -> int:
    if not VECTORS.is_file():
        print(f"{VECTORS} is missing; regenerate it with "
              f"scripts/generate_mcoimg_v4_vectors.py")
        return 1

    data = json.loads(VECTORS.read_text())
    vectors = data["vectors"]
    check("the count matches the list", data["count"] == len(vectors),
          f"{data['count']} vs {len(vectors)}")
    check("the source tag is recorded", "meshcore-open @" in data.get("source", ""),
          data.get("source", ""))

    kinds = Counter(v["kind"] for v in vectors)
    check("every kind is present", EXPECT_KINDS <= set(kinds), str(dict(kinds)))
    check("decodes outnumber everything else", kinds["decode"] >= 80, str(kinds))
    check("rejects are a real share of the set", kinds["reject"] >= 40, str(kinds))

    hex_only = re.compile(r"^[0-9a-f]*$")
    bad_hex = [v["name"] for v in vectors
               if not hex_only.match(v.get("body", ""))
               or len(v.get("body", "")) % 2]
    check("every body is even-length hex", not bad_hex, str(bad_hex[:3]))

    for vector in vectors:
        if vector["kind"] == "reject":
            if "failure" not in vector or "figures" in vector:
                check("a reject carries a failure class and no document",
                      False, vector["name"])
                break
    else:
        check("a reject carries a failure class and no document", True)

    failures = {v["failure"] for v in vectors if v["kind"] == "reject"}
    check("both failure classes appear", failures == EXPECT_FAILURES, str(failures))

    figures = {re.split(r"[ (\[]", f)[0]
               for v in vectors for f in v.get("figures", [])}
    check("every figure kind appears", EXPECT_FIGURES <= figures,
          str(sorted(EXPECT_FIGURES - figures)))

    profiles = {v["paletteProfile"] for v in vectors if "paletteProfile" in v}
    check("every palette profile appears", EXPECT_PROFILES <= profiles,
          str(sorted(EXPECT_PROFILES - profiles)))

    modes = {v["mode"] for v in vectors if "mode" in v}
    check("both document modes appear", EXPECT_MODES <= modes, str(modes))

    # A set where every case encodes to the same bytes would pass every check
    # above and be worth nothing.
    documents = {v["canonicalDocument"] for v in vectors
                 if v.get("canonicalDocument")}
    check("the canonical documents are mostly distinct", len(documents) >= 70,
          f"{len(documents)} distinct")
    bodies = {v["body"] for v in vectors if "body" in v}
    check("the bodies are mostly distinct", len(bodies) >= 110,
          f"{len(bodies)} distinct")

    # The transport tail is the only part a relay sees that the body doesn't
    # carry, so losing its coverage would be easy not to notice.
    check("the transport tail is covered",
          any("targetName" in v or "replyTimestamp" in v for v in vectors))

    check_decoder(vectors)

    print(f"{passed} checks passed, {len(failed)} failed "
          f"(over {len(vectors)} generated vectors)")
    for failure in failed:
        print(f"  FAIL {failure}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
