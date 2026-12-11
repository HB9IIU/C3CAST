"""Only supported transmission sources are exposed by the app."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'webapp'), str(ROOT / 'host')]
import app as web


class Sources(unittest.TestCase):
    def test_video_source_is_not_offered_or_accepted(self):
        client = web.app.test_client()
        self.assertNotIn(b'id="srcVideo"', client.get('/').data)
        self.assertEqual(client.get('/api/plan?sr=125000&fec=3/4&source=video').status_code, 400)
        self.assertEqual(client.get('/api/videos').status_code, 404)
        with patch.object(web, 'load_config', return_value={}), patch.object(web.subprocess, 'Popen') as worker:
            result = client.post('/api/start', json={'source': 'video', 'sr': 125000, 'fec': '3/4', 'level': 50})
        self.assertEqual(result.status_code, 400)
        self.assertEqual(result.json['error'], 'unknown source')
        worker.assert_not_called()


if __name__ == '__main__':
    unittest.main()
