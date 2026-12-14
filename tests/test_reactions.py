#!/usr/bin/env python3
"""Checks for MeshCore reaction parsing, hashing and the relayed-message log.

    python3 tests/test_reactions.py

The hash functions are reproductions of someone else's arithmetic, and the
emoji tables are generated, so most of what is worth testing here is that the
pieces agree with each other end to end: a reaction built for a message must
be found by the log that remembers it, through the same hashes a real client
would compute.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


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


_load_relay_module("reaction_tables")
reactions = _load_relay_module("reactions")
msglog = _load_relay_module("msglog")

passed = 0
failed: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    global passed
    if condition:
        passed += 1
    else:
        failed.append(f"{name}: {detail}" if detail else name)


CROCKFORD = set("0123456789abcdefghjkmnpqrstvwxyz")
HEX = set("0123456789abcdef")


def main() -> int:
    tables = sys.modules["relay.reaction_tables"]

    # --- tables -----------------------------------------------------------
    check("184 mesh emoji", len(tables.REACTION_EMOJIS) == 184)
    check("73 telegram reactions", len(tables.TELEGRAM_REACTIONS) == 73)
    check("index fits two hex", len(tables.REACTION_EMOJIS) <= 256)
    check("thumbs up is index 0", tables.REACTION_EMOJIS[0] == "\U0001F44D")
    check("telegram carries no VS16",
          not any("️" in e for e in tables.TELEGRAM_REACTIONS))
    check("mc1 ranges sorted",
          list(tables.MC1_EMOJI_RANGES) == sorted(tables.MC1_EMOJI_RANGES))
    check("mc1 ranges well formed",
          all(a <= b for a, b in tables.MC1_EMOJI_RANGES))

    # --- hashing ----------------------------------------------------------
    h = reactions.reaction_hash(1700000000, "Alice", "hello there")
    check("reaction hash is 4 hex", len(h) == 4 and set(h) <= HEX, h)
    check("reaction hash is stable",
          h == reactions.reaction_hash(1700000000, "Alice", "hello there"))
    check("reaction hash uses first 5 chars only",
          h == reactions.reaction_hash(1700000000, "Alice", "hellX"[:0] + "hello world"))
    check("reaction hash varies by author",
          h != reactions.reaction_hash(1700000000, "Bob", "hello there"))
    check("reaction hash varies by time",
          h != reactions.reaction_hash(1700000001, "Alice", "hello there"))
    check("reaction hash without an author differs",
          h != reactions.reaction_hash(1700000000, None, "hello there"))

    # Dart hashes UTF-16 code units, so an astral character counts as two.
    # Hashing code points instead would differ here and nowhere else.
    units = reactions._utf16_units("a\U0001F600b")
    check("utf-16 units split astral chars", len(units) == 4, str(units))
    check("surrogates are the real values",
          units[1] == 0xD83D and units[2] == 0xDE00, str(units))
    check("hash is never zero", reactions.stable_string_hash("") == 1)
    check("hash fits 30 bits",
          all(0 < reactions.stable_string_hash(s) <= 0x3FFFFFFF
              for s in ("", "a", "hello", "\U0001F600", "x" * 500)))

    m = reactions.mc1_reaction_hash(1700000000, "hello there")
    check("mc1 hash is 8 crockford", len(m) == 8 and set(m) <= CROCKFORD, m)
    check("mc1 hash ignores the author",
          m == reactions.mc1_reaction_hash(1700000000, "hello there"))
    check("mc1 hash uses the whole text",
          m != reactions.mc1_reaction_hash(1700000000, "hello therf"))
    check("mc1 example shape is reachable", set("b45pc4ek") <= CROCKFORD)

    # --- emoji ------------------------------------------------------------
    check("emoji_to_index finds the first copy",
          reactions.emoji_to_index("\U0001F44D") == 0)
    check("index_to_emoji round-trips",
          reactions.index_to_emoji("00") == "\U0001F44D")
    check("index_to_emoji rejects out of range",
          reactions.index_to_emoji("ff") is None)
    check("index_to_emoji rejects junk", reactions.index_to_emoji("zz") is None)
    check("emoji_to_index rejects a stranger",
          reactions.emoji_to_index("\U0001F6F8") is None)

    check("to_telegram strips VS16", reactions.to_telegram("❤️") == "❤")
    check("to_telegram passes a plain one",
          reactions.to_telegram("\U0001F44D") == "\U0001F44D")
    check("to_telegram refuses the laughing face",
          reactions.to_telegram("\U0001F602") is None)
    check("from_telegram restores VS16",
          reactions.from_telegram("❤") == "❤️")
    check("from_telegram passes a plain one",
          reactions.from_telegram("\U0001F44D") == "\U0001F44D")
    check("from_telegram refuses a stranger",
          reactions.from_telegram("\U0001F4A9") is None)
    check("every mesh emoji Telegram takes maps back",
          all(reactions.from_telegram(reactions.to_telegram(e)) is not None
              for e in tables.REACTION_EMOJIS if reactions.to_telegram(e)))

    check("mc1 accepts an emoji", reactions.is_mc1_reaction_emoji("\U0001F44D"))
    check("mc1 accepts a VS16 emoji", reactions.is_mc1_reaction_emoji("❤️"))
    check("mc1 accepts a ZWJ sequence",
          reactions.is_mc1_reaction_emoji("\U0001F468‍\U0001F4BB"))
    check("mc1 accepts a skin tone",
          reactions.is_mc1_reaction_emoji("\U0001F44D\U0001F3FD"))
    check("mc1 rejects a letter", not reactions.is_mc1_reaction_emoji("a"))
    check("mc1 rejects a bare digit", not reactions.is_mc1_reaction_emoji("1"))
    check("mc1 rejects a word", not reactions.is_mc1_reaction_emoji("hello"))
    check("mc1 rejects two emoji",
          not reactions.is_mc1_reaction_emoji("\U0001F44D\U0001F44D"))
    check("mc1 rejects empty", not reactions.is_mc1_reaction_emoji(""))
    check("mc1 rejects emoji plus text",
          not reactions.is_mc1_reaction_emoji("\U0001F44Dok"))

    # --- parsing ----------------------------------------------------------
    r = reactions.parse("r:1a2b:00")
    check("parses ours", r is not None and r.emoji == "\U0001F44D"
          and r.target == "1a2b" and r.kind == reactions.KIND_OURS)
    check("ours has no sender without a prefix", r is not None and r.sender is None)

    named = reactions.parse("Alice: r:1a2b:00")
    check("parses ours behind a name",
          named is not None and named.sender == "Alice" and named.target == "1a2b")

    check("rejects a bad index", reactions.parse("r:1a2b:ff") is None)
    check("rejects a short hash", reactions.parse("r:1a2:00") is None)
    check("rejects uppercase hash", reactions.parse("r:1A2B:00") is None)
    check("rejects ordinary text", reactions.parse("hello everyone") is None)
    check("rejects a colon sentence",
          reactions.parse("Alice: see you at 5") is None)

    mc1 = reactions.parse("@[AlphaNode]\U0001F44D\nb45pc4ek")
    check("parses mc1 channel form",
          mc1 is not None and mc1.emoji == "\U0001F44D"
          and mc1.target == "b45pc4ek:AlphaNode" and mc1.kind == reactions.KIND_MC1)
    dm = reactions.parse("\U0001F44D\nb45pc4ek")
    check("parses mc1 direct form",
          dm is not None and dm.target == "b45pc4ek:")
    legacy = reactions.parse("\U0001F44D@[AlphaNode]\nb45pc4ek")
    check("parses mc1 legacy order",
          legacy is not None and legacy.target == "b45pc4ek:AlphaNode",
          repr(legacy))
    folded = reactions.parse("@[A]\U0001F44D\nB45PC4EK")
    check("folds case in an mc1 hash",
          folded is not None and folded.target == "b45pc4ek:A")
    oil = reactions.parse("@[A]\U0001F44D\nbOIlc4ek")
    check("folds O/I/L in an mc1 hash",
          oil is not None and oil.target == "b011c4ek:A", repr(oil))
    check("rejects mc1 with a non-emoji",
          reactions.parse("@[A]hi\nb45pc4ek") is None)
    check("rejects a plain two-line message",
          reactions.parse("see you\nat five pm") is None)
    mc1_named = reactions.parse("Bob: @[AlphaNode]\U0001F44D\nb45pc4ek")
    check("parses mc1 behind a name",
          mc1_named is not None and mc1_named.sender == "Bob"
          and mc1_named.target == "b45pc4ek:AlphaNode")

    check("prefix can be refused",
          reactions.parse("Alice: r:1a2b:00", allow_sender_prefix=False) is None)

    # --- encode -----------------------------------------------------------
    body = reactions.encode("\U0001F44D", timestamp=1700000000,
                            author="Alice", text="hello there")
    check("encodes ours", body is not None and body.startswith("r:")
          and body.endswith(":00"), repr(body))
    check("encoded ours parses back",
          (p := reactions.parse(body)) is not None and p.emoji == "\U0001F44D")
    check("refuses an emoji with no index",
          reactions.encode("\U0001F6F8", timestamp=1, author="A", text="x") is None)

    mc1_body = reactions.encode("\U0001F44D", timestamp=1700000000, author="Alice",
                                text="hello there", fmt=reactions.KIND_MC1)
    check("encodes mc1", mc1_body is not None
          and mc1_body.startswith("@[Alice]\U0001F44D\n"), repr(mc1_body))
    check("encoded mc1 parses back",
          (p := reactions.parse(mc1_body)) is not None
          and p.kind == reactions.KIND_MC1)
    check("mc1 without an author has no @[]",
          (b := reactions.encode("\U0001F44D", timestamp=1, author=None,
                                 text="x", fmt=reactions.KIND_MC1)) is not None
          and b.startswith("\U0001F44D\n"))
    try:
        reactions.encode("\U0001F44D", timestamp=1, author=None, text="x", fmt="nope")
        check("unknown format raises", False, "no exception")
    except ValueError:
        check("unknown format raises", True)

    # --- identifiers tie the two together ---------------------------------
    ids = reactions.target_identifiers(1700000000, "Alice", "Alice: hello there")
    check("identifiers cover ours with the body",
          reactions.reaction_hash(1700000000, "Alice", "hello there") in ids)
    check("identifiers cover ours with the whole text",
          reactions.reaction_hash(1700000000, "Alice", "Alice: hello there") in ids)
    check("identifiers cover mc1 with the body",
          f"{reactions.mc1_reaction_hash(1700000000, 'hello there')}:Alice" in ids)

    # --- the message log --------------------------------------------------
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "relayed.json"
        store = msglog.MessageLog(path, limit=5)
        store.load()
        check("empty log loads", len(store) == 0)

        entry = store.record(tg_message_id=11, timestamp=1700000000,
                             text="Alice: hello there", author="Alice")
        check("body strips the name", entry.body == "hello there", entry.body)
        check("log persisted", path.exists())

        # A reaction a real client would build, found through the real hashes.
        wire = reactions.encode("\U0001F44D", timestamp=1700000000,
                                author="Alice", text="hello there")
        parsed = reactions.parse(f"Bob: {wire}")
        check("round trip: ours finds its target",
              parsed is not None
              and store.find_target(parsed.target) is not None
              and store.find_target(parsed.target).tg_message_id == 11)

        mc1_wire = reactions.encode("\U0001F44D", timestamp=1700000000,
                                    author="Alice", text="hello there",
                                    fmt=reactions.KIND_MC1)
        mc1_parsed = reactions.parse(f"Bob: {mc1_wire}")
        check("round trip: mc1 finds its target",
              mc1_parsed is not None
              and store.find_target(mc1_parsed.target) is not None
              and store.find_target(mc1_parsed.target).tg_message_id == 11)

        check("unknown target misses", store.find_target("ffff") is None)
        check("find by telegram id", store.find_telegram(11) is entry
              or store.find_telegram(11).tg_message_id == 11)
        check("unknown telegram id misses", store.find_telegram(99) is None)

        check("not applied yet", not store.already_applied("1a2b", "Bob", "x"))
        store.mark_applied("1a2b", "Bob", "x")
        check("applied is remembered", store.already_applied("1a2b", "Bob", "x"))
        check("applied is per sender", not store.already_applied("1a2b", "Eve", "x"))
        check("applied is per emoji", not store.already_applied("1a2b", "Bob", "y"))
        check("applied tolerates no sender",
              not store.already_applied("1a2b", None, "x"))

        # Newest wins when two messages hash the same.
        store.record(tg_message_id=12, timestamp=1700000000,
                     text="Alice: hello there", author="Alice")
        check("newest duplicate wins",
              store.find_target(parsed.target).tg_message_id == 12)

        for n in range(10):
            store.record(tg_message_id=100 + n, timestamp=1700000100 + n,
                         text=f"Node: msg {n}", author="Node")
        check("limit enforced", len(store) == 5, str(len(store)))
        check("oldest dropped", store.find_telegram(11) is None)

        reloaded = msglog.MessageLog(path, limit=5)
        reloaded.load()
        check("survives a restart", len(reloaded) == 5)
        check("dedupe survives a restart",
              reloaded.already_applied("1a2b", "Bob", "x"))
        check("targets survive a restart",
              reloaded.find_telegram(109) is not None)

        # Age-based trimming, and a corrupt file.
        aged = msglog.MessageLog(Path(tmp) / "aged.json", max_age=60)
        aged.record(tg_message_id=1, timestamp=1, text="old", now=0.0)
        aged.record(tg_message_id=2, timestamp=2, text="new")
        check("stale entries dropped", len(aged) == 1 and aged.find_telegram(2))

        broken = Path(tmp) / "broken.json"
        broken.write_text("{not json", encoding="utf-8")
        salvage = msglog.MessageLog(broken)
        salvage.load()
        check("corrupt file starts fresh", len(salvage) == 0)

        wrong = Path(tmp) / "wrong.json"
        wrong.write_text(json.dumps({"version": 1, "messages": "nope"}), encoding="utf-8")
        salvage = msglog.MessageLog(wrong)
        salvage.load()
        check("wrong shape starts fresh", len(salvage) == 0)

        partial = Path(tmp) / "partial.json"
        partial.write_text(json.dumps({
            "version": 1,
            "messages": [{"tg": 1, "ts": 2, "text": "ok"}, {"tg": "x"}, "junk"],
        }), encoding="utf-8")
        salvage = msglog.MessageLog(partial)
        salvage.load()
        check("unreadable entries skipped, rest kept", len(salvage) == 1)

    print(f"{passed} checks passed, {len(failed)} failed")
    for failure in failed:
        print(f"  FAIL {failure}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
