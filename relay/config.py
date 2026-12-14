"""Configuration loaded from environment variables (optionally a .env file)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional

try:
    from dotenv import load_dotenv
except ImportError:  # python-dotenv is optional at runtime
    def load_dotenv(*_args, **_kwargs):  # type: ignore
        return False


DIRECTIONS = {"both", "mesh_to_tg", "tg_to_mesh"}

# Whose name appears in front of a message relayed Telegram -> mesh.
# "node" is what the companion protocol gives you: the channel-send command
# has no sender field, so the radio fills one in from its own advert name.
# "telegram" builds the packet here instead and sends it with the node's raw
# packet command, which carries the name we put in it -- falling back to
# "node" on a radio that doesn't implement that command.
SENDER_MODES = {"telegram", "node"}

# MeshCore carries the path hash width as the top two bits of the path-length
# byte, so the node's mode is 0-3 and the width is mode + 1 bytes: 1, 2, 3 or 4.
# (Trace flags encode the same idea differently, as 1 << s, which is why the
# two are converted separately below rather than shared.)
PATH_HASH_BYTES_ALLOWED = (1, 2, 3, 4)

# bytes -> send_trace flags. 3 bytes has no flag encoding, so a trace there
# lets the library infer the width from the path instead.
_TRACE_FLAG_FOR_BYTES = {1: 0, 2: 1, 4: 2}


def _parse_path_hash_bytes(raw: str) -> int:
    raw = (raw or "").strip()
    if not raw:
        return 2
    try:
        value = int(raw)
    except ValueError:
        raise SystemExit(
            f"PATH_HASH_BYTES must be an integer, got {raw!r} "
            f"(allowed: {PATH_HASH_BYTES_ALLOWED})"
        )
    if value not in PATH_HASH_BYTES_ALLOWED:
        raise SystemExit(
            f"PATH_HASH_BYTES must be one of {PATH_HASH_BYTES_ALLOWED}, got {value}. "
            f"The node encodes this in two bits, so the width is mode + 1 bytes."
        )
    return value


def _default_probe_id() -> str:
    """Identify this relay in probes. The hostname is unique enough locally."""
    import socket

    return socket.gethostname().split(".")[0][:24] or "relay"


# Contact type codes used by MeshCore, plus friendly aliases accepted in config.
NODE_TYPES = {"NONE", "CLI", "REP", "ROOM", "SENS"}
NODE_TYPE_ALIASES = {
    "node": "NONE",
    "unknown": "NONE",
    "companion": "CLI",
    "client": "CLI",
    "repeater": "REP",
    "room": "ROOM",
    "roomserver": "ROOM",
    "sensor": "SENS",
}


def _parse_bool(value: str, default: bool) -> bool:
    value = value.strip().lower()
    if not value:
        return default
    return value in ("1", "true", "yes", "on")


def _parse_reaction_format(raw: str) -> str:
    """Which reaction wire format to transmit.

    There is no single one: "ours" is what MCO Advanced sends, "mc1" what
    MeshCore One sends, and both are read whichever is chosen. Reading is free;
    only the choice of what to put on the air has to be made.
    """
    choice = raw.strip().lower() or "ours"
    if choice not in ("ours", "mc1"):
        raise ValueError(
            f"REACTION_FORMAT must be 'ours' or 'mc1', not {raw!r}"
        )
    return choice


def _parse_node_types(raw: str) -> frozenset[str]:
    """Parse NOTIFY_NODE_TYPES into a set of contact type codes."""
    raw = raw.strip()
    if not raw or raw.lower() == "all":
        return frozenset(NODE_TYPES)

    result: set[str] = set()
    for part in raw.split(","):
        token = part.strip()
        if not token:
            continue
        code = token.upper()
        if code in NODE_TYPES:
            result.add(code)
            continue
        alias = NODE_TYPE_ALIASES.get(token.lower().replace(" ", "").replace("_", ""))
        if alias:
            result.add(alias)
        else:
            raise SystemExit(
                f"Unknown value {token!r} in NOTIFY_NODE_TYPES. Use 'all' or a "
                f"comma-separated list of {sorted(NODE_TYPES)} "
                f"(aliases: {sorted(NODE_TYPE_ALIASES)})."
            )
    if not result:
        raise SystemExit("NOTIFY_NODE_TYPES was set but parsed to nothing.")
    return frozenset(result)


@dataclass(frozen=True)
class Config:
    openhop_host: str
    openhop_port: int
    channel_name: str
    channel_index: int
    telegram_bot_token: str
    telegram_chat_id: str
    direction: str
    mesh_sender_mode: str
    tg_to_mesh_prefix: str
    mesh_max_chars: int
    mesh_max_parts: int
    mesh_part_delay: float
    log_level: str
    notify_new_nodes: bool
    notify_node_types: frozenset[str]
    seen_nodes_file: str
    announce_seed_summary: bool
    node_poll_interval: float
    wardriving_enabled: bool
    wardriving_channel: str
    wardriving_quiet_seconds: float
    wardriving_log_file: str
    wardriving_pattern: str
    wardriving_min_alert_gap: float
    wardriving_create_channel: bool
    render_pixel_art: bool
    pixel_art_scale: int
    reactions_enabled: bool
    reactions_to_mesh: bool
    reaction_format: str
    message_log_file: str
    message_log_limit: int
    reconnect_min_delay: float
    reconnect_max_delay: float
    healthcheck_interval: float
    notify_connection_events: bool
    lock_dir: str
    commands_enabled: bool
    metrics_csv: str
    publish_commands: bool
    set_path_hash_mode: bool
    # Provisioning: settings this project writes to the companion node
    # itself, rather than reads from it. See relay/provisioning.py.
    set_device_clock: bool
    device_clock_tolerance: float
    advert_cooldown: float
    sync_config_path: str
    sync_status_path: str
    proptest_enabled: bool
    proptest_channel: str
    proptest_interval: float
    proptest_id: str
    proptest_log: str
    proptest_create_channel: bool
    proptest_scope: str
    relay_name: str
    send_location_pins: bool
    path_hash_bytes: int
    # Endpoint the maintenance scripts use. Defaults to the relay's, but can
    # point somewhere else (a second companion port, a proxy, another node) so
    # the scripts don't share the relay's message queue.
    timesync_host: str
    timesync_port: int

    @property
    def key_hex_chars(self) -> int:
        """Hex characters to show for a key prefix, matching the path width."""
        return self.path_hash_bytes * 2

    @property
    def path_hash_mode(self) -> int:
        """The node's own setting: width is mode + 1 bytes."""
        return self.path_hash_bytes - 1

    @property
    def trace_flags(self) -> Optional[int]:
        """send_trace flags for this width, or None when it has no encoding."""
        return _TRACE_FLAG_FOR_BYTES.get(self.path_hash_bytes)

    @property
    def relay_mesh_to_tg(self) -> bool:
        return self.direction in ("both", "mesh_to_tg")

    @property
    def relay_tg_to_mesh(self) -> bool:
        return self.direction in ("both", "tg_to_mesh")

    @classmethod
    def from_env(cls) -> "Config":
        load_dotenv()

        def require(key: str) -> str:
            val = os.getenv(key, "").strip()
            if not val:
                raise SystemExit(f"Missing required environment variable: {key}")
            return val

        direction = os.getenv("RELAY_DIRECTION", "both").strip().lower()
        if direction not in DIRECTIONS:
            raise SystemExit(
                f"RELAY_DIRECTION must be one of {sorted(DIRECTIONS)}, got {direction!r}"
            )

        sender_mode = (
            os.getenv("MESH_SENDER_MODE", "").strip().lower() or "telegram"
        )
        if sender_mode not in SENDER_MODES:
            raise SystemExit(
                f"MESH_SENDER_MODE must be one of {sorted(SENDER_MODES)}, "
                f"got {sender_mode!r}"
            )

        return cls(
            openhop_host=os.getenv("OPENHOP_HOST", "127.0.0.1").strip(),
            openhop_port=int(os.getenv("OPENHOP_PORT", "4000")),
            channel_name=os.getenv("MESH_CHANNEL_NAME", "General").strip(),
            channel_index=int(os.getenv("MESH_CHANNEL_INDEX", "0")),
            telegram_bot_token=require("TELEGRAM_BOT_TOKEN"),
            telegram_chat_id=require("TELEGRAM_CHAT_ID"),
            direction=direction,
            mesh_sender_mode=sender_mode,
            tg_to_mesh_prefix=os.getenv("TG_TO_MESH_PREFIX", "[tg]"),
            mesh_max_chars=int(os.getenv("MESH_MAX_CHARS", "140")),
            mesh_max_parts=int(os.getenv("MESH_MAX_PARTS", "4")),
            mesh_part_delay=float(os.getenv("MESH_PART_DELAY", "3")),
            log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper(),
            notify_new_nodes=_parse_bool(os.getenv("NOTIFY_NEW_NODES", ""), True),
            notify_node_types=_parse_node_types(os.getenv("NOTIFY_NODE_TYPES", "all")),
            seen_nodes_file=os.getenv("SEEN_NODES_FILE", "seen_nodes.json").strip(),
            announce_seed_summary=_parse_bool(
                os.getenv("ANNOUNCE_SEED_SUMMARY", ""), True
            ),
            node_poll_interval=float(os.getenv("NODE_POLL_INTERVAL", "300")),
            wardriving_enabled=_parse_bool(os.getenv("WARDRIVING_ENABLED", ""), True),
            wardriving_channel=os.getenv("WARDRIVING_CHANNEL", "wardriving").strip(),
            wardriving_quiet_seconds=float(
                os.getenv("WARDRIVING_QUIET_SECONDS", "3600")
            ),
            wardriving_log_file=os.getenv(
                "WARDRIVING_LOG_FILE", "wardrivers.json"
            ).strip(),
            wardriving_pattern=os.getenv("WARDRIVING_PATTERN", "").strip(),
            wardriving_min_alert_gap=float(
                os.getenv("WARDRIVING_MIN_ALERT_GAP", "0")
            ),
            # Off by default: wardriving is on by default, and silently adding
            # a channel to someone's radio on upgrade would be a surprise.
            wardriving_create_channel=_parse_bool(
                os.getenv("WARDRIVING_CREATE_CHANNEL", ""), False
            ),
            render_pixel_art=_parse_bool(os.getenv("RENDER_PIXEL_ART", ""), True),
            # 0 picks a whole-number upscale from the image's own size. Pixel
            # art is small enough that sending it at 1:1 is unreadable.
            pixel_art_scale=max(0, int(os.getenv("PIXEL_ART_SCALE", "0"))),
            reactions_enabled=_parse_bool(os.getenv("REACTIONS_ENABLED", ""), True),
            # Costs airtime, and needs the bot to be an admin of the chat
            # before Telegram will report reactions to it at all.
            reactions_to_mesh=_parse_bool(os.getenv("REACTIONS_TO_MESH", ""), True),
            reaction_format=_parse_reaction_format(os.getenv("REACTION_FORMAT", "")),
            message_log_file=os.getenv("MESSAGE_LOG_FILE", "relayed.json").strip(),
            message_log_limit=max(1, int(os.getenv("MESSAGE_LOG_LIMIT", "300"))),
            reconnect_min_delay=float(os.getenv("RECONNECT_MIN_DELAY", "5")),
            reconnect_max_delay=float(os.getenv("RECONNECT_MAX_DELAY", "300")),
            healthcheck_interval=float(os.getenv("HEALTHCHECK_INTERVAL", "45")),
            notify_connection_events=_parse_bool(
                os.getenv("NOTIFY_CONNECTION_EVENTS", ""), True
            ),
            lock_dir=os.getenv("LOCK_DIR", ".").strip() or ".",
            commands_enabled=_parse_bool(os.getenv("COMMANDS_ENABLED", ""), True),
            metrics_csv=os.getenv("METRICS_CSV", "metrics.csv").strip(),
            publish_commands=_parse_bool(os.getenv("PUBLISH_COMMANDS", ""), True),
            set_path_hash_mode=_parse_bool(
                os.getenv("SET_PATH_HASH_MODE", ""), True
            ),
            # On by default: it costs no airtime, is invisible to the mesh,
            # and a node whose clock was never set stamps every packet it
            # sends -- and every login -- from a bad one.
            set_device_clock=_parse_bool(os.getenv("SET_DEVICE_CLOCK", ""), True),
            device_clock_tolerance=float(
                os.getenv("DEVICE_CLOCK_TOLERANCE", "5")
            ),
            advert_cooldown=float(os.getenv("ADVERT_COOLDOWN", "60")),
            sync_config_path=os.getenv(
                "TIME_SYNC_CONFIG", "time_sync.json"
            ).strip(),
            # Shared with scripts/sync_node_time.py: it records each run here,
            # and reads the chat-report setting that /clocks writes.
            sync_status_path=os.getenv(
                "TIME_SYNC_STATUS", "timesync_status.json"
            ).strip(),
            # Off by default: unlike the other features this one transmits on
            # a schedule, which is not something to switch on for someone.
            proptest_enabled=_parse_bool(os.getenv("PROPTEST_ENABLED", ""), False),
            proptest_channel=os.getenv("PROPTEST_CHANNEL", "tgmeshtest").strip(),
            proptest_interval=float(os.getenv("PROPTEST_INTERVAL", "300")),
            proptest_id=(
                os.getenv("PROPTEST_ID", "").strip() or _default_probe_id()
            ),
            proptest_log=os.getenv("PROPTEST_LOG", "proptest.csv").strip(),
            # Propagation testing is opt-in already, so creating the
            # channel it needs follows from enabling it.
            proptest_create_channel=_parse_bool(
                os.getenv("PROPTEST_CREATE_CHANNEL", ""), True
            ),
            proptest_scope=os.getenv("PROPTEST_SCOPE", "").strip(),
            relay_name=(
                os.getenv("RELAY_NAME", "").strip() or _default_probe_id()
            ),
            send_location_pins=_parse_bool(
                os.getenv("SEND_LOCATION_PINS", ""), True
            ),
            path_hash_bytes=_parse_path_hash_bytes(os.getenv("PATH_HASH_BYTES", "")),
            timesync_host=(
                os.getenv("TIMESYNC_HOST", "").strip()
                or os.getenv("OPENHOP_HOST", "127.0.0.1").strip()
            ),
            timesync_port=int(
                os.getenv("TIMESYNC_PORT", "").strip()
                or os.getenv("OPENHOP_PORT", "4000")
            ),
        )
