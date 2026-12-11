import io
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "webapp"))
import app as web  # noqa: E402

START = ("clock: H.265 (GPU) 1600x900 at 30 fps, video 717 kb/s + audio 48 kb/s, mux 717 kb/s, HB9IIU JN36kl, lead 5 s\n"
         "calibration cal.json: DC [0.0, 0.0] codes, Q gain 1.0, Q phase 0.0 deg\n")


def play(text, state="starting", settings=None):
    """Run transmitter output through the real reader and return the page's messages."""
    web.tx.update(state=state, error="", stopping=False, proc=None, stream="", buf_lo=None, pad=0.0, pad_bad=0,
                  underruns=0, pk=None, end=None, lag=(0.0, 0.0), under_seen=0, buffer="", packets="", settings=settings)
    web.tx["log"].clear(); web.tx["hist"].clear(); web.tx["events"].clear(); web.tx["flags"].clear()

    class Proc:
        stdout = io.StringIO(text)
        returncode = 0

        def wait(self):
            return 0
    with patch.object(web.debug, "DEBUG", False):
        web.reader(Proc())
    web.tx["state"] = state
    with web.lock:
        return web.build_messages()


class Messages(unittest.TestCase):
    SETTINGS = {"freq": "2405.750", "sr": 500000, "fec": "3/4"}

    def setUp(self):
        patcher = patch.object(web, "WARMUP_S", 0)           # the tests run in "steady state"; see test_no_warning_while_warming_up
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        web.tx.update(state="idle", error="", settings=None, stream="", end=None, underruns=0, pk=None, buf_lo=None, pad_bad=0, lag=(0.0, 0.0))
        web.tx["log"].clear()

    def test_healthy_transmission(self):
        text = START + "OK QPSKT TARGET 3000\n" + "".join(
            f"  ESP buffer 2487..3022 pairs, TS packets: {960 * i} from the source, {56 * i} null, underruns 0\n" for i in range(1, 5))
        messages = play(text, "transmitting", self.SETTINGS)
        levels = [m["level"] for m in messages]
        self.assertNotIn("warn", levels)
        self.assertNotIn("bad", levels)
        self.assertIn("On air · 2405.750 MHz · 500 kS/s · FEC 3/4 · H.265 (GPU) 1600x900 at 30 fps, video 717 kb/s + audio 48 kb/s", messages[0]["text"])
        self.assertTrue(any("Board buffer healthy" in m["text"] for m in messages))
        self.assertTrue(any("Encoder keeping up (6 % padding)" in m["text"] for m in messages))

    def test_underruns_and_old_format_lines(self):
        text = START + "  ESP buffer 100..900 pairs, TS packets: 1000 from the source, 50 null, underruns 3\n"
        messages = play(text, "transmitting", self.SETTINGS)
        self.assertTrue(any(m["level"] == "warn" and "ran out of data 3 time(s)" in m["text"] for m in messages))
        old = play(START + "  ESP buffer 2487..3022 pairs, TS packets: 1000 from the source, 50 null\n", "transmitting", self.SETTINGS)
        self.assertTrue(any("Board buffer healthy" in m["text"] for m in old))

    def test_encoder_not_keeping_up_needs_three_reports(self):
        lines = "".join(f"  ESP buffer 2487..3022 pairs, TS packets: {500 * i} from the source, {500 * i} null, underruns 0\n" for i in range(1, 6))
        messages = play(START + lines, "transmitting", self.SETTINGS)
        self.assertTrue(any(m["level"] == "warn" and "not keeping up" in m["text"] for m in messages))

    def test_encoder_lag_from_ffmpeg_is_shown(self):
        text = (START + "  ESP buffer 2487..3037 pairs, TS packets: 8952 from the source, 4296 null, underruns 0\n"
                "ffmpeg: [aist#1:0/pcm_f64le @ 0000026d6f6b6d40] Resumed reading at pts 21.397 with rate 1.050 after a lag of 7.656s\n")
        messages = play(text, "transmitting", self.SETTINGS)
        self.assertTrue(any(m["level"] == "warn" and "8 seconds behind" in m["text"] for m in messages))
        self.assertFalse(any("Encoder keeping up" in m["text"] for m in messages))

    def test_18_percent_padding_is_a_warning(self):
        lines = "".join(f"  ESP buffer 2487..3022 pairs, TS packets: {820 * i} from the source, {180 * i} null, underruns 0\n" for i in range(1, 4))
        messages = play(START + lines, "transmitting", self.SETTINGS)
        self.assertTrue(any(m["level"] == "warn" and "18 % padding" in m["text"] for m in messages))

    def test_events_and_chart_follow_the_transmission(self):
        reports = "".join(f"  ESP buffer 2487..3037 pairs, TS packets: {1000 * i} from the source, {(50 if i < 3 else 500) * i} null, underruns 0\n" for i in range(1, 6))
        play(START + "OK QPSKT TARGET 3000\n" + reports + "  ESP buffer 100..400 pairs, TS packets: 9000 from the source, 2000 null, underruns 2\n",
             "starting", self.SETTINGS)
        status = web.app.test_client().get("/api/status").json
        self.assertEqual(len(status["chart"]), 6)
        self.assertEqual(status["chart"][0][:2], [2487, 3037])
        texts = [e["text"] for e in status["events"]]
        self.assertTrue(texts[0].startswith("Encoder started: H.265 (GPU)"))
        self.assertIn("Transmission started", texts)
        self.assertTrue(any("Padding is high" in x for x in texts))
        self.assertTrue(any("buffer is running low" in x for x in texts))
        self.assertTrue(any("ran out of data (2 time(s) so far)" in x for x in texts))
        self.assertFalse(any("ESP buffer" in x for x in texts))          # the two-second lines are not events

    def test_no_warning_while_warming_up(self):
        text = (START + "OK QPSKT TARGET 3000\n" + "  ESP buffer 2487..3037 pairs, TS packets: 1000 from the source, 100 null, underruns 0\n"
                "  ESP buffer 2487..3037 pairs, TS packets: 2000 from the source, 1100 null, underruns 0\n"
                "  ESP buffer 2487..3037 pairs, TS packets: 3000 from the source, 2100 null, underruns 0\n"
                "ffmpeg: [aist#1:0/pcm_f64le @ 0000026d] Resumed reading at pts 3.0 with rate 1.050 after a lag of 3.1s\n"
                "ffmpeg: Svt[info]: SVT [config]: BRC mode / target bitrate (kbps) : VBR / 496\n")
        with patch.object(web, "WARMUP_S", 30):
            play(text, "starting", self.SETTINGS)               # "OK QPSKT" moves it to on air: the warm-up begins
            with web.lock:
                web.tx["state"] = "transmitting"
                messages = web.build_messages()
            status_events = [e["text"] for e in web.tx["events"]]
            self.assertFalse(any(m["level"] == "warn" for m in messages))
            self.assertTrue(any("Starting up" in m["text"] for m in messages))
            self.assertFalse(any("behind real time" in x or "Padding" in x for x in status_events))
            self.assertFalse(any("SVT" in x for x in status_events))            # the AV1 start-up report is not an event
        self.assertIn("Transmission started", status_events)

    def test_busy_port_is_explained(self):
        text = (START.split("\n")[0] + "\nTraceback (most recent call last):\n"
                "serial.serialutil.SerialException: could not open port 'COM4': PermissionError(13, 'Access is denied.', None, 5)\n"
                "ERR transmitter exited with code 1\n")
        web.tx["error"] = ""
        play(text, "error")
        with web.lock:
            messages = web.build_messages()
        self.assertEqual(messages[0]["level"], "bad")
        self.assertIn("COM4 is used by another program", messages[0]["text"])

    def test_starting_steps_and_end(self):
        messages = play(START, "starting", self.SETTINGS)
        self.assertEqual([m["level"] for m in messages], ["ok", "ok", "info"])
        ended = play("TX END symbols=1 bytes_in=2 underruns=1 late_slots=0 (lag bits 0x0) buffer=0 pairs (host silent or time over)\n", "idle")
        self.assertEqual(ended[0]["level"], "warn")

    def test_status_carries_messages(self):
        self.assertIsInstance(web.app.test_client().get("/api/status").json["messages"], list)


if __name__ == "__main__":
    unittest.main()
