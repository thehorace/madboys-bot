"""
"Tonight in a nutshell": a few AI-written lines about a finished session, posted under the recap.

One AI call per session. The AI only sees tonight's numbers (results, scores and each
player's totals), so it can't invent games. If the AI is unavailable nothing is posted:
the normal recap and Player of the Day already cover the facts.
"""

import json
import os
from typing import Optional

INSTRUCTIONS = (
    "You write a short end-of-night summary for an EA FC Pro Clubs squad's Discord server. "
    "Use ONLY the facts given: never invent games, scores, goals or names. "
    "Write 3 to 5 short lines, friendly football-banter tone, never mean or insulting. "
    "Say how the night went overall, name who stood out and why (with their numbers), "
    "and one thing the squad could do better next time, based on the numbers. "
    "Plain text, no headings, no @mentions, no hashtags, at most one emoji per line. Under 700 characters."
)


def enabled() -> bool:
    return os.getenv("SESSION_AI_SUMMARY", "1").strip() != "0"


def facts(record: dict, rows: list[dict], club_names: dict[int, str], potd_name: Optional[str] = None) -> Optional[str]:
    """Tonight's numbers as compact text for the AI, or None when there's nothing to talk about."""
    if not rows:
        return None
    wins = sum(r["result"] == "W" for r in rows)
    draws = sum(r["result"] == "D" for r in rows)
    losses = sum(r["result"] == "L" for r in rows)
    lines = [f"Games: {len(rows)} (W{wins} D{draws} L{losses}), "
             f"scored {sum(r['our_goals'] for r in rows)}, conceded {sum(r['opp_goals'] for r in rows)}."]
    lines.append("Results in order:")
    for r in rows:
        club = club_names.get(r["club_id"], "us")
        lines.append(f"- {club} {r['our_goals']}-{r['opp_goals']} {r.get('opp_name') or 'Opponent'} ({r['result']})")
    players = json.loads(record.get("players") or "[]")
    merged: dict[str, dict] = {}
    for p in players:   # same person across both clubs counts once
        m = merged.setdefault(p["name"].casefold(), {"name": p["name"], "games": 0, "goals": 0, "assists": 0,
                                                      "motm": 0, "tackles": 0, "saves": 0, "passes": 0,
                                                      "attempts": 0, "rating_sum": 0.0, "rated": 0})
        for key in ("games", "goals", "assists", "motm", "tackles", "saves", "passes", "attempts"):
            m[key] += p.get(key) or 0
        if p.get("rating") is not None and p.get("games"):
            m["rating_sum"] += p["rating"] * p["games"]
            m["rated"] += p["games"]
    if merged:
        lines.append("Players (totals tonight):")
        for m in sorted(merged.values(), key=lambda m: -m["games"]):
            rating = f"{m['rating_sum'] / m['rated']:.1f}" if m["rated"] else "n/a"
            passing = f"{100 * m['passes'] / m['attempts']:.0f}%" if m["attempts"] else "n/a"
            lines.append(f"- {m['name']}: {m['games']} games, {m['goals']}G {m['assists']}A, rating {rating}, "
                         f"{m['motm']} MOTM, {m['tackles']} tackles, {m['saves']} saves, passing {passing}")
    if potd_name:
        lines.append(f"Player of the Day (already announced): {potd_name}")
    return "\n".join(lines)
