import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "webapp"))
import app as web  # noqa: E402
import sounds  # noqa: E402
import stream_tx  # noqa: E402


class Music(unittest.TestCase):
    def test_lists_only_music_files(self):
        with tempfile.TemporaryDirectory() as d:
            for name in ("b.mp3", "a.WAV", "c.flac", "notes.txt", "pic.png"):
                (Path(d) / name).write_bytes(b"x")
            self.assertEqual(sounds.list_sounds(d), ["a.WAV", "b.mp3", "c.flac"])

    def test_random_order_uses_every_file_and_never_repeats_in_a_row(self):
        order = sounds.Shuffle(["a", "b", "c"])
        seq = [order.next() for _ in range(500)]
        self.assertEqual(set(seq), {"a", "b", "c"})
        self.assertFalse(any(x == y for x, y in zip(seq, seq[1:])))
        self.assertEqual({sounds.Shuffle(["only"]).next()}, {"only"})
        self.assertIsNone(sounds.Shuffle([]).next())

    def test_picture_reads_music_from_stdin_or_the_melody_or_silence(self):
        def inputs(sound):
            s, cmd = stream_tx.build("picture", "pic.png", 333, "1/2", "HB9IIU", "JN36", 0, 0, sound=sound)
            return " ".join(cmd)
        self.assertIn("-f s16le -ar 48000 -ac 2 -i -", inputs("random"))
        self.assertIn("aevalsrc", inputs("melody"))
        self.assertIn("anullsrc", inputs("none"))

    def test_api_and_start_choices(self):
        client = web.app.test_client()
        r = client.get("/api/sounds").get_json()
        self.assertIn(r["choice"], ("random", "melody"))
        self.assertEqual(r["choice"] == "random", r["count"] > 0)
        bad = client.post("/api/start", json={"source": "picture", "picture": "x", "sr": 333000, "fec": "1/2", "level": 50, "sound": "loud"})
        self.assertEqual(bad.status_code, 400)


class HelpPage(unittest.TestCase):
    def test_help_page_has_the_pinout_and_is_linked(self):
        client = web.app.test_client()
        page = client.get("/help")
        self.assertEqual(page.status_code, 200)
        text = page.get_data(as_text=True)
        for needle in ("D10", "GPIO10", "PTT", "U.FL"):
            self.assertIn(needle, text)
        self.assertIn('href="/help"', client.get("/").get_data(as_text=True))
        for path in ("/", "/setup", "/help"):                  # window-session.js needs these two blocks, or the page stays hidden
            html = client.get(path).get_data(as_text=True)
            self.assertIn('id="window-config"', html, path)
            self.assertIn('id="console-code"', html, path)


class RememberedSettings(unittest.TestCase):
    def test_last_settings_are_checked_and_reach_the_page(self):
        saved = {"last": {"source": "camera", "sr": 333000, "fec": "2/3", "codec": "av1", "level": 77, "picture": "x.png", "camera": "Cam",
                          "junk": 1}}
        old = web.load_config
        web.load_config = lambda: saved
        try:
            self.assertEqual(web.last_settings(), {k: v for k, v in saved["last"].items() if k != "junk"})
            self.assertIn('"level": 77', web.app.test_client().get("/").get_data(as_text=True))
            saved["last"] = {"source": "nope", "sr": 1, "fec": "9/9", "codec": "x", "level": True, "picture": ""}
            self.assertEqual(web.last_settings(), {})
        finally:
            web.load_config = old


if __name__ == "__main__":
    unittest.main()
