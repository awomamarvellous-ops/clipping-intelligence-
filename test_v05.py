"""v0.5 production-hardening tests: access control, limits, reliable workers, data lifecycle, resilience, ops files."""
import json
import logging
import re
import threading
import time
import unittest
from datetime import timedelta

import access
import bot as bot_module
import obs
import pipeline
import selfcheck
import ui
from access import Limits, TTLCache, client_ip, is_allowed, parse_ids, parse_list, security_headers
from bot import Bot, poll_forever
from db import MemoryDB, now_iso
from jobs import JobRunner
from llm import LLMError
from selfcheck import RedactFilter, check_env, missing_tables
from service import Service, ServiceError
from tg import Telegram, TelegramError
from test_v02 import A, B_, C, FakeTG, SRT, cb, link, msg, url
from test_v04 import World, make_ai, resolver, vid


def read(p):
    with open(p, encoding="utf-8") as f:
        return f.read()


def ago(minutes):
    return (__import__("datetime").datetime.now(__import__("datetime").timezone.utc) - timedelta(minutes=minutes)).isoformat()


# ---------------- access, limits, web security (pure functions) ----------------
class AccessHelpers(unittest.TestCase):
    def test_lists_and_ids(self):
        self.assertEqual(parse_list(" A@x.com, b@x.com ,,"), {"a@x.com", "b@x.com"})
        self.assertEqual(parse_list(None), set())
        self.assertEqual(parse_ids("123, abc, -5, 7"), {123, -5, 7})

    def test_allowlist(self):
        self.assertTrue(is_allowed("anyone@x.com", set()))                      # open registration (warned about)
        self.assertTrue(is_allowed("A@X.com ", {"a@x.com"}))                    # case/space tolerant
        for bad in ["b@x.com", "", None]:
            self.assertFalse(is_allowed(bad, {"a@x.com"}), bad)

    def test_cache_expires_and_is_bounded(self):
        now = [0.0]
        c = TTLCache(ttl=60, maxsize=3, clock=lambda: now[0])
        c.set("t", 1)
        self.assertEqual(c.get("t"), 1)
        now[0] = 61
        self.assertIsNone(c.get("t"))
        for i in range(10):
            c.set(f"k{i}", i)
        self.assertLessEqual(len(c.data), 3)

    def test_client_ip_ignores_garbage_and_takes_the_first_hop(self):
        self.assertEqual(client_ip({"x-forwarded-for": "203.0.113.9, 10.0.0.1"}, "10.0.0.1"), "203.0.113.9")
        self.assertEqual(client_ip({"x-forwarded-for": "<script>"}, "10.0.0.2"), "10.0.0.2")
        self.assertEqual(client_ip({}, None), "unknown")
        self.assertEqual(client_ip({"x-forwarded-for": "2001:db8::1"}, "1.1.1.1"), "2001:db8::1")

    def test_security_headers(self):
        h = security_headers(True)
        csp = h["Content-Security-Policy"]
        for needle in ["default-src 'self'", "frame-ancestors 'none'", "object-src 'none'", "https://cdn.jsdelivr.net", "https://*.supabase.co"]:
            self.assertIn(needle, csp)
        self.assertNotIn("unsafe-eval", csp)
        self.assertNotIn("script-src 'self' 'unsafe-inline'", csp)
        self.assertEqual((h["X-Frame-Options"], h["X-Content-Type-Options"]), ("DENY", "nosniff"))
        self.assertIn("Strict-Transport-Security", h)
        self.assertNotIn("Strict-Transport-Security", security_headers(False))

    def test_the_website_is_compatible_with_that_policy(self):
        js, html = read("app.js"), read("index.html")
        self.assertEqual(re.findall(r"\son[a-z]+\s*=", html), [])              # no inline handlers
        self.assertNotRegex(js, r"""\son(click|error|load|change)\s*=\s*["']""")  # none in generated HTML either
        self.assertNotIn("eval(", js)
        self.assertNotIn("<script>", html.replace('<script src=', ''))
        hosts = set(re.findall(r'<script src="(https?://[^/"]+)', html))
        self.assertEqual(hosts, {"https://cdn.jsdelivr.net"})

    def test_limits_from_env_fall_back_on_garbage(self):
        l = Limits.from_env({"MAX_JOBS_PER_USER_PER_DAY": "7", "MAX_VIDEO_MINUTES": "abc", "MAX_ACTIVE_JOBS_PER_USER": "-3", "SINGLE_INSTANCE": "0"})
        self.assertEqual((l.max_jobs_per_day, l.max_video_minutes, l.max_active_jobs, l.single_instance), (7, 180, 5, False))
        self.assertTrue(Limits.from_env({}).single_instance)


