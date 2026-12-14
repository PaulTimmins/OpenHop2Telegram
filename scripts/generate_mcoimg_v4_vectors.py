#!/usr/bin/env python3
"""Generate MCOimg v4 conformance vectors from the reference Dart codec.

im4 has no published fixture set. v2 and v3 ship one; v4's is listed as a
future step in upstream's own porting plan, and both the JavaScript and C++
ports are waiting on it. Its 95-test Dart suite does pin exact canonical
bytes, but it builds every expectation with a bit writer *inside the test
file*, so the vectors cannot be read out as data -- only produced by running
the reference implementation.

So that is what this does. It is deliberately a generator and not a
transcription: nothing here is a human reading someone else's arithmetic and
retyping it, which is the only way a port of a bit-packed format can be
trusted.

The trick that makes it cheap: the codec chain imports no Flutter. Across its
25 files the only borrowed symbols are `Color` (construction, `.value`,
`.toARGB32()`), `debugPrint`, and one protocol constant -- so a 20-line shim
replaces the whole SDK, and a plain Dart VM runs the suite.

    python3 scripts/generate_mcoimg_v4_vectors.py --out tests/fixtures/mcoimg-v4-vectors.json

Needs `git` and about 400 MB of scratch space. Downloads the Dart SDK unless
--dart points at one.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

TAG = "9.5.3-mod-1.14.0"
REPO = "https://github.com/HDDen/meshcore-open.git"
SDK_URL = ("https://storage.googleapis.com/dart-archive/channels/stable/"
           "release/latest/sdk/dartsdk-{platform}-release.zip")

# The codec chain, as its imports describe it. Everything else in lib/ is the
# Flutter app and is deliberately left behind.
HELPERS = [
    "mcoimg_v4_codec", "mcoimg_v4_model", "mcoimg_types", "mcoimg_palette",
    "mcoimg_dynamic_palettes", "mcoimg_v3_codec", "channel_app_data_helper",
]

SHIM = '''// Stands in for what the MCOimg codec chain borrows from Flutter, so it runs
// under a plain Dart VM. Across all 25 files the only members touched are
// Color's const constructors, `.value` and `.toARGB32()`, plus `debugPrint`.
library;

void debugPrint(String? message, {int? wrapWidth}) {}

class Color {
  const Color(this.value);
  const Color.fromARGB(int a, int r, int g, int b)
      : value = ((a & 0xff) << 24) | ((r & 0xff) << 16) |
                ((g & 0xff) << 8) | (b & 0xff);
  final int value;
  int toARGB32() => value;
  int get alpha => (value >> 24) & 0xff;
  int get red => (value >> 16) & 0xff;
  int get green => (value >> 8) & 0xff;
  int get blue => value & 0xff;
  @override
  bool operator ==(Object other) => other is Color && other.value == value;
  @override
  int get hashCode => value.hashCode;
}
'''

# channel_app_data_helper.dart wants exactly one symbol from the app's
# protocol module, which does import Flutter. Lifting the constant is cheaper
# and clearer than dragging the module in.
PROTOCOL_STUB = '''// The one symbol channel_app_data_helper.dart needs from the app's protocol
// module. Copied from lib/connector/meshcore_protocol.dart at tag {tag};
// the v4 reference quotes the same 165-byte channel limit.
const int maxChannelDataLength = 165;
'''

PUBSPEC = """name: meshcore_open
description: Standalone harness that dumps MCOimg v4 conformance vectors.
publish_to: 'none'
version: 0.0.0
environment:
  sdk: ^3.9.0
dev_dependencies:
  test: ^1.25.0
