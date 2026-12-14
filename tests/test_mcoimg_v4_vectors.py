#!/usr/bin/env python3
"""Guards the MCOimg v4 vector set's shape and coverage.

There is no v4 decoder here yet, so this checks nothing about our code. What
it checks is the fixture set itself: that it is well formed, and that it
still covers every figure kind, palette profile, mode and failure class it
covered when it was generated.

That matters because the set is generated rather than written, by
`scripts/generate_mcoimg_v4_vectors.py` against a moving upstream. A
regeneration that quietly produced half the vectors, or dropped the text
figures, would otherwise look like success.
"""

from __future__ import annotations

import json
import re
import sys
from collections import Counter
from pathlib import Path

VECTORS = Path(__file__).parent / "fixtures" / "mcoimg-v4-vectors.json"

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

    print(f"{passed} checks passed, {len(failed)} failed "
          f"(over {len(vectors)} generated vectors)")
    for failure in failed:
        print(f"  FAIL {failure}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
