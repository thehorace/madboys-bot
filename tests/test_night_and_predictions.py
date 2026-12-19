"""End-of-night awards, predictions, draft lineups and the permission check."""
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

import night_awards as N
import predictions as P
from config import CLUB_ID
from db import connect
from tests.test_squad_features import Base


def add_session(starts, guild="10", players=None, match_ids=None, ended=True):
    with connect() as conn:
        sid = conn.execute("INSERT INTO sessions (guild_id,channel_id,message_id,starts_at,created_by) "
                           "VALUES (?,'1','99',?,'1')", (guild, starts)).lastrowid
        if ended:
            conn.execute("INSERT INTO session_history (session_id,guild_id,ended_at,outcome,match_ids,rsvps,players) "
                         "VALUES (?,?,?,'completed',?,'[]',?)",
                         (sid, guild, starts + 7200, json.dumps(match_ids or []), json.dumps(players or [])))
    return sid


class NightAwardsTests(Base):
    async def test_queue_only_while_a_session_is_on(self):
        now = int(time.time())
        self.assertFalse(N.in_session("10"))
        sid = add_session(now - 600, ended=False)
        self.assertTrue(N.in_session("10"))
        with connect() as conn:
            conn.execute("UPDATE sessions SET starts_at=? WHERE id=?", (now + 600, sid))
        self.assertFalse(N.in_session("10"))                            # not kicked off yet

    async def test_take_empties_and_drops_stale(self):
        N.queue("10", "badge", ["a", "b"])
        N.queue("10", "record", ["r"])
        with connect() as conn:
            conn.execute("INSERT INTO night_awards_queue (guild_id,kind,line,created_at) VALUES ('10','badge','old',?)",
                         (int(time.time()) - 90000,))
        self.assertEqual(N.take("10"), {"badge": ["a", "b"], "record": ["r"]})
        self.assertEqual(N.take("10"), {})

    async def test_badges_wait_for_the_end_of_the_night(self):
        from cogs.badges import BadgesCog
        cog = object.__new__(BadgesCog)
        cog._lock = __import__("asyncio").Lock()
        cog.apply_nickname = AsyncMock()
        channel = SimpleNamespace(send=AsyncMock())
        cog._channel = AsyncMock(return_value=channel)
        guild = SimpleNamespace(id=10, get_member=lambda i: None)
        pm = SimpleNamespace(players=[SimpleNamespace(name="Fauz")], ts=time.time())
        with patch("cogs.badges.find_discord_id_by_ea_name", return_value="42"), \
                patch("cogs.badges.B.refresh", return_value=([("hat_trick", {"earned_at": time.time(), "count": 1,
                                                                            "detail": "3 goals"})], False)), \
                patch("night_awards.in_session", return_value=True):
            await cog.after_matches(guild, [pm])
        channel.send.assert_not_awaited()
        self.assertIn("<@42>", N.take("10")["badge"][0])

    async def test_on_fire_and_rivalries(self):
        now = int(time.time())
        for i in range(10):
            self.game(now - (30 + i) * 3600, "L", [("Hot", {"r": 6.5})], opp="Honmono FC")
        for i in range(5):
            self.game(now - (i + 1) * 3600, "W", [("Hot", {"r": 9.0})], opp="Honmono FC" if i < 2 else "New FC")
        self.assertEqual(len(N.on_fire(["hot"], [CLUB_ID])), 1)
        self.assertEqual(N.on_fire(["Someone"], [CLUB_ID]), [])          # only tonight's players
        rows = [{"opp_name": "Honmono FC"}, {"opp_name": "honmono fc"}, {"opp_name": "New FC"}]
        lines = N.rivalries(rows, [CLUB_ID])
        self.assertEqual(len(lines), 2)                                    # both met 3+ times, most-met first
        self.assertIn("met 12 times: 2W 0D 10L (2 tonight)", lines[0])
        self.assertIn("New FC** — met 3 times", lines[1])
        self.assertIsNone(N.build_embed({}, [], [], []))
        e = N.build_embed({"badge": ["x"]}, ["fire"], lines, ["pred"])
        self.assertEqual([f.name for f in e.fields], ["🏅 Badges", "🔥 On fire", "⚔️ Rivalries", "🔮 Predictions"])


