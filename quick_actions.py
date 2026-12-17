"""System-wide quick translation actions: Smart (Alt+V), Silent (Left Alt+Shift), Compare (Alt+P), OCR (Alt+Shift+S), In-Place Image (Alt+Shift+G)."""
import ctypes
from ctypes import wintypes
import re
import sys
import time
import unicodedata

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)
from keyring.backends.Windows import WinVaultKeyring

from languages import LANGUAGES
from lens import TranslationLens, render_translated_image, translate_lens_image
from personal_dictionary import remember
from providers import (
    CLI_PROVIDER_SPECS,
    PROVIDERS,
    available_cli_providers,
    create_client,
    credential_account,
    extract_image_blocks,
    options_from_settings,
    provider_requires_key,
    translate_word_card,
)


_CJK_CHAR_RE = re.compile(r'[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uac00-\ud7af]')
_SENTENCE_PUNCT_RE = re.compile(r'[。！？，、；：.!?,;:\n\r]')

DIALOG_STYLE = '''
QDialog { background:#11131b; color:#e8eaf2; font-family:"Segoe UI"; }
QFrame#panelCard { background:#171b28; border:1px solid #282e42; border-radius:12px; }
QFrame#resultCard { background:#1b2033; border:1px solid #5948a8; border-radius:12px; }
QLabel#cardTitle { color:#94a3b8; font-size:11px; font-weight:700; letter-spacing:0.6px; background:transparent; }
QLabel#accentTitle { color:#b5a5ff; font-size:11px; font-weight:700; letter-spacing:0.6px; background:transparent; }
QLabel#enginePill {
  background:rgba(139,116,255,0.16); color:#d4cbff; border:1px solid rgba(139,116,255,0.35);
  border-radius:999px; padding:3px 10px; font-size:11px; font-weight:600;
}
QComboBox#compactCombo {
  background:#171b28; border:1px solid #2d344b; border-radius:8px; padding:4px 10px; font-size:12px; min-height:26px;
}
QPushButton#pillBtn {
  background:#23283b; color:#dde2f0; border:1px solid #343c57; border-radius:7px;
  padding:4px 11px; font-size:12px; font-weight:600;
}
QPushButton#pillBtn:hover { background:#313852; border-color:#535d84; }
QPushButton#accentPillBtn {
  background:#8b74ff; color:#0f121b; border:0; border-radius:7px;
  padding:4px 12px; font-size:12px; font-weight:700;
}
QPushButton#accentPillBtn:hover { background:#a28eff; }
QPlainTextEdit#cardEditor {
  background:transparent; border:0; padding:2px 0; color:#e2e8f0; font-size:13.5px;
  selection-background-color:#5948a8;
}
QPlainTextEdit#resultViewer {
  background:transparent; border:0; padding:2px 0; color:#ffffff; font-size:15px; font-weight:500;
  selection-background-color:#5948a8;
}
'''


def is_single_word_query(text):
    """Return True when selected text should open the dictionary Word Card rather than paragraph view."""
    clean = unicodedata.normalize('NFC', str(text or '').strip())
    if not clean or _SENTENCE_PUNCT_RE.search(clean):
        return False
    if _CJK_CHAR_RE.search(clean):
        return len(clean) <= 4 and not any(ch.isspace() for ch in clean)
    tokens = [tok for tok in clean.split() if tok]
    return len(tokens) == 1 and len(tokens[0]) <= 40


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ('wVk', wintypes.WORD),
        ('wScan', wintypes.WORD),
        ('dwFlags', wintypes.DWORD),
        ('time', wintypes.DWORD),
        ('dwExtraInfo', ctypes.c_size_t),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [('ki', _KEYBDINPUT), ('padding', ctypes.c_ubyte * 28)]


class _INPUT(ctypes.Structure):
    _fields_ = [('type', wintypes.DWORD), ('union', _INPUT_UNION)]


def _send_key_combo(vk_codes):
    if sys.platform != 'win32':
        return
    user32 = ctypes.windll.user32
    inputs = []
    for vk in vk_codes:
        inp = _INPUT(type=1)
        inp.union.ki = _KEYBDINPUT(wVk=vk, wScan=0, dwFlags=0, time=0, dwExtraInfo=0)
        inputs.append(inp)
    for vk in reversed(vk_codes):
        inp = _INPUT(type=1)
        inp.union.ki = _KEYBDINPUT(wVk=vk, wScan=0, dwFlags=2, time=0, dwExtraInfo=0)
        inputs.append(inp)
    arr = (_INPUT * len(inputs))(*inputs)
    user32.SendInput(len(inputs), arr, ctypes.sizeof(_INPUT))


