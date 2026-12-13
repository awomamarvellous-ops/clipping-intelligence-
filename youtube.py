"""YouTube URL validation and metadata. Official API when a key exists, public oEmbed otherwise.
No downloading, no scraping."""
import re
from urllib.parse import urlparse, parse_qs

ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be", "www.youtu.be"}


def parse_video_id(url: str) -> str | None:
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
    m = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", iso or "")
    if not m:
        return 0
    d, h, mi, s = (int(x or 0) for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + s


class QuotaError(Exception):
    pass


class ApiUnavailable(Exception):
    pass


def fetch_metadata(video_ids: list[str], key: str, get=None) -> dict[str, dict]:
    """YouTube Data API videos.list (1 quota unit per 50 ids). Validates the response shape."""
    if get is None:
        import httpx
        get = httpx.get
    out: dict[str, dict] = {}
    for i in range(0, len(video_ids), 50):
        batch = video_ids[i : i + 50]
        r = get(
            "https://www.googleapis.com/youtube/v3/videos",
            params={"part": "snippet,contentDetails", "id": ",".join(batch), "key": key},
            timeout=15,
        )
        if r.status_code == 403 and "quota" in r.text.lower():
            raise QuotaError("YouTube API quota exhausted")
        if r.status_code != 200:
            raise ApiUnavailable(f"YouTube API returned {r.status_code}")
        data = r.json()
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise ApiUnavailable("Unexpected YouTube API response")
        for item in items:
            try:
                sn = item["snippet"]
                out[item["id"]] = {
                    "title": str(sn["title"]),
                    "channel_id": sn.get("channelId"),
                    "channel_name": sn.get("channelTitle"),
                    "published_at": sn.get("publishedAt"),
                    "duration_seconds": parse_duration(item.get("contentDetails", {}).get("duration", "")),
                    "source": "youtube_api",
                }
            except (KeyError, TypeError):
                continue
    return out


def oembed_one(video_id: str, get=None) -> dict | None:
    """Key-free title + channel name from YouTube's public oEmbed endpoint. No duration."""
    try:
        if get is None:
            import httpx
            get = httpx.get
        r = get(
            "https://www.youtube.com/oembed",
            params={"url": f"https://www.youtube.com/watch?v={video_id}", "format": "json"},
            timeout=10,
        )
        if r.status_code != 200:
            return None
        d = r.json()
        if not isinstance(d, dict) or not isinstance(d.get("title"), str):
            return None
        return {"title": d["title"], "channel_name": d.get("author_name"), "source": "oembed"}
    except Exception:  # network or parse failure: fall back to unverified manual metadata
        return None


class MetadataResolver:
    """Call with a list of ids -> (found: {id: meta}, rejected: {ids the API says don't exist}).
    Order: official API (if a key is set) -> oEmbed -> nothing (caller stores as unverified)."""

    def __init__(self, api_key=None, api_fetch=fetch_metadata, oembed_fetch=oembed_one):
        self.api_key, self.api_fetch, self.oembed_fetch = api_key or None, api_fetch, oembed_fetch

    def __call__(self, ids):
        found, rejected = {}, set()
        if self.api_key:
            try:
                found = self.api_fetch(list(ids), self.api_key)
                rejected = {i for i in ids if i not in found}
            except Exception:  # quota, bad key, network: degrade to key-free mode
                found, rejected = {}, set()
        for i in ids:
            if i in found or i in rejected:
                continue
            m = self.oembed_fetch(i)
            if m:
                found[i] = m
        return found, rejected
