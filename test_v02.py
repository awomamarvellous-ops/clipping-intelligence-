import unittest
from datetime import timedelta

import pipeline
import ui
from bot import Bot
from db import MemoryDB
from jobs import JobRunner
from pipeline import audit_transcript, validate_clip_bounds
from service import MAX_TRANSCRIPT_BYTES, Service, ServiceError
from tg import TelegramError
from transcript import TranscriptError, parse_transcript
from youtube import MetadataResolver, QuotaError, parse_duration, parse_video_id

A, B_, C = "aaaaaaaaaaa", "bbbbbbbbbbb", "ccccccccccc"
url = lambda i: f"https://youtu.be/{i}"
SRT = "1\n00:18:42,300 --> 00:18:45,000\nHello there\n\n2\n00:18:45,000 --> 00:18:49,500\nSecond line\n"
META = {i: {"title": f"Title {i}", "channel_name": "Chan", "duration_seconds": 3600, "source": "youtube_api"} for i in (A, B_, C)}


class FakeTG:
    def __init__(self):
        self.calls, self.n, self.files, self.deleted = [], 100, {}, []

    def send(self, chat_id, text, kb=None):
        self.n += 1
        self.calls.append(("send", chat_id, text, kb))
        return {"message_id": self.n}

    def edit(self, chat_id, mid, text, kb=None):
        self.calls.append(("edit", chat_id, text, kb))

    def answer(self, *a, **k): pass
    def typing(self, *a): pass
    def delete(self, chat_id, mid): self.deleted.append(mid)

    def download(self, file_id, max_bytes):
        data = self.files[file_id]
        if len(data) > max_bytes:
            raise TelegramError("too big")
        return data

    @property
    def last(self): return self.calls[-1][2]
    @property
    def last_kb(self): return self.calls[-1][3]
    def texts(self, chat=None): return "\n".join(c[2] for c in self.calls if chat in (None, c[1]))


_n = [0]
def msg(tg, text=None, chat_type="private", doc=None, is_bot=False, uid=None):
    _n[0] += 1
    m = {"message_id": _n[0] + 1000, "chat": {"id": tg, "type": chat_type}, "from": {"id": tg, "is_bot": is_bot}}
    if text is not None: m["text"] = text
    if doc: m["document"] = doc
    return {"update_id": uid or _n[0], "message": m}

def cb(tg, data, mid=7):
    _n[0] += 1
    return {"update_id": _n[0], "callback_query": {"id": "c", "from": {"id": tg}, "data": data,
            "message": {"message_id": mid, "chat": {"id": tg, "type": "private"}}}}


def make(resolver=None):
    db = MemoryDB()
    svc = Service(db, resolver or (lambda ids: ({i: META[i] for i in ids if i in META}, set())))
    runner = JobRunner(svc)
    svc.enqueue = runner.enqueue
    tg = FakeTG()
    bot = Bot(svc, tg, web_url="https://site.example")
    runner.on_done = bot.notify_job
    return svc, bot, tg, runner


def link(svc, bot, user, tg_id):
    bot.handle_update(msg(tg_id, "/link " + svc.create_link_token(user)))


def vrow(svc, yt): return svc.db.select("videos", {"youtube_id": yt})[0]


