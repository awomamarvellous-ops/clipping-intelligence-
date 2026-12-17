"""Transcript -> analysis pipeline.

v0.2 implements a real, honest first stage: a TRANSCRIPT AUDIT (timing integrity, coverage,
issues). It does NOT detect moments or recommend clips; that engine is not implemented yet.
Clip bounds validation and segment snapping are implemented so v0.3 has a verified base."""
from datetime import timedelta

from db import now_iso, parse_ts
from transcript import sanitize_segments

ENGINE, VERSION = "transcript_audit", "0.4"
LARGE_GAP, OVERLAP_TOL, DURATION_TOL = 60.0, 0.25, 2.0


def _issue(level, code, message, index=None):
    return {"level": level, "code": code, "message": message, "index": index}


def audit_transcript(tx: dict, duration: int | None = None) -> dict:
    segs, timing = tx["segments"], tx["timing"]
    words = sum(len((s.get("text") or "").split()) for s in segs)
    issues: list[dict] = []
    out = {
        "engine": ENGINE, "engine_version": VERSION, "timing": timing, "segments": len(segs),
        "words": words, "issues": issues, "timestamp_ready": False, "timed_seconds": None,
        "first_start": None, "last_end": None, "clips": [], "clip_engine": "not_implemented",
    }
    if not words:
        issues.append(_issue("error", "empty", "The transcript has no text."))
        return out
    if timing != "segment":
        issues.append(_issue("info", "untimed", "No timestamps in this transcript, so exact clip boundaries "
                             "can't be produced from it. Upload an .srt or .vtt for timestamps."))
        return out

    prev_start = prev_end = None
    timed = 0.0
    for i, s in enumerate(segs):
        a, b = s["start"], s["end"]
        if b <= a:
            issues.append(_issue("error", "bad_range", f"Segment {i + 1} ends before it starts.", i))
        else:
            timed += b - a
        if prev_start is not None and a < prev_start:
            issues.append(_issue("error", "non_monotonic", f"Segment {i + 1} starts before the previous one.", i))
        if prev_end is not None:
            gap = a - prev_end
            if gap < -OVERLAP_TOL:
                issues.append(_issue("warning", "overlap", f"Segment {i + 1} overlaps the previous by {-gap:.1f}s.", i))
            elif gap > LARGE_GAP:
                issues.append(_issue("info", "gap", f"{gap:.0f}s with no captions before segment {i + 1}.", i))
        prev_start, prev_end = a, max(b, prev_end or b)

    out.update(first_start=segs[0]["start"], last_end=prev_end, timed_seconds=round(timed, 3))
    if duration and prev_end > duration + DURATION_TOL:
        issues.append(_issue("warning", "beyond_duration",
                             f"Transcript runs {prev_end - duration:.0f}s past the video's length. "
                             "It may belong to a different upload or cut."))
    if duration and duration - prev_end > max(120, 0.1 * duration):
        issues.append(_issue("warning", "ends_early", f"The transcript stops {duration - prev_end:.0f}s before the video ends."))
    out["issue_counts"] = {lv: sum(1 for x in issues if x["level"] == lv) for lv in ("error", "warning", "info")}
    del issues[50:]
    out["timestamp_ready"] = out["issue_counts"]["error"] == 0
    return out


def validate_clip_bounds(start, end, tx: dict, duration=None, min_len=5.0, max_len=180.0) -> dict:
    """Checks a proposed clip against a timed transcript. Returns issues plus a SEGMENT-LEVEL snap
    (caption boundaries, not word-level and not frame-verified)."""
    issues = []
    if tx["timing"] != "segment":
        return {"ok": False, "issues": [_issue("error", "untimed", "Needs a timed transcript.")], "snapped": None}
    if start < 0 or end <= start:
        issues.append(_issue("error", "bad_range", "End must be after start, and start can't be negative."))
    else:
        length = end - start
        if length < min_len:
            issues.append(_issue("warning", "too_short", f"Clip is only {length:.1f}s."))
        if length > max_len:
            issues.append(_issue("warning", "too_long", f"Clip is {length:.0f}s long."))
    if duration and end > duration + DURATION_TOL:
        issues.append(_issue("error", "beyond_duration", "Clip ends after the video does."))
    segs = tx["segments"]
    if segs and (start < segs[0]["start"] or end > max(s["end"] for s in segs) + DURATION_TOL):
        issues.append(_issue("warning", "outside_transcript", "Part of the clip is outside the transcript."))

    snapped = None
    if not any(i["level"] == "error" for i in issues):
        s0 = next((x["start"] for x in segs if x["end"] > start), None)
        e0 = next((y["end"] for y in reversed(segs) if y["start"] < end), None)
        if s0 is not None and e0 is not None and e0 > s0:
            snapped = {"start": s0, "end": e0, "level": "segment"}
    return {"ok": not any(i["level"] == "error" for i in issues), "issues": issues, "snapped": snapped}


def _set(db, job_id, **vals):
    return db.update("analysis_jobs", {"id": job_id}, vals)[0]


def _transient(exc):
    return getattr(exc, "kind", None) in ("rate_limit", "unavailable")


