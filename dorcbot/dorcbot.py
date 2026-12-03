import json
import os
import discord
import re
import requests
import threading
import time
from dotenv import load_dotenv
from tabulate import tabulate
import asyncio
import logging
from pathlib import Path
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo
from . import kc2g, shared
from .cache import DataCache, warnings as cache_warnings
from .pskreporter import Reporter, CREDIT as PSKR_CREDIT
from .hamqth_spots import HamQTHSpotStore
from .reminders import ReminderStore, parse_schedule_time
from .callsigns import CallsignStore
from .kisschat_bridge import KissChatBridge

load_dotenv(Path(__file__).with_name(".env"))
logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("dorcbot")

TOKEN = os.environ.get("TOKEN")
HAMQTH_CALLSIGN = os.environ.get("HAMQTH_CALLSIGN")
HAMQTH_PASSWORD = os.environ.get("HAMQTH_PASSWORD")
DORC_CALLSIGNS = sorted({
    call.strip().upper()
    for call in os.environ.get("DORC_CALLSIGNS", "").split(",")
    if call.strip()
})
REMINDER_DB_PATH = os.environ.get(
    "REMINDER_DB_PATH",
    str(Path(__file__).resolve().parent.parent / "data" / "reminders.sqlite3"),
)
reminders = ReminderStore(REMINDER_DB_PATH)
callsign_store = CallsignStore(REMINDER_DB_PATH)
KISSCHAT_BRIDGE_TOKEN = os.environ.get("KISSCHAT_BRIDGE_TOKEN", "")
kisschat_bridge = KissChatBridge(
    None, REMINDER_DB_PATH, KISSCHAT_BRIDGE_TOKEN,
    host=os.environ.get("KISSCHAT_BRIDGE_HOST", "0.0.0.0"),
    port=int(os.environ.get("KISSCHAT_BRIDGE_PORT", "8765")),
)

HAMQTH_API = "https://www.hamqth.com/api/v2"
_hamqth_token = None
_hamqth_token_expires = 0
_hamqth_token_lock = threading.Lock()
_spots_request_lock = threading.Lock()
_spots_request_after = 0.0
_data_cache = DataCache(os.environ.get("API_CACHE_PATH", str(Path(REMINDER_DB_PATH).with_name("api-cache.sqlite3"))))
HAMQTH_SPOTS_REFRESH_SECONDS = max(60, int(os.environ.get("HAMQTH_SPOTS_REFRESH_SECONDS", "300")))
hamqth_spots = HamQTHSpotStore(
    os.environ.get("HAMQTH_SPOTS_DB_PATH",
                   str(Path(REMINDER_DB_PATH).with_name("hamqth-spots.sqlite3"))))
hamqth_watched_calls = set(DORC_CALLSIGNS)
hamqth_watch_changed = asyncio.Event()
# Most recently completed Discord roster scan; read without fetching members on
# every /spots invocation.
guild_calls_snapshot = {}
guild_roster_errors = set()
reporter = Reporter(
    os.environ.get("PSKREPORTER_DB_PATH", str(Path(REMINDER_DB_PATH).with_name("pskreporter.sqlite3"))),
    enabled=os.environ.get("PSKREPORTER_ENABLED", "true").lower() in ("1", "true", "yes", "on"),
    wspr=os.environ.get("PSKREPORTER_WSPR", "true").lower() in ("1", "true", "yes", "on"),
    contact=os.environ.get("PSKREPORTER_CONTACT", HAMQTH_CALLSIGN or ""),
)


intents = discord.Intents.default()
intents.members = True


def load_reaction_rules():
    """Compile the configured JSON mapping of regex patterns to emojis."""
    raw_rules = os.environ.get("REACTION_RULES", "").strip()
    if not raw_rules:
        return []
    try:
        rules = json.loads(raw_rules)
    except json.JSONDecodeError as exc:
        logger.error("REACTION_RULES must be a JSON object: %s", exc)
        return []
    if not isinstance(rules, dict):
        logger.error("REACTION_RULES must be a JSON object mapping regexes to emojis")
        return []

    compiled = []
    for pattern, emoji in rules.items():
        if (
            not isinstance(pattern, str)
            or not pattern
            or not isinstance(emoji, str)
            or not emoji
        ):
            logger.error(
                "Ignoring invalid REACTION_RULES entry %r: expected nonempty "
                "string regex and emoji",
                pattern,
            )
            continue
        try:
            compiled.append(
                (re.compile(pattern), discord.PartialEmoji.from_str(emoji))
            )
        except re.error as exc:
            logger.error("Ignoring invalid reaction regex %r: %s", pattern, exc)
    return compiled


reaction_rules = load_reaction_rules()
# Rescan the guild roster periodically, or when membership/nicknames change.
RECEPTION_ROSTER_REFRESH_SECONDS = 6 * 60 * 60
reception_roster_changed = asyncio.Event()
prefix_commands_enabled = os.environ.get(
    "ENABLE_PREFIX_COMMANDS", "false"
).lower() in {"1", "true", "yes", "on"}
# Message text is needed for either prefix commands or configured reactions.
intents.message_content = prefix_commands_enabled or bool(reaction_rules)
client = discord.Client(intents=intents)
tree = discord.app_commands.CommandTree(client)


@client.event
async def setup_hook():
    kisschat_bridge.client = client
    await kisschat_bridge.start()
    guild_id = os.environ.get("DISCORD_GUILD_ID", "").strip()
    if guild_id:
        guild = discord.Object(id=int(guild_id))
        tree.copy_global_to(guild=guild)
        synced = await tree.sync(guild=guild)
        logger.info("Synced %d application commands to Discord guild %s", len(synced), guild_id)
    else:
        synced = await tree.sync()
        logger.info("Synced %d global application commands", len(synced))
    asyncio.create_task(reminder_dispatcher())
    asyncio.create_task(refresh_solar_cache())
    # Roster and HamQTH refreshes run even when the PSK Reporter feed is disabled.
    asyncio.create_task(reception_watch())
    asyncio.create_task(hamqth_spot_watch())