class Observability(unittest.TestCase):
    def test_json_logs_are_valid_json_with_context_and_no_secrets(self):
        out = []
        class H(logging.Handler):
            def emit(self, r): out.append(self.format(r))
        h = H(); h.addFilter(RedactFilter()); h.setFormatter(obs.JsonFormatter())
        lg = logging.getLogger("obs-test"); lg.propagate = False; lg.addHandler(h); lg.setLevel(logging.INFO)
        lg.info("request", extra={"rid": "abc123", "path": "/x", "status": 200, "ms": 12})
        try:
            raise RuntimeError("token bot7653684371:AAGexampleexampleexampleexample12345")
        except RuntimeError:
            lg.exception("boom")
        first, second = json.loads(out[0]), json.loads(out[1])
        self.assertEqual((first["rid"], first["status"], first["ms"], first["level"]), ("abc123", 200, 12, "INFO"))
        self.assertIn("exc", second)
        self.assertNotIn("7653684371", out[1])

    def test_metrics_text(self):
        obs.inc("unit_test_counter", 3)
        text = obs.render_metrics({"jobs_queued": 2, "bad": "x"})
        self.assertIn("clip_unit_test_counter_total 3", text)
        self.assertIn("clip_jobs_queued 2", text)
        self.assertNotIn("clip_bad", text)
        self.assertIn("clip_uptime_seconds", text)


# ---------------- per-user limits ----------------
class UserLimits(unittest.TestCase):
    def setUp(self):
        self.svc, self.bot, self.tg, self.run, self.world = make_ai()
        link(self.svc, self.bot, "u1", 1)
        self.p = self.svc.create_project("u1", "P")

    def videos(self, *ids):
        return [self.svc.add_videos("u1", self.p["id"], [url(i)])[0]["video"] for i in ids]

    def test_daily_cap(self):
        self.svc.limits = Limits(max_jobs_per_day=2, max_active_jobs=10)
        v = self.videos(A, B_, C)
        for x in v[:2]:
            self.svc.request_analysis("u1", x["id"]); self.run.drain()
        with self.assertRaises(ServiceError) as c:
            self.svc.request_analysis("u1", v[2]["id"])
        self.assertEqual(c.exception.status, 429)
        self.assertIn("Daily limit", str(c.exception))
        link(self.svc, self.bot, "u2", 2)                                       # other users unaffected
        p2 = self.svc.create_project("u2", "P2")
        v2 = self.svc.add_videos("u2", p2["id"], [url(C)])[0]["video"]
        self.assertEqual(self.svc.request_analysis("u2", v2["id"])[1], True)

    def test_active_cap(self):
        self.svc.limits = Limits(max_active_jobs=1)
        a, b = self.videos(A, B_)
        self.svc.request_analysis("u1", a["id"])
        with self.assertRaises(ServiceError) as c:
            self.svc.request_analysis("u1", b["id"])
        self.assertIn("running or waiting", str(c.exception))
        self.run.drain()
        self.assertTrue(self.svc.request_analysis("u1", b["id"])[1])             # frees up once the first finishes

    def test_video_length_cap(self):
        self.svc.limits = Limits(max_video_minutes=10)                          # the test video is 20 minutes
        v = self.videos(A)[0]
        with self.assertRaises(ServiceError) as c:
            self.svc.request_analysis("u1", v["id"])
        self.assertEqual(c.exception.status, 422)
        self.assertEqual(self.svc.db.select("analysis_jobs"), [])

    def test_unknown_length_is_never_transcribed_past_the_limit(self):
        self.svc.resolve = lambda ids: ({i: {"title": "T", "source": "oembed"} for i in ids}, set())   # oEmbed: no duration
        self.svc.limits = Limits(max_video_minutes=20)
        v = self.videos(A)[0]
        w = self.world
        self.svc.request_analysis("u1", v["id"]); self.run.drain()
        self.assertLessEqual(sum(1 for e in w.log if e[0] == "transcribe"), 2)   # 20 minutes = 2 slices of 10

    def test_project_and_video_caps(self):
        self.svc.limits = Limits(max_projects=2, max_videos_per_project=2)
        self.svc.create_project("u1", "second")
        with self.assertRaises(ServiceError) as c:
            self.svc.create_project("u1", "third")
        self.assertEqual(c.exception.status, 429)
        self.videos(A, B_)
        with self.assertRaises(ServiceError):
            self.svc.add_videos("u1", self.p["id"], [url(C)])
        self.assertTrue(self.svc.add_videos("u1", self.p["id"], [url(A)])[0]["ok"])   # a video already in it doesn't count again

    def test_auto_start_reports_skipped_videos_instead_of_failing(self):
        self.svc.limits = Limits(max_jobs_per_day=1, max_active_jobs=10)
        self.bot.handle_update(msg(1, f"{url(A)} {url(B_)} {url(C)}"))
        self.assertEqual(len(self.svc.db.select("analysis_jobs")), 1)
        self.assertIn("2</b> not started", self.tg.last)
        self.assertIn("Daily limit", self.tg.last)
        self.assertEqual(len(self.svc.db.select("videos")), 3)                   # all three were still added


