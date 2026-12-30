"""
Discord IB Volume Role-Demotion Bot (v2 - rolling per-member cycles)
------------------------------------------------------------
Each member's "month" runs from THEIR OWN join date, not a shared calendar
month. Every time this bot runs, it checks each trading member individually:

  - How many full months have passed since their cycle start?
  - If 0: not due yet, skip (this naturally protects new members during
    their first partial month).
  - If 1+: they need MIN_LOTS lots traded since their cycle start. If they
    meet it, their cycle quietly rolls forward with a fresh baseline. If
    not, they are immediately moved from the ELITE_ROLE_NAME role to the
    DEMOTE_TO_ROLE_NAME role (e.g. "Elite Student" -> "Freshman") - no
    grace period, and no kick from the server at all.

This works even if you update the CSV data irregularly - the bot always
calculates the correct number of months elapsed for each member.

Requirements:
    pip install discord.py gspread oauth2client python-dotenv python-dateutil
"""

import os
import logging
from datetime import datetime, date, timezone

import discord
from discord.ext import commands
import gspread
from oauth2client.service_account import ServiceAccountCredentials
from dateutil.relativedelta import relativedelta
from dotenv import load_dotenv

load_dotenv()

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
GUILD_ID = int(os.getenv("GUILD_ID"))
GOOGLE_CREDS_FILE = os.getenv("GOOGLE_CREDS_FILE", "credentials.json")
SHEET_NAME = os.getenv("SHEET_NAME", "IB Volume Tracker")

SHEET_MEMBER_MAPPING = "Member Mapping"
SHEET_RAW_PASTE = "Monthly Raw Paste"
SHEET_STATUS_OVERVIEW = "Status Overview"
SHEET_KICK_LOG = "Kick Log"
SHEET_SETTINGS = "Settings"
SHEET_RUN_HISTORY = "Run History"  # optional: create an empty tab with this name
SHEET_DRY_RUN_PREVIEW = "Dry Run Preview"  # created by the bot; overwritten by every dry run

LOG_CHANNEL_ID = os.getenv("LOG_CHANNEL_ID")
LOG_CHANNEL_ID = int(LOG_CHANNEL_ID) if LOG_CHANNEL_ID else None

NEW_MEMBER_ROLE_NAME = os.getenv("NEW_MEMBER_ROLE_NAME", "Freshman")
ELITE_ROLE_NAME = os.getenv("ELITE_ROLE_NAME", "Elite Student")
DEMOTE_TO_ROLE_NAME = os.getenv("DEMOTE_TO_ROLE_NAME", "Freshman")

# One-time safety switch for your first test only - not a per-run confirmation.
DRY_RUN = os.getenv("DRY_RUN", "true").lower() == "true"

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("volume-bot")

intents = discord.Intents.default()
intents.members = True
intents.message_content = True

bot = commands.Bot(command_prefix="!", intents=intents)


def get_client():
    scope = [
        "https://spreadsheets.google.com/feeds",
        "https://www.googleapis.com/auth/drive",
    ]
    creds = ServiceAccountCredentials.from_json_keyfile_name(GOOGLE_CREDS_FILE, scope)
    return gspread.authorize(creds)


def parse_date(value):
    """Parse a date from sheet cell content, handling a few common formats."""
    if not value:
        return None
    value = str(value).strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%m/%d/%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return None


def anchor_day_for(cycle_start, own_date):
    """The day of the month a member's cycle belongs on. own_date is their Join
    Date, or their Restart Date if that is later. Only differs from the stored
    cycle start when a shorter month pulled it back (31st -> 30th or 28th)."""
    if 28 <= cycle_start.day < own_date.day:
        return own_date.day
    return cycle_start.day


def add_months(start_date, months, anchor_day):
    """start_date + whole months, on anchor_day (or the last day of a shorter month)."""
    # relativedelta(day=31) means "the 31st, or the month's last day if there isn't one"
    return start_date + relativedelta(months=months, day=anchor_day)


def months_elapsed(start_date, today, anchor_day):
    """Number of full monthly cycles between start_date and today."""
    if today < start_date:
        return 0
    delta = relativedelta(today, start_date)
    months = delta.years * 12 + delta.months
    if months and add_months(start_date, months, anchor_day) > today:
        months -= 1
    return months


def read_records_lenient(ws):
    """Like get_all_records(), but tolerates blank/duplicate header cells (e.g. a
    grey note typed into row 1 of Member Mapping) by ignoring those columns."""
    values = ws.get_all_values()
    if not values:
        return []
    header = [str(h).strip() for h in values[0]]
    records = []
    for raw_row in values[1:]:
        record = {}
        for idx, name in enumerate(header):
            if name and name not in record:
                record[name] = raw_row[idx] if idx < len(raw_row) else ""
        records.append(record)
    return records


def parse_lots(value):
    """Parse a lots number from a sheet cell; accepts '1.5' or '1,5'. Returns None
    for blank, raises ValueError for something that isn't a number."""
    text = str(value).strip().replace(",", ".")
    if not text:
        return None
    return float(text)


