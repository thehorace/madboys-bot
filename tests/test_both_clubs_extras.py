"""Partnerships and records across both clubs, the form lookup, the AI session summary,
and the rotation feature being gone."""
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import insights as I
import records as R
import session_story
from clubs import monitored_clubs
from cogs import chat as C
from config import CLUB_ID
from db import get_setting
from tests.test_squad_features import Base


class BothClubsBase(Base):
    def setUp(self):
        super().setUp()
        self.other = next(c["club_id"] for c in monitored_clubs() if c["club_id"] != CLUB_ID)
        self.now = int(time.time())


class CombinedPartnershipTests(BothClubsBase):
    async def test_pairs_add_up_games_from_both_clubs(self):
        for i in range(2):
            self.game(self.now - (i + 1) * 3600, "W", [("Ali", {}), ("Zak", {})])
            self.game(self.now - (i + 10) * 3600, "W", [("ali", {}), ("Zak", {})], club=self.other)
        self.assertEqual(I.best_partnerships(CLUB_ID), [])          # 2 games in one club: below the minimum
        rows = I.best_partnerships()                                  # 4 across both: ranked
        self.assertEqual((rows[0]["a"].casefold(), rows[0]["b"], rows[0]["games"]), ("ali", "Zak", 4))
        embed = I.build_partnerships()
        self.assertIn("&", embed.title)                               # names both clubs
        self.assertEqual(I.partners_of("ALI")[0]["games"], 4)


class CombinedRecordTests(BothClubsBase):
    async def test_records_cover_both_clubs(self):
        self.game(self.now - 7200, "W", [("Ali", {"g": 1})], gf=2, ga=1)
        self.game(self.now - 3600, "W", [("Zak", {"g": 5})], gf=7, ga=0, club=self.other, opp="Minnows")
        ids = [c["club_id"] for c in monitored_clubs()]
        rec = R.compute(ids)
        self.assertEqual(rec["games"], 2)
        self.assertEqual(rec["team"]["biggest_win"]["opp"], "Minnows")
        self.assertEqual(rec["player_game"]["goals"]["name"], "Zak")
        self.assertEqual(rec["team"]["win"]["length"], 2)            # the streak runs across both clubs
        self.assertEqual(R.compute(CLUB_ID)["games"], 1)              # one club still works

    async def test_one_record_post_for_both_clubs(self):
        from cogs.matchday import MatchdayCog
        cog = object.__new__(MatchdayCog)
        cog.posting_enabled = lambda gid: True
        cog.channel_id_for = lambda gid: 5
        channel = SimpleNamespace(send=AsyncMock())
        cog._channel = AsyncMock(return_value=channel)
        guild = SimpleNamespace(id=10)
        with patch("records.broken_by", return_value=(["🏆 Biggest win ever"], None)) as broken:
            await cog._announce_records([
                ({"club_id": CLUB_ID, "name": "A"}, guild, [SimpleNamespace(match_id="m1", club_id=CLUB_ID)]),
                ({"club_id": self.other, "name": "B"}, guild, [SimpleNamespace(match_id="m2", club_id=self.other)]),
            ])
        self.assertEqual(broken.call_count, 1)
        self.assertEqual(broken.call_args.args[1], {"m1", "m2"})
        self.assertEqual(channel.send.await_count, 1)


class FormTests(BothClubsBase):
    async def test_recent_games_against_usual_level(self):
        for i in range(10):                     # older games: 6.5
            self.game(self.now - (20 + i) * 3600, "L", [("Hot", {"r": 6.5}), ("Cold", {"r": 8.0})])
        for i in range(5):                      # last 5, half in each club: Hot 9.0, Cold 6.0
            self.game(self.now - (i + 1) * 3600, "W", [("Hot", {"r": 9.0}), ("Cold", {"r": 6.0})],
                      club=self.other if i % 2 else CLUB_ID)
        ids = C.lookup_clubs(None, CLUB_ID)
        out = C.tool_form(ids)
        self.assertEqual([p["player"] for p in out["players"]], ["Hot", "Cold"])
        hot = out["players"][0]
        self.assertEqual(hot["last_games"]["avg_rating"], 9.0)
        self.assertGreater(hot["rating_change"], 0)
        self.assertLess(out["players"][1]["rating_change"], 0)
        self.assertEqual(len(C.tool_form(ids, "hot")["players"]), 1)
        self.assertIn("error", C.tool_form(ids, "Nobody"))
        self.assertIn("get_form", C.TOOLS)