# ---------------- reliable workers ----------------
class WorkerReliability(unittest.TestCase):
    def setUp(self):
        self.svc, self.bot, self.tg, self.run, self.world = make_ai()
        link(self.svc, self.bot, "u1", 1)
        self.p = self.svc.create_project("u1", "P")

    def queued_job(self, yt=A):
        v = self.svc.add_videos("u1", self.p["id"], [url(yt)])[0]["video"]
        job, _ = self.svc.request_analysis("u1", v["id"])
        return job, v

    def test_database_is_the_queue_so_a_lost_memory_queue_loses_nothing(self):
        job, _ = self.queued_job()
        while not self.run.q.empty():
            self.run.q.get_nowait()                                              # server restarted: memory queue is gone
        self.run.drain()
        self.assertEqual(self.svc.get_job("u1", job["id"])["status"], "completed")

    def test_jobs_created_by_another_instance_are_picked_up(self):
        other = JobRunner(self.svc); other_enqueued = []
        self.svc.enqueue = other_enqueued.append                                  # "instance B" got the request, not us
        job, _ = self.queued_job()
        self.assertEqual(other_enqueued, [job["id"]])
        self.assertEqual(self.run.scan(), 1)
        self.assertEqual(self.svc.get_job("u1", job["id"])["status"], "completed")

    def test_several_workers_racing_run_every_job_exactly_once(self):
        ids = []
        for yt in ["aaaaaaaaaa" + c for c in "abcdef"]:
            self.svc.limits = Limits(max_active_jobs=50, max_jobs_per_day=50)
            job, _ = self.queued_job(yt)
            ids.append(job["id"])
        runners = [JobRunner(self.svc) for _ in range(4)]
        errors = []
        def work(r):
            try: r.drain()
            except Exception as exc: errors.append(exc)
        threads = [threading.Thread(target=work, args=(r,)) for r in runners]
        [t.start() for t in threads]; [t.join(10) for t in threads]
        self.assertEqual(errors, [])
        jobs = self.svc.db.select("analysis_jobs")
        self.assertEqual({j["status"] for j in jobs}, {"completed"})
        self.assertEqual([j["attempts"] for j in jobs], [1] * 6)                  # nobody ran a job twice
        self.assertEqual(len(self.svc.db.select("analysis_results")), 6)
        self.assertEqual(sum(1 for e in self.world.log if e[0] == "transcribe"), 12)   # 6 videos x 2 slices, no duplicates

    def test_the_claim_is_atomic_even_when_every_worker_sees_the_job_as_queued(self):
        """Force the dangerous interleaving: all workers read 'queued' before any of them claims. The database-level
        conditional update must let exactly one win."""
        job, _ = self.queued_job()
        orig = self.svc.db.select
        def slow(table, where=None, *a, **k):
            rows = orig(table, where, *a, **k)
            if table == "analysis_jobs" and where and "id" in where:
                time.sleep(0.05)                                                  # widen the race window
            return rows
        self.svc.db.select = slow
        barrier, results = threading.Barrier(5), []
        def go():
            barrier.wait()
            results.append(JobRunner(self.svc).process(job["id"]))
        ts = [threading.Thread(target=go) for _ in range(5)]
        [t.start() for t in ts]; [t.join(15) for t in ts]
        self.svc.db.select = orig
        self.assertEqual(sum(1 for r in results if r), 1)                         # exactly one worker ran it
        self.assertEqual(len(self.svc.db.select("analysis_results")), 1)
        self.assertEqual(self.svc.get_job("u1", job["id"])["attempts"], 1)

    def test_heartbeat_is_written_while_a_job_runs(self):
        seen = []
        job, _ = self.queued_job()
        orig = self.world.handle
        self.world.handle = lambda s, p, k: (seen.append(self.svc.db.select("analysis_jobs", {"id": job["id"]})[0].get("heartbeat_at")), orig(s, p, k))[1]
        for r in self.svc.roles.values():
            r.handler = self.world.handle
        self.run.drain()
        self.assertTrue(seen and all(seen))
        self.assertTrue(self.svc.get_job("u1", job["id"])["heartbeat_at"])

    def test_a_dead_workers_job_is_recovered_and_finished(self):
        job, _ = self.queued_job()
        self.svc.db.update("analysis_jobs", {"id": job["id"]}, {"status": "analysing", "attempts": 1, "heartbeat_at": ago(30)})
        while not self.run.q.empty(): self.run.q.get_nowait()
        self.assertEqual(self.run.sweep(), 1)
        self.assertEqual(self.svc.get_job("u1", job["id"])["status"], "queued")
        self.run.drain()
        done = self.svc.get_job("u1", job["id"])
        self.assertEqual((done["status"], done["attempts"]), ("completed", 2))

    def test_a_live_job_is_left_alone(self):
        job, _ = self.queued_job()
        self.svc.db.update("analysis_jobs", {"id": job["id"]}, {"status": "transcribing", "attempts": 1, "heartbeat_at": ago(1)})
        self.assertEqual(self.run.sweep(), 0)
        self.assertEqual(self.svc.get_job("u1", job["id"])["status"], "transcribing")

    def test_a_job_that_keeps_dying_fails_clearly_and_notifies(self):
        job, _ = self.queued_job()
        self.run.drain()
        job2, _ = self.queued_job(B_)
        self.svc.db.update("analysis_jobs", {"id": job2["id"]}, {"status": "analysing", "attempts": 2, "heartbeat_at": ago(60)})
        n = len(self.tg.calls)
        self.run.sweep()
        j = self.svc.get_job("u1", job2["id"])
        self.assertEqual(j["status"], "failed")
        self.assertIn("Timed out after 2 attempts", j["error"])
        self.assertGreater(len(self.tg.calls), n)
        self.assertIn("FAILED", self.tg.last)

    def test_startup_recovery_requeues_everything_in_flight_for_a_single_instance(self):
        job, _ = self.queued_job()
        self.svc.db.update("analysis_jobs", {"id": job["id"]}, {"status": "analysing", "attempts": 1, "heartbeat_at": ago(0.1)})
        self.svc.limits = Limits(single_instance=False)
        self.run.recover()
        self.assertEqual(self.svc.get_job("u1", job["id"])["status"], "analysing")   # maybe another instance is on it
        self.svc.limits = Limits(single_instance=True)
        self.run.recover()
        self.assertEqual(self.svc.get_job("u1", job["id"])["status"], "queued")      # our own previous process is dead
        self.run.drain()
        self.assertEqual(self.svc.get_job("u1", job["id"])["status"], "completed")

    def test_temporary_ai_errors_back_off_instead_of_hammering(self):
        self.world.transcribe_error = LLMError("overloaded", "unavailable")
        job, _ = self.queued_job()
        self.run.drain()
        j = self.svc.get_job("u1", job["id"])
        self.assertEqual((j["status"], j["attempts"]), ("queued", 1))
        delay = (__import__("db").parse_ts(j["run_after"]) - __import__("db").parse_ts(now_iso())).total_seconds()
        self.assertTrue(50 < delay <= 61, delay)                                 # first retry after about a minute
        calls = len(self.world.log)
        self.run.drain()
        self.assertEqual(len(self.world.log), calls)                              # not retried early
        self.world.transcribe_error = None
        self.svc.db.update("analysis_jobs", {"id": job["id"]}, {"run_after": ago(1)})
        self.run.drain()
        self.assertEqual(self.svc.get_job("u1", job["id"])["status"], "completed")
        self.assertFalse(any(("retrying" in (self.tg.texts() or "").lower() and "FAILED" in m) for m in [self.tg.last]))

    def test_permanent_errors_do_not_retry(self):
        self.world.transcribe_error = LLMError("quota", "quota")
        job, _ = self.queued_job()
        self.run.drain()
        self.assertEqual(self.svc.get_job("u1", job["id"])["status"], "failed")

    def test_a_crashing_job_never_kills_the_worker(self):
        before = obs.snapshot().get("job_crashes", 0)
        job, _ = self.queued_job()
        orig = pipeline.run_job
        pipeline.run_job = lambda svc, jid: (_ for _ in ()).throw(RuntimeError("boom"))
        try:
            self.assertIsNone(self.run.process(job["id"]))
        finally:
            pipeline.run_job = orig
        self.assertEqual(obs.snapshot()["job_crashes"], before + 1)
        self.run.drain()
        self.assertEqual(self.svc.get_job("u1", job["id"])["status"], "completed")

    def test_the_real_background_thread_processes_jobs_and_reports_health(self):
        self.assertFalse(self.run.stats()["alive"])
        runner = JobRunner(self.svc, on_done=self.bot.notify_job, poll_seconds=0.05)
        self.svc.enqueue = runner.enqueue
        runner.start()
        try:
            job, _ = self.queued_job()
            for _ in range(100):
                if self.svc.get_job("u1", job["id"])["status"] == "completed":
                    break
                time.sleep(0.05)
            self.assertEqual(self.svc.get_job("u1", job["id"])["status"], "completed")
            self.assertTrue(runner.stats()["alive"])
            self.assertIsNotNone(runner.stats()["seconds_since_tick"])
        finally:
            runner.stop()

    def test_metrics_count_completed_and_failed_jobs(self):
        done, failed = obs.snapshot().get("jobs_completed", 0), obs.snapshot().get("jobs_failed", 0)
        self.queued_job(); self.run.drain()
        self.world.transcribe_error = LLMError("quota", "quota")
        self.queued_job(B_); self.run.drain()
        self.assertEqual((obs.snapshot()["jobs_completed"], obs.snapshot()["jobs_failed"]), (done + 1, failed + 1))