class PredictionTests(Base):
    def round(self, closes_in=600):
        kickoff = int(time.time()) + closes_in
        sid = add_session(kickoff, ended=False)
        P.create_round(sid, "10", "5", kickoff, {"42": "Fauz", "43": "Ali"})
        return P.get_round(sid)

    async def test_picks_lock_at_kick_off_and_check_answers(self):
        rnd = self.round()
        P.pick(rnd, "1", "scorer", "42")
        P.pick(rnd, "1", "scorer", "43")                                  # change of mind
        P.pick(rnd, "1", "wins", "10+")
        self.assertEqual(P.picks(rnd["session_id"]), {"1": {"scorer": "43", "wins": "10+"}})
        with self.assertRaises(ValueError):
            P.pick(rnd, "1", "potd", "99")                                # not on the sheet
        with self.assertRaises(ValueError):
            P.pick(rnd, "1", "wins", "12")
        with self.assertRaises(ValueError):
            P.pick(rnd, "1", "scorer", "42", now=rnd["closes_at"])       # kick-off

    async def test_stale_menu_obeys_updated_roster_kickoff_and_cancel(self):
        rnd = self.round()
        sid = rnd["session_id"]
        P.update_round(sid, players={"43": "Ali"})
        with self.assertRaises(ValueError):
            P.pick(rnd, "1", "scorer", "42")
        with connect() as conn:
            conn.execute("UPDATE sessions SET starts_at=? WHERE id=?", (rnd["closes_at"] + 600, sid))
        P.pick(rnd, "1", "wins", "3", now=rnd["closes_at"])
        with connect() as conn:
            conn.execute("UPDATE sessions SET cancelled=1 WHERE id=?", (sid,))
        with self.assertRaises(ValueError):
            P.pick(rnd, "1", "wins", "4", now=rnd["closes_at"])
        self.assertEqual(P.picks(sid), {"1": {"wins": "3"}})

    async def test_prediction_post_failure_can_retry(self):
        from cogs.predictions import PredictionsCog

        sid = add_session(int(time.time()) + 3000, ended=False)
        error = discord.HTTPException(SimpleNamespace(status=500, reason="Server error"), "try again")
        channel = SimpleNamespace(send=AsyncMock(side_effect=[error, SimpleNamespace(id=777)]))
        guild = SimpleNamespace(id=10, get_channel=lambda _: channel)
        cog = object.__new__(PredictionsCog)
        cog.bot = SimpleNamespace(get_guild=lambda _: guild)
        with patch("cogs.operations.report_health", new=AsyncMock()):
            await cog.open_round(P.sessions_to_open()[0])
            self.assertIsNone(P.get_round(sid)["message_id"])
            await cog.open_round(P.sessions_to_open()[0])
        self.assertEqual(P.get_round(sid)["message_id"], "777")
        self.assertEqual(P.sessions_to_open(), [])
        self.assertEqual(channel.send.await_count, 2)

    async def test_scoring_and_monthly_table(self):
        rnd = self.round()
        sid = rnd["session_id"]
        P.pick(rnd, "1", "scorer", "42"); P.pick(rnd, "1", "potd", "42"); P.pick(rnd, "1", "wins", "3")
        P.pick(rnd, "2", "scorer", "43"); P.pick(rnd, "2", "wins", "5")
        P.pick(rnd, "3", "wins", "0")
        record = {"players": json.dumps([{"name": "Fauz", "goals": 3, "discord_ids": []},
                                         {"name": "fauz", "goals": 1}, {"name": "Ali", "goals": 2}])}
        rows = [{"result": "W"}] * 4 + [{"result": "L"}]
        actual = P.actual_from(record, rows, {"42": "Fauz", "43": "Ali"}, None, "Fauz")
        self.assertEqual((actual["scorers"], actual["top_goals"], actual["potd"], actual["wins"]), (["42"], 4, "42", 4))
        scored = P.score(sid, actual)
        self.assertEqual([(d, p) for d, p, _ in scored], [("1", 7), ("2", 1), ("3", 0)])   # 3+3+1 · close · nothing
        lines = P.result_lines(sid)
        self.assertIn("<@1> **7 pts**", lines[0])
        self.assertIn("3 predicted · Answers: top scorer Fauz (4) · POTD Fauz · 4 wins", lines[-1])
        table = P.leaderboard("10", 0)
        self.assertEqual(table[0], ("1", 7, 1))

    async def test_post_an_hour_before_with_everyone_and_lock_at_kick_off(self):
        from cogs.predictions import PredictionsCog, PredictionView
        sid = add_session(int(time.time()) + 3000, ended=False)
        with connect() as conn:
            conn.execute("INSERT INTO session_rsvps (session_id,discord_id,status,updated_at) VALUES (?, '42', 'yes', 'x')", (sid,))
        member = SimpleNamespace(display_name="Fauz", bot=False)
        channel = SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(id=777)),
                                  get_partial_message=lambda m: SimpleNamespace(edit=AsyncMock()))
        guild = SimpleNamespace(id=10, get_member=lambda i: member if i == 42 else None, get_channel=lambda c: channel)
        cog = object.__new__(PredictionsCog)
        cog.bot = SimpleNamespace(get_guild=lambda g: guild, get_cog=lambda n: None)
        self.assertEqual([s["id"] for s in P.sessions_to_open()], [sid])
        await cog.open_round(P.sessions_to_open()[0])
        kw = channel.send.await_args.kwargs
        self.assertTrue(channel.send.await_args.args[0].startswith("@everyone"))
        self.assertTrue(kw["allowed_mentions"].everyone)
        self.assertEqual([o.value for o in kw["view"].scorer.options], ["42"])
        self.assertEqual(P.sessions_to_open(), [])                          # once only
        rnd = P.get_round(sid)
        self.assertEqual(rnd["message_id"], "777")
        rnd["closes_at"] = int(time.time()) - 1
        await cog.refresh(rnd)
        self.assertEqual(P.get_round(sid)["closed"], 1)
        self.assertIsInstance(PredictionView(rnd).wins, discord.ui.Select)


    async def test_menu_lists_sheet_first_then_rest_of_squad(self):
        from cogs.predictions import attendance
        sid = add_session(int(time.time()) + 3000, ended=False)
        with connect() as conn:
            conn.execute("INSERT INTO session_rsvps (session_id,discord_id,status,updated_at) VALUES (?, '42', 'yes', 'x')", (sid,))
            conn.execute("INSERT INTO session_rsvps (session_id,discord_id,status,updated_at) VALUES (?, '45', 'no', 'x')", (sid,))
        names = {42: "Fauz", 43: "Zed", 44: "Ali", 45: "Out"}
        guild = SimpleNamespace(id=10, get_member=lambda i: SimpleNamespace(display_name=names[i], bot=False)
                                if i in names else None)
        with patch("cogs.link.get_all_links", return_value={"43": "zed", "44": "ali", "45": "out", "42": "fauz"}):
            self.assertEqual(attendance(sid, guild), {"42": "Fauz", "44": "Ali", "43": "Zed"})

    async def test_predictions_go_to_general(self):
        from cogs.predictions import predictions_channel_id
        general = SimpleNamespace(id=55, name="general")
        guild = SimpleNamespace(id=10, text_channels=[SimpleNamespace(id=54, name="announcements"), general],
                                get_channel=lambda c: None)
        self.assertEqual(predictions_channel_id(guild), "55")

    async def test_results_post_shows_everyones_picks_and_closest(self):
        from cogs.predictions import results_embed
        rnd = self.round()
        sid = rnd["session_id"]
        P.pick(rnd, "1", "scorer", "42"); P.pick(rnd, "1", "wins", "2")
        P.pick(rnd, "2", "potd", "43"); P.pick(rnd, "2", "wins", "6")
        P.pick(rnd, "3", "wins", "7")
        record = {"players": json.dumps([{"name": "Fauz", "goals": 3}, {"name": "Ali", "goals": 1}])}
        actual = P.actual_from(record, [{"result": "W"}] * 4, {"42": "Fauz", "43": "Ali"}, "43", "Ali")
        P.score(sid, actual)
        b = P.breakdown(sid)
        self.assertEqual((b["scorer_right"], b["potd_right"], b["wins_exact"]), (["1"], ["2"], []))
        self.assertEqual((b["wins_closest"], b["wins_closest_off"]), (["1", "2"], 2))
        e = results_embed(b)
        text = "\n".join(f.value for f in e.fields)
        self.assertIn("Wins closest: <@1>, <@2> (off by 2)", text)
        self.assertIn("<@3> **0 pts** — ✅ 7 (off by 3)", text)
        self.assertIn("⚽ Fauz ✅", text)

    async def test_chat_lookup_hides_others_until_kick_off(self):
        rnd = self.round()
        P.pick(rnd, "1", "scorer", "42"); P.pick(rnd, "2", "wins", "3")
        out = P.chat_lookup("10", "1")
        self.assertEqual(out["status"], "open")
        self.assertEqual(out["asker_picks"], {"⚽ Top scorer tonight": "Fauz"})
        self.assertNotIn("everyone_picks", out)
        none = P.chat_lookup("10", "9")
        self.assertIn("hasn't made any picks", none["asker_picks"])
        later = P.chat_lookup("10", "9", now=rnd["closes_at"] + 1)
        self.assertEqual(later["status"], "locked")
        self.assertEqual(later["everyone_picks"]["<@2>"], {"✅ How many wins tonight?": "3"})
        self.assertEqual(P.chat_lookup("99", "1")["status"], "none")


    async def test_chat_answers_my_predictions(self):
        import cogs.chat as C
        rnd = self.round()
        P.pick(rnd, "7", "potd", "43")
        cog = C.ChatCog(SimpleNamespace(get_guild=lambda g: None))
        call = {"candidates": [{"content": {"role": "model", "parts": [
            {"functionCall": {"name": "get_predictions", "args": {}}}]}}]}
        text = {"candidates": [{"content": {"role": "model", "parts": [{"text": "You went Ali for POTD."}]}}]}
        cog._call_gemini = AsyncMock(side_effect=[(200, call), (200, text)])
        status, out = await cog._generate_reply({"contents": []}, {"club_id": CLUB_ID, "name": "MADBOYS FC"},
                                                "m", "10", None, {}, {}, asker_id="7")
        self.assertEqual((status, out), (200, "You went Ali for POTD."))
        sent = cog._call_gemini.await_args_list[1].args[0]["contents"][-1]["parts"][0]["functionResponse"]
        self.assertEqual(sent["response"]["asker_picks"], {"🌟 Player of the Day": "Ali"})


