"""
/draft: a captains' draft for tonight's players.

1. Lobby: the pool fills itself with who's around tonight (✅ signed up, 🎧 in voice,
   🎮 just played). Anyone can add server members or guest names, or remove people.
   Choose 2 captains (or 🎲 random), then Start.
2. Draft: coin flip for first pick, snake order. Only the captain on the clock can pick,
   everyone else watches the board update live. 90 seconds per pick, then the best
   available player is auto-picked.
3. Results: a card with both teams, the steal of the draft and the last pick, plus AI
   draft grades for each captain (skipped if the AI is unavailable).
"""

import asyncio
import io
import logging
import time

import discord
from discord import app_commands
from discord.ext import commands, tasks

import draft as D
from interaction_tracking import TrackedView, failed
from utils import is_manager, survive

log = logging.getLogger("madboys-bot.draft")
COLOUR = 0xE67E22
NONE = discord.AllowedMentions.none()


# --------------------------------------------------------------------------- #
#  Embeds
# --------------------------------------------------------------------------- #
def _name(state, pid):
    return state["names"].get(pid, pid)


def lobby_embed(d: dict) -> discord.Embed:
    s = d["state"]
    e = discord.Embed(title="🧢 Captains' Draft — Lobby", colour=COLOUR,
                      description="Who's playing? Add anyone missing, choose 2 captains, then **Start**.\n"
                                  "Coin flip for first pick, snake order (A, B, B, A...), "
                                  f"{D.PICK_SECONDS}s per pick.")
    caps = s["captains"]
    lines = [f"{s['sources'].get(p, '➕')} {'🧢 ' if p in caps else ''}{_name(s, p)}" for p in s["pool"]]
    e.add_field(name=f"Players ({len(s['pool'])})", value="\n".join(lines)[:1024] or "Nobody yet — add players.",
                inline=False)
    e.add_field(name="Captains", value=" vs ".join(_name(s, p) for p in caps) if len(caps) == 2
                else (f"{_name(s, caps[0])} vs ?" if caps else "Not chosen yet"), inline=False)
    e.set_footer(text="✅ signed up · 🎧 in voice · 🎮 just played · ➕ added")
    return e


def board_embed(d: dict, info: dict) -> discord.Embed:
    s = d["state"]
    n = len(s["picks"]) + 1
    cap = D.on_the_clock(s)
    e = discord.Embed(title=f"🧢 Captains' Draft — Pick #{n}", colour=COLOUR)
    e.description = (f"🪙 **{_name(s, s['captains'][s['first']])}** won the coin flip and picked first.\n"
                     f"⏱️ On the clock: <@{cap}> · auto-pick <t:{int(s['deadline'])}:R>")
    for t, team in enumerate(D.teams(s)):
        lines = [("🧢 " if no == 0 else f"`#{no}` ") + _name(s, pid) + (" 🤖" if pid in s.get("auto", []) else "")
                 for no, pid in team]
        e.add_field(name=f"Team {_name(s, team[0][1])}", value="\n".join(lines)[:1024], inline=True)
    left = D.available(s)
    e.add_field(name=f"Still available ({len(left)})",
                value="\n".join(f"• {_name(s, p)} — {D.describe(p, info)}" for p in left)[:1024] or "—", inline=False)
    e.set_footer(text="Only the captain on the clock can pick · 🤖 = auto-picked when time ran out")
    return e


def final_embed(d: dict) -> discord.Embed:
    s = d["state"]
    e = discord.Embed(title="🧢 Captains' Draft — Done!", colour=COLOUR)
    for team in D.teams(s):
        e.add_field(name=f"Team {_name(s, team[0][1])}",
                    value="\n".join(("🧢 " if no == 0 else f"`#{no}` ") + _name(s, pid) for no, pid in team)[:1024],
                    inline=True)
    return e


# --------------------------------------------------------------------------- #
#  Views (persistent: the draft is looked up from the message the button is on)
# --------------------------------------------------------------------------- #
def _cog(interaction) -> "DraftCog":
    return interaction.client.get_cog("DraftCog")


async def _load(interaction, phase: str):
    d = await asyncio.to_thread(D.by_message, interaction.message.id)
    if not d or d["state"]["phase"] != phase:
        failed(interaction)
        msg = "This draft has finished." if d else "This draft no longer exists."
        await interaction.response.send_message(msg, ephemeral=True)
        return None
    return d


def _can_run(interaction, d) -> bool:
    s, uid = d["state"], str(interaction.user.id)
    return uid == s["started_by"] or uid in s["captains"] or is_manager(interaction.user)