"""

RECORDER = r'''
// ---------------------------------------------------------------------------
// Vector recorder, added by scripts/generate_mcoimg_v4_vectors.py.
// Everything below is harness; nothing above it was changed except the
// flutter_test import and the decode call sites.
// ---------------------------------------------------------------------------

final List<Map<String, Object?>> _vectors = <Map<String, Object?>>[];

String _hex(List<int> bytes) =>
    bytes.map((b) => b.toRadixString(16).padLeft(2, '0')).join();

String _testName() => Invoker.current?.liveTest.test.name ?? '(outside a test)';

Map<String, Object?> _documentFields(MCOImageV4Document document) =>
    <String, Object?>{
      'width': document.width,
      'height': document.height,
      'paletteProfile': document.paletteProfile.name,
      'mode': document.mode.name,
      'palette': document.palette,
      'background': _backgroundOf(document),
      'figures': _documentText(document),
    };

/// Decodes, keeping the result -- or the failure class -- as a vector.
DecodedMCOImageV4 _recordDecode(Uint8List body) {
  try {
    final decoded = _codec.decodeBody(body);
    _vectors.add(<String, Object?>{
      'name': _testName(),
      'kind': 'decode',
      'body': _hex(body),
      'canonicalDocument': _hex(decoded.canonicalDocument),
      'nonce': decoded.nonce,
      if (decoded.targetName != null) 'targetName': decoded.targetName,
      if (decoded.replyTimestamp != null) 'replyTimestamp': decoded.replyTimestamp,
      ..._documentFields(decoded.document),
    });
    return decoded;
  } on MCOImageCodecException catch (error) {
    // Damaged input and an unsupported extension earn different placeholders
    // in a port, so the class is the assertion rather than "it threw".
    _vectors.add(<String, Object?>{
      'name': _testName(),
      'kind': 'reject',
      'body': _hex(body),
      'failure': error.runtimeType.toString(),
    });
    rethrow;
  }
}

void _recordEncode(MCOImageV4Document document, Uint8List canonical) {
  _vectors.add(<String, Object?>{
    'name': _testName(),
    'kind': 'encode',
    'canonicalDocument': _hex(canonical),
    ..._documentFields(document),
  });
}

void _writeVectors() {
  final path = Platform.environment['V4_VECTORS_OUT'] ?? 'v4-vectors.json';
  File(path).writeAsStringSync(const JsonEncoder.withIndent('  ').convert(
    <String, Object?>{
      'source': 'HDDen/meshcore-open @ TAG_PLACEHOLDER, '
          'test/helpers/mcoimg_v4_codec_test.dart',
      'note': 'Generated by running the reference Dart codec. Not transcribed.',
      'count': _vectors.length,
      'vectors': _vectors,
    },
  ));
  stderr.writeln('wrote ${_vectors.length} vectors to $path');
}

'''


def run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, check=True, text=True, **kwargs)


def fetch_dart(workdir: Path) -> Path:
    """Unpack a Dart SDK into the work directory and return its `dart`."""
    machine = "arm64" if os.uname().machine in ("arm64", "aarch64") else "x64"
    system = {"Darwin": "macos", "Linux": "linux"}.get(os.uname().sysname)
    if system is None:
        sys.exit(f"No Dart SDK build known for {os.uname().sysname}; "
                 f"install one and pass --dart")
    url = SDK_URL.format(platform=f"{system}-{machine}")
    archive = workdir / "dartsdk.zip"
    print(f"downloading {url}")
    urllib.request.urlretrieve(url, archive)
    shutil.unpack_archive(archive, workdir)
    dart = workdir / "dart-sdk" / "bin" / "dart"
    dart.chmod(0o755)
    return dart


def build_harness(source: Path, harness: Path) -> None:
    """Copy the codec chain out of the app and make it stand on its own."""
    (harness / "lib" / "helpers").mkdir(parents=True)
    (harness / "lib" / "connector").mkdir(parents=True)
    (harness / "test").mkdir()

    for name in HELPERS:
        shutil.copy(source / "lib" / "helpers" / f"{name}.dart",
                    harness / "lib" / "helpers")
    shutil.copytree(source / "lib" / "MCOtxt", harness / "lib" / "MCOtxt")

    (harness / "lib" / "helpers" / "_flutter_shim.dart").write_text(SHIM)
    (harness / "lib" / "connector" / "meshcore_protocol.dart").write_text(
        PROTOCOL_STUB.format(tag=TAG))
    (harness / "pubspec.yaml").write_text(PUBSPEC)

    # Point the three Flutter imports at the shim. Anything else would mean
    # the chain changed upstream, and that is worth stopping for.
    swaps = {
        "mcoimg_palette": "import 'package:flutter/material.dart';",
        "mcoimg_dynamic_palettes": "import 'package:flutter/material.dart';",
        "mcoimg_v3_codec": "import 'package:flutter/foundation.dart' show debugPrint;",
    }
    for name, old in swaps.items():
        path = harness / "lib" / "helpers" / f"{name}.dart"
        text = path.read_text()
        if old not in text:
            sys.exit(f"{name}.dart no longer imports Flutter as expected; "
                     f"the shim needs rechecking")
        path.write_text(text.replace(
            old, "import '_flutter_shim.dart';" if "material" in old
            else "import '_flutter_shim.dart' show debugPrint;", 1))

    for path in (harness / "lib").rglob("*.dart"):
        if "package:flutter" in path.read_text():
            sys.exit(f"{path} still imports Flutter; the chain has grown")


def build_test(source: Path, harness: Path) -> None:
    """Turn the reference test suite into a vector dumper."""
    text = (source / "test" / "helpers" / "mcoimg_v4_codec_test.dart").read_text()

    old_import = "import 'package:flutter_test/flutter_test.dart';"
    if text.count(old_import) != 1:
        sys.exit("the reference test no longer imports flutter_test once")
    # package:test is what flutter_test wraps, and the suite uses no widget
    # API at all, so this is the whole of the porting work.
    text = text.replace(old_import, """import 'package:test/test.dart';
