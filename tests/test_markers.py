import os
import unittest

from noxa.markers import from_chapters


def chaps(*spec):
    out, t = [], 0.0
    for title, length in spec:
        out.append({"start": t, "end": t + length, "title": title})
        t += length
    return out, t


class MarkersTest(unittest.TestCase):
    def test_movies_only_trust_named_credits(self):
        """A movie has no opening song: an "Intro" chapter (the first scene) or a chapter as long as a song is
        not an intro to skip, only chapters named "Opening credits" / "End credits" are."""
        c, d = chaps(("Chapter 1", 95), ("Chapter 2", 600), ("Chapter 3", 3000), ("Chapter 4", 90), ("Chapter 5", 30))
        self.assertIn("intro", from_chapters(c, d))  # episode: guessed from the length
        self.assertEqual(from_chapters(c, d, movie=True), {})
        c, d = chaps(("Intro", 95), ("Story", 5000), ("Recap", 60))
        self.assertEqual(from_chapters(c, d, movie=True), {})
        c, d = chaps(("Opening Credits", 120), ("Story", 5000), ("End Credits", 400))
        m = from_chapters(c, d, movie=True)
        self.assertEqual((m["intro"]["start"], m["intro"]["end"], m["credits"]["start"]), (0, 120000, 5120000))

    def intro(self, *spec):
        c, d = chaps(*spec)
        m = from_chapters(c, d)
        return (m["intro"]["start"] // 1000, m["intro"]["end"] // 1000) if "intro" in m else None

    def test_op_wins_over_intro(self):
        self.assertEqual(self.intro(("Intro", 95), ("OP", 90), ("Part A", 600), ("ED", 90), ("Preview", 15)),
                         (95, 185))
        self.assertEqual(self.intro(("Intro", 40), ("Opening", 89), ("Partie A", 600), ("Ending", 90)), (40, 129))

    def test_short_intro_then_unnamed_song(self):
        self.assertEqual(self.intro(("Intro", 150), ("Chapter 2", 90), ("Chapter 3", 600), ("Chapter 4", 90)),
                         (150, 240))
        self.assertEqual(self.intro(("Prologue", 120), ("Chapitre 2", 88), ("Chapitre 3", 700)), (120, 208))

    def test_intro_is_the_song(self):
        self.assertEqual(self.intro(("Intro", 90), ("Part A", 600), ("Credits", 90)), (0, 90))

    def test_western_title_sequence(self):
        self.assertEqual(self.intro(("Recap", 60), ("Intro", 30), ("Act 1", 900), ("Credits", 60)), (60, 90))

    def test_credits_prefers_song_length(self):
        c, d = chaps(("OP", 90), ("Part A", 600), ("Part B", 600), ("ED", 90), ("Credits", 20))
        self.assertEqual(from_chapters(c, d)["credits"]["start"], 1290000)

    def test_unnamed(self):
        c, d = chaps(("", 120), ("", 90), ("", 600), ("", 500), ("", 90), ("", 20))
        m = from_chapters(c, d)
        self.assertEqual((m["intro"]["start"], m["credits"]["start"]), (120000, 1310000))


    def test_recap(self):
        c, d = chaps(("Previously on", 55), ("Opening", 40), ("Act 1", 900), ("Credits", 60))
        m = from_chapters(c, d)
        self.assertEqual((m["recap"]["start"], m["recap"]["end"], m["intro"]["start"]), (0, 55000, 55000))
        c, d = chaps(("Cold open", 120), ("Récapitulatif", 70), ("Générique", 45), ("Partie 1", 1200))
        self.assertEqual(from_chapters(c, d)["recap"]["start"], 120000)
        # late "Résumé" (end extra) or too long: not a recap
        c, d = chaps(("Partie 1", 1200), ("Résumé", 60))
        self.assertNotIn("recap", from_chapters(c, d))
        c, d = chaps(("Recap", 900), ("Partie 1", 1800))
        self.assertNotIn("recap", from_chapters(c, d))


if __name__ == "__main__":
    unittest.main()


class ChapterImagesTest(unittest.TestCase):
    """Chapters announced after the real end of the video: no error, and nothing to redo at the next pass."""

    def test_chapter_past_end_of_video(self):
        import json
        import subprocess
        import tempfile
        import types
        from noxa.chapters import ChapterImages
        from noxa import media
        d = tempfile.mkdtemp()
        meta = os.path.join(d, "meta.txt")
        with open(meta, "w") as f:
            f.write(";FFMETADATA1\n")
            for s, e in ((0, 2000), (2000, 4000), (4000, 30000), (30000, 60000)):
                f.write(f"[CHAPTER]\nTIMEBASE=1/1000\nSTART={s}\nEND={e}\ntitle=C{s}\n")
        raw, video = os.path.join(d, "raw.mkv"), os.path.join(d, "v.mkv")
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=24", "-t", "5",
                        "-c:v", "libx264", "-preset", "ultrafast", raw], check=True)
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", raw, "-i", meta, "-map", "0", "-map_chapters", "1",
                        "-c", "copy", video], check=True)
        probe = media.probe(video)
        self.assertGreater(probe["chapters"][-1]["start"], probe["duration"])  # chapter after the end
        item = {"id": 1, "key": video, "probe": json.dumps(probe), "file_size": os.path.getsize(video),
                "file_mtime": 1, "duration_ms": 5000}
        ci = ChapterImages(types.SimpleNamespace(data_dir=d))
        made = ci.extract_all(item)
        self.assertGreaterEqual(made, 3)
        self.assertTrue(ci.has_all(item))
        self.assertEqual(ci.extract_all(item), 0)  # everything is done (or noted impossible)
        self.assertTrue(os.path.isfile(ci.get(item, 0)))


class FingerprintMatchTest(unittest.TestCase):
    def test_silence_does_not_make_the_comparison_quadratic(self):
        """A value repeated thousands of times (silence) used to make the comparison quadratic: over a second of pure
        Python per pair of episodes, holding up every request of the server during the analysis of a library."""
        import random
        import time

        from noxa.introdetect import POINT, common_segment
        rnd = random.Random(4)
        song = [rnd.getrandbits(32) for _ in range(int(60 / POINT))]  # the opening
        n = int(10 * 60 / POINT)  # 10 minutes analysed
        a = [7] * (n - len(song) - 200) + song + [rnd.getrandbits(32) for _ in range(200)]
        b = [rnd.getrandbits(32) for _ in range(100)] + [7] * (n - len(song) - 300) + song + \
            [rnd.getrandbits(32) for _ in range(200)]
        t = time.time()
        seg = common_segment(a, b, 15, 130)
        self.assertLess(time.time() - t, 0.3)
        (a0, a1), (b0, b1) = seg
        self.assertAlmostEqual(a1, (n - 200) * POINT, delta=1)  # ends with the song
        self.assertAlmostEqual(b1, (n - 200) * POINT, delta=1)
