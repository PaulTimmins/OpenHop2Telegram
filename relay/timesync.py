"""Check, and optionally correct, the clocks of remote MeshCore nodes.

A repeater or room server is asked for its time with the admin CLI `clock`
command, which needs a remote login first. If the node is behind and the config
allows it, `time <epoch>` pushes the correct time.

Firmware detail that shapes all of this: `time <epoch>` is accepted only when
the new value is strictly greater than the node's current clock, so a node
running *ahead* cannot be corrected over the mesh at all — it needs a power
cycle. We detect that case and report it rather than pretending to fix it.

The `clock` reply has minute resolution ("14:23 - 12/3/2025 UTC"), so a
perfectly-set node can still read up to 59s behind. Keep the tolerance above a
minute to avoid chasing that quantisation.
"""

from __future__ import annotations

import asyncio
import calendar
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from meshcore import EventType

from .nodes import ago
from .retrying import until_answered

log = logging.getLogger("relay.timesync")

# "14:23 - 12/3/2025 UTC"  ->  hour, minute, day, month, year
_CLOCK_RE = re.compile(
    r"(?P<hour>\d{1,2}):(?P<minute>\d{2})\s*-\s*"
    r"(?P<day>\d{1,2})/(?P<month>\d{1,2})/(?P<year>\d{4})"
)

# The reply to a rejected `time` command.
BACKWARDS_ERROR = "clock cannot go backwards"

# A key prefix must be hex, and whole bytes.
_HEX_RE = re.compile(r"(?:[0-9a-fA-F]{2})+")

# Full public keys are 32 bytes. Anything shorter is a prefix, which only works
# if it matches a contact the node already knows — it can't be used directly.
_FULL_KEY_CHARS = 64


class TimeSyncError(Exception):
    """A node could not be queried or corrected."""


class NodeUnknown(TimeSyncError):
    """The radio can't reach this node yet -- it isn't in its contacts.

    Distinct from the other failures because it is usually a wait rather
    than a fault. A radio that lost its contact list, to a reflash or a
    dead card, knows nothing until each node's next flood advert arrives,
    which can take hours.
    """


@dataclass
class NodeResult:
    name: str
    # ok | corrected | behind | ahead | error | skipped | unknown
    status: str
    drift: Optional[int] = None
    detail: str = ""

    @property
    def ok(self) -> bool:
        # "unknown" doesn't fail the run: see NodeUnknown.
        return self.status in ("ok", "corrected", "skipped", "unknown")


def _entry_label(entry: Any, index: int) -> str:
    """Something to call a node entry that couldn't be parsed."""
    if isinstance(entry, dict):
        for key in ("name", "pubkey"):
            value = str(entry.get(key, "")).strip()
            if value:
                return value
    return f"node #{index}"


@dataclass
class NodeSpec:
    """One managed node from the config file."""

    name: str
    password: str = ""
    set_time: bool = False
    pubkey: str = ""

    @classmethod
    def from_dict(cls, raw: dict) -> "NodeSpec":
        if not isinstance(raw, dict):
            raise TimeSyncError(
                f"expected an object with 'name' or 'pubkey', got {raw!r}"
            )
        name = str(raw.get("name", "")).strip()
        pubkey = str(raw.get("pubkey", "")).strip()
        if not name and not pubkey:
            raise TimeSyncError("each node needs a 'name' or a 'pubkey'")

        if pubkey and not _HEX_RE.fullmatch(pubkey):
            # A key is hex by definition, so this is a name in the wrong field
            # -- the usual slip. Read it as one rather than refuse the entry,
            # and say so, because the file still wants fixing. If there is a
            # real name too, that one wins and the bad key is dropped.
            if name:
                log.warning(
                    "Node %r: ignoring pubkey %r, which is not hex. Remove it, "
                    "or replace it with hex digits like \"a3f9c1\".",
                    name,
                    pubkey,
                )
            else:
                log.warning(
                    "Node %r is under \"pubkey\" but is not hex, so it is being "
                    "read as a name. Move it to \"name\" to silence this.",
                    pubkey,
                )
                name = pubkey
            pubkey = ""

        return cls(
            name=name,
            password=str(raw.get("password", "")),
            set_time=bool(raw.get("set_time", False)),
            pubkey=pubkey,
        )


