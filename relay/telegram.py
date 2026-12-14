"""Minimal async Telegram Bot API client (send + long-poll)."""

from __future__ import annotations

import asyncio
import logging
from typing import AsyncIterator, Callable, Optional

import httpx

log = logging.getLogger("relay.telegram")

# Telegram rejects text over 4096 characters and captions over 1024. Both are
# counted in UTF-16 code units, so an emoji costs two; the margin keeps a
# message full of them from tipping over a limit that looks satisfied here.
MAX_TEXT = 3900
MAX_CAPTION = 1000


def split_message(text: str, limit: int = MAX_TEXT) -> list[str]:
    """Break text into sendable parts, preferring line boundaries.

    Long output is split rather than cut off: a node list or a trace is only
    useful whole. Paragraph and line breaks are used where they fall, and a
    single line longer than the limit is hard-split rather than dropped.
    """
    text = text or ""
    if len(text) <= limit:
        return [text] if text else []

    parts: list[str] = []
    current = ""

    for line in text.split("\n"):
        # A single line too long to ever fit has to be broken mid-line.
        while len(line) > limit:
            if current:
                parts.append(current)
                current = ""
            parts.append(line[:limit])
            line = line[limit:]

        candidate = f"{current}\n{line}" if current else line
        if len(candidate) <= limit:
            current = candidate
        else:
            if current:
                parts.append(current)
            current = line

    if current:
        parts.append(current)
    return parts


class TelegramError(RuntimeError):
    """A Bot API call that failed, carrying Telegram's own explanation.

    Telegram answers every failure with a `description` saying exactly what
    was wrong -- "chat not found", "message text is empty", "not enough
    rights" -- which is worth far more than the status code on its own.
    """

    def __init__(self, method: str, status: int, data: dict) -> None:
        self.method = method
        self.status = status
        self.description = str(data.get("description") or "no description")
        self.parameters = data.get("parameters") or {}
        message = f"{method} failed ({status}): {self.description}"

        # A basic group becomes a supergroup the moment it needs a feature
        # only supergroups have -- which promoting a bot to admin can trigger.
        # The id changes, every later call fails, and the reply to the first
        # failure is the only place the new one is ever handed to you.
        migrated = self.parameters.get("migrate_to_chat_id")
        if migrated is not None:
            message += (
                f" -- the group became a supergroup and its id is now "
                f"{migrated}; put that in TELEGRAM_CHAT_ID"
            )
        super().__init__(message)


