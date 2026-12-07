"""
Predictions game: an hour before kick-off the bot posts (with @everyone) three questions built
from the attendance sheet, everyone picks until kick-off, and the end-of-night awards post shows
who called it.

  ⚽ Top scorer tonight     — 3 points (any of the joint top scorers counts)
  🌟 Player of the Day      — 3 points
  ✅ How many wins tonight? — 2 points exact, 1 point if off by one

The monthly table is /predictions.
"""

import json
import time
from datetime import datetime
from typing import Optional

from db import connect

OPEN_MINUTES = 60
QUESTIONS = {"scorer": "⚽ Top scorer tonight", "potd": "🌟 Player of the Day", "wins": "✅ How many wins tonight?"}
WIN_OPTIONS = [str(i) for i in range(10)] + ["10+"]
POINTS = {"scorer": 3, "potd": 3, "wins_exact": 2, "wins_close": 1}

SCHEMA = """
CREATE TABLE IF NOT EXISTS prediction_rounds (
    session_id INTEGER PRIMARY KEY,
    guild_id   TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    message_id TEXT,
    closes_at  INTEGER NOT NULL,
    players    TEXT NOT NULL,           -- {discord id: name} from the attendance sheet
    closed     INTEGER NOT NULL DEFAULT 0,
    actual     TEXT                      -- filled in when scored
);
CREATE INDEX IF NOT EXISTS idx_prediction_rounds_msg ON prediction_rounds (message_id);
CREATE TABLE IF NOT EXISTS prediction_picks (
    session_id INTEGER NOT NULL,
    discord_id TEXT NOT NULL,
    question   TEXT NOT NULL,
    answer     TEXT NOT NULL,
    PRIMARY KEY (session_id, discord_id, question)
);
"""


def ensure_schema():
    with connect() as conn:
        conn.executescript(SCHEMA)


def _round(r) -> Optional[dict]:
    if not r:
        return None
    d = dict(r)
    d["players"] = json.loads(d["players"])
    d["actual"] = json.loads(d["actual"]) if d["actual"] else None
    return d


def get_round(session_id: int) -> Optional[dict]:
    ensure_schema()
    with connect() as conn:
        return _round(conn.execute("SELECT * FROM prediction_rounds WHERE session_id=?", (session_id,)).fetchone())


def round_by_message(message_id: int) -> Optional[dict]:
    ensure_schema()
    with connect() as conn:
        return _round(conn.execute("SELECT * FROM prediction_rounds WHERE message_id=?", (str(message_id),)).fetchone())


def sessions_to_open(now: Optional[float] = None) -> list[dict]:
    """Sessions kicking off within the next hour that don't have a predictions round yet."""
    ensure_schema()
    now = int(now or time.time())
    with connect() as conn:
        return [dict(r) for r in conn.execute(
            """SELECT * FROM sessions s WHERE cancelled=0 AND message_id IS NOT NULL AND starts_at>? AND starts_at<=?
               AND NOT EXISTS (SELECT 1 FROM prediction_rounds p WHERE p.session_id=s.id)""",
            (now, now + OPEN_MINUTES * 60))]


def open_rounds(now: Optional[float] = None) -> list[dict]:
    ensure_schema()
    with connect() as conn:
        return [_round(r) for r in conn.execute("SELECT * FROM prediction_rounds WHERE closed=0")]


def create_round(session_id: int, guild_id: str, channel_id: str, closes_at: int, players: dict[str, str]):
    ensure_schema()
    with connect() as conn:
        conn.execute("INSERT OR IGNORE INTO prediction_rounds (session_id, guild_id, channel_id, closes_at, players) "
                     "VALUES (?,?,?,?,?)", (session_id, str(guild_id), str(channel_id), int(closes_at), json.dumps(players)))


def update_round(session_id: int, **fields):
    if "players" in fields:
        fields["players"] = json.dumps(fields["players"])
    if "actual" in fields:
        fields["actual"] = json.dumps(fields["actual"])
    with connect() as conn:
        conn.execute(f"UPDATE prediction_rounds SET {', '.join(f'{k}=?' for k in fields)} WHERE session_id=?",
                     (*fields.values(), session_id))


def pick(rnd: dict, discord_id: str, question: str, answer: str, now: Optional[float] = None):
    if rnd["closed"] or (now or time.time()) >= rnd["closes_at"]:
        raise ValueError("Predictions closed at kick-off.")
    if question not in QUESTIONS:
        raise ValueError("Unknown question.")
    if question == "wins" and answer not in WIN_OPTIONS:
        raise ValueError("Pick a number of wins.")
    if question in ("scorer", "potd") and answer not in rnd["players"]:
        raise ValueError("That player isn't on tonight's sheet.")
    with connect() as conn:
        conn.execute("INSERT INTO prediction_picks VALUES (?,?,?,?) ON CONFLICT(session_id, discord_id, question) "
                     "DO UPDATE SET answer=excluded.answer", (rnd["session_id"], str(discord_id), question, answer))


