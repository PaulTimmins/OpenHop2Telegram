"""What was relayed recently, so a reaction can find what it points at.

A reaction names its target by a hash of the target's timestamp, author and
text -- never by an id, because the mesh has none. To act on one in either
direction the relay has to remember the messages it carried: the mesh facts
that go into those hashes, and the Telegram message the copy became.

Bounded and persisted, like the wardriver log. Bounded because reactions that
arrive days later are not worth unbounded memory; persisted because a restart
should not silently stop reactions working on the morning's conversation.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .reactions import target_identifiers

log = logging.getLogger("relay.msglog")

DEFAULT_LIMIT = 300
DEFAULT_MAX_AGE = 7 * 24 * 3600


@dataclass
class Relayed:
    """One mesh message and the Telegram message it became."""

    tg_message_id: int
    timestamp: int           # the mesh sender timestamp, which the hashes use
    text: str                # exactly as it arrived, name prefix and all
    author: Optional[str] = None
    recorded: float = field(default_factory=time.time)
    # Which mesh channel it came in on, so a reaction goes back to the same
    # one. None means an entry written before channels had topics, which can
    # only have been the configured channel.
    channel_idx: Optional[int] = None

    @property
    def identifiers(self) -> frozenset[str]:
        return target_identifiers(self.timestamp, self.author, self.text)

    @property
    def body(self) -> str:
        """The text without its "Name: " prefix, for quoting back at someone."""
        if self.author and self.text.startswith(self.author):
            remainder = self.text[len(self.author):].lstrip()
            if remainder.startswith(":"):
                return remainder[1:].strip()
        return self.text

    def to_json(self) -> dict:
        return {
            "tg": self.tg_message_id,
            "ts": self.timestamp,
            "text": self.text,
            "author": self.author,
            "at": round(self.recorded, 3),
            "ch": self.channel_idx,
        }

    @classmethod
    def from_json(cls, raw: dict) -> Optional["Relayed"]:
        try:
            return cls(
                tg_message_id=int(raw["tg"]),
                timestamp=int(raw["ts"]),
                text=str(raw["text"]),
                author=(str(raw["author"]) if raw.get("author") is not None else None),
                # An entry with no timestamp is treated as current, not as
                # ancient: age-trimming it on load would quietly discard a
                # file written by an older or hand-edited build.
                recorded=float(raw["at"]) if "at" in raw else time.time(),
                channel_idx=(int(raw["ch"]) if raw.get("ch") is not None else None),
            )
        except (KeyError, TypeError, ValueError):
            return None


class MessageLog:
    """Recent relayed messages, newest last."""

    VERSION = 1

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        limit: int = DEFAULT_LIMIT,
        max_age: float = DEFAULT_MAX_AGE,
    ):
        self._path = Path(path)
        self._limit = max(1, limit)
        self._max_age = max_age
        self._entries: list[Relayed] = []
        # (target, who reacted, emoji) already acted on. The mesh relays a
        # message more than once, and the MeshCore One guide asks for exactly
        # this dedupe key.
        self._applied: set[tuple[str, str, str]] = set()

    # --- lifecycle --------------------------------------------------------

    def load(self) -> None:
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            log.info("No message log at %s yet", self._path)
            return
        except (json.JSONDecodeError, OSError, AttributeError, TypeError) as exc:
            log.warning("Could not read %s (%s); starting fresh", self._path, exc)
            return

        entries = raw.get("messages")
        if not isinstance(entries, list):
            log.warning("Message log at %s has no usable messages", self._path)
            return
        loaded = [Relayed.from_json(item) for item in entries if isinstance(item, dict)]
        self._entries = [entry for entry in loaded if entry is not None]
        dropped = len(loaded) - len(self._entries)
        if dropped:
            log.warning("Skipped %d unreadable entries in %s", dropped, self._path)

        applied = raw.get("applied")
        if isinstance(applied, list):
            for item in applied:
                if isinstance(item, list) and len(item) == 3:
                    self._applied.add((str(item[0]), str(item[1]), str(item[2])))
        self._trim()
        log.info("Loaded %d relayed message(s) from %s", len(self._entries), self._path)

    def __len__(self) -> int:
        return len(self._entries)

    # --- recording --------------------------------------------------------

    def record(
        self, *, tg_message_id: int, timestamp: int, text: str,
        author: Optional[str] = None, now: Optional[float] = None,
        channel_idx: Optional[int] = None,
    ) -> Relayed:
        entry = Relayed(
            tg_message_id=tg_message_id,
            timestamp=timestamp,
            text=text,
            author=author,
            recorded=time.time() if now is None else now,
            channel_idx=channel_idx,
        )
        self._entries.append(entry)
        self._trim(now=entry.recorded)
        self._save()
        return entry

    # --- lookup -----------------------------------------------------------

    def find_target(self, identifier: str) -> Optional[Relayed]:
        """The newest message a reaction with this identifier points at.

        Newest first, as the reference does: the hash is sixteen bits over the
        first five characters of the text in the MCO Advanced form, so repeats
        of a short message really can collide, and the recent one is meant.
        """
        for entry in reversed(self._entries):
            if identifier in entry.identifiers:
                return entry
        return None

    def find_telegram(self, tg_message_id: int) -> Optional[Relayed]:
        for entry in reversed(self._entries):
            if entry.tg_message_id == tg_message_id:
                return entry
        return None

    # --- dedupe -----------------------------------------------------------

    def already_applied(self, target: str, sender: Optional[str], emoji: str) -> bool:
        return (target, sender or "", emoji) in self._applied

    def mark_applied(self, target: str, sender: Optional[str], emoji: str) -> None:
        self._applied.add((target, sender or "", emoji))
        self._save()

    # --- housekeeping -----------------------------------------------------

    def _trim(self, now: Optional[float] = None) -> None:
        now = time.time() if now is None else now
        if self._max_age > 0:
            self._entries = [
                entry for entry in self._entries
                if now - entry.recorded <= self._max_age
            ]
        if len(self._entries) > self._limit:
            self._entries = self._entries[-self._limit:]
        # Reactions to messages we have forgotten can never be applied, so the
        # dedupe set has nothing left to protect.
        if len(self._applied) > self._limit * 4:
            live = set()
            for entry in self._entries:
                live |= entry.identifiers
            self._applied = {
                key for key in self._applied if key[0] in live
            }

    def _save(self) -> None:
        payload = json.dumps(
            {
                "version": self.VERSION,
                "messages": [entry.to_json() for entry in self._entries],
                "applied": sorted(list(key) for key in self._applied),
            },
            indent=0,
            ensure_ascii=False,
        )
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(
                dir=str(self._path.parent), prefix=self._path.name, suffix=".tmp"
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(payload)
                os.replace(tmp, self._path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        except OSError as exc:
            log.warning("Could not persist message log to %s: %s", self._path, exc)