def _release_modifiers():
    if sys.platform != 'win32':
        return
    user32 = ctypes.windll.user32
    release = []
    for vk in (0x12, 0xA4, 0xA5, 0x10, 0xA0, 0xA1, 0x11, 0xA2, 0xA3, 0x5B, 0x5C):
        if user32.GetAsyncKeyState(vk) & 0x8000:
            inp = _INPUT(type=1)
            inp.union.ki = _KEYBDINPUT(wVk=vk, wScan=0, dwFlags=2, time=0, dwExtraInfo=0)
            release.append(inp)
    if release:
        arr = (_INPUT * len(release))(*release)
        user32.SendInput(len(release), arr, ctypes.sizeof(_INPUT))


def _snapshot_clipboard():
    clipboard = QApplication.clipboard()
    mime = clipboard.mimeData()
    return mime.text() if mime and mime.hasText() else None


def _restore_clipboard(previous_text):
    if previous_text is None:
        return
    QApplication.clipboard().setText(previous_text)


def capture_selected_text(select_before_cursor=False):
    """Read selected text (or text before cursor when requested) via safe clipboard round-trip."""
    if sys.platform != 'win32':
        return '', None
    user32 = ctypes.windll.user32
    clipboard = QApplication.clipboard()
    prev_text = _snapshot_clipboard()
    _release_modifiers()
    time.sleep(0.03)

    seq_before = user32.GetClipboardSequenceNumber()
    clipboard.clear()
    seq_cleared = user32.GetClipboardSequenceNumber()
    _send_key_combo((0x11, 0x43))
    for _ in range(12):
        QApplication.processEvents()
        time.sleep(0.015)
        if user32.GetClipboardSequenceNumber() not in (seq_before, seq_cleared):
            break

    text = clipboard.text().strip()
    if not text and select_before_cursor:
        _send_key_combo((0x11, 0x10, 0x24))
        time.sleep(0.02)
        seq_pre = user32.GetClipboardSequenceNumber()
        _send_key_combo((0x11, 0x43))
        for _ in range(12):
            QApplication.processEvents()
            time.sleep(0.015)
            if user32.GetClipboardSequenceNumber() != seq_pre:
                break
        text = clipboard.text().strip()

    if not text:
        _restore_clipboard(prev_text)
        return '', None
    return text, prev_text


def paste_replacement_text(new_text, previous_clipboard):
    """Paste translated text into active input field and restore previous clipboard afterward."""
    if sys.platform != 'win32':
        return
    clipboard = QApplication.clipboard()
    clipboard.setText(unicodedata.normalize('NFC', new_text))
    _release_modifiers()
    time.sleep(0.02)
    _send_key_combo((0x11, 0x56))
    QTimer.singleShot(280, lambda: _restore_clipboard(previous_clipboard))


def build_active_client(owner, source_lang=None, target_lang=None):
    opts = options_from_settings(owner.settings)
    key = owner.key()
    src = source_lang or owner.source_language.currentData()
    tgt = target_lang or owner.target_language.currentData()
    if provider_requires_key(opts['provider'], opts['base_url']) and not key:
        return create_client('', '', src, tgt, provider='gtx'), 'Dịch nhanh (0-key)'
    client = create_client(
        key,
        opts['model'],
        source_language=src,
        target_language=tgt,
        provider=opts['provider'],
        base_url=opts['base_url'],
    )
    label = PROVIDERS.get(opts['provider'], (opts['provider'],))[0]
    return client, label