class V01Preserved(unittest.TestCase):
    def test_url_parsing(self):
        for u in [f"https://www.youtube.com/watch?v={A}&t=10s", f"https://youtu.be/{A}?si=x", f"youtube.com/shorts/{A}",
                  f"https://www.youtube.com/live/{A}", f"https://m.youtube.com/embed/{A}"]:
            self.assertEqual(parse_video_id(u), A, u)

    def test_invalid_urls(self):
        for u in ["", "https://example.com/watch?v=aaaaaaaaaaa", "https://youtube.com/watch?v=short", "https://www.youtube.com/@x", "nope"]:
            self.assertIsNone(parse_video_id(u), u)
        self.assertEqual(parse_duration("PT1H2M3S"), 3723)

    def test_srt_vtt_plain(self):
        r = parse_transcript(SRT)
        self.assertEqual((r["timing"], len(r["segments"])), ("segment", 2))
        v = parse_transcript("WEBVTT\n\n00:05.500 --> 00:08.000\nHi <c>friend</c>")
        self.assertEqual((v["segments"][0]["text"], v["segments"][0]["start"]), ("Hi friend", 5.5))
        p = parse_transcript("Just words.\n\nMore words.")
        self.assertEqual(p["timing"], "none")
        self.assertIsNone(p["segments"][0]["start"])

    def test_project_and_reuse_via_service(self):
        svc, *_ = make()
        p = svc.create_project("u1", "Money")
        r = svc.add_videos("u1", p["id"], [url(A)])
        self.assertTrue(r[0]["ok"])
        p2 = svc.create_project("u1", "Other")
        r2 = svc.add_videos("u1", p2["id"], [url(A)])
        self.assertTrue(r2[0]["reused"])
        self.assertEqual(len(svc.db.select("videos")), 1)


class TranscriptRules(unittest.TestCase):
    def test_malformed_and_empty_rejected_with_clear_messages(self):
        for bad in ["", "   ", "1\nnot a time --> also not\nHello"]:
            with self.assertRaises(TranscriptError):
                parse_transcript(bad)
        with self.assertRaises(TranscriptError) as c:
            parse_transcript("1\nxx --> yy\nHello")
        self.assertIn("timestamps", str(c.exception))
        with self.assertRaises(TranscriptError):
            parse_transcript("abc\x00def")

    def test_timestamps_preserved_exactly(self):
        s = parse_transcript(SRT)["segments"]
        self.assertAlmostEqual(s[0]["start"], 1122.3)
        self.assertAlmostEqual(s[0]["end"], 1125.0)
        self.assertAlmostEqual(s[1]["end"], 1129.5)

    def test_untimed_never_gets_timestamps(self):
        svc, bot, tg, run = make()
        p = svc.create_project("u", "P")
        v = svc.add_videos("u", p["id"], [url(A)])[0]["video"]
        svc.add_transcript("u", v["id"], "Plain words here.\n\nMore words.")
        tx = svc.latest_transcript("u", v["id"])
        self.assertEqual(tx["timing"], "none")
        self.assertTrue(all(s["start"] is None and s["end"] is None for s in tx["segments"]))
        a = audit_transcript(tx)
        self.assertFalse(a["timestamp_ready"])
        self.assertEqual(a["issues"][0]["code"], "untimed")

    def test_upload_validation(self):
        svc, *_ = make()
        p = svc.create_project("u", "P")
        v = svc.add_videos("u", p["id"], [url(A)])[0]["video"]
        for data, name, status in [(b"x" * (MAX_TRANSCRIPT_BYTES + 1), "a.srt", 413), (SRT.encode(), "a.exe", 415),
                                   (b"\xff\xfe\x00bad", "a.txt", 415)]:
            with self.assertRaises(ServiceError) as c:
                svc.add_transcript("u", v["id"], data, name)
            self.assertEqual(c.exception.status, status)

    def test_provenance_stored(self):
        svc, *_ = make()
        p = svc.create_project("u", "P")
        v = svc.add_videos("u", p["id"], [url(A)])[0]["video"]
        svc.add_transcript("u", v["id"], SRT.encode(), "talk.srt")
        row = svc.db.select("transcripts")[0]
        self.assertEqual((row["source"], row["timing"], row["provenance"]["filename"]), ("user_file", "segment", "talk.srt"))


class Onboarding(unittest.TestCase):
    def test_unlinked_start_is_cinematic_and_explains_linking(self):
        svc, bot, tg, _ = make()
        bot.handle_update(msg(1, "/start"))
        self.assertIn("C L I P", tg.last)
        self.assertIn("link your account", tg.last)

    def test_unlinked_users_cannot_reach_data(self):
        svc, bot, tg, _ = make()
        svc.create_project("u", "Secret Project")
        for c in ["/projects", "/history", "/analyze", "/settings", "/addvideo " + url(A)]:
            bot.handle_update(msg(1, c))
            self.assertNotIn("Secret Project", tg.last)
        bot.handle_update(cb(1, "pl:0"))
        self.assertNotIn("Secret Project", tg.last)
        self.assertEqual(svc.db.select("videos"), [])

    def test_link_success_and_home(self):
        svc, bot, tg, _ = make()
        link(svc, bot, "u1", 1)
        self.assertIn("ACCOUNT LINKED", tg.texts())
        self.assertIn("Find the moment", tg.last)
        self.assertEqual(svc.get_link(1)["user_id"], "u1")


