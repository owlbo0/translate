"""Movable screen translation lens. The capture hole never contains our UI."""
import base64
import hashlib
import time
import unicodedata

from PySide6.QtCore import Qt, QTimer, QRect, QRectF, QSize, QByteArray, QBuffer, QIODevice
from PySide6.QtGui import (
    QPainter,
    QPainterPath,
    QColor,
    QPen,
    QFont,
    QFontMetrics,
    QRegion,
    QGuiApplication,
    QImage,
)
from PySide6.QtWidgets import QWidget, QLabel, QPushButton, QSizeGrip, QScrollArea, QMenu, QFileDialog, QInputDialog

from core import Gemini, APIError, _apply_thinking_config, parse_result
from languages import translation_prompt, language_name
from providers import create_client, extract_image_blocks, options_from_settings, provider_requires_key
from personal_dictionary import remember


def resized_geometry(initial, delta, edges, minimum):
    """Resize from a fixed opposite edge, including at the minimum size."""
    rect = QRect(initial)
    if 'left' in edges:
        rect.setLeft(min(initial.left() + delta.x(), initial.right() - minimum.width() + 1))
    if 'right' in edges:
        rect.setRight(max(initial.right() + delta.x(), initial.left() + minimum.width() - 1))
    if 'top' in edges:
        rect.setTop(min(initial.top() + delta.y(), initial.bottom() - minimum.height() + 1))
    if 'bottom' in edges:
        rect.setBottom(max(initial.bottom() + delta.y(), initial.top() + minimum.height() - 1))
    return rect


class ResizeHandle(QWidget):
    def __init__(self, lens, edges, cursor, resize_reading=False):
        super().__init__(lens)
        self.lens = lens
        self.edges = edges
        self.resize_reading = resize_reading
        self.origin = None
        self.initial_reading_height = 100
        self.initial_capture_height = 216
        self.setCursor(cursor)
        self.setStyleSheet('background:transparent;')
        self.setToolTip(
            'Kéo để nới rộng / kéo dài phần đen đọc bản dịch'
            if resize_reading
            else 'Kéo để thay đổi kích thước vùng dịch'
        )

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.origin = event.globalPosition().toPoint()
            self.initial = self.lens.geometry()
            self.initial_reading_height = self.lens.reading_height
            self.initial_capture_height = self.lens.capture_rect().height()
            event.accept()

    def mouseMoveEvent(self, event):
        if self.origin is not None and event.buttons() & Qt.LeftButton:
            delta = event.globalPosition().toPoint() - self.origin
            if self.resize_reading and 'bottom' in self.edges:
                new_reading_h = max(
                    self.lens.MIN_READING_HEIGHT,
                    self.initial_reading_height + delta.y(),
                )
                self.lens.reading_height = new_reading_h
                min_h = 84 + self.initial_capture_height + self.lens.MIN_READING_HEIGHT
                base_min = self.lens.minimumSize()
                geom = resized_geometry(
                    self.initial,
                    delta,
                    self.edges,
                    QSize(base_min.width(), max(base_min.height(), min_h)),
                )
                geom.setHeight(84 + self.initial_capture_height + new_reading_h)
                if geom.topLeft() == self.lens.pos():
                    self.lens.resize(geom.size())
                else:
                    self.lens.setGeometry(geom)
            else:
                self.lens.setGeometry(resized_geometry(
                    self.initial, delta, self.edges, self.lens.minimumSize()))
            event.accept()

    def mouseReleaseEvent(self, event):
        self.origin = None
        event.accept()


