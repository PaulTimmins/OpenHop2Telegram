"""Wires an OpenHop/MeshCore node to a Telegram chat, in both directions."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Optional

from meshcore import MeshCore, EventType

from . import grouptext
from . import mcoimg
from . import reactions
from .config import NODE_TYPES, Config, persist_setting
from .topics import ChannelNameError, TopicMap, canonical_name
from .commands import CommandRouter, published_commands
from .coordination import Coordinator
from .msglog import MessageLog
from .nodes import SeenNodes, describe, type_code
from .proptest import ProbeLog, format_probe, parse_probe
from .provisioning import ensure_device_clock
from .syncstatus import SyncStatus
from .wardriving import WardriverLog, format_alert, parse_sighting
from .telegram import TelegramClient

log = logging.getLogger("relay.bridge")

# How many channel slots to probe when resolving a channel by name.
_MAX_CHANNEL_SCAN = 16

# CMD_SEND_RAW_PACKET: hand the node a finished packet to transmit verbatim.
# Sent with no payload it is a harmless capability probe -- a node that has
# the command complains the frame is too short, one that doesn't says it has
# never heard of it, and neither transmits anything.
_CMD_SEND_RAW_PACKET = 0x41
_ERR_UNSUPPORTED_CMD = 1
_ERR_ILLEGAL_ARG = 6

# How long one of our own transmissions stays recognisable if it comes back.
# Generous: a flood can be repeated for a while after it goes out.
_ECHO_WINDOW = 300.0
_ECHO_MEMORY = 64


def _utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def _split_words(text: str, limit: int, measure=len) -> list[str]:
    """Break text into pieces of at most `limit`, on word boundaries.

    `measure` is how a piece's size is counted: characters by default, or
    UTF-8 bytes when the caller is working to the on-air limit, which the
    firmware counts in bytes.
    """
    words = (text or "").split()
    if not words:
        return [""]

    def _cut(word: str) -> tuple[str, str]:
        """Split one over-long word at the last position that still fits.

        No measure counts a piece as smaller than its character count, so
        `limit` characters is where to start looking rather than the end.
        """
        for end in range(min(len(word), limit), 0, -1):
            if measure(word[:end]) <= limit:
                return word[:end], word[end:]
        return word[:1], word[1:]

    chunks: list[str] = []
    current = ""
    for word in words:
        # A single word longer than the limit has to be cut somewhere.
        while measure(word) > limit:
            if current:
                chunks.append(current)
                current = ""
            head, word = _cut(word)
            chunks.append(head)

        candidate = f"{current} {word}" if current else word
        if measure(candidate) <= limit:
            current = candidate
        else:
            chunks.append(current)
            current = word
    if current:
        chunks.append(current)
    return chunks


def _author_of(text: str) -> Optional[str]:
    """The name MeshCore group text carries in front of the body.

    The reaction hashes are computed over the author and the body separately,
    so this has to come back off before either side is hashed. Bounded the
    same way the pixel-art and reaction parsers bound it.
    """
    head, separator, _ = text.partition(":")
    if not separator:
        return None
    name = head.strip()
    if not name or len(name) > 63:
        return None
    return name


def _first_emoji(reaction_list) -> Optional[str]:
    """The first plain emoji in a Telegram reaction list.

    Custom and paid reactions carry an id rather than a character and have no
    equivalent on the mesh, so they are skipped rather than guessed at.
    """
    if not isinstance(reaction_list, list):
        return None
    for item in reaction_list:
        if isinstance(item, dict) and item.get("type") == "emoji":
            emoji = item.get("emoji")
            if isinstance(emoji, str) and emoji:
                return emoji
    return None


class Bridge:
    def __init__(self, config: Config):
        self._cfg = config
        self._mesh: Optional[MeshCore] = None
        self._tg: Optional[TelegramClient] = None
        self._channel_idx: int = config.channel_index
        self._seen = SeenNodes(config.seen_nodes_file)
        self._coord = Coordinator(config.lock_dir)
        # Set by the DISCONNECTED handler / health check to wake the supervisor.
        self._lost: Optional[asyncio.Event] = None
        self._paused = False
        self._poll_task: Optional[asyncio.Task] = None
        self._wardriving_idx: Optional[int] = None
        self._proptest_idx: Optional[int] = None
        # Hashtag channels bridged to their own Telegram topics. The main
        # configured channel is not in here: it keeps its place in General.
        self._topics = TopicMap(config.topics_file)
        # Whether the chat can hold topics at all, settled once per session.
        self._forum: Optional[bool] = None
        self._probes = ProbeLog(config.proptest_log)
        self._probe_seq = 0
        # Kept on the bridge, not the task, so the schedule and the
        # counters survive the session being rebuilt.
        self._last_beacon: Optional[float] = None
        self._probes_sent = 0
        # Flood scope is a mode on the node, not a per-packet field, so the
        # beacon has to set it, transmit and put it back. Every other
        # transmission takes this lock too, or one could slip out mid-window
        # carrying the beacon's scope.
        self._send_lock = asyncio.Lock()
        # What the node last reported for its path hash mode, so the startup
        # status can state it rather than assuming the write landed.
        self._node_path_hash_mode: Optional[int] = None
        # Whether this node can transmit a packet we built, and the material
        # needed to build one. Re-established every session: a node can be
        # upgraded, reconfigured or swapped under a long-running relay.
        self._raw_send = False
        self._channel_secret: Optional[bytes] = None
        # Per-channel keys for the bridged topics, read on first use. None
        # is a remembered answer too: it stops a keyless channel re-asking
        # the node on every message.
        self._secrets: dict[int, Optional[bytes]] = {}
        self._scope_key: Optional[bytes] = None
        # On-air lines this relay injected, kept briefly so its own traffic
        # coming back through the node isn't posted to the chat as though
        # someone else had said it. The node drops the echo of a message it
        # composed itself, by remembering the packet hash before transmitting
        # -- a packet we hand it finished was never registered that way.
        self._sent_lines: dict[str, float] = {}
        self._probes_heard = 0
        self._logged_unknown_idx: set = set()
        # Anything on the probe channel that wasn't a peer probe, split
        # so /proptest can distinguish 'heard nothing' from 'heard
        # traffic but not probes'.
        self._probes_heard_other = 0
        self._own_probes_seen = 0
        self._probe_task: Optional[asyncio.Task] = None
        self._wardrivers = WardriverLog(config.wardriving_log_file)
        # What was relayed recently, so a reaction -- which names its target by
        # hashing the target's own timestamp, author and text -- can find it.
        self._msglog = MessageLog(
            config.message_log_file, limit=config.message_log_limit
        )
        self._msglog_loaded = False
        self._wardriving_re = (
            re.compile(config.wardriving_pattern)
            if config.wardriving_pattern
            else None
        )
        self._wardrivers_loaded = False
        self._last_wardriver_alert = 0.0
        self._seeded = False
        self._announced_offline = False
        self._warned_store = False
        self._commands = (
            CommandRouter(
                store=self._seen,
                telegram=None,  # set once the client exists
                mesh_getter=lambda: self._mesh,
                metrics_path=config.metrics_csv,
                path_hash_bytes=config.path_hash_bytes,
                sync_config_path=config.sync_config_path,
                proptest_log=config.proptest_log,
                proptest_interval=config.proptest_interval,
                proptest_status=self.proptest_status,
                advert_cooldown=config.advert_cooldown,
                send_lock=self._send_lock,
                sync_status=SyncStatus(config.sync_status_path),
                bridge=self,
            )
            if config.commands_enabled
            else None
        )

    async def run(self) -> None:
        cfg = self._cfg

        self._tg = TelegramClient(
            cfg.telegram_bot_token,
            cfg.telegram_chat_id,
            on_chat_migrated=self._save_chat_id,
        )
        me = await self._tg.get_me()
        log.info("Telegram connected as @%s", me.get("username", "?"))

        if self._commands is not None:
            self._commands._tg = self._tg
            log.info("Slash commands enabled (/help for the list)")
            if cfg.publish_commands:
                # Keeps Telegram's autocomplete in step with the code, so the
                # list never has to be pasted into BotFather by hand.
                await self._tg.set_my_commands(published_commands())

        # Lets maintenance tools tell that a relay is holding the node.
        self._coord.write_pid()

        # The Telegram side is independent of the mesh link, so it keeps running
        # across mesh reconnects rather than being torn down with each session.
        tg_task = (
            asyncio.create_task(self._telegram_loop(), name="tg-poll")
            if cfg.relay_tg_to_mesh
            else None
        )

        try:
            await self._supervise()
        finally:
            if tg_task is not None:
                tg_task.cancel()
                try:
                    await tg_task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
            await self.aclose()

    async def _supervise(self) -> None:
        """Keep a mesh session alive forever, reconnecting with backoff.

        meshcore's own auto-reconnect gives up after a handful of fast attempts,
        which is not enough to survive the node being reconfigured or rebooted.
        This loop retries indefinitely instead.
        """
        cfg = self._cfg
        delay = cfg.reconnect_min_delay
        first = True

        while True:
            try:
                await self._connect_session()
            except Exception as exc:  # noqa: BLE001
                log.warning(
                    "Connection to %s:%s failed (%s); retrying in %.0fs",
                    cfg.openhop_host,
                    cfg.openhop_port,
                    exc,
                    delay,
                )
                await self._announce_offline(str(exc))
                await asyncio.sleep(delay)
                delay = min(delay * 2, cfg.reconnect_max_delay)
                continue

            # Connected: reset the backoff so the next outage starts short.
            delay = cfg.reconnect_min_delay
            await self._announce_online(first)
            first = False

            try:
                await self._await_disconnect()
            finally:
                await self._teardown_session()

            if self._paused:
                # A tool asked for the node; hand it over and wait our turn.
                await self._wait_out_pause()
                continue

            log.warning("Mesh connection lost; reconnecting in %.0fs", delay)
            await self._announce_offline("connection lost")
            await asyncio.sleep(delay)

    async def _wait_out_pause(self) -> None:
        """Stay off the node until the pause request is withdrawn."""
        self._paused = False
        log.info("Released the node; waiting for %s to be removed", self._coord.pause_file)
        if self._cfg.notify_connection_events and self._tg is not None:
            await self._tg.send_message(
                "\U0001F503 Handed the node to a maintenance task; back shortly."
            )

        self._coord.mark_released()
        try:
            while self._coord.pause_requested():
                await asyncio.sleep(1)
        finally:
            self._coord.clear_released()
        log.info("Pause lifted; reconnecting")

    async def _connect_session(self) -> None:
        """Open a mesh session and attach every subscription it needs."""
        cfg = self._cfg
        self._lost = asyncio.Event()

        log.info("Connecting to OpenHop at %s:%s ...", cfg.openhop_host, cfg.openhop_port)
        # A high attempt count lets the library ride out brief blips on its own;
        # anything worse falls through to _supervise, which never gives up.
        self._mesh = await MeshCore.create_tcp(
            cfg.openhop_host,
            cfg.openhop_port,
            auto_reconnect=True,
            max_reconnect_attempts=1_000_000,
        )
        log.info("Connected to OpenHop MeshCore node")

        self._mesh.subscribe(EventType.DISCONNECTED, self._on_disconnected)

        # Before anything that the node timestamps for us. On the fallback
        # (non-raw) send path the node stamps channel messages from its own
        # clock, so a wrong one is on the air immediately.
        if cfg.set_device_clock:
            await ensure_device_clock(
                self._mesh, tolerance=cfg.device_clock_tolerance
            )

        if cfg.set_path_hash_mode:
            await self._apply_path_hash_mode()

        self._channel_idx = await self._resolve_channel_index()
        log.info(
            "Relaying channel %r (index %d)  [%s]",
            cfg.channel_name,
            self._channel_idx,
            cfg.direction,
        )

        await self._setup_raw_sender()

        if cfg.wardriving_enabled:
            await self._setup_wardriving()

        if cfg.proptest_enabled:
            await self._setup_proptest()

        # Channels bridged to their own topics, whose slots may have moved
        # since the last run.
        await self._restore_bridged_channels()

        # Subscribe before auto-fetch starts, or messages drained in between
        # arrive with no handler attached and are lost. One subscription serves
        # the relayed channel, the bridged topics and wardriving; the handler
        # routes by index.
        if (
            cfg.relay_mesh_to_tg
            or self._wardriving_idx is not None
            or self._proptest_idx is not None
            or len(self._topics)
        ):
            self._mesh.subscribe(EventType.CHANNEL_MSG_RECV, self._on_mesh_message)

        # Pictures travel as channel app data, not as text, whenever the
        # sending client can manage it -- basE91 costs a third more airtime.
        # The event is companion firmware v1.15.0 and up, and only exists in
        # newer meshcore releases, so both are checked rather than assumed:
        # an AttributeError here would take the whole relay down at startup.
        if cfg.relay_mesh_to_tg and cfg.render_pixel_art:
            channel_data = getattr(EventType, "CHANNEL_DATA_RECV", None)
            if channel_data is None:
                log.info(
                    "This meshcore build has no channel-data event; pictures "
                    "sent as binary app data won't be seen (text im3: still is)"
                )
            else:
                self._mesh.subscribe(channel_data, self._on_channel_data)

        if cfg.notify_new_nodes:
            # Only seed once per process: on later reconnects the store is
            # already populated, and re-seeding would hide nodes that appeared
            # while we were offline.
            await self._prime_seen_nodes(announce_summary=not self._seeded)
            self._seeded = True
            # Three detectors, because which push a node emits depends on its
            # firmware and auto-add setting: the new-contact push, any advert,
            # and a periodic diff of the contact list as the guarantee.
            self._mesh.subscribe(EventType.NEW_CONTACT, self._on_new_contact)
            self._mesh.subscribe(EventType.ADVERTISEMENT, self._on_advertisement)
            if cfg.node_poll_interval > 0:
                self._poll_task = asyncio.create_task(
                    self._poll_new_nodes(), name="node-poll"
                )

        # Auto-fetch pulls queued messages off the node and emits *_MSG_RECV events.
        await self._mesh.start_auto_message_fetching()

    async def _apply_path_hash_mode(self) -> None:
        """Put the radio on the configured path hash width.

        This is a node setting, not something the client can decide per packet:
        adverts, contacts and messages all carry the width the node is set to.
        Configuring it here means every relay agrees without visiting each
        radio, and it's what makes adverts go out at the intended width.

        The node stores it as a two-bit mode where the width is mode + 1 bytes,
        which is a different encoding from the trace flags — hence the separate
        conversion.
        """
        assert self._mesh is not None
        cfg = self._cfg
        commands = self._mesh.commands

        setter = getattr(commands, "set_path_hash_mode", None)
        if setter is None:
            log.warning("This meshcore version can't set the path hash mode")
            return

        wanted = cfg.path_hash_mode
        current = None
        getter = getattr(commands, "get_path_hash_mode", None)
        if getter is not None:
            try:
                current = await getter()
            except Exception as exc:  # noqa: BLE001
                log.debug("Could not read the current path hash mode: %s", exc)

        if current == wanted:
            self._node_path_hash_mode = current
            log.info(
                "Node is already using %d byte path hashes (mode %d)",
                cfg.path_hash_bytes,
                wanted,
            )
            return

        try:
            result = await setter(wanted)
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not set the path hash mode: %s", exc)
            return
        if getattr(result, "type", None) == EventType.ERROR:
            log.warning("Node refused the path hash mode: %s", result.payload)
            return

        # Read it back: a node that accepts the command but ignores it would
        # otherwise look configured while still transmitting at the old width.
        confirmed = None
        if getter is not None:
            try:
                confirmed = await getter()
            except Exception:  # noqa: BLE001
                confirmed = None

        if confirmed is not None and confirmed != wanted:
            self._node_path_hash_mode = confirmed
            log.warning(
                "Asked for %d byte path hashes (mode %d) but the node reports "
                "mode %s. Adverts and path discovery use the node's width, "
                "not ours, so they will stay at %d byte(s).",
                cfg.path_hash_bytes,
                wanted,
                confirmed,
                confirmed + 1,
            )
            if self._tg is not None:
                await self._tg.send_message(
                    f"⚠️ {cfg.relay_name}: asked the node for "
                    f"{cfg.path_hash_bytes}-byte path hashes but it reports "
                    f"{confirmed + 1}-byte (mode {confirmed}). Adverts and "
                    f"route discovery will keep using its width."
                )
            return

        self._node_path_hash_mode = confirmed if confirmed is not None else wanted
        log.info(
            "Set the node to %d byte path hashes (mode %d, was %s)",
            cfg.path_hash_bytes,
            wanted,
            "unknown" if current is None else current,
        )

    # --- putting the sender's own name on the wire -------------------------

    async def _setup_raw_sender(self) -> None:
        """Decide whether this session can name the sender of a relayed message.

        The companion channel-send command has no sender field: the node
        labels the message with its own advert name, so everything from
        Telegram arrives on the mesh under the radio's name rather than the
        person's. Building the packet here and handing it over finished is
        the way around that, and it needs three things to be true -- the node
        implements the raw packet command, we can read the channel's key, and
        the path hash width is one a packet can carry. Any of them missing
        and the relay just keeps doing what it did before.
        """
        cfg = self._cfg
        self._raw_send = False
        self._channel_secret = None
        self._scope_key = None
        # A node can be swapped, reflashed or reconfigured between sessions,
        # so cached keys from the last one are not to be trusted.
        self._secrets.clear()

        if cfg.mesh_sender_mode != "telegram" or not cfg.relay_tg_to_mesh:
            return

        if not grouptext.crypto_available():
            log.warning(
                "Can't name Telegram senders on the mesh: pycryptodome is "
                "missing, so a channel packet can't be encrypted here. "
                "Messages will go out under the radio's name."
            )
            return

        if cfg.path_hash_bytes not in grouptext.RAW_PATH_HASH_BYTES:
            log.warning(
                "Can't name Telegram senders on the mesh: a packet encodes "
                "its path hash width in two bits and %d bytes is reserved. "
                "Messages will go out under the radio's name.",
                cfg.path_hash_bytes,
            )
            return

        if not await self._probe_raw_packet():
            log.info(
                "This node has no raw packet command, so relayed messages "
                "carry its name rather than the Telegram sender's."
            )
            return

        secret = await self._fetch_channel_secret()
        if secret is None:
            log.warning(
                "Couldn't read the key for channel %d, so relayed messages "
                "will go out under the radio's name.",
                self._channel_idx,
            )
            return

        self._channel_secret = secret
        # A raw packet is transmitted verbatim, so the node applies none of
        # its own scope to it. Read the default and apply it here, or a
        # scoped mesh would quietly drop everything this relay sends.
        self._scope_key = await self._fetch_default_scope()
        self._raw_send = True
        log.info(
            "Relayed messages will carry the Telegram sender's name "
            "(raw packet send, %d byte path hashes, scope %s)",
            cfg.path_hash_bytes,
            self._scope_key.hex()[:8] if self._scope_key else "none",
        )

    async def _probe_raw_packet(self) -> bool:
        """Ask the node whether it implements the raw packet command.

        Sends the command with an empty payload, which transmits nothing: a
        node that has it rejects the frame as too short, one that doesn't
        rejects the command itself, and the two error codes tell them apart.
        """
        assert self._mesh is not None
        try:
            result = await self._mesh.commands.send(
                bytes([_CMD_SEND_RAW_PACKET]), [EventType.OK, EventType.ERROR]
            )
        except Exception as exc:  # noqa: BLE001
            log.debug("Raw packet probe failed: %s", exc)
            return False

        if getattr(result, "type", None) != EventType.ERROR:
            # Nothing should accept an empty raw packet. Treat a surprise as
            # a no rather than start transmitting against an unknown node.
            log.debug("Raw packet probe got an unexpected %s", result)
            return False

        code = (result.payload or {}).get("error_code")
        if code == _ERR_ILLEGAL_ARG:
            return True
        if code != _ERR_UNSUPPORTED_CMD:
            log.debug("Raw packet probe got error code %s", code)
        return False

    async def _fetch_channel_secret(
        self, channel_idx: Optional[int] = None
    ) -> Optional[bytes]:
        """Read a channel's key, which we need to encrypt to it.

        Every bridged channel has a key of its own. Using the wrong one does
        not fail loudly -- the packet goes out and nobody on that channel can
        read it -- so each index is fetched and cached separately rather than
        sharing the main channel's.
        """
        assert self._mesh is not None
        index = self._channel_idx if channel_idx is None else channel_idx
        try:
            result = await self._mesh.commands.get_channel(index)
        except Exception as exc:  # noqa: BLE001
            log.debug("Could not read channel %d: %s", index, exc)
            return None
        if getattr(result, "type", None) == EventType.ERROR:
            log.debug("Node refused to describe channel %d: %s",
                      index, result.payload)
            return None

        secret = (result.payload or {}).get("channel_secret")
        if not isinstance(secret, (bytes, bytearray)) or len(secret) < 16:
            return None
        secret = bytes(secret)
        # An empty slot reports an all-zero key; encrypting to that would
        # produce a packet nobody can read.
        if secret == b"\x00" * len(secret):
            log.debug("Channel %d reports an empty key", index)
            return None
        return secret

    async def _secret_for(self, channel_idx: int) -> Optional[bytes]:
        """The key for a channel, read once per session and remembered."""
        if channel_idx == self._channel_idx:
            return self._channel_secret
        if channel_idx in self._secrets:
            return self._secrets[channel_idx]
        secret = await self._fetch_channel_secret(channel_idx)
        self._secrets[channel_idx] = secret
        if secret is None:
            log.warning(
                "No key for channel %d, so messages to it will carry the "
                "node's own name instead of the sender's", channel_idx)
        return secret

    async def _fetch_default_scope(self) -> Optional[bytes]:
        """The node's default flood scope key, or None when it floods plain."""
        assert self._mesh is not None
        getter = getattr(self._mesh.commands, "get_default_flood_scope", None)
        if getter is None:
            log.debug("This meshcore version can't read the default flood scope")
            return None
        try:
            result = await getter()
        except Exception as exc:  # noqa: BLE001
            log.debug("Could not read the default flood scope: %s", exc)
            return None
        if getattr(result, "type", None) == EventType.ERROR:
            return None

        raw = (result.payload or {}).get("scope_key")
        if not raw:
            return None
        try:
            key = bytes.fromhex(raw) if isinstance(raw, str) else bytes(raw)
        except ValueError:
            return None
        if len(key) != 16 or key == b"\x00" * 16:
            return None
        return key

    async def _send_named(self, sender: str, text: str,
                          *, channel_idx: Optional[int] = None) -> Optional[str]:
        """Transmit one channel message under `sender`.

        Returns None when it went out, or a reason when it didn't. A node
        that turns out not to support the command after all is demoted so
        later messages take the ordinary path instead of failing again.
        """
        assert self._mesh is not None
        index = self._channel_idx if channel_idx is None else channel_idx
        secret = await self._secret_for(index)
        if secret is None:
            return "no channel key"

        try:
            packet = grouptext.build(
                secret,
                sender,
                text,
                timestamp=int(time.time()),
                path_hash_bytes=self._cfg.path_hash_bytes,
                scope_key=self._scope_key,
            )
        except grouptext.Unsupported as exc:
            return str(exc)

        # Priority byte: the node accepts it for protocol compatibility and
        # currently ignores it.
        frame = bytes([_CMD_SEND_RAW_PACKET, 0]) + packet
        try:
            async with self._send_lock:
                result = await self._mesh.commands.send(
                    frame, [EventType.OK, EventType.ERROR]
                )
        except Exception as exc:  # noqa: BLE001
            return str(exc)

        if getattr(result, "type", None) != EventType.ERROR:
            self._remember_sent(f"{sender}: {text}")
            return None

        payload = result.payload or {}
        if payload.get("error_code") == _ERR_UNSUPPORTED_CMD:
            self._raw_send = False
            log.warning(
                "Node stopped accepting raw packets; relayed messages will "
                "carry its name from now on."
            )
            return "the node stopped accepting raw packets"
        return str(payload)

    def _remember_sent(self, line: str) -> None:
        """Note an on-air line we transmitted, so we can recognise its echo."""
        now = time.time()
        self._sent_lines[line] = now
        if len(self._sent_lines) <= _ECHO_MEMORY:
            return
        fresh = {
            text: when
            for text, when in self._sent_lines.items()
            if now - when < _ECHO_WINDOW
        }
        # Age alone can leave this large if the chat is busy, so the oldest
        # go too. Losing one means at worst relaying our own line back.
        self._sent_lines = dict(
            sorted(fresh.items(), key=lambda item: item[1])[-_ECHO_MEMORY:]
        )

    def _is_own_echo(self, text: str) -> bool:
        """Whether this arriving line is one this relay just transmitted."""
        when = self._sent_lines.get(text)
        return when is not None and (time.time() - when) < _ECHO_WINDOW

    async def _await_disconnect(self) -> None:
        """Block until the link drops, polling the node if a health check is on."""
        assert self._lost is not None
        interval = self._cfg.healthcheck_interval
        if interval <= 0:
            # Health checks off, but we still have to notice a pause request.
            while not self._lost.is_set():
                if self._coord.pause_requested():
                    log.info("Pause requested; releasing the node")
                    self._paused = True
                    return
                try:
                    await asyncio.wait_for(self._lost.wait(), timeout=2.0)
                    return
                except asyncio.TimeoutError:
                    pass
            return

        # Poll often enough that a pause request is noticed promptly, rather than
        # only at the health-check interval.
        tick = min(interval, 2.0)
        elapsed = 0.0

        while not self._lost.is_set():
            if self._coord.pause_requested():
                log.info("Pause requested; releasing the node")
                self._paused = True
                return
            try:
                await asyncio.wait_for(self._lost.wait(), timeout=tick)
                return
            except asyncio.TimeoutError:
                pass

            elapsed += tick
            if elapsed >= interval:
                elapsed = 0.0
                if not await self._healthy():
                    log.warning("Health check failed; treating the link as down")
                    return

    async def _healthy(self) -> bool:
        """Ask the node for its time as a cheap liveness probe.

        A TCP session can stay open while the node stops answering (this is what
        a silent stall looks like), so waiting for a socket error isn't enough.

        This doubles as a keepalive: OpenHop drops companion clients that go
        quiet (`idle_timeout`), and on an otherwise idle channel this probe is
        the only traffic. HEALTHCHECK_INTERVAL therefore has to stay comfortably
        below the node's idle timeout, or the node hangs up and the relay
        rebuilds the session every couple of minutes for no reason.
        """
        if self._mesh is None:
            return False
        try:
            result = await asyncio.wait_for(self._mesh.commands.get_time(), timeout=20)
        except Exception as exc:  # noqa: BLE001
            log.debug("Health check error: %s", exc)
            return False
        return getattr(result, "type", None) != EventType.ERROR

    async def _on_disconnected(self, event) -> None:
        payload = getattr(event, "payload", None) or {}
        reason = payload.get("reason", "unknown")
        if payload.get("reason") == "manual_disconnect":
            return  # our own shutdown
        log.warning("Node reported disconnect (reason=%s)", reason)
        if self._lost is not None:
            self._lost.set()

    async def _teardown_session(self) -> None:
        """Drop the current mesh session so the next attempt starts clean."""
        for attr in ("_poll_task", "_probe_task"):
            running = getattr(self, attr, None)
            if running is not None:
                setattr(self, attr, None)
                running.cancel()
                try:
                    await running
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass

        task, self._poll_task = self._poll_task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

        mesh, self._mesh = self._mesh, None
        if mesh is None:
            return
        try:
            await mesh.stop_auto_message_fetching()
        except Exception:  # noqa: BLE001
            pass
        try:
            await mesh.disconnect()
        except Exception:  # noqa: BLE001
            pass

    # --- connection notifications -----------------------------------------

    async def _announce_online(self, first: bool) -> None:
        self._announced_offline = False
        if self._tg is None:
            return
        if first:
            # Reported on every start, not just the first ever run, so each
            # relay says what it is and what it knows. With several relays in
            # one chat this is the only thing distinguishing them.
            await self._tg.send_message(self._status_report())
        elif self._cfg.notify_connection_events:
            await self._tg.send_message(
                f"✅ {self._cfg.relay_name} reconnected to the mesh node."
            )

    def _status_report(self) -> str:
        """What this relay is and what it currently knows."""
        cfg = self._cfg
        lines = [
            f"✅ Relay online — {cfg.relay_name}",
            f"  channel “{cfg.channel_name}” ↔ this chat ({cfg.direction})",
        ]

        if cfg.notify_new_nodes:
            count = len(self._seen)
            broken = getattr(self._seen, "unusable_reason", None)
            if broken:
                lines.append("  nodes: store unreadable — alerts unreliable")
            else:
                lines.append(
                    f"  tracking {count} node(s); you'll get an alert when a "
                    f"new one appears"
                )
        else:
            lines.append("  new-node alerts: off")

        mode = self._node_path_hash_mode
        if mode is None:
            lines.append(
                f"  path hashes: wanted {cfg.path_hash_bytes} byte(s); the node "
                f"didn't say what it's using"
            )
        elif mode == cfg.path_hash_mode:
            lines.append(f"  path hashes: {mode + 1} byte(s) (mode {mode})")
        else:
            lines.append(
                f"  path hashes: ⚠️ node is on {mode + 1} byte(s) (mode {mode}), "
                f"not the {cfg.path_hash_bytes} configured"
            )

        if cfg.relay_tg_to_mesh:
            if self._raw_send:
                lines.append("  outgoing: sent under the Telegram sender's name")
            elif cfg.mesh_sender_mode == "telegram":
                lines.append(
                    "  outgoing: under the radio's name — this node can't send "
                    "a packet we built"
                )

        if self._wardriving_idx is not None:
            lines.append(f"  wardrivers: watching “{cfg.wardriving_channel}”")
        if self._proptest_idx is not None:
            lines.append(
                f"  propagation: beaconing “{cfg.proptest_channel}” every "
                f"{cfg.proptest_interval / 60:g}m"
            )
        return "\n".join(lines)

    async def _announce_offline(self, reason: str) -> None:
        # Only the first failure in an outage is reported, so a node that stays
        # down doesn't produce a message per retry.
        if self._announced_offline or self._tg is None:
            return
        self._announced_offline = True
        if self._cfg.notify_connection_events:
            await self._tg.send_message(
                f"⚠️ {self._cfg.relay_name} lost the mesh node ({reason}). "
                f"Retrying until it's back."
            )

    # --- mesh -> telegram -------------------------------------------------

    async def _on_mesh_message(self, event) -> None:
        payload = event.payload or {}
        idx = payload.get("channel_idx")

        text = (payload.get("text") or "").strip()
        if not text:
            return

        # Which indices we care about, logged the first time each unexpected
        # index shows up. Without this, "nothing happened" can't be told apart
        # from "arrived on a channel we weren't watching".
        if idx not in self._known_channel_idx():
            if idx not in self._logged_unknown_idx:
                self._logged_unknown_idx.add(idx)
                log.info(
                    "Channel message on index %r, which isn't one we watch "
                    "(relay=%r wardriving=%r proptest=%r): %r",
                    idx,
                    self._channel_idx,
                    self._wardriving_idx,
                    self._proptest_idx,
                    text[:60],
                )
        else:
            log.debug("Channel message on index %r: %r", idx, text[:60])

        if self._wardriving_idx is not None and idx == self._wardriving_idx:
            await self._on_wardriving_message(text)
            return

        if self._proptest_idx is not None and idx == self._proptest_idx:
            self._on_probe(payload, text)
            return

        if not self._cfg.relay_mesh_to_tg:
            return

        # A bridged hashtag channel posts to its own topic; the configured
        # channel keeps posting to the chat itself, which is General.
        bridged = self._topics.by_channel(idx)
        if bridged is None and idx != self._channel_idx:
            return
        thread_id = bridged.topic_id if bridged is not None else None

        if self._is_own_echo(text):
            log.debug("Ignoring our own transmission coming back: %r", text[:60])
            return

        sender = self._format_sender(payload)

        if self._cfg.reactions_enabled and await self._apply_mesh_reaction(text):
            return

        if self._cfg.render_pixel_art and await self._relay_pixel_art(
                text, sender, thread_id=thread_id):
            return

        log.info("mesh -> tg%s: %s%s",
                 f" [{bridged.name}]" if bridged else "",
                 f"{sender}: " if sender else "", text)
        assert self._tg is not None
        message_id = await self._tg.send_message(
            f"\U0001F4E1 {sender}: {text}" if sender else f"\U0001F4E1 {text}",
            thread_id=thread_id,
        )
        if message_id is not None and self._cfg.reactions_enabled:
            self._remember_relayed(message_id, payload, text, idx)

    # --- reactions --------------------------------------------------------

    def _ensure_msglog(self) -> MessageLog:
        """Load the relayed-message store once, on first use."""
        if not self._msglog_loaded:
            self._msglog.load()
            self._msglog_loaded = True
        return self._msglog

    def _remember_relayed(self, message_id: int, payload: dict, text: str,
                          channel_idx: Optional[int] = None) -> None:
        """Pair a mesh message with the Telegram copy it just became.

        The sender timestamp is the one every node agrees on -- the MeshCore
        One guide is explicit that the local receive time must not be used, or
        no two nodes compute the same hash.
        """
        timestamp = payload.get("sender_timestamp")
        if not isinstance(timestamp, int):
            log.debug("No sender timestamp on %r; reactions can't target it", text[:40])
            return
        self._ensure_msglog().record(
            tg_message_id=message_id,
            timestamp=timestamp,
            text=text,
            author=_author_of(text),
            channel_idx=channel_idx,
        )

    async def _apply_mesh_reaction(self, text: str) -> bool:
        """Put a reaction from the mesh onto the Telegram copy. True if handled.

        Handled either way once it parses: a reaction is machinery, not
        conversation, so relaying the raw "r:1a2b:00" to the chat would be
        noise whether or not its target is still known.
        """
        reaction = reactions.parse(text)
        if reaction is None:
            return False

        assert self._tg is not None
        store = self._ensure_msglog()
        target = store.find_target(reaction.target)
        if target is None:
            log.info("Reaction %s from %s has no target we still remember (%s)",
                     reaction.emoji, reaction.sender or "?", reaction.target)
            return True

        if store.already_applied(reaction.target, reaction.sender, reaction.emoji):
            log.debug("Already applied %s from %s", reaction.emoji, reaction.sender)
            return True
        store.mark_applied(reaction.target, reaction.sender, reaction.emoji)

        who = reaction.sender or "someone"
        telegram_emoji = reactions.to_telegram(reaction.emoji)
        if telegram_emoji is not None:
            log.info("mesh -> tg: %s reacted %s to message %s",
                     who, reaction.emoji, target.tg_message_id)
            if await self._tg.set_message_reaction(target.tg_message_id, telegram_emoji):
                return True

        # Telegram takes 73 emoji as reactions and the mesh list has 184, so
        # plenty of perfectly ordinary ones -- the laughing face included --
        # can only be said in words.
        quoted = target.body.strip()
        if len(quoted) > 40:
            quoted = quoted[:39].rstrip() + "\u2026"
        log.info("mesh -> tg: %s reacted %s (no Telegram equivalent)", who, reaction.emoji)
        await self._tg.send_message(f"{reaction.emoji} {who} \u2192 \u201c{quoted}\u201d")
        return True

    async def _send_reaction_to_mesh(self, update: dict) -> None:
        """Carry a Telegram reaction back to the mesh.

        Only reactions on messages that came *from* the mesh can go anywhere:
        those are the ones whose timestamp, author and text every node agrees
        on. A reaction on the relay's own output has nothing to hash.
        """
        if not self._cfg.reactions_to_mesh:
            return
        message_id = update.get("message_id")
        if not isinstance(message_id, int):
            return

        target = self._ensure_msglog().find_telegram(message_id)
        if target is None:
            log.debug("Reaction on Telegram message %s, which didn't come from the "
                      "mesh (or is older than the log)", message_id)
            return

        emoji = _first_emoji(update.get("new_reaction"))
        if emoji is None:
            # An empty new_reaction is someone taking theirs back. The mesh
            # formats have no way to say that, so it simply isn't carried.
            log.debug("Reaction cleared on %s; nothing to send", message_id)
            return

        mesh_emoji = reactions.from_telegram(emoji)
        if mesh_emoji is None:
            log.info("Telegram reaction %s has no place in the mesh emoji list", emoji)
            return

        body = reactions.encode(
            mesh_emoji,
            timestamp=target.timestamp,
            author=target.author,
            text=target.body,
            fmt=self._cfg.reaction_format,
        )
        if body is None:
            log.info("Cannot encode %s as a %s reaction", mesh_emoji, self._cfg.reaction_format)
            return

        mesh = self._mesh
        if mesh is None:
            log.warning("Dropping reaction %s; mesh node is offline", mesh_emoji)
            return

        who = (update.get("user") or {}).get("first_name") or "someone"
        # Back to the channel the message arrived on, not the main one: a
        # reaction to something said in a topic belongs on that topic's
        # channel, and the update itself carries no thread id to go by.
        channel_idx = (target.channel_idx if target.channel_idx is not None
                       else self._channel_idx)
        log.info("tg -> mesh: %s reacted %s to %r (channel %d)",
                 who, mesh_emoji, target.body[:30], channel_idx)

        # A reaction says who reacted by who *sent* it -- neither wire format
        # carries a reactor's name in its body. On the ordinary send path the
        # node stamps its own name, so every reaction in the chat would look
        # like it came from the radio. Build the packet instead, exactly as a
        # relayed message does, so the Telegram name is the one on the air.
        sender = self._reaction_sender(update)
        if sender:
            failed = await self._send_named(sender, body, channel_idx=channel_idx)
            if failed is None:
                return
            log.warning("Could not send the reaction under %r (%s); falling "
                        "back to the node's own name", sender, failed)

        try:
            async with self._send_lock:
                result = await mesh.commands.send_chan_msg(channel_idx, body)
            if getattr(result, "type", None) == EventType.ERROR:
                log.warning("Mesh send error on reaction: %s", result.payload)
        except Exception as exc:  # noqa: BLE001 - a lost reaction is cosmetic
            log.warning("Failed to send reaction to mesh: %s", exc)

    def _reaction_sender(self, update: dict) -> str:
        """The name to put on a reaction packet, or "" to let the node name it.

        Built the same way as a relayed message's, so a person's reactions and
        their messages arrive under one name rather than two.
        """
        if not self._raw_send:
            return ""
        who = (update.get("user") or {}).get("first_name") or ""
        bits = []
        if self._cfg.tg_to_mesh_prefix:
            bits.append(self._cfg.tg_to_mesh_prefix)
        if who.strip():
            bits.append(who.strip())
        name = " ".join(bits)
        # The firmware counts bytes, and a name with no room left for the
        # reaction body would fail to build at all.
        if not name or _utf8_len(name) + 2 >= grouptext.MAX_TEXT_LEN:
            return ""
        return name

    def _save_chat_id(self, chat_id: str) -> None:
        """Keep a migrated chat id across restarts.

        A group turns into a supergroup once and keeps the new id forever, so
        writing it down is the difference between one surprised restart and
        every restart after it failing the same way.

        The config object is deliberately left alone: it is frozen, and the
        client is the only thing that reads the id after startup anyway.
        """
        written = persist_setting("TELEGRAM_CHAT_ID", chat_id)
        if written is None:
            log.warning(
                "Using chat id %s for this run, but there was no .env to save "
                "it in -- set TELEGRAM_CHAT_ID=%s wherever this is configured",
                chat_id, chat_id,
            )
        else:
            log.info("Saved the new chat id to %s", written)

    async def _on_channel_data(self, event) -> None:
        """Binary channel app data: the route drawing apps actually use.

        Nothing here is text, so none of the message machinery applies -- no
        echo check (we never send app data), no commands, no wardriving.
        """
        payload = event.payload or {}
        idx = payload.get("channel_idx")
        # Same routing as text: a bridged channel's pictures belong in its
        # topic, and the configured channel's in General. Anything else is
        # not ours to post.
        bridged = self._topics.by_channel(idx)
        if bridged is None and idx != self._channel_idx:
            return
        thread_id = bridged.topic_id if bridged is not None else None
        if payload.get("data_type") != mcoimg.APP_DATA_TYPE:
            log.debug("Channel app data of type %r, which isn't pictures",
                      payload.get("data_type"))
            return

        raw = payload.get("payload") or ""
        try:
            data = bytes.fromhex(raw) if isinstance(raw, str) else bytes(raw)
        except ValueError:
            log.warning("Channel app data wasn't hex: %r", str(raw)[:40])
            return

        try:
            who, app_payload = mcoimg.split_channel_payload(data)
        except mcoimg.MCOImgError as exc:
            log.warning("Malformed picture envelope (%s), %d bytes", exc, len(data))
            return

        # 0x0120 is a namespace, not a format. Another app's data is not a
        # failure and must not be announced as one.
        if not mcoimg.is_mcoimg(app_payload):
            log.debug("Channel app data with subtype %s, not a picture",
                      f"0x{app_payload[0]:02x}" if app_payload else "empty")
            return

        assert self._tg is not None
        scale = self._cfg.pixel_art_scale or None
        png, description = mcoimg.render_app_payload(app_payload, scale=scale)
        caption = f"\U0001F3A8 {who}: {description}" if who else f"\U0001F3A8 {description}"

        if png is None:
            log.info("mesh -> tg%s: %s (binary)",
                     f" [{bridged.name}]" if bridged else "", description)
            await self._tg.send_message(caption, thread_id=thread_id)
            return

        log.info("mesh -> tg%s: %s from %s, %d byte png (binary)",
                 f" [{bridged.name}]" if bridged else "",
                 description, who or "?", len(png))
        if hasattr(self._tg, "send_photo"):
            await self._tg.send_photo(png, caption=caption,
                                      filename="pixelart.png", thread_id=thread_id)
        else:
            await self._tg.send_message(caption, thread_id=thread_id)

    async def _relay_pixel_art(self, text: str, sender: str,
                               *, thread_id: Optional[int] = None) -> bool:
        """Send an MCOimg message as a picture. True when it was handled.

        Handled covers the failures too. Once a message is known to be nothing
        but a payload there is no reading left in it for a person, so a drawing
        this build cannot render becomes a one-line note rather than several
        hundred characters of basE91 -- which is what used to reach the chat.
        """
        payload = mcoimg.classify(text, allow_sender_prefix=True)
        if payload is None:
            return False

        assert self._tg is not None
        # The name inside the message is what the sender's own client shows;
        # the path hash is what our radio can vouch for. Prefer the former and
        # keep the latter when it is all we have.
        who = payload.sender or sender
        scale = self._cfg.pixel_art_scale or None
        png, description = mcoimg.render(payload, scale=scale)
        caption = f"\U0001F3A8 {who}: {description}" if who else f"\U0001F3A8 {description}"

        if png is None:
            log.info("mesh -> tg: %s (%s)", description, payload.label)
            await self._tg.send_message(caption, thread_id=thread_id)
            return True

        log.info("mesh -> tg: %s from %s, %d byte png", description, who or "?", len(png))
        if hasattr(self._tg, "send_photo"):
            await self._tg.send_photo(png, caption=caption,
                                      filename="pixelart.png", thread_id=thread_id)
        else:
            await self._tg.send_message(caption, thread_id=thread_id)
        return True

    def _format_sender(self, payload: dict) -> str:
        """Sender prefix, at the configured path hash width."""
        prefix = payload.get("pubkey_prefix") or payload.get("sender") or ""
        if isinstance(prefix, (bytes, bytearray)):
            prefix = prefix.hex()
        prefix = str(prefix)
        return prefix[: self._cfg.key_hex_chars] if prefix else ""

    # --- new node announcements -------------------------------------------

    async def _prime_seen_nodes(self, announce_summary: bool = True) -> None:
        """Reconcile the node's contact list with the store.

        Silent seeding is only right once, on a genuinely empty store, where
        announcing every contact the radio already knows would be a burst of
        useless alerts. After that, a contact we have no record of really is
        news — it advertised while we were down, or between reconnects — so it
        gets announced like any other new node.
        """
        assert self._mesh is not None
        if not self._seeded:
            self._seen.load()
            # A reflashed node leaves a dead entry under the same name, which
            # would shadow the live one in name lookups.
            self._seen.dedupe_by_name()

        broken = getattr(self._seen, "unusable_reason", None)
        if broken and not self._warned_store:
            self._warned_store = True
            log.error("Node store unusable: %s", broken)
            if self._tg is not None:
                await self._tg.send_message(
                    f"\u26a0\ufe0f Node store problem — new-node alerts are "
                    f"unreliable until this is fixed:\n{broken}"
                )

        # An unreadable store is not an empty one. Calling it a first run would
        # silently absorb every contact, including any that appeared while we
        # were down, and would do so again on every restart.
        first_run = self._seen.is_empty and not broken
        contacts = await self._fetch_contacts()

        if broken:
            # Record in memory so this session still behaves, but don't pretend
            # the silence was a deliberate first-run seed.
            added = self._seen.seed(contacts)
            log.warning(
                "Recorded %d contact(s) in memory only; alerts this session "
                "will work, but the store cannot be persisted",
                added,
            )
            return

        if first_run:
            # Pass the full records so the store keeps names and types.
            added = self._seen.seed(contacts)
            if added:
                log.info(
                    "First run: recorded %d existing contact(s) without announcing",
                    added,
                )
                if announce_summary and self._cfg.announce_seed_summary and self._tg:
                    await self._tg.send_message(
                        f"\U0001F5C2 Tracking {added} known node(s); "
                        f"you'll get an alert when a new one appears."
                    )
            return

        # The node has forgotten some conflicting keys; the store should too,
        # or they linger in /nodes as permanent "(superseded)" entries.
        self._seen.drop_missing_superseded(contacts)

        for pubkey, contact in contacts.items():
            if pubkey in self._seen:
                await self._note_contact(pubkey, contact, heard=False)

        unknown = [(k, c) for k, c in contacts.items() if k not in self._seen]
        if unknown:
            log.info(
                "%d contact(s) new to the store since we last looked; announcing",
                len(unknown),
            )
        for pubkey, contact in unknown:
            # heard=False: it's in the contact list, but we didn't hear this
            # advert ourselves, so don't timestamp it as a fresh sighting.
            await self._consider_node(pubkey, contact, "contact list", heard=False)

    async def _fetch_contacts(self) -> dict:
        """Best-effort fetch of the node's contact list, keyed by public key."""
        assert self._mesh is not None
        try:
            result = await self._mesh.commands.get_contacts()
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not fetch contacts (%s); starting with none", exc)
            return {}

        if getattr(result, "type", None) == EventType.ERROR:
            log.warning("Node returned an error for get_contacts: %s", result.payload)
            return {}

        payload = result.payload
        return payload if isinstance(payload, dict) else {}

    # --- bridged channels -------------------------------------------------
    #
    # The operations behind /newchannel and /leavechat. They live here rather
    # than in the command router because they touch the node, the chat and
    # the topic map together, and half-finishing is the thing to avoid: a
    # channel on the radio with no topic is invisible, and a topic with no
    # channel is a dead room people will still type into.

    async def add_channel(self, raw_name: str) -> str:
        """Create or join a hashtag channel and give it a topic. Returns a reply."""
        try:
            name = canonical_name(raw_name)
        except ChannelNameError as exc:
            return f"\u26a0\ufe0f {exc}."

        existing = self._topics.by_name(name)
        if existing is not None:
            return (f"\u2139\ufe0f {name} is already bridged to its topic "
                    f"(slot {existing.channel_idx}).")

        if self._mesh is None:
            return "\u26a0\ufe0f The mesh node is offline right now."
        if self._tg is None:
            return "\u26a0\ufe0f No Telegram client."
        if not await self._ensure_forum():
            return ("\u26a0\ufe0f This chat has no topics. Turn on Topics in the "
                    "group settings and make me an admin with 'Manage topics', "
                    "then try again.")

        # The node first: a topic with no channel behind it is worse than no
        # topic, and this is the step most likely to fail.
        channel_idx = await self._ensure_channel(name, create=True)
        if channel_idx is None:
            return (f"\u26a0\ufe0f Couldn't add {name} to the node. Check the log "
                    f"\u2014 most often there is no free channel slot.")

        # The handler routes by slot number, and the machine channels are
        # checked first, so a collision would quietly send this channel's
        # traffic to the wardriving parser instead of to its topic.
        clash = self._topics.by_channel(channel_idx)
        if clash is not None and clash.name != name:
            return (f"\u26a0\ufe0f {name} landed in slot {channel_idx}, which "
                    f"{clash.name} is already bridged to. Not bridging it.")
        if clash is None and channel_idx in self._known_channel_idx():
            return (f"\u26a0\ufe0f {name} is slot {channel_idx}, which this relay "
                    f"already uses for something else. Not bridging it.")

        topic_id = await self._tg.create_forum_topic(name)
        if topic_id is None:
            return (f"\u26a0\ufe0f {name} is on the node (slot {channel_idx}) but I "
                    f"couldn't create its topic. Give me 'Manage topics' and "
                    f"run this again.")

        entry = self._topics.add(name, channel_idx, topic_id)
        log.info("Bridging %s (slot %d) to topic %d", name, channel_idx, topic_id)
        # Say it in the new topic too, so the room isn't empty and silent.
        await self._tg.send_message(
            f"\U0001F195 {name} is bridged here. Anything said in this topic "
            f"goes out on the mesh channel, and anything heard on it lands "
            f"here. /leavechat ends it.",
            thread_id=topic_id,
        )
        return (f"\u2705 {name} \u2192 its own topic (mesh slot {entry.channel_idx}). "
                f"Its key comes from the name, so other relays that add the "
                f"same name will match.")

    async def leave_channel(self, thread_id: Optional[int], *,
                            delete: bool = False) -> str:
        """Stop bridging the channel this topic belongs to. Returns a reply."""
        entry = self._topics.by_topic(thread_id)
        if entry is None:
            return ("\u26a0\ufe0f Run this inside the topic of the channel you want "
                    "to leave. /channels lists them.")

        # The map first. Whatever else fails after this, no more traffic
        # crosses in either direction, which is what was actually asked for.
        self._topics.remove(entry.name)
        removed = await self._forget_channel(entry.channel_idx, entry.name)
        log.info("Left %s (slot %d, topic %d)",
                 entry.name, entry.channel_idx, entry.topic_id)

        node_note = ("removed from the node"
                     if removed else "left on the node \u2014 see the log")
        if self._tg is None:
            return f"\u2705 Stopped bridging {entry.name} ({node_note})."

        if delete:
            if await self._tg.delete_forum_topic(entry.topic_id):
                # The topic is gone, so this has to be said in the main chat.
                return (f"\u2705 Left {entry.name} ({node_note}) and deleted the "
                        f"topic with everything in it.")
            return (f"\u26a0\ufe0f Left {entry.name} ({node_note}) but couldn't "
                    f"delete the topic. It is no longer bridged either way.")

        await self._tg.send_message(
            f"\U0001F44B No longer bridged. {entry.name} is {node_note}; nothing "
            f"more will cross in either direction. This topic stays here, with "
            f"its history, and is about to be closed.",
            thread_id=entry.topic_id,
        )
        await self._tg.edit_forum_topic(entry.topic_id, f"{entry.name} (left)")
        await self._tg.close_forum_topic(entry.topic_id)
        return (f"\u2705 Left {entry.name} ({node_note}). Its topic is closed "
                f"but still readable; delete it yourself, or use "
                f"/leavechat delete next time.")

    def bridged_channels(self) -> list:
        """Every bridged channel, for /channels."""
        return list(self._topics)

    async def _ensure_forum(self) -> bool:
        """Can this chat hold topics? Asked once a session, then remembered."""
        if self._forum is None and self._tg is not None:
            self._forum = await self._tg.is_forum()
        return bool(self._forum)

    async def _forget_channel(self, channel_idx: int, name: str) -> bool:
        """Clear a channel slot on the node, so the radio stops hearing it."""
        self._secrets.pop(channel_idx, None)
        setter = getattr(self._mesh.commands, "set_channel", None) if self._mesh else None
        if setter is None:
            log.warning("Can't clear channel slot %d: no node, or no set_channel",
                        channel_idx)
            return False
        try:
            # An empty name is how a slot is freed; the node drops the key too.
            result = await setter(channel_idx, "")
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not clear channel slot %d (%s): %s", channel_idx, name, exc)
            return False
        if getattr(result, "type", None) == EventType.ERROR:
            log.warning("Node refused to clear slot %d (%s): %s",
                        channel_idx, name, result.payload)
            return False
        return True

    async def _restore_bridged_channels(self) -> None:
        """Re-find each bridged channel by name, in case its slot has moved.

        The name and topic are stable; the slot is not. A node reflashed, or
        a channel added by hand, can shuffle everything underneath us, and a
        stale index means relaying somebody else's channel into the topic.
        """
        if not len(self._topics) or self._mesh is None:
            return
        for entry in list(self._topics):
            found = await self._find_channel(entry.name)
            if found is None:
                log.warning(
                    "%s is bridged to topic %d but the node has no such "
                    "channel; its topic will stay quiet until it is re-added",
                    entry.name, entry.topic_id)
                continue
            self._topics.rebind(entry.name, found)
        log.info("Bridged channels: %s",
                 ", ".join(f"{e.name}\u2192{e.channel_idx}" for e in self._topics)
                 or "none")

    def _known_channel_idx(self) -> set:
        """Channel indices this relay is actively handling."""
        return {
            i
            for i in (self._channel_idx, self._wardriving_idx, self._proptest_idx)
            if i is not None
        } | self._topics.channel_indices()

    @property
    def _filtering_by_type(self) -> bool:
        return len(self._cfg.notify_node_types) < len(NODE_TYPES)

    async def _on_new_contact(self, event) -> None:
        """PUSH_CODE_NEW_ADVERT: a full contact record for an unknown node."""
        contact = event.payload or {}
        await self._consider_node(
            contact.get("public_key") or "", contact, "new-contact push"
        )

    async def _on_advertisement(self, event) -> None:
        """ADVERTISEMENT: any advert heard. Carries only a public key.

        Needed because a node that auto-adds contacts announces adverts this way
        and may never emit the new-contact push, which would leave new nodes
        undetected.
        """
        pubkey = (event.payload or {}).get("public_key") or ""
        if not pubkey:
            return

        if pubkey in self._seen:
            # Known node: not news, but it is evidence it's alive and its
            # details may have changed, so refresh rather than drop it.
            contacts = getattr(self._mesh, "contacts", None)
            cached = contacts.get(pubkey) if isinstance(contacts, dict) else None
            await self._note_contact(pubkey, cached, heard=True)
            return

        contact = await self._lookup_contact(pubkey)
        if contact is None and self._filtering_by_type:
            # An advert alone doesn't say what kind of node this is. With a type
            # filter active, wait for the contact list to catch up rather than
            # recording it as seen and losing the alert for good.
            log.debug("Advert from unknown %s; awaiting contact details", pubkey[:6])
            return

        await self._consider_node(pubkey, contact or {}, "advert")

    async def _poll_new_nodes(self) -> None:
        """Backstop: diff the contact list against the store periodically.

        Push notifications differ between firmware and auto-add settings, so
        polling is what guarantees a new node is noticed at all.
        """
        interval = self._cfg.node_poll_interval
        while True:
            try:
                await asyncio.sleep(interval)
                contacts = await self._fetch_contacts()
                if not contacts:
                    # An empty result means the request failed, not that the
                    # node forgot everyone; reconciling against it would be
                    # destructive.
                    continue

                # Reconcile both ways, not just additions. Doing this on the
                # poll rather than only at startup means a stale superseded
                # record clears itself within one interval instead of waiting
                # for the next restart.
                self._seen.drop_missing_superseded(contacts)

                for pubkey, contact in contacts.items():
                    if pubkey not in self._seen:
                        # Found in the contact list, not heard directly — the
                        # node may have stopped transmitting long ago.
                        await self._consider_node(
                            pubkey, contact, "contact poll", heard=False
                        )
                    else:
                        # This is the fresh copy from the node, so it is where
                        # a rename is actually noticed.
                        await self._note_contact(pubkey, contact, heard=False)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - keep polling regardless
                log.exception("Node poll failed; will retry")

    async def _lookup_contact(self, pubkey: str) -> Optional[dict]:
        """Find a contact record for a key, refreshing the list if needed."""
        if self._mesh is None:
            return None
        contacts = getattr(self._mesh, "contacts", None)
        if isinstance(contacts, dict) and pubkey in contacts:
            return contacts[pubkey]
        try:
            await self._mesh.ensure_contacts(follow=True)
        except Exception as exc:  # noqa: BLE001
            log.debug("Could not refresh contacts: %s", exc)
        contacts = getattr(self._mesh, "contacts", None)
        if isinstance(contacts, dict):
            return contacts.get(pubkey)
        return None

    async def _note_contact(self, pubkey: str, contact, *, heard: bool):
        """Refresh what we know about a node we've already announced.

        Records were previously written once and never touched again, so a
        node that was renamed kept its old name indefinitely and its "last
        heard" never moved. A rename is worth saying out loud, since the new
        name is what every other command will want.
        """
        if not pubkey:
            return
        before = (self._seen.get(pubkey) or {}).get("name") or ""
        self._seen.add(pubkey, contact or {}, heard=heard)
        after = (self._seen.get(pubkey) or {}).get("name") or ""

        if before and after and before != after:
            log.info("Node %s renamed: %r -> %r", pubkey[:12], before, after)
            if self._cfg.notify_new_nodes and self._tg is not None:
                await self._tg.send_message(
                    f"\u270F\uFE0F Node renamed: {before} → {after} "
                    f"({pubkey[: self._cfg.key_hex_chars]})"
                )

    async def _consider_node(
        self, pubkey: str, contact: dict, source: str, *, heard: bool = True
    ) -> None:
        """Announce a node the first time we're sure about it.

        `heard` distinguishes observing an advert from merely finding the node in
        the contact list. Only the former is evidence the node is still alive, so
        only the former timestamps it — otherwise a long-dead node found in the
        contact list looks freshly active and can never be pruned.
        """
        if not pubkey:
            return

        # describe() reads the key off the record, so make sure it's there even
        # when all we had was an advert.
        contact = dict(contact or {})
        contact.setdefault("public_key", pubkey)

        code = type_code(contact)
        if code not in self._cfg.notify_node_types:
            log.debug("Ignoring new %s node (filtered out): %s", code, pubkey[:6])
            # Still record it, so enabling the type later doesn't backfill alerts.
            self._seen.add(pubkey, contact, heard=heard)
            return

        if not self._seen.add(pubkey, contact, heard=heard):
            return  # already announced

        text = describe(contact, self._cfg.key_hex_chars)
        log.info("new node via %s -> tg: %s", source, text.replace("\n", " | "))
        if self._tg is not None:
            await self._tg.send_message(text)
            lat = contact.get("adv_lat") or 0
            lon = contact.get("adv_lon") or 0
            # 0,0 is what a node with location sharing off advertises.
            if (lat or lon) and self._cfg.send_location_pins:
                await self._tg.send_location(lat, lon)

    # --- telegram -> mesh -------------------------------------------------

    async def _telegram_loop(self) -> None:
        assert self._tg is not None
        want_reactions = self._cfg.reactions_enabled and self._cfg.reactions_to_mesh
        async for kind, update in self._tg.poll_updates(reactions=want_reactions):
            if kind == "reaction":
                await self._send_reaction_to_mesh(update)
                continue

            message = update
            text = (message.get("text") or "").strip()
            if not text:
                continue

            # Which conversation this came from. A message in General has no
            # thread id, and goes to the configured channel as it always has.
            thread_id = message.get("message_thread_id")
            bridged = self._topics.by_topic(thread_id)
            target_idx = bridged.channel_idx if bridged else self._channel_idx

            # Commands are handled here rather than relayed. An unrecognised
            # one is left alone in case another bot in the group owns it, and
            # is not put on the mesh either.
            if text.startswith("/"):
                if self._commands is not None:
                    await self._commands.handle(text, thread_id=thread_id)
                continue

            # A topic with no channel behind it is somebody else's thread --
            # a General-topic sibling, or one left after /leavechat. Putting
            # its traffic on the mesh would be a surprise.
            if thread_id is not None and bridged is None:
                log.debug("Ignoring a message in topic %s, which is not bridged",
                          thread_id)
                continue

            # This task outlives any single mesh session, so the node may be
            # down right now. Say so rather than dropping the message silently.
            mesh = self._mesh
            if mesh is None:
                log.warning("Dropping Telegram message; mesh node is offline")
                await self._tg.send_message(
                    "⚠️ Not sent — the mesh node is offline right now.",
                    thread_id=thread_id,
                )
                continue

            parts = self._format_outgoing(message, text)

            # Splitting is better than truncating, but a very long message
            # would still monopolise a shared channel, so there's a ceiling.
            limit = self._cfg.mesh_max_parts
            dropped = 0
            if limit > 0 and len(parts) > limit:
                dropped = len(parts) - limit
                parts = parts[:limit]

            failed = None
            for index, (sender, body) in enumerate(parts):
                if index:
                    # Space the transmissions out; back to back they hog the
                    # channel and are more likely to collide.
                    await asyncio.sleep(self._cfg.mesh_part_delay)
                log.info("tg -> mesh%s: %s",
                         f" [{bridged.name}]" if bridged else "",
                         f"{sender}: {body}" if sender else body)

                if sender:
                    # A packet we built, so the name on the wire is the
                    # Telegram sender's rather than the radio's.
                    failed = await self._send_named(sender, body,
                                                    channel_idx=target_idx)
                    if failed:
                        log.warning("Mesh send error: %s", failed)
                        break
                    continue

                try:
                    async with self._send_lock:
                        result = await mesh.commands.send_chan_msg(
                            target_idx, body
                        )
                    if getattr(result, "type", None) == EventType.ERROR:
                        failed = str(result.payload)
                        log.warning("Mesh send error: %s", result.payload)
                        break
                except Exception as exc:  # noqa: BLE001
                    failed = str(exc)
                    log.warning("Failed to send to mesh: %s", exc)
                    break

            if failed is not None:
                await self._tg.send_message(
                    f"⚠️ Only {index} of {len(parts)} part(s) went out — {failed}",
                    thread_id=thread_id,
                )
            elif dropped:
                # Say so rather than let the tail vanish silently.
                await self._tg.send_message(
                    f"⚠️ That was too long for the mesh: sent {len(parts)} part(s), "
                    f"dropped {dropped} more. Raise MESH_MAX_PARTS or send less.",
                    thread_id=thread_id,
                )
            elif len(parts) > 1:
                log.info("Sent as %d parts", len(parts))

    def _format_outgoing(self, message: dict, text: str) -> list[tuple[str, str]]:
        """Build the mesh transmission(s) for one Telegram message.

        Returns (sender, body) per transmission. A sender means this part is
        going out as a packet we build, with that name on the wire; an empty
        one means the node is naming the message and the sender has to ride
        along inside the text instead.

        A message too long for a single LoRa payload is split across several
        rather than cut off: half a sentence arriving on the mesh leaves people
        guessing at the rest. Each part carries the sender and an (n/m) marker
        so it stands on its own and the order is obvious.
        """
        who = (message.get("from", {}) or {}).get("first_name", "").strip()
        prefix_bits = []
        if self._cfg.tg_to_mesh_prefix:
            prefix_bits.append(self._cfg.tg_to_mesh_prefix)
        if who:
            prefix_bits.append(who)
        prefix = " ".join(prefix_bits)

        # With nothing to call the sender there is no name to put on a packet,
        # and a bare ": text" would be worse than the radio's own name.
        named = self._raw_send and bool(prefix)

        limit = self._cfg.mesh_max_chars
        measure = len
        if named:
            # The whole on-air line is ours now, so the firmware's own cap
            # applies directly to it -- and that cap counts bytes.
            limit = min(limit, grouptext.MAX_TEXT_LEN)
            measure = _utf8_len
            if measure(prefix) + 2 >= limit:
                # A name that leaves no room for words would make every part
                # fail to build; let the radio handle this one instead.
                named = False
                limit = self._cfg.mesh_max_chars
                measure = len

        def part(head: str, body: str) -> tuple[str, str]:
            """One transmission, as the chosen sending path wants it."""
            if named:
                return (head, body)
            return ("", f"{head}: {body}" if head else body)

        if measure(text) + (measure(prefix) + 2 if prefix else 0) <= limit:
            return [part(prefix, text)]

        # Every part of a split carries a head, so the ": " is always paid for
        # here even when there is no sender to put in front of it.
        overhead = measure(prefix) + 2

        # Reserve room for the widest marker the split could need. Estimated
        # from an initial split, then re-split once the real cost is known.
        chunks = _split_words(text, max(1, limit - overhead - 8), measure)
        marker = measure(f" ({len(chunks)}/{len(chunks)})")
        chunks = _split_words(text, max(1, limit - overhead - marker), measure)

        total = len(chunks)
        return [
            part(
                f"{prefix} ({index}/{total})" if prefix else f"({index}/{total})",
                chunk,
            )
            for index, chunk in enumerate(chunks, start=1)
        ]

    # --- propagation testing ----------------------------------------------

    async def _setup_proptest(self) -> None:
        """Find the probe channel and start beaconing on it."""
        cfg = self._cfg
        self._proptest_idx = await self._ensure_channel(
            cfg.proptest_channel, create=cfg.proptest_create_channel
        )
        if self._proptest_idx is None:
            log.info(
                "No %r channel on this node and it couldn't be created; "
                "propagation testing is off.",
                cfg.proptest_channel,
            )
            return

        log.info(
            "Propagation testing on %r (index %d) as %r every %.0fs",
            cfg.proptest_channel,
            self._proptest_idx,
            cfg.proptest_id,
            cfg.proptest_interval,
        )
        # Write the header now, so the file existing is evidence the feature
        # is running rather than something you only learn once a probe lands.
        self._probes.ensure_file()

        if cfg.proptest_interval > 0:
            self._probe_task = asyncio.create_task(
                self._beacon_loop(), name="proptest-beacon"
            )

    def proptest_status(self) -> dict:
        """Live state, so /proptest can say why it has nothing to show."""
        return {
            "enabled": self._cfg.proptest_enabled,
            "channel": self._cfg.proptest_channel,
            "channel_idx": self._proptest_idx,
            "id": self._cfg.proptest_id,
            "interval": self._cfg.proptest_interval,
            "scope": self._cfg.proptest_scope or "(node default)",
            "sent": self._probes_sent,
            "heard": self._probes_heard,
            "heard_other": self._probes_heard_other,
            "own_echo": self._own_probes_seen,
            "beaconing": self._probe_task is not None
            and not self._probe_task.done(),
        }

    async def _beacon_loop(self) -> None:
        """Beacon on the probe channel, on a schedule that survives reconnects.

        This task is rebuilt with every mesh session, so it must not wait a
        full interval before its first send: a link that drops more often than
        the interval would then never transmit at all. Instead it waits only
        the remainder of the schedule, tracked across sessions, plus a little
        jitter so relays coming back from a shared outage don't all transmit
        at once.
        """
        cfg = self._cfg
        while True:
            try:
                due_in = self._next_beacon_delay()
                if due_in > 0:
                    await asyncio.sleep(due_in)

                if self._mesh is None or self._proptest_idx is None:
                    await asyncio.sleep(1)
                    continue

                self._probe_seq += 1
                body = format_probe(
                    cfg.proptest_id, self._probe_seq, cfg.proptest_interval
                )
                async with self._send_lock:
                    scoped = await self._apply_probe_scope()
                    try:
                        result = await self._mesh.commands.send_chan_msg(
                            self._proptest_idx, body
                        )
                    finally:
                        if scoped:
                            await self._restore_scope()
                # Record the attempt either way: a failed send shouldn't make
                # the next one fire immediately and hammer the channel.
                self._last_beacon = time.time()
                if getattr(result, "type", None) == EventType.ERROR:
                    log.warning("Probe send failed: %s", result.payload)
                else:
                    self._probes_sent += 1
                    log.info("Sent probe %s", body)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - keep beaconing regardless
                log.exception("Probe beacon failed; will retry")
                await asyncio.sleep(min(30.0, cfg.proptest_interval or 30.0))

    async def _apply_probe_scope(self) -> bool:
        """Put the node into the configured scope for one probe.

        Returns True when the scope was changed and must be restored. An
        unset PROPTEST_SCOPE leaves the node alone entirely, so a mesh that
        manages scope elsewhere isn't second-guessed.
        """
        wanted = (self._cfg.proptest_scope or "").strip()
        if not wanted:
            return False

        commands = self._mesh.commands if self._mesh else None
        setter = getattr(commands, "set_flood_scope", None)
        if setter is None:
            log.warning("This meshcore version can't set a flood scope")
            return False

        try:
            if wanted.lower() in ("*", "unscoped", "none", "off"):
                forcer = getattr(commands, "force_unscoped", None)
                result = await (forcer() if forcer else setter("*"))
            else:
                result = await setter(wanted)
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not set the probe scope: %s", exc)
            return False

        if getattr(result, "type", None) == EventType.ERROR:
            log.warning("Node refused the probe scope: %s", result.payload)
            return False
        return True

    async def _restore_scope(self) -> None:
        """Put the node back on its own default scope."""
        commands = self._mesh.commands if self._mesh else None
        reset = getattr(commands, "reset_flood_scope", None)
        if reset is None:
            return
        try:
            await reset()
        except Exception as exc:  # noqa: BLE001
            # Worth shouting about: the node would otherwise stay scoped and
            # quietly change how everything else propagates.
            log.error("Could not restore the flood scope: %s", exc)

    def _next_beacon_delay(self) -> float:
        """Seconds until the next probe is due."""
        import random

        interval = self._cfg.proptest_interval
        if self._last_beacon is None:
            # First beacon of the process: go soon, but not the instant every
            # relay's link comes up.
            return random.uniform(5.0, min(30.0, max(5.0, interval / 4)))
        elapsed = time.time() - self._last_beacon
        return max(0.0, interval - elapsed)

    def _on_probe(self, payload: dict, text: str) -> None:
        probe = parse_probe(text)
        if probe is None:
            # Logged at INFO deliberately: this channel normally carries only
            # machine-generated probes, so anything else on it is both rare and
            # the obvious thing to send when checking whether reception works.
            log.info(
                "Non-probe message on %r (index %s), ignoring: %r",
                self._cfg.proptest_channel,
                self._proptest_idx,
                text[:80],
            )
            self._probes_heard_other += 1
            return
        if probe.origin.strip().lower() == self._cfg.proptest_id.strip().lower():
            log.debug("Skipping our own beacon (seq %s)", probe.seq)
            self._own_probes_seen += 1
            return

        self._probes.record(
            probe,
            snr=payload.get("SNR"),
            path_len=payload.get("path_len"),
        )
        self._probes_heard += 1
        log.info(
            "Heard probe from %s%s (seq %s, SNR %s, %s hop(s))",
            probe.origin,
            f" via {probe.node}" if probe.node else "",
            probe.seq,
            payload.get("SNR"),
            payload.get("path_len"),
        )

    # --- wardriving -------------------------------------------------------

    async def _setup_wardriving(self) -> None:
        """Locate the wardriving channel, if this node carries one."""
        cfg = self._cfg
        if not self._wardrivers_loaded:
            self._wardrivers.load()
            # Entries far older than the quiet period can never suppress an
            # alert again, so don't let the file grow without bound.
            self._wardrivers.prune(max(cfg.wardriving_quiet_seconds * 24, 86400))
            self._wardrivers_loaded = True

        self._wardriving_idx = await self._ensure_channel(
            cfg.wardriving_channel, create=cfg.wardriving_create_channel
        )
        if self._wardriving_idx is None:
            log.info(
                "No %r channel on this node; wardriver alerts are off. Add the "
                "channel to the node to enable them.",
                cfg.wardriving_channel,
            )
            return

        log.info(
            "Watching channel %r (index %d) for wardrivers; alerting when one "
            "hasn't been heard for %.0fs",
            cfg.wardriving_channel,
            self._wardriving_idx,
            cfg.wardriving_quiet_seconds,
        )


    async def _on_wardriving_message(self, text: str) -> None:
        """Announce a wardriver we haven't heard from for the quiet period."""
        # The on-air format isn't specified anywhere, so keep the raw text
        # available for tuning WARDRIVING_PATTERN against real traffic.
        log.debug("wardriving raw: %r", text)

        sighting = parse_sighting(text, self._wardriving_re)
        if sighting is None:
            log.debug("wardriving: could not read a sender from %r", text)
            return

        quiet = self._cfg.wardriving_quiet_seconds
        if not self._wardrivers.is_new_activity(sighting.key, quiet):
            # Mid-conversation: refresh the timestamp so the quiet period is
            # measured from their last transmission, not their first.
            log.debug("wardriving: %r still within the quiet period", sighting.key)
            self._wardrivers.record(sighting.key)
            return

        previous = self._wardrivers.last_seen(sighting.key)
        self._wardrivers.record(sighting.key)

        # Blunt channel-wide floor. Per-wardriver tracking depends on the sender
        # being identifiable from the text; if the token varies per transmission
        # every ping looks like a new wardriver, and this caps the noise until a
        # WARDRIVING_PATTERN pins down the stable part.
        gap = self._cfg.wardriving_min_alert_gap
        if gap > 0:
            since = time.time() - self._last_wardriver_alert
            if since < gap:
                log.info(
                    "wardriver alert suppressed by WARDRIVING_MIN_ALERT_GAP "
                    "(%.0fs of %.0fs): key=%r raw=%r",
                    since,
                    gap,
                    sighting.key,
                    sighting.raw,
                )
                return
        self._last_wardriver_alert = time.time()

        alert = format_alert(sighting)
        # Log the identity we derived next to the raw text. If alerts repeat far
        # sooner than the quiet period, it is almost always because the sender's
        # token varies per transmission, and that shows up here as a different
        # key for the same wardriver.
        log.info(
            "wardriver alert: key=%r last_heard=%s raw=%r",
            sighting.key,
            "never" if previous is None else f"{int(time.time() - previous)}s ago",
            sighting.raw,
        )
        if self._tg is not None:
            await self._tg.send_message(alert)
            # A pin is far more use than two decimal numbers when the point is
            # where somebody was.
            if sighting.has_position and self._cfg.send_location_pins:
                await self._tg.send_location(sighting.lat, sighting.lon)

    # --- channel resolution ----------------------------------------------

    async def _ensure_channel(self, name: str, *, create: bool) -> Optional[int]:
        """Find a channel by name, creating it in a free slot if allowed.

        Hashtag channels have a key derived from their name -- SHA256 of the
        name including the '#', first 16 bytes -- so every relay that creates
        '#tgmeshtest' independently arrives at the same key and they can hear
        each other without anyone exchanging secrets. That only holds for the
        '#'-prefixed spelling, so that is what gets written even when the
        config omits it.
        """
        assert self._mesh is not None
        found = await self._find_channel(name)
        if found is not None or not create:
            return found

        canonical = name.strip()
        if not canonical:
            return None
        if not canonical.startswith("#"):
            canonical = f"#{canonical}"
        if len(canonical.encode("utf-8")) > 32:
            log.warning("Channel name %r is too long to create", canonical)
            return None

        slot = await self._free_channel_slot()
        if slot is None:
            log.warning(
                "No free channel slot to create %r; free one on the node or "
                "add the channel by hand",
                canonical,
            )
            return None

        setter = getattr(self._mesh.commands, "set_channel", None)
        if setter is None:
            log.warning("This meshcore version can't create channels")
            return None

        try:
            # No secret passed: the library derives the hashtag key from the
            # name, which is the whole point of using one.
            result = await setter(slot, canonical)
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not create %r: %s", canonical, exc)
            return None
        if getattr(result, "type", None) == EventType.ERROR:
            log.warning("Node refused to create %r: %s", canonical, result.payload)
            return None

        # Confirm it actually took rather than trusting the OK.
        confirmed = await self._find_channel(canonical)
        if confirmed is None:
            log.warning("Created %r but the node doesn't report it", canonical)
            return None

        log.info("Created channel %r in slot %d", canonical, confirmed)
        if self._tg is not None:
            await self._tg.send_message(
                f"\U0001F195 Created channel “{canonical}” on "
                f"{self._cfg.relay_name} (slot {confirmed}). Its key comes from "
                f"the name, so other relays doing the same will match."
            )
        return confirmed

    async def _free_channel_slot(self) -> Optional[int]:
        """The first channel slot with no name, so nothing is overwritten."""
        assert self._mesh is not None
        for idx in range(_MAX_CHANNEL_SCAN):
            try:
                result = await self._mesh.commands.get_channel(idx)
            except Exception:  # noqa: BLE001
                break
            if getattr(result, "type", None) == EventType.ERROR:
                # The node doesn't have this slot at all; stop probing.
                break
            payload = result.payload or {}
            if not (payload.get("channel_name") or payload.get("name") or "").strip():
                return idx
        return None

    async def _find_channel(self, name: str) -> Optional[int]:
        """Index of the channel with this name, or None if the node has no such channel."""
        assert self._mesh is not None
        wanted = (name or "").strip().lstrip("#").lower()
        if not wanted:
            return None

        for idx in range(_MAX_CHANNEL_SCAN):
            try:
                result = await self._mesh.commands.get_channel(idx)
            except Exception:  # noqa: BLE001
                break
            if getattr(result, "type", None) == EventType.ERROR:
                continue
            payload = result.payload or {}
            found = (payload.get("channel_name") or payload.get("name") or "").strip()
            if found.lstrip("#").lower() == wanted:
                return idx
        return None

    async def _resolve_channel_index(self) -> int:
        """Find the index of the channel whose name matches config, case-insensitively.

        Falls back to the configured index if the name can't be resolved.
        """
        assert self._mesh is not None
        wanted = self._cfg.channel_name.strip().lower()
        if not wanted:
            return self._cfg.channel_index

        for idx in range(_MAX_CHANNEL_SCAN):
            try:
                result = await self._mesh.commands.get_channel(idx)
            except Exception:  # noqa: BLE001
                break
            if getattr(result, "type", None) == EventType.ERROR:
                continue
            payload = result.payload or {}
            name = (
                payload.get("channel_name")
                or payload.get("name")
                or ""
            ).strip()
            if name.lower() == wanted:
                return idx

        log.warning(
            "Could not resolve channel %r by name; using index %d. "
            "This node's channels are: %s",
            self._cfg.channel_name,
            self._cfg.channel_index,
            await self._channel_names() or "(none found)",
        )
        return self._cfg.channel_index

    async def _channel_names(self) -> str:
        """Names of the channels this node carries, for diagnostics."""
        if self._mesh is None:
            return ""
        found = []
        for idx in range(_MAX_CHANNEL_SCAN):
            try:
                result = await self._mesh.commands.get_channel(idx)
            except Exception:  # noqa: BLE001
                break
            if getattr(result, "type", None) == EventType.ERROR:
                continue
            payload = result.payload or {}
            name = (payload.get("channel_name") or payload.get("name") or "").strip()
            if name:
                found.append(f"{idx}={name!r}")
        return ", ".join(found)

    # --- teardown ---------------------------------------------------------

    async def aclose(self) -> None:
        self._coord.clear_pid()
        self._coord.clear_released()
        await self._teardown_session()
        if self._tg is not None:
            await self._tg.close()
            self._tg = None
