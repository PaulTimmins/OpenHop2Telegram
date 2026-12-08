"""Settings this project establishes on the companion node before using it.

Everything else here reads from the node. Nothing wrote to it except the path
hash mode, which meant a radio no client app had ever touched was expected to
arrive already configured -- and a freshly flashed one does not.

Only the clock for now, deliberately. It is the one setting that costs no
airtime, is invisible to the rest of the mesh, and is wrong by default on
hardware with no RTC battery. A node that boots at epoch 0 stamps everything
it sends from that clock: channel messages on the non-raw path, and the login
and admin CLI frames that `sync_node_time.py` depends on.

Name, coordinates and radio parameters are left alone on purpose. Those are
visible to every node that hears an advert, and overwriting one someone set by
hand is a worse failure than leaving it unset.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Optional

from meshcore import EventType

log = logging.getLogger("relay.provisioning")

# The node reports an exact epoch, not a minute-resolution string like the
# remote `clock` command does, so this can be tight. It only has to absorb the
# round trip over the companion link.
DEFAULT_TOLERANCE = 5.0


async def ensure_device_clock(
    mesh: Any,
    *,
    tolerance: float = DEFAULT_TOLERANCE,
    dry_run: bool = False,
) -> Optional[int]:
    """Put the node's own clock on this host's time when it has drifted.

    Returns the drift that was found in seconds (0 when the node was already
    right), or None when the clock could not be read, set or confirmed.

    Unlike a remote node, the companion accepts a clock that moves backwards,
    so this corrects in both directions.
    """
    commands = getattr(mesh, "commands", None)
    getter = getattr(commands, "get_time", None)
    setter = getattr(commands, "set_time", None)
    if getter is None or setter is None:
        log.warning("This meshcore version can't read or set the node's clock")
        return None

    device = await _read_clock(getter)
    if device is None:
        return None

    drift = device - int(time.time())
    if abs(drift) <= tolerance:
        log.info("Node clock agrees with this host (%+ds)", drift)
        return 0

    if dry_run:
        log.warning(
            "Node clock is %+ds out; leaving it alone (dry run)", drift
        )
        return drift

    log.warning("Node clock is %+ds out; setting it from this host", drift)
    try:
        result = await setter(int(time.time()))
    except Exception as exc:  # noqa: BLE001 - a bad clock must not stop startup
        log.warning("Could not set the node's clock: %s", exc)
        return None
    if getattr(result, "type", None) == EventType.ERROR:
        log.warning("The node refused the clock: %s", getattr(result, "payload", None))
        return None

    # Read it back. A node that accepts the command and ignores it would
    # otherwise look provisioned while still stamping packets from the old
    # clock, which is exactly the failure this exists to prevent.
    confirmed = await _read_clock(getter)
    if confirmed is None:
        log.warning("Set the node's clock but couldn't read it back to confirm")
        return None

    remaining = confirmed - int(time.time())
    if abs(remaining) > tolerance:
        log.warning(
            "Set the node's clock, but it still reads %+ds out. Packets it "
            "stamps itself -- channel messages on the fallback path, logins, "
            "admin commands -- will carry that offset.",
            remaining,
        )
        return None

    log.info("Node clock corrected by %+ds", -drift)
    return drift


async def _read_clock(getter: Any) -> Optional[int]:
    """The node's current epoch, or None if it won't say.

    0 is a real answer, not a missing one: it is what a node that has never
    had its clock set reports, and the case worth fixing.
    """
    try:
        event = await getter()
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not read the node's clock: %s", exc)
        return None
    if getattr(event, "type", None) == EventType.ERROR:
        log.warning(
            "The node wouldn't report its clock: %s", getattr(event, "payload", None)
        )
        return None
    payload = getattr(event, "payload", None) or {}
    value = payload.get("time")
    if not isinstance(value, int) or isinstance(value, bool):
        log.warning("The node reported no usable clock value (%r)", payload)
        return None
    return value
