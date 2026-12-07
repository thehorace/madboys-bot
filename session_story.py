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
    clubs = []
    for cid in dict.fromkeys(r["club_id"] for r in rows):
        games = [r for r in rows if r["club_id"] == cid]
        squad = [p for p in json.loads(record.get("players") or "[]") if p.get("club_id") == cid]
        top = max(squad, key=lambda p: ((p.get("goals") or 0), (p.get("assists") or 0)), default=None)
        clubs.append({"name": club_names.get(cid, "Club"), "games": len(games),
                      "w": sum(r["result"] == "W" for r in games), "d": sum(r["result"] == "D" for r in games),
                      "l": sum(r["result"] == "L" for r in games),
                      "gf": sum(r["our_goals"] for r in games), "ga": sum(r["opp_goals"] for r in games),
                      "top": (top["name"], top.get("goals") or 0) if top and top.get("goals") else None})
    return {
        "clubs": clubs,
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


def plain_line(s: dict) -> str:
    """A short factual caption for when the AI can't write one."""
    line = f"**{s['w']}W {s['d']}D {s['l']}L** across {s['games']} games · {s['gf']}–{s['ga']} on goals."
    if s.get("potd"):
        line += f"\n🌟 Player of the Day: **{s['potd']}**"
    return line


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
    """
    1200 wide; grows taller when there are lots of games so every result fits.
      header: title, date, and a form strip (one coloured square per game, in order)
      chips:  record, goals for-against, games, per-club split
      left:   every result (two columns past 9 games)
      right:  the 4 who stood out (Player of the Day starred and first)
    """
    from PIL import Image, ImageDraw
    from awards import BG_BOTTOM, BG_TOP, GOLD, LINE, MUTED, TEXT, TILE, W, _fit
    from fonts import font
    results = s["results"]
    per_col = 9
    cols = 1 if len(results) <= per_col else 2
    rows = min(len(results), per_col) if cols == 1 else -(-len(results) // 2)
    rows = min(rows, 16)                                   # 32 games max on the card
    row_h = 38
    list_top = 300
    standouts = _standouts(s["players"], s.get("potd"), 4)
    clubs_h = 150 if len(s.get("clubs") or []) > 1 else 0
    H = max(675, list_top + rows * row_h + clubs_h + 80, list_top + len(standouts) * 112 + 70)
    img = Image.new("RGB", (W, H), BG_TOP)
    d = ImageDraw.Draw(img)
    for y in range(H):
        t = y / H
        d.line([(0, y), (W, y)], fill=tuple(int(a + (b - a) * t) for a, b in zip(BG_TOP, BG_BOTTOM)))
    d.rectangle([0, 0, W, 8], fill=GOLD)

    # header + form strip
    day = datetime.fromtimestamp(s["starts_at"], tz).strftime("%A %d %B %Y").replace(" 0", " ") if s["starts_at"] else ""
    d.text((50, 30), "SESSION IN A NUTSHELL", font=font(40, True), fill=GOLD)
    d.text((50, 82), day, font=font(22), fill=MUTED)
    strip = results[-32:]
    gap = 6
    size = max(9, min(22, (W - 50 - 680 + gap) // max(len(strip), 1) - gap))   # stays clear of the title
    x = W - 50 - len(strip) * (size + gap) + gap
    d.text((W - 50, 34), "FORM", font=font(16, True), fill=MUTED, anchor="ra")
    for r in strip:
        d.rounded_rectangle([x, 62, x + size, 62 + size], radius=5, fill=RESULT_COLOURS.get(r["result"], MUTED))
        x += size + gap

    # chips
    x = 50
    chips = [(f"{s['w']}W  {s['d']}D  {s['l']}L", "RECORD"), (f"{s['gf']}–{s['ga']}", "GOALS"),
             (str(s["games"]), "GAMES")]
    win_rate = round(100 * s["w"] / s["games"]) if s["games"] else 0
    chips.append((f"{win_rate}%", "WIN RATE"))
    for value, label in chips:
        vf, lf = font(36, True), font(15, True)
        w = max(d.textlength(value, font=vf), d.textlength(label, font=lf)) + 40
        d.rounded_rectangle([x, 128, x + w, 222], radius=16, fill=TILE)
        d.text((x + 20, 140), value, font=vf, fill=TEXT)
        d.text((x + 20, 190), label, font=lf, fill=GOLD)
        x += w + 14

    # results
    left_w = 640
    d.text((50, 254), "RESULTS", font=font(18, True), fill=GOLD)
    col_w = (left_w - 50 - (16 if cols == 2 else 0)) // cols
    for i, r in enumerate(results[:rows * cols]):
        c, k = divmod(i, rows)
        x0, y = 50 + c * (col_w + 16), list_top + k * row_h
        x1 = x0 + col_w
        d.rounded_rectangle([x0, y, x1, y + row_h - 6], radius=8, fill=TILE)
        mid = y + (row_h - 6) / 2
        colour = RESULT_COLOURS.get(r["result"], MUTED)
        d.rounded_rectangle([x0, y, x0 + 6, y + row_h - 6], radius=3, fill=colour)
        d.text((x0 + 18, mid), f"{r['our']}–{r['their']}", font=font(20, True), fill=colour, anchor="lm")
        club_tag = r["club"].split()[0] if r["club"] else ""
        tag, tf = _fit(d, club_tag, 70 if cols == 2 else 130, 11 if cols == 2 else 13, bold=True, min_size=9)
        d.text((x1 - 10, mid), tag, font=tf, fill=MUTED, anchor="rm")
        opp, of = _fit(d, r["opp"], col_w - 80 - d.textlength(tag, font=tf) - 16, 19, min_size=15)
        d.text((x0 + 74, mid), opp, font=of, fill=TEXT, anchor="lm")
    y = list_top + rows * row_h
    if len(results) > rows * cols:
        d.text((50, y + 2), f"+{len(results) - rows * cols} more games", font=font(16), fill=MUTED)
        y += 28

    # each club's night, under the results
    clubs = s.get("clubs") or []
    if len(clubs) > 1:
        d.text((50, y + 14), "BY CLUB", font=font(18, True), fill=GOLD)
        cw = (left_w - 50 - 16 * (len(clubs) - 1)) // len(clubs)
        for i, c in enumerate(clubs):
            x0, y0 = 50 + i * (cw + 16), y + 46
            d.rounded_rectangle([x0, y0, x0 + cw, y0 + 92], radius=12, fill=TILE)
            title, tf = _fit(d, c["name"], cw - 28, 20)
            d.text((x0 + 14, y0 + 10), title, font=tf, fill=TEXT)
            d.text((x0 + 14, y0 + 40), f"{c['w']}W {c['d']}D {c['l']}L  ·  {c['gf']}–{c['ga']}",
                   font=font(17, True), fill=GOLD)
            if c["top"]:
                top, tpf = _fit(d, f"Top scorer: {c['top'][0]} ({c['top'][1]})", cw - 28, 15, bold=False, min_size=11)
                d.text((x0 + 14, y0 + 66), top, font=tpf, fill=MUTED)

    # stood out
    rx = left_w + 30
    d.line([(left_w + 10, 254), (left_w + 10, H - 64)], fill=LINE, width=2)
    d.text((rx, 254), "STOOD OUT", font=font(18, True), fill=GOLD)
    y = list_top
    for m in standouts:
        star = bool(s.get("potd")) and m["name"].casefold() == s["potd"].casefold()
        d.rounded_rectangle([rx, y, W - 50, y + 100], radius=14, fill=TILE,
                            outline=GOLD if star else None, width=2 if star else 0)
        name, nf = _fit(d, ("★ " if star else "") + m["name"], W - 50 - rx - 110, 26)
        d.text((rx + 18, y + 14), name, font=nf, fill=GOLD if star else TEXT)
        if m["rating"] is not None:
            d.text((W - 68, y + 12), f"{m['rating']:.1f}", font=font(28, True), fill=TEXT, anchor="ra")
        line1 = (f"{m['goals']} goal{'s' if m['goals'] != 1 else ''} · "
                 f"{m['assists']} assist{'s' if m['assists'] != 1 else ''}" + (f" · {m['motm']} MOTM" if m["motm"] else ""))
        bits = [f"{m['games']} game{'s' if m['games'] != 1 else ''}"]
        if m["saves"]:
            bits.append(f"{m['saves']} save{'s' if m['saves'] != 1 else ''}")
        elif m["tackles"]:
            bits.append(f"{m['tackles']} tackle{'s' if m['tackles'] != 1 else ''}")
        if m["passing"] is not None:
            bits.append(f"{m['passing']:.0f}% passing")
        a, af = _fit(d, line1, W - 50 - rx - 36, 18, bold=False, min_size=12)
        b, bf = _fit(d, " · ".join(bits), W - 50 - rx - 36, 16, bold=False, min_size=12)
        d.text((rx + 18, y + 50), a, font=af, fill=TEXT)
        d.text((rx + 18, y + 74), b, font=bf, fill=MUTED)
        y += 112

    d.text((50, H - 44), "★ Player of the Day   ·   every game EA recorded tonight, both clubs",
           font=font(16), fill=MUTED)
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()
