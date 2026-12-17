"""v0.3 regression tests: one or more per defect found in the v0.2 audit (see AUDIT_v0.2.md)."""
import json
import re
import shutil
import subprocess
import unittest

import selfcheck
import ui
from bot import Bot
from db import MemoryDB, parse_ts
from selfcheck import check_env, describe_error, friendly_db_error, key_role, missing_tables
from service import Service, ServiceError
from tg import COMMANDS, Telegram, TelegramError
from test_v02 import A, B_, SRT, FakeTG, cb, link, make, msg, url, vrow


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def jwt(role):
    import base64
    b = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return f"{b({'alg': 'HS256'})}.{b({'role': role})}.sig"


class FakeResp:
    def __init__(self, data): self._d = data
    def json(self): return self._d


class FakeHttp:
    """Scripted Telegram: each entry is a result dict or an error string."""
    def __init__(self, script): self.script, self.sent = list(script), []
    def post(self, url, json=None, timeout=None):
        self.sent.append((url.rsplit("/", 1)[-1], json))
        r = self.script.pop(0) if self.script else {"message_id": 1}
        return FakeResp({"ok": False, "description": r} if isinstance(r, str) else {"ok": True, "result": r})


# ---------- Telegram client ----------
class TelegramClient(unittest.TestCase):
    def test_send_without_keyboard_omits_reply_markup(self):
        h = FakeHttp([{"message_id": 1}]); Telegram("T", http=h).send(1, "hi")
        self.assertNotIn("reply_markup", h.sent[0][1])

    def test_edit_without_keyboard_clears_old_buttons(self):
        h = FakeHttp([{}]); Telegram("T", http=h).edit(1, 2, "hi")
        self.assertEqual(h.sent[0][1]["reply_markup"], {"inline_keyboard": []})

    def test_rejected_url_button_is_dropped_and_screen_still_arrives(self):
        h = FakeHttp(["Bad Request: BUTTON_URL_INVALID", {"message_id": 5}])
        kb = [[{"text": "Open", "url": "http://localhost:8000"}], [{"text": "Home", "callback_data": "m"}]]
        self.assertEqual(Telegram("T", http=h).send(1, "hi", kb)["message_id"], 5)
        retry = h.sent[1][1]["reply_markup"]["inline_keyboard"]
        self.assertEqual(retry, [[{"text": "Home", "callback_data": "m"}]])

    def test_unparseable_html_falls_back_to_plain_text(self):
        h = FakeHttp(["Bad Request: can't parse entities: Unsupported start tag", {"message_id": 5}])
        Telegram("T", http=h).send(1, "<b>Hello</b> &amp; <weird>")
        self.assertNotIn("parse_mode", h.sent[1][1])
        self.assertNotIn("<", h.sent[1][1]["text"])
        self.assertIn("Hello & ", h.sent[1][1]["text"])

    def test_not_modified_is_ignored_other_errors_raise(self):
        Telegram("T", http=FakeHttp(["Bad Request: message is not modified"])).edit(1, 2, "x")
        with self.assertRaises(TelegramError):
            Telegram("T", http=FakeHttp(["Forbidden: bot was blocked"])).send(1, "x")

    def test_retries_are_bounded(self):
        h = FakeHttp(["BUTTON_URL_INVALID"] * 10)
        with self.assertRaises(TelegramError):
            Telegram("T", http=h).send(1, "x", [[{"text": "a", "url": "http://x"}]])
        self.assertLessEqual(len(h.sent), 3)


class UrlButtons(unittest.TestCase):
    def test_safe_url(self):
        for good in ["https://abc-8000.app.github.dev", "https://site.example/x"]:
            self.assertTrue(ui.safe_url(good), good)
        for bad in ["", None, "http://site.example", "https://localhost:8000", "https://127.0.0.1", "https://192.168.1.5", "https://intranet", "javascript:x"]:
            self.assertFalse(ui.safe_url(bad), bad)

    def test_home_after_linking_works_even_with_a_bad_public_url(self):
        for bad in ["http://localhost:8000", "http://abc.example", "garbage"]:
            svc, bot, tg, _ = make()
            bot.web_url = ""  # what Bot.__init__ does
            bot2 = Bot(svc, tg, web_url=bad)
            self.assertEqual(bot2.web_url, "")
            link(svc, bot2, "u1", 1)
            self.assertIn("Find the moment", tg.last)
            self.assertNotIn("url", str(tg.last_kb))


