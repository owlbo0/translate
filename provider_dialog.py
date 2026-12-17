"""Provider presets: select a service, paste its key, and use or choose a model."""
from keyring.backends.Windows import WinVaultKeyring
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QDialog, QVBoxLayout, QLabel, QLineEdit, QComboBox,
                              QPushButton, QPlainTextEdit, QSlider, QDialogButtonBox)
from core import APIError
from providers import (
    CLI_PROVIDER_SPECS,
    PROVIDERS,
    available_cli_providers,
    create_client,
    credential_account,
    normalize_base_url,
    options_from_settings,
    provider_requires_key,
)


class ProviderDialog(QDialog):
    def __init__(self, owner):
        super().__init__(owner)
        self.owner, self.settings = owner, owner.settings
        self.setWindowTitle('Nhà cung cấp API & từ vựng')
        self.resize(560, 630)
        layout = QVBoxLayout(self)
        self.provider = QComboBox()
        self.provider.setObjectName('api_provider')
        for key, (name, _, _) in PROVIDERS.items():
            self.provider.addItem(name, key)
        self.provider.setCurrentIndex(self.provider.findData(options_from_settings(self.settings)['provider']))
        layout.addWidget(QLabel('Nhà cung cấp'))
        layout.addWidget(self.provider)
        self.base_url = QLineEdit()
        self.base_url.setObjectName('api_base_url')
        self.base_url.setPlaceholderText('https://your-service.example/v1')
        self.base_label = QLabel('Base URL · tự điền cho OpenRouter và DeepSeek')
        layout.addWidget(self.base_label)
        layout.addWidget(self.base_url)
        self.key_input = QLineEdit()
        self.key_input.setObjectName('api_key')
        self.key_input.setEchoMode(QLineEdit.Password)
        self.key_input.setPlaceholderText('Dán API key của nhà cung cấp đã chọn')
        self.key_label = QLabel('API key · lưu riêng trong Windows Credential Manager')
        layout.addWidget(self.key_label)
        layout.addWidget(self.key_input)
        self.model = QComboBox()
        self.model.setObjectName('api_model')
        self.model.setEditable(True)
        layout.addWidget(QLabel('Model · có thể nhập ID hoặc tải danh sách'))
        layout.addWidget(self.model)
        self.fetch = QPushButton('Tải danh sách model')
        self.fetch.clicked.connect(self.fetch_models)
        layout.addWidget(self.fetch)
        self.note = QLabel()
        self.note.setWordWrap(True)
        layout.addWidget(self.note)
        layout.addWidget(QLabel('Từ vựng cá nhân · mỗi dòng: từ gốc = bản dịch'))
        self.glossary = QPlainTextEdit(str(self.settings.value('glossary', '')))
        layout.addWidget(self.glossary)
        layout.addWidget(QLabel('Ngưỡng âm thanh'))
        self.threshold = QSlider(Qt.Horizontal)
        self.threshold.setRange(1, 30)
        self.threshold.setValue(int(self.settings.value('threshold', 3)))
        layout.addWidget(self.threshold)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.provider.currentIndexChanged.connect(self.load_provider)
        self.base_url.editingFinished.connect(self.load_custom_key)
        self.key_input.textEdited.connect(self.detect_openrouter)
        self.load_provider()

    def load_provider(self):
        provider = self.provider.currentData()
        _, endpoint, default = PROVIDERS[provider]
        self.base_url.setText(str(self.settings.value(f'api/{provider}/base_url', endpoint)))
        self.base_url.setReadOnly(provider != 'custom')
        show_base_url = provider in ('openrouter', 'deepseek', 'ollama', 'custom')
        self.base_url.setVisible(show_base_url)
        self.base_label.setVisible(show_base_url)

        is_cli = provider in CLI_PROVIDER_SPECS
        is_gtx = provider == 'gtx'
        show_key = not is_cli and not is_gtx
        self.key_label.setVisible(show_key)
        self.key_input.setVisible(show_key)

        self.model.clear()
        saved = str(self.settings.value(f'api/{provider}/model',
                    str(self.settings.value('model', default)) if provider == 'gemini' else default))
        self.model.addItem(saved)
        self.model.setCurrentText(saved)
        try:
            account = credential_account(provider, self.base_url.text())
            self._loaded_account = account
            self.key_input.setText((WinVaultKeyring().get_password('Tranlate', account) or '') if show_key else '')
        except Exception:
            self._loaded_account = None
            self.key_input.clear()

        if is_gtx:
            self.note.setText('Dịch nhanh miễn phí không cần API key. Kết hợp RapidOCR cục bộ cho ảnh và màn hình.')
        elif is_cli:
            detected = available_cli_providers()
            exe_name = CLI_PROVIDER_SPECS[provider]['exe']
            if provider in detected:
                self.note.setText(f'Đã tìm thấy CLI `{exe_name}` tại: {detected[provider]}. Dùng gói đăng nhập sẵn trên máy, không cần API key.')
            else:
                self.note.setText(f'Chưa tìm thấy lệnh `{exe_name}` trong PATH. Hãy cài `{exe_name}` và đăng nhập trên máy để dùng không cần API key.')
        elif provider == 'ollama':
            self.note.setText('Chạy model AI hoàn toàn offline qua Ollama (mặc định http://localhost:11434/v1), không cần API key.')
        elif provider == 'gemini':
            self.note.setText('Gemini nhận trực tiếp văn bản/ảnh/audio.')
        else:
            self.note.setText(
                'Dịch CC/OCR và chữ từ ASR cục bộ. Ảnh được OCR trên máy. Audio không gửi thẳng vào API chat; chọn nguồn Tiếng Trung để dùng Vosk đã cài.'
            )

    def load_custom_key(self):
        if self.provider.currentData() != 'custom':
            return
        try:
            account = credential_account('custom', self.base_url.text())
            if account == self._loaded_account:
                return
            self._loaded_account = account
            self.key_input.setText(WinVaultKeyring().get_password('Tranlate', account) or '')
        except Exception:
            self.key_input.clear()

    def detect_openrouter(self, value):
        if value.startswith('sk-or-') and self.provider.currentData() != 'openrouter':
            self.provider.setCurrentIndex(self.provider.findData('openrouter'))
            self.key_input.setText(value)

    def options(self):
        return dict(provider=self.provider.currentData(), base_url=self.base_url.text().strip(), model=self.model.currentText().strip())

    def fetch_models(self):
        options = self.options()
        if provider_requires_key(options['provider'], options['base_url']) and not self.key_input.text().strip():
            self.note.setText('Nhập API key trước khi tải danh sách.')
            return
        try:
            api = create_client(self.key_input.text().strip(), **{**options, 'model': options['model'] or 'list-models'})
        except APIError as exc:
            self.note.setText(str(exc))
            return
        self.fetch.setEnabled(False)
        def current():
            return self.isVisible() and self.provider.currentData() == options['provider'] and self.base_url.text().strip() == options['base_url']
        def loaded(names):
            if not current():
                return
            previous = self.model.currentText()
            self.model.clear()
            self.model.addItems(names)
            if previous in names:
                self.model.setCurrentText(previous)
            elif names:
                self.model.setCurrentIndex(0)
            self.note.setText(f'Đã tải {len(names)} model. Danh sách không bảo đảm mọi model đều có quyền gọi hoặc đủ số dư.')
        task = self.owner.job(api.models, loaded)
        task.error.connect(lambda message: self.note.setText(message) if current() else None)
        task.finished.connect(lambda: self.fetch.setEnabled(True))

    def save(self):
        options = self.options()
        try:
            if options['provider'] == 'custom':
                options['base_url'] = normalize_base_url(options['base_url'])
            if self.key_input.text().strip() or not provider_requires_key(options['provider'], options['base_url']):
                create_client(self.key_input.text().strip(), **options)
            account = credential_account(options['provider'], options['base_url'])
            vault = WinVaultKeyring()
            if self.key_input.text().strip():
                vault.set_password('Tranlate', account, self.key_input.text().strip())
            elif vault.get_password('Tranlate', account):
                vault.delete_password('Tranlate', account)
        except Exception as exc:
            self.note.setText(str(exc) if isinstance(exc, APIError) else 'Không lưu được key trong Windows Credential Manager.')
            return
        for field in ('base_url', 'model'):
            self.settings.setValue(f"api/{options['provider']}/{field}", options[field])
        self.settings.setValue('api_provider', options['provider'])
        if options['provider'] == 'gemini':
            self.settings.setValue('model', options['model'])
        self.settings.setValue('glossary', self.glossary.toPlainText())
        self.settings.setValue('threshold', self.threshold.value())
        self.owner.status.setText('Đã lưu API · áp dụng khi bắt đầu phiên mới')
        if self.owner.lens:
            self.owner.lens.invalidate()
        self.accept()
