import json
import threading
import time
from unittest.mock import Mock, patch

import requests
from PySide6.QtCore import Qt

from source_router import SourceRouter
from tab_bridge import TabBridge
from workers import Translator


def test_source_priority_and_timeout():
    now = [0.0]
    router = SourceRouter(clock=lambda: now[0])
    assert router.offer('audio')
    old = router.revision
    assert router.offer('ocr')
    assert not router.valid(old)
    assert router.offer('cc')
    assert not router.offer('ocr')
    assert not router.offer('asr')
    now[0] = 3
    assert router.offer('asr')
    assert not router.offer('audio')
    router.reset()
    assert router.offer('audio')


def test_real_http_auth_epoch_pause_disconnect():
    worker = Translator('test', 'test', None, 2, .003, '', audio_mode='one_tab', enable_auto_ocr=False)
    bridge = worker.bridge
    bridge.port = 0
    bridge.start()
    url = f'http://127.0.0.1:{bridge.port}'
    auth = {'Authorization': 'Bearer ' + bridge.token}
    capture = {'captureId': 'one'}
    try:
        assert requests.post(url + '/connect', json=capture, timeout=2).status_code == 401
        assert requests.post(url + '/connect', json=capture, headers=auth, timeout=2).ok
        state = {**capture, 'revision': 1, 'src': 'video1', 'currentTime': 0, 'paused': False}
        response = requests.post(url + '/state', json=state, headers=auth, timeout=2).json()
        ep = response['epoch']
        pcm_headers = {**auth, 'X-Capture-Id': 'one', 'X-Epoch': str(ep), 'X-Revision': '1', 'X-Sequence': '1'}
        assert requests.post(url + '/audio', data=b'\0' * 3200, headers=pcm_headers, timeout=2).ok
        assert worker._tab_queue.qsize() == 1
        # Duplicated transport packet must never produce repeated words.
        assert requests.post(url + '/audio', data=b'\0' * 3200, headers=pcm_headers, timeout=2).status_code == 400
        state.update(revision=2, currentTime=25)
        new_epoch = requests.post(url + '/state', json=state, headers=auth, timeout=2).json()['epoch']
        assert new_epoch != ep
        assert worker._tab_queue.empty()
        assert requests.post(url + '/audio', data=b'\0' * 3200, headers=pcm_headers, timeout=2).status_code == 409
        state.update(paused=True)
        requests.post(url + '/state', json=state, headers=auth, timeout=2).raise_for_status()
        assert worker.epoch_manager.paused
        assert requests.post(url + '/connect', json={'captureId': 'other'}, headers=auth, timeout=2).status_code == 409
        bridge.last_seen = time.monotonic() - 4
        bridge.check_timeout()
        assert bridge.capture_id is None
        assert worker.epoch_manager.paused
    finally:
        bridge.stop()


def test_cc_owns_source_over_ocr_and_refreshes_lease_without_duplicate_requests():
    worker = Translator('test', 'test', None, 2, .003, '', audio_mode='one_tab')
    ep = worker.epoch_manager.get_epoch()
    worker.enqueue_text_cue('第一句', ep, 'CC tab')
    worker.enqueue_text_cue('第一句', ep, 'CC tab')
    worker.enqueue_text_cue('字幕重影', ep, 'OCR Tự động')
    assert worker.text_queue.qsize() == 1
    assert worker.text_queue.get()[1] == '第一句'


def test_old_request_after_seek_does_not_emit_or_poison_new_context():
    worker = Translator('test', 'test', 0, 2, .003, '', enable_auto_ocr=False, enable_player_sync=False)
    worker.capture = Mock()
    results = []
    calls = []
    ep = worker.epoch_manager.get_epoch()
    worker.enqueue_text_cue('旧句子', ep, 'CC')

    def translate(text, glossary, context, *args):
        calls.append((text, context))
        if text == '旧句子':
            worker.epoch_manager.bump_epoch('seek')
            worker.enqueue_text_cue('新句子', worker.epoch_manager.get_epoch(), 'CC')
            return {'source': text, 'translation': 'Cũ'}
        return {'source': text, 'translation': 'Mới'}

    def receive(value):
        results.append(value)
        worker.stop()

    worker.subtitle.connect(receive, Qt.DirectConnection)
    guard = threading.Timer(5, worker.stop)
    guard.start()
    try:
        with patch('workers.Gemini') as api:
            api.return_value.translate_text.side_effect = translate
            worker.run()
    finally:
        guard.cancel()
    assert [v['source'] for v in results] == ['新句子']
    assert calls[-1][1] == ''


