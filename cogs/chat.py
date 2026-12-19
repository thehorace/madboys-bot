"""
AI chat: @mention the bot and it replies using Google Gemini.

Gemini can look up real stats from the bot's own match database (the same data
/playerstats, /leaderboard, /form and /h2h use) via function calling, e.g.
  "@bot what are player1's passing stats?"
  "@bot who's scored the most this week?"
  "@bot how did we do against FC Whatever?"
  "@bot how am I doing this month?"   (uses your /link me name)

Env vars (set in Railway):
  GEMINI_API_KEY  - required. Your key from aistudio.google.com
  GEMINI_MODEL    - optional, defaults to gemini-3.8-flash
  GEMINI_FALLBACK_MODEL - optional, defaults to gemini-3.5-flash-lite (empty disables)
"""

import asyncio
from dataclasses import dataclass
import json
import logging
import math
import os
import re
import time
from collections import OrderedDict, deque
from datetime import datetime, timezone

import aiohttp
import discord
from discord.ext import commands

from clubs import selected_club
from cogs.chat_features import FEATURE_COMMANDS, FeatureReply, command_catalog, show_feature
from cogs.link import get_all_links, get_link
from db import connect
from player_comparison import PlayerComparison, render_comparison

log = logging.getLogger("madboys-bot.chat")

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = (os.getenv("GEMINI_MODEL") or "gemini-3.8-flash").strip()
GEMINI_FALLBACK_MODEL = os.getenv("GEMINI_FALLBACK_MODEL", "gemini-3.5-flash-lite").strip()
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

# How the bot talks. Override in Railway with a BOT_PERSONALITY variable (plain English).
BOT_PERSONALITY = (os.getenv("BOT_PERSONALITY") or
                   "Be friendly, a bit cheeky, and keep replies short.").strip()

HISTORY_CONTEXTS = 128
HISTORY_PAIRS = 6          # remember the last 6 question/answer pairs per channel
MAX_TOOL_ROUNDS = 5        # how many lookups Gemini may chain for one question
COOLDOWN_SECONDS = int(os.getenv("CHAT_COOLDOWN_SECONDS", "10"))   # one question per person per N seconds
DAILY_LIMIT = int(os.getenv("CHAT_DAILY_LIMIT", "30"))             # questions per person per day (free AI quota)
GRAPHIC_TOOLS = {"make_formation_graphic", "make_squad_twins_graphic"}
DISCORD_LIMIT = 2000


# ---------------------------------------------------------------- stat lookups

def _since(days):
    try:
        days = float(days or 0)
    except (TypeError, ValueError):
        days = 0
    return int(time.time() - days * 86400) if days > 0 else 0


def _pct(made, att):
    return round(100 * made / att, 1) if att else None


def _date(ts):
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%d")


def _ids(club_id):
    """One club id or several -> tuple (the squad plays for both clubs)."""
    if isinstance(club_id, (list, tuple, set)):
        return tuple(int(c) for c in club_id)
    return (int(club_id),)


def _in(club_id, column="club_id"):
    return f"{column} IN ({','.join('?' for _ in _ids(club_id))})"


def _club_names(club_id):
    from clubs import monitored_clubs
    try:
        names = {c["club_id"]: c["name"] for c in monitored_clubs()}
    except Exception:
        names = {}
    return {cid: names.get(cid, str(cid)) for cid in _ids(club_id)}


def _resolve_player(club_id, name):
    """Find the stored EA name that best matches what was typed. Returns (name, candidates)."""
    name = (name or "").strip().lstrip("@").strip()
    if not name:
        return None, []
    with connect() as conn:
        exact = conn.execute(
            f"SELECT name FROM match_players WHERE {_in(club_id)} AND name=? COLLATE NOCASE LIMIT 1",
            (*_ids(club_id), name),
        ).fetchone()
        if exact:
            return exact["name"], []
        rows = conn.execute(
            f"""SELECT MIN(name) AS name FROM match_players
               WHERE {_in(club_id)} AND INSTR(LOWER(name), LOWER(?)) > 0
               GROUP BY name COLLATE NOCASE ORDER BY name COLLATE NOCASE LIMIT 15""",
            (*_ids(club_id), name),
        ).fetchall()
    names = [r["name"] for r in rows]
    if len(names) == 1:
        return names[0], []
    return None, names


def tool_list_players(club_id, days=0):
    with connect() as conn:
        rows = conn.execute(
            f"""SELECT MIN(mp.name) AS name, COUNT(*) AS games FROM matches m
               CROSS JOIN match_players mp ON mp.club_id=m.club_id AND mp.match_id=m.match_id
               WHERE {_in(club_id, "m.club_id")} AND m.ts>=? GROUP BY mp.name COLLATE NOCASE ORDER BY games DESC""",
            (*_ids(club_id), _since(days)),
        ).fetchall()
    return {"players": [dict(r) for r in rows]}


def tool_player_stats(club_id, player, days=0, *, since=None):
    name, candidates = _resolve_player(club_id, player)
    if not name:
        return {"error": f"No single player matches '{player}'.", "did_you_mean": candidates}
    since = _since(days) if since is None else since
    with connect() as conn:
        t = conn.execute(
            f"""SELECT COUNT(*) AS games, SUM(mp.goals) AS goals, SUM(mp.assists) AS assists,
                      ROUND(AVG(mp.rating), 2) AS avg_rating, SUM(mp.motm) AS motm,
                      SUM(mp.shots) AS shots, SUM(mp.passes_made) AS passes_made,
                      SUM(mp.pass_attempts) AS pass_attempts, SUM(mp.tackles_made) AS tackles_made,
                      SUM(mp.tackle_attempts) AS tackle_attempts, SUM(mp.saves) AS saves,
                      SUM(mp.red_cards) AS red_cards, SUM(mp.clean_sheet) AS clean_sheets,
                      SUM(CASE WHEN m.result='W' THEN 1 ELSE 0 END) AS wins,
                      SUM(CASE WHEN m.result='D' THEN 1 ELSE 0 END) AS draws,
                      SUM(CASE WHEN m.result='L' THEN 1 ELSE 0 END) AS losses
               FROM match_players mp CROSS JOIN matches m ON m.club_id=mp.club_id AND m.match_id=mp.match_id
               WHERE {_in(club_id, "mp.club_id")} AND mp.name=? COLLATE NOCASE AND m.ts>=?""",
            (*_ids(club_id), name, since),
        ).fetchone()
        positions = conn.execute(
            f"""SELECT mp.pos, COUNT(*) AS games FROM match_players mp
               CROSS JOIN matches m ON m.club_id=mp.club_id AND m.match_id=mp.match_id
               WHERE {_in(club_id, "mp.club_id")} AND mp.name=? COLLATE NOCASE AND m.ts>=?
               GROUP BY mp.pos ORDER BY games DESC""",
            (*_ids(club_id), name, since),
        ).fetchall()
    stats = dict(t)
    if not stats["games"]:
        return {"player": name, "games": 0, "note": "No games in that time range."}
    g = stats["games"]
    stats.update(
        player=name,
        period_days=days or "all time",
        pass_accuracy_pct=_pct(stats["passes_made"] or 0, stats["pass_attempts"] or 0),
        tackle_success_pct=_pct(stats["tackles_made"] or 0, stats["tackle_attempts"] or 0),
        goals_per_game=round((stats["goals"] or 0) / g, 2),
        assists_per_game=round((stats["assists"] or 0) / g, 2),
        passes_per_game=round((stats["passes_made"] or 0) / g, 1),
        positions_played={(r["pos"] or "unknown"): r["games"] for r in positions},
    )
    return stats


