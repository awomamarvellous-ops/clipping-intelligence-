"""v0.3.1 regression tests: found from the first real deployment log."""
import logging
import unittest

import selfcheck
from db import MemoryDB
from selfcheck import RedactFilter, clean_env, describe_error, friendly_db_error, gap_advice, missing_tables, redact

TOKEN = "bot7653684371:AAGexampleexampleexampleexample12345"


def read(p):
    with open(p, encoding="utf-8") as f:
        return f.read()


class SecretsNeverReachLogs(unittest.TestCase):
    def test_bot_token_key_and_jwt_are_redacted(self):
        line = f'HTTP Request: POST https://api.telegram.org/{TOKEN}/setMyCommands "HTTP/1.1 200 OK"'
        self.assertNotIn("7653684371", redact(line))
        self.assertNotIn("sb_secret_abc123", redact("key=sb_secret_abc123XYZ"))
        self.assertIn("<jwt redacted>", redact("eyJhbGciOiJIUzI1NiJ9.eyJyb2xlIjoiYW5vbiJ9.c2lnbmF0dXJl"))
        self.assertEqual(redact("nothing secret here"), "nothing secret here")

    def test_filter_covers_messages_arguments_and_tracebacks(self):
        class Capture(logging.Handler):
            def __init__(self): super().__init__(); self.out = []
            def emit(self, r): self.out.append(self.format(r))
        h = Capture(); h.addFilter(RedactFilter()); h.setFormatter(logging.Formatter("%(message)s"))
        log = logging.getLogger("leaktest"); log.propagate = False; log.addHandler(h); log.setLevel(logging.INFO)
        log.info("url %s", f"https://api.telegram.org/{TOKEN}/x")
        try:
            raise RuntimeError(f"failed calling https://api.telegram.org/{TOKEN}/getUpdates")
        except RuntimeError:
            log.exception("polling error")
        self.assertEqual(len(h.out), 2)
        for line in h.out:
            self.assertNotIn("7653684371", line)
            self.assertNotIn("AAGexample", line)

    def test_server_silences_httpx_info_logging(self):
        src = read("main.py")
        for name in ("httpx", "httpcore"):
            self.assertIn(f'"{name}"', src)
        self.assertIn("setLevel(logging.WARNING)", src)
        self.assertIn("RedactFilter", src)


class PastedValuesAreCleaned(unittest.TestCase):
    def test_spaces_newlines_and_quotes_are_stripped(self):
        env = {"SUPABASE_SECRET_KEY": '  "sb_secret_abc"\n', "SUPABASE_URL": " https://x.supabase.co \n",
               "TELEGRAM_BOT_TOKEN": "'tok'", "OTHER": " keep "}
        clean_env(env)
        self.assertEqual(env["SUPABASE_SECRET_KEY"], "sb_secret_abc")
        self.assertEqual(env["SUPABASE_URL"], "https://x.supabase.co")
        self.assertEqual(env["TELEGRAM_BOT_TOKEN"], "tok")
        self.assertEqual(env["OTHER"], " keep ")  # untouched

    def test_main_cleans_env_before_using_it(self):
        src = read("main.py")
        self.assertLess(src.index("clean_env"), src.index("check_env"))


class PermissionVersusMissing(unittest.TestCase):
    """The real incident: 6 old tables returned HTTP 403 while 8 newer ones returned 200."""
    OLD = {"projects", "creators", "videos", "project_videos", "transcripts", "moments"}

    def forbidden_db(self):
        old = self.OLD
        class DB(MemoryDB):
            def select(self, table, *a, **k):
                if table in old:
                    raise RuntimeError("{'message': 'permission denied for table %s', 'code': '42501'} 403 Forbidden" % table)
                return super().select(table, *a, **k)
        db = DB(); db.insert("schema_migrations", {"version": selfcheck.EXPECTED_SCHEMA})
        return db

    def test_403_is_reported_as_permission_not_missing(self):
        gaps = missing_tables(self.forbidden_db())
        self.assertEqual({g.split(" ")[0] for g in gaps}, self.OLD)
        self.assertTrue(all("permission denied" in g for g in gaps))
        advice = gap_advice(gaps)
        self.assertIn("fix_permissions.sql", advice)
        self.assertNotIn("migration_v02.sql", advice)

    def test_genuinely_missing_still_points_to_migrations(self):
        self.assertIn("migration_v02.sql", gap_advice(["telegram_links (missing)"]))

    def test_both_kinds_give_both_instructions(self):
        a = gap_advice(["projects (permission denied)", "link_tokens (missing)"])
        self.assertIn("fix_permissions.sql", a)
        self.assertIn("migration_v02.sql", a)

    def test_user_facing_messages(self):
        self.assertIn("fix_permissions.sql", friendly_db_error(RuntimeError("permission denied for table projects")))
        self.assertIn("fix_permissions.sql", friendly_db_error(RuntimeError("HTTP/2 403 Forbidden")))
        self.assertIn("SUPABASE_SECRET_KEY", friendly_db_error(RuntimeError("Invalid API key")))
        self.assertEqual(describe_error(RuntimeError("42501 permission denied"))[0], 503)

    def test_fix_script_grants_service_role_and_is_repeatable(self):
        sql = read("fix_permissions.sql").lower()
        for needle in ["grant all on all tables in schema public to service_role", "grant usage on schema public to service_role",
                       "alter default privileges in schema public grant all on tables to service_role"]:
            self.assertIn(needle, sql)
        self.assertNotIn("revoke", sql)
        self.assertIn("grant all on all tables in schema public to service_role", read("migration_v03.sql").lower())

    def test_health_rechecks_so_fixes_show_without_restart(self):
        src = read("main.py")
        self.assertIn('_health["at"]', src)
        self.assertIn('"database_problems"', src)


if __name__ == "__main__":
    unittest.main()