class SessionStoryTests(BothClubsBase):
    def record(self):
        players = [{"name": "Fauz", "club_id": CLUB_ID, "games": 2, "goals": 3, "assists": 1, "rating": 8.0,
                    "motm": 1, "tackles": 2, "saves": 0, "passes": 40, "attempts": 50, "discord_ids": []},
                   {"name": "fauz", "club_id": self.other, "games": 1, "goals": 0, "assists": 0, "rating": 6.5,
                    "motm": 0, "tackles": 1, "saves": 0, "passes": 10, "attempts": 20, "discord_ids": []}]
        return {"session_id": 7, "players": json.dumps(players)}

    async def test_facts_only_contain_tonights_numbers(self):
        rows = [{"club_id": CLUB_ID, "our_goals": 3, "opp_goals": 1, "opp_name": "Rivals", "result": "W"},
                {"club_id": self.other, "our_goals": 0, "opp_goals": 2, "opp_name": "Bad FC", "result": "L"}]
        text = session_story.facts(self.record(), rows, {CLUB_ID: "MADBOYS FC", self.other: "GRAYSBOYS"}, "Fauz")
        self.assertIn("Games: 2 (W1 D0 L1)", text)
        self.assertIn("GRAYSBOYS 0-2 Bad FC (L)", text)
        self.assertIn("- Fauz: 3 games, 3G 1A, rating 7.5", text)   # both clubs merged into one person
        self.assertIn("Player of the Day (already announced): Fauz", text)
        self.assertIsNone(session_story.facts(self.record(), [], {}))

    async def test_posts_once_and_skips_when_ai_is_down(self):
        from cogs.session_reports import SessionReportsCog
        chat = SimpleNamespace(write_text=AsyncMock(return_value="Big night lads."))
        cog = object.__new__(SessionReportsCog)
        cog.bot = SimpleNamespace(get_cog=lambda name: chat if name == "ChatCog" else None)
        channel = SimpleNamespace(send=AsyncMock())
        guild = SimpleNamespace(id=10)
        row = {"club_id": CLUB_ID, "our_goals": 1, "opp_goals": 0, "opp_name": "X", "result": "W"}
        with patch("cogs.session_reports.session_matches", return_value=[row]):
            await cog.post_ai_summary(guild, channel, self.record())
            await cog.post_ai_summary(guild, channel, self.record())      # second time: already done
        self.assertEqual(chat.write_text.await_count, 1)
        self.assertEqual(channel.send.await_args.kwargs["embed"].description, "Big night lads.")
        self.assertEqual(channel.send.await_args.kwargs["file"].filename, "session.png")   # card on top
        self.assertTrue(get_setting("10", "aisummary:7"))                      # done; holds the message id
        self.assertEqual(channel.send.await_args.kwargs["embed"].image.url, "attachment://session.png")

        chat.write_text = AsyncMock(return_value=None)                    # AI unavailable: card + plain facts
        channel.send.reset_mock()
        with patch("cogs.session_reports.session_matches", return_value=[row]), \
                patch("cogs.session_reports.asyncio.sleep", AsyncMock()), \
                patch("cogs.session_reports.report_health", AsyncMock()) as health:
            await cog.post_ai_summary(guild, channel, {**self.record(), "session_id": 8})
        self.assertEqual(chat.write_text.await_count, 2)                  # tried twice
        embed = channel.send.await_args.kwargs["embed"]
        self.assertIn("1W 0D 0L", embed.description)
        self.assertEqual(embed.footer.text, "From tonight's stats")
        self.assertIn("couldn't write", health.await_args.args[3])

    async def test_write_text_falls_back_and_needs_a_key(self):
        cog = C.ChatCog(SimpleNamespace())
        ok = {"candidates": [{"content": {"parts": [{"text": "Hello"}]}}]}
        cog._call_gemini = AsyncMock(side_effect=[(503, None), (200, ok)])
        with patch.object(C, "GEMINI_API_KEY", "k"), patch.object(C, "GEMINI_FALLBACK_MODEL", "other"):
            self.assertEqual(await cog.write_text("i", "t"), "Hello")
        with patch.object(C, "GEMINI_API_KEY", ""):
            self.assertIsNone(await cog.write_text("i", "t"))