def tool_compare_players(club_id, left, right, days=0):
    days = float(days or 0)
    if not math.isfinite(days) or days < 0 or days > 36500:
        return {"error": "Use a period from 0 to 36500 days (0 for all recorded matches)."}
    since = _since(days)
    players = [tool_player_stats(club_id, name, days, since=since) for name in (left, right)]
    if any(not player.get("games") for player in players):
        return {"error": "Both players need recorded matches in the selected period.", "lookups": players}
    if players[0]["player"].casefold() == players[1]["player"].casefold():
        return {"error": "Choose two different players."}
    return {"left": players[0], "right": players[1], "days": days}


def tool_leaderboard(club_id, stat="goals", days=0, limit=10):
    allowed = {
        "goals": "SUM(mp.goals)", "assists": "SUM(mp.assists)", "rating": "AVG(mp.rating)",
        "motm": "SUM(mp.motm)", "games": "COUNT(*)", "shots": "SUM(mp.shots)",
        "passes": "SUM(mp.passes_made)", "tackles": "SUM(mp.tackles_made)", "saves": "SUM(mp.saves)",
        "pass_accuracy": "1.0*SUM(mp.passes_made)/NULLIF(SUM(mp.pass_attempts),0)",
        "goal_contributions": "SUM(mp.goals)+SUM(mp.assists)",
    }
    expr = allowed.get(stat, allowed["goals"])
    with connect() as conn:
        rows = conn.execute(
            f"""SELECT MIN(mp.name) AS player, COUNT(*) AS games, ROUND({expr}, 3) AS value
                FROM matches m CROSS JOIN match_players mp ON mp.club_id=m.club_id AND mp.match_id=m.match_id
                WHERE {_in(club_id, "m.club_id")} AND m.ts>=? GROUP BY mp.name COLLATE NOCASE
                ORDER BY value DESC LIMIT ?""",
            (*_ids(club_id), _since(days), max(1, min(int(limit or 10), 25))),
        ).fetchall()
    return {"stat": stat if stat in allowed else "goals", "period_days": days or "all time",
            "ranking": [dict(r) for r in rows]}


def tool_recent_results(club_id, limit=10, days=0):
    with connect() as conn:
        rows = conn.execute(
            f"""SELECT club_id, match_id, ts, match_type, our_goals, opp_goals, opp_name, result FROM matches
               WHERE {_in(club_id)} AND ts>=? ORDER BY ts DESC LIMIT ?""",
            (*_ids(club_id), _since(days), max(1, min(int(limit or 10), 30))),
        ).fetchall()
    clubs = _club_names(club_id)
    results = [dict(r, date=_date(r["ts"]), club=clubs.get(r["club_id"])) for r in rows]
    for r in results:
        r.pop("ts", None)
        r.pop("club_id", None)
    form = "".join(r["result"] for r in results)
    return {"matches": results, "form_newest_first": form,
            "wins": form.count("W"), "draws": form.count("D"), "losses": form.count("L")}


def tool_match_details(club_id, match_id=None):
    with connect() as conn:
        if match_id:
            m = conn.execute(f"SELECT * FROM matches WHERE {_in(club_id)} AND match_id=?",
                             (*_ids(club_id), str(match_id))).fetchone()
        else:
            m = conn.execute(f"SELECT * FROM matches WHERE {_in(club_id)} ORDER BY ts DESC LIMIT 1",
                             _ids(club_id)).fetchone()
        if not m:
            return {"error": "Match not found."}
        players = conn.execute(
            """SELECT name, pos, goals, assists, rating, shots, passes_made, pass_attempts,
                      tackles_made, tackle_attempts, saves, red_cards, motm
               FROM match_players WHERE club_id=? AND match_id=? ORDER BY rating DESC""",
            (m["club_id"], m["match_id"]),
        ).fetchall()
    return {"match_id": m["match_id"], "club": _club_names(m["club_id"]).get(m["club_id"]), "date": _date(m["ts"]), "type": m["match_type"],
            "score": f"{m['our_goals']}-{m['opp_goals']}", "opponent": m["opp_name"], "result": m["result"],
            "players": [dict(p) for p in players]}


def tool_head_to_head(club_id, opponent):
    with connect() as conn:
        rows = conn.execute(
            f"""SELECT club_id, ts, our_goals, opp_goals, opp_name, result FROM matches
               WHERE {_in(club_id)} AND opp_name LIKE ? COLLATE NOCASE ORDER BY ts DESC""",
            (*_ids(club_id), f"%{(opponent or '').strip()}%"),
        ).fetchall()
    if not rows:
        return {"error": f"No matches found against '{opponent}'."}
    names = sorted({r["opp_name"] for r in rows})
    res = [r["result"] for r in rows]
    return {"opponents_matched": names, "played": len(rows), "wins": res.count("W"),
            "draws": res.count("D"), "losses": res.count("L"),
            "goals_for": sum(r["our_goals"] for r in rows), "goals_against": sum(r["opp_goals"] for r in rows),
            "recent": [{"date": _date(r["ts"]), "club": _club_names(club_id).get(r["club_id"]), "score": f"{r['our_goals']}-{r['opp_goals']}",
                        "opponent": r["opp_name"], "result": r["result"]} for r in rows[:10]]}


