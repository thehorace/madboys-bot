"""Online SQLite backups and private, deduplicated operational alerts."""
import asyncio
import logging
import os
import sqlite3
import time
from datetime import datetime, timedelta
from contextlib import closing
from pathlib import Path
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils import survive

from config import BOT_TZ, DB_PATH, GUILD_ID
from db import connect, get_setting, set_setting
from deploy_checks import running_version, settings_problems, version_line

log = logging.getLogger("madboys-bot.operations")
BACKUP_KEEP = max(1, int(os.getenv("BACKUP_KEEP_DAYS", "7")))
BACKUP_DIR = Path(os.getenv("BACKUP_DIR") or str(Path(DB_PATH).parent / "backups"))
ALERT_USER_ID = os.getenv("ALERT_USER_ID", "").strip()


def next_session_post(gid, now=None):
    from cogs.sessions import session_settings
    settings = session_settings(gid)
    if not settings["enabled"]:
        return None
    now = now or datetime.now(ZoneInfo(settings["timezone"]))
    now = now.astimezone(ZoneInfo(settings["timezone"]))
    for offset in range(8):
        day = now + timedelta(days=offset)
        if day.strftime("%A").lower() not in settings["days"] or day.date().isoformat() == settings["skip_date"]:
            continue
        post = day.replace(hour=int(settings["post_time"][:2]), minute=int(settings["post_time"][3:]), second=0, microsecond=0)
        start = day.replace(hour=int(settings["kickoff_time"][:2]), minute=int(settings["kickoff_time"][3:]), second=0, microsecond=0)
        if start <= now:
            continue
        midnight = day.replace(hour=0, minute=0, second=0, microsecond=0)
        with connect() as conn:
            existing = conn.execute("SELECT 1 FROM sessions WHERE guild_id=? AND starts_at>=? AND starts_at<? "
                "AND (created_by='daily' OR starts_at=?) AND (message_id IS NOT NULL OR cancelled=1)",
                (gid, int(midnight.timestamp()), int((midnight + timedelta(days=1)).timestamp()), int(start.timestamp()))).fetchone()
        if not existing:
            return int(max(post, now).timestamp())
    return None


PERMISSION_LABELS = {"view_channel": "View Channel", "send_messages": "Send Messages", "embed_links": "Embed Links",
                     "attach_files": "Attach Files", "read_message_history": "Read Message History",
                     "mention_everyone": "Mention @everyone"}


def permission_report(bot, guild) -> list[tuple[str, object, list[str]]]:
    """[(what it's for, channel or None, missing permission names)] for every channel the bot posts in."""
    from cogs.session_reports import report_settings
    from cogs.sessions import session_settings, signup_channel_id
    from cogs.predictions import predictions_channel_id
    gid = str(guild.id)
    basic = ["view_channel", "send_messages", "embed_links", "attach_files", "read_message_history"]
    wanted = [("Sign-ups", signup_channel_id(guild), basic),
              ("Final list", session_settings(gid)["final_channel_id"], basic + ["mention_everyone"]),
              ("Predictions", predictions_channel_id(guild), basic + ["mention_everyone"]),
              ("Session recaps & awards", report_settings(gid)["channel"], basic)]
    tracker = bot.get_cog("MatchdayCog")
    if tracker:
        wanted.append(("Match results", tracker.channel_id_for(gid), basic))
    out, seen = [], set()
    for label, cid, need in wanted:
        if not cid:
            continue
        channel = guild.get_channel(int(cid))
        if channel is None:
            out.append((label, None, ["channel not found"]))
            continue
        perms = channel.permissions_for(guild.me)
        missing = [PERMISSION_LABELS[p] for p in need if not getattr(perms, p, False)]
        if (label, channel.id) not in seen:
            seen.add((label, channel.id))
            out.append((label, channel, missing))
    return out


