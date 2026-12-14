"""Automatic transcription: Gemini watches the public YouTube link itself (an official Google feature),
in 10-minute slices. We never download or store the video.

HONEST LIMITS: the text is AI-generated (wording may differ slightly from what was said) and the timestamps are
approximate. Nothing produced here is ever marked verified."""
from agents import fmt_ts, parse_time
from llm import LLMError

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


def normalise(raw, offset, clip_len):
    """Turn the model's segments into absolute video time. Detects whether the model used clip-relative time
    (asked for) or whole-video time (some models do), and drops anything outside the slice we asked for."""
    rows, dropped = [], 0
    for r in raw:
        if not isinstance(r, dict):
            dropped += 1
            continue
        a, b, t = parse_time(r.get("start")), parse_time(r.get("end")), str(r.get("text") or "").strip()
        if a is None or b is None or not t or b <= a:
            dropped += 1
        else:
            rows.append((a, b, t))
    if not rows:
        return [], "none", dropped
    starts = [a for a, _, _ in rows]
    absolute = offset > 0 and min(starts) >= offset - 2
    shift = 0 if absolute else offset
    out = []
    for a, b, t in rows:
        a, b = a + shift, b + shift
        if a < offset - 2 or a > offset + clip_len + 5:
            dropped += 1
            continue
        out.append({"start": round(max(a, offset), 3), "end": round(min(b, offset + clip_len + 5), 3), "text": t})
    out.sort(key=lambda s: s["start"])
    return out, ("absolute" if absolute else "relative"), dropped


def transcribe_video(brain, url, duration=None, chunk=CHUNK_SECONDS, max_chunks=MAX_CHUNKS) -> dict:
    segs, notes, bases, dropped_total = [], [], [], 0
    reached_end, chunks = False, 0
    for i in range(max_chunks):
        offset = i * chunk
        if duration is not None and offset >= duration:
            reached_end = True
            break
        end = offset + chunk if duration is None else min(offset + chunk, duration)
        clip_len = end - offset
        try:
            obj = brain.ask_json("transcribe", SYSTEM, _prompt(clip_len), video_url=url, start=offset, end=end, max_tokens=16000)
            raw = obj.get("segments") if isinstance(obj, dict) else None
            if not isinstance(raw, list):
                raise LLMError("The AI's transcript had an unexpected format.", "parse")
        except LLMError as exc:
            if i == 0:
                raise
            if duration is None and exc.kind == "bad_request":
                reached_end = True  # asking past the end of the video
            else:
                notes.append(f"Transcription stopped at {fmt_ts(offset)}: {exc}")
            break
        got, base, dropped = normalise(raw, offset, clip_len)
        dropped_total += dropped
        if not got and i > 0 and duration is None:
            reached_end = True
            break
        segs.extend(got)
        bases.append(base)
        chunks += 1
    else:
        reached_end = duration is not None and max_chunks * chunk >= duration
    if not segs:
        raise LLMError("The AI found no speech in this video.", "no_speech")
    if dropped_total:
        notes.append(f"{dropped_total} AI segment(s) were discarded because their timing was unusable.")
    if len(set(bases) - {"none"}) > 1:
        notes.append("The AI mixed timestamp styles between slices; some boundaries may be off.")
    if not reached_end:
        notes.append("The video may be longer than what was transcribed.")
    return {"segments": segs, "chunks": chunks, "bases": bases, "complete": reached_end, "notes": notes}