async def run_kick_check(triggered_by: str = "scheduled", dry_run=None):
    # dry_run=None -> follow DRY_RUN from .env; True forces a preview for this run only.
    dry = DRY_RUN if dry_run is None else (dry_run or DRY_RUN)
    guild = bot.get_guild(GUILD_ID)
    if guild is None:
        logger.error("Guild not found. Check GUILD_ID.")
        return {"error": "Guild not found"}

    try:
        client = get_client()
        sh = client.open(SHEET_NAME)
        mapping_ws = sh.worksheet(SHEET_MEMBER_MAPPING)
        raw_ws = sh.worksheet(SHEET_RAW_PASTE)
        status_ws = sh.worksheet(SHEET_STATUS_OVERVIEW)
        kicklog_ws = sh.worksheet(SHEET_KICK_LOG)
        settings_ws = sh.worksheet(SHEET_SETTINGS)

        mapping_records = read_records_lenient(mapping_ws)
        raw_records = raw_ws.get_all_records()
        settings_records = settings_ws.get_all_records()
        previous_status_records = status_ws.get_all_records()
    except Exception as e:
        logger.exception("Failed to read sheet")
        return {"error": f"Sheet read failed: {e}"}

    # Build lookup of each member's last known cycle baseline from the previous run.
    # This is what makes cycles actually roll forward instead of resetting to join
    # date every single time.
    previous_cycle_by_discord_id = {}
    for row in previous_status_records:
        did = str(row.get("Discord ID", "")).strip()
        cycle_start_str = str(row.get("Cycle Start Date", "")).strip()
        cycle_vol_str = str(row.get("Cycle Start Volume", "")).strip()
        prev_status = str(row.get("Status", "")).strip()
        if did and cycle_start_str and prev_status in (
            "OK", "Not due yet", "ANOMALY - volume decreased, check CSV data",
            "Demoted", "Already demoted", "Would demote (dry run)", "Free pass",
            "Error - check this user_id in Monthly Raw Paste",
        ):
            parsed = parse_date(cycle_start_str)
            if parsed:
                try:
                    cycle_vol = float(cycle_vol_str) if cycle_vol_str else 0.0
                except ValueError:
                    cycle_vol = 0.0
                previous_cycle_by_discord_id[did] = (parsed, cycle_vol)

    min_lots = 1.0
    for row in settings_records:
        if str(row.get("Setting", "")).strip() == "Minimum Lots Per Month":
            try:
                min_lots = float(row.get("Value", 1))
            except (ValueError, TypeError):
                pass

    # Optional free-pass window (Settings tab: "Free Pass Start" / "Free Pass End").
    # Any member whose monthly check falls due INSIDE this window is not judged.
    free_start = free_end = None
    for row in settings_records:
        name = str(row.get("Setting", "")).strip()
        if name == "Free Pass Start":
            free_start = parse_date(str(row.get("Value", "")).strip())
        elif name == "Free Pass End":
            free_end = parse_date(str(row.get("Value", "")).strip())
    if (free_start is None) != (free_end is None) or (free_start and free_end and free_start > free_end):
        logger.warning("Free Pass Start/End incomplete or invalid - free pass ignored")
        free_start = free_end = None

    # Read the CSV paste. Rows we cannot trust are remembered by user_id so those
    # members are flagged and skipped (never silently treated as 0 lots):
    #  - unreadable volume (text, stray symbols, comma decimals)
    #  - the same user_id on more than one row (which row is right?)
    volume_by_user_id = {}
    bad_volume_ids = set()
    duplicate_ids = set()
    for row in raw_records:
        uid = str(row.get("user_id", "")).strip().lower()
        if not uid:
            continue
        try:
            vol = float(row.get("volume", 0) or 0)
        except (ValueError, TypeError):
            bad_volume_ids.add(uid)
            continue
        if uid in volume_by_user_id:
            duplicate_ids.add(uid)
        volume_by_user_id[uid] = vol

    today = datetime.now(timezone.utc).date()
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    results = {"kicked": [], "ok": [], "free_pass": [], "not_due": [], "skipped_not_found": [], "errors": []}
    anchor_days = {}  # discord_id -> day of the month their cycle belongs on
    history_meta = {}  # discord_id -> (broker_id, judged cycle start, judged baseline)
    status_rows = []  # rows to write to Status Overview (overwrites each run)

    for row in mapping_records:
        discord_id_raw = str(row.get("Discord ID", "")).strip()
        broker_id = str(row.get("Broker user_id", "")).strip()
        username = str(row.get("Discord Username", "")).strip()
        exempt = str(row.get("Exempt (Y/N)", "")).strip().upper() == "Y"
        join_date = parse_date(row.get("Join Date", ""))

        if not discord_id_raw:
            continue

        # No broker account = owner's friend / non-trader -> always exempt, never evaluated
        if not broker_id:
            status_rows.append([discord_id_raw, username, "", "", "", "", "", "", "Exempt (no broker account)", now_str])
            continue

        if exempt:
            status_rows.append([discord_id_raw, username, "", "", "", "", "", "", "Exempt", now_str])
            continue

        if join_date is None:
            results["errors"].append(f"{username or discord_id_raw}: invalid or missing Join Date")
            status_rows.append([discord_id_raw, username, "", "", "", "", "", "", "Error - invalid join date", now_str])
            continue

        # Optional per-member minimum (Member Mapping > "Min Lots Override").
        # Blank = use the global minimum from Settings.
        member_min = min_lots
        try:
            override = parse_lots(row.get("Min Lots Override", ""))
            if override is not None:
                member_min = override
        except ValueError:
            results["errors"].append(
                f"{username or discord_id_raw}: 'Min Lots Override' is not a number "
                f"('{row.get('Min Lots Override')}') - skipped"
            )
            status_rows.append([discord_id_raw, username, "", "", "", "", "", "", "Error - invalid min lots override", now_str])
            continue

        # Optional "Restart Date": start a brand-new cycle for this member on that date.
        restart_raw = str(row.get("Restart Date", "")).strip()
        restart_date = parse_date(restart_raw) if restart_raw else None
        if restart_raw and restart_date is None:
            results["errors"].append(
                f"{username or discord_id_raw}: 'Restart Date' '{restart_raw}' is not a valid date - skipped"
            )
            status_rows.append([discord_id_raw, username, "", "", "", "", "", "", "Error - invalid restart date", now_str])
            continue

        if broker_id.lower() in bad_volume_ids or broker_id.lower() in duplicate_ids:
            reason = ("volume is not a readable number" if broker_id.lower() in bad_volume_ids
                      else "user_id appears on more than one row")
            results["errors"].append(
                f"{username or discord_id_raw}: CSV problem for '{broker_id}' ({reason}) - skipped"
            )
            # Keep the member's stored cycle intact so the next (clean) run continues
            # from the same baseline instead of restarting from the join date.
            prev = previous_cycle_by_discord_id.get(discord_id_raw)
            status_rows.append([
                discord_id_raw, username,
                str(prev[0]) if prev else "", prev[1] if prev else "",
                "", "", "", "", "Error - check this user_id in Monthly Raw Paste", now_str
            ])
            continue

        current_volume = volume_by_user_id.get(broker_id.lower())
        if current_volume is None:
            # Not in the CSV at all = never traded. Treat as 0 lots so the normal cycle
            # rules apply. If they had volume on record before, the anomaly check below
            # flags it instead (a vanished row usually means an incomplete CSV paste).
            current_volume = 0.0

        # Cycle baseline: use the last confirmed baseline from the previous run if we
        # have one, otherwise this is their very first check - start from join date
        # with a baseline volume of 0.
        if discord_id_raw in previous_cycle_by_discord_id:
            cycle_start_date, cycle_start_volume = previous_cycle_by_discord_id[discord_id_raw]
        else:
            cycle_start_date, cycle_start_volume = join_date, 0.0

        # Restart: if a Restart Date is set and is later than the cycle we have on
        # record, begin a fresh cycle on that date. The baseline is their lifetime
        # volume right now, so lots traded BEFORE the restart don't count toward the
        # new (possibly higher) requirement. Runs only once: after this the stored
        # cycle start equals the restart date, so the condition is no longer true.
        if restart_date is not None and cycle_start_date < restart_date:
            cycle_start_date, cycle_start_volume = restart_date, current_volume

        history_meta[discord_id_raw] = (broker_id, cycle_start_date, cycle_start_volume)

        # Anomaly check: cumulative volume should never go DOWN. If it did, the
        # CSV pasted this run is likely stale, filtered, or otherwise wrong - skip
        # evaluating this person entirely rather than risk a wrongful kick on bad data.
        if current_volume < cycle_start_volume:
            results["errors"].append(
                f"{username or discord_id_raw}: volume dropped from {cycle_start_volume} to "
                f"{current_volume} since last check - looks like bad/stale CSV data, skipped"
            )
            status_rows.append([
                discord_id_raw, username, str(cycle_start_date), cycle_start_volume,
                current_volume, current_volume - cycle_start_volume, "", "",
                "ANOMALY - volume decreased, check CSV data", now_str
            ])
            continue

        anchor_day = anchor_day_for(cycle_start_date, max(join_date, restart_date or join_date))
        anchor_days[discord_id_raw] = anchor_day
        elapsed = months_elapsed(cycle_start_date, today, anchor_day)
        required = member_min

        if elapsed < 1:
            results["not_due"].append(username or discord_id_raw)
            status_rows.append([
                discord_id_raw, username, str(cycle_start_date), cycle_start_volume,
                current_volume, round(current_volume - cycle_start_volume, 4), elapsed, required,
                "Not due yet", now_str
            ])
            continue

        volume_this_cycle = round(current_volume - cycle_start_volume, 4)

        # Free pass: if this member's first due date (cycle start + 1 month) falls inside
        # the free-pass window, nobody is judged for it. The cycle rolls forward
        # (anchored to their own date) and the baseline resets to current volume, so
        # lots from the free-pass period do not count toward the next cycle.
        if free_start and free_start <= add_months(cycle_start_date, 1, anchor_day) <= free_end:
            results["free_pass"].append(username or discord_id_raw)
            status_rows.append([
                discord_id_raw, username, str(add_months(cycle_start_date, elapsed, anchor_day)),
                current_volume, current_volume, volume_this_cycle, elapsed, required,
                "Free pass", now_str
            ])
            continue

        if volume_this_cycle >= required:
            results["ok"].append(username or discord_id_raw)
            # Roll the cycle forward on the member's own fixed anchor date (start date +
            # whole months), with the current volume as the new baseline.
            # NOTE: if this check runs several days after the due date, lots traded in
            # that gap are already inside the baseline and are not counted in the next
            # cycle. Running close to the due date keeps that gap small.
            new_cycle_start_date = add_months(cycle_start_date, elapsed, anchor_day)
            status_rows.append([
                discord_id_raw, username, str(new_cycle_start_date), current_volume,
                current_volume, volume_this_cycle, elapsed, required,
                "OK", now_str
            ])
            continue

        # Below required - demote role instead of kicking
        member = guild.get_member(int(discord_id_raw)) if discord_id_raw.isdigit() else None
        if member is None and discord_id_raw.isdigit():
            try:
                member = await guild.fetch_member(int(discord_id_raw))
            except discord.NotFound:
                results["skipped_not_found"].append(discord_id_raw)
                status_rows.append([
                    discord_id_raw, username, str(cycle_start_date), cycle_start_volume,
                    current_volume, volume_this_cycle, elapsed, required,
                    "Not in server", now_str
                ])
                continue
            except Exception as e:
                results["errors"].append(f"Row for {username}: fetch_member failed: {e}")
                continue

        # Only act on members who currently hold the Elite role. Anyone already
        # moved to Freshman (or who never had Elite) is skipped - no repeat
        # demotion, no duplicate Kick Log row, not counted again.
        elite_role = discord.utils.get(guild.roles, name=ELITE_ROLE_NAME)
        if elite_role is None:
            results["errors"].append(
                f"Could not find role '{ELITE_ROLE_NAME}' - check ELITE_ROLE_NAME in .env"
            )
            status_rows.append([
                discord_id_raw, username, str(cycle_start_date), cycle_start_volume,
                current_volume, volume_this_cycle, elapsed, required,
                "Error - elite role not found", now_str
            ])
            continue
        if elite_role not in member.roles:
            status_rows.append([
                discord_id_raw, username, str(cycle_start_date), cycle_start_volume,
                current_volume, volume_this_cycle, elapsed, required,
                "Already demoted", now_str
            ])
            continue

        if dry:
            logger.info(
                f"[DRY RUN] Would demote {member or discord_id_raw} from '{ELITE_ROLE_NAME}' "
                f"to '{DEMOTE_TO_ROLE_NAME}' "
                f"(needed {required} lots over {elapsed} month(s), had {volume_this_cycle})"
            )
            status_rows.append([
                discord_id_raw, username, str(cycle_start_date), cycle_start_volume,
                current_volume, volume_this_cycle, elapsed, required,
                "Would demote (dry run)", now_str
            ])
            continue

        try:
            demote_role = discord.utils.get(guild.roles, name=DEMOTE_TO_ROLE_NAME)
            if demote_role is None:
                results["errors"].append(
                    f"Could not find role '{DEMOTE_TO_ROLE_NAME}' to demote {member} into"
                )
                status_rows.append([
                    discord_id_raw, username, str(cycle_start_date), cycle_start_volume,
                    current_volume, volume_this_cycle, elapsed, required,
                    "Error - demote role not found", now_str
                ])
                continue

            await member.remove_roles(
                elite_role,
                reason=f"Below required volume: {volume_this_cycle} / {required} lots over {elapsed} month(s)"
            )
            if demote_role not in member.roles:
                await member.add_roles(
                    demote_role,
                    reason=f"Below required volume: {volume_this_cycle} / {required} lots over {elapsed} month(s)"
                )

            results["kicked"].append(f"{member} (needed {required}, had {volume_this_cycle})")
            kicklog_ws.append_row([
                now_str, discord_id_raw, username, elapsed, required, volume_this_cycle,
                f"Below required volume for elapsed period - moved '{ELITE_ROLE_NAME}' -> '{DEMOTE_TO_ROLE_NAME}'"
            ])
            status_rows.append([
                discord_id_raw, username, str(cycle_start_date), cycle_start_volume,
                current_volume, volume_this_cycle, elapsed, required,
                "Demoted", now_str
            ])
        except discord.Forbidden:
            results["errors"].append(f"Missing permission to change roles for {member}")
        except Exception as e:
            results["errors"].append(f"Role change failed for {member}: {e}")

    # Rewrite the result tab fully each run (simple, avoids stale rows). A live run
    # writes Status Overview, which is the bot's memory of every cycle. A dry run must
    # never touch that memory, so it writes the Dry Run Preview tab instead. Written as
    # ONE batched write instead of one API call per row, to avoid hitting Google's
    # per-minute write quota on servers with many members.
    result_tab = SHEET_DRY_RUN_PREVIEW if dry else SHEET_STATUS_OVERVIEW
    try:
        header = [
            "Discord ID", "Discord Username", "Cycle Start Date", "Cycle Start Volume",
            "Current Volume", "Volume This Cycle", "Months Elapsed", "Lots Required",
            "Status", "Last Checked", "Next Due Date"
        ]
        # Next Due Date = cycle start + 1 month, for members still on an active cycle.
        with_due = []
        for r in status_rows:
            nd = ""
            if r[8] in ("OK", "Not due yet", "Free pass"):
                start = parse_date(str(r[2]))
                if start:
                    nd = str(add_months(start, 1, anchor_days.get(r[0], start.day)))
            with_due.append(list(r) + [nd])
        if dry:
            try:
                preview_ws = sh.worksheet(SHEET_DRY_RUN_PREVIEW)
            except gspread.WorksheetNotFound:
                preview_ws = sh.add_worksheet(
                    title=SHEET_DRY_RUN_PREVIEW, rows=len(with_due) + 1, cols=len(header)
                )
            preview_ws.clear()
            # Google refuses writes past the last row, so fit the tab to today's list.
            preview_ws.resize(rows=len(with_due) + 1, cols=len(header))
            # RAW keeps long Discord IDs as text in this unformatted tab.
            preview_ws.update([header] + with_due, value_input_option="RAW")
        else:
            status_ws.clear()
            status_ws.update([header] + with_due, value_input_option="USER_ENTERED")
    except Exception as e:
        results["errors"].append(f"Failed to update {result_tab}: {e}")

    # Append-only audit trail (optional tab "Run History"): one row per member per
    # run, never overwritten, so a disputed result can be traced afterwards.
    try:
        try:
            history_ws = sh.worksheet(SHEET_RUN_HISTORY)
        except Exception:
            history_ws = None
            logger.warning(f"Tab '{SHEET_RUN_HISTORY}' not found - skipping run history (create an empty tab to enable it)")
        if history_ws is not None:
            run_mode = "DRY RUN" if dry else "LIVE"
            history_rows = []
            for r in status_rows:
                broker, j_start, j_base = history_meta.get(str(r[0]), ("", "", ""))
                history_rows.append([
                    now_str, run_mode, triggered_by, r[0], r[1], broker, r[4],
                    str(j_start), j_base, r[5], r[7], r[6], r[8], r[2], r[3],
                ])
            if not history_ws.row_values(1):
                history_ws.append_row([
                    "Run Time", "Mode", "Triggered By", "Discord ID", "Discord Username",
                    "Broker user_id", "CSV Volume", "Judged Cycle Start", "Judged Baseline",
                    "Volume This Cycle", "Lots Required", "Months Elapsed", "Status",
                    "New Cycle Start", "New Baseline",
                ])
            history_ws.append_rows(history_rows, value_input_option="USER_ENTERED")
    except Exception as e:
        results["errors"].append(f"Failed to write Run History: {e}")

    await post_summary(results, triggered_by, dry)

    if results["errors"]:
        for err in results["errors"]:
            logger.error(f"Detail: {err}")

    if not results["kicked"] and not results["errors"]:
        logger.info("Check complete: no members needed demoting.")
    else:
        logger.info(
            f"Check complete: demoted={len(results['kicked'])}, "
            f"ok={len(results['ok'])}, not_due={len(results['not_due'])}, "
            f"errors={len(results['errors'])}"
        )

    return results