# ---------- timestamps ----------
class TimestampParsing(unittest.TestCase):
    def test_postgres_formats(self):
        for s in ["2026-12-13T10:00:00.12345+00:00", "2026-12-13T10:00:00.123456789+00", "2026-12-13 10:00:00Z",
                  "2026-12-13T10:00:00+0000", "2026-12-13T10:00:00"]:
            self.assertEqual(parse_ts(s).year, 2026, s)
            self.assertIsNotNone(parse_ts(s).tzinfo)
        with self.assertRaises(ValueError):
            parse_ts("yesterday")

    def test_link_with_postgres_style_expiry_still_works(self):
        svc, *_ = make()
        t = svc.create_link_token("u1")
        svc.db.update("link_tokens", {"user_id": "u1"}, {"expires_at": "2099-01-01 00:00:00.12345+00"})
        self.assertEqual(svc.consume_link_token(t, 1, 1), "u1")

    def test_garbage_expiry_is_rejected_not_crashed(self):
        svc, *_ = make()
        t = svc.create_link_token("u1")
        svc.db.update("link_tokens", {"user_id": "u1"}, {"expires_at": "???"})
        self.assertIsNone(svc.consume_link_token(t, 1, 1))


# ---------- config & database self-check ----------
class Config(unittest.TestCase):
    good = {"SUPABASE_URL": "https://x.supabase.co", "SUPABASE_ANON_KEY": jwt("anon"), "SUPABASE_SECRET_KEY": jwt("service_role")}

    def test_key_roles(self):
        self.assertEqual(key_role("sb_secret_abc"), "secret")
        self.assertEqual(key_role("sb_publishable_abc"), "publishable")
        self.assertEqual(key_role(jwt("service_role")), "service_role")
        self.assertEqual(key_role(jwt("anon")), "anon")
        self.assertEqual(key_role("garbage"), "unknown")

    def test_good_config(self):
        self.assertEqual(check_env(self.good)[0], [])
        self.assertEqual(check_env({**self.good, "SUPABASE_SECRET_KEY": "sb_secret_x"})[0], [])
        self.assertEqual(check_env({**self.good, "SUPABASE_SECRET_KEY": "", "SUPABASE_SERVICE_KEY": jwt("service_role")})[0], [])

    def test_anon_key_in_secret_slot_is_caught(self):
        for k in [jwt("anon"), "sb_publishable_zzz"]:
            problems, _ = check_env({**self.good, "SUPABASE_SECRET_KEY": k})
            self.assertTrue(any("public" in p for p in problems), k)
        problems, _ = check_env({**self.good, "SUPABASE_SECRET_KEY": self.good["SUPABASE_ANON_KEY"]})
        self.assertTrue(problems)

    def test_missing_values_named_clearly(self):
        problems, _ = check_env({})
        text = " ".join(problems)
        for name in ["SUPABASE_URL", "SUPABASE_ANON_KEY", "SUPABASE_SECRET_KEY"]:
            self.assertIn(name, text)

    def test_telegram_warnings_and_webhook_rules(self):
        _, w = check_env({**self.good, "TELEGRAM_BOT_TOKEN": "t", "PUBLIC_URL": "http://x"})
        self.assertEqual(len(w), 4)  # username, https, no GEMINI_API_KEY, open registration
        p, _ = check_env({**self.good, "TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_MODE": "webhook"})
        self.assertTrue(any("webhook" in x for x in p))
        self.assertEqual(check_env({**self.good})[0], [])  # youtube key never required

    def test_missing_tables_detects_gaps(self):
        class Broken(MemoryDB):
            def select(self, table, *a, **k):
                if table == "telegram_links": raise RuntimeError('relation "telegram_links" does not exist')
                if k.get("cols") == "channel_name,metadata_source": raise RuntimeError("column does not exist")
                return super().select(table, *a, **k)
        db = Broken(); db.insert("schema_migrations", {"version": selfcheck.EXPECTED_SCHEMA})
        gaps = missing_tables(db)
        self.assertIn("telegram_links (missing)", gaps)
        self.assertTrue(any(g.startswith("videos (missing columns") for g in gaps))
        ok = MemoryDB(); ok.insert("schema_migrations", {"version": selfcheck.EXPECTED_SCHEMA})
        self.assertEqual(missing_tables(ok), [])
        old = MemoryDB(); old.insert("schema_migrations", {"version": "0.4"})      # database behind the code
        self.assertTrue(any("expects" in g for g in missing_tables(old)))

    def test_error_mapping(self):
        self.assertIn("migration_v02", friendly_db_error(RuntimeError('relation "x" does not exist')))
        self.assertIn("migration_v02", friendly_db_error(RuntimeError("PGRST205 Could not find the table")))
        self.assertIn("secret", friendly_db_error(RuntimeError("new row violates row-level security policy")))
        self.assertIn("secret", friendly_db_error(RuntimeError("Invalid API key")))
        self.assertIsNone(friendly_db_error(ValueError("something else")))
        status, msg = describe_error(ValueError("secret internals"), "abc123")
        self.assertEqual(status, 500)
        self.assertIn("abc123", msg)
        self.assertNotIn("secret internals", msg)
        self.assertEqual(describe_error(RuntimeError("42P01"))[0], 503)


