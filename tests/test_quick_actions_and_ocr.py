import io
import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image, ImageDraw, ImageFont
from PySide6.QtCore import QSettings
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication, QLabel, QMainWindow

from lens import render_translated_image
from provider_dialog import ProviderDialog
from providers import (
    CLIProvider,
    CompatibleAPI,
    create_client,
    extract_image_blocks,
    provider_requires_key,
)
from quick_actions import (
    CompareTranslateDialog,
    InPlaceImageDialog,
    SmartTranslateDialog,
    collect_compare_translators,
    is_single_word_query,
)


def _load_test_font(size):
    for candidate in ('C:/Windows/Fonts/arial.ttf', 'C:/Windows/Fonts/segoeui.ttf'):
        if Path(candidate).is_file():
            return ImageFont.truetype(candidate, size)
    return ImageFont.load_default()


def _make_png_bytes(pil_img):
    buf = io.BytesIO()
    pil_img.save(buf, format='PNG')
    return buf.getvalue()


def test_ocr_reads_small_crop_and_textured_outlined_text():
    # 1. Small low-res image that previously suffered without upscaling + padding
    small_img = Image.new('RGB', (220, 54), color=(245, 245, 245))
    draw = ImageDraw.Draw(small_img)
    draw.text((12, 14), 'Hello World 2026', fill=(20, 20, 20), font=_load_test_font(18))
    small_blocks = extract_image_blocks(_make_png_bytes(small_img))
    combined_small = ' '.join(b['text'] for b in small_blocks)
    assert 'Hello' in combined_small
    assert '2026' in combined_small

    # 2. Textured background with white text + dark outline (like manga/UI overlay)
    rng = np.random.default_rng(42)
    bg = np.clip(110 + rng.integers(-35, 36, size=(160, 420, 3)), 0, 255).astype(np.uint8)
    tex_img = Image.fromarray(bg, mode='RGB')
    draw_tex = ImageDraw.Draw(tex_img)
    font = _load_test_font(36)
    draw_tex.text((34, 52), 'TEST 150', fill=(255, 255, 255), font=font, stroke_width=4, stroke_fill=(15, 15, 15))
    tex_blocks = extract_image_blocks(_make_png_bytes(tex_img))
    assert tex_blocks
    combined_tex = ' '.join(b['text'] for b in tex_blocks)
    assert '150' in combined_tex
    assert any(b.get('isTextured') for b in tex_blocks)


def test_render_translated_image_inpaints_textured_bg_and_preserves_long_vietnamese():
    rng = np.random.default_rng(7)
    bg = np.clip(120 + rng.integers(-30, 31, size=(140, 360, 3)), 0, 255).astype(np.uint8)
    img = Image.fromarray(bg, mode='RGB')
    draw = ImageDraw.Draw(img)
    draw.text((24, 42), 'OLD TEXT', fill=(255, 255, 255), font=_load_test_font(30), stroke_width=3, stroke_fill=(10, 10, 10))
    blob = _make_png_bytes(img)

    blocks = [{
        'id': 'b0',
        'text': 'OLD TEXT',
        'translation': 'Bản dịch tiếng Việt có dấu đầy đủ và khá dài để kiểm tra không bị mất chữ',
        'x': 0.06,
        'y': 0.28,
        'w': 0.55,
        'h': 0.25,
        'isDarkBg': True,
        'bgColor': '#787878',
        'fgColor': '#ffffff',
        'isTextured': True,
    }]
    rendered = render_translated_image(blob, blocks)
    assert not rendered.isNull()
    assert rendered.size().width() == 360

    # Verify rendered pixels differ from original blob inside the block (new outlined text drawn)
    orig_qimg = QImage.fromData(blob).convertToFormat(QImage.Format_RGB888)
    orig_bytes = bytes(orig_qimg.constBits())
    ren_bytes = bytes(rendered.convertToFormat(QImage.Format_RGB888).constBits())
    assert orig_bytes != ren_bytes