async def post_summary(results, triggered_by, dry=None):
    if not LOG_CHANNEL_ID:
        return
    channel = bot.get_channel(LOG_CHANNEL_ID)
    if channel is None:
        return

    mode = "DRY RUN" if (DRY_RUN if dry is None else dry) else "LIVE"
    lines = [f"**Volume check complete** ({mode}, triggered by: {triggered_by})"]
    lines.append(f"Demoted: {len(results.get('kicked', []))}")
    lines.append(f"OK: {len(results.get('ok', []))}")
    lines.append(f"Not due yet: {len(results.get('not_due', []))}")
    if results.get("free_pass"):
        lines.append(f"Free pass: {len(results['free_pass'])}")
    lines.append(f"Not found in server: {len(results.get('skipped_not_found', []))}")
    if results.get("errors"):
        lines.append(f"Errors: {len(results['errors'])}")
        for err in results["errors"][:10]:
            lines.append(f"  - {err}")
    if results.get("kicked"):
        lines.append("\n**Demoted users:**")
        for k in results["kicked"][:20]:
            lines.append(f"  - {k}")

    await channel.send("\n".join(lines))


@bot.command(name="swaprole")
@commands.has_permissions(manage_roles=True)
async def swaprole(ctx, *, role_names: str):
    """Usage: !swaprole Old Role Name -> New Role Name"""
    if "->" not in role_names:
        await ctx.send("Usage: `!swaprole Old Role Name -> New Role Name`")
        return

    old_name, new_name = [part.strip() for part in role_names.split("->", 1)]
    old_role = discord.utils.get(ctx.guild.roles, name=old_name)
    new_role = discord.utils.get(ctx.guild.roles, name=new_name)

    if old_role is None:
        await ctx.send(f"Couldn't find a role named '{old_name}'.")
        return
    if new_role is None:
        await ctx.send(f"Couldn't find a role named '{new_name}'.")
        return

    await ctx.send(f"Swapping '{old_name}' -> '{new_name}' for all members... this may take a moment.")
    changed = 0
    errors = 0
    async for member in ctx.guild.fetch_members(limit=None):
        if old_role in member.roles:
            try:
                await member.remove_roles(old_role, reason=f"Bulk swap to {new_name}")
                await member.add_roles(new_role, reason=f"Bulk swap from {old_name}")
                changed += 1
            except Exception as e:
                errors += 1
                logger.error(f"Failed to swap role for {member}: {e}")

    await ctx.send(f"Done. Swapped {changed} member(s) from '{old_name}' to '{new_name}'. Errors: {errors}")


