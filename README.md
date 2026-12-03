# DORCbot

DORCbot is the Digital Oddballs Radio Club's Discord bot for amateur radio
lookups and propagation information.

## Commands

Commands are available as Discord slash commands:

- `/spots` — show each member’s latest DX spot, with optional hours (1–24)
- `/solar` — show solar radio flux and planetary K index from NOAA
- `/call callsign` — look up a callsign through HamQTH
- `/dxcc query` — look up a callsign or DXCC entity through HamQTH data
- `/muf from_locator to_locator` — show short and long path MUF
- `/help [command]` — list commands or show command details
- `/callsign set|show|clear` — register or manage your callsign for this server
- `/schedule create` — admins schedule a one time event or weekly net
- `/schedule list` — show scheduled reminders
- `/schedule cancel` — admins cancel a reminder by ID

Schedule times use local ISO format, such as `2026-11-15 19:00`, plus an IANA
timezone such as `America/Los_Angeles`. Choose a weekly repeat for a recurring
net. The default reminder posts 15 minutes before start; admins can choose a
different lead time or `0` to post at the start. Reminders are posted to the
channel where they were created. The Compose named volume keeps schedules
across container rebuilds and restarts.

SUperChat can forward radio messages that mention `@dorcbot` to a Discord text
channel with the same name as the SUperChat channel. Set
`KISSCHAT_BRIDGE_TOKEN` to a long random secret in `dorcbot/.env`, keep the
bridge port (`8765` by default) reachable only from trusted SUperChat stations,
and configure each station with `KISSCHAT_DORCBOT_URL` and the same
`KISSCHAT_DORCBOT_TOKEN`. DORCbot records delivered `(origin, sequence)` IDs
in its persistent data volume, so relays receiving the same radio message do
not post it twice. SUperChat sends its mention receipt only after DORCbot
confirms the Discord post. The `KISSCHAT_` settings and `/kisschat/message`
bridge path are retained for compatibility with existing SUperChat clients.

The legacy `!spots`, `!solar`, `!call`, `!dxcc`, `!muf`, and `!help` commands
remain available. Most slash commands work without privileged gateway intents;
`/spots` nickname scanning needs Guild Members Intent. To use prefix commands,
set `ENABLE_PREFIX_COMMANDS=true` and enable **Message Content Intent** for the
bot in the Discord Developer Portal. Regex reactions also read message text, so
they need **Message Content Intent** enabled in the portal.

Set `REACTION_RULES` in `dorcbot/.env` to a JSON object mapping regular
expressions to emoji. Each matching message receives the configured reaction;
patterns use Python regex syntax and are case-sensitive by default. For example:

```dotenv
REACTION_RULES={"\\bCQ\\b":"📻","\\b73\\b":"👋"}
```

Restart the bot after changing the rules. Use `(?i)` at the start of a pattern
for case-insensitive matching, such as `(?i)\\bcq\\b`.

`/spots` extracts callsigns from member display names with any combination
of spaces, punctuation, or symbols between names and callsigns, such as
`Tyler AG7SU`, `Tyler::AG7SU`, `Tyler📻AG7SU`, and `Tyler AG7SU/N7ABC`
(both calls are tracked). Standalone callsign nicknames work too. `/muf` uses
the first recognized callsign.
A member's `/callsign set` registration takes precedence over all nickname-derived
callsigns; `/callsign clear` returns to nickname detection. Enable **Guild Members
Intent** in the Developer Portal for nickname scanning. `DORC_CALLSIGNS` can still
supply extra callsigns that are not tied to a server member.

Slash commands sync globally by default, and Discord may take time to show
global commands. For immediate availability in one server, set
`DISCORD_GUILD_ID` to that server's ID; the bot will sync commands to that
server at startup. The bot also logs the number of commands synced.

## Configure Discord

