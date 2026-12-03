"""
Graphics the AI chat can make on request, drawn by the bot itself (no image model):

  formation_graphic  "make a 4-2-3-1 graphic of us"  -> pitch with names, using the lineup
                     builder's own auto-pick (who's around, their builds, recent positions).
                     A preview only: nothing is saved and nobody is pinged.
  squad_twins_graphic "everyone's player twins"       -> one card listing the whole squad's twins.
"""
import asyncio
import re
from typing import Optional

import discord

from config import CLUB_COLOUR

LATEST_DAYS = 30
# When a formation has no spot by that name, use the nearest one (e.g. RW in a 4-2-3-1 is RAM).
NEAREST = {"RW": ["RAM", "RM", "RWB"], "LW": ["LAM", "LM", "LWB"], "RM": ["RAM", "RW", "RWB"], "LM": ["LAM", "LW", "LWB"],
           "CF": ["ST"], "CAM": ["CM"], "CM": ["CDM", "CAM"], "CDM": ["CM"], "RB": ["RWB"], "LB": ["LWB"],
           "RWB": ["RB"], "LWB": ["LB"], "RAM": ["RW", "RM"], "LAM": ["LW", "LM"]}


def normalise_formation(text: str) -> Optional[str]:
    """'4231', '4-2-3-1', '4 2 3 1' -> '4-2-3-1' when the lineup builder knows it."""
    from cogs.lineup import FORMATIONS
    digits = re.sub(r"\D", "", text or "")
    for name in FORMATIONS:
        if name.replace("-", "") == digits:
            return name
    return None


def _recently_active(guild_id: str, days: float = LATEST_DAYS) -> list[str]:
    """Linked players with a saved game in the last `days` days (any club)."""
    import time
    from cogs.link import get_all_links
    from db import connect
    links = get_all_links(guild_id)
    by_name = {ea.casefold(): did for did, ea in links.items()}
    with connect() as conn:
        rows = conn.execute(
            "SELECT DISTINCT LOWER(mp.name) AS n FROM matches m CROSS JOIN match_players mp "
            "ON mp.club_id=m.club_id AND mp.match_id=m.match_id WHERE m.ts>=?",
            (int(time.time() - days * 86400),)).fetchall()
    return [by_name[r["n"]] for r in rows if r["n"] in by_name]


def _match_member(guild, links: dict, text: str) -> Optional[str]:
    """Discord id for an EA name or a server name, if it clearly points at one person."""
    want = (text or "").strip().lstrip("@").casefold()
    if not want:
        return None
    for did, ea in links.items():
        if ea.casefold() == want:
            return did
    for member in getattr(guild, "members", []) or []:
        if want in (member.display_name.casefold(), member.name.casefold()):
            return str(member.id)
    partial = [did for did, ea in links.items() if want in ea.casefold()]
    return partial[0] if len(partial) == 1 else None


def plan_formation(guild, club_name: str, formation: str, placements: list[str]) -> dict[str, Optional[str]]:
    """
    {slot: discord id, EA name or None}. Placements like 'ST: fauzan0410' or 'fauzan0410 at ST' are
    honoured first; the rest is filled the way the lineup builder's Auto button would.
    """
    from cogs.lineup import FORMATIONS, get_all_prefs, suggest_lineup
    from cogs.link import get_all_links
    from position_history import get_all_recent, strip_number
    from cogs.sessions import available_players

    gid = str(guild.id)
    slots = FORMATIONS[formation]
    links = get_all_links(gid)
    fixed: dict[str, str] = {}
    for item in placements or []:
        m = re.match(r"\s*([A-Za-z]{2,4}\d?)\s*[:=-]\s*(.+)$", item) or None
        if m:
            pos, who = m.group(1), m.group(2)
        else:
            m = re.match(r"\s*(.+?)\s+(?:at|as|in|on)\s+([A-Za-z]{2,4}\d?)\s*$", item, re.I)
            if not m:
                continue
            who, pos = m.group(1), m.group(2)
        pos = pos.upper()
        slot = None
        for want in [pos, *NEAREST.get(strip_number(pos), [])]:
            slot = next((s for s in slots if s == want and s not in fixed), None) or \
                next((s for s in slots if strip_number(s) == strip_number(want) and s not in fixed), None)
            if slot:
                break
        if slot:
            fixed[slot] = _match_member(guild, links, who) or who.strip()[:40]

    # Who to draw: people around right now, else tonight's players (last 12h), else the last 30 days.
    pool, _ = available_players(guild)
    if not pool:
        pool = _recently_active(gid, 0.5) or _recently_active(gid)
    taken = set(fixed.values())
    pool = [p for p in (pool or []) if p not in taken]
    rest = [s for s in slots if s not in fixed]
    suggested = suggest_lineup(rest, get_all_prefs(gid), get_all_recent(gid, club_name, limit_per_player=10),
                               pool or None) if rest else {}
    return {s: fixed.get(s) or suggested.get(s) for s in slots}


async def formation_graphic(guild, club_name: str, formation_text: str, placements=None):
    """(embed, png) for the chat, or a message saying why not."""
    from cogs.lineup import FORMATIONS
    from pitch import render_lineup
    from utils import resolve_name

    formation = normalise_formation(formation_text)
    if not formation:
        return f"I can draw these formations: {', '.join(FORMATIONS)}."
    if guild is None:
        return "I can only draw the squad in the server."
    plan = await asyncio.to_thread(plan_formation, guild, club_name, formation, placements or [])
    names = {}
    for slot, who in plan.items():
        if who and who.isdigit():
            names[slot] = await resolve_name(guild, who)
        else:
            names[slot] = who
    png = await asyncio.to_thread(render_lineup, formation, names, title=f"{club_name} • {formation}")
    filled = sum(1 for n in names.values() if n)
    embed = discord.Embed(
        title=f"📋 {club_name} — {formation}", colour=CLUB_COLOUR,
        description=(f"{filled}/11 picked from who's around, their builds and recent positions. "
                     "Just a preview — nothing is saved and nobody is pinged. "
                     "A manager can post the real one with `/lineup builder`."))
    if not png:
        return embed
    embed.set_image(url="attachment://result.png")
    return embed, png.read()


async def squad_twins_graphic(club_name: str):
    """(embed, png) with every active player's twin, or a message saying why not."""
    import player_twin as T
    twins = await asyncio.to_thread(T.squad_twins)
    if not twins:
        return "Nobody has enough recent games for a Player Twin yet (it needs games in the last 30 days)."
    png = await asyncio.to_thread(T.render_squad_card, twins, f"{club_name.upper()} · SQUAD TWINS")
    embed = discord.Embed(title="🪞 Squad Player Twins", colour=CLUB_COLOUR,
                          description=f"{len(twins)} players · see anyone's full breakdown with `/playertwin`.")
    embed.set_image(url="attachment://result.png")
    return embed, png