@bot.command(name="norole")
@commands.has_permissions(manage_roles=True)
async def norole(ctx):
    """Lists members with no roles at all (besides the default @everyone). Read-only, changes nothing."""
    await ctx.send("Checking for members with no roles... this may take a moment.")
    no_role_members = []
    async for member in ctx.guild.fetch_members(limit=None):
        if not member.bot and len(member.roles) <= 1:  # only @everyone
            no_role_members.append(f"{member} ({member.id})")

    if not no_role_members:
        await ctx.send("Everyone has at least one role.")
        return

    header = f"Found {len(no_role_members)} member(s) with no role:\n"
    body = "\n".join(no_role_members)
    full_message = header + body

    # Discord messages cap at 2000 chars - split into chunks if needed
    if len(full_message) <= 2000:
        await ctx.send(full_message)
    else:
        await ctx.send(header)
        chunk = ""
        for line in no_role_members:
            if len(chunk) + len(line) + 1 > 1900:
                await ctx.send(chunk)
                chunk = ""
            chunk += line + "\n"
        if chunk:
            await ctx.send(chunk)


@bot.command(name="backfillroles")
@commands.has_permissions(manage_roles=True)
async def backfillroles(ctx, *, role_name: str = None):
    """Usage: !backfillroles [Role Name] - defaults to NEW_MEMBER_ROLE_NAME if omitted"""
    target_name = role_name.strip() if role_name else NEW_MEMBER_ROLE_NAME
    role = discord.utils.get(ctx.guild.roles, name=target_name)
    if role is None:
        await ctx.send(f"Couldn't find a role named '{target_name}'.")
        return

    await ctx.send(f"Assigning '{target_name}' to all members missing it... this may take a moment.")
    assigned = 0
    async for member in ctx.guild.fetch_members(limit=None):
        if role not in member.roles and not member.bot:
            try:
                await member.add_roles(role, reason="Backfill - existing member missing role")
                assigned += 1
            except Exception as e:
                logger.error(f"Failed to assign role to {member}: {e}")

    await ctx.send(f"Done. Assigned '{target_name}' to {assigned} member(s) who didn't have it.")