Create a bot in the [Discord Developer Portal](https://discord.com/developers/applications).
When generating its invite URL, include the `bot` and `applications.commands`
scopes. The bot needs permission to view channels, send messages, and embed
links (SUperChat posts arrive as embeds). Enable **Guild Members Intent** in the
Bot settings for `/spots` nickname scanning. Enable **Message Content Intent**
if you use prefix commands or configure regex reactions.

Slash commands are registered globally at startup. Discord may take a little
while to display newly registered global commands.

## Run with Docker Compose

Copy `dorcbot/.env-template` to `dorcbot/.env`, then set the bot token and the
club's comma-separated callsigns. HamQTH credentials are optional and only
needed for international callbook lookups:

```sh
cp dorcbot/.env-template dorcbot/.env
# edit dorcbot/.env
docker compose up -d --build
```

The Compose service passes the values into the container as environment
variables. The container runs as an unprivileged user and restarts unless
stopped. Keep the `dorcbot_data` volume when recreating the service; it contains
the reminder schedule database.

## Run with Python

Python 3.12 or newer is recommended.

```sh
cp dorcbot/.env-template dorcbot/.env
# edit dorcbot/.env
python -m venv .venv
. .venv/bin/activate
python -m pip install -r dorcbot/requirements.txt
python -m dorcbot.dorcbot
```

`/spots` uses HamQTH's public DX cluster endpoint. Set `DORC_CALLSIGNS` to a
comma-separated list of additional member callsigns, for example
`DORC_CALLSIGNS=AG7SU,W1AW`. There is no 30-member limit: requests are batched
in groups of at most 30 and paced at HamQTH's requested 15-second interval.
Use `/spots hours:5` to show each callsign's newest spot in the last five hours;
the default is one hour, and the maximum is 24. Only spotted members appear,
with Discord display names when known. Longer lists are split into messages.
`/spots` reads both HamQTH and PSK Reporter reception data **from SQLite**
and uses the latest cached Discord callsign roster: it makes no HamQTH or
Discord member-list request when invoked. The first invocation immediately
after startup may briefly report that the roster is loading.

HamQTH DX spots are refreshed **in the background every five minutes** by
default (also promptly when new callsigns are discovered). Its newest report
per callsign is stored in `hamqth-spots.sqlite3` beside the reminders database,
in the persistent Docker volume. Only reports from the last 24 hours are
retained. Requests are batched by 30 callsigns and spaced at least 15 seconds
apart. HamQTH caps results at 200 per request; the collector splits saturated
batches to recover quieter callsigns, with a bounded request budget and a
warning if coverage may be incomplete. Temporary upstream errors do not
discard the last good spot, and stale/failed refreshes are reported in
`/spots`. A new installation needs one background refresh to populate its
initial cache. `HAMQTH_SPOTS_REFRESH_SECONDS` changes the poll interval
(default 300, minimum 60); `HAMQTH_SPOTS_DB_PATH` overrides the DB path.

PSK Reporter/WSPR reports are collected continuously from MQTT; new
subscriptions only collect reports from that point forward, not retroactively.
`/solar` uses NOAA SWPC's public JSON feeds.

### Live reception reports

DORCbot combines HamQTH DX cluster spots with PSK Reporter and WSPR reception
reports, keeping the newest report per tracked callsign. The table identifies each source
(DX, PSKR, WSPR) and displays SNR where reported. The bot subscribes to exact
transmitting callsigns, not the global feed, over MQTT TLS using one connection.
The member watch list refreshes at startup and every six hours, or immediately
after member joins/leaves, display-name edits, and callsign registration updates.
The same roster powers the PSK Reporter and HamQTH collectors. The newest
MQTT report for each watched sender is persisted in `pskreporter.sqlite3`
next to the reminder database; reports older than 24
hours are pruned. This is a live feed, not a
historical archive: reports before subscription or during disconnects may be
missing. Portable suffixes need their exact callsign registered/configured to
receive MQTT reports for that variant.

Set `PSKREPORTER_ENABLED=false` to disable, `PSKREPORTER_WSPR=false` to omit
the separate WSPR feed, `PSKREPORTER_DB_PATH` to override the database path,
or `PSKREPORTER_CONTACT` to supply a callsign in the MQTT client ID.

Data from PSK Reporter by Philip Gladstone; live MQTT feed by Tom Fanning M0LTE.
See https://www.mqtt.pskreporter.info/ for documentation and terms.

### API caching

The shared SQLite cache defaults to `api-cache.sqlite3` next to the reminder
database (in the persistent Docker data volume); override with
`API_CACHE_PATH`. Concurrent requests for the same key share one lookup.
Expired records are removed during maintenance and the cache is limited to
2,048 records and 32 MiB of JSON payloads. Provider outages may use bounded
stale data with an age warning; authentication failures are not cached.
Solar data is refreshed every five minutes and cache statistics are logged.

| Data | Fresh TTL | Extra stale allowance |
| --- | --- | --- |
| DX spots | Background refresh every 5 minutes | Last reported spot kept up to 24 hours |
| Solar flux | 15 minutes | 24 hours |
| Planetary K index | 5 minutes | 1 hour |
| DXCC | 7 days | 30 days |
| Callbook profile | 24 hours | 7 days |
| Callbook not found | 15 minutes | none |
| KC2G MUF | 5 minutes | 30 minutes |

International callbook profiles and callsign-based `/muf` lookups use
HamQTH's free API account. Create an account and set `HAMQTH_CALLSIGN` and
`HAMQTH_PASSWORD`; DORCbot keeps the API token in memory and sends the password
only to HamQTH over HTTPS. Spot, solar, DXCC, and grid-to-grid MUF lookups do
not need these credentials. HamQTH requests that applications credit its data;
DORCbot labels HamQTH in `/spots` and in this setup guide.

## Development

Install runtime dependencies with `python -m pip install -r dorcbot/requirements.txt`.
Run the unit suite with `python -m unittest`.
