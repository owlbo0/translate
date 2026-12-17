import unittest
from unittest.mock import Mock, patch

from core import Gemini, parse_result
from languages import translation_prompt
from lens import translate_lens_image
from ocr_tracker import filter_subtitle_boxes


def model_reply(source='Hello', translation='Bonjour', detected='en'):
    import json
    return {'candidates': [{'content': {'parts': [{'text': json.dumps({
        'source': source, 'translation': translation, 'detected_language': detected})}]}}]}


class LanguageTests(unittest.TestCase):
    def test_detection_is_preserved_when_parsing(self):
        self.assertEqual(parse_result('{"source":"Hello","translation":"Bonjour","detected_language":"en"}')['detected_language'], 'en')

    def test_audio_and_text_use_selected_languages(self):
        client = Gemini('fake', 'test-model', 'auto', 'fr')
        client._request = Mock(return_value=model_reply())
        for call in (lambda: client.translate(b'audio', 'audio/wav'),
                     lambda: client.translate_text('A different sentence', allow_fallback=False)):
            result = call()
            prompt = client._request.call_args.kwargs['json']['systemInstruction']['parts'][0]['text']
            self.assertIn('Target language: French', prompt)
            self.assertIn('automatically detected language', prompt)
            self.assertEqual(result['detected_language'], 'en')

    def test_fallback_uses_selected_pair_and_reports_detection(self):
        client = Gemini('', 'test-model', 'auto', 'ja')
        response = Mock(status_code=200)
        response.json.return_value = [[['こんにちは', 'Hello']], None, 'en']
        client.session.get = Mock(return_value=response)
        result = client.fallback_web_translate('Hello')
        url = client.session.get.call_args.args[0]
        self.assertIn('sl=auto&tl=ja', url)
        self.assertEqual(result['detected_language'], 'en')

    def test_cache_cannot_reuse_another_target_language(self):
        french = Gemini('fake', 'test-model', 'auto', 'fr')
        german = Gemini('fake', 'test-model', 'auto', 'de')
        french.cache.put('Hello', 'Bonjour')
        self.assertIsNone(german.cache.get('Hello'))

    def test_text_failover_does_not_mutate_shared_model(self):
        from core import APIError
        client = Gemini('fake', 'test-model', 'auto', 'fr')
        def request(method, path, **kwargs):
            self.assertEqual(client.model, 'test-model')
            if 'test-model:' in path:
                raise APIError('unavailable')
            return model_reply()
        client._request = Mock(side_effect=request)
        self.assertEqual(client.translate_text('Hello')['translation'], 'Bonjour')
        self.assertEqual(client.model, 'test-model')

    def test_lens_uses_selected_target_and_detects_original(self):
        with patch('lens.Gemini') as client:
            client.return_value.model = 'test-model'
            client.return_value._request.return_value = model_reply()
            result = translate_lens_image('fake', 'test-model', b'png', '', 'ko', 'fr')
            prompt = client.return_value._request.call_args.kwargs['json']['systemInstruction']['parts'][0]['text']
            self.assertIn('Source language: Korean', prompt)
            self.assertIn('Target language: French', prompt)
            self.assertEqual(result['detected_language'], 'en')

    def test_ocr_no_longer_discards_latin_subtitles_in_multilingual_mode(self):
        boxes = [[[[150, 410], [600, 410], [600, 450], [150, 450]], 'Hello world', 0.99]]
        text, _ = filter_subtitle_boxes(boxes, 800, 500, chinese_only=False)
        self.assertEqual(text, 'Hello world')


if __name__ == '__main__':
    unittest.main()
