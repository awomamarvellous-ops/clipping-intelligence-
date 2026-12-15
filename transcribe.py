"""Automatic transcription: Gemini watches the public YouTube link itself (an official Google feature),
in 10-minute slices. We never download or store the video.

HONEST LIMITS: the text is AI-generated (wording may differ slightly from what was said) and the timestamps are
approximate. Nothing produced here is ever marked verified."""
import json
import logging

from agents import fmt_ts, parse_time
from llm import LLMError
from selfcheck import redact
from transcript import sanitize_segments

log = logging.getLogger("transcribe")
START_KEYS = ("start", "start_time", "startTime", "start_seconds", "begin", "from", "timestamp", "time")
END_KEYS = ("end", "end_time", "endTime", "end_seconds", "to", "stop")
TEXT_KEYS = ("text", "transcript", "content", "speech", "caption", "line", "sentence")
RETRY_HINT = ('\n\nYour last answer had the wrong shape. Reply with EXACTLY this shape and nothing else: '
              '{"segments":[{"start":0,"end":5,"text":"..."}]}')

CHUNK_SECONDS = 600
MAX_CHUNKS = 18  # 3 hours
SYSTEM = ("You are a verbatim transcription engine for a video editor. Transcribe exactly what is said. Never "
          "summarise, paraphrase, translate or add words. Mark unclear speech as [inaudible]. Never invent text.")


def _prompt(clip_len):
    return (f"Transcribe the speech in this video clip, which is {int(clip_len)} seconds long.\n"
            'Return JSON only: {"segments":[{"start":<seconds>,"end":<seconds>,"text":"..."}]}\n'
            "Rules: start and end are seconds measured from the START OF THIS CLIP (the clip begins at 0). "
            "Each segment is one sentence or phrase of about 3 to 15 seconds. Keep segments in order with no overlaps. "
            'If there is no speech, return {"segments":[]}.')


def _pick(d, keys):
    for k in keys:
        if d.get(k) not in (None, ""):
            return d[k]
    return None


def extract_segments(obj, depth=0):
    """Find the list of segments in whatever shape the model returned (a bare list, a differently named key,
    or nested one level). None means there really isn't one."""
    if isinstance(obj, list):
        return obj
    if isinstance(obj, dict) and depth < 3:
        for key in ("segments", "transcript", "transcription", "captions", "lines", "results", "items"):
            if isinstance(obj.get(key), list):
                return obj[key]
        for v in obj.values():
            if isinstance(v, list) and v and all(isinstance(x, dict) for x in v):
                return v
        for v in obj.values():
            if isinstance(v, dict):
                found = extract_segments(v, depth + 1)
                if found is not None:
                    return found
    return None


def describe(obj):
    """Shape only, never content: safe to show the user."""
    if isinstance(obj, dict):
        return "an object with keys: " + (", ".join(str(k) for k in list(obj)[:6]) or "none")
    return type(obj).__name__


def _normalise(raw, offset, clip_len):
    """Turn the model's segments into absolute video time. The model may answer in clip-relative time (asked for)
    or whole-video time. We test BOTH readings against the whole slice and keep the one that fits best, instead of
    guessing from the first segment. Returns (segments, info)."""
    items = [r for r in raw if isinstance(r, dict)]
    dropped = len(raw) - len(items)
    parsed = [[parse_time(_pick(r, START_KEYS)), parse_time(_pick(r, END_KEYS)), str(_pick(r, TEXT_KEYS) or "").strip()] for r in items]
    for i, row in enumerate(parsed):  # some models give only start times: the end is the next start
        if row[1] is None and row[0] is not None:
            nxt = next((p[0] for p in parsed[i + 1:] if p[0] is not None and p[0] > row[0]), None)
            row[1] = nxt if nxt is not None else row[0] + 5
    rows = []
    for a, b, text in parsed:
        if a is None or b is None or not text or b <= a:
            dropped += 1
        else:
            rows.append((a, b, text))
    info = {"raw": len(raw), "kept": 0, "dropped": dropped, "base": "none", "raw_range": None, "retried": False}
    if not rows:
        return [], info
    lo, hi = offset - 2, offset + clip_len + 5
    rel_fit = sum(1 for a, _, _ in rows if lo <= a + offset <= hi)
    abs_fit = sum(1 for a, _, _ in rows if lo <= a <= hi)
    absolute = offset > 0 and abs_fit > rel_fit
    shift = 0 if (absolute or offset == 0) else offset
    out = []
    for a, b, text in rows:
        a, b = a + shift, b + shift
        if a < lo or a > hi:
            dropped += 1
            continue
        a, b = max(a, offset), min(b, hi)
        if b <= a:  # clamping can leave nothing: never keep a zero-length segment
            dropped += 1
            continue
        out.append({"start": round(a, 3), "end": round(b, 3), "text": text})
    out.sort(key=lambda s: s["start"])
    info.update(kept=len(out), dropped=dropped, base="absolute" if absolute else "relative",
                raw_range=[round(min(a for a, _, _ in rows), 1), round(max(b for _, b, _ in rows), 1)])
    return out, info