@bot.command(name="checkvolumes")
@commands.has_permissions(manage_roles=True)
async def checkvolumes(ctx, option: str = ""):
    # "!checkvolumes dry" (or "preview") = preview only for this run: no role and no
    # stored cycle is changed, whatever DRY_RUN says in .env. Plain "!checkvolumes"
    # follows .env.
    preview = option.strip().lower() in ("dry", "preview")
    is_dry = preview or DRY_RUN
    await ctx.send(f"Running volume check now... ({'DRY RUN' if is_dry else 'LIVE'})")
    results = await run_kick_check(triggered_by=f"manual by {ctx.author}", dry_run=preview)
    if "error" in results:
        await ctx.send(f"Error: {results['error']}")
        return
    await ctx.send(
        f"Done. Demoted: {len(results['kicked'])}, OK: {len(results['ok'])}, "
        f"Free pass: {len(results['free_pass'])}, "
        f"Not due: {len(results['not_due'])}, Not found: {len(results['skipped_not_found'])}, "
        f"Errors: {len(results['errors'])}"
    )
    if is_dry:
        await ctx.send(
            f"This was only a test. See the '{SHEET_DRY_RUN_PREVIEW}' tab for the results. "
            "No roles or cycles were changed."
        )


# Statuses in Status Overview that carry a usable stored cycle. Must stay the same
# as the list inside run_kick_check.
STORED_CYCLE_STATUSES = (
    "OK", "Not due yet", "ANOMALY - volume decreased, check CSV data",
    "Demoted", "Already demoted", "Would demote (dry run)", "Free pass",
    "Error - check this user_id in Monthly Raw Paste",
)
UPCOMING_DEFAULT_DAYS = 7
UPCOMING_MAX_DAYS = 60


