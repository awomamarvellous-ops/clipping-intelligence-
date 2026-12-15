"""v0.4.1 regression tests: real deployment showed Gemini's transcript reply had an unexpected shape."""
import logging
import unittest

from llm import Brain, LLMError, Meter
from db import MemoryDB
from test_v04 import FakeLLM, World, make_ai, resolver, vid
from test_v02 import A, cb, link, msg, url
from transcribe import describe, extract_segments, normalise, transcribe_video

SEG = [{"start": 0, "end": 5, "text": "hello there"}, {"start": 5, "end": 9, "text": "second"}]


def brain_for(*answers):
    answers = list(answers)
    llm = FakeLLM(lambda s, p, k: answers.pop(0) if len(answers) > 1 else answers[0])
    return Brain({"transcribe": llm}, Meter(MemoryDB(), "u", None)), llm


class ShapeTolerance(unittest.TestCase):
    def test_accepted_shapes(self):
        shapes = [SEG, {"segments": SEG}, {"transcript": SEG}, {"transcription": SEG}, {"captions": SEG},
                  {"data": SEG}, {"result": {"segments": SEG}}, {"video": {"info": "x", "lines": SEG}}]
        for s in shapes:
            self.assertEqual(extract_segments(s), SEG, s)
        self.assertEqual(extract_segments({"segments": []}), [])      # genuinely no speech, not a format error
        self.assertEqual(extract_segments([]), [])

    def test_rejected_shapes(self):
        for s in [{"segments": "just a string"}, {"error": "x"}, "text", 5, None, {"a": 1, "b": {"c": 2}}, {}]:
            self.assertIsNone(extract_segments(s), s)

    def test_alternate_field_names_and_string_times(self):
        raw = [{"start_time": "00:05", "end_time": "00:09", "content": "alias names"},
               {"startTime": 9, "endTime": 12.5, "transcript": "camel case"},
               {"from": "0:12", "to": "0:15", "caption": "from/to"}]
        segs, base, dropped = normalise(raw, 0, 600)
        self.assertEqual([(s["start"], s["end"], s["text"]) for s in segs],
                         [(5, 9, "alias names"), (9, 12.5, "camel case"), (12, 15, "from/to")])
        self.assertEqual(dropped, 0)

    def test_missing_end_is_the_next_start(self):
        raw = [{"start": 0, "text": "a"}, {"start": 7, "text": "b"}, {"start": 12, "text": "c"}]
        segs, _, dropped = normalise(raw, 0, 600)
        self.assertEqual([(s["start"], s["end"]) for s in segs], [(0, 7), (7, 12), (12, 17)])  # last gets +5s
        self.assertEqual(dropped, 0)

    def test_describe_shows_shape_never_content(self):
        d = describe({"secret_transcript_text": "words the speaker said", "n": 1})
        self.assertIn("secret_transcript_text", d)
        self.assertNotIn("words the speaker said", d)
        self.assertEqual(describe("abc"), "str")


class RetryAndDiagnostics(unittest.TestCase):
    def test_bare_list_works_first_time_with_one_call(self):
        brain, llm = brain_for(SEG)
        res = transcribe_video(brain, "u", 600)
        self.assertEqual(len(res["segments"]), 2)
        self.assertEqual(len(llm.calls), 1)

    def test_wrong_shape_is_retried_once_with_the_exact_shape(self):
        brain, llm = brain_for({"oops": "no list here"}, {"segments": SEG})
        res = transcribe_video(brain, "u", 600)
        self.assertEqual(len(llm.calls), 2)
        self.assertIn("EXACTLY this shape", llm.calls[1]["prompt"])
        self.assertEqual(len(res["segments"]), 2)

    def test_still_wrong_gives_a_specific_error_and_logs_a_redacted_excerpt(self):
        records = []
        class H(logging.Handler):
            def emit(self, r): records.append(r.getMessage())
        h = H(); lg = logging.getLogger("transcribe"); lg.addHandler(h)
        try:
            brain, llm = brain_for({"summary": "I watched it. key AIzaSyA1234567890abcdefghij"})
            with self.assertRaises(LLMError) as c:
                transcribe_video(brain, "u", 600)
        finally:
            lg.removeHandler(h)
        self.assertEqual(c.exception.kind, "parse")
        self.assertIn("unexpected format (an object with keys: summary)", str(c.exception))
        self.assertEqual(len(llm.calls), 2)                       # one retry, no more
        joined = " ".join(records)
        self.assertIn("I watched it", joined)                     # excerpt is in the log for debugging
        self.assertNotIn("AIzaSy", joined)                        # but secrets are not

    def test_job_reason_names_the_shape_so_the_user_can_report_it(self):
        w = World()
        orig = w.handle
        w.handle = lambda s, p, k: {"summary": "x"} if s.startswith("You are a verbatim") else orig(s, p, k)
        svc, bot, tg, run, _ = make_ai(w)
        link(svc, bot, "u1", 1)
        bot.handle_update(msg(1, url(A)))
        run.drain()
        job = svc.db.select("analysis_jobs")[0]
        self.assertEqual(job["status"], "waiting_for_transcript")
        self.assertIn("object with keys: summary", job["error"])
        self.assertIn("Retry auto", str(tg.last_kb))              # one tap to try again

    def test_retry_button_requeues_the_waiting_job_instead_of_doing_nothing(self):
        w = World(); bad = {"on": True}
        orig = w.handle
        w.handle = lambda s, p, k: {"summary": "x"} if bad["on"] and s.startswith("You are a verbatim") else orig(s, p, k)
        svc, bot, tg, run, _ = make_ai(w)
        link(svc, bot, "u1", 1)
        bot.handle_update(msg(1, url(A)))
        run.drain()
        bad["on"] = False
        bot.handle_update(cb(1, f"an:{vid(svc)['id']}"))
        run.drain()
        self.assertEqual(len(svc.db.select("analysis_jobs")), 1)  # same job, resumed
        self.assertEqual(svc.db.select("analysis_jobs")[0]["status"], "completed")


if __name__ == "__main__":
    unittest.main()
