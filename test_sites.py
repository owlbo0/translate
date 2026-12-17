import json
import unittest
from unittest.mock import Mock, patch

from player_sync import EpochManager, PlayerSyncMonitor, SubtitleTrack, SubtitleCue, site_name


class SiteTests(unittest.TestCase):
    def monitor(self):
        return PlayerSyncMonitor(EpochManager(), on_native_subtitle=Mock(), target_id='chosen')

    def test_selected_youtube_tab_is_not_replaced_by_douyin(self):
        monitor = self.monitor()
        with patch('player_sync.list_browser_tabs', return_value=[
            {'id': 'other', 'url': 'https://douyin.com/', 'webSocketDebuggerUrl': 'ws://other'},
            {'id': 'chosen', 'url': 'https://youtube.com/watch?v=test', 'webSocketDebuggerUrl': 'ws://chosen'}]):
            self.assertEqual(monitor._find_cdp_ws_url(), 'ws://chosen')
        with patch('player_sync.list_browser_tabs', return_value=[]):
            self.assertIsNone(monitor._find_cdp_ws_url())

    def test_site_names_require_real_domain_boundaries(self):
        self.assertEqual(site_name('https://ocw.mit.edu/courses/'), 'MIT')
        self.assertEqual(site_name('https://www.youtube.com/watch?v=1'), 'YouTube')
        self.assertNotEqual(site_name('https://youtube.com.example.org/'), 'YouTube')

    def test_embedded_course_player_uses_frame_context(self):
        monitor = self.monitor()
        monitor._evaluate = Mock(side_effect=[{'hasVideo': False},
            {'hasVideo': True, 'paused': False, 'domSub': 'A lecture'}])
        monitor._command = Mock(side_effect=[{'frameTree': {'childFrames': [{'frame': {'id': 'embed'}}]}},
                                             {'executionContextId': 42}])
        result = monitor._probe_page(Mock())
        self.assertEqual(result['domSub'], 'A lecture')
        self.assertEqual(monitor._evaluate.call_args.args[1], 42)

    def test_navigation_clears_old_track_and_emits_new_site_caption(self):
        monitor = self.monitor()
        monitor._ws = Mock()
        monitor._ws_url = 'ws://chosen'
        monitor._page_url = 'https://www.bilibili.com/video/BV1234567890'
        monitor.active_track = SubtitleTrack([SubtitleCue(0, 100, 'OLD')])
        monitor._probe_page = Mock(return_value={'url': 'https://ocw.mit.edu/lecture',
            'hasVideo': True, 'currentTime': 1, 'paused': False, 'src': 'lecture.mp4',
            'domSub': 'Welcome', 'subtitleSource': 'CC HTML5'})
        self.assertTrue(monitor._poll_cdp_once('ws://chosen'))
        self.assertIsNone(monitor.active_track)
        args = monitor.on_native_subtitle.call_args.args
        self.assertEqual(args[0], 'Welcome')
        self.assertIn('MIT', args[2])

    def test_cdp_events_do_not_get_mistaken_for_command_response(self):
        monitor = self.monitor()
        ws = Mock()
        ws.recv.side_effect = [json.dumps({'method': 'Page.event'}),
                              json.dumps({'id': 1, 'result': {'ok': True}})]
        self.assertEqual(monitor._command(ws, 'Page.getFrameTree'), {'ok': True})

    def test_navigation_to_nonvideo_page_releases_pause(self):
        monitor = self.monitor()
        monitor._ws, monitor._ws_url = Mock(), 'ws://chosen'
        monitor._had_video = True
        monitor.epoch_manager.paused = True
        monitor._probe_page = Mock(return_value={'url': 'https://mit.edu/', 'hasVideo': False})
        self.assertTrue(monitor._poll_cdp_once('ws://chosen'))
        self.assertFalse(monitor.epoch_manager.paused)


if __name__ == '__main__':
    unittest.main()