async def collect_member_callsigns(guild):
    registered = await asyncio.to_thread(callsign_store.list_for_guild, guild.id)
    names = {}
    async for member in guild.fetch_members(limit=None):
        if member.bot:
            continue
        # An explicit registration overrides nickname-derived callsigns.
        calls = ([registered[member.id]] if member.id in registered
                 else nickname_callsigns(member))
        for call in calls:
            names.setdefault(call.upper(), member.display_name)
    return names


async def refresh_reception_roster(guild_calls):
    """Update subscriber lists, preserving prior data on transient failures."""
    errors = set()
    for guild in client.guilds:
        try:
            guild_calls[guild.id] = await collect_member_callsigns(guild)
        except Exception:
            errors.add(guild.id)
            logger.warning("Could not refresh member callsigns for guild %s",
                           guild.id, exc_info=True)
    global guild_roster_errors
    guild_roster_errors = errors
    guild_calls = {gid: calls for gid, calls in guild_calls.items()
                   if client.get_guild(gid) is not None}
    global guild_calls_snapshot
    guild_calls_snapshot = {gid: dict(names) for gid, names in guild_calls.items()}
    calls = set(DORC_CALLSIGNS)
    for names in guild_calls.values():
        calls.update(names)
    reporter.set_calls(calls)
    global hamqth_watched_calls
    if calls != hamqth_watched_calls:
        hamqth_watched_calls = calls
        hamqth_watch_changed.set()
    return guild_calls


async def reception_watch():
    """Maintain continuous reception, with six-hour or event-driven roster scans."""
    await client.wait_until_ready()
    if reporter.enabled:
        reporter.set_calls(DORC_CALLSIGNS)
        reporter.start()
    guild_calls = {}
    next_refresh = 0.0
    while not client.is_closed():
        if time.monotonic() >= next_refresh or reception_roster_changed.is_set():
            # Changes that occur during the scan will trigger another scan.
            reception_roster_changed.clear()
            guild_calls = await refresh_reception_roster(guild_calls)
            # Retry transient member-list errors in five minutes, not six hours.
            next_refresh = time.monotonic() + (
                300 if guild_roster_errors else RECEPTION_ROSTER_REFRESH_SECONDS)
        if reporter.enabled:
            try:
                await asyncio.to_thread(reporter.flush)
            except Exception:
                logger.warning("Could not persist PSK Reporter reports", exc_info=True)
        try:
            await asyncio.wait_for(reception_roster_changed.wait(), timeout=5)
        except asyncio.TimeoutError:
            pass


@client.event
async def on_member_update(before, after):
    if before.display_name != after.display_name:
        reception_roster_changed.set()


@client.event
async def on_member_join(member):
    reception_roster_changed.set()


@client.event
async def on_member_remove(member):
    reception_roster_changed.set()


@client.event
async def on_guild_join(guild):
    reception_roster_changed.set()


@client.event
async def on_guild_remove(guild):
    reception_roster_changed.set()