class SessionEndAwardsTests(Base):
    async def test_one_awards_post_with_predictions(self):
        from cogs import session_reports as R
        now = int(time.time())
        a = self.game(now - 7000, "W", [("Fauz", {"g": 2})], gf=3, ga=0, opp="Rivals")
        sid = add_session(now - 8000, players=[{"name": "Fauz", "club_id": CLUB_ID, "games": 1, "goals": 2}],
                          match_ids=[a])
        N.queue("10", "milestone", ["**Fauz** · **100 career goals**"])
        channel = SimpleNamespace(send=AsyncMock())
        guild = SimpleNamespace(id=10)
        preds = SimpleNamespace(post_results=AsyncMock())
        cog = object.__new__(R.SessionReportsCog)
        cog.bot = SimpleNamespace(get_cog=lambda n: preds if n == "PredictionsCog" else None)
        record = R.history("10", sid)[0]
        await cog.post_night_awards(guild, channel, record)
        await cog.post_night_awards(guild, channel, record)                 # once per session
        channel.send.assert_awaited_once()
        names = [f.name for f in channel.send.await_args.kwargs["embed"].fields]
        self.assertEqual(names, ["🎉 Milestones"])                          # predictions get their own post
        preds.post_results.assert_awaited_once()


class DraftLineupAndBotCheckTests(Base):
    async def test_draft_team_on_a_pitch(self):
        import draft as D
        s = D.new_state("1", ["1", "2", "3", "guest:sam"], {"1": "Cap1", "2": "Cap2", "3": "Ali", "guest:sam": "Sam"}, {})
        D.set_captains(s, ["1", "2"])
        D.start(s, rng=SimpleNamespace(randint=lambda a, b: 0))
        D.pick(s, "3")                                                      # guest goes to team 2 automatically
        with patch("cogs.lineup.get_all_prefs", return_value={"1": ["ST"], "3": ["GK"]}), \
                patch("position_history.get_all_recent", return_value={}):
            team1 = D.team_lineup("10", s, 0, "MADBOYS FC")
            team2 = D.team_lineup("10", s, 1, "MADBOYS FC")
        self.assertEqual(team1["ST"], "Cap1")
        self.assertEqual(team1["GK"], "Ali")
        self.assertIn("Sam", team2.values())
        self.assertEqual(sum(1 for v in team1.values() if v), 2)            # the rest are AI

    async def test_permission_report_lists_whats_missing(self):
        from cogs.operations import permission_report
        good = SimpleNamespace(view_channel=True, send_messages=True, embed_links=True, attach_files=True,
                               read_message_history=True, mention_everyone=True)
        bad = SimpleNamespace(**{**vars(good), "read_message_history": False, "mention_everyone": False})
        chans = {5: SimpleNamespace(id=5, name="general", permissions_for=lambda me: good),
                 6: SimpleNamespace(id=6, name="announcements", permissions_for=lambda me: bad)}
        guild = SimpleNamespace(id=10, me=object(), text_channels=[], get_channel=lambda c: chans.get(c))
        bot = SimpleNamespace(get_cog=lambda n: None)
        with patch("cogs.sessions.session_settings", return_value={"channel_id": "5", "final_channel_id": "6"}), \
                patch("cogs.session_reports.report_settings", return_value={"channel": "6"}):
            report = permission_report(bot, guild)
        self.assertEqual(report[0][2], [])
        self.assertEqual(report[1][2], ["Read Message History", "Mention @everyone"])
        self.assertEqual((report[2][0], report[2][1].name, report[2][2]), ("Predictions", "general", []))
        self.assertEqual(report[3][2], ["Read Message History"])
