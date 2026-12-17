"""Tranlate desktop. Start is explicit; there is no automatic recording."""
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import sys
import time
from datetime import datetime

from keyring.backends.Windows import WinVaultKeyring
from PySide6.QtCore import (Qt, QTimer, QByteArray, QBuffer, QIODevice, QRect, QPoint,
                           QSettings, QAbstractNativeEventFilter, Signal, QUrl, QObject, QEvent)
from PySide6.QtGui import QColor, QPainter, QPen, QPixmap, QIcon, QCursor, QGuiApplication, QFont, QDesktopServices
from PySide6.QtWidgets import (QApplication, QMainWindow, QWidget, QLabel, QPushButton,
    QVBoxLayout, QHBoxLayout, QGridLayout, QFrame, QLineEdit, QComboBox, QPlainTextEdit,
    QSlider, QProgressBar, QCheckBox, QFileDialog, QMessageBox, QSystemTrayIcon, QMenu,
    QDialog, QDialogButtonBox, QStyle, QScrollArea, QSizeGrip, QSizePolicy, QFontComboBox, QColorDialog, QAbstractSpinBox)

from core import Gemini, text_similarity
from providers import PROVIDERS, create_client, credential_account, extract_image_blocks, options_from_settings, provider_requires_key
from provider_dialog import ProviderDialog
from tts import TTSPlayer
from workers import Task, Translator, output_devices
from lens import TranslationLens
from languages import LANGUAGES, TTS_VOICES, language_name
from responsive import ResponsiveRow
from player_sync import list_browser_tabs, launch_browser_with_cdp
from quick_actions import (
    CompareTranslateDialog,
    InPlaceImageDialog,
    SmartTranslateDialog,
    build_active_client,
    capture_selected_text,
    is_single_word_query,
    paste_replacement_text,
    translate_ocr_screenshot,
    translate_text_preserving_lines,
)

STYLE = '''
QWidget {background:#11131b; color:#e8eaf2; font-family:'Segoe UI'; font-size:13px;}
QMainWindow {background:#11131b;}
QLabel#muted {color:#969db1;} QLabel#title {font-size:29px; font-weight:700;}
QLabel#eyebrow {color:#aa9aff; font-size:11px; font-weight:700;}
QFrame#card {background:#1b1e2b; border:1px solid #2b3041; border-radius:16px;}
QFrame#card QLabel {background:transparent;}
QPushButton {background:#292e40; border:1px solid #363d54; border-radius:9px; padding:10px 16px; font-weight:600;}
QPushButton:hover {background:#383f59;} QPushButton:disabled {color:#686e80; background:#1d2130;}
QPushButton#primary {background:#9c86ff; color:#11131b; border:0;}
QPushButton#primary:hover {background:#b5a5ff;}
QPushButton#consent {border:2px solid #aa9aff; color:#ffffff; text-align:left; min-height:30px;}
QPushButton#consent:checked {background:#335b49; border:2px solid #74deb0;}
QLineEdit,QComboBox,QPlainTextEdit {background:#131722; border:1px solid #363d54; border-radius:8px; padding:9px; selection-background-color:#7660c9;}
QComboBox QAbstractItemView {background:#202638; selection-background-color:#56488a;}
QProgressBar {border:0; background:#292e40; border-radius:3px; max-height:6px;}
QProgressBar::chunk {background:#9c86ff; border-radius:3px;}
QSlider::groove:horizontal {height:4px; background:#363d54;}
QSlider::handle:horizontal {background:#b5a5ff; width:14px; margin:-5px 0; border-radius:7px;}
QCheckBox {spacing:9px;} QMenu {background:#1b1e2b; padding:6px;}
QMenu::item {padding:8px 20px;} QMenu::item:selected {background:#383f59;}
QScrollArea {border:0; background:transparent;}
QScrollBar:vertical {background:transparent; width:6px; margin:2px;}
QScrollBar::handle:vertical {background:#454c66; border-radius:3px; min-height:24px;}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {height:0px;}
QToolTip {background:#292e40; color:white; border:0;}
'''

OVERLAY_COLORS = {
    'Trắng sáng': '#ffffff',
    'Vàng Trancy': '#fde047',
    'Xanh Cyan': '#67e8f9',
    'Xanh Mint': '#86efac',
}


class NoWheelFilter(QObject):
    """Ignore mouse wheel events on dropdowns, sliders, and spinboxes so scrolling never alters settings."""
    def eventFilter(self, watched, event):
        if event.type() == QEvent.Wheel and isinstance(watched, (QComboBox, QSlider, QAbstractSpinBox)):
            event.ignore()
            return True
        return super().eventFilter(watched, event)


def label(text, name=None):
    widget = QLabel(text)
    widget.setWordWrap(True)
    widget.setTextFormat(Qt.PlainText)
    if name:
        widget.setObjectName(name)
    return widget


class SubtitleItemWidget(QFrame):
    """
    A single bilingual utterance block inside the Trancy / NewTranx scrollable stream:
      - History items: balanced, clean typography (#c0c7df source, #8e98b8 translation)
      - Active item (bottom): highlighted with a crisp vertical left accent bar (like Trancy Image 1)
        and bright bold text.
    """
    def __init__(self, source_text: str, target_text: str, is_active: bool = True,
                 is_partial: bool = False, src_size: int = 16, tgt_size: int = 17,
                 tgt_color: str = '#ffffff', display_mode: str = 'bilingual', parent=None):
        super().__init__(parent)
        self.source_text = source_text
        self.target_text = target_text
        self.is_active = is_active
        self.is_partial = is_partial

        self.setObjectName('subItem')
        self.main_layout = QVBoxLayout(self)
        self.main_layout.setContentsMargins(14, 7, 10, 7)
        self.main_layout.setSpacing(4)

        self.src_label = QLabel(source_text)
        self.src_label.setWordWrap(True)
        self.src_label.setTextFormat(Qt.PlainText)
        self.src_label.setTextInteractionFlags(Qt.TextSelectableByMouse)

        self.tgt_label = QLabel(target_text)
        self.tgt_label.setWordWrap(True)
        self.tgt_label.setTextFormat(Qt.PlainText)
        self.tgt_label.setTextInteractionFlags(Qt.TextSelectableByMouse)

        self.main_layout.addWidget(self.src_label)
        self.main_layout.addWidget(self.tgt_label)
        self.apply_style(is_active, is_partial, src_size, tgt_size, tgt_color, display_mode)

    def set_texts(self, source_text: str, target_text: str):
        self.source_text = source_text
        self.target_text = target_text
        self.src_label.setText(source_text)
        self.tgt_label.setText(target_text)

    def apply_style(self, is_active: bool, is_partial: bool, src_size: int, tgt_size: int,
                    tgt_color: str, display_mode: str):
        self.is_active = is_active
        self.is_partial = is_partial

        # Visibility by display_mode: 'bilingual' | 'target_only' | 'source_only'
        self.src_label.setVisible(display_mode in ('bilingual', 'source_only') and bool(self.source_text))
        self.tgt_label.setVisible(display_mode in ('bilingual', 'target_only') and bool(self.target_text))

        if is_active:
            bar_color = '#f59e0b' if is_partial else '#94a3b8'
            self.setStyleSheet(
                f'QFrame#subItem {{background:rgba(255,255,255,8); border-left:3px solid {bar_color}; '
                f'border-top-right-radius:6px; border-bottom-right-radius:6px;}}'
            )
            self.src_label.setStyleSheet(
                f'color:#ffffff; font-size:{src_size}px; font-weight:700; background:transparent;'
            )
            active_tgt_color = '#cbd5e1' if is_partial else tgt_color
            weight = '500' if is_partial else '600'
            self.tgt_label.setStyleSheet(
                f'color:{active_tgt_color}; font-size:{tgt_size}px; font-weight:{weight}; background:transparent;'
            )
        else:
            # Muted historical sentences above active sentence (matches Trancy Image 1 & NewTranx Image 3)
            self.setStyleSheet('QFrame#subItem {background:transparent; border-left:3px solid transparent;}')
            hist_src_size = max(12, src_size - 1)
            hist_tgt_size = max(12, tgt_size - 1)
            self.src_label.setStyleSheet(
                f'color:#b0b7cf; font-size:{hist_src_size}px; font-weight:500; background:transparent;'
            )
            self.tgt_label.setStyleSheet(
                f'color:#848da8; font-size:{hist_tgt_size}px; font-weight:400; background:transparent;'
            )


