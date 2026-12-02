"""AI chat graphics (formation, squad twins) and the per-person question limit."""
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import ai_graphics as G
import player_twin as T
from cogs import chat as C
from cogs.lineup import set_prefs
from cogs.link import set_link
from db import connect
from tests.test_squad_features import Base

SQUAD = [("Keeper", "goalkeeper", {"sv": 5}), ("Rock", "defender", {}), ("Wall", "defender", {}),
         ("Pass", "midfielder", {"a": 1}), ("Engine", "midfielder", {}), ("Fauz", "forward", {"g": 2}),
         ("Wing", "forward", {"g": 1, "a": 1})]


class GraphicsBase(Base):
    def setUp(self):
        super().setUp()
        now = int(time.time())
        for i in range(6):
            self.game(now - (i + 1) * 3600, "W", [(n, {"pos": pos, "r": 7.5, **extra}) for n, pos, extra in SQUAD])
        with connect() as conn:
            conn.execute("UPDATE match_players SET tackles_made=3, passes_made=25, pass_attempts=30")
        prefs = {"Keeper": ["GK"], "Rock": ["CB"], "Wall": ["CB", "LB"], "Pass": ["CDM", "CM"],
                 "Engine": ["CDM"], "Fauz": ["ST"], "Wing": ["RW", "RAM"]}
        self.members = []
        for i, (name, _, _) in enumerate(SQUAD):
            set_link("10", str(100 + i), name, "self")
            set_prefs("10", str(100 + i), prefs[name])
            self.members.append(SimpleNamespace(id=100 + i, display_name=name, name=name.lower(), bot=False))
        self.guild = SimpleNamespace(id=10, members=self.members, voice_channels=[],
                                     get_member=lambda uid: next((m for m in self.members if m.id == uid), None),
                                     fetch_member=AsyncMock())
        T._cache.clear()


class FormationGraphicTests(GraphicsBase):
    def test_formation_names(self):
        self.assertEqual(G.normalise_formation("4231"), "4-2-3-1")
        self.assertEqual(G.normalise_formation("4 3 3"), "4-3-3")
        self.assertIsNone(G.normalise_formation("2-3-5"))

    async def test_auto_picked_lineup_graphic(self):
        with patch("cogs.sessions.available_players", return_value=(None, {})):
            screen = await G.formation_graphic(self.guild, "MADBOYS FC", "4231")
            embed, png = screen
            self.assertTrue(png.startswith(b"\x89PNG"))
            self.assertIn("4-2-3-1", embed.title)
            plan = G.plan_formation(self.guild, "MADBOYS FC", "4-2-3-1", [])
        self.assertEqual(plan["GK"], "100")
        self.assertEqual(plan["ST"], "105")
        self.assertEqual(len({p for p in plan.values() if p}), 7)        # 7 players, nobody twice

    async def test_placements_are_honoured(self):
        with patch("cogs.sessions.available_players", return_value=(None, {})):
            plan = G.plan_formation(self.guild, "MADBOYS FC", "4-2-3-1",
                                    ["CAM: Fauz", "Rock at RB", "ST: Haaland", "RW: Wing"])
        self.assertEqual(plan["CAM"], "105")
        self.assertEqual(plan["RB"], "101")
        self.assertEqual(plan["ST"], "Haaland")                           # unknown name shown as typed
        self.assertNotIn("105", [v for k, v in plan.items() if k != "CAM"])
        self.assertEqual(plan["RAM"], "106")                              # RW -> nearest spot in a 4-2-3-1

    async def test_unknown_formation(self):
        self.assertIn("4-2-3-1", await G.formation_graphic(self.guild, "MADBOYS FC", "2-3-5"))


class SquadTwinsGraphicTests(GraphicsBase):
    async def test_everyones_twin_in_one_card(self):
        twins = T.squad_twins()
        self.assertEqual(len(twins), len(SQUAD))
        self.assertEqual(twins[0]["role"], "GK")                          # keepers first
        self.assertEqual(len({t["matches"][0][0] for t in twins}), len(twins))   # unique twins
        embed, png = await G.squad_twins_graphic("MADBOYS FC")
        self.assertTrue(png.startswith(b"\x89PNG"))
        self.assertIn(str(len(SQUAD)), embed.description)


