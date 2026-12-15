"""The agent team. The AI PROPOSES; plain code VERIFIES.
  Scout  : finds candidate moments in the timed transcript
  Judge  : scores each candidate on the 7 weighted dimensions (the total is computed here, not by the AI)
  Hook   : suggests an optional hook and title (checked against the clip text)
Quotes (first/last words) come from the transcript, never from the AI. Timestamps are validated and snapped."""
import re

from llm import LLMError

WEIGHTS = {"opening": 15, "engagement": 20, "clarity": 15, "impact": 15, "completeness": 15, "originality": 10, "payoff": 10}
LABELS = {"opening": "Opening", "engagement": "Engagement", "clarity": "Clarity", "impact": "Impact",
          "completeness": "Story", "originality": "Originality", "payoff": "Payoff"}
WEAKNESSES = {"weak_opening": "Weak opening", "needs_context": "Needs too much context", "repetitive": "Repetitive statement",
              "incomplete": "Incomplete thought", "poor_audio": "Poor audio", "unclear_reference": "Unclear reference",
              "misleading": "Potentially misleading when isolated"}
LENGTHS = {"s": (15, 30, 10, 45), "m": (30, 60, 20, 90), "l": (60, 90, 40, 150)}  # target lo, hi, hard min, hard max
NEAR_MISS_MIN, NEAR_MISS_N = 45.0, 3
MIN_TOTAL, TOP_N, MAX_JUDGED, WINDOW, OVERLAP, PER_WINDOW = 60.0, 5, 12, 720, 60, 4


def parse_time(v):
    """Seconds from 12, '12.5', '90s', '1:05', '01:02:03.5'. None if unreadable."""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v) if v == v and v >= 0 else None
    s = str(v).strip().lower()
    if s.endswith("s") and re.fullmatch(r"[\d.]+s", s):
        s = s[:-1]
    if re.fullmatch(r"\d+(\.\d+)?", s):
        return float(s)
    m = re.fullmatch(r"(?:(\d+):)?(\d{1,2}):(\d{2})(?:[.,](\d+))?", s)
    if not m:
        return None
    h, mn, sec, frac = m.groups()
    return int(h or 0) * 3600 + int(mn) * 60 + int(sec) + (float("0." + frac) if frac else 0.0)


