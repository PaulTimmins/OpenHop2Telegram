"""MeshCore message reactions, in both of the forms seen on the air.

Two clients, two wire formats, and a relay has to read both:

  MCO Advanced   "r:<4 hex>:<2 hex>"      hash of the target, index of the emoji
  MeshCore One   "@[Author]<emoji>\\n<8>"  emoji literally, Crockford hash

Neither carries the message it points at. Both identify it by hashing what
the target message was -- its timestamp, its author, its text -- so reacting
only works for messages this relay still remembers. `relay.msglog` is that
memory.

Ported from HDDen/meshcore-open `lib/helpers/reaction_helper.dart` (MIT,
copyright zjs81). The hash functions are the fiddly part and are reproduced
exactly: `stable_string_hash` is Dart's `String.hashCode` over UTF-16 code
units, which is why text is measured in UTF-16 here and not in code points.

Emoji tables live in `reaction_tables.py` and are generated, not typed.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from bisect import bisect_right
from dataclasses import dataclass
from typing import Iterable, Optional

from .reaction_tables import MC1_EMOJI_RANGES, REACTION_EMOJIS, TELEGRAM_REACTIONS

KIND_OURS = "ours"
KIND_MC1 = "mc1"
FORMATS = (KIND_OURS, KIND_MC1)

_OURS_RE = re.compile(r"^r:([0-9a-f]{4}):([0-9a-f]{2})$")
# MeshCore One, current and legacy orderings. Both end in a newline and an
# eight-character hash, which is the cheap test before either is tried.
_MC1_RE = re.compile(r"^(?:@\[([^\]]+)\])?(.+?)\n([a-tv-zA-TV-Z0-9]{8})$", re.S)
_MC1_LEGACY_RE = re.compile(r"^(.+?)(?:@\[(.*)\])?\n([a-tv-zA-TV-Z0-9]{8})$", re.S)

# "<name>: " as MeshCore group text carries it. Same bound as the pixel-art
# parser: long enough for a real node name, short enough that prose with a
# colon in it cannot pass for one.
_SENDER_PREFIX_RE = re.compile(r"^(?P<name>[^\s:][^:]{0,62}):[ \t]*(?P<rest>.+)$", re.S)

_CROCKFORD = "0123456789abcdefghjkmnpqrstvwxyz"

# Crockford treats these as the digits they look like. The reference folds
# them on parse, so a hash typed or mangled elsewhere still matches.
_CROCKFORD_FOLD = str.maketrans({"o": "0", "i": "1", "l": "1"})

_VS16 = "️"

_RANGE_STARTS = tuple(start for start, _ in MC1_EMOJI_RANGES)


# --- hashing --------------------------------------------------------------


def _utf16_units(text: str) -> list[int]:
    """The UTF-16 code units of a string, surrogate pairs and all.

    Dart strings are UTF-16 and `String.hashCode` walks code units, so an
    emoji or any other astral character contributes two values here. Hashing
    Python code points instead would quietly disagree on exactly the messages
    people most like to react to.
    """
    raw = text.encode("utf-16-le", "surrogatepass")
    return [int.from_bytes(raw[i:i + 2], "little") for i in range(0, len(raw), 2)]


def stable_string_hash(text: str) -> int:
    """Dart's `String.hashCode`: one-at-a-time, finalised to 30 bits."""
    mask = 0xFFFFFFFF
    value = 0
    for unit in _utf16_units(text):
        value = (value + unit) & mask
        value = (value + ((value << 10) & mask)) & mask
        value ^= value >> 6
    value = (value + ((value << 3) & mask)) & mask
    value ^= value >> 11
    value = (value + ((value << 15) & mask)) & mask
    value &= 0x3FFFFFFF
    return value or 1


def reaction_hash(timestamp: int, sender: Optional[str], text: str) -> str:
    """The MCO Advanced target hash: 4 hex characters.

    Only the first five characters of the text go in, so two different long
    messages from one sender in the same second collide. That is the format's
    choice, not ours.
    """
    first5 = text[:5]
    joined = f"{timestamp}{sender}{first5}" if sender is not None else f"{timestamp}{first5}"
    return f"{stable_string_hash(joined) & 0xFFFF:04x}"


