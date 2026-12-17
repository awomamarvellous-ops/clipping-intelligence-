"""Observability: JSON logs and simple counters (rendered in Prometheus text format)."""
import json
import logging
import threading
import time

_lock = threading.Lock()
_counters: dict = {}
STARTED = time.time()


def inc(name: str, n: int = 1):
    with _lock:
        _counters[name] = _counters.get(name, 0) + n


def snapshot() -> dict:
    with _lock:
        return dict(_counters)


def render_metrics(gauges: dict | None = None) -> str:
    lines = ["# Clip Intelligence metrics", f"clip_uptime_seconds {int(time.time() - STARTED)}"]
    for k, v in sorted(snapshot().items()):
        lines.append(f"clip_{k}_total {v}")
    for k, v in sorted((gauges or {}).items()):
        if isinstance(v, (int, float)):
            lines.append(f"clip_{k} {v}")
    return "\n".join(lines) + "\n"


class JsonFormatter(logging.Formatter):
    """One JSON object per line: easy to search in Render's log viewer or any log tool."""
    def format(self, record):
        out = {"ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"), "level": record.levelname, "logger": record.name,
               "msg": record.getMessage()}
        for k in ("rid", "job", "user", "path", "status", "ms"):
            if hasattr(record, k):
                out[k] = getattr(record, k)
        if record.exc_text:
            out["exc"] = record.exc_text
        elif record.exc_info:
            out["exc"] = self.formatException(record.exc_info)
        return json.dumps(out, default=str)