class Linking(unittest.TestCase):
    def test_token_single_use(self):
        svc, *_ = make()
        t = svc.create_link_token("u1")
        self.assertEqual(svc.consume_link_token(t, 1, 1), "u1")
        self.assertIsNone(svc.consume_link_token(t, 2, 2))

    def test_token_expires(self):
        svc, *_ = make()
        t = svc.create_link_token("u1")
        real = svc.clock
        svc.clock = lambda: real() + timedelta(seconds=601)
        self.assertIsNone(svc.consume_link_token(t, 1, 1))

    def test_wrong_and_garbage_tokens(self):
        svc, *_ = make()
        svc.create_link_token("u1")
        for t in ["nope", "", None, "x" * 500]:
            self.assertIsNone(svc.consume_link_token(t, 1, 1))

    def test_token_not_stored_in_plain_text(self):
        svc, *_ = make()
        t = svc.create_link_token("u1")
        self.assertNotIn(t, str(svc.db.select("link_tokens")))

    def test_deep_link_and_code_message_deleted(self):
        svc, bot, tg, _ = make()
        bot.handle_update(msg(5, "/start link_" + svc.create_link_token("u9")))
        self.assertEqual(svc.get_link(5)["user_id"], "u9")
        self.assertTrue(tg.deleted)

    def test_brute_force_is_rate_limited(self):
        svc, bot, tg, _ = make()
        for _ in range(5):
            bot.handle_update(msg(1, "/link guess"))
        bot.handle_update(msg(1, "/link " + svc.create_link_token("u1")))
        self.assertIsNone(svc.get_link(1))
        self.assertIn("Too many link attempts", tg.last)

    def test_username_alone_grants_nothing(self):
        svc, bot, tg, _ = make()
        svc.create_project("u1", "Mine")
        u = msg(77, "/projects"); u["message"]["from"]["username"] = "the_owner"
        bot.handle_update(u)
        self.assertNotIn("Mine", tg.last)

    def test_unlink(self):
        svc, bot, tg, _ = make()
        link(svc, bot, "u1", 1)
        bot.handle_update(cb(1, "uc"))
        self.assertIsNone(svc.get_link(1))


