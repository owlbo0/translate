import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QMainWindow, QLabel

from core import APIError, RateLimitError
from providers import CompatibleAPI, create_client, credential_account, normalize_base_url, options_from_settings
from provider_dialog import ProviderDialog
from workers import Translator


def response(status=200, data=None, headers=None):
    r = Mock(status_code=status, headers=headers or {})
    r.json.return_value = data if data is not None else {}
    return r


@pytest.mark.parametrize('provider,endpoint,model', [
    ('openrouter', 'https://openrouter.ai/api/v1', 'vendor/model:free'),
    ('deepseek', 'https://api.deepseek.com', 'deepseek-flash'),
])
def test_provider_contract_and_cache(provider, endpoint, model):
    api = create_client('test-key', model, 'zh-CN', 'vi', provider, 'https://wrong.example')
    api.session = Mock()
    api.session.request.return_value = response(data={'choices': [{'message': {'content': json.dumps({
        'source': '不应替换原文', 'translation': 'Xin chào', 'detected_language': 'zh-CN'})}}]})
    assert api.translate_text('你好')['source'] == '你好'
    assert api.translate_text('你好')['translation'] == 'Xin chào'
    api.session.request.assert_called_once()
    args, kwargs = api.session.request.call_args
    assert args == ('POST', endpoint + '/chat/completions')
    assert kwargs['headers']['Authorization'] == 'Bearer test-key'
    assert kwargs['allow_redirects'] is False
    assert kwargs['json']['model'] == model
    assert 'response_format' not in kwargs['json']


def test_live_local_compatible_endpoint():
    seen = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_GET(self):
            seen.append((self.path, self.headers.get('Authorization')))
            data = json.dumps({'data': [{'id': 'local/model:free'}]}).encode()
            self.send_response(200); self.send_header('Content-Length', str(len(data))); self.end_headers(); self.wfile.write(data)
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            seen.append((self.path, payload))
            data = json.dumps({'choices': [{'message': {'content': '{"source":"hello","translation":"Xin chào"}'}}]}).encode()
            self.send_response(200); self.send_header('Content-Length', str(len(data))); self.end_headers(); self.wfile.write(data)
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
    try:
        api = CompatibleAPI('test-key', 'local/model:free', provider='custom', base_url=f'http://127.0.0.1:{server.server_port}/v1/chat/completions')
        assert api.models() == ['local/model:free']
        assert api.translate_text('hello')['translation'] == 'Xin chào'
        assert seen[0] == ('/v1/models', 'Bearer test-key')
        assert seen[1][0] == '/v1/chat/completions'
    finally:
        server.shutdown(); server.server_close(); thread.join(2)


@pytest.mark.parametrize('status,message', [(401, 'API key'), (402, 'số dư'), (404, 'model'), (503, 'quá tải')])
def test_provider_errors_are_actionable_without_leaking_key(status, message):
    api = CompatibleAPI('secret-test-key', 'model', provider='deepseek')
    api.session = Mock()
    api.session.request.return_value = response(status)
    with pytest.raises(APIError, match=message) as error:
        api.models()
    assert 'secret-test-key' not in str(error.value)


def test_rate_limit_and_no_hidden_cross_provider_fallback():
    api = CompatibleAPI('test', 'model', provider='openrouter')
    api.session = Mock()
    api.session.request.return_value = response(429, headers={'Retry-After': '7'})
    with pytest.raises(RateLimitError) as error:
        api.translate_text('hello')
    assert error.value.delay == 7
    api.session.request.assert_called_once()


def test_local_ocr_for_text_only_provider_and_no_audio_upload():
    api = CompatibleAPI('test', 'model', provider='deepseek')
    api.translate_text = Mock(return_value={'source': 'hello', 'translation': 'Xin chào'})
    with patch('providers.read_image_text', return_value='hello') as ocr:
        assert api.translate(b'png-test', 'image/png')['translation'] == 'Xin chào'
        ocr.assert_called_once_with(b'png-test')
    with pytest.raises(APIError, match='văn bản'):
        api.translate(b'audio-test', 'audio/wav')


def test_endpoint_validation_and_key_isolation():
    assert normalize_base_url('https://service.example/v1/chat/completions/') == 'https://service.example/v1'
    assert credential_account('gemini') == 'gemini'
    assert credential_account('custom', 'https://one.example/v1') != credential_account('custom', 'https://two.example/v1')
    for value in ['http://remote.example/v1', 'https://key@service.example/v1', 'https://service.example/v1?key=test']:
        with pytest.raises(APIError):
            normalize_base_url(value)


def test_dialog_preset_save_and_existing_gemini_migration(tmp_path):
    app = QApplication.instance() or QApplication([])
    owner = QMainWindow()
    owner.settings = QSettings(str(tmp_path / 'settings.ini'), QSettings.IniFormat)
    owner.settings.setValue('model', 'existing-gemini-model')
    owner.status = QLabel()
    owner.lens = None
    assert options_from_settings(owner.settings)['model'] == 'existing-gemini-model'
    store = {('Tranlate', 'gemini'): 'old-gemini-key'}
    vault = Mock()
    vault.get_password.side_effect = lambda service, account: store.get((service, account))
    vault.set_password.side_effect = lambda service, account, key: store.__setitem__((service, account), key)
    with patch('provider_dialog.WinVaultKeyring', return_value=vault):
        dialog = ProviderDialog(owner)
        assert dialog.key_input.text() == 'old-gemini-key'
        dialog.provider.setCurrentIndex(dialog.provider.findData('deepseek'))
        assert dialog.base_url.text() == 'https://api.deepseek.com'
        assert dialog.key_input.text() == ''
        dialog.key_input.setText('test-deepseek-key')
        dialog.save()
        assert options_from_settings(owner.settings)['provider'] == 'deepseek'
        assert store[('Tranlate', 'deepseek')] == 'test-deepseek-key'
        assert store[('Tranlate', 'gemini')] == 'old-gemini-key'
        owner.settings.sync()
        assert 'test-deepseek-key' not in (tmp_path / 'settings.ini').read_text()
        dialog.deleteLater()
    owner.deleteLater(); app.processEvents()


def test_text_provider_worker_does_not_capture_or_submit_system_audio():
    worker = Translator('test', 'model', None, 2, .003, '', api_provider='deepseek')
    with patch('workers.pa.PyAudio') as microphone:
        worker.capture()
    microphone.assert_not_called()
    assert not worker.supports_audio


def test_default_provider_models_and_daemon_audio_segment():
    from bridge_daemon import HeadlessBridgeService
    from core import Segment
    from providers import PROVIDERS

    assert PROVIDERS['gemini'][2] == 'gemini-2.5-flash'
    assert PROVIDERS['deepseek'][2] == 'deepseek-chat'

    svc = HeadlessBridgeService(port=0)
    svc._client = Mock()
    svc._client.translate.return_value = {'source': '你好', 'translation': 'Xin chào'}
    svc.bridge = Mock()
    ep = svc.epoch_manager.get_epoch()
    seg = Segment(pcm=b'\x00\x01' * 16000, started=1.0, is_partial=False, kind='speech', epoch=ep)
    svc._translate_audio_segment(seg, ep, svc.router.revision)
    svc.bridge.push_subtitle.assert_called_once()
    payload = svc.bridge.push_subtitle.call_args.args[0]
    assert payload['translation'] == 'Xin chào'
    assert payload['capture_latency'] >= 2.2