def status_embed(bot, gid):
    from cogs.patchnotes import patch_settings
    from cogs.session_reports import report_settings
    from cogs.sessions import session_settings
    from config import CLUB_ID, CLUB_COLOUR
    import match_data
    embed = discord.Embed(title="Bot status", colour=CLUB_COLOUR)
    tracker = bot.get_cog("MatchdayCog")
    def stamp(value):
        return f"<t:{int(value)}:R>" if value else "Not checked yet"
    if tracker:
        state = "Stopped" if not tracker.ticker.is_running() else "Incomplete EA coverage — recaps can finish" if getattr(tracker, "last_poll_degraded", False) else "Partial check — session summaries waiting" if getattr(tracker, "last_poll_partial", False) else "Check failed" if tracker.last_poll_ok is False else "Waiting for first check" if tracker.last_poll_ok is None else "Running"
        cid = tracker.channel_id_for(gid)
        successful = getattr(tracker, "last_success_at", None) or get_setting(gid, "matchday:last_success")
        embed.add_field(name="Match tracker", value=f"**{state}**\nLast attempt: {stamp(tracker.last_poll_at)}\nLast successful check: {stamp(successful)}\nNext check: {stamp(tracker.next_poll_at)}\nResults: {'On' if tracker.posting_enabled(gid) else 'Off'} · {f'<#{cid}>' if cid else 'No channel'}\nLatest game: {stamp(match_data.latest_match_ts(CLUB_ID))}", inline=False)
        from clubs import monitored_clubs
        lines = []
        clubs = monitored_clubs()
        for club in clubs:
            check = getattr(tracker, 'club_status', {}).get(club['club_id'], {})
            health = 'OK' if check.get('ok') else 'Partial' if check.get('partial') else 'Failed' if check.get('ok') is False else 'Waiting'
            lines.append(f"**{club['name']}** · {health} · Last check: {stamp(check.get('checked_at'))}\nLatest game: {stamp(match_data.latest_match_ts(club['club_id']))}")
        embed.add_field(name="Monitored clubs", value='\n'.join(lines)[:1024] or 'None enabled', inline=False)
    else:
        embed.add_field(name="Match tracker", value="Unavailable", inline=False)
    if tracker:
        timings = []
        for club in clubs:
            check = getattr(tracker, "club_status", {}).get(club["club_id"], {})
            latest = check.get("last_result_timing")
            if latest:
                ea_wait = latest["ea_wait"]
                total = f"{ea_wait + latest['processing'] + latest['discord']:.1f}s total · " if ea_wait is not None else ""
                ea = f"{ea_wait:.1f}s before EA result received" if ea_wait is not None else "EA timestamp unavailable"
                timings.append(
                    f"**{club['name']}** · {total}{ea} | "
                    f"{latest['processing']:.2f}s processing | {latest['discord']:.2f}s Discord"
                )
        embed.add_field(name="Latest match post timings", value="\n".join(timings)[:1024] or
                        "Waiting for a newly detected match to post.", inline=False)
    chat = bot.get_cog("ChatCog")
    if chat:
        embed.add_field(name="Gemini chat", value=chat.api_status[:1024], inline=False)
    sessions = bot.get_cog("SessionsCog")
    settings = session_settings(gid)
    running = sessions and all(getattr(sessions, name).is_running() for name in ("daily_sessions", "reminders", "session_updates"))
    next_post = next_session_post(gid)
    embed.add_field(name="Session scheduling", value=f"Tasks: {'Running' if running else 'Stopped / unavailable'} · Daily posts: {'On' if settings['enabled'] else 'Off'}\nNext post: {f'<t:{next_post}:F>' if next_post else 'None scheduled'}\nKick-off: {settings['kickoff_time']} ({settings['timezone']})", inline=False)
    news = patch_settings(gid)
    news_cog = bot.get_cog("PatchNotesCog")
    embed.add_field(name="EA news", value=f"Posts: {'On' if news['enabled'] else 'Off'} · Task: {'Running' if news_cog and news_cog.ticker.is_running() else 'Stopped / unavailable'}\nLast successful check: {news['last_checked']}", inline=False)
    copies = sorted(BACKUP_DIR.glob("madboys-????-??-??.sqlite3"), reverse=True)
    embed.add_field(name="Backups", value=f"{len(copies)} saved · Newest: {copies[0].stem if copies else 'None yet'}\nDaily after 3am ({BOT_TZ})", inline=False)
    reports = report_settings(gid)
    with connect() as conn:
        saved = conn.execute("SELECT COUNT(*) FROM session_history WHERE guild_id=?", (gid,)).fetchone()[0]
        has_health = conn.execute("SELECT 1 FROM sqlite_master WHERE name='service_health'").fetchone()
        problems = conn.execute("SELECT service,problem FROM service_health WHERE guild_id=? AND problem IS NOT NULL", (gid,)).fetchall() if has_health else []
        deliveries = conn.execute("SELECT status,COUNT(*) count FROM session_summary_dms WHERE session_id=("
            "SELECT h.session_id FROM session_history h JOIN sessions s ON s.id=h.session_id "
            "WHERE h.guild_id=? AND outcome='completed' ORDER BY s.starts_at DESC,s.id DESC LIMIT 1) GROUP BY status", (gid,)).fetchall()
    delivery_text = " · ".join(f"{r['count']} {r['status']}" for r in deliveries) or "None recorded"
    embed.add_field(name="Session summaries", value=f"Club posts: {'On' if reports['enabled'] else 'Off'} · Personal DMs: {'On' if reports['dms'] else 'Off'}\nEnds {reports['gap']} min after the last game · {saved} sessions saved\nLatest session DMs: {delivery_text}\nOnly closes after a successful EA check", inline=False)
    import delivery
    from performance import snapshot
    queued,retry=delivery.status(gid)
    lines=[f"{r['kind'].replace('_',' ')}: **{r['count']}**"+(f" · {r['last_error'][:80]}" if r.get('last_error') else '') for r in queued]
    oldest=min((r['oldest'] for r in queued if r['oldest'] is not None),default=None)
    if oldest:
        lines.append(f'Oldest waiting item: {stamp(oldest)}')
    if retry:
        lines.append(f'Next retry eligible: {stamp(retry)}')
    embed.add_field(name='Pending deliveries',value='\n'.join(lines)[:1024] or 'No pending deliveries.',inline=False)
    complete=getattr(tracker,'last_complete_at',None) or get_setting(gid,'matchday:last_complete')
    embed.add_field(name='Last complete EA check',value=stamp(complete),inline=False)
    import progress
    from cogs.session_reports import squad_in_voice
    guild=getattr(bot,'get_guild',lambda _:None)(int(gid))
    state=progress.session_embed(gid,in_voice=squad_in_voice(guild) if guild else False,
        tracker_ok=getattr(tracker,'last_poll_ok',None),tracker_running=bool(tracker and tracker.ticker.is_running()))
    reason=(state.description or 'No active session.')
    if any(r['kind']=='recaps' for r in queued):
        reason='An archived recap is waiting for Discord delivery. See the pending deliveries above.\n'+reason
    embed.add_field(name='Recap progress',value=reason[:1024],inline=False)
    timings=snapshot()
    if timings:
        embed.add_field(name='Recent performance',value='\n'.join(f"{name}: {data['mean']*1000:.0f} ms average · {data['max']*1000:.0f} ms max ({data['count']} samples)" for name,data in timings.items())[:1024],inline=False)
    embed.add_field(name="Needs attention", value=("\n".join(f"**{r['service']}**: {r['problem']}" for r in problems)[:1024] or "No recorded failures. Check the service states above."), inline=False)
    embed.add_field(name="Version", value=version_line(), inline=False)
    embed.set_footer(text="Private • Refresh to update these values")
    return embed