def tool_opponent_records(club_id, sort_by="toughest", days=0, min_games=1, limit=10):
    """Every opponent we've played, aggregated and ranked."""
    with connect() as conn:
        rows = conn.execute(
            f"""SELECT opp_name AS opponent, COUNT(*) AS played,
                      SUM(result='W') AS wins, SUM(result='D') AS draws, SUM(result='L') AS losses,
                      SUM(our_goals) AS goals_for, SUM(opp_goals) AS goals_against, MAX(ts) AS last_ts
               FROM matches WHERE {_in(club_id)} AND ts>=? AND opp_name IS NOT NULL
               GROUP BY opp_name COLLATE NOCASE HAVING COUNT(*)>=?""",
            (*_ids(club_id), _since(days), max(1, int(min_games or 1))),
        ).fetchall()
    recs = []
    for r in rows:
        d = dict(r)
        d["goal_diff"] = d["goals_for"] - d["goals_against"]
        d["points_per_game"] = round((3 * d["wins"] + d["draws"]) / d["played"], 2)
        d["last_played"] = _date(d.pop("last_ts"))
        recs.append(d)
    keys = {
        "toughest": lambda d: (d["points_per_game"], d["goal_diff"], -d["played"]),
        "easiest": lambda d: (-d["points_per_game"], -d["goal_diff"], -d["played"]),
        "most_played": lambda d: (-d["played"],),
        "most_goals_conceded": lambda d: (-d["goals_against"],),
        "most_goals_scored": lambda d: (-d["goals_for"],),
    }
    recs.sort(key=keys.get(sort_by, keys["toughest"]))
    return {"sort_by": sort_by if sort_by in keys else "toughest", "period_days": days or "all time",
            "opponents_total": len(recs), "opponents": recs[:max(1, min(int(limit or 10), 25))]}


def tool_squad_improvement(club_id, days=30, min_games=5):
    """
    For each regular: strengths and things to work on, compared with squad-mates who play the same
    EA role (goalkeeper/defender/midfielder/forward) over the same period.
    """
    since = _since(days or 30)
    with connect() as conn:
        rows = conn.execute(
            f"""SELECT MIN(mp.name) AS player, LOWER(mp.pos) AS role, COUNT(*) AS games,
                      AVG(mp.rating) AS rating, 1.0*SUM(mp.goals)/COUNT(*) AS goals_pg,
                      1.0*SUM(mp.assists)/COUNT(*) AS assists_pg, 1.0*SUM(mp.shots)/COUNT(*) AS shots_pg,
                      1.0*SUM(mp.goals)/NULLIF(SUM(mp.shots),0) AS shot_conversion,
                      1.0*SUM(mp.passes_made)/NULLIF(SUM(mp.pass_attempts),0) AS pass_accuracy,
                      1.0*SUM(mp.tackles_made)/COUNT(*) AS tackles_pg,
                      1.0*SUM(mp.tackles_made)/NULLIF(SUM(mp.tackle_attempts),0) AS tackle_success,
                      1.0*SUM(mp.saves)/COUNT(*) AS saves_pg, SUM(mp.red_cards) AS red_cards
               FROM matches m CROSS JOIN match_players mp ON mp.club_id=m.club_id AND mp.match_id=m.match_id
               WHERE {_in(club_id, "m.club_id")} AND m.ts>=? AND mp.pos IS NOT NULL
               GROUP BY LOWER(mp.name), LOWER(mp.pos)""",
            (*_ids(club_id), since),
        ).fetchall()
    best = {}   # each player's main role only
    for r in rows:
        key = r["player"].casefold()
        if key not in best or r["games"] > best[key]["games"]:
            best[key] = dict(r)
    players = [p for p in best.values() if p["games"] >= max(1, int(min_games or 5))]
    metrics = {
        "goalkeeper": ["rating", "saves_pg", "pass_accuracy"],
        "defender": ["rating", "tackles_pg", "tackle_success", "pass_accuracy"],
        "midfielder": ["rating", "assists_pg", "pass_accuracy", "tackles_pg", "shot_conversion"],
        "forward": ["rating", "goals_pg", "shot_conversion", "assists_pg", "shots_pg"],
    }
    labels = {"rating": "match rating", "goals_pg": "goals per game", "assists_pg": "assists per game",
              "shots_pg": "shots per game", "shot_conversion": "shot conversion", "pass_accuracy": "pass accuracy",
              "tackles_pg": "tackles per game", "tackle_success": "tackle success", "saves_pg": "saves per game"}
    pct = ("shot_conversion", "pass_accuracy", "tackle_success")

    def fmt(k, v):
        return f"{v:.0%}" if k in pct else f"{v:.2f}"
    out = []
    for p in players:
        peers = [q for q in players if q["role"] == p["role"]]
        diffs = []
        for k in metrics.get(p["role"], ["rating"]):
            vals = [q[k] for q in peers if q[k] is not None]
            if p[k] is None or len(vals) < 2:
                continue
            avg = sum(vals) / len(vals)
            if avg:
                diffs.append((p[k] / avg - 1, k, p[k], avg))
        diffs.sort()
        out.append({
            "player": p["player"], "role": p["role"], "games": p["games"], "avg_rating": round(p["rating"] or 0, 2),
            "strengths": [f"{labels[k]} {fmt(k, v)} (role average {fmt(k, a)})"
                          for d, k, v, a in reversed(diffs) if d > 0.05][:2],
            "work_on": [f"{labels[k]} {fmt(k, v)} (role average {fmt(k, a)})" for d, k, v, a in diffs if d < -0.05][:2],
            "red_cards": p["red_cards"] or 0,
        })
    out.sort(key=lambda r: (r["role"], -r["games"]))
    return {"period_days": days or 30, "compared_with": "squad-mates in the same EA role over the same period",
            "players": out, "note": "Recorded stats only: positioning, movement and decisions aren't measured."}


