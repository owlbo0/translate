"""Transport test helper: no API key, no external translation requests."""
import json
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import numpy as np
from tab_bridge import TabBridge

audio = bytearray()
stats = {'states': 0, 'frames': 0, 'captions': [], 'revisions': [], 'paused': False}
def on_state(data):
    stats['states'] += 1
    stats['paused'] = bool(data.get('paused'))
    revision = data.get('revision')
    if not stats['revisions'] or stats['revisions'][-1] != revision:
        stats['revisions'].append(revision)
    caption = data.get('caption', '')
    if caption and caption not in stats['captions']:
        stats['captions'].append(caption)
    return len(stats['revisions'])
def on_audio(pcm, epoch):
    if len(audio) < 320000:
        audio.extend(pcm)
def on_frame(data, epoch):
    from PIL import Image
    import io
    with Image.open(io.BytesIO(data)) as image:
        stats['frame_size'] = image.size
    stats['frames'] += 1
bridge = TabBridge(on_audio, on_state, lambda: None, on_frame=on_frame)
bridge.start()
print(json.dumps({'port': bridge.port, 'token': bridge.token}), flush=True)
try:
    for line in sys.stdin:
        if line.strip() == 'stop':
            break
        samples = np.frombuffer(audio, dtype='<i2').astype(np.float32)
        result = dict(stats, samples=len(samples), rms=float(np.sqrt(np.mean(samples ** 2))) if len(samples) else 0)
        if len(samples) > 1600:
            spectrum = np.abs(np.fft.rfft(samples * np.hanning(len(samples))))
            freqs = np.fft.rfftfreq(len(samples), 1 / 16000)
            result['peak_hz'] = float(freqs[np.argmax(spectrum)])
            target = float(np.max(spectrum[np.abs(freqs - 440) < 10]))
            other = float(np.max(spectrum[np.abs(freqs - 1100) < 10]))
            result['other_to_target_ratio'] = other / max(target, 1)
        print(json.dumps(result), flush=True)
finally:
    bridge.stop()
