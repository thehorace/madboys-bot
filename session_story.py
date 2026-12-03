"""
"Tonight in a nutshell": a few AI-written lines about a finished session, posted under the recap.

One AI call per session. The AI only sees tonight's numbers (results, scores and each
player's totals), so it can't invent games. If the AI is unavailable nothing is posted:
the normal recap and Player of the Day already cover the facts.
"""

import io
import json
import os
from datetime import datetime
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


def summarise(record: dict, rows: list[dict], club_names: dict[int, str], potd_name: Optional[str] = None) -> Optional[dict]:
    """Tonight's totals, results and each player's numbers (both clubs merged), or None with no games."""
    if not rows:
        return None
    merged: dict[str, dict] = {}
    for p in json.loads(record.get("players") or "[]"):   # same person across both clubs counts once
        m = merged.setdefault(p["name"].casefold(), {"name": p["name"], "games": 0, "goals": 0, "assists": 0,
                                                      "motm": 0, "tackles": 0, "saves": 0, "passes": 0,
                                                      "attempts": 0, "rating_sum": 0.0, "rated": 0})
        for key in ("games", "goals", "assists", "motm", "tackles", "saves", "passes", "attempts"):
            m[key] += p.get(key) or 0
        if p.get("rating") is not None and p.get("games"):
            m["rating_sum"] += p["rating"] * p["games"]
            m["rated"] += p["games"]
    players = []
    for m in merged.values():
        m["rating"] = m["rating_sum"] / m["rated"] if m["rated"] else None
        m["passing"] = 100 * m["passes"] / m["attempts"] if m["attempts"] else None
        players.append(m)
    players.sort(key=lambda m: -m["games"])
    return {
        "starts_at": record.get("starts_at") or rows[0].get("ts"),
        "games": len(rows),
        "w": sum(r["result"] == "W" for r in rows), "d": sum(r["result"] == "D" for r in rows),
        "l": sum(r["result"] == "L" for r in rows),
        "gf": sum(r["our_goals"] for r in rows), "ga": sum(r["opp_goals"] for r in rows),
        "results": [{"club": club_names.get(r["club_id"], "us"), "our": r["our_goals"], "their": r["opp_goals"],
                     "opp": r.get("opp_name") or "Opponent", "result": r["result"]} for r in rows],
        "players": players,
        "potd": potd_name,
    }


def facts(record: dict, rows: list[dict], club_names: dict[int, str], potd_name: Optional[str] = None) -> Optional[str]:
    """Tonight's numbers as compact text for the AI, or None when there's nothing to talk about."""
    s = summarise(record, rows, club_names, potd_name)
    return text_of(s) if s else None