async def reminder_dispatcher():
    """Deliver due reminders and keep recurring net times in local time."""
    while not client.is_closed():
        now = datetime.now(timezone.utc)
        for reminder in await asyncio.to_thread(reminders.due, now):
            start_local = datetime.fromisoformat(reminder["local_start"])
            start_utc = start_local.replace(
                tzinfo=ZoneInfo(reminder["timezone"])
            ).astimezone(timezone.utc)
            if now >= start_utc + timedelta(minutes=2):
                # Skip stale notifications after downtime; advance weekly nets.
                await asyncio.to_thread(reminders.delivered, reminder)
                continue
            try:
                channel = client.get_channel(reminder["channel_id"])
                if channel is None:
                    channel = await client.fetch_channel(reminder["channel_id"])
                stamp = int(start_utc.timestamp())
                repeat = " (weekly)" if reminder["recurrence"] == "weekly" else ""
                await channel.send(
                    f"📻 **Reminder{repeat}: {reminder['title']}**\n"
                    f"Starts <t:{stamp}:F> (<t:{stamp}:R>).",
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                await asyncio.to_thread(reminders.delivered, reminder)
            except Exception:
                logger.exception("Could not deliver reminder %s", reminder["id"])
                await asyncio.to_thread(reminders.failed, reminder["id"])
        await asyncio.sleep(30)

# Command map & help columns
COMMANDMAP_FUNC = 0
COMMANDMAP_SHORT_HELP = 1
COMMANDMAP_LONG_HELP_FUNC = 2


class Payload:
    def __init__(self, fmt="codeblock", content="", delete_after=60):
        self.fmt = fmt
        self.content = content
        self.delete_after = delete_after

    def to_dict(self):
        # List of attributes not to send to Discord
        keep = [
            "content",
            "tts",
            "embed",
            "file",
            "files",
            "nonce",
            "allowed_mentions",
            "reference",
            "mention_author",
        ]

        arg_dict = {k: self.__dict__[k] for k in keep if k in self.__dict__}

        return arg_dict

    def format_block(self):
        if self.fmt == "codeblock":
            self.content = f"```{self.content}```"

        return True

    def send(self):
        self.format_block()
        arg_dict = self.to_dict()

        return arg_dict


def error(description):
    payload = Payload(fmt="")
    payload.embed = discord.Embed(color=0xFF5733, title="Error:")
    payload.embed.description = description
    payload.embed.set_thumbnail(
        url="https://c.tenor.com/OxvVRFnPZO8AAAAM/error-the-simpsons.gif"
    )

    return payload


def usercall(user):
    callsign = nickname_callsign(user)
    if callsign:
        return calldata(callsign)
    else:
        return None


def nickname_callsigns(user):
    """Find callsigns separated by whitespace, punctuation, or symbols."""
    display_name = getattr(user, "display_name", "").strip()
    if not display_name:
        return []
    # Treat any run of non-letter/digit characters (including underscores,
    # emoji, whitespace, and slashes) as a separator. Keep the first token
    # so bare CALL/ALT nicknames retain both callsigns.
    calls = []
    for part in re.split(r"[\W_]+", display_name):
        candidate = part.upper()
        match = shared.isvalidcallformat(candidate)
        if match and match.group(0) == candidate and candidate not in calls:
            calls.append(candidate)
    return calls


def nickname_callsign(user):
    """Primary callsign for lookups such as /muf."""
    calls = nickname_callsigns(user)
    return calls[0] if calls else None


def fetch_spots_http(url, params):
    """Respect the upstream request interval across batches and concurrent guilds."""
    global _spots_request_after
    with _spots_request_lock:
        time.sleep(max(0, _spots_request_after - time.monotonic()))
        _spots_request_after = time.monotonic() + 15
        return requests.get(url, params=params, timeout=15)


def cached_json(key, url, params=None, ttl=60, stale=0, validate=None):
    def fetch():
        response = (fetch_spots_http(url, params) if key.startswith("spots:")
                    else requests.get(url, params=params, timeout=15))
        response.raise_for_status()
        data = response.json()
        if validate is not None and not validate(data):
            raise ValueError("Invalid upstream response")
        return data
    return _data_cache.get(key, fetch, ttl, stale)


async def refresh_solar_cache():
    while not client.is_closed():
        try:
            await asyncio.to_thread(get_solar, Payload())
        except Exception:
            logger.warning("Solar cache refresh failed", exc_info=True)
        try:
            await asyncio.to_thread(_data_cache.maintenance)
        except Exception:
            logger.warning("Cache maintenance failed", exc_info=True)
        await asyncio.sleep(300)


def hamqth_token(force_refresh=False):
    global _hamqth_token, _hamqth_token_expires
    if not HAMQTH_CALLSIGN or not HAMQTH_PASSWORD:
        raise RuntimeError(
            "Callbook lookup needs a free HamQTH account configured with "
            "HAMQTH_CALLSIGN and HAMQTH_PASSWORD."
        )
    with _hamqth_token_lock:
        if not force_refresh and _hamqth_token and time.monotonic() < _hamqth_token_expires:
            return _hamqth_token
        response = requests.post(
            f"{HAMQTH_API}/login",
            json={"callsign": HAMQTH_CALLSIGN, "password": HAMQTH_PASSWORD},
            timeout=15,
        )
        response.raise_for_status()
        result = response.json()
        _hamqth_token = result["token"]
        _hamqth_token_expires = time.monotonic() + int(result.get("expiresIn", 3600)) - 60
        return _hamqth_token


def calldata(callsign):
    if not HAMQTH_CALLSIGN or not HAMQTH_PASSWORD:
        return None
    callsign = callsign.split(";")[0].strip().upper()
    return _data_cache.get(
        f"callbook:{HAMQTH_CALLSIGN.upper()}:{callsign}",
        lambda: _fetch_calldata(callsign), 86400, 7 * 86400, negative_ttl=900,
    )


def _fetch_calldata(callsign):
    response = requests.get(
        f"{HAMQTH_API}/callbook/{requests.utils.quote(callsign, safe='')}",
        params={"app": "DORCbot"},
        headers={"Authorization": f"Bearer {hamqth_token()}"},
        timeout=15,
    )
    if response.status_code == 401:
        response = requests.get(
            f"{HAMQTH_API}/callbook/{requests.utils.quote(callsign, safe='')}",
            params={"app": "DORCbot"},
            headers={"Authorization": f"Bearer {hamqth_token(force_refresh=True)}"},
            timeout=15,
        )
    if response.status_code == 404:
        return None
    response.raise_for_status()
    record = response.json()
    return {
        "call": record.get("callsign", callsign),
        "aliases": record.get("aliases"),
        "name": record.get("name"),
        "fname": record.get("nick"),
        "country": record.get("country"),
        "state": (record.get("region") or {}).get("usState"),
        "grid": (record.get("location") or {}).get("grid"),
    }


def dxcc(query):
    query = query.split(";")[0].strip().upper()
    if not query:
        return None
    param = "entity" if query.isdigit() else "callsign"
    record = cached_json(
        f"dxcc:{param}:{query}",
        f"{HAMQTH_API}/dxcc",
        {param: query},
        ttl=7 * 86400, stale=30 * 86400,
    )
    entity = record.get("entity") or {}
    return {
        "dxcc": entity.get("adif"),
        "name": entity.get("name") or record.get("details"),
        "continent": record.get("continent") or entity.get("continent"),
        "ituzone": record.get("itu") or entity.get("itu"),
        "cqzone": record.get("waz") or entity.get("waz"),
        "timezone": record.get("utcOffset"),
    }


def get_dxcc(payload, query, *args):
    data = dxcc(query.split()[0])
    if data:
        payload.content = f"DXCC Data for {query.upper()} (HamQTH)\n\n"
        payload.content += f"DXCC Number: {data.get('dxcc')}\n"
        payload.content += f"Country: {data.get('name')}\n"
        payload.content += f"Continent: {data.get('continent')}\n"
        payload.content += f"ITU Zone: {data.get('ituzone')}\n"
        payload.content += f"CQ Zone: {data.get('cqzone')}\n"
        payload.content += f"Time Zone: {data.get('timezone')}"
    else:
        payload = error(
            f"API returned no result for dxcc matching: {query.upper()}"
        )

    return payload


def get_calldata(payload, callsign, *args):
    if not HAMQTH_CALLSIGN or not HAMQTH_PASSWORD:
        public_data = dxcc(callsign.split()[0])
        if not public_data:
            return error("No public DXCC information found for that callsign.")
        payload.content = f"Public HamQTH DXCC data for {callsign.upper()}\n\n"
        payload.content += f"Country/entity: {public_data.get('name')}\n"
        payload.content += f"Continent: {public_data.get('continent')}\n"
        payload.content += f"ITU zone: {public_data.get('ituzone')}\n"
        payload.content += f"CQ zone: {public_data.get('cqzone')}\n\n"
        payload.content += (
            "Configure a free HamQTH account to see full callbook profile and grid data."
        )
        return payload
    data = calldata(callsign.split()[0])
    if data:
        payload.content = f"Data for {data.get('call', callsign.upper())} (HamQTH)\n\n"
        payload.content += (
            f"Callsign: {data.get('call', callsign.upper())} [ Aliases: {data.get('aliases') or 'none'} ]\n"
        )
        payload.content += f"Name: {data.get('name') or 'not listed'}\n"
        payload.content += f"Country: {data.get('country') or 'not listed'}\n"
        payload.content += f"State: {data.get('state') or 'not listed'}\n"
        payload.content += f"Grid: {data.get('grid') or 'not listed'}"
    else:
        payload = error(
            "No HamQTH callbook result. Callbook lookup requires a free HamQTH account."
        )

    return payload


def spot_timestamp(spot):
    value = str(spot.get("time", ""))
    try:
        timestamp = parsedate_to_datetime(value)
    except (ValueError, TypeError, OverflowError):
        try:
            timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except (ValueError, TypeError, OverflowError):
            return None
    return timestamp if timestamp.tzinfo else timestamp.replace(tzinfo=timezone.utc)


def spot_member(dxcall, callsigns):
    dxcall = str(dxcall).upper()
    if dxcall in callsigns:
        return dxcall
    return next((call for call in sorted(callsigns, key=lambda c: (-len(c), c))
                 if call in dxcall.split("/")), None)


def fetch_hamqth_spots(calls):
    """Run a paced background scan, keeping one newest DX spot per callsign."""
    calls = sorted(set(calls))
    if not calls:
        return 0, 0
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=24)
    latest = {}
    failed = 0
    successes = 0
    incomplete = False
    batches = [calls[i:i + 30] for i in range(0, len(calls), 30)]
    # A saturated 200-result response can require splitting batches. Keep
    # background scans bounded so extreme DX activity cannot monopolize the
    # worker for tens of minutes; any uncovered calls are retried next cycle.
    request_budget = max(6, min(16, len(batches) * 4))
    attempted = 0
    while batches:
        if attempted >= request_budget:
            incomplete = True
            break
        batch = batches.pop(0)
        attempted += 1
        try:
            response = fetch_spots_http(f"{HAMQTH_API}/spots",
                                        {"calls": ",".join(batch), "limit": 200})
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, dict) or not isinstance(data.get("spots"), list):
                raise ValueError("Invalid HamQTH spots response")
        except (requests.RequestException, ValueError):
            failed += 1
            logger.warning("HamQTH background spots batch failed", exc_info=True)
            continue
        successes += 1
        timestamps = []
        for spot in data["spots"]:
            if not isinstance(spot, dict):
                continue
            stamp = spot_timestamp(spot)
            if stamp is None:
                continue
            timestamps.append(stamp)
            call = spot_member(spot.get("dxcall", ""), batch)
            if call and cutoff <= stamp <= now:
                if call not in latest or stamp > latest[call][0]:
                    latest[call] = (stamp, spot)
        # Avoid silent truncation when a 200-result batch is dominated by a
        # very active callsign. Requery missing calls in smaller groups.
        missing = [call for call in batch if call not in latest]
        if missing and len(data["spots"]) >= 200 and (
                not timestamps or min(timestamps) > cutoff):
            if len(batch) > 1:
                if len(missing) == len(batch):
                    middle = len(batch) // 2
                    batches.extend([batch[:middle], batch[middle:]])
                else:
                    batches.append(missing)
            else:
                incomplete = True
    hamqth_spots.save(
        [(call, stamp.timestamp(), spot) for call, (stamp, spot) in latest.items()],
        successes, failed, incomplete)
    logger.info("HamQTH background refresh: %d watched, %d spots, "
                "%d successful batches, %d failed batches, incomplete=%s",
                len(calls), len(latest), successes, failed, incomplete)
    return successes, failed


