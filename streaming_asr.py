"""Local streaming Mandarin ASR. Recognition emits text only; no API calls here."""
import json
import os
from pathlib import Path
import time

MODEL_PATH = Path(os.environ.get('TRANLATE_VOSK_MODEL', Path(__file__).parent / 'models' / 'vosk-model-small-cn-0.22'))


class StreamingASR:
    def __init__(self, model_path=MODEL_PATH, clock=time.monotonic):
        from vosk import KaldiRecognizer, Model, SetLogLevel
        if not Path(model_path).is_dir():
            raise FileNotFoundError('Chưa cài model Vosk tiếng Trung. Chạy SetupASR.cmd.')
        SetLogLevel(-1)
        self.model = Model(str(model_path))
        self.recognizer = KaldiRecognizer(self.model, 16000)
        self.clock = clock
        self.last_partial = ''
        self.last_partial_at = 0.0
        self.started = None

    def reset(self):
        self.recognizer.Reset()
        self.last_partial = ''
        self.last_partial_at = 0.0
        self.started = None

    def feed(self, pcm):
        now = self.clock()
        if self.started is None:
            self.started = now
        if self.recognizer.AcceptWaveform(pcm):
            text = json.loads(self.recognizer.Result()).get('text', '').strip()
            began = self.started
            self.started = None
            self.last_partial = ''
            return (text, False, began) if text else None
        text = json.loads(self.recognizer.PartialResult()).get('partial', '').strip()
        if len(text) >= 4 and text != self.last_partial and now - self.last_partial_at >= .8:
            self.last_partial, self.last_partial_at = text, now
            return text, True, self.started
        return None