def test_asr_partial_final_and_reset_without_network():
    from streaming_asr import StreamingASR
    recognizer = Mock()
    recognizer.AcceptWaveform.side_effect = [False, True]
    recognizer.PartialResult.return_value = json.dumps({'partial': '测试 流式 识别'})
    recognizer.Result.return_value = json.dumps({'text': '测试 流式 识别 完成'})
    asr = StreamingASR.__new__(StreamingASR)
    asr.recognizer = recognizer
    asr.clock = lambda: 10
    asr.last_partial, asr.last_partial_at, asr.started = '', 0, None
    assert asr.feed(b'\0' * 3200)[1] is True
    assert asr.feed(b'\0' * 3200)[1] is False
    asr.reset()
    recognizer.Reset.assert_called_once()
    assert asr.started is None


def test_slow_old_request_does_not_block_new_clip():
    worker = Translator('test', 'test', 0, 2, .003, '', enable_auto_ocr=False, enable_player_sync=False)
    worker.capture = Mock()
    release = threading.Event()
    results = []
    worker.enqueue_text_cue('旧句子', worker.epoch_manager.get_epoch(), 'CC')

    def translate(text, *args):
        if text == '旧句子':
            worker.epoch_manager.bump_epoch('seek')
            worker.enqueue_text_cue('新句子', worker.epoch_manager.get_epoch(), 'CC')
            release.wait(3)
        return {'source': text, 'translation': 'Test'}

    def received(value):
        results.append(value['source'])
        release.set()
        worker.stop()

    worker.subtitle.connect(received, Qt.DirectConnection)
    timer = threading.Timer(4, worker.stop)
    timer.start()
    began = time.monotonic()
    try:
        with patch('workers.Gemini') as api:
            api.return_value.translate_text.side_effect = translate
            worker.run()
    finally:
        timer.cancel()
        release.set()
    assert results == ['新句子']
    assert time.monotonic() - began < 2


def test_tab_bridge_bidirectional_subtitles_and_autopair_guard():
    bridge = TabBridge(lambda pcm, ep: None, lambda data: 1, lambda: None, port=0)
    bridge.start()
    url = f'http://127.0.0.1:{bridge.port}'
    try:
        # Web pages without chrome-extension:// Origin + X-Tranlate-Client header must be rejected
        assert requests.post(url + '/pair', json={}, timeout=2).status_code == 403
        assert requests.post(
            url + '/pair',
            json={},
            headers={'Origin': 'https://evil.example', 'X-Tranlate-Client': 'extension'},
            timeout=2,
        ).status_code == 403

        # Valid extension handshake receives session token when idle
        pair_res = requests.post(
            url + '/pair',
            json={},
            headers={'Origin': 'chrome-extension://abcdefghijklmnop', 'X-Tranlate-Client': 'extension'},
            timeout=2,
        )
        assert pair_res.status_code == 200
        token = pair_res.json()['token']
        assert token == bridge.token

        auth = {'Authorization': 'Bearer ' + token}
        conn = requests.post(url + '/connect', json={'captureId': 'tab-1'}, headers=auth, timeout=2).json()
        assert conn['subSeq'] == 0

        # Once connected, another auto-pair attempt must get 409
        assert requests.post(
            url + '/pair',
            json={},
            headers={'Origin': 'chrome-extension://abcdefghijklmnop', 'X-Tranlate-Client': 'extension'},
            timeout=2,
        ).status_code == 409

        # First /state sets epoch = 1
        st1 = requests.post(
            url + '/state',
            json={'captureId': 'tab-1', 'revision': 1, 'currentTime': 1.2, 'playbackRate': 1.0, 'paused': False, 'lastSubSeq': 0},
            headers=auth,
            timeout=2,
        ).json()
        assert st1['epoch'] == 1
        assert st1['subtitles'] == []

        # Push translated subtitle from desktop worker -> delivered to extension on next /state
        seq = bridge.push_subtitle({
            'epoch': 1,
            'source': '真相终于浮出水面。',
            'translation': 'Sự thật cuối cùng đã được đưa ra ánh sáng.',
            'is_partial': False,
            'source_mode': 'Âm thanh Cabin',
            'capture_latency': 2.2,
        })
        st2 = requests.post(
            url + '/state',
            json={'captureId': 'tab-1', 'revision': 1, 'currentTime': 1.5, 'playbackRate': 1.0, 'paused': False, 'lastSubSeq': st1['subSeq']},
            headers=auth,
            timeout=2,
        ).json()
        assert st2['subSeq'] == seq
        assert len(st2['subtitles']) == 1
        assert st2['subtitles'][0]['translation'] == 'Sự thật cuối cùng đã được đưa ra ánh sáng.'

        # Subsequent /state with updated lastSubSeq does not duplicate already-delivered subtitle
        st3 = requests.post(
            url + '/state',
            json={'captureId': 'tab-1', 'revision': 1, 'currentTime': 1.8, 'playbackRate': 1.0, 'paused': False, 'lastSubSeq': st2['subSeq']},
            headers=auth,
            timeout=2,
        ).json()
        assert st3['subtitles'] == []
    finally:
        bridge.stop()