class LobbyView(TrackedView):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Add players", emoji="➕", style=discord.ButtonStyle.secondary,
                       custom_id="madboys:draft:add", row=0)
    async def add(self, interaction: discord.Interaction, _):
        d = await _load(interaction, "lobby")
        if d:
            await interaction.response.send_message("Who else is playing?", view=AddPlayersView(d["id"]),
                                                    ephemeral=True)

    @discord.ui.button(label="Add guest", emoji="👤", style=discord.ButtonStyle.secondary,
                       custom_id="madboys:draft:guest", row=0)
    async def guest(self, interaction: discord.Interaction, _):
        d = await _load(interaction, "lobby")
        if d:
            await interaction.response.send_modal(GuestModal(d["id"]))

    @discord.ui.button(label="Remove", emoji="➖", style=discord.ButtonStyle.secondary,
                       custom_id="madboys:draft:remove", row=0)
    async def remove(self, interaction: discord.Interaction, _):
        d = await _load(interaction, "lobby")
        if d:
            if not d["state"]["pool"]:
                await interaction.response.send_message("Nobody to remove.", ephemeral=True)
                return
            await interaction.response.send_message("Who isn't playing?", view=PoolPickView(d, "remove"),
                                                    ephemeral=True)

    @discord.ui.button(label="Choose captains", emoji="🧢", style=discord.ButtonStyle.primary,
                       custom_id="madboys:draft:captains", row=1)
    async def captains(self, interaction: discord.Interaction, _):
        d = await _load(interaction, "lobby")
        if d:
            if len(D.can_captain(d["state"])) < 2:
                await interaction.response.send_message("Add at least 2 players first (guests can't captain).",
                                                        ephemeral=True)
                return
            await interaction.response.send_message("Pick the 2 captains:", view=PoolPickView(d, "captains"),
                                                    ephemeral=True)

    @discord.ui.button(label="Random captains", emoji="🎲", style=discord.ButtonStyle.primary,
                       custom_id="madboys:draft:random", row=1)
    async def random(self, interaction: discord.Interaction, _):
        d = await _load(interaction, "lobby")
        if not d:
            return
        if len(D.can_captain(d["state"])) < 2:
            await interaction.response.send_message("Add at least 2 players first (guests can't captain).",
                                                    ephemeral=True)
            return
        d = await _cog(interaction).edit_lobby(d["id"], D.random_captains)
        if d:
            await interaction.response.edit_message(embed=lobby_embed(d), view=self)

    @discord.ui.button(label="Start draft", emoji="▶️", style=discord.ButtonStyle.success,
                       custom_id="madboys:draft:start", row=1)
    async def start(self, interaction: discord.Interaction, _):
        d = await _load(interaction, "lobby")
        if not d:
            return
        if not _can_run(interaction, d):
            await interaction.response.send_message("Only whoever started the draft, a captain or a manager can start it.",
                                                    ephemeral=True)
            return
        problem = D.can_start(d["state"])
        if problem:
            await interaction.response.send_message(problem, ephemeral=True)
            return
        await _cog(interaction).begin(interaction, d)

    @discord.ui.button(label="Cancel", emoji="✖️", style=discord.ButtonStyle.danger,
                       custom_id="madboys:draft:cancel_lobby", row=1)
    async def cancel(self, interaction: discord.Interaction, _):
        d = await _load(interaction, "lobby")
        if d:
            await _cancel(interaction, d)


async def _cancel(interaction, d):
    s, uid = d["state"], str(interaction.user.id)
    if uid != s["started_by"] and not is_manager(interaction.user):
        await interaction.response.send_message("Only whoever started the draft or a manager can cancel it.",
                                                ephemeral=True)
        return
    s["phase"] = "cancelled"
    s["deadline"] = None
    await asyncio.to_thread(D.save, d)
    await interaction.response.edit_message(
        embed=discord.Embed(title="🧢 Captains' Draft — Cancelled", colour=0x95A5A6,
                            description=f"Cancelled by {interaction.user.display_name}."), view=None)


async def _refresh_lobby(interaction, d):
    """Update the lobby message after a change made from a private menu."""
    channel = interaction.client.get_channel(int(d["channel_id"])) or interaction.channel
    try:
        await channel.get_partial_message(int(d["message_id"])).edit(embed=lobby_embed(d), view=LobbyView())
    except discord.HTTPException:
        log.info("Couldn't refresh draft lobby %s", d["id"])