async def hamqth_spot_watch():
    """Poll HamQTH separately; /spots only reads the saved SQLite results."""
    await client.wait_until_ready()
    next_full_poll = 0.0
    previously_covered = set()
    while not client.is_closed():
        calls = set(hamqth_watched_calls)
        new_calls = calls - previously_covered
        periodic = time.monotonic() >= next_full_poll
        due = sorted(calls if periodic else new_calls)
        hamqth_watch_changed.clear()
        if due:
            try:
                successes, failed = await asyncio.to_thread(fetch_hamqth_spots, due)
            except Exception:
                logger.exception("HamQTH background refresh unexpectedly failed")
                successes, failed = 0, 1
            previously_covered.update(due)
            previously_covered.intersection_update(calls)
            if periodic:
                next_full_poll = time.monotonic() + (
                    60 if failed and not successes else HAMQTH_SPOTS_REFRESH_SECONDS)
        elif periodic:
            next_full_poll = time.monotonic() + HAMQTH_SPOTS_REFRESH_SECONDS
        # The poll interval is intentionally independent of the six-hour
        # member roster refresh interval.
        timeout = min(10, max(0.1, next_full_poll - time.monotonic()))
        try:
            await asyncio.wait_for(hamqth_watch_changed.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            pass


def append_page_note(pages, note, limit=1850):
    """Keep brief credits and warnings with the last results page if possible."""
    if not note:
        return
    candidate = pages[-1] + "\n\n" + note if pages else note
    if not pages or len(candidate.encode("utf-16-le")) // 2 > limit:
        pages.append(note)
    else:
        pages[-1] = candidate


def get_spots(payload, query="", member_callsigns=None, *args):
    try:
        hours = int(query or 1)
        if not 1 <= hours <= 24:
            raise ValueError
    except (ValueError, TypeError):
        return error("Choose a lookback between 1 and 24 hours.")
    names = {call.strip().upper(): name for call, name in
             (member_callsigns.items() if isinstance(member_callsigns, dict) else
              ((call, "") for call in (member_callsigns or []))) if call.strip()}
    callsigns = sorted(set(DORC_CALLSIGNS) | set(names))
    if not callsigns:
        return error("No member callsigns found. Add a callsign to member nicknames or use /callsign set.")
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=hours)
    latest = {}
    hamqth_warning = None
    try:
        for call, spot in hamqth_spots.latest(callsigns, cutoff.timestamp()):
            stamp = spot_timestamp(spot)
            if stamp and cutoff <= stamp <= now:
                latest[call] = (stamp, spot)
        hamqth_warning = hamqth_spots.status(refresh_seconds=HAMQTH_SPOTS_REFRESH_SECONDS)
    except Exception:
        logger.warning("HamQTH cached spots unavailable", exc_info=True)
        hamqth_warning = "HamQTH cached spot storage is unavailable."
    reception_warning = None
    if reporter.enabled:
        try:
            for spot in reporter.latest(callsigns, cutoff.timestamp()):
                call = spot_member(spot["dxcall"], callsigns)
                stamp = spot_timestamp(spot)
                if call and stamp and cutoff <= stamp <= datetime.now(timezone.utc):
                    if call not in latest or stamp > latest[call][0]:
                        latest[call] = (stamp, spot)
            reception_warning = reporter.status(cutoff.timestamp())
        except Exception:
            logger.warning("PSK Reporter storage unavailable", exc_info=True)
            reception_warning = "PSK Reporter reception storage unavailable."
    def clean(value, width=64):
        return " ".join(str(value or "?").replace("`", "'").split())[:width]

    header = f"Recent spots of DORC members — last {hours}h (HamQTH" + (" + PSK Reporter/WSPR)" if reporter.enabled else ")")
    rows = []
    for call, (stamp, spot) in sorted(latest.items(), key=lambda item: item[1][0], reverse=True):
        rows.append([clean(names.get(call) or call), clean(spot.get("dxcall"), 20),
                     clean(spot.get("freq"), 14), clean(spot.get("mode"), 12),
                     clean(spot.get("spotter"), 20), stamp.strftime("%m-%d %H:%M"),
                     spot.get("source", "DX"), str(spot["snr"]) if spot.get("snr") is not None else "—"])
    headings = ["Display name", "Call", "kHz", "Mode", "Spotted by", "UTC", "Src", "dB"]
    pages = []
    current = []
    for row in rows:
        candidate = header + "\n\n" + tabulate(current + [row], headings)
        if len(candidate.encode("utf-16-le")) // 2 > 1850 and current:
            pages.append(header + "\n\n" + tabulate(current, headings))
            current = []
        current.append(row)
    if current:
        pages.append(header + "\n\n" + tabulate(current, headings))
    if not pages:
        pages.append(header + "\n\nNo recent spots found for the configured member callsigns.")
    notes = []
    if reporter.enabled:
        notes.append(PSKR_CREDIT)
        if reception_warning:
            notes.append(reception_warning)
    if hamqth_warning:
        notes.append(hamqth_warning)
    append_page_note(pages, "\n".join(notes))
    payload.content = pages[0]
    payload.pages = pages[1:]
    return payload