# ---------------- data lifecycle ----------------
class DataLifecycle(unittest.TestCase):
    def setUp(self):
        self.svc, self.bot, self.tg, self.run, _ = make_ai()
        for u, n in (("u1", 1), ("u2", 2)):
            link(self.svc, self.bot, u, n)
        self.p1 = self.svc.create_project("u1", "Mine")
        self.p2 = self.svc.create_project("u2", "Theirs")
        self.v = self.svc.add_videos("u1", self.p1["id"], [url(A)])[0]["video"]
        self.svc.add_videos("u2", self.p2["id"], [url(A)])                        # the SAME video, other user
        for u in ("u1", "u2"):
            self.svc.request_analysis(u, self.v["id"]); self.run.drain()
        self.clip1 = self.svc.list_clips("u1", self.v["id"])[0]
        self.svc.decide("u1", self.clip1["id"], "selected")
        self.svc.decide("u2", self.svc.list_clips("u2", self.v["id"])[0]["id"], "selected")   # both users have decisions

    def counts(self, user):
        return {t: len(self.svc.db.select(t, {"user_id": user})) for t in
                ("transcripts", "analysis_jobs", "analysis_results", "clip_recommendations", "editorial_decisions")}

    def test_deleting_a_project_erases_only_the_owners_analysis_of_orphaned_reels(self):
        self.assertEqual(self.svc.delete_project("u1", self.p1["id"]), 1)
        self.assertEqual(self.counts("u1"), {k: 0 for k in self.counts("u1")})
        self.assertTrue(all(v > 0 for v in self.counts("u2").values()))            # the other user's data is untouched
        self.assertEqual(self.svc.list_projects("u1"), [])
        self.assertEqual(len(self.svc.db.select("videos")), 1)                     # shared public metadata stays

    def test_a_reel_that_is_also_in_another_project_keeps_its_data(self):
        p3 = self.svc.create_project("u1", "Second")
        self.svc.add_videos("u1", p3["id"], [url(A)])
        self.svc.delete_project("u1", self.p1["id"])
        self.assertTrue(self.svc.list_clips("u1", self.v["id"]))                   # still in project 3

    def test_delete_one_reel_everywhere(self):
        p3 = self.svc.create_project("u1", "Second"); self.svc.add_videos("u1", p3["id"], [url(A)])
        self.svc.delete_video("u1", self.v["id"])
        with self.assertRaises(ServiceError):
            self.svc.get_video("u1", self.v["id"])
        self.assertEqual(self.counts("u1")["transcripts"], 0)
        self.assertTrue(self.svc.list_clips("u2", self.v["id"]))

    def test_strangers_cannot_delete_or_export(self):
        for fn in [lambda: self.svc.delete_project("u2", self.p1["id"]), lambda: self.svc.delete_video("u3", self.v["id"])]:
            with self.assertRaises(ServiceError) as c:
                fn()
            self.assertEqual(c.exception.status, 404)
        self.assertEqual(len(self.svc.list_projects("u1")), 1)
        self.assertEqual(self.svc.export_data("u3")["projects"], [])

    def test_export_is_complete_for_the_owner_and_leaks_nothing_else(self):
        e = self.svc.export_data("u1")
        self.assertEqual([p["name"] for p in e["projects"]], ["Mine"])
        self.assertEqual({k: len(e[k]) > 0 for k in ("transcripts", "analysis_results", "clips", "decisions", "videos")},
                         {k: True for k in ("transcripts", "analysis_results", "clips", "decisions", "videos")})
        blob = json.dumps(e)
        self.assertNotIn("Theirs", blob)
        self.assertTrue(all(t["user_id"] == "u1" for t in e["transcripts"]))
        self.assertTrue(all("state" not in l for l in e["telegram_links"]))
        json.loads(blob)                                                           # valid JSON

    def test_erase_account_removes_everything_of_one_user_and_nothing_of_another(self):
        self.svc.db.insert("llm_usage", {"user_id": "u1", "role": "scout", "provider": "x", "model": "m", "tokens_in": 1, "tokens_out": 1, "cost_usd": 0})
        self.svc.erase = self.svc.delete_account_data("u1")
        self.assertEqual(self.counts("u1"), {k: 0 for k in self.counts("u1")})
        self.assertEqual(self.svc.db.select("projects", {"owner_id": "u1"}), [])
        self.assertEqual(self.svc.db.select("telegram_links", {"user_id": "u1"}), [])
        self.assertEqual(self.svc.db.select("llm_usage", {"user_id": "u1"}), [])
        self.assertTrue(self.svc.db.select("llm_usage", {"user_id": None}))        # cost log kept, anonymised
        self.assertTrue(all(v > 0 for v in self.counts("u2").values()))
        self.assertEqual(len(self.svc.list_projects("u2")), 1)

    def test_telegram_delete_flows_need_confirmation(self):
        self.bot.handle_update(cb(1, f"dp:{self.p1['id']}"))
        self.assertIn("DELETE PROJECT?", self.tg.last)
        self.assertEqual(len(self.svc.list_projects("u1")), 1)                     # asking deletes nothing
        self.bot.handle_update(cb(1, f"dc:{self.p1['id']}"))
        self.assertIn("DELETED", self.tg.last)
        self.assertEqual(self.svc.list_projects("u1"), [])

    def test_telegram_reel_delete_and_cross_user_attempts(self):
        self.bot.handle_update(cb(2, f"dc:{self.p1['id']}"))                       # user 2 tries to delete user 1's project
        self.bot.handle_update(cb(2, f"rc:{'x' * 36}"))
        self.assertEqual(len(self.svc.list_projects("u1")), 1)
        self.bot.handle_update(cb(1, f"rv:{self.v['id']}"))
        self.assertIn("DELETE THIS REEL?", self.tg.last)
        self.bot.handle_update(cb(1, f"rc:{self.v['id']}"))
        self.assertIn("DELETED", self.tg.last)
        self.assertEqual(self.counts("u1")["clip_recommendations"], 0)
        self.assertNotIn("went wrong", self.tg.texts())

    def test_deleting_the_active_project_clears_it(self):
        self.bot.handle_update(cb(1, f"p:{self.p1['id']}"))
        self.bot.handle_update(cb(1, f"dc:{self.p1['id']}"))
        self.assertIsNone(self.svc.get_link(1)["state"].get("project"))
        self.bot.handle_update(cb(1, "m"))
        self.assertIn("No active project", self.tg.last)


