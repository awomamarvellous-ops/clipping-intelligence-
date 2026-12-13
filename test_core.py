import sys, unittest

from youtube import parse_video_id, parse_duration
from transcript import parse_transcript


class YouTube(unittest.TestCase):
    def test_urls(self):
        vid = "dQw4w9WgXcQ"
        for u in [
            f"https://www.youtube.com/watch?v={vid}&t=10s",
            f"https://youtu.be/{vid}?si=x",
            f"youtube.com/shorts/{vid}",
            f"https://www.youtube.com/live/{vid}",
            f"https://m.youtube.com/embed/{vid}",
        ]:
            self.assertEqual(parse_video_id(u), vid, u)

    def test_invalid(self):
        for u in ["", "https://example.com/watch?v=dQw4w9WgXcQ", "https://youtube.com/watch?v=short",
                  "https://www.youtube.com/@channel", "not a url"]:
            self.assertIsNone(parse_video_id(u), u)

    def test_duration(self):
        self.assertEqual(parse_duration("PT1H2M3S"), 3723)
        self.assertEqual(parse_duration("PT45S"), 45)


class Transcript(unittest.TestCase):
    def test_srt(self):
        r = parse_transcript("1\n00:18:42,300 --> 00:18:45,000\nHello there\n\n2\n00:18:45,000 --> 00:18:48,500\nSecond line")
        self.assertEqual(r["timing"], "segment")
        self.assertAlmostEqual(r["segments"][0]["start"], 1122.3)
        self.assertEqual(len(r["segments"]), 2)

    def test_vtt(self):
        r = parse_transcript("WEBVTT\n\n00:05.500 --> 00:08.000\nHi <c>friend</c>")
        self.assertEqual(r["segments"][0]["text"], "Hi friend")
        self.assertEqual(r["segments"][0]["start"], 5.5)

    def test_plain_has_no_timing(self):
        r = parse_transcript("Just words.\n\nMore words.")
        self.assertEqual(r["timing"], "none")
        self.assertIsNone(r["segments"][0]["start"])

    def test_empty(self):
        self.assertEqual(parse_transcript("  ")["segments"], [])


if __name__ == "__main__":
    unittest.main()
