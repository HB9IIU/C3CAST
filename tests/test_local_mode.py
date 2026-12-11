import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "webapp"))
import app as web  # noqa: E402
import receivers  # noqa: E402


class LocalMode(unittest.TestCase):
    def setUp(self):
        self.client = web.app.test_client()
        self.addCleanup(receivers.set_local, False)

    def test_starts_in_satellite_mode_and_switches(self):
        self.assertFalse(self.client.get("/api/status").json["local"])
        self.assertEqual(self.client.post("/api/mode", json={"local": True}).status_code, 200)
        self.assertTrue(self.client.get("/api/status").json["local"])
        self.assertEqual(self.client.post("/api/mode", json={"local": "yes"}).status_code, 400)

    def test_no_change_while_on_air(self):
        with patch.dict(web.tx, {"state": "starting"}):
            self.assertEqual(self.client.post("/api/mode", json={"local": True}).status_code, 409)
        self.assertFalse(receivers.is_local())


if __name__ == "__main__":
    unittest.main()