# ---------------- Telegram resilience ----------------
class Resp:
    def __init__(self, d): self._d = d
    def json(self): return self._d


class ScriptHttp:
    def __init__(self, *items): self.items, self.sent = list(items), []
    def post(self, url, json=None, timeout=None):
        self.sent.append(json)
        return Resp(self.items.pop(0) if len(self.items) > 1 else self.items[0])


FLOOD = {"ok": False, "description": "Too Many Requests: retry after 3", "error_code": 429, "parameters": {"retry_after": 3}}


class TelegramResilience(unittest.TestCase):
    def test_rate_limit_is_waited_out_and_retried(self):
        sleeps = []
        h = ScriptHttp(FLOOD, {"ok": True, "result": {"message_id": 9}})
        self.assertEqual(Telegram("T", http=h, sleep=sleeps.append).send(1, "hi")["message_id"], 9)
        self.assertEqual((sleeps, len(h.sent)), ([3.0], 2))

    def test_retries_are_bounded_and_waits_capped(self):
        sleeps = []
        big = {**FLOOD, "parameters": {"retry_after": 9999}}
        h = ScriptHttp(big)
        with self.assertRaises(TelegramError) as c:
            Telegram("T", http=h, sleep=sleeps.append).send(1, "hi")
        self.assertEqual((len(h.sent), sleeps, c.exception.code, c.exception.retry_after), (3, [30.0, 30.0], 429, 9999))

    def test_overlong_messages_are_cut_not_lost(self):
        h = ScriptHttp({"ok": True, "result": {}})
        Telegram("T", http=h).send(1, "x" * 9000)
        self.assertLessEqual(len(h.sent[0]["text"]), 4010)

    def test_a_second_polling_instance_is_handled_calmly(self):
        stop, sleeps = threading.Event(), []
        class T:
            n = 0
            def delete_webhook(self): pass
            def get_updates(self, offset): 
                T.n += 1
                if T.n == 1: raise TelegramError("Conflict: terminated by other getUpdates request", 409)
                stop.set(); return []
        svc, b, tg, run, _ = make_ai()
        b.tg = T()
        orig = bot_module.time.sleep
        bot_module.time.sleep = sleeps.append
        try:
            poll_forever(b, stop)
        finally:
            bot_module.time.sleep = orig
        self.assertEqual(sleeps, [15])                                              # waited, did not spin or crash
        self.assertEqual(T.n, 2)

    def test_rapid_taps_cannot_corrupt_state(self):
        svc, b, tg, run, _ = make_ai()
        link(svc, b, "u1", 1)
        errors = []
        def tap():
            try: b.handle_update(cb(1, "sn"))
            except Exception as exc: errors.append(exc)
        ts = [threading.Thread(target=tap) for _ in range(40)]
        [t.start() for t in ts]; [t.join(10) for t in ts]
        self.assertEqual(errors, [])
        self.assertTrue(svc.get_link(1)["prefs"]["notify"])                          # 40 serialized toggles = back where it began
        self.assertNotIn("went wrong", tg.texts())

    def test_100_users_at_once(self):
        svc, b, tg, run, world = make_ai()
        svc.limits = Limits(max_active_jobs=5)
        users = list(range(1, 101))
        for n in users:
            link(svc, b, f"user{n}", n)
        errors = []
        def go(n):
            try: b.handle_update(msg(n, url(A if n % 2 else B_)))
            except Exception as exc: errors.append(exc)
        ts = [threading.Thread(target=go, args=(n,)) for n in users]
        t0 = time.perf_counter()
        [t.start() for t in ts]; [t.join(30) for t in ts]
        run.drain()
        self.assertEqual(errors, [])
        self.assertEqual(len(svc.db.select("analysis_jobs")), 100)
        self.assertEqual({j["status"] for j in svc.db.select("analysis_jobs")}, {"completed"})
        self.assertEqual(len(svc.db.select("videos")), 2)                              # 100 users, 2 videos stored once
        self.assertNotIn("went wrong", tg.texts())
        self.assertLess(time.perf_counter() - t0, 30)


