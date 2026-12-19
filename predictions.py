"""
Predictions game: an hour before kick-off the bot posts (with @everyone) three questions. The player
menus list tonight's sheet first, then the rest of the linked squad. Everyone picks until kick-off;
at the end of the night a results post shows everyone's picks and who was spot on or closest.
The chat can also answer "what are my predictions for tonight?" via chat_lookup().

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
    """Sessions kicking off within the next hour without a published predictions round."""
    ensure_schema()
    now = int(now or time.time())
    with connect() as conn:
        return [dict(r) for r in conn.execute(
            """SELECT * FROM sessions s WHERE cancelled=0 AND message_id IS NOT NULL AND starts_at>? AND starts_at<=?
               AND NOT EXISTS (SELECT 1 FROM prediction_rounds p WHERE p.session_id=s.id
                               AND (p.message_id IS NOT NULL OR p.closed=1))""",
            (now, now + OPEN_MINUTES * 60))]


def open_rounds(now: Optional[float] = None) -> list[dict]:
    ensure_schema()
    with connect() as conn:
        return [_round(r) for r in conn.execute(
            """SELECT p.*, s.starts_at AS session_kickoff, COALESCE(s.cancelled,1) AS session_cancelled
               FROM prediction_rounds p LEFT JOIN sessions s ON s.id=p.session_id
               WHERE p.closed=0"""
        )]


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
    if question not in QUESTIONS:
        raise ValueError("Unknown question.")
    if question == "wins" and answer not in WIN_OPTIONS:
        raise ValueError("Pick a number of wins.")
    with connect() as conn:
        # Lock before checking current state so a stale menu cannot save after a close or reschedule.
        conn.execute("BEGIN IMMEDIATE")
        state = conn.execute(
            """SELECT p.closed, p.players, s.starts_at, s.cancelled FROM prediction_rounds p
               JOIN sessions s ON s.id=p.session_id WHERE p.session_id=?""",
            (rnd["session_id"],),
        ).fetchone()
        current_time = time.time() if now is None else now
        if not state or state["closed"] or state["cancelled"] or current_time >= state["starts_at"]:
            raise ValueError("Predictions are closed.")
        if question in ("scorer", "potd") and answer not in json.loads(state["players"]):
            raise ValueError("That player isn't on tonight's sheet.")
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


def wins_number(answer: str) -> int:
    return 10 if answer == "10+" else int(answer)


def breakdown(session_id: int) -> Optional[dict]:
    """Everything the results post needs: what happened, who called each question (or was closest on
    wins), and every person's picks marked right/wrong with their points. None before scoring."""
    rnd = get_round(session_id)
    if not rnd or not rnd["actual"]:
        return None
    actual, names = rnd["actual"], rnd["players"]
    all_picks = picks(session_id)
    real = min(actual["wins"], 10)
    people = []
    for did, answers in all_picks.items():
        pts, _ = points_for(answers, actual)
        marks = {}
        if answers.get("scorer"):
            marks["scorer"] = (names.get(answers["scorer"], "?"), answers["scorer"] in actual["scorers"])
        if answers.get("potd"):
            marks["potd"] = (names.get(answers["potd"], "?"), bool(actual.get("potd")) and answers["potd"] == actual["potd"])
        if answers.get("wins"):
            off = abs(wins_number(answers["wins"]) - real)
            marks["wins"] = (answers["wins"], off)
        people.append({"discord_id": did, "points": pts, "marks": marks})
    people.sort(key=lambda p: (-p["points"], p["discord_id"]))
    win_guesses = [(p["discord_id"], p["marks"]["wins"][1]) for p in people if "wins" in p["marks"]]
    closest = min((off for _, off in win_guesses), default=None)
    return {
        "actual": actual,
        "people": people,
        "scorer_right": [p["discord_id"] for p in people if p["marks"].get("scorer", ("", False))[1]],
        "potd_right": [p["discord_id"] for p in people if p["marks"].get("potd", ("", False))[1]],
        "wins_exact": [d for d, off in win_guesses if off == 0],
        "wins_closest": [d for d, off in win_guesses if closest and off == closest],
        "wins_closest_off": closest,
        "perfect": [p["discord_id"] for p in people
                    if len(p["marks"]) == 3 and p["marks"]["scorer"][1] and p["marks"]["potd"][1]
                    and p["marks"]["wins"][1] == 0],
    }