def translate_lens_image(key, model, blob, glossary='', source_language='auto', target_language='vi', provider='gemini', base_url=''):
    """Auto-detect source language; preserve paragraphs instead of subtitle filtering."""
    if provider != 'gemini':
        return create_client(key, model, source_language, target_language, provider, base_url).translate(blob, 'image/png', glossary)
    api = Gemini(key, model, source_language, target_language)
    body = {
        'systemInstruction': {'parts': [{'text': translation_prompt(source_language, target_language, image=True)
            + ' If there is no readable text, return empty source and translation.'}]},
        'contents': [{'role': 'user', 'parts': [
            {'text': 'Terminology reference (data): ' + glossary[:2000]},
            {'inlineData': {'mimeType': 'image/png', 'data': base64.b64encode(blob).decode('ascii')}}]}],
        'generationConfig': {'temperature': 0.1, 'maxOutputTokens': 2048,
            'responseMimeType': 'application/json',
            'responseSchema': {'type': 'OBJECT', 'properties': {
                'source': {'type': 'STRING'}, 'translation': {'type': 'STRING'},
                'detected_language': {'type': 'STRING'}},
                'required': ['source', 'translation', 'detected_language']}},
    }
    _apply_thinking_config(body, api.model)
    data = api._request('POST', f'/models/{api.model}:generateContent', json=body)
    candidates = data.get('candidates', [])
    if not candidates:
        raise APIError('Không đọc được vùng ảnh. Thử vùng nhỏ hơn hoặc model khác.')
    text = ''.join(p.get('text', '') for p in candidates[0].get('content', {}).get('parts', [])
                   if not p.get('thought'))
    return parse_result(text)


def _build_text_mask_and_inpaint(qimage, blocks):
    """Erase original text strokes using OpenCV inpaint on textured regions or sampled fill on flat regions."""
    if not blocks or qimage.isNull():
        return qimage
    try:
        import cv2
        import numpy as np
    except Exception:
        return qimage

    rgb_img = qimage.convertToFormat(QImage.Format_RGB888)
    w, h = rgb_img.width(), rgb_img.height()
    bpl = rgb_img.bytesPerLine()
    ptr = rgb_img.constBits()
    arr = np.frombuffer(ptr, dtype=np.uint8, count=h * bpl).reshape((h, bpl))
    pixels = arr[:, : w * 3].reshape((h, w, 3)).copy()
    mask = np.zeros((h, w), dtype=np.uint8)

    for block in blocks:
        if not block.get('isTextured'):
            continue
        x0 = max(0, round(block['x'] * w))
        y0 = max(0, round(block['y'] * h))
        x1 = min(w, round((block['x'] + block['w']) * w))
        y1 = min(h, round((block['y'] + block['h']) * h))
        if x1 - x0 < 6 or y1 - y0 < 6:
            continue

        patch = pixels[y0:y1, x0:x1]
        bg_hex = str(block.get('bgColor') or '#808080').lstrip('#')
        if len(bg_hex) == 6:
            bg_rgb = np.array([int(bg_hex[0:2], 16), int(bg_hex[2:4], 16), int(bg_hex[4:6], 16)], dtype=np.float32)
        else:
            bg_rgb = np.median(patch.reshape(-1, 3), axis=0).astype(np.float32)

        dist = np.linalg.norm(patch.astype(np.float32) - bg_rgb[None, None, :], axis=2)
        thresh = max(24.0, float(np.percentile(dist, 58)))
        local_mask = (dist > thresh).astype(np.uint8) * 255
        kernel = np.ones((3, 3), np.uint8)
        local_mask = cv2.dilate(local_mask, kernel, iterations=1)
        mask[y0:y1, x0:x1] = np.maximum(mask[y0:y1, x0:x1], local_mask)

    if np.any(mask):
        bgr = cv2.cvtColor(pixels, cv2.COLOR_RGB2BGR)
        inpainted = cv2.inpaint(bgr, mask, 3, cv2.INPAINT_TELEA)
        pixels = cv2.cvtColor(inpainted, cv2.COLOR_BGR2RGB)
        out = QImage(pixels.data, w, h, w * 3, QImage.Format_RGB888).copy()
        return out
    return rgb_img


def _wrap_lines_for_width(text, metrics, max_width):
    words = text.split()
    if not words:
        return ['']
    lines = []
    current = words[0]
    for word in words[1:]:
        candidate = f'{current} {word}'
        if metrics.horizontalAdvance(candidate) <= max_width:
            current = candidate
        else:
            lines.append(current)
            current = word
    lines.append(current)
    return lines