class AddPlayersView(discord.ui.View):
    def __init__(self, draft_id: int):
        super().__init__(timeout=300)
        self.draft_id = draft_id

    @discord.ui.select(cls=discord.ui.UserSelect, placeholder="Choose players to add", min_values=1, max_values=10)
    async def chosen(self, interaction: discord.Interaction, select: discord.ui.UserSelect):
        people = {str(u.id): u.display_name for u in select.values if not u.bot}
        d = await _cog(interaction).edit_lobby(self.draft_id, lambda s: D.add_players(s, people, "➕"))
        if not d:
            await interaction.response.edit_message(content="The draft has already started.", view=None)
            return
        added = d["result"]
        await _refresh_lobby(interaction, d)
        text = (f"Added {', '.join(people[p] for p in added)}." if added
                else "They're already in (or the pool is full at 25).")
        await interaction.response.edit_message(content=text, view=None)


class GuestModal(discord.ui.Modal, title="Add a guest player"):
    name = discord.ui.TextInput(label="Name", placeholder="e.g. Sam's cousin", max_length=32)

    def __init__(self, draft_id: int):
        super().__init__()
        self.draft_id = draft_id

    async def on_submit(self, interaction: discord.Interaction):
        name = str(self.name.value).strip()
        d = await interaction.client.get_cog("DraftCog").edit_lobby(
            self.draft_id, lambda s: D.add_players(s, {f"guest:{name.casefold()}": name}, "👤"))
        if not d:
            await interaction.response.send_message("The draft has already started.", ephemeral=True)
            return
        added = d["result"]
        await interaction.response.edit_message(embed=lobby_embed(d), view=LobbyView())
        if not added:
            await interaction.followup.send("That name is already in (or the pool is full at 25).", ephemeral=True)


class PoolPickView(discord.ui.View):
    """Private menu over the pool: remove people, or choose the 2 captains."""

    def __init__(self, d: dict, mode: str):
        super().__init__(timeout=300)
        self.draft_id, self.mode = d["id"], mode
        s = d["state"]
        people = D.can_captain(s) if mode == "captains" else s["pool"]
        options = [discord.SelectOption(label=_name(s, p)[:100], value=p, default=mode == "captains" and p in s["captains"])
                   for p in people]
        select = discord.ui.Select(placeholder="Choose 2 captains" if mode == "captains" else "Choose who to remove",
                                   options=options, min_values=2 if mode == "captains" else 1,
                                   max_values=2 if mode == "captains" else len(options))
        select.callback = self.chosen
        self.select = select
        self.add_item(select)

    async def chosen(self, interaction: discord.Interaction):
        values = list(self.select.values)
        change = (lambda s: D.set_captains(s, values)) if self.mode == "captains" else (lambda s: D.remove_players(s, values))
        d = await _cog(interaction).edit_lobby(self.draft_id, change)
        if not d:
            await interaction.response.edit_message(content="The draft has already started.", view=None)
            return
        text = ("Captains: " + " vs ".join(_name(d["state"], p) for p in d["state"]["captains"])
                if self.mode == "captains" else "Removed.")
        await _refresh_lobby(interaction, d)
        await interaction.response.edit_message(content=text, view=None)


class BoardView(TrackedView):
    """The live draft board. The pick menu only works for the captain on the clock."""

    def __init__(self, d: dict | None = None, info: dict | None = None):
        super().__init__(timeout=None)
        options = [discord.SelectOption(label="…", value="none")]
        if d:
            s = d["state"]
            options = [discord.SelectOption(label=_name(s, p)[:100], value=p, description=D.describe(p, info or {})[:100])
                       for p in D.available(s)][:25] or options
        self.pick_menu.options = options

    @discord.ui.select(placeholder="Captain on the clock: pick a player", custom_id="madboys:draft:pick",
                       options=[discord.SelectOption(label="…", value="none")], row=0)
    async def pick_menu(self, interaction: discord.Interaction, select: discord.ui.Select):
        await _cog(interaction).make_pick(interaction, select.values[0])

    @discord.ui.button(label="Auto-pick for me", emoji="⏩", style=discord.ButtonStyle.secondary,
                       custom_id="madboys:draft:auto", row=1)
    async def auto(self, interaction: discord.Interaction, _):
        await _cog(interaction).make_pick(interaction, None)

    @discord.ui.button(label="Cancel draft", emoji="✖️", style=discord.ButtonStyle.danger,
                       custom_id="madboys:draft:cancel", row=1)
    async def cancel(self, interaction: discord.Interaction, _):
        d = await _load(interaction, "drafting")
        if d:
            await _cancel(interaction, d)