def _latest_measurement(data, value_keys):
    """Read the latest useful value from NOAA's JSON object or row formats."""
    if isinstance(data, dict):
        for key in value_keys:
            value = data.get(key)
            if value not in (None, ""):
                return data.get("time_tag", data.get("time")), value
        rows = data.get("data")
        if rows is not None:
            data = rows
    if not isinstance(data, list):
        return None, None

    rows = []
    if data and isinstance(data[0], list):
        headers = [str(value).lower() for value in data[0]]
        rows = [dict(zip(headers, row)) for row in data[1:] if isinstance(row, list)]
    else:
        rows = [row for row in data if isinstance(row, dict)]
    for row in reversed(rows):
        lowered = {str(key).lower(): value for key, value in row.items()}
        value = next(
            (lowered[key] for key in value_keys if lowered.get(key) not in (None, "")),
            None,
        )
        if value is not None:
            return lowered.get("time_tag", lowered.get("time")), value
    return None, None


def get_solar(payload, *args):
    flux_data = cached_json(
        "noaa:solar-flux",
        "https://services.swpc.noaa.gov/json/solar-radio-flux.json",
        ttl=900, stale=86400,
    )
    kp_data = cached_json(
        "noaa:planetary-k",
        "https://services.swpc.noaa.gov/products/noaa-planetary-k-index.json",
        ttl=300, stale=3600,
    )
    flux_time, flux = _latest_measurement(flux_data, ("adjusted", "flux", "sfi"))
    kp_time, kp = _latest_measurement(kp_data, ("kp_index", "kp", "k"))
    payload.content = "Current solar data (NOAA Space Weather Prediction Center):\n\n"
    rows = []
    if flux is not None:
        rows.append(["Solar radio flux (10.7 cm)", flux, flux_time or ""])
    if kp is not None:
        rows.append(["Planetary K index", kp, kp_time or ""])
    if rows:
        payload.content += tabulate(rows, ["Index", "Value", "As of UTC"])
    else:
        payload = error("NOAA returned no current solar readings.")

    return payload