def translate_text_preserving_lines(client, text, glossary=''):
    """Translate text and preserve every line when multi-line OCR/document content is supplied."""
    clean = unicodedata.normalize('NFC', str(text or '').strip())
    if not clean:
        return ''
    lines = [ln.strip() for ln in clean.splitlines() if ln.strip()]
    if len(lines) <= 1:
        res = client.translate_text(clean, glossary=glossary)
        return unicodedata.normalize('NFC', str(res.get('translation') or '').strip())

    res = client.translate_text(clean, glossary=glossary)
    whole = unicodedata.normalize('NFC', str(res.get('translation') or '').strip())
    out_lines = [ln.strip() for ln in whole.splitlines() if ln.strip()]
    if len(out_lines) >= len(lines):
        return whole

    translated_parts = []
    ctx = []
    for ln in lines:
        part_res = client.translate_text(ln, glossary=glossary, context='\n'.join(ctx[-3:]))
        trn = unicodedata.normalize('NFC', str(part_res.get('translation') or '').strip())
        if trn:
            translated_parts.append(trn)
            ctx.append(f'{ln} -> {trn}')
    return '\n'.join(translated_parts) if translated_parts else whole


def translate_ocr_screenshot(owner, blob, source_lang=None, target_lang=None):
    """Extract and translate all lines from an OCR screenshot without dropping lines."""
    opts = options_from_settings(owner.settings)
    key = owner.key()
    src = source_lang or owner.source_language.currentData()
    tgt = target_lang or owner.target_language.currentData()
    glossary = str(owner.settings.value('glossary', ''))

    if opts['provider'] == 'gemini' and key:
        try:
            vision = translate_lens_image(
                key,
                opts['model'],
                blob,
                glossary=glossary,
                source_language=src,
                target_language=tgt,
                provider='gemini',
            )
            v_src = unicodedata.normalize('NFC', str(vision.get('source') or '').strip())
            v_trn = unicodedata.normalize('NFC', str(vision.get('translation') or '').strip())
            if v_src and v_trn:
                return {'source': v_src, 'translation': v_trn, 'label': PROVIDERS['gemini'][0]}
        except Exception:
            pass

    blocks = extract_image_blocks(blob)
    src_lines = [b['text'].strip() for b in blocks if b.get('text', '').strip()]
    if not src_lines:
        return {'source': '', 'translation': '', 'label': ''}

    client, label_name = build_active_client(owner, src, tgt)
    trn_lines = []
    ctx = []
    for line in src_lines:
        res = client.translate_text(line, glossary=glossary, context='\n'.join(ctx[-3:]))
        trn = unicodedata.normalize('NFC', str(res.get('translation') or '').strip())
        trn_lines.append(trn or line)
        ctx.append(f'{line} -> {trn}')
    return {
        'source': '\n'.join(src_lines),
        'translation': '\n'.join(trn_lines),
        'label': label_name,
    }


def collect_compare_translators(owner, source_lang=None, target_lang=None):
    """Return available (label, client) pairs for side-by-side comparison."""
    src = source_lang or owner.source_language.currentData()
    tgt = target_lang or owner.target_language.currentData()
    seen = set()
    entries = []

    def add(provider, model, base_url='', key=''):
        sig = (provider, model, base_url)
        if sig in seen:
            return
        seen.add(sig)
        name = PROVIDERS.get(provider, (provider,))[0]
        display = f'{name} · {model}' if (model and provider != 'gtx') else name
        try:
            client = create_client(key, model, src, tgt, provider=provider, base_url=base_url)
            entries.append((display, client))
        except Exception:
            pass

    add('gtx', 'google-gtx')

    opts = options_from_settings(owner.settings)
    add(opts['provider'], opts['model'], opts['base_url'], owner.key())

    for cli_id in available_cli_providers():
        saved_model = str(owner.settings.value(f'api/{cli_id}/model', CLI_PROVIDER_SPECS[cli_id]['default_model']))
        add(cli_id, saved_model)

    for prov in ('gemini', 'openrouter', 'deepseek'):
        if prov == opts['provider']:
            continue
        base_url = str(owner.settings.value(f'api/{prov}/base_url', PROVIDERS[prov][1]))
        model = str(owner.settings.value(f'api/{prov}/model', PROVIDERS[prov][2]))
        try:
            saved_key = WinVaultKeyring().get_password('Tranlate', credential_account(prov, base_url)) or ''
        except Exception:
            saved_key = ''
        if saved_key:
            add(prov, model, base_url, saved_key)

    return entries


def _populate_lang_combos(src_combo, tgt_combo, owner):
    src_combo.addItem('Tự phát hiện', 'auto')
    for code, name, _en in LANGUAGES:
        src_combo.addItem(name, code)
        tgt_combo.addItem(name, code)
    src_combo.setCurrentIndex(max(0, src_combo.findData(owner.source_language.currentData())))
    tgt_combo.setCurrentIndex(max(0, tgt_combo.findData(owner.target_language.currentData())))