class ProjectsAndUrls(unittest.TestCase):
    def setUp(self):
        self.svc, self.bot, self.tg, self.run = make()
        link(self.svc, self.bot, "u1", 1)

    def test_new_project_flow(self):
        self.bot.handle_update(msg(1, "/newproject"))
        self.assertIn("NEW PROJECT", self.tg.last)
        self.bot.handle_update(msg(1, "Psychology of money"))
        self.assertEqual([p["name"] for p in self.svc.list_projects("u1")], ["Psychology of money"])
        self.assertIn("Psychology of money", self.tg.last)

    def test_multiple_urls_in_one_message_with_one_invalid(self):
        self.bot.handle_update(msg(1, "/addvideo"))
        self.bot.handle_update(msg(1, f"{url(A)} {url(B_)}\n{url(C)} https://example.com/nope"))
        self.assertEqual(len(self.svc.db.select("videos")), 3)
        self.assertIn("<b>3</b> added", self.tg.last)
        self.assertIn("<b>1</b> rejected", self.tg.last)

    def test_pasting_a_link_anywhere_adds_it(self):
        self.bot.handle_update(msg(1, "look at this " + url(A)))
        self.assertEqual(len(self.svc.db.select("videos")), 1)
        self.assertEqual(self.svc.list_projects("u1")[0]["name"], "My first project")

    def test_invalid_only_is_rejected_cleanly(self):
        p = self.svc.create_project("u1", "P")
        r = self.svc.add_videos("u1", p["id"], ["https://example.com/x", "banana"])
        self.assertTrue(all(not x["ok"] for x in r))
        self.assertEqual(self.svc.db.select("videos"), [])
        with self.assertRaises(ServiceError):
            self.svc.add_videos("u1", p["id"], ["   "])
        with self.assertRaises(ServiceError):
            self.svc.add_videos("u1", p["id"], [url(A)] * 21)

    def test_duplicates(self):
        p = self.svc.create_project("u1", "P")
        r = self.svc.add_videos("u1", p["id"], [url(A), f"https://www.youtube.com/watch?v={A}"])
        self.assertTrue(r[1]["duplicate"])
        self.assertEqual(len(self.svc.db.select("videos")), 1)
        self.assertEqual(len(self.svc.db.select("project_videos")), 1)
        q = self.svc.create_project("u1", "Q")
        self.svc.add_videos("u1", q["id"], [url(A)])
        self.assertEqual(len(self.svc.db.select("videos")), 1)
        self.assertEqual(len(self.svc.db.select("project_videos")), 2)

    def test_special_characters_are_escaped(self):
        p = self.svc.create_project("u1", "<b>Evil</b> & co")
        text, _ = ui.project(p, [])
        self.assertIn("&lt;b&gt;Evil&lt;/b&gt; &amp; co", text)

    def test_sync_website_and_telegram(self):
        self.bot.handle_update(msg(1, "/newproject From Telegram"))
        self.assertIn("From Telegram", [p["name"] for p in self.svc.list_projects("u1")])
        p = self.svc.create_project("u1", "From Website")
        self.bot.handle_update(msg(1, "/projects"))
        self.assertIn("From Website", str(self.tg.last_kb))
        v = self.svc.add_videos("u1", p["id"], [url(A)])[0]["video"]
        self.bot.handle_update(cb(1, f"pv:{p['id']}:0"))
        self.assertIn("Title " + A, str(self.tg.last_kb))
        self.svc.add_transcript("u1", v["id"], SRT)
        self.svc.request_analysis("u1", v["id"])
        self.run.drain()
        self.bot.handle_update(cb(1, "h:0"))
        self.assertIn("Title " + A, str(self.tg.last_kb))


class KeyFreeMode(unittest.TestCase):
    def boom(self, *a, **k): raise AssertionError("API must not be called without a key")

    def test_no_key_no_oembed_stores_unverified_without_inventing(self):
        svc, *_ = make(MetadataResolver(None, api_fetch=self.boom, oembed_fetch=lambda i: None))
        p = svc.create_project("u", "P")
        r = svc.add_videos("u", p["id"], [url(A), f"{url(B_)} | My own title"])
        a, b = r[0]["video"], r[1]["video"]
        self.assertEqual((a["title"], a["channel_name"], a["metadata_source"]), (None, None, "manual"))
        self.assertEqual((b["title"], b["metadata_source"]), ("My own title", "manual"))
        self.assertFalse(r[0]["verified"])
        text, _ = ui.add_report(p, r)
        self.assertIn("unverified", text)

    def test_oembed_fallback_is_marked(self):
        svc, *_ = make(MetadataResolver(None, api_fetch=self.boom, oembed_fetch=lambda i: {"title": "T", "channel_name": "C", "source": "oembed"}))
        p = svc.create_project("u", "P")
        v = svc.add_videos("u", p["id"], [url(A) + " | ignored typed title"])[0]["video"]
        self.assertEqual((v["title"], v["metadata_source"]), ("T", "oembed"))

    def test_quota_error_degrades_to_oembed(self):
        def quota(ids, key): raise QuotaError()
        found, rejected = MetadataResolver("k", api_fetch=quota, oembed_fetch=lambda i: {"title": "T", "source": "oembed"})([A])
        self.assertEqual(found[A]["source"], "oembed")
        self.assertEqual(rejected, set())

    def test_api_key_present_rejects_unavailable_videos(self):
        svc, *_ = make(MetadataResolver("k", api_fetch=lambda ids, k: {A: META[A]}, oembed_fetch=lambda i: None))
        p = svc.create_project("u", "P")
        r = svc.add_videos("u", p["id"], [url(A), url(B_)])
        self.assertTrue(r[0]["ok"])
        self.assertFalse(r[1]["ok"])

    def test_transcript_upload_works_without_any_youtube_access(self):
        svc, *_ = make(MetadataResolver(None, oembed_fetch=lambda i: None))
        p = svc.create_project("u", "P")
        v = svc.add_videos("u", p["id"], [url(A)])[0]["video"]
        self.assertEqual(svc.add_transcript("u", v["id"], SRT)["timing"], "segment")