# --------------------------------------------------------------------------- #
#  Cog
# --------------------------------------------------------------------------- #
class DraftCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.locks: dict[int, asyncio.Lock] = {}
        self.timer.start()

    def cog_unload(self):
        self.timer.cancel()

    def lock(self, draft_id: int) -> asyncio.Lock:
        return self.locks.setdefault(draft_id, asyncio.Lock())

    async def edit_lobby(self, draft_id: int, change) -> dict | None:
        """Apply change(state) to the latest saved lobby, one edit at a time. None if it already started."""
        async with self.lock(draft_id):
            d = await asyncio.to_thread(D.get, draft_id)
            if not d or d["state"]["phase"] != "lobby":
                return None
            d["result"] = change(d["state"])
            await asyncio.to_thread(D.save, d)
            return d

    @app_commands.command(name="draft", description="Captains' draft: two captains pick teams from tonight's players")
    @app_commands.guild_only()
    async def draft_cmd(self, interaction: discord.Interaction):
        gid = str(interaction.guild_id)
        current = await asyncio.to_thread(D.active, gid)
        if current and current.get("message_id") and not await self._message_exists(current):
            current["state"]["phase"] = "cancelled"      # its message was deleted: let a new draft start
            current["state"]["deadline"] = None
            await asyncio.to_thread(D.save, current)
            current = None
        if current and current.get("message_id"):
            link = f"https://discord.com/channels/{gid}/{current['channel_id']}/{current['message_id']}"
            await interaction.response.send_message(f"There's already a draft going: {link}", ephemeral=True)
            return
        from cogs.sessions import available_players
        ids, reasons = available_players(interaction.guild)
        names = {}
        for pid in ids or []:
            member = interaction.guild.get_member(int(pid))
            if member and not member.bot:
                names[pid] = member.display_name
        state = D.new_state(str(interaction.user.id), list(names), names, reasons)
        draft_id = await asyncio.to_thread(D.create, gid, interaction.channel_id, interaction.user.id, state)
        d = await asyncio.to_thread(D.get, draft_id)
        await interaction.response.send_message(embed=lobby_embed(d), view=LobbyView(), allowed_mentions=NONE)
        message = await interaction.original_response()
        await asyncio.to_thread(D.set_message, draft_id, message.id)

    async def _message_exists(self, d: dict) -> bool:
        channel = self.bot.get_channel(int(d["channel_id"]))
        if channel is None:
            return False
        try:
            await channel.fetch_message(int(d["message_id"]))
            return True
        except discord.NotFound:
            return False
        except discord.HTTPException:
            return True   # can't tell (e.g. Discord hiccup): assume it's still there

    async def begin(self, interaction: discord.Interaction, d: dict):
        async with self.lock(d["id"]):
            d = await asyncio.to_thread(D.get, d["id"])      # someone may have pressed Start a moment earlier
            if d["state"]["phase"] != "lobby" or D.can_start(d["state"]):
                await interaction.response.send_message("The draft has already started.", ephemeral=True)
                return
            D.start(d["state"])
            await asyncio.to_thread(D.save, d)
            info = await asyncio.to_thread(D.player_info, d["guild_id"], d["state"]["pool"])
            await interaction.response.edit_message(embed=board_embed(d, info), view=BoardView(d, info))
        s = d["state"]
        caps = s["captains"]
        mentions = discord.AllowedMentions(users=[discord.Object(int(c)) for c in caps if c.isdigit()])
        await interaction.followup.send(
            f"🪙 Coin flip... **{_name(s, caps[s['first']])}** picks first! "
            + " ".join(f"<@{c}>" for c in caps if c.isdigit()) + " you're the captains, the board is above.",
            allowed_mentions=mentions)

    async def make_pick(self, interaction: discord.Interaction, pid: str | None):
        d = await _load(interaction, "drafting")
        if not d:
            return
        async with self.lock(d["id"]):
            d = await asyncio.to_thread(D.get, d["id"])
            s = d["state"]
            if s["phase"] != "drafting":
                await interaction.response.send_message("This draft has finished.", ephemeral=True)
                return
            cap = D.on_the_clock(s)
            if str(interaction.user.id) != cap:
                failed(interaction)
                await interaction.response.send_message(f"Not your pick — it's {_name(s, cap)}'s turn.", ephemeral=True)
                return
            info = await asyncio.to_thread(D.player_info, d["guild_id"], s["pool"])
            if pid is None:
                pid = D.best_available(s, info)
            if pid not in D.available(s):
                await interaction.response.send_message("That player's already been picked.", ephemeral=True)
                return
            done = D.pick(s, pid)
            await asyncio.to_thread(D.save, d)
            if done:
                await interaction.response.edit_message(embed=final_embed(d), view=None)
            else:
                await interaction.response.edit_message(embed=board_embed(d, info), view=BoardView(d, info))
        if done:
            await self.post_results(d, info)
        else:
            await self.ping_if_new_turn(d, cap)

    async def ping_if_new_turn(self, d: dict, previous: str):
        """Snake order: the turn changes hands every 2 picks. Ping the captain whose turn it now is
        (board edits don't notify anyone). The ping tidies itself away when the pick timer ends."""
        s = d["state"]
        cap = D.on_the_clock(s)
        if not cap or cap == previous or not cap.isdigit():
            return
        channel = self.bot.get_channel(int(d["channel_id"]))
        if channel is None:
            return
        try:
            await channel.send(f"⏱️ <@{cap}> you're on the clock — pick #{len(s['picks']) + 1} on the board above.",
                               delete_after=D.PICK_SECONDS,
                               allowed_mentions=discord.AllowedMentions(users=[discord.Object(int(cap))]))
        except discord.HTTPException:
            pass

    @tasks.loop(seconds=10)
    @survive
    async def timer(self):
        for stale in await asyncio.to_thread(D.overdue):
            done = False
            async with self.lock(stale["id"]):
                d = await asyncio.to_thread(D.get, stale["id"])
                s = d["state"]
                if s["phase"] != "drafting" or not s["deadline"] or s["deadline"] > time.time():
                    continue
                info = await asyncio.to_thread(D.player_info, d["guild_id"], s["pool"])
                previous = D.on_the_clock(s)
                done = D.pick(s, D.best_available(s, info), auto=True)
                await asyncio.to_thread(D.save, d)
                channel = self.bot.get_channel(int(d["channel_id"]))
                if channel and d.get("message_id"):
                    try:
                        await channel.get_partial_message(int(d["message_id"])).edit(
                            embed=final_embed(d) if done else board_embed(d, info),
                            view=None if done else BoardView(d, info))
                    except discord.HTTPException:
                        log.info("Couldn't update draft board %s", d["id"])
            if done:
                await self.post_results(d, info)
            elif s["phase"] == "drafting":
                await self.ping_if_new_turn(d, previous)

    @timer.before_loop
    async def _before(self):
        await self.bot.wait_until_ready()

    async def post_results(self, d: dict, info: dict):
        """The results card, with AI draft grades underneath when the AI is available."""
        channel = self.bot.get_channel(int(d["channel_id"]))
        if channel is None:
            return
        try:
            from cogs.sessions import _tz
            png = await asyncio.to_thread(D.render_card, d["state"], info, _tz(d["guild_id"]))
            grades = None
            chat = self.bot.get_cog("ChatCog")
            if chat is not None:
                try:
                    grades = await chat.write_text(D.GRADE_INSTRUCTIONS, D.grades_facts(d["state"], info), 600)
                except Exception:
                    log.exception("Draft grades failed")
            embed = discord.Embed(title="📋 Draft results", colour=COLOUR,
                                  description=grades or "Teams are set. Good luck, captains!")
            if grades:
                embed.set_footer(text="Draft grades written by AI from recent ratings")
            await channel.send(embed=embed, file=discord.File(io.BytesIO(png), "draft.png"), allowed_mentions=NONE)
        except Exception:
            log.exception("Draft results failed for draft %s", d["id"])
            return
        await self.post_lineups(channel, d)

    async def post_lineups(self, channel, d: dict):
        """Each team on a pitch, placed by builds and recent positions (empty spots = AI players)."""
        from clubs import club_name
        from pitch import render_lineup
        s = d["state"]
        try:
            files = []
            for t in (0, 1):
                plan = await asyncio.to_thread(D.team_lineup, d["guild_id"], s, t, club_name())
                cap = _name(s, s["captains"][t])
                png = await asyncio.to_thread(render_lineup, D.LINEUP_FORMATION, plan, f"TEAM {cap.upper()} • {D.LINEUP_FORMATION}")
                if png:
                    files.append(discord.File(png, f"team-{t + 1}.png"))
            if files:
                await channel.send("📋 **Draft lineups** — placed by everyone's builds and recent positions "
                                   "(empty spots are AI). Just a suggestion, swap it around in-game!",
                                   files=files, allowed_mentions=NONE)
        except Exception:
            log.exception("Draft lineups failed for draft %s", d["id"])


async def setup(bot: commands.Bot):
    await asyncio.to_thread(D.ensure_schema)
    bot.add_view(LobbyView())
    bot.add_view(BoardView())
    await bot.add_cog(DraftCog(bot))