class ChatGraphicToolTests(GraphicsBase):
    async def test_ai_tool_call_returns_the_picture(self):
        cog = C.ChatCog(SimpleNamespace(get_guild=lambda gid: self.guild))
        reply = {"candidates": [{"content": {"role": "model", "parts": [
            {"functionCall": {"name": "make_formation_graphic", "args": {"formation": "4231"}}}]}}]}
        cog._call_gemini = AsyncMock(return_value=(200, reply))
        with patch("cogs.sessions.available_players", return_value=(None, {})):
            status, out = await cog._generate_reply({"contents": []}, {"club_id": 1, "name": "MADBOYS FC"},
                                                    "m", "10", None, {}, {})
        self.assertEqual(status, 200)
        self.assertIsInstance(out, C.FeatureReply)
        self.assertTrue(out.screen[1].startswith(b"\x89PNG"))

    def test_question_limit(self):
        cog = C.ChatCog(SimpleNamespace())
        t = 1_800_000_000
        self.assertIsNone(cog.allowed(1, t))
        self.assertIn("s before", cog.allowed(1, t + 2))
        self.assertIsNone(cog.allowed(2, t + 2))                           # other people unaffected
        with patch.object(C, "DAILY_LIMIT", 2):
            self.assertIsNone(cog.allowed(1, t + 60))
            self.assertIn("for today", cog.allowed(1, t + 120))
            self.assertIsNone(cog.allowed(1, t + 86400))


    def test_failed_answer_gives_question_back(self):
        cog = C.ChatCog(SimpleNamespace())
        t = 1_800_000_000
        with patch.object(C, "DAILY_LIMIT", 1):
            self.assertIsNone(cog.allowed(1, t))
            cog.refund(1, t)                                                # Gemini was down
            self.assertIsNone(cog.allowed(1, t + 1))                        # no cooldown, limit not used
            self.assertIn("for today", cog.allowed(1, t + 60))
        self.assertTrue({C.AI_BUSY, C.AI_DOWN, C.AI_ERROR} <= C.AI_FAILURES)

class ToolDeclarationTests(GraphicsBase):
    def test_no_empty_parameter_objects(self):
        """Gemini rejects an OBJECT with no properties, which would break every chat question."""
        def walk(node):
            if isinstance(node, dict):
                if node.get("type") == "OBJECT":
                    self.assertTrue(node.get("properties"), node)
                for v in node.values():
                    walk(v)
            elif isinstance(node, list):
                for v in node:
                    walk(v)
        walk(C.TOOL_DECLARATIONS)


class TonightPoolTests(GraphicsBase):
    def test_tonights_players_come_first(self):
        import time
        with connect() as conn:   # Engine and Wing only played weeks ago
            conn.execute("UPDATE matches SET ts=?", (int(time.time()) - 20 * 86400,))
            conn.execute("INSERT INTO matches (club_id,match_id,match_type,ts,our_goals,opp_goals,opp_name,result,stored_at) "
                         "SELECT club_id,'tonight',match_type,?,1,0,'X','W','x' FROM matches LIMIT 1", (int(time.time()) - 3600,))
            conn.execute("INSERT INTO match_players (club_id,match_id,persona_id,name,pos) SELECT club_id,'tonight',persona_id,name,pos "
                         "FROM match_players WHERE match_id='m1' AND name NOT IN ('Engine','Wing')")
        with patch("cogs.sessions.available_players", return_value=(None, {})):
            plan = G.plan_formation(self.guild, "MADBOYS FC", "4-2-3-1", [])
        picked = {v for v in plan.values() if v}
        self.assertEqual(len(picked), 5)
        self.assertNotIn("104", picked)   # Engine
        self.assertNotIn("106", picked)   # Wing
