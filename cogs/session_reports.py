"""Durable session recaps; private player summaries never use RSVP as attendance."""
import io
import asyncio
import delivery
import json
import logging
import time
from datetime import datetime

import discord
from discord import app_commands
from discord.ext import commands

from config import CLUB_ID, CLUB_COLOUR
from announce import announce_channel_id
from db import connect, get_setting, set_setting
from cogs.link import get_all_links
from cogs.operations import report_health
from interaction_tracking import TrackedView
from clubs import monitored_clubs, match_key, match_club, raw_match_key, club_for
from performance import timed

log = logging.getLogger("madboys-bot.session_reports")
DEFAULT_GAP = 90       # recap after 90 minutes without a recorded game/forfeit
START_WINDOW = 120     # ...but the first game may come up to this long after kick-off
MATCH_SECONDS = 15 * 60   # EA times a game by when it ENDS: allow for the next game being played
VOICE_HOLD = 90 * 60     # lingering voice activity must not extend the 90-minute default
FOLLOWUP_WINDOW = 12 * 3600   # games left over after a session closed get their own recap


def report_settings(gid):
    with connect() as conn:
        saved = {r["key"]: r["value"] for r in conn.execute(
            "SELECT key,value FROM settings WHERE guild_id=? AND key LIKE 'reports:%'", (gid,))}
    return {"enabled": saved.get("reports:enabled") != "0",
            "dms": saved.get("reports:dms") != "0",
            "potd": saved.get("reports:potd") != "0",
            "gap": int(saved.get("reports:gap") or DEFAULT_GAP),
            "channel": announce_channel_id(gid, saved.get("reports:channel"))}


def history(gid, session_id=None, offset=0, filters=None):
    with connect() as conn:
        query = "SELECT h.*,s.starts_at,s.note FROM session_history h JOIN sessions s ON s.id=h.session_id WHERE h.guild_id=? AND h.outcome!='merged'"
        args = [gid]
        if session_id is not None:
            query += " AND h.session_id=?"
            args.append(session_id)
        filters = filters or {}
        for key, op in [('since', '>='), ('until', '<')]:
            if filters.get(key) is not None:
                query += f' AND s.starts_at{op}?'
                args.append(filters[key])
        if filters.get('player'):
            query += " AND EXISTS (SELECT 1 FROM json_each(h.players) p WHERE instr(lower(json_extract(p.value,'$.name')),lower(?))>0)"
            args.append(filters['player'])
        if filters.get('club') or filters.get('opponent'):
            query += " AND EXISTS (SELECT 1 FROM json_each(h.match_ids) j JOIN matches m ON j.value=CASE WHEN m.club_id=? THEN m.match_id ELSE m.club_id||':'||m.match_id END WHERE 1=1"
            args.append(CLUB_ID)
            if filters.get('club'):
                query += ' AND m.club_id=?'
                args.append(filters['club'])
            if filters.get('opponent'):
                query += " AND instr(lower(COALESCE(m.opp_name,'')),lower(?))>0"
                args.append(filters['opponent'])
            query += ')'
        return [dict(r) for r in conn.execute(query + " ORDER BY s.starts_at DESC,s.id DESC LIMIT 20 OFFSET ?", [*args, offset])]


def latest_personal(gid, discord_id):
    """Find this player's latest session directly, even beyond the first history page."""
    with connect() as conn:
        row = conn.execute("SELECT h.*,s.starts_at,s.note FROM session_history h JOIN sessions s ON s.id=h.session_id "
            "WHERE h.guild_id=? AND h.outcome='completed' AND EXISTS "
            "(SELECT 1 FROM json_each(h.players) p, json_each(p.value,'$.discord_ids') d WHERE d.value=?) "
            "ORDER BY s.starts_at DESC,s.id DESC LIMIT 1", (gid, discord_id)).fetchone()
    return dict(row) if row else None


def squad_in_voice(guild) -> bool:
    """2+ linked players sitting in a voice channel together (they're probably still playing)."""
    from config import VOICE_ACTIVE_PLAYERS
    linked = set(get_all_links(str(guild.id)))
    for vc in getattr(guild, "voice_channels", []) or []:
        if sum(1 for m in vc.members if not m.bot and str(m.id) in linked) >= VOICE_ACTIVE_PLAYERS:
            return True
    return False


def add_followup_sessions(gid, now):
    """
    Games nobody's session took (played after a session already closed, or on a day without a
    sign-up) get an automatic session of their own, so they still get a recap and Player of the Day.
    """
    baseline = int(get_setting(gid, "reports:since") or now)
    since = max(now - FOLLOWUP_WINDOW, baseline)
    club_ids = [c['club_id'] for c in monitored_clubs()] or [CLUB_ID]
    marks = ','.join('?' for _ in club_ids)
    with connect() as conn:
        pending = [r[0] for r in conn.execute(
            "SELECT starts_at FROM sessions WHERE guild_id=? AND cancelled=0 AND starts_at<=? "
            "AND id NOT IN (SELECT session_id FROM session_history)", (gid, now))]
        assigned = {mid for r in conn.execute("SELECT match_ids FROM session_history WHERE guild_id=? AND ended_at>=?",
                                              (gid, since - 2 * 86400)) for mid in json.loads(r[0])}
        for m in conn.execute(f"SELECT club_id, match_id, ts FROM matches WHERE club_id IN ({marks}) AND ts>=? "
                              f"ORDER BY ts", (*club_ids, since)):
            if match_key(m["match_id"], m["club_id"]) in assigned or any(p <= m["ts"] for p in pending):
                continue   # already summarised, or a session that's still open will take it
            conn.execute("INSERT INTO sessions (guild_id, channel_id, starts_at, created_by) VALUES (?,?,?,?)",
                         (gid, "0", m["ts"] - MATCH_SECONDS, "auto"))
            return   # one at a time: the new session covers the games after it


def session_activity(conn, session, club_ids, boundary, gap, start_window, assigned):
    """Shared read-only grouping for archiving and the Session Progress screen."""
    marks = ','.join('?' for _ in club_ids)
    args = (*club_ids, session['starts_at'], boundary)
    rows = [dict(r) for r in conn.execute(
        f'SELECT * FROM matches WHERE club_id IN ({marks}) AND ts>=? AND ts<?', args)]
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='void_matches'").fetchone():
        rows += [dict(r, void=True) for r in conn.execute(
            f'SELECT club_id,match_id,ts FROM void_matches WHERE club_id IN ({marks}) AND ts>=? AND ts<?', args)]
    rows.sort(key=lambda r: (r['ts'], r['club_id'], r['match_id']))
    matches, last_activity = [], None
    for match in rows:
        if not match.get('void') and match_key(match['match_id'], match['club_id']) in assigned:
            continue
        previous = last_activity if last_activity is not None else session['starts_at']
        if match['ts'] - previous > (gap + MATCH_SECONDS if last_activity is not None else start_window):
            break
        last_activity = match['ts']
        if not match.get('void'):
            matches.append(match)
    return matches, last_activity