def get_muf(payload, query, *args):
    query = query.split()
    if len(query) == 2:
        loc_from = query[0]
        loc_to = query[1]
    else:
        user_call = usercall(payload.author)
        if len(query) == 1 and user_call:
            loc_from = user_call["grid"]
            loc_to = query[0]
        else:
            payload = error("Invalid input. Try !help muf for usage")
            return payload
    # validate griddiness. If no gridditude, assume it's a callsign
    #   If no grid is available, it will come back blank and fail the check below.
    try:
        if not shared.isvalidgrid(loc_from) and shared.isvalidcallformat(
            loc_from
        ):
            lookup_from = loc_from
            loc_from = callsign_grid(loc_from)
            if loc_from is None:
                raise ValueError(f"Unable to find a grid for {lookup_from}")

        if not shared.isvalidgrid(loc_to) and shared.isvalidcallformat(loc_to):
            lookup_to = loc_to
            loc_to = callsign_grid(loc_to)
            if loc_to is None:
                raise ValueError(f"Unable to find a grid for {lookup_to}")

        if shared.isvalidgrid(loc_from) and shared.isvalidgrid(loc_to):
            payload.content = f"MUF from {loc_from.upper()} to {loc_to.upper()}:\n(Courtesy of KC2G/prop.kc2g.com)\n\n"
            muf = _data_cache.get(
                f"muf:{loc_from.upper()}:{loc_to.upper()}",
                lambda: kc2g.muf(loc_from.upper(), loc_to.upper()), 300, 1800,
            )
            tab = []
            header = ["MUF Short Path", "MUF Long Path"]
            row = [muf["muf_sp"], muf["muf_lp"]]
            tab.append(row)
            payload.content = payload.content + tabulate(tab, header)
        else:
            raise ValueError
    except ValueError as e:
        payload = error(str(e))
    return payload


def muf_usage():
    return """
    Get MUF (courtesy of KC2G / prop.kc2g.org)

    Returns the latest Maximum Usable Frequency between two grid squares via long & short paths.

    If a callsign is used for one or both locators, bot will attempt to find the operator's home grid via the HamQTH callbook.

    If your server display name is in the exact format "Name Callsign" i.e. "Tyler AG7SU" or "displayname AG7SU"
    you may omit a starting grid to use the grid associated with your callsign on HamQTH. e.g. `!muf W1AW`

    """


def callsign_grid(callsign):
    callsigndata = calldata(callsign)
    if (
        callsigndata
        and "grid" in callsigndata.keys()
        and len(callsigndata["grid"]) > 0
    ):
        return callsigndata["grid"]
    else:
        return None


def get_help(payload, query, *args):
    # commandmap also powers legacy prefix commands, but /help documents the
    # slash commands that users should run.
    query = query.split()
    payload.content = "Slash command usage:"
    if len(query) == 0:
        for key in commandmap.keys():
            command = (
                "\n\t"
                + key.replace("!", "/", 1)
                + " -- "
                + commandmap.get(key)[COMMANDMAP_SHORT_HELP]
            )
            payload.content += command
    else:
        # Help on a specific command
        # Show regular help if advanced is not available
        commandname = "!" + query[0].lstrip("!/")
        if commandname in commandmap.keys():
            command = (
                "\n\t"
                + commandname.replace("!", "/", 1)
                + " -- "
                + commandmap.get(commandname)[COMMANDMAP_SHORT_HELP]
            )
            payload.content += command
            if len(commandmap.get(commandname)) > COMMANDMAP_LONG_HELP_FUNC:
                payload.content += (
                    "\n\t"
                    + commandmap.get(commandname)[COMMANDMAP_LONG_HELP_FUNC]()
                )
        else:
            payload.content = (
                f"Command {commandname.replace('!', '/', 1)} not found. "
                "Try /help instead."
            )
    return payload


# Add commands here. Format:
#    '!command': [function_to_create_final_output], "Help text", detailed_usage_function_name
commandmap = {
    "!spots": [get_spots, "Show each member’s latest spot; optional lookback in hours (1–24)"],
    "!solar": [get_solar, "Get solar conditions"],
    "!call": [get_calldata, "Get callsign info with /call <callsign>"],
    "!dxcc": [get_dxcc, "Get DXCC info with /dxcc <query>"],
    "!muf": [
        get_muf,
        "Get maximum observed frequency between "
        "grid squares or callsigns with /muf <from_locator> <to_locator>",
        get_muf,
    ],
    "!help": [
        get_help,
        "Show commands. Use /help <command> for detailed help, if available.",
    ],
}


async def acknowledge_lookup(interaction):
    """Acknowledge before network or database work; never retry an expired token."""
    if interaction.response.is_done():
        return True
    try:
        await interaction.response.defer(thinking=True)
    except discord.NotFound as exc:
        if exc.code != 10062:
            raise
        age = (discord.utils.utcnow() - interaction.created_at).total_seconds()
        logger.warning("Discord lookup interaction expired before acknowledgement (age %.2fs)", age)
        return False
    return True


async def edit_lookup_response(interaction, **kwargs):
    try:
        await interaction.edit_original_response(**kwargs)
        return True
    except discord.NotFound as exc:
        if exc.code not in (10062, 10015, 10008):
            raise
        logger.warning("Discord lookup response is no longer available (code %s)", exc.code)
        return False


