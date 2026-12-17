import time
import unittest
from unittest.mock import Mock, patch

from PySide6.QtCore import Qt
from core import APIError, RateLimitError, Segment
from workers import Translator


class WorkerTests(unittest.TestCase):
    def worker(self, seq=1):
        worker = Translator('test', 'test-model', 0, 1.5, .003, '')
        worker.capture = Mock()
        worker.pending.put((seq, Segment(bytes(32000), time.monotonic() - 1), 16000))
        return worker

    def test_fatal_quota_stops_requests_and_capture(self):
        worker = self.worker()
        errors = []
        worker.error.connect(errors.append, Qt.DirectConnection)
        with patch('workers.Gemini') as api:
            api.return_value.translate.side_effect = APIError('Daily quota exhausted')
            worker.run()
            self.assertEqual(api.return_value.translate.call_count, 1)
        self.assertTrue(worker.stop_event.is_set())
        self.assertEqual(errors, ['Daily quota exhausted'])

    def test_dropped_sequence_does_not_block_new_subtitle(self):
        worker = self.worker(seq=7)
        subtitles = []
        def received(value):
            subtitles.append(value)
            worker.stop()
        worker.subtitle.connect(received, Qt.DirectConnection)
        with patch('workers.Gemini') as api:
            api.return_value.translate.return_value = {'source': '你好', 'translation': 'Xin chào'}
            worker.run()
        self.assertEqual(len(subtitles), 1)

    def test_stop_interrupts_quota_cooldown(self):
        worker = self.worker()
        def status(message):
            if 'giới hạn' in message:
                worker.stop()
        worker.status.connect(status, Qt.DirectConnection)
        began = time.monotonic()
        with patch('workers.Gemini') as api:
            api.return_value.translate.side_effect = RateLimitError('limited', delay=30)
            worker.run()
        self.assertLess(time.monotonic() - began, 2)


if __name__ == '__main__':
    unittest.main()
