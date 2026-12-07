"""
End-of-night awards: one post after the session instead of a post after every game.

During a session, new badges, milestones and records are queued here instead of being
posted straight away. When the session ends, everything queued goes out in one
"Tonight's awards" post, together with:
  🔥 On fire   — who's playing well above their usual level (last 5 games)
  ⚔️ Rivalries — tonight's opponents you've met often, with the all-time head-to-head
  🔮 Predictions — who called the night best (when a predictions round ran)

Outside a session (no sign-up running), badges/milestones/records still post right away.
"""

import time
from typing import Optional

import discord

from db import connect

SCHEMA = """
CREATE TABLE IF NOT EXISTS night_awards_queue (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id   TEXT NOT NULL,
    kind       TEXT NOT NULL,          -- badge / milestone / record
    line       TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
"""
SECTIONS = [("badge", "🏅 Badges"), ("milestone", "🎉 Milestones"), ("record", "📜 Records")]
ON_FIRE_JUMP = 0.6        # rating above their usual over the last 5 games
ON_FIRE_MIN = 7.5         # and at least this average
RIVAL_MIN_MEETINGS = 3


def ensure_schema():
    with connect() as conn:
        conn.executescript(SCHEMA)


def in_session(guild_id: str) -> bool:
    """True while a session is on (kicked off and not finished yet): awards wait for the end-of-night post."""
    from cogs.sessions import active_session
    s = active_session(str(guild_id), before_minutes=0)
    return bool(s and s["starts_at"] <= time.time())


def queue(guild_id: str, kind: str, lines: list[str]):
    ensure_schema()
    now = int(time.time())
    with connect() as conn:
        conn.executemany("INSERT INTO night_awards_queue (guild_id, kind, line, created_at) VALUES (?,?,?,?)",
                         [(str(guild_id), kind, line, now) for line in lines])


def take(guild_id: str) -> dict[str, list[str]]:
    """Everything queued for this guild, emptied."""
    ensure_schema()
    with connect() as conn:
        conn.execute("DELETE FROM night_awards_queue WHERE created_at<?", (int(time.time()) - 86400,))  # stale
        rows = conn.execute("SELECT id, kind, line FROM night_awards_queue WHERE guild_id=? ORDER BY id",
                            (str(guild_id),)).fetchall()
        if rows:
            conn.execute(f"DELETE FROM night_awards_queue WHERE id IN ({','.join('?' * len(rows))})",
                         [r["id"] for r in rows])
    out: dict[str, list[str]] = {}
    for r in rows:
        out.setdefault(r["kind"], []).append(r["line"])
    return out


def on_fire(players: list[str], club_ids: list[int], limit: int = 3) -> list[str]:
    """Tonight's players clearly above their usual level over their last 5 games."""
    from cogs.chat import tool_form
    tonight = {p.casefold() for p in players}
    form = tool_form(club_ids, days=60, last=5)
    lines = []
    for p in form.get("players", []):
        change, recent = p["rating_change"], p["last_games"]["avg_rating"]
        if p["player"].casefold() in tonight and change is not None and recent is not None \
                and change >= ON_FIRE_JUMP and recent >= ON_FIRE_MIN:
            lines.append(f"**{discord.utils.escape_markdown(p['player'])}** — {recent:.1f} avg over the last 5 "
                         f"(usually {p['usual']['avg_rating']:.1f})")
    return lines[:limit]


def rivalries(rows: list[dict], club_ids: list[int], limit: int = 4) -> list[str]:
    """Tonight's opponents met at least 3 times in total, with the all-time record against them."""
    tonight: dict[str, int] = {}
    shown: dict[str, str] = {}
    for r in rows:
        name = (r.get("opp_name") or "").strip()
        if name:
            tonight[name.casefold()] = tonight.get(name.casefold(), 0) + 1
            shown.setdefault(name.casefold(), name)
    if not tonight:
        return []
    marks = ",".join("?" * len(club_ids))
    out = []
    with connect() as conn:
        for key, count in tonight.items():
            r = conn.execute(f"""SELECT COUNT(*) AS n, SUM(result='W') AS w, SUM(result='D') AS d, SUM(result='L') AS l
                                 FROM matches WHERE club_id IN ({marks}) AND opp_name=? COLLATE NOCASE""",
                             (*club_ids, shown[key])).fetchone()
            if r["n"] >= RIVAL_MIN_MEETINGS:
                out.append((r["n"], f"**{discord.utils.escape_markdown(shown[key])}** — met {r['n']} times: "
                                    f"{r['w']}W {r['d']}D {r['l']}L ({count} tonight)"))
    out.sort(key=lambda x: -x[0])
    return [line for _, line in out[:limit]]


def build_embed(queued: dict[str, list[str]], fire: list[str], rivals: list[str],
                predictions: list[str]) -> Optional[discord.Embed]:
    """None when there's nothing worth posting."""
    if not (any(queued.values()) or fire or rivals or predictions):
        return None
    embed = discord.Embed(title="🏆 Tonight's awards", colour=0xF1C40F)

    def add(name, lines):
        if not lines:
            return
        value, more = "", 0
        for i, line in enumerate(lines):
            if len(value) + len(line) + 1 > 1000:
                more = len(lines) - i
                break
            value += line + "\n"
        embed.add_field(name=name, value=value + (f"+{more} more" if more else ""), inline=False)

    for kind, title in SECTIONS:
        add(title, queued.get(kind, []))
    add("🔥 On fire", fire)
    add("⚔️ Rivalries", rivals)
    add("🔮 Predictions", predictions)
    embed.set_footer(text="Badges, milestones and records from tonight's games, saved for the end of the night")
    return embed
