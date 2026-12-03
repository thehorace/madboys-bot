"""
Where each linked player has played, game by game (stored in the rotation_log table).

Lineup suggestions, exact-position corrections, formation graphics and session
reports read from here. Exact EA/player-confirmed slots are verified; saved
defaults are labelled inference, and a saved default alone is not proof.
"""

from collections import defaultdict
from typing import Optional

from db import connect, now_iso
from position_types import EXACT_ROLES

_ROLE_OF = {
    "GK": "GK",
    "RB": "DEF", "CB": "DEF", "LB": "DEF", "RWB": "DEF", "LWB": "DEF", "DEF": "DEF",
    "CDM": "MID", "CM": "MID", "CAM": "MID", "RM": "MID", "LM": "MID", "RAM": "MID", "LAM": "MID", "MID": "MID",
    "RW": "FWD", "LW": "FWD", "ST": "FWD", "CF": "FWD", "FWD": "FWD",
}


def strip_number(pos: str) -> str:
    """CB1/CB2 -> CB, ST1/ST2 -> ST."""
    return pos.rstrip("0123456789")


def broad_role(pos: str) -> str:
    """Any slot or bucket -> GK / DEF / MID / FWD."""
    return _ROLE_OF.get(strip_number(pos.upper()), strip_number(pos.upper()))


# --------------------------------------------------------------------------- #
#  Writes
# --------------------------------------------------------------------------- #
BROAD = {"DEF", "MID", "FWD"}   # GK is both broad and exact


def is_exact(pos: str) -> bool:
    """'LB', 'CB2', 'GK' are exact; 'DEF' / 'MID' / 'FWD' (EA's buckets) are not."""
    return strip_number(pos.upper()) in EXACT_ROLES


def log_positions(guild_id: str, club: str, entries: list[tuple[str, str]], source: str = "manual",
                  logged_at: Optional[str] = None, match_id: Optional[str] = None):
    """
    Log (discord_id, position) pairs. `logged_at` should be the match's own
    time for auto-logged matches, so history is ordered by when games were
    actually played, not when the bot happened to notice them.
    """
    when = logged_at or now_iso()
    rows = [(guild_id, club, did, strip_number(pos), when, source, match_id) for did, pos in entries if did and pos]
    if not rows:
        return
    with connect() as conn:
        conn.executemany(
            "INSERT INTO rotation_log (guild_id, club, discord_id, position, logged_at, source, match_id) "
            "VALUES (?,?,?,?,?,?,?)", rows)


def set_match_position(guild_id: str, club: str, match_id: str, discord_id: str, position: str,
                       logged_at: Optional[str] = None) -> None:
    """A player said where they actually played in a match: replace (or add) that game's entry."""
    position = strip_number(position.upper())
    with connect() as conn:
        cur = conn.execute("UPDATE rotation_log SET position=?, source='player' "
                           "WHERE guild_id=? AND club=? AND match_id=? AND discord_id=?",
                           (position, guild_id, club, match_id, discord_id))
        if cur.rowcount == 0:
            conn.execute("INSERT INTO rotation_log (guild_id, club, discord_id, position, logged_at, source, match_id) "
                         "VALUES (?,?,?,?,?,?,?)",
                         (guild_id, club, discord_id, position, logged_at or now_iso(), "player", match_id))


# The manager's rotation policy works in 3 areas: moving ST -> RW is still the
# front 3 (not a rotation); moving front 3 -> mids is. Exact spots are still
# logged for stats and lineups, but streaks are counted per area.
AREA_NAMES = {"DEF": "Defence", "MID": "Midfield", "FWD": "Front 3", "GK": "Goal"}


def area_of(pos: str) -> str:
    """Any slot / position / bucket -> DEF, MID, FWD or GK."""
    return broad_role(pos)


def current_streak(positions: list[str]) -> tuple[Optional[str], int]:
    """positions newest-first -> (area, games in a row in that area), e.g. ('DEF', 4)."""
    if not positions:
        return None, 0
    area = area_of(positions[0])
    if area not in AREA_NAMES:
        return None,0
    n = 0
    for p in positions:
        if area_of(p) != area:
            break
        n += 1
    return area, n


def is_match_processed(guild_id: str, club: str, match_id: str) -> bool:
    with connect() as conn:
        return conn.execute(
            "SELECT 1 FROM processed_matches WHERE guild_id=? AND club=? AND match_id=?",
            (guild_id, club, match_id),
        ).fetchone() is not None


def mark_match_processed(guild_id: str, club: str, match_id: str):
    with connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO processed_matches (guild_id, club, match_id, processed_at) VALUES (?,?,?,?)",
            (guild_id, club, match_id, now_iso()),
        )


# --------------------------------------------------------------------------- #
#  Reads
# --------------------------------------------------------------------------- #
def get_recent_positions(guild_id: str, club: str, discord_id: str, limit: int = 10) -> list[dict]:
    with connect() as conn:
        rows = conn.execute("""
            SELECT position, logged_at, source, ea_role FROM rotation_log
            WHERE guild_id=? AND club=? AND discord_id=?
            ORDER BY logged_at DESC, id DESC LIMIT ?
        """, (guild_id, club, discord_id, limit)).fetchall()
    return [dict(r) for r in rows]


def evidence_position(entry):
    if entry.get('source') in ('ea', 'player', 'manual'):
        return entry['position']
    if entry.get('ea_role') in AREA_NAMES:
        return entry['ea_role']
    # Old broad EA buckets remain valid area evidence; old exact guesses do not.
    return entry['position'] if entry['position'] in BROAD else 'Unknown'


def confidence_counts(guild_id, club):
    with connect() as conn:
        rows = conn.execute('SELECT discord_id,source,position,COUNT(*) n FROM rotation_log WHERE guild_id=? AND club=? GROUP BY discord_id,source,position', (guild_id, club)).fetchall()
    counts = defaultdict(lambda: defaultdict(int))
    for row in rows:
        kind = 'unknown' if row['position'].upper() == 'UNKNOWN' else 'confirmed' if row['source'] in ('ea', 'player', 'manual') else 'inferred'
        counts[row['discord_id']][kind] += row['n']
    return counts


def get_all_recent(guild_id: str, club: str, limit_per_player: int = 5) -> dict[str, list[str]]:
    """
    {discord_id: [newest, 2nd newest, ...]} capped at limit_per_player each.
    The cap is applied inside SQL, so this stays fast however long history gets
    (it used to load every row ever logged and filter in Python).
    """
    with connect() as conn:
        rows = conn.execute("""
            SELECT discord_id, position, source, ea_role FROM (
                SELECT discord_id, position, source, ea_role,
                       ROW_NUMBER() OVER (PARTITION BY discord_id ORDER BY logged_at DESC, id DESC) AS rn
                FROM rotation_log WHERE guild_id=? AND club=?
            ) WHERE rn <= ? ORDER BY discord_id, rn
        """, (guild_id, club, limit_per_player)).fetchall()
    result: dict[str, list[str]] = defaultdict(list)
    for r in rows:
        result[r["discord_id"]].append(evidence_position(dict(r)))
    return dict(result)


def get_position_counts(guild_id: str, club: str) -> dict[str, dict[str, int]]:
    with connect() as conn:
        rows = conn.execute("""
            SELECT discord_id, position, COUNT(*) AS cnt FROM rotation_log
            WHERE guild_id=? AND club=? GROUP BY discord_id, position
        """, (guild_id, club)).fetchall()
    result: dict[str, dict[str, int]] = defaultdict(dict)
    for r in rows:
        result[r["discord_id"]][r["position"]] = r["cnt"]
    return dict(result)