def tool_form(club_id, player=None, last=5, days=None):
    """
    Who's in form: each player's last few games compared with their usual level
    (all their games in the period). Positive change = playing above their norm.
    """
    last = max(2, min(int(last or 5), 15))
    days = 90 if days is None else days   # 0 = all time
    since = _since(days)
    args = [*_ids(club_id), since]
    extra = ""
    if player:
        extra = " AND mp.name = ? COLLATE NOCASE"
        args.append(str(player))
    with connect() as conn:
        rows = conn.execute(
            f"""SELECT mp.name, m.ts, mp.rating, mp.goals, mp.assists, m.result
               FROM matches m CROSS JOIN match_players mp ON mp.club_id=m.club_id AND mp.match_id=m.match_id
               WHERE {_in(club_id, "m.club_id")} AND m.ts>=?{extra}
               ORDER BY m.ts DESC, m.match_id DESC""", args).fetchall()
    games: dict[str, list] = {}
    names: dict[str, str] = {}
    for r in rows:
        key = r["name"].casefold()
        names.setdefault(key, r["name"])
        games.setdefault(key, []).append(r)

    def summary(gs):
        rated = [g["rating"] for g in gs if g["rating"] is not None]
        return {"games": len(gs), "avg_rating": round(sum(rated) / len(rated), 2) if rated else None,
                "goal_contributions_per_game": round(sum((g["goals"] or 0) + (g["assists"] or 0) for g in gs) / len(gs), 2),
                "wins": sum(g["result"] == "W" for g in gs)}
    out = []
    for key, gs in games.items():
        if len(gs) < last + 3:   # need a usual level to compare with
            continue
        recent, usual = summary(gs[:last]), summary(gs)
        change = (None if recent["avg_rating"] is None or usual["avg_rating"] is None
                  else round(recent["avg_rating"] - usual["avg_rating"], 2))
        out.append({"player": names[key], "last_games": recent, "usual": usual, "rating_change": change,
                    "last_played": gs[0]["ts"]})
    out.sort(key=lambda r: -(r["rating_change"] or 0))
    if player and not out:
        return {"error": f"Not enough games for {player} in that period (needs {last + 3}+)."}
    return {"period_days": days or "all time", "recent_games_compared": last,
            "note": "rating_change = average rating in the last games minus their usual average rating",
            "players": out}


SESSION_ANSWER = ("Answer like a short end-of-night summary: how the night went overall, who stood out and why "
                  "(with their numbers), and one thing the squad could do better next time, based on the numbers. "
                  "Only use these facts.")


def tool_session_summary(guild_id, sessions_ago=0):
    """The latest finished session (or one N sessions back), as the same facts the nightly AI summary uses."""
    return session_summary_data(guild_id, sessions_ago)[0]


def session_summary_data(guild_id, sessions_ago=0):
    """(lookup result for the AI, summary dict for the card or None)."""
    from cogs.session_reports import history, session_matches
    from clubs import club_for
    import session_story
    done = [r for r in history(str(guild_id)) if r.get("outcome") == "completed"]
    try:
        n = max(0, int(sessions_ago or 0))
    except (TypeError, ValueError):
        n = 0
    if n >= len(done):
        return {"error": "No finished session saved that far back. Use get_recent_results instead."}, None
    record = done[n]
    rows = session_matches(record)
    names = {cid: club_for(cid)["name"] for cid in {r["club_id"] for r in rows}}
    with connect() as conn:
        try:
            row = conn.execute("SELECT name FROM session_potd WHERE session_id=?", (record["session_id"],)).fetchone()
        except Exception:
            row = None
    summary = session_story.summarise(record, rows, names, row["name"] if row else None)
    if not summary:
        return {"error": "That session has no saved games."}, None
    return ({"session_started": record.get("starts_at"), "facts": session_story.text_of(summary),
             "how_to_answer": SESSION_ANSWER + " A picture of the night is attached above your answer, "
                                               "so keep the text short and don't list every result."}, summary)


TOOLS = {
    "get_opponent_records": tool_opponent_records,
    "list_players": tool_list_players,
    "get_player_stats": tool_player_stats,
    "compare_players": tool_compare_players,
    "get_leaderboard": tool_leaderboard,
    "get_recent_results": tool_recent_results,
    "get_match_details": tool_match_details,
    "get_head_to_head": tool_head_to_head,
    "get_squad_improvement": tool_squad_improvement,
    "get_form": tool_form,
}


def lookup_clubs(club_arg, default_club_id=None):
    """
    Club ids a lookup covers. The squad plays for every tracked club, so by default it's all of
    them together; a named club ('graysboys', 'MADBOYS FC') narrows it to that one.
    """
    from clubs import monitored_clubs
    try:
        clubs = monitored_clubs()
    except Exception:   # no club list available: stay with the asker's club
        clubs = []
    want = (club_arg or "").strip().casefold()
    if want and want not in ("both", "all"):
        match = [c["club_id"] for c in clubs if want in c["name"].casefold() or c["name"].casefold() in want]
        if match:
            return match[:1]
    ids = [c["club_id"] for c in clubs]
    if default_club_id and default_club_id not in ids:
        ids.append(default_club_id)
    return ids