class SmartTranslateDialog(QDialog):
    """Popup for Smart Translate (Alt+V) and OCR Screenshot Translate (Alt+Shift+S)."""

    def __init__(self, owner, initial_text='', word_mode=False, ocr_mode=False, image_blob=None):
        super().__init__(owner, Qt.WindowStaysOnTopHint)
        self.owner = owner
        self.word_mode = word_mode
        self.ocr_mode = ocr_mode
        self._busy = False
        self.setStyleSheet(DIALOG_STYLE)
        self.setWindowTitle('Dịch ảnh OCR · Tranlate' if ocr_mode else 'Dịch thông minh · Tranlate')
        self.resize(560, 490 if ocr_mode else 440)

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 14, 14, 14)
        root.setSpacing(10)

        header = QHBoxLayout()
        header.setSpacing(6)
        self.src_combo = QComboBox(objectName='compactCombo')
        self.tgt_combo = QComboBox(objectName='compactCombo')
        _populate_lang_combos(self.src_combo, self.tgt_combo, owner)
        self.swap_btn = QPushButton('⇄', objectName='pillBtn')
        self.swap_btn.setFixedWidth(34)
        self.swap_btn.setToolTip('Đảo ngôn ngữ nguồn và đích')
        self.swap_btn.clicked.connect(self._swap_languages)
        header.addWidget(self.src_combo)
        header.addWidget(self.swap_btn)
        header.addWidget(self.tgt_combo)
        header.addStretch(1)

        _client, engine_label = build_active_client(owner)
        self.engine_pill = QLabel(engine_label, objectName='enginePill')
        header.addWidget(self.engine_pill)
        root.addLayout(header)

        self.preview_lbl = QLabel()
        self.preview_lbl.setAlignment(Qt.AlignCenter)
        self.preview_lbl.setStyleSheet('background:#0d0f16; border:1px solid #23283b; border-radius:8px; padding:4px;')
        if image_blob:
            img = QImage.fromData(image_blob)
            if not img.isNull():
                pix = QPixmap.fromImage(img).scaled(520, 74, Qt.KeepAspectRatio, Qt.SmoothTransformation)
                self.preview_lbl.setPixmap(pix)
                root.addWidget(self.preview_lbl)

        src_card = QFrame(objectName='panelCard')
        src_lay = QVBoxLayout(src_card)
        src_lay.setContentsMargins(12, 9, 12, 10)
        src_lay.setSpacing(6)
        src_head = QHBoxLayout()
        src_head.addWidget(QLabel('VĂN BẢN OCR' if ocr_mode else 'NGUYÊN VĂN', objectName='cardTitle'))
        src_head.addStretch(1)
        clear_btn = QPushButton('Xóa', objectName='pillBtn')
        clear_btn.clicked.connect(self._clear_all)
        self.translate_btn = QPushButton('Dịch lại · Ctrl+Enter', objectName='accentPillBtn')
        self.translate_btn.clicked.connect(self.run_translate)
        src_head.addWidget(clear_btn)
        src_head.addWidget(self.translate_btn)
        src_lay.addLayout(src_head)

        self.input_box = QPlainTextEdit(unicodedata.normalize('NFC', initial_text), objectName='cardEditor')
        self.input_box.setPlaceholderText('Nhập hoặc dán văn bản rồi nhấn Ctrl+Enter…')
        self.input_box.setMaximumHeight(115)
        src_lay.addWidget(self.input_box)
        root.addWidget(src_card)

        res_card = QFrame(objectName='resultCard')
        res_lay = QVBoxLayout(res_card)
        res_lay.setContentsMargins(12, 9, 12, 10)
        res_lay.setSpacing(6)
        res_head = QHBoxLayout()
        self.badge = QLabel('THẺ TỪ VỰNG' if word_mode else 'BẢN DỊCH', objectName='accentTitle')
        self.status_lbl = QLabel('', objectName='cardTitle')
        res_head.addWidget(self.badge)
        res_head.addStretch(1)
        res_head.addWidget(self.status_lbl)
        res_lay.addLayout(res_head)

        self.output_box = QPlainTextEdit(objectName='resultViewer')
        self.output_box.setPlaceholderText('Bản dịch sẽ hiển thị tại đây…')
        res_lay.addWidget(self.output_box, 1)

        res_foot = QHBoxLayout()
        res_foot.setSpacing(6)
        res_foot.addStretch(1)
        self.speak_btn = QPushButton('Phát âm', objectName='pillBtn')
        self.speak_btn.clicked.connect(self.speak_result)
        self.compare_btn = QPushButton('So sánh', objectName='pillBtn')
        self.compare_btn.clicked.connect(self._open_compare)
        self.copy_btn = QPushButton('Sao chép', objectName='pillBtn')
        self.copy_btn.clicked.connect(self.copy_result)
        self.remember_btn = QPushButton('Ghi nhớ', objectName='pillBtn')
        self.remember_btn.clicked.connect(self.remember_entry)
        for b in (self.speak_btn, self.compare_btn, self.copy_btn, self.remember_btn):
            res_foot.addWidget(b)
        res_lay.addLayout(res_foot)
        root.addWidget(res_card, 1)

        self.input_box.installEventFilter(self)
        if initial_text.strip():
            QTimer.singleShot(0, self.run_translate)

    def _swap_languages(self):
        s_idx = self.src_combo.currentIndex()
        t_code = self.tgt_combo.currentData()
        s_code = self.src_combo.currentData()
        if s_code != 'auto':
            self.tgt_combo.setCurrentIndex(max(0, self.tgt_combo.findData(s_code)))
        new_src_idx = self.src_combo.findData(t_code)
        if new_src_idx >= 0:
            self.src_combo.setCurrentIndex(new_src_idx)
        elif s_idx >= 0:
            self.src_combo.setCurrentIndex(0)

    def _clear_all(self):
        self.input_box.clear()
        self.output_box.clear()
        self.status_lbl.setText('')
        self.input_box.setFocus()

    def _open_compare(self):
        text = self.input_box.toPlainText().strip()
        dlg = CompareTranslateDialog(self.owner, initial_text=text)
        dlg.show()
        dlg.raise_()

    def eventFilter(self, watched, event):
        if watched is self.input_box and event.type() == event.Type.KeyPress:
            if event.key() in (Qt.Key_Return, Qt.Key_Enter) and (event.modifiers() & Qt.ControlModifier or not self.word_mode):
                if not (event.modifiers() & Qt.ShiftModifier):
                    self.run_translate()
                    return True
        return super().eventFilter(watched, event)

    def set_ocr_result(self, source_text, translation_text, provider_label=''):
        self.input_box.setPlainText(unicodedata.normalize('NFC', source_text))
        self.output_box.setPlainText(unicodedata.normalize('NFC', translation_text))
        if provider_label:
            self.engine_pill.setText(provider_label)
        self.status_lbl.setText('Hoàn tất')

    def run_translate(self):
        text = self.input_box.toPlainText().strip()
        if not text or self._busy:
            return
        self._busy = True
        self.translate_btn.setEnabled(False)
        self.word_mode = is_single_word_query(text)
        self.badge.setText('THẺ TỪ VỰNG' if self.word_mode else 'BẢN DỊCH')
        self.status_lbl.setText('Đang dịch…')
        glossary = str(self.owner.settings.value('glossary', ''))
        src_lang = self.src_combo.currentData()
        tgt_lang = self.tgt_combo.currentData()
        started = time.monotonic()

        def worker():
            client, label = build_active_client(self.owner, src_lang, tgt_lang)
            if self.word_mode:
                card = translate_word_card(client, text, src_lang, tgt_lang)
                return ('word', card, label)
            translated = translate_text_preserving_lines(client, text, glossary=glossary)
            return ('text', {'translation': translated}, label)

        def done(payload):
            self._busy = False
            self.translate_btn.setEnabled(True)
            kind, data, label = payload
            elapsed = time.monotonic() - started
            self.engine_pill.setText(label)
            if kind == 'word':
                lines = [data.get('translation', '')]
                if data.get('phonetic'):
                    lines.insert(0, f"[{data['phonetic']}]")
                if data.get('part_of_speech'):
                    lines.append(f"Loại từ: {data['part_of_speech']}")
                if data.get('meanings'):
                    lines.append('Nghĩa:\n• ' + '\n• '.join(data['meanings']))
                if data.get('examples'):
                    lines.append('Ví dụ:\n• ' + '\n• '.join(data['examples']))
                self.output_box.setPlainText('\n'.join(ln for ln in lines if ln).strip())
            else:
                self.output_box.setPlainText(unicodedata.normalize('NFC', data.get('translation', '')))
            self.status_lbl.setText(f'{elapsed:.2f}s')

        def failed(err):
            self._busy = False
            self.translate_btn.setEnabled(True)
            self.status_lbl.setText(f'Lỗi: {err}')

        task = self.owner.job(worker, done)
        task.error.connect(failed)

    def speak_result(self):
        text = self.output_box.toPlainText().strip() or self.input_box.toPlainText().strip()
        if text:
            self.owner.tts.set_enabled(True)
            self.owner.tts.speak(text)

    def copy_result(self):
        text = self.output_box.toPlainText().strip()
        if text:
            QApplication.clipboard().setText(text)
            self.status_lbl.setText('Đã sao chép')

    def remember_entry(self):
        src = self.input_box.toPlainText().strip()
        trn = self.output_box.toPlainText().strip()
        if not src or not trn:
            return
        try:
            remember(src, trn, self.src_combo.currentData(), self.tgt_combo.currentData())
            self.status_lbl.setText('Đã ghi nhớ quy tắc')
        except OSError as exc:
            self.status_lbl.setText(str(exc))