def run_lookup(function, payload, query, *args):
    token = cache_warnings.set(set())
    try:
        result = function(payload, query, *args)
        notices = cache_warnings.get()
        if notices:
            warning = "Warning: " + "; ".join(sorted(notices))
            if getattr(result, "pages", None):
                append_page_note(result.pages, warning)
            elif len((result.content + "\n\n" + warning).encode("utf-16-le")) // 2 <= 1850:
                result.content += "\n\n" + warning
            else:
                result.pages = [warning]
        return result
    finally:
        cache_warnings.reset(token)


async def send_command_result(interaction, function, query="", *args):
    """Acknowledge immediately, then run blocking lookups off the event loop."""
    if not await acknowledge_lookup(interaction):
        return
    payload = Payload()
    payload.author = interaction.user
    try:
        payload = await asyncio.to_thread(run_lookup, function, payload, query, *args)
        kwargs = payload.send()
        pages = getattr(payload, "pages", [])
    except Exception:
        # Keep service details and credentials out of public Discord messages.
        logger.exception("Slash command %s failed", function.__name__)
        kwargs = {"content": "That lookup failed. Please try again in a moment.", "embeds": []}
        pages = []
    if await edit_lookup_response(interaction, **kwargs):
        for page in pages:
            try:
                await interaction.followup.send(f"```{page}```", allowed_mentions=discord.AllowedMentions.none())
            except discord.NotFound:
                logger.warning("Discord lookup followup expired")
                break


@tree.command(name="spots", description="Show recent spots for DORC callsigns")
@discord.app_commands.describe(hours="Hours of recent activity (1–24; default 1)")
async def slash_spots(interaction: discord.Interaction, hours: discord.app_commands.Range[int, 1, 24] = 1):
    if not await acknowledge_lookup(interaction):
        return
    member_callsigns = {}
    if interaction.guild is not None:
        if interaction.guild.id not in guild_calls_snapshot:
            reception_roster_changed.set()
            message = ("I couldn't read the server member list. Check the "
                       "Guild Members intent and Discord connectivity; the "
                       "background scan will retry."
                       if interaction.guild.id in guild_roster_errors
                       else "The member callsign list is loading. "
                            "Try /spots again shortly.")
            await edit_lookup_response(interaction, content=message, embeds=[])
            return
        member_callsigns = dict(guild_calls_snapshot[interaction.guild.id])
    # If the roster changed during this command, the background collector will
    # pick it up independently; no network fetch occurs in this command.
    await send_command_result(interaction, get_spots, str(hours), member_callsigns)


@tree.command(name="solar", description="Show current solar conditions")
async def slash_solar(interaction: discord.Interaction):
    await send_command_result(interaction, get_solar)


@tree.command(name="call", description="Look up a callsign in the HamQTH callbook")
async def slash_call(interaction: discord.Interaction, callsign: str):
    await send_command_result(interaction, get_calldata, callsign)


@tree.command(name="dxcc", description="Look up a callsign or entity using HamQTH data")
async def slash_dxcc(interaction: discord.Interaction, query: str):
    await send_command_result(interaction, get_dxcc, query)


@tree.command(name="muf", description="Get the MUF between two grids or callsigns")
async def slash_muf(interaction: discord.Interaction, from_locator: str, to_locator: str):
    await send_command_result(interaction, get_muf, f"{from_locator} {to_locator}")


@tree.command(name="help", description="Show DORCbot commands")
async def slash_help(interaction: discord.Interaction, command: str = ""):
    await send_command_result(interaction, get_help, command)


callsign_commands = discord.app_commands.Group(
    name="callsign", description="Register the callsign DORCbot uses for you"
)
tree.add_command(callsign_commands)


@callsign_commands.command(name="set", description="Register or update your callsign")
async def callsign_set(interaction: discord.Interaction, callsign: str):
    if interaction.guild_id is None:
        await interaction.response.send_message(
            "Callsigns can only be registered inside a server.", ephemeral=True
        )
        return
    callsign = callsign.strip().upper()
    match = shared.isvalidcallformat(callsign)
    if not match or match.group(0) != callsign:
        await interaction.response.send_message(
            "Enter a valid amateur radio callsign, such as AG7SU.", ephemeral=True
        )
        return
    await asyncio.to_thread(
        callsign_store.set, interaction.guild_id, interaction.user.id, callsign
    )
    reception_roster_changed.set()
    await interaction.response.send_message(
        f"Your callsign is set to **{callsign}** for this server.", ephemeral=True
    )


@callsign_commands.command(name="show", description="Show your registered callsign")
async def callsign_show(interaction: discord.Interaction):
    if interaction.guild_id is None:
        await interaction.response.send_message(
            "Callsigns can only be viewed inside a server.", ephemeral=True
        )
        return
    callsign = await asyncio.to_thread(
        callsign_store.get, interaction.guild_id, interaction.user.id
    )
    if callsign:
        message = f"Your registered callsign is **{callsign}**."
    else:
        message = (
            "You don't have a registered callsign. DORCbot will detect callsigns "
            "in your server display name, or set one with `/callsign set`."
        )
    await interaction.response.send_message(message, ephemeral=True)


@callsign_commands.command(name="clear", description="Remove your registered callsign")
async def callsign_clear(interaction: discord.Interaction):
    if interaction.guild_id is None:
        await interaction.response.send_message(
            "Callsigns can only be cleared inside a server.", ephemeral=True
        )
        return
    removed = await asyncio.to_thread(
        callsign_store.remove, interaction.guild_id, interaction.user.id
    )
    if removed:
        reception_roster_changed.set()
    message = (
        "Your registered callsign was cleared. DORCbot will use your nickname if it contains one."
        if removed else "You don't have a registered callsign."
    )
    await interaction.response.send_message(message, ephemeral=True)


schedule = discord.app_commands.Group(
    name="schedule",
    description="Schedule club nets and event reminders",
)
tree.add_command(schedule)


