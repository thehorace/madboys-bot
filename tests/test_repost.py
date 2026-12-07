"""Re-posting a session's recap, Player of the Day and nutshell in the current design."""
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord

import potd
from config import CLUB_ID
from db import connect, get_setting, set_setting
from tests.test_squad_features import Base


class RepostTests(Base):
    def setUp(self):
        super().setUp()
        potd.init_potd()
        now = int(time.time())
        a = self.game(now - 7000, "W", [("Fauz", {"g": 2})], gf=5, ga=0, opp="Sixers")
        self.players = [{"name": "Fauz", "club_id": CLUB_ID, "games": 1, "goals": 2, "assists": 0, "rating": 9.0,
                         "motm": 1, "tackles": 0, "saves": 0, "passes": 5, "attempts": 6, "discord_ids": ["42"]}]
        with connect() as conn:
            self.sid = conn.execute("INSERT INTO sessions (guild_id,channel_id,starts_at,created_by) "
                                    "VALUES ('10','1',?,'1')", (now - 8000,)).lastrowid
            conn.execute("INSERT INTO session_history (session_id,guild_id,ended_at,outcome,match_ids,rsvps,players,"
                         "message_id) VALUES (?,'10',?,'completed',?,'[]',?,'500000000000000500')",
                         (self.sid, now - 3000, json.dumps([a]), json.dumps(self.players)))
        from cogs.session_reports import history, session_matches
        result = potd.compute(session_matches(history("10")[0]))
        potd.save("10", self.sid, result, "42", "500000000000000501", now - 2000)
        set_setting("10", f"session:channel:{self.sid}", "5")
        set_setting("10", f"aisummary:{self.sid}", "1")             # what the nightly post left behind

    async def test_old_posts_deleted_and_new_ones_posted_without_a_new_ai_call(self):
        from cogs import session_reports as R
        deleted, sent, counter = [], [], iter(range(900000000000000900, 900000000000000999))

        async def send(**kw):
            sent.append(kw)
            return SimpleNamespace(id=next(counter))

        old_nutshell = SimpleNamespace(id=500000000000000502, author=SimpleNamespace(id=1),
                                       embeds=[discord.Embed(title="🎙️ Tonight in a nutshell", description="Old story")])

        async def history(**kw):
            for m in (SimpleNamespace(id=500000000000000500, author=SimpleNamespace(id=1), embeds=[discord.Embed(title="🏁 Session recap")]),
                      old_nutshell):
                yield m

        channel = SimpleNamespace(send=send, history=history, mention="#announcements",
                                  get_partial_message=lambda mid: SimpleNamespace(delete=AsyncMock(side_effect=lambda: deleted.append(mid))))
        guild = SimpleNamespace(id=10, get_channel=lambda cid: channel)
        chat = SimpleNamespace(write_text=AsyncMock(return_value="NEW"))
        cog = object.__new__(R.SessionReportsCog)
        cog.bot = SimpleNamespace(user=SimpleNamespace(id=1), get_cog=lambda n: chat if n == "ChatCog" else None)
        record = R.latest_posted("10")
        self.assertEqual(record["session_id"], self.sid)
        with patch("cogs.session_reports.get_all_links", return_value={"42": "Fauz"}):
            text = await cog.repost_session(guild, record)
        self.assertIn("Re-posted", text)
        self.assertEqual(sorted(deleted), [500000000000000500, 500000000000000501, 500000000000000502])
        self.assertEqual(len(sent), 3)
        self.assertIn("Session recap", sent[0]["embed"].title)
        self.assertIn("Player of the Day", sent[1]["embed"].description)
        self.assertEqual(sent[1]["allowed_mentions"].users, False)          # no second ping
        self.assertEqual(sent[2]["embed"].description, "Old story")         # kept, no new AI call
        chat.write_text.assert_not_awaited()
        with connect() as conn:
            self.assertEqual(conn.execute("SELECT message_id FROM session_history WHERE session_id=?",
                                          (self.sid,)).fetchone()[0], "900000000000000900")
            self.assertEqual(conn.execute("SELECT message_id FROM session_potd WHERE session_id=?",
                                          (self.sid,)).fetchone()[0], "900000000000000901")
        self.assertEqual(potd.count_for("10", "Fauz"), 1)                   # not counted twice
        self.assertEqual(get_setting("10", f"aisummary:{self.sid}"), "900000000000000902")

    async def test_recap_layout_has_form_strip(self):
        from cogs import session_reports as R
        embed = R.recap_embed(R.latest_posted("10"))
        self.assertIn("🟩", embed.description)
        self.assertIn("## 1 win", embed.description)

    async def test_one_time_repost_after_the_update(self):
        from cogs import session_reports as R
        guild = SimpleNamespace(id=10)
        cog = object.__new__(R.SessionReportsCog)
        cog.bot = SimpleNamespace(guilds=[guild])
        cog.repost_session = AsyncMock(return_value="ok")
        await cog.on_ready()
        await cog.on_ready()                                         # reconnects don't do it again
        cog.repost_session.assert_awaited_once()
