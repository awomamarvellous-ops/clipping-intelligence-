"""Parse user-provided transcripts (SRT, VTT, plain text) into source-relative segments."""
import re

TS = re.compile(r"(?:(\d+):)?(\d{1,2}):(\d{2})[.,](\d{1,3})")
ARROW = re.compile(r"(\S+)\s*-->\s*(\S+)")


def _seconds(ts: str) -> float | None:
    m = TS.fullmatch(ts.strip())
    if not m:
        return None
    h, mi, s, ms = m.groups()
    return int(h or 0) * 3600 + int(mi) * 60 + int(s) + int(ms.ljust(3, "0")) / 1000


def parse_transcript(text: str) -> dict:
    """Returns {timing: 'segment'|'none', segments: [{start, end, text}]}.

    Plain text has no timing, so it is stored with timing='none' and
    start/end = null. Timestamp-dependent features must check this.
    """
    text = (text or "").replace("\r\n", "\n").lstrip("\ufeff").strip()
    if not text:
        return {"timing": "none", "segments": []}

    segments = []
    for block in re.split(r"\n\s*\n", text):
        lines = [l.strip() for l in block.split("\n") if l.strip()]
        for idx, line in enumerate(lines):
            m = ARROW.search(line)
            if not m:
                continue
            start, end = _seconds(m.group(1)), _seconds(m.group(2))
            body = " ".join(lines[idx + 1 :])
            body = re.sub(r"<[^>]+>", "", body).strip()
            if start is not None and end is not None and body:
                segments.append({"start": start, "end": end, "text": body})
            break

    if segments:
        return {"timing": "segment", "segments": segments}

    paragraphs = [p.replace("\n", " ").strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    return {"timing": "none", "segments": [{"start": None, "end": None, "text": p} for p in paragraphs]}