@timed('Session archive', slow=.5)
def archive_sessions(gid, now, settings=None, in_voice=False):
    """Group timestamped matches by planned session and inactivity; atomic snapshots."""
    settings = settings or report_settings(gid)
    gap = settings["gap"] * 60
    start_window = max(START_WINDOW * 60, gap)   # people often kick off late: don't give up on a session early
    baseline = int(get_setting(gid, "reports:since") or now)
    if get_setting(gid, "reports:since") is None:
        set_setting(gid, "reports:since", str(now))
    clubs = monitored_clubs() or [club_for(CLUB_ID)]
    club_ids = [c['club_id'] for c in clubs]
    club_names = {c['club_id']: c['name'] for c in clubs}
    with connect() as conn:
        # Only sessions not archived yet (this used to re-check every session ever, every poll).
        sessions = conn.execute("SELECT * FROM sessions WHERE guild_id=? AND (starts_at<=? OR cancelled=1) "
                                "AND id NOT IN (SELECT session_id FROM session_history) ORDER BY starts_at,id",
                                (gid, now)).fetchall()
        if not sessions:
            return
        links = get_all_links(gid)
        # Matches already given to a session: only recent history can overlap these sessions.
        oldest = min(s["starts_at"] for s in sessions)
        assigned = {mid for r in conn.execute("SELECT match_ids FROM session_history WHERE guild_id=? AND ended_at>=?",
                                              (gid, oldest - 2 * 86400)) for mid in json.loads(r[0])}
        for s in sessions:
            if conn.execute("SELECT 1 FROM session_history WHERE session_id=?", (s["id"],)).fetchone():
                continue
            next_start = conn.execute("SELECT MIN(starts_at) FROM sessions WHERE guild_id=? AND starts_at>? AND cancelled=0", (gid, s["starts_at"])).fetchone()[0]
            boundary = min(next_start or now + 1, now + 1)
            matches, last_activity = session_activity(conn, s, club_ids, boundary, gap, start_window, assigned)
            cancelled = bool(s["cancelled"])
            if not cancelled and last_activity and now - last_activity < gap:
                continue
            if not cancelled and last_activity and in_voice and now - last_activity < VOICE_HOLD:
                continue   # still together in voice (queueing, switching clubs): not finished yet
            if not cancelled and not matches and now - s["starts_at"] < start_window:
                continue
            if cancelled:
                matches = []
            ids = [match_key(m["match_id"], m['club_id']) for m in matches]
            assigned.update(ids)
            players = []
            for cid in sorted({m['club_id'] for m in matches}):
                raw_ids = [m['match_id'] for m in matches if m['club_id'] == cid]
                marks = ','.join('?' for _ in raw_ids)
                group = [dict(p) for p in conn.execute(
                    f"SELECT name,COUNT(*) games,SUM(goals) goals,SUM(assists) assists,AVG(rating) rating,SUM(motm) motm,SUM(saves) saves,SUM(tackles_made) tackles,SUM(passes_made) passes,SUM(pass_attempts) attempts FROM match_players WHERE club_id=? AND match_id IN ({marks}) GROUP BY name COLLATE NOCASE",
                    [cid, *raw_ids])]
                for p in group:
                    p.update(club_id=cid, club_name=club_names[cid])
                players.extend(group)
            for player in players:
                player["discord_ids"] = [did for did, name in links.items() if name.casefold() == player["name"].casefold()]
            rsvps = [dict(r) for r in conn.execute("SELECT discord_id,status,source FROM session_rsvps WHERE session_id=?", (s["id"],))]
            # Old records remain browsable but never create startup catch-up posts.
            finish = (last_activity or 0) + gap if matches else s["starts_at"] + start_window
            message = "suppressed" if finish <= baseline else None
            conn.execute("INSERT INTO session_history VALUES (?,?,?,?,?,?,?,?)", (s["id"], gid,
                matches[-1]["ts"] if matches else now, "cancelled" if cancelled else "completed" if matches else "no games",
                json.dumps(ids), json.dumps(rsvps), json.dumps(players), message))
            conn.execute('INSERT OR REPLACE INTO settings (guild_id,key,value) VALUES (?,?,?)',
                         (gid, f"session:gap:{s['id']}", str(settings['gap'])))
            if matches and settings.get('coverage_incomplete'):
                conn.execute('INSERT OR REPLACE INTO settings (guild_id,key,value) VALUES (?,?,?)',
                             (gid,f"session:partial:{s['id']}",'1'))
            if message is None and ids and settings["dms"]:
                recipients = {did for p in players for did in p["discord_ids"]}
                conn.executemany("INSERT OR IGNORE INTO session_summary_dms (session_id,discord_id) VALUES (?,?)",
                                 [(s["id"], did) for did in recipients])


def session_matches(record):
    ids = json.loads(record["match_ids"])
    by_club = {}
    for mid in ids:
        by_club.setdefault(match_club(mid), set()).add(raw_match_key(mid))
    rows = []
    with connect() as conn:
        for cid, match_ids in by_club.items():
            match_ids = sorted(match_ids)
            for start in range(0, len(match_ids), 900):
                batch = match_ids[start:start+900]
                marks = ','.join('?' for _ in batch)
                rows.extend(conn.execute(f"SELECT * FROM matches WHERE club_id=? AND match_id IN ({marks})", [cid, *batch]).fetchall())
    return sorted((dict(r) for r in rows), key=lambda r: (r['ts'], r['club_id'], r['match_id']))


def actual_player_count(players):
    return len({p['name'].casefold() for p in players})


def result_words(rows):
    labels = []
    for code, single, plural in [('W','win','wins'),('D','draw','draws'),('L','loss','losses')]:
        count = sum(r['result'] == code for r in rows)
        labels.append(f"{count} {single if count == 1 else plural}")
    return ' · '.join(labels)


def display_name(name):
    return discord.utils.escape_markdown(str(name)[:45])


def standout(players, stat, label, emoji):
    best = max((p.get(stat) or 0 for p in players), default=0)
    if not best:
        return None
    names = sorted({p['name'] for p in players if (p.get(stat) or 0) == best}, key=str.casefold)
    who = ', '.join(display_name(n) for n in names[:2])
    if len(names) > 2:
        who += f" +{len(names)-2} more"
    return f"{emoji} **{who}** — {best} {label[:-1] if best == 1 else label}"


def form_line(rows, limit=20):
    """One coloured square per game, in order: 🟩 win, 🟨 draw, 🟥 loss."""
    squares = {'W': '🟩', 'D': '🟨', 'L': '🟥'}
    line = ''.join(squares.get(r['result'], '⬜') for r in rows[-limit:])
    return line + (f" +{len(rows) - limit}" if len(rows) > limit else '')


def compact_recap(record, rows):
    players = json.loads(record['players'])
    count = actual_player_count(players)
    completed = record['outcome'] == 'completed'
    scored, conceded = sum(r['our_goals'] for r in rows), sum(r['opp_goals'] for r in rows)
    embed = discord.Embed(title='🏁 Session recap' if completed else f"Session {record['outcome']}", colour=CLUB_COLOUR,
        description=f"<t:{record['starts_at']}:D> · {len(rows)} {'match' if len(rows) == 1 else 'matches'} · "
                    f"{count} {'player' if count == 1 else 'players'}\n"
                    f"## {result_words(rows)}\n"
                    f"⚽ **{scored}** scored · **{conceded}** conceded\n"
                    + (f"{form_line(rows)}" if rows else ''))
    for cid in sorted({r['club_id'] for r in rows}):
        games = [r for r in rows if r['club_id'] == cid]
        squad = [p for p in players if p.get('club_id', CLUB_ID) == cid]
        highlights = [h for h in (standout(squad,'goals','goals','⚽'), standout(squad,'assists','assists','🎯')) if h]
        lines = [f"**{result_words(games)}**",
                 f"{sum(r['our_goals'] for r in games)} scored · {sum(r['opp_goals'] for r in games)} conceded"]
        if highlights:
            lines += [''] + highlights
        embed.add_field(name=f"🛡️ {club_for(cid)['name']} · {len(games)} {'match' if len(games) == 1 else 'matches'}",
                        value='\n'.join(lines) + '\n\u200b', inline=False)
    embed.set_footer(text=f"Session #{record['session_id']} • Full results and squad stats below • EA recorded matches")
    if record.get('guild_id') and get_setting(record['guild_id'], f"session:updated:{record['session_id']}"):
        embed.set_footer(text=embed.footer.text + ' • Updated with late EA results')
    if record.get('guild_id') and get_setting(record['guild_id'],f"session:partial:{record['session_id']}") == '1':
        embed.set_footer(text=embed.footer.text+' • EA coverage incomplete; some games may be missing')
    return embed