class ErrorsReachTheUserUsefully(unittest.TestCase):
    def setUp(self):
        self.svc, self.bot, self.tg, self.run = make()
        link(self.svc, self.bot, "u1", 1)

    def test_missing_table_gives_setup_instructions(self):
        self.svc.list_projects = lambda u: (_ for _ in ()).throw(RuntimeError('relation "projects" does not exist'))
        self.bot.handle_update(msg(1, "/projects"))
        self.assertIn("migration_v02.sql", self.tg.last)
        self.assertRegex(self.tg.last, r"ref [0-9a-f]{6}")

    def test_unknown_crash_is_generic_with_reference_and_no_internals(self):
        self.svc.list_projects = lambda u: (_ for _ in ()).throw(RuntimeError("password=hunter2"))
        self.bot.handle_update(msg(1, "/projects"))
        self.assertIn("Something went wrong", self.tg.last)
        self.assertNotIn("hunter2", self.tg.last)

    def test_crash_in_a_button_also_reports(self):
        self.svc.list_projects = lambda u: (_ for _ in ()).throw(RuntimeError("boom"))
        self.bot.handle_update(cb(1, "pl:0"))
        self.assertIn("ref ", self.tg.last)


# ---------- Telegram commands ----------
class EveryCommandWorks(unittest.TestCase):
    def test_every_registered_command_responds_after_linking(self):
        svc, bot, tg, _ = make()
        link(svc, bot, "u1", 1)
        for cmd, _desc in COMMANDS + [("cancel", ""), ("analyse", "")]:
            before = len(tg.calls)
            bot.handle_update(msg(1, "/" + cmd))
            self.assertGreater(len(tg.calls), before, cmd)
            self.assertNotIn("Something went wrong", tg.last, cmd)
            self.assertNotIn("CUT!", tg.last, cmd)

    def test_commands_with_botname_suffix_and_args(self):
        svc, bot, tg, _ = make()
        link(svc, bot, "u1", 1)
        bot.handle_update(msg(1, "/newproject@ClipBot My project"))
        self.assertEqual(svc.list_projects("u1")[0]["name"], "My project")
        bot.handle_update(msg(1, f"/addvideo@ClipBot {url(A)}"))
        self.assertEqual(len(svc.db.select("videos")), 1)

    def test_commands_work_on_a_fresh_account_with_no_data(self):
        svc, bot, tg, _ = make()
        link(svc, bot, "u1", 1)
        for c in ["/history", "/analyze", "/settings", "/projects"]:
            bot.handle_update(msg(1, c))
            self.assertNotIn("went wrong", tg.last, c)

    def test_full_post_link_journey(self):
        svc, bot, tg, run = make()
        link(svc, bot, "u1", 1)
        bot.handle_update(cb(1, "pn")); bot.handle_update(msg(1, "Journey"))
        bot.handle_update(msg(1, url(A)))
        tg.files["f"] = SRT.encode()
        bot.handle_update(msg(1, doc={"file_id": "f", "file_name": "a.srt", "file_size": 10}))
        vid = vrow(svc, A)["id"]
        bot.handle_update(cb(1, f"an:{vid}")); run.drain()
        job = svc.db.select("analysis_jobs")[0]
        bot.handle_update(cb(1, f"jr:{job['id']}"))
        self.assertIn("DAILIES REPORT", tg.last)
        self.assertNotIn("went wrong", tg.texts())


# ---------- honest labelling ----------
class HonestLabels(unittest.TestCase):
    def test_telegram_copy_does_not_promise_clip_detection(self):
        for text in [ui.welcome()[0], ui.help_screen()[0], ui.analyse_menu({"id": "p" * 36, "name": "P"}, [])[0]]:
            self.assertRegex(text, r"not available yet|isn.t available yet")
        self.assertNotIn("I find the moments", ui.welcome()[0])

    def test_website_has_no_stale_version_labels(self):
        js, html = read("app.js"), read("index.html")
        for stale in ["Arrives in", "v0.2", "v0.4", "v0.6"]:
            self.assertNotIn(stale, js + html)
        self.assertEqual(html.count('class="soon"'), 4)  # four unbuilt sections are marked
        self.assertIn("analysisPage", js)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_app_js_is_valid_javascript(self):
        self.assertEqual(subprocess.run(["node", "--check", "app.js"], capture_output=True).returncode, 0)

    def test_settings_do_not_pretend_clip_length_is_active(self):
        self.assertIn("when AI is set up", ui.settings({"notify": True, "clip_length": "m"})[0])