class TelegramTranscripts(unittest.TestCase):
    def setUp(self):
        self.svc, self.bot, self.tg, self.run = make()
        link(self.svc, self.bot, "u1", 1)

    def doc(self, name="talk.srt", size=100, fid="f1"):
        return {"file_id": fid, "file_name": name, "file_size": size}

    def test_srt_upload_preserves_timestamps(self):
        self.bot.handle_update(msg(1, url(A)))
        self.tg.files["f1"] = SRT.encode()
        self.bot.handle_update(msg(1, doc=self.doc()))
        tx = self.svc.db.select("transcripts")[0]
        self.assertAlmostEqual(tx["segments"][0]["start"], 1122.3)
        self.assertIn("SCRIPT LOCKED", self.tg.last)
        self.assertIn("timestamps preserved", self.tg.last)

    def test_untimed_upload_says_so(self):
        self.bot.handle_update(msg(1, url(A)))
        self.tg.files["f1"] = b"Only words, no times."
        self.bot.handle_update(msg(1, doc=self.doc("a.txt")))
        self.assertIn("none invented", self.tg.last)

    def test_pasted_transcript_via_button_flow(self):
        self.bot.handle_update(msg(1, url(A)))
        vid = vrow(self.svc, A)["id"]
        self.bot.handle_update(cb(1, f"tx:{vid}"))
        self.assertIn("SCRIPT", self.tg.last)
        self.bot.handle_update(msg(1, SRT))
        self.assertEqual(len(self.svc.db.select("transcripts")), 1)

    def test_picker_when_several_videos_wait(self):
        self.bot.handle_update(msg(1, f"{url(A)} {url(B_)}"))
        self.tg.files["f1"] = SRT.encode()
        self.bot.handle_update(msg(1, doc=self.doc()))
        self.assertIn("Which reel", self.tg.last)
        target = vrow(self.svc, B_)["id"]
        self.bot.handle_update(cb(1, f"tf:{target}"))
        self.assertEqual(self.svc.db.select("transcripts")[0]["video_id"], target)

    def test_bad_files_rejected_politely(self):
        self.bot.handle_update(msg(1, url(A)))
        self.bot.handle_update(msg(1, doc=self.doc("virus.exe")))
        self.assertIn("Upload an .srt", self.tg.last)
        self.bot.handle_update(msg(1, doc=self.doc(size=MAX_TRANSCRIPT_BYTES + 1)))
        self.assertIn("too large", self.tg.last)
        self.tg.files["f2"] = b"1\nzz --> yy\nhello"
        self.bot.handle_update(msg(1, doc=self.doc("bad.srt", fid="f2")))
        self.assertIn("timestamps could be read", self.tg.last)
        self.assertEqual(self.svc.db.select("transcripts"), [])


