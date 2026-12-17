import io
import unittest
import wave
from unittest.mock import Mock

import numpy as np
from core import APIError, Gemini, Segmenter, parse_result, wav_bytes


class CoreTests(unittest.TestCase):
    def test_silence_never_emits_audio(self):
        gate = Segmenter(16000)
        for _ in range(100):
            self.assertIsNone(gate.feed(bytes(3200))[0])

    def test_pause_finishes_utterance(self):
        gate = Segmenter(16000)
        voice = np.full(1600, 4000, dtype='<i2').tobytes()
        chunks = [gate.feed(voice)[0] for _ in range(5)]
        chunks += [gate.feed(bytes(3200))[0] for _ in range(5)]
        self.assertEqual(sum(x is not None for x in chunks), 1)

    def test_continuous_audio_is_bounded(self):
        gate = Segmenter(16000, maximum=2.8)
        voice = np.full(1600, 4000, dtype='<i2').tobytes()
        chunks = [gate.feed(voice)[0] for _ in range(30)]
        emitted = [x for x in chunks if x]
        self.assertEqual(len(emitted), 1)
        self.assertLessEqual(len(emitted[0].pcm), 16000 * 2 * 2.9)

    def test_wav_format(self):
        with wave.open(io.BytesIO(wav_bytes(bytes(3200), 16000))) as audio:
            self.assertEqual((audio.getnchannels(), audio.getsampwidth(), audio.getframerate()), (1, 2, 16000))
            self.assertEqual(audio.getnframes(), 1600)

    def test_invalid_translation_rejected(self):
        for text in ['[]', '{"source":123,"translation":"x"}', 'not json']:
            with self.assertRaises(APIError):
                parse_result(text)

    def test_quota_error_does_not_expose_response(self):
        client = Gemini('test-key', 'gemini-2.5-flash')
        client.session.request = Mock(return_value=Mock(status_code=429, text='secret'))
        with self.assertRaises(APIError) as result:
            client.translate(b'123', 'audio/wav')
        self.assertNotIn('secret', str(result.exception))
        self.assertEqual(client.session.request.call_count, 1)

    def test_translate_text_fails_fast_on_401_and_preserves_rate_limit(self):
        from core import RateLimitError
        client = Gemini('bad-key', 'gemini-2.5-flash')
        client.session.request = Mock(return_value=Mock(status_code=401, text='bad'))
        with self.assertRaises(APIError) as ctx:
            client.translate_text('你好', allow_fallback=False)
        self.assertIn('API key', str(ctx.exception))
        self.assertEqual(client.session.request.call_count, 1)

        client_rl = Gemini('key', 'gemini-2.5-flash')
        saved_cooldowns = dict(Gemini._cooldowns)
        Gemini._cooldowns.clear()
        try:
            client_rl.session.request = Mock(return_value=Mock(status_code=429, json=Mock(return_value={'error': {'message': 'rate limit'}})))
            with self.assertRaises(RateLimitError):
                client_rl.translate_text('你好', allow_fallback=False)
        finally:
            Gemini._cooldowns.clear()
            Gemini._cooldowns.update(saved_cooldowns)


if __name__ == '__main__':
    unittest.main()