def test_zero_key_ollama_and_cli_providers(tmp_path):
    assert provider_requires_key('gtx') is False
    assert provider_requires_key('ollama') is False
    assert provider_requires_key('opencode') is False
    assert provider_requires_key('pi_cli') is False
    assert provider_requires_key('claude_cli') is False
    assert provider_requires_key('codex_cli') is False
    assert provider_requires_key('custom', 'http://localhost:1234/v1') is False
    assert provider_requires_key('gemini') is True
    assert provider_requires_key('custom', 'https://api.example.com/v1') is True

    ollama = create_client('', 'qwen2.5:7b', 'en', 'vi', provider='ollama')
    assert isinstance(ollama, CompatibleAPI)
    ollama.session = Mock()
    ollama.session.request.return_value = Mock(
        status_code=200,
        json=Mock(return_value={'choices': [{'message': {'content': '{"source":"hello","translation":"xin chào"}'}}]}),
    )
    assert ollama.translate_text('hello')['translation'] == 'xin chào'

    cli = CLIProvider('opencode', 'opencode/deepseek-v4.1-flash-free', 'en', 'vi')
    with patch('providers._resolve_cli_executable', return_value='opencode.cmd'), \
         patch('providers.subprocess.run', return_value=Mock(returncode=0, stdout='{"source":"hello","translation":"chào bạn"}', stderr='')):
        assert cli.translate_text('hello')['translation'] == 'chào bạn'

    app = QApplication.instance() or QApplication([])
    owner = QMainWindow()
    owner.settings = QSettings(str(tmp_path / 'cli_settings.ini'), QSettings.IniFormat)
    owner.status = QLabel()
    owner.lens = None
    with patch('provider_dialog.WinVaultKeyring') as keyring_cls:
        keyring_cls.return_value.get_password.return_value = ''
        dlg = ProviderDialog(owner)
        dlg.provider.setCurrentIndex(dlg.provider.findData('gtx'))
        assert dlg.key_input.isHidden()
        dlg.provider.setCurrentIndex(dlg.provider.findData('opencode'))
        assert dlg.key_input.isHidden()
        dlg.deleteLater()
    owner.deleteLater()
    app.processEvents()


def test_quick_actions_word_detection_compare_and_image_dialog(tmp_path):
    assert is_single_word_query('resilient') is True
    assert is_single_word_query('你好') is True
    assert is_single_word_query('Hello world') is False
    assert is_single_word_query('你好，世界！') is False

    app = QApplication.instance() or QApplication([])
    owner = QMainWindow()
    owner.settings = QSettings(str(tmp_path / 'qa_settings.ini'), QSettings.IniFormat)
    owner.settings.setValue('api_provider', 'gtx')
    owner.source_language = Mock(currentData=Mock(return_value='en'))
    owner.target_language = Mock(currentData=Mock(return_value='vi'))
    owner.key = Mock(return_value='')
    owner.jobs = []

    with patch('quick_actions.available_cli_providers', return_value={'opencode': 'opencode.cmd'}):
        translators = collect_compare_translators(owner)
    labels = [name for name, _ in translators]
    assert any('Dịch nhanh miễn phí' in name for name in labels)
    assert any('OpenCode CLI' in name for name in labels)

    # SmartTranslateDialog opens cleanly in word mode
    smart = SmartTranslateDialog(owner, initial_text='', word_mode=True)
    assert smart.word_mode is True
    smart.deleteLater()

    # CompareTranslateDialog instantiates without errors
    cmp_dlg = CompareTranslateDialog(owner, initial_text='')
    cmp_dlg.deleteLater()

    # InPlaceImageDialog toggles view, saves PNG, and updates block
    img = Image.new('RGB', (200, 100), color=(240, 240, 240))
    blob = _make_png_bytes(img)
    blocks = [{
        'id': 'b0', 'text': 'Hi', 'translation': 'Chào',
        'x': 0.1, 'y': 0.2, 'w': 0.4, 'h': 0.3,
        'isDarkBg': False, 'bgColor': '#f0f0f0', 'fgColor': '#141414', 'isTextured': False,
    }]
    in_place = InPlaceImageDialog(owner, blob, blocks, 'en', 'vi')
    assert in_place.show_original is False
    in_place.toggle_view()
    assert in_place.show_original is True
    out_png = tmp_path / 'saved.png'
    assert in_place.translated_image.save(str(out_png), 'PNG')
    assert out_png.is_file() and out_png.stat().st_size > 100
    in_place.deleteLater()
    owner.deleteLater()
    app.processEvents()