class CompareTranslateDialog(QDialog):
    """Side-by-side comparison across multiple local, CLI, free, and API translators (Alt+P)."""

    def __init__(self, owner, initial_text=''):
        super().__init__(owner, Qt.WindowStaysOnTopHint)
        self.owner = owner
        self.setStyleSheet(DIALOG_STYLE)
        self.setWindowTitle('Dịch so sánh nhiều bộ dịch · Tranlate')
        self.resize(680, 560)
        self._generation = 0

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 14, 14, 14)
        root.setSpacing(10)

        header = QHBoxLayout()
        header.setSpacing(6)
        self.src_combo = QComboBox(objectName='compactCombo')
        self.tgt_combo = QComboBox(objectName='compactCombo')
        _populate_lang_combos(self.src_combo, self.tgt_combo, owner)
        header.addWidget(self.src_combo)
        header.addWidget(QLabel('→'))
        header.addWidget(self.tgt_combo)
        header.addStretch(1)
        self.status_lbl = QLabel('Sẵn sàng', objectName='cardTitle')
        header.addWidget(self.status_lbl)
        root.addLayout(header)

        src_card = QFrame(objectName='panelCard')
        src_lay = QVBoxLayout(src_card)
        src_lay.setContentsMargins(12, 9, 12, 10)
        src_lay.setSpacing(6)
        src_head = QHBoxLayout()
        src_head.addWidget(QLabel('VĂN BẢN SO SÁNH', objectName='cardTitle'))
        src_head.addStretch(1)
        self.compare_btn = QPushButton('So sánh · Enter', objectName='accentPillBtn')
        self.compare_btn.clicked.connect(self.run_compare)
        src_head.addWidget(self.compare_btn)
        src_lay.addLayout(src_head)

        self.input_box = QPlainTextEdit(unicodedata.normalize('NFC', initial_text), objectName='cardEditor')
        self.input_box.setMaximumHeight(90)
        self.input_box.setPlaceholderText('Nhập văn bản rồi nhấn Return / Enter để so sánh…')
        src_lay.addWidget(self.input_box)
        root.addWidget(src_card)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        self.cards_container = QWidget()
        self.cards_layout = QVBoxLayout(self.cards_container)
        self.cards_layout.setContentsMargins(0, 0, 0, 0)
        self.cards_layout.setSpacing(8)
        self.cards_layout.addStretch(1)
        scroll.setWidget(self.cards_container)
        root.addWidget(scroll, 1)

        self.input_box.installEventFilter(self)
        if initial_text.strip():
            QTimer.singleShot(0, self.run_compare)

    def eventFilter(self, watched, event):
        if watched is self.input_box and event.type() == event.Type.KeyPress:
            if event.key() in (Qt.Key_Return, Qt.Key_Enter) and not (event.modifiers() & Qt.ShiftModifier):
                self.run_compare()
                return True
        return super().eventFilter(watched, event)

    def _clear_cards(self):
        while self.cards_layout.count() > 1:
            item = self.cards_layout.takeAt(0)
            widget = item.widget()
            if widget:
                widget.deleteLater()

    def _add_card(self, provider_label):
        card = QFrame(objectName='panelCard')
        lay = QVBoxLayout(card)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(6)

        head = QHBoxLayout()
        title = QLabel(provider_label, objectName='enginePill')
        timing = QLabel('Đang dịch…', objectName='cardTitle')
        copy_btn = QPushButton('Sao chép', objectName='pillBtn')
        rem_btn = QPushButton('Ghi nhớ', objectName='pillBtn')
        copy_btn.setEnabled(False)
        rem_btn.setEnabled(False)
        head.addWidget(title)
        head.addWidget(timing)
        head.addStretch(1)
        head.addWidget(copy_btn)
        head.addWidget(rem_btn)
        lay.addLayout(head)

        body = QLabel('…')
        body.setWordWrap(True)
        body.setStyleSheet('color:#f8fafc; font-size:14px; background:transparent; padding-top:2px;')
        body.setTextInteractionFlags(Qt.TextSelectableByMouse)
        lay.addWidget(body)

        self.cards_layout.insertWidget(self.cards_layout.count() - 1, card)
        return timing, body, copy_btn, rem_btn

    def run_compare(self):
        text = self.input_box.toPlainText().strip()
        if not text:
            return
        self._generation += 1
        gen = self._generation
        self._clear_cards()
        src_lang = self.src_combo.currentData()
        tgt_lang = self.tgt_combo.currentData()
        translators = collect_compare_translators(self.owner, src_lang, tgt_lang)
        glossary = str(self.owner.settings.value('glossary', ''))
        self.status_lbl.setText(f'Đang chạy {len(translators)} bộ dịch…')

        pending = [len(translators)]

        for label_name, client in translators:
            timing_lbl, body_lbl, copy_btn, rem_btn = self._add_card(label_name)
            started = time.monotonic()

            def run_one(c=client):
                return translate_text_preserving_lines(c, text, glossary=glossary)

            def on_ok(translated, tl=timing_lbl, bl=body_lbl, cb=copy_btn, rb=rem_btn, st=started):
                if gen != self._generation:
                    return
                elapsed = time.monotonic() - st
                tl.setText(f'{elapsed:.2f}s')
                bl.setText(translated or '(Trống)')
                if translated:
                    cb.setEnabled(True)
                    rb.setEnabled(True)
                    cb.clicked.connect(lambda: QApplication.clipboard().setText(translated))
                    rb.clicked.connect(lambda: self._remember_choice(text, translated, src_lang, tgt_lang))
                pending[0] -= 1
                if pending[0] <= 0:
                    self.status_lbl.setText('Đã so sánh xong')

            def on_err(err, tl=timing_lbl, bl=body_lbl):
                if gen != self._generation:
                    return
                tl.setText('Lỗi')
                bl.setText(str(err))
                pending[0] -= 1
                if pending[0] <= 0:
                    self.status_lbl.setText('Đã so sánh xong')

            task = self.owner.job(run_one, on_ok)
            task.error.connect(on_err)

    def _remember_choice(self, src, trn, src_lang, tgt_lang):
        try:
            remember(src, trn, src_lang, tgt_lang)
            self.status_lbl.setText('Đã ghi nhớ bản dịch vào từ điển')
        except OSError as exc:
            self.status_lbl.setText(str(exc))


