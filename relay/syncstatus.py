"""Shared state between the relay and the scheduled clock check.

Two things live here, written by different processes:

* what the last `sync_node_time.py` run found, so `/clocks` can answer
  "how did the last one go" without anything having been posted to the chat;
* whether that script is allowed to post its report, so the chat can be
  quietened from the chat instead of by editing a systemd unit and
  reloading it.

They have separate writers -- the script owns the run, the relay owns the
setting -- so each merges against what is on disk rather than writing the
file wholesale. Clobbering a shared state file is how a removed contact once
came back in `nodes.py`; the same care applies here.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger("relay.syncstatus")

VERSION = 1

# How much of the clock check reaches the chat.
#   all      -- post every run
#   problems -- post only when something needs attention
#   off      -- never post
# Unset means the script's own --notify/--quiet-when-ok flags decide.
REPORT_MODES = ("all", "problems", "off")

# Words accepted from the chat, mapped onto a stored mode. None clears it.
MODE_WORDS = {
    "all": "all",
    "on": "all",
    "loud": "all",
    "every": "all",
    "problems": "problems",
    "quiet": "problems",
    "errors": "problems",
    "off": "off",
    "none": "off",
    "silent": "off",
    "mute": "off",
    "default": None,
    "auto": None,
    "reset": None,
}

MODE_DESCRIPTIONS = {
    "all": "every run",
    "problems": "only when something needs attention",
    "off": "never",
}


class SyncStatus:
    """The `timesync_status.json` file, as both writers see it."""

    def __init__(self, path: str | os.PathLike):
        self._path = Path(path)

    @property
    def path(self) -> Path:
        return self._path

    # --- reading ----------------------------------------------------------

    def read(self) -> dict:
        """Everything on disk, or an empty dict when there is nothing usable.

        A missing file is normal -- nothing has run yet. A corrupt one is
        worth saying out loud, but must not stop the caller.
        """
        try:
            raw = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        except OSError as exc:
            log.warning("Could not read %s: %s", self._path, exc)
            return {}
        try:
            data = json.loads(raw)
        except ValueError as exc:
            log.warning("%s is not valid JSON (%s); treating it as empty", self._path, exc)
            return {}
        return data if isinstance(data, dict) else {}

    def report_mode(self) -> Optional[str]:
        """The stored mode, or None to let the script's flags decide."""
        mode = self.read().get("report_mode")
        return mode if mode in REPORT_MODES else None

    def last_run(self) -> Optional[dict]:
        run = self.read().get("last_run")
        return run if isinstance(run, dict) else None

    def should_notify(
        self, *, failed: bool, notify_flag: bool, quiet_when_ok: bool
    ) -> bool:
        """Whether this run's report goes to the chat.

        `--notify` gates everything: a run from a terminal without it should
        never post, whatever the stored mode says. The mode only refines what
        a run that *may* post actually does.
        """
        if not notify_flag:
            return False
        mode = self.report_mode()
        if mode == "off":
            return False
        if mode == "all":
            return True
        if mode == "problems":
            return failed
        return failed or not quiet_when_ok

    # --- writing ----------------------------------------------------------

    def set_report_mode(self, mode: Optional[str]) -> None:
        """Store the mode, or clear it with None to defer to the flags."""
        if mode is not None and mode not in REPORT_MODES:
            raise ValueError(f"unknown report mode {mode!r}")

        def mutate(data: dict) -> None:
            if mode is None:
                data.pop("report_mode", None)
            else:
                data["report_mode"] = mode

        self._update(mutate)

    def record_run(
        self,
        *,
        report: str,
        results: Any,
        started: float,
        dry_run: bool = False,
    ) -> None:
        """Save what this run found, whether or not it was posted anywhere."""
        results = list(results or [])
        counts: dict[str, int] = {}
        for r in results:
            status = getattr(r, "status", "?")
            counts[status] = counts.get(status, 0) + 1
        run = {
            "started": int(started),
            "finished": int(time.time()),
            "duration": max(0, int(time.time() - started)),
            "report": report,
            "counts": counts,
            "nodes": len(results),
            "failed": sum(1 for r in results if not getattr(r, "ok", True)),
            "dry_run": bool(dry_run),
        }
        def mutate(data: dict) -> None:
            data["last_run"] = run

        self._update(mutate)

    def _update(self, mutate) -> None:
        """Read-modify-write, so the other process's keys survive ours."""
        data = self.read()
        data["version"] = VERSION
        mutate(data)
        payload = json.dumps(data, indent=1, sort_keys=True)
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
            # Losing this file costs a status line, not a run.
            log.warning("Could not write %s: %s", self._path, exc)


def describe_mode(mode: Optional[str]) -> str:
    """How to say the current setting in the chat."""
    if mode is None:
        # The relay can't see the script's own flags, so don't claim to know
        # which way they point.
        return "as the scheduled run was set up"
    return MODE_DESCRIPTIONS.get(mode, mode)
