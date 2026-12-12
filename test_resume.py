import json
import threading
import unittest
from pathlib import Path
from queue import Queue
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import app
import exports


def listing(*ids, channel_id='one'):
    return ([{'id': key, 'url': f'local-{key}', 'title': key} for key in ids],
            {'channel_id': channel_id, 'channel_name': 'Demo'})


class ResumeTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.channel = self.root / '@demo'
        self.videos = self.channel / 'videos'
        self.videos.mkdir(parents=True)
        config = patch.dict(app.app.config, OUTPUT_DIR=str(self.root), TESTING=True)
        config.start()
        self.addCleanup(config.stop)
        self.client = app.app.test_client()
        self.addCleanup(app.reset_extraction_state)
        self.addCleanup(exports._count.cache_clear)
        block = patch.object(app, 'COOKIES_FILE', str(self.root / 'not-used'))
        block.start()
        self.addCleanup(block.stop)

    def save(self, key, comments, **fields):
        path = self.videos / (key + '.json')
        app.write_json_atomic(path, {
            'video_id': key, 'comments': comments, 'comment_count': len(comments), **fields,
        })
        return path

    @patch.object(app, 'get_channel_videos', return_value=listing('one'))
    @patch.object(app, 'get_video_comments', return_value=[{}, {}])
    def test_interrupted_metadata_update_recovers_without_second_download(self, fetch, _listing):
        write = app.save_channel_info
        calls = []

        def interrupt(*args):
            calls.append(None)
            if len(calls) == 2:
                raise OSError('synthetic private path')
            write(*args)

        with patch.object(app, 'save_channel_info', side_effect=interrupt):
            result = app.do_extraction('@demo')
        self.assertFalse(result['success'])
        self.assertNotIn('private', result['error'])
        self.assertEqual(self.client.get('/api/files-stats').json['total_comments'], 2)
        resumed = app.do_extraction('@demo', skip_existing=True)
        self.assertTrue(resumed['success'])
        self.assertEqual(resumed['total_comments'], 2)
        info = json.loads((self.channel / 'info.json').read_text(encoding='utf-8'))
        self.assertEqual((info['videos_extracted'], info['total_comments']), (1, 2))
        fetch.assert_called_once()

    @patch.object(app, 'get_channel_videos', return_value=listing('ok', 'bad', 'bad', 'next'))
    @patch.object(app, 'get_video_comments', return_value=[{}])
    def test_resume_retries_truncated_document_once_and_honors_limit(self, fetch, _listing):
        self.save('ok', [], comment_count=8)
        bad = self.videos / 'bad.json'
        bad.write_text('{"video_id":', encoding='utf-8')
        self.assertEqual(app.get_already_downloaded_video_ids('@demo'), {'ok'})
        before = self.client.get('/api/files-stats').json
        self.assertEqual(before['files'][0]['incomplete_videos'], 1)
        self.assertEqual(before['total_comments'], 0)
        resumed = app.do_extraction('@demo', limit=1, skip_existing=True)
        self.assertEqual((resumed['total_videos'], resumed['total_comments']), (2, 1))
        fetch.assert_called_once_with('local-bad')
        self.assertEqual(self.client.get('/api/files-stats').json['total_comments'], 1)
        self.assertEqual(self.client.get('/api/file-detail/@demo').json['incomplete_videos'], 0)
        app.do_extraction('@demo', workers=1)
        self.assertEqual(fetch.call_count, 4)

    @patch.object(app, 'get_channel_videos', return_value=listing('failed', 'ok'))
    def test_missing_provider_payload_cannot_replace_previous_export(self, _listing):
        original = self.save('failed', [{}, {}])
        previous = original.read_bytes()
        from unittest.mock import MagicMock
        client = MagicMock()
        client.return_value.__enter__.return_value.extract_info.side_effect = [
            {}, {'comments': [{'text': 'top'}]},
        ]
        with patch.dict('sys.modules', yt_dlp=SimpleNamespace(YoutubeDL=client)):
            result = app.do_extraction('@demo', workers=1)
        self.assertFalse(result['success'])
        self.assertEqual((result['failed_videos'], result['total_comments']), (1, 3))
        self.assertEqual(original.read_bytes(), previous)
        saved = json.loads((self.videos / 'ok.json').read_text(encoding='utf-8'))
        self.assertFalse(saved['comments'][0]['is_reply'])

    def test_explicit_zero_is_valid_but_missing_nonempty_comments_are_not(self):
        from unittest.mock import MagicMock
        client = MagicMock()
        client.return_value.__enter__.return_value.extract_info.side_effect = [
            {'comments': [], 'comment_count': 0}, {'comments': [], 'comment_count': 3},
        ]
        with patch.dict('sys.modules', yt_dlp=SimpleNamespace(YoutubeDL=client)):
            self.assertEqual(app.get_video_comments('local'), [])
            with self.assertRaises(ValueError):
                app.get_video_comments('local')

    @patch.object(app, 'get_channel_videos', return_value=listing('a', 'b', 'c'))
    def test_rate_limit_stops_scheduling_and_hides_provider_details(self, _listing):
        with patch.object(app, 'get_video_comments', side_effect=RuntimeError('403 private')) as fetch:
            result = app.do_extraction('@demo', workers=1)
        self.assertFalse(result['success'])
        self.assertTrue(result['rate_limited'])
        self.assertNotIn('private', json.dumps(result))
        fetch.assert_called_once()
        self.assertFalse(self.client.get('/api/extraction-status').json['active'])

    @patch.object(app, 'get_channel_videos', return_value=listing('a', 'b', 'c', 'd'))
    def test_stop_drains_only_current_calls_and_queue_finishes(self, _listing):
        started = threading.Barrier(3)
        resume = threading.Event()

        def wait_for_stop(_url):
            started.wait(timeout=5)
            if not resume.wait(5):
                raise TimeoutError
            return [{}]

        jobs = Queue()
        with patch.object(app, 'get_video_comments', side_effect=wait_for_stop) as fetch, \
                patch.object(app, 'extraction_queue', jobs), patch.object(app, 'queue_list', []), \
                patch.object(app, 'queue_thread', None):
            enqueued = self.client.post('/api/scrape-comments', json={
                'channel': '@demo,@demo', 'workers': 2,
            })
            try:
                self.assertEqual(enqueued.json['channels_queued'], 1)
                started.wait(timeout=5)
                self.assertTrue(self.client.post('/api/stop-extraction').json['success'])
            finally:
                resume.set()
                jobs.put(None)
                app.queue_thread.join(timeout=10)
            self.assertFalse(app.queue_thread.is_alive())
            self.assertEqual(fetch.call_count, 2)
            self.assertEqual(jobs.unfinished_tasks, 0)
            status = self.client.get('/api/extraction-status').json
            self.assertFalse(status['active'])
            self.assertEqual(status['queue'][0]['status'], 'stopped')
            self.assertEqual(status['queue'][0]['result']['total_comments'], 2)
            self.assertEqual(len(list(self.videos.glob('*.json'))), 2)

    @patch.object(app, 'get_channel_videos', return_value=listing('a', channel_id='two'))
    @patch.object(app, 'get_video_comments')
    def test_same_display_name_cannot_mix_unrelated_channels(self, fetch, _listing):
        (self.channel / 'info.json').write_text('{"channel_id":"one"}', encoding='utf-8')
        result = app.do_extraction('@demo')
        self.assertFalse(result['success'])
        fetch.assert_not_called()

    def test_compact_chart_data_excludes_comment_text_and_invalid_timestamps(self):
        self.save('one', [
            {'text': 'personal', 'author': 'secret', 'timestamp': 0},
            {'parent': 'comment', 'timestamp': 86399},
            {'is_reply': True, 'timestamp': 86400},
            {'parent': 'root', 'timestamp': 10 ** 30},
            {'timestamp': 'invalid'},
        ])
        self.save('empty', [])
        self.save('invalid', ['not an object'])
        (self.channel / 'info.json').write_text('{', encoding='utf-8')
        response = self.client.get('/api/file-detail/@demo?summary=1')
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertNotIn(b'personal', response.data)
        self.assertNotIn(b'secret', response.data)
        self.assertEqual(response.json['total_comments'], 5)
        self.assertEqual(response.json['total_replies'], 2)
        self.assertEqual(response.json['comments_by_date'], {'1970-01-01': 2, '1970-01-02': 1})
        self.assertEqual(response.json['incomplete_videos'], 1)
        full = self.client.get('/api/file-detail/@demo')
        self.assertIn(b'personal', full.data)
        self.assertEqual(full.json['total_videos'], 2)

    def test_external_links_are_not_listed_or_followed(self):
        original = self.root / 'outside.json'
        original.write_text('{"video_id":"external","comments":[{}]}', encoding='utf-8')
        try:
            (self.videos / 'external.json').symlink_to(original)
            (self.root / '@alias').symlink_to(self.channel, target_is_directory=True)
            (self.root / 'alias.json').symlink_to(original)
        except OSError:
            self.skipTest('Links unavailable')
        self.assertEqual(self.client.get('/api/files-stats').json['total_channels'], 1)
        self.assertEqual(self.client.get('/api/file-detail/@demo').json['total_videos'], 0)
        self.assertEqual(self.client.get('/api/download/alias.json').status_code, 404)
        listed = self.client.get('/api/files').json['files']
        self.assertEqual([item['name'] for item in listed], ['outside.json'])
        self.assertNotIn('path', listed[0])

    def test_dashboard_uses_local_assets(self):
        page = self.client.get('/')
        self.assertNotIn(b'cdn.plot.ly', page.data)
        self.assertIn(b'/assets/plotly.js', page.data)
        self.assertIn(b'?summary=1', page.data)
        asset = self.root / 'package_data' / 'plotly.min.js'
        asset.parent.mkdir()
        asset.write_text('/* fixture */', encoding='utf-8')
        with patch('importlib.resources.files', return_value=self.root):
            with self.client.get('/assets/plotly.js') as response:
                self.assertEqual(response.data, b'/* fixture */')