def recap_embed(record, personal_id=None):
    rows = session_matches(record)
    if personal_id is None:
        return compact_recap(record, rows)
    players = json.loads(record["players"])
    players = [p for p in players if personal_id in p.get("discord_ids", [])]
    played = sum(p['games'] for p in players)
    embed = discord.Embed(title="My session summary", colour=CLUB_COLOUR,
        description=f"Session #{record['session_id']} · <t:{record['starts_at']}:f>\n"
                    f"**You played {played} {'match' if played == 1 else 'matches'}**\n"
                    f"Club session: {len(rows)} matches · {result_words(rows)}")
    if not players:
        embed.add_field(name="Your matches", value="No linked player stats for you in this session. Link your EA name using Setup before playing.", inline=False)
    for p in players[:10]:
        rating = f"{p['rating']:.2f}" if p["rating"] is not None else "—"
        passing = f"{100 * p['passes'] / p['attempts']:.0f}%" if p["attempts"] else "—"
        embed.add_field(name=f"{p['name']} · {p.get('club_name', club_for(CLUB_ID)['name'])}"[:256], value=f"**{p['games']} games** · {p['goals']} goals · {p['assists']} assists\nRating **{rating}** · {p['motm']} MOTM\n{p['tackles']} tackles · {p['saves']} saves · Passing {passing}", inline=False)
    embed.set_footer(text="Finished after inactivity • Stats from EA recorded matches; sign-ups are not attendance")
    return embed


def detail_pages(record):
    """Paginate whole entries instead of cutting off names/Markdown at 1024 chars."""
    rows = session_matches(record)
    players = json.loads(record['players'])
    pages = []
    club_ids = sorted({r['club_id'] for r in rows} | {p.get('club_id', CLUB_ID) for p in players})
    for cid in club_ids:
        results = [f"{'🟢' if r['result']=='W' else '🟡' if r['result']=='D' else '🔴'} "
                   f"**{r['our_goals']}–{r['opp_goals']}** vs {display_name(r['opp_name'] or 'Opponent')} · <t:{r['ts']}:t>"
                   for r in rows if r['club_id'] == cid]
        squad = sorted((p for p in players if p.get('club_id', CLUB_ID)==cid), key=lambda p: (-(p.get('goals') or 0), -(p.get('assists') or 0), p['name'].casefold()))
        stats = []
        for p in squad:
            rating = f"{p['rating']:.2f}" if p.get('rating') is not None else '—'
            stats.append(f"**{display_name(p['name'])}**\n{p['games']} matches · {p['goals'] or 0} goals · {p['assists'] or 0} assists · {rating} rating")
        for title, entries in [('Match results', results), ('Squad stats', stats)]:
            chunks, chunk = [], []
            for entry in entries:
                if chunk and (len('\n\n'.join([*chunk, entry])) > 950 or len(chunk) >= 6):
                    chunks.append(chunk)
                    chunk = []
                chunk.append(entry)
            if chunk:
                chunks.append(chunk)
            for chunk in chunks:
                embed = discord.Embed(title=f"{title} · {club_for(cid)['name']}", description='\n\n'.join(chunk), colour=CLUB_COLOUR)
                pages.append(embed)
    if not pages:
        pages = [discord.Embed(title='Session details', description='No matches or player stats recorded.', colour=CLUB_COLOUR)]
    for i, embed in enumerate(pages):
        embed.set_footer(text=f"Session #{record['session_id']} • Page {i+1} of {len(pages)} • Stats stay separate for each club")
    return pages


class PrivateSessionView(TrackedView):
    """Keep the latest interaction token for visible timeout feedback."""
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.anchor = None

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True
        if self.anchor is not None:
            try:
                await self.anchor.edit_original_response(
                    content='This menu has expired. Reopen it from Session history or Results & squad stats.', view=self)
            except discord.HTTPException:
                pass  # An expired interaction token must not break the timeout task.


class DetailsView(PrivateSessionView):
    def __init__(self, record, user_id):
        super().__init__(timeout=600)
        self.pages = detail_pages(record)
        self.user_id = user_id
        self.index = 0
        sections = {}
        for i, page in enumerate(self.pages):
            sections.setdefault(page.title, i)
        self.section = discord.ui.Select(placeholder='Jump to a club or section', row=1,
            options=[discord.SelectOption(label=title[:100], value=str(index)) for title,index in sections.items()])
        self.section.callback = self.jump
        self.add_item(self.section)
        self.update_buttons()

    def update_buttons(self):
        self.previous.disabled = self.index == 0
        self.next_page.disabled = self.index == len(self.pages)-1
        for option in self.section.options:
            option.default = self.pages[int(option.value)].title == self.pages[self.index].title

    async def interaction_check(self, interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message('Open your own session details.', ephemeral=True)
            return False
        return True

    async def move(self, interaction, step):
        self.anchor = interaction
        self.index = max(0, min(len(self.pages)-1, self.index+step))
        self.update_buttons()
        await interaction.response.edit_message(embed=self.pages[self.index], view=self)

    async def jump(self, interaction):
        value = interaction.data.get('values', [''])[0]
        if value not in {option.value for option in self.section.options}:
            await interaction.response.send_message('That section is unavailable. Reopen the session details.', ephemeral=True)
            return
        self.index = int(value)
        self.anchor = interaction
        self.update_buttons()
        await interaction.response.edit_message(embed=self.pages[self.index], view=self)

    @discord.ui.button(label='Previous', emoji='◀️')
    async def previous(self, interaction, _):
        await self.move(interaction, -1)

    @discord.ui.button(label='Next', emoji='▶️')
    async def next_page(self, interaction, _):
        await self.move(interaction, 1)


async def send_details(interaction, record):
    view = DetailsView(record, interaction.user.id)
    view.anchor = interaction
    await interaction.response.send_message(embed=view.pages[0], view=view, ephemeral=True,
                                           allowed_mentions=discord.AllowedMentions.none())


class SummaryView(TrackedView):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="My session summary", style=discord.ButtonStyle.primary, custom_id="sessions:personal-summary")
    async def summary(self, interaction, _):
        with connect() as conn:
            row = conn.execute("SELECT session_id FROM session_history WHERE guild_id=? AND message_id=?", (str(interaction.guild_id), str(interaction.message.id))).fetchone()
        records = history(str(interaction.guild_id), row[0]) if row else []
        await interaction.response.send_message(embed=recap_embed(records[0], str(interaction.user.id)) if records else None,
            content=None if records else "This session summary is unavailable.", ephemeral=True)

    @discord.ui.button(label='Results & squad stats', emoji='📋', style=discord.ButtonStyle.secondary, custom_id='sessions:full-details')
    async def details(self, interaction, _):
        with connect() as conn:
            row = conn.execute('SELECT session_id FROM session_history WHERE guild_id=? AND message_id=?', (str(interaction.guild_id), str(interaction.message.id))).fetchone()
        records = history(str(interaction.guild_id), row[0]) if row else []
        if not records:
            await interaction.response.send_message('This session summary is unavailable.', ephemeral=True)
            return
        await send_details(interaction, records[0])


