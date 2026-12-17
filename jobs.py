"""Background job runner. The DATABASE is the queue (so a restart, a sleeping host or a second instance can't lose
work); the in-memory queue is only a wake-up signal. Claims are atomic, so running several workers is safe."""
import logging
import queue
import threading
import time
from datetime import timedelta

import obs
import pipeline
from db import now_iso, parse_ts

log = logging.getLogger("jobs")


class JobRunner:
    def __init__(self, svc, on_done=None, poll_seconds=15, sweep_seconds=60):
        self.svc, self.on_done, self.q = svc, on_done, queue.Queue()
        self.poll_seconds, self.sweep_seconds = poll_seconds, sweep_seconds
        self._threads, self._stop, self.last_tick = [], threading.Event(), 0.0

    def enqueue(self, job_id: str):
        self.q.put(job_id)

    def _notify(self, job_id):
        if self.on_done:
            try:
                self.on_done(job_id)
            except Exception:
                log.exception("notification failed", extra={"job": job_id})

    def process(self, job_id: str):
        """Run one job if it is runnable right now. Returns the job row, or None if nothing ran."""
        try:
            job = pipeline.run_job(self.svc, job_id)
        except Exception:
            log.exception("job crashed", extra={"job": job_id})
            obs.inc("job_crashes")
            return None
        if job:
            if job["status"] == "completed":
                obs.inc("jobs_completed")
            elif job["status"] == "failed":
                obs.inc("jobs_failed")
            if self.on_done and (job["status"] in ("completed", "failed")
                                 or (job["status"] == "waiting_for_transcript" and job.get("error"))):
                self._notify(job_id)
        return job

    def scan(self, limit=10) -> int:
        """Pick up queued jobs straight from the database (covers other instances, restarts and retry delays)."""
        ran, now = 0, self.svc.clock()
        for j in self.svc.db.select("analysis_jobs", {"status": "queued"}, order="created_at", limit=limit):
            if j.get("run_after") and parse_ts(j["run_after"]) > now:
                continue
            if self.process(j["id"]):
                ran += 1
        return ran

    def drain(self):
        """Process everything runnable right now (used by tests)."""
        while True:
            ran = 0
            while True:
                try:
                    jid = self.q.get_nowait()
                except queue.Empty:
                    break
                ran += 1 if self.process(jid) else 0
            ran += self.scan()
            if not ran:
                return

    def sweep(self, stuck_minutes=None):
        """Recover jobs whose worker died: no heartbeat for stuck_minutes. Re-queue, or fail after max_attempts."""
        lim = self.svc.limits
        minutes = lim.stuck_minutes if stuck_minutes is None else stuck_minutes
        cutoff, found = self.svc.clock() - timedelta(minutes=minutes), 0
        for status in ("analysing", "transcribing"):
            for j in self.svc.db.select("analysis_jobs", {"status": status}):
                last = parse_ts(j.get("heartbeat_at") or j.get("started_at") or j["created_at"])
                if last > cutoff:
                    continue
                found += 1
                if (j.get("attempts") or 0) < lim.max_attempts:
                    self.svc.db.update("analysis_jobs", {"id": j["id"], "status": status},
                                       {"status": "queued", "error": "The worker stopped; retrying automatically."})
                    self.enqueue(j["id"])
                    obs.inc("jobs_recovered")
                else:
                    self.svc.db.update("analysis_jobs", {"id": j["id"], "status": status},
                                       {"status": "failed", "finished_at": now_iso(),
                                        "error": f"Timed out after {lim.max_attempts} attempts. Try again."})
                    obs.inc("jobs_failed")
                    self._notify(j["id"])
        return found

    def recover(self):
        """At startup. With one server process, anything in flight belonged to the process that just died."""
        self.sweep(0 if self.svc.limits.single_instance else None)
        for j in self.svc.db.select("analysis_jobs", {"status": "queued"}):
            self.enqueue(j["id"])

    def start(self, workers=1):
        def loop():
            last_sweep = time.monotonic()
            while not self._stop.is_set():
                try:
                    try:
                        jid = self.q.get(timeout=self.poll_seconds)
                    except queue.Empty:
                        jid = None
                    if jid:
                        self.process(jid)
                    self.scan()
                    if time.monotonic() - last_sweep > self.sweep_seconds:
                        self.sweep()
                        last_sweep = time.monotonic()
                    self.last_tick = time.time()
                except Exception:
                    log.exception("worker loop error")
                    time.sleep(2)
        for n in range(workers):
            t = threading.Thread(target=loop, daemon=True, name=f"job-worker-{n}")
            t.start()
            self._threads.append(t)

    def stop(self):
        self._stop.set()

    def stats(self):
        return {"alive": any(t.is_alive() for t in self._threads), "workers": len(self._threads),
                "seconds_since_tick": int(time.time() - self.last_tick) if self.last_tick else None,
                "in_memory_queue": self.q.qsize()}
