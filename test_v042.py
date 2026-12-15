"""v0.4.2 regression tests: a real report showed 195 of 405 AI segments silently discarded, one zero-length segment,
a 395s hole, and 'timestamps not usable' blocking every clip. These reproduce that class of failure."""
import unittest

import ui
from agents import WEIGHTS, find_clips
from db import MemoryDB
from llm import Brain, LLMError, Meter
from pipeline import audit_transcript
from test_v02 import A, SRT, cb, link, msg, url
from test_v04 import FakeLLM, World, make_ai, vid, tx_of, mm
from transcribe import _normalise, normalise, transcribe_video
from transcript import sanitize_segments


def seg(a, b, t="x"): return {"start": a, "end": b, "text": t}


def brain(handler):
    llm = FakeLLM(handler)
    return Brain({"transcribe": llm, "scout": llm, "judge": llm, "hook": llm}, Meter(MemoryDB(), "u", None)), llm


class TimeBaseSelection(unittest.TestCase):
    def test_mixed_styles_inside_one_slice_are_read_by_best_fit_not_by_the_first_segment(self):
        # first segment is clip-relative, the other 40 are whole-video time: the old code read everything as relative
        raw = [seg(3, 8)] + [seg(600 + k * 10, 610 + k * 10) for k in range(40)]
        out, info = _normalise(raw, 600, 600)
        self.assertEqual(info["base"], "absolute")
        self.assertEqual(len(out), 40)
        self.assertEqual(out[0]["start"], 600)

    def test_relative_is_still_the_default_reading(self):
        out, info = _normalise([seg(k * 10, k * 10 + 10) for k in range(30)], 600, 600)
        self.assertEqual((info["base"], len(out), out[0]["start"]), ("relative", 30, 600))

    def test_overrun_past_the_slice_is_dropped_but_the_rest_kept(self):
        raw = [seg(600 + k * 10, 610 + k * 10) for k in range(90)]        # model kept going past 1200
        out, info = _normalise(raw, 600, 600)
        self.assertEqual(out[-1]["end"] <= 1205, True)
        self.assertGreater(len(out), 55)

    def test_zero_length_segment_from_clamping_is_never_kept(self):
        out, info = _normalise([seg(5, 9), seg(605, 612)], 0, 600)        # starts exactly at the clamp limit
        self.assertEqual([(s["start"], s["end"]) for s in out], [(5, 9)])
        for s in out:
            self.assertLess(s["start"], s["end"])

    def test_old_return_shape_still_works(self):
        out, base, dropped = normalise([seg(10, 20)], 600, 600)
        self.assertEqual((base, out[0]["start"], dropped), ("relative", 610, 0))


class SuspectSliceRetry(unittest.TestCase):
    def test_a_mostly_unusable_slice_is_retried_with_a_time_hint_and_the_better_answer_wins(self):
        calls = []
        def h(s, p, k):
            calls.append(p)
            if "IMPORTANT" in p:
                return {"segments": [seg(k * 10, k * 10 + 10, f"t{k}") for k in range(60)]}
            return {"segments": [seg(9000 + k, 9005 + k, "garbage") for k in range(60)]}   # unusable timing
        b, _ = brain(h)
        res = transcribe_video(b, "u", 600)
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(res["segments"]), 60)
        self.assertTrue(res["slices"][0]["retried"])
        self.assertTrue(any("after a retry" in n for n in res["notes"]))

    def test_if_the_retry_is_not_better_the_original_is_kept_and_nothing_crashes(self):
        def h(s, p, k):
            return {"segments": [seg(k * 10, k * 10 + 10) for k in range(5)] + [seg(9000 + i, 9005 + i) for i in range(20)]}
        res = transcribe_video(brain(h)[0], "u", 600)
        self.assertEqual(len(res["segments"]), 5)
        self.assertTrue(any("Most of the AI" in n or "kept 5" in n for n in res["notes"]))

    def test_a_failed_retry_keeps_the_first_answer(self):
        n = {"i": 0}
        def h(s, p, k):
            n["i"] += 1
            return LLMError("overloaded", "unavailable") if "IMPORTANT" in p else {"segments": [seg(k * 10, k * 10 + 10) for k in range(5)] + [seg(9000 + i, 9005 + i) for i in range(20)]}
        b, llm = brain(h); llm.tries = 1
        res = transcribe_video(b, "u", 600)
        self.assertEqual(len(res["segments"]), 5)

    def test_clean_slices_cost_one_call_each(self):
        w = World(); b, llm = brain(w.handle)
        transcribe_video(b, "u", 1200)
        self.assertEqual(len(llm.calls), 2)