class JobsAndNotifications(unittest.TestCase):
    def setUp(self):
        self.svc, self.bot, self.tg, self.run = make()
        link(self.svc, self.bot, "u1", 1)
        self.bot.handle_update(msg(1, url(A)))
        self.vid = vrow(self.svc, A)["id"]

    def test_without_transcript_waits_and_is_never_analysed(self):
        self.bot.handle_update(cb(1, f"an:{self.vid}"))
        job = self.svc.db.select("analysis_jobs")[0]
        self.assertEqual(job["status"], "waiting_for_transcript")
        self.assertIn("WAITING FOR TRANSCRIPT", self.tg.last)
        self.run.drain()
        self.assertEqual(self.svc.db.select("analysis_jobs")[0]["status"], "waiting_for_transcript")
        self.assertEqual(self.svc.db.select("analysis_results"), [])
        self.assertNotEqual(vrow(self.svc, A)["status"], "analysed")

    def test_transcript_releases_waiting_job_then_completes_and_notifies(self):
        self.bot.handle_update(cb(1, f"an:{self.vid}"))
        n = len(self.tg.calls)
        self.svc.add_transcript("u1", self.vid, SRT)
        self.assertEqual(self.svc.db.select("analysis_jobs")[0]["status"], "queued")
        self.run.drain()
        self.assertEqual(self.svc.db.select("analysis_jobs")[0]["status"], "completed")
        note = self.tg.calls[n]
        self.assertEqual(note[1], 1)
        self.assertIn("COMPLETED", note[2])
        self.assertIn("View report", str(note[3]))

    def test_status_progression_is_visible(self):
        self.svc.add_transcript("u1", self.vid, SRT)
        job, created = self.svc.request_analysis("u1", self.vid)
        self.assertEqual((job["status"], created), ("queued", True))
        self.assertIn("QUEUED", ui.job_card(job, vrow(self.svc, A))[0])
        again, created = self.svc.request_analysis("u1", self.vid)
        self.assertEqual((again["id"], created), (job["id"], False))
        self.run.drain()
        self.bot.handle_update(cb(1, f"jr:{job['id']}"))
        self.assertIn("DAILIES REPORT", self.tg.last)
        self.assertIn("I won’t fake them", self.tg.last)  # honest: no AI configured, no fake clips
        self.assertEqual(self.svc.db.select("analysis_results")[0]["payload"]["clips"], [])

    def test_notifications_can_be_switched_off(self):
        self.bot.handle_update(cb(1, "sn"))
        self.svc.add_transcript("u1", self.vid, SRT)
        self.svc.request_analysis("u1", self.vid)
        n = len(self.tg.calls)
        self.run.drain()
        self.assertEqual(len(self.tg.calls), n)

    def test_failure_is_visible_and_notified(self):
        self.svc.add_transcript("u1", self.vid, SRT)
        original = pipeline.audit_transcript
        pipeline.audit_transcript = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
        try:
            self.svc.request_analysis("u1", self.vid)
            self.run.drain()
        finally:
            pipeline.audit_transcript = original
        job = self.svc.db.select("analysis_jobs")[0]
        self.assertEqual(job["status"], "failed")
        self.assertIn("boom", job["error"])
        self.assertIn("FAILED", self.tg.last)

    def test_recover_requeues_after_restart(self):
        self.svc.add_transcript("u1", self.vid, SRT)
        job, _ = self.svc.request_analysis("u1", self.vid)
        self.run.q.get_nowait()  # simulate lost in-memory queue
        self.run.recover()
        self.run.drain()
        self.assertEqual(self.svc.get_job("u1", job["id"])["status"], "completed")

    def test_job_not_run_twice(self):
        self.svc.add_transcript("u1", self.vid, SRT)
        job, _ = self.svc.request_analysis("u1", self.vid)
        pipeline.run_job(self.svc, job["id"])
        self.assertIsNone(pipeline.run_job(self.svc, job["id"]))
        self.assertEqual(len(self.svc.db.select("analysis_results")), 1)


class TimestampValidation(unittest.TestCase):
    def tx(self, segs): return {"timing": "segment", "segments": [{"start": a, "end": b, "text": "x y"} for a, b in segs]}

    def test_audit_flags_problems(self):
        a = audit_transcript(self.tx([(0, 5), (4, 9), (9, 8), (200, 210)]), duration=100)
        codes = {i["code"] for i in a["issues"]}
        self.assertTrue({"overlap", "bad_range", "gap", "beyond_duration"} <= codes)
        self.assertFalse(a["timestamp_ready"])

    def test_clean_audit(self):
        a = audit_transcript(self.tx([(0, 5), (5, 9)]), duration=100)
        self.assertTrue(a["timestamp_ready"])
        self.assertEqual(a["timed_seconds"], 9.0)

    def test_clip_bounds(self):
        t = self.tx([(0, 10), (10, 20), (20, 30)])
        ok = validate_clip_bounds(11, 25, t, duration=30, min_len=5)
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["snapped"], {"start": 10, "end": 30, "level": "segment"})
        self.assertFalse(validate_clip_bounds(20, 10, t)["ok"])
        self.assertFalse(validate_clip_bounds(0, 99, t, duration=30)["ok"])
        self.assertFalse(validate_clip_bounds(0, 5, {"timing": "none", "segments": []})["ok"])


