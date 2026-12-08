"""
Predictions: posted an hour before kick-off with @everyone, built from the attendance sheet.
Picks lock at kick-off; results go in the end-of-night awards post; /predictions shows the month.
"""

import asyncio
import logging
import time

import discord
from discord import app_commands
from discord.ext import commands, tasks

import predictions as P
from interaction_tracking import TrackedView, failed
from utils import survive

log = logging.getLogger("madboys-bot.predictions")
COLOUR = 0x9B59B6


def attendance(session_id: int, guild: discord.Guild) -> dict[str, str]:
    """{discord id: display name} for everyone on the sheet (✅ then 🤔), max 25 (menu limit)."""
    from cogs.sessions import get_rsvps
    r = get_rsvps(session_id)
    out = {}
    for did in [*r["yes"], *r.get("waitlist", []), *r["maybe"]]:
        member = guild.get_member(int(did)) if did.isdigit() else None
        if member and not member.bot:
            out[did] = member.display_name
    return dict(list(out.items())[:25])


def round_embed(rnd: dict, picked: int = 0) -> discord.Embed:
    closed = rnd["closed"] or time.time() >= rnd["closes_at"]
    e = discord.Embed(title="🔮 Predictions" + (" — closed" if closed else ""), colour=COLOUR)
    if rnd.get("session_cancelled"):
        e.description = "The session was cancelled."
    elif closed:
        e.description = f"Locked at kick-off · **{picked}** {'person' if picked == 1 else 'people'} predicted. Results after the session!"
    else:
        e.description = (f"Kick-off <t:{rnd['closes_at']}:R>. Pick below, change your mind as often as you like "
                         f"until kick-off.\n\n"
                         f"⚽ **Top scorer** · 3 pts\n🌟 **Player of the Day** · 3 pts\n"
                         f"✅ **How many wins** · 2 pts exact, 1 pt if off by one")
    names = list(rnd["players"].values())
    e.add_field(name=f"On the sheet ({len(names)})", value=", ".join(names)[:1024] or "Nobody signed up yet", inline=False)
    e.set_footer(text=f"{picked} predicted so far · monthly table: /predictions")
    return e


class PredictionView(TrackedView):
    """Persistent: the round is looked up from the message the menu is on."""

    def __init__(self, rnd: dict | None = None):
        super().__init__(timeout=None)
        players = [discord.SelectOption(label=name[:100], value=did) for did, name in (rnd or {}).get("players", {}).items()]
        players = players or [discord.SelectOption(label="Nobody on the sheet yet", value="none")]
        self.scorer.options = players
        self.potd.options = list(players)
        if rnd and not rnd["players"]:
            self.scorer.disabled = self.potd.disabled = True

    async def _save(self, interaction: discord.Interaction, question: str, answer: str):
        rnd = await asyncio.to_thread(P.round_by_message, interaction.message.id)
        if not rnd:
            failed(interaction)
            await interaction.response.send_message("This predictions round no longer exists.", ephemeral=True)
            return
        try:
            await asyncio.to_thread(P.pick, rnd, str(interaction.user.id), question, answer)
        except ValueError as exc:
            failed(interaction)
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        label = rnd["players"].get(answer, answer)
        await interaction.response.send_message(f"🔮 Locked in: **{P.QUESTIONS[question]}** → **{label}**",
                                                ephemeral=True)

    @discord.ui.select(placeholder="⚽ Top scorer tonight", custom_id="madboys:pred:scorer",
                       options=[discord.SelectOption(label="…", value="none")], row=0)
    async def scorer(self, interaction: discord.Interaction, select: discord.ui.Select):
        await self._save(interaction, "scorer", select.values[0])

    @discord.ui.select(placeholder="🌟 Player of the Day", custom_id="madboys:pred:potd",
                       options=[discord.SelectOption(label="…", value="none")], row=1)
    async def potd(self, interaction: discord.Interaction, select: discord.ui.Select):
        await self._save(interaction, "potd", select.values[0])

    @discord.ui.select(placeholder="✅ How many wins tonight?", custom_id="madboys:pred:wins",
                       options=[discord.SelectOption(label=f"{w} win{'s' if w != '1' else ''}", value=w)
                                for w in P.WIN_OPTIONS], row=2)
    async def wins(self, interaction: discord.Interaction, select: discord.ui.Select):
        await self._save(interaction, "wins", select.values[0])

    @discord.ui.button(label="My picks", emoji="👀", style=discord.ButtonStyle.secondary,
                       custom_id="madboys:pred:mine", row=3)
    async def mine(self, interaction: discord.Interaction, _):
        rnd = await asyncio.to_thread(P.round_by_message, interaction.message.id)
        mine = (await asyncio.to_thread(P.picks, rnd["session_id"])).get(str(interaction.user.id), {}) if rnd else {}
        if not mine:
            await interaction.response.send_message("You haven't picked anything yet.", ephemeral=True)
            return
        lines = [f"{P.QUESTIONS[q]}: **{rnd['players'].get(a, a)}**" for q, a in mine.items()]
        await interaction.response.send_message("\n".join(lines), ephemeral=True)


class PredictionsCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.loop.start()

    def cog_unload(self):
        self.loop.cancel()

    @tasks.loop(minutes=1)
    @survive
    async def loop(self):
        for s in await asyncio.to_thread(P.sessions_to_open):
            await self.open_round(s)
        for rnd in await asyncio.to_thread(P.open_rounds):
            await self.refresh(rnd)

    @loop.before_loop
    async def _before(self):
        await self.bot.wait_until_ready()

    async def open_round(self, s: dict):
        from cogs.sessions import session_settings
        from cogs.operations import report_health
        guild = self.bot.get_guild(int(s["guild_id"]))
        if guild is None:
            return
        cid = session_settings(s["guild_id"])["final_channel_id"] or s["channel_id"]
        channel = guild.get_channel(int(cid))
        if channel is None:
            return
        players = await asyncio.to_thread(attendance, s["id"], guild)
        await asyncio.to_thread(P.create_round, s["id"], s["guild_id"], cid, s["starts_at"], players)
        rnd = await asyncio.to_thread(P.get_round, s["id"])
        if rnd["message_id"] or rnd["closed"]:
            return
        # An unpublished round may be retried after the channel, roster or kick-off changed.
        await asyncio.to_thread(P.update_round, s["id"], channel_id=str(cid), closes_at=s["starts_at"], players=players)
        rnd.update(channel_id=str(cid), closes_at=s["starts_at"], players=players)
        try:
            msg = await channel.send(
                f"@everyone 🔮 Kick-off <t:{s['starts_at']}:R>! Predictions are open — who's scoring tonight?",
                embed=round_embed(rnd), view=PredictionView(rnd),
                allowed_mentions=discord.AllowedMentions(everyone=True))
        except discord.HTTPException:
            log.warning("Couldn't post predictions for session %s", s["id"])
            await report_health(self.bot, s["guild_id"], "Predictions",
                                "Couldn't post the predictions. Check the bot can send messages in the announcements channel.")
            return
        await asyncio.to_thread(P.update_round, s["id"], message_id=str(msg.id))
        await report_health(self.bot, s["guild_id"], "Predictions")

    async def refresh(self, rnd: dict):
        """Keep the player menus in step with the sheet, and lock the round at kick-off."""
        guild = self.bot.get_guild(int(rnd["guild_id"]))
        channel = guild.get_channel(int(rnd["channel_id"])) if guild else None
        kickoff = rnd.get("session_kickoff") or rnd["closes_at"]
        closed = rnd.get("session_cancelled") or time.time() >= kickoff
        if channel is None or not rnd.get("message_id"):
            if closed:
                await asyncio.to_thread(P.update_round, rnd["session_id"], closed=1)
            return
        message = channel.get_partial_message(int(rnd["message_id"]))
        try:
            if closed:
                picked = len(await asyncio.to_thread(P.picks, rnd["session_id"]))
                await message.edit(embed=round_embed({**rnd, "closed": 1, "closes_at": kickoff}, picked), view=None)
                await asyncio.to_thread(P.update_round, rnd["session_id"], closed=1, closes_at=kickoff)
                return
            players = await asyncio.to_thread(attendance, rnd["session_id"], guild)
            if players != rnd["players"] or kickoff != rnd["closes_at"]:
                picked = len(await asyncio.to_thread(P.picks, rnd["session_id"]))
                updated = {**rnd, "players": players, "closes_at": kickoff}
                await message.edit(embed=round_embed(updated, picked), view=PredictionView(updated))
                await asyncio.to_thread(P.update_round, rnd["session_id"], players=players, closes_at=kickoff)
        except discord.NotFound:
            await asyncio.to_thread(P.update_round, rnd["session_id"], closed=1)
        except discord.HTTPException:
            log.info("Couldn't refresh predictions for session %s", rnd["session_id"])

    async def score_session(self, guild: discord.Guild, record: dict, rows: list[dict]) -> list[str]:
        """Score tonight's round (if one ran) and return the lines for the awards post."""
        from cogs.link import get_all_links
        from db import connect
        sid = record["session_id"]
        rnd = await asyncio.to_thread(P.get_round, sid)
        if not rnd:
            return []
        if not rnd["actual"]:
            with connect() as conn:
                try:
                    row = conn.execute("SELECT name, discord_id FROM session_potd WHERE session_id=?", (sid,)).fetchone()
                except Exception:
                    row = None
            links = get_all_links(str(guild.id))
            actual = P.actual_from(record, rows, links, row["discord_id"] if row else None, row["name"] if row else None)
            await asyncio.to_thread(P.score, sid, actual)
        return await asyncio.to_thread(P.result_lines, sid)

    @app_commands.command(name="predictions", description="This month's predictions table")
    @app_commands.guild_only()
    async def table(self, interaction: discord.Interaction):
        from cogs.sessions import _tz
        rows = await asyncio.to_thread(P.leaderboard, str(interaction.guild_id), P.month_start(_tz(str(interaction.guild_id))))
        e = discord.Embed(title="🔮 Predictions — this month", colour=COLOUR)
        medals = ["🥇", "🥈", "🥉"]
        e.description = "\n".join(f"{medals[i] if i < 3 else f'`{i + 1}.`'} <@{did}> — **{pts} pts** "
                                  f"({n} night{'s' if n != 1 else ''})" for i, (did, pts, n) in enumerate(rows[:15])) \
            or "No predictions scored this month yet. They open an hour before each session."
        e.set_footer(text="Top scorer 3 · Player of the Day 3 · Wins 2 exact / 1 close")
        await interaction.response.send_message(embed=e, allowed_mentions=discord.AllowedMentions.none())


async def setup(bot):
    await asyncio.to_thread(P.ensure_schema)
    bot.add_view(PredictionView())
    await bot.add_cog(PredictionsCog(bot))