import 'dart:convert';
import 'dart:io';
// Internal, but the only way to label a vector with the test that made it.
import 'package:test_api/src/backend/invoker.dart' show Invoker;""", 1)

    sites = text.count("_codec.decodeBody(")
    if sites == 0:
        sys.exit("found no decode call sites to record")
    text = text.replace("_codec.decodeBody(", "_recordDecode(")
    print(f"recording {sites} decode call sites")

    anchor = "void main() {"
    text = text.replace(anchor, RECORDER.replace("TAG_PLACEHOLDER", TAG) + anchor, 1)
    text = text.replace(anchor, anchor + "\n  tearDownAll(_writeVectors);\n", 1)

    exact = ("void _expectExact(MCOImageV4Document document, _Bits expected) {\n"
             "  final encoded = _codec.encode(document, nonce: 0);")
    if text.count(exact) != 1:
        sys.exit("the reference test's _expectExact helper has changed shape")
    text = text.replace(
        exact, exact + "\n  _recordEncode(document, encoded.canonicalDocument);", 1)

    (harness / "test" / "v4_dump_test.dart").write_text(text)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True,
                        help="where to write the vector JSON")
    parser.add_argument("--dart", type=Path,
                        help="an existing dart binary (skips the SDK download)")
    parser.add_argument("--source", type=Path,
                        help=f"an existing checkout at tag {TAG} (skips the clone)")
    parser.add_argument("--keep", action="store_true",
                        help="leave the work directory in place")
    args = parser.parse_args()

    workdir = Path(tempfile.mkdtemp(prefix="mcoimg-v4-"))
    try:
        dart = args.dart or fetch_dart(workdir)
        source = args.source
        if source is None:
            source = workdir / "meshcore-open"
            print(f"cloning {REPO} at {TAG}")
            run(["git", "clone", "--quiet", "--depth", "1", "--branch", TAG,
                 REPO, str(source)])

        harness = workdir / "harness"
        build_harness(source, harness)
        build_test(source, harness)

        run([str(dart), "pub", "get"], cwd=harness,
            stdout=subprocess.DEVNULL)
        out = args.out.resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        run([str(dart), "test", "test/v4_dump_test.dart"], cwd=harness,
            env={**os.environ, "V4_VECTORS_OUT": str(out)})

        data = json.loads(out.read_text())
        kinds: dict[str, int] = {}
        for vector in data["vectors"]:
            kinds[vector["kind"]] = kinds.get(vector["kind"], 0) + 1
        print(f"\n{data['count']} vectors -> {out}")
        print("  " + ", ".join(f"{n} {k}" for k, n in sorted(kinds.items())))
        return 0
    finally:
        if args.keep:
            print(f"work directory kept at {workdir}")
        else:
            shutil.rmtree(workdir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