_club = {"type": "STRING", "description": "Only one club: its name. Omit for all clubs together (the default)."}
_days = {"type": "NUMBER", "description": "Only count games in the last N days (1 = today, 7 = week, 30 = month). 0 or omitted = all time."}
TOOL_DECLARATIONS = [{"functionDeclarations": [
    {"name": "list_players", "description": "List the club's players (EA names) and games played. Use to find the right spelling of a name.",
     "parameters": {"type": "OBJECT", "properties": {"club": _club, "days": _days}}},
    {"name": "get_player_stats",
     "description": "One player's totals: games, W/D/L, goals, assists, avg rating, MOTM, shots, passes and pass accuracy, tackles and tackle success, saves, clean sheets, red cards, positions played.",
     "parameters": {"type": "OBJECT", "properties": {"club": _club, 
         "player": {"type": "STRING", "description": "EA name or part of it"}, "days": _days},
         "required": ["player"]}},
    {"name": "compare_players",
     "description": "Display a side-by-side player comparison graphic from saved games. Use this for general comparisons of two players or when requested. A successful call sends the graphic as the entire response.",
     "parameters": {"type": "OBJECT", "properties": {"club": _club, 
         "left": {"type": "STRING"}, "right": {"type": "STRING"}, "days": _days},
         "required": ["left", "right"]}},
    {"name": "show_bot_feature",
     "description": "Open an existing bot report in Discord. Use player_twin when asked which real-life footballer an EA player plays most like, including across clubs. Use this only when asked to see the report.",
     "parameters": {"type": "OBJECT", "properties": {
         "feature": {"type": "STRING", "enum": list(FEATURE_COMMANDS)},
         "player": {"type": "STRING", "description": "EA name or partial name. Use me for the asker."},
         "month": {"type": "STRING", "description": "Optional awards month, YYYY-MM."},
         "days": {"type": "INTEGER", "description": "Optional recap window, 1 to 90 days."}},
         "required": ["feature"]}},
    {"name": "make_formation_graphic",
     "description": "Draw a pitch graphic of the squad in a formation (e.g. 4-2-3-1). Players are picked automatically "
                    "from who's around, their builds and recent positions, unless placements are given. "
                    "Use whenever someone asks for a lineup/formation/tactic graphic, picture or image. "
                    "A successful call sends the graphic as the entire response.",
     "parameters": {"type": "OBJECT", "properties": {
         "formation": {"type": "STRING", "description": "e.g. 4-2-3-1, 4-3-3, 4-4-2, 3-5-2, 5-3-2, 4-1-2-1-2"},
         "placements": {"type": "ARRAY", "items": {"type": "STRING"},
                        "description": "Optional fixed spots like 'ST: fauzan0410' or 'Magnet at CB'."}},
         "required": ["formation"]}},
    {"name": "make_squad_twins_graphic",
     "description": "Draw one graphic listing every active squad member's Player Twin (their real-life footballer "
                    "style match). Use when asked for everyone's / the whole squad's / all of our player twins. "
                    "A successful call sends the graphic as the entire response."},   # no parameters: Gemini rejects an empty OBJECT
    {"name": "get_leaderboard", "description": "Rank the squad by a stat.",
     "parameters": {"type": "OBJECT", "properties": {"club": _club, 
         "stat": {"type": "STRING", "enum": ["goals", "assists", "goal_contributions", "rating", "motm", "games",
                                             "shots", "passes", "pass_accuracy", "tackles", "saves"]},
         "days": _days, "limit": {"type": "INTEGER"}}}},
    {"name": "get_recent_results", "description": "The club's latest results, scores, opponents and form.",
     "parameters": {"type": "OBJECT", "properties": {"club": _club, "limit": {"type": "INTEGER"}, "days": _days}}},
    {"name": "get_match_details", "description": "Full player ratings and stats for one match. Omit match_id for the most recent game.",
     "parameters": {"type": "OBJECT", "properties": {"club": _club, "match_id": {"type": "STRING"}}}},
    {"name": "get_opponent_records",
     "description": "Rank every club we've played: W/D/L, goals for/against, goal difference, points per game. Use for toughest/easiest opponents, bogey teams, who we play most, etc.",
     "parameters": {"type": "OBJECT", "properties": {"club": _club, 
         "sort_by": {"type": "STRING", "enum": ["toughest", "easiest", "most_played", "most_goals_conceded", "most_goals_scored"]},
         "days": _days,
         "min_games": {"type": "INTEGER", "description": "Ignore opponents played fewer times than this (e.g. 2 for repeat opponents)."},
         "limit": {"type": "INTEGER"}}}},
    {"name": "get_head_to_head", "description": "The club's record against a specific opponent club.",
     "parameters": {"type": "OBJECT", "properties": {"club": _club, "opponent": {"type": "STRING"}}, "required": ["opponent"]}},
    {"name": "get_squad_improvement",
     "description": "For every regular: strengths and things to work on, compared with squad-mates in the same role. "
                    "Use for 'what can each of us improve', 'what should I work on', 'who needs to improve what'.",
     "parameters": {"type": "OBJECT", "properties": {"days": _days, "club": _club}}},
    {"name": "get_form",
     "description": "Who's in form: each player's last few games compared with their usual level (rating, "
                    "goals+assists per game, wins). Use for 'who's in form', 'who's hot', 'who's struggling', "
                    "'am I playing well lately'. Sorted hottest first.",
     "parameters": {"type": "OBJECT", "properties": {
         "player": {"type": "STRING", "description": "Optional: one player's EA name"},
         "last": {"type": "NUMBER", "description": "How many recent games count as current form (default 5)"},
         "days": _days, "club": _club}}},
    {"name": "get_predictions",
     "description": "Tonight's predictions game (or the latest one): the asker's own picks, everyone's picks once "
                    "they lock at kick-off, and after the session the answers, points, who was spot on and who was "
                    "closest. Use for 'what are my predictions', 'what did I predict', 'who predicted what', "
                    "'who won the predictions', 'who was closest'."},   # no parameters: Gemini rejects an empty OBJECT
    {"name": "get_session_summary",
     "description": "A finished session (a night of games): every result, each player's numbers and Player of the Day. "
                    "Use for 'how was last night / yesterday / tonight', 'session in a nutshell', 'who stood out tonight'. "
                    "Then say how the night went, who stood out with their numbers, and one thing to do better.",
     "parameters": {"type": "OBJECT", "properties": {
         "sessions_ago": {"type": "NUMBER", "description": "0 = the latest finished session (default), 1 = the one before"}}}}
]}]


# ---------------------------------------------------------------- the cog

def _chunks(text: str, size: int = DISCORD_LIMIT):
    """Split long replies to fit Discord's 2000-character limit, preferring line breaks."""
    while len(text) > size:
        cut = text.rfind("\n", 0, size)
        if cut <= 0:
            cut = size
        yield text[:cut]
        text = text[cut:].lstrip("\n")
    if text:
        yield text


