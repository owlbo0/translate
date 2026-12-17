"""Authenticated, loopback-only receiver for a single explicitly captured browser tab."""
import hmac
import json
import math
import secrets
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class TabBridge:
    def __init__(self, on_audio, on_state, on_disconnect, port=19876, on_frame=None):
        self.on_audio, self.on_state = on_audio, on_state
        self.on_disconnect = on_disconnect
        self.on_frame = on_frame
        self.port, self.token = port, secrets.token_urlsafe(24)
        self.capture_id = None
        self.epoch = 0
        self.revision = -1
        self.last_seen = 0.0
        self.last_audio_seq = -1
        self._sub_seq = 0
        self._subtitles = deque(maxlen=24)
        self._lock = threading.RLock()
        self.server = None
        self.thread = None

    def push_subtitle(self, payload):
        with self._lock:
            self._sub_seq += 1
            self._subtitles.append({
                'seq': self._sub_seq,
                'epoch': int(payload.get('epoch', self.epoch)),
                'source': str(payload.get('source', '')),
                'translation': str(payload.get('translation', '')),
                'isPartial': bool(payload.get('is_partial', False)),
                'sourceMode': str(payload.get('source_mode', '')),
                'duration': float(payload.get('capture_latency', 2.4) or 2.4),
                'hardsubClearancePct': float(payload.get('hardsub_clearance_pct', 0.0) or 0.0),
            })
            return self._sub_seq

    def clear_subtitles(self):
        with self._lock:
            self._subtitles.clear()

    def dispatch(self, path, body, headers):
        if path == '/health':
            with self._lock:
                return 200, {'ok': True, 'port': self.port, 'busy': bool(self.capture_id)}
        if path == '/pair':
            origin = str(headers.get('Origin', ''))
            if headers.get('X-Tranlate-Client') != 'extension' or not origin.startswith('chrome-extension://'):
                return 403, {'error': 'Chỉ chấp nhận kết nối từ tiện ích mở rộng Tranlate'}
            with self._lock:
                self.check_timeout()
                if self.capture_id:
                    return 409, {'error': 'Một tab khác đang kết nối; hãy dừng tab đó trước'}
                return 200, {'token': self.token, 'port': self.port}
        if path == '/ocr-image':
            origin = str(headers.get('Origin', ''))
            has_ext_header = (
                headers.get('X-Tranlate-Client') == 'extension'
                and (not origin or origin.startswith('chrome-extension://'))
            )
            has_bearer = hmac.compare_digest(headers.get('Authorization', ''), 'Bearer ' + self.token)
            if not (has_ext_header or has_bearer):
                return 403, {'error': 'Chỉ chấp nhận yêu cầu OCR từ tiện ích mở rộng Tranlate'}
            try:
                from providers import fetch_and_extract_image_blocks
                req = json.loads(body or b'{}')
                blocks = fetch_and_extract_image_blocks(
                    image_base64=req.get('imageBase64', ''),
                    image_url=req.get('imageUrl', ''),
                    referer=req.get('pageUrl', ''),
                )
                return 200, {'ok': True, 'blocks': blocks}
            except Exception as exc:
                return 400, {'ok': False, 'error': str(exc)}
        if not hmac.compare_digest(headers.get('Authorization', ''), 'Bearer ' + self.token):
            return 401, {'error': 'Sai mã ghép nối'}
        with self._lock:
            if path in ('/audio', '/frame'):
                if (headers.get('X-Capture-Id') != self.capture_id or not self.capture_id
                        or headers.get('X-Epoch') != str(self.epoch)
                        or headers.get('X-Revision') != str(self.revision)):
                    return 409, {'error': 'stale audio'}
                if path == '/frame':
                    if self.on_frame:
                        self.on_frame(body, self.epoch)
                    return 200, {}
                seq = int(headers.get('X-Sequence', '-1'))
                if seq <= self.last_audio_seq or len(body) % 2 or len(body) > 16000:
                    return 400, {'error': 'invalid PCM packet'}
                self.last_audio_seq = seq
                self.on_audio(body, self.epoch)
                return 200, {'epoch': self.epoch}
            data = json.loads(body or b'{}')
            capture_id = str(data.get('captureId', ''))
            if path == '/connect':
                if not capture_id or len(capture_id) > 100:
                    return 400, {'error': 'invalid capture'}
                if self.capture_id and capture_id != self.capture_id:
                    return 409, {'error': 'Một tab khác đang kết nối; hãy dừng tab đó trước'}
                self.capture_id = capture_id
                self.last_seen = time.monotonic()
                return 200, {'epoch': self.epoch, 'subSeq': self._sub_seq}
            if capture_id != self.capture_id or not capture_id:
                return 409, {'error': 'capture not connected'}
            if path == '/disconnect':
                self.capture_id = None
                self.revision = -1
                self._subtitles.clear()
                self.on_disconnect()
                return 200, {}
            if path != '/state':
                return 404, {}
            revision = int(data.get('revision', 0))
            if revision < self.revision:
                return 409, {'error': 'stale state'}
            current = float(data.get('currentTime', 0))
            speed = float(data.get('playbackRate', 1))
            if not math.isfinite(current) or not math.isfinite(speed) or speed <= 0:
                return 400, {'error': 'invalid player clock'}
            if revision != self.revision:
                self.last_audio_seq = -1
                self._subtitles.clear()
            self.last_seen = time.monotonic()
            self.revision = revision
            self.epoch = self.on_state(data)
            last_sub_seq = int(data.get('lastSubSeq', 0) or 0)
            fresh_subs = [
                item for item in self._subtitles
                if item['seq'] > last_sub_seq and item['epoch'] == self.epoch
            ]
            return 200, {
                'epoch': self.epoch,
                'revision': revision,
                'subSeq': self._sub_seq,
                'subtitles': fresh_subs,
            }

    def check_timeout(self):
        with self._lock:
            if self.capture_id and time.monotonic() - self.last_seen > 3:
                self.capture_id = None
                self.revision = -1
                self.on_disconnect()

    def start(self):
        bridge = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.connection.settimeout(2)
                if self.path == '/health':
                    status, value = bridge.dispatch('/health', b'', self.headers)
                else:
                    status, value = 404, {}
                payload = json.dumps(value).encode()
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_POST(self):
                self.connection.settimeout(15 if self.path == '/ocr-image' else 2)
                try:
                    length = int(self.headers.get('Content-Length', '0'))
                    max_len = 8388608 if self.path == '/ocr-image' else 524288
                    if length < 0 or length > max_len:
                        self.send_error(413)
                        return
                    status, value = bridge.dispatch(self.path, self.rfile.read(length), self.headers)
                except (ValueError, TypeError, KeyError, json.JSONDecodeError):
                    status, value = 400, {'error': 'invalid request'}
                payload = json.dumps(value).encode()
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.server = ThreadingHTTPServer(('127.0.0.1', self.port), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.server = None
        if self.thread:
            self.thread.join(timeout=2)