def _retry_later(svc, job, exc, what):
    """A temporary AI failure is retried automatically with a growing delay, up to max_attempts. Returns the job, or None."""
    attempts = job.get("attempts") or 1
    if _transient(exc) and attempts < svc.limits.max_attempts:
        delay = 60 * 2 ** (attempts - 1)
        return _set(svc.db, job["id"], status="queued", run_after=(svc.clock() + timedelta(seconds=delay)).isoformat(),
                    error=f"Temporary AI problem during {what}; retrying automatically. ({exc})"[:300])
    return None


def run_job(svc, job_id: str):
    """Claim a queued job and run the whole flow: (auto-transcribe) -> audit -> find clips -> store.
    Safe to call twice. Every path ends in a visible state; a transcript, once saved, is never lost."""
    from llm import LLMError
    db = svc.db
    rows = db.select("analysis_jobs", {"id": job_id})
    if not rows or rows[0]["status"] != "queued":
        return None
    if rows[0].get("run_after") and parse_ts(rows[0]["run_after"]) > svc.clock():
        return None  # waiting out a retry delay
    claimed = db.update("analysis_jobs", {"id": job_id, "status": "queued"},
                        {"status": "analysing", "started_at": now_iso(), "heartbeat_at": now_iso(),
                         "attempts": (rows[0].get("attempts") or 0) + 1, "run_after": None})
    if not claimed:
        return None  # another worker claimed it first
    job = claimed[0]
    user, vid = job["user_id"], job["video_id"]
    brain, notes = svc.make_brain(user, job_id), []
    if brain:
        brain.beat = lambda: db.update("analysis_jobs", {"id": job_id}, {"heartbeat_at": now_iso()})
    try:
        video = db.select("videos", {"id": vid})[0]
        tx = svc.latest_transcript(user, vid)

        # 1. no usable (timed) transcript: let the AI watch the public video and transcribe it
        if (tx is None or tx["timing"] != "segment") and brain and brain.has("transcribe"):
            from transcribe import transcribe_video
            _set(db, job_id, status="transcribing")
            try:
                from transcribe import CHUNK_SECONDS
                max_chunks = -(-svc.limits.max_video_minutes * 60 // CHUNK_SECONDS)   # never transcribe past the length limit
                res = transcribe_video(brain, video["url"], video.get("duration_seconds"), max_chunks=max_chunks)
                llm = brain.roles["transcribe"]
                tx = svc.save_auto_transcript(user, vid, res, llm.provider, llm.model)
                notes += res["notes"]
            except LLMError as exc:
                retry = _retry_later(svc, job, exc, "transcription") if tx is None else None
                if retry:
                    return retry
                if exc.kind in ("budget", "quota", "rate_limit") and tx is None:
                    return _set(db, job_id, status="failed", error=str(exc)[:300], finished_at=now_iso())
                if tx is None:
                    return _set(db, job_id, status="waiting_for_transcript",
                                error=f"Couldn't transcribe automatically: {exc}"[:300])
                notes.append(f"Couldn't get timestamps automatically ({exc}); using your untimed transcript.")
            _set(db, job_id, status="analysing")
        if tx is None:
            return _set(db, job_id, status="waiting_for_transcript", error=None)

        # 2. audit what we have (impossible segments are removed first, so a few bad lines can't block everything)
        if tx["timing"] == "segment":
            clean, removed = sanitize_segments(tx["segments"])
            if removed:
                notes.append(f"{removed} segment(s) with impossible timing were ignored.")
            tx = {**tx, "segments": clean}
        payload = audit_transcript(tx, video.get("duration_seconds"))
        prov = tx.get("provenance") or {}
        payload["transcript"] = {"source": tx.get("source"), "approximate": bool(prov.get("approximate")),
                                 "complete": prov.get("complete"),
                                 "notes": list(dict.fromkeys(notes + list(prov.get("warnings") or [])))}
        clips, clip_engine = [], "not_configured"

        # 3. find clips (only on a trustworthy timed transcript)
        if brain and brain.has("scout", "judge"):
            if tx["timing"] != "segment":
                clip_engine = "needs_timed_transcript"
            elif not payload["timestamp_ready"]:
                clip_engine = "timestamps_unusable"
            else:
                from agents import find_clips
                length = svc.user_prefs(user).get("clip_length", "m")
                tx_for_ai = {**tx, "source": tx.get("source")}
                try:
                    out = find_clips(brain, tx_for_ai, video.get("duration_seconds"), length)
                except LLMError as exc:
                    payload["llm"] = brain.meter.summary()
                    retry = _retry_later(svc, job, exc, "the clip search")
                    if retry:
                        return retry
                    return _set(db, job_id, status="failed", error=f"Clip search failed: {exc}"[:300], finished_at=now_iso())
                clips, clip_engine = out["clips"], "ok"
                payload["agent_stats"], payload["transcript"]["notes"] = out["stats"], payload["transcript"]["notes"] + out["notes"]
        payload["clip_engine"], payload["clip_count"] = clip_engine, len(clips)
        payload["near_miss"] = bool(clips and clips[0].get("near_miss"))
        if brain:
            payload["llm"] = brain.meter.summary()
        result = db.insert("analysis_results", {"job_id": job_id, "user_id": user, "video_id": vid, "engine": "full_analysis",
                                                "engine_version": VERSION, "payload": payload})
        svc.store_clips(user, vid, result["id"], clips)
        return _set(db, job_id, status="completed", error=None, finished_at=now_iso())
    except Exception as exc:  # job must always end in a visible state
        return _set(db, job_id, status="failed", error=f"{type(exc).__name__}: {exc}"[:300], finished_at=now_iso())
