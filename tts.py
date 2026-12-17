import asyncio
import os
import queue
import tempfile
import threading
import time
from PySide6.QtCore import QObject, QUrl, Signal, Slot
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
import edge_tts


class TTSPlayer(QObject):
    """Synthesize the next line while playing and skip expired or invalidated audio."""
    speaking_changed = Signal(bool)
    ready_to_play = Signal()

    VOICES = {
        'Hoài My (Nữ Cabin truyền cảm)': 'vi-VN-HoaiMyNeural',
        'Nam Minh (Nam Cabin phát thanh)': 'vi-VN-NamMinhNeural',
    }

    def __init__(self, voice='vi-VN-HoaiMyNeural', rate='+15%', parent=None):
        super().__init__(parent)
        self.voice = voice
        self.rate = rate
        self.enabled = False
        self.is_speaking_event = threading.Event()
        self.text_queue = queue.Queue()
        self.audio_queue = queue.Queue()
        self.stop_event = threading.Event()
        self.current_file = None
        self.last_spoken_text = ''
        self.generation = 0

        # Qt Media Player setup
        self.player = QMediaPlayer(self)
        self.audio = QAudioOutput(self)
        self.player.setAudioOutput(self.audio)
        # Slightly balanced volume (0.85) so original video ambiance remains audible in Cabin mode
        self.audio.setVolume(0.85)

        self.ready_to_play.connect(self._try_play_next)
        self.player.playbackStateChanged.connect(self._on_playback_state_changed)

        # Background worker thread for non-blocking edge-tts synthesis
        self.worker_thread = threading.Thread(target=self._synthesis_loop, daemon=True)
        self.worker_thread.start()

    def set_enabled(self, enabled: bool):
        self.enabled = enabled
        if not enabled:
            self.stop()

    def set_voice(self, voice_key: str):
        self.voice = self.VOICES.get(voice_key, voice_key)

    def set_rate(self, rate_str: str):
        self.rate = rate_str

    def speak(self, text: str):
        if not self.enabled or not text or not text.strip():
            return
        clean = text.strip()
        # Avoid repeating identical consecutive lines
        if clean == self.last_spoken_text:
            return
        self.last_spoken_text = clean

        # Bound pending work when subtitles arrive faster than synthesis.
        while self.text_queue.qsize() > 5:
            try:
                self.text_queue.get_nowait()
            except queue.Empty:
                break
        self.text_queue.put((self.generation, time.monotonic() + 4.0, clean))

    def stop(self):
        self.generation += 1
        self.last_spoken_text = ''
        while not self.text_queue.empty():
            try:
                self.text_queue.get_nowait()
            except queue.Empty:
                break
        while not self.audio_queue.empty():
            try:
                _, _, f = self.audio_queue.get_nowait()
                self._remove_file(f)
            except queue.Empty:
                break
        self.player.stop()
        self.player.setSource(QUrl())
        self._set_speaking(False)

    def _set_speaking(self, speaking: bool):
        if speaking:
            self.is_speaking_event.set()
        else:
            self.is_speaking_event.clear()
        self.speaking_changed.emit(speaking)

    def _effective_rate(self, backlog_count: int) -> str:
        """
        Dynamically boost cabin speaking speed when multiple clauses are waiting
        so the interpreter naturally catches up with fast Douyin/Bilibili speakers without dropping words.
        """
        try:
            base_pct = int(str(self.rate).replace('%', '').replace('+', '').strip() or '15')
        except ValueError:
            base_pct = 15

        if backlog_count >= 2 or self.audio_queue.qsize() >= 1:
            boosted = min(38, max(base_pct + 12, 28))
            return f'+{boosted}%'
        return f'+{max(0, base_pct)}%'

    def _synthesis_loop(self):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        while not self.stop_event.is_set():
            try:
                generation, deadline, first_text = self.text_queue.get(timeout=0.15)
            except queue.Empty:
                continue

            if not self.enabled or generation != self.generation or time.monotonic() >= deadline:
                continue

            eff_rate = self._effective_rate(self.text_queue.qsize() + 1)
            tmp_path = None

            try:
                with tempfile.NamedTemporaryFile(suffix='.mp3', delete=False) as f:
                    tmp_path = f.name

                async def synth():
                    comm = edge_tts.Communicate(first_text, self.voice, rate=eff_rate)
                    await comm.save(tmp_path)

                loop.run_until_complete(asyncio.wait_for(synth(), max(0, deadline - time.monotonic())))
                if (self.enabled and generation == self.generation and not self.stop_event.is_set()
                        and time.monotonic() < deadline and os.path.getsize(tmp_path) > 128):
                    # If audio_queue already has > 2 pre-synthesized files waiting, drop the oldest to stay real-time
                    while self.audio_queue.qsize() > 2:
                        try:
                            _, _, old_f = self.audio_queue.get_nowait()
                            self._remove_file(old_f)
                        except queue.Empty:
                            break
                    self.audio_queue.put((generation, deadline, tmp_path))
                    self.ready_to_play.emit()
                else:
                    self._remove_file(tmp_path)
            except Exception:
                self._remove_file(tmp_path)
        loop.close()

    @Slot()
    def _try_play_next(self):
        if not self.enabled:
            return
        # NEVER interrupt a sentence while QMediaPlayer is actively speaking!
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            return
        try:
            generation, deadline, next_file = self.audio_queue.get_nowait()
        except queue.Empty:
            self._set_speaking(False)
            return

        if generation != self.generation or time.monotonic() >= deadline or not os.path.exists(next_file):
            self._remove_file(next_file)
            self._try_play_next()
            return

        self.current_file = next_file
        self._set_speaking(True)
        self.player.setSource(QUrl.fromLocalFile(next_file))
        self.player.play()

    @Slot(object)
    def _on_playback_state_changed(self, state):
        if state == QMediaPlayer.PlaybackState.StoppedState:
            if self.current_file:
                finished_file = self.current_file
                self.current_file = None
                self.player.setSource(QUrl())
                self._remove_file(finished_file)
            # Immediately start the next pre-synthesized sentence if available
            if not self.audio_queue.empty() and self.enabled:
                self._try_play_next()
            else:
                self._set_speaking(False)

    def _remove_file(self, path):
        if path and os.path.exists(path):
            try:
                os.remove(path)
            except Exception:
                pass