class HistoryFilter(discord.ui.Modal, title='Filter session history'):
    def __init__(self, panel):
        super().__init__(timeout=300)
        self.panel = panel
        self.club = discord.ui.TextInput(label='Club name or ID (blank = both)', required=False, max_length=80)
        self.dates = discord.ui.TextInput(label='Date or range: YYYY-MM-DD..YYYY-MM-DD', required=False, max_length=22)
        self.opponent = discord.ui.TextInput(label='Opponent contains', required=False, max_length=80)
        self.player = discord.ui.TextInput(label='EA player name contains', required=False, max_length=80)
        for item in (self.club, self.dates, self.opponent, self.player):
            self.add_item(item)

    async def on_submit(self, interaction):
        if not await self.panel.interaction_check(interaction):
            return
        from datetime import timedelta
        from cogs.sessions import _tz
        filters = {}
        if self.club.value.strip():
            from cogs.clubs import registry
            value = self.club.value.strip().casefold()
            club = next((c for c in registry() if value in (str(c['club_id']), c['name'].casefold())), None)
            if not club:
                await interaction.response.send_message('Enter a registered club name or ID.', ephemeral=True)
                return
            filters['club'] = club['club_id']
        if self.dates.value.strip():
            try:
                parts = self.dates.value.strip().split('..')
                if len(parts) > 2:
                    raise ValueError
                first = datetime.strptime(parts[0], '%Y-%m-%d').replace(tzinfo=_tz(self.panel.guild_id))
                last = datetime.strptime(parts[-1], '%Y-%m-%d').replace(tzinfo=_tz(self.panel.guild_id))
                if last < first:
                    raise ValueError
                filters.update(since=int(first.timestamp()), until=int((last+timedelta(days=1)).timestamp()))
            except ValueError:
                await interaction.response.send_message('Use YYYY-MM-DD or YYYY-MM-DD..YYYY-MM-DD, with the earlier date first.', ephemeral=True)
                return
        filters.update({k: v.value.strip() for k, v in [('opponent', self.opponent), ('player', self.player)] if v.value.strip()})
        await self.panel.paginate(interaction, 0, filters=filters)


