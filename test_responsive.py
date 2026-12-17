import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PySide6.QtCore import QPoint, QPointF, QSettings, Qt
from PySide6.QtGui import QFontDatabase, QFont, QWheelEvent
from PySide6.QtWidgets import QApplication, QPushButton, QComboBox, QCheckBox, QSlider
import app as desktop


class ResponsiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        QFontDatabase.addApplicationFont('C:/Windows/Fonts/segoeui.ttf')
        cls.app.setFont(QFont('Segoe UI', 10))
        cls.app.setStyleSheet(desktop.STYLE)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        settings = QSettings(str(Path(self.temp.name) / 'test.ini'), QSettings.IniFormat)
        self.patches = [patch.object(desktop, 'QSettings', return_value=settings),
                        patch.object(desktop, 'Hotkeys', return_value=None),
                        patch.object(desktop, 'output_devices', return_value=[]),
                        patch.object(desktop, 'TTSPlayer'),
                        patch.object(desktop.QSystemTrayIcon, 'show')]
        for item in self.patches:
            item.start()
        desktop.TTSPlayer.VOICES = {'Tiếng Việt': 'vi-VN-HoaiMyNeural'}
        self.window = desktop.Window()
        self.window.show()

    def tearDown(self):
        self.window.overlay.close()
        self.window.tray.hide()
        self.window.hide()
        self.window.deleteLater()
        self.app.processEvents()
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def settle(self):
        for _ in range(8):
            self.app.processEvents()

    def test_controls_fit_narrow_medium_and_wide_windows(self):
        for width in (400, 640, 920, 1280, 400):
            with self.subTest(width=width):
                self.window.resize(width, 820)
                self.settle()
                scroll = self.window.centralWidget()
                content = scroll.widget()
                self.assertLessEqual(content.width(), scroll.viewport().width())
                source_combo = self.window.source_language
                self.assertGreaterEqual(source_combo.width(),
                    source_combo.fontMetrics().horizontalAdvance(source_combo.currentText()) + 30)
                widgets = [widget for kind in (QPushButton, QComboBox, QCheckBox)
                           for widget in content.findChildren(kind)]
                for widget in widgets:
                    if not widget.isVisible():
                        continue
                    x = widget.mapTo(content, widget.rect().topLeft()).x()
                    self.assertGreaterEqual(x, 0, widget.objectName() or widget.__class__.__name__)
                    self.assertLessEqual(x + widget.width(), content.width(),
                        f'{width}: {widget.objectName() or widget.__class__.__name__}')

    def test_language_selection_is_saved_and_detection_shown(self):
        self.window.target_language.setCurrentIndex(self.window.target_language.findData('fr'))
        self.assertEqual(self.window.settings.value('target_language'), 'fr')
        self.assertIn('Tiếng Pháp', self.window.language_pair_label())
        self.window.update_detected_language({'detected_language': 'ko'})
        self.assertIn('Tiếng Hàn', self.window.detected_language.text())
        self.assertEqual(self.window.tts_voice.currentData(), 'fr-FR-DeniseNeural')

    def test_wheel_event_does_not_change_combobox_or_slider_values_and_icon_loads(self):
        self.assertFalse(self.window.icon.isNull())
        combo = self.window.target_language
        initial_index = combo.currentIndex()
        wheel_event = QWheelEvent(
            QPointF(10, 10),
            QPointF(10, 10),
            QPoint(0, 120),
            QPoint(0, 120),
            Qt.NoButton,
            Qt.NoModifier,
            Qt.NoScrollPhase,
            False,
        )
        QApplication.sendEvent(combo, wheel_event)
        self.assertEqual(combo.currentIndex(), initial_index)

        slider = self.window.overlay.tgt_slider
        initial_val = slider.value()
        QApplication.sendEvent(slider, wheel_event)
        self.assertEqual(slider.value(), initial_val)


if __name__ == '__main__':
    unittest.main()
