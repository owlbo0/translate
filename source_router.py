"""One active text source; leases expire when a better source stops producing text."""
import threading
import time


class SourceRouter:
    PRIORITY = {'cc': 0, 'ocr': 1, 'asr': 2, 'audio': 3}

    def __init__(self, lease=2.6, clock=time.monotonic):
        self.lease, self.clock = lease, clock
        self._lock = threading.RLock()
        self.reset()

    def reset(self):
        with self._lock:
            self.active = None
            self.last_seen = {}
            self.revision = getattr(self, 'revision', 0) + 1

    @staticmethod
    def classify(label):
        value = label.lower()
        return 'ocr' if 'ocr' in value else 'asr' if 'asr' in value else 'cc'

    def offer(self, source):
        with self._lock:
            now = self.clock()
            self.last_seen[source] = now
            live = [s for s, stamp in self.last_seen.items() if now - stamp < self.lease]
            winner = min(live, key=self.PRIORITY.__getitem__)
            if winner != self.active:
                self.active = winner
                self.revision += 1
            return source == winner

    def valid(self, revision):
        with self._lock:
            return revision == self.revision