class RotationRemovedTests(Base):
    async def test_no_rotation_commands_or_notes(self):
        import importlib.util
        import bot
        self.assertNotIn("cogs.rotation", bot.COGS)
        self.assertIsNone(importlib.util.find_spec("cogs.rotation"))
        from cogs import positions as P, lineup as L
        self.assertFalse(hasattr(P.PositionsCog, "check_notes"))
        self.assertFalse(hasattr(L.LineupBuilder, "_notes_dm"))

    async def test_lineup_keeps_people_settled_without_rotation_moves(self):
        from cogs.lineup import suggest_lineup
        prefs = {"a": ["CB", "CM"], "b": ["CB", "CM"]}
        recent = {"a": ["CB"] * 6, "b": ["CM"] * 6}          # long runs no longer force a swap
        self.assertEqual(suggest_lineup(["CB1", "CM1"], prefs, recent), {"CB1": "a", "CM1": "b"})


class ChatSessionSummaryTests(BothClubsBase):
    def add_session(self, starts, match_ids, players):
        with __import__("db").connect() as conn:
            sid = conn.execute("INSERT INTO sessions (guild_id,channel_id,starts_at,created_by) VALUES ('10','1',?,'1')",
                               (starts,)).lastrowid
            conn.execute("INSERT INTO session_history (session_id,guild_id,ended_at,outcome,match_ids,rsvps,players) "
                         "VALUES (?,'10',?,'completed',?,'[]',?)",
                         (sid, starts + 7200, json.dumps(match_ids), json.dumps(players)))
        return sid

    async def test_latest_session_gives_standout_facts(self):
        old = self.game(self.now - 90000, "L", [("Ali", {})], gf=0, ga=3, opp="Old FC")
        a = self.game(self.now - 7000, "W", [("Fauz", {"g": 2})], gf=5, ga=0, opp="Sixers")
        b = self.game(self.now - 6000, "L", [("Fauz", {})], gf=1, ga=2, club=self.other, opp="Samie")
        player = {"name": "Fauz", "club_id": CLUB_ID, "games": 2, "goals": 2, "assists": 0, "rating": 8.0,
                  "motm": 1, "tackles": 0, "saves": 0, "passes": 0, "attempts": 0}
        self.add_session(self.now - 100000, [old], [])
        self.add_session(self.now - 8000, [a, f"{self.other}:{b}"], [player])
        out = C.tool_session_summary("10")
        self.assertIn("Sixers", out["facts"])
        self.assertIn("Samie", out["facts"])
        self.assertNotIn("Old FC", out["facts"])
        self.assertIn("- Fauz: 2 games, 2G 0A", out["facts"])
        self.assertIn("stood out", out["how_to_answer"])
        self.assertIn("Old FC", C.tool_session_summary("10", 1)["facts"])
        self.assertIn("error", C.tool_session_summary("10", 5))
        names = [d["name"] for d in C.TOOL_DECLARATIONS[0]["functionDeclarations"]]
        self.assertIn("get_session_summary", names)


    async def test_chat_answer_comes_with_the_session_picture(self):
        a = self.game(self.now - 7000, "W", [("Fauz", {"g": 2})], gf=5, ga=0, opp="Sixers")
        self.add_session(self.now - 8000, [a], [{"name": "Fauz", "club_id": CLUB_ID, "games": 1, "goals": 2,
                                                 "assists": 0, "rating": 9.0, "motm": 1, "tackles": 0, "saves": 0,
                                                 "passes": 5, "attempts": 6}])
        cog = C.ChatCog(SimpleNamespace(get_guild=lambda g: None))
        call = {"candidates": [{"content": {"role": "model", "parts": [
            {"functionCall": {"name": "get_session_summary", "args": {}}}]}}]}
        text = {"candidates": [{"content": {"role": "model", "parts": [{"text": "Fauz ran the show."}]}}]}
        cog._call_gemini = AsyncMock(side_effect=[(200, call), (200, text)])
        status, out = await cog._generate_reply({"contents": []}, {"club_id": CLUB_ID, "name": "MADBOYS FC"},
                                                "m", "10", None, {}, {})
        self.assertEqual(status, 200)
        self.assertIsInstance(out, C.PictureReply)
        self.assertEqual(out.text, "Fauz ran the show.")
        self.assertTrue(out.png.startswith(b"\x89PNG"))
        sent = AsyncMock()
        message = SimpleNamespace(guild=None, reply=sent, channel=SimpleNamespace(id=1))
        self.assertTrue(await cog._send_picture(message, out))
        self.assertEqual(sent.await_args.kwargs["embed"].description, "Fauz ran the show.")
        self.assertEqual(sent.await_args.kwargs["file"].filename, "result.png")