@dataclass
class SyncConfig:
    tolerance_seconds: int = 120
    reply_timeout: float = 45.0
    nodes: list[NodeSpec] = field(default_factory=list)
    # Collect metrics from nodes discovered by the relay, not just listed ones.
    metrics_for_known_nodes: bool = False
    metrics_node_types: frozenset[str] = frozenset({"REP", "ROOM"})
    # Requests that go unanswered are retried; a refusal never is.
    attempts: int = 3
    retry_delay: float = 5.0
    reset_path_on_retry: bool = True
    # Days of silence before a conflicting contact is removed from the
    # node. 0 disables removal entirely.
    remove_conflicts_after_days: float = 14.0
    # How long a node the radio can't reach is treated as "hasn't adverted
    # yet" rather than a failure. 0 means never escalate.
    unknown_after_days: float = 7.0
    # Entries that couldn't be read, as (label, reason). Carried rather than
    # raised so one bad line doesn't cost you the whole scheduled run; they
    # are reported alongside the nodes that were checked.
    problems: list[tuple[str, str]] = field(default_factory=list)

    @classmethod
    def from_dict(cls, raw: dict) -> "SyncConfig":
        problems: list[tuple[str, str]] = []

        if not isinstance(raw, dict):
            raise TimeSyncError(
                f"the file should hold an object with a \"nodes\" list, "
                f"not {type(raw).__name__}"
            )

        def number(key: str, default, cast):
            """A setting, or the default when it can't be read as a number."""
            if key not in raw:
                return default
            try:
                return cast(raw[key])
            except (TypeError, ValueError):
                reason = f"{raw[key]!r} isn't a number; using {default}"
                log.warning("%s: %s", key, reason)
                problems.append((key, reason))
                return default

        entries = raw.get("nodes", [])
        if not isinstance(entries, list):
            raise TimeSyncError(
                f"\"nodes\" should be a list, not {type(entries).__name__}"
            )

        # One unreadable entry costs you that node, not the other nineteen.
        nodes: list[NodeSpec] = []
        for index, entry in enumerate(entries, start=1):
            try:
                nodes.append(NodeSpec.from_dict(entry))
            except TimeSyncError as exc:
                label = _entry_label(entry, index)
                log.warning("%s: %s", label, exc)
                problems.append((label, str(exc)))

        tolerance = number("tolerance_seconds", 120, int)
        types = raw.get("metrics_node_types")
        node_types = (
            frozenset(str(t).upper() for t in types)
            if isinstance(types, list) and types
            else frozenset({"REP", "ROOM"})
        )
        if tolerance < 60:
            log.warning(
                "tolerance_seconds=%d is below the clock reply's 60s resolution; "
                "expect nodes to look permanently skewed",
                tolerance,
            )
        return cls(
            tolerance_seconds=tolerance,
            reply_timeout=number("reply_timeout", 45.0, float),
            nodes=nodes,
            metrics_for_known_nodes=bool(raw.get("metrics_for_known_nodes", False)),
            metrics_node_types=node_types,
            attempts=max(1, number("attempts", 3, int)),
            retry_delay=number("retry_delay", 5.0, float),
            reset_path_on_retry=bool(raw.get("reset_path_on_retry", True)),
            remove_conflicts_after_days=number(
                "remove_conflicts_after_days", 14.0, float
            ),
            unknown_after_days=number("unknown_after_days", 7.0, float),
            problems=problems,
        )


def parse_clock(text: str) -> int:
    """Turn a `clock` reply into a UTC epoch. Raises if it can't be read."""
    match = _CLOCK_RE.search(text or "")
    if not match:
        raise TimeSyncError(f"could not parse clock reply: {text!r}")
    g = match.groupdict()
    try:
        return calendar.timegm(
            (
                int(g["year"]),
                int(g["month"]),
                int(g["day"]),
                int(g["hour"]),
                int(g["minute"]),
                0,
                0,
                0,
                0,
            )
        )
    except (ValueError, OverflowError) as exc:
        raise TimeSyncError(f"clock reply had impossible values: {text!r} ({exc})")


def classify(drift: int, tolerance: int) -> str:
    """drift = node clock minus true time, in seconds."""
    if abs(drift) <= tolerance:
        return "ok"
    return "ahead" if drift > 0 else "behind"


