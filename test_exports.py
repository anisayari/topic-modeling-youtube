import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import app


class ExportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        config = patch.dict(app.app.config, OUTPUT_DIR=str(self.root), TESTING=True)
        config.start()
        self.addCleanup(config.stop)
        self.client = app.app.test_client()

    def test_interrupted_export_preserves_original(self):
        path = self.root / "current.json"
        app.write_json_atomic(path, {"value": "été"})
        with self.assertRaises(TypeError):
            app.write_json_atomic(path, {"incomplete": object()})
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"value": "été"})
        self.assertEqual(list(self.root.iterdir()), [path])

    @patch.object(app, "get_channel_videos")
    @patch.object(app, "get_video_comments")
    def test_refresh_replaces_existing_counts(self, comments, videos):
        videos.return_value = ([{"id": "test", "title": "Title", "url": "local"}],
                               {"channel_name": "demo"})
        comments.side_effect = [[{}, {}, {}], [{}]]
        for expected in [3, 1]:
            result = app.do_extraction("@demo", workers=1)
            self.assertTrue(result["success"])
            self.assertEqual(result["total_videos"], 1)
            self.assertEqual(result["total_comments"], expected)
            detail = self.client.get("/api/file-detail/@demo").get_json()
            self.assertEqual(detail["total_comments"], expected)
        self.assertEqual(app.do_extraction("@demo", skip_existing=True)["total_videos"], 1)
        self.assertEqual(comments.call_count, 2)

    def test_invalid_export_names_and_non_json_downloads(self):
        with self.assertRaises(ValueError):
            app.save_video_json(self.root, {"video_id": "../other"}, threading.Lock())
        (self.root / "notes.txt").write_text("private", encoding="utf-8")
        self.assertEqual(self.client.get("/api/download/notes.txt").status_code, 404)
        self.assertEqual(self.client.get("/api/file-detail/..").status_code, 404)

    def test_malformed_requests_do_not_queue_work(self):
        for args in [{"workers": -1}, {"workers": True}, {"limit": 1.5},
                     {"skip_existing": "false"}, {"channel": 1}]:
            response = self.client.post("/api/scrape-comments", json={"channel": "@demo", **args})
            self.assertEqual(response.status_code, 400)
        self.assertEqual(app.queue_list, [])


if __name__ == "__main__":
    unittest.main()
