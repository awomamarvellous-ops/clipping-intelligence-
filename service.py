"""All business rules and ALL authorization checks live here. The website and the Telegram bot
both call this, so they can never disagree about who may see what."""
import hashlib
import secrets
import uuid
from datetime import datetime, timedelta, timezone

from access import Limits
from db import now_iso, parse_ts
from transcript import TranscriptError, parse_transcript
from youtube import parse_video_id

MAX_URLS = 20
MAX_TRANSCRIPT_BYTES = 2_000_000
ALLOWED_EXT = (".srt", ".vtt", ".txt")
ACTIVE = ("received", "validating", "waiting_for_transcript", "queued", "transcribing", "analysing")
LINK_TTL_SECONDS = 600
DEFAULT_PREFS = {"notify": True, "clip_length": "m", "auto": True}


class ServiceError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _is_uuid(s) -> bool:
    try:
        uuid.UUID(str(s))
        return True
    except ValueError:
        return False


class Service:
    def __init__(self, db, resolver, enqueue=None, clock=None):
        self.db, self.resolve = db, resolver
        self.enqueue = enqueue or (lambda job_id: None)
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.limits = Limits()
        self.roles: dict = {}      # AI roles (see llm.build_roles); empty = AI not configured
        self.budget_usd = 0.0      # monthly cap for PAID AI; $0 means paid AI can never run

    # ---------- AI capability ----------
    @property
    def can_transcribe(self):
        return "transcribe" in self.roles

    @property
    def can_find_clips(self):
        return "scout" in self.roles and "judge" in self.roles

    def make_brain(self, user, job_id):
        from llm import Brain, Meter
        return Brain(self.roles, Meter(self.db, user, job_id, self.budget_usd)) if self.roles else None

    def user_prefs(self, user):
        links = self.links_for_user(user)
        return links[0]["prefs"] if links else dict(DEFAULT_PREFS)

    # ---------- projects ----------
    def create_project(self, user, name, topic=None):
        name = (name or "").strip()
        if not name:
            raise ServiceError("Give the project a name.", 422)
        if len(self.db.select("projects", {"owner_id": user}, cols="id")) >= self.limits.max_projects:
            raise ServiceError(f"You've reached the limit of {self.limits.max_projects} projects. Delete one first.", 429)
        return self.db.insert("projects", {"owner_id": user, "name": name[:120],
                                           "topic": (topic or "").strip()[:200] or None})

    def list_projects(self, user):
        return self.db.select("projects", {"owner_id": user}, order="created_at", desc=True)

    def get_project(self, user, project_id):
        rows = self.db.select("projects", {"id": project_id, "owner_id": user}) if _is_uuid(project_id) else []
        if not rows:
            raise ServiceError("Project not found.", 404)
        return rows[0]

    # ---------- videos ----------
    @staticmethod
    def parse_entries(raw):
        """Accepts lines or blobs. 'url | Title' sets a manual title; otherwise split on whitespace."""
        out = []
        for blob in raw:
            for line in str(blob).splitlines():
                line = line.strip()
                if not line:
                    continue
                if "|" in line:
                    url, title = line.split("|", 1)
                    out.append((url.strip(), title.strip()[:200] or None))
                else:
                    out.extend((t, None) for t in line.split())
        return out

    def add_videos(self, user, project_id, raw):
        self.get_project(user, project_id)
        entries = self.parse_entries(raw)
        if not entries:
            raise ServiceError("No links found.", 422)
        if len(entries) > MAX_URLS:
            raise ServiceError(f"Send at most {MAX_URLS} links at a time.", 422)

        results, plan = [], []
        for url, title in entries:
            vid = parse_video_id(url)
            if vid:
                plan.append((url, vid, title))
            else:
                results.append({"url": url, "ok": False, "reason": "Not a valid YouTube video link."})

        ids = list(dict.fromkeys(v for _, v, _ in plan))
        have = {l["video_id"] for l in self.db.select("project_videos", {"project_id": project_id})}
        already = {r["youtube_id"] for r in self.db.select("videos", in_=("youtube_id", ids), cols="id,youtube_id") if r["id"] in have}
        if len(have) + len([i for i in ids if i not in already]) > self.limits.max_videos_per_project:
            raise ServiceError(f"A project can hold at most {self.limits.max_videos_per_project} videos.", 429)
        known = {r["youtube_id"]: r for r in self.db.select("videos", in_=("youtube_id", ids))}
        new_ids = [i for i in ids if i not in known]
        found, rejected = self.resolve(new_ids) if new_ids else ({}, set())

        done: dict[str, dict] = {}
        for url, vid, title in plan:
            if vid in done:
                results.append({"url": url, "ok": True, "duplicate": True, "video": done[vid]})
                continue
            row = known.get(vid)
            if not row:
                if vid in rejected:
                    results.append({"url": url, "ok": False, "reason": "Video not found, private or unavailable."})
                    continue
                row = self._create_video(vid, found.get(vid), title)
            self._link(project_id, row["id"])
            done[vid] = row
            results.append({"url": url, "ok": True, "video": row, "reused": vid in known,
                            "verified": row.get("metadata_source") != "manual"})
        return results

    def _create_video(self, vid, meta, manual_title):
        if meta:
            fields = {"title": meta.get("title"), "channel_name": meta.get("channel_name"),
                      "duration_seconds": meta.get("duration_seconds"), "published_at": meta.get("published_at"),
                      "metadata_source": meta["source"]}
            if meta.get("channel_id"):
                cid = meta["channel_id"]
                creator = (self.db.select("creators", {"youtube_channel_id": cid})
                           or [self.db.insert("creators", {"youtube_channel_id": cid, "name": meta.get("channel_name") or ""})])[0]
                fields["creator_id"] = creator["id"]
        else:  # nothing verified: store only what the user typed, flagged unverified. Never invent.
            fields = {"title": manual_title, "channel_name": None, "metadata_source": "manual"}
        row = {"youtube_id": vid, "url": f"https://www.youtube.com/watch?v={vid}", "status": "needs_transcript", **fields}
        try:
            return self.db.insert("videos", row)
        except Exception:  # lost a race with another request: use the existing row
            existing = self.db.select("videos", {"youtube_id": vid})
            if existing:
                return existing[0]
            raise

    def _link(self, project_id, video_id):
        if not self.db.select("project_videos", {"project_id": project_id, "video_id": video_id}):
            self.db.insert("project_videos", {"project_id": project_id, "video_id": video_id})

    def list_project_videos(self, user, project_id):
        """Videos plus per-user transcript readiness and latest job. (Transcripts are private per user.)"""
        self.get_project(user, project_id)
        ids = [l["video_id"] for l in self.db.select("project_videos", {"project_id": project_id})]
        videos = self.db.select("videos", in_=("id", ids), order="created_at")
        txs = self.db.select("transcripts", {"user_id": user}, in_=("video_id", ids), cols="video_id")
        jobs = self.db.select("analysis_jobs", {"user_id": user}, in_=("video_id", ids), order="created_at", desc=True)
        have = {t["video_id"] for t in txs}
        latest = {}
        for j in jobs:
            latest.setdefault(j["video_id"], j)
        for v in videos:
            v["status"] = "transcript_ready" if v["id"] in have else "needs_transcript"
            v["latest_job"] = latest.get(v["id"])
        return videos

    def get_video(self, user, video_id):
        """A user may touch a video only if it sits in one of their own projects."""
        rows = self.db.select("videos", {"id": video_id}) if _is_uuid(video_id) else []
        if rows:
            mine = {p["id"] for p in self.db.select("projects", {"owner_id": user})}
            if any(l["project_id"] in mine for l in self.db.select("project_videos", {"video_id": video_id})):
                return rows[0]
        raise ServiceError("Video not found.", 404)

    def video_summary(self, user, video_id):
        v = self.get_video(user, video_id)
        tx = self.latest_transcript(user, video_id)
        v["transcript"] = {"timing": tx["timing"], "segments": len(tx["segments"]), "source": tx.get("source")} if tx else None
        jobs = self.db.select("analysis_jobs", {"user_id": user, "video_id": video_id}, order="created_at", desc=True, limit=1)
        v["latest_job"] = jobs[0] if jobs else None
        v["clip_count"] = len(self.db.select("clip_recommendations", {"user_id": user, "video_id": video_id}, cols="id"))
        return v

    # ---------- transcripts ----------
    def latest_transcript(self, user, video_id):
        rows = self.db.select("transcripts", {"video_id": video_id, "user_id": user}, order="created_at", desc=True, limit=1)
        return rows[0] if rows else None

    def add_transcript(self, user, video_id, data, filename=None):
        self.get_video(user, video_id)
        if isinstance(data, bytes):
            if len(data) > MAX_TRANSCRIPT_BYTES:
                raise ServiceError("File is too large (max 2 MB).", 413)
            if filename and not filename.lower().endswith(ALLOWED_EXT):
                raise ServiceError("Upload an .srt, .vtt or .txt file.", 415)
            try:
                text = data.decode("utf-8-sig")
            except UnicodeDecodeError:
                raise ServiceError("That file isn't plain UTF-8 text. Re-save it as UTF-8 and try again.", 415)
            source, size = "user_file", len(data)
        else:
            text, source = data, "user_text"
            size = len(text.encode("utf-8"))
            if size > MAX_TRANSCRIPT_BYTES:
                raise ServiceError("That text is too long (max 2 MB).", 413)
        try:
            parsed = parse_transcript(text)
        except TranscriptError as exc:
            raise ServiceError(str(exc), 422)

        self.db.insert("transcripts", {
            "video_id": video_id, "user_id": user, "source": source, "timing": parsed["timing"],
            "segments": parsed["segments"],
            "provenance": {"filename": filename, "bytes": size, "warnings": parsed["warnings"]},
        })
        released = []
        for j in self.db.select("analysis_jobs", {"user_id": user, "video_id": video_id, "status": "waiting_for_transcript"}):
            self.db.update("analysis_jobs", {"id": j["id"]}, {"status": "queued"})
            self.enqueue(j["id"])
            released.append(j["id"])
        return {"timing": parsed["timing"], "segments": len(parsed["segments"]),
                "warnings": parsed["warnings"], "released_jobs": released}

    # ---------- analysis jobs ----------
    def request_analysis(self, user, video_id):
        """Returns (job, created). One active job per video per user. Without a transcript the worker
        transcribes automatically if AI is configured; otherwise the job waits for an upload."""
        self.get_video(user, video_id)
        tx = self.latest_transcript(user, video_id)
        for j in self.db.select("analysis_jobs", {"user_id": user, "video_id": video_id}):
            if j["status"] in ACTIVE:
                if j["status"] == "waiting_for_transcript" and not tx and self.can_transcribe:  # retry the auto-transcript
                    j = self.db.update("analysis_jobs", {"id": j["id"]}, {"status": "queued", "error": None})[0]
                    self.enqueue(j["id"])
                return j, False
        video = self.get_video(user, video_id)
        cap = self.limits.max_video_minutes * 60
        if video.get("duration_seconds") and video["duration_seconds"] > cap:
            raise ServiceError(f"This video is longer than the {self.limits.max_video_minutes}-minute limit.", 422)
        mine_jobs = self.db.select("analysis_jobs", {"user_id": user}, cols="status,created_at")
        if sum(1 for j in mine_jobs if j["status"] in ACTIVE) >= self.limits.max_active_jobs:
            raise ServiceError(f"You already have {self.limits.max_active_jobs} analyses running or waiting. Let some finish first.", 429)
        day_start = self.clock().replace(hour=0, minute=0, second=0, microsecond=0)
        if sum(1 for j in mine_jobs if parse_ts(j["created_at"]) >= day_start) >= self.limits.max_jobs_per_day:
            raise ServiceError(f"Daily limit reached ({self.limits.max_jobs_per_day} analyses per day). Try again tomorrow.", 429)
        mine = {p["id"] for p in self.db.select("projects", {"owner_id": user})}
        pid = next(l["project_id"] for l in self.db.select("project_videos", {"video_id": video_id}) if l["project_id"] in mine)
        try:
            job = self.db.insert("analysis_jobs", {"user_id": user, "project_id": pid, "video_id": video_id,
                                                   "kind": "full_analysis", "status": "received", "error": None})
        except Exception:  # a parallel request won the race (unique index): hand back its job
            for j in self.db.select("analysis_jobs", {"user_id": user, "video_id": video_id}):
                if j["status"] in ACTIVE:
                    return j, False
            raise
        self.db.update("analysis_jobs", {"id": job["id"]}, {"status": "validating"})
        if tx is not None or self.can_transcribe:  # something can run: existing transcript, or AI will make one
            job = self.db.update("analysis_jobs", {"id": job["id"]}, {"status": "queued"})[0]
            self.enqueue(job["id"])
        else:
            job = self.db.update("analysis_jobs", {"id": job["id"]}, {"status": "waiting_for_transcript"})[0]
        return job, True

    def auto_start(self, user, results):
        """After links are added: start a job for each NEW video (never repeat work already done)."""
        jobs = []
        for r in results:
            v = r.get("video")
            if not r.get("ok") or not v or r.get("duplicate"):
                continue
            if self.db.select("analysis_jobs", {"user_id": user, "video_id": v["id"]}, limit=1):
                continue  # already analysed, running or waiting: reuse, don't redo
            if not (self.can_transcribe or self.latest_transcript(user, v["id"])):
                continue  # nothing can run yet; the user will add a transcript
            try:
                job, created = self.request_analysis(user, v["id"])
            except ServiceError as exc:  # over a limit: say so instead of failing the whole batch
                r["skipped"] = str(exc)
                if exc.status == 429:
                    for rest in results[results.index(r) + 1:]:
                        if rest.get("ok") and rest.get("video") and not rest.get("duplicate"):
                            rest["skipped"] = str(exc)
                    break
                continue
            if created:
                r["job"] = job["status"]
                jobs.append(job)
        return jobs

    def save_auto_transcript(self, user, video_id, res, provider, model):
        return self.db.insert("transcripts", {
            "video_id": video_id, "user_id": user, "source": "auto_llm", "timing": "segment", "segments": res["segments"],
            "provenance": {"auto": True, "approximate": True, "provider": provider, "model": model, "chunks": res["chunks"],
                           "complete": res["complete"], "timestamp_bases": res["bases"], "slices": res.get("slices", []),
                           "warnings": res["notes"]}})

    # ---------- clips & editorial decisions ----------
    def store_clips(self, user, video_id, result_id, clips):
        rows = []
        for c in clips:
            rows.append(self.db.insert("clip_recommendations", {
                "result_id": result_id, "user_id": user, "video_id": video_id, "start_seconds": c["start"], "end_seconds": c["end"],
                "title": c["title"], "hook": c["hook"], "rationale": c["rationale"],
                "scores": {"dimensions": c["scores"], "total": c["total"]},
                "timestamp_confidence": c["confidence"], "timestamp_verified": False,
                "details": {"weaknesses": c["weaknesses"], "standalone": c["standalone"], "first_words": c["first_words"],
                            "last_words": c["last_words"], "text": c["text"], "topic": c["topic"], "why": c["why"],
                            "confidence_note": c["confidence_note"], "duration": c["duration"], "near_miss": bool(c.get("near_miss"))}}))
        return rows

    def _clip_view(self, row, decision=None):
        d, sc = row.get("details") or {}, row.get("scores") or {}
        return {"id": row["id"], "video_id": row["video_id"], "start": float(row["start_seconds"]), "end": float(row["end_seconds"]),
                "duration": d.get("duration") or round(float(row["end_seconds"]) - float(row["start_seconds"]), 3),
                "title": row.get("title") or "Untitled clip", "hook": row.get("hook") or "", "rationale": row.get("rationale") or "",
                "total": sc.get("total", 0), "dimensions": sc.get("dimensions", {}), "weaknesses": d.get("weaknesses", []),
                "standalone": d.get("standalone", True), "first_words": d.get("first_words", ""), "last_words": d.get("last_words", ""),
                "text": d.get("text", ""), "confidence": row.get("timestamp_confidence") or "low",
                "confidence_note": d.get("confidence_note", ""), "verified": bool(row.get("timestamp_verified")),
                "near_miss": bool(d.get("near_miss")),
                "decision": decision}

    def _decisions(self, user, clip_ids):
        latest = {}
        for d in self.db.select("editorial_decisions", {"user_id": user}, in_=("clip_id", clip_ids), order="created_at", desc=True):
            latest.setdefault(d["clip_id"], d["decision"])
        return latest

    def list_clips(self, user, video_id):
        self.get_video(user, video_id)
        rows = self.db.select("clip_recommendations", {"user_id": user, "video_id": video_id})
        dec = self._decisions(user, [r["id"] for r in rows])
        views = [self._clip_view(r, dec.get(r["id"])) for r in rows]
        return sorted(views, key=lambda c: -c["total"])

    def get_clip(self, user, clip_id):
        rows = self.db.select("clip_recommendations", {"id": clip_id, "user_id": user}) if _is_uuid(clip_id) else []
        if not rows:
            raise ServiceError("Clip not found.", 404)
        return self._clip_view(rows[0], self._decisions(user, [clip_id]).get(clip_id))

    def decide(self, user, clip_id, decision):
        if decision not in ("selected", "rejected", "maybe", "none"):
            raise ServiceError("Unknown decision.", 422)
        self.get_clip(user, clip_id)
        self.db.insert("editorial_decisions", {"user_id": user, "clip_id": clip_id, "decision": "maybe" if decision == "none" else decision})
        return self.get_clip(user, clip_id)

    def library(self, user, decision="selected"):
        rows = self.db.select("clip_recommendations", {"user_id": user})
        dec = self._decisions(user, [r["id"] for r in rows])
        vids = {v["id"]: v for v in self.db.select("videos", in_=("id", list({r["video_id"] for r in rows})))}
        out = []
        for r in rows:
            if dec.get(r["id"]) == decision:
                v = self._clip_view(r, decision)
                v["video"] = {k: vids.get(r["video_id"], {}).get(k) for k in ("id", "title", "url", "youtube_id")}
                out.append(v)
        return sorted(out, key=lambda c: -c["total"])

    def clip_counts(self, user):
        rows = self.db.select("clip_recommendations", {"user_id": user}, cols="id")
        return len(rows), len(self.library(user))

    def analyse_project(self, user, project_id):
        """Queue every video that can run now and hasn't been analysed yet (finished work is reused)."""
        jobs = []
        for v in self.list_project_videos(user, project_id):
            if not (v["status"] == "transcript_ready" or self.can_transcribe):
                continue
            if (v.get("latest_job") or {}).get("status") == "completed":
                continue
            job, created = self.request_analysis(user, v["id"])
            if created:
                jobs.append(job)
        return jobs

    def get_job(self, user, job_id):
        rows = self.db.select("analysis_jobs", {"id": job_id, "user_id": user}) if _is_uuid(job_id) else []
        if not rows:
            raise ServiceError("Job not found.", 404)
        return rows[0]

    def list_jobs(self, user, limit=50):
        jobs = self.db.select("analysis_jobs", {"user_id": user}, order="created_at", desc=True, limit=limit)
        vids = {v["id"]: v for v in self.db.select("videos", in_=("id", [j["video_id"] for j in jobs]))}
        for j in jobs:
            j["video"] = vids.get(j["video_id"])
        return jobs

    def get_result(self, user, job_id):
        self.get_job(user, job_id)
        rows = self.db.select("analysis_results", {"job_id": job_id, "user_id": user})
        return rows[0] if rows else None

    # ---------- Telegram linking ----------
    @staticmethod
    def _hash(token):
        return hashlib.sha256(token.encode()).hexdigest()

    def create_link_token(self, user, email=None):
        live = [t for t in self.db.select("link_tokens", {"user_id": user, "used_at": None})
                if parse_ts(t["expires_at"]) > self.clock()]
        if len(live) >= 5:
            raise ServiceError("You already have several unused link codes. Use the latest one or wait a few minutes.", 429)
        token = secrets.token_urlsafe(12)
        self.db.insert("link_tokens", {"token_hash": self._hash(token), "user_id": user, "used_at": None, "email": email,
                                       "expires_at": (self.clock() + timedelta(seconds=LINK_TTL_SECONDS)).isoformat()})
        return token

    def consume_link_token(self, token, tg_user_id, chat_id):
        """Single use, expiring. The claim is one atomic UPDATE, so a token can't be used twice."""
        token = (token or "").strip()
        if not token or len(token) > 64:
            return None
        claimed = self.db.update("link_tokens", {"token_hash": self._hash(token), "used_at": None}, {"used_at": now_iso()})
        if not claimed:
            return None
        row = claimed[0]
        try:
            if parse_ts(row["expires_at"]) < self.clock():
                return None
        except ValueError:
            return None
        existing = self.db.select("telegram_links", {"tg_user_id": tg_user_id})
        if existing:
            self.db.update("telegram_links", {"tg_user_id": tg_user_id},
                           {"user_id": row["user_id"], "chat_id": chat_id, "state": {}, "prefs": dict(DEFAULT_PREFS),
                            "email": row.get("email")})
        else:
            self.db.insert("telegram_links", {"tg_user_id": tg_user_id, "user_id": row["user_id"], "chat_id": chat_id,
                                              "state": {}, "prefs": dict(DEFAULT_PREFS), "email": row.get("email")})
        return row["user_id"]

    def get_link(self, tg_user_id):
        rows = self.db.select("telegram_links", {"tg_user_id": tg_user_id})
        if rows:
            rows[0]["prefs"] = {**DEFAULT_PREFS, **(rows[0].get("prefs") or {})}
            rows[0]["state"] = rows[0].get("state") or {}
        return rows[0] if rows else None

    def set_state(self, tg_user_id, state):
        self.db.update("telegram_links", {"tg_user_id": tg_user_id}, {"state": state})

    def set_prefs(self, tg_user_id, prefs):
        self.db.update("telegram_links", {"tg_user_id": tg_user_id}, {"prefs": prefs})

    def unlink(self, tg_user_id):
        self.db.delete("telegram_links", {"tg_user_id": tg_user_id})

    def links_for_user(self, user):
        return [{**l, "prefs": {**DEFAULT_PREFS, **(l.get("prefs") or {})}}
                for l in self.db.select("telegram_links", {"user_id": user})]

    # ---------- data lifecycle ----------
    def _purge_user_video(self, user, video_id):
        """Delete everything THIS user has for a video (transcripts, jobs, results, clips, decisions). Others' data is untouched."""
        clips = [c["id"] for c in self.db.select("clip_recommendations", {"user_id": user, "video_id": video_id}, cols="id")]
        self.db.delete("editorial_decisions", {"user_id": user}, in_=("clip_id", clips))
        for table in ("clip_recommendations", "analysis_results", "analysis_jobs", "transcripts"):
            self.db.delete(table, {"user_id": user, "video_id": video_id})

    def _still_in_a_project(self, user, video_id):
        mine = {p["id"] for p in self.db.select("projects", {"owner_id": user}, cols="id")}
        return any(l["project_id"] in mine for l in self.db.select("project_videos", {"video_id": video_id}))

    def delete_video(self, user, video_id):
        """Remove a reel from ALL of the user's projects and delete the user's analysis of it."""
        self.get_video(user, video_id)
        for p in self.db.select("projects", {"owner_id": user}, cols="id"):
            self.db.delete("project_videos", {"project_id": p["id"], "video_id": video_id})
        self._purge_user_video(user, video_id)

    def delete_project(self, user, project_id):
        self.get_project(user, project_id)
        vids = [l["video_id"] for l in self.db.select("project_videos", {"project_id": project_id})]
        self.db.delete("project_videos", {"project_id": project_id})
        self.db.delete("projects", {"id": project_id, "owner_id": user})
        for v in vids:  # a reel that is in no other project of this user is deleted with its analysis
            if not self._still_in_a_project(user, v):
                self._purge_user_video(user, v)
        return len(vids)

    def export_data(self, user):
        """Everything this user owns, as plain JSON (their data, their right to take it with them)."""
        projects = self.db.select("projects", {"owner_id": user})
        links = self.db.select("project_videos", in_=("project_id", [p["id"] for p in projects]))
        vids = self.db.select("videos", in_=("id", list({l["video_id"] for l in links})))
        clips = self.db.select("clip_recommendations", {"user_id": user})
        return {"exported_at": now_iso(), "projects": projects, "project_videos": links, "videos": vids,
                "transcripts": self.db.select("transcripts", {"user_id": user}),
                "analysis_jobs": self.db.select("analysis_jobs", {"user_id": user}),
                "analysis_results": self.db.select("analysis_results", {"user_id": user}),
                "clips": clips, "decisions": self.db.select("editorial_decisions", {"user_id": user}),
                "telegram_links": [{k: v for k, v in l.items() if k != "state"} for l in self.db.select("telegram_links", {"user_id": user})]}

    def delete_account_data(self, user):
        """Erase everything the user owns. AI usage rows are kept for the cost log but anonymised."""
        counts = {"projects": len(self.db.select("projects", {"owner_id": user}, cols="id"))}
        for p in self.db.select("projects", {"owner_id": user}, cols="id"):
            self.delete_project(user, p["id"])
        for table in ("editorial_decisions", "clip_recommendations", "analysis_results", "analysis_jobs", "transcripts",
                      "telegram_links", "link_tokens"):
            self.db.delete(table, {"user_id": user})
        self.db.update("llm_usage", {"user_id": user}, {"user_id": None})
        return counts

    # ---------- operations ----------
    def ops_stats(self):
        rows = self.db.select("analysis_jobs", order="created_at", desc=True, limit=500, cols="status,created_at,finished_at")
        now = self.clock()
        by_status, oldest = {}, 0.0
        for r in rows:
            by_status[r["status"]] = by_status.get(r["status"], 0) + 1
            if r["status"] == "queued":
                oldest = max(oldest, (now - parse_ts(r["created_at"])).total_seconds())
        day = now.timestamp() - 86400
        recent = [r for r in rows if parse_ts(r["created_at"]).timestamp() >= day]
        from llm import Meter
        return {"jobs_by_status": by_status, "oldest_queued_seconds": int(oldest),
                "completed_24h": sum(1 for r in recent if r["status"] == "completed"),
                "failed_24h": sum(1 for r in recent if r["status"] == "failed"),
                "month_spend_usd": round(Meter(self.db, None, None, self.budget_usd).month_spend(), 4)}
