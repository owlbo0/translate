import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import numpy as np

from audio_isolation import BrowserAudioIsolator
from core import (
    APIError,
    Gemini,
    RateLimitError,
    Segmenter,
    TranslationCache,
    apply_glossary,
    classify_pcm,
    is_hallucination,
)
from ocr_tracker import SubtitleOCRTracker, filter_subtitle_boxes
from player_sync import EpochManager, SubtitleTrack


def make_modulated_speech(duration: float, rate: int = 16000, amp: float = 0.25) -> bytes:
    """Create syllabic amplitude-modulated speech-like signal."""
    n = int(rate * duration)
    t = np.arange(n, dtype=np.float32) / rate
    carrier = np.sin(2.0 * np.pi * 220.0 * t) + 0.5 * np.sin(2.0 * np.pi * 440.0 * t)
    carrier /= np.max(np.abs(carrier))
    # 4Hz syllable envelope (strong peaks and troughs -> speech modulation)
    envelope = 0.5 * (1.0 + np.sin(2.0 * np.pi * 4.0 * t - np.pi / 2.0)) ** 2
    sig = np.clip(carrier * envelope * amp, -1.0, 1.0)
    return (sig * 32767.0).astype(np.int16).tobytes()


def make_steady_bgm(duration: float, rate: int = 16000, amp: float = 0.2) -> bytes:
    """Create steady constant-envelope instrumental BGM (low modulation < 0.11, high ZCR > 0.22)."""
    n = int(rate * duration)
    t = np.arange(n, dtype=np.float32) / rate
    sig = (0.6 * np.sin(2.0 * np.pi * 2200.0 * t) + 0.4 * np.sin(2.0 * np.pi * 3100.0 * t)) * amp
    return (sig * 32767.0).astype(np.int16).tobytes()