def mc1_reaction_hash(timestamp: int, text: str) -> str:
    """The MeshCore One target hash: Crockford base32 of 5 SHA-256 bytes."""
    digest = hashlib.sha256(
        text.encode("utf-8") + timestamp.to_bytes(4, "little", signed=False)
    ).digest()[:5]
    bits = int.from_bytes(digest, "big")
    return "".join(_CROCKFORD[(bits >> shift) & 0x1F] for shift in range(35, -1, -5))


def _with_author(hash_value: str, author: Optional[str]) -> str:
    """MeshCore One hashes ignore the author, so it is checked alongside."""
    return f"{hash_value}:{author or ''}"


def target_identifiers(
    timestamp: int, author: Optional[str], text: str
) -> frozenset[str]:
    """Every identifier a reaction could use for this message.

    Both schemes, and both readings of the text. MeshCore group text carries
    the author in the body -- "Alice: hello" -- and clients store the two
    apart, so which half a sender hashed is not knowable from here. Offering
    both costs one more comparison against a list that is already short.
    """
    bodies = {text}
    match = _SENDER_PREFIX_RE.match(text)
    if match:
        bodies.add(match.group("rest"))

    identifiers = set()
    for body in bodies:
        identifiers.add(reaction_hash(timestamp, author, body))
        if author is not None:
            identifiers.add(reaction_hash(timestamp, None, body))
        identifiers.add(_with_author(mc1_reaction_hash(timestamp, body), author))
    return frozenset(identifiers)


# --- emoji ----------------------------------------------------------------


def is_mc1_reaction_emoji(value: str) -> bool:
    """MeshCore One's rule: one grapheme, and it starts in an Emoji range."""
    if not value:
        return False
    first = ord(value[0])
    # A lone ASCII digit, '#' or '*' is Emoji=Yes but is not an emoji until it
    # is followed by a keycap, so a bare one is rejected.
    if first <= 0x238C and len(value) == 1:
        return False
    index = bisect_right(_RANGE_STARTS, first) - 1
    if index < 0 or first > MC1_EMOJI_RANGES[index][1]:
        return False
    return _grapheme_count(value) == 1


def _grapheme_count(value: str, limit: int = 2) -> int:
    """How many user-perceived characters, counting no further than `limit`.

    A full grapheme breaker is not in the standard library, and the only
    question asked here is "is this exactly one?". Joining on ZWJ, variation
    selectors, skin tones, keycaps and regional indicators covers the emoji
    this is used on.
    """
    count = 0
    index = 0
    length = len(value)
    while index < length:
        count += 1
        if count > limit:
            return count
        index += 1
        while index < length:
            character = value[index]
            code = ord(character)
            if character == "‍":  # ZWJ: whatever follows is the same glyph
                index += 2 if index + 1 < length else 1
                continue
            if (code in (0xFE0F, 0xFE0E, 0x20E3)
                    or 0x1F3FB <= code <= 0x1F3FF  # skin tone modifiers
                    or 0xE0020 <= code <= 0xE007F  # tag sequences
                    or unicodedata.combining(character)):
                index += 1
                continue
            if 0x1F1E6 <= code <= 0x1F1FF and 0x1F1E6 <= ord(value[index - 1]) <= 0x1F1FF:
                index += 1  # the second half of a flag
                continue
            break
    return count


def emoji_to_index(emoji: str) -> Optional[int]:
    """Position in the fixed list, which is what the `r:` form transmits."""
    try:
        return REACTION_EMOJIS.index(emoji)
    except ValueError:
        return None


def index_to_emoji(hex_index: str) -> Optional[str]:
    try:
        index = int(hex_index, 16)
    except ValueError:
        return None
    if 0 <= index < len(REACTION_EMOJIS):
        return REACTION_EMOJIS[index]
    return None


def to_telegram(emoji: str) -> Optional[str]:
    """The Telegram spelling of this emoji, if Telegram takes it as a reaction.

    Telegram publishes a fixed list of 73 and writes them without the
    presentation selector, where MeshCore writes it. Most of the mesh list has
    no Telegram equivalent at all -- including, awkwardly, the laughing face.
    """
    bare = emoji.replace(_VS16, "")
    return bare if bare in TELEGRAM_REACTIONS else None


