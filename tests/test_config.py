#!/usr/bin/env python3
"""Checks for rewriting a setting in .env, and for following a chat migration.

The first half writes to a file that holds the bot token, so it is checked
harder than the amount of code would suggest: the failure that matters is not
"the new value is missing" but "something else in the file changed".

Runs on a bare interpreter. The migration half needs httpx and is skipped
without it, since it is the daemon's dependency rather than this file's.
"""

from __future__ import annotations

import importlib.util
import os
import stat
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _load_relay_module(name: str):
    """Import one relay module without running the package's __init__."""
    if "relay" not in sys.modules:
        package = types.ModuleType("relay")
        package.__path__ = [str(ROOT / "relay")]
        sys.modules["relay"] = package
    full = f"relay.{name}"
    if full in sys.modules:
        return sys.modules[full]
    spec = importlib.util.spec_from_file_location(full, ROOT / "relay" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[full] = module
    spec.loader.exec_module(module)
    return module


config = _load_relay_module("config")

passed = 0
failed: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    global passed
    if condition:
        passed += 1
    else:
        failed.append(f"{name}{(': ' + detail) if detail else ''}")


SAMPLE = (
    "# The bot, from @BotFather.\n"
    "TELEGRAM_BOT_TOKEN=123456:secret-token-value\n"
    "TELEGRAM_CHAT_ID=-12345\n"
    "#TELEGRAM_CHAT_ID=-99999\n"
    "RELAY_DIRECTION=both\n"
)


def check_persist(tmp: Path) -> None:
    env = tmp / ".env"

    env.write_text(SAMPLE)
    os.chmod(env, 0o600)
    written = config.persist_setting("TELEGRAM_CHAT_ID", "-1001999888777", env)
    after = env.read_text()
    check("returns the file it wrote", written == env, str(written))
    check("the value is replaced", "TELEGRAM_CHAT_ID=-1001999888777\n" in after)
    check("the token is untouched",
          "TELEGRAM_BOT_TOKEN=123456:secret-token-value\n" in after)
    check("comments survive", after.startswith("# The bot, from @BotFather.\n"))
    check("a commented-out setting is not the one rewritten",
          "#TELEGRAM_CHAT_ID=-99999\n" in after)
    check("other settings survive", "RELAY_DIRECTION=both\n" in after)
    check("no line is added or lost",
          len(after.splitlines()) == len(SAMPLE.splitlines()), after)
    check("the mode is preserved", stat.S_IMODE(env.stat().st_mode) == 0o600,
          oct(env.stat().st_mode))

    env.write_text("export TELEGRAM_CHAT_ID=-1\n")
    config.persist_setting("TELEGRAM_CHAT_ID", "-2", env)
    check("an export prefix is kept",
          env.read_text() == "export TELEGRAM_CHAT_ID=-2\n", repr(env.read_text()))

    # The loader takes the last assignment, so that is the one to rewrite.
    env.write_text("A=1\nTELEGRAM_CHAT_ID=-1\nB=2\nTELEGRAM_CHAT_ID=-7\n")
    config.persist_setting("TELEGRAM_CHAT_ID", "-9", env)
    check("the last of several assignments is the one changed",
          env.read_text() == "A=1\nTELEGRAM_CHAT_ID=-1\nB=2\nTELEGRAM_CHAT_ID=-9\n",
          repr(env.read_text()))

    env.write_text("A=1\n")
    config.persist_setting("TELEGRAM_CHAT_ID", "-5", env)
    check("a missing setting is appended",
          env.read_text().startswith("A=1\n")
          and env.read_text().endswith("TELEGRAM_CHAT_ID=-5\n"), repr(env.read_text()))

    # Line endings are the file's business, not ours: reading with
    # translation on would rewrite every line of a file we touched one of.
    for label, before, want in (
        ("CRLF throughout", "A=1\r\nTELEGRAM_CHAT_ID=-1\r\nB=2\r\n",
         "A=1\r\nTELEGRAM_CHAT_ID=-8\r\nB=2\r\n"),
        ("mixed endings", "A=1\r\nTELEGRAM_CHAT_ID=-1\nB=2\r\n",
         "A=1\r\nTELEGRAM_CHAT_ID=-8\nB=2\r\n"),
        ("no trailing newline", "A=1\nTELEGRAM_CHAT_ID=-1",
         "A=1\nTELEGRAM_CHAT_ID=-8"),
    ):
        env.write_bytes(before.encode())
        config.persist_setting("TELEGRAM_CHAT_ID", "-8", env)
        check(f"line endings kept: {label}",
              env.read_bytes().decode() == want, repr(env.read_bytes().decode()))

    check("a file that isn't there is not an error",
          config.persist_setting("X", "1", tmp / "absent.env") is None)

    locked = tmp / "locked"
    locked.mkdir()
    target = locked / ".env"
    target.write_text("TELEGRAM_CHAT_ID=-1\n")
    os.chmod(locked, 0o500)
    try:
        result = config.persist_setting("TELEGRAM_CHAT_ID", "-2", target)
        check("an unwritable file leaves the original alone",
              result is None and target.read_text() == "TELEGRAM_CHAT_ID=-1\n")
    finally:
        os.chmod(locked, 0o700)
    check("no temporary files are left behind",
          not [name for name in os.listdir(tmp) if name.startswith(".env.")],
          str(os.listdir(tmp)))


def check_migration(tmp: Path) -> None:
    try:
        import asyncio
        import httpx
    except ImportError:
        print("  (migration checks skipped: httpx is not installed)")
        return

    from relay.telegram import TelegramClient, TelegramError

    old, new = "-12345", "-1001999888777"
    seen: list[tuple[str, object]] = []

    def handler(request):
        import json as json_module
        body = json_module.loads(request.content or b"{}")
        seen.append((request.url.path.rsplit("/", 1)[-1], body.get("chat_id")))
        if body.get("chat_id") == old:
            return httpx.Response(400, json={
                "ok": False, "error_code": 400,
                "description": "Bad Request: group chat was upgraded to a supergroup chat",
                "parameters": {"migrate_to_chat_id": int(new)},
            })
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 4242}})

    def build(request_handler, chat_id, on_migrated=None):
        client = TelegramClient.__new__(TelegramClient)
        client._client = httpx.AsyncClient(
            transport=httpx.MockTransport(request_handler))
        client._base = "https://api.telegram.org/botTOKEN"
        client._chat_id = chat_id
        client._poll_timeout = 1
        client._offset = None
        client._on_chat_migrated = on_migrated
        return client

    env = tmp / "migrated.env"
    env.write_text(f"TELEGRAM_BOT_TOKEN=tok\nTELEGRAM_CHAT_ID={old}\nA=1\n")
    saved: list[str] = []

    def on_migrated(chat_id: str) -> None:
        saved.append(chat_id)
        config.persist_setting("TELEGRAM_CHAT_ID", chat_id, env)

    async def run() -> None:
        client = build(handler, old, on_migrated)
        message_id = await client.send_message("hello there")
        check("the message still arrives", message_id == 4242, str(message_id))
        check("the new id is adopted for this run", client._chat_id == new)
        check("the retry used the new id",
              seen == [("sendMessage", old), ("sendMessage", new)], str(seen))
        check("the new id is handed over once", saved == [new], str(saved))
        check("it reaches the file",
              f"TELEGRAM_CHAT_ID={new}\n" in env.read_text(), env.read_text())
        check("the token is untouched", "TELEGRAM_BOT_TOKEN=tok\n" in env.read_text())

        seen.clear()
        await client.send_message("and another")
        check("later sends go straight to the new id",
              seen == [("sendMessage", new)], str(seen))

        # Being told to migrate again on the retry means something is wrong;
        # better to fail than to chase it round forever.
        attempts: list[int] = []

        def always_migrating(request):
            attempts.append(1)
            return httpx.Response(400, json={
                "ok": False,
                "description": "Bad Request: group chat was upgraded to a supergroup chat",
                "parameters": {"migrate_to_chat_id": -999},
            })

        try:
            await build(always_migrating, "-1")._call(
                "sendMessage", json={"chat_id": "-1", "text": "x"})
            check("a repeating migration raises", False, "no error")
        except TelegramError:
            check("a repeating migration raises after one retry",
                  len(attempts) == 2, f"{len(attempts)} attempts")
        except RecursionError:
            check("a repeating migration raises", False, "recursed instead")

        # Saving is a bonus; failing to save must not cost the message.
        def explode(_chat_id):
            raise OSError("read-only file system")

        client = build(handler, old, explode)
        check("a save that fails still delivers the message",
              await client.send_message("hi") == 4242 and client._chat_id == new)

    asyncio.run(run())


def main() -> int:
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        check_persist(tmp)
        check_migration(tmp)
    print(f"{passed} checks passed, {len(failed)} failed")
    for failure in failed:
        print(f"  FAIL {failure}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
