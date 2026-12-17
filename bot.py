"""Telegram bot logic. Talks only to Service (never to the database), so Telegram and the
website always see the same data and follow the same authorization rules."""
import logging
import secrets
import threading
import time
from collections import deque

import ui
import obs
import selfcheck
from ratelimit import RateLimiter
from service import ALLOWED_EXT, MAX_TRANSCRIPT_BYTES, ServiceError
from tg import TelegramError
from youtube import parse_video_id

log = logging.getLogger("bot")


class Bot:
    def __init__(self, svc, tg, web_url="", limiter=None, admin_ids=None, allowed_emails=None):
        self.svc, self.tg = svc, tg
        self.web_url = web_url if ui.safe_url(web_url) else ""  # Telegram rejects other URL buttons
        self.limiter = limiter or RateLimiter()
        self.seen = deque(maxlen=500)  # Telegram can redeliver updates
        self.admin_ids, self.allowed = set(admin_ids or ()), set(allowed_emails or ())
        self.worker_stats = None       # set by main: callable returning the job runner's health
        self._locks, self._locks_guard = {}, threading.Lock()

    # ---------- entry ----------
    def handle_update(self, u):
        uid = u.get("update_id")
        if uid is not None:
            if uid in self.seen:
                return
            self.seen.append(uid)
        obs.inc("telegram_updates")
        if "callback_query" in u:
            cq = u["callback_query"]
            tg_user = (cq.get("from") or {}).get("id")
            with self._lock_for(tg_user):  # one update per user at a time: double-taps can't corrupt saved state
                self._guard(cq.get("message", {}).get("chat", {}).get("id"), self.on_callback, cq, uid, tg_user)
        elif "message" in u:
            m = u["message"]
            tg_user = (m.get("from") or {}).get("id")
            with self._lock_for(tg_user):
                self._guard(m.get("chat", {}).get("id"), self.on_message, m, uid, tg_user)

    def _lock_for(self, tg_user):
        with self._locks_guard:
            return self._locks.setdefault(tg_user, threading.Lock())

    def _guard(self, chat_id, fn, arg, update_id=None, tg_user=None):
        try:
            fn(arg)
        except ServiceError as exc:
            self._safe_send(chat_id, *ui.error(str(exc)))
        except Exception as exc:
            ref = secrets.token_hex(3)
            obs.inc("telegram_errors")
            log.exception("update failed ref=%s update_id=%s tg_user=%s handler=%s", ref, update_id, tg_user, fn.__name__)
            _, msg = selfcheck.describe_error(exc, ref)
            self._safe_send(chat_id, *ui.error(msg))

    def _safe_send(self, chat_id, text, kb=None):
        try:
            if chat_id:
                self.tg.send(chat_id, text, kb)
        except Exception:
            log.exception("could not send error message")

    def _show(self, chat_id, mid, screen):
        text, kb = screen
        if mid:
            try:
                self.tg.edit(chat_id, mid, text, kb)
                return
            except TelegramError:
                pass
        self.tg.send(chat_id, text, kb)

    def _approved(self, link):
        """With an allowlist set, a linked chat only works while its web account's email is still on it."""
        return not self.allowed or (link.get("email") or "").lower() in self.allowed

    def _not_approved_text(self, link):
        return ("Please re-link your account with /link so I can confirm your access." if not link.get("email")
                else "This account isn’t approved for this app. Ask the owner to add your email.")

    @property
    def ai(self):
        return bool(self.svc.roles)

    # ---------- state helpers ----------
    def _set(self, tg_id, link, **changes):
        state = dict(link["state"])
        for k, v in changes.items():
            if v is None:
                state.pop(k, None)
            else:
                state[k] = v
        link["state"] = state
        self.svc.set_state(tg_id, state)

    def _active(self, user, link):
        pid = link["state"].get("project")
        if pid:
            try:
                return self.svc.get_project(user, pid)
            except ServiceError:
                return None
        return None

    def _active_or_default(self, user, tg_id, link):
        p = self._active(user, link)
        if p:
            return p, False
        projects = self.svc.list_projects(user)
        created = not projects
        p = projects[0] if projects else self.svc.create_project(user, "My first project")
        self._set(tg_id, link, project=p["id"])
        return p, created

    def _home(self, user, link):
        projects = self.svc.list_projects(user)
        ids = {p["id"] for p in projects}
        vids = {l["video_id"] for l in self.svc.db.select("project_videos", in_=("project_id", list(ids)))}
        reports = len(self.svc.db.select("analysis_results", {"user_id": user}))
        stats = {"projects": len(ids), "videos": len(vids), "reports": reports, "selected": self.svc.clip_counts(user)[1]}
        return ui.home(stats, self._active(user, link), self.web_url)

    # ---------- messages ----------
    @staticmethod
    def _command(text):
        if not text.startswith("/"):
            return None, text
        head, _, arg = text.partition(" ")
        return head[1:].split("@")[0].lower(), arg.strip()

    def on_message(self, m):
        chat, frm = m.get("chat") or {}, m.get("from") or {}
        tg_id, chat_id = frm.get("id"), chat.get("id")
        if chat.get("type") != "private" or not tg_id or frm.get("is_bot"):
            return  # never show project data in groups
        if not self.limiter.allow(f"msg:{tg_id}", 30, 60):
            self.tg.send(chat_id, ui.rate_limited())
            return
        text = (m.get("text") or "").strip()
        cmd, arg = self._command(text)

        if cmd == "start" and arg.startswith("link_"):
            return self._link(chat_id, tg_id, arg[5:], m)
        if cmd == "link":
            return self._link(chat_id, tg_id, arg, m)
        if cmd == "help":
            return self.tg.send(chat_id, *ui.help_screen(self.ai))
        if cmd == "whoami":
            return self.tg.send(chat_id, *ui.whoami(tg_id))
        if cmd == "status" and tg_id in self.admin_ids:
            return self.tg.send(chat_id, *ui.status_screen(self.svc.ops_stats(), self.worker_stats() if self.worker_stats else None))
        link = self.svc.get_link(tg_id)
        if not link:
            return self.tg.send(chat_id, *ui.welcome(self.ai))
        user = link["user_id"]
        if not self._approved(link):
            return self.tg.send(chat_id, *ui.error(self._not_approved_text(link)))

        if cmd == "start" or cmd == "cancel":
            self._set(tg_id, link, **{"await": None, "pending_file": None})
            return self.tg.send(chat_id, *self._home(user, link))
        if m.get("document"):
            return self._document(m["document"], chat_id, user, tg_id, link)
        if cmd:
            return self._command_run(cmd, arg, chat_id, user, tg_id, link)

        aw = link["state"].get("await")
        if aw:
            kind = aw["kind"]
            if kind == "project_name":
                p = self.svc.create_project(user, text)
                self._set(tg_id, link, project=p["id"], **{"await": None})
                return self.tg.send(chat_id, *ui.project(p, []))
            if kind == "urls":
                return self._add(chat_id, user, tg_id, link, self.svc.get_project(user, aw["project"]), [text])
            if kind == "transcript":
                return self._save_transcript(chat_id, user, tg_id, link, aw["video"], text)
        urls = [t for t in text.split() if parse_video_id(t)]
        if urls:
            p, created = self._active_or_default(user, tg_id, link)
            return self._add(chat_id, user, tg_id, link, p, urls)
        self.tg.send(chat_id, *self._home(user, link))

    def _command_run(self, cmd, arg, chat_id, user, tg_id, link):
        if cmd == "projects":
            return self.tg.send(chat_id, *ui.projects(self.svc.list_projects(user), 0, link["state"].get("project")))
        if cmd == "newproject":
            if arg:
                p = self.svc.create_project(user, arg)
                self._set(tg_id, link, project=p["id"])
                return self.tg.send(chat_id, *ui.project(p, []))
            self._set(tg_id, link, **{"await": {"kind": "project_name"}})
            return self.tg.send(chat_id, *ui.new_project_prompt())
        if cmd == "addvideo":
            p, _ = self._active_or_default(user, tg_id, link)
            if arg:
                return self._add(chat_id, user, tg_id, link, p, [arg])
            self._set(tg_id, link, **{"await": {"kind": "urls", "project": p["id"]}})
            return self.tg.send(chat_id, *ui.add_videos_prompt(p))
        if cmd == "analyze" or cmd == "analyse":
            p, _ = self._active_or_default(user, tg_id, link)
            return self.tg.send(chat_id, *ui.analyse_menu(p, self.svc.list_project_videos(user, p["id"]), self.ai))
        if cmd == "aicheck":
            return self.tg.send(chat_id, *self._aicheck(tg_id))
        if cmd in ("clips", "library"):
            return self.tg.send(chat_id, *ui.library(self.svc.library(user), 0))
        if cmd == "history":
            return self.tg.send(chat_id, *ui.history(self.svc.list_jobs(user), 0))
        if cmd == "settings":
            return self.tg.send(chat_id, *ui.settings(link["prefs"], self.ai))
        self.tg.send(chat_id, *self._home(user, link))

    def _add(self, chat_id, user, tg_id, link, project, raw):
        sent = self.tg.send(chat_id, f"{ui.BRAND}\n{ui.RULE}\n🎞 <b>RECEIVED</b> · 🔍 <b>VALIDATING</b>\n"
                            f"<code>{ui.strip('validating')}</code>")
        self.tg.typing(chat_id)
        results = self.svc.add_videos(user, project["id"], raw)
        self._set(tg_id, link, project=project["id"], **{"await": None})
        started = len(self.svc.auto_start(user, results)) if (self.ai and link["prefs"].get("auto", True)) else 0
        self._show(chat_id, (sent or {}).get("message_id"), ui.add_report(project, results, started, self.ai))

    # ---------- transcripts ----------
    def _document(self, doc, chat_id, user, tg_id, link):
        name = doc.get("file_name") or ""
        if name and not name.lower().endswith(ALLOWED_EXT):
            return self.tg.send(chat_id, *ui.error("Upload an .srt, .vtt or .txt transcript."))
        if doc.get("file_size", 0) > MAX_TRANSCRIPT_BYTES:
            return self.tg.send(chat_id, *ui.error("That file is too large (max 2 MB)."))
        aw = link["state"].get("await")
        if aw and aw.get("kind") == "transcript":
            return self._save_file(chat_id, user, tg_id, link, aw["video"], doc["file_id"], name)
        p = self._active(user, link)
        waiting = [v for v in self.svc.list_project_videos(user, p["id"]) if v["status"] == "needs_transcript"] if p else []
        if not waiting:
            return self.tg.send(chat_id, *ui.error("No reel is waiting for a transcript. Add a video first."))
        if len(waiting) == 1:
            return self._save_file(chat_id, user, tg_id, link, waiting[0]["id"], doc["file_id"], name)
        self._set(tg_id, link, pending_file={"file_id": doc["file_id"], "name": name})
        self.tg.send(chat_id, *ui.file_picker(waiting))

    def _save_file(self, chat_id, user, tg_id, link, video_id, file_id, name):
        self.svc.get_video(user, video_id)  # authorize before downloading anything
        self.tg.typing(chat_id)
        try:
            data = self.tg.download(file_id, MAX_TRANSCRIPT_BYTES)
        except TelegramError:
            return self.tg.send(chat_id, *ui.error("I couldn’t download that file from Telegram. Try sending it again."))
        info = self.svc.add_transcript(user, video_id, data, name or None)
        self._set(tg_id, link, **{"await": None, "pending_file": None})
        self.tg.send(chat_id, *ui.transcript_saved(self.svc.get_video(user, video_id), info))

    def _save_transcript(self, chat_id, user, tg_id, link, video_id, text):
        info = self.svc.add_transcript(user, video_id, text)
        self._set(tg_id, link, **{"await": None})
        self.tg.send(chat_id, *ui.transcript_saved(self.svc.get_video(user, video_id), info))

    # ---------- linking ----------
    def _link(self, chat_id, tg_id, token, m):
        if not self.limiter.allow(f"link:{tg_id}", 5, 600):
            return self.tg.send(chat_id, *ui.error("Too many link attempts. Wait a few minutes and try again."))
        user = self.svc.consume_link_token(token, tg_id, chat_id)
        if m.get("message_id"):
            self.tg.delete(chat_id, m["message_id"])  # don't leave the code sitting in the chat
        if not user:
            return self.tg.send(chat_id, *ui.error("That link code is invalid, expired or already used. "
                                                   "Generate a new one on the website."))
        self.tg.send(chat_id, *ui.linked_ok())
        self.tg.send(chat_id, *self._home(user, self.svc.get_link(tg_id)))

    # ---------- buttons ----------
    @staticmethod
    def _int(s):
        try:
            return max(0, int(s))
        except (TypeError, ValueError):
            return 0

    def on_callback(self, cq):
        tg_id, msg = (cq.get("from") or {}).get("id"), cq.get("message") or {}
        chat = msg.get("chat") or {}
        self.tg.answer(cq.get("id"))
        if chat.get("type") != "private" or not tg_id:
            return
        chat_id, mid, data = chat["id"], msg.get("message_id"), cq.get("data") or ""
        if data == "noop":
            return
        if data == "hp":
            return self._show(chat_id, mid, ui.help_screen(self.ai))
        if not self.limiter.allow(f"cb:{tg_id}", 60, 60):
            return
        link = self.svc.get_link(tg_id)
        if not link:
            return self._show(chat_id, mid, ui.welcome(self.ai))
        if not self._approved(link):
            return self._show(chat_id, mid, ui.error(self._not_approved_text(link)))
        user, show = link["user_id"], (lambda screen: self._show(chat_id, mid, screen))
        cmd, _, rest = data.partition(":")

        if cmd in ("m", "x"):
            self._set(tg_id, link, **{"await": None, "pending_file": None})
            return show(self._home(user, link))
        if cmd == "pl":
            return show(ui.projects(self.svc.list_projects(user), self._int(rest), link["state"].get("project")))
        if cmd == "pn":
            self._set(tg_id, link, **{"await": {"kind": "project_name"}})
            return show(ui.new_project_prompt())
        if cmd == "p":
            p = self.svc.get_project(user, rest)
            self._set(tg_id, link, project=p["id"], **{"await": None})
            return show(ui.project(p, self.svc.list_project_videos(user, p["id"])))
        if cmd == "pv":
            pid, _, page = rest.partition(":")
            p = self.svc.get_project(user, pid)
            return show(ui.videos_list(p, self.svc.list_project_videos(user, pid), self._int(page)))
        if cmd == "av":
            p = self.svc.get_project(user, rest)
            self._set(tg_id, link, project=p["id"], **{"await": {"kind": "urls", "project": p["id"]}})
            return show(ui.add_videos_prompt(p))
        if cmd == "am":
            p = self.svc.get_project(user, rest)
            return show(ui.analyse_menu(p, self.svc.list_project_videos(user, rest), self.ai))
        if cmd == "v":
            v = self.svc.video_summary(user, rest)
            v["_pid"] = (v.get("latest_job") or {}).get("project_id") or link["state"].get("project")
            return show(ui.video_card(v))
        if cmd == "tx":
            v = self.svc.get_video(user, rest)
            self._set(tg_id, link, **{"await": {"kind": "transcript", "video": v["id"]}})
            return show(ui.transcript_prompt(v))
        if cmd == "tf":
            pf = link["state"].get("pending_file")
            if not pf:
                return show(ui.error("That file is no longer waiting. Send it again."))
            return self._save_file(chat_id, user, tg_id, link, rest, pf["file_id"], pf.get("name"))
        if cmd == "an":
            job, _ = self.svc.request_analysis(user, rest)
            return show(self._job_screen(user, job))
        if cmd == "aa":
            p = self.svc.get_project(user, rest)
            return show(ui.queued_batch(p, len(self.svc.analyse_project(user, rest))))
        if cmd == "j":
            return show(self._job_screen(user, self.svc.get_job(user, rest)))
        if cmd == "jr":
            job = self.svc.get_job(user, rest)
            result = self.svc.get_result(user, rest)
            if not result:
                return show(self._job_screen(user, job))
            return show(ui.report(job, self.svc.get_video(user, job["video_id"]), result, self.svc.list_clips(user, job["video_id"])))
        if cmd == "cl":
            vid, _, page = rest.partition(":")
            return show(ui.clips_list(self.svc.get_video(user, vid), self.svc.list_clips(user, vid), self._int(page)))
        if cmd == "c":
            return show(self._clip_screen(user, rest))
        if cmd in ("cs", "cx"):
            want = "selected" if cmd == "cs" else "rejected"
            cur = self.svc.get_clip(user, rest)["decision"]
            self.svc.decide(user, rest, "none" if cur == want else want)  # tapping again undoes it
            return show(self._clip_screen(user, rest))
        if cmd == "ct":
            c = self.svc.get_clip(user, rest)
            return self.tg.send(chat_id, *ui.timestamps_message(c, self.svc.get_video(user, c["video_id"])))
        if cmd == "lib":
            return show(ui.library(self.svc.library(user), self._int(rest)))
        if cmd == "ad" and tg_id in self.admin_ids:
            return show(ui.status_screen(self.svc.ops_stats(), self.worker_stats() if self.worker_stats else None))
        if cmd == "dp":
            p = self.svc.get_project(user, rest)
            return show(ui.confirm_delete_project(p, len(self.svc.list_project_videos(user, rest))))
        if cmd == "dc":
            p = self.svc.get_project(user, rest)
            self.svc.delete_project(user, rest)
            if link["state"].get("project") == rest:
                self._set(tg_id, link, project=None)
            return show(ui.deleted(f"Project “{short_name(p['name'])}” and its data."))
        if cmd == "rv":
            return show(ui.confirm_delete_video(self.svc.get_video(user, rest)))
        if cmd == "rc":
            v = self.svc.get_video(user, rest)
            self.svc.delete_video(user, rest)
            return show(ui.deleted(f"Reel “{short_name(ui.title_of(v))}” and your data for it."))
        if cmd == "au":
            prefs = {**link["prefs"], "auto": not link["prefs"].get("auto", True)}
            self.svc.set_prefs(tg_id, prefs)
            return show(ui.settings(prefs, self.ai))
        if cmd == "h":
            return show(ui.history(self.svc.list_jobs(user), self._int(rest)))
        if cmd == "st":
            return show(ui.settings(link["prefs"], self.ai))
        if cmd == "sn":
            prefs = {**link["prefs"], "notify": not link["prefs"]["notify"]}
            self.svc.set_prefs(tg_id, prefs)
            return show(ui.settings(prefs, self.ai))
        if cmd == "sl" and rest in ui.LENGTHS:
            prefs = {**link["prefs"], "clip_length": rest}
            self.svc.set_prefs(tg_id, prefs)
            return show(ui.settings(prefs, self.ai))
        if cmd == "us":
            return show(ui.confirm_unlink())
        if cmd == "uc":
            self.svc.unlink(tg_id)
            return show(ui.unlinked_done())
        show(self._home(user, link))

    def _aicheck(self, tg_id):
        """Tiny real call per AI model, so you can test your key from your phone (hidden command, rate-limited)."""
        from llm import LLMError
        from selfcheck import redact
        if not self.limiter.allow(f"aic:{tg_id}", 3, 600):
            return ui.error("Wait a few minutes before checking the AI again.")
        if not self.svc.roles:
            return ui.error("AI isn’t set up: GEMINI_API_KEY is empty on the server.")
        seen, lines = {}, []
        for role, llm in self.svc.roles.items():
            key = (llm.provider, llm.model)
            if key not in seen:
                try:
                    r = llm.generate("Reply with exactly one word.", "Say OK.", json_mode=False, max_tokens=20)
                    seen[key] = f"works ({r.tokens_in}+{r.tokens_out} tokens)"
                except LLMError as exc:
                    seen[key] = f"FAILED [{exc.kind}] {redact(str(exc))}"
                except Exception as exc:  # a diagnostic must report anything, never crash
                    seen[key] = f"FAILED [{type(exc).__name__}] {redact(str(exc))}"
            lines.append((role, llm.label(), seen[key]))
        return ui.ai_check(lines)

    def _job_screen(self, user, job):
        video = self.svc.get_video(user, job["video_id"])
        n = engine = None
        if job["status"] == "completed":
            n = len(self.svc.list_clips(user, job["video_id"]))
            res = self.svc.get_result(user, job["id"])
            engine = (res or {}).get("payload", {}).get("clip_engine")
        return ui.job_card(job, video, n, engine)

    def _clip_screen(self, user, clip_id):
        c = self.svc.get_clip(user, clip_id)
        clips = self.svc.list_clips(user, c["video_id"])
        i = next((k for k, x in enumerate(clips) if x["id"] == c["id"]), 0)
        return ui.clip_screen(c, self.svc.get_video(user, c["video_id"]), i + 1, len(clips),
                              clips[i - 1]["id"] if i > 0 else None, clips[i + 1]["id"] if i + 1 < len(clips) else None)

    # ---------- notifications ----------
    def notify_job(self, job_id):
        rows = self.svc.db.select("analysis_jobs", {"id": job_id})
        if not rows:
            return
        job = rows[0]
        video = self.svc.db.select("videos", {"id": job["video_id"]})[0]
        n = engine = None
        if job["status"] == "completed":
            n = len(self.svc.list_clips(job["user_id"], job["video_id"]))
            res = self.svc.db.select("analysis_results", {"job_id": job_id})
            engine = res[0]["payload"].get("clip_engine") if res else None
        for link in self.svc.links_for_user(job["user_id"]):
            if link["prefs"]["notify"]:
                try:
                    self.tg.send(link["chat_id"], *ui.job_card(job, video, n, engine))
                except Exception:
                    log.exception("notification failed")


def poll_forever(bot, stop):
    """Long polling: needs no public URL, ideal for Codespaces and local testing."""
    try:
        bot.tg.delete_webhook()
    except Exception:
        log.exception("deleteWebhook failed")
    offset = None
    while not stop.is_set():
        try:
            for u in bot.tg.get_updates(offset):
                offset = u["update_id"] + 1
                bot.handle_update(u)
        except TelegramError as exc:
            if "conflict" in str(exc).lower():  # a second copy of the server is polling this bot (e.g. during a deploy)
                log.error("Another instance is polling this bot; waiting. (%s)", exc)
                time.sleep(15)
            else:
                log.exception("polling error")
                time.sleep(5)
        except Exception:
            log.exception("polling error")
            time.sleep(5)


def short_name(s, n=40):
    return ui.short(s, n)
