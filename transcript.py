"""Parse SRT / VTT / plain-text transcripts. Never invents timestamps."""
import re

TS = re.compile(r"(?:(\d+):)?(\d{1,2}):(\d{2})[.,](\d{1,3})")
ARROW = re.compile(r"(\S+)\s*-->\s*(\S+)")


class TranscriptError(ValueError):
    """Raised with a message that is safe to show the user."""


def _seconds(ts: str) -> float | None:
    m = TS.fullmatch(ts.strip())
    if not m:
        return None
    h, mi, s, ms = m.groups()
    return int(h or 0) * 3600 + int(mi) * 60 + int(s) + int(ms.ljust(3, "0")) / 1000


def parse_transcript(text: str) -> dict:
    """Returns {timing: 'segment'|'none', segments: [{start, end, text}], warnings: [str]}.

    Plain text is returned with timing='none' and start/end = None.
    Raises TranscriptError for empty, binary or unreadable-timestamp files.
    """
    text = (text or "").replace("\r\n", "\n").lstrip("\ufeff")
    if "\x00" in text:
        raise TranscriptError("That looks like a binary file, not a transcript. Use .srt, .vtt or .txt.")
    text = text.strip()
    if not text:
        raise TranscriptError("The transcript is empty.")

    segments, bad, saw_arrow = [], 0, False
    for block in re.split(r"\n\s*\n", text):
        lines = [l.strip() for l in block.split("\n") if l.strip()]
        for idx, line in enumerate(lines):
            m = ARROW.search(line)
            if not m:
                continue
            saw_arrow = True
            start, end = _seconds(m.group(1)), _seconds(m.group(2))
            body = re.sub(r"<[^>]+>", "", " ".join(lines[idx + 1 :])).strip()
            if start is None or end is None or end <= start or not body:
                bad += 1
            else:
                segments.append({"start": start, "end": end, "text": body})
            break

    if saw_arrow and not segments:
        raise TranscriptError(
            "This looks like an SRT/VTT file, but none of its timestamps could be read. "
            "Expected lines like 00:01:02,500 --> 00:01:05,000."
        )
    if segments:
        warnings = [f"{bad} caption block(s) were skipped (unreadable timing or empty text)."] if bad else []
        return {"timing": "segment", "segments": segments, "warnings": warnings}

    paragraphs = [p.replace("\n", " ").strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    return {
        "timing": "none",
        "segments": [{"start": None, "end": None, "text": p} for p in paragraphs],
        "warnings": [],
    }


def sanitize_segments(segs, trim_overlaps=False):
    """Make a timed transcript safe to analyse: sort by time and drop impossible ranges. Optionally trim overlaps
    (used for AI transcripts only: a human's .srt keeps its exact times). Returns (clean_segments, removed_count)."""
    ordered = sorted((x for x in segs if x.get("start") is not None and x.get("end") is not None),
                     key=lambda x: (x["start"], x["end"]))
    clean, removed, prev_end = [], len(segs) - len(ordered), None
    for x in ordered:
        a, b = x["start"], x["end"]
        if trim_overlaps and prev_end is not None and a < prev_end:
            a = prev_end
        if b <= a:
            removed += 1
            continue
        clean.append({**x, "start": round(a, 3), "end": round(b, 3)})
        prev_end = max(prev_end or 0, b)
    return clean, removed
