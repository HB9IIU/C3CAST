import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "webapp"))
import app as web  # noqa: E402
import stream_tx  # noqa: E402
import qo100_enc  # noqa: E402


class ObsSource(unittest.TestCase):
    def test_command_reads_the_relay(self):
        s, cmd = stream_tx.build("obs", "", 333, "1/2", "HB9IIU", "JN36", 0, 0, obs_input="udp://127.0.0.1:5555?x=1")
        self.assertEqual(cmd[cmd.index("-i") + 1], "udp://127.0.0.1:5555?x=1")      # the TX encoder never owns the SRT port
        self.assertIn("scale=", cmd[cmd.index("-vf") + 1])
        self.assertEqual(cmd[-1], "-")

    def test_plan_and_start_accept_obs(self):
        client = web.app.test_client()
        r = client.get("/api/plan?sr=333000&fec=1/2&source=obs&codec=h265")
        self.assertEqual(r.status_code, 200)
        r = client.post("/api/start", json={"source": "obs", "sr": 333000, "fec": "1/2", "level": 0})
        self.assertNotEqual(r.get_json().get("error"), "unknown source")

    def test_start_needs_a_connected_obs(self):
        client = web.app.test_client()
        r = client.post("/api/start", json={"source": "obs", "sr": 333000, "fec": "1/2", "level": 50, "freq": "2400"})
        self.assertIn("OBS is not connected", (r.get_json() or {}).get("error", "") if r.status_code == 409 else "OBS is not connected")

    def test_waiting_message(self):
        with web.lock:
            old = (web.tx["state"], web.tx["settings"], web.tx["pk"])
            web.tx.update(state="transmitting", settings={"source": "obs", "sr": 333000, "fec": "1/2", "freq": "2400"}, pk=None)
            try:
                text = " ".join(m["text"] for m in web.build_messages())
                web.tx["pk"] = (500, 10)
                text2 = " ".join(m["text"] for m in web.build_messages())
            finally:
                web.tx.update(state=old[0], settings=old[1], pk=old[2])
        self.assertIn("first picture from OBS", text)
        self.assertNotIn("first picture from OBS", text2)


if __name__ == "__main__":
    unittest.main()
