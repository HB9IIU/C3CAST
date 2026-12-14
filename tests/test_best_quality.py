"""Best-quality H.265 encoding on NVIDIA cards, and the picture sizes for camera and OBS (qo100_enc.py)."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "webapp"))
import qo100_enc  # noqa: E402


class BestQuality(unittest.TestCase):
    def encode(self, encoder="hevc_nvenc", supported=True, sr=500, source="obs", size=None, codec="h265"):
        with mock.patch.object(qo100_enc, "video_encoder", return_value=encoder), mock.patch.object(qo100_enc, "_best_ok", supported):
            s = qo100_enc.source_settings(source, sr, "3/4", codec, None, size)
            return s, " ".join(qo100_enc.ffmpeg_command(s, ["-i", "x"], "CALL", "P"))

    def test_nvidia_h265_looks_ahead_and_sends_1280x720_at_500(self):
        for source in ("camera", "obs"):
            s, command = self.encode(source=source)
            self.assertEqual("1280x720", s["size"])
            self.assertEqual(s["video_bps"], s["bufsize"])
            self.assertIn("-tune:v hq", command)
            self.assertIn("-rc-lookahead 32", command)

    def test_clock_and_still_pictures_keep_the_full_size(self):
        for source in ("picture", "clock"):
            s, command = self.encode(source=source)
            self.assertEqual("1600x900", s["size"])
            self.assertIn("-rc-lookahead 32", command)

    def test_an_older_bigger_test_result_does_not_undo_it(self):
        self.assertEqual("1280x720", self.encode(size="1600x900")[0]["size"])

    def test_a_smaller_tested_size_stays(self):
        self.assertEqual("854x480", self.encode(size="854x480")[0]["size"])

    def test_the_table_for_moving_video(self):
        expected = {125: "640x360 854x480 854x480 854x480", 250: "854x480 854x480 854x480 960x540",
                    333: "854x480 960x540 1280x720 1280x720", 500: "1280x720 1280x720 1280x720 1280x720",
                    1000: "1280x720 1600x900 1600x900 1600x900"}
        for codec in ("h264", "h265", "h266", "av1"):
            for sr, sizes in expected.items():
                for fec, size in zip(("1/2", "2/3", "3/4", "4/5"), sizes.split()):
                    for source in ("camera", "obs"):
                        with mock.patch.object(qo100_enc, "video_encoder", return_value="libx265"):
                            self.assertEqual(size, qo100_enc.source_settings(source, sr, fec, codec)["size"], (codec, sr, fec))

    def test_other_cards_and_software_encoding_have_the_old_encoder_settings(self):
        for s, command in (self.encode(supported=False), self.encode(encoder="libx265")):
            self.assertEqual("1280x720", s["size"])
            self.assertNotIn("-rc-lookahead", command)


if __name__ == "__main__":
    unittest.main()
