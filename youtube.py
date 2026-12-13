"""YouTube URL validation and metadata (official Data API only; no downloading)."""
import os
import re
from urllib.parse import urlparse, parse_qs

ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be", "www.youtu.be"}


def parse_video_id(url: str) -> str | None:
    """Return the 11-char video ID, or None if the URL is not a valid YouTube video link."""
    url = (url or "").strip()
    if not url:
        return None
    if "://" not in url:
        url = "https://" + url
    try:
        u = urlparse(url)
    except ValueError:
        return None
    host = (u.hostname or "").lower()
    if host not in HOSTS:
        return None
    if host.endswith("youtu.be"):
        candidate = u.path.strip("/").split("/")[0]
    else:
        parts = [p for p in u.path.split("/") if p]
        if u.path.startswith("/watch"):
            candidate = (parse_qs(u.query).get("v") or [""])[0]
        elif parts and parts[0] in {"shorts", "live", "embed", "v"} and len(parts) > 1:
            candidate = parts[1]
        else:
            return None
    return candidate if ID_RE.match(candidate) else None


def parse_duration(iso: str) -> int:
    """ISO 8601 duration (PT1H2M3S) to seconds."""
    m = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", iso or "")
    if not m:
        return 0
    d, h, mi, s = (int(x or 0) for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + s


def fetch_metadata(video_ids: list[str]) -> dict[str, dict]:
    """One videos.list call per 50 IDs (1 quota unit each). Missing/private videos are absent."""
    import httpx

    key = os.environ["YOUTUBE_API_KEY"]
    out: dict[str, dict] = {}
    for i in range(0, len(video_ids), 50):
        batch = video_ids[i : i + 50]
        r = httpx.get(
            "https://www.googleapis.com/youtube/v3/videos",
            params={"part": "snippet,contentDetails", "id": ",".join(batch), "key": key},
            timeout=15,
        )
        r.raise_for_status()
        for item in r.json().get("items", []):
            sn = item["snippet"]
            out[item["id"]] = {
                "title": sn.get("title"),
                "channel_id": sn.get("channelId"),
                "channel_name": sn.get("channelTitle"),
                "published_at": sn.get("publishedAt"),
                "duration_seconds": parse_duration(item["contentDetails"].get("duration", "")),
            }
    return out
