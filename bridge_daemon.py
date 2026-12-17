"""
Headless, zero-window local bridge daemon for the Tranlate Chrome Extension.
Provides 0-key local Hardsub OCR (RapidOCR) + local Mandarin Streaming ASR (Vosk)
+ GTX / Gemini / OpenAI-compatible translation over loopback port 19876.
"""
import concurrent.futures
import io
import queue
import re
import sys
import threading
import time
import unicodedata
from pathlib import Path

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import APIError, Segmenter, text_similarity, wav_bytes
from ocr_tracker import SubtitleOCRTracker
from player_sync import EpochManager
from providers import GtxFreeTranslator, create_client
from source_router import SourceRouter
from tab_bridge import TabBridge

IDLE_EXIT_SECONDS = 1800.0


class HeadlessBridgeService:
    def __init__(self, port=19876):
        self.port = port
        self.stop_event = threading.Event()
        self.last_activity = time.monotonic()

        self.epoch_manager = EpochManager()
        self.epoch_manager.add_listener(self._on_epoch_bump)
        self.router = SourceRouter(lease=2.8)

        self._settings_lock = threading.Lock()
        self._client_sig = None
        self._client = GtxFreeTranslator('auto', 'vi')
        self._settings = {
            'sourceLanguage': 'auto',
            'targetLanguage': 'vi',
            'provider': 'gtx',
            'model': 'gemini-2.5-flash',
            'baseUrl': '',
            'apiKey': '',
            'glossary': '',
        }

        self.ocr_tracker = SubtitleOCRTracker(
            self.epoch_manager,
            on_subtitle=self._on_ocr_committed,
            on_partial_subtitle=None,
            chinese_only=False,
        )

        self._frame_queue = queue.Queue(maxsize=1)
        self._audio_queue = queue.Queue(maxsize=24)
        self._text_queue = queue.Queue(maxsize=12)

        self._tab_revision = None
        self._overlay_rect = None
        self._current_url = ''
        self._last_caption = ''
        self._last_committed_src = ''
        self._context_lines = []

        self._local_asr = None
        self._local_asr_failed = False
        self._splitter = Segmenter(16000, 3.8, 0.012, emit_partials=False, overlap_seconds=0.35)
        self._last_audio_ts = 0.0

        self.bridge = TabBridge(
            on_audio=self._on_audio,
            on_state=self._on_state,
            on_disconnect=self._on_disconnect,
            port=self.port,
            on_frame=self._on_frame,
        )

    def _on_epoch_bump(self, _new_epoch, _reason):
        self.router.reset()
        self.bridge.clear_subtitles()
        self._last_caption = ''
        self._last_committed_src = ''
        while not self._frame_queue.empty():
            try:
                self._frame_queue.get_nowait()
            except queue.Empty:
                break
        while not self._audio_queue.empty():
            try:
                self._audio_queue.get_nowait()
            except queue.Empty:
                break
        while not self._text_queue.empty():
            try:
                self._text_queue.get_nowait()
            except queue.Empty:
                break

    def _sync_settings(self, raw_settings):
        if not isinstance(raw_settings, dict):
            return
        with self._settings_lock:
            for key in ('sourceLanguage', 'targetLanguage', 'provider', 'model', 'baseUrl', 'apiKey', 'glossary'):
                if key in raw_settings and raw_settings[key] is not None:
                    self._settings[key] = str(raw_settings[key])

            src = self._settings['sourceLanguage'] or 'auto'
            tgt = self._settings['targetLanguage'] or 'vi'
            prov = self._settings['provider'] or 'gtx'
            model = self._settings['model'] or 'gemini-2.5-flash'
            base_url = self._settings['baseUrl'] or ''
            api_key = self._settings['apiKey'].strip()

            self.ocr_tracker.chinese_only = src in ('zh-CN', 'zh-TW')

            sig = (prov, model, base_url, api_key, src, tgt)
            if sig == self._client_sig:
                return
            self._client_sig = sig

            try:
                self._client = create_client(
                    api_key,
                    model,
                    source_language=src,
                    target_language=tgt,
                    provider=prov,
                    base_url=base_url,
                )
            except Exception:
                self._client = None

    def _enqueue_text(self, text: str, epoch: int, source_mode: str, is_partial: bool = False):
        clean = str(text or '').strip()
        if not clean or not self.epoch_manager.is_valid(epoch):
            return
        kind = SourceRouter.classify(source_mode)
        if not self.router.offer(kind):
            return
        item = (clean, epoch, source_mode, is_partial, self.router.revision)
        if self._text_queue.full():
            try:
                self._text_queue.get_nowait()
            except queue.Empty:
                pass
        try:
            self._text_queue.put_nowait(item)
        except queue.Full:
            pass

    def _on_ocr_committed(self, text: str, epoch: int, label: str):
        self._enqueue_text(text, epoch, label or 'OCR Hardsub', is_partial=False)

    def _on_disconnect(self):
        self.epoch_manager.paused = True
        self.epoch_manager.bump_epoch('tab_disconnected')

    def _on_state(self, data):
        self.last_activity = time.monotonic()
        if isinstance(data.get('settings'), dict):
            self._sync_settings(data['settings'])
        self._overlay_rect = data.get('overlayRect') if isinstance(data.get('overlayRect'), dict) else None
        self._current_url = str(data.get('src', ''))

        revision = data.get('revision', 0)
        if revision != self._tab_revision:
            self._tab_revision = revision
            self.epoch_manager.bump_epoch('tab_seek_or_change')

        was_paused = self.epoch_manager.paused
        self.epoch_manager.update_player_state(
            current_time=float(data.get('currentTime', 0)),
            paused=bool(data.get('paused', True)),
            playback_rate=float(data.get('playbackRate', 1)),
            src=self._current_url,
        )
        if was_paused != self.epoch_manager.paused:
            self.epoch_manager.bump_epoch('pause' if self.epoch_manager.paused else 'play')

        epoch = self.epoch_manager.get_epoch()
        caption = str(data.get('caption') or '').strip()
        if caption and not self.epoch_manager.paused and caption != self._last_caption:
            self._last_caption = caption
            self._enqueue_text(caption[:4000], epoch, 'CC Tab', is_partial=False)
        return epoch

    def _on_frame(self, jpeg: bytes, epoch: int):
        self.last_activity = time.monotonic()
        if self.epoch_manager.paused:
            return
        if self._frame_queue.full():
            try:
                self._frame_queue.get_nowait()
            except queue.Empty:
                pass
        try:
            self._frame_queue.put_nowait((jpeg, epoch))
        except queue.Full:
            pass

    def _on_audio(self, pcm: bytes, epoch: int):
        self.last_activity = time.monotonic()
        if self.epoch_manager.paused:
            return
        try:
            self._audio_queue.put_nowait((pcm, epoch, time.monotonic()))
        except queue.Full:
            self.epoch_manager.bump_epoch('audio_backpressure')

    def _ocr_loop(self):
        while not self.stop_event.is_set():
            try:
                jpeg, epoch = self._frame_queue.get(timeout=0.25)
            except queue.Empty:
                continue
            if not self.epoch_manager.is_valid(epoch) or self.epoch_manager.paused:
                continue
            try:
                with Image.open(io.BytesIO(jpeg)) as image:
                    if image.width > 1920 or image.height > 1920:
                        continue
                    rgb = np.array(image.convert('RGB'))
                self.ocr_tracker.process_video_frame(rgb, epoch, overlay_rect=self._overlay_rect)
                if self.ocr_tracker.prev_gray_crop is not None and self.ocr_tracker.last_emitted_text:
                    self.router.offer('ocr')
            except Exception:
                continue

    def _ensure_local_asr(self):
        if self._local_asr is not None:
            return self._local_asr
        if self._local_asr_failed:
            return None
        try:
            from streaming_asr import StreamingASR
            self._local_asr = StreamingASR()
            return self._local_asr
        except Exception:
            self._local_asr_failed = True
            return None

    def _audio_loop(self):
        splitter_epoch = self.epoch_manager.get_epoch()
        cn_hosts = (
            'douyin.com',
            'iesdouyin.com',
            'bilibili.com',
            'b23.tv',
            'ixigua.com',
            'xiaohongshu.com',
            'kuaishou.com',
            'weibo.com',
            'v.qq.com',
            'iqiyi.com',
            'youku.com',
        )
        while not self.stop_event.is_set():
            self.bridge.check_timeout()
            try:
                pcm, epoch, received = self._audio_queue.get(timeout=0.15)
            except queue.Empty:
                continue
            if not self.epoch_manager.is_valid(epoch) or self.epoch_manager.paused:
                continue
            if epoch != splitter_epoch or (self._last_audio_ts and received - self._last_audio_ts > 0.55):
                self._splitter.reset()
                if self._local_asr:
                    self._local_asr.reset()
                splitter_epoch = epoch
            self._last_audio_ts = received

            with self._settings_lock:
                src_lang = self._settings['sourceLanguage']
                client = self._client

            url_lower = self._current_url.lower()
            is_cn_site = any(h in url_lower for h in cn_hosts)
            supports_audio = getattr(client, 'supports_audio', False)
            want_local_asr = src_lang in ('zh-CN', 'zh-TW') or (
                src_lang == 'auto' and (is_cn_site or not supports_audio)
            )
            asr = self._ensure_local_asr() if want_local_asr else None

            if asr is not None:
                res = asr.feed(pcm)
                if res:
                    text, is_partial, _began = res
                    text = re.sub(r'(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])', '', text).strip()
                    if text:
                        self._enqueue_text(text, epoch, 'ASR Nội bộ', is_partial=is_partial)
                continue

            if supports_audio:
                if not self.router.offer('audio'):
                    self._splitter.reset()
                    continue
                seg, _ = self._splitter.feed(pcm)
                if seg and seg.pcm:
                    self._translate_audio_segment(seg, epoch, self.router.revision)

    def _translate_audio_segment(self, seg, epoch: int, route_rev: int):
        with self._settings_lock:
            client = self._client
            glossary = self._settings['glossary']
        if client is None:
            return
        context = '\n'.join(self._context_lines[-3:])
        try:
            blob = wav_bytes(seg.pcm, 16000)
            res = client.translate(blob, 'audio/wav', glossary=glossary, context=context)
        except Exception:
            return
        if not self.epoch_manager.is_valid(epoch) or not self.router.valid(route_rev):
            return
        src = unicodedata.normalize('NFC', str(res.get('source') or '').strip())
        trn = unicodedata.normalize('NFC', str(res.get('translation') or '').strip())
        if src and trn:
            duration = len(seg.pcm) / (2 * 16000)
            self._emit_result(src, trn, epoch, 'Gemini Audio', is_partial=False, duration=max(2.2, duration))

    def _translate_loop(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            while not self.stop_event.is_set():
                try:
                    text, epoch, source_mode, is_partial, route_rev = self._text_queue.get(timeout=0.2)
                except queue.Empty:
                    continue
                if not self.epoch_manager.is_valid(epoch) or self.epoch_manager.paused:
                    continue
                if not is_partial and self._last_committed_src and text_similarity(text, self._last_committed_src) >= 0.90:
                    continue
                pool.submit(self._run_text_translation, text, epoch, source_mode, is_partial, route_rev)

    def _run_text_translation(self, text: str, epoch: int, source_mode: str, is_partial: bool, route_rev: int):
        if not self.epoch_manager.is_valid(epoch):
            return
        with self._settings_lock:
            client = self._client
            glossary = self._settings['glossary']
        if client is None:
            return
        context = '\n'.join(self._context_lines[-3:])
        try:
            res = client.translate_text(text, glossary=glossary, context=context, is_partial=is_partial)
        except Exception:
            return
        if not self.epoch_manager.is_valid(epoch) or not self.router.valid(route_rev) or self.epoch_manager.paused:
            return
        src = unicodedata.normalize('NFC', str(res.get('source') or text).strip())
        trn = unicodedata.normalize('NFC', str(res.get('translation') or '').strip())
        if not trn:
            return
        est_dur = max(2.2, min(6.0, len(src) * 0.18))
        self._emit_result(src, trn, epoch, source_mode, is_partial=is_partial, duration=est_dur)

    def _emit_result(self, src: str, trn: str, epoch: int, source_mode: str, is_partial: bool, duration: float):
        if not is_partial:
            if self._last_committed_src and text_similarity(src, self._last_committed_src) >= 0.90:
                return
            self._last_committed_src = src
            self._context_lines.append(f'{src} -> {trn}')
            self._context_lines = self._context_lines[-3:]
        payload = {
            'epoch': epoch,
            'source': src,
            'translation': trn,
            'is_partial': is_partial,
            'source_mode': source_mode,
            'capture_latency': duration,
            'hardsub_clearance_pct': (
                self.ocr_tracker.last_hardsub_clearance_pct if 'OCR' in source_mode else 0.0
            ),
        }
        self.bridge.push_subtitle(payload)

    def serve(self):
        try:
            self.bridge.start()
        except OSError:
            # Port 19876 is already served by desktop GUI or existing daemon instance
            return 0

        threads = [
            threading.Thread(target=self._ocr_loop, daemon=True),
            threading.Thread(target=self._audio_loop, daemon=True),
            threading.Thread(target=self._translate_loop, daemon=True),
        ]
        for t in threads:
            t.start()

        try:
            while not self.stop_event.is_set():
                time.sleep(1.0)
                if not self.bridge.capture_id and (time.monotonic() - self.last_activity) > IDLE_EXIT_SECONDS:
                    break
        except KeyboardInterrupt:
            pass
        finally:
            self.stop_event.set()
            self.bridge.stop()
        return 0


if __name__ == '__main__':
    raise SystemExit(HeadlessBridgeService().serve())