class InPlaceImageDialog(QDialog):
    """Interactive viewer for In-Place Image Translation (Alt+Shift+G): view original/translated, edit & remember, save PNG."""

    def __init__(self, owner, original_blob, blocks, src_lang, tgt_lang):
        super().__init__(owner, Qt.WindowStaysOnTopHint)
        self.owner = owner
        self.original_blob = original_blob
        self.blocks = blocks
        self.src_lang = src_lang
        self.tgt_lang = tgt_lang
        self.show_original = False
        self.fit_to_window = True
        self.original_image = QImage.fromData(original_blob)
        self.translated_image = render_translated_image(original_blob, blocks)

        self.setStyleSheet(DIALOG_STYLE)
        self.setWindowTitle('Dịch trên ảnh tại chỗ · Tranlate')
        self.resize(780, 580)

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(10)

        toolbar = QHBoxLayout()
        toolbar.setSpacing(6)
        self.toggle_btn = QPushButton('Xem ảnh gốc', objectName='pillBtn')
        self.toggle_btn.clicked.connect(self.toggle_view)
        self.zoom_btn = QPushButton('Kích thước 100%', objectName='pillBtn')
        self.zoom_btn.clicked.connect(self.toggle_fit)
        self.edit_btn = QPushButton('Sửa & Ghi nhớ', objectName='pillBtn')
        self.edit_btn.clicked.connect(self.edit_and_remember)
        self.copy_btn = QPushButton('Sao chép chữ', objectName='pillBtn')
        self.copy_btn.clicked.connect(self.copy_text)
        self.save_btn = QPushButton('Lưu ảnh PNG', objectName='accentPillBtn')
        self.save_btn.clicked.connect(self.save_png)
        for btn in (self.toggle_btn, self.zoom_btn, self.edit_btn, self.copy_btn, self.save_btn):
            toolbar.addWidget(btn)
        toolbar.addStretch(1)
        self.status_lbl = QLabel(f'{len(blocks)} vùng chữ', objectName='enginePill')
        toolbar.addWidget(self.status_lbl)
        root.addLayout(toolbar)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setStyleSheet('background:#0c0e14; border:1px solid #262b3d; border-radius:10px;')
        self.img_label = QLabel()
        self.img_label.setAlignment(Qt.AlignCenter)
        self.scroll.setWidget(self.img_label)
        root.addWidget(self.scroll, 1)

        self._refresh_pixmap()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.fit_to_window:
            self._refresh_pixmap()

    def _refresh_pixmap(self):
        img = self.original_image if self.show_original else self.translated_image
        if img.isNull():
            return
        pix = QPixmap.fromImage(img)
        if self.fit_to_window:
            avail = self.scroll.viewport().size()
            if avail.width() > 40 and avail.height() > 40 and (pix.width() > avail.width() or pix.height() > avail.height()):
                pix = pix.scaled(avail, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        self.img_label.setPixmap(pix)

    def toggle_view(self):
        self.show_original = not self.show_original
        self.toggle_btn.setText('Xem bản dịch' if self.show_original else 'Xem ảnh gốc')
        self._refresh_pixmap()

    def toggle_fit(self):
        self.fit_to_window = not self.fit_to_window
        self.zoom_btn.setText('Kích thước 100%' if self.fit_to_window else 'Vừa khung')
        self._refresh_pixmap()

    def edit_and_remember(self):
        if not self.blocks:
            return
        labels = [f"{i + 1}. {b['text']} → {b.get('translation', '')}" for i, b in enumerate(self.blocks)]
        choice, ok = QInputDialog.getItem(self, 'Sửa & Ghi nhớ', 'Chọn vùng chữ cần sửa:', labels, 0, False)
        if not ok:
            return
        idx = labels.index(choice)
        block = self.blocks[idx]
        updated, ok = QInputDialog.getMultiLineText(self, 'Bản dịch mới', block['text'], block.get('translation', ''))
        if not ok or not updated.strip():
            return
        clean = unicodedata.normalize('NFC', updated.strip())
        block['translation'] = clean
        try:
            remember(block['text'], clean, self.src_lang, self.tgt_lang)
        except OSError as exc:
            self.status_lbl.setText(str(exc))
            return
        self.translated_image = render_translated_image(self.original_blob, self.blocks)
        self.show_original = False
        self.toggle_btn.setText('Xem ảnh gốc')
        self._refresh_pixmap()
        self.status_lbl.setText('Đã cập nhật & ghi nhớ')

    def copy_text(self):
        text = '\n'.join(b.get('translation', '') for b in self.blocks if b.get('translation'))
        if text:
            QApplication.clipboard().setText(text)
            self.status_lbl.setText('Đã sao chép chữ')

    def save_png(self):
        if self.translated_image.isNull():
            return
        path, _ = QFileDialog.getSaveFileName(self, 'Lưu ảnh đã dịch', 'tranlate-image.png', 'PNG (*.png)')
        if path and self.translated_image.save(path, 'PNG'):
            self.status_lbl.setText('Đã lưu PNG')