class WorkflowTests(unittest.TestCase):
    def test_epoch_seek_and_clip_change_invalidate_stale_jobs(self):
        mgr = EpochManager()
        e0 = mgr.get_epoch()
        # Normal playback progression does not bump epoch
        mgr.update_player_state(current_time=0.0, paused=False, src="clip1.mp4")
        mgr.update_player_state(current_time=0.2, paused=False, src="clip1.mp4")
        self.assertEqual(mgr.get_epoch(), e0)

        # User seeks forward to 10.0s -> bumps epoch!
        changed = mgr.update_player_state(current_time=10.0, paused=False, src="clip1.mp4")
        self.assertTrue(changed)
        self.assertGreater(mgr.get_epoch(), e0)
        self.assertFalse(mgr.is_valid(e0))

        # Switching Douyin clip -> bumps epoch again!
        e1 = mgr.get_epoch()
        changed2 = mgr.update_player_state(current_time=0.1, paused=False, src="clip2.mp4")
        self.assertTrue(changed2)
        self.assertGreater(mgr.get_epoch(), e1)

    def test_bilibili_cc_subtitle_sync(self):
        body = [
            {"from": 0.5, "to": 2.0, "content": "第一句字幕"},
            {"from": 2.1, "to": 4.0, "content": "第二句字幕"},
        ]
        track = SubtitleTrack.from_bilibili_json(body)
        self.assertIsNone(track.cue_at(0.1))
        self.assertEqual(track.cue_at(1.2).content, "第一句字幕")
        self.assertEqual(track.cue_at(3.0).content, "第二句字幕")

    def test_browser_audio_isolation_blocks_discord(self):
        isolator = BrowserAudioIsolator(mode="browser_only")
        # Browser silent (0.0), Discord loud (0.45) -> MUST block
        isolator.set_mock_peaks(0.0, 0.45)
        self.assertFalse(isolator.allow_frame())
        self.assertGreaterEqual(isolator.discord_suppressed_count, 1)

        # Browser active (0.35), Discord silent (0.0) -> MUST allow
        isolator.set_mock_peaks(0.35, 0.0)
        self.assertTrue(isolator.allow_frame())

        # Both active but Discord dominates -> block crosstalk spike
        isolator.set_mock_peaks(0.05, 0.25)
        self.assertFalse(isolator.allow_frame())

    def test_ocr_tracker_filters_danmaku_watermark_and_requires_2_frame_stability(self):
        raw_boxes = [
            # Flying danmaku at top (y=20..45 out of h=500) -> rejected
            ([[100, 20], [260, 20], [260, 45], [100, 45]], "666666前方高能", 0.95),
            # Watermark @author -> rejected
            ([[20, 440], [180, 440], [180, 470], [20, 470]], "@抖音搞笑博主", 0.92),
            # Valid centered subtitle at bottom -> accepted
            ([[180, 410], [620, 410], [620, 455], [180, 455]], "卧槽这也太厉害了吧", 0.96),
        ]
        sub, bbox = filter_subtitle_boxes(raw_boxes, img_w=800, img_h=500, is_cropped_band=False)
        self.assertEqual(sub, "卧槽这也太厉害了吧")
        self.assertIsNotNone(bbox)

        mgr = EpochManager()
        tracker = SubtitleOCRTracker(epoch_manager=mgr)
        ep = mgr.get_epoch()

        # Frame 1: candidate seen once -> not emitted yet
        res1 = tracker.ingest_ocr_reading(sub, ep, bbox=bbox)
        self.assertEqual(res1, "")

        # Frame 2: seen 2 consecutive times -> emitted!
        res2 = tracker.ingest_ocr_reading(sub, ep, bbox=bbox)
        self.assertEqual(res2, "卧槽这也太厉害了吧")

        # Frame 3 with identical text -> deduplicated (returns "")
        res3 = tracker.ingest_ocr_reading(sub, ep, bbox=bbox)
        self.assertEqual(res3, "")

    def test_partial_commit_and_overlap_stitching(self):
        seg = Segmenter(
            rate=16000,
            maximum=2.5,
            threshold=0.015,
            emit_partials=True,
            partial_interval=0.70,
            overlap_seconds=0.35,
        )
        speech_chunk = make_modulated_speech(0.25, rate=16000)
        partials = []
        finals = []
        now = 10.0
        # Feed 2.50s (10 chunks of 0.25s) of continuous speech -> emits partials and force-commits at 2.5s with 0.35s overlap saved
        for _ in range(10):
            now += 0.25
            s, _ = seg.feed(speech_chunk, now=now)
            if s is not None:
                if s.is_partial:
                    partials.append(s)
                else:
                    finals.append(s)
        self.assertGreaterEqual(len(partials), 1)
        self.assertEqual(len(finals), 1)
        # Overlap buffer must retain 0.35s of audio (0.35 * 16000 * 2 bytes = 11200 bytes)
        self.assertGreaterEqual(len(seg.overlap_pcm), int(0.30 * 16000 * 2))

        # Feeding the 11th chunk stitches that 0.35s overlap into the new segment (0.35s + 0.25s = 0.60s)
        seg.feed(speech_chunk, now=now + 0.25)
        self.assertAlmostEqual(seg.duration, 0.60, places=2)

    def test_music_classification_and_hallucination_filter(self):
        bgm = make_steady_bgm(1.0, rate=16000)
        kind_bgm, _ = classify_pcm(bgm, 16000, 0.015)
        self.assertEqual(kind_bgm, "music")

        speech = make_modulated_speech(1.0, rate=16000)
        kind_speech, _ = classify_pcm(speech, 16000, 0.015)
        self.assertIn(kind_speech, ("speech", "singing"))

        # Hallucinations at low energy are rejected
        self.assertTrue(is_hallucination("谢谢观看", rms=0.005))
        self.assertTrue(is_hallucination("Subtitles by Amara.org", rms=0.02))
        self.assertFalse(is_hallucination("今天天气真不错", rms=0.05))

    def test_glossary_and_quota_distinction(self):
        res = apply_glossary("卧槽这也太厉害了", "卧槽 = vãi chưởng")
        self.assertIn("vãi", res.lower())

        # Verify PerDay vs PerMinute distinction in Gemini._request
        client = Gemini("fakeKey123456", "gemini-2.5-flash")
        mock_resp_rpd = MagicMock()
        mock_resp_rpd.status_code = 429
        mock_resp_rpd.json.return_value = {
            "error": {
                "message": "Quota exceeded",
                "details": [
                    {
                        "@type": "type.googleapis.com/google.rpc.QuotaFailure",
                        "violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}],
                    }
                ],
            }
        }
        client.session.request = MagicMock(return_value=mock_resp_rpd)
        with self.assertRaises(APIError) as ctx:
            client._request("POST", "/models/gemini-2.5-flash:generateContent", json={})
        self.assertIn("Daily Quota", str(ctx.exception))

    def test_no_micro_pause_fragmentation_and_idiom_rules(self):
        from core import SYSTEM, TEXT_SYSTEM
        # 1. Verify Chinese idiom rules (e.g. 浮出水面 -> lộ diện, not đưa lên mặt nước) are present in prompts
        self.assertIn("浮出水面", SYSTEM)
        self.assertIn("lộ diện", SYSTEM)
        self.assertIn("浮出水面", TEXT_SYSTEM)

        # 2. Verify a 0.65s phrase followed by a 0.20s micro-breath does NOT prematurely chop the sentence
        seg = Segmenter(rate=16000, maximum=2.4, threshold=0.015, emit_partials=False)
        speech_chunk = make_modulated_speech(0.65, rate=16000)
        micro_breath = np.zeros(int(0.20 * 16000), dtype=np.int16).tobytes()
        s1, _ = seg.feed(speech_chunk, now=1.0)
        self.assertIsNone(s1)
        s2, _ = seg.feed(micro_breath, now=1.2)
        self.assertIsNone(s2)  # Must NOT split on a 0.20s micro-breath inside a short phrase!

    def test_cabin_tts_sequential_playback_and_rate_boost(self):
        from core import SYSTEM
        from tts import TTSPlayer
        from PySide6.QtMultimedia import QMediaPlayer

        self.assertIn("IGNORE VIETNAMESE VOICE-OVER ECHO", SYSTEM)
        self.assertIn("CONCISE CABIN PHRASING", SYSTEM)

        tts = TTSPlayer(rate="+20%")
        tts.enabled = True
        # Dynamic rate boost when backlog >= 2
        self.assertEqual(tts._effective_rate(1), "+20%")
        self.assertEqual(tts._effective_rate(2), "+32%")

        # Verify _try_play_next does NOT interrupt active PlayingState
        tts.player.playbackState = MagicMock(return_value=QMediaPlayer.PlaybackState.PlayingState)
        tts.player.setSource = MagicMock()
        tts.audio_queue.put("dummy.mp3")
        tts._try_play_next()
        tts.player.setSource.assert_not_called()
        tts.stop_event.set()


if __name__ == "__main__":
    unittest.main()


