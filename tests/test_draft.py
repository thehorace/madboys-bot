"""Captains' draft: snake order, picking rules, timer auto-pick, results and the Discord flow."""
import random
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

import draft as D
from tests.test_squad_features import Base


def lobby(n=6):
    pool = [str(100 + i) for i in range(n)]
    return D.new_state("100", pool, {p: f"P{p}" for p in pool}, {p: "✅" for p in pool})


class DraftLogicTests(Base):
    async def test_snake_order(self):
        self.assertEqual([D.team_for_pick(i, 0) for i in range(8)], [0, 1, 1, 0, 0, 1, 1, 0])
        self.assertEqual([D.team_for_pick(i, 1) for i in range(4)], [1, 0, 0, 1])

    async def test_lobby_rules(self):
        s = lobby(3)
        self.assertEqual(D.add_players(s, {"101": "dup", "guest:sam": "Sam"}, "👤"), ["guest:sam"])
        D.set_captains(s, ["guest:sam", "100", "101"])
        self.assertEqual(s["captains"], ["100", "101"])                 # guests can't captain
        self.assertIsNone(D.can_start(s))                               # 102 + guest left to pick
        D.remove_players(s, ["guest:sam"])
        self.assertIn("2 players", D.can_start(s))
        D.add_players(s, {"103": "P103"})
        self.assertIsNone(D.can_start(s))
        D.remove_players(s, ["101"])
        self.assertEqual(s["captains"], ["100"])
        D.random_captains(s, random.Random(1))
        self.assertTrue(set(s["captains"]) <= {"100", "102", "103"})
        full = lobby(25)
        self.assertEqual(D.add_players(full, {"999": "x"}), [])         # 25 max (menu limit)

    async def test_full_draft_with_last_pick_automatic(self):
        s = lobby(6)
        D.set_captains(s, ["100", "101"])
        D.start(s, now=1000, rng=SimpleNamespace(randint=lambda a, b: 1))
        self.assertEqual(s["first"], 1)
        self.assertEqual(D.on_the_clock(s), "101")
        self.assertEqual(s["deadline"], 1000 + D.PICK_SECONDS)
        with self.assertRaises(ValueError):
            D.pick(s, "100")                                            # a captain isn't available
        self.assertFalse(D.pick(s, "102", now=1010))
        self.assertEqual(D.on_the_clock(s), "100")                      # snake: other captain twice
        self.assertFalse(D.pick(s, "103", now=1020))
        self.assertEqual(D.on_the_clock(s), "100")
        self.assertTrue(D.pick(s, "104", now=1030))                     # 105 is the only one left: goes in
        self.assertEqual(s["phase"], "done")
        self.assertIsNone(D.on_the_clock(s))
        self.assertEqual(D.teams(s), [[(0, "100"), (2, "103"), (3, "104")], [(0, "101"), (1, "102"), (4, "105")]])

    async def test_auto_pick_and_awards_use_recent_form(self):
        now = int(time.time())
        with __import__("db").connect() as conn:
            for did, ea in (("102", "Star"), ("103", "Mid"), ("104", "Gem")):
                conn.execute("INSERT INTO ea_links VALUES ('10', ?, ?, 'x', 'now')", (did, ea))
        self.game(now - 3600, "W", [("Star", {"r": 9.0}), ("Mid", {"r": 6.0}), ("Gem", {"r": 8.5})])
        info = D.player_info("10", ["102", "103", "104", "105", "guest:sam"])
        self.assertEqual(info["102"]["rating"], 9.0)
        self.assertNotIn("guest:sam", info)
        self.assertEqual(D.describe("guest:sam", info), "Guest")
        s = lobby(6)
        D.set_captains(s, ["100", "101"])
        D.start(s, rng=SimpleNamespace(randint=lambda a, b: 0))
        self.assertEqual(D.best_available(s, info), "102")
        D.pick(s, "103")                       # 6.0 first: a reach
        D.pick(s, "102")
        D.pick(s, "105", auto=True)            # unknown; 104 is left and goes in automatically
        res = D.awards(s, info)
        self.assertEqual(s["picks"], ["103", "102", "105", "104"])
        self.assertEqual(res["steal"], "104")  # 2nd best rating, taken 4th
        self.assertEqual(res["last"], "104")
        facts = D.grades_facts(s, info)
        self.assertIn("auto-picked", facts)
        self.assertIn("pick #1: P103 (6.0 avg", facts)
        png = D.render_card(s, info)
        self.assertTrue(png.startswith(b"\x89PNG"))

    async def test_storage_active_and_overdue(self):
        s = lobby(4)
        draft_id = D.create("10", "5", "100", s)
        D.set_message(draft_id, 777)
        self.assertEqual(D.active("10")["id"], draft_id)
        d = D.by_message(777)
        D.set_captains(d["state"], ["100", "101"])
        D.start(d["state"], now=time.time() - 500)
        D.save(d)
        self.assertEqual([x["id"] for x in D.overdue()], [draft_id])
        d["state"]["phase"] = "cancelled"
        D.save(d)
        self.assertIsNone(D.active("10"))
        self.assertEqual(D.overdue(), [])