def fmt_ts(sec):
    m, s = divmod(int(sec), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def total_score(scores: dict) -> float:
    return round(sum(WEIGHTS[k] * max(0.0, min(10.0, float(scores[k]))) / 10 for k in WEIGHTS), 1)


def render(segments, a, b):
    return "\n".join(f"[{fmt_ts(s['start'])}-{fmt_ts(s['end'])}] {s['text']}"
                     for s in segments if s["end"] > a and s["start"] < b)


def clip_text(segments, a, b):
    return " ".join(s["text"] for s in segments if s["start"] >= a - 0.01 and s["end"] <= b + 0.01).strip()


def first_last(text, n=8):
    w = text.split()
    return " ".join(w[:n]), " ".join(w[-n:])


def numbers(text):
    return set(re.findall(r"\d+(?:[.,]\d+)?", text or ""))


def confidence(source):
    """Never 'high': that needs checking against the real media, which this version does not do."""
    return ("low", "AI-transcribed: timestamps approximate") if source == "auto_llm" else \
           ("medium", "caption-level timing from your file, not verified against the video")


SCOUT_SYS = ("You are a senior short-form video editor who finds clips inside long videos. Use ONLY the transcript given. "
             "Never invent content. A strong clip has a compelling first sentence, makes sense without the rest of the video, "
             "contains a complete thought and ends on a payoff. Fewer, better clips beat many mediocre ones: return an "
             "empty list if nothing is strong.")
JUDGE_SYS = ("You are a demanding editorial judge for short-form clips. Use ONLY the transcript given. Score honestly and "
             "harshly: 5 is average, 8 or more is excellent and rare. A line that sounds powerful but needs the previous "
             "20 seconds to make sense is NOT standalone. Do not reward volume, controversy or fame by themselves.")
HOOK_SYS = ("You write optional hook lines and titles for short-form clips. Use ONLY ideas and facts present in the clip "
            "text. Never add numbers, names or claims that are not in the text. Hook: at most 14 words. Title: at most 8 words.")


def scout(brain, tx, duration, length="m"):
    lo, hi, hard_min, hard_max = LENGTHS.get(length, LENGTHS["m"])
    from pipeline import validate_clip_bounds
    segs = tx["segments"]
    first, last = segs[0]["start"], max(s["end"] for s in segs)
    found, raw_count, windows, a = [], 0, 0, first
    while a < last:
        b = min(a + WINDOW, last + 1)
        text = render(segs, a, b)
        if text:
            windows += 1
            obj = brain.ask_json("scout", SCOUT_SYS,
                f"Target clip length: {lo}-{hi} seconds (never shorter than {hard_min} or longer than {hard_max}).\n"
                f"Transcript window {fmt_ts(a)} to {fmt_ts(b)}. Each line is [start-end] text:\n{text}\n\n"
                'Return JSON only: {"candidates":[{"start":"MM:SS","end":"MM:SS","topic":"3-6 words","why":"one sentence",'
                f'"strength":<1-10>}}]}} with at most {PER_WINDOW} candidates. start = start of the first line of the clip; '
                "end = end of its last line.")
            for c in (obj.get("candidates") if isinstance(obj, dict) else None) or []:
                raw_count += 1
                if not isinstance(c, dict):
                    continue  # the AI sometimes pads lists with junk
                s, e = parse_time(c.get("start")), parse_time(c.get("end"))
                if s is None or e is None:
                    continue
                v = validate_clip_bounds(s, e, tx, duration, min_len=hard_min, max_len=hard_max)
                if not v["ok"] or not v["snapped"]:
                    continue
                s2, e2 = v["snapped"]["start"], v["snapped"]["end"]
                if not hard_min <= e2 - s2 <= hard_max:
                    continue
                try:
                    strength = max(1.0, min(10.0, float(c.get("strength", 5))))
                except (TypeError, ValueError):
                    strength = 5.0
                found.append({"start": s2, "end": e2, "topic": str(c.get("topic") or "")[:80],
                              "why": str(c.get("why") or "")[:240], "strength": strength})
        if b >= last:
            break
        a += WINDOW - OVERLAP
    found.sort(key=lambda c: c["start"])
    kept = []
    for c in found:  # drop near-duplicates created by window overlap
        dup = next((k for k in kept if min(k["end"], c["end"]) - max(k["start"], c["start"]) >
                    0.5 * min(k["end"] - k["start"], c["end"] - c["start"])), None)
        if dup is None:
            kept.append(c)
        elif c["strength"] > dup["strength"]:
            kept[kept.index(dup)] = c
    return kept, {"windows": windows, "proposed": raw_count, "valid": len(kept)}


def judge(brain, tx, cands, length="m", batch=3):
    segs = tx["segments"]
    pool = sorted(cands, key=lambda c: -c["strength"])[:MAX_JUDGED]
    out, rejected = [], 0
    for i in range(0, len(pool), batch):
        group = pool[i:i + batch]
        blocks = []
        for n, c in enumerate(group, 1):
            blocks.append(f"### CLIP {n} ({fmt_ts(c['start'])}-{fmt_ts(c['end'])})\nBEFORE THE CLIP:\n"
                          f"{render(segs, c['start'] - 45, c['start']) or '(start of video)'}\nTHE CLIP:\n"
                          f"{render(segs, c['start'], c['end'])}\nAFTER THE CLIP:\n{render(segs, c['end'], c['end'] + 30) or '(end)'}")
        obj = brain.ask_json("judge", JUDGE_SYS,
            "Score each clip from 0 to 10 on: " + ", ".join(WEIGHTS) + ".\n"
            "opening = strength of the first sentence; engagement = would a stranger keep watching; clarity = understandable "
            "on its own; impact = emotional or intellectual weight; completeness = a full thought from setup to end; "
            "originality = fresh angle; payoff = a satisfying ending.\n"
            f"Weakness codes you may use: {', '.join(WEAKNESSES)}.\n\n" + "\n\n".join(blocks) + "\n\n"
            'Return JSON only: {"clips":[{"id":1,"scores":{"opening":0,"engagement":0,"clarity":0,"impact":0,'
            '"completeness":0,"originality":0,"payoff":0},"standalone":true,"weaknesses":[],"rationale":"max 30 words"}]}')
        by_id = {}
        for item in (obj.get("clips") if isinstance(obj, dict) else None) or []:
            if isinstance(item, dict):
                by_id[item.get("id")] = item
        for n, c in enumerate(group, 1):
            item = by_id.get(n)
            try:
                scores = {k: float(item["scores"][k]) for k in WEIGHTS}
                if any(not 0 <= v <= 10 for v in scores.values()):
                    raise ValueError
            except (TypeError, KeyError, ValueError):
                rejected += 1  # an unscored clip is never assumed to be good
                continue
            weak = [w for w in (item.get("weaknesses") or []) if w in WEAKNESSES]
            standalone = bool(item.get("standalone", True))
            if not standalone and "needs_context" not in weak:
                weak.append("needs_context")
            out.append({**c, "scores": scores, "total": total_score(scores), "weaknesses": weak,
                        "standalone": standalone, "rationale": str(item.get("rationale") or "")[:300]})
    return out, {"judged": len(pool), "unscored": rejected}


def hooks(brain, clips, segs):
    if not clips:
        return {}
    body = "\n\n".join(f"### CLIP {n}\n{clip_text(segs, c['start'], c['end'])[:1200]}" for n, c in enumerate(clips, 1))
    obj = brain.ask_json("hook", HOOK_SYS, body + '\n\nReturn JSON only: {"clips":[{"id":1,"hook":"...","title":"..."}]}')
    res = {}
    for item in (obj.get("clips") if isinstance(obj, dict) else None) or []:
        if not isinstance(item, dict) or not isinstance(item.get("id"), int) or not 1 <= item["id"] <= len(clips):
            continue
        text = clip_text(segs, clips[item["id"] - 1]["start"], clips[item["id"] - 1]["end"])
        ok_nums = numbers(text)
        hook, title = str(item.get("hook") or "").strip(), str(item.get("title") or "").strip()
        if len(hook.split()) > 14 or not numbers(hook) <= ok_nums:
            hook = ""  # too long, or states a number the clip never said
        if len(title.split()) > 10 or not numbers(title) <= ok_nums:
            title = ""
        res[item["id"] - 1] = {"hook": hook, "title": title}
    return res


def find_clips(brain, tx, duration, length="m", top_n=TOP_N, min_total=MIN_TOTAL):
    segs, notes = tx["segments"], []
    cands, s_stats = scout(brain, tx, duration, length)
    judged, j_stats = judge(brain, tx, cands, length) if cands else ([], {"judged": 0, "unscored": 0})
    kept = sorted([c for c in judged if c["total"] >= min_total], key=lambda c: -c["total"])[:top_n]
    near = False
    if not kept and judged:  # nothing cleared the bar: show the closest, clearly labelled, rather than silence
        kept = sorted([c for c in judged if c["total"] >= NEAR_MISS_MIN], key=lambda c: -c["total"])[:NEAR_MISS_N]
        near = bool(kept)
    h = {}
    if kept and brain.has("hook"):
        try:
            h = hooks(brain, kept, segs)
        except LLMError as exc:  # hooks are optional extras: never lose the clips because of them
            notes.append(f"Hook suggestions skipped: {exc}")
    conf, conf_note = confidence(tx.get("source"))
    final = []
    for i, c in enumerate(kept):
        text = clip_text(segs, c["start"], c["end"])
        fw, lw = first_last(text)
        hk = h.get(i, {})
        final.append({**c, "duration": round(c["end"] - c["start"], 3), "text": text[:1500], "first_words": fw,
                      "last_words": lw, "near_miss": near, "hook": hk.get("hook") or "", "title": hk.get("title") or c["topic"] or "Untitled clip",
                      "confidence": conf, "confidence_note": conf_note})
    return {"clips": final, "notes": notes, "stats": {**s_stats, **j_stats, "kept": len(final), "min_total": min_total, "near_miss": near,
                      "best_total": max((c["total"] for c in judged), default=None)}}
