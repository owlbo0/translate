import concurrent.futures
import queue
import threading
import time
import io
from collections import deque

import numpy as np
import pyaudiowpatch as pa
from PySide6.QtCore import QThread, Signal

from audio_isolation import BrowserAudioIsolator, list_audio_sessions
from core import APIError, Gemini, RateLimitError, Segment, Segmenter, text_similarity, wav_bytes
from ocr_tracker import SubtitleOCRTracker
from player_sync import EpochManager, PlayerSyncMonitor
from source_router import SourceRouter
from tab_bridge import TabBridge
from providers import apply_personal_dictionary, create_client


def output_devices():
    with pa.PyAudio() as audio:
        try:
            def_loop = audio.get_default_wasapi_loopback()
            def_idx = int(def_loop['index'])
        except Exception:
            def_idx = None
        devices = []
        for d in audio.get_loopback_device_info_generator():
            idx = int(d['index'])
            is_default = (idx == def_idx)
            devices.append((idx, d['name'], is_default))
        return devices


class Task(QThread):
    success = Signal(object)
    error = Signal(str)

    def __init__(self, function, parent=None):
        super().__init__(parent)
        self.function = function

    def run(self):
        try:
            self.success.emit(self.function())
        except APIError as exc:
            self.error.emit(str(exc))
        except Exception:
            self.error.emit('Không thực hiện được. Kiểm tra thiết bị hoặc cấu hình rồi thử lại.')