def interaction(user_id, message_id=777):
    i = MagicMock()
    i.user = SimpleNamespace(id=int(user_id), display_name="u", guild_permissions=None, roles=[])
    i.message = SimpleNamespace(id=message_id)
    i.response.send_message = AsyncMock()
    i.response.edit_message = AsyncMock()
    i.followup.send = AsyncMock()
    return i


class DraftFlowTests(Base):
    def setUp(self):
        super().setUp()
        from cogs.draft import DraftCog
        self.cog = object.__new__(DraftCog)
        self.cog.locks = {}
        self.channel = SimpleNamespace(send=AsyncMock(), get_partial_message=lambda m: SimpleNamespace(edit=AsyncMock()))
        self.cog.bot = SimpleNamespace(get_channel=lambda c: self.channel, get_cog=lambda n: None)
        s = lobby(5)
        D.set_captains(s, ["100", "101"])
        self.draft_id = D.create("10", "5", "100", s)
        D.set_message(self.draft_id, 777)

    async def test_only_the_captain_on_the_clock_can_pick(self):
        d = D.get(self.draft_id)
        start = interaction("100")
        with patch.object(D.random, "randint", return_value=0):
            await self.cog.begin(start, d)
        self.assertIn("picks first", start.followup.send.await_args.args[0])
        wrong = interaction("101")
        await self.cog.make_pick(wrong, "102")
        self.assertIn("Not your pick", wrong.response.send_message.await_args.args[0])
        right = interaction("100")
        await self.cog.make_pick(right, "102")
        board = right.response.edit_message.await_args.kwargs["embed"]
        self.assertIn("Pick #2", board.title)
        # 101 picks next and that leaves one player: draft ends, results posted with the card
        last = interaction("101")
        await self.cog.make_pick(last, None)
        self.assertIn("Done", last.response.edit_message.await_args.kwargs["embed"].title)
        self.assertEqual(D.get(self.draft_id)["state"]["phase"], "done")
        calls = [c.kwargs for c in self.channel.send.await_args_list]
        results = next(c for c in calls if "file" in c)
        self.assertEqual(results["file"].filename, "draft.png")
        self.assertEqual(results["embed"].title, "📋 Draft results")
        lineups = calls[-1]
        self.assertEqual([f.filename for f in lineups["files"]], ["team-1.png", "team-2.png"])

    async def test_timer_auto_picks_when_time_runs_out(self):
        d = D.get(self.draft_id)
        D.start(d["state"], now=time.time() - 200, rng=SimpleNamespace(randint=lambda a, b: 0))
        D.save(d)
        await self.cog.timer.coro(self.cog)
        s = D.get(self.draft_id)["state"]
        self.assertEqual(len(s["picks"]), 1)
        self.assertEqual(s["auto"], s["picks"])
        self.assertGreater(s["deadline"], time.time())

    async def test_lobby_embed_and_board_menu(self):
        from cogs.draft import BoardView, board_embed, lobby_embed
        d = D.get(self.draft_id)
        e = lobby_embed(d)
        self.assertIn("P100 vs P101", e.fields[1].value)
        D.start(d["state"], rng=SimpleNamespace(randint=lambda a, b: 1))
        view = BoardView(d, {})
        self.assertEqual([o.value for o in view.pick_menu.options], ["102", "103", "104"])
        self.assertIn("<@101>", board_embed(d, {}).description)
        self.assertIsInstance(view.pick_menu, discord.ui.Select)

    async def test_double_start_does_not_reflip_and_turn_change_pings(self):
        d = D.get(self.draft_id)
        first, second = interaction("100"), interaction("101")
        with patch.object(D.random, "randint", return_value=0):
            await self.cog.begin(first, d)
        with patch.object(D.random, "randint", return_value=1):
            await self.cog.begin(second, d)                          # pressed a moment later with a stale copy
        self.assertIn("already started", second.response.send_message.await_args.args[0])
        self.assertEqual(D.get(self.draft_id)["state"]["first"], 0)
        await self.cog.make_pick(interaction("100"), "102")
        ping = self.channel.send.await_args
        self.assertIn("<@101> you're on the clock", ping.args[0])
        self.assertEqual(ping.kwargs["delete_after"], D.PICK_SECONDS)

    async def test_lobby_edits_never_overwrite_each_other(self):
        import asyncio
        await asyncio.gather(*(self.cog.edit_lobby(self.draft_id, lambda s, i=i: D.add_players(s, {f"9{i}": "x"}))
                               for i in range(5)))
        self.assertEqual(len(D.get(self.draft_id)["state"]["pool"]), 10)
        d = D.get(self.draft_id)
        D.start(d["state"])
        D.save(d)
        self.assertIsNone(await self.cog.edit_lobby(self.draft_id, D.random_captains))

    async def test_deleted_lobby_lets_a_new_draft_start(self):
        async def gone(_):
            raise discord.NotFound(SimpleNamespace(status=404, reason="x"), "gone")
        self.channel.fetch_message = gone
        self.assertFalse(await self.cog._message_exists(D.get(self.draft_id)))
        self.channel.fetch_message = AsyncMock()
        self.assertTrue(await self.cog._message_exists(D.get(self.draft_id)))
