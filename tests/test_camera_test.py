import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "webapp"))
import app as web  # noqa: E402
import camera_test as ct  # noqa: E402
import qo100_enc  # noqa: E402
import stream_tx  # noqa: E402

def setUpModule():
    """These tests are about the table sizes: without the best-quality encoding (test_best_quality.py), whatever this PC's graphics card can do."""
    global _best
    _best = mock.patch.object(qo100_enc, "_best_ok", False)
    _best.start()


def tearDownModule():
    _best.stop()



class Judge(unittest.TestCase):
    MUX = 1_000_000

    def good(self, **over):
        stats = {"frames": 300, "steady": 1.0, "bytes": 1_250_000, "seconds": 10}
        return ct.judge({**stats, **over}, self.MUX, 30, "")

    def test_passes_when_fast_and_inside_the_channel(self):
        self.assertTrue(self.good()[0])

    def test_too_slow_by_speed_or_lost_pictures(self):
        self.assertFalse(self.good(steady=0.8)[0])
        self.assertFalse(self.good(frames=200)[0])
        self.assertFalse(ct.judge({"frames": 300, "steady": 1.0, "bytes": 1_250_000, "seconds": 10}, self.MUX, 30, "real-time buffer too full")[0])

    def test_overflowing_the_channel_fails(self):
        self.assertFalse(self.good(bytes=1_700_000)[0])

    def test_slow_start_is_not_slow(self):
        # H.266 gives its first picture after ~3 s, then runs at exactly real time: 30 pictures per second from t=3 s to t=13 s
        samples = [(3 + i, 1 + 30 * i) for i in range(11)]
        self.assertAlmostEqual(ct.steady_speed(samples, 30), 1.0, places=2)
        self.assertIsNone(ct.steady_speed(samples[:2], 30))                 # window too short: no verdict on speed
        slow = [(3 + i, 1 + 20 * i) for i in range(11)]
        self.assertLess(ct.steady_speed(slow, 30), 0.95)
        self.assertTrue(self.good(steady=ct.steady_speed(samples, 30))[0])
        self.assertTrue(self.good(steady=None)[0])

    def test_nothing_came_out(self):
        self.assertFalse(self.good(frames=0)[0])

    def test_too_few_empty_packets_fails(self):
        self.assertFalse(self.good(null_pct=0.4)[0])
        self.assertIn("too tight", self.good(null_pct=0.4)[1])
        self.assertTrue(self.good(null_pct=1.0)[0])
        self.assertTrue(self.good(null_pct=None)[0])                      # not measured: no verdict on it


