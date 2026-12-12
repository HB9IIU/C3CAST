import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "webapp"))
import app as web  # noqa: E402
import camera  # noqa: E402
import stream_tx  # noqa: E402


class Zoom(unittest.TestCase):
    def test_filter_is_always_in_the_chain_and_named(self):
        inputs, vf, _ = camera.inputs_and_filter("cam", "", "1280x720", 30, "HB9IIU", zoom=2.5)
        self.assertIn("crop@zoom=w=iw/2.5:h=ih/2.5", vf)
        self.assertLess(vf.index("crop@zoom"), vf.index("scale="))       # crop first, then the scale to the transmitted size
        self.assertIn("crop@zoom=w=iw/1:h=ih/1", camera.inputs_and_filter("cam", "", "1280x720", 30, "HB9IIU")[1])

    def test_live_commands(self):
        self.assertEqual(camera.zoom_commands(2), b"ccrop@zoom -1 w iw/2\nccrop@zoom -1 h ih/2\n")

    def test_camera_transmission_reads_commands_on_stdin_others_do_not(self):
        _, cam_cmd = stream_tx.build("camera", "", 500, "3/4", "HB9IIU", "JN36", 0, 0, "cam", "", 0, "h265", zoom=2)
        _, clock_cmd = stream_tx.build("clock", "", 500, "3/4", "HB9IIU", "JN36", 5, 0)
        self.assertNotIn("-nostdin", cam_cmd)
        self.assertIn("-nostdin", clock_cmd)

    def test_api_remembers_and_checks_the_zoom(self):
        client = web.app.test_client()
        real = web.load_config, web.write_config
        store = {}
        web.load_config = lambda: store
        web.write_config = lambda **kw: store.update(kw)
        try:
            self.assertEqual(client.get("/api/camera-zoom?camera=A").get_json()["zoom"], 1.0)
            self.assertEqual(client.post("/api/camera-zoom", json={"camera": "A", "zoom": 2.5}).status_code, 200)
            self.assertEqual(client.get("/api/camera-zoom?camera=A").get_json()["zoom"], 2.5)
            self.assertEqual(client.get("/api/camera-zoom?camera=B").get_json()["zoom"], 1.0)     # per camera
            for bad in (0.5, 5, "x"):
                self.assertEqual(client.post("/api/camera-zoom", json={"camera": "A", "zoom": bad}).status_code, 400)
        finally:
            web.load_config, web.write_config = real


if __name__ == "__main__":
    unittest.main()