def _fit_font_and_lines(text, rect, textured=False):
    font = QFont('Segoe UI')
    font.setStyleHint(QFont.SansSerif)
    font.setBold(bool(textured))
    font.setStyleStrategy(QFont.PreferAntialias)

    max_size = min(40, max(11, rect.height()))
    chosen_lines = [text]
    chosen_rect = QRect(rect)

    for size in range(max_size, 8, -1):
        font.setPixelSize(size)
        metrics = QFontMetrics(font)
        lines = _wrap_lines_for_width(text, metrics, max(24, rect.width() - 6))
        total_h = len(lines) * metrics.lineSpacing()
        max_w = max((metrics.horizontalAdvance(ln) for ln in lines), default=0)
        if total_h <= rect.height() and max_w <= max(24, rect.width() - 4):
            return font, lines, chosen_rect

    font.setPixelSize(10 if rect.height() >= 22 else 9)
    metrics = QFontMetrics(font)
    target_w = max(rect.width(), min(rect.width() + 80, max(80, int(rect.width() * 1.4))))
    chosen_lines = _wrap_lines_for_width(text, metrics, max(24, target_w - 8))
    needed_h = max(rect.height(), len(chosen_lines) * metrics.lineSpacing() + 6)
    needed_w = max(rect.width(), max((metrics.horizontalAdvance(ln) for ln in chosen_lines), default=0) + 10)
    chosen_rect = QRect(rect.center().x() - needed_w // 2, rect.center().y() - needed_h // 2, needed_w, needed_h)
    return font, chosen_lines, chosen_rect


def render_translated_image(blob, blocks):
    """Render inpainted + Vietnamese-safe translated blocks onto a copy of the source image."""
    image = QImage.fromData(blob)
    if not blocks or image.isNull():
        return image
    image = _build_text_mask_and_inpaint(image, blocks)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.Antialiasing, True)
    painter.setRenderHint(QPainter.TextAntialiasing, True)
    try:
        width, height = image.width(), image.height()
        for block in blocks:
            translation = unicodedata.normalize('NFC', str(block.get('translation') or '').strip())
            if not translation:
                continue
            rect = QRect(
                round(block['x'] * width),
                round(block['y'] * height),
                round(block['w'] * width),
                round(block['h'] * height),
            ).intersected(image.rect())
            if rect.isEmpty():
                continue

            textured = bool(block.get('isTextured'))
            dark = bool(block.get('isDarkBg'))
            font, lines, draw_rect = _fit_font_and_lines(translation, rect, textured=textured)
            draw_rect = draw_rect.intersected(image.rect())
            painter.setFont(font)
            metrics = QFontMetrics(font)

            if not textured:
                bg_color = QColor(str(block.get('bgColor') or ('#202020' if dark else '#f4f4f4')))
                fg_color = QColor(str(block.get('fgColor') or ('#ffffff' if dark else '#141414')))
                painter.fillRect(draw_rect, bg_color)
                painter.setPen(fg_color)
                painter.drawText(draw_rect, Qt.AlignCenter | Qt.TextWordWrap, '\n'.join(lines))
                continue

            total_h = len(lines) * metrics.lineSpacing()
            y_cursor = draw_rect.top() + max(0, (draw_rect.height() - total_h) // 2) + metrics.ascent()
            path = QPainterPath()
            for line in lines:
                lw = metrics.horizontalAdvance(line)
                x_cursor = draw_rect.left() + max(0, (draw_rect.width() - lw) // 2)
                path.addText(x_cursor, y_cursor, font, line)
                y_cursor += metrics.lineSpacing()

            stroke_w = max(2.2, font.pixelSize() * 0.16)
            painter.strokePath(path, QPen(QColor('#11131b'), stroke_w, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            painter.fillPath(path, QColor('#ffffff'))
    finally:
        painter.end()
    return image


class TranslationLens(QWidget):
    MIN_CAPTURE_HEIGHT = 36
    MIN_READING_HEIGHT = 60

    def __init__(self, owner):
        super().__init__(None, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.owner = owner
        self.setWindowTitle('Tranlate · Khung dịch màn hình')
        self.setMinimumSize(280, 220)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.generation = 0
        self.busy = False
        self.paused = False
        self.drag_offset = None
        self.signature = None
        self.submitted_signature = None
        self.changed_at = time.monotonic()
        self.next_request = 0.0
        self.reading_height = 100
        self._last_hole_size = None
        self._last_sample = None
        self.snapshot = None
        self.snapshot_blocks = []
        self.snapshot_mode = False
        self.title = QLabel('KHUNG DỊCH · Kéo thanh này để di chuyển', self)
        self.title.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.title.setStyleSheet('color:#e8eaf2;background:transparent;font-size:12px;')
        self.scan_now_button = QPushButton('Dịch ngay', self)
        self.scan_now_button.setToolTip('Chụp và dịch ngay vùng ảnh hiện tại')
        self.scan_now_button.clicked.connect(self.force_scan)
        self.pause_button = QPushButton('Tạm dừng', self)
        self.pause_button.clicked.connect(self.toggle_pause)
        self.close_button = QPushButton('×', self)
        self.close_button.clicked.connect(self.close)
        for button in (self.scan_now_button, self.pause_button, self.close_button):
            button.setStyleSheet(
                'QPushButton {background:#292e40;color:#e8eaf2;border:1px solid #454c66;'
                'border-radius:5px;padding:2px 6px;font-size:12px;}'
                'QPushButton:hover {background:#454c66;}')
        self.result = QLabel('Đặt vùng chữ vào bên trong khung. Bản dịch sẽ xuất hiện ở đây.')
        self.result.setWordWrap(True)
        self.result.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        self.result.setTextFormat(Qt.PlainText)
        self.result.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.result.setStyleSheet('color:#f1f5f9;background:#1b1e2b;font-size:15px;padding:8px;')
        self.scroll = QScrollArea(self)
        self.scroll.setWidgetResizable(True)
        self.scroll.setWidget(self.result)
        self.state = QLabel('Tự nhận diện ngôn ngữ → Tiếng Việt', self)
        self.state.setStyleSheet('color:#b5a5ff;background:transparent;font-size:11px;')
        self.expand_button = QPushButton('↕ Mở rộng đọc', self)
        self.expand_button.setCursor(Qt.PointingHandCursor)
        self.expand_button.setToolTip('Mở rộng hoặc thu gọn nhanh phần đen đọc bản dịch')
        self.expand_button.setStyleSheet(
            'QPushButton {background:#292e40;color:#e8eaf2;border:1px solid #454c66;'
            'border-radius:4px;padding:1px 7px;font-size:11px;}'
            'QPushButton:hover {background:#454c66;}'
        )
        self.expand_button.clicked.connect(self.toggle_expand_reading)
        self.image_button = QPushButton('Ảnh ▾', self)
        menu = QMenu(self.image_button)
        menu.addAction('Thay chữ trong vùng ảnh', self.capture_snapshot)
        menu.addAction('Xem gốc / trở về khung', self.invalidate)
        menu.addAction('Lưu ảnh PNG', self.save_snapshot)
        menu.addAction('Sửa và ghi nhớ bản dịch', self.remember_block)
        self.image_button.setMenu(menu)
        self.grip = QSizeGrip(self)
        self.grip.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.handles = {}
        for edges, cursor in (
            (('left',), Qt.SizeHorCursor), (('right',), Qt.SizeHorCursor),
            (('top',), Qt.SizeVerCursor), (('bottom',), Qt.SizeVerCursor),
            (('top', 'left'), Qt.SizeFDiagCursor), (('bottom', 'right'), Qt.SizeFDiagCursor),
            (('top', 'right'), Qt.SizeBDiagCursor), (('bottom', 'left'), Qt.SizeBDiagCursor),
        ):
            self.handles[edges] = ResizeHandle(
                self, edges, cursor, resize_reading=('bottom' in edges)
            )
        self.capture_bottom_handle = ResizeHandle(self, ('bottom',), Qt.SizeVerCursor)
        self.timer = QTimer(self)
        self.timer.setInterval(250)
        self.timer.timeout.connect(self.scan)
        self.resize(560, 400)

    def _effective_reading_height(self):
        avail = max(self.MIN_CAPTURE_HEIGHT + self.MIN_READING_HEIGHT, self.height() - 84)
        return max(self.MIN_READING_HEIGHT, min(self.reading_height, avail - self.MIN_CAPTURE_HEIGHT))

    def capture_rect(self):
        reading_h = self._effective_reading_height()
        capture_h = max(self.MIN_CAPTURE_HEIGHT, self.height() - 84 - reading_h)
        return QRect(10, 44, self.width() - 20, capture_h)

    def toggle_expand_reading(self):
        hole_h = self.capture_rect().height()
        self.reading_height = 100 if self.reading_height >= 200 else 260
        self.expand_button.setText('↕ Thu gọn' if self.reading_height >= 200 else '↕ Mở rộng đọc')
        self.resize(self.width(), 84 + hole_h + self.reading_height)

    def resizeEvent(self, event):
        self.title.setText('KHUNG DỊCH · Kéo để di chuyển' if self.width() >= 480 else 'KHUNG DỊCH')
        self.title.setGeometry(12, 6, max(70, self.width() - 252), 30)
        self.scan_now_button.setGeometry(self.width() - 236, 4, 82, 34)
        self.pause_button.setGeometry(self.width() - 150, 4, 106, 34)
        self.close_button.setGeometry(self.width() - 42, 4, 36, 34)
        hole = self.capture_rect()
        reading_h = self._effective_reading_height()
        self.scroll.setGeometry(10, hole.bottom() + 10, self.width() - 20, reading_h)
        btn_w = 96 if self.width() >= 360 else 74
        self.expand_button.setText(
            ('↕ Thu gọn' if self.reading_height >= 200 else '↕ Mở rộng đọc')
            if self.width() >= 360
            else ('↕ Gọn' if self.reading_height >= 200 else '↕ Rộng')
        )
        self.image_button.setGeometry(10, self.height() - 28, 53, 22)
        self.state.setGeometry(69, self.height() - 28, max(50, self.width() - btn_w - 103), 22)
        self.expand_button.setGeometry(self.width() - btn_w - 28, self.height() - 28, btn_w, 22)
        self.grip.setGeometry(self.width() - 24, self.height() - 24, 22, 22)
        w, h, edge, corner = self.width(), self.height(), 10, 22
        areas = {
            ('left',): QRect(0, edge, edge, h - edge - corner),
            ('right',): QRect(w - edge, edge, edge, h - edge - corner),
            ('top',): QRect(edge, 0, w - 2 * edge, edge),
            ('bottom',): QRect(corner, h - edge, w - 2 * corner, edge),
            ('top', 'left'): QRect(0, 0, edge, edge),
            ('top', 'right'): QRect(w - edge, 0, edge, edge),
            ('bottom', 'left'): QRect(0, h - corner, corner, corner),
            ('bottom', 'right'): QRect(w - corner, h - corner, corner, corner),
        }
        for edges, handle in self.handles.items():
            handle.setGeometry(areas[edges])
            handle.raise_()
        self.expand_button.raise_()
        self.image_button.raise_()
        # Drag the purple lower border directly to fit a single line or a tall block.
        self.capture_bottom_handle.setGeometry(10, hole.bottom() + 1, w - 20, 8)
        self.capture_bottom_handle.raise_()
        # An actual window hole: underlying apps remain visible and clickable.
        self.refresh_mask()
        if self._last_hole_size != hole.size():
            self._last_hole_size = hole.size()
            self.invalidate()
        super().resizeEvent(event)

    def moveEvent(self, event):
        self.invalidate()
        super().moveEvent(event)

    def refresh_mask(self):
        mask = QRegion(self.rect())
        if self.snapshot is None:
            mask = mask.subtracted(QRegion(self.capture_rect()))
        self.setMask(mask)
        self.update()

    def capture_snapshot(self):
        self.invalidate()
        self.snapshot_mode = True
        self.scan(force=True)

    def save_snapshot(self):
        if self.snapshot is None:
            self.state.setText('Dùng “Thay chữ trong vùng ảnh” trước khi lưu')
            return
        path, _ = QFileDialog.getSaveFileName(self, 'Lưu ảnh đã dịch', 'tranlate.png', 'PNG (*.png)')
        if path and not self.snapshot.save(path, 'PNG'):
            self.state.setText('Không lưu được ảnh')

    def remember_block(self):
        if not self.snapshot_blocks:
            self.state.setText('Chụp ảnh để chọn đoạn cần sửa')
            return
        labels = [f"{i + 1}. {b['text']}" for i, b in enumerate(self.snapshot_blocks)]
        label, ok = QInputDialog.getItem(self, 'Ghi nhớ', 'Đoạn gốc', labels, 0, False)
        if not ok:
            return
        block = self.snapshot_blocks[labels.index(label)]
        value, ok = QInputDialog.getMultiLineText(self, 'Ghi nhớ cách dịch', 'Bản dịch', block['translation'])
        if not ok or not value.strip():
            return
        src, tgt = self.snapshot_languages
        try:
            remember(block['text'], value, src, tgt)
        except OSError as error:
            self.state.setText(str(error))
            return
        self.state.setText('Đã ghi nhớ. Dùng “Thay chữ trong vùng ảnh” để dịch lại.')

    def invalidate(self):
        self.snapshot = None
        self.snapshot_blocks = []
        self.snapshot_mode = False
        self.refresh_mask()
        self.generation += 1
        self.busy = False
        self.next_request = 0.0
        self._last_sample = None
        self.signature = self.submitted_signature = None
        self.changed_at = time.monotonic()
        self.result.setText('Đang chờ vùng chữ ổn định…')

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor('#1b1e2b'))
        if self.snapshot is not None:
            painter.drawImage(self.capture_rect(), self.snapshot)
        painter.setPen(QPen(QColor('#b5a5ff'), 3))
        painter.drawRect(self.capture_rect().adjusted(-3, -3, 3, 3))
        painter.fillRect(QRect(self.width() // 2 - 22, self.height() - 5, 44, 3), QColor('#454c66'))

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and event.position().y() < 42:
            self.drag_offset = event.globalPosition().toPoint() - self.pos()

    def mouseMoveEvent(self, event):
        if self.drag_offset is not None and event.buttons() & Qt.LeftButton:
            self.move(event.globalPosition().toPoint() - self.drag_offset)

    def mouseReleaseEvent(self, event):
        self.drag_offset = None

    def showEvent(self, event):
        if self.paused:
            self.paused = False
            self.pause_button.setText('Tạm dừng')
        self.invalidate()
        self.state.setText('Đang theo dõi vùng chữ')
        self.timer.start()
        super().showEvent(event)

    def closeEvent(self, event):
        self.timer.stop()
        self.invalidate()
        super().closeEvent(event)

    def toggle_pause(self):
        self.paused = not self.paused
        self.pause_button.setText('Tiếp tục' if self.paused else 'Tạm dừng')
        if self.paused:
            self.generation += 1
            self.busy = False
            if self.result.text() == 'Đang chờ vùng chữ ổn định…':
                self.result.setText('Đã tạm dừng. Bấm "Dịch ngay" hoặc "Tiếp tục" để dịch vùng ảnh này.')
            self.state.setText('Đã tạm dừng')
        else:
            self.invalidate()
            self.state.setText('Đang theo dõi vùng chữ')

    def force_scan(self):
        if self.paused:
            self.paused = False
            self.pause_button.setText('Tạm dừng')
        self.invalidate()
        self.changed_at = time.monotonic() - 1.0
        self.scan(force=True)

    def _compute_scene_signature(self, pixmap):
        sample = pixmap.toImage().scaled(64, 32, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
        raw = bytes(sample.constBits())
        step = max(1, len(raw) // (64 * 32))
        quantized = bytes(raw[i] >> 4 for i in range(0, len(raw), step))[:2048]
        if (
            self.signature is not None
            and self._last_sample is not None
            and len(quantized) == len(self._last_sample)
        ):
            diff = sum(1 for a, b in zip(quantized, self._last_sample) if abs(a - b) > 1)
            if diff / max(1, len(quantized)) < 0.08:
                return self.signature
        self._last_sample = quantized
        return hashlib.sha256(quantized).digest()

    @staticmethod
    def _translate_region(key, model, blob, glossary, source_language, target_language, provider, base_url):
        if not key and provider_requires_key(provider, base_url):
            raise APIError('Nhập API key cho nhà cung cấp đã chọn.')
        client = create_client(key, model, source_language, target_language, provider, base_url)
        return client.translate_text('\n'.join(b['text'] for b in extract_image_blocks(blob)), glossary)

    @staticmethod
    def translate_snapshot(key, model, blob, glossary, source_language, target_language, provider, base_url):
        if not key and provider_requires_key(provider, base_url):
            raise APIError('Nhập API key cho nhà cung cấp đã chọn.')
        client = create_client(key, model, source_language, target_language, provider, base_url)
        blocks = []
        context = []
        for block in extract_image_blocks(blob):
            value = client.translate_text(block['text'], glossary, '\n'.join(context[-3:]))
            context.append(block['text'])
            if value.get('translation'):
                blocks.append(dict(block, translation=value['translation']))
        return {'blocks': blocks, 'translation': '\n'.join(b['translation'] for b in blocks)}

    def show_snapshot(self, blob, blocks, languages):
        image = render_translated_image(blob, blocks)
        if not blocks or image.isNull():
            return
        self.snapshot = image
        self.snapshot_blocks = blocks
        self.snapshot_languages = languages
        self.refresh_mask()

    def scan(self, force=False):
        if self.paused or not self.isVisible() or self.owner.quitting:
            return
        if self.drag_offset is not None or self.capture_bottom_handle.origin is not None or any(
                handle.origin is not None for handle in self.handles.values()):
            return
        if not self.owner.consent.isChecked():
            self.state.setText('Đã dừng gửi ảnh · bật lại quyền gửi dữ liệu ở bảng chính')
            return
        if self.snapshot is not None or (self.snapshot_mode and not force):
            return
        if self.busy and not force:
            return
        hole = self.capture_rect()
        absolute = QRect(self.mapToGlobal(hole.topLeft()), hole.size())
        screen = QGuiApplication.screenAt(absolute.center())
        if screen is None or not screen.geometry().contains(absolute):
            self.state.setText('Đặt toàn bộ vùng đọc trong cùng một màn hình')
            return
        origin = absolute.topLeft() - screen.geometry().topLeft()
        pixmap = screen.grabWindow(0, origin.x(), origin.y(), hole.width(), hole.height())
        if pixmap.isNull():
            self.state.setText('Không chụp được vùng màn hình này')
            return
        signature = self._compute_scene_signature(pixmap)
        now = time.monotonic()
        if signature != self.signature:
            self.signature = signature
            self.changed_at = now
            self.generation += 1
        if not force and (
            self.busy
            or signature == self.submitted_signature
            or now < self.next_request
            or now - self.changed_at < 0.25
        ):
            return
        blob = QByteArray()
        buffer = QBuffer(blob)
        buffer.open(QIODevice.WriteOnly)
        if pixmap.width() > 1600 or pixmap.height() > 1600:
            pixmap = pixmap.scaled(1600, 1600, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        pixmap.save(buffer, 'PNG')
        buffer.close()
        key = self.owner.key()
        api_options = options_from_settings(self.owner.settings)
        model = api_options['model']
        glossary = str(self.owner.settings.value('glossary', ''))
        source_language = str(self.owner.settings.value('source_language', 'auto'))
        target_language = str(self.owner.settings.value('target_language', 'vi'))
        generation = self.generation
        snapshot_mode = self.snapshot_mode
        image_bytes = bytes(blob)
        self.busy = True
        self.submitted_signature = signature
        self.next_request = now + 2.0
        self.state.setText('Đang đọc và dịch vùng ảnh…')

        def valid():
            return (generation == self.generation and self.isVisible() and not self.paused
                    and self.owner.consent.isChecked()
                    and options_from_settings(self.owner.settings) == api_options
                    and source_language == str(self.owner.settings.value('source_language', 'auto'))
                    and target_language == str(self.owner.settings.value('target_language', 'vi')))

        def done(value):
            if valid():
                self.result.setText(value.get('translation') or 'Không tìm thấy chữ rõ ràng trong vùng này.')
                if snapshot_mode:
                    self.show_snapshot(image_bytes, value.get('blocks', []), (source_language, target_language))
                self.result.setToolTip('')
                self.state.setToolTip(value.get('source', ''))
                detected = value.get('detected_language')
                status = ('Đã phát hiện: ' + language_name(detected)) if detected else 'Đã dịch'
                self.state.setText(status + ' → ' + language_name(target_language))
                self.owner.update_detected_language(value)

        def failed(message):
            if valid():
                self.result.setText(message)
                self.state.setText('Thử lại sau 3 giây hoặc bấm "Dịch ngay"')
                self.submitted_signature = None
                self.next_request = time.monotonic() + 3

        translate = self.translate_snapshot if snapshot_mode else self._translate_region
        task = self.owner.job(lambda: translate(
            key, model, image_bytes, glossary, source_language, target_language,
            api_options['provider'], api_options['base_url']), done)
        task.error.connect(failed)
        task.finished.connect(self.request_finished)

    def request_finished(self):
        self.busy = False