class TelegramClient:
    """Just enough of the Bot API: send a message, and long-poll for updates."""

    def __init__(self, token: str, chat_id: str, *, poll_timeout: int = 50,
                 on_chat_migrated: Optional[Callable[[str], None]] = None):
        self._base = f"https://api.telegram.org/bot{token}"
        self._chat_id = str(chat_id)
        self._on_chat_migrated = on_chat_migrated
        self._poll_timeout = poll_timeout
        # Read timeout must exceed the long-poll timeout.
        self._client = httpx.AsyncClient(timeout=httpx.Timeout(poll_timeout + 15))
        self._offset: Optional[int] = None

    async def close(self) -> None:
        await self._client.aclose()

    async def get_me(self) -> dict:
        """Verify the token; returns the bot's own account info."""
        return await self._call("getMe")

    async def set_my_commands(self, commands: list[dict]) -> bool:
        """Register the command list so Telegram offers autocomplete.

        Saves keeping BotFather in step by hand. Failure is not fatal: the
        commands still work when typed, they just aren't suggested.
        """
        if not commands:
            return False
        try:
            await self._call("setMyCommands", json={"commands": commands})
            log.info("Registered %d command(s) with Telegram", len(commands))
            return True
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not register commands (%s); typing them still works", exc)
            return False

    async def send_message(self, text: str,
                           *, thread_id: Optional[int] = None) -> Optional[int]:
        """Send text, splitting it across messages if it exceeds the limit.

        Returns the id of the first message, which is the one a reaction would
        land on, or None if nothing was sent.

        `thread_id` picks a forum topic. Leaving it out posts to the chat
        itself, which in a forum is the General topic -- so every existing
        caller keeps landing exactly where it always did.
        """
        parts = split_message(text)
        if len(parts) > 1:
            log.debug("Splitting a %d character message into %d parts",
                      len(text), len(parts))
        first_id: Optional[int] = None
        for part in parts:
            try:
                sent = await self._call(
                    "sendMessage",
                    json=self._addressed({
                        "text": part,
                        "disable_web_page_preview": True,
                    }, thread_id),
                )
                if first_id is None and isinstance(sent, dict):
                    first_id = sent.get("message_id")
            except Exception as exc:  # noqa: BLE001 - one failure must not lose the rest
                log.warning("Failed to send message to Telegram: %s", exc)
        return first_id

    async def set_message_reaction(
        self, message_id: int, emoji: Optional[str], *, big: bool = False
    ) -> bool:
        """Put one reaction on a message, or clear ours by passing None.

        Telegram allows a bot a single reaction per message, from its own fixed
        list of emoji, so this is a replacement rather than an addition. It
        needs no admin rights -- reading other people's reactions does.
        """
        reaction = [] if emoji is None else [{"type": "emoji", "emoji": emoji}]
        try:
            await self._call(
                "setMessageReaction",
                json={
                    "chat_id": self._chat_id,
                    "message_id": message_id,
                    "reaction": reaction,
                    "is_big": big,
                },
            )
            return True
        except Exception as exc:  # noqa: BLE001 - a missing reaction is cosmetic
            log.warning("Could not set reaction %s on message %s: %s",
                        emoji, message_id, exc)
            return False

    async def send_location(self, latitude: float, longitude: float) -> None:
        """Drop a map pin. Telegram renders this as an interactive map."""
        try:
            lat, lon = float(latitude), float(longitude)
        except (TypeError, ValueError):
            return
        # Out-of-range values would be rejected by the API; skip quietly rather
        # than turning a nice-to-have pin into a visible error.
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            log.debug("Refusing to pin an out-of-range position: %s, %s", lat, lon)
            return
        try:
            await self._call(
                "sendLocation",
                json={"chat_id": self._chat_id, "latitude": lat, "longitude": lon},
            )
        except Exception as exc:  # noqa: BLE001 - a missing pin must not lose the alert
            log.warning("Failed to send location pin: %s", exc)

    async def send_photo(
        self, image: bytes, *, caption: str = "", filename: str = "chart.png",
        thread_id: Optional[int] = None
    ) -> None:
        """Upload an image, following it with any caption too long to attach.

        Captions have a much smaller limit than messages, so rather than cut
        one short the overflow is sent as ordinary messages after the photo.
        """
        attached, overflow = caption, ""
        if len(caption) > MAX_CAPTION:
            parts = split_message(caption, MAX_CAPTION)
            attached, overflow = parts[0], "\n".join(parts[1:])

        try:
            resp = await self._client.post(
                f"{self._base}/sendPhoto",
                data=self._addressed({"caption": attached}, thread_id),
                files={"photo": (filename, image, "image/png")},
            )
            try:
                data = resp.json()
            except ValueError:
                data = {}
            if resp.is_error or not data.get("ok"):
                raise TelegramError("sendPhoto", resp.status_code, data)
        except Exception as exc:  # noqa: BLE001
            log.warning("Photo upload failed (%s); sending text instead", exc)
            await self.send_message(caption, thread_id=thread_id)
            return

        if overflow:
            await self.send_message(overflow, thread_id=thread_id)

    def _addressed(self, body: dict, thread_id: Optional[int]) -> dict:
        """Add the chat, and the topic when there is one.

        A `message_thread_id` of None and one left out are not the same to
        Telegram: the first is rejected, the second means the chat itself.
        """
        addressed = {"chat_id": self._chat_id, **body}
        if thread_id is not None:
            addressed["message_thread_id"] = thread_id
        return addressed

    # --- forum topics -----------------------------------------------------
    #
    # Topics exist only in a supergroup with the forum setting switched on,
    # and only a bot with can_manage_topics may touch them. Both are things
    # the chat's owner does in Telegram, not something a bot can arrange for
    # itself, so these report what went wrong rather than trying to recover.

    async def is_forum(self) -> bool:
        """Does this chat have topics turned on?"""
        try:
            chat = await self._call("getChat", json={"chat_id": self._chat_id})
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not read the chat (%s); assuming no topics", exc)
            return False
        return bool(isinstance(chat, dict) and chat.get("is_forum"))

    async def create_forum_topic(self, name: str) -> Optional[int]:
        """Make a topic and return its id, or None with the reason logged."""
        try:
            topic = await self._call(
                "createForumTopic",
                json={"chat_id": self._chat_id, "name": name[:128]},
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not create the topic %r: %s", name, exc)
            return None
        thread_id = topic.get("message_thread_id") if isinstance(topic, dict) else None
        if thread_id is None:
            log.warning("Telegram created %r but reported no topic id", name)
            return None
        return int(thread_id)

    async def edit_forum_topic(self, thread_id: int, name: str) -> bool:
        try:
            await self._call(
                "editForumTopic",
                json={"chat_id": self._chat_id, "message_thread_id": thread_id,
                      "name": name[:128]},
            )
            return True
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not rename topic %d: %s", thread_id, exc)
            return False

    async def close_forum_topic(self, thread_id: int) -> bool:
        """Close a topic: nothing new can be posted, everything stays readable."""
        try:
            await self._call(
                "closeForumTopic",
                json={"chat_id": self._chat_id, "message_thread_id": thread_id},
            )
            return True
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not close topic %d: %s", thread_id, exc)
            return False

    async def delete_forum_topic(self, thread_id: int) -> bool:
        """Delete a topic *and every message in it*. Telegram cannot undo this."""
        try:
            await self._call(
                "deleteForumTopic",
                json={"chat_id": self._chat_id, "message_thread_id": thread_id},
            )
            return True
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not delete topic %d: %s", thread_id, exc)
            return False

    async def poll_updates(
        self, *, reactions: bool = False
    ) -> AsyncIterator[tuple[str, dict]]:
        """Yield ("message", msg) and ("reaction", upd) for the chat, forever.

        Uses getUpdates long polling, so there can only be one of these at a
        time per bot. Only text messages from the configured chat are yielded;
        the bot's own outgoing messages never appear here.

        Reaction updates have to be asked for by name -- Telegram leaves
        message_reaction out of the default set -- and only arrive at all if
        the bot is an administrator of the chat. Reactions the bot itself sets
        are never reported back, which is what stops a bridged reaction from
        echoing round the loop.
        """
        wanted = ["message", "message_reaction"] if reactions else ["message"]

        # Skip the backlog: prime the offset to "now" so we don't replay
        # messages that arrived while the relay was offline.
        await self._prime_offset()

        while True:
            try:
                result = await self._call(
                    "getUpdates",
                    json={
                        "offset": self._offset,
                        "timeout": self._poll_timeout,
                        "allowed_updates": wanted,
                    },
                )
            except httpx.TimeoutException:
                continue
            except Exception as exc:  # noqa: BLE001
                log.warning("getUpdates failed (%s); backing off", exc)
                await asyncio.sleep(3)
                continue

            for update in result:
                self._offset = update["update_id"] + 1

                message = update.get("message")
                if message is not None:
                    if "text" not in message:
                        continue
                    if str(message.get("chat", {}).get("id")) != self._chat_id:
                        continue
                    yield "message", message
                    continue

                reaction = update.get("message_reaction")
                if reaction is not None:
                    if str(reaction.get("chat", {}).get("id")) != self._chat_id:
                        continue
                    yield "reaction", reaction

    async def poll_messages(self) -> AsyncIterator[dict]:
        """Just the messages, for callers that have no use for reactions."""
        async for kind, payload in self.poll_updates():
            if kind == "message":
                yield payload

    async def _prime_offset(self) -> None:
        try:
            updates = await self._call("getUpdates", json={"timeout": 0, "offset": -1})
            if updates:
                self._offset = updates[-1]["update_id"] + 1
        except Exception as exc:  # noqa: BLE001
            log.debug("Could not prime Telegram offset: %s", exc)

    async def _call(self, method: str, *, json: Optional[dict] = None,
                    _follow_migration: bool = True):
        """Call a Bot API method, raising TelegramError with what it said.

        Deliberately not raise_for_status(): that reports the status line and
        throws the body away, and the body is the only part that says *why*.
        It also puts the URL in the message, which on this API means the bot
        token ends up in the journal.
        """
        resp = await self._client.post(f"{self._base}/{method}", json=json or {})
        try:
            data = resp.json()
        except ValueError:
            data = {}
        if not resp.is_error and data.get("ok"):
            return data["result"]

        error = TelegramError(method, resp.status_code, data)
        migrated = error.parameters.get("migrate_to_chat_id")
        if migrated is None or not _follow_migration:
            raise error

        # Telegram has handed us the new id. Adopting it costs nothing, and
        # the alternative is every call failing until someone notices and
        # edits a file by hand.
        self.adopt_chat_id(str(migrated))
        if json and "chat_id" in json:
            json = {**json, "chat_id": self._chat_id}
        # Once only: a second migration reply to the retry would mean we are
        # being bounced around, and that is worth failing on.
        return await self._call(method, json=json, _follow_migration=False)

    def adopt_chat_id(self, chat_id: str) -> None:
        """Switch to a new chat id for this run, and try to make it stick."""
        if chat_id == self._chat_id:
            return
        log.warning("The chat became a supergroup: id %s is now %s",
                    self._chat_id, chat_id)
        self._chat_id = chat_id
        if self._on_chat_migrated is None:
            return
        try:
            self._on_chat_migrated(chat_id)
        except Exception as exc:  # noqa: BLE001 - saving is a bonus, not the job
            log.warning("Could not record the new chat id (%s); this run is "
                        "fine but the next restart will need it again", exc)
