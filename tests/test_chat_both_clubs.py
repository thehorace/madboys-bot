"""Chat lookups cover both clubs by default, and the squad improvement lookup."""
import time

from clubs import monitored_clubs
from cogs import chat as C
from config import CLUB_ID
from db import connect
from tests.test_squad_features import Base


class BothClubsTests(Base):
    def setUp(self):
        super().setUp()
        self.other = next(c["club_id"] for c in monitored_clubs() if c["club_id"] != CLUB_ID)
        now = int(time.time())
        self.game(now - 3600, "W", [("Fauz", {"g": 2, "r": 8.0, "pos": "forward"})], gf=3, ga=0)
        self.game(now - 1800, "L", [("fauz", {"g": 1, "r": 7.0, "pos": "forward"})], gf=1, ga=2,
                  club=self.other, opp="Pickle Rick FC")

    def test_default_is_every_club(self):
        ids = C.lookup_clubs(None, CLUB_ID)
        self.assertEqual(sorted(ids), sorted(c["club_id"] for c in monitored_clubs()))
        r = C.tool_player_stats(ids, "FAUZ")
        self.assertEqual((r["games"], r["goals"], r["wins"], r["losses"]), (2, 3, 1, 1))
        self.assertEqual(len(C.tool_recent_results(ids)["matches"]), 2)
        self.assertEqual(C.tool_head_to_head(ids, "pickle")["losses"], 1)
        self.assertEqual(C.tool_leaderboard(ids, "goals")["ranking"][0]["value"], 3)
        self.assertEqual(len(C.tool_list_players(ids)["players"]), 1)          # Fauz/fauz = one person

    def test_named_club_narrows_it(self):
        name = next(c["name"] for c in monitored_clubs() if c["club_id"] == self.other)
        ids = C.lookup_clubs(name.lower(), CLUB_ID)
        self.assertEqual(ids, [self.other])
        self.assertEqual(C.tool_player_stats(ids[0], "fauz")["games"], 1)
        self.assertIn("club", C.tool_match_details(C.lookup_clubs(None, CLUB_ID)))


class ImprovementTests(Base):
    def test_strengths_and_work_on_by_role(self):
        now = int(time.time())
        for i in range(6):
            self.game(now - (i + 1) * 3600, "W", [("Sniper", {"pos": "forward", "g": 2, "r": 8.0}),
                                                   ("Miss", {"pos": "forward", "g": 0, "r": 6.2}),
                                                   ("Rock", {"pos": "defender", "r": 7.0})])
        with connect() as conn:
            conn.execute("UPDATE match_players SET shots=4 WHERE name IN ('Sniper','Miss')")
        out = C.tool_squad_improvement(C.lookup_clubs(None, CLUB_ID), days=30)
        by = {p["player"]: p for p in out["players"]}
        self.assertTrue(any("goals per game" in s for s in by["Sniper"]["strengths"]))
        self.assertTrue(any("goals per game" in s for s in by["Miss"]["work_on"]))
        self.assertEqual(by["Rock"]["work_on"], [])          # only defender: nobody to compare with
        self.assertIn("get_squad_improvement", C.TOOLS)