def backup_database(source: str, directory: Path, date: str, keep: int = BACKUP_KEEP) -> Path:
    """SQLite's online backup includes committed WAL data; publish only checked copies."""
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"madboys-{date}.sqlite3"
    temporary = directory / f"madboys-{date}.sqlite3.tmp"
    try:
        with closing(sqlite3.connect(Path(source).resolve().as_uri() + "?mode=ro", uri=True)) as src:
            with closing(sqlite3.connect(temporary)) as dest:
                src.backup(dest)
                dest.commit()
                if dest.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise RuntimeError("Backup integrity check failed")
        temporary.replace(target)
    finally:
        if temporary.exists():
            temporary.unlink()
    # Only prune this bot's dated backups, after a valid new copy exists.
    copies = sorted(directory.glob("madboys-????-??-??.sqlite3"), reverse=True)
    for old in copies[max(1, keep):]:
        old.unlink()
    return target


async def report_health(bot, guild_id, service: str, problem=None):
    cog = bot.get_cog("OperationsCog")
    if cog and guild_id:
        await cog.health(str(guild_id), service, problem)


class OperationsCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._backup_lock = asyncio.Lock()
        self._health_lock = asyncio.Lock()
        with connect() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS service_health (guild_id TEXT, service TEXT, problem TEXT, "
                         "changed_at INTEGER, notified INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(guild_id,service))")
        self.backups.start()
        self.monitor.start()

    def cog_unload(self):
        self.backups.cancel()
        self.monitor.cancel()

    def guild(self):
        return self.bot.get_guild(int(GUILD_ID)) if GUILD_ID else self.bot.guilds[0] if len(self.bot.guilds) == 1 else None

    async def recipients(self, guild_id):
        if ALERT_USER_ID:
            user = self.bot.get_user(int(ALERT_USER_ID)) or await self.bot.fetch_user(int(ALERT_USER_ID))
            return [user]
        from cogs.usage import can_view
        guild = self.bot.get_guild(int(guild_id))
        return [m for m in guild.members if not m.bot and can_view(m, guild)] if guild else []

    async def health(self, guild_id: str, service: str, problem=None):
        """Notify once per failure episode; no repeated reminders while unchanged."""
        async with self._health_lock:
            with connect() as conn:
                previous = conn.execute("SELECT * FROM service_health WHERE guild_id=? AND service=?",
                                        (guild_id, service)).fetchone()
                if problem is None and (previous is None or previous["problem"] is None):
                    return
                same_episode = previous is not None and bool(previous["problem"]) == bool(problem)
                if same_episode and previous["notified"]:
                    if problem and str(problem)[:500] != previous["problem"]:   # still broken, details changed
                        conn.execute("UPDATE service_health SET problem=? WHERE guild_id=? AND service=?",
                                     (str(problem)[:500], guild_id, service))
                    return
                # Do not send a recovery for a failure that never reached the owner.
                should_notify = problem is not None or (previous is not None and previous["notified"])
                conn.execute("INSERT INTO service_health (guild_id,service,problem,changed_at,notified) VALUES (?,?,?,?,0) "
                             "ON CONFLICT(guild_id,service) DO UPDATE SET problem=excluded.problem, changed_at=excluded.changed_at, notified=0",
                             (guild_id, service, str(problem)[:500] if problem else None, int(time.time())))
            if not should_notify:
                return
            text = (f"⚠️ **{service} needs attention**\n{problem}\nUse `/maintenance status` for health and backups."
                    if problem else f"✅ **{service} recovered.**")
            sent = False
            try:
                for user in await self.recipients(guild_id):
                    try:
                        await user.send(text[:1800], allowed_mentions=discord.AllowedMentions.none())
                        sent = True
                    except discord.HTTPException:
                        log.warning("Couldn't deliver private operational alert to %s", user.id)
            except discord.HTTPException:
                log.warning("Couldn't resolve private alert recipient")
            if sent:
                with connect() as conn:
                    conn.execute("UPDATE service_health SET notified=1 WHERE guild_id=? AND service=?", (guild_id, service))

    async def check_settings(self, guild):
        """Settings that look wrong (relay URL/key, database location, channel IDs) -> one private alert."""
        problems = settings_problems(guild, getattr(self.bot, "ea", None), DB_PATH)
        try:
            for label, channel, missing in permission_report(self.bot, guild):
                if missing:
                    where = f"#{channel.name}" if channel else "its channel"
                    problems.append(f"{label} ({where}) is missing: {', '.join(missing)}")
        except Exception:
            log.exception("Permission check failed")
        await self.health(str(guild.id), "Bot settings", "\n".join(f"• {p}" for p in problems) if problems else None)

    async def announce_version(self, guild_id: str):
        """Tell the owners once when a new version starts, so a deploy can be confirmed without Railway."""
        v = running_version()
        if not v["sha"] or get_setting("global", "version:announced") == v["sha"]:
            return
        text = f"🚀 **Bot updated** — now running `{v['sha']}`" + (f": {v['message']}" if v["message"] else "")
        try:
            users = await self.recipients(guild_id)
        except discord.HTTPException:
            return
        for user in users:
            try:
                await user.send(text[:1800], allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                log.warning("Couldn't send the version notice to %s", user.id)
        set_setting("global", "version:announced", v["sha"])

    async def make_backup(self):
        async with self._backup_lock:
            date = datetime.now(ZoneInfo(BOT_TZ)).date().isoformat()
            return await asyncio.to_thread(backup_database, DB_PATH, BACKUP_DIR, date)

    @tasks.loop(minutes=30)
    @survive
    async def backups(self):
        from cogs.usage import prune_usage
        prune_usage()   # so the usage log can't grow forever between redeploys
        guild = self.guild()
        now = datetime.now(ZoneInfo(BOT_TZ))
        target = BACKUP_DIR / f"madboys-{now.date().isoformat()}.sqlite3"
        if now.hour < 3 or target.exists():
            return
        try:
            await self.make_backup()
        except Exception:
            log.exception("Database backup failed")
            if guild:
                await self.health(str(guild.id), "Database backups", "The daily backup failed. Check Railway storage and logs.")
        else:
            if guild:
                await self.health(str(guild.id), "Database backups")

    @tasks.loop(minutes=5)
    @survive
    async def monitor(self):
        guild = self.guild()
        if not guild:
            return
        gid = str(guild.id)
        await self.announce_version(gid)
        await self.check_settings(guild)
        tracker = self.bot.get_cog("MatchdayCog")
        if tracker:
            stopped = not tracker.ticker.is_running()
            failing = tracker.last_poll_at and not tracker.last_poll_ok
            problem = ("Some EA match types are unavailable. Available games are still tracked, but session summaries are waiting for a complete check."
                       if failing and getattr(tracker, "last_poll_partial", False) else "Match checks are failing. Check the EA relay and `/matchday status`." if failing else "The tracker loop stopped. Restart the bot and check logs." if stopped else None)
            await self.health(gid, "Match tracking", problem)
        sessions = self.bot.get_cog("SessionsCog")
        if sessions:
            stopped = not sessions.daily_sessions.is_running() or not sessions.reminders.is_running() or not sessions.session_updates.is_running()
            await self.health(gid, "Session scheduling", "A session background task stopped. Restart the bot and check logs." if stopped else None)

    @backups.before_loop
    @monitor.before_loop
    async def before(self):
        await self.bot.wait_until_ready()

    maintenance = app_commands.Group(name="maintenance", description="Private bot health and database backups")

    @maintenance.command(name="status", description="Private: service health and saved backups")
    async def status(self, interaction: discord.Interaction):
        from cogs.usage import can_view
        if not can_view(interaction.user, interaction.guild):
            await interaction.response.send_message("This report is private.", ephemeral=True)
            return
        await interaction.response.send_message(embed=status_embed(self.bot, str(interaction.guild_id)), ephemeral=True)

    @maintenance.command(name="botcheck", description="Private: check the bot has the permissions it needs in every channel")
    async def botcheck(self, interaction: discord.Interaction):
        from cogs.usage import can_view
        if not can_view(interaction.user, interaction.guild):
            await interaction.response.send_message("This check is private.", ephemeral=True)
            return
        report = permission_report(self.bot, interaction.guild)
        e = discord.Embed(title="🩺 Bot check", colour=0x2ECC71 if not any(m for _, _, m in report) else 0xE74C3C)
        for label, channel, missing in report:
            where = channel.mention if channel else "(channel not found)"
            e.add_field(name=("✅ " if not missing else "❌ ") + label,
                        value=where + ("" if not missing else "\nMissing: **" + ", ".join(missing) + "**"), inline=False)
        if not report:
            e.description = "No posting channels are set up yet."
        e.add_field(name="Version", value=version_line(), inline=False)
        e.set_footer(text="Fix: Server Settings → Roles (or the channel's Permissions) → the bot's role")
        await interaction.response.send_message(embed=e, ephemeral=True)

    @maintenance.command(name="backup", description="Private: create and download a checked database backup")
    async def backup(self, interaction: discord.Interaction):
        from cogs.usage import can_view
        if not can_view(interaction.user, interaction.guild):
            await interaction.response.send_message("Backups are private.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        target = await self.make_backup()
        await self.health(str(interaction.guild_id), "Database backups")
        if target.stat().st_size > interaction.guild.filesize_limit:
            await interaction.followup.send("Backup saved, but it exceeds this server's upload limit. Download it from the Railway volume.", ephemeral=True)
        else:
            await interaction.followup.send("✅ Database backup checked and saved.", file=discord.File(target), ephemeral=True)


async def setup(bot):
    await bot.add_cog(OperationsCog(bot))