def normalise(raw, offset, clip_len):
    out, info = _normalise(raw, offset, clip_len)
    return out, info["base"], info["dropped"]


def _time_hint(clip_len):
    return (f"\n\nIMPORTANT: every start and end must be seconds elapsed since the START OF THIS CLIP, between 0 and "
            f"{int(clip_len)}. Do not use the video's overall time and do not go past {int(clip_len)} seconds.")


def _slice_note(s):
    rng = f" with times {fmt_ts(s['raw_range'][0])}-{fmt_ts(s['raw_range'][1])}" if s["raw_range"] else ""
    return (f"Slice {s['label']}: the AI gave {s['raw']} segments{rng}; kept {s['kept']} "
            f"({s['base']} time{', after a retry' if s['retried'] else ''}).")


def transcribe_video(brain, url, duration=None, chunk=CHUNK_SECONDS, max_chunks=MAX_CHUNKS) -> dict:
    segs, notes, bases, slices = [], [], [], []
    reached_end, chunks = False, 0
    for i in range(max_chunks):
        offset = i * chunk
        if duration is not None and offset >= duration:
            reached_end = True
            break
        end = offset + chunk if duration is None else min(offset + chunk, duration)
        clip_len = end - offset
        try:
            prompt = _prompt(clip_len)
            ask = lambda extra="": brain.ask_json("transcribe", SYSTEM, prompt + extra, video_url=url, start=offset, end=end, max_tokens=16000)
            obj = ask()
            raw = extract_segments(obj)
            if raw is None:  # wrong shape: log what arrived (redacted), ask once more with the exact shape
                log.warning("transcribe: unexpected shape (%s); excerpt: %s", describe(obj), redact(json.dumps(obj, default=str)[:300]))
                obj = ask(RETRY_HINT)
                raw = extract_segments(obj)
                if raw is None:
                    log.warning("transcribe: still wrong shape (%s); excerpt: %s", describe(obj), redact(json.dumps(obj, default=str)[:300]))
                    raise LLMError(f"The AI's transcript had an unexpected format ({describe(obj)}).", "parse")
        except LLMError as exc:
            if i == 0:
                raise
            if duration is None and exc.kind == "bad_request":
                reached_end = True  # asking past the end of the video
            else:
                notes.append(f"Transcription stopped at {fmt_ts(offset)}: {exc}")
            break
        got, info = _normalise(raw, offset, clip_len)
        if info["raw"] >= 8 and info["kept"] < 0.75 * info["raw"]:  # most of the slice unusable: a timing problem
            info["retried"] = True
            try:
                raw2 = extract_segments(ask(_time_hint(clip_len)))
                if raw2 is not None:
                    got2, info2 = _normalise(raw2, offset, clip_len)
                    if info2["kept"] > info["kept"]:
                        got, info = got2, {**info2, "retried": True}
            except LLMError:
                pass  # keep what we have
        info["label"] = f"{fmt_ts(offset)}-{fmt_ts(end)}"
        if not got and i > 0 and duration is None:
            reached_end = True
            break
        segs.extend(got)
        bases.append(info["base"])
        slices.append(info)
        chunks += 1
    else:
        reached_end = duration is not None and max_chunks * chunk >= duration
    if not segs:
        raise LLMError("The AI found no speech in this video.", "no_speech")
    segs, removed = sanitize_segments(segs, trim_overlaps=True)
    notes += [_slice_note(s) for s in slices if s["dropped"] or s["retried"]]
    if removed:
        notes.append(f"{removed} unusable AI segment(s) were removed after checking.")
    raw_total, kept_total = sum(s["raw"] for s in slices), sum(s["kept"] for s in slices)
    if raw_total and kept_total < 0.5 * raw_total:
        notes.append("Most of the AI's timestamps were unusable, so clip boundaries may be unreliable.")
    if not reached_end:
        notes.append("The video may be longer than what was transcribed.")
    return {"segments": segs, "chunks": chunks, "bases": bases, "complete": reached_end, "notes": notes,
            "slices": [{k: s[k] for k in ("label", "raw", "kept", "dropped", "base", "raw_range", "retried")} for s in slices]}