def text_of(s: dict) -> str:
    lines = [f"Games: {s['games']} (W{s['w']} D{s['d']} L{s['l']}), scored {s['gf']}, conceded {s['ga']}.",
             "Results in order:"]
    for r in s["results"]:
        lines.append(f"- {r['club']} {r['our']}-{r['their']} {r['opp']} ({r['result']})")
    if s["players"]:
        lines.append("Players (totals tonight):")
        for m in s["players"]:
            rating = f"{m['rating']:.1f}" if m["rating"] is not None else "n/a"
            passing = f"{m['passing']:.0f}%" if m["passing"] is not None else "n/a"
            lines.append(f"- {m['name']}: {m['games']} games, {m['goals']}G {m['assists']}A, rating {rating}, "
                         f"{m['motm']} MOTM, {m['tackles']} tackles, {m['saves']} saves, passing {passing}")
    if s["potd"]:
        lines.append(f"Player of the Day (already announced): {s['potd']}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
#  The card (1200x675, same look as the Player of the Day and awards cards)
# --------------------------------------------------------------------------- #
RESULT_COLOURS = {"W": (46, 204, 113), "D": (241, 196, 15), "L": (231, 76, 60)}


def _standouts(players: list[dict], potd: Optional[str], n: int = 3) -> list[dict]:
    """Best few by rating, plus a little for goals/assists/MOTM; Player of the Day always first."""
    def score(m):
        per = max(m["games"], 1)
        return (m["rating"] or 0) + 0.4 * (m["goals"] + m["assists"]) / per + 0.3 * m["motm"] / per
    ranked = sorted((m for m in players if m["games"]), key=score, reverse=True)
    if potd:
        ranked.sort(key=lambda m: m["name"].casefold() != potd.casefold())   # stable: POTD to the front
    return ranked[:n]


def render_card(s: dict, tz=None) -> bytes:
    from PIL import Image, ImageDraw
    from awards import BG_BOTTOM, BG_TOP, GOLD, H, LINE, MUTED, TEXT, TILE, W, _fit
    from fonts import font
    img = Image.new("RGB", (W, H), BG_TOP)
    d = ImageDraw.Draw(img)
    for y in range(H):
        t = y / H
        d.line([(0, y), (W, y)], fill=tuple(int(a + (b - a) * t) for a, b in zip(BG_TOP, BG_BOTTOM)))
    d.rectangle([0, 0, W, 8], fill=GOLD)

    day = datetime.fromtimestamp(s["starts_at"], tz).strftime("%A %d %B %Y").replace(" 0", " ") if s["starts_at"] else ""
    d.text((50, 30), "SESSION IN A NUTSHELL", font=font(40, True), fill=GOLD)
    d.text((50, 84), day, font=font(24), fill=MUTED)

    # headline chips: record and goals
    x = 50
    for value, label, colour in ((f"W{s['w']} D{s['d']} L{s['l']}", "RECORD", TEXT),
                                 (f"{s['gf']}–{s['ga']}", "GOALS FOR–AGAINST", TEXT),
                                 (str(s["games"]), "GAMES", TEXT)):
        vf, lf = font(40, True), font(17, True)
        w = max(d.textlength(value, font=vf), d.textlength(label, font=lf)) + 44
        d.rounded_rectangle([x, 128, x + w, 228], radius=16, fill=TILE)
        d.text((x + 22, 140), value, font=vf, fill=colour)
        d.text((x + 22, 192), label, font=lf, fill=GOLD)
        x += w + 16

    # results, left column
    d.text((50, 252), "RESULTS", font=font(20, True), fill=GOLD)
    results = s["results"]
    shown = results[:8]
    row_h = min(44, 330 // max(len(shown), 1))
    y = 286
    for r in shown:
        colour = RESULT_COLOURS.get(r["result"], MUTED)
        d.rounded_rectangle([50, y, 92, y + row_h - 8], radius=8, fill=colour)
        f = font(min(22, row_h - 14), True)
        d.text((71, y + (row_h - 8) / 2), r["result"], font=f, fill=(10, 18, 38), anchor="mm")
        line, lf = _fit(d, f"{r['our']}–{r['their']}  {r['opp']}", 400, min(24, row_h - 14))
        d.text((106, y + (row_h - 8) / 2), line, font=lf, fill=TEXT, anchor="lm")
        club, cf = _fit(d, r["club"], 120, 16, bold=False, min_size=12)
        d.text((560, y + (row_h - 8) / 2), club, font=cf, fill=MUTED, anchor="rm")
        y += row_h
    if len(results) > len(shown):
        d.text((106, y), f"+{len(results) - len(shown)} more", font=font(18), fill=MUTED)

    # stood out, right column
    d.line([(600, 252), (600, H - 70)], fill=LINE, width=2)
    d.text((630, 252), "STOOD OUT", font=font(20, True), fill=GOLD)
    y = 286
    for i, m in enumerate(_standouts(s["players"], s.get("potd"))):
        d.rounded_rectangle([630, y, W - 50, y + 100], radius=16, fill=TILE)
        star = s.get("potd") and m["name"].casefold() == s["potd"].casefold()
        name, nf = _fit(d, ("★ " if star else "") + m["name"], W - 50 - 652 - 110, 30)
        d.text((652, y + 14), name, font=nf, fill=GOLD if star else TEXT)
        if m["rating"] is not None:
            d.text((W - 72, y + 14), f"{m['rating']:.1f}", font=font(30, True), fill=TEXT, anchor="ra")
        bits = [f"{m['games']} game{'s' if m['games'] != 1 else ''}", f"{m['goals']}G {m['assists']}A"]
        if m["motm"]:
            bits.append(f"{m['motm']} MOTM")
        if m["saves"]:
            bits.append(f"{m['saves']} save{'s' if m['saves'] != 1 else ''}")
        elif m["tackles"]:
            bits.append(f"{m['tackles']} tackle{'s' if m['tackles'] != 1 else ''}")
        if m["passing"] is not None:
            bits.append(f"{m['passing']:.0f}% passing")
        sub, sf = _fit(d, "  ·  ".join(bits), W - 50 - 652 - 20, 20, bold=False)
        d.text((652, y + 62), sub, font=sf, fill=MUTED)
        y += 116
    d.text((50, H - 48), "★ Player of the Day  ·  from every game EA recorded tonight, both clubs",
           font=font(18), fill=MUTED)
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()