class BotAccessControl(unittest.TestCase):
    def build(self, allowed, email):
        svc, b, tg, run, _ = make_ai()
        b.allowed = set(allowed)
        svc.create_project("u1", "Mine")
        b.handle_update(msg(1, "/link " + svc.create_link_token("u1", email)))
        return svc, b, tg

    def test_allowed_email_works_and_removal_revokes_access(self):
        svc, b, tg = self.build({"a@x.com"}, "a@x.com")
        b.handle_update(msg(1, "/projects"))
        self.assertIn("Mine", str(tg.last_kb))
        b.allowed = {"someone-else@x.com"}                                            # owner removes them from ALLOWED_EMAILS
        b.handle_update(msg(1, "/projects"))
        self.assertIn("isn’t approved", tg.last)
        self.assertNotIn("Mine", tg.last + str(tg.last_kb))
        b.handle_update(cb(1, "pl:0"))
        self.assertIn("isn’t approved", tg.last)

    def test_link_from_a_non_allowed_email_gets_nothing(self):
        svc, b, tg = self.build({"a@x.com"}, "intruder@x.com")
        b.handle_update(msg(1, url(A)))
        self.assertEqual(svc.db.select("videos"), [])
        self.assertIn("isn’t approved", tg.last)

    def test_old_links_without_an_email_must_relink_when_an_allowlist_is_set(self):
        svc, b, tg = self.build({"a@x.com"}, None)
        b.handle_update(msg(1, "/projects"))
        self.assertIn("re-link", tg.last)

    def test_no_allowlist_means_everyone_linked_works_as_before(self):
        svc, b, tg = self.build(set(), None)
        b.handle_update(msg(1, "/projects"))
        self.assertIn("Mine", str(tg.last_kb))

    def test_email_is_stored_from_the_link_token(self):
        svc, b, tg = self.build(set(), "a@x.com")
        self.assertEqual(svc.get_link(1)["email"], "a@x.com")

    def test_admin_commands(self):
        svc, b, tg, run, _ = make_ai()
        b.admin_ids = {1}
        b.worker_stats = lambda: {"alive": True, "workers": 1}
        link(svc, b, "u1", 1); link(svc, b, "u2", 2)
        b.handle_update(msg(1, "/status"))
        self.assertIn("STATUS", tg.last)
        self.assertIn("Worker: alive", tg.last)
        b.handle_update(msg(2, "/status"))                                               # not an admin: looks like any unknown command
        self.assertNotIn("STATUS", tg.last)
        b.handle_update(cb(2, "ad"))
        self.assertNotIn("STATUS", tg.last)
        b.handle_update(msg(2, "/whoami"))
        self.assertIn("<code>2</code>", tg.last)
        b.handle_update(msg(99, "/whoami"))                                              # works before linking too
        self.assertIn("<code>99</code>", tg.last)

    def test_ops_stats(self):
        svc, b, tg, run, _ = make_ai()
        link(svc, b, "u1", 1)
        b.handle_update(msg(1, url(A)))
        st = svc.ops_stats()
        self.assertEqual(st["jobs_by_status"], {"queued": 1})
        run.drain()
        st = svc.ops_stats()
        self.assertEqual((st["jobs_by_status"], st["completed_24h"], st["failed_24h"], st["month_spend_usd"]), ({"completed": 1}, 1, 0, 0.0))