class Security(unittest.TestCase):
    def setUp(self):
        self.svc, self.bot, self.tg, self.run = make()
        link(self.svc, self.bot, "A", 1)
        link(self.svc, self.bot, "B", 2)
        self.p = self.svc.create_project("A", "A-Secret-Project")
        self.v = self.svc.add_videos("A", self.p["id"], [url(A)])[0]["video"]
        self.svc.add_transcript("A", self.v["id"], SRT)
        self.job, _ = self.svc.request_analysis("A", self.v["id"])
        self.run.drain()
        self.tg.calls.clear()

    def test_service_blocks_cross_user_access(self):
        for fn in [lambda: self.svc.get_project("B", self.p["id"]), lambda: self.svc.list_project_videos("B", self.p["id"]),
                   lambda: self.svc.get_video("B", self.v["id"]), lambda: self.svc.add_transcript("B", self.v["id"], SRT),
                   lambda: self.svc.request_analysis("B", self.v["id"]), lambda: self.svc.get_job("B", self.job["id"]),
                   lambda: self.svc.get_result("B", self.job["id"]),
                   lambda: self.svc.add_videos("B", self.p["id"], [url(B_)])]:
            with self.assertRaises(ServiceError) as c:
                fn()
            self.assertEqual(c.exception.status, 404)
        self.assertEqual(self.svc.list_projects("B"), [])
        self.assertEqual(self.svc.list_jobs("B"), [])

    def test_telegram_buttons_cannot_reach_other_users_data(self):
        for data in [f"p:{self.p['id']}", f"pv:{self.p['id']}:0", f"av:{self.p['id']}", f"v:{self.v['id']}",
                     f"tx:{self.v['id']}", f"an:{self.v['id']}", f"aa:{self.p['id']}", f"j:{self.job['id']}",
                     f"jr:{self.job['id']}", f"am:{self.p['id']}"]:
            self.bot.handle_update(cb(2, data))
            out = self.tg.texts()
            self.assertNotIn("A-Secret-Project", out, data)
            self.assertNotIn("Title " + A, out, data)
            self.assertNotIn("Hello there", out, data)
        self.assertEqual(len(self.svc.db.select("analysis_jobs")), 1)

    def test_transcripts_are_private_even_for_a_shared_video(self):
        pb = self.svc.create_project("B", "B project")
        vb = self.svc.add_videos("B", pb["id"], [url(A)])[0]["video"]
        self.assertEqual(vb["id"], self.v["id"])  # stored once
        self.assertEqual(self.svc.list_project_videos("B", pb["id"])[0]["status"], "needs_transcript")
        self.assertIsNone(self.svc.latest_transcript("B", vb["id"]))
        job, _ = self.svc.request_analysis("B", vb["id"])
        self.assertEqual(job["status"], "waiting_for_transcript")
        self.assertIsNone(self.svc.get_result("B", job["id"]))

    def test_tampered_callbacks_do_not_crash_or_leak(self):
        for data in ["p:../../etc", "v:" + "x" * 50, "pv::", "pl:-5", "pl:abc", "zz:1", "tf:abc", "", "j:'; drop table"]:
            self.bot.handle_update(cb(2, data))
        self.assertNotIn("A-Secret-Project", self.tg.texts())

    def test_groups_and_bots_are_ignored(self):
        self.bot.handle_update(msg(1, "/projects", chat_type="group"))
        self.bot.handle_update(msg(1, "/projects", is_bot=True))
        self.assertEqual(self.tg.calls, [])

    def test_redelivered_update_handled_once(self):
        u = msg(1, "/projects", uid=9999)
        self.bot.handle_update(u)
        self.bot.handle_update(u)
        self.assertEqual(len(self.tg.calls), 1)

    def test_no_internal_errors_in_security_scenarios(self):
        self.bot.handle_update(cb(2, f"p:{self.p['id']}"))
        self.bot.handle_update(cb(1, f"jr:{self.job['id']}"))
        self.assertNotIn("went wrong on our side", self.tg.texts())

    def test_message_rate_limit(self):
        for _ in range(31):
            self.bot.handle_update(msg(1, "/help"))
        self.assertIn("Easy there", self.tg.last)

    def test_webhook_secret(self):
        try:
            import main
        except (Exception, SystemExit) as exc:
            self.skipTest(f"cannot import main.py here ({type(exc).__name__}: needs fastapi, supabase and a configured .env)")
        main.WEBHOOK_SECRET = "s3cret"
        self.assertTrue(main.valid_webhook_secret("s3cret"))
        self.assertFalse(main.valid_webhook_secret("wrong"))
        self.assertFalse(main.valid_webhook_secret(None))