def is_server_admin(interaction):
    return interaction.guild is not None and interaction.permissions.administrator


@schedule.command(name="create", description="Schedule an event or recurring net")
@discord.app_commands.choices(
    repeat=[
        discord.app_commands.Choice(name="One time", value="once"),
        discord.app_commands.Choice(name="Weekly net", value="weekly"),
    ]
)
@discord.app_commands.describe(
    title="Reminder name",
    start="Local date/time, for example 2026-11-15 19:00",
    timezone_name="IANA timezone, for example America/Los_Angeles",
    reminder_minutes="Minutes before start (0 posts at the start)",
)
@discord.app_commands.default_permissions(administrator=True)
async def schedule_create(
    interaction: discord.Interaction,
    title: str,
    start: str,
    timezone_name: str,
    repeat: str,
    reminder_minutes: discord.app_commands.Range[int, 0, 1440] = 15,
):
    if not is_server_admin(interaction):
        await interaction.response.send_message(
            "Only server administrators can schedule reminders.", ephemeral=True
        )
        return
    try:
        title = title.strip()
        if not title:
            raise ValueError("Enter a reminder title.")
        local_start, start_utc = parse_schedule_time(start, timezone_name)
        if start_utc <= datetime.now(timezone.utc):
            raise ValueError("Choose a start time in the future.")
        reminder_utc = start_utc - timedelta(minutes=reminder_minutes)
        reminder_id = await asyncio.to_thread(
            reminders.create,
            interaction.guild_id,
            interaction.channel_id,
            title,
            local_start,
            timezone_name,
            repeat,
            reminder_utc,
            interaction.user.id,
            reminder_minutes,
        )
    except ValueError as exc:
        await interaction.response.send_message(str(exc), ephemeral=True)
        return
    except Exception:
        logger.exception("Could not create scheduled reminder")
        await interaction.response.send_message(
            "Could not save that reminder. Please try again.", ephemeral=True
        )
        return

    await interaction.response.send_message(
        f"Scheduled **{title}** (ID `{reminder_id}`) in <#{interaction.channel_id}>. "
        f"It starts <t:{int(start_utc.timestamp())}:F>; I’ll remind this channel "
        f"{reminder_minutes} minute(s) beforehand."
    )


@schedule.command(name="list", description="List scheduled nets and events")
async def schedule_list(interaction: discord.Interaction):
    if interaction.guild_id is None:
        await interaction.response.send_message(
            "Schedules are available inside the server.", ephemeral=True
        )
        return
    rows = await asyncio.to_thread(reminders.list_for_guild, interaction.guild_id)
    if not rows:
        await interaction.response.send_message("No reminders are scheduled.")
        return
    lines = []
    for row in rows[:10]:
        local_start = datetime.fromisoformat(row["local_start"])
        stamp = int(
            local_start.replace(tzinfo=ZoneInfo(row["timezone"])).timestamp()
        )
        repeat = " · weekly" if row["recurrence"] == "weekly" else ""
        lines.append(
            f"`{row['id']}` **{row['title']}**{repeat} — "
            f"<t:{stamp}:F> in <#{row['channel_id']}>"
        )
    suffix = "\nShowing the next 10 only." if len(rows) > 10 else ""
    await interaction.response.send_message("\n".join(lines) + suffix)


@schedule.command(name="cancel", description="Cancel a scheduled reminder by ID")
@discord.app_commands.default_permissions(administrator=True)
async def schedule_cancel(interaction: discord.Interaction, reminder_id: int):
    if not is_server_admin(interaction):
        await interaction.response.send_message(
            "Only server administrators can cancel reminders.", ephemeral=True
        )
        return
    if interaction.guild_id is None:
        await interaction.response.send_message(
            "Schedules are available inside the server.", ephemeral=True
        )
        return
    cancelled = await asyncio.to_thread(
        reminders.cancel, interaction.guild_id, reminder_id
    )
    await interaction.response.send_message(
        "Reminder cancelled." if cancelled else "No active reminder found with that ID.",
        ephemeral=True,
    )


@client.event
async def on_ready():
    print(f"{client.user} has connected to Discord!")


@client.event
async def on_message(message):
    if message.author == client.user:
        return

    for pattern, emoji in reaction_rules:
        if pattern.search(message.content):
            try:
                await message.add_reaction(emoji)
            except discord.HTTPException:
                logger.exception(
                    "Could not add reaction for matching pattern %r",
                    pattern.pattern,
                )

    if prefix_commands_enabled and message.content.startswith("!"):
        async with message.channel.typing():
            command = re.search(r"(^.\w+)?\s?(.*)", message.content)
            payload = Payload()
            payload.author = message.author
            func = commandmap.get(command.group(1))
            if func is None:
                payload.content = (
                    "Unsupported command. Try asking for !help instead."
                )
            else:
                try:
                    payload = await asyncio.to_thread(
                        run_lookup, func[0], payload, command.group(2)
                    )
                except Exception:
                    logger.exception("Prefix command %s failed", command.group(1))
                    payload = error("That lookup failed. Please try again in a moment.")
        outgoing = await message.channel.send(**payload.send())
        for page in getattr(payload, "pages", []):
            await message.channel.send(f"```{page}```", allowed_mentions=discord.AllowedMentions.none())

        def wrapper(outgoing):
            def check(reaction, user):
                return reaction.message.id == outgoing.id

            return check

        check = wrapper(outgoing)

        try:
            await client.wait_for(
                "reaction_add", timeout=payload.delete_after, check=check
            )
        except asyncio.TimeoutError:
            await outgoing.delete()
            await message.delete()



if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("TOKEN is required; configure dorcbot/.env or the environment")
    client.run(TOKEN, log_handler=None)
