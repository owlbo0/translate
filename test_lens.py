import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import unittest
from unittest.mock import Mock, patch

from PySide6.QtCore import QPoint, QRect, QSize, QPointF, QEvent, Qt
from PySide6.QtGui import QPixmap, QMouseEvent
from PySide6.QtWidgets import QApplication

from lens import TranslationLens, translate_lens_image, resized_geometry


class LensTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.owner = Mock()
        self.owner.quitting = False
        self.owner.consent.isChecked.return_value = True
        self.owner.key.return_value = 'test-key'
        self.owner.settings.value.side_effect = lambda key, default: default
        self.lens = TranslationLens(self.owner)
        self.lens.show()
        self.lens.timer.stop()
        self.app.processEvents()

    def tearDown(self):
        self.lens.close()
        self.lens.deleteLater()
        self.app.processEvents()

    def screen(self):
        screen = Mock()
        screen.geometry.return_value = QRect(-10000, -10000, 20000, 20000)
        pixmap = QPixmap(500, 200)
        pixmap.fill()
        screen.grabWindow.return_value = pixmap
        return screen

    def submit(self):
        with patch('lens.QGuiApplication.screenAt', return_value=self.screen()):
            self.lens.scan()
            self.lens.changed_at -= 1
            self.lens.scan()
        return self.owner.job.call_args.args[1]

    def test_capture_hole_excludes_controls_and_translation(self):
        hole = self.lens.capture_rect()
        self.assertFalse(self.lens.mask().contains(hole.center()))
        self.assertTrue(self.lens.mask().contains(QPoint(15, 15)))
        self.assertFalse(hole.intersects(self.lens.scroll.geometry()))

    def test_all_resize_directions_preserve_opposite_edges_at_minimum(self):
        initial = QRect(100, 100, 560, 400)
        for edges in self.lens.handles:
            with self.subTest(edges=edges):
                dx = 1000 if 'left' in edges else -1000
                dy = 1000 if 'top' in edges else -1000
                result = resized_geometry(initial, QPoint(dx, dy), edges, QSize(280, 220))
                self.assertGreaterEqual(result.width(), 280)
                self.assertGreaterEqual(result.height(), 220)
                if 'left' in edges:
                    self.assertEqual(result.right(), initial.right())
                if 'right' in edges:
                    self.assertEqual(result.left(), initial.left())
                if 'top' in edges:
                    self.assertEqual(result.bottom(), initial.bottom())
                if 'bottom' in edges:
                    self.assertEqual(result.top(), initial.top())

    def test_drag_capture_border_resizes_actual_window(self):
        handle = self.lens.capture_bottom_handle
        initial_height = self.lens.height()
        local = QPointF(20, 3)
        global_pos = QPointF(handle.mapToGlobal(local.toPoint()))
        handle.mousePressEvent(QMouseEvent(QEvent.MouseButtonPress, local, global_pos,
            Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
        handle.mouseMoveEvent(QMouseEvent(QEvent.MouseMove, local, global_pos + QPointF(0, -80),
            Qt.NoButton, Qt.LeftButton, Qt.NoModifier))
        self.assertEqual(self.lens.height(), initial_height - 80)
        with patch('lens.QGuiApplication.screenAt') as screen:
            self.lens.scan()
            screen.assert_not_called()
        handle.mouseReleaseEvent(QMouseEvent(QEvent.MouseButtonRelease, local, global_pos,
            Qt.LeftButton, Qt.NoButton, Qt.NoModifier))
        self.assertIsNone(handle.origin)

    def test_drag_bottom_expands_reading_panel_without_losing_translation(self):
        done = self.submit()
        done({'translation': 'Đoạn dịch dài nhiều dòng', 'source': 'Original'})
        initial_hole = self.lens.capture_rect()
        initial_scroll_h = self.lens.scroll.height()
        handle = self.lens.handles[('bottom',)]
        local = QPointF(20, 3)
        global_pos = QPointF(handle.mapToGlobal(local.toPoint()))
        handle.mousePressEvent(QMouseEvent(QEvent.MouseButtonPress, local, global_pos,
            Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
        handle.mouseMoveEvent(QMouseEvent(QEvent.MouseMove, local, global_pos + QPointF(0, 140),
            Qt.NoButton, Qt.LeftButton, Qt.NoModifier))
        handle.mouseReleaseEvent(QMouseEvent(QEvent.MouseButtonRelease, local, global_pos,
            Qt.LeftButton, Qt.NoButton, Qt.NoModifier))
        self.assertEqual(self.lens.capture_rect().height(), initial_hole.height())
        self.assertEqual(self.lens.scroll.height(), initial_scroll_h + 140)
        self.assertEqual(self.lens.result.text(), 'Đoạn dịch dài nhiều dòng')
        self.assertEqual(self.lens.result.toolTip(), '')

    def test_expand_button_toggles_reading_panel(self):
        initial_hole_h = self.lens.capture_rect().height()
        self.assertEqual(self.lens.scroll.height(), 100)
        self.lens.toggle_expand_reading()
        self.assertEqual(self.lens.scroll.height(), 260)
        self.assertEqual(self.lens.capture_rect().height(), initial_hole_h)
        self.lens.toggle_expand_reading()
        self.assertEqual(self.lens.scroll.height(), 100)
        self.assertEqual(self.lens.capture_rect().height(), initial_hole_h)

    def test_narrow_single_line_frame_keeps_controls_outside_capture(self):
        self.lens.resize(280, 220)
        self.app.processEvents()
        hole = self.lens.capture_rect()
        self.assertEqual(hole.size(), QSize(260, 36))
        self.assertFalse(hole.intersects(self.lens.scroll.geometry()))
        self.assertFalse(hole.intersects(self.lens.pause_button.geometry()))
        self.assertFalse(self.lens.mask().contains(hole.center()))

    def test_moving_invalidates_inflight_translation(self):
        done = self.submit()
        self.lens.invalidate()
        done({'translation': 'STALE', 'source': 'old'})
        self.assertNotIn('STALE', self.lens.result.text())

    def test_unchanged_image_only_submitted_once(self):
        done = self.submit()
        done({'translation': 'Xin chào', 'source': 'Hello'})
        self.lens.request_finished()
        self.lens.next_request = 0
        with patch('lens.QGuiApplication.screenAt', return_value=self.screen()):
            self.lens.scan()
        self.assertEqual(self.owner.job.call_count, 1)
        self.assertEqual(self.lens.result.text(), 'Xin chào')

    def test_pause_and_revoked_consent_prevent_capture(self):
        with patch('lens.QGuiApplication.screenAt') as screen:
            self.lens.toggle_pause()
            self.lens.scan()
            self.lens.toggle_pause()
            self.owner.consent.isChecked.return_value = False
            self.lens.scan()
            screen.assert_not_called()

    def test_close_invalidates_inflight_result(self):
        done = self.submit()
        self.lens.close()
        done({'translation': 'STALE', 'source': 'old'})
        self.assertNotIn('STALE', self.lens.result.text())
        self.assertFalse(self.lens.timer.isActive())

    def test_language_change_invalidates_inflight_result(self):
        done = self.submit()
        self.owner.settings.value.side_effect = lambda key, default: 'fr' if key == 'target_language' else default
        done({'translation': 'STALE', 'source': 'old'})
        self.assertNotIn('STALE', self.lens.result.text())

    def test_image_request_auto_detects_language(self):
        with patch('lens.Gemini') as client:
            client.return_value.model = 'test-model'
            client.return_value._request.return_value = {'candidates': [{'content': {'parts': [
                {'text': '{"source":"Hello","translation":"Xin chào"}'}]}}]}
            result = translate_lens_image('key', 'test-model', b'image')
            self.assertEqual(result['translation'], 'Xin chào')
            body = client.return_value._request.call_args.kwargs['json']
            self.assertIn('Korean', body['systemInstruction']['parts'][0]['text'])
            self.assertEqual(body['contents'][0]['parts'][1]['inlineData']['mimeType'], 'image/png')

    def test_reopen_lens_auto_unpauses_and_force_scan_submits_immediately(self):
        self.lens.toggle_pause()
        self.assertTrue(self.lens.paused)
        self.lens.hide()
        self.lens.show()
        self.lens.timer.stop()
        self.assertFalse(self.lens.paused)
        self.assertEqual(self.lens.pause_button.text(), 'Tạm dừng')
        self.lens.toggle_pause()
        with patch('lens.QGuiApplication.screenAt', return_value=self.screen()):
            self.lens.force_scan()
        self.assertFalse(self.lens.paused)
        self.assertEqual(self.owner.job.call_count, 1)

    def test_minor_pixel_animation_does_not_abort_inflight_or_block_stabilization(self):
        done = self.submit()
        noisy_screen = self.screen()
        img = noisy_screen.grabWindow.return_value.toImage()
        img.setPixelColor(5, 5, Qt.black)
        noisy_screen.grabWindow.return_value = QPixmap.fromImage(img)
        with patch('lens.QGuiApplication.screenAt', return_value=noisy_screen):
            self.lens.scan()
        done({'translation': 'Bản dịch ổn định', 'source': 'Static text'})
        self.assertEqual(self.lens.result.text(), 'Bản dịch ổn định')

    def test_cluster_ocr_lines_and_tab_bridge_ocr_image_endpoint(self):
        import json
        from providers import _cluster_ocr_lines
        from tab_bridge import TabBridge

        raw_lines = [
            {'text': 'Hello', 'score': 0.95, 'x0': 100.0, 'y0': 80.0, 'x1': 220.0, 'y1': 110.0},
            {'text': 'world!', 'score': 0.96, 'x0': 105.0, 'y0': 115.0, 'x1': 215.0, 'y1': 145.0},
            {'text': 'Second bubble', 'score': 0.92, 'x0': 400.0, 'y0': 500.0, 'x1': 580.0, 'y1': 535.0},
        ]
        blocks = _cluster_ocr_lines(raw_lines, 800, 1000)
        self.assertEqual(len(blocks), 2)
        self.assertEqual(blocks[0]['text'], 'Hello world!')
        self.assertEqual(blocks[0]['lineCount'], 2)
        self.assertEqual(blocks[1]['text'], 'Second bubble')

        bridge = TabBridge(lambda *a: None, lambda *a: 0, lambda *a: None)
        with patch('providers.fetch_and_extract_image_blocks', return_value=blocks):
            status, payload = bridge.dispatch(
                '/ocr-image',
                json.dumps({'imageBase64': 'data:image/png;base64,AAAA'}).encode(),
                {'X-Tranlate-Client': 'extension', 'Origin': 'chrome-extension://abcdef'},
            )
        self.assertEqual(status, 200)
        self.assertTrue(payload['ok'])
        self.assertEqual(len(payload['blocks']), 2)


if __name__ == '__main__':
    unittest.main()