class SanitizeSegments(unittest.TestCase):
    def test_sorts_and_drops_impossible_ranges_without_touching_good_times(self):
        segs = [seg(20, 30, "c"), seg(0, 10, "a"), seg(10, 5, "bad"), seg(10, 20, "b"), {"start": None, "end": None, "text": "n"}]
        clean, removed = sanitize_segments(segs)
        self.assertEqual([s["text"] for s in clean], ["a", "b", "c"])
        self.assertEqual(removed, 2)

    def test_overlap_trimming_is_opt_in(self):
        segs = [seg(0, 10), seg(8, 15)]
        self.assertEqual(sanitize_segments(segs)[0][1]["start"], 8)                     # a human's file keeps its times
        self.assertEqual(sanitize_segments(segs, trim_overlaps=True)[0][1]["start"], 10)  # AI output is tidied

    def test_fully_swallowed_segment_is_removed_when_trimming(self):
        clean, removed = sanitize_segments([seg(0, 20), seg(5, 10)], trim_overlaps=True)
        self.assertEqual((len(clean), removed), (1, 1))


class PipelineIsRobust(unittest.TestCase):
    def test_the_reported_failure_end_to_end(self):
        """Slice 2 answers in mixed styles with an odd first line and a zero-length tail: used to block all clips."""
        w = World(); orig = w.handle
        def mixed(s, p, k):
            if s.startswith("You are a verbatim") and k["start"] >= 600:
                o = k["start"]
                return {"segments": [seg(2, 6, "odd first line")] + [seg(o + j * 10, o + j * 10 + 10, f"s{j}") for j in range(60)] + [seg(o + 605, o + 612, "tail")]}
            return orig(s, p, k)
        w.handle = mixed
        svc, bot, tg, run, _ = make_ai(w)
        link(svc, bot, "u1", 1)
        bot.handle_update(msg(1, url(A)))
        run.drain()
        res = svc.db.select("analysis_results")[0]["payload"]
        self.assertTrue(res["timestamp_ready"])
        self.assertEqual(res["clip_engine"], "ok")
        self.assertTrue(svc.list_clips("u1", vid(svc)["id"]))
        tx = svc.db.select("transcripts")[0]["segments"]
        self.assertEqual((tx[0]["start"], tx[-1]["end"] >= 1190), (0, True))
        self.assertTrue(all(a["end"] > a["start"] and a["end"] <= b["start"] + 1e-6 for a, b in zip(tx, tx[1:])))
        self.assertTrue(any("Slice" in n for n in res["transcript"]["notes"]))   # the report explains what happened

    def test_a_few_bad_stored_segments_no_longer_block_clip_finding(self):
        svc, bot, tg, run, _ = make_ai()
        link(svc, bot, "u1", 1)
        p = svc.create_project("u1", "P")
        v = svc.add_videos("u1", p["id"], [url(A)])[0]["video"]
        segs = [seg(k * 10, k * 10 + 10, f"Sentence {k}") for k in range(120)]
        segs[40] = seg(400, 395, "backwards")
        segs[50], segs[51] = segs[51], segs[50]                    # out of order
        svc.db.insert("transcripts", {"video_id": v["id"], "user_id": "u1", "source": "user_file", "timing": "segment",
                                      "segments": segs, "provenance": {}})
        svc.request_analysis("u1", v["id"])
        run.drain()
        res = svc.db.select("analysis_results")[0]["payload"]
        self.assertEqual((res["clip_engine"], res["timestamp_ready"]), ("ok", True))
        self.assertTrue(any("impossible timing" in n for n in res["transcript"]["notes"]))
        self.assertEqual(len(res["transcript"]["notes"]), len(set(res["transcript"]["notes"])))   # no duplicates

    def test_notes_are_not_duplicated_in_the_report(self):
        w = World(); orig = w.handle
        w.handle = lambda s, p, k: ({"segments": [seg(j * 10, j * 10 + 10, "w") for j in range(5)] + [seg(9000 + i, 9005 + i) for i in range(20)]}
                                    if s.startswith("You are a verbatim") else orig(s, p, k))
        svc, bot, tg, run, _ = make_ai(w)
        link(svc, bot, "u1", 1)
        bot.handle_update(msg(1, url(A)))
        run.drain()
        notes = svc.db.select("analysis_results")[0]["payload"]["transcript"]["notes"]
        self.assertEqual(len(notes), len(set(notes)))