class SpareRoom(unittest.TestCase):
    def test_null_share_counts_pid_1fff(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "x.ts"
            null = bytes([0x47, 0x1F, 0xFF, 0x10]) + bytes(184)
            video = bytes([0x47, 0x01, 0x00, 0x10]) + bytes(184)
            path.write_bytes(null + video * 3)
            self.assertAlmostEqual(ct.null_share(path), 25.0)
            path.write_bytes(b"")
            self.assertIsNone(ct.null_share(path))

    def test_next_boost_uses_the_spare_room_and_is_capped(self):
        # 8 % empty, aiming at 3 %: 5 % of a 1 Mb/s channel = 50 kb/s more on 800 kb/s of video
        self.assertAlmostEqual(ct.next_boost(1.0, 8.0, 800_000, 1_000_000), 1.0625, places=3)
        self.assertEqual(ct.next_boost(1.0, 40.0, 100_000, 1_000_000), ct.MAX_BOOST)
        self.assertEqual(ct.next_boost(1.25, 9.0, 800_000, 1_000_000), ct.MAX_BOOST)

    def test_boost_is_remembered_and_forgotten_with_the_size(self):
        with tempfile.TemporaryDirectory() as d:
            ct.FILE = Path(d) / "camera_sizes.json"
            self.assertEqual(ct.remembered_boost("h265", 500, "3/4"), 1.0)
            ct.remember("h265", 500, "3/4", "1280x720", "obs", 1.12)
            self.assertEqual(ct.remembered_boost("h265", 500, "3/4", "obs"), 1.12)
            self.assertEqual(ct.remembered_boost("h265", 500, "3/4"), 1.0)           # kept apart per source
            ct.remember("h265", 500, "3/4", "1280x720", "obs")                      # a new test without a raise clears it
            self.assertEqual(ct.remembered_boost("h265", 500, "3/4", "obs"), 1.0)
            ct.remember("h265", 500, "3/4", "1280x720", "obs", 1.2)
            ct.forget("h265", 500, "3/4", "obs")
            self.assertEqual(ct.remembered_boost("h265", 500, "3/4", "obs"), 1.0)
            self.assertIsNone(ct.remembered("h265", 500, "3/4", "obs"))

    def test_the_camera_never_tries_a_higher_rate(self):
        calls = []

        def fake(command_for, size, fps, mux, cancel, boost=1.0):
            calls.append(boost)
            return True, "OK", 25.0, {}
        real_trial, real_file = ct.trial, ct.FILE
        try:
            with tempfile.TemporaryDirectory() as d:
                ct.FILE = Path(d) / "camera_sizes.json"
                ct.trial = fake
                for source in ("camera", "obs", "clock"):
                    calls.clear()
                    t = ct.CameraTest()
                    t.start("h265", 500, "3/4", None, source)
                    t.thread.join(10)
                    self.assertEqual(t.status()["state"], "done")
                    self.assertEqual(len(calls) > 1, source in ("obs", "clock"), source)   # OBS tries, this picture does not use it
                    self.assertEqual(ct.remembered_boost("h265", 500, "3/4", source) > 1.0, source == "clock", source)
        finally:
            ct.trial, ct.FILE = real_trial, real_file

    def run_test(self, source, results):
        """Run a whole test with the given (passed, speed) per size; returns the final status."""
        sizes = iter(results)
        real_trial, real_file = ct.trial, ct.FILE

        def fake(command_for, size, fps, mux, cancel, boost=1.0):
            speed = next(sizes)
            stats = {"frames": round(300 * min(speed, 1)), "bytes": int(mux * 10 / 8 * 0.99), "seconds": 10, "steady": speed, "stderr": ""}
            stats["null_pct"] = 25.0
            return (*ct.judge(stats, mux, 30, ""), 25.0, stats)
        try:
            with tempfile.TemporaryDirectory() as d:
                ct.FILE = Path(d) / "camera_sizes.json"
                ct.trial = fake
                t = ct.CameraTest()
                t.start("h265", 500, "3/4", None, source)
                t.thread.join(10)
                return t.status(), ct.remembered("h265", 500, "3/4", source)
        finally:
            ct.trial, ct.FILE = real_trial, real_file

    def test_a_camera_that_delivers_fewer_pictures_is_not_blamed_on_the_computer(self):
        status, size = self.run_test("camera", [0.93, 0.94])         # same speed at the big and the next size: the camera is the limit
        self.assertEqual((status["state"], size), ("done", "1280x720"))
        self.assertIn("about 28 pictures per second", status["text"])
        self.assertEqual([s["state"] for s in status["steps"]][:3], ["ok", "wait", "wait"])

    def test_a_slow_computer_is_still_slow(self):
        status, size = self.run_test("camera", [0.5, 0.7, 0.9, 1.0])      # smaller sizes get faster: the computer is the limit
        self.assertEqual((status["state"], size), ("done", "640x360"))
        status, size = self.run_test("camera", [0.93, 0.80, 0.97])        # speed changes with the size: the computer is the limit
        self.assertEqual((status["state"], size), ("done", "854x480"))

    def test_a_source_that_delivers_almost_nothing_fails(self):
        status, size = self.run_test("camera", [0.3, 0.3, 0.3, 0.3, 0.3])
        self.assertEqual(status["state"], "failed")

    def test_the_boost_raises_only_the_video_rate(self):
        plain = qo100_enc.source_settings("camera", 500, "3/4", "h265", None, "1280x720")
        more = qo100_enc.source_settings("camera", 500, "3/4", "h265", None, "1280x720", 1.1)
        self.assertEqual(more["video_bps"], round(plain["video_bps"] * 1.1))
        self.assertEqual(more["audio_k"], plain["audio_k"])
        self.assertEqual(more["muxrate"], plain["muxrate"])
        still = qo100_enc.source_settings("picture", 500, "3/4", "h265", None, None, 1.1)     # pictures never use it
        self.assertEqual(still["video_bps"], qo100_enc.source_settings("picture", 500, "3/4", "h265")["video_bps"])
        s, cmd = stream_tx.build("camera", "", 500, "3/4", "HB9IIU", "JN36", 0, 0, "cam", "", 0, "h265", size="1280x720", boost=1.1)
        self.assertEqual(cmd[cmd.index("-b:v") + 1], str(more["video_bps"]))


class ObsBitrate(unittest.TestCase):
    """OBS: after the size, the video bitrate goes up in steps while enough of the channel stays free."""

    def ramp(self, free, stderr=""):
        """free: empty packets (percent) per trial, the size trial first."""
        shares = iter(free)
        boosts = []
        real_trial, real_file = ct.trial, ct.FILE

        def fake(command_for, size, fps, mux, cancel, boost=1.0):
            share = next(shares)
            boosts.append(boost)
            return True, "OK", share, {"frames": 300, "steady": 1.0, "stderr": stderr if boost > 1 else ""}
        try:
            with tempfile.TemporaryDirectory() as d:
                ct.FILE = Path(d) / "camera_sizes.json"
                ct.trial = fake
                t = ct.CameraTest()
                t.start("h265", 500, "3/4", None, "obs")
                t.thread.join(10)
                return t.status(), boosts, ct.remembered_boost("h265", 500, "3/4", "obs")
        finally:
            ct.trial, ct.FILE = real_trial, real_file

    def test_it_climbs_until_too_little_is_free_and_keeps_the_last_good_step(self):
        status, boosts, kept = self.ramp([13.0, 9.0, 6.0, 3.0])
        self.assertEqual(boosts, [1.0, 1.05, 1.1, 1.15])
        self.assertEqual(kept, 1.1)
        self.assertEqual([s["state"] for s in status["steps"] if s["state"] != "wait"], ["head", "ok", "head", "ok", "ok", "ok", "fail"])
        self.assertIn("(+10%)", status["text"])

    def test_no_room_means_no_steps(self):
        status, boosts, kept = self.ramp([4.0])
        self.assertEqual((boosts, kept, status["state"]), ([1.0], 1.0, "done"))

    def test_a_rate_the_picture_does_not_use_is_not_kept(self):
        status, boosts, kept = self.ramp([20.0, 19.9])
        self.assertEqual((boosts, kept), ([1.0, 1.05], 1.0))
        self.assertIn("does not need more", status["text"])

    def test_a_late_stream_counts_as_too_big(self):
        status, boosts, kept = self.ramp([13.0, 9.0], stderr="dts < pcr, TS is invalid")
        self.assertEqual(kept, 1.0)


class Sizes(unittest.TestCase):
    def test_candidates_start_at_the_table_size_and_go_down(self):
        self.assertEqual(ct.candidates("h265", 500, "3/4"), ["1280x720", "960x540", "854x480", "640x360"])
        self.assertEqual(ct.candidates("h265", 125, "1/2"), ["640x360"])
        self.assertEqual(ct.candidates("av1", 500, "3/4")[0], "1280x720")        # AV1 uses the same table as the other codecs
        self.assertEqual(ct.candidates("h265", 500, "3/4", "clock")[0], "1600x900")   # the clock has the bigger table

    def test_remembered_size_is_used_for_the_camera_only(self):
        with tempfile.TemporaryDirectory() as d:
            ct.FILE = Path(d) / "camera_sizes.json"
            self.assertIsNone(ct.remembered("h265", 500, "3/4"))
            ct.remember("h265", 500, "3/4", "1280x720")
            self.assertEqual(ct.remembered("h265", 500, "3/4"), "1280x720")
            self.assertIsNone(ct.remembered("h264", 500, "3/4"))
            client = web.app.test_client()
            plan = client.get("/api/plan?sr=500000&fec=3/4&source=camera&codec=h265").get_json()
            self.assertEqual((plan["size"], plan["tested"]), ("1280x720", True))
            self.assertEqual(client.get("/api/plan?sr=500000&fec=3/4&source=clock&codec=h265").get_json()["tested"], False)
            s, cmd = stream_tx.build("camera", "", 500, "3/4", "HB9IIU", "JN36", 0, 0, "cam", "", 0, "h265", size="1280x720")
            self.assertEqual(s["size"], "1280x720")
            self.assertIn("scale=1280:720", cmd[cmd.index("-vf") + 1])
            client.post("/api/camera-test/forget", json={"codec": "h265", "sr": 500000, "fec": "3/4"})
            self.assertIsNone(ct.remembered("h265", 500, "3/4"))

    def test_size_table_lists_every_cell_and_the_tested_size(self):
        with tempfile.TemporaryDirectory() as d:
            ct.FILE = Path(d) / "camera_sizes.json"
            ct.remember("av1", 500, "3/4", "854x480")
            client = web.app.test_client()
            r = client.get("/api/size-table?codec=av1").get_json()
            self.assertEqual(r["codec"], "AV1")
            self.assertEqual([row["sr"] for row in r["rows"]], [125, 250, 333, 500, 1000])
            cell = {c["fec"]: c for c in r["rows"][3]["cells"]}["3/4"]
            self.assertEqual((cell["size"], cell["tested"]), ("1280x720", "854x480"))     # the table size, and the tested size
            self.assertEqual(client.get("/api/size-table?codec=nope").status_code, 400)

    def test_obs_sizes_are_kept_apart_and_used(self):
        with tempfile.TemporaryDirectory() as d:
            ct.FILE = Path(d) / "camera_sizes.json"
            ct.remember("h265", 500, "3/4", "1280x720", "obs")
            self.assertIsNone(ct.remembered("h265", 500, "3/4"))                      # the camera has its own
            self.assertEqual(ct.remembered("h265", 500, "3/4", "obs"), "1280x720")
            client = web.app.test_client()
            self.assertEqual(client.get("/api/plan?sr=500000&fec=3/4&source=obs&codec=h265").get_json()["size"], "1280x720")
            self.assertEqual(client.get("/api/plan?sr=500000&fec=3/4&source=camera&codec=h265").get_json()["tested"], False)
            s, cmd = stream_tx.build("obs", "", 500, "3/4", "HB9IIU", "JN36", 0, 0, codec="h265", obs_input="udp://127.0.0.1:1", size="1280x720")
            self.assertEqual(s["size"], "1280x720")
            self.assertIn("scale=1280:720", cmd[cmd.index("-vf") + 1])
            table = client.get("/api/size-table?source=obs&codec=h265").get_json()
            self.assertEqual({c["fec"]: c for c in table["rows"][3]["cells"]}["3/4"]["tested"], "1280x720")
            client.post("/api/camera-test/forget", json={"source": "obs", "codec": "h265", "sr": 500000, "fec": "3/4"})
            self.assertIsNone(ct.remembered("h265", 500, "3/4", "obs"))

    def test_clock_size_is_kept_apart_and_used(self):
        with tempfile.TemporaryDirectory() as d:
            ct.FILE = Path(d) / "camera_sizes.json"
            ct.remember("h265", 500, "3/4", "1280x720", "clock")
            self.assertIsNone(ct.remembered("h265", 500, "3/4"))
            client = web.app.test_client()
            self.assertEqual(client.get("/api/plan?sr=500000&fec=3/4&source=clock&codec=h265").get_json()["size"], "1280x720")
            self.assertEqual(client.get("/api/plan?sr=500000&fec=3/4&source=picture&codec=h265").get_json()["tested"], False)
            s, cmd = stream_tx.build("clock", "", 500, "3/4", "HB9IIU", "JN36", 5.0, 0, codec="h265", size="1280x720")
            self.assertEqual(s["size"], "1280x720")
            self.assertEqual(cmd[cmd.index("-s") + 1] if "-s" in cmd[cmd.index("-c:v"):] else "", "1280x720")
            self.assertEqual(client.get("/api/size-table?source=clock&codec=h265").status_code, 200)

    def test_picture_size_is_remembered_and_caps_the_pictures(self):
        with tempfile.TemporaryDirectory() as d:
            ct.FILE = Path(d) / "camera_sizes.json"
            ct.remember("h265", 500, "3/4", "960x540", "picture")
            self.assertIsNone(ct.remembered("h265", 500, "3/4"))                     # kept apart from the camera
            client = web.app.test_client()
            name = web.list_pictures()[0]
            plan = client.get(f"/api/plan?sr=500000&fec=3/4&source=picture&codec=h265&picture={name}").get_json()
            self.assertTrue(plan["tested"])
            self.assertEqual(plan["tested_size"], "960x540")
            self.assertLessEqual(int(plan["size"].split("x")[0]), 960)               # never bigger than the tested size
            big = qo100_enc.source_settings("picture", 500, "3/4", "h265", None, "960x540")
            self.assertEqual(big["size"], "960x540")
            s, cmd = stream_tx.build("picture", str(web.PICTURES / name), 500, "3/4", "HB9IIU", "JN36", 0, 0, codec="h265", size="854x480", exact=True)
            self.assertEqual(s["size"], "854x480")
            self.assertIn("scale=854:480", cmd[cmd.index("-vf") + 1])
            client.post("/api/camera-test/forget", json={"source": "picture", "codec": "h265", "sr": 500000, "fec": "3/4"})
            self.assertIsNone(ct.remembered("h265", 500, "3/4", "picture"))

    def test_picture_test_needs_a_known_picture(self):
        r = web.app.test_client().post("/api/camera-test/start", json={"source": "picture", "codec": "h265", "sr": 500000, "fec": "3/4", "picture": "nope.png"})
        self.assertEqual(r.status_code, 400)

    def test_obs_test_needs_a_connected_obs(self):
        r = web.app.test_client().post("/api/camera-test/start", json={"source": "obs", "codec": "h265", "sr": 500000, "fec": "3/4"})
        self.assertEqual(r.status_code, 409)
        self.assertIn("OBS is not connected", r.get_json()["error"])

    def test_start_refuses_bad_values(self):
        client = web.app.test_client()
        self.assertEqual(client.post("/api/camera-test/start", json={"sr": 1, "fec": "3/4", "camera": "x"}).status_code, 400)
        self.assertEqual(client.get("/api/camera-test/status").status_code, 200)


if __name__ == "__main__":
    unittest.main()