# ---------- reliability ----------
class Reliability(unittest.TestCase):
    def test_parallel_analysis_requests_do_not_create_two_jobs(self):
        class Racy(MemoryDB):
            """Simulates the unique index: a competing request inserted a job just before ours."""
            armed = True
            def insert(self, table, row):
                if table == "analysis_jobs" and self.armed:
                    self.armed = False
                    super().insert(table, {**row, "status": "queued"})
                    raise ValueError("duplicate key value violates unique constraint one_active_job_per_video")
                return super().insert(table, row)
        db = Racy()
        svc = Service(db, lambda ids: ({i: {"title": "T", "source": "oembed"} for i in ids}, set()))
        p = svc.create_project("u", "P")
        v = svc.add_videos("u", p["id"], [url(A)])[0]["video"]
        job, created = svc.request_analysis("u", v["id"])
        self.assertFalse(created)
        self.assertEqual(len(db.select("analysis_jobs")), 1)

    def test_readiness_check_does_not_download_transcript_bodies(self):
        class Spy(MemoryDB):
            calls = []
            def select(self, table, *a, **k):
                if table == "transcripts": Spy.calls.append(k.get("cols"))
                return super().select(table, *a, **k)
        svc = Service(Spy(), lambda ids: ({i: {"title": "T", "source": "oembed"} for i in ids}, set()))
        p = svc.create_project("u", "P")
        v = svc.add_videos("u", p["id"], [url(A)])[0]["video"]
        svc.add_transcript("u", v["id"], SRT)
        Spy.calls.clear()
        self.assertEqual(svc.list_project_videos("u", p["id"])[0]["status"], "transcript_ready")
        self.assertEqual(Spy.calls, ["video_id"])

    def test_link_code_flood_is_capped(self):
        svc, *_ = make()
        for _ in range(5):
            svc.create_link_token("u1")
        with self.assertRaises(ServiceError) as c:
            svc.create_link_token("u1")
        self.assertEqual(c.exception.status, 429)
        svc.create_link_token("u2")  # other users unaffected

    def test_project_creation_and_listing_roundtrip_across_users(self):
        svc, *_ = make()
        for name in ["One", "Two", "Three"]:
            svc.create_project("u1", name)
        svc.create_project("u2", "Other")
        self.assertEqual([p["name"] for p in svc.list_projects("u1")], ["Three", "Two", "One"])
        self.assertEqual([p["name"] for p in svc.list_projects("u2")], ["Other"])
        for bad in ["", "   ", None]:
            with self.assertRaises(ServiceError):
                svc.create_project("u1", bad)
        self.assertEqual(len(svc.create_project("u1", "x" * 500)["name"]), 120)

    def test_home_counts_are_correct(self):
        svc, bot, tg, run = make()
        link(svc, bot, "u1", 1)
        p = svc.create_project("u1", "P"); q = svc.create_project("u1", "Q")
        svc.add_videos("u1", p["id"], [url(A), url(B_)]); svc.add_videos("u1", q["id"], [url(A)])
        bot.handle_update(cb(1, "m"))
        self.assertIn("2 projects", tg.last)
        self.assertIn("2 reels", tg.last)  # shared video counted once


class MigrationFiles(unittest.TestCase):
    def test_v03_migration_covers_the_audit(self):
        sql = read("migration_v03.sql").lower()
        for needle in ["revoke all on all tables in schema public from anon, authenticated", "enable row level security",
                       "create unique index if not exists one_active_job_per_video", "pg_tables"]:
            self.assertIn(needle, sql)

    def test_v02_migration_is_rerunnable(self):
        sql = read("migration_v02.sql").lower()
        creates = re.findall(r"create table (?!if not exists)", sql)
        self.assertEqual(creates, [])

    def test_env_example_never_contains_real_secrets(self):
        for line in read(".env.example").splitlines():
            if "=" in line and not line.startswith("#"):
                k, v = line.strip().split("=", 1)
                self.assertTrue(v in ("", "polling", "free", "0", "gemini-3.5-flash-lite", "text", "1"), line)  # safe defaults only


if __name__ == "__main__":
    unittest.main()