class NoClipsIsExplained(unittest.TestCase):
    def judge_world(self, score):
        w = World(); orig = w.handle
        def h(s, p, k):
            if s.startswith("You are a demanding"):
                n = p.count("### CLIP")
                return {"clips": [{"id": i, "scores": {x: score for x in WEIGHTS}, "standalone": True, "weaknesses": [], "rationale": "ok"} for i in range(1, n + 1)]}
            return orig(s, p, k)
        w.handle = h
        return w

    def test_nothing_clears_the_bar_shows_the_closest_clearly_marked(self):
        svc, bot, tg, run, _ = make_ai(self.judge_world(5.5))               # total 55: under 60, over 45
        link(svc, bot, "u1", 1)
        bot.handle_update(msg(1, url(A)))
        run.drain()
        clips = svc.list_clips("u1", vid(svc)["id"])
        self.assertTrue(0 < len(clips) <= 3)
        self.assertTrue(all(c["near_miss"] for c in clips))
        p = svc.db.select("analysis_results")[0]["payload"]
        self.assertTrue(p["near_miss"])
        self.assertEqual(p["agent_stats"]["best_total"], 55.0)
        job = svc.db.select("analysis_jobs")[0]
        t, _ = ui.report(job, vid(svc), svc.get_result("u1", job["id"]), clips)
        self.assertIn("Nothing cleared the quality bar", t)
        self.assertIn("best score 55", t)
        cs, _ = ui.clip_screen(clips[0], vid(svc), 1, len(clips))
        self.assertIn("Below the quality bar", cs)
        self.assertIn("⚠️", str(ui.clips_list(vid(svc), clips, 0)[1]))

    def test_truly_weak_candidates_still_give_no_clips_and_say_why(self):
        svc, bot, tg, run, _ = make_ai(self.judge_world(3))                 # total 30: below even the near-miss floor
        link(svc, bot, "u1", 1)
        bot.handle_update(msg(1, url(A)))
        run.drain()
        self.assertEqual(svc.list_clips("u1", vid(svc)["id"]), [])
        self.assertIn("quality bar", tg.last)                               # the notification says WHY, not a vague message
        self.assertNotIn("clip search wasn’t available", tg.last)
        job = svc.db.select("analysis_jobs")[0]
        t, _ = ui.report(job, vid(svc), svc.get_result("u1", job["id"]), [])
        self.assertIn("Best candidate: 30", t)
        self.assertRegex(t, r"proposed \d+ → valid \d+ → scored \d+ → shown 0")

    def test_good_clips_are_never_mixed_with_near_misses(self):
        svc, bot, tg, run, _ = make_ai()                                     # default world scores 8s: total 80
        link(svc, bot, "u1", 1)
        bot.handle_update(msg(1, url(A)))
        run.drain()
        self.assertFalse(any(c["near_miss"] for c in svc.list_clips("u1", vid(svc)["id"])))
        self.assertFalse(svc.db.select("analysis_results")[0]["payload"]["near_miss"])

    def test_each_reason_has_its_own_plain_message(self):
        job = {"id": "j" * 36, "status": "completed"}; video = {"id": "v" * 36, "title": "T"}
        seen = set()
        for engine in ["ok", "timestamps_unusable", "needs_timed_transcript", "not_configured", None]:
            t, _ = ui.job_card(job, video, 0, engine)
            seen.add(t)
        self.assertEqual(len(seen), 5)
        self.assertIn("timestamps failed the checks", ui.job_card(job, video, 0, "timestamps_unusable")[0])

    def test_job_notification_carries_the_reason(self):
        svc, bot, tg, run, _ = make_ai(self.judge_world(3))
        link(svc, bot, "u1", 1)
        bot.handle_update(msg(1, url(A)))
        run.drain()
        bot.handle_update(cb(1, f"j:{svc.db.select('analysis_jobs')[0]['id']}"))
        self.assertIn("quality bar", tg.last)


class WebsiteShowsTheSame(unittest.TestCase):
    def test_app_js_has_funnel_and_near_miss_text(self):
        with open("app.js", encoding="utf-8") as f:
            js = f.read()
        for needle in ["Funnel:", "near_miss", "Best candidate", "Below the quality bar"]:
            self.assertIn(needle, js)


if __name__ == "__main__":
    unittest.main()
