"""Background job runner: one worker thread, so Telegram/web requests never wait on analysis."""
import logging
import queue
import threading

import pipeline

log = logging.getLogger("jobs")


class JobRunner:
    def __init__(self, svc, on_done=None):
        self.svc, self.on_done, self.q = svc, on_done, queue.Queue()
        self._thread = None

    def enqueue(self, job_id: str):
        self.q.put(job_id)

    def process(self, job_id: str):
        try:
            job = pipeline.run_job(self.svc, job_id)
            if job and self.on_done and (job["status"] in ("completed", "failed")
                                         or (job["status"] == "waiting_for_transcript" and job.get("error"))):
                self.on_done(job_id)
        except Exception:
            log.exception("job %s crashed", job_id)

    def drain(self):
        """Process everything queued, right now (used by tests)."""
        while True:
            try:
                self.process(self.q.get_nowait())
            except queue.Empty:
                return

    def recover(self):
        """After a restart (free hosts sleep), re-queue jobs that were waiting to run."""
        for j in self.svc.db.select("analysis_jobs", {"status": "queued"}):
            self.enqueue(j["id"])
        for j in self.svc.db.select("analysis_jobs", {"status": "analysing"}):
            self.svc.db.update("analysis_jobs", {"id": j["id"]}, {"status": "queued"})
            self.enqueue(j["id"])

    def start(self):
        def loop():
            while True:
                self.process(self.q.get())
        self._thread = threading.Thread(target=loop, daemon=True, name="job-worker")
        self._thread.start()
