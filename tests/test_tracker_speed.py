"""Tracker speed/reliability with several clubs: parallel fetch, milestones last, failing-club cut-off."""
import asyncio
import sqlite3
import time
import unittest
from unittest.mock import AsyncMock, patch

import clubs
import db
import ea_client
import discord
import match_data as md
from cogs import matchday
from config import CLUB_ID
import tests.test_multi_club as TMC


class TrackerSpeedTests(TMC.MultiClubTests):
    async def test_clubs_are_fetched_at_the_same_time(self):
        self.seed()

        async def slow(cid, **kw):
            await asyncio.sleep(0.2)
            return []
        self.tracker.ea.get_recent_matches_multi.side_effect = slow
        t0 = time.perf_counter()
        await self.tracker.poll_once()
        self.assertLess(time.perf_counter() - t0, 0.35)   # one wait, not one per club
        self.assertTrue(self.tracker.last_poll_ok)

    async def test_ready_club_posts_while_other_club_is_waiting(self):
        self.seed()
        release_slow_club = asyncio.Event()
        fast_result_posted = asyncio.Event()
        now = int(time.time())

        async def fetch(cid, **kwargs):
            if cid == self.secondary["club_id"]:
                await release_slow_club.wait()
                return []
            return [self.raw(self.primary, "fast", now - 15)]

        async def send(**kwargs):
            fast_result_posted.set()

        self.tracker.ea.get_recent_matches_multi.side_effect = fetch
        self.channel.send.side_effect = send
        poll = asyncio.create_task(self.tracker.poll_once())
        try:
            await asyncio.wait_for(fast_result_posted.wait(), timeout=2)
            self.assertFalse(poll.done())
            self.reports.after_poll.assert_not_awaited()
            self.tracker.check_milestones.assert_not_awaited()
        finally:
            release_slow_club.set()
            self.assertEqual(await poll, 1)

        timing = self.tracker.club_status[self.primary["club_id"]]["last_result_timing"]
        self.assertGreaterEqual(timing["ea_wait"], 15)
        self.assertGreaterEqual(timing["processing"], 0)
        self.assertGreaterEqual(timing["discord"], 0)
        self.reports.after_poll.assert_awaited_once()

    async def test_results_do_not_start_squad_motm_votes(self):
        from types import SimpleNamespace
        self.seed()
        voting=SimpleNamespace(open_poll=AsyncMock())
        self.bot.get_cog=lambda name:voting if name=='MotmCog' else self.reports if name=='SessionReportsCog' else None
        self.tracker.ea.get_recent_matches_multi.side_effect=lambda cid,**kw:[self.raw(clubs.club_for(cid),'new',200)]
        await self.tracker.poll_once()
        voting.open_poll.assert_not_awaited()
        self.assertEqual(self.channel.send.await_count,2)

    async def test_milestones_run_after_every_club_has_posted(self):
        self.seed()
        order = []
        self.channel.send.side_effect = lambda **kw: order.append("post") or self.channel
        self.tracker.check_milestones.side_effect = lambda *a, **kw: order.append("milestones")
        self.tracker.ea.get_recent_matches_multi.side_effect = \
            lambda cid, **kw: [self.raw(clubs.club_for(cid), "m", 200)]
        await self.tracker.poll_once()
        self.assertEqual(order, ["post", "post", "milestones", "milestones"])
        # each milestone check still sees only its own club's games
        for call, club in zip(self.tracker.check_milestones.call_args_list, clubs.monitored_clubs()):
            self.assertEqual({m.club_id for m in call.kwargs["matches"]}, {club["club_id"]})

    async def test_a_club_failing_for_hours_stops_blocking_session_summaries(self):
        self.seed()
        health = AsyncMock()

        async def fetch(cid, **kw):
            if cid != CLUB_ID:
                raise RuntimeError("bad club id")
            return []
        self.tracker.ea.get_recent_matches_multi.side_effect = fetch
        with patch.object(matchday, "report_health", health):
            await self.tracker.poll_once()
            self.assertFalse(self.tracker.last_poll_ok)          # short failure: summaries wait
            self.reports.after_poll.assert_not_awaited()
            state = self.tracker.club_status[self.secondary["club_id"]]
            state["failing_since"] -= matchday.STALE_CLUB_SECONDS + 1
            await self.tracker.poll_once()
            self.assertTrue(self.tracker.last_poll_ok)           # hours later: stop waiting
            self.reports.after_poll.assert_awaited_once()
            self.assertIn("Club tracking", health.await_args.args[2])
            self.assertIsNotNone(health.await_args.args[3])      # alert raised once
            alerts = health.await_count
            await self.tracker.poll_once()
            self.assertEqual(health.await_count, alerts)         # ...and not repeated every poll
            self.tracker.ea.get_recent_matches_multi.side_effect = lambda cid, **kw: []
            await self.tracker.poll_once()
            self.assertIsNone(health.await_args.args[3] if len(health.await_args.args) > 3 else None)

    async def test_every_club_failing_never_counts_as_a_good_check(self):
        self.seed()
        self.tracker.ea.get_recent_matches_multi.side_effect = RuntimeError("relay down")
        with patch.object(matchday, "report_health", AsyncMock()):
            for state in [None, None]:
                await self.tracker.poll_once()
                for s in self.tracker.club_status.values():
                    s["failing_since"] = (s.get("failing_since") or time.time()) - matchday.STALE_CLUB_SECONDS - 1
            await self.tracker.poll_once()
        self.assertFalse(self.tracker.last_poll_ok)
        self.reports.after_poll.assert_not_awaited()

    async def test_both_clubs_partial_eventually_allow_recaps_and_survive_restart(self):
        self.seed()
        self.tracker.ea.get_recent_matches_multi.side_effect = lambda *a, **kw: ea_client.MatchHistory([],complete=False)
        with patch.object(matchday, 'report_health', AsyncMock()), patch.object(matchday.time, 'time', return_value=10000):
            await self.tracker.poll_once()
        self.assertFalse(self.tracker.last_poll_ok)
        self.reports.after_poll.assert_not_awaited()
        self.tracker.club_status = {}  # restart loses in-memory failure timers
        with patch.object(matchday, 'report_health', AsyncMock()), patch.object(matchday.time, 'time', return_value=10000+matchday.STALE_CLUB_SECONDS+1):
            await self.tracker.poll_once()
        self.assertTrue(self.tracker.last_poll_ok)
        self.assertTrue(self.tracker.last_poll_degraded)
        self.assertTrue(self.tracker.last_poll_partial)
        self.reports.after_poll.assert_awaited_once_with(self.guild)
        self.tracker.ea.get_recent_matches_multi.side_effect = lambda *a, **kw: []
        await self.tracker.poll_once()
        self.assertFalse(self.tracker.last_poll_degraded)
        for c in clubs.monitored_clubs():
            self.assertIsNone(db.get_setting('10',f"matchday:failing_since:{c['club_id']}"))

    async def test_partial_outage_posts_the_overdue_real_recap_once(self):
        # the end-of-night awards post is tested on its own; this test counts recap posts
        _awards = patch("cogs.session_reports.SessionReportsCog.post_night_awards", AsyncMock())
        _awards.start()
        self.addCleanup(_awards.stop)
        from cogs import session_reports as R
        self.seed()
        self.store(self.primary,'evening',9200)
        for key,value in [('reports:since','8000'),('reports:gap','120'),('reports:evening_gap_v1','1'),
                          ('reports:potd','0'),('reports:dms','0'),('reports:channel','20')]:
            db.set_setting('10',key,value)
        with db.connect() as conn:
            conn.execute("INSERT INTO sessions (guild_id,channel_id,starts_at,created_by) VALUES ('10','20',9000,'daily')")
        self.guild.text_channels=[self.channel]
        self.guild.voice_channels=[]
        self.guild.get_channel=lambda cid:self.channel if cid==20 else None
        reports=object.__new__(R.SessionReportsCog)
        reports.bot=self.bot
        self.bot.get_cog=lambda name:reports if name=='SessionReportsCog' else self.tracker if name=='MatchdayCog' else None
        self.tracker.ea.get_recent_matches_multi.side_effect=lambda *a, **kw:ea_client.MatchHistory([],complete=False)
        with patch.object(matchday,'report_health',AsyncMock()), patch.object(R,'report_health',AsyncMock()), \
             patch.object(matchday.time,'time',return_value=10000):
            await self.tracker.poll_once()
        self.channel.send.assert_not_awaited()
        self.tracker.club_status={}
        with patch.object(matchday,'report_health',AsyncMock()), patch.object(R,'report_health',AsyncMock()), \
             patch.object(matchday.time,'time',return_value=10000+matchday.STALE_CLUB_SECONDS+1):
            await self.tracker.poll_once()
            await self.tracker.poll_once()
        self.channel.send.assert_awaited_once()
        embed=self.channel.send.call_args.kwargs['embed']
        self.assertEqual(embed.title,'🏁 Session recap')
        self.assertIn('1 match',embed.description)
        self.assertIn('EA coverage incomplete',embed.footer.text)
        self.assertEqual(len(R.history('10')),1)

    async def test_failed_result_survives_restart_and_retries_during_ea_outage(self):
        from types import SimpleNamespace
        self.seed()
        failed=False
        async def send(*args,**kwargs):
            nonlocal failed
            if not failed:
                failed=True
                raise discord.HTTPException(SimpleNamespace(status=503,reason='Unavailable'),'temporary')
            return SimpleNamespace(id=99)
        self.channel.send.side_effect=send
        self.tracker.ea.get_recent_matches_multi.side_effect=lambda cid,**kw:[self.raw(clubs.club_for(cid),'new',200)]
        await self.tracker.poll_once()
        with db.connect() as conn:
            queued=conn.execute('SELECT club_id,match_id FROM matchday_outbox').fetchall()
        self.assertEqual([tuple(r) for r in queued],[(CLUB_ID,'new')])
        self.assertEqual(self.channel.send.await_count,2)
        self.tracker.club_status={}
        self.reports.after_poll.reset_mock()
        self.tracker.ea.get_recent_matches_multi.side_effect=RuntimeError('relay down')
        with patch.object(matchday,'report_health',AsyncMock()):
            await self.tracker.poll_once()
            self.assertEqual(self.channel.send.await_count,2)  # backoff skips rendering/sending
        retry_time=time.time()+31
        with patch.object(matchday,'report_health',AsyncMock()), patch.object(matchday.time,'time',return_value=retry_time):
            await self.tracker.poll_once()
        self.assertEqual(self.channel.send.await_count,3)
        self.assertIn(self.primary['name'],self.channel.send.call_args.kwargs['embed'].title)
        self.reports.after_poll.assert_not_awaited()
        with db.connect() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM matchday_outbox').fetchone()[0],0)

    def test_match_batch_and_result_queue_roll_back_together(self):
        self.seed()
        from cogs.link import set_link

        set_link("10", "50", "Fauz", "self")
        games = [self.raw(self.primary, "second", 300), self.raw(self.primary, "first", 200)]
        with db.connect() as conn:
            conn.execute("""
                CREATE TRIGGER fail_second_result BEFORE INSERT ON matchday_outbox
                WHEN NEW.match_id='second' BEGIN SELECT RAISE(ABORT, 'queue unavailable'); END
            """)

        with clubs.club_scope(self.primary):
            with self.assertRaisesRegex(sqlite3.IntegrityError, "queue unavailable"):
                self.tracker._save_polled_matches(games, "10", complete=True)
            self.assertEqual(md.stored_ids(CLUB_ID, ["first", "second"]), set())
            with db.connect() as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM matchday_outbox").fetchone()[0], 0)
                self.assertEqual(conn.execute(
                    "SELECT COUNT(*) FROM match_players WHERE match_id IN ('first','second')"
                ).fetchone()[0], 0)
                for table in ("rotation_log", "processed_matches"):
                    self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)
                conn.execute("DROP TRIGGER fail_second_result")

            quiet, new, voided, linked_players = self.tracker._save_polled_matches(games, "10", complete=True)
            self.assertFalse(quiet)
            self.assertEqual([match.match_id for match in new], ["first", "second"])
            self.assertEqual(voided, [])
            self.assertEqual(linked_players, {"50"})
            self.assertEqual(self.tracker._save_polled_matches(games, "10", complete=True), (False, [], [], set()))
            with db.connect() as conn:
                queued = conn.execute("SELECT match_id FROM matchday_outbox ORDER BY match_id").fetchall()
                self.assertEqual([row["match_id"] for row in queued], ["first", "second"])
                for table in ("rotation_log", "processed_matches"):
                    self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 2)

    async def test_retry_delivers_due_result_without_an_ea_poll_or_duplicate(self):
        self.seed()
        now = int(time.time())
        with db.connect() as conn:
            conn.execute("INSERT INTO matchday_outbox VALUES (?,?,?,?)", ("10", CLUB_ID, "baseline", now))
            conn.execute("""
                INSERT INTO delivery_jobs (kind,job_key,guild_id,club_id,payload,queued_at,expires_at,next_attempt)
                VALUES ('result',?,'10',?,'{}',?,?,?)
            """, (f"10:{CLUB_ID}", CLUB_ID, now, now + 3600, now + 30))
        await self.tracker.result_retry_loop.coro(self.tracker)
        self.channel.send.assert_not_awaited()

        started, release = asyncio.Event(), asyncio.Event()

        async def send(**kwargs):
            started.set()
            await release.wait()

        self.channel.send.side_effect = send
        with patch.object(matchday.time, "time", return_value=now + 31):
            background = asyncio.create_task(self.tracker.result_retry_loop.coro(self.tracker))
            try:
                await asyncio.wait_for(started.wait(), timeout=2)
                with clubs.club_scope(self.primary):
                    competing = asyncio.create_task(self.tracker._deliver_result_queue("10"))
                await asyncio.sleep(0)
                self.assertFalse(competing.done())
            finally:
                release.set()
                await background
            await competing
        self.channel.send.assert_awaited_once()
        self.tracker.ea.get_recent_matches_multi.assert_not_awaited()
        self.assertEqual(self.tracker._clubs_with_due_results("10"), [])

    def test_result_backoff_skips_match_payload_query(self):
        from contextlib import contextmanager
        self.seed()
        now = int(time.time())
        with db.connect() as conn:
            conn.execute("INSERT INTO matchday_outbox VALUES (?,?,?,?)", ("10", CLUB_ID, "baseline", now))
            conn.execute("""
                INSERT INTO delivery_jobs (kind,job_key,guild_id,club_id,payload,queued_at,expires_at,next_attempt)
                VALUES ('result',?,'10',?,'{}',?,?,?)
            """, (f"10:{CLUB_ID}", CLUB_ID, now, now + 3600, now + 30))

        queries = []

        @contextmanager
        def traced_connect():
            with db.connect() as conn:
                conn.set_trace_callback(queries.append)
                yield conn

        with clubs.club_scope(self.primary), patch.object(matchday, "connect", traced_connect):
            self.assertEqual(self.tracker._prepare_result_delivery("10"), (None, []))
            self.assertFalse(any("raw_json" in query for query in queries))
            with patch.object(matchday.time, "time", return_value=now + 31):
                job, rows = self.tracker._prepare_result_delivery("10")
            self.assertEqual(job["job_key"], f"10:{CLUB_ID}")
            self.assertEqual([row["match_id"] for row in rows], ["baseline"])

    async def test_expired_and_disabled_result_queues_do_not_replay_history(self):
        self.seed()
        with db.connect() as conn:
            conn.execute('INSERT INTO matchday_outbox VALUES (?,?,?,?)',('10',CLUB_ID,'baseline',int(time.time())-86401))
        self.tracker.ea.get_recent_matches_multi.side_effect=lambda *a,**kw:[]
        await self.tracker.poll_once()
        self.channel.send.assert_not_awaited()
        with db.connect() as conn:
            conn.execute('INSERT INTO matchday_outbox VALUES (?,?,?,?)',('10',CLUB_ID,'baseline',int(time.time())))
        db.set_setting('10',matchday.K_ENABLED,'0')
        await self.tracker.poll_once()
        self.channel.send.assert_not_awaited()
        with db.connect() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM matchday_outbox').fetchone()[0],0)

    def test_result_repair_runs_once(self):
        pm = self.store(self.primary, "x", 100)
        with db.connect() as conn:
            conn.execute("UPDATE matches SET result='D' WHERE match_id='x'")
        md.backfill_results()
        with db.connect() as conn:
            self.assertEqual(conn.execute("SELECT result FROM matches WHERE match_id='x'").fetchone()[0], pm.result)
            conn.execute("UPDATE matches SET result='D' WHERE match_id='x'")
        md.backfill_results()   # second startup: skipped, nothing re-parsed
        with db.connect() as conn:
            self.assertEqual(conn.execute("SELECT result FROM matches WHERE match_id='x'").fetchone()[0], "D")


class ParallelTypesTests(unittest.IsolatedAsyncioTestCase):
    async def test_tracker_fetches_match_types_in_parallel(self):
        ea = ea_client.EAClient()

        async def slow(*a, **kw):
            await asyncio.sleep(0.2)
            return [{"matchId": kw["match_type"], "timestamp": "1"}]
        ea.get_recent_matches = AsyncMock(side_effect=slow)
        t0 = time.perf_counter()
        got = await ea.get_recent_matches_multi(1, match_types=["leagueMatch", "playoffMatch"],
                                                bypass_cache=True, allow_stale=False)
        self.assertLess(time.perf_counter() - t0, 0.35)
        self.assertEqual(len(got), 2)
        self.assertTrue(got.complete)


for _name in dir(TMC.MultiClubTests):   # the inherited tests already run in test_multi_club
    if _name.startswith("test_") and _name not in TrackerSpeedTests.__dict__:
        setattr(TrackerSpeedTests, _name, None)

if __name__ == "__main__":
    unittest.main()