# The mesh list keyed by its own spelling with U+FE0F removed, which is the
# spelling Telegram uses. Built rather than guessed because the selector is not
# always on the end: the heart on fire is U+2764 FE0F 200D 1F525 here and
# U+2764 200D 1F525 there, so appending one would never find it.
_MESH_BY_BARE: dict[str, str] = {}
for _entry in REACTION_EMOJIS:
    _MESH_BY_BARE.setdefault(_entry.replace(_VS16, ""), _entry)


def from_telegram(emoji: str) -> Optional[str]:
    """The mesh spelling, if this Telegram reaction exists in the mesh list."""
    if emoji in REACTION_EMOJIS:
        return emoji
    return _MESH_BY_BARE.get(emoji.replace(_VS16, ""))


# --- parsing --------------------------------------------------------------


@dataclass(frozen=True)
class Reaction:
    """One reaction read off the air."""

    emoji: str
    target: str  # matches an entry from target_identifiers()
    kind: str
    sender: Optional[str] = None  # who reacted, when the message says

    @property
    def from_mc1(self) -> bool:
        return self.kind == KIND_MC1


def parse(text: str, *, allow_sender_prefix: bool = True) -> Optional[Reaction]:
    """Read a reaction out of a message, or None if it is ordinary text.

    `allow_sender_prefix` strips one leading "Name: ", which is how MeshCore
    group text arrives here and how the reacting node gets named at all; the
    clients split that off before parsing, and so must this.
    """
    stripped = text.strip()
    for candidate, sender in _candidates(stripped, allow_sender_prefix):
        found = _parse_ours(candidate, sender) or _parse_mc1(candidate, sender)
        if found is not None:
            return found
    return None


def _candidates(text: str, allow_sender_prefix: bool) -> Iterable[tuple[str, Optional[str]]]:
    yield text, None
    if not allow_sender_prefix:
        return
    match = _SENDER_PREFIX_RE.match(text)
    if match:
        name = match.group("name").strip()
        if name:
            yield match.group("rest"), name


def _parse_ours(text: str, sender: Optional[str]) -> Optional[Reaction]:
    if not text.startswith("r:"):
        return None
    match = _OURS_RE.match(text)
    if match is None:
        return None
    emoji = index_to_emoji(match.group(2))
    if emoji is None:
        return None
    return Reaction(emoji=emoji, target=match.group(1), kind=KIND_OURS, sender=sender)


def _parse_mc1(text: str, sender: Optional[str]) -> Optional[Reaction]:
    # Both MeshCore One forms end in a newline and an 8-character hash. Testing
    # that first spares every ordinary message two regular expressions.
    if len(text) < 10 or text[-9] != "\n":
        return None
    for pattern, emoji_group, author_group in (
        (_MC1_RE, 2, 1), (_MC1_LEGACY_RE, 1, 2),
    ):
        match = pattern.match(text)
        if match is None:
            continue
        emoji = match.group(emoji_group)
        if not is_mc1_reaction_emoji(emoji):
            continue
        hash_value = match.group(3).lower().translate(_CROCKFORD_FOLD)
        return Reaction(
            emoji=emoji,
            target=_with_author(hash_value, match.group(author_group)),
            kind=KIND_MC1,
            sender=sender,
        )
    return None


# --- encoding -------------------------------------------------------------


def encode(
    emoji: str, *, timestamp: int, author: Optional[str], text: str,
    fmt: str = KIND_OURS,
) -> Optional[str]:
    """Build a reaction message aimed at a known target, or None if it can't be.

    `None` means this emoji has no place in the chosen format -- the `r:` form
    can only name emoji that are in the fixed list, since it transmits an index
    into it.
    """
    if fmt == KIND_MC1:
        if not is_mc1_reaction_emoji(emoji):
            return None
        head = f"@[{author}]" if author else ""
        return f"{head}{emoji}\n{mc1_reaction_hash(timestamp, text)}"

    if fmt != KIND_OURS:
        raise ValueError(f"Unknown reaction format {fmt!r}")
    index = emoji_to_index(emoji)
    if index is None:
        return None
    return f"r:{reaction_hash(timestamp, author, text)}:{index:02x}"