class Overlay(QWidget):
    """
    Trancy & NewTranx-inspired customizable, freely-resizable floating subtitle window.
    Supports:
      - 8-direction edge/corner mouse drag resizing + bottom-right QSizeGrip
      - Scrollable Bilingual Stream mode (Trancy / NewTranx style) & Compact 2-Line Cinema mode
      - Top control bar with Live Timer, Pause/Resume toggle, Mode selector, and Settings drawer
      - Full customization of source font size, target font size, background opacity, and text color
    """
    pause_toggled = Signal(bool)
    reveal_main = Signal()
    appearance_changed = Signal()

    RESIZE_MARGIN = 10

    def __init__(self, settings: QSettings | None = None):
        super().__init__(None, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setMouseTracking(True)
        self.settings = settings or QSettings('Tranlate', 'Desktop')

        # Customization state (balanced Trancy defaults: 16px source, 17px target)
        self.base_font_size = int(self.settings.value('trancy_tgt_font', 17))
        self.src_font_size = int(self.settings.value('trancy_src_font', 16))
        self.bg_alpha = int(self.settings.value('bg_alpha', 238))
        self.target_color = str(self.settings.value('target_color', '#e2e8f0'))
        self.font_family = str(self.settings.value('subtitle_font_family', 'Segoe UI'))
        self.background_color = str(self.settings.value('subtitle_background_color', '#0e1018'))
        self.display_mode = str(self.settings.value('display_mode', 'bilingual'))  # 'bilingual', 'target_only', 'source_only'
        self.layout_mode = str(self.settings.value('layout_mode', 'stream'))       # 'stream' (Trancy/NewTranx) or 'compact'
        self.is_paused = False
        self.session_started_at = None

        # Geometry & resize state
        self.setMinimumSize(380, 140)
        saved_w = int(self.settings.value('overlay_w', 740))
        saved_h = int(self.settings.value('overlay_h', 340))
        self.resize(max(380, saved_w), max(140, saved_h))
        self._drag_pos = None
        self._resize_edges = 0
        self._resize_start_geom = None
        self._resize_start_mouse = None

        # Main outer container
        self.panel = QFrame(self)
        self.panel.setObjectName('subtitlePanel')
        self.panel.setMouseTracking(True)
        root_layout = QVBoxLayout(self)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.addWidget(self.panel)

        inner = QVBoxLayout(self.panel)
        inner.setContentsMargins(20, 12, 20, 12)
        inner.setSpacing(8)

        # ── 1. Top Toolbar (NewTranx / Trancy style) ──
        header = QHBoxLayout()
        header.setSpacing(8)

        self.timer_label = QLabel('⏱ 00:00:00')
        self.timer_label.setStyleSheet('color:#b6bbce; font-size:12px; font-weight:600; padding:2px 6px;')
        header.addWidget(self.timer_label)

        self.pause_btn = QPushButton('⏸ Pause')
        self.pause_btn.setFixedHeight(26)
        self.pause_btn.setCursor(Qt.PointingHandCursor)
        self.pause_btn.setStyleSheet(
            'QPushButton {background:#e2e8f0; color:#0f172a; border:0; border-radius:6px; padding:2px 10px; font-size:12px; font-weight:700;}'
            'QPushButton:hover {background:#ffffff;}'
        )
        self.pause_btn.clicked.connect(self._toggle_pause)
        header.addWidget(self.pause_btn)

        self.state = label('Nhận diện thông minh  ·  Trung → Việt', 'eyebrow')
        self.state.setStyleSheet('color:#94a3b8; font-size:12px; font-weight:600; padding-left:6px;')
        header.addWidget(self.state, 1)

        # Quick mode buttons on top-right
        btn_style = (
            'QPushButton {background:rgba(255,255,255,16); color:#e2e8f0; border:1px solid rgba(255,255,255,26); '
            'border-radius:6px; padding:2px 9px; font-size:12px; font-weight:600;}'
            'QPushButton:hover {background:rgba(156,134,255,55); border-color:#9c86ff;}'
        )

        self.mode_btn = QPushButton(self._display_mode_label())
        self.mode_btn.setFixedHeight(26)
        self.mode_btn.setCursor(Qt.PointingHandCursor)
        self.mode_btn.setToolTip('Chuyển đổi: Song ngữ / Chỉ bản dịch / Chỉ nguyên văn')
        self.mode_btn.setStyleSheet(btn_style)
        self.mode_btn.clicked.connect(self._cycle_display_mode)
        header.addWidget(self.mode_btn)

        self.layout_btn = QPushButton('📜 Cuộn Trancy' if self.layout_mode == 'stream' else '🎬 Gọn 2 dòng')
        self.layout_btn.setFixedHeight(26)
        self.layout_btn.setCursor(Qt.PointingHandCursor)
        self.layout_btn.setToolTip('Đổi kiểu hiển thị: Khung cuộn lịch sử (Trancy/NewTranx) hoặc Phụ đề gọn 2 dòng')
        self.layout_btn.setStyleSheet(btn_style)
        self.layout_btn.clicked.connect(self._toggle_layout_mode)
        header.addWidget(self.layout_btn)

        self.dock_btn = QPushButton('⬆ Đỉnh')
        self.dock_btn.setFixedHeight(26)
        self.dock_btn.setCursor(Qt.PointingHandCursor)
        self.dock_btn.setToolTip('Chuyển nhanh khung nổi lên Đỉnh màn hình (không che phụ đề gốc) hoặc xuống Đáy')
        self.dock_btn.setStyleSheet(btn_style)
        self.dock_btn.clicked.connect(self._toggle_dock_position)
        header.addWidget(self.dock_btn)

        self.gear_btn = QPushButton('⚙')
        self.gear_btn.setFixedSize(28, 26)
        self.gear_btn.setCursor(Qt.PointingHandCursor)
        self.gear_btn.setToolTip('Tùy chỉnh cỡ chữ, màu sắc, độ trong suốt ngay trên khung')
        self.gear_btn.setStyleSheet(btn_style)
        self.gear_btn.clicked.connect(self._toggle_drawer)
        header.addWidget(self.gear_btn)

        self.main_btn = QPushButton('🗔')
        self.main_btn.setFixedSize(28, 26)
        self.main_btn.setCursor(Qt.PointingHandCursor)
        self.main_btn.setToolTip('Mở bảng điều khiển chính Tranlate')
        self.main_btn.setStyleSheet(btn_style)
        self.main_btn.clicked.connect(self.reveal_main.emit)
        header.addWidget(self.main_btn)

        hide_btn = QPushButton('✕')
        hide_btn.setFixedSize(28, 26)
        hide_btn.setCursor(Qt.PointingHandCursor)
        hide_btn.setToolTip('Ẩn khung phụ đề nổi')
        hide_btn.setStyleSheet(btn_style)
        hide_btn.clicked.connect(self.hide)
        header.addWidget(hide_btn)

        inner.addLayout(header)

        # ── 2. Collapsible Customization Drawer (Trancy Style Settings) ──
        self.drawer = QFrame()
        self.drawer.setObjectName('overlayDrawer')
        self.drawer.setStyleSheet(
            'QFrame#overlayDrawer {background:rgba(18,20,30,230); border:1px solid #363d54; border-radius:10px;}'
            'QLabel {font-size:12px; color:#cbd5e1; background:transparent;}'
        )
        drawer_layout = QHBoxLayout(self.drawer)
        drawer_layout.setContentsMargins(12, 8, 12, 8)
        drawer_layout.setSpacing(10)

        drawer_layout.addWidget(QLabel('Cỡ chữ gốc:'))
        self.src_slider = QSlider(Qt.Horizontal)
        self.src_slider.setRange(12, 28)
        self.src_slider.setValue(self.src_font_size)
        self.src_slider.setFixedWidth(75)
        self.src_slider.valueChanged.connect(self._on_drawer_changed)
        drawer_layout.addWidget(self.src_slider)

        drawer_layout.addWidget(QLabel('Cỡ bản dịch:'))
        self.tgt_slider = QSlider(Qt.Horizontal)
        self.tgt_slider.setRange(13, 34)
        self.tgt_slider.setValue(self.base_font_size)
        self.tgt_slider.setFixedWidth(75)
        self.tgt_slider.valueChanged.connect(self._on_drawer_changed)
        drawer_layout.addWidget(self.tgt_slider)

        drawer_layout.addWidget(QLabel('Độ đậm nền:'))
        self.alpha_slider = QSlider(Qt.Horizontal)
        self.alpha_slider.setRange(90, 252)
        self.alpha_slider.setValue(self.bg_alpha)
        self.alpha_slider.setFixedWidth(75)
        self.alpha_slider.valueChanged.connect(self._on_drawer_changed)
        drawer_layout.addWidget(self.alpha_slider)

        self.color_combo = QComboBox()
        for cname, chex in OVERLAY_COLORS.items():
            self.color_combo.addItem(cname, chex)
        idx_c = self.color_combo.findData(self.target_color)
        if idx_c < 0:
            self.color_combo.addItem(self.target_color, self.target_color)
            idx_c = self.color_combo.count() - 1
        if idx_c >= 0:
            self.color_combo.setCurrentIndex(idx_c)
        self.color_combo.currentIndexChanged.connect(self._on_drawer_changed)
        self.color_combo.setFixedHeight(26)
        drawer_layout.addWidget(self.color_combo)

        clear_btn = QPushButton('🗑 Xóa')
        clear_btn.setFixedHeight(24)
        clear_btn.setStyleSheet(btn_style)
        clear_btn.clicked.connect(self.clear_entries)
        drawer_layout.addWidget(clear_btn)

        copy_btn = QPushButton('📋 Copy')
        copy_btn.setFixedHeight(24)
        copy_btn.setStyleSheet(btn_style)
        copy_btn.clicked.connect(self._copy_all)
        drawer_layout.addWidget(copy_btn)

        self.drawer.setVisible(False)
        inner.addWidget(self.drawer)

        # ── 3. Scrollable Bilingual Stream Container (Trancy / NewTranx View) ──
        self.scroll_area = QScrollArea()
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll_area.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.scroll_area.verticalScrollBar().rangeChanged.connect(
            lambda _min, max_val: self.scroll_area.verticalScrollBar().setValue(max_val)
        )
        self.stream_container = QWidget()
        self.stream_container.setStyleSheet('background:transparent;')
        self.stream_layout = QVBoxLayout(self.stream_container)
        self.stream_layout.setContentsMargins(2, 4, 6, 4)
        self.stream_layout.setSpacing(10)
        self.stream_layout.addStretch(1)
        self.scroll_area.setWidget(self.stream_container)
        inner.addWidget(self.scroll_area, 1)

        # ── 4. Compact 2-Line Cinema Container (and backward-compatible .source / .target) ──
        self.compact_container = QWidget()
        self.compact_container.setStyleSheet('background:transparent;')
        compact_layout = QVBoxLayout(self.compact_container)
        compact_layout.setContentsMargins(6, 4, 6, 4)
        compact_layout.setSpacing(4)
        self.source = label('你好，欢迎来到我的直播间。')
        self.target = label('Xin chào, chào mừng đến với buổi livestream của mình.')
        compact_layout.addWidget(self.source)
        compact_layout.addWidget(self.target)
        inner.addWidget(self.compact_container)

        # ── 5. Bottom Resize Hint & QSizeGrip ──
        bottom_bar = QHBoxLayout()
        bottom_bar.setContentsMargins(4, 0, 0, 0)
        self.hint_label = QLabel('Kéo cạnh hoặc góc bất kỳ để phóng to / thu nhỏ khung như Trancy')
        self.hint_label.setStyleSheet('color:rgba(160,170,195,115); font-size:11px; background:transparent;')
        bottom_bar.addWidget(self.hint_label)
        bottom_bar.addStretch(1)
        self.size_grip = QSizeGrip(self.panel)
        self.size_grip.setFixedSize(16, 16)
        self.size_grip.setStyleSheet('background:transparent;')
        bottom_bar.addWidget(self.size_grip, 0, Qt.AlignBottom | Qt.AlignRight)
        inner.addLayout(bottom_bar)

        # Stream item tracking
        self.items: list[SubtitleItemWidget] = []
        self._apply_panel_style()
        self._sync_layout_visibility()

        # Seed initial preview item
        self._upsert_stream_item(
            '你好，欢迎来到我的直播间。',
            'Xin chào, chào mừng đến với buổi livestream của mình.',
            is_partial=False,
        )

        # Position on screen (Default to Top-Center so it never covers Douyin/Bilibili bottom subtitles!)
        screen = QApplication.primaryScreen().availableGeometry()
        saved_x = self.settings.value('overlay_x')
        saved_y = self.settings.value('overlay_y')
        migrated_top = bool(self.settings.value('overlay_top_migrated', False, type=bool))
        if saved_x is not None and saved_y is not None and migrated_top:
            self.move(int(saved_x), int(saved_y))
        else:
            top_x = screen.center().x() - self.width() // 2
            top_y = screen.top() + 36
            self.move(top_x, top_y)
            self.settings.setValue('overlay_x', top_x)
            self.settings.setValue('overlay_y', top_y)
            self.settings.setValue('overlay_top_migrated', True)

        # Live clock timer for header
        self._clock = QTimer(self)
        self._clock.timeout.connect(self._tick_timer)
        self._clock.start(1000)

    def _toggle_dock_position(self):
        screen = QApplication.primaryScreen().availableGeometry()
        cx = screen.center().x() - self.width() // 2
        if self.y() < screen.center().y() - 50:
            # Move to bottom
            ny = screen.bottom() - self.height() - 48
            self.dock_btn.setText('⬇ Đáy')
        else:
            # Move to top (recommended so Douyin bottom subtitles are uncovered)
            ny = screen.top() + 36
            self.dock_btn.setText('⬆ Đỉnh')
        self.move(cx, ny)
        self.settings.setValue('overlay_x', cx)
        self.settings.setValue('overlay_y', ny)

    def start_session_timer(self):
        self.session_started_at = time.monotonic()
        self.is_paused = False
        self.pause_btn.setText('⏸ Pause')
        self._tick_timer()

    def stop_session_timer(self):
        self.session_started_at = None
        self.is_paused = False
        self.pause_btn.setText('⏸ Pause')

    def _tick_timer(self):
        if self.session_started_at is None or self.is_paused:
            return
        elapsed = max(0, int(time.monotonic() - self.session_started_at))
        hrs, rem = divmod(elapsed, 3600)
        mins, secs = divmod(rem, 60)
        self.timer_label.setText(f'⏱ {hrs:02d}:{mins:02d}:{secs:02d}')

    def _toggle_pause(self):
        self.is_paused = not self.is_paused
        self.pause_btn.setText('▶ Tiếp tục' if self.is_paused else '⏸ Pause')
        self.pause_toggled.emit(self.is_paused)

    def _display_mode_label(self) -> str:
        return {
            'bilingual': '🌐 Song ngữ',
            'target_only': '🇻🇳 Chỉ dịch',
            'source_only': '🇨🇳 Chỉ gốc',
        }.get(self.display_mode, '🌐 Song ngữ')

    def _cycle_display_mode(self):
        order = ['bilingual', 'target_only', 'source_only']
        idx = (order.index(self.display_mode) + 1) % len(order) if self.display_mode in order else 0
        self.display_mode = order[idx]
        self.settings.setValue('display_mode', self.display_mode)
        self.mode_btn.setText(self._display_mode_label())
        self.refresh_styles()

    def _toggle_layout_mode(self):
        self.layout_mode = 'compact' if self.layout_mode == 'stream' else 'stream'
        self.settings.setValue('layout_mode', self.layout_mode)
        self.layout_btn.setText('📜 Cuộn Trancy' if self.layout_mode == 'stream' else '🎬 Gọn 2 dòng')
        self._sync_layout_visibility()

    def _sync_layout_visibility(self):
        is_stream = (self.layout_mode == 'stream')
        self.scroll_area.setVisible(is_stream)
        self.compact_container.setVisible(not is_stream)
        self.refresh_styles()

    def _toggle_drawer(self):
        self.drawer.setVisible(not self.drawer.isVisible())

    def _on_drawer_changed(self):
        self.src_font_size = self.src_slider.value()
        self.base_font_size = self.tgt_slider.value()
        self.bg_alpha = self.alpha_slider.value()
        self.target_color = str(self.color_combo.currentData() or '#ffffff')
        self.settings.setValue('trancy_src_font', self.src_font_size)
        self.settings.setValue('trancy_tgt_font', self.base_font_size)
        self.settings.setValue('bg_alpha', self.bg_alpha)
        self.settings.setValue('target_color', self.target_color)
        self._apply_panel_style()
        self.refresh_styles()
        self.appearance_changed.emit()

    def _apply_panel_style(self):
        color = QColor(self.background_color)
        self.panel.setStyleSheet(
            f'QFrame#subtitlePanel {{background:rgba({color.red()},{color.green()},{color.blue()},{self.bg_alpha}); '
            f'border:1px solid rgba(120,130,175,90); border-radius:16px;}} '
            f'QLabel {{background:transparent;}}'
        )

    def refresh_styles(self):
        # Compact labels
        self.source.setVisible(self.display_mode in ('bilingual', 'source_only'))
        self.target.setVisible(self.display_mode in ('bilingual', 'target_only'))
        self.source.setStyleSheet(f'color:#b6bbce; font-size:{self.src_font_size}px; font-weight:500; background:transparent;')
        self.target.setStyleSheet(f'color:{self.target_color}; font-size:{self.base_font_size}px; font-weight:600; background:transparent;')
        family = self.font_family.replace('"', '').replace("'", '')
        for widget in (self.source, self.target):
            widget.setStyleSheet(widget.styleSheet() + f'font-family:"{family}";color:{self.target_color};')

        # Stream items
        n = len(self.items)
        for i, item in enumerate(self.items):
            is_last = (i == n - 1)
            item.apply_style(
                is_active=is_last,
                is_partial=(item.is_partial if is_last else False),
                src_size=self.src_font_size,
                tgt_size=self.base_font_size,
                tgt_color=self.target_color,
                display_mode=self.display_mode,
            )
            for widget in (item.src_label, item.tgt_label):
                widget.setStyleSheet(widget.styleSheet() + f'font-family:"{family}";color:{self.target_color};')

    def clear_entries(self):
        for item in self.items:
            self.stream_layout.removeWidget(item)
            item.deleteLater()
        self.items.clear()
        self.source.setText('')
        self.target.setText('')

    def _copy_all(self):
        lines = []
        for item in self.items:
            if item.source_text:
                lines.append(item.source_text)
            if item.target_text:
                lines.append(item.target_text)
            lines.append('')
        if lines:
            QGuiApplication.clipboard().setText('\n'.join(lines).strip())
            self.state.setText('Đã copy toàn bộ phụ đề vào Clipboard!')

    def _upsert_stream_item(self, source: str, target: str, is_partial: bool):
        src_clean = (source or '').strip()
        tgt_clean = (target or '').strip()
        if not src_clean and not tgt_clean:
            return

        if self.items:
            last = self.items[-1]
            # Replace in-place if the last item was a partial OR has near-identical source text
            if last.is_partial or (src_clean and last.source_text and text_similarity(src_clean, last.source_text) >= 0.80):
                last.set_texts(src_clean, tgt_clean)
                last.apply_style(
                    is_active=True,
                    is_partial=is_partial,
                    src_size=self.src_font_size,
                    tgt_size=self.base_font_size,
                    tgt_color=self.target_color,
                    display_mode=self.display_mode,
                )
                self._scroll_to_bottom()
                self.refresh_styles()
                return

            # Demote previous active item to historical style
            last.apply_style(
                is_active=False,
                is_partial=False,
                src_size=self.src_font_size,
                tgt_size=self.base_font_size,
                tgt_color=self.target_color,
                display_mode=self.display_mode,
            )

        new_item = SubtitleItemWidget(
            src_clean,
            tgt_clean,
            is_active=True,
            is_partial=is_partial,
            src_size=self.src_font_size,
            tgt_size=self.base_font_size,
            tgt_color=self.target_color,
            display_mode=self.display_mode,
        )
        # Insert before the stretch spacer? No, stretch is at index 0 so items stack cleanly toward bottom
        self.stream_layout.addWidget(new_item)
        self.items.append(new_item)

        # Keep up to 60 items in overlay history for smooth scrolling
        while len(self.items) > 60:
            old = self.items.pop(0)
            self.stream_layout.removeWidget(old)
            old.deleteLater()

        self._scroll_to_bottom()
        self.refresh_styles()

    def _scroll_to_bottom(self):
        QTimer.singleShot(10, lambda: self.scroll_area.verticalScrollBar().setValue(
            self.scroll_area.verticalScrollBar().maximum()
        ))

    def update_text(self, source, target, status='Trung → Việt', is_partial=False):
        self.source.setText(source)
        self.target.setText(target)
        color = '#cbd5e1' if is_partial else self.target_color
        weight = '500' if is_partial else '600'
        self.target.setStyleSheet(f'font-size:{self.base_font_size}px;font-weight:{weight};background:transparent;color:{color};')
        self.state.setText(status)
        self._upsert_stream_item(source, target, is_partial=is_partial)
        self.show()

    # ── 8-Direction Frameless Edge & Corner Resizing + Dragging ──
    def _hit_test_edges(self, pos: QPoint) -> int:
        m = self.RESIZE_MARGIN
        w, h = self.width(), self.height()
        edges = 0
        if pos.x() <= m:
            edges |= 1  # Left
        elif pos.x() >= w - m:
            edges |= 2  # Right
        if pos.y() <= m:
            edges |= 4  # Top
        elif pos.y() >= h - m:
            edges |= 8  # Bottom
        return edges

    def _update_cursor_for_edges(self, edges: int):
        if edges in (1 | 4, 2 | 8):
            self.setCursor(Qt.SizeFDiagCursor)
        elif edges in (2 | 4, 1 | 8):
            self.setCursor(Qt.SizeBDiagCursor)
        elif edges in (1, 2):
            self.setCursor(Qt.SizeHorCursor)
        elif edges in (4, 8):
            self.setCursor(Qt.SizeVerCursor)
        else:
            self.unsetCursor()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            pos = event.position().toPoint()
            edges = self._hit_test_edges(pos)
            if edges:
                self._resize_edges = edges
                self._resize_start_geom = self.geometry()
                self._resize_start_mouse = event.globalPosition().toPoint()
            else:
                self._resize_edges = 0
                self._drag_pos = event.globalPosition().toPoint() - self.pos()

    def mouseMoveEvent(self, event):
        global_pt = event.globalPosition().toPoint()
        if self._resize_edges and (event.buttons() & Qt.LeftButton):
            delta = global_pt - self._resize_start_mouse
            g = QRect(self._resize_start_geom)
            min_w, min_h = self.minimumWidth(), self.minimumHeight()
            if self._resize_edges & 1:  # Left
                new_left = g.left() + delta.x()
                if g.right() - new_left >= min_w:
                    g.setLeft(new_left)
            if self._resize_edges & 2:  # Right
                g.setWidth(max(min_w, g.width() + delta.x()))
            if self._resize_edges & 4:  # Top
                new_top = g.top() + delta.y()
                if g.bottom() - new_top >= min_h:
                    g.setTop(new_top)
            if self._resize_edges & 8:  # Bottom
                g.setHeight(max(min_h, g.height() + delta.y()))
            self.setGeometry(g)
            return

        if self._drag_pos is not None and (event.buttons() & Qt.LeftButton):
            self.move(global_pt - self._drag_pos)
            return

        edges = self._hit_test_edges(event.position().toPoint())
        self._update_cursor_for_edges(edges)

    def mouseReleaseEvent(self, event):
        if self._resize_edges or self._drag_pos is not None:
            self.settings.setValue('overlay_w', self.width())
            self.settings.setValue('overlay_h', self.height())
            self.settings.setValue('overlay_x', self.x())
            self.settings.setValue('overlay_y', self.y())
        self._resize_edges = 0
        self._drag_pos = None
        self.unsetCursor()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.settings.setValue('overlay_w', self.width())
        self.settings.setValue('overlay_h', self.height())



class Region(QWidget):
    selected = Signal(bytes)
    region_rect = Signal(object)
    dismissed = Signal()

    def __init__(self, screen, hint='Kéo để chọn & ghim vùng phụ đề tự động · Esc để hủy'):
        super().__init__(None, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.screen = screen
        self.hint = hint
        self.picture = screen.grabWindow(0)
        self.start = self.end = None
        self.setGeometry(screen.geometry())
        self.setCursor(Qt.CrossCursor)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.drawPixmap(self.rect(), self.picture)
        painter.fillRect(self.rect(), QColor(0, 0, 0, 110))
        painter.setPen(QColor('#ffffff'))
        painter.drawText(30, 40, self.hint)
        if self.start is not None:
            rect = QRect(self.start, self.end).normalized()
            painter.setPen(QPen(QColor('#b5a5ff'), 2))
            painter.drawRect(rect)

    def mousePressEvent(self, event):
        self.start = self.end = event.position().toPoint()

    def mouseMoveEvent(self, event):
        if self.start is not None:
            self.end = event.position().toPoint()
            self.update()

    def mouseReleaseEvent(self, event):
        if self.start is None:
            return
        rect = QRect(self.start, event.position().toPoint()).normalized().intersected(self.rect())
        if rect.width() < 8 or rect.height() < 8:
            self.close()
            return
        s_geom = self.screen.geometry()
        abs_rect = (s_geom.x() + rect.x(), s_geom.y() + rect.y(), rect.width(), rect.height())
        scale = self.picture.devicePixelRatio()
        image = self.picture.copy(QRect(round(rect.x()*scale), round(rect.y()*scale),
                                       round(rect.width()*scale), round(rect.height()*scale)))
        if max(image.width(), image.height()) > 2048:
            image = image.scaled(2048, 2048, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        data = QByteArray()
        buf = QBuffer(data)
        buf.open(QIODevice.WriteOnly)
        image.save(buf, 'PNG')
        self.region_rect.emit(abs_rect)
        self.selected.emit(bytes(data))
        self.close()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.close()

    def closeEvent(self, event):
        self.picture = QPixmap()
        self.dismissed.emit()
        event.accept()


class _KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ('vkCode', wintypes.DWORD),
        ('scanCode', wintypes.DWORD),
        ('flags', wintypes.DWORD),
        ('time', wintypes.DWORD),
        ('dwExtraInfo', ctypes.c_size_t),
    ]


class Hotkeys(QAbstractNativeEventFilter):
    def __init__(self, window):
        super().__init__()
        self.window = window
        self.registered = []
        self._ll_hook = None
        self._ll_proc = None
        self._lalt_down = False
        self._shift_down = False
        self._chord_armed = False
        self._chord_dirty = False
        self._bindings = {
            0x5451: (0x4003, ord('T'), self.window.region_capture),
            0x5452: (0x4003, ord('O'), self.window.toggle),
            0x5453: (0x4001, ord('V'), self.window.smart_translate_action),
            0x5454: (0x4001, ord('P'), self.window.compare_translate_action),
            0x5455: (0x4005, ord('S'), self.window.ocr_screenshot_capture),
            0x5456: (0x4005, ord('G'), self.window.image_in_place_capture),
        }
        for number, (mods, vk, _cb) in self._bindings.items():
            if ctypes.windll.user32.RegisterHotKey(None, number, mods, vk):
                self.registered.append(number)
        if '--smoke-test' not in sys.argv and os.environ.get('QT_QPA_PLATFORM') != 'offscreen':
            self._install_left_alt_shift_hook()

    def _install_left_alt_shift_hook(self):
        hook_type = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

        def callback(n_code, w_param, l_param):
            if n_code >= 0 and l_param:
                kb = _KBDLLHOOKSTRUCT.from_address(l_param)
                vk = kb.vkCode
                is_down = w_param in (0x0100, 0x0104)
                is_up = w_param in (0x0101, 0x0105)
                if vk == 0xA4:
                    if is_down:
                        self._lalt_down = True
                        if self._shift_down and not self._chord_dirty:
                            self._chord_armed = True
                    elif is_up:
                        if self._chord_armed and not self._chord_dirty:
                            self._chord_armed = False
                            QTimer.singleShot(0, self.window.silent_translate_action)
                        self._lalt_down = False
                        if not self._shift_down:
                            self._chord_dirty = False
                elif vk in (0xA0, 0xA1, 0x10):
                    if is_down:
                        self._shift_down = True
                        if self._lalt_down and not self._chord_dirty:
                            self._chord_armed = True
                    elif is_up:
                        if self._chord_armed and not self._chord_dirty:
                            self._chord_armed = False
                            QTimer.singleShot(0, self.window.silent_translate_action)
                        self._shift_down = False
                        if not self._lalt_down:
                            self._chord_dirty = False
                elif is_down and (self._lalt_down or self._shift_down):
                    self._chord_dirty = True
                    self._chord_armed = False
            return ctypes.windll.user32.CallNextHookEx(self._ll_hook, n_code, w_param, l_param)

        self._ll_proc = hook_type(callback)
        hmod = ctypes.windll.kernel32.GetModuleHandleW(None)
        self._ll_hook = ctypes.windll.user32.SetWindowsHookExW(13, self._ll_proc, hmod, 0)

    def nativeEventFilter(self, event_type, message):
        if bytes(event_type) in (b'windows_generic_MSG', b'windows_dispatcher_MSG'):
            msg = wintypes.MSG.from_address(int(message))
            if msg.message == 0x0312 and msg.wParam in self._bindings:
                QTimer.singleShot(0, self._bindings[msg.wParam][2])
                return True, 0
        return False, 0

    def release(self):
        for number in self.registered:
            ctypes.windll.user32.UnregisterHotKey(None, number)
        if self._ll_hook:
            ctypes.windll.user32.UnhookWindowsHookEx(self._ll_hook)
            self._ll_hook = None


class Window(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle('Tranlate · Dịch đa ngôn ngữ')
        self.setMinimumSize(400, 420)
        self.resize(920, 820)
        self.settings = QSettings('Tranlate', 'Desktop')
        self.worker = None
        self.jobs = []
        self.history = []
        self.quitting = False
        self.region = None
        self.lens = None
        self.overlay = Overlay(self.settings)
        self.overlay.pause_toggled.connect(self.on_overlay_pause_toggled)
        self.overlay.reveal_main.connect(self.reveal)
        self.tts = TTSPlayer(parent=self)
        self.icon = self.make_icon()
        self.setWindowIcon(self.icon)
        self.overlay.setWindowIcon(self.icon)
        outer = QWidget()
        root = QVBoxLayout(outer)
        root.setContentsMargins(16, 20, 16, 20)
        root.setSpacing(17)
        head = QHBoxLayout()
        titles = QVBoxLayout()
        titles.addWidget(label('TRANLATE  /  TRANCY EDITION', 'eyebrow'))
        titles.addWidget(label('Hiểu từng câu. Bắt từng ý.', 'title'))
        titles.addWidget(label('Dịch video, phụ đề và chữ trên màn hình', 'muted'))
        head.addLayout(titles, 1)
        key_button = QPushButton('⚙  API & từ vựng')
        key_button.clicked.connect(self.configure)
        head.addWidget(key_button)
        root.addLayout(head)

        card = QFrame()
        card.setObjectName('card')
        controls = QVBoxLayout(card)
        controls.setContentsMargins(14, 16, 14, 16)
        controls.setSpacing(13)
        controls.addWidget(label('NGUỒN DỊCH & TỐC ĐỘ PHẢN HỒI', 'eyebrow'))
        self.website_url = QLineEdit()
        self.website_url.setPlaceholderText('Dán URL YouTube, Douyin, Bilibili, MIT hoặc website khác')
        controls.addWidget(self.website_url)
        browser_buttons = ResponsiveRow(180, 2)
        self.open_website_button = QPushButton('Mở website để dịch')
        self.open_website_button.clicked.connect(self.open_translation_website)
        self.refresh_tabs_button = QPushButton('Tải danh sách tab')
        self.refresh_tabs_button.clicked.connect(self.refresh_browser_tabs)
        browser_buttons.addWidget(self.open_website_button)
        browser_buttons.addWidget(self.refresh_tabs_button)
        controls.addWidget(browser_buttons)
        self.browser_tabs = QComboBox()
        self.browser_tabs.addItem('Tự tìm tab có video', None)
        controls.addWidget(self.browser_tabs)
        self.browser_status = label('Chọn tab để đồng bộ phụ đề. Bật CC trên video nếu có. Âm thanh vẫn thu từ loa đã chọn.', 'muted')
        controls.addWidget(self.browser_status)
        self.capture_mode = QComboBox()
        self.capture_mode.addItem('Một tab · extension Tranlate (khuyên dùng)', 'one_tab')
        self.capture_mode.addItem('Toàn bộ loa · có thể lẫn ứng dụng khác', 'system_all')
        controls.addWidget(self.capture_mode)
        self.pair_code = QLineEdit()
        self.pair_code.setReadOnly(True)
        self.pair_code.setPlaceholderText('Bắt đầu dịch để lấy mã ghép nối extension')
        controls.addWidget(self.pair_code)
        extension_row = ResponsiveRow(190, 2)
        copy_pair = QPushButton('Sao chép mã ghép nối')
        copy_pair.clicked.connect(lambda: QApplication.clipboard().setText(self.pair_code.text()))
        extension_help = QPushButton('Cài extension / hướng dẫn')
        extension_help.clicked.connect(lambda: os.startfile(str(Path(__file__).parent / 'tab-extension')))
        extension_row.addWidget(copy_pair)
        extension_row.addWidget(extension_help)
        controls.addWidget(extension_row)
        controls.addWidget(label('ASR cục bộ: chọn ngôn ngữ nguồn Tiếng Trung. Audio dự phòng tùy API; OpenRouter/DeepSeek dùng CC, OCR hoặc ASR cục bộ.', 'muted'))
        line = QHBoxLayout()
        self.devices = QComboBox()
        self.devices.setMinimumWidth(0)
        line.addWidget(self.devices, 1)
        refresh = QPushButton('Làm mới')
        self.refresh_devices_button = refresh
        refresh.clicked.connect(self.refresh_devices)
        line.addWidget(refresh)
        self.devices.currentIndexChanged.connect(lambda: self.settings.setValue('device', self.devices.currentData()))
        controls.addLayout(line)
        controls.addWidget(label('Ưu tiên phụ đề có sẵn và OCR; dùng âm thanh khi cần.', 'muted'))
        language_row = ResponsiveRow(200, 2)
        self.source_language = QComboBox()
        self.source_language.setObjectName('source_language')
        self.source_language.setToolTip('Ngôn ngữ nguồn · chọn Tự phát hiện để tự nhận diện')
        self.source_language.addItem('Tự phát hiện ngôn ngữ', 'auto')
        self.target_language = QComboBox()
        self.target_language.setObjectName('target_language')
        self.target_language.setToolTip('Ngôn ngữ bản dịch')
        for code, name, _english in LANGUAGES:
            self.source_language.addItem(name, code)
            self.target_language.addItem(name, code)
        for combo, setting, default in ((self.source_language, 'source_language', 'auto'),
                                         (self.target_language, 'target_language', 'vi')):
            combo.setCurrentIndex(max(0, combo.findData(str(self.settings.value(setting, default)))))
        language_row.addWidget(self.source_language)
        language_row.addWidget(self.target_language)
        controls.addWidget(label('NGÔN NGỮ NGUỒN → NGÔN NGỮ ĐÍCH', 'eyebrow'))
        controls.addWidget(language_row)
        self.detected_language = label('Đã phát hiện: chờ nội dung cần dịch', 'muted')
        controls.addWidget(self.detected_language)
        row = QVBoxLayout()
        self.mode = QComboBox()
        self.mode.addItem('Nhanh · đoạn 1,9 giây', 1.95)
        self.mode.addItem('Cân bằng · đoạn 2,4 giây', 2.4)
        self.mode.addItem('Câu dài · đoạn 3 giây', 3.0)
        row.addWidget(self.mode, 1)
        controls.addLayout(row)

        tts_row = ResponsiveRow(190, 2)
        self.tts_enable = QCheckBox('Đọc bản dịch')
        self.tts_enable.setChecked(bool(self.settings.value('tts_enabled', False, type=bool)))
        self.tts_voice = QComboBox()
        for label_name, voice_id in TTSPlayer.VOICES.items():
            self.tts_voice.addItem(label_name, voice_id)
        saved_voice = str(self.settings.value('tts_voice', 'vi-VN-HoaiMyNeural'))
        idx_voice = self.tts_voice.findData(saved_voice)
        if idx_voice >= 0:
            self.tts_voice.setCurrentIndex(idx_voice)

        self.tts_speed = QComboBox()
        self.tts_speed.addItem('Tốc độ đọc +20%', '+20%')
        self.tts_speed.addItem('Tốc độ đọc +28%', '+28%')
        self.tts_speed.addItem('Tốc độ đọc +12%', '+12%')
        saved_speed = str(self.settings.value('tts_speed', '+20%'))
        idx_speed = self.tts_speed.findData(saved_speed)
        if idx_speed >= 0:
            self.tts_speed.setCurrentIndex(idx_speed)

        controls.addWidget(self.tts_enable)
        tts_row.addWidget(self.tts_voice, 1)
        tts_row.addWidget(self.tts_speed)
        controls.addWidget(tts_row)

        wf_row = ResponsiveRow(205, 2)
        self.browser_only_chk = QCheckBox('Ưu tiên âm thanh trình duyệt')
        self.browser_only_chk.setToolTip('Lọc theo hoạt động âm thanh; chưa phải thu âm cách ly theo tiến trình')
        self.browser_only_chk.setChecked(bool(self.settings.value('browser_only', True, type=bool)))
        self.browser_only_chk.toggled.connect(lambda c: self.settings.setValue('browser_only', c))
        self.auto_ocr_chk = QCheckBox('OCR tự theo dõi phụ đề')
        self.auto_ocr_chk.setChecked(bool(self.settings.value('auto_ocr', True, type=bool)))
        self.auto_ocr_chk.toggled.connect(lambda c: self.settings.setValue('auto_ocr', c))
        self.partial_chk = QCheckBox('Hiện bản dịch tạm')
        self.partial_chk.setChecked(bool(self.settings.value('emit_partials', True, type=bool)))
        self.partial_chk.toggled.connect(lambda c: self.settings.setValue('emit_partials', c))
        self.auto_min_chk = QCheckBox('Thu gọn bảng chính khi dịch')
        self.auto_min_chk.setChecked(bool(self.settings.value('auto_min_on_start', True, type=bool)))
        self.auto_min_chk.toggled.connect(lambda c: self.settings.setValue('auto_min_on_start', c))
        wf_row.addWidget(self.browser_only_chk)
        wf_row.addWidget(self.auto_ocr_chk)
        wf_row.addWidget(self.partial_chk)
        wf_row.addWidget(self.auto_min_chk)
        controls.addWidget(wf_row)
        self.pinned_ocr_rect = None

        def on_tts_toggle(checked):
            self.settings.setValue('tts_enabled', checked)
            self.tts.set_enabled(checked)
        self.tts_enable.toggled.connect(on_tts_toggle)
        self.tts.set_enabled(self.tts_enable.isChecked())

        def on_voice_change():
            v = self.tts_voice.currentData()
            self.settings.setValue('tts_voice', v)
            self.tts.set_voice(v)
        self.tts_voice.currentIndexChanged.connect(on_voice_change)
        self.tts.set_voice(self.tts_voice.currentData())

        def on_speed_change():
            s = self.tts_speed.currentData()
            self.settings.setValue('tts_speed', s)
            self.tts.set_rate(s)
        self.tts_speed.currentIndexChanged.connect(on_speed_change)
        self.tts.set_rate(self.tts_speed.currentData())
        self.consent = QPushButton('Cho phép gửi dữ liệu tới API đã chọn')
        self.consent.setToolTip('Gửi âm thanh, văn bản hoặc vùng ảnh được chọn đến dịch vụ dịch để xử lý')
        self.consent.setObjectName('consent')
        self.consent.setCheckable(True)
        self.consent.toggled.connect(lambda checked: self.consent.setText(
            'Đã cho phép gửi dữ liệu · Bấm để tắt' if checked else
            'Cho phép gửi dữ liệu tới API đã chọn'))
        controls.addWidget(self.consent)
        buttons = ResponsiveRow(180, 3)
        self.start_button = QPushButton('▶  Bắt đầu dịch')
        self.start_button.setObjectName('primary')
        self.start_button.clicked.connect(self.toggle)
        self.ocr_button = QPushButton('Khoanh vùng chữ')
        self.ocr_button.clicked.connect(self.region_capture)
        buttons.addWidget(self.start_button, 1)
        buttons.addWidget(self.ocr_button, 1)
        self.lens_button = QPushButton('Khung dịch màn hình')
        self.lens_button.setToolTip('Kéo khung qua chữ không copy được · dùng ngôn ngữ nguồn và đích đã chọn')
        self.lens_button.clicked.connect(self.open_translation_lens)
        buttons.addWidget(self.lens_button, 1)
        controls.addWidget(buttons)
        self.meter = QProgressBar()
        self.meter.setTextVisible(False)
        self.meter.setValue(0)
        controls.addWidget(self.meter)
        self.status = label('Sẵn sàng · chọn bộ dịch miễn phí, CLI sẵn trên máy hoặc nhập API key', 'muted')
        controls.addWidget(self.status)
        root.addWidget(card)

        quick_card = QFrame()
        quick_card.setObjectName('card')
        quick_box = QVBoxLayout(quick_card)
        quick_box.setContentsMargins(16, 14, 16, 14)
        quick_box.setSpacing(6)
        quick_box.addWidget(label('DỊCH NHANH & PHÍM TẮT TOÀN HỆ THỐNG', 'eyebrow'))

        quick_specs = (
            ('Dịch thông minh', 'Bôi đen một từ để mở thẻ từ; bôi đen văn bản để dịch; không bôi đen sẽ mở dịch nhập tay.', 'Alt V', self.smart_translate_action, 'smart_btn'),
            ('Dịch thầm lặng', 'Kích hoạt trong ô nhập: thay ngay phần bôi đen hoặc toàn bộ phần trước con trỏ tại chỗ.', 'Left Alt Shift', self.silent_translate_action, 'silent_btn'),
            ('Dịch so sánh', 'Tự điền phần bôi đen và so sánh bản dịch của nhiều bộ dịch song song (hoặc nhấn Enter để so sánh).', 'Alt P', self.compare_translate_action, 'compare_btn'),
            ('Dịch ảnh chụp màn hình OCR', 'Chọn vùng màn hình để chụp; chữ được trích xuất và dịch tự động toàn bộ từng dòng.', 'Alt Shift S', self.ocr_screenshot_capture, 'ocr_screen_btn'),
            ('Dịch trên ảnh', 'Dành cho chữ trên trang web, truyện tranh và hình ảnh: thay thế nguyên văn ngay tại chỗ, giữ nguyên bố cục.', 'Alt Shift G', self.image_in_place_capture, 'image_inplace_btn'),
        )
        keycap_style = (
            'QPushButton {background:#23283b; color:#e2e8f0; border:1px solid #353d58; '
            'border-radius:8px; padding:5px 10px; font-size:12px; font-weight:700;}'
            'QPushButton:hover {background:#323954; border-color:#8b74ff; color:#ffffff;}'
        )
        for idx_q, (q_title, q_desc, q_key, q_slot, q_attr) in enumerate(quick_specs):
            if idx_q > 0:
                sep = QFrame()
                sep.setFrameShape(QFrame.HLine)
                sep.setStyleSheet('background:#252a3b; max-height:1px; border:0;')
                quick_box.addWidget(sep)
            row_w = QWidget()
            row_w.setMinimumWidth(0)
            row_w.setStyleSheet('background:transparent;')
            row_l = QHBoxLayout(row_w)
            row_l.setContentsMargins(0, 6, 0, 6)
            row_l.setSpacing(10)
            text_col = QVBoxLayout()
            text_col.setSpacing(2)
            t_lbl = label(q_title)
            t_lbl.setStyleSheet('font-size:14px; font-weight:700; color:#f1f5f9; background:transparent;')
            t_lbl.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
            d_lbl = label(q_desc, 'muted')
            d_lbl.setStyleSheet('font-size:12px; color:#969db1; background:transparent;')
            d_lbl.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
            text_col.addWidget(t_lbl)
            text_col.addWidget(d_lbl)
            row_l.addLayout(text_col, 1)
            key_btn = QPushButton(q_key)
            key_btn.setCursor(Qt.PointingHandCursor)
            key_btn.setStyleSheet(keycap_style)
            key_btn.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
            key_btn.clicked.connect(q_slot)
            setattr(self, q_attr, key_btn)
            row_l.addWidget(key_btn, 0, Qt.AlignVCenter)
            quick_box.addWidget(row_w)
        root.addWidget(quick_card)

        preview = QFrame()
        preview.setObjectName('card')
        box = QVBoxLayout(preview)
        box.setContentsMargins(22, 18, 22, 18)
        box.addWidget(label('KHUNG PHỤ ĐỀ NỔI', 'eyebrow'))
        top = ResponsiveRow(175, 2)
        open_settings_btn = QPushButton('Tùy chỉnh khung')
        open_settings_btn.clicked.connect(self._show_overlay_settings)
        top.addWidget(open_settings_btn)
        show = QPushButton('Hiện / Ẩn phụ đề')
        show.clicked.connect(lambda: self.overlay.setVisible(not self.overlay.isVisible()))
        top.addWidget(show)
        box.addWidget(top)
        self.source = label('你好，欢迎来到我的直播间。', 'muted')
        self.target = label('Xin chào, chào mừng đến với buổi livestream của mình.')
        self.target.setStyleSheet('font-size:21px;font-weight:600; background:transparent;')
        box.addWidget(self.source)
        box.addWidget(self.target)
        box.addWidget(label('Mẹo: Bạn có thể nắm kéo 4 cạnh hoặc 4 góc của khung phụ đề nổi để phóng to như NewTranx/Trancy, hoặc bấm nút ⚙ ngay trên khung nổi.', 'muted'))
        sliders = QVBoxLayout()
        size_row = QHBoxLayout()
        size_row.addWidget(label('Cỡ chữ dịch'))
        self.font_size = QSlider(Qt.Horizontal)
        self.font_size.setRange(10, 60)
        self.font_size.setValue(int(self.settings.value('trancy_tgt_font', 17)))
        self.font_size.valueChanged.connect(self.appearance)
        size_row.addWidget(self.font_size, 1)
        self.font_size_value = QLabel(f'{self.font_size.value()} px')
        self.font_size_value.setMinimumWidth(50)
        size_row.addWidget(self.font_size_value)
        sliders.addLayout(size_row)
        opacity_row = QHBoxLayout()
        opacity_row.addWidget(label('Độ rõ khung'))
        self.opacity = QSlider(Qt.Horizontal)
        self.opacity.setRange(45, 100)
        self.opacity.setValue(int(self.settings.value('opacity', 98)))
        self.opacity.valueChanged.connect(self.appearance)
        opacity_row.addWidget(self.opacity, 1)
        self.opacity_value = QLabel(f'{self.opacity.value()}%')
        self.opacity_value.setMinimumWidth(50)
        opacity_row.addWidget(self.opacity_value)
        sliders.addLayout(opacity_row)
        box.addLayout(sliders)
        box.addWidget(label('Font chữ phụ đề', 'muted'))
        self.subtitle_font = QFontComboBox()
        self.subtitle_font.setCurrentFont(QFont(self.overlay.font_family))
        self.subtitle_font.currentFontChanged.connect(self.change_subtitle_font)
        box.addWidget(self.subtitle_font)
        colors = ResponsiveRow(150, 2)
        self.text_color_button = QPushButton('Màu chữ')
        self.background_color_button = QPushButton('Màu nền chữ')
        self.text_color_button.clicked.connect(lambda: self.choose_subtitle_color(False))
        self.background_color_button.clicked.connect(lambda: self.choose_subtitle_color(True))
        colors.addWidget(self.text_color_button)
        colors.addWidget(self.background_color_button)
        box.addWidget(colors)
        self.overlay.tgt_slider.setRange(10, 60)
        self.overlay.appearance_changed.connect(self.sync_appearance_controls)
        root.addWidget(preview)
        history_bar = QHBoxLayout()
        history_bar.addWidget(label('PHIÊN DỊCH', 'eyebrow'))
        history_bar.addStretch()
        save = QPushButton('Xuất .txt')
        save.clicked.connect(self.export_history)
        clear = QPushButton('Xóa phiên')
        clear.clicked.connect(self.clear_history)
        history_bar.addWidget(save)
        history_bar.addWidget(clear)
        root.addLayout(history_bar)
        self.transcript = QPlainTextEdit()
        self.transcript.setReadOnly(True)
        self.transcript.setPlaceholderText('Bản dịch sẽ xuất hiện ở đây và trong khung cuộn Trancy nổi.')
        self.transcript.setMinimumHeight(115)
        self.transcript.setMaximumBlockCount(1200)
        root.addWidget(self.transcript, 1)
        self.footer = label('Alt + V Dịch thông minh   •   Left Alt + Shift Dịch thầm lặng   •   Alt + P Dịch so sánh\nAlt + Shift + S Dịch OCR màn hình   •   Alt + Shift + G Dịch trên ảnh   •   Ctrl + Alt + O Bắt đầu/dừng   •   Ctrl + Alt + T Ghim phụ đề', 'muted')
        root.addWidget(self.footer)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setWidget(outer)
        self.setCentralWidget(scroll)
        self._no_wheel_filter = NoWheelFilter(self)
        app_inst = QApplication.instance()
        if app_inst:
            app_inst.installEventFilter(self._no_wheel_filter)
        for container in (outer, self.overlay):
            for ctrl_type in (QComboBox, QSlider, QAbstractSpinBox):
                for ctrl in container.findChildren(ctrl_type):
                    ctrl.setFocusPolicy(Qt.StrongFocus)
                    ctrl.installEventFilter(self._no_wheel_filter)
        for combo in outer.findChildren(QComboBox):
            combo.setMinimumWidth(0)
            combo.setMinimumContentsLength(8)
            combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
            combo.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.source_language.currentIndexChanged.connect(self.on_language_change)
        self.target_language.currentIndexChanged.connect(self.on_language_change)
        self.on_language_change()
        self.tray = QSystemTrayIcon(self.icon, self)
        self.tray.setToolTip('Tranlate · chưa thu âm')
        menu = QMenu()
        menu.addAction('Mở Tranlate', self.reveal)
        menu.addAction('Bắt đầu / Dừng', self.toggle)
        menu.addSeparator()
        menu.addAction('Dịch thông minh (Alt+V)', self.smart_translate_action)
        menu.addAction('Dịch so sánh (Alt+P)', self.compare_translate_action)
        menu.addAction('Dịch OCR màn hình (Alt+Shift+S)', self.ocr_screenshot_capture)
        menu.addAction('Dịch trên ảnh (Alt+Shift+G)', self.image_in_place_capture)
        menu.addAction('Ghim vùng chữ (Ctrl+Alt+T)', self.region_capture)
        menu.addSeparator()
        menu.addAction('Thoát', self.quit_app)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(lambda reason: self.reveal() if reason == QSystemTrayIcon.DoubleClick else None)
        self.tray.show()
        self.appearance()
        self.refresh_devices()
        self.capture_mode.currentIndexChanged.connect(self.update_capture_controls)
        self.update_capture_controls()
        self.hotkeys = Hotkeys(self) if sys.platform == 'win32' else None
        if self.hotkeys:
            QApplication.instance().installNativeEventFilter(self.hotkeys)
            if len(self.hotkeys.registered) < len(self.hotkeys._bindings):
                self.footer.setText(self.footer.text() + '\nMột phím tắt đang bị ứng dụng khác dùng. Hãy dùng nút trong cửa sổ.')

    def update_capture_controls(self):
        one_tab = self.capture_mode.currentData() == 'one_tab'
        self.devices.setEnabled(not one_tab)
        self.devices.setVisible(not one_tab)
        self.refresh_devices_button.setVisible(not one_tab)
        self.browser_tabs.setEnabled(not one_tab)
        self.browser_tabs.setVisible(not one_tab)
        self.refresh_tabs_button.setEnabled(not one_tab)
        self.refresh_tabs_button.setVisible(not one_tab)
        self.browser_only_chk.setEnabled(not one_tab)
        self.browser_only_chk.setVisible(not one_tab)
        self.pair_code.setVisible(one_tab)
        self.browser_status.setText(
            'Video có sub (YouTube, Bilibili, VTT) tự hiện trong trình duyệt. Video không sub (Douyin): bấm Bắt đầu dịch rồi bấm kết nối 1-click trên extension.' if one_tab else
            'Thu toàn bộ loa đã chọn; có thể lẫn Discord/TTS. Tab bên trên dùng để đồng bộ player.')

    def open_translation_website(self):
        url = self.website_url.text().strip()
        if url and '://' not in url:
            url = 'https://' + url
        if self.capture_mode.currentData() == 'one_tab':
            target = QUrl(url or 'https://www.douyin.com')
            if target.scheme() not in ('http', 'https') or not target.host():
                self.browser_status.setText('Nhập URL website http/https hợp lệ.')
                return
            QDesktopServices.openUrl(target)
            self.browser_status.setText('Trên tab vừa mở, bấm extension Tranlate và dán mã ghép nối của phiên dịch.')
            return
        if not launch_browser_with_cdp(url):
            self.browser_status.setText('Nhập URL http/https hợp lệ và cài Chrome hoặc Edge.')
            return
        self.browser_status.setText('Đã mở trình duyệt riêng cho dịch. Phát video, bật CC rồi chọn tab bên dưới.')
        QTimer.singleShot(1500, self.refresh_browser_tabs)

    def refresh_browser_tabs(self):
        if self.worker or self.quitting:
            return
        self.refresh_tabs_button.setEnabled(False)
        def fetch():
            try:
                return list_browser_tabs()
            except Exception:
                return []
        def loaded(tabs):
            previous = self.browser_tabs.currentData()
            self.browser_tabs.clear()
            self.browser_tabs.addItem('Tự tìm tab có video', None)
            for tab in tabs:
                self.browser_tabs.addItem(tab.get('title') or tab['url'], tab['id'])
                self.browser_tabs.setItemData(self.browser_tabs.count() - 1, tab['url'], Qt.ToolTipRole)
            self.browser_tabs.setCurrentIndex(max(0, self.browser_tabs.findData(previous)))
            self.browser_status.setText(f'Tìm thấy {len(tabs)} tab. Chọn tab cần dịch; với video nhúng, bật CC trong trình phát.'
                if tabs else 'Chưa kết nối. Dùng “Mở website để dịch”, rồi tải lại danh sách tab.')
        task = self.job(fetch, loaded)
        task.finished.connect(lambda: self.refresh_tabs_button.setEnabled(self.worker is None))

    def language_pair_label(self):
        return f'{language_name(self.source_language.currentData())} → {language_name(self.target_language.currentData())}'

    def update_detected_language(self, result):
        detected = result.get('detected_language')
        if detected:
            self.detected_language.setText('Đã phát hiện: ' + language_name(detected))

    def on_language_change(self):
        source = self.source_language.currentData()
        target = self.target_language.currentData()
        self.settings.setValue('source_language', source)
        self.settings.setValue('target_language', target)
        self.detected_language.setText('Đã phát hiện: chờ nội dung cần dịch')
        self.tts.stop()
        previous_voice = self.tts_voice.currentData()
        self.tts_voice.blockSignals(True)
        self.tts_voice.clear()
        if target == 'vi':
            for name, voice in TTSPlayer.VOICES.items():
                self.tts_voice.addItem(name, voice)
        else:
            self.tts_voice.addItem('Giọng đọc · ' + language_name(target), TTS_VOICES[target])
        self.tts_voice.setCurrentIndex(max(0, self.tts_voice.findData(previous_voice)))
        self.tts_voice.blockSignals(False)
        self.tts.set_voice(self.tts_voice.currentData())
        self.settings.setValue('tts_voice', self.tts_voice.currentData())
        self.overlay.state.setText(self.language_pair_label())
        if self.lens:
            self.lens.invalidate()
            self.lens.next_request = 0
            self.lens.state.setText(self.language_pair_label())

    def _show_overlay_settings(self):
        self.overlay.show()
        self.overlay.drawer.setVisible(True)
        self.overlay.raise_()

    def on_overlay_pause_toggled(self, is_paused: bool):
        if self.worker:
            self.worker.set_manual_pause(is_paused)
            if is_paused:
                self.tts.stop()
                self.status.setText('Đã tạm dừng dịch từ khung nổi · Bấm Tiếp tục trên khung để dịch tiếp')
                self.overlay.state.setText('ĐÃ TẠM DỪNG')
            else:
                self.status.setText('Đang tiếp tục dịch thời gian thực…')
                self.overlay.state.setText('ĐANG DỊCH REALTIME')

    def make_icon(self):
        for name in ('app_icon.ico', 'app_icon.png'):
            icon_path = Path(__file__).with_name(name)
            if icon_path.is_file():
                icon = QIcon(str(icon_path))
                if not icon.isNull():
                    return icon
        pix = QPixmap(64, 64)
        pix.fill(QColor('#9c86ff'))
        painter = QPainter(pix)
        painter.setPen(QColor('#141420'))
        font = painter.font()
        font.setPixelSize(40)
        font.setBold(True)
        painter.setFont(font)
        painter.drawText(pix.rect(), Qt.AlignCenter, '译')
        painter.end()
        return QIcon(pix)

    def reveal(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def appearance(self):
        val = self.font_size.value()
        self.overlay.base_font_size = val
        if self.overlay.tgt_slider.value() != val:
            self.overlay.tgt_slider.blockSignals(True)
            self.overlay.tgt_slider.setValue(val)
            self.overlay.tgt_slider.blockSignals(False)
        self.overlay.refresh_styles()
        self.overlay.setWindowOpacity(self.opacity.value() / 100)
        self.settings.setValue('trancy_tgt_font', val)
        self.settings.setValue('opacity', self.opacity.value())
        self.sync_appearance_controls()

    def change_subtitle_font(self, font):
        self.overlay.font_family = font.family()
        self.settings.setValue('subtitle_font_family', font.family())
        self.overlay.refresh_styles()
        self.sync_appearance_controls()

    def choose_subtitle_color(self, background=False):
        current = self.overlay.background_color if background else self.overlay.target_color
        color = QColorDialog.getColor(QColor(current), self,
            'Chọn màu nền chữ' if background else 'Chọn màu chữ phụ đề')
        if not color.isValid():
            return
        if background:
            self.overlay.background_color = color.name()
            self.settings.setValue('subtitle_background_color', color.name())
        else:
            self.overlay.target_color = color.name()
            self.settings.setValue('target_color', color.name())
            combo = self.overlay.color_combo
            index = combo.findData(color.name())
            combo.blockSignals(True)
            if index < 0:
                combo.addItem(color.name(), color.name())
                index = combo.count() - 1
            combo.setCurrentIndex(index)
            combo.blockSignals(False)
        self.overlay._apply_panel_style()
        self.overlay.refresh_styles()
        self.sync_appearance_controls()

    def sync_appearance_controls(self):
        self.font_size.blockSignals(True)
        self.font_size.setValue(self.overlay.base_font_size)
        self.font_size.blockSignals(False)
        self.font_size_value.setText(f'{self.overlay.base_font_size} px')
        self.opacity_value.setText(f'{self.opacity.value()}%')
        family = self.overlay.font_family.replace('"', '').replace("'", '')
        self.source.setStyleSheet(f'font-family:"{family}";font-size:{self.overlay.src_font_size}px;'
            f'color:{self.overlay.target_color};background:{self.overlay.background_color};padding:6px;')
        self.target.setStyleSheet(f'font-family:"{family}";font-size:{self.overlay.base_font_size}px;'
            f'color:{self.overlay.target_color};background:{self.overlay.background_color};padding:6px;')
        for button, color, title in (
            (self.text_color_button, self.overlay.target_color, 'Màu chữ'),
            (self.background_color_button, self.overlay.background_color, 'Màu nền chữ')):
            button.setText(f'{title} · {color.upper()}')
            button.setToolTip(color.upper())
            contrast = '#111111' if QColor(color).lightness() > 140 else '#ffffff'
            button.setStyleSheet(f'background:{color};color:{contrast};')

    def refresh_devices(self):
        try:
            self.devices.blockSignals(True)
            self.devices.clear()
            saved = self.settings.value('device')
            dev_list = output_devices()
            preferred_idx = 0
            for idx_order, (index, name, is_default) in enumerate(dev_list):
                tag = ' ★ [Mặc định Windows]' if is_default else ''
                clean_name = name.replace(' [Loopback]', '') + tag
                self.devices.addItem(clean_name, index)
                if saved is not None and str(saved) == str(index):
                    preferred_idx = idx_order
                elif saved is None and is_default:
                    preferred_idx = idx_order
            if self.devices.count() > 0:
                self.devices.setCurrentIndex(preferred_idx)
            self.devices.blockSignals(False)
            if not self.devices.count() and self.capture_mode.currentData() != 'one_tab':
                self.status.setText('Không tìm thấy thiết bị thu âm đầu ra WASAPI.')
        except Exception:
            self.status.setText('Không liệt kê được thiết bị âm thanh Windows.')

    def key(self):
        try:
            options = options_from_settings(self.settings)
            return WinVaultKeyring().get_password('Tranlate', credential_account(options['provider'], options['base_url'])) or ''
        except Exception:
            return ''

    def ready(self):
        options = options_from_settings(self.settings)
        needs_key = provider_requires_key(options['provider'], options['base_url'])
        if not self.consent.isChecked():
            if not needs_key and options['provider'] != 'gtx':
                self.consent.setChecked(True)
            else:
                self.reveal()
                provider_name = PROVIDERS[options['provider']][0]
                answer = QMessageBox.question(self, 'Cho phép gửi nội dung để dịch?',
                    f'Nội dung cần dịch sẽ được gửi đến {provider_name} theo cấu hình API đã chọn.\n\n'
                    'Bạn có đồng ý gửi dữ liệu để dịch không?',
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
                if answer != QMessageBox.Yes:
                    self.status.setText('Chưa cho phép gửi dữ liệu · chưa bắt đầu dịch.')
                    return False
                self.consent.setChecked(True)
        if needs_key and not self.key():
            self.configure()
            return False
        return True

    def job(self, function, success):
        task = Task(function, self)
        self.jobs.append(task)
        task.success.connect(success)
        task.error.connect(self.report_error)
        task.finished.connect(lambda: self.job_done(task))
        task.start()
        return task

    def job_done(self, task):
        self.jobs.remove(task)
        task.deleteLater()
        if self.quitting:
            self.finish_quit()

    def configure(self):
        ProviderDialog(self).exec()

    def toggle(self):
        if self.quitting:
            return
        if self.worker:
            self.worker.stop()
            self.start_button.setEnabled(False)
            self.status.setText('Đã yêu cầu dừng thu · đang chờ yêu cầu API đang gửi kết thúc')
            self.overlay.state.setText('ĐÃ DỪNG THU')
            self.overlay.stop_session_timer()
            return
        if not self.ready() or (self.capture_mode.currentData() != 'one_tab' and self.devices.currentData() is None):
            return
        self.settings.sync()
        api_options = options_from_settings(self.settings)
        model_name = api_options['model']
        audio_mode = self.capture_mode.currentData()
        if audio_mode == 'system_all' and self.browser_only_chk.isChecked():
            audio_mode = 'browser_only'
        self.worker = Translator(
            self.key(), model_name,
            self.devices.currentData(), self.mode.currentData(),
            int(self.settings.value('threshold', 3))/1000,
            str(self.settings.value('glossary', '')),
            tts_speaking_event=self.tts.is_speaking_event,
            audio_mode=audio_mode,
            enable_auto_ocr=self.auto_ocr_chk.isChecked(),
            enable_player_sync=True,
            emit_partials=self.partial_chk.isChecked(),
            parent=self,
            source_language=self.source_language.currentData(),
            target_language=self.target_language.currentData(),
            browser_target_id=self.browser_tabs.currentData(),
            api_provider=api_options['provider'],
            api_base_url=api_options['base_url'],
        )
        if self.pinned_ocr_rect:
            self.worker.pin_ocr_region(self.pinned_ocr_rect)
        self.worker.subtitle.connect(self.receive)
        self.worker.status.connect(self.status.setText)
        self.worker.error.connect(self.report_error)
        self.worker.level.connect(self.meter.setValue)
        self.worker.epoch_changed.connect(self.on_epoch_changed)
        self.worker.finished.connect(self.stopped)
        self.worker.start()
        self.pair_code.setText(self.worker.bridge.token if self.worker.bridge else '')
        self.capture_mode.setEnabled(False)
        self.devices.setEnabled(False)
        self.mode.setEnabled(False)
        self.browser_tabs.setEnabled(False)
        self.refresh_tabs_button.setEnabled(False)
        self.source_language.setEnabled(False)
        self.target_language.setEnabled(False)
        self.start_button.setText('■  Dừng dịch')
        self.tray.setToolTip('Tranlate · ĐANG DỊCH REALTIME')
        self.overlay.start_session_timer()
        self.overlay.state.setText('ĐANG DỊCH · ' + self.language_pair_label())
        self.overlay.show()
        self.overlay.raise_()
        if self.auto_min_chk.isChecked() and '--smoke-test' not in sys.argv:
            QTimer.singleShot(150, self.showMinimized)

    def on_epoch_changed(self, new_epoch, reason):
        self.tts.stop()
        if reason != 'pause':
            self.overlay.clear_entries()
            self.source.setText('')
            self.target.setText('')
        self.overlay.state.setText(f'Đã đồng bộ video mới (#{new_epoch}) · ' + self.language_pair_label())

    def stopped(self):
        self.tts.stop()
        self.overlay.stop_session_timer()
        self.worker.deleteLater()
        self.pair_code.clear()
        self.capture_mode.setEnabled(True)
        self.worker = None
        self.devices.setEnabled(True)
        self.mode.setEnabled(True)
        self.browser_tabs.setEnabled(True)
        self.refresh_tabs_button.setEnabled(True)
        self.update_capture_controls()
        self.source_language.setEnabled(True)
        self.target_language.setEnabled(True)
        self.start_button.setEnabled(True)
        self.start_button.setText('▶  Bắt đầu dịch')
        self.tray.setToolTip('Tranlate · chưa thu âm')
        self.overlay.state.setText('ĐÃ DỪNG PHIÊN DỊCH')
        if not self.status.text().startswith('Lỗi:'):
            self.status.setText('Đã dừng · không thu hoặc gửi thêm âm thanh')
        if self.quitting:
            self.finish_quit()

    def receive(self, value):
        # Qt queued signals can arrive after a seek or after the worker has stopped.
        if 'epoch' in value and (not self.worker or not self.worker.epoch_manager.is_valid(value['epoch'])
                                or self.worker.manual_paused or self.worker.epoch_manager.paused):
            return
        if 'route_revision' in value and not self.worker.router.valid(value['route_revision']):
            return
        self.update_detected_language(value)
        is_partial = bool(value.get('is_partial', False))
        src_mode = value.get('source_mode', self.language_pair_label())
        self.source.setText(value['source'])
        self.target.setText(value['translation'])
        if not is_partial and self.tts_enable.isChecked() and value.get('translation'):
            self.tts.speak(value['translation'])
        latency = value.get('latency')
        tag = f'⚡ {src_mode} (Tạm)' if is_partial else f'✓ {src_mode}'
        detail = f'{tag}  ·  {latency:.1f}s' if latency is not None else 'DỊCH VÙNG CHỮ'
        self.overlay.update_text(value['source'], value['translation'], detail, is_partial=is_partial)
        if not is_partial:
            stamp = datetime.now().strftime('%H:%M:%S')
            block = f'[{stamp}] {value["source"]}\n{value["translation"]}\n'
            self.history.append(block)
            self.history = self.history[-500:]
            self.transcript.appendPlainText(block)
            if latency is not None:
                self.status.setText(
                    f'[{src_mode}] Tổng {latency:.1f}s = thu {value.get("capture_latency", 0):.1f}s '
                    f'+ chờ {value.get("queue_latency", 0):.1f}s + API {value["api_latency"]:.1f}s · bỏ {value["dropped"]} đoạn.'
                )

    def open_translation_lens(self):
        if self.quitting or not self.ready():
            return
        if self.lens is None:
            self.lens = TranslationLens(self)
            screen = QApplication.screenAt(QCursor.pos()) or QApplication.primaryScreen()
            self.lens.move(screen.availableGeometry().center() - self.lens.rect().center())
        self.lens.show()
        self.lens.raise_()
        self.lens.activateWindow()

    def _open_screen_selector(self, on_selected, hint, pin_region=False):
        if self.quitting or self.region is not None:
            return
        if any(job.isRunning() for job in self.jobs):
            self.status.setText('Đợi yêu cầu hiện tại kết thúc rồi dịch vùng mới.')
            return
        self.ocr_button.setEnabled(False)
        screen = QApplication.screenAt(QCursor.pos()) or QApplication.primaryScreen()
        was_visible = self.isVisible() and not self.isMinimized()
        was_overlay = self.overlay.isVisible()
        self.hide()
        self.overlay.hide()

        def closed():
            self.region.deleteLater()
            self.region = None
            self.ocr_button.setEnabled(True)
            if was_visible:
                self.reveal()
            if was_overlay:
                self.overlay.show()

        def select():
            self.region = Region(screen, hint=hint)
            if pin_region:
                self.region.region_rect.connect(self.on_region_pinned)
            self.region.selected.connect(on_selected)
            self.region.dismissed.connect(closed)
            self.region.show()
            self.region.activateWindow()

        QTimer.singleShot(250, select)

    def region_capture(self):
        if not self.ready():
            return
        self._open_screen_selector(
            self.translate_image,
            'Kéo để chọn & ghim vùng phụ đề tự động · Esc để hủy',
            pin_region=True,
        )

    def smart_translate_action(self):
        selected, prev_clip = capture_selected_text(select_before_cursor=False)
        if prev_clip is not None:
            QTimer.singleShot(150, lambda: QApplication.clipboard().setText(prev_clip))
        dlg = SmartTranslateDialog(self, initial_text=selected, word_mode=is_single_word_query(selected))
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def silent_translate_action(self):
        selected, prev_clip = capture_selected_text(select_before_cursor=True)
        if not selected:
            self.status.setText('Dịch thầm lặng: không tìm thấy chữ đang chọn hoặc trước con trỏ.')
            return
        glossary = str(self.settings.value('glossary', ''))
        self.status.setText('Đang dịch thầm lặng tại chỗ…')

        def worker():
            client, _label = build_active_client(self)
            return {'translation': translate_text_preserving_lines(client, selected, glossary=glossary)}

        def done(res):
            translated = (res or {}).get('translation', '').strip()
            if translated:
                paste_replacement_text(translated, prev_clip)
                self.status.setText('Đã thay thế bản dịch tại chỗ.')
            elif prev_clip is not None:
                QApplication.clipboard().setText(prev_clip)

        def failed(err):
            if prev_clip is not None:
                QApplication.clipboard().setText(prev_clip)
            self.report_error(err)

        task = self.job(worker, done)
        task.error.connect(failed)

    def compare_translate_action(self):
        selected, prev_clip = capture_selected_text(select_before_cursor=False)
        if prev_clip is not None:
            QTimer.singleShot(150, lambda: QApplication.clipboard().setText(prev_clip))
        dlg = CompareTranslateDialog(self, initial_text=selected)
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def ocr_screenshot_capture(self):
        def on_captured(blob):
            self.status.setText('Đang trích xuất chữ OCR và dịch…')

            def worker():
                return translate_ocr_screenshot(self, blob)

            def done(res):
                if not res.get('source'):
                    self.status.setText('Không nhận diện được chữ trong vùng chụp.')
                    return
                dlg = SmartTranslateDialog(self, initial_text='', word_mode=False, ocr_mode=True, image_blob=blob)
                dlg.set_ocr_result(res['source'], res.get('translation', ''), res.get('label', ''))
                dlg.show()
                dlg.raise_()
                dlg.activateWindow()
                self.status.setText(f'Đã dịch OCR ({res.get("label", "")}).')

            self.job(worker, done)

        self._open_screen_selector(
            on_captured,
            'Kéo chọn vùng ảnh để trích xuất OCR và dịch tự động · Esc để hủy',
            pin_region=False,
        )

    def image_in_place_capture(self):
        def on_captured(blob):
            opts = options_from_settings(self.settings)
            key = self.key()
            provider = opts['provider']
            base_url = opts['base_url']
            model = opts['model']
            if provider_requires_key(provider, base_url) and not key:
                provider, model, base_url, key = 'gtx', 'google-gtx', '', ''
            glossary = str(self.settings.value('glossary', ''))
            src_lang = self.source_language.currentData()
            tgt_lang = self.target_language.currentData()
            self.status.setText('Đang nhận diện vùng chữ và thay bản dịch lên ảnh…')

            def worker():
                return TranslationLens.translate_snapshot(
                    key, model, blob, glossary, src_lang, tgt_lang, provider, base_url
                )

            def done(res):
                blocks = res.get('blocks', [])
                if not blocks:
                    self.status.setText('Không tìm thấy vùng chữ rõ ràng trên ảnh đã chọn.')
                    return
                dlg = InPlaceImageDialog(self, blob, blocks, src_lang, tgt_lang)
                dlg.show()
                dlg.raise_()
                dlg.activateWindow()
                self.status.setText(f'Đã thay {len(blocks)} vùng chữ ngay trên ảnh.')

            self.job(worker, done)

        self._open_screen_selector(
            on_captured,
            'Kéo chọn vùng ảnh/truyện để dịch thay thế ngay tại chỗ · Esc để hủy',
            pin_region=False,
        )

    def on_region_pinned(self, abs_rect):
        self.pinned_ocr_rect = abs_rect
        if self.worker:
            self.worker.pin_ocr_region(abs_rect)

    def translate_image(self, blob):
        key = self.key()
        api_options = options_from_settings(self.settings)
        model = api_options['model']
        glossary = str(self.settings.value('glossary', ''))
        source_language = self.source_language.currentData()
        target_language = self.target_language.currentData()
        self.status.setText('Đang đọc chữ và dịch vùng đã chọn (đã ghim vùng cho OCR tự động)…')
        def done(result):
            if options_from_settings(self.settings) != api_options:
                return
            if (source_language, target_language) != (self.source_language.currentData(), self.target_language.currentData()):
                return
            if result['source']:
                self.receive(result)
                self.status.setText('Đã dịch & ghim vùng chữ cho OCR tự động theo dõi')
            else:
                self.status.setText('Không đọc được chữ trong vùng đã chọn.')
        self.job(lambda: create_client(key, model, source_language, target_language, api_options['provider'], api_options['base_url']).translate_with_failover(blob, 'image/png', glossary), done)

    def report_error(self, message):
        self.status.setText('Lỗi: ' + message)
        self.overlay.state.setText('⚠ ' + message[:65])
        if not self.isVisible():
            self.tray.showMessage('Tranlate', message)

    def export_history(self):
        if not self.history:
            self.status.setText('Chưa có bản dịch để xuất.')
            return
        path, _ = QFileDialog.getSaveFileName(self, 'Xuất phiên dịch', 'tranlate-session.txt', 'Text (*.txt)')
        if path:
            try:
                Path(path).write_text('\n'.join(self.history), encoding='utf-8')
            except OSError:
                self.report_error('Không ghi được file ở vị trí đã chọn.')

    def clear_history(self):
        self.history.clear()
        self.transcript.clear()
        self.overlay.clear_entries()

    def closeEvent(self, event):
        self.quit_app()
        event.accept()

    def quit_app(self):
        self.quitting = True
        if self.lens:
            self.lens.close()
        if self.worker:
            self.worker.stop()
        self.status.setText('Đang thoát · chờ yêu cầu đang gửi kết thúc…')
        self.finish_quit()

    def finish_quit(self):
        if self.worker or self.jobs:
            return
        self.tts.stop()
        if self.hotkeys:
            self.hotkeys.release()
        self.overlay.close()
        self.tray.hide()
        QApplication.quit()


def main():
    mutex = None
    if sys.platform == 'win32' and '--smoke-test' not in sys.argv:
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID('Tranlate.Desktop.App')
        except Exception:
            pass
        mutex = ctypes.windll.kernel32.CreateMutexW(None, False, "TranlateSingleInstanceLock_Obsidian")
        if ctypes.windll.kernel32.GetLastError() == 183:
            hwnd = ctypes.windll.user32.FindWindowW(None, "Tranlate · Dịch đa ngôn ngữ")
            if hwnd:
                ctypes.windll.user32.ShowWindow(hwnd, 9)
                ctypes.windll.user32.SetForegroundWindow(hwnd)
            sys.exit(0)

    app = QApplication(sys.argv)
    app.setStyle('Fusion')
    app.setStyleSheet(STYLE)
    app.setQuitOnLastWindowClosed(True)
    window = Window()
    window.show()
    if '--smoke-test' in sys.argv:
        # Populate sample Trancy stream items for smoke test verification
        window.overlay.update_text(
            '语言的学习不必死记硬背，通过沉浸式体验和真实素材会更有效。',
            'Việc học ngôn ngữ không cần phải học vẹt, thông qua trải nghiệm thực tế và tài liệu sống động sẽ hiệu quả hơn nhiều.',
            '✓ OCR Tự động · 0.2s',
            is_partial=False,
        )
        window.overlay.update_text(
            '我们的目标是让语言学习不再枯燥，为你打开一个全新的世界。',
            'Mục tiêu của chúng tôi là làm cho việc học ngôn ngữ không còn nhàm chán, mở ra một thế giới hoàn toàn mới cho bạn.',
            '⚡ OCR Tự động · 0.1s',
            is_partial=False,
        )
        QTimer.singleShot(800, lambda: window.overlay.grab().save(str(Path(__file__).with_name('overlay_preview.png'))))
        QTimer.singleShot(1000, lambda: window.grab().save(str(Path(__file__).with_name('preview.png'))))
        QTimer.singleShot(1500, window.quit_app)
    code = app.exec()
    if mutex:
        ctypes.windll.kernel32.CloseHandle(mutex)
    sys.exit(code)


if __name__ == '__main__':
    main()