def picks(session_id: int) -> dict[str, dict[str, str]]:
    """{discord id: {question: answer}}"""
    ensure_schema()
    out: dict[str, dict[str, str]] = {}
    with connect() as conn:
        for r in conn.execute("SELECT * FROM prediction_picks WHERE session_id=?", (session_id,)):
            out.setdefault(r["discord_id"], {})[r["question"]] = r["answer"]
    return out


# --------------------------------------------------------------------------- #
#  Scoring
# --------------------------------------------------------------------------- #
def actual_from(record: dict, rows: list[dict], links: dict[str, str], potd_discord_id: Optional[str],
                potd_name: Optional[str]) -> dict:
    """What really happened: top scorer discord ids (joint ones all count), POTD id, number of wins."""
    by_ea = {name.casefold(): did for did, name in links.items()}
    goals: dict[str, int] = {}
    ids_for: dict[str, set] = {}
    shown: dict[str, str] = {}
    for p in json.loads(record.get("players") or "[]"):
        key = p["name"].casefold()
        shown.setdefault(key, p["name"])
        goals[key] = goals.get(key, 0) + (p.get("goals") or 0)
        ids_for.setdefault(key, set()).update(str(d) for d in (p.get("discord_ids") or []))
        if key in by_ea:
            ids_for[key].add(by_ea[key])
    best = max(goals.values(), default=0)
    scorers = sorted({d for k, g in goals.items() if best and g == best for d in ids_for.get(k, set())})
    potd = potd_discord_id or (by_ea.get(potd_name.casefold()) if potd_name else None)
    return {"scorers": scorers, "top_goals": best, "potd": potd, "potd_name": potd_name,
            "wins": sum(r["result"] == "W" for r in rows),
            "scorer_names": sorted((shown[k] for k, g in goals.items() if best and g == best), key=str.casefold)}


def points_for(answers: dict[str, str], actual: dict) -> tuple[int, list[str]]:
    """(points, what they got right)"""
    pts, right = 0, []
    if answers.get("scorer") and answers["scorer"] in actual["scorers"]:
        pts += POINTS["scorer"]
        right.append("top scorer")
    if answers.get("potd") and actual.get("potd") and answers["potd"] == actual["potd"]:
        pts += POINTS["potd"]
        right.append("Player of the Day")
    if answers.get("wins"):
        guess = 10 if answers["wins"] == "10+" else int(answers["wins"])
        real = min(actual["wins"], 10)
        if guess == real:
            pts += POINTS["wins_exact"]
            right.append("wins (exact)")
        elif abs(guess - real) == 1:
            pts += POINTS["wins_close"]
            right.append("wins (close)")
    return pts, right


def score(session_id: int, actual: dict) -> list[tuple[str, int, list[str]]]:
    """Save what happened and return [(discord id, points, got right)], best first."""
    update_round(session_id, actual=actual, closed=1)
    out = [(did, *points_for(answers, actual)) for did, answers in picks(session_id).items()]
    out.sort(key=lambda x: -x[1])
    return out


def result_lines(session_id: int) -> list[str]:
    """Lines for the end-of-night awards post."""
    rnd = get_round(session_id)
    if not rnd or not rnd["actual"]:
        return []
    actual = rnd["actual"]
    scored = [(did, *points_for(a, actual)) for did, a in picks(session_id).items()]
    if not scored:
        return []
    scored.sort(key=lambda x: -x[1])
    top = [f"<@{did}> **{pts} pts**" + (f" · {', '.join(right)}" if right else "") for did, pts, right in scored[:5] if pts]
    answer = (f"Answers: top scorer {', '.join(actual.get('scorer_names') or []) or 'nobody'}"
              f" ({actual['top_goals']}) · POTD {actual.get('potd_name') or '—'} · {actual['wins']} wins")
    if not top:
        top = ["Nobody called it tonight 😅"]
    return top + [f"{len(scored)} predicted · {answer}"]


def leaderboard(guild_id: str, since: int) -> list[tuple[str, int, int]]:
    """[(discord id, points, rounds played)] for rounds scored since `since`."""
    ensure_schema()
    with connect() as conn:
        rounds = [_round(r) for r in conn.execute(
            "SELECT * FROM prediction_rounds WHERE guild_id=? AND actual IS NOT NULL AND closes_at>=?",
            (str(guild_id), since))]
    totals: dict[str, list[int]] = {}
    for rnd in rounds:
        for did, answers in picks(rnd["session_id"]).items():
            t = totals.setdefault(did, [0, 0])
            t[0] += points_for(answers, rnd["actual"])[0]
            t[1] += 1
    return sorted(((d, p, n) for d, (p, n) in totals.items()), key=lambda x: (-x[1], x[2]))


def month_start(tz) -> int:
    now = datetime.now(tz)
    return int(now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp())