def test_bridge_health_clearance_and_stale_pair_recovery():
    bridge = TabBridge(on_audio=lambda *a: None, on_state=lambda d: 1, on_disconnect=lambda: None, port=0)
    bridge.start()
    url = f'http://127.0.0.1:{bridge.port}'
    try:
        health = requests.get(url + '/health', timeout=2).json()
        assert health['ok'] is True
        assert health['busy'] is False

        ext_headers = {'Origin': 'chrome-extension://apgogilgddhpfjeapddjngcjnibdbdbp', 'X-Tranlate-Client': 'extension'}
        token = requests.post(url + '/pair', json={}, headers=ext_headers, timeout=2).json()['token']
        auth = {'Authorization': 'Bearer ' + token}
        assert requests.post(url + '/connect', json={'captureId': 'stale-tab'}, headers=auth, timeout=2).ok

        # Simulate stale closed tab (>3s without /state) -> /pair automatically recovers!
        bridge.last_seen = time.monotonic() - 4.0
        re_pair = requests.post(url + '/pair', json={}, headers=ext_headers, timeout=2)
        assert re_pair.status_code == 200

        assert requests.post(url + '/connect', json={'captureId': 'fresh-tab'}, headers=auth, timeout=2).ok
        st1 = requests.post(
            url + '/state',
            json={'captureId': 'fresh-tab', 'revision': 1, 'currentTime': 0.5, 'playbackRate': 1.0, 'paused': False, 'lastSubSeq': 0},
            headers=auth,
            timeout=2,
        ).json()
        bridge.push_subtitle({
            'epoch': st1['epoch'],
            'source': '在讲解agent之前',
            'translation': 'Trước khi giải thích về agent',
            'is_partial': False,
            'source_mode': 'OCR Hardsub',
            'capture_latency': 2.0,
            'hardsub_clearance_pct': 18.0,
        })
        st2 = requests.post(
            url + '/state',
            json={'captureId': 'fresh-tab', 'revision': 1, 'currentTime': 0.8, 'playbackRate': 1.0, 'paused': False, 'lastSubSeq': 0},
            headers=auth,
            timeout=2,
        ).json()
        assert len(st2['subtitles']) == 1
        assert st2['subtitles'][0]['hardsubClearancePct'] == 18.0
    finally:
        bridge.stop()


def test_whiteboard_hardsub_extraction_and_overlay_mask():
    import numpy as np
    from ocr_tracker import SubtitleOCRTracker, extract_subtitle_line_crops
    from player_sync import EpochManager

    # Synthetic Douyin whiteboard frame (720x1280): white canvas, dark left facecam column, black subtitle strokes near bottom center
    frame = np.full((720, 1280, 3), 248, dtype=np.uint8)
    # Dark circular facecam in bottom-left of subtitle band (tall column > 52% of band height)
    frame[500:670, 300:410] = 25
    # Centered dark-ink subtitle strokes around y=590..624, x=520..760
    for gx in range(520, 760, 18):
        frame[592:622, gx:gx + 9] = 18
        frame[604:610, gx:gx + 14] = 18

    band = frame[int(720 * 0.68):int(720 * 0.96), int(1280 * 0.22):int(1280 * 0.82)]
    crops = extract_subtitle_line_crops(band)
    assert len(crops) == 1
    _crop_img, bbox = crops[0]
    # Ensure left dark facecam column (x=300..410 -> rel x=18..128) was excluded from centered subtitle cluster
    assert bbox[0] >= 180

    # Verify overlay_rect masks out our own rendered bilingual pill so self-OCR never happens
    em = EpochManager()
    tracker = SubtitleOCRTracker(em)
    masked_frame = frame.copy()
    # Add fake dark pill higher up at y=510..555, x=460..820 and mask it via overlay_rect
    masked_frame[510:555, 460:820] = 12
    with patch.object(tracker, '_ensure_ocr', return_value=lambda img, **kw: ([[[[0, 0], [80, 0], [80, 24], [0, 24]], '在讲解agent之前', 0.98]], 0.01)):
        r1 = tracker.process_video_frame(
            masked_frame,
            em.get_epoch(),
            overlay_rect={'x': 455 / 1280, 'y': 505 / 720, 'width': 370 / 1280, 'height': 55 / 720},
        )
        assert r1 == ''
        r2 = tracker.process_video_frame(
            masked_frame,
            em.get_epoch(),
            overlay_rect={'x': 455 / 1280, 'y': 505 / 720, 'width': 370 / 1280, 'height': 55 / 720},
        )
        assert r2 == '在讲解agent之前'
        assert tracker.last_hardsub_clearance_pct >= 15.0