# ---------------- configuration, schema, files ----------------
class ProductionFiles(unittest.TestCase):
    base = {"SUPABASE_URL": "https://x.supabase.co", "SUPABASE_ANON_KEY": "a", "SUPABASE_SECRET_KEY": "sb_secret_x"}

    def test_open_registration_is_called_out_and_a_list_silences_it(self):
        self.assertTrue(any("OPEN REGISTRATION" in w for w in check_env(self.base)[1]))
        self.assertFalse(any("OPEN REGISTRATION" in w for w in check_env({**self.base, "ALLOWED_EMAILS": "me@x.com"})[1]))

    def test_invalid_operational_settings_stop_startup(self):
        for k, v in [("MAX_JOBS_PER_USER_PER_DAY", "0"), ("MAX_VIDEO_MINUTES", "abc"), ("LOG_FORMAT", "xml"), ("METRICS_TOKEN", "short")]:
            self.assertTrue(check_env({**self.base, k: v})[0], k)
        self.assertEqual(check_env({**self.base, "LOG_FORMAT": "json", "METRICS_TOKEN": "x" * 24, "MAX_VIDEO_MINUTES": "90"})[0], [])

    def test_schema_version_is_enforced(self):
        db = MemoryDB(); db.insert("schema_migrations", {"version": "0.4"})
        self.assertTrue(any("expects" in g for g in missing_tables(db)))
        self.assertEqual(selfcheck.EXPECTED_SCHEMA, "0.5")

    def test_migration_v05(self):
        sql = read("migration_v05.sql").lower()
        for n in ["attempts integer", "heartbeat_at timestamptz", "run_after timestamptz", "schema_migrations", "values ('0.5')",
                  "add column if not exists email", "grant all on all tables in schema public to service_role"]:
            self.assertIn(n, sql)
        self.assertEqual(re.findall(r"create table (?!if not exists)", sql), [])

    def test_dependencies_are_pinned_exactly(self):
        req = [l.strip() for l in read("requirements.txt").splitlines() if l.strip() and not l.startswith("#")]
        self.assertIn("-c constraints.txt", req)
        for l in req:
            if not l.startswith("-"):
                self.assertRegex(l, r"^[A-Za-z0-9_.\[\]-]+==\d", l)
                self.assertNotIn("*", l)
        cons = dict(l.strip().split("==") for l in read("constraints.txt").splitlines() if "==" in l)
        for l in req:
            if "==" in l:
                name, ver = l.split("==")
                self.assertEqual(cons[name.split("[")[0]], ver, name)

    def test_blueprint_and_ci(self):
        r = read("render.yaml")
        self.assertIn("healthCheckPath: /healthz", r)
        for secret in ["SUPABASE_SECRET_KEY", "GEMINI_API_KEY", "TELEGRAM_BOT_TOKEN", "METRICS_TOKEN"]:
            self.assertRegex(r, rf"key: {secret}, sync: false")
        self.assertNotRegex(r, r"sb_secret_|AIza|bot\d{6,}:")
        ci = read("ci.yml")
        for n in ["unittest discover", "node --check app.js", "compileall", "secret"]:
            self.assertIn(n, ci)

    def test_docs_cover_operations_and_are_honest(self):
        rb, sec = read("RUNBOOK.md"), read("SECURITY.md")
        for n in ["Incident playbooks", "Backups and recovery", "scorecard", "NOT done", "/readyz", "Rollback", "could not verify"]:
            self.assertIn(n, rb)
        for n in ["Not covered", "penetration test", "Reporting a vulnerability"]:
            self.assertIn(n, sec)

    def test_server_wiring(self):
        src = read("main.py")
        for n in ['"/healthz"', '"/readyz"', '"/metrics"', "hmac.compare_digest", "AUTH_CACHE", "access.security_headers", "MAX_BODY_BYTES",
                  '@app.delete("/me")', 'confirm != "DELETE"', "admin_user", "ALLOWED", "X-Request-ID", "limiter.allow(f\"ip:{ip}\"",
                  "runner.stop()", "allowed_emails=ALLOWED", "create_link_token(ident"]:
            self.assertIn(n, src)
        self.assertNotIn("?token=", src)                                                 # tokens never travel in URLs

    def test_env_example_documents_everything_new(self):
        env = read(".env.example")
        for n in ["ALLOWED_EMAILS", "ADMIN_EMAILS", "ADMIN_TELEGRAM_IDS", "METRICS_TOKEN", "LOG_FORMAT", "MAX_JOBS_PER_USER_PER_DAY", "SINGLE_INSTANCE"]:
            self.assertIn(n, env)

    def test_website_has_delete_and_export(self):
        js = read("app.js")
        for n in ["/me/export", "/me?confirm=DELETE", 'method: "DELETE"', "Erase all my data", "Download my data", "Delete project"]:
            self.assertIn(n, js)


if __name__ == "__main__":
    unittest.main()
