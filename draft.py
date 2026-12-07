"""
Captains' draft: two captains pick teams from tonight's players, one pick at a time.

The pool starts as everyone who's around tonight (✅ signed up, 🎧 in voice, 🎮 just played)
and anyone can add people (server members or guest names) before it starts.

Fairness tweaks:
  - a coin flip decides who picks first
  - snake order (A, B, B, A, A, B...), so picking first isn't a big advantage
  - each pick has a timer; when it runs out the best available player is picked automatically

This module is the game logic and the results card; cogs/draft.py is the Discord side.
State lives in the drafts table as JSON so a restart doesn't lose a draft.
"""

import io
import json
import random
import time
from datetime import datetime
from typing import Optional

from db import connect

PICK_SECONDS = 90
LOBBY_HOURS = 6        # a lobby nobody starts goes stale after this
MAX_POOL = 25          # Discord menus show at most 25 options

SCHEMA = """
CREATE TABLE IF NOT EXISTS drafts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id    TEXT NOT NULL,
    channel_id  TEXT NOT NULL,
    message_id  TEXT,
    created_by  TEXT NOT NULL,
    created_at  INTEGER NOT NULL,
    state       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_drafts_message ON drafts (message_id);
CREATE INDEX IF NOT EXISTS idx_drafts_guild ON drafts (guild_id, id);
"""

ROLE_SHORT = {"goalkeeper": "GK", "defender": "DEF", "midfielder": "MID", "forward": "FWD"}


def ensure_schema():
    with connect() as conn:
        conn.executescript(SCHEMA)


# --------------------------------------------------------------------------- #
#  Storage
# --------------------------------------------------------------------------- #
def new_state(created_by: str, pool: list[str], names: dict[str, str], sources: dict[str, str]) -> dict:
    pool = list(dict.fromkeys(pool))[:MAX_POOL]
    return {"phase": "lobby", "pool": pool, "names": {p: names.get(p, p) for p in pool},
            "sources": {p: sources.get(p, "➕") for p in pool}, "captains": [], "picks": [],
            "first": 0, "deadline": None, "started_by": created_by, "auto": []}


def create(guild_id: str, channel_id: str, created_by: str, state: dict) -> int:
    ensure_schema()
    with connect() as conn:
        return conn.execute("INSERT INTO drafts (guild_id, channel_id, created_by, created_at, state) "
                            "VALUES (?,?,?,?,?)", (str(guild_id), str(channel_id), str(created_by),
                                                   int(time.time()), json.dumps(state))).lastrowid


def set_message(draft_id: int, message_id: int):
    with connect() as conn:
        conn.execute("UPDATE drafts SET message_id=? WHERE id=?", (str(message_id), draft_id))


def save(draft: dict):
    with connect() as conn:
        conn.execute("UPDATE drafts SET state=? WHERE id=?", (json.dumps(draft["state"]), draft["id"]))


def _row(r) -> Optional[dict]:
    if not r:
        return None
    d = dict(r)
    d["state"] = json.loads(d["state"])
    return d


def by_message(message_id: int) -> Optional[dict]:
    ensure_schema()
    with connect() as conn:
        return _row(conn.execute("SELECT * FROM drafts WHERE message_id=?", (str(message_id),)).fetchone())


