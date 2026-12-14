"""Still pictures: a picture smaller than the table size is sent at its own size; AV1 stills keep the normal table size."""
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "webapp"), str(ROOT / "host")]
import qo100_enc as enc  # noqa: E402
import stream_tx  # noqa: E402


def make_picture(folder, name, size):
    path = Path(folder) / name
    subprocess.run([str(enc.FFMPEG), "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=size={size}:rate=1",
                    "-frames:v", "1", str(path)], check=True)
    return str(path)

def setUpModule():
    """These tests are about the table sizes: without the best-quality encoding (test_best_quality.py), whatever this PC's graphics card can do."""
    global _best
    _best = mock.patch.object(enc, "_best_ok", False)
    _best.start()


def tearDownModule():
    _best.stop()



class StillSize(unittest.TestCase):
    def test_rule_without_a_file(self):
        self.assertEqual(enc.still_size("1600x900", (640, 360)), ("640x360", "pad"))      # smaller: its own size, 16:9 canvas
        self.assertEqual(enc.still_size("1600x900", (1600, 900)), ("1600x900", "pad"))    # exactly the table size
        self.assertEqual(enc.still_size("1600x900", (800, 600)), ("1068x600", "pad"))     # 4:3: a 16:9 canvas with bars at the sides
        self.assertEqual(enc.still_size("1600x900", (600, 900)), ("1600x900", "pad"))     # portrait: the canvas is as high as the picture
        self.assertEqual(enc.still_size("1600x900", (1920, 1080)), ("1600x900", "fit"))   # bigger: shrunk to the table size
        self.assertEqual(enc.still_size("1600x900", (2000, 500)), ("1600x900", "fit"))    # too wide: shrunk, black bars
        self.assertEqual(enc.still_size("1600x900", None), ("1600x900", "fit"))           # unknown: as before
        for dims in ((641, 361), (801, 601), (1000, 850), (1590, 890), (100, 100)):        # whatever the picture: a 16:9 canvas that holds it
            size, how = enc.still_size("1600x900", dims)
            cw, ch = (int(v) for v in size.split("x"))
            self.assertTrue(cw % 2 == 0 and ch % 2 == 0 and cw >= dims[0] and ch >= dims[1], (dims, size))
            self.assertLessEqual(abs(cw / ch - 16 / 9), 0.01)

    def test_settings_and_command_use_the_picture_size(self):
        with tempfile.TemporaryDirectory() as folder:
            small = make_picture(folder, "small.png", "640x360")
            big = make_picture(folder, "big.png", "1920x1080")
            self.assertEqual(enc.picture_dimensions(small), (640, 360))
            s_small = stream_tx.source_settings("picture", 500, "3/4", "h265", small)
            s_big = stream_tx.source_settings("picture", 500, "3/4", "h265", big)
            self.assertEqual((s_small["size"], s_big["size"]), ("640x360", "1600x900"))
            _, cmd_small = stream_tx.build("picture", small, 500, "3/4", "HB9IIU", "JN36", 0, 0)
            _, cmd_big = stream_tx.build("picture", big, 500, "3/4", "HB9IIU", "JN36", 0, 0)
            vf_small, vf_big = cmd_small[cmd_small.index("-vf") + 1], cmd_big[cmd_big.index("-vf") + 1]
            self.assertNotIn("scale=", vf_small)                    # never enlarged: it is only placed on the canvas
            self.assertIn("pad=640:360", vf_small)
            self.assertIn("pad=1600:900", vf_big)
            plan = enc.plan(500, "3/4", "picture", "h265", small)
            self.assertEqual(plan["size"], "640x360")

    def test_av1_uses_the_same_sizes_as_the_other_codecs(self):
        for sr, fec in ((500, "3/4"), (333, "3/4"), (250, "1/2"), (125, "1/2"), (1000, "4/5")):
            for source in ("picture", "camera", "clock", "obs"):
                self.assertEqual(enc.source_settings(source, sr, fec, "av1")["size"], enc.source_settings(source, sr, fec, "h265")["size"])
        self.assertEqual(enc.settings(500, "3/4", None, "av1")["size"], "1600x900")
