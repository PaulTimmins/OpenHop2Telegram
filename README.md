# OpenHop ↔ Telegram Relay

Bridges an [OpenHop](https://github.com/openhop-dev) / MeshCore node and a Telegram
chat. Messages posted on a mesh channel (default: **General**) are relayed into a
Telegram chat, and replies in that Telegram chat are sent back out onto the same
mesh channel.

> **Heads up:** this was vibecoded — written with an AI assistant rather than by
> hand. It has since been run in earnest: it relays a live Telegram chat through
> real OpenHop hardware, and protocol details were checked against the installed
> `meshcore` library and upstream MeshCore firmware source rather than against
> documentation. What it does **not** have is an automated test suite — changes
> were verified by hand and against live on-air traffic. Verify it in your own
> setup.

It connects to the node as a **MeshCore companion client over TCP** — the same
protocol the phone/desktop companion apps use — so it can both read channel
content and originate outgoing channel messages. (The OpenHop repeater's HTTP
dashboard does not expose decrypted channel content, so the TCP companion path is
used instead.)

```
  mesh "General" channel  ──►  Telegram chat      (mesh_to_tg)
  Telegram chat reply     ──►  mesh "General"      (tg_to_mesh)
```

## Requirements

- Python 3.10+
- An OpenHop/MeshCore node reachable over TCP with the **companion server**
  enabled, and joined to the channel you want to relay.
- A Telegram bot token (from [@BotFather](https://t.me/BotFather)) and the target
  chat ID.

## Setup

```bash
cd openhop-telegram-relay
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# then edit .env with your host/port, channel, bot token and chat id
```

## Configuration

All configuration is via environment variables (or a `.env` file). See
[.env.example](.env.example) for the full list. Key ones:

| Variable | Meaning | Default |
| --- | --- | --- |
| `OPENHOP_HOST` / `OPENHOP_PORT` | MeshCore TCP companion address | `127.0.0.1` / `4000` |
| `MESH_CHANNEL_NAME` | Channel to relay, resolved by name | `General` |
| `MESH_CHANNEL_INDEX` | Fallback index if the name can't be resolved | `0` |
| `PATH_HASH_BYTES` | Mesh path hash width (`1`–`4`), written to the radio | `2` |
| `SET_PATH_HASH_MODE` | Apply that width to the node on connect | `true` |
| `TELEGRAM_BOT_TOKEN` | Bot token from @BotFather | — |
| `TELEGRAM_CHAT_ID` | Target chat/group/channel id | — |
| `RELAY_DIRECTION` | `both`, `mesh_to_tg`, or `tg_to_mesh` | `both` |
| `MESH_SENDER_MODE` | Whose name fronts a relayed message: `telegram` or `node` | `telegram` |
| `MESH_MAX_CHARS` | Characters per mesh transmission; longer messages split | `140` |
| `MESH_MAX_PARTS` / `MESH_PART_DELAY` | Cap on parts per message, and spacing | `4` / `3` |
| `RELAY_NAME` | This relay's name in its own status messages | hostname |
| `NOTIFY_NEW_NODES` | Alert when a node is seen for the first time | `true` |
| `NOTIFY_NODE_TYPES` | Which node types to alert on | `all` |
| `SEEN_NODES_FILE` | Where already-announced nodes are remembered | `seen_nodes.json` |
| `NODE_POLL_INTERVAL` | Contact-list diff interval for new-node alerts; `0` off | `300` |
| `WARDRIVING_ENABLED` | Watch a channel for wardrivers | `true` |
| `WARDRIVING_CHANNEL` | Channel to watch | `wardriving` |
| `WARDRIVING_QUIET_SECONDS` | Only alert after this much silence from them | `3600` |
| `SEND_LOCATION_PINS` | Follow located alerts with a Telegram map pin | `true` |
| `PUBLISH_COMMANDS` | Register the command list with Telegram on startup | `true` |
| `ADVERT_COOLDOWN` | Seconds before `/advert` will transmit again | `60` |
| `TIMESYNC_HOST` / `TIMESYNC_PORT` | Endpoint the maintenance scripts use | falls back to `OPENHOP_*` |
| `RECONNECT_MIN_DELAY` / `RECONNECT_MAX_DELAY` | Reconnect backoff bounds (seconds) | `5` / `300` |
| `HEALTHCHECK_INTERVAL` | Liveness probe + keepalive interval; `0` disables | `45` |
| `NOTIFY_CONNECTION_EVENTS` | Tell the chat when the link drops/returns | `true` |
| `PROPTEST_ENABLED` | Beacon probes and measure link reliability | `false` |
| `PROPTEST_CHANNEL` / `PROPTEST_INTERVAL` | Probe channel, and seconds between probes | `tgmeshtest` / `300` |
| `PROPTEST_ID` / `PROPTEST_LOG` | Name in probes, and where receipts are logged | hostname / `proptest.csv` |
| `COMMANDS_ENABLED` / `METRICS_CSV` | Chat commands, and the log `/battery` reads | `true` / `metrics.csv` |

### Getting the chat ID

Create the group, add your bot to it, send `/start@YourBotName` in the group,
then run:

```bash
python3 scripts/get_chat_id.py
```

It reads the token from `.env` (or `TELEGRAM_BOT_TOKEN`, or a command-line
argument) and prints every chat the bot can see, with ids and types. Put the id
you want in `TELEGRAM_CHAT_ID`.

Three things that trip people up:

- **Send a command, not a greeting.** Bots have privacy mode on by default, so
  they only receive commands, @mentions and replies — plain group chatter is
  invisible and `getUpdates` will look empty. `/start@YourBotName` always
  arrives. (The relay ignores messages starting with `/`, so it won't be
  forwarded to the mesh.)
- **Use a group, not a broadcast channel.** Channels emit `channel_post`
  updates; this relay only subscribes to `message`, so Telegram → mesh would
  never fire.
- **Stop the relay first.** Telegram permits only one `getUpdates` consumer per
  bot, so the script and a running relay would compete for updates.

Group ids are negative, and supergroup ids start with `-100`.

A basic group becomes a supergroup the moment it needs a feature only
supergroups have — promoting a bot to administrator can do it — and **its id
changes when that happens**. Every call then fails with a 400, which used to
mean a dead relay until somebody went looking for the new id by hand.

It no longer does. Telegram returns the new id in the body of that first
failure, so the relay takes it, retries the call that failed, and writes the
new value into `.env` so the next restart already knows it:

```
WARNING relay.telegram: The chat became a supergroup: id -12345 is now -1001999888777
INFO    relay.bridge: Saved the new chat id to /opt/openhop-telegram-relay/.env
```

Only that one line of `.env` is rewritten — comments, order, spacing, line
endings and the file's permissions all stay as they were. If there is nothing
to write to, or the file is read-only, the relay says so and carries on with
the new id for that run.

## Run

```bash
python -m relay
```

Each relay posts a status line to the chat whenever it connects:

```
✅ Relay online — magicmirror
  channel "Public" ↔ this chat (both)
  tracking 8 node(s); you'll get an alert when a new one appears
  wardrivers: watching "wardriving"
  propagation: beaconing "tgmeshtest" every 5m
```

`RELAY_NAME` sets the name (default: the hostname). It matters when several
relays report into one chat, since otherwise nothing tells them apart — the
reconnect and lost-node notices carry it too.

Run it under a process manager to keep it alive (see below). The MeshCore client
is started with auto-reconnect enabled.

## Run as a systemd service (Linux)

A unit file is included: [openhop-telegram-relay.service](openhop-telegram-relay.service).
It assumes the project lives at `/opt/openhop-telegram-relay` and runs as a
dedicated `openhop` user — edit `User`, `Group`, `WorkingDirectory`,
`EnvironmentFile`, and `ExecStart` if your paths differ.

```bash
# create a service user (optional) and place the project
sudo useradd --system --home /opt/openhop-telegram-relay --shell /usr/sbin/nologin openhop
sudo git clone https://github.com/PaulTimmins/OpenHop2Telegram.git /opt/openhop-telegram-relay
sudo python3 -m venv /opt/openhop-telegram-relay/.venv
sudo /opt/openhop-telegram-relay/.venv/bin/pip install -r /opt/openhop-telegram-relay/requirements.txt
sudo chown -R openhop:openhop /opt/openhop-telegram-relay

# install and start the service
sudo cp /opt/openhop-telegram-relay/openhop-telegram-relay.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now openhop-telegram-relay
```

Manage and inspect it:

```bash
systemctl status openhop-telegram-relay
journalctl -u openhop-telegram-relay -f
```

`.env` is loaded both by systemd (`EnvironmentFile=`) and by the app, so the same
file works whether you run it as a service or by hand. Keep it readable only by
the service user, since it holds the bot token:

```bash
sudo chmod 600 /opt/openhop-telegram-relay/.env
```

> On macOS there is no systemd — use a `launchd` plist (or just run `python -m relay`
> in a `tmux`/`screen` session) instead.

## Updating

```bash
cd /opt/openhop-telegram-relay && sudo -u openhop git pull && sudo -u openhop .venv/bin/pip install -qr requirements.txt --upgrade && sudo systemctl restart openhop-telegram-relay
```

Then watch it come back:

```bash
journalctl -u openhop-telegram-relay -f
```

Nothing the relay owns at runtime is tracked by git — `.env`, `seen_nodes.json`,
`wardrivers.json`, `relayed.json`, `time_sync.json`, the CSVs and `.venv/` are
all ignored — so a pull cannot overwrite your config or lose your state. New
settings arrive in `.env.example` with defaults that keep the old behaviour, so
`.env` only needs touching when you want to change something.

The dependency upgrade is not optional busywork: some features need a newer
`meshcore` than the one pinned in `requirements.txt`, and skipping it makes
them quietly do nothing rather than fail loudly.

To see what is actually running, which is the first question worth asking when
a feature seems absent:

```bash
sudo -u openhop git -C /opt/openhop-telegram-relay log --oneline -1
```

### If the unit files changed

`openhop-telegram-relay.service` and the timesync units are tracked, but the
copies systemd reads live in `/etc`. A pull does not update those:

```bash
sudo cp /opt/openhop-telegram-relay/openhop-*.{service,timer} /etc/systemd/system/ && sudo systemctl daemon-reload
```

### If git says it is not a repository

Installs made before this section used `cp -r`, which leaves no way to update.
Convert it in place, once. Because every runtime file is ignored, this adopts
the directory rather than replacing it:

```bash
cd /opt/openhop-telegram-relay && sudo -u openhop git init -q && sudo -u openhop git symbolic-ref HEAD refs/heads/main && sudo -u openhop git remote add origin https://github.com/PaulTimmins/OpenHop2Telegram.git && sudo -u openhop git fetch -q origin && sudo -u openhop git reset -q origin/main && sudo -u openhop git branch -q --set-upstream-to=origin/main
```

The branch name is forced rather than left to `init.defaultBranch`, and the
upstream is set explicitly — without those two, a later `git pull` fails with
"no tracking information" on a freshly initialised repository.

That sets the branch without touching a single file, so `git status` now shows
exactly how your copy differs from the repo — an old copy will list most of
`relay/` as modified or deleted, which is just the update you have not taken
yet:

```bash
sudo -u openhop git -C /opt/openhop-telegram-relay status --short
```

Look before you leap. **If you edited `openhop-telegram-relay.service` in
place** — the install above tells you to, when your paths differ — it appears
here and the next step discards your version. That is usually harmless, since
systemd reads the copy in `/etc`, but do not re-copy the unit to `/etc`
afterwards without editing it again.

When you are happy to discard those differences, take the repo's version:

```bash
sudo -u openhop git -C /opt/openhop-telegram-relay checkout -- .
```

Then restart, and from now on the normal update above works:

```bash
sudo -u openhop /opt/openhop-telegram-relay/.venv/bin/pip install -qr /opt/openhop-telegram-relay/requirements.txt --upgrade && sudo systemctl restart openhop-telegram-relay
```

## Chat commands

Answered in the configured chat:

| Command | Does |
| --- | --- |
| `/nodes [filter]` | Known nodes, most recently heard first. Filter by name or type (`/nodes rep`). |
| `/battery [node] [days]` | Battery trend from the metrics log (`/battery rogue 3`). |
| `/telemetry <node>` | Ask a node for a live status + telemetry reading. |
| `/ping <node>` | Whether it answers, how long it took, and how it's routed. |
| `/traceroute <node>` | The route there, hop by hop with per-hop SNR. `/trace` also works. |
| `/advert [local]` | Transmit an advert — flooded by default, `local` for zero-hop. |
| `/proptest [hours]` | Probe delivery from each relay over time. `/prop` also works. |
| `/newchannel <#name>` | Add a hashtag channel and give it a Telegram topic of its own. |
| `/leavechat [delete]` | Typed *in* a topic: stop bridging that channel. |
| `/channels` | Which channels are bridged to which topics. |
| `/help` | The list above. |

`/battery` sends a plotted PNG when `matplotlib` is installed, and a unicode
sparkline with min/max/change when it isn't — so it works either way:

```bash
pip install matplotlib     # optional
```

It reads `METRICS_CSV`, which must point at the same file the clock checker
writes with `--metrics`, or there will be nothing to plot. Rows with a blank
battery are skipped rather than plotted as zero, since a gap means the node
didn't answer, not that it went flat.

`/telemetry` takes the node's admin password from `TIME_SYNC_CONFIG` (the clock
checker's node list) when there is one. **With no password configured it logs in
as a guest with a blank one** and reports whatever the node is willing to share —
a refused login never stops the reading, and the reply is tagged `[admin]`,
`[guest]` or `[no login]` so it's clear which you got.

`/ping` reports reachability, round-trip time, and whether the node is reached
directly, over a stored route, or by flood. It doesn't log in at all.

`/traceroute` sends a trace along the node's stored route and reports each hop
with the SNR it heard. Hops are sized by `PATH_HASH_BYTES` — see
[Path hash width](#path-hash-width) — and that same width is used for every key
prefix shown, so a hop in a trace can be matched against a node in `/nodes`:

```
🛣 PaulHouse Repeater (ceac)
  1. 23cf  SNR 6.5
  2. 45ab  SNR 4.0
  3. (us)  SNR 9.25
```

A route already stored on the node is always split using the width that
contact's own record reports — splitting it at any other width would produce
nonsense hops — and the trace flags are set to match, so the node uses the same
size.

**A route learned before you changed `PATH_HASH_BYTES` is still at the old
width.** It works, but its hops are the old size, so a trace shows e.g. `ce`
rather than `abcd`. The trace says so and re-learning fixes it:

```
/traceroute RogueOne refresh
```

That forgets the stored route (`reset_path`), re-discovers it, and traces the
new one — all in the one command. `rediscover` and `relearn` work too.

## Several channels, one chat

A mesh channel can have a Telegram **topic** of its own. Messages heard on
that channel land in its topic; anything typed in the topic goes out on that
channel and nowhere else.

Three kinds of traffic stay out of it:

- **The configured channel** (`MESH_CHANNEL_NAME`) keeps posting to the
  chat's General topic, exactly as before. Nothing about an existing install
  changes when topics are switched on.
- **Wardriving and propagation testing** are machine channels. They already
  have handlers that summarise rather than relay, and they never get a topic.
- **Unbridged topics.** A topic you made yourself is left alone — the relay
  won't read from it or post to it.

### One-time setup

Topics are a supergroup feature and a bot can't turn them on for you:

1. In the group: **Settings → Topics**, switch it on.
2. In the bot's admin rights, give it **Manage topics**.

`/newchannel` says so plainly if either is missing, and adds nothing to the
node until both are in place — a channel on the radio with no topic is
invisible, so it isn't worth creating.

### Adding one

```
/newchannel #hikers
```

That finds or creates `#hikers` on the node, makes a topic with the same
name, and writes the pair into `TOPICS_FILE`. A hashtag channel's key is the
SHA-256 of its name including the `#`, so anyone who adds the same name is on
the same channel with no secret to exchange. That also means the name is not
cosmetic: `#hikers` and `#Hikers` are two different channels, and the relay
never changes the case you typed.

It is **not private**. Anyone in range who adds the same name hears
everything on it.

### Leaving one

```
/leavechat
```

Typed in the topic you want to leave. The channel is cleared from the node,
the pair is forgotten, and the topic is renamed `#hikers (left)` and closed —
so the history stays readable and nothing new arrives. `/leavechat delete`
removes the topic and everything in it instead, which Telegram cannot undo.

The map is dropped before anything else happens, so even if clearing the node
slot or closing the topic fails, no more traffic crosses in either direction.
That is the part that was actually asked for; the rest is tidying, and the
reply says which bits worked.

### What the slot numbers are for

A channel lives in a numbered slot on the radio, and slots move — a node
reflashed, or a channel added by hand, shuffles them. Only the name and the
topic are written down; the slot is looked up by name at every startup and
quietly corrected when it has moved. A stale number would otherwise mean
relaying a stranger's channel into your topic.

If a bridged channel has gone from the node entirely, the relay says so in
the log and leaves its topic quiet rather than guessing at a replacement.

Each channel also has its own encryption key, read on first use. Sending to a
channel with the wrong key doesn't fail loudly — the packet goes out and
nobody can read it — so the keys are never shared between channels.

## Device provisioning

Almost everything here *reads* from the companion node. Two things are written
to it, both on every connect, both idempotent.

The first is the node's own **clock**. A companion that no client app has ever
been paired with can come up with its clock unset, and nothing in this project
used to notice — it would happily run against a node sitting at epoch 0. That
matters because the node stamps packets from its own clock, not from yours:
channel messages sent on the fallback (non-raw) path, logins, and the admin
CLI commands `sync_node_time.py` depends on. `scripts/sync_node_time.py` does
it too, which closes an odd gap — it polices every remote clock in the mesh
and never once looked at the clock it measures them all against.

```ini
SET_DEVICE_CLOCK=true        # read the node's clock, reset it if it has drifted
DEVICE_CLOCK_TOLERANCE=5     # seconds of disagreement tolerated
```

It costs no airtime and is invisible to the rest of the mesh. Unlike a remote
node, the companion accepts a clock that moves backwards, so this corrects in
both directions. The value is read back afterwards: a node that accepts the
command and ignores it is reported rather than treated as provisioned. Under
`--dry-run` the drift is reported and nothing is changed.

The read-only tools — `list_nodes.py`, `watch_events.py` — deliberately don't
provision anything. A diagnostic shouldn't change what you're diagnosing.

Name, coordinates and radio parameters are **not** set. Those are visible to
every node that hears an advert, and silently overwriting one you set by hand
would be worse than leaving it alone.

The second is the path hash width, below.

## Path hash width

`PATH_HASH_BYTES` (default `2`) is your mesh's path hash width, and it is
**written to the radio** on every connect — not just used locally. The width the
node is set to is what goes into **adverts**, contact records and messages, so
setting it here means every relay agrees without visiting each radio.

Valid values are **1, 2, 3 or 4**. The node stores it as a two-bit mode where
the width is `mode + 1`, so 2 bytes is mode 1. (Trace flags encode the same idea
as `1 << s`, a different scheme — the two are converted separately, which is why
`8` isn't offered here even though a trace could express it.)

The value is read back after writing, and the result appears in the startup
status in the chat as well as the log — a node that accepts the command but
keeps its old width is reported rather than assumed:

```
Set the node to 2 byte path hashes (mode 1, was 0)
```

```
✅ Relay online — klefki
  path hashes: 2 byte(s) (mode 1)
```

If the node doesn't take it you get a warning in the chat instead, because
everything the *node* generates — adverts and route discovery among them — uses
its width, not the configured one. Firmware builds those with
`sendFlood(pkt, delay, _prefs.path_hash_mode + 1)`, so a node still on mode 0
floods at 1 byte however this is set.

`SET_PATH_HASH_MODE=false` leaves the node's own setting alone and uses the
value only for traces and display. If there's no stored route — a flood contact — it asks
the mesh to discover one and tells you what it found, so a second
`/traceroute` can then measure it.

`/telemetry`, `/ping` and `/traceroute` all cost airtime: they query the node
there and then. They resolve a name or key prefix and never pick a key marked
superseded.

A reply too long for one Telegram message is **split across several**, at line
boundaries, rather than cut short — a node list or a trace is only useful whole.
The same applies to a `/battery` caption: captions have a much smaller limit than
messages, so the overflow follows the photo as ordinary messages.

Commands are handled instead of being relayed, so they never reach the mesh. An
**unrecognised** command is left alone entirely, in case another bot in the group
owns it. Anyone who can post in the chat can run these; set
`COMMANDS_ENABLED=false` to turn them off.

### Autocomplete registers itself

The command list is **pushed to Telegram on startup**, so BotFather never needs
updating by hand and autocomplete can't drift from the code. `/help`, the
dispatcher and the published list all come from one registry in
[relay/commands.py](relay/commands.py) — adding a command there is the only
edit needed.

Aliases (`/trace`, `/prop`) and `/start` work but aren't published: Telegram
already shows `/start` for every bot, and duplicates only clutter the menu.

Registration failing is harmless — the commands still work when typed — and
`PUBLISH_COMMANDS=false` disables it if you'd rather curate the menu yourself.

### /advert

Transmits an advert on demand, which is what you want after moving an antenna
or bringing a node up, rather than waiting for its own schedule:

```
/advert          # flood — reaches the whole mesh
/advert local    # zero-hop — direct neighbours only
```

A flood advert is the noisiest thing this bot can do, so `ADVERT_COOLDOWN`
(default 60s) guards against a double tap; it tells you how long is left rather
than silently ignoring the second one. A failed advert doesn't consume the
cooldown.

## Who a relayed message comes from

By default a message from Telegram arrives on the mesh under the **sender's
Telegram name**:

```
[tg] Paul: heading out, back in an hour
```

That is not how the companion protocol normally works. Its channel-send
command carries a channel index, a timestamp and text — there is no sender
field, so the radio labels the message with its own advert name and you get
`PaulHouse: [tg] Paul: ...` instead. Nothing a client sends can change that.

What makes the first form possible is `CMD_SEND_RAW_PACKET`: hand the node a
finished on-air packet and it transmits it verbatim. The relay builds the
encrypted channel packet itself, with the name it wants on it, and injects
that. On connect it checks whether the node has the command — by sending it
with an empty payload, which transmits nothing and simply gets told off — and
also needs to read the channel's key and have a path hash width a packet can
carry (1–3 bytes; 4 is reserved on the wire). If any of that doesn't hold it
goes back to letting the radio name the message, and the startup status says
which you got:

```
  outgoing: sent under the Telegram sender's name
  outgoing: under the radio's name — this node can't send a packet we built
```

Set `MESH_SENDER_MODE=node` to always let the radio name it. Set
`TG_TO_MESH_PREFIX=` (empty) to drop the `[tg]` marker and send as plain
`Paul: ...`.

Two consequences of "verbatim" worth knowing, both handled:

- The node applies **no flood scope** to a packet it didn't build, so the
  relay reads the node's default scope on connect and applies it itself.
  Without that, a scoped mesh would drop everything this relay sent.
- The node suppresses the echo of a message **it** composed, by remembering
  the packet hash before transmitting. A packet handed to it finished was
  never registered that way, so the relay remembers its own lines for five
  minutes and won't post one back into the chat if it comes round again.

The alternative — renaming the radio around each send — was considered and
rejected: `set_advert_name` persists to the node's config on every call, and
between the two renames any scheduled advert would introduce your repeater to
the whole mesh under the wrong name.

## Telegram → mesh splitting

A message longer than `MESH_MAX_CHARS` is **split across several
transmissions**, on word boundaries, each carrying the sender and an `(n/m)`
marker. Under `MESH_SENDER_MODE=telegram` the limit is also capped at the
firmware's own 160-**byte** line limit, and the split is measured in UTF-8
bytes so a message of multi-byte characters is broken in the right places
rather than refused:

```
[tg] Ann (1/3): the first part of what she said
[tg] Ann (2/3): the middle of it
[tg] Ann (3/3): and the end
```

Parts go out `MESH_PART_DELAY` seconds apart so they don't hog the channel or
collide with each other. `MESH_MAX_PARTS` caps how many transmissions one
message may become — beyond that it isn't sent, and **the sender is told in
Telegram** rather than the tail quietly vanishing.

## Diagnosing what a node is actually sending

`scripts/watch_events.py` prints the node's channel table and then every event
it emits, subscribing to *all* event types rather than the few the relay
handles — so a message arriving under an unexpected type or channel index shows
up instead of being silently unhandled:

```bash
sudo -u openhop python3 scripts/watch_events.py --port 5002
```

```
Channels on this node:
  index 0: 'Public'  (hash a3)
  index 1: 'wardriving'  (hash 7f)
  index 2: '#tgmeshtest'  (hash c1)

[13:22:04] channel_message: channel_idx=2, text='TGP|magicmirror|148|…', SNR=11.75, path_len=1
```

That answers directly whether a message reached the node, on which index, and
whether the index matches the channel you expect.

**OpenHop's companion server accepts one client per endpoint.** Pointing this at
the port the relay is using gets it dropped immediately with
`disconnected: tcp_disconnect` — it warns when it can tell that's about to
happen. Either give it a spare endpoint (`--port 5002`) or take the relay's
turn:

```bash
sudo -u openhop python3 scripts/watch_events.py --pause
```

`--pause` uses the same handshake as the clock checker: the relay drops its
session, the watcher runs, and the relay reconnects on its own afterwards.

## Propagation testing

Measures **how reliably your relays hear each other**, continuously, so you can
tell a marginal link from a dead one and see the effect of moving an antenna.

Each relay beacons a small probe on a dedicated channel on its own schedule, and
every relay logs the probes it hears. `/proptest` turns that log into delivery
rates.

### What the number actually means

It is **one direction of one link**: the share of a peer's transmissions that
reached *this* relay. A peer at 40% is not necessarily transmitting badly — this
relay may simply be hearing it badly, and those need different fixes.

To tell them apart, run `/proptest` on more than one relay:

| Symptom | Reading |
| --- | --- |
| A is poor on every other relay | A's transmit, or its siting |
| Everyone is poor on relay B only | B's receive, or its siting |
| A↔B poor, both fine elsewhere | that particular path |

### Setting it up

**Off by default**, because unlike everything else here it transmits on a
schedule. On each relay:

```bash
PROPTEST_ENABLED=true
PROPTEST_CHANNEL=tgmeshtest
PROPTEST_INTERVAL=300
PROPTEST_ID=            # blank = hostname; set it if hostnames are unhelpful
PROPTEST_SCOPE=         # blank = the node's own scope; see below
```

### Scope

`PROPTEST_SCOPE` controls how far probes are allowed to flood:

| Value | Effect |
| --- | --- |
| blank | leave the node's own scope alone — the default |
| `eastsidemesh` | scope probes to `#eastsidemesh` |
| `*`, `unscoped`, `none`, `off` | force probes out unscoped |

Scope is a **mode on the node**, not a field on a packet, so the beacon sets
it, transmits, and puts it straight back. Every other transmission takes the
same lock, so nothing can slip out mid-window wearing the beacon's scope, and
the restore runs even if the send fails.

Leaving it blank means a mesh that manages scope elsewhere isn't second-guessed.
If the node refuses the scope the probe still goes out — under whatever scope
the node was already using — and says so in the log rather than being dropped.

Scoping probes measures reachability *within* that scope, which is usually what
you want when comparing relays inside one region. Unscoped probes measure the
whole mesh and cost correspondingly more airtime.

Then restart. Probes begin shortly after connect, and figures become meaningful
once each peer has a few hours logged — a single sighting reads as 1/1, i.e.
100%.

### The channel

Created automatically in the first free slot if the node doesn't have it. A
hashtag channel's key is **derived from its name** — `SHA-256("#tgmeshtest")`,
first 16 bytes — so every relay that creates it independently arrives at the
same key and **no secret is ever copied between them**. That is the whole reason
for using a hashtag channel here.

It is written `#tgmeshtest` even if you configure `tgmeshtest`, because only the
`#` spelling yields the interoperable key; matching accepts either spelling.
An existing channel is never overwritten, and with every slot full it reports
that and stays off. `PROPTEST_CREATE_CHANNEL=false` to add it by hand instead.

### Reading the output

```
📶 Probe delivery, last 24h

HillRelay
  ██████████ 100%  (12/12)
  last 4m ago  SNR +8.0

FarRelay
  ███░░░░░░░ 33%  (4/12)
  last 21m ago  SNR -4.5
```

`(4/12)` is heard over expected. Expected comes from the span covered and **the
sender's own interval, carried in each probe** — not from sequence numbers,
because a relay that reboots restarts its counter and the gap would read as
loss. `/proptest 6` narrows the window to 6 hours.

With nothing logged yet it reports live state instead, which says which half is
failing:

```
No probes heard in the last 24h.

This relay: id 'klefki', channel 'tgmeshtest' (index 2)
  enabled: True   beaconing: True
  probes sent this session: 3   heard: 0
  other traffic on that channel: 1   own beacons echoed back: 0
```

### The probe format

Sent as:

```
TGP|<origin>|<seq>|<sent_epoch>|<interval>
TGP|magicmirror|148|1790011252|300
```

It arrives with the **transmitting node's advert name prepended** — channel
messages carry no sender key, so that prefix is how identity travels:

```
PaulTelegram: TGP|magicmirror|148|1790011252|300
```

Both names are kept: `origin` is the relay's `PROPTEST_ID`, the prefix is the
radio's advert name, and they often differ. Trailing fields are ignored, so a
newer relay can extend the format without older ones rejecting its probes.

### The log

`PROPTEST_LOG` (default `proptest.csv`), one row per probe **heard** — the
relay's own beacons aren't logged, since whether they landed is only visible in
*other* relays' logs:

| Column | Meaning |
| --- | --- |
| `heard_epoch` | when we received it |
| `origin` | the sending relay's `PROPTEST_ID` |
| `seq` | sender's counter, for spotting duplicates and reboots |
| `sent_epoch` | when the sender stamped it — compare for delay |
| `interval` | the sender's beacon period, used to compute "expected" |
| `snr` / `path_len` | signal quality and hop count for that reception |

The file is created with its header at startup, so its existence confirms the
feature is running rather than only appearing after a first reception.

```bash
column -s, -t /opt/openhop-telegram-relay/proptest.csv | tail
```

Nothing prunes it. At 5-minute intervals that's 1–2k rows a day; fine for a long
time, but rotate it eventually.

### When it shows nothing

In order:

1. **`wc -l proptest.csv`** — 1 means header only, nothing heard yet.
2. **`/proptest`** — the live block above tells you whether this relay is
   beaconing, and whether *anything* has arrived on that channel. Traffic
   arriving but no probes means the receive path works and the senders are the
   question.
3. **Is more than one relay enabled?** With one beaconing relay there is
   nothing to hear.
4. **Watch the wire:**

   ```bash
   sudo -u openhop python3 scripts/watch_events.py --pause
   ```

   Look for `channel_message` with a `channel_idx` matching the channel table it
   prints. `--pause` matters: OpenHop accepts **one companion client per
   endpoint**, so a watcher on the relay's port is dropped instantly.
5. **Check the channel keys agree.** The table shows a `hash` per channel; it
   must match across relays. A channel created as `tgmeshtest` rather than
   `#tgmeshtest` has a different key and will hear nobody.

> Airtime: one probe per relay per interval, forever, on a shared channel. Five
> minutes across a handful of relays is modest; don't shorten it without
> considering who else is listening.

## Reconnection

The relay reconnects on its own and **retries indefinitely**, backing off from
`RECONNECT_MIN_DELAY` up to `RECONNECT_MAX_DELAY`. Restarting or reconfiguring
the OpenHop node, or a network blip, no longer needs a manual restart here.

This is deliberately not left to the `meshcore` library: its own auto-reconnect
makes only `max_reconnect_attempts` tries (default **3**) one second apart, then
emits `DISCONNECTED` with `max_attempts_exceeded` and stops trying for good. Any
outage longer than a few seconds — exactly what a config change on the node
looks like — left the relay silently dead until restarted.

Two things also guard against the failure being invisible:

- **A liveness probe.** Every `HEALTHCHECK_INTERVAL` seconds the node is asked
  for its time. A TCP session can stay open while the node stops answering, so
  waiting for a socket error isn't enough to notice a stall.
- **Chat notifications.** You get `⚠️ Lost the mesh node …` once per outage (not
  once per retry) and `✅ Reconnected to the mesh node.` when it recovers. Set
  `NOTIFY_CONNECTION_EVENTS=false` to keep it to the logs.

Telegram polling is independent of the mesh session, so it keeps running through
an outage. A message sent while the node is down is answered with
`⚠️ Not sent — the mesh node is offline right now.` rather than vanishing.

## Node clock checking

`scripts/sync_node_time.py` asks each configured node for its clock and, where
you've allowed it, corrects it. It's a separate one-shot script meant to run on a
schedule, not part of the relay daemon.

```bash
cp time_sync.example.json time_sync.json   # then edit: names, passwords
chmod 600 time_sync.json                   # it holds admin passwords
python3 scripts/sync_node_time.py --dry-run
```

```json
{
  "tolerance_seconds": 120,
  "nodes": [
    { "name": "Hilltop Repeater",   "password": "…", "set_time": true },
    { "name": "Valley Room Server", "password": "…", "set_time": false }
  ]
}
```

Each node needs its advertised name (or a `pubkey` prefix) and its admin
password — reading the clock over the mesh requires a login. `set_time` is what
"configured for this node" means: `true` lets the script push the correct time,
`false` reports drift and changes nothing. Identify nodes with:

```bash
python3 scripts/sync_node_time.py --dry-run   # reports each configured node
```

Flags: `--dry-run` (never write), `--notify` (post a summary to Telegram),
`--quiet-when-ok` (with `--notify`, only speak up when something needs
attention), `--config` (alternate path). Exit status is `0` when every node is
within tolerance or was corrected and `1` otherwise, so a timer can alert on it.

Output looks like:

```
✅ Hilltop Repeater (+12s)
🕑 Valley Room Server (-3600s) — OK - clock set: 14:23 - 12/3/2025 UTC
⚠️ Ridge Repeater (+900s) — running 900s ahead; firmware refuses to set a clock backwards, so this needs a power cycle at the node
```

### One bad line doesn't cost you the run

This runs on a timer, so a typo that stopped everything would mean hours of no
checks for the nodes that were fine. It carries on instead, and says what it
skipped:

- **A node the radio can't reach** — a name that matches no contact, or a key
  prefix nothing matches — is reported as `❔` and the remaining nodes are
  still checked. See below: this one doesn't fail the run.
- **An entry that can't be read at all** (no `name` and no `pubkey`, or not an
  object) is reported as a failure against `node #3` and the rest are loaded.
- **A name in the `pubkey` field** — `"pubkey": "RogueThree"` — is read as a
  name, since a key is hex by definition and that's the only other thing it
  can be. It warns, because the file still wants fixing.
- **A setting that isn't a number** falls back to its default and is reported,
  rather than ending the run with a traceback.
- **A trailing comma** before a `]` or `}` is tolerated with a warning naming
  the line. JSON doesn't allow one and few editors flag it. Commas inside
  strings are left alone and the result is re-parsed by the real parser, so
  nothing that isn't JSON gets through.

Anything skipped shows in the summary and in the `--notify` message — so a
timer still alerts, it just alerts about one node instead of about nothing
having run. What stays fatal is a file that can't be understood at all:
broken JSON, or `nodes` that isn't a list.

### When the radio has lost its contacts

A radio that was reflashed, or whose storage failed, comes back knowing
nothing. It relearns each node only as that node's next **flood advert**
arrives, which can take hours — and in the meantime every configured node
looks missing. That's a wait, not a fault, so it doesn't fail the run:

```
❔ Hilltop Repeater — not in the radio's contacts; last heard 2d ago
❔ Valley Room Server — not in the radio's contacts; never heard
```

Each run picks up whatever has come back since the last one, so the list
heals itself as the adverts land.

Two things keep this from becoming a permanent blind spot:

- **The relay's own node store rescues most of it.** `seen_nodes.json` holds
  full public keys, and a full key needs no contact entry — the script
  addresses the node directly. If that file survived, a wiped radio is mostly
  a non-event.
- **A node that really is gone still fails.** Once the store shows it hasn't
  advertised for longer than `unknown_after_days` (default 7), `❔` becomes
  `❌` and the exit status goes with it. Set it to `0` to never escalate.

A node with *no* advert evidence at all stays `❔` rather than escalating —
that's also what a node store lost alongside the contacts looks like, so
there's nothing to call overdue.

### Retries

A lost packet is ordinary on LoRa, so every request that goes **unanswered** is
retried — login, `clock`, `time`, status and telemetry:

```json
{ "attempts": 3, "retry_delay": 5, "reset_path_on_retry": true }
```

or per-run with `--attempts` / `--retry-delay`.

**A refusal is never retried.** A wrong password (`LOGIN_FAILED`) or
`(ERR: clock cannot go backwards)` is a definitive answer that won't change, and
asking again would only spend airtime to hear it twice.

Before the **final** login attempt, the node's stored route is cleared so that
try floods instead. A node that moved, or whose path went stale, is
indistinguishable from one out of range until you stop relying on the old route
— this is the same escalation `meshcore` uses for its own message retries. Set
`reset_path_on_retry: false` to skip it.

> Airtime: attempts multiply across requests. Three attempts over four requests
> is up to twelve transmissions per node on a shared channel, so raise it for a
> genuinely marginal link rather than by default.

### Two firmware limits worth knowing

**A clock that's ahead cannot be fixed remotely.** The firmware accepts
`time <epoch>` only when the value is strictly greater than the node's current
clock, so it will not move a clock backwards ([MeshCore#1332][1332]). The script
detects this and reports it instead of wasting a transmission. Correcting it
means power-cycling the node.

**Drift resolution is one minute.** The `clock` reply is formatted
`HH:MM - D/M/YYYY UTC` with no seconds, so a correctly-set node can read up to
59s behind. Keep `tolerance_seconds` above 60 — the script warns if you don't.

[1332]: https://github.com/meshcore-dev/MeshCore/issues/1332

### Metrics logging

The same run also appends a row per node to a CSV (default `metrics.csv`), for
graphing later:

```csv
timestamp_utc,epoch,node,pubkey,clock_drift_s,battery_mv,battery_pct,voltage_v,current_a,charge_state,temperature_c,…
2026-08-04T12:00:03Z,1785417603,Hilltop Repeater,a3f9c1…,-12,4021,87,4.05,-0.12,discharging,21.5,…
```

Columns come from two requests per node:

- **Status** — `battery_mv`, `uptime_s`, `tx_queue_len`, `noise_floor`,
  `last_rssi`, `last_snr`, `airtime_s`, `rx_airtime_s`, packet counters,
  `recv_errors`.
- **Telemetry** (Cayenne LPP, whatever sensors the node publishes) —
  `temperature_c`, `voltage_v`, `current_a`, `battery_pct`, `illuminance_lux`,
  `power_w`, `humidity_pct`.

`charge_state` is derived from `current_a` (`charging` / `discharging` / `idle`,
blank when the node reports no current). **The sign convention is the node's, not
ours** — this assumes positive current means charge going in. Verify it against a
node you can watch before trusting the column; `current_a` is logged raw so it
can always be re-derived.

Both requests are best-effort and independent. A node that answers one but not
the other still gets a row with the missing fields **blank rather than zero**, so
gaps read as gaps when graphed. `status_ok` and `telemetry_ok` record which half
succeeded. Any LPP reading without a named column (GPS, accelerometer, anything
unrecognised) is preserved verbatim in `telemetry_json`, so nothing is lost.

Metrics need no admin login, so a node listed with **no password and
`set_time: false`** is graphed without its clock being touched — useful for
nodes you don't administer.

Taking that further, the checker can reuse the relay's node store instead of you
listing anything:

```json
{ "metrics_for_known_nodes": true, "metrics_node_types": ["REP", "ROOM"] }
```

Every repeater and room server the relay has discovered then gets sampled each
run. Clocks are never touched this way — only nodes listed explicitly can be
corrected. Adding `"CLI"` sweeps in every handheld that has ever advertised,
which is usually more airtime than it's worth.

The store also makes node references more forgiving: a `name` or `pubkey` prefix
in the config is matched against it when the live contact lookup misses, and a
name that's in the store but absent from the node's contact list produces
"in the node store but not in the node's contact list" rather than a bare
"no contact named …".

```bash
python3 scripts/sync_node_time.py --metrics /var/log/mesh/metrics.csv
python3 scripts/sync_node_time.py --no-metrics   # skip; saves 2 requests/node
```

The header is written once per file. If you upgrade to a version with new
columns, start a new file rather than appending to the old one.

> Airtime cost: metrics add two requests per node per run, on top of the clock
> check — two thirds of the traffic a run generates. The timer fires hourly, so
> if it's too chatty on your channel, add `--no-metrics` to the service before
> lengthening the interval: you keep the clock checks and drop most of the
> airtime.

### Running it alongside the relay

The scripts connect on their own endpoint, set by `TIMESYNC_HOST` /
`TIMESYNC_PORT` (or `--host` / `--port`), falling back to `OPENHOP_HOST` /
`OPENHOP_PORT` when unset. Pointing them at a **separate companion endpoint** —
a second port on the node, a proxy, another node — keeps them clear of the relay
entirely:

```bash
TIMESYNC_PORT=5002 python3 scripts/sync_node_time.py --dry-run
```

**Worth knowing if they share one endpoint.** A companion session is effectively
exclusive: messages are *popped* off the device with `SYNC_NEXT_MESSAGE`, so two
connected clients split the queue. The relay can consume a CLI reply the checker
is waiting for (it times out), and the checker can consume channel messages that
should have been relayed (they don't arrive, and nothing logs it). This is the
same reason MeshMonitor's virtual-node server and `meshcore-proxy` exist. The
script logs a warning if it spots a relay on the endpoint it's about to use.

If you'd rather they take turns on one endpoint, `--pause` opts into a handshake:

```bash
python3 scripts/sync_node_time.py --pause
```

1. The relay writes `relay.pid` while running.
2. The checker creates `mesh.pause` and waits.
3. The relay drops its session and writes `relay.released` — real confirmation,
   not a fixed sleep.
4. The checker works, then removes `mesh.pause`.
5. The relay reconnects on its own (it already retries indefinitely).

The chat gets `🔄 Handed the node to a maintenance task; back shortly.` then
`✅ Reconnected`. Telegram polling continues throughout, so messages arriving
during the handover are queued and delivered once the node is back. If the relay
doesn't release within `--pause-timeout` (default 90s) the run **aborts without
changing anything**. `LOCK_DIR` must match between the relay and the script; the
bundled systemd units share `WorkingDirectory`, so they agree by default.

> `scripts/list_nodes.py` also opens a session. Use `--offline` to read the
> store without touching the node, or give it its own `--host` / `--port`.

### Running it on a schedule

`openhop-timesync.service` and `openhop-timesync.timer` are included (hourly by
default, jittered up to 10 minutes so several relays on one mesh don't all
transmit on the hour together):

```bash
sudo cp /opt/openhop-telegram-relay/openhop-timesync.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now openhop-timesync.timer
systemctl list-timers openhop-timesync.timer
```

Run it once by hand with `sudo systemctl start openhop-timesync.service`. The
unit sets `SuccessExitStatus=0 1` so a node that's out of tolerance is reported
without marking the unit failed.

### Turning the chat report down

Every run is recorded to `TIME_SYNC_STATUS` (default `timesync_status.json`)
whether or not it was announced, so `/clocks` can always answer "how did the
last one go" — even when the chat was told nothing. That's the point: quieting
the reports costs you noise, not the record.

```
/clocks          last run, and the current setting
/clocks on       report every run
/clocks quiet    report only when something needs attention
/clocks off      never report
/clocks default  whatever the scheduled run's own flags say
```

`/timesync` is an alias. The setting lives in the status file, so it takes
effect on the next scheduled run without editing the unit or reloading
systemd, and it survives a restart of either process.

`--notify` still gates everything. A run started by hand without it stays
silent no matter what `/clocks` is set to, so a terminal run can't surprise
the chat. The two processes must point at the same `TIME_SYNC_STATUS` file;
each merges its own keys rather than writing the file wholesale, since the
relay owns the setting and the script owns the run.

## Wardriver alerts

Watches a channel (default `wardriving`) and posts when a wardriver turns up
that hasn't been heard for at least `WARDRIVING_QUIET_SECONDS` (default one
hour):

```
🛰 Wardriver seen: asdfasdf (asdfasdf234) 82.323423 48.33434
🛰 Wardriver seen: otherguy
```

Coordinates appear only when the wardriver broadcasts them — MeshMapper only
appends GPS to the on-air message when "Broadcast My Coordinates" is on, so the
second line above is the normal case, not a failure.

**When there is a position, a Telegram map pin follows the alert**, so you can
tap it rather than reading decimals. The same applies to newly seen nodes that
advertise a location. A node advertising `0,0` (location sharing off) gets no
pin, and neither does anything out of range. `SEND_LOCATION_PINS=false` turns
them off — it costs one extra chat message per located alert.

The quiet period measures from their **last** transmission, so a wardriver
working an area for an hour produces one alert, not one per ping. They become
newsworthy again after an hour of silence. Timestamps persist in
`WARDRIVING_LOG_FILE`, so restarting the relay doesn't re-announce everyone.

If the node has no such channel, this logs one line at startup and stays off.

### Reading the messages

Channel messages carry **no sender public key** — unlike direct messages, the
payload is just the channel index, text and timing — so the sender has to be
identified from the text itself.

The mapper apps' format is recognised natively:

```
Mobile MESHCORE Celsius100: MM:fJnLLO4CAQ:42.52127,-83.09792
Innovatex: MS:ial32tsdta
<name>: <app>:<wire tag>[:<lat>,<lon>]
```

**The wire tag changes on every transmission** — it identifies the ping, not the
operator — so the *name* is what alerts are keyed on. Keying on the tag would
make every ping look like a wardriver you'd never heard, which is the one
mistake that turns an hourly alert into one every few minutes. The tag is still
shown, since it's useful for matching an alert to a specific ping.

The two-to-four-letter app prefix is matched by **shape**, not by a list —
`MM` (MeshMapper), `MS`, and anything else of that form. This used to be
pinned to `MM:` literally, which meant `MS:` traffic fell through to the
fallback parser below, where the disposable tag became part of the identity
and every single ping alerted. If a new mapper shows up with a different
shape, that's what `WARDRIVING_PATTERN` is for.

For anything that isn't that format, the fallback parser is deliberately loose — it reads a trailing `lat lon` pair
as a position (rejecting out-of-range values rather than guessing at ordering)
and treats the rest as the sender's label, splitting a trailing `(token)` into a
name and id.

If your local traffic looks different, watch it for a bit:

```bash
LOG_LEVEL=DEBUG journalctl -u openhop-telegram-relay -f | grep "wardriving raw"
```

then set a regex with named groups `name`, `id`, `lat`, `lon`:

```bash
WARDRIVING_PATTERN=^WD\|(?P<id>\w+)\|(?P<name>[^|]+)$
```

Messages that don't parse are ignored rather than alerted on.

## Pixel art

MeshCore clients can send small drawings over the mesh. In a text message they
look like this, and nothing else:

```
im3:2nTxb8bL@u#f!+~Xv(}LpQrfRJ+tBMPKr*JTvu0t6EbJbeD"%qhto7o)L(...
```

That is a 48x22 picture in basE91. Relayed as-is it is several hundred
characters of noise in the chat, so the relay decodes it and posts the picture
instead:

```
🎨 Alice: 48x22 pixel art            [PNG attached]
```

On by default; `RENDER_PIXEL_ART=false` turns it off and you get the raw text
back. Decoding is pure Python with no new dependency, and the PNG is upscaled
by a whole number so the pixels stay square and visible — a 16x16 image is a
speck otherwise. `PIXEL_ART_SCALE` overrides the factor; `1` sends it at 1:1.

### What is and isn't decoded

`im3:` is the raster format and is fully supported: all eight containers and
all sixteen compression algorithms, checked against the 39 official decoder
fixtures (`python3 tests/test_mcoimg.py`).

`im4:` is a different format — a vector document rather than a bitmap — and
is now drawn too. Shapes, strokes, fills, groups and embedded raster layers
all render; the captions name a drawing rather than pixel art:

```
🎨 Alice: 64x48 drawing
```

The one thing not drawn is **text figures**. The words inside them travel as
MCOtxt v1, a separate protocol with its own trained language tables, and the
format deliberately never sends a font — so there is nothing to draw them
with. A text figure is still parsed exactly, which keeps everything after it
in the stream correct, and the caption says what was left out:

```
🎨 Alice: 64x48 drawing (2 text labels not drawn)
```

A drawing that uses something this build lacks is reported as that, not as
damage, because the two deserve different answers:

```
🎨 Alice: im4 drawing this build cannot read (MCOtxt: unknown codec version 2)
```

A corrupt payload of either version is reported as undecodable. Once a
message is known to be nothing but a payload there is no reading left in it
for a person, so the relay never falls back to posting the basE91.

### How im4 got ported

Decoding `im4:` was a bigger job than `im3:` was, and the reason was not the
format — it was that there was nothing to check a port against. Upstream
publishes fixture sets for v2 and v3 but not for v4: generating them is a
step in its own porting plan, which both the JavaScript and C++ ports are
still waiting on.

So that step was done here first:

```bash
python3 scripts/generate_mcoimg_v4_vectors.py --out tests/fixtures/mcoimg-v4-vectors.json
```

That runs the reference Dart codec and writes
[the vector set](tests/fixtures/mcoimg-v4-vectors.json) — 166 cases covering
every figure kind, all sixteen palette profiles, both document modes, and
both failure classes, with 86 decodes, 35 canonical encodings and 45
rejections. Nothing in it is transcribed by hand, which is the only way a
port of a bit-packed format earns any trust.

The generator needs a Dart SDK and a checkout of the reference app, and is
not needed to run the relay — the vectors it produces are committed. Its one
trick is that the codec chain imports no Flutter, so a twenty-line shim
standing in for `Color` lets the reference test suite run under plain
`dart test` instead of a widget harness.

The port itself is in three pieces:

| Piece | Where | What it does |
|---|---|---|
| Command stream decoder | [`relay/mcoimg_v4.py`](relay/mcoimg_v4.py) | Bits to a figure list |
| Rasteriser | [`relay/mcoimg_v4_render.py`](relay/mcoimg_v4_render.py) | Figures to pixels |
| Raster layers | [`relay/mcoimg.py`](relay/mcoimg.py) | The v3 decoder, reused as-is |

Both suites run on a bare `python3` with nothing installed:

```bash
python3 tests/test_mcoimg_v4_vectors.py && python3 tests/test_mcoimg_v4_render.py
```

The first decodes all 166 vectors and compares the result against the
reference's own document dump, figure for figure, and checks that all 45 bad
payloads fail with the same class the reference assigns. The second checks
the drawing: that shapes land in the right cells, that the non-zero fill rule
really is non-zero (a pentagram's middle fills), that clipping drops what
falls off the canvas, and that every one of the 121 generated documents draws
without a crash.

Rendering is drawn straight at the output size rather than drawn small and
enlarged, so curves come out smooth without antialiasing — which is just as
well, since the output is a palette image with no alpha to blend into. The
spec leaves antialiasing to the implementation and fixes everything that
matters: geometry, non-zero fill, square caps, miter joins. Those are matched
against the reference renderer, including the corner order that turns three
control points into a rectangle and the rule that an ellipse too flat to see
is drawn as its own axis.

### The sender name

Every client agrees that a message is a picture only when the *whole* message
is the payload — a tag in front of it, like `MC@Alice: im3:...`, makes it
text again. That is why the drawing apps prefer the binary route on a channel
(see below); the text form is for clients that can't send app data.

MeshCore group text carries the sender's name in the body, so a strict reading
would mean pixel art never renders on a channel at all. This relay therefore
takes one `Name: ` off the front before deciding, and puts the name on the
caption. It only ever reads these and never puts one back on the air, so
nothing downstream can be confused by it.

### The two text forms are framed differently

Worth knowing if you ever hand-decode one. `im3:` and `im4:` both carry
basE91, but not of the same thing:

| Form | basE91 of |
| --- | --- |
| `im3:…` | the whole app payload — subtype byte, then the body |
| `im4:…` | the bare body, starting at the nonce, **no subtype byte** |
| binary channel data | the app payload, subtype byte included, for both versions |

Getting this wrong does not raise an error. Every bit shifts by eight and
the result decodes as *something* — a damaged-looking drawing, or a plausible
one that is wrong. This relay read `im4:` the v3 way at first and reported
real traffic as corrupt; the fix is checked by replaying every generated
vector through the text form and confirming both routes produce the same
image, and that a wrongly framed payload fails rather than decoding quietly.

### Both transports

Pictures travel two ways, and both are handled.

The text form above is the fallback. The route the drawing apps actually use —
Pixel Paint among them — is **binary channel app data**, type `0x0120`, which
costs about a third less airtime because it skips basE91 entirely. The wrapper
differs; the picture inside is identical, and so is the decoder.

The binary form also carries the sender's name as a real field rather than as
a prefix glued to the text, so on that route the name in the caption is the
one the sending client meant, with none of the guessing above.

Two things have to be true for it to arrive:

- the node's **companion firmware must be v1.15.0 or newer** — older builds
  never emit the frame;
- the installed `meshcore` library must know the event. If it doesn't, the
  relay says so once at startup and carries on with the text route.

`0x0120` is a namespace, not a format: other MCO Advanced apps use it too.
Anything whose subtype isn't a picture is ignored without comment, since it
isn't the relay's to complain about.

## Reactions

Emoji reactions cross the bridge in both directions. React to a relayed
message in Telegram and the reaction goes out over the mesh; react on the mesh
and it lands on the Telegram copy as a native Telegram reaction, not as a line
of chat.

```
📡 a3f9c1: heard you loud and clear      👍 1
```

### What has to be true for it to work

**For Telegram → mesh, the bot must be an administrator of the chat.** That is
Telegram's rule, not this relay's: `message_reaction` updates are only
delivered to admin bots, and they have to be asked for by name. Without admin
rights the other direction still works and this one is simply silent. Promote
the bot in the group's settings if you want it.

Only reactions on messages that *came from the mesh* go anywhere. The relay's
own output — status lines, alerts, command replies — has no mesh message
behind it to point at, so reacting to one does nothing.

Reactions also cost airtime. `REACTIONS_TO_MESH=false` keeps the reading
direction and stops the sending one.

### How a reaction finds its message

The mesh has no message ids. A reaction identifies its target by hashing what
that message *was* — its sender timestamp, its author and its text — and every
node that heard the original can compute the same hash. So the relay has to
remember what it carried: `MESSAGE_LOG_FILE` (300 messages by default) is that
memory, and a reaction to something older than it is logged and dropped.

Two formats are in use and both are read whichever you send:

| Client | On the wire |
|---|---|
| MCO Advanced | `r:1a2b:00` — 16-bit hash, index into a fixed 184-emoji list |
| MeshCore One | `@[Alice]👍\n3jm4vzty` — emoji literally, Crockford base32 hash |

`REACTION_FORMAT` picks which one goes out. There is no universal choice; it
depends on what your neighbours run.

### The rough edges

They are worth knowing before you turn it on, because none of them are fixable
from here:

- **Telegram allows a bot one reaction per message, as the bot.** Several
  people reacting on the mesh means the last one wins, and all of them show as
  the bot's reaction rather than theirs.
- **Telegram accepts 73 emoji as reactions; the mesh list has 184.** The 36
  that overlap become real reactions. Everything else — including 😂, which is
  not on Telegram's list — is posted as a line instead:

  ```
  😂 Carol → "heard you loud and clear"
  ```

- **A reaction sent from Telegram goes out under the node's own name**, not
  the Telegram user's. The wire formats have no field for who reacted; the
  sending node is the only attribution there is.
- **Clearing a reaction in Telegram sends nothing.** Neither format can say
  "never mind".

## New node / repeater alerts

When a node the relay hasn't seen before starts advertising, it posts a line to
the Telegram chat:

```
🗼 New repeater seen: Hilltop North (a3f9c1)
📍 44.65012, -63.59551
```

The location line only appears if the node actually advertises one — nodes with
location sharing off advertise `0,0`, which is reported as no fix rather than as
a point in the Atlantic. Companions, room servers and sensors get their own
label and icon.

Restrict alerts to infrastructure with:

```bash
NOTIFY_NODE_TYPES=repeater,room
```

Nodes filtered out this way are still recorded as seen, so turning a type on
later won't backfill a burst of alerts for nodes already on the mesh.

### Don't run the scripts as root

`sync_node_time.py` and `list_nodes.py` write `seen_nodes.json`,
`wardrivers.json` and the metrics CSV. Running them as `root` recreates those
files root-owned, and the daemon — running as its own service user — then can't
read or write them. Run them as the service user instead:

```bash
sudo -u openhop python3 scripts/sync_node_time.py --port 5002
```

If it has already happened, hand the files back:

```bash
sudo chown openhop:openhop /opt/openhop-telegram-relay/{seen_nodes.json,wardrivers.json,metrics.csv}
```

The relay checks this at startup and says so rather than degrading quietly: it
verifies it can both read *and* write the store, and posts
`⚠️ Node store problem …` to the chat if not. An unreadable store is
deliberately **not** treated as a first run — doing so would silently re-seed
every contact on every restart and swallow anything that appeared while the
daemon was down.

### Seeing what's known

`seen_nodes.json` records what each node is, not just its key, so it's readable
and reusable:

```bash
python3 scripts/list_nodes.py
```

```
NAME                       TYPE         KEY            LAST ADVERT  WHERE      CLOCK CFG
--------------------------------------------------------------------------------------------
PaulHouse Repeater         repeater     7923698a5f79   12m ago      both       yes
Ridge Room                 room server  ceac785abaca   3h ago       both       -
Paul's phone               companion    e64c4a946b56   1d ago       store      -
```

It joins the store against the node's live contact list, so names and types fill
in even for keys recorded before the store kept metadata. `--offline` skips the
connection, `--json` emits machine-readable output, and
`--time-sync-template` prints a ready-to-edit `nodes` block for the clock
checker (with `set_time: false` so nothing changes until you review it).

Older stores were a bare list of keys; those are migrated automatically on first
load, with names filling in as each node advertises again. Nothing is
re-announced by the upgrade.

**Records are kept current, not frozen at first sighting.** A node that is
renamed, moved or changed type has its record refreshed — from its adverts, from
the periodic contact poll, and at startup — and a rename is announced:

```
✏️ Node renamed: OldName → NewName (ceac)
```

Hearing an advert from a known node also moves its `last_seen`, which is what
`/nodes` orders by and what decides which of two same-named keys is the live
one. That stamp is held in memory and only written to disk once a minute, so a
busy mesh doesn't rewrite the store on every advert.

**Duplicate names are pruned.** Reflashing a node gives it a new keypair while
the operator keeps the same name, so the store ends up with a live entry and a
dead one — and a lookup by name could hand the clock checker the dead key, which
just times out. On load, the older of two same-named entries is dropped, keeping
the most recently heard.

**A long-dead conflicting key is removed from the node.** Marking it superseded
only fixes lookups here; the dead key stays in the node's own contact list,
shadowing the live one for anything that asks the node directly. So when a name
maps to two keys and the older one has been **silent for weeks**
(`remove_conflicts_after_days`, default 14, `0` disables), the clock checker asks
the node to forget it. Both conditions are required — a quiet but live node is
never removed, and an old node with no name conflict is never touched. The
marking is kept rather than the record deleted until that point, because the node
would otherwise offer the key straight back and it would be announced as new
again on every restart.

Recency is deliberately based on **advert evidence only**: `last_advert` (the
node's own record of that contact's last advert) and `last_seen` (our timestamp
from actually observing one). Nothing stamps a node as recently active just
because it turned up in the contact list — a long-dead node sits in that list
indefinitely, and treating that as a sighting would make it look permanently
alive and never prunable. Advert times dated in the future are ignored, since a
node with a fast clock would otherwise always rank as the freshest entry. Two entries that are *both* currently active are left
alone (that's genuinely two nodes; deleting one would re-announce it as new next
time it advertised), and name lookups pick the more recent of them.

Announced nodes are remembered in `SEEN_NODES_FILE` (written atomically), so a
restart doesn't repeat them. **On the very first run** — an empty store — the
node's existing contact list is recorded silently, since announcing every
contact the radio already knows would be a burst of useless alerts. You get a
single `🗂 Tracking N known node(s)` summary instead; set
`ANNOUNCE_SEED_SUMMARY=false` to suppress even that.

The `🗂 Tracking N known node(s)` line that accompanies it is a **one-off**,
explaining why that first batch was silent. The per-connection status above
reports the count every time, on every relay.

That silent pass happens **only** on an empty store. On every later start or
reconnect, a contact with no record in the store is genuinely news — it
advertised while the relay was down, or between reconnects — and gets announced
like any other new node.

Alerts go to Telegram only — nothing is transmitted onto the mesh, so this adds
no RF traffic.

To deliberately re-announce everything, delete the file:

```bash
rm seen_nodes.json
```

### How detection works

Three independent detectors run, because **which push a node emits depends on
its firmware and auto-add setting**:

1. **`NEW_CONTACT`** (`PUSH_CODE_NEW_ADVERT`) — a full contact record for an
   unknown node. Emitted when the node leaves adding contacts to the client.
2. **`ADVERTISEMENT`** — any advert heard, carrying only a public key. A node
   that auto-adds contacts itself announces this way and may **never** emit the
   push above, so relying on `NEW_CONTACT` alone misses new nodes entirely.
   The contact list is consulted to fill in the name and type.
3. **A periodic contact-list diff** every `NODE_POLL_INTERVAL` seconds
   (default 300, `0` disables). This is the guarantee: it catches a new node
   even if no push arrives at all.

Whichever fires first wins; the seen-store keeps it to one alert per node.

If an advert arrives for a node that isn't in the contact list yet and a
`NOTIFY_NODE_TYPES` filter is active, the alert is **deferred** rather than
dropped — the type isn't known yet, and recording it as seen would lose the
alert permanently. It fires once the contact details catch up.

> This reports what your radio hears. A node that never advertises within range
> won't appear.

## How it works

- **Connection** — `MeshCore.create_tcp(host, port)` opens the companion session.
- **Channel resolution** — `commands.get_channel(idx)` is scanned to map
  `MESH_CHANNEL_NAME` to a channel index; incoming messages are filtered to that
  index.
- **mesh → Telegram** — subscribes to `EventType.CHANNEL_MSG_RECV` and forwards
  the text (with a short sender id) via the Telegram `sendMessage` API.
- **Telegram → mesh** — long-polls `getUpdates`; text messages in the configured
  chat go out either as a packet the relay builds and injects with
  `CMD_SEND_RAW_PACKET` (so the sender's own name is on the wire) or, where
  the node has no such command, with `commands.send_chan_msg(idx, text)`.
  Bot commands (`/…`) are ignored, and only the configured chat is relayed.
- **New nodes** — seeds a seen-set from `commands.get_contacts()`, then
  subscribes to `EventType.NEW_CONTACT` and announces first sightings.
- **Reconnection** — a supervisor loop owns the mesh session: it subscribes to
  `EventType.DISCONNECTED`, probes with `commands.get_time()`, and rebuilds the
  session (re-resolving the channel and re-subscribing) after any drop.
- **Clock checks** — `send_login_sync()` then `send_cmd(dst, "clock")`, with the
  reply read off `EventType.CONTACT_MSG_RECV`; corrections go out as
  `send_cmd(dst, "time <epoch>")`.
- **Metrics** — `req_status_sync()` for battery and radio counters, plus
  `req_telemetry_sync()` for LPP sensor readings, flattened to fixed CSV columns.

## Notes & limits

- LoRa channel payloads are small; messages are truncated to `MESH_MAX_CHARS`.
- The relay skips the Telegram backlog on startup, so messages sent while it was
  offline are not replayed onto the mesh.
- The node must be a member of the channel (hold its key) to decrypt/post to it;
  a bare packet-forwarding repeater won't see channel text.