def get(draft_id: int) -> Optional[dict]:
    ensure_schema()
    with connect() as conn:
        return _row(conn.execute("SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone())


def active(guild_id: str) -> Optional[dict]:
    """The guild's draft still in the lobby or being picked (stale lobbies don't count)."""
    ensure_schema()
    with connect() as conn:
        rows = conn.execute("SELECT * FROM drafts WHERE guild_id=? ORDER BY id DESC LIMIT 5", (str(guild_id),)).fetchall()
    for r in rows:
        d = _row(r)
        phase = d["state"]["phase"]
        if phase == "drafting" or (phase == "lobby" and time.time() - d["created_at"] < LOBBY_HOURS * 3600):
            return d
    return None


def overdue(now: Optional[float] = None) -> list[dict]:
    """Drafts whose captain ran out of time."""
    ensure_schema()
    now = now or time.time()
    with connect() as conn:
        rows = conn.execute("SELECT * FROM drafts WHERE state LIKE '%\"phase\": \"drafting\"%'").fetchall()
    return [d for d in map(_row, rows) if d["state"]["deadline"] and d["state"]["deadline"] <= now]


# --------------------------------------------------------------------------- #
#  Lobby
# --------------------------------------------------------------------------- #
def add_players(state: dict, people: dict[str, str], source: str = "➕") -> list[str]:
    """Add {id: name}; returns who was actually added (not already in, pool not full)."""
    added = []
    for pid, name in people.items():
        if pid in state["pool"] or len(state["pool"]) >= MAX_POOL:
            continue
        state["pool"].append(pid)
        state["names"][pid] = name
        state["sources"][pid] = source
        added.append(pid)
    return added


def remove_players(state: dict, ids: list[str]):
    for pid in ids:
        if pid in state["pool"]:
            state["pool"].remove(pid)
        if pid in state["captains"]:
            state["captains"].remove(pid)


def can_captain(state: dict) -> list[str]:
    """Guests have no Discord account to pick with, so they can't captain."""
    return [p for p in state["pool"] if not p.startswith("guest:")]


def set_captains(state: dict, ids: list[str]):
    state["captains"] = [p for p in ids if p in can_captain(state)][:2]


def random_captains(state: dict, rng=random):
    eligible = can_captain(state)
    state["captains"] = rng.sample(eligible, 2) if len(eligible) >= 2 else []


def can_start(state: dict) -> Optional[str]:
    """None if ready, otherwise what's missing."""
    if len(state["captains"]) != 2:
        return "Choose 2 captains first (or 🎲 random captains). Guests can't be captains."
    if len(available(state)) < 2:
        return "Need at least 2 players besides the captains."
    return None


def start(state: dict, now: Optional[float] = None, rng=random):
    state["phase"] = "drafting"
    state["first"] = rng.randint(0, 1)          # coin flip
    state["picks"] = []
    state["deadline"] = (now or time.time()) + PICK_SECONDS


# --------------------------------------------------------------------------- #
#  Drafting
# --------------------------------------------------------------------------- #
def team_for_pick(i: int, first: int) -> int:
    """Snake order: A B B A A B B A ... (A = whoever won the coin flip)."""
    rnd, pos = divmod(i, 2)
    takes_first = (pos == 0) == (rnd % 2 == 0)
    return first if takes_first else 1 - first


def available(state: dict) -> list[str]:
    taken = set(state["captains"]) | set(state["picks"])
    return [p for p in state["pool"] if p not in taken]


def on_the_clock(state: dict) -> Optional[str]:
    """The captain who picks next, or None when the draft is over."""
    if state["phase"] != "drafting":
        return None
    return state["captains"][team_for_pick(len(state["picks"]), state["first"])]


def teams(state: dict) -> list[list[tuple[int, str]]]:
    """[[(pick number, id)...], [...]]: captain first as pick 0, then picks in order."""
    out = [[(0, state["captains"][0])], [(0, state["captains"][1])]] if len(state["captains"]) == 2 else [[], []]
    for i, pid in enumerate(state["picks"]):
        out[team_for_pick(i, state["first"])].append((i + 1, pid))
    return out


def pick(state: dict, pid: str, now: Optional[float] = None, auto: bool = False) -> bool:
    """Make the next pick. Returns True when that finished the draft. The last player goes automatically."""
    if state["phase"] != "drafting" or pid not in available(state):
        raise ValueError("That player isn't available.")
    state["picks"].append(pid)
    if auto:
        state["auto"].append(pid)
    left = available(state)
    if len(left) == 1:                               # nobody to choose between: last one goes straight in
        state["picks"].append(left[0])
        left = []
    if not left:
        state["phase"] = "done"
        state["deadline"] = None
        return True
    state["deadline"] = (now or time.time()) + PICK_SECONDS
    return False


def best_available(state: dict, info: dict[str, dict]) -> str:
    """Auto-pick: highest recent rating, then most games; unknown players last."""
    return max(available(state), key=lambda p: ((info.get(p) or {}).get("rating") or 0,
                                                (info.get(p) or {}).get("games") or 0))


# --------------------------------------------------------------------------- #
#  Player info (recent form, from saved games across every club)
# --------------------------------------------------------------------------- #
def player_info(guild_id: str, ids: list[str], days: int = 60) -> dict[str, dict]:
    """{discord id: {"ea", "rating", "games", "role"}} for linked players; guests and unlinked get nothing."""
    members = [p for p in ids if not p.startswith("guest:")]
    if not members:
        return {}
    marks = ",".join("?" * len(members))
    since = int(time.time()) - days * 86400
    with connect() as conn:
        links = {r["discord_id"]: r["ea_name"] for r in conn.execute(
            f"SELECT discord_id, ea_name FROM ea_links WHERE guild_id=? AND discord_id IN ({marks})",
            (str(guild_id), *members))}
        out = {}
        for did, ea in links.items():
            row = conn.execute("""
                SELECT COUNT(*) AS games, AVG(mp.rating) AS rating
                FROM match_players mp CROSS JOIN matches m ON m.club_id=mp.club_id AND m.match_id=mp.match_id
                WHERE mp.name=? COLLATE NOCASE AND m.ts>=?""", (ea, since)).fetchone()
            role = conn.execute("""
                SELECT mp.pos FROM match_players mp CROSS JOIN matches m ON m.club_id=mp.club_id AND m.match_id=mp.match_id
                WHERE mp.name=? COLLATE NOCASE AND m.ts>=? AND mp.pos IS NOT NULL
                GROUP BY mp.pos ORDER BY COUNT(*) DESC LIMIT 1""", (ea, since)).fetchone()
            out[did] = {"ea": ea, "games": row["games"] or 0,
                        "rating": round(row["rating"], 2) if row["rating"] is not None else None,
                        "role": ROLE_SHORT.get((role["pos"] or "").lower(), "") if role else ""}
    return out


def describe(pid: str, info: dict[str, dict]) -> str:
    i = info.get(pid)
    if not i or not i["games"]:
        return "Guest" if pid.startswith("guest:") else "No recent games"
    bits = [f"{i['rating']:.1f} avg" if i["rating"] is not None else None, i["role"] or None,
            f"{i['games']} game{'s' if i['games'] != 1 else ''}"]
    return " · ".join(b for b in bits if b)


# --------------------------------------------------------------------------- #
#  Results
# --------------------------------------------------------------------------- #
def awards(state: dict, info: dict[str, dict]) -> dict:
    """Team averages, the steal of the draft and the last pick."""
    rated = lambda p: (info.get(p) or {}).get("rating")
    team_avgs = []
    for team in teams(state):
        rs = [rated(p) for _, p in team if rated(p) is not None]
        team_avgs.append(round(sum(rs) / len(rs), 2) if rs else None)
    # steal: picked much later than their rating says they should have gone
    ranked = sorted((p for p in state["picks"] if rated(p) is not None), key=lambda p: -rated(p))
    rank = {p: i + 1 for i, p in enumerate(ranked)}
    steal = None
    if ranked:
        best = max(ranked, key=lambda p: (state["picks"].index(p) + 1 - rank[p], rated(p)))
        if state["picks"].index(best) + 1 - rank[best] >= 2:
            steal = best
    return {"team_avgs": team_avgs, "steal": steal, "last": state["picks"][-1] if state["picks"] else None}


def grades_facts(state: dict, info: dict[str, dict]) -> str:
    """Draft results as text for the AI to grade."""
    lines = []
    for t, team in enumerate(teams(state)):
        cap = state["names"].get(team[0][1], "?")
        lines.append(f"Team {cap} (captain {cap}{', picked first' if t == state['first'] else ''}):")
        for no, pid in team[1:]:
            lines.append(f"- pick #{no}: {state['names'].get(pid, pid)} ({describe(pid, info)})"
                         + (" [auto-picked, captain ran out of time]" if pid in state.get("auto", []) else ""))
    return "\n".join(lines)


GRADE_INSTRUCTIONS = (
    "You are a funny football pundit grading a Pro Clubs captains' draft for a friends' Discord. "
    "Use ONLY the facts given (recent average match rating, usual role, games played). "
    "Give each captain a letter grade (A+ to F) and one short witty line on their draft: "
    "best pick, a reach, or a missing position. Then one line predicting the winner. "
    "Friendly banter, never mean. Plain text, no headings, no @mentions, at most 4 lines, under 500 characters."
)


TEAM_COLOURS = [(255, 200, 60), (90, 170, 255)]


def render_card(state: dict, info: dict[str, dict], tz=None, when: Optional[float] = None) -> bytes:
    from PIL import Image, ImageDraw
    from awards import BG_BOTTOM, BG_TOP, GOLD, H, LINE, MUTED, TEXT, TILE, W, _fit
    from fonts import font
    img = Image.new("RGB", (W, H), BG_TOP)
    d = ImageDraw.Draw(img)
    for y in range(H):
        t = y / H
        d.line([(0, y), (W, y)], fill=tuple(int(a + (b - a) * t) for a, b in zip(BG_TOP, BG_BOTTOM)))
    d.rectangle([0, 0, W // 2, 8], fill=TEAM_COLOURS[0])
    d.rectangle([W // 2, 0, W, 8], fill=TEAM_COLOURS[1])

    day = datetime.fromtimestamp(when or time.time(), tz).strftime("%A %d %B %Y").replace(" 0", " ")
    d.text((W // 2, 28), "DRAFT NIGHT", font=font(40, True), fill=TEXT, anchor="ma")
    d.text((W // 2, 80), day, font=font(22), fill=MUTED, anchor="ma")

    res = awards(state, info)
    all_teams = teams(state)
    rows = max(len(t) for t in all_teams)
    row_h = max(30, min(44, 400 // max(rows, 1)))
    for t, team in enumerate(all_teams):
        x0 = 50 if t == 0 else W // 2 + 15
        x1 = W // 2 - 15 if t == 0 else W - 50
        colour = TEAM_COLOURS[t]
        cap = state["names"].get(team[0][1], "?")
        head, hf = _fit(d, f"TEAM {cap.upper()}", x1 - x0 - 120, 28)
        d.text((x0, 124), head, font=hf, fill=colour)
        avg = res["team_avgs"][t]
        if avg is not None:
            d.text((x1, 128), f"{avg:.2f} avg", font=font(22, True), fill=TEXT, anchor="ra")
        if t == state["first"]:
            d.text((x0, 160), "won the coin flip, picked first", font=font(16), fill=MUTED)
        y = 190
        for no, pid in team:
            d.rounded_rectangle([x0, y, x1, y + row_h - 6], radius=10, fill=TILE)
            mid = y + (row_h - 6) / 2
            tag = "C" if no == 0 else f"#{no}"
            d.text((x0 + 14, mid), tag, font=font(min(20, row_h - 16), True), fill=colour, anchor="lm")
            name = state["names"].get(pid, pid)
            label, nf = _fit(d, name + ("  ★ STEAL" if pid == res["steal"] else ""), x1 - x0 - 200, min(22, row_h - 14))
            d.text((x0 + 66, mid), label, font=nf, fill=GOLD if pid == res["steal"] else TEXT, anchor="lm")
            desc = describe(pid, info)
            i = info.get(pid)
            right = f"{i['rating']:.1f}  {i['role']}".strip() if i and i.get("rating") is not None else desc
            right, rf = _fit(d, right, 120, min(18, row_h - 16), bold=False, min_size=12)
            d.text((x1 - 14, mid), right, font=rf, fill=MUTED, anchor="rm")
            y += row_h
    d.line([(W // 2, 120), (W // 2, H - 70)], fill=LINE, width=2)

    notes = []
    if res["steal"]:
        p = res["steal"]
        notes.append(f"Steal of the draft: {state['names'].get(p, p)} (pick #{state['picks'].index(p) + 1})")
    if res["last"]:
        notes.append(f"Last pick: {state['names'].get(res['last'], res['last'])}")
    footer, ff = _fit(d, "   ·   ".join(notes) or "Snake draft · coin flip for first pick", W - 100, 20, bold=False)
    d.text((W // 2, H - 44), footer, font=ff, fill=GOLD if res["steal"] else MUTED, anchor="ma")
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()


# --------------------------------------------------------------------------- #
#  Team lineups (pitch graphics after the draft)
# --------------------------------------------------------------------------- #
LINEUP_FORMATION = "4-3-3"


def team_lineup(guild_id: str, state: dict, team_index: int, club_name: str,
                formation: str = LINEUP_FORMATION) -> dict[str, Optional[str]]:
    """{slot: name or None}: drafted players placed by their builds and recent positions; guests fill
    whatever is left; empty slots are for AI players."""
    from cogs.lineup import FORMATIONS, get_all_prefs, suggest_lineup
    from position_history import get_all_recent
    slots = FORMATIONS[formation]
    team = [pid for _, pid in teams(state)[team_index]]
    members = [p for p in team if not p.startswith("guest:")]
    plan = suggest_lineup(slots, get_all_prefs(str(guild_id)),
                          get_all_recent(str(guild_id), club_name, limit_per_player=10), members) if members else {}
    placed = {s: state["names"].get(p, p) for s, p in plan.items() if p}
    leftovers = [state["names"].get(p, p) for p in team if p not in set(plan.values())]
    for slot in reversed(slots):  # guests (and anyone auto-pick couldn't place) fill the gaps, attack first
        if slot not in placed and leftovers:
            placed[slot] = leftovers.pop(0)
    return {s: placed.get(s) for s in slots}
