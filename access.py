"""Access control, limits and web-security helpers. Pure functions: easy to test, no framework needed."""
import ipaddress
import os
import time
from dataclasses import dataclass


def parse_list(value) -> set:
    return {x.strip().lower() for x in (value or "").split(",") if x.strip()}


def parse_ids(value) -> set:
    out = set()
    for x in (value or "").split(","):
        x = x.strip()
        if x.lstrip("-").isdigit():
            out.add(int(x))
    return out


def is_allowed(email, allowed: set) -> bool:
    """Empty allowlist = open registration (selfcheck warns about it)."""
    return not allowed or (email or "").strip().lower() in allowed


class TTLCache:
    """Tiny in-process cache (used so we don't ask Supabase to verify the same login token on every request)."""
    def __init__(self, ttl=60.0, maxsize=2000, clock=time.monotonic):
        self.ttl, self.maxsize, self.clock, self.data = ttl, maxsize, clock, {}

    def get(self, key):
        hit = self.data.get(key)
        if hit and hit[0] > self.clock():
            return hit[1]
        self.data.pop(key, None)
        return None

    def set(self, key, value):
        if len(self.data) >= self.maxsize:
            now = self.clock()
            self.data = {k: v for k, v in self.data.items() if v[0] > now}
            if len(self.data) >= self.maxsize:
                self.data.clear()
        self.data[key] = (self.clock() + self.ttl, value)


def client_ip(headers, peer=None) -> str:
    """Real client address behind a proxy (Render sets X-Forwarded-For). Garbage values are ignored."""
    xff = (headers.get("x-forwarded-for") or "").split(",")[0].strip()
    for cand in (xff, peer or ""):
        try:
            return str(ipaddress.ip_address(cand))
        except ValueError:
            continue
    return "unknown"


MAX_BODY_BYTES = 3_000_000   # transcripts are capped at 2 MB; the rest is multipart overhead


def security_headers(https=True) -> dict:
    h = {
        "Content-Security-Policy": ("default-src 'self'; script-src 'self' https://cdn.jsdelivr.net; style-src 'self' 'unsafe-inline'; "
                                    "connect-src 'self' https://*.supabase.co wss://*.supabase.co; img-src 'self' data:; "
                                    "frame-ancestors 'none'; base-uri 'self'; form-action 'self'; object-src 'none'"),
        "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
        "Permissions-Policy": "camera=(), microphone=(), geolocation=()", "Cache-Control": "no-store",
    }
    if https:
        h["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return h


@dataclass
class Limits:
    max_jobs_per_day: int = 20          # analyses a user may START per UTC day
    max_active_jobs: int = 5            # analyses running or waiting at once
    max_video_minutes: int = 180        # longer videos are refused (when the length is known) and never transcribed
    max_projects: int = 100
    max_videos_per_project: int = 200
    stuck_minutes: int = 20             # no heartbeat for this long = the worker died
    max_attempts: int = 2               # automatic retries for temporary failures
    single_instance: bool = True        # one server process: anything in-flight at startup is dead and is re-queued

    @classmethod
    def from_env(cls, env):
        def num(key, default):
            try:
                v = int(float(env.get(key) or default))
                return v if v > 0 else default
            except ValueError:
                return default
        return cls(num("MAX_JOBS_PER_USER_PER_DAY", 20), num("MAX_ACTIVE_JOBS_PER_USER", 5), num("MAX_VIDEO_MINUTES", 180),
                   num("MAX_PROJECTS_PER_USER", 100), num("MAX_VIDEOS_PER_PROJECT", 200), num("STUCK_JOB_MINUTES", 20),
                   num("MAX_JOB_ATTEMPTS", 2), (env.get("SINGLE_INSTANCE") or "1").strip().lower() not in ("0", "false", "no"))