def _system_prompt(club_name, asker, asker_ea, catalogue):
    me = f"The person asking is {asker}" + (f", whose EA name is '{asker_ea}'." if asker_ea else
                                             " (they haven't linked an EA name with /link me).")
    return (
        f"You are the Discord bot for {club_name}, an EA FC Pro Clubs team. "
        f"{BOT_PERSONALITY} "
        "Keep replies Discord-friendly (bullets are fine, no tables). "
        "You can chat about football, EA FC tactics, formations and player builds. "
        "For ANY question about our players, results or stats, call the lookup tools and answer only from what "
        "they return - never invent or guess numbers. If a name doesn't match, use the suggestions or list_players. "
        "For a general comparison of two players, call compare_players to show one graphic instead of text. "
        "The squad plays for every tracked club: lookups cover all clubs together unless the person names one "
        "club (then pass it as club). "
        "For a question about a specific stat, use the lookup that provides the requested detail. "
        "Work out what the person means from their wording and answer it yourself with the lookups - even loose "
        "questions like 'who are our toughest opponents' or 'who's been carrying us'. Only point to a slash "
        "command when no lookup can answer it, and never as a replacement for an answer you could give. "
        "Use the registered slash command catalogue below as the source of truth for installed features. "
        "Player Twin is /playertwin, which compares a player's EA play style to a real footballer. "
        "Use show_bot_feature for reports it supports. For other installed features, give the exact slash command. "
        "You CAN make graphics: make_formation_graphic draws the squad in any formation, and "
        "make_squad_twins_graphic draws everyone's Player Twin in one image. Never say you can't make those. "
        "You can't draw anything else (no logos, kits or AI art). "
        "Private screens, admin tools, settings and actions must be opened or used with their original commands. "
        "Never claim to have run a slash command or changed anything. "
        "For anything about predictions (my picks, who predicted what, who won or was closest), call "
        "get_predictions and answer from it; don't just point to /predictions. "
        "Stats only cover matches the bot has recorded. "
        f"{me} If they say 'me' or 'I', use their EA name. "
        f"Today is {datetime.now(timezone.utc):%Y-%m-%d}.\n\n"
        "Registered slash commands for this context:\n"
        + ("\n".join(f"{name} — {description}" for name, description in sorted(catalogue.items())) or "None available.")
    )


@dataclass(frozen=True)
class PictureReply:
    """An AI answer with a picture shown above it (e.g. the session card)."""
    text: str
    png: bytes

    def summary(self):
        return self.text


# Replies used when the AI itself failed. These don't count towards anyone's daily question limit.
AI_BUSY = "Gemini is rate-limited. You can still see your saved stats with `/stats`."
AI_REJECTED = "Gemini rejected the request. An admin can check Bot Status. Saved stats are available in `/stats`."
AI_DOWN = "Gemini is temporarily unavailable. Saved stats are still available in `/stats`."
AI_ERROR = "⚠️ Something went wrong talking to the AI."
AI_FAILURES = {AI_BUSY, AI_REJECTED, AI_DOWN, AI_ERROR}


class ChatCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.history = OrderedDict()
        self.session: aiohttp.ClientSession | None = None
        self.api_status = "Waiting for first request" if GEMINI_API_KEY else "GEMINI_API_KEY is missing"
        self.last_ask: dict[int, float] = {}
        self.asked_today: dict[tuple[int, str], int] = {}
        if not GEMINI_API_KEY:
            log.warning("GEMINI_API_KEY not set - AI chat is disabled")

    def allowed(self, user_id: int, now: float | None = None) -> str | None:
        """None if this person may ask now, else a friendly reason. Stops one person using up the free AI quota."""
        now = now or time.time()
        day = datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%d")
        wait = COOLDOWN_SECONDS - (now - self.last_ask.get(user_id, 0))
        if wait > 0:
            return f"⏳ Give me {int(wait) + 1}s before the next question."
        if self.asked_today.get((user_id, day), 0) >= DAILY_LIMIT:
            return f"🧢 That's your {DAILY_LIMIT} questions for today — back tomorrow!"
        self.last_ask[user_id] = now
        self.asked_today = {k: v for k, v in self.asked_today.items() if k[1] == day}   # forget older days
        self.asked_today[(user_id, day)] = self.asked_today.get((user_id, day), 0) + 1
        return None

    def refund(self, user_id: int, now: float | None = None):
        """Give a question back when the AI failed, so an outage doesn't use up anyone's daily limit."""
        day = datetime.fromtimestamp(now or time.time(), tz=timezone.utc).strftime("%Y-%m-%d")
        key = (user_id, day)
        if self.asked_today.get(key, 0) > 0:
            self.asked_today[key] -= 1
        self.last_ask.pop(user_id, None)

    async def cog_unload(self):
        if self.session and not self.session.closed:
            await self.session.close()

    async def _call_gemini(self, body: dict, model: str):
        if self.session is None or self.session.closed:
            self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8))
        headers = {"x-goog-api-key": GEMINI_API_KEY}
        status = 503
        try:
            async with self.session.post(GEMINI_URL.format(model=model), json=body, headers=headers) as resp:
                status = resp.status
                data = await resp.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            if status == 200:
                status = 503
            data = None
            log.warning("Gemini response failed for %s (%s)", model, type(exc).__name__)
        if status != 200:
            error = data.get("error") if isinstance(data, dict) else None
            codes = []
            if isinstance(error, dict):
                reasons = [
                    item.get("reason") for item in (error.get("details") or [])
                    if isinstance(item, dict)
                ]
                codes = [code for code in [error.get("status"), *reasons]
                         if isinstance(code, str) and re.fullmatch(r"[A-Z_]{1,60}", code)]
            detail = f" ({', '.join(codes)})" if codes else ""
            self.api_status = f"{model} returned HTTP {status}{detail}"
            log.warning("Gemini %s", self.api_status)
            return status, None
        self.api_status = f"Responding via {model}"
        return status, data

    async def write_text(self, instructions: str, text: str, max_chars: int = 900) -> str | None:
        """One plain AI write-up (no lookups), e.g. the end-of-session summary. None if the AI is unavailable."""
        if not GEMINI_API_KEY:
            return None
        body = {"systemInstruction": {"parts": [{"text": instructions}]},
                "contents": [{"role": "user", "parts": [{"text": text}]}]}
        models = [GEMINI_MODEL] + ([GEMINI_FALLBACK_MODEL] if GEMINI_FALLBACK_MODEL not in ("", GEMINI_MODEL) else [])
        for model in models:
            status, data = await self._call_gemini(body, model)
            if data is None:
                continue
            try:
                parts = data["candidates"][0]["content"].get("parts", [])
            except (KeyError, IndexError, TypeError, AttributeError):
                continue
            reply = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
            if reply:
                return reply[:max_chars]
        return None

    def _remember(self, key, user_turn, reply):
        history = self.history.setdefault(key, deque(maxlen=HISTORY_PAIRS * 2))
        history.extend((user_turn, {"role": "model", "parts": [{"text": reply}]}))
        self.history.move_to_end(key)
        if len(self.history) > HISTORY_CONTEXTS:
            self.history.popitem(last=False)

    async def _answer(self, message: discord.Message, prompt: str) -> str | PlayerComparison | FeatureReply:
        guild_id = str(message.guild.id) if message.guild else ""
        club = selected_club(guild_id, message.author.id) if guild_id else {"club_id": None, "name": "the club"}
        asker_ea = get_link(guild_id, str(message.author.id)) if guild_id else None

        history_key = (message.channel.id, getattr(message.author, "id", None), club["club_id"])
        user_turn = {"role": "user", "parts": [{"text": prompt}]}
        catalogue = command_catalog(self.bot, message.guild)
        twin_command = FEATURE_COMMANDS["player_twin"]
        availability = (
            r"(?:i (?:would like|want) to know if )?"
            r"(?:(?:do|does) (?:you|the bot) have |you have |is )"
            r"(?:the )?/?player[ -]?twin(?: installed| available)?[?.! ]*"
        )
        if re.fullmatch(availability, prompt, re.I):
            if twin_command in catalogue:
                return "Yes. Use `/playertwin` or ask me who an EA player plays like."
            return "`/playertwin` isn't registered in this context."

        twin_request = re.search(r"\bwho ([^?!.]{1,80}?) plays? (?:the )?most like[?.! ]*$", prompt, re.I)
        if twin_request and guild_id and twin_command in catalogue:
            player = twin_request.group(1).strip()
            linked = re.search(r"\(EA name: ([^)]+)\)$", player)
            screen = await show_feature(
                self.bot, guild_id, club, "player_twin",
                player=linked.group(1) if linked else player, asker_ea=asker_ea,
            )
            reply = FeatureReply(twin_command, screen)
            self._remember(history_key, user_turn, reply.summary())
            return reply

        history = self.history.get(history_key, ())
        lookups = {}
        body = {
            "systemInstruction": {"parts": [{"text": _system_prompt(club["name"], message.author.display_name, asker_ea, catalogue)}]},
            "contents": [*history, user_turn],
            "tools": TOOL_DECLARATIONS,
        }

        try:
            async with asyncio.timeout(25):
                status, reply = await self._generate_reply(body, club, GEMINI_MODEL, guild_id, asker_ea, catalogue, lookups,
                                                           asker_id=str(message.author.id))
                if (status == 404 or status == 429 or 500 <= status < 600) and (
                    GEMINI_FALLBACK_MODEL and GEMINI_FALLBACK_MODEL != GEMINI_MODEL
                ):
                    status, reply = await self._generate_reply(body, club, GEMINI_FALLBACK_MODEL, guild_id, asker_ea, catalogue,
                                                               lookups, asker_id=str(message.author.id))
        except TimeoutError:
            self.api_status = "Chat request timed out"
            status, reply = 503, None
        if reply is not None:
            if status == 200:
                history_text = reply.summary() if isinstance(reply, (PlayerComparison, FeatureReply, PictureReply)) else reply
                self._remember(history_key, user_turn, history_text)
            return reply
        if status == 429:
            return AI_BUSY
        if status in (400, 401, 403, 404):
            return AI_REJECTED
        return AI_DOWN

    async def _generate_reply(self, body, club, model, guild_id, asker_ea, catalogue, lookups, asker_id=None):
        club_id = club["club_id"]
        # Start the fallback from plain chat history so it never receives another model's signatures.
        contents = list(body["contents"])
        picture = None   # a card to show above the answer (e.g. the session picture)
        for _ in range(MAX_TOOL_ROUNDS + 1):
            status, data = await self._call_gemini({**body, "contents": contents}, model)
            if data is None:
                return status if status != 200 else 503, None
            try:
                content = data["candidates"][0]["content"]
                parts = content.get("parts", [])
            except (KeyError, IndexError, TypeError, AttributeError):
                self.api_status = f"{model} returned no answer"
                log.warning("Gemini %s", self.api_status)
                return 422, "🤐 I can't answer that one."

            calls = [p["functionCall"] for p in parts if "functionCall" in p]
            if not calls:
                reply = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
                reply = reply or "🤔 Not sure what to say to that."
                return 200, PictureReply(reply, picture) if picture else reply

            # Run each lookup Gemini asked for, then hand the results back.
            contents = [*contents, content]  # Preserve the model turn and its thought signatures.
            responses = []
            for call in calls:
                name, args = call.get("name"), call.get("args") or {}
                fn = TOOLS.get(name)
                try:
                    if name in GRAPHIC_TOOLS:
                        from ai_graphics import formation_graphic, squad_twins_graphic
                        if name == "make_formation_graphic":
                            guild = self.bot.get_guild(int(guild_id)) if guild_id else None
                            screen = await formation_graphic(guild, club["name"], str(args.get("formation", "")),
                                                             [str(p) for p in args.get("placements") or []])
                        else:
                            screen = await squad_twins_graphic(club["name"])
                        if not isinstance(screen, str):
                            return 200, FeatureReply("/lineup builder" if name == "make_formation_graphic"
                                                     else "/playertwin", screen)
                        result = {"error": screen}
                    elif name == "show_bot_feature":
                        feature = args.get("feature")
                        command = FEATURE_COMMANDS.get(feature)
                        if guild_id and command and command in catalogue:
                            params = {key: args[key] for key in ("player", "month", "days") if key in args}
                            screen = await show_feature(self.bot, guild_id, club, feature, asker_ea=asker_ea, **params)
                            return 200, FeatureReply(command, screen)
                        result = {"error": "That report is unavailable in this context. Use the registered slash commands."}
                    elif name == "get_predictions":
                        if guild_id:
                            import predictions as P
                            result = await asyncio.to_thread(P.chat_lookup, guild_id, asker_id)
                        else:
                            result = {"error": "Predictions are only available in the server."}
                    elif name == "get_session_summary":
                        if guild_id:
                            result, summary = await asyncio.to_thread(session_summary_data, guild_id,
                                                                      args.get("sessions_ago", 0))
                            if summary:
                                import session_story
                                from cogs.sessions import _tz
                                picture = await asyncio.to_thread(session_story.render_card, summary, _tz(guild_id))
                        else:
                            result = {"error": "Sessions are only available in the server."}
                    elif fn and club_id:
                        args = dict(args)
                        ids = lookup_clubs(args.pop("club", None), club_id)
                        target = ids[0] if len(ids) == 1 else ids
                        key = (name, tuple(ids), json.dumps(args, sort_keys=True))
                        if key not in lookups:
                            lookups[key] = await asyncio.to_thread(fn, target, **args)
                        result = lookups[key]
                        if name == "compare_players" and "left" in result:
                            label = " & ".join(_club_names(ids).values()) if len(ids) > 1 else club["name"]
                            return 200, PlayerComparison(label, result["days"], result["left"], result["right"])
                    else:
                        result = {"error": "Lookup not available here."}
                except Exception:
                    log.exception("Chat tool %s failed", name)
                    result = {"error": "The stats lookup failed."}
                response = {"name": name, "response": result}
                if call.get("id"):
                    response["id"] = call["id"]
                responses.append({"functionResponse": response})
            contents.append({"role": "user", "parts": responses})

        return 422, "🌀 That needed too many lookups - try asking something more specific."

    async def _send_comparison(self, message: discord.Message, card: PlayerComparison):
        guild = message.guild
        permissions = message.channel.permissions_for(guild.me) if guild and guild.me else None
        options = {"mention_author": False, "allowed_mentions": discord.AllowedMentions.none()}
        from discord.utils import escape_markdown

        if permissions is None or permissions.attach_files:
            try:
                png = await asyncio.to_thread(render_comparison, card)
                with png:
                    file = discord.File(png, filename="player-comparison.png", description=card.summary()[:1024])
                    try:
                        await message.reply(f"**{escape_markdown(card.title)}**", file=file, **options)
                    finally:
                        file.close()
                return
            except discord.Forbidden:
                log.info("Comparison attachment unavailable in channel %s", message.channel.id)
            except (OSError, ValueError):
                log.exception("Could not render a player comparison")

        if permissions is None or permissions.embed_links:
            embed = discord.Embed(title=card.title, description=f"{card.club} · {card.period}", colour=0x27AD94)
            for player, column in ((card.left, 1), (card.right, 2)):
                embed.add_field(name=player["player"], value="\n".join(
                    f"**{row[0]}** {row[column]}" for row in card.rows()
                ))
            try:
                await message.reply(embed=embed, **options)
                return
            except discord.Forbidden:
                log.info("Comparison embed unavailable in channel %s", message.channel.id)
        await message.reply(escape_markdown(card.summary()), **options)

    async def _send_feature(self, message, feature: FeatureReply):
        screen = feature.screen
        options = {"mention_author": False, "allowed_mentions": discord.AllowedMentions.none()}
        if isinstance(screen, str):
            await message.reply(screen, **options)
            return
        guild = message.guild
        permissions = message.channel.permissions_for(guild.me) if guild and guild.me else None
        if permissions is None or permissions.embed_links:
            try:
                if isinstance(screen, tuple):
                    embed, png = screen
                    if permissions is None or permissions.attach_files:
                        from cogs.stats import card_file
                        file = card_file(png)
                        try:
                            await message.reply(embed=embed, file=file, **options)
                        finally:
                            file.close()
                        return
                    screen = embed.copy()
                    screen.remove_image()
                await message.reply(embed=screen, **options)
                return
            except discord.Forbidden:
                log.info("Feature preview unavailable in channel %s", message.channel.id)
        await message.reply(f"Open `{feature.command}` to see this report.", **options)

    async def _send_picture(self, message, reply: PictureReply) -> bool:
        """Picture on top, the answer underneath (an attachment shows above an embed). False if not allowed."""
        guild = message.guild
        permissions = message.channel.permissions_for(guild.me) if guild and guild.me else None
        if permissions is not None and not (permissions.attach_files and permissions.embed_links):
            return False
        from cogs.stats import card_file
        from config import CLUB_COLOUR
        embed = discord.Embed(description=reply.text[:4000], colour=CLUB_COLOUR)
        file = card_file(reply.png)
        try:
            await message.reply(embed=embed, file=file, mention_author=False,
                                allowed_mentions=discord.AllowedMentions.none())
            return True
        except discord.Forbidden:
            log.info("Picture reply unavailable in channel %s", message.channel.id)
            return False
        finally:
            file.close()

    @commands.Cog.listener()
    async def on_command_error(self, ctx: commands.Context, error: commands.CommandError):
        # "@bot What..." looks like a text command to discord.py (prefix = mention). The bot only
        # uses slash commands, so ignore those; still log anything else.
        if isinstance(error, commands.CommandNotFound):
            return
        log.error("Command error in %s: %s", ctx.command, error, exc_info=error)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or not GEMINI_API_KEY or self.bot.user not in message.mentions:
            return

        prompt = re.sub(rf"<@!?{self.bot.user.id}>", "", message.content).strip()
        # Turn other @mentions into names (plus their linked EA name) so "@Dave's stats" works.
        other_mentions = [user for user in message.mentions if user.id != self.bot.user.id]
        links = (
            await asyncio.to_thread(get_all_links, str(message.guild.id))
            if message.guild and other_mentions else {}
        )
        for user in other_mentions:
            label = user.display_name + (f" (EA name: {links[str(user.id)]})" if str(user.id) in links else "")
            prompt = re.sub(rf"<@!?{user.id}>", lambda _: label, prompt)

        if not prompt:
            await message.reply("👋 Ask me something - e.g. `@me what are my passing stats this month?`",
                                mention_author=False, allowed_mentions=discord.AllowedMentions.none())
            return
        reason = self.allowed(message.author.id)
        if reason:
            await message.reply(reason, mention_author=False, allowed_mentions=discord.AllowedMentions.none())
            return

        async with message.channel.typing():
            try:
                reply = await self._answer(message, prompt)
            except Exception:
                log.exception("Chat request failed")
                reply = AI_ERROR
        if isinstance(reply, str) and reply in AI_FAILURES:
            self.refund(message.author.id)

        if isinstance(reply, PlayerComparison):
            await self._send_comparison(message, reply)
            return

        if isinstance(reply, FeatureReply):
            await self._send_feature(message, reply)
            return

        if isinstance(reply, PictureReply):
            if await self._send_picture(message, reply):
                return
            reply = reply.text   # no permission for pictures: plain text below

        first = True
        for part in _chunks(reply):
            if first:
                await message.reply(part, mention_author=False, allowed_mentions=discord.AllowedMentions.none())
                first = False
            else:
                await message.channel.send(part, allowed_mentions=discord.AllowedMentions.none())


async def setup(bot: commands.Bot):
    await bot.add_cog(ChatCog(bot))