class NodeTimeSync:
    """Runs the query/correct cycle against one connected MeshCore node."""

    def __init__(
        self,
        mesh: Any,
        config: SyncConfig,
        *,
        dry_run: bool = False,
        metrics: Any = None,
        store: Any = None,
    ):
        self._mesh = mesh
        self._cfg = config
        self._dry_run = dry_run
        self._metrics = metrics
        self._store = store

    async def run(self) -> list[NodeResult]:
        # Config entries that couldn't be read are reported as failures rather
        # than dropped, so a line that never gets checked is visible in the
        # summary and in the exit code instead of quietly doing nothing.
        results: list[NodeResult] = [
            NodeResult(label, "error", detail=reason)
            for label, reason in self._cfg.problems
        ]

        for spec in self._cfg.nodes:
            label = spec.name or spec.pubkey[:12]

            # Without a contact there's nothing to query at all.
            try:
                contact = await self._resolve(spec)
            except NodeUnknown as exc:
                log.warning("%s: %s", label, exc)
                results.append(self._not_heard_yet(spec, label))
                continue
            except TimeSyncError as exc:
                log.warning("%s: %s", label, exc)
                results.append(NodeResult(label, "error", detail=str(exc)))
                continue

            result = await self._safe_clock_cycle(spec, contact, label)
            results.append(result)

            # Metrics are collected whatever the clock outcome: telemetry needs
            # no admin login, so a node we can't manage can still be graphed.
            if self._metrics is not None:
                try:
                    await self._metrics.collect(
                        self._mesh, label, contact, result.drift
                    )
                except Exception:  # noqa: BLE001
                    log.exception("%s: metrics collection failed", label)

        results.extend(await self._discovered_metrics(results))
        return results

    async def _discovered_metrics(self, done: list[NodeResult]) -> list[NodeResult]:
        """Sample nodes the relay discovered but the config doesn't list.

        Telemetry needs no login, so anything the relay has seen can be graphed
        without being configured by hand.
        """
        if not (
            self._cfg.metrics_for_known_nodes
            and self._metrics is not None
            and self._store is not None
        ):
            return []

        covered = {r.name for r in done}
        extra: list[NodeResult] = []

        for pubkey, record in (self._store.nodes or {}).items():
            if record.get("superseded_by"):
                continue  # a dead key kept only to avoid re-announcing it
            code = (record.get("type") or "").upper()
            if code not in self._cfg.metrics_node_types:
                continue
            label = (record.get("name") or "").strip() or pubkey[:12]
            if label in covered:
                continue  # already handled as a configured node

            contact = self._contact_for(pubkey)
            if contact is None:
                log.debug("%s: discovered but not in the node's contacts", label)
                continue
            try:
                await self._metrics.collect(self._mesh, label, contact, None)
                extra.append(
                    NodeResult(label, "skipped", detail="metrics only (discovered)")
                )
            except Exception as exc:  # noqa: BLE001
                log.warning("%s: discovered-node metrics failed: %s", label, exc)
                extra.append(NodeResult(label, "error", detail=repr(exc)))
        return extra

    def _not_heard_yet(self, spec: NodeSpec, label: str) -> NodeResult:
        """Grade a node the radio can't reach: still waiting, or really gone.

        A radio that lost its contact list knows nothing until each node's
        next flood advert arrives, so for a while every node looks missing.
        Failing the run for that would mean a red timer every few hours
        through a recovery that is going fine on its own. Once the store
        shows a node hasn't advertised in a long time it stops being a wait,
        and goes back to being a failure worth waking up for.
        """
        last = self._last_heard(spec)
        if not last:
            # No advert evidence at all. That is also what a store wiped
            # alongside the contacts looks like, so there is nothing here
            # to call overdue on.
            return NodeResult(
                label, "unknown", detail="not in the radio's contacts; never heard"
            )

        detail = f"not in the radio's contacts; last heard {ago(last)} ago"
        cutoff = self._cfg.unknown_after_days * 86400
        if cutoff > 0 and (time.time() - last) > cutoff:
            return NodeResult(label, "error", detail=detail)
        return NodeResult(label, "unknown", detail=detail)

    def _last_heard(self, spec: NodeSpec) -> Optional[float]:
        """When the relay last saw this node advertise, if it ever did."""
        if self._store is None:
            return None
        found = self._store.find(spec.pubkey or spec.name)
        if not found:
            return None
        return self._store.recency(found[1]) or None

    def _contact_for(self, pubkey: str) -> Any:
        contacts = getattr(self._mesh, "contacts", None)
        if isinstance(contacts, dict):
            contact = contacts.get(pubkey)
            if contact is not None:
                return contact
        return None

    async def _safe_clock_cycle(
        self, spec: NodeSpec, contact: Any, label: str
    ) -> NodeResult:
        try:
            return await self._clock_cycle(spec, contact, label)
        except TimeSyncError as exc:
            log.warning("%s: %s", label, exc)
            return NodeResult(label, "error", detail=str(exc))
        except Exception as exc:  # noqa: BLE001 - one bad node must not stop the rest
            log.exception("%s: unexpected failure", label)
            return NodeResult(label, "error", detail=repr(exc))

    async def _clock_cycle(self, spec: NodeSpec, contact: Any, label: str) -> NodeResult:
        if not spec.password:
            if spec.set_time:
                # They asked for the clock to be managed, so a missing password
                # is a misconfiguration rather than an intentional skip.
                raise TimeSyncError(
                    "set_time is on but no password is configured; "
                    "the admin CLI needs a login"
                )
            return NodeResult(
                label, "skipped", detail="no password; clock not checked"
            )

        await self._login(contact, spec.password, label)

        reply = await self._command(contact, "clock", label)
        node_epoch = parse_clock(reply)
        # Read the reference clock after the round trip so transit time counts
        # against the drift rather than being silently absorbed into it.
        now = int(time.time())
        drift = node_epoch - now
        status = classify(drift, self._cfg.tolerance_seconds)

        log.info("%s: clock %s (drift %+ds) -> %s", label, reply.strip(), drift, status)

        if status == "ok":
            return NodeResult(label, "ok", drift, reply.strip())

        if status == "ahead":
            # Firmware refuses to move a clock backwards, so this needs hands on
            # the hardware. Don't waste a transmission attempting it.
            return NodeResult(
                label,
                "ahead",
                drift,
                f"running {drift}s ahead; firmware refuses to set a clock "
                f"backwards, so this needs a power cycle at the node",
            )

        if not spec.set_time:
            return NodeResult(
                label, "behind", drift, f"{-drift}s behind (set_time is off)"
            )

        if self._dry_run:
            return NodeResult(
                label, "behind", drift, f"{-drift}s behind (dry run, not changed)"
            )

        return await self._correct(contact, label, drift)

    async def _correct(self, contact: Any, label: str, drift: int) -> NodeResult:
        # Re-read the clock as late as possible; `time` is only accepted when
        # strictly greater than the node's current value.
        target = int(time.time()) + 1
        reply = await self._command(contact, f"time {target}", label)

        if BACKWARDS_ERROR in reply:
            return NodeResult(
                label, "ahead", drift, f"node rejected the update: {reply.strip()}"
            )
        if "OK" not in reply.upper():
            raise TimeSyncError(f"unexpected reply to time command: {reply!r}")

        log.info("%s: clock corrected (%s)", label, reply.strip())
        return NodeResult(label, "corrected", drift, reply.strip())

    async def _resolve(self, spec: NodeSpec) -> Any:
        """Find the contact record for a configured node."""
        if spec.pubkey:
            contacts = getattr(self._mesh, "contacts", None) or {}
            for key, contact in contacts.items():
                if key.lower().startswith(spec.pubkey.lower()):
                    return contact
            # The store may hold the full key for a prefix we were given.
            if self._store is not None:
                found = self._store.find(spec.pubkey)
                if found:
                    contact = self._contact_for(found[0])
                    if contact is not None:
                        return contact
                    # Known key, but the node can't reach it. Still usable
                    # directly if the store gave us the whole thing.
                    if len(found[0]) == _FULL_KEY_CHARS:
                        return found[0]

            if len(spec.pubkey) == _FULL_KEY_CHARS:
                # A whole key needs no contact entry; the library takes it as-is.
                return spec.pubkey

            raise NodeUnknown(
                f"key prefix {spec.pubkey!r} matches no contact on the node "
                f"({self._contact_count()} known). A prefix only works for a "
                f"node the radio already knows — give the full 64-character key, "
                f"or check --host/--port point at the right companion endpoint"
            )

        # Choose among ALL contacts with this name rather than taking the
        # library's first match: it can hand back a key the store knows is
        # superseded, or one we just asked the node to forget.
        contact = self._best_named_contact(spec.name)
        if contact is not None:
            return contact

        contact = self._mesh.get_contact_by_name(spec.name)
        if contact and not self._is_superseded(self._pubkey_of(contact)):
            return contact

        # Fall back to the relay's node store: it may know this name from an
        # advert even when the live contact lookup misses it.
        if self._store is not None:
            found = self._store.find(spec.name)
            if found:
                pubkey, _record = found
                contact = self._contact_for(pubkey)
                if contact is not None:
                    log.debug("%s: resolved via the node store", spec.name)
                    return contact
                if len(pubkey) == _FULL_KEY_CHARS:
                    # The store knows the whole key, so we can address it even
                    # though this node has no contact entry for it.
                    log.debug("%s: using full key from the node store", spec.name)
                    return pubkey
                raise NodeUnknown(
                    f"{spec.name!r} is in the node store ({pubkey[:12]}) but not "
                    f"among this node's {self._contact_count()} contact(s)"
                    f"{self._endpoint_hint()}"
                )

        raise NodeUnknown(
            f"no contact named {spec.name!r} among this node's "
            f"{self._contact_count()} contact(s). Names must match the advertised "
            f"name exactly — run scripts/list_nodes.py to see what's known"
            f"{self._endpoint_hint()}"
        )

    def _best_named_contact(self, name: str) -> Any:
        """The live contact with this advertised name, most recent if several."""
        contacts = getattr(self._mesh, "contacts", None)
        if not isinstance(contacts, dict):
            return None
        wanted = (name or "").strip().lower()
        if not wanted:
            return None

        matches = [
            (key, contact)
            for key, contact in contacts.items()
            if (contact.get("adv_name") or "").strip().lower() == wanted
            and not self._is_superseded(key)
        ]
        if not matches:
            return None
        if len(matches) > 1:
            matches.sort(key=lambda kv: kv[1].get("last_advert") or 0, reverse=True)
            log.info(
                "%s: %d contacts share this name; using the most recent (%s)",
                name,
                len(matches),
                matches[0][0][:12],
            )
        return matches[0][1]

    def _is_superseded(self, pubkey: str) -> bool:
        """Whether the store has recorded this key as replaced by a newer one."""
        if not pubkey or self._store is None:
            return False
        record = self._store.get(pubkey)
        return bool(record and record.get("superseded_by"))

    def _contact_count(self) -> int:
        contacts = getattr(self._mesh, "contacts", None)
        return len(contacts) if isinstance(contacts, dict) else 0

    def _endpoint_hint(self) -> str:
        """Point at the likely cause when the node knows nobody at all."""
        if self._contact_count() == 0:
            return (
                ". This node reported no contacts at all, which usually means "
                "--host/--port point at a different companion endpoint than the "
                "one whose nodes you configured"
            )
        return ""

    async def _login(self, contact: Any, password: str, label: str) -> None:
        """Log in to a remote node, distinguishing refusal from silence.

        The firmware answers a login with either LOGIN_SUCCESS or LOGIN_FAILED,
        so a rejected password and an unreachable node are separable — and the
        fix for each is completely different. meshcore's send_login_sync only
        waits for LOGIN_SUCCESS, which collapses both into one failure.
        """
        commands = self._mesh.commands
        if not hasattr(commands, "wait_for_events"):
            await self._login_legacy(contact, password, label)
            return

        answered = await until_answered(
            lambda: self._login_once(contact, password, label),
            attempts=self._cfg.attempts,
            delay=self._cfg.retry_delay,
            what="login",
            label=label,
            before_retry=self._reset_path_before_last(contact, label),
        )
        if answered:
            return
        raise TimeSyncError(
            f"no login reply after {self._cfg.attempts} attempt(s) — the node "
            f"never answered, so it is probably out of range rather than "
            f"misconfigured"
        )

    def _reset_path_before_last(self, contact: Any, label: str):
        """Escalate to flood routing before the final attempt.

        A node that moved, or whose route changed, keeps a stored path that no
        longer works; clearing it makes the next attempt flood instead. This is
        what meshcore's own message retry does after a few direct tries.
        """
        if not self._cfg.reset_path_on_retry:
            return None
        reset = getattr(self._mesh.commands, "reset_path", None)
        if reset is None:
            return None
        last_retry = max(1, self._cfg.attempts - 1)

        async def escalate(attempt: int) -> None:
            if attempt != last_retry:
                return
            log.info("%s: clearing the stored path so the next try floods", label)
            await reset(contact)

        return escalate

    async def _login_once(self, contact: Any, password: str, label: str):
        """One login attempt. None means nothing answered."""
        commands = self._mesh.commands
        # send_login logs an advisory steering callers to send_login_sync, which
        # we deliberately avoid: it waits only for LOGIN_SUCCESS and so can't
        # tell a refusal from silence. _send_login_raw is exactly what
        # send_login calls, without the advisory; fall back if it's renamed.
        send = getattr(commands, "_send_login_raw", None) or commands.send_login

        try:
            sent = await asyncio.wait_for(
                send(contact, password),
                timeout=self._cfg.reply_timeout,
            )
        except asyncio.TimeoutError:
            raise TimeSyncError(
                f"the node didn't accept the login request within "
                f"{self._cfg.reply_timeout:.0f}s"
            )

        if sent is None or getattr(sent, "type", None) == EventType.ERROR:
            reason = getattr(sent, "payload", None)
            raise TimeSyncError(f"could not send the login request ({reason})")

        # The node suggests how long its reply may take, scaled the way the
        # library does it; fall back to our own timeout if it doesn't say.
        payload = getattr(sent, "payload", None) or {}
        suggested = payload.get("suggested_timeout")
        timeout = self._cfg.reply_timeout
        if suggested:
            timeout = max(float(suggested) / 800.0, 5.0)

        event = await commands.wait_for_events(
            [EventType.LOGIN_SUCCESS, EventType.LOGIN_FAILED], timeout=timeout
        )
        kind = getattr(event, "type", None)

        if kind == EventType.LOGIN_SUCCESS:
            log.debug("%s: logged in", label)
            return True
        if kind == EventType.LOGIN_FAILED:
            # Definitive: the node is in range and said no. Retrying would only
            # spend airtime to be refused again.
            raise TimeSyncError(
                "the node rejected the password (it answered, so it is in range)"
            )
        return None  # silence — worth another attempt

    async def _login_legacy(self, contact: Any, password: str, label: str) -> None:
        """Fallback for meshcore versions without wait_for_events."""
        try:
            result = await asyncio.wait_for(
                self._mesh.commands.send_login_sync(contact, password),
                timeout=self._cfg.reply_timeout,
            )
        except asyncio.TimeoutError:
            raise TimeSyncError(
                f"login timed out after {self._cfg.reply_timeout:.0f}s "
                f"(node out of reach?)"
            )
        if result is None or getattr(result, "type", None) == EventType.ERROR:
            raise TimeSyncError(
                "login failed (wrong password, or the node is out of reach)"
            )
        log.debug("%s: logged in", label)

    async def _command(self, contact: Any, cmd: str, label: str) -> str:
        """Send an admin CLI command and return the node's text reply."""
        reply = await until_answered(
            lambda: self._command_once(contact, cmd, label),
            attempts=self._cfg.attempts,
            delay=self._cfg.retry_delay,
            what=f"{cmd!r}",
            label=label,
        )
        if reply is None:
            raise TimeSyncError(
                f"no reply to {cmd!r} after {self._cfg.attempts} attempt(s)"
            )
        return reply

    async def _command_once(self, contact: Any, cmd: str, label: str):
        """One command attempt. None means nothing answered."""
        pubkey = self._pubkey_of(contact)
        filters = {"pubkey_prefix": pubkey[:12]} if pubkey else None

        result = await self._mesh.commands.send_cmd(contact, cmd)
        if getattr(result, "type", None) == EventType.ERROR:
            raise TimeSyncError(f"node refused command {cmd!r}: {result.payload}")

        event = await self._mesh.wait_for_event(
            EventType.CONTACT_MSG_RECV,
            attribute_filters=filters,
            timeout=self._cfg.reply_timeout,
        )
        if event is None:
            return None
        return (event.payload or {}).get("text", "")

    @staticmethod
    def _pubkey_of(contact: Any) -> str:
        if isinstance(contact, dict):
            return str(contact.get("public_key", ""))
        if isinstance(contact, str):
            return contact
        return ""


def summarise(results: list[NodeResult]) -> str:
    """One-line-per-node report, suitable for logs or a Telegram message."""
    if not results:
        return "No nodes configured for time sync."

    icons = {
        "ok": "✅",
        "corrected": "\U0001F551",
        "behind": "⏱",
        "ahead": "⚠️",
        "error": "❌",
        "skipped": "⏭",
        "unknown": "❔",
    }
    lines = []
    for r in results:
        drift = f" ({r.drift:+d}s)" if r.drift is not None else ""
        detail = f" — {r.detail}" if r.detail and r.status != "ok" else ""
        lines.append(f"{icons.get(r.status, '?')} {r.name}{drift}{detail}")
    return "\n".join(lines)