class HistoryView(PrivateSessionView):
    def __init__(self, user_id, guild_id, records, private=False, offset=0, filters=None):
        super().__init__(timeout=600)
        self.user_id, self.guild_id, self.private = user_id, guild_id, private
        self.offset = offset
        self.filters = filters or {}
        self.selected = records[0]["session_id"] if records else None
        from cogs.sessions import _tz
        zone = _tz(guild_id)
        picker = discord.ui.Select(placeholder="Choose a finished session", custom_id="sessions:history-select", row=0,
            options=[discord.SelectOption(label=f"Session #{r['session_id']}", value=str(r["session_id"]),
                description=f"{datetime.fromtimestamp(r['starts_at'], zone):%d %b %Y %H:%M} · {r['outcome'].capitalize()} · {len(json.loads(r['match_ids']))} games") for r in records])
        picker.callback = self.choose
        if records:
            self.add_item(picker)
        else:
            self.personal.disabled = self.details.disabled = True
        self.newer.disabled = offset == 0
        self.older.disabled = len(records) < 20
        if not private:
            self.remove_item(self.preview)
            self.remove_item(self.retry)
        elif not records:
            self.preview.disabled = self.retry.disabled = True

    async def interaction_check(self, interaction):
        if interaction.user.id != self.user_id or str(interaction.guild_id) != self.guild_id:
            await interaction.response.send_message("Open your own session history from the panel.", ephemeral=True)
            return False
        if self.private:
            from cogs.usage import can_view
            if not can_view(interaction.user, interaction.guild):
                await interaction.response.send_message("This admin history is private.", ephemeral=True)
                return False
        return True

    async def choose(self, interaction):
        self.anchor = interaction
        self.selected = int(interaction.data["values"][0])
        if self.selected not in {r['session_id'] for r in history(self.guild_id, offset=self.offset, filters=self.filters)}:
            await interaction.response.send_message('Choose a session listed on this page.', ephemeral=True)
            return
        record = history(self.guild_id, self.selected)[0]
        embed = recap_embed(record)
        if self.private:
            players = json.loads(record["players"])
            names = sorted({p['name'] for p in players}, key=str.casefold)
            embed.add_field(name="Actual players (EA)", value=", ".join(names)[:1024] or "None recorded", inline=False)
            rsvps = json.loads(record["rsvps"])
            embed.add_field(name="Sign-ups (not attendance)", value="\n".join(f"{r['status']}: <@{r['discord_id']}>" for r in rsvps)[:1024] or "No sign-ups", inline=False)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="My summary for this session", custom_id="sessions:history-personal", row=1)
    async def personal(self, interaction, _):
        self.anchor = interaction
        record = history(self.guild_id, self.selected)[0]
        await interaction.response.edit_message(embed=recap_embed(record, str(interaction.user.id)), view=self)

    @discord.ui.button(label='Results & squad stats', emoji='📋', custom_id='sessions:history-details', row=1)
    async def details(self, interaction, _):
        await send_details(interaction, history(self.guild_id, self.selected)[0])

    async def paginate(self, interaction, offset, filters=None):
        filters = self.filters if filters is None else filters
        records = history(self.guild_id, offset=offset, filters=filters)
        if not records and offset:
            await interaction.response.send_message("No more sessions in that direction.", ephemeral=True)
            return
        view = HistoryView(self.user_id, self.guild_id, records, self.private, offset, filters)
        view.anchor = interaction
        embed = recap_embed(records[0]) if records else discord.Embed(title='Session history', description='No sessions match these filters. Change or clear the filters below.', colour=CLUB_COLOUR)
        if filters:
            embed.add_field(name='Filtered history', value='Filters are active. Dates use the server session timezone.', inline=False)
        await interaction.response.edit_message(embed=embed, view=view)
        self.stop()  # An old page's timeout must not overwrite the replacement menu.

    @discord.ui.button(label="Older sessions", custom_id="sessions:history-older", row=1)
    async def older(self, interaction, _):
        await self.paginate(interaction, self.offset + 20)

    @discord.ui.button(label="Newer sessions", custom_id="sessions:history-newer", row=1)
    async def newer(self, interaction, _):
        await self.paginate(interaction, max(0, self.offset - 20))

    @discord.ui.button(label='Filter history', emoji='🔎', row=2)
    async def filter_history(self, interaction, _):
        await interaction.response.send_modal(HistoryFilter(self))

    @discord.ui.button(label='Clear filters', row=2)
    async def clear_filters(self, interaction, _):
        await self.paginate(interaction, 0, filters={})

    @discord.ui.button(label='Preview recap', row=3)
    async def preview(self, interaction, _):
        if not self.private or not await self.interaction_check(interaction):
            return
        record = history(self.guild_id, self.selected)[0]
        await interaction.response.send_message(embed=recap_embed(record), ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @discord.ui.button(label='Retry delivery', row=3)
    async def retry(self, interaction, _):
        if not self.private or not await self.interaction_check(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        cog = interaction.client.get_cog('SessionReportsCog')
        try:
            text = await cog.recover_record(interaction.guild, self.selected) if cog else 'Session reports are unavailable.'
        except ValueError as exc:
            text = str(exc)
        except Exception:
            log.exception('Manual recap retry failed')
            text = 'Delivery is still pending. Check Bot status and the recap channel permissions.'
        await interaction.followup.send(text, ephemeral=True)


async def potd_message(gid, result, total):
    """(embed, file, discord id) for a Player of the Day post."""
    import potd
    from cogs.sessions import _tz
    winner = result["winner"]
    links = get_all_links(gid)
    did = next((d for d, n in links.items() if n.casefold() == winner["name"].casefold()), None)
    png = await asyncio.to_thread(potd.render_card, result, _tz(gid), total)
    who = f"<@{did}>" if did else f"**{display_name(winner['name'])}**"
    embed = discord.Embed(colour=0xF1C40F, description=(
        f"🌟 {who} is **Player of the Day**!\n"
        f"**{winner['rating']:.1f}** average rating · **{winner['goals']}** goals · **{winner['assists']}** assists "
        f"in {winner['games']} game{'s' if winner['games'] != 1 else ''}"))
    embed.set_image(url="attachment://player-of-the-day.png")
    return embed, discord.File(io.BytesIO(png), "player-of-the-day.png"), did


def message_id_of(value):
    """A saved Discord message id, or None (settings also hold markers like "1")."""
    value = str(value or "")
    return int(value) if value.isdigit() and len(value) >= 15 else None


def latest_posted(gid):
    """The newest completed session whose recap was actually posted."""
    for record in history(gid):
        if record.get("outcome") == "completed" and message_id_of(record.get("message_id")):
            return record
    return None


class SessionReportsCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        import potd
        potd.init_potd()

    @app_commands.command(name='sessionmerge',description='Private: merge two completed sessions from the same evening and update their posts')
    @app_commands.guild_only()
    async def sessionmerge(self,interaction:discord.Interaction,keep:int,source:int):
        from cogs.usage import can_view
        if not can_view(interaction.user,interaction.guild):
            await interaction.response.send_message('This repair tool is private.',ephemeral=True)
            return
        import asyncio
        import potd
        from session_repair import merge_sessions
        from cogs.sessions import _tz
        await interaction.response.defer(ephemeral=True,thinking=True)
        try:
            repair=await asyncio.to_thread(merge_sessions,str(interaction.guild_id),keep,source)
        except ValueError as exc:
            await interaction.followup.send(str(exc),ephemeral=True)
            return
        gid=str(interaction.guild_id)
        cid=report_settings(gid)['channel']
        choices=[c for c in interaction.guild.text_channels if c.name.lower()=='general'] if not cid else []
        channel=interaction.guild.get_channel(int(cid)) if cid else choices[0] if len(choices)==1 else None
        failed=[]
        async def edit(mid,**kwargs):
            if not mid or mid=='suppressed':
                return
            try:
                if channel is None:
                    raise RuntimeError('Recap channel unavailable')
                message=await channel.fetch_message(int(mid))
                await message.edit(allowed_mentions=discord.AllowedMentions.none(),**kwargs)
            except (discord.HTTPException,ValueError,RuntimeError):
                failed.append(str(mid))
        await edit(repair['target']['message_id'],embed=recap_embed(repair['target']),view=SummaryView())
        await edit(repair['source']['message_id'],content=f'This was part of session #{keep}. Its results are now included in that recap.',embed=None,view=None,attachments=[])
        result=repair['result']
        for old in repair['old_potd']:
            if old['message_id']==repair['award_message_id'] and result:
                winner=result['winner']
                total=potd.count_for(gid,winner['name'])
                png=await asyncio.to_thread(potd.render_card,result,_tz(gid),total)
                embed=discord.Embed(description=f"🌟 **{display_name(winner['name'])}** is Player of the Day for the full session — {winner['games']} games, {winner['rating']:.1f} average rating.",colour=CLUB_COLOUR)
                embed.set_image(url='attachment://player-of-the-day.png')
                await edit(old['message_id'],embed=embed,content=None,attachments=[discord.File(io.BytesIO(png),'player-of-the-day.png')])
            else:
                await edit(old['message_id'],content=f'This split-session award has been superseded by the full session #{keep}.',embed=None,view=None,attachments=[])
        badges=self.bot.get_cog('BadgesCog')
        if badges:
            ids={p['discord_id'] for p in repair['old_potd'] if p['discord_id']}
            ids.update(d for p in json.loads(repair['target']['players']) for d in p.get('discord_ids',[]))
            for did in ids:
                await badges.refresh_member(interaction.guild,did)
        text=f'Merged session #{source} into #{keep}. History and Player of the Day now use the full evening. No new summary DMs were sent.'
        if failed:
            text+=' Some existing posts could not be edited. Check the recap channel and message permissions, then run this command again.'
        await interaction.followup.send(text,ephemeral=True)

    async def after_poll(self, guild):
        await self._run_serialized(guild, finalize=True)

    async def retry_pending(self, guild):
        """Retry archived deliveries during EA outages, without closing sessions."""
        await self._run_serialized(guild, finalize=False)

    async def _run_serialized(self, guild, *, finalize):
        if not hasattr(self, '_delivery_lock'):
            self._delivery_lock = asyncio.Lock()
        async with self._delivery_lock:
            await self._run_reports(guild, finalize=finalize)

    @timed('Recap delivery check', slow=2)
    async def _run_reports(self, guild, *, finalize):
        gid = str(guild.id)
        now = int(time.time())
        if finalize and get_setting(gid, 'reports:evening_gap_v1') is None:
            if get_setting(gid, 'reports:gap') in (None, '30'):
                set_setting(gid, 'reports:gap', str(DEFAULT_GAP))
            set_setting(gid, 'reports:evening_gap_v1', '1')
        # Apply the requested shorter default once, including during EA outages.
        # Later explicit admin choices (including 120) remain authoritative.
        if get_setting(gid,'reports:gap90_v1') is None:
            with connect() as conn:
                conn.execute("UPDATE settings SET value='90' WHERE guild_id=? AND key='reports:gap' AND value='120'",(gid,))
                conn.execute("INSERT OR REPLACE INTO settings (guild_id,key,value) VALUES (?,'reports:gap90_v1','1')",(gid,))
        settings = report_settings(gid)   # read once per check
        if finalize:
            from session_updates import reconcile
            await asyncio.to_thread(reconcile, gid, now, settings)
            await asyncio.to_thread(add_followup_sessions,gid,now)
            tracker=self.bot.get_cog('MatchdayCog')
            snapshot_settings={**settings,'coverage_incomplete':bool(getattr(tracker,'last_poll_degraded',False))}
            await asyncio.to_thread(archive_sessions,gid,now,snapshot_settings,in_voice=squad_in_voice(guild))
        if not settings["enabled"]:
            with connect() as conn:
                conn.execute("UPDATE session_history SET message_id='suppressed' WHERE guild_id=? AND message_id IS NULL", (gid,))
                conn.execute("DELETE FROM delivery_jobs WHERE guild_id=? AND kind='recap'",(gid,))
        with connect() as conn:
            pending = conn.execute("SELECT session_id FROM session_history WHERE guild_id=? AND message_id IS NULL", (gid,)).fetchall()
        errors = []
        attempted_potd = set()
        for r in pending:
            record = history(gid, r[0])[0]
            if record["outcome"] != "completed" or now - record["ended_at"] > 86400:
                delivery.ack('recap',f"{gid}:{r[0]}")
                with connect() as conn:
                    conn.execute("UPDATE session_history SET message_id='suppressed' WHERE session_id=?", (r[0],))
                continue
            job_key=f"{gid}:{r[0]}"
            delivery.enqueue('recap',job_key,gid,CLUB_ID,{},lifetime=max(1,86400-(now-record['ended_at'])))
            job=delivery.get('recap',job_key)
            if not delivery.due(job):
                continue
            channel_id = settings["channel"]
            choices = [c for c in guild.text_channels if c.name.lower() == "general"] if not channel_id else []
            channel = guild.get_channel(int(channel_id)) if channel_id else choices[0] if len(choices) == 1 else None
            try:
                if channel is None:
                    raise RuntimeError("Session recap channel is unavailable. Choose General in the summary settings.")
                embed = recap_embed(record)
                tracker = self.bot.get_cog('MatchdayCog')
                if getattr(tracker, 'last_poll_degraded', False) and 'EA coverage incomplete' not in embed.footer.text:
                    embed.set_footer(text=embed.footer.text + ' • EA coverage incomplete; some games may be missing')
                message = await channel.send(embed=embed, view=SummaryView(), allowed_mentions=discord.AllowedMentions.none())
                with connect() as conn:
                    conn.execute("UPDATE session_history SET message_id=? WHERE session_id=?", (str(message.id), r[0]))
                    conn.execute('INSERT OR REPLACE INTO settings (guild_id,key,value) VALUES (?,?,?)',
                                 (gid, f"session:channel:{r[0]}", str(channel.id)))
                    if settings['potd']:
                        conn.execute("INSERT OR REPLACE INTO settings (guild_id,key,value) VALUES (?,?,?)",
                                     (gid, f'potd:pending:{r[0]}', '1'))
                delivery.ack('recap',job_key)
            except Exception as exc:
                delivery.fail(job,exc)
                errors.append(exc)
                continue
            attempted_potd.add(record['session_id'])
            await self.post_player_of_the_day(guild, channel, record)
            await self.post_ai_summary(guild, channel, record)
            await self.post_night_awards(guild, channel, record)
        await self.deliver_recap_edits(guild)
        await self.retry_player_of_the_day(guild, now, attempted_potd, settings)
        errors.extend(await self.send_personal_summaries(guild, now))
        if errors:
            raise errors[0]
        with connect() as conn:
            waiting=conn.execute("SELECT 1 FROM session_history WHERE guild_id=? AND message_id IS NULL AND outcome='completed' AND ended_at>=? LIMIT 1",(gid,now-86400)).fetchone()
            waiting=waiting or conn.execute("SELECT 1 FROM session_summary_dms d JOIN session_history h ON h.session_id=d.session_id WHERE h.guild_id=? AND d.status='pending' AND h.ended_at>=? LIMIT 1",(gid,now-86400)).fetchone()
        if not waiting:
            await report_health(self.bot, gid, "Session summaries")

    async def deliver_recap_edits(self, guild):
        gid = str(guild.id)
        if not report_settings(gid)['enabled']:
            return
        async def edit(job, payload):
            if job['guild_id'] != gid:
                return
            records = history(gid, payload['sid'])
            if not records or records[0]['outcome'] != 'completed':
                return
            record = records[0]
            if record['message_id'] in (None, 'suppressed'):
                return
            cid = get_setting(gid, f"session:channel:{record['session_id']}") or report_settings(gid)['channel']
            choices = [c for c in guild.text_channels if c.name.lower() == 'general'] if not cid else []
            channel = guild.get_channel(int(cid)) if cid else choices[0] if len(choices) == 1 else None
            if channel is None:
                raise RuntimeError('Original recap channel unavailable')
            message = await channel.fetch_message(int(record['message_id']))
            await message.edit(embed=recap_embed(record), view=SummaryView(), allowed_mentions=discord.AllowedMentions.none())
            import potd
            with connect() as conn:
                old = conn.execute('SELECT * FROM session_potd WHERE session_id=?', (record['session_id'],)).fetchone()
            if old:
                result = await asyncio.to_thread(potd.compute, session_matches(record))
                award = await channel.fetch_message(int(old['message_id'])) if old['message_id'] else None
                if result:
                    from cogs.sessions import _tz
                    winner = result['winner']
                    players = json.loads(record['players'])
                    did = next((d for p in players if p['name'].casefold() == winner['name'].casefold() for d in p.get('discord_ids', [])), None)
                    count = potd.count_for(gid, winner['name']) + (old['name'].casefold() != winner['name'].casefold())
                    png = await asyncio.to_thread(potd.render_card, result, _tz(gid), count)
                    embed = discord.Embed(description=f"🌟 **{display_name(winner['name'])}** is Player of the Day! {winner['rating']:.1f} average rating · {winner['goals']} goals · {winner['assists']} assists · {winner['games']} games.", colour=CLUB_COLOUR)
                    embed.set_image(url='attachment://player-of-the-day.png')
                    if award:
                        await award.edit(content=None, embed=embed, attachments=[discord.File(io.BytesIO(png), 'player-of-the-day.png')], allowed_mentions=discord.AllowedMentions.none())
                    potd.save(gid, record['session_id'], result, did, old['message_id'], old['posted_at'])
                else:
                    did = None
                    if award:
                        await award.edit(content='Session updated with late EA results. No player met the Player of the Day participation requirement.', embed=None, attachments=[], allowed_mentions=discord.AllowedMentions.none())
                    with connect() as conn:
                        conn.execute('DELETE FROM session_potd WHERE session_id=?', (record['session_id'],))
                badges = self.bot.get_cog('BadgesCog')
                if badges:
                    for member_id in {old['discord_id'], did} - {None}:
                        await badges.refresh_member(guild, member_id)
        # Scope reads here: another guild's queued edit must never be acknowledged.
        with connect() as conn:
            jobs = [dict(r) for r in conn.execute("SELECT * FROM delivery_jobs WHERE kind='recap_edit' AND guild_id=? AND next_attempt<=? AND expires_at>? ORDER BY queued_at LIMIT 25", (gid, int(time.time()), int(time.time())))]
        for job in jobs:
            try:
                await edit(job, json.loads(job['payload']))
            except Exception as exc:
                delivery.fail(job, exc)
                log.warning('Recap edit failed; retry scheduled (%s)', type(exc).__name__)
                await report_health(self.bot, gid, 'Recap corrections', 'A saved recap could not be updated. It will retry automatically. Check the original recap channel and message permissions.')
            else:
                delivery.ack('recap_edit', job['job_key'])
        if jobs:
            with connect() as conn:
                pending = conn.execute("SELECT 1 FROM delivery_jobs WHERE kind='recap_edit' AND guild_id=? AND expires_at>? LIMIT 1", (gid, int(time.time()))).fetchone()
            if not pending:
                await report_health(self.bot, gid, 'Recap corrections')

    async def recover_record(self, guild, sid):
        """Retry saved delivery or edit its existing message; never finalize or repost."""
        if not hasattr(self, '_delivery_lock'):
            self._delivery_lock = asyncio.Lock()
        async with self._delivery_lock:
            return await self._recover_record(guild, sid)

    async def _recover_record(self, guild, sid):
        gid = str(guild.id)
        records = history(gid, sid)
        if not records or records[0]['outcome'] != 'completed':
            raise ValueError('Choose a completed session in this server.')
        record = records[0]
        if int(time.time()) - record['ended_at'] > 86400:
            raise ValueError('Recovery is limited to sessions from the last 24 hours.')
        if not report_settings(gid)['enabled'] or record['message_id'] == 'suppressed':
            raise ValueError('Automatic posting was disabled or suppressed for this session. Preview remains available.')
        key = f'{gid}:{sid}'
        kind = 'recap' if record['message_id'] is None else 'recap_edit'
        delivery.enqueue(kind, key, gid, CLUB_ID, {'sid': sid})
        with connect() as conn:
            conn.execute('UPDATE delivery_jobs SET next_attempt=0,expires_at=? WHERE kind=? AND job_key=?', (int(time.time())+86400, kind, key))
        await self._run_reports(guild, finalize=False)
        job = delivery.get(kind, key)
        return 'Delivery is still pending; check the channel permissions and Bot status.' if job else 'Saved recap delivered or refreshed. Existing posts and delivered DMs were not duplicated.'

    async def retry_player_of_the_day(self, guild, now, attempted=(), settings=None):
        """Only retry explicitly queued cards, never backfill historical recaps."""
        gid = str(guild.id)
        settings = settings or report_settings(gid)
        with connect() as conn:
            pending = conn.execute("SELECT s.key,h.session_id,h.ended_at,h.message_id FROM settings s "
                "LEFT JOIN session_history h ON h.guild_id=s.guild_id AND s.key='potd:pending:'||h.session_id "
                "WHERE s.guild_id=? AND s.key LIKE 'potd:pending:%'", (gid,)).fetchall()
        channel = None
        for row in pending:
            if not settings['potd'] or row['session_id'] is None or now-row['ended_at'] > 86400 or row['message_id'] in (None,'suppressed'):
                set_setting(gid, row['key'], None)
                delivery.ack('potd',f"{gid}:{row['session_id']}")
                continue
            if row['session_id'] in attempted:
                continue
            if channel is None:
                cid = settings['channel']
                choices = [c for c in guild.text_channels if c.name.lower() == 'general'] if not cid else []
                channel = guild.get_channel(int(cid)) if cid else choices[0] if len(choices)==1 else None
            if channel is not None:
                await self.post_player_of_the_day(guild, channel, history(gid,row['session_id'])[0])

    async def post_player_of_the_day(self, guild, channel, record):
        """Card for the session's standout player, posted right under the recap. Never blocks the recap."""
        import asyncio
        import potd
        from cogs.sessions import _tz
        gid, sid = str(guild.id), record["session_id"]
        key=f'{gid}:{sid}'
        job=None
        try:
            if not report_settings(gid)["potd"] or potd.already_done(sid):
                set_setting(gid, f'potd:pending:{sid}', None)
                delivery.ack('potd',key)
                return
            delivery.enqueue('potd',key,gid,CLUB_ID,{},lifetime=max(1,min(86400,86400-(int(time.time())-record.get('ended_at',int(time.time()))))))
            job=delivery.get('potd',key)
            if not delivery.due(job):
                return
            result = await asyncio.to_thread(potd.compute, session_matches(record))
            if result is None:
                set_setting(gid, f'potd:pending:{sid}', None)
                delivery.ack('potd',key)
                return
            total = potd.count_for(gid, result["winner"]["name"]) + 1
            embed, file, did = await potd_message(gid, result, total)
            message = await channel.send(embed=embed, file=file,
                                         allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False))
            potd.save(gid, sid, result, did, str(message.id), int(time.time()))
            delivery.ack('potd',key)
            set_setting(gid, f'potd:pending:{sid}', None)
            badges = self.bot.get_cog("BadgesCog")
            if badges and did:
                await badges.refresh_member(guild, did)
            await report_health(self.bot, gid, "Player of the Day")
        except Exception as exc:
            if job:
                delivery.fail(job,exc)
            log.exception("Player of the Day failed for session %s", sid)
            await report_health(self.bot, gid, "Player of the Day",
                                "Couldn't post the Player of the Day card. Check the recap channel's permissions "
                                "(Attach Files) and the logs.")

    async def post_ai_summary(self, guild, channel, record):
        """A few AI-written lines about the night, under the recap. One try per session; never blocks anything."""
        import session_story
        gid, sid = str(guild.id), record["session_id"]
        key = f"aisummary:{sid}"
        chat = self.bot.get_cog("ChatCog")
        if not session_story.enabled() or chat is None or get_setting(gid, key):
            return
        set_setting(gid, key, "1")   # mark first: one AI call per session, even if posting fails
        try:
            await self.send_ai_summary(guild, channel, record)
        except Exception:
            log.exception("AI session summary failed for session %s", sid)

    async def send_ai_summary(self, guild, channel, record, story=None):
        """Post the 'Tonight in a nutshell' message: AI text with the session card inside it.
        `story` reuses text already written (when re-posting). Returns the message, or None."""
        import session_story
        from cogs.sessions import _tz
        gid, sid = str(guild.id), record["session_id"]
        rows = await asyncio.to_thread(session_matches, record)
        names = {cid: club_for(cid)["name"] for cid in {r["club_id"] for r in rows}}
        with connect() as conn:
            try:
                row = conn.execute("SELECT name FROM session_potd WHERE session_id=?", (sid,)).fetchone()
            except Exception:
                row = None
        summary = session_story.summarise(record, rows, names, row["name"] if row else None)
        if not summary:
            return None
        written_by_ai = True
        if story is None:
            chat = self.bot.get_cog("ChatCog")
            if chat is not None:
                for attempt in range(2):          # one retry: a busy AI usually answers a few seconds later
                    story = await chat.write_text(session_story.INSTRUCTIONS, session_story.text_of(summary))
                    if story:
                        break
                    await asyncio.sleep(5)
        if not story:                              # AI unavailable: still post the card, with the plain facts
            written_by_ai = False
            story = session_story.plain_line(summary)
            await report_health(self.bot, gid, "Session nutshell",
                                "The AI couldn't write tonight's nutshell, so the card was posted without it. "
                                "Check the Gemini key and quota.")
        else:
            await report_health(self.bot, gid, "Session nutshell")
        png = await asyncio.to_thread(session_story.render_card, summary, _tz(gid))
        embed = discord.Embed(title="🎙️ Tonight in a nutshell", description=story[:1500], colour=CLUB_COLOUR)
        embed.set_image(url="attachment://session.png")
        embed.set_footer(text="Written by AI from tonight's stats" if written_by_ai else "From tonight's stats")
        message = await channel.send(embed=embed, file=discord.File(io.BytesIO(png), "session.png"),
                                     allowed_mentions=discord.AllowedMentions.none())
        set_setting(gid, f"aisummary:{sid}", str(message.id))
        return message

    async def post_night_awards(self, guild, channel, record):
        """One 'Tonight's awards' post: badges/milestones/records saved during the session, who's on fire
        and rivalries; then the predictions results post. Once per session; skipped when there's nothing to say."""
        import night_awards
        gid, sid = str(guild.id), record["session_id"]
        key = f"nightawards:{sid}"
        if get_setting(gid, key):
            return
        set_setting(gid, key, "1")
        try:
            rows = await asyncio.to_thread(session_matches, record)
            club_ids = sorted({r["club_id"] for r in rows}) or [CLUB_ID]
            try:
                club_ids = sorted({c["club_id"] for c in monitored_clubs()} | set(club_ids))
            except Exception:
                pass
            players = sorted({p["name"] for p in json.loads(record.get("players") or "[]")})
            queued = await asyncio.to_thread(night_awards.take, gid)
            fire = await asyncio.to_thread(night_awards.on_fire, players, club_ids)
            rivals = await asyncio.to_thread(night_awards.rivalries, rows, club_ids)
            embed = night_awards.build_embed(queued, fire, rivals, [])
            if embed is not None:
                await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except Exception:
            log.exception("Night awards failed for session %s", sid)
        # Predictions get their own results post in #general (where they were made), not the awards post.
        pred_cog = self.bot.get_cog("PredictionsCog")
        if pred_cog is not None:
            try:
                rows = await asyncio.to_thread(session_matches, record)
                await pred_cog.post_results(guild, record, rows)
            except Exception:
                log.exception("Prediction results failed for session %s", sid)

    async def repost_session(self, guild, record) -> str:
        """Delete a session's recap, Player of the Day and nutshell posts and post them again with the
        current design. The AI text is kept (no new AI call) and Player of the Day isn't counted twice."""
        import potd
        gid, sid = str(guild.id), record["session_id"]
        channel_id = get_setting(gid, f"session:channel:{sid}") or report_settings(gid)["channel"]
        channel = guild.get_channel(int(channel_id)) if channel_id else None
        if channel is None:
            return "I can't find the channel that session was posted in."
        old_ids, story = [], None
        if message_id_of(record.get("message_id")):
            old_ids.append(message_id_of(record["message_id"]))
        with connect() as conn:
            prow = conn.execute("SELECT * FROM session_potd WHERE session_id=?", (sid,)).fetchone()
        if prow and message_id_of(prow["message_id"]):
            old_ids.append(message_id_of(prow["message_id"]))
        # the nutshell: its id is saved from now on; older ones are found just after the recap
        saved = message_id_of(get_setting(gid, f"aisummary:{sid}"))
        nutshell_ids = [saved] if saved else []
        if not nutshell_ids and old_ids:
            try:
                async for m in channel.history(after=discord.Object(old_ids[0] - 1), limit=25, oldest_first=True):
                    if m.author.id == self.bot.user.id and m.embeds and "nutshell" in (m.embeds[0].title or "").lower():
                        nutshell_ids.append(m.id)
                        story = m.embeds[0].description
            except discord.HTTPException:
                log.warning("Couldn't search #%s for the old nutshell (needs Read Message History)", channel)
        for mid in nutshell_ids:
            if story is None:
                try:
                    m = await channel.fetch_message(mid)
                    story = m.embeds[0].description if m.embeds else None
                except discord.HTTPException:
                    pass
        for mid in old_ids + nutshell_ids:
            try:
                await channel.get_partial_message(mid).delete()
            except discord.NotFound:
                pass
        # recap
        message = await channel.send(embed=recap_embed(record), view=SummaryView(),
                                     allowed_mentions=discord.AllowedMentions.none())
        with connect() as conn:
            conn.execute("UPDATE session_history SET message_id=? WHERE session_id=?", (str(message.id), sid))
        # Player of the Day (same winner, same count; no new ping)
        if prow:
            result = json.loads(prow["data"])
            total = potd.count_for(gid, prow["name"])
            embed, file, did = await potd_message(gid, result, total)
            pm = await channel.send(embed=embed, file=file, allowed_mentions=discord.AllowedMentions.none())
            potd.save(gid, sid, result, prow["discord_id"], str(pm.id), prow["posted_at"])
        # nutshell
        await self.send_ai_summary(guild, channel, record, story=story)
        note = "" if nutshell_ids else (" I couldn't find the old nutshell to delete it (give me Read Message History "
                                        "in that channel, or delete it by hand).")
        return f"Re-posted session #{sid} in {channel.mention}.{note}"

    @app_commands.command(name="repostrecap", description="Manager: delete and re-post the latest session recap with the current design")
    @app_commands.guild_only()
    async def repostrecap(self, interaction: discord.Interaction):
        from utils import is_manager
        if not is_manager(interaction.user):
            await interaction.response.send_message("Only managers can re-post recaps.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        record = latest_posted(str(interaction.guild_id))
        if not record:
            await interaction.followup.send("No posted session recap to redo.", ephemeral=True)
            return
        await interaction.followup.send(await self.repost_session(interaction.guild, record), ephemeral=True)

    @commands.Cog.listener()
    async def on_ready(self):
        """One time after this update: re-post the latest session (if it ended in the last 2 days) in the new design."""
        for guild in self.bot.guilds:
            gid = str(guild.id)
            # v3: the v2 run mistook a saved marker for the old nutshell's id, so it left that post behind
            if get_setting(gid, "repost:design_v3"):
                continue
            set_setting(gid, "repost:design_v3", "1")
            record = latest_posted(gid)
            if record and time.time() - (record.get("ended_at") or 0) < 48 * 3600:
                try:
                    log.info("%s", await self.repost_session(guild, record))
                except Exception:
                    log.exception("One-time recap re-post failed")

    async def send_personal_summaries(self, guild, now):
        """Retry transient failures per recipient; never replay delivered or old DMs."""
        gid = str(guild.id)
        with connect() as conn:
            pending = conn.execute("SELECT d.session_id,d.discord_id,h.ended_at FROM session_summary_dms d "
                "JOIN session_history h ON h.session_id=d.session_id WHERE h.guild_id=? AND d.status='pending'", (gid,)).fetchall()
        errors = []
        if not pending:
            return errors
        enabled = report_settings(gid)["dms"]
        for item in pending:
            sid, did = item["session_id"], item["discord_id"]
            key=f'{gid}:{sid}:{did}'
            status, message_id = "pending", None
            if not enabled:
                status = "suppressed"
            elif now - item["ended_at"] > 86400:
                status = "expired"
            else:
                delivery.enqueue('dm',key,gid,CLUB_ID,{},lifetime=max(1,86400-(now-item['ended_at'])))
                job=delivery.get('dm',key)
                if not delivery.due(job):
                    continue
                try:
                    member = guild.get_member(int(did)) or await guild.fetch_member(int(did))
                    record = history(gid, sid)[0]
                    message = await member.send(embed=recap_embed(record, did), allowed_mentions=discord.AllowedMentions.none())
                    status, message_id = "sent", str(message.id)
                except discord.Forbidden:
                    status = "blocked"
                    log.info("Session %s DM blocked for %s; summary remains in the panel", sid, did)
                except discord.NotFound:
                    status = "unavailable"
                except Exception as exc:
                    delivery.fail(job,exc)
                    errors.append(exc)
                    log.warning("Session %s DM failed for %s; will retry", sid, did)
            if status!='pending':
                delivery.ack('dm',key)
            with connect() as conn:
                conn.execute("UPDATE session_summary_dms SET status=?,message_id=? WHERE session_id=? AND discord_id=?", (status, message_id, sid, did))
        return errors

    async def show_history(self, interaction, private=False):
        if private:
            from cogs.usage import can_view
            if not can_view(interaction.user, interaction.guild):
                await interaction.response.send_message("This admin history is private.", ephemeral=True)
                return
        records = history(str(interaction.guild_id))
        embed = discord.Embed(title="Session history", colour=CLUB_COLOUR)
        if records:
            embed.description = "Choose a session below for its recap or your personal stats. Browse older sessions with the buttons."
        for record in records[:15]:
            players = json.loads(record["players"])
            text = f"{record['outcome'].capitalize()} · {len(json.loads(record['match_ids']))} games · {actual_player_count(players)} actual players"
            if private:
                rsvps = json.loads(record["rsvps"])
                text += f"\nSign-ups: {sum(r['status']=='yes' for r in rsvps)} yes · {sum(r['status']=='maybe' for r in rsvps)} maybe"
            embed.add_field(name=f"Session #{record['session_id']}", value=f"<t:{record['starts_at']}:f>\n{text}", inline=False)
        if not records:
            embed.description = "No finished sessions yet. History saves after a successful match check."
        view = HistoryView(interaction.user.id, str(interaction.guild_id), records, private) if records else None
        if view:
            view.anchor = interaction
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    async def show_personal(self, interaction):
        record = latest_personal(str(interaction.guild_id), str(interaction.user.id))
        await interaction.response.send_message(embed=recap_embed(record, str(interaction.user.id)) if record else None,
            content=None if record else "No finished session is linked to you yet. Link your EA account through Setup before playing; summaries appear after the inactivity gap.", ephemeral=True)

    @app_commands.command(name="sessionhistory", description="Browse finished sessions and club results")
    @app_commands.guild_only()
    async def sessionhistory(self, interaction: discord.Interaction):
        await self.show_history(interaction)

    @app_commands.command(name="mysession", description="Your private summary of the latest finished session")
    @app_commands.guild_only()
    async def mysession(self, interaction: discord.Interaction):
        await self.show_personal(interaction)


async def setup(bot):
    bot.add_view(SummaryView())
    await bot.add_cog(SessionReportsCog(bot))