class Cinematic(unittest.TestCase):
    def setUp(self):
        self.svc, self.bot, self.tg, self.run = make()
        link(self.svc, self.bot, "u1", 1)
        for i in range(8):
            self.bot.handle_update(msg(1, f"/newproject Project number {i} " + "very long name " * 6))
        self.bot.handle_update(msg(1, f"{url(A)} {url(B_)}"))
        v = vrow(self.svc, A)
        self.svc.add_transcript("u1", v["id"], SRT)
        job, _ = self.svc.request_analysis("u1", v["id"])
        self.run.drain()
        for d in ["m", "pl:0", "pl:1", "pn", "av:" + self.svc.list_projects("u1")[0]["id"], "st", "us", "hp", "h:0",
                  f"v:{v['id']}", f"jr:{job['id']}", f"j:{job['id']}", "sl:s", "sn"]:
            self.bot.handle_update(cb(1, d))
        self.bot.handle_update(msg(1, "/settings"))
        self.bot.handle_update(msg(1, "/help"))

    def keyboards(self):
        return [c[3] for c in self.tg.calls if c[3]]

    def test_no_internal_errors_reached_the_user(self):
        self.assertNotIn("went wrong on our side", self.tg.texts())
        self.assertIn("SETTINGS", self.tg.texts())

    def test_every_button_is_valid_for_telegram(self):
        self.assertGreater(len(self.keyboards()), 10)
        for kb in self.keyboards():
            for row in kb:
                self.assertTrue(1 <= len(row) <= 3, row)
                for b in row:
                    self.assertTrue(b["text"])
                    self.assertTrue(("callback_data" in b) != ("url" in b))
                    self.assertLessEqual(len(b.get("callback_data", "").encode()), 64)

    def test_messages_fit_telegram_limit_and_have_the_brand(self):
        for c in self.tg.calls:
            self.assertLessEqual(len(c[2]), 4096)
        self.assertIn("C L I P", self.tg.texts())

    def test_all_statuses_have_distinct_cinematic_labels(self):
        # the 7 required statuses plus "Transcribing" (added in v0.4 for automatic transcription)
        want = ["Received", "Validating", "Waiting for transcript", "Queued", "Transcribing", "Analysing", "Completed", "Failed"]
        self.assertEqual([ui.STATUS[k][1] for k in ui.STATUS], want)
        self.assertEqual(len({ui.status_line(k) for k in ui.STATUS}), 8)
        self.assertEqual(ui.strip("completed"), "▰▰▰▰▰▰")

    def test_timecode_format(self):
        self.assertEqual(ui.tc(1122.3), "00:18:42.300")
        self.assertEqual(ui.tc(0), "00:00:00.000")

    def test_clip_card_formatting_is_ready_for_later(self):
        t = ui.clip_card({"start": 1122.3, "end": 1171.8, "title": "T", "hook": "H", "confidence": "High"})
        self.assertIn("00:18:42.300 → 00:19:31.800", t)
        self.assertIn("49.5s", t)


if __name__ == "__main__":
    unittest.main()
