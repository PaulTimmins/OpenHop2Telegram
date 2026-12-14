"""Which mesh channel belongs to which Telegram forum topic.

One chat, several conversations. A hashtag channel on the mesh gets a topic
of its own in the Telegram supergroup, and this is the book that says which
is which -- read when a message arrives on either side, written whenever a
channel is added or dropped.

It is a file rather than config on purpose: the relay creates these channels
itself, so it has to be able to write down what it did. Nobody should have to
edit a file to keep a running install working.

Two kinds of channel are deliberately *not* in here. The wardriving and
propagation-test channels are machine traffic -- they already have their own
handlers that summarise rather than relay -- and the main configured channel
keeps posting to the chat's General topic exactly as it did before topics
existed. What this file holds is only the channels someone asked for.

The mesh channel index is the volatile half of the pair. Slots move: a node
reflashed, a channel added by hand on the radio, a slot freed somewhere else.
The name and the topic id are stable, so the index is re-resolved from the
name at startup and written back when it has moved.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterator, Optional

log = logging.getLogger("relay.topics")

# What the node will accept as a channel name, from the companion protocol.
MAX_NAME_BYTES = 32


class ChannelNameError(ValueError):
    """The name can't be a channel, with a sentence saying why."""


@dataclass(frozen=True)
class ChannelTopic:
    """One mesh channel and the Telegram topic it is bridged to."""

    name: str          # canonical, '#' included
    channel_idx: int
    topic_id: int
    created: float = 0.0

    @property
    def label(self) -> str:
        return self.name


def canonical_name(raw: str) -> str:
    """The name as it must be written on the node, or an explanation.

    A hashtag channel's key is the SHA-256 of its name *including* the '#',
    so the spelling is not cosmetic: '#foo' and 'foo' would be two different
    channels, and '#Foo' a third. Everything here is normalised to the one
    spelling that derives the key other relays will arrive at, and case is
    left alone because changing it would change the key.
    """
    name = (raw or "").strip()
    if not name:
        raise ChannelNameError("give the channel a name")
    if not name.startswith("#"):
        name = f"#{name}"
    body = name[1:]
    if not body:
        raise ChannelNameError("'#' on its own isn't a name")
    if any(character.isspace() for character in name):
        raise ChannelNameError("channel names can't contain spaces")
    if "#" in body:
        raise ChannelNameError("a channel name takes one '#', at the front")
    encoded = name.encode("utf-8")
    if len(encoded) > MAX_NAME_BYTES:
        raise ChannelNameError(
            f"that's {len(encoded)} bytes; the node allows {MAX_NAME_BYTES}")
    return name


class TopicMap:
    """The channel-to-topic book, kept on disk.

    Reads are from memory; every change is written through immediately, since
    the alternative is a relay that creates a channel, restarts, and has no
    idea it owns it.
    """

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)
        self._entries: dict[str, ChannelTopic] = {}
        self.load()

    # -- storage --

    def load(self) -> None:
        """Read the file. A missing or unreadable one starts empty."""
        try:
            raw = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except OSError as exc:
            log.warning("Could not read %s (%s); starting with no topics",
                        self._path, exc)
            return

        try:
            data = json.loads(raw)
        except ValueError as exc:
            # Keeping the damaged file matters more than starting clean: it is
            # the only record of which topics belong to which channels.
            log.error("%s is not valid JSON (%s); leaving it alone and "
                      "starting with no topics", self._path, exc)
            return

        entries = data.get("channels") if isinstance(data, dict) else data
        if not isinstance(entries, list):
            log.error("%s has no channel list; starting with no topics", self._path)
            return

        for entry in entries:
            try:
                name = canonical_name(str(entry["name"]))
                topic = ChannelTopic(
                    name=name,
                    channel_idx=int(entry["channel_idx"]),
                    topic_id=int(entry["topic_id"]),
                    created=float(entry.get("created") or 0.0),
                )
            except (KeyError, TypeError, ValueError, ChannelNameError) as exc:
                log.warning("Skipping an unreadable channel entry (%s): %r", exc, entry)
                continue
            self._entries[topic.name] = topic

        log.info("Loaded %d bridged channel%s from %s",
                 len(self._entries), "" if len(self._entries) == 1 else "s", self._path)

    def save(self) -> bool:
        """Write the file atomically. False when it could not be written."""
        payload = {
            "note": "Mesh channels bridged to Telegram topics. Managed by the "
                    "relay: /newchannel and /leavechat edit this.",
            "channels": [asdict(entry) for entry in self],
        }
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            handle, temporary = tempfile.mkstemp(
                dir=str(self._path.parent), prefix=f".{self._path.name}.", suffix=".tmp")
        except OSError as exc:
            log.error("Could not write %s: %s", self._path, exc)
            return False

        try:
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, indent=2, ensure_ascii=False)
                stream.write("\n")
            os.replace(temporary, self._path)
        except BaseException as exc:  # noqa: BLE001 - never leave a stray temp file
            try:
                os.unlink(temporary)
            except OSError:
                pass
            if isinstance(exc, OSError):
                log.error("Could not write %s: %s", self._path, exc)
                return False
            raise
        return True

    # -- lookups --

    def __len__(self) -> int:
        return len(self._entries)

    def __iter__(self) -> Iterator[ChannelTopic]:
        """In creation order, so listings read the way they were built."""
        return iter(sorted(self._entries.values(), key=lambda e: (e.created, e.name)))

    def by_name(self, name: str) -> Optional[ChannelTopic]:
        try:
            return self._entries.get(canonical_name(name))
        except ChannelNameError:
            return None

    def by_topic(self, topic_id: Optional[int]) -> Optional[ChannelTopic]:
        if topic_id is None:
            return None
        for entry in self._entries.values():
            if entry.topic_id == topic_id:
                return entry
        return None

    def by_channel(self, channel_idx: Optional[int]) -> Optional[ChannelTopic]:
        if channel_idx is None:
            return None
        for entry in self._entries.values():
            if entry.channel_idx == channel_idx:
                return entry
        return None

    def channel_indices(self) -> set[int]:
        return {entry.channel_idx for entry in self._entries.values()}

    # -- changes --

    def add(self, name: str, channel_idx: int, topic_id: int) -> ChannelTopic:
        """Record a channel, replacing any earlier entry under the same name."""
        entry = ChannelTopic(name=canonical_name(name), channel_idx=channel_idx,
                             topic_id=topic_id, created=time.time())
        self._entries[entry.name] = entry
        self.save()
        return entry

    def remove(self, name: str) -> Optional[ChannelTopic]:
        """Forget a channel. Returns what was removed, or None."""
        try:
            key = canonical_name(name)
        except ChannelNameError:
            return None
        entry = self._entries.pop(key, None)
        if entry is not None:
            self.save()
        return entry

    def rebind(self, name: str, channel_idx: int) -> Optional[ChannelTopic]:
        """Point a channel at a different slot, when the node has moved it.

        Returns the updated entry, or None when nothing changed -- so the
        caller can tell a silent startup from one worth logging.
        """
        try:
            key = canonical_name(name)
        except ChannelNameError:
            return None
        entry = self._entries.get(key)
        if entry is None or entry.channel_idx == channel_idx:
            return None
        moved = ChannelTopic(name=entry.name, channel_idx=channel_idx,
                             topic_id=entry.topic_id, created=entry.created)
        self._entries[key] = moved
        self.save()
        log.info("Channel %s moved from slot %d to %d",
                 moved.name, entry.channel_idx, channel_idx)
        return moved