def read_upcoming_data():
    """Read (never write) the four tabs that !upcoming needs."""
    sh = get_client().open(SHEET_NAME)
    return [
        read_records_lenient(sh.worksheet(name))
        for name in (SHEET_MEMBER_MAPPING, SHEET_STATUS_OVERVIEW, SHEET_RAW_PASTE, SHEET_SETTINGS)
    ]


def read_plain_number(value):
    """A number as typed in the sheet. Blank = 0. None if unreadable or written with a
    comma (Google's reader would turn '0,62' into 62, so never guess)."""
    text = str(value).strip()
    if "," in text:
        return None
    try:
        return float(text or 0)
    except ValueError:
        return None


def format_lots(value):
    """1.5 -> '1.5', 1.0 -> '1'. Keeps 4 decimals so 0.996 never looks like 1."""
    return f"{value:.4f}".rstrip("0").rstrip(".")


def read_upcoming_settings(settings_records):
    """Returns (minimum lots, free pass start, free pass end), read as run_kick_check does."""
    values = {str(r.get("Setting", "")).strip(): r.get("Value", "") for r in settings_records}
    try:
        min_lots = float(gspread.utils.numericise(values.get("Minimum Lots Per Month", 1)))
    except (ValueError, TypeError):
        min_lots = 1.0
    free_start = parse_date(values.get("Free Pass Start", ""))
    free_end = parse_date(values.get("Free Pass End", ""))
    if not free_start or not free_end or free_start > free_end:
        free_start = free_end = None
    return min_lots, free_start, free_end


