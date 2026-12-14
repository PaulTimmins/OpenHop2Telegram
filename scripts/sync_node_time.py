#!/usr/bin/env python3
"""Check (and optionally fix) the clocks of configured MeshCore nodes.

Meant to be run periodically from a systemd timer or cron, separately from the
relay daemon.

    python3 scripts/sync_node_time.py --dry-run     # report only, change nothing
    python3 scripts/sync_node_time.py               # correct nodes set_time=true
    python3 scripts/sync_node_time.py --notify      # also post a Telegram summary

Nodes and their admin passwords come from a JSON file (default
time_sync.json; see time_sync.example.json). Exit status is 0 when every node
is within tolerance or was corrected, 1 otherwise, so a timer can alert on it.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from meshcore import MeshCore  # noqa: E402

from relay.config import Config, persist_setting  # noqa: E402
from relay.logging_setup import configure  # noqa: E402
from relay.coordination import Coordinator  # noqa: E402
from relay.metrics import MetricsCollector, MetricsWriter  # noqa: E402
from relay.nodes import SeenNodes, remove_superseded_contacts  # noqa: E402
from relay.provisioning import ensure_device_clock  # noqa: E402
from relay.syncstatus import SyncStatus  # noqa: E402
from relay.telegram import TelegramClient  # noqa: E402
from relay.timesync import (  # noqa: E402
    NodeResult,
    NodeTimeSync,
    SyncConfig,
    TimeSyncError,
    summarise,
)

log = logging.getLogger("sync_node_time")


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument(
        "--config",
        default="time_sync.json",
        help="path to the node list (default: time_sync.json)",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="report drift but never change a clock",
    )
    p.add_argument(
        "--notify",
        action="store_true",
        help="post the summary to the Telegram chat from .env",
    )
    p.add_argument(
        "--quiet-when-ok",
        action="store_true",
        help="with --notify, only message when something needs attention",
    )
    p.add_argument(
        "--metrics",
        metavar="CSV",
        default="metrics.csv",
        help="append battery/temperature/radio metrics to this CSV "
        "(default: metrics.csv)",
    )
    p.add_argument(
        "--no-metrics",
        action="store_true",
        help="skip metric collection; each node costs two extra requests",
    )
    p.add_argument(
        "--store",
        default=None,
        help="path to the relay's node store (default: SEEN_NODES_FILE)",
    )
    p.add_argument(
        "--status-file",
        default=None,
        help="where to record this run for /clocks, and where to read the "
        "chat-report setting it writes (default: TIME_SYNC_STATUS)",
    )
    p.add_argument(
        "--host",
        default=None,
        help="companion host to use (default: TIMESYNC_HOST, else OPENHOP_HOST)",
    )
    p.add_argument(
        "--port",
        type=int,
        default=None,
        help="companion port to use (default: TIMESYNC_PORT, else OPENHOP_PORT)",
    )
    p.add_argument(
        "--pause",
        action="store_true",
        help="ask a running relay to release the node first, and wait for it. "
        "Needed only when sharing one companion endpoint with the relay, since "
        "both would otherwise drain the same message queue.",
    )
    p.add_argument(
        "--pause-timeout",
        type=float,
        default=90.0,
        help="with --pause, seconds to wait for the relay to release "
        "(default: 90)",
    )
    p.add_argument(
        "--attempts",
        type=int,
        default=None,
        help="total tries for a request that goes unanswered (default: 3, or "
        "\"attempts\" in the config). A refusal is never retried.",
    )
    p.add_argument(
        "--retry-delay",
        type=float,
        default=None,
        help="seconds between retries (default: 5, or \"retry_delay\" in config)",
    )
    p.add_argument("--log-level", default="INFO")
    return p.parse_args()


async def acquire_node(coord: Coordinator, timeout: float) -> bool:
    """Ask a running relay to release the node. True if we paused it.

    A companion session is effectively exclusive: messages are popped off the
    device, so two clients split the queue and silently consume each other's
    replies. Rather than sleeping and hoping, wait for the relay to confirm it
    has actually disconnected.
    """
    pid = coord.relay_pid()
    if pid is None:
        log.info("No relay holding the node; proceeding directly")
        return False

    log.info("Relay running (pid %d); asking it to release the node", pid)
    coord.request_pause()

    waited = 0.0
    step = 0.5
    while waited < timeout:
        if coord.relay_has_released():
            log.info("Relay released the node after %.1fs", waited)
            return True
        await asyncio.sleep(step)
        waited += step

    coord.release_request()
    raise SystemExit(
        f"Relay (pid {pid}) did not release the node within {timeout:.0f}s. "
        f"Nothing was changed. Stop the relay and retry, or pass --no-pause if "
        f"you know it isn't connected."
    )


def strip_trailing_commas(text: str) -> str:
    """Drop a comma that sits just before a closing bracket or brace.

    JSON doesn't allow one and the editors people use to keep a node list
    don't warn about it, so a single stray comma otherwise costs a whole
    scheduled run. Only commas outside string literals are touched, and the
    result is re-parsed by the real parser, so nothing is accepted that
    isn't JSON once the comma is gone.
    """
    out: list[str] = []
    in_string = False
    escaped = False
    for index, char in enumerate(text):
        if in_string:
            out.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == ",":
            after = index + 1
            while after < len(text) and text[after].isspace():
                after += 1
            if after < len(text) and text[after] in "]}":
                continue  # the offending comma; leave it out
        out.append(char)
    return "".join(out)


def load_sync_config(path: str) -> SyncConfig:
    file = pathlib.Path(path)
    if not file.exists():
        raise SystemExit(
            f"No node list at {file}. Copy time_sync.example.json to {file} "
            f"and list the nodes you want checked."
        )
    text = file.read_text(encoding="utf-8")
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        try:
            raw = json.loads(strip_trailing_commas(text))
        except json.JSONDecodeError:
            raise SystemExit(f"{file} is not valid JSON: {exc}")
        log.warning(
            "%s has a trailing comma (line %d). Carrying on without it, but "
            "JSON doesn't allow one -- please remove it.",
            file,
            exc.lineno,
        )

    try:
        return SyncConfig.from_dict(raw)
    except TimeSyncError as exc:
        raise SystemExit(f"{file}: {exc}")
    except Exception as exc:  # noqa: BLE001 - a bad value shouldn't be a traceback
        raise SystemExit(f"{file} could not be read: {exc!r}")


async def run(args: argparse.Namespace) -> int:
    cfg = Config.from_env()
    sync_cfg = load_sync_config(args.config)
    started = time.time()
    status = SyncStatus(args.status_file or cfg.sync_status_path)

    # An empty list is still valid when discovered nodes are being sampled.
    if not sync_cfg.nodes and not sync_cfg.metrics_for_known_nodes:
        if sync_cfg.problems:
            # Nothing left to check, but something was asked for: say what
            # was unreadable rather than exit 0 as though all was well.
            unusable = [
                NodeResult(label, "error", detail=reason)
                for label, reason in sync_cfg.problems
            ]
            report = summarise(unusable)
            print(report)
            # Still a run, and the one most worth being able to ask about.
            status.record_run(
                report=report,
                results=unusable,
                started=started,
                dry_run=args.dry_run,
            )
            log.error("Nothing could be checked; no entry in %s was usable.",
                      args.config)
            return 1
        log.info("No nodes configured; nothing to do.")
        return 0

    if sync_cfg.problems:
        log.warning(
            "%d entr%s in %s couldn't be read; checking the other %d node(s).",
            len(sync_cfg.problems),
            "y" if len(sync_cfg.problems) == 1 else "ies",
            args.config,
            len(sync_cfg.nodes),
        )

    host = args.host or cfg.timesync_host
    port = args.port or cfg.timesync_port

    # CLI overrides the config file.
    if args.attempts is not None:
        sync_cfg.attempts = max(1, args.attempts)
    if args.retry_delay is not None:
        sync_cfg.retry_delay = args.retry_delay
    log.info(
        "Up to %d attempt(s) per request, %.0fs apart",
        sync_cfg.attempts,
        sync_cfg.retry_delay,
    )

    coord = Coordinator(cfg.lock_dir)
    paused = False
    if args.pause:
        paused = await acquire_node(coord, args.pause_timeout)
    elif (host, port) == (cfg.openhop_host, cfg.openhop_port) and coord.relay_pid():
        # Same endpoint as a running relay: both will pop messages off the node,
        # so each can consume replies meant for the other.
        log.warning(
            "A relay is running on %s:%s too. Both will drain the node's message "
            "queue, so replies can go to the wrong one. Use --pause, or point "
            "this at its own endpoint with --host/--port or TIMESYNC_HOST/PORT.",
            host,
            port,
        )

    try:
        log.info("Connecting to OpenHop at %s:%s ...", host, port)
        mesh = await MeshCore.create_tcp(host, port)
    except Exception:
        # Always hand the node back, even if we never got on it.
        if paused:
            coord.release_request()
        raise

    try:
        # Our own node's clock first. Every login and admin command we are
        # about to send is stamped from it, and it is also the reference this
        # script measures every remote clock against -- so checking everyone
        # else's while never looking at our own was the wrong way round.
        if cfg.set_device_clock:
            await ensure_device_clock(
                mesh,
                tolerance=cfg.device_clock_tolerance,
                dry_run=args.dry_run,
            )

        # Command replies arrive as messages, so they only reach us while
        # message fetching is running.
        await mesh.start_auto_message_fetching()
        # Populates the contact cache that name lookups rely on.
        await mesh.ensure_contacts()
        contacts = getattr(mesh, "contacts", None)
        if not isinstance(contacts, dict) or not contacts:
            # Retry explicitly; ensure_contacts() can no-op if it thinks the
            # cache is fresh.
            result = await mesh.commands.get_contacts()
            payload = getattr(result, "payload", None)
            contacts = payload if isinstance(payload, dict) else {}

        if contacts:
            log.info("Node knows %d contact(s)", len(contacts))
        else:
            log.warning(
                "This node reports no contacts. Nodes can only be reached by name "
                "or key prefix if the radio knows them, so every lookup will "
                "fail — check that %s:%s is the companion endpoint you meant.",
                host,
                port,
            )

        collector = (
            None
            if args.no_metrics
            else MetricsCollector(
                MetricsWriter(args.metrics),
                attempts=sync_cfg.attempts,
                retry_delay=sync_cfg.retry_delay,
                key_hex_chars=cfg.key_hex_chars,
            )
        )
        if collector is not None:
            log.info("Logging metrics to %s", args.metrics)

        # The relay's node store lets nodes be referenced by the names and keys
        # it has already discovered, and can drive metrics-only sampling.
        store = SeenNodes(args.store or cfg.seen_nodes_file)
        store.load()
        store.dedupe_by_name()

        # Housekeeping: a conflicting key that has been silent for weeks only
        # shadows the live node of the same name, so ask the node to drop it.
        removals = await remove_superseded_contacts(
            mesh,
            store,
            dry_run=args.dry_run,
            older_than=sync_cfg.remove_conflicts_after_days * 86400,
        )
        for pubkey, name, outcome in removals:
            print(f"  {outcome}: conflicting contact {name} ({pubkey[:12]})")

        results = await NodeTimeSync(
            mesh,
            sync_cfg,
            dry_run=args.dry_run,
            metrics=collector,
            store=store,
        ).run()
    finally:
        try:
            await mesh.stop_auto_message_fetching()
        except Exception:  # noqa: BLE001
            pass
        try:
            await mesh.disconnect()
        finally:
            # Hand the node back however we got here, including on Ctrl-C, so
            # the relay is never left waiting on a stale pause file.
            if paused:
                coord.release_request()
                log.info("Node handed back to the relay")

    report = summarise(results)
    print(report)

    failed = [r for r in results if not r.ok]

    # Record the run before deciding whether to announce it. /clocks must be
    # able to answer "how did the last one go" precisely when the chat was
    # told nothing -- that is the whole point of being able to quieten it.
    status.record_run(
        report=report, results=results, started=started, dry_run=args.dry_run
    )

    if status.should_notify(
        failed=bool(failed),
        notify_flag=args.notify,
        quiet_when_ok=args.quiet_when_ok,
    ):
        header = "\U0001F551 Node clock check"
        if args.dry_run:
            header += " (dry run)"
        # This runs on a timer, so it may well be the first thing to notice
        # the chat became a supergroup; saving the new id here means the
        # relay does not have to discover it all over again.
        tg = TelegramClient(
            cfg.telegram_bot_token,
            cfg.telegram_chat_id,
            on_chat_migrated=lambda new: persist_setting("TELEGRAM_CHAT_ID", new),
        )
        try:
            await tg.send_message(f"{header}\n{report}")
        finally:
            await tg.close()

    return 1 if failed else 0


def main() -> None:
    args = parse_args()
    configure(args.log_level)
    try:
        raise SystemExit(asyncio.run(run(args)))
    except KeyboardInterrupt:
        raise SystemExit(130)


if __name__ == "__main__":
    main()