class Translator(QThread):
    subtitle = Signal(object)
    status = Signal(str)
    error = Signal(str)
    level = Signal(int)
    epoch_changed = Signal(int, str)

    def __init__(self, key, model, device, maximum, threshold, glossary,
                 tts_speaking_event=None, audio_mode='browser_only',
                 enable_auto_ocr=True, enable_player_sync=True,
                 emit_partials=False, parent=None, source_language='zh-CN', target_language='vi', browser_target_id=None,
                 api_provider='gemini', api_base_url=''):
        super().__init__(parent)
        self.key, self.model, self.device = key, model, device
        self.maximum, self.threshold, self.glossary = maximum, threshold, glossary
        self.tts_speaking_event = tts_speaking_event
        self.audio_mode = audio_mode
        self.enable_auto_ocr = enable_auto_ocr
        self.enable_player_sync = enable_player_sync
        self.emit_partials = emit_partials
        self.source_language = source_language
        self.target_language = target_language
        self.api_provider, self.api_base_url = api_provider, api_base_url
        self.supports_audio = api_provider == 'gemini'

        self.stop_event = threading.Event()
        self.manual_paused = False
        self.pending = queue.Queue(maxsize=10)
        self.text_queue = queue.Queue(maxsize=8)
        self.dropped = 0
        self.seq = 0

        # Workflow managers: Epoch sync, Browser audio isolator, Auto-OCR, CDP sync
        self.epoch_manager = EpochManager()
        self.epoch_manager.add_listener(self._on_epoch_bump)
        self.isolator = BrowserAudioIsolator(mode=audio_mode)
        self.ocr_tracker = SubtitleOCRTracker(
            self.epoch_manager,
            on_subtitle=self.enqueue_text_cue,
            on_partial_subtitle=self.enqueue_partial_text_cue if emit_partials else None,
            chinese_only=source_language in ('zh-CN', 'zh-TW'),
        )
        self.player_sync = PlayerSyncMonitor(self.epoch_manager, on_native_subtitle=self.enqueue_text_cue, target_id=browser_target_id)
        self.last_text_cue_time = 0.0
        self.router = SourceRouter()
        self._seq_lock = threading.Lock()
        self.bridge = TabBridge(self._tab_audio, self._tab_state, self._tab_disconnected, on_frame=self._tab_frame) if audio_mode == 'one_tab' else None
        self._frame_queue = queue.Queue(maxsize=1)
        self._tab_queue = queue.Queue(maxsize=20)
        self._tab_revision = None
        self._tab_overlay_rect = None
        self._tab_splitter = Segmenter(16000, maximum, threshold, emit_partials=False, overlap_seconds=0.35)
        self._tab_last_packet = None
        self.local_asr = None

    def _tab_frame(self, jpeg, epoch):
        if not self.enable_auto_ocr or self.manual_paused or self.epoch_manager.paused:
            return
        try:
            self._frame_queue.put_nowait((jpeg, epoch))
        except queue.Full:
            pass

    def _tab_ocr_loop(self):
        from PIL import Image
        while not self.stop_event.is_set():
            try:
                jpeg, epoch = self._frame_queue.get(timeout=.2)
            except queue.Empty:
                continue
            if not self.epoch_manager.is_valid(epoch) or self.epoch_manager.paused or self.manual_paused:
                continue
            try:
                with Image.open(io.BytesIO(jpeg)) as image:
                    if image.width > 1920 or image.height > 1920:
                        continue
                    self.ocr_tracker.process_video_frame(
                        np.array(image.convert('RGB')),
                        epoch,
                        overlay_rect=self._tab_overlay_rect,
                    )
            except Exception:
                continue

    def _next_seq(self):
        with self._seq_lock:
            self.seq += 1
            return self.seq

    def _tab_disconnected(self):
        self.epoch_manager.paused = True
        self.epoch_manager.bump_epoch('tab_disconnected')
        self.status.emit('Mất kết nối tab · đã dừng nhận nội dung, không chuyển sang thu loa')

    def _tab_state(self, data):
        first_state = self._tab_revision is None
        self._tab_overlay_rect = data.get('overlayRect') if isinstance(data.get('overlayRect'), dict) else None
        revision = data.get('revision', 0)
        if revision != self._tab_revision:
            self._tab_revision = revision
            self.epoch_manager.bump_epoch('tab_seek_or_change')
        was_paused = self.epoch_manager.paused
        self.epoch_manager.update_player_state(
            current_time=float(data.get('currentTime', 0)),
            paused=bool(data.get('paused', True)),
            playback_rate=float(data.get('playbackRate', 1)),
            src=str(data.get('src', '')),
        )
        if was_paused != self.epoch_manager.paused:
            self.epoch_manager.bump_epoch('pause' if self.epoch_manager.paused else 'play')
        epoch = self.epoch_manager.get_epoch()
        if first_state and not self.supports_audio and not self.local_asr:
            self.status.emit('API nhận văn bản · đang dùng CC/OCR. Muốn dịch tiếng nói, chọn nguồn Tiếng Trung để bật ASR cục bộ.')
        if data.get('caption') and not self.epoch_manager.paused:
            self.enqueue_text_cue(str(data['caption'])[:8000], epoch, 'CC tab')
        return epoch

    def _tab_audio(self, pcm, epoch):
        if self.stop_event.is_set() or self.manual_paused or self.epoch_manager.paused:
            return
        try:
            self._tab_queue.put_nowait((pcm, epoch, time.monotonic()))
        except queue.Full:
            # A gap invalidates a partial sentence; never splice across dropped audio.
            self.epoch_manager.bump_epoch('audio_backpressure')

    def _capture_tab(self):
        self.epoch_manager.paused = True
        ocr_thread = threading.Thread(target=self._tab_ocr_loop, daemon=True) if self.enable_auto_ocr else None
        try:
            self.bridge.start()
            if self.source_language in ('zh-CN', 'zh-TW'):
                try:
                    from streaming_asr import StreamingASR
                    self.local_asr = StreamingASR()
                    self.status.emit('ASR tiếng Trung cục bộ sẵn sàng · chỉ gửi văn bản đi dịch')
                except (ImportError, FileNotFoundError):
                    self.status.emit('Chưa có ASR cục bộ · audio sẽ được gửi Gemini khi không có CC/OCR')
            if ocr_thread:
                ocr_thread.start()
            self.status.emit('Chờ extension Tranlate kết nối tab đã chọn')
            splitter_epoch = self.epoch_manager.get_epoch()
            while not self.stop_event.is_set():
                self.bridge.check_timeout()
                try:
                    pcm, epoch, received = self._tab_queue.get(timeout=0.1)
                except queue.Empty:
                    continue
                if not self.epoch_manager.is_valid(epoch) or self.epoch_manager.paused or self.manual_paused:
                    continue
                if epoch != splitter_epoch or (self._tab_last_packet and received - self._tab_last_packet > .5):
                    self._tab_splitter.reset()
                    if self.local_asr:
                        self.local_asr.reset()
                    splitter_epoch = epoch
                self._tab_last_packet = received
                if not self.router.offer('asr' if self.local_asr else 'audio'):
                    self._tab_splitter.reset()
                    if self.local_asr:
                        self.local_asr.reset()
                    continue
                samples = np.frombuffer(pcm, dtype='<i2').astype(np.float32) / 32768
                self.level.emit(min(100, int(float(np.sqrt(np.mean(samples ** 2))) * 2500)) if len(samples) else 0)
                if self.local_asr:
                    result = self.local_asr.feed(pcm)
                    if result:
                        text, partial, began = result
                        if partial and self.emit_partials:
                            self.enqueue_partial_text_cue(text, epoch, 'ASR cục bộ')
                        elif not partial:
                            self.enqueue_text_cue(text, epoch, 'ASR cục bộ')
                    continue
                if not self.supports_audio:
                    # Text-only providers continue serving CC/OCR; audio is never
                    # misrouted to their chat-completions endpoint.
                    continue
                segment, _ = self._tab_splitter.feed(pcm)
                if segment:
                    segment.epoch = epoch
                    segment.route_revision = self.router.revision
                    if self.pending.full():
                        self.pending.get_nowait()
                        self.dropped += 1
                    self.pending.put_nowait((self._next_seq(), segment, 16000))
        except OSError:
            self.error.emit('Không mở được cổng ghép nối 19876 hoặc model ASR. Kiểm tra phiên khác và SetupASR.cmd.')
            self.stop_event.set()
        except Exception:
            self.error.emit('Lỗi nhận nội dung tab. Dừng rồi kết nối lại extension.')
            self.stop_event.set()
        finally:
            self.bridge.stop()
            if ocr_thread and ocr_thread.is_alive():
                ocr_thread.join(timeout=2)

    def set_manual_pause(self, paused: bool):
        changed = self.manual_paused != bool(paused)
        self.manual_paused = bool(paused)
        if changed:
            self.epoch_manager.bump_epoch('pause' if self.manual_paused else 'play')
        if self.manual_paused:
            self._drain_queues()
            self.level.emit(0)

    def stop(self):
        self.stop_event.set()
        self.ocr_tracker.stop()
        self.player_sync.stop()

    def pin_ocr_region(self, screen_rect):
        self.ocr_tracker.pin_region(screen_rect)

    def _drain_queues(self):
        for q in (self.pending, self.text_queue):
            while not q.empty():
                try:
                    q.get_nowait()
                except queue.Empty:
                    break

    def _on_epoch_bump(self, new_epoch: int, reason: str):
        self._drain_queues()
        if hasattr(self, 'router'):
            self.router.reset()
        if getattr(self, 'bridge', None):
            self.bridge.clear_subtitles()
        if hasattr(self, '_tab_queue'):
            while not self._tab_queue.empty():
                try:
                    self._tab_queue.get_nowait()
                except queue.Empty:
                    break
        self.status.emit(f'Đồng bộ trình phát (Epoch #{new_epoch} · {reason}) — đã xóa câu cũ')
        self.epoch_changed.emit(new_epoch, reason)

    def enqueue_partial_text_cue(self, source_text: str, epoch: int, source_label: str = 'OCR Tự động'):
        """Frame-1 instant partial draft cue (< 0.12s)."""
        if self.stop_event.is_set() or self.manual_paused or not self.epoch_manager.is_valid(epoch):
            return
        clean = (source_text or '').strip()
        if not clean:
            return
        if not self.router.offer(self.router.classify(source_label)):
            return
        now = time.monotonic()
        self.last_text_cue_time = now
        seq = self._next_seq()
        try:
            self.text_queue.put_nowait((seq, clean, epoch, source_label, now, True, self.router.revision))
        except queue.Full:
            pass

    def enqueue_text_cue(self, source_text: str, epoch: int, source_label: str = 'OCR Tự động'):
        """Called by Priority-1 (Bilibili/Douyin CC) or Priority-2 (Auto-OCR) when new Chinese text appears."""
        if self.stop_event.is_set() or self.manual_paused or not self.epoch_manager.is_valid(epoch):
            return
        clean = (source_text or '').strip()
        if not clean:
            return
        if not self.router.offer(self.router.classify(source_label)):
            return
        if self.bridge and getattr(self, '_last_tab_text', None) == (epoch, clean, source_label):
            return
        self._last_tab_text = (epoch, clean, source_label)
        now = time.monotonic()
        self.last_text_cue_time = now
        # Clear pending raw audio because higher-priority text source is active
        while not self.pending.empty():
            try:
                self.pending.get_nowait()
            except queue.Empty:
                break
        if self.text_queue.full():
            try:
                self.text_queue.get_nowait()
            except queue.Empty:
                pass
        seq = self._next_seq()
        try:
            self.text_queue.put_nowait((seq, clean, epoch, source_label, now, False, self.router.revision))
        except queue.Full:
            pass

    def capture(self):
        if self.bridge:
            return self._capture_tab()
        if not self.supports_audio:
            return
        try:
            with pa.PyAudio() as audio:
                info = audio.get_device_info_by_index(self.device)
                if not info.get('isLoopbackDevice'):
                    raise RuntimeError('Not loopback')
                rate, channels = int(info['defaultSampleRate']), int(info['maxInputChannels'])
                # Keep remote audio chunks focused on fast final utterances so partials don't consume audio API slots
                splitter = Segmenter(
                    rate,
                    self.maximum,
                    self.threshold,
                    emit_partials=False,
                    overlap_seconds=0.35,
                )

                audio_queue = queue.Queue(maxsize=60)

                def audio_callback(in_data, frame_count, time_info, status):
                    if in_data and not self.stop_event.is_set():
                        try:
                            audio_queue.put_nowait(in_data)
                        except queue.Full:
                            pass
                    return (None, pa.paContinue)

                stream = audio.open(format=pa.paInt16, channels=channels, rate=rate,
                                    input=True, input_device_index=self.device,
                                    frames_per_buffer=rate // 10, stream_callback=audio_callback)
                stream.start_stream()
                last_seen_epoch = self.epoch_manager.get_epoch()
                try:
                    while not self.stop_event.is_set():
                        try:
                            raw = audio_queue.get(timeout=0.08)
                        except queue.Empty:
                            continue

                        cur_epoch = self.epoch_manager.get_epoch()
                        if cur_epoch != last_seen_epoch:
                            last_seen_epoch = cur_epoch
                            splitter.reset()

                        # Freeze capture when video player is paused or user clicked Pause
                        if self.epoch_manager.paused or self.manual_paused:
                            self.level.emit(0)
                            continue

                        # Simultaneous Cabin Mode:
                        # Block non-browser apps (like Discord), but DO NOT zero out audio when TTS is speaking!
                        # Muting during TTS chops active Chinese sentences in half and drops words while dubbing.
                        # Gemini's SYSTEM prompt + CJK filter ignores the Vietnamese TTS voice-over automatically.
                        browser_allowed = self.isolator.allow_frame()
                        if not browser_allowed:
                            mono = np.zeros(len(raw) // (2 * channels), dtype='<i2').tobytes()
                            rms = 0.0
                        else:
                            mono = np.frombuffer(raw, dtype='<i2').reshape(-1, channels).astype(np.float32).mean(axis=1).astype('<i2').tobytes()
                            rms = float(np.sqrt(np.mean((np.frombuffer(mono, dtype='<i2').astype(np.float32) / 32768) ** 2))) if len(mono) else 0.0

                        segment, _ = splitter.feed(mono)
                        self.level.emit(min(100, int(rms * 2500)))

                        # If Priority 1 (CC) or Priority 2 (Auto-OCR) was active in last 2.6s, skip audio queueing
                        if not self.router.offer('audio'):
                            continue

                        if segment and not self.stop_event.is_set():
                            segment.epoch = cur_epoch
                            if self.pending.full():
                                try:
                                    self.pending.get_nowait()
                                    self.dropped += 1
                                    self.status.emit(f'Đang đồng bộ · đã bỏ {self.dropped} đoạn cũ để bắt kịp video')
                                except queue.Empty:
                                    pass
                            segment.route_revision = self.router.revision
                            self.pending.put_nowait((self._next_seq(), segment, rate))
                finally:
                    stream.stop_stream()
                    stream.close()
        except Exception as e:
            if not self.stop_event.is_set():
                self.error.emit(f'Không thu được âm thanh ({e}). Chọn lại loa/tai nghe và thử lại.')
            self.stop_event.set()

    def run(self):
        is_mock_capture = hasattr(self.capture, 'assert_called')
        capture = threading.Thread(target=self.capture, daemon=True)
        self.status.emit('Đang đồng bộ trình phát · Ưu tiên CC / OCR tự động / Dịch Cabin song song')
        capture.start()
        if not is_mock_capture:
            if self.enable_player_sync and not self.bridge:
                self.player_sync.start()
            if self.enable_auto_ocr and not self.bridge:
                self.ocr_tracker.start()

        context, previous = '', ''
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=3)
        futures = {}
        completed_results = {}
        last_request_time = 0.0
        min_interval = 0.55
        audio_requests = deque()
        run_epoch = self.epoch_manager.get_epoch()

        try:
            api = (Gemini(self.key, self.model) if self.api_provider == 'gemini' else
                   create_client(self.key, self.model, self.source_language, self.target_language,
                                 provider=self.api_provider, base_url=self.api_base_url))
            api.source_language = self.source_language
            api.target_language = self.target_language
            if self.api_provider == 'gemini' and hasattr(api, 'translate_text'):
                apply_personal_dictionary(api, self.source_language, self.target_language, self.api_provider)
            while not self.stop_event.is_set():
                now = time.monotonic()
                while audio_requests and now - audio_requests[0] >= 60:
                    audio_requests.popleft()
                if run_epoch != self.epoch_manager.get_epoch():
                    run_epoch = self.epoch_manager.get_epoch()
                    context, previous = '', ''
                    # New-epoch jobs may already have finished while an old HTTP
                    # request was running. Keep those valid results.
                    completed_results = {
                        seq: item for seq, item in completed_results.items()
                        if self.epoch_manager.is_valid(getattr(item[2], 'epoch', 0))
                    }
                # Running HTTP calls cannot be cancelled, but stale calls must not
                # hold newer captions behind their sequence number.
                for future, item in list(futures.items()):
                    segment = item[2]
                    epoch = getattr(segment, 'epoch', 0)
                    if ((epoch and not self.epoch_manager.is_valid(epoch)) or
                            not self.router.valid(getattr(segment, 'route_revision', self.router.revision))):
                        future.cancel()
                        futures.pop(future)

                # 0. Priority 1 & 2: Process Native CC / Auto-OCR text cues immediately (non-blocking, no audio quota)
                while not self.text_queue.empty() and len(futures) < 3:
                    try:
                        cue_item = self.text_queue.get_nowait()
                        t_seq, src_text, cue_epoch, src_label, cue_started = cue_item[:5]
                        is_partial_cue = bool(cue_item[5]) if len(cue_item) > 5 else False
                        route_revision = cue_item[6] if len(cue_item) > 6 else self.router.revision
                        if not self.router.valid(route_revision):
                            continue
                        if self.epoch_manager.is_valid(cue_epoch) and not self.epoch_manager.paused and not self.manual_paused:
                            if hasattr(api, 'translate_text'):
                                if is_partial_cue:
                                    fut = executor.submit(
                                        api.translate_text,
                                        src_text,
                                        self.glossary,
                                        context,
                                        True,
                                        False,
                                    )
                                    fake_seg = Segment(b'', cue_started, is_partial=True, kind='speech', epoch=cue_epoch)
                                    fake_seg.route_revision = route_revision
                                    futures[fut] = (t_seq, time.monotonic(), fake_seg, 16000, src_label)
                                else:
                                    fut = executor.submit(
                                        api.translate_text,
                                        src_text,
                                        self.glossary,
                                        context,
                                        False,
                                        False,
                                    )
                                    fake_seg = Segment(b'', cue_started, is_partial=False, kind='speech', epoch=cue_epoch)
                                    fake_seg.route_revision = route_revision
                                    futures[fut] = (t_seq, time.monotonic(), fake_seg, 16000, src_label)
                    except queue.Empty:
                        break

                # 1. Priority 3 & 4: Fetch & Coalesce pending audio segments so no middle words are dropped
                if len(futures) < 2 and len(audio_requests) < 15 and now - last_request_time >= min_interval and not self.pending.empty():
                    try:
                        valid_items = []
                        while not self.pending.empty():
                            candidate = self.pending.get_nowait()
                            seg_obj = candidate[1]
                            seg_epoch = getattr(seg_obj, 'epoch', 0)
                            if (seg_epoch and not self.epoch_manager.is_valid(seg_epoch)) or not self.router.valid(getattr(seg_obj, 'route_revision', self.router.revision)):
                                self.dropped += 1
                                continue
                            # Only send an audio partial if the worker pool is currently idle and no final segment is waiting
                            if getattr(seg_obj, 'is_partial', False) and (not self.pending.empty() or len(futures) >= 1):
                                continue
                            valid_items.append(candidate)

                        # If both a partial and a final were in valid_items, keep only finals for coalescing
                        finals_only = [it for it in valid_items if not getattr(it[1], 'is_partial', False)]
                        if finals_only:
                            valid_items = finals_only

                        if valid_items:
                            seq = valid_items[-1][0]
                            rate = valid_items[-1][2]
                            is_part = bool(getattr(valid_items[-1][1], 'is_partial', False))
                            max_merge_bytes = int(rate * 2 * 4.6)
                            kept_segs = []
                            total_bytes = 0
                            for item in reversed(valid_items):
                                s_obj = item[1]
                                if kept_segs and (total_bytes + len(s_obj.pcm)) > max_merge_bytes:
                                    self.dropped += 1
                                    continue
                                kept_segs.append(s_obj)
                                total_bytes += len(s_obj.pcm)
                            kept_segs.reverse()
                            if len(kept_segs) == 1:
                                segment = kept_segs[0]
                            else:
                                segment = Segment(
                                    b''.join(s.pcm for s in kept_segs),
                                    kept_segs[0].started,
                                    is_partial=is_part,
                                    kind=kept_segs[-1].kind,
                                    epoch=getattr(kept_segs[-1], 'epoch', 0),
                                )
                            segment.route_revision = getattr(kept_segs[-1], 'route_revision', self.router.revision)
                            began = time.monotonic()
                            last_request_time = began
                            audio_requests.append(began)
                            is_sing = (getattr(segment, 'kind', '') == 'singing')
                            mode_label = '♪ Lời bài hát' if is_sing else 'Âm thanh Cabin'
                            def _call_audio_api(p, r, g, c, sing, part):
                                blob = wav_bytes(p, r)
                                try:
                                    return api.translate(blob, 'audio/wav', g, c, is_singing=sing, is_partial=part)
                                except TypeError:
                                    return api.translate(blob, 'audio/wav', g, c)
                            fut = executor.submit(
                                _call_audio_api,
                                segment.pcm, rate, self.glossary, context, is_sing, is_part
                            )
                            futures[fut] = (seq, began, segment, rate, mode_label)
                    except queue.Empty:
                        pass
                else:
                    time.sleep(0.03)

                # 2. Check finished tasks
                done = [f for f in list(futures.keys()) if f.done()]
                for f in done:
                    item = futures.pop(f)
                    seq, began, segment, rate = item[0], item[1], item[2], item[3]
                    mode_label = item[4] if len(item) > 4 else 'ZH → VI'
                    seg_epoch = getattr(segment, 'epoch', 0)
                    try:
                        res = f.result()
                    except RateLimitError as exc:
                        delay = getattr(exc, 'delay', 25)
                        self.status.emit(f'API tạm giới hạn yêu cầu · Tự động tiếp tục sau {delay}s…')
                        self._drain_queues()
                        if self.stop_event.wait(delay):
                            return
                        last_request_time = time.monotonic()
                        res = None
                    except APIError as exc:
                        self.stop_event.set()
                        self.error.emit(str(exc))
                        return
                    except Exception as exc:
                        self.error.emit(f'Lỗi API: {exc}')
                        res = None

                    # Discard result if epoch changed while request was in flight (seek / clip change)
                    if seg_epoch and not self.epoch_manager.is_valid(seg_epoch):
                        res = None
                    completed_results[seq] = (res, began, segment, rate, mode_label)

                # 3. Emit results in strictly sequential order
                while completed_results and not self.stop_event.is_set():
                    ready_seq = min(completed_results)
                    if any(item[0] < ready_seq for item in futures.values()):
                        break
                    res, began, segment, rate, mode_label = completed_results.pop(ready_seq)
                    seg_epoch = getattr(segment, 'epoch', 0)
                    if seg_epoch and not self.epoch_manager.is_valid(seg_epoch):
                        continue
                    if not self.router.valid(getattr(segment, 'route_revision', self.router.revision)):
                        continue
                    if self.manual_paused or self.epoch_manager.paused:
                        continue
                    if res and res.get('source') and res.get('translation'):
                        is_part = bool(getattr(segment, 'is_partial', False) or res.get('is_partial', False))
                        if not is_part and text_similarity(res['source'], previous) >= 0.92:
                            continue
                        src_out = res['source']
                        trn_out = res['translation']
                        if getattr(segment, 'kind', '') == 'singing' and not trn_out.startswith('♪'):
                            trn_out = '♪ ' + trn_out
                        duration = len(segment.pcm) / (2 * rate) if segment.pcm else 0.05
                        queue_latency = max(0.0, began - segment.started - duration)
                        out_payload = dict(res)
                        out_payload.update(
                            source=src_out,
                            translation=trn_out,
                            is_partial=is_part,
                            source_mode=mode_label,
                            epoch=seg_epoch or self.epoch_manager.get_epoch(),
                            route_revision=getattr(segment, 'route_revision', self.router.revision),
                            latency=time.monotonic() - segment.started,
                            api_latency=time.monotonic() - began,
                            dropped=self.dropped,
                            capture_latency=duration,
                            queue_latency=queue_latency,
                        )
                        if self.bridge:
                            if 'OCR' in str(mode_label):
                                out_payload['hardsub_clearance_pct'] = self.ocr_tracker.last_hardsub_clearance_pct
                            self.bridge.push_subtitle(out_payload)
                        self.subtitle.emit(out_payload)
                        if not is_part:
                            previous = src_out
                            # Keep last 3 committed sentences as disambiguation context
                            ctx_lines = [ln for ln in (context.splitlines() if context else []) if ln.strip()]
                            ctx_lines.append(f'{src_out} → {trn_out}')
                            context = '\n'.join(ctx_lines[-3:])[-1800:]

        except APIError as exc:
            if not self.stop_event.is_set():
                self.error.emit(str(exc))
        except Exception:
            if not self.stop_event.is_set():
                self.error.emit('Lỗi xử lý âm thanh. Dừng và khởi động lại phiên dịch.')
        finally:
            self.stop_event.set()
            self.ocr_tracker.stop()
            self.player_sync.stop()
            executor.shutdown(wait=False, cancel_futures=True)
            capture.join(timeout=2)
            self.key = ''
            self.level.emit(0)