def find_upcoming(mapping_records, status_records, raw_records, settings_records, has_elite, today, days):
    """Work out who is due and their lots so far, using the same rules as run_kick_check.
    has_elite(discord_id) says whether that person holds the Elite role now.
    Returns (due, problems). due is sorted by date; each item is a dict with due_date,
    name, lots (None if the CSV can't be trusted for them), required and notes."""
    min_lots, free_start, free_end = read_upcoming_settings(settings_records)

    stored = {}
    for row in status_records:
        did = str(row.get("Discord ID", "")).strip()
        status = str(row.get("Status", "")).strip()
        start = parse_date(row.get("Cycle Start Date", ""))
        if did and start and status in STORED_CYCLE_STATUSES:
            stored[did] = (start, read_plain_number(row.get("Cycle Start Volume", "")), status)

    volumes, duplicate_ids = {}, set()
    for row in raw_records:
        uid = str(row.get("user_id", "")).strip().lower()
        if uid in volumes:
            duplicate_ids.add(uid)
        if uid:
            volumes[uid] = read_plain_number(row.get("volume", ""))

    due, problems = [], []
    for row in mapping_records:
        did = str(row.get("Discord ID", "")).strip()
        name = str(row.get("Discord Username", "")).strip() or did
        broker_id = str(row.get("Broker user_id", "")).strip().lower()
        exempt = str(row.get("Exempt (Y/N)", "")).strip().upper() == "Y"
        if not did or exempt or not broker_id or not has_elite(did):
            continue

        join_date = parse_date(row.get("Join Date", ""))
        restart_raw = str(row.get("Restart Date", "")).strip()
        restart_date = parse_date(restart_raw)
        if join_date is None:
            problems.append(f"{name}: Join Date is missing or not a valid date")
            continue
        try:
            override = parse_lots(row.get("Min Lots Override", ""))
        except ValueError:
            problems.append(f"{name}: Min Lots Override is not a number")
            continue
        if restart_raw and restart_date is None:
            problems.append(f"{name}: Restart Date is not a valid date")
            continue

        start, baseline, status = stored.get(did, (join_date, 0.0, ""))
        volume = volumes.get(broker_id, 0.0)
        notes = []
        if restart_date is not None and start < restart_date:
            # run_kick_check takes the baseline from the CSV used in the next live run
            start, baseline = restart_date, volume
            notes.append("restart: lots count from the next real check")
        elif status in ("Demoted", "Already demoted"):
            notes.append("has Elite again but no new Restart Date")

        due_date = add_months(start, 1, anchor_day_for(start, max(join_date, restart_date or join_date)))
        if due_date > today + relativedelta(days=days):
            continue

        lots = None
        if broker_id in duplicate_ids:
            notes.append("on more than one CSV row")
        elif volume is None or baseline is None:
            notes.append("lots not readable, use a dot like 0.62")
        elif volume < baseline:
            notes.append("CSV looks old or incomplete")
        else:
            lots = round(volume - baseline, 4)
        if broker_id not in volumes:
            notes.append("not in the CSV")
        if free_start and free_start <= due_date <= free_end:
            notes.append("free pass")
        due.append({
            "due_date": due_date, "name": name, "lots": lots,
            "required": min_lots if override is None else override, "notes": notes,
        })
    due.sort(key=lambda item: (item["due_date"], item["name"].lower()))
    return due, problems