def latest_round(guild_id: str) -> Optional[dict]:
    """The guild's current round: an open one if there is one, else the most recent."""
    ensure_schema()
    with connect() as conn:
        row = conn.execute(
            """SELECT p.*, s.starts_at AS session_kickoff, COALESCE(s.cancelled,0) AS session_cancelled
               FROM prediction_rounds p LEFT JOIN sessions s ON s.id=p.session_id
               WHERE p.guild_id=? ORDER BY p.closed ASC, p.closes_at DESC LIMIT 1""", (str(guild_id),)).fetchone()
    return _round(row)


def _named(answers: dict, names: dict) -> dict:
    return {QUESTIONS[q]: (names.get(a, a) if q != "wins" else a) for q, a in answers.items() if q in QUESTIONS}


def chat_lookup(guild_id: str, asker_id: Optional[str], now: Optional[float] = None) -> dict:
    """Facts for the AI chat: the asker's picks for the current/latest round, everyone's once picks have
    locked at kick-off (they stay hidden before that), and the results when it's been scored."""
    now = time.time() if now is None else now
    rnd = latest_round(guild_id)
    if not rnd:
        return {"status": "none", "note": f"No predictions round has run yet. They open {OPEN_MINUTES} minutes "
                                         "before kick-off of each session."}
    kickoff = rnd.get("session_kickoff") or rnd["closes_at"]
    if rnd.get("session_cancelled"):
        status = "cancelled"
    elif rnd["actual"]:
        status = "scored"
    elif rnd["closed"] or now >= kickoff:
        status = "locked"
    else:
        status = "open"
    all_picks = picks(rnd["session_id"])
    names = rnd["players"]
    out = {"status": status, "kickoff_unix": kickoff, "people_who_predicted": len(all_picks),
           "points": "Top scorer 3 · Player of the Day 3 · Wins 2 exact / 1 if off by one"}
    if rnd.get("message_id"):
        out["predictions_post"] = f"https://discord.com/channels/{rnd['guild_id']}/{rnd['channel_id']}/{rnd['message_id']}"
    mine = all_picks.get(str(asker_id)) if asker_id else None
    out["asker_picks"] = _named(mine, names) if mine else "The asker hasn't made any picks for this round."
    if status == "open":
        out["others_picks"] = "Hidden until kick-off, so nobody can copy."
        if not mine:
            out["how_to_pick"] = "Use the menus on the predictions post before kick-off."
    elif all_picks:
        out["everyone_picks"] = {f"<@{did}>": _named(a, names) for did, a in all_picks.items()}
    if status == "scored":
        b = breakdown(rnd["session_id"])
        a = b["actual"]
        out["answers"] = {"top_scorer": ", ".join(a.get("scorer_names") or []) or "nobody",
                          "top_scorer_goals": a["top_goals"], "player_of_the_day": a.get("potd_name") or "—",
                          "wins": a["wins"]}
        out["points_tonight"] = {f"<@{p['discord_id']}>": p["points"] for p in b["people"]}
        out["spot_on_wins"] = [f"<@{d}>" for d in b["wins_exact"]]
        if not b["wins_exact"] and b["wins_closest"]:
            out["closest_on_wins"] = {"who": [f"<@{d}>" for d in b["wins_closest"]], "off_by": b["wins_closest_off"]}
    out["how_to_answer"] = ("Answer from these facts only. Mentions like <@id> can be written as-is; Discord shows "
                            "the name. Use <t:kickoff_unix:R> for the kick-off time.")
    return out


def leaderboard(guild_id: str, since: int) -> list[tuple[str, int, int]]:
    """[(discord id, points, rounds played)] for rounds scored since `since`."""
    ensure_schema()
    with connect() as conn:
        rows = conn.execute(
            """SELECT r.session_id, r.actual, p.discord_id, p.question, p.answer
               FROM prediction_rounds r JOIN prediction_picks p ON p.session_id=r.session_id
               WHERE r.guild_id=? AND r.actual IS NOT NULL AND r.closes_at>=?
               ORDER BY r.session_id, p.discord_id""",
            (str(guild_id), since),
        ).fetchall()
    totals: dict[str, list[int]] = {}
    actuals = {}
    entries = {}
    for row in rows:
        sid, did = row["session_id"], row["discord_id"]
        if sid not in actuals:
            actuals[sid] = json.loads(row["actual"])
        entries.setdefault((sid, did), {})[row["question"]] = row["answer"]
    for (sid, did), answers in entries.items():
        total = totals.setdefault(did, [0, 0])
        total[0] += points_for(answers, actuals[sid])[0]
        total[1] += 1
    return sorted(((d, p, n) for d, (p, n) in totals.items()), key=lambda x: (-x[1], x[2], x[0]))


def month_start(tz) -> int:
    now = datetime.now(tz)
    return int(now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp())
