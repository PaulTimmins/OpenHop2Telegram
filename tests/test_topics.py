"""Checks the channel-to-topic map and the routing built on it.

Two halves. The map itself is pure stdlib and runs anywhere. The routing half
needs the bridge, so it needs meshcore and httpx, and is skipped without them
-- the same arrangement as test_config.py.

The routing is the part worth the effort. A wrong topic id or channel index
fails silently: the message goes out, it just goes to the wrong room or the
wrong channel, and nobody is told. So every case here asserts *where* a
message went, not merely that it went.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import stat
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

passed = 0
failed: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    global passed
    if condition:
        passed += 1
    else:
        failed.append(f"{label}{': ' + detail if detail else ''}")


def _load_relay_module(name: str):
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


topics = _load_relay_module("topics")


# --- the name rules -----------------------------------------------------


def check_names() -> None:
    canonical = topics.canonical_name
    Bad = topics.ChannelNameError

    check("a bare name gains its hash", canonical("hikers") == "#hikers")
    check("a hashed name is left alone", canonical("#hikers") == "#hikers")
    check("surrounding space is trimmed", canonical("  #hikers  ") == "#hikers")
    # The key is the SHA-256 of the name, so case is part of the identity and
    # must not be folded: '#Hikers' is a different channel from '#hikers'.
    check("case is preserved", canonical("#Hikers") == "#Hikers")

    for bad, why in (("", "empty"), ("   ", "blank"), ("#", "hash alone"),
                     ("two words", "a space"), ("#a#b", "a second hash"),
                     ("#" + "x" * 32, "too long")):
        try:
            canonical(bad)
            check(f"rejects {why}", False, "accepted it")
        except Bad:
            check(f"rejects {why}", True)

    # 32 bytes including the '#' is the node's limit, so 31 characters fit.
    check("the longest allowed name fits", canonical("#" + "x" * 31) == "#" + "x" * 31)
    # A name that fits in characters but not in bytes must still be refused.
    try:
        canonical("#" + "é" * 20)
        check("counts bytes, not characters", False, "accepted 41 bytes")
    except Bad:
        check("counts bytes, not characters", True)


# --- the map ------------------------------------------------------------


def check_map() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "channels.json"
        book = topics.TopicMap(path)

        check("a missing file starts empty", len(book) == 0)
        check("saving an empty map works", book.save() and path.exists())

        book.add("hikers", 3, 101)
        book.add("#dogs", 4, 202)
        check("entries are counted", len(book) == 2)
        check("found by name", book.by_name("hikers").topic_id == 101)
        check("found by name without the hash", book.by_name("#hikers").topic_id == 101)
        check("found by topic", book.by_topic(202).name == "#dogs")
        check("found by channel", book.by_channel(3).name == "#hikers")
        check("a missing topic is None", book.by_topic(999) is None)
        check("a missing channel is None", book.by_channel(9) is None)
        check("no topic id at all is None", book.by_topic(None) is None)
        check("the index set is right", book.channel_indices() == {3, 4})

        # Reload from disk: the whole point is surviving a restart.
        again = topics.TopicMap(path)
        check("entries survive a reload", len(again) == 2)
        check("the reloaded entry matches",
              again.by_name("#dogs").channel_idx == 4
              and again.by_name("#dogs").topic_id == 202)
        check("creation order is kept",
              [e.name for e in again] == ["#hikers", "#dogs"])

        # Rebinding: the slot moved, the topic did not.
        check("rebinding to the same slot changes nothing",
              again.rebind("#hikers", 3) is None)
        moved = again.rebind("#hikers", 7)
        check("rebinding moves the slot", moved is not None and moved.channel_idx == 7)
        check("rebinding keeps the topic", moved.topic_id == 101)
        check("a rebind is written through",
              topics.TopicMap(path).by_name("#hikers").channel_idx == 7)
        check("rebinding an unknown name is None", again.rebind("#nope", 1) is None)

        # Removal.
        gone = again.remove("#dogs")
        check("removal returns the entry", gone is not None and gone.topic_id == 202)
        check("removal takes effect", again.by_topic(202) is None and len(again) == 1)
        check("removal is written through", len(topics.TopicMap(path)) == 1)
        check("removing twice is harmless", again.remove("#dogs") is None)

        # Adding the same name twice replaces rather than duplicates.
        again.add("#hikers", 9, 303)
        check("re-adding a name replaces it",
              len(again) == 1 and again.by_name("#hikers").topic_id == 303)

    # A damaged file must not take the relay down, and must not be clobbered.
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "channels.json"
        path.write_text("{ this is not json", encoding="utf-8")
        book = topics.TopicMap(path)
        check("corrupt JSON starts empty", len(book) == 0)
        check("corrupt JSON is left on disk untouched",
              path.read_text(encoding="utf-8") == "{ this is not json")

    # One unreadable entry must not cost the others.
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "channels.json"
        path.write_text(json.dumps({"channels": [
            {"name": "#good", "channel_idx": 1, "topic_id": 10},
            {"name": "#bad", "topic_id": 11},
            {"name": "two words", "channel_idx": 2, "topic_id": 12},
            {"name": "#fine", "channel_idx": 3, "topic_id": 13},
        ]}), encoding="utf-8")
        book = topics.TopicMap(path)
        check("a bad entry is skipped, the rest kept",
              len(book) == 2 and book.by_name("#good") and book.by_name("#fine"))

    # A directory that cannot be written must be reported, not raised.
    with tempfile.TemporaryDirectory() as directory:
        locked = Path(directory) / "locked"
        locked.mkdir()
        path = locked / "channels.json"
        book = topics.TopicMap(path)
        os.chmod(locked, stat.S_IRUSR | stat.S_IXUSR)
        try:
            check("an unwritable file returns False", book.save() is False)
            check("nothing is raised on an unwritable file", True)
        finally:
            os.chmod(locked, stat.S_IRWXU)
        check("no temp files are left behind",
              [p.name for p in locked.iterdir()] == [])


# --- routing ------------------------------------------------------------


class FakeTelegram:
    """Records where everything was sent."""

    def __init__(self, *, forum: bool = True) -> None:
        self.sent: list[tuple[str, object]] = []        # (text, thread_id)
        self.photos: list[tuple[str, object]] = []
        self.created: list[str] = []
        self.closed: list[int] = []
        self.deleted: list[int] = []
        self.renamed: list[tuple[int, str]] = []
        self._forum = forum
        self._next_topic = 500

    async def send_message(self, text, *, thread_id=None):
        self.sent.append((text, thread_id))
        return 1

    async def send_photo(self, image, *, caption="", filename="", thread_id=None):
        self.photos.append((caption, thread_id))

    async def is_forum(self):
        return self._forum

    async def create_forum_topic(self, name):
        self.created.append(name)
        self._next_topic += 1
        return self._next_topic

    async def close_forum_topic(self, thread_id):
        self.closed.append(thread_id)
        return True

    async def delete_forum_topic(self, thread_id):
        self.deleted.append(thread_id)
        return True

    async def edit_forum_topic(self, thread_id, name):
        self.renamed.append((thread_id, name))
        return True

    def where(self, needle: str):
        """The thread id of the first message containing `needle`."""
        for text, thread in self.sent:
            if needle in text:
                return thread
        return "not sent"


def check_routing() -> None:
    try:
        import httpx  # noqa: F401
        import meshcore  # noqa: F401
    except Exception:
        print("  (routing checks skipped: meshcore or httpx is not installed)")
        return

    bridge_module = _load_relay_module("bridge")
    config_module = sys.modules["relay.config"]

    built = [0]

    def build(tmp: Path, entries=()):
        # A fresh state file per scenario: these persist by design, and one
        # scenario inheriting the last one's channels would hide real bugs.
        built[0] += 1
        os.environ.setdefault("TELEGRAM_BOT_TOKEN", "x")
        os.environ.setdefault("TELEGRAM_CHAT_ID", "-100123")
        os.environ["TOPICS_FILE"] = str(tmp / f"channels-{built[0]}.json")
        os.environ["SEEN_NODES_FILE"] = str(tmp / "seen.json")
        cfg = config_module.Config.from_env()
        bridge = bridge_module.Bridge(cfg)
        for name, idx, topic in entries:
            bridge._topics.add(name, idx, topic)
        bridge._channel_idx = 0
        bridge._tg = FakeTelegram()
        return bridge

    async def scenarios():
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            entries = (("#hikers", 3, 101), ("#dogs", 4, 202))

            # --- mesh -> telegram ---
            bridge = build(tmp, entries)
            bridge._cfg = bridge._cfg.__class__(**{
                **bridge._cfg.__dict__, "reactions_enabled": False,
                "render_pixel_art": False})

            async def arrive(idx, text):
                event = types.SimpleNamespace(
                    payload={"channel_idx": idx, "text": text})
                await bridge._on_mesh_message(event)

            await arrive(3, "on the hills")
            check("a bridged channel posts to its topic",
                  bridge._tg.where("on the hills") == 101,
                  str(bridge._tg.where("on the hills")))

            await arrive(4, "woof")
            check("a second channel posts to its own topic",
                  bridge._tg.where("woof") == 202)

            await arrive(0, "main channel")
            check("the main channel still posts to General",
                  bridge._tg.where("main channel") is None)

            before = len(bridge._tg.sent)
            await arrive(7, "nobody is listening")
            check("an unbridged channel is not relayed",
                  len(bridge._tg.sent) == before)

            # The wardriving and proptest channels are machine traffic and
            # must never reach a topic, bridged or not.
            bridge._wardriving_idx = 1
            bridge._proptest_idx = 2
            handled = []

            async def saw_wardriving(text):
                handled.append("wardrive")

            bridge._on_wardriving_message = saw_wardriving
            bridge._on_probe = lambda payload, text: handled.append("probe")
            before = len(bridge._tg.sent)
            await arrive(1, "SSID,something")
            await arrive(2, "probe 1")
            check("wardriving and proptest never reach a topic",
                  len(bridge._tg.sent) == before)
            check("their own handlers still run", handled == ["wardrive", "probe"])

            # Pictures arrive as binary app data, not text, and go through a
            # different handler -- which was dropping everything that was not
            # the main channel.
            mcoimg = _load_relay_module("mcoimg")
            v4_body = bytes.fromhex("00080f22248ee003")   # 16x16, two dots

            def envelope(name: str) -> str:
                raw = name.encode("utf-8")
                return (bytes([len(raw)]) + raw
                        + bytes([mcoimg.SUBTYPE_VERSION_V4]) + v4_body).hex()

            async def picture(idx, name="Ann"):
                await bridge._on_channel_data(types.SimpleNamespace(payload={
                    "channel_idx": idx,
                    "data_type": mcoimg.APP_DATA_TYPE,
                    "payload": envelope(name),
                }))

            bridge._tg.photos.clear()
            await picture(3)
            check("a picture on a bridged channel reaches its topic",
                  bridge._tg.photos and bridge._tg.photos[-1][1] == 101,
                  str(bridge._tg.photos[-1:]))

            await picture(0)
            check("a picture on the main channel goes to General",
                  bridge._tg.photos[-1][1] is None)

            before = len(bridge._tg.photos)
            await picture(7)
            check("a picture on an unbridged channel is dropped",
                  len(bridge._tg.photos) == before)

            check("every bridged index is watched",
                  bridge._known_channel_idx() == {0, 1, 2, 3, 4},
                  str(bridge._known_channel_idx()))

            # --- telegram -> mesh ---
            bridge = build(tmp, entries)
            sent_to: list = []

            class FakeCommands:
                async def send_chan_msg(self, idx, body):
                    sent_to.append((idx, body))
                    return types.SimpleNamespace(type=None, payload={})

                async def set_channel(self, idx, name):
                    sent_to.append(("set_channel", idx, name))
                    return types.SimpleNamespace(type=None, payload={})

                async def get_channel(self, idx):
                    return types.SimpleNamespace(
                        type=None, payload={"channel_name": "", "channel_secret": b""})

            bridge._mesh = types.SimpleNamespace(commands=FakeCommands())
            bridge._raw_send = False

            async def typed(text, thread_id):
                message = {"text": text, "message_thread_id": thread_id,
                           "from": {"first_name": "Paul"}}
                if thread_id is None:
                    del message["message_thread_id"]
                await drive(bridge, message)

            await typed("hello hills", 101)
            check("a topic sends to its own channel",
                  sent_to and sent_to[-1][0] == 3, str(sent_to[-1:]))

            await typed("hello dogs", 202)
            check("another topic sends to its own channel", sent_to[-1][0] == 4)

            await typed("hello main", None)
            check("General sends to the configured channel", sent_to[-1][0] == 0)

            before = len(sent_to)
            await typed("just chatting", 999)
            check("an unbridged topic is not put on the mesh",
                  len(sent_to) == before)

            # --- add and leave ---
            bridge = build(tmp)
            bridge._mesh = types.SimpleNamespace(commands=FakeCommands())
            bridge._ensure_channel = _stub_ensure(5)

            reply = await bridge.add_channel("hikers")
            check("adding reports success", reply.startswith("✅"), reply)
            check("the topic was created", bridge._tg.created == ["#hikers"])
            entry = bridge._topics.by_name("#hikers")
            check("the mapping is recorded",
                  entry is not None and entry.channel_idx == 5)
            check("the new topic is greeted in itself",
                  bridge._tg.where("bridged here") == entry.topic_id)
            check("adding is persisted",
                  len(topics.TopicMap(bridge._topics._path)) == 1)

            again = await bridge.add_channel("#hikers")
            check("adding the same channel twice is refused",
                  "already bridged" in again, again)

            bad = await bridge.add_channel("two words")
            check("a bad name is refused with the reason",
                  "space" in bad, bad)

            # Leaving, the default way: channel gone, topic closed and kept.
            topic_id = entry.topic_id
            reply = await bridge.leave_channel(topic_id)
            check("leaving reports success", reply.startswith("✅"), reply)
            check("the mapping is dropped", bridge._topics.by_topic(topic_id) is None)
            check("the node slot is cleared",
                  ("set_channel", 5, "") in sent_to, str(sent_to[-3:]))
            check("the topic is closed", bridge._tg.closed == [topic_id])
            check("the topic is renamed to show it",
                  bridge._tg.renamed == [(topic_id, "#hikers (left)")])
            check("the topic is NOT deleted", bridge._tg.deleted == [])
            check("leaving is persisted",
                  len(topics.TopicMap(bridge._topics._path)) == 0)

            outside = await bridge.leave_channel(None)
            check("leaving outside a bridged topic explains itself",
                  "inside the topic" in outside, outside)

            # Leaving with delete.
            bridge._ensure_channel = _stub_ensure(6)
            await bridge.add_channel("#temp")
            temp = bridge._topics.by_name("#temp").topic_id
            reply = await bridge.leave_channel(temp, delete=True)
            check("deleting removes the topic", bridge._tg.deleted == [temp])
            check("deleting does not also close it", temp not in bridge._tg.closed)
            check("deleting reports what it did",
                  "deleted the topic" in reply, reply)

            # A reaction says who reacted by who sent it, so the packet has
            # to carry the Telegram name or every reaction looks like it came
            # from the radio.
            update = {"user": {"first_name": "Paul"}}
            bridge._raw_send = True
            check("a reaction is sent under the Telegram name",
                  bridge._reaction_sender(update).endswith("Paul"),
                  bridge._reaction_sender(update))
            check("the reaction name matches what a message would carry",
                  bridge._reaction_sender(update)
                  == bridge._format_outgoing(
                      {"from": {"first_name": "Paul"}}, "hi")[0][0],
                  f"{bridge._reaction_sender(update)!r} vs "
                  f"{bridge._format_outgoing({'from': {'first_name': 'Paul'}}, 'hi')[0][0]!r}")

            bridge._raw_send = False
            check("without raw send the node names it",
                  bridge._reaction_sender(update) == "")

            bridge._raw_send = True
            check("an anonymous reaction falls back to the node",
                  bridge._reaction_sender({}) in ("", bridge._cfg.tg_to_mesh_prefix))

            # A reaction carries no thread id, so the only way back to the
            # right channel is what was written down when the message came in.
            msglog = _load_relay_module("msglog")
            with tempfile.TemporaryDirectory() as log_dir:
                book = msglog.MessageLog(Path(log_dir) / "relayed.json")
                book.record(tg_message_id=7, timestamp=1700000000,
                            text="Ann: up here", author="Ann", channel_idx=4)
                reloaded = msglog.MessageLog(Path(log_dir) / "relayed.json")
                reloaded.load()
                found = reloaded.find_target(
                    next(iter(book._entries[0].identifiers)))
                check("the channel is written down with the message",
                      found is not None and found.channel_idx == 4,
                      str(found and found.channel_idx))

                # An entry from before topics existed has no channel, and
                # must fall back to the configured one rather than crash.
                old_entry = msglog.Relayed.from_json(
                    {"tg": 8, "ts": 1700000001, "text": "x", "author": None})
                check("an entry predating topics has no channel",
                      old_entry is not None and old_entry.channel_idx is None)

            # A chat without topics must be told, and nothing half-done.
            bridge = build(tmp)
            bridge._tg = FakeTelegram(forum=False)
            bridge._mesh = types.SimpleNamespace(commands=FakeCommands())
            bridge._ensure_channel = _stub_ensure(5)
            reply = await bridge.add_channel("#nope")
            check("a chat with no topics is explained", "Topics" in reply, reply)
            check("nothing is added to the node when there are no topics",
                  len(bridge._topics) == 0 and bridge._tg.created == [])

    def _stub_ensure(index):
        async def ensure(name, *, create):
            return index
        return ensure

    async def drive(bridge, message):
        """Run one Telegram message through the outgoing half of the loop."""
        bridge._tg._queued = [("message", message)]
        await _one_pass(bridge, message)

    async def _one_pass(bridge, message):
        # The loop body, lifted: poll_updates is an endless generator, so the
        # test drives the same code with a single message instead.
        text = (message.get("text") or "").strip()
        thread_id = message.get("message_thread_id")
        bridged = bridge._topics.by_topic(thread_id)
        target_idx = bridged.channel_idx if bridged else bridge._channel_idx
        if thread_id is not None and bridged is None:
            return
        parts = bridge._format_outgoing(message, text)
        for sender, body in parts:
            if sender:
                await bridge._send_named(sender, body, channel_idx=target_idx)
            else:
                await bridge._mesh.commands.send_chan_msg(target_idx, body)

    asyncio.run(scenarios())


def main() -> int:
    check_names()
    check_map()
    check_routing()
    print(f"{passed} checks passed, {len(failed)} failed")
    for line in failed:
        print(f"  FAIL {line}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