def latest_csv_trade(raw_records):
    """Newest last_trade_activity in the pasted CSV: a hint of how fresh the lots are."""
    dates = [parse_date(str(r.get("last_trade_activity", "")).strip()[:10]) for r in raw_records]
    return max((d for d in dates if d), default=None)


def format_upcoming(due, problems, today, days, latest_trade=None):
    """Turn the result into messages that fit Discord's 2000 character limit."""
    def line(item):
        text = f"- {item['due_date']:%d-%m-%Y}: {discord.utils.escape_markdown(item['name'])} - "
        lots, required = item["lots"], item["required"]
        if lots is None:
            text += "**lots unknown**"
        else:
            text += f"{format_lots(lots)} / {format_lots(required)} lots"
            text += " \u2705" if lots >= required else f", **needs {format_lots(required - lots)} more**"
        return text + (f" ({'; '.join(item['notes'])})" if item["notes"] else "")

    lines = [f"**Upcoming volume checks** (today is {today:%d-%m-%Y} UTC)"]
    now_due = [line(i) for i in due if i["due_date"] <= today]
    later = [line(i) for i in due if i["due_date"] > today]
    if now_due:
        lines += [f"**Due now: {len(now_due)}**"] + now_due
    if later:
        lines += [f"**Due in the next {days} day(s): {len(later)}**"] + later
    if not due:
        lines.append(f"Nobody is due now or in the next {days} day(s).")
    if problems:
        lines += ["**Fix these in Member Mapping:**"]
        lines += [f"- {discord.utils.escape_markdown(p)}" for p in problems]
    if due:
        fresh = f" (newest trade in it: {latest_trade:%d-%m-%Y})" if latest_trade else ""
        lines.append(f"Lots come from the last CSV pasted in the sheet{fresh}. Compare with the broker report.")
    lines.append("This is only a list. No roles were changed.")

    messages, chunk = [], ""
    for text in lines:
        text = text[:500]
        if len(chunk) + len(text) + 1 > 1900:
            messages.append(chunk)
            chunk = ""
        chunk += text + "\n"
    messages.append(chunk)
    return messages


@bot.command(name="upcoming")
@commands.has_permissions(manage_roles=True)
async def upcoming(ctx, days: str = str(UPCOMING_DEFAULT_DAYS)):
    """Usage: !upcoming [days] - lists Elite members due for a check and their lots so far. Read-only."""
    if not (days.isascii() and days.isdigit() and int(days) <= UPCOMING_MAX_DAYS):
        await ctx.send(f"Usage: `!upcoming` or `!upcoming 14` (0 to {UPCOMING_MAX_DAYS} days)")
        return

    guild = bot.get_guild(GUILD_ID)
    elite_role = discord.utils.get(guild.roles, name=ELITE_ROLE_NAME) if guild else None
    if elite_role is None:
        await ctx.send(f"Error: couldn't find the server or the role '{ELITE_ROLE_NAME}'. Check .env.")
        return
    try:
        mapping, status, raw, settings = read_upcoming_data()
    except Exception as e:
        logger.exception("Failed to read sheet for !upcoming")
        await ctx.send(f"Error: Sheet read failed: {e}")
        return

    elite_ids = {str(member.id) for member in elite_role.members}
    today = datetime.now(timezone.utc).date()  # same clock as !checkvolumes
    due, problems = find_upcoming(
        mapping, status, raw, settings, elite_ids.__contains__, today, int(days)
    )
    for message in format_upcoming(due, problems, today, int(days), latest_csv_trade(raw)):
        await ctx.send(message, allowed_mentions=discord.AllowedMentions.none())


@bot.event
async def on_member_join(member: discord.Member):
    role = discord.utils.get(member.guild.roles, name=NEW_MEMBER_ROLE_NAME)
    if role is None:
        logger.error(
            f"Could not assign role: no role named '{NEW_MEMBER_ROLE_NAME}' found in this server."
        )
        return
    try:
        await member.add_roles(role, reason="Auto-assigned on join")
        logger.info(f"Assigned '{NEW_MEMBER_ROLE_NAME}' role to new member {member}.")
    except discord.Forbidden:
        logger.error(
            f"Missing permission to assign '{NEW_MEMBER_ROLE_NAME}' to {member} - "
            f"make sure the bot's role is positioned ABOVE '{NEW_MEMBER_ROLE_NAME}' in Server Settings > Roles."
        )
    except Exception as e:
        logger.error(f"Failed to assign role to {member}: {e}")


@bot.event
async def on_ready():
    logger.info(f"Logged in as {bot.user}")


if __name__ == "__main__":
    bot.run(DISCORD_TOKEN)