def test_multiline_ocr_translation_never_drops_lines_and_gemini_uses_document_mode(tmp_path):
    from core import Gemini
    from quick_actions import translate_ocr_screenshot, translate_text_preserving_lines

    # 1. Gemini 2.5 uses thinkingBudget=0 (not thinkingLevel) and maxOutputTokens=2048 for multi-line text
    client = Gemini('test-key', 'gemini-2.5-flash', 'auto', 'vi')
    captured_bodies = []

    def fake_req(method, path, **kwargs):
        captured_bodies.append(kwargs['json'])
        return {
            'candidates': [{
                'content': {
                    'parts': [{
                        'text': '{"source":"Classification Data Training Guide\\n1mo","translation":"Hướng dẫn huấn luyện dữ liệu phân loại\\n1 tháng trước","detected_language":"en"}'
                    }]
                }
            }]
        }

    client._request = fake_req
    out = client.translate_text('Classification Data Training Guide\n1mo', allow_fallback=False)
    assert 'Hướng dẫn' in out['translation']
    assert '1 tháng trước' in out['translation']
    cfg = captured_bodies[0]['generationConfig']
    assert cfg['thinkingConfig'] == {'thinkingBudget': 0}
    assert cfg['maxOutputTokens'] == 2048

    # 2. If a provider returns fewer lines than supplied, translate_text_preserving_lines falls back to per-line translation
    partial_client = Mock()
    partial_client.translate_text.side_effect = [
        {'source': 'Classification Data Training Guide\n1mo', 'translation': '1 tháng trước'},
        {'source': 'Classification Data Training Guide', 'translation': 'Hướng dẫn huấn luyện dữ liệu phân loại'},
        {'source': '1mo', 'translation': '1 tháng trước'},
    ]
    full = translate_text_preserving_lines(partial_client, 'Classification Data Training Guide\n1mo')
    assert full.splitlines() == ['Hướng dẫn huấn luyện dữ liệu phân loại', '1 tháng trước']

    # 3. SmartTranslateDialog with image_blob renders OCR preview cleanly
    app = QApplication.instance() or QApplication([])
    owner = QMainWindow()
    owner.settings = QSettings(str(tmp_path / 'ocr_ui.ini'), QSettings.IniFormat)
    owner.settings.setValue('api_provider', 'gtx')
    owner.source_language = Mock(currentData=Mock(return_value='auto'))
    owner.target_language = Mock(currentData=Mock(return_value='vi'))
    owner.key = Mock(return_value='')
    owner.jobs = []

    img = Image.new('RGB', (280, 90), color=(25, 28, 40))
    draw = ImageDraw.Draw(img)
    draw.text((14, 14), 'Training Guide', fill=(240, 240, 240), font=_load_test_font(20))
    draw.text((14, 48), '1mo', fill=(200, 200, 200), font=_load_test_font(18))
    blob = _make_png_bytes(img)

    with patch('quick_actions.build_active_client') as mock_build:
        mock_cli = Mock()
        mock_cli.translate_text.side_effect = lambda txt, **kw: {'source': txt, 'translation': f'VI:{txt}'}
        mock_build.return_value = (mock_cli, 'Mock')
        res = translate_ocr_screenshot(owner, blob)
        assert 'VI:' in res['translation']
        assert len(res['translation'].splitlines()) >= 1

    dlg = SmartTranslateDialog(owner, initial_text='', word_mode=False, ocr_mode=True, image_blob=blob)
    assert not dlg.preview_lbl.pixmap().isNull()
    dlg.deleteLater()
    owner.deleteLater()
    app.processEvents()
