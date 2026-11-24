"""Bilingual application messages, Qt dialogs and late-created widgets.

Only display text is translated. Editable values, protocol identifiers, paths,
SSID values and captured measurements are deliberately left intact.
"""
from __future__ import annotations
import json
import re
from functools import lru_cache
from pathlib import Path
from PyQt5.QtCore import QObject, QEvent, QTranslator, QLibraryInfo, Qt, QLocale
from PyQt5.QtWidgets import (QApplication, QWidget, QLabel, QAbstractButton,
    QGroupBox, QLineEdit, QComboBox, QMessageBox, QFileDialog, QMenu,
    QStyledItemDelegate, QListWidget, QTreeWidget)

_PAIRS = json.loads(Path(__file__).with_name('ui_language_catalog.json').read_text(encoding='utf-8'))
_EXACT = {'zh': {}, 'en': {}}
_TEMPLATES = {'zh': [], 'en': []}
_TARGET_TEMPLATES = {'zh': [], 'en': []}
for zh, en in _PAIRS:
    for language, source, target in [('zh', en, zh), ('en', zh, en)]:
        if not re.search(r'\{\d+\}', source):
            _EXACT[language][source] = target
            continue
        source_fields = re.findall(r'\{(\d+)\}', source)
        target_fields = re.findall(r'\{(\d+)\}', target)
        if set(source_fields) != set(target_fields):
            continue
        pieces = re.split(r'(\{\d+\})', source)
        pattern = ''.join('(.*?)' if re.fullmatch(r'\{\d+\}', part) else re.escape(part) for part in pieces)
        _TEMPLATES[language].append((re.compile('^'+pattern+'$', re.S), source_fields, target))
        target_parts = re.split(r'(\{\d+\})', target)
        target_pattern = ''.join('(.*?)' if re.fullmatch(r'\{\d+\}', part) else re.escape(part) for part in target_parts)
        _TARGET_TEMPLATES[language].append((re.compile('^'+target_pattern+'$', re.S), target_fields, target))


@lru_cache(maxsize=4096)
def localize_text(value: str, language: str, depth: int = 0) -> str:
    text = str(value)
    language = 'zh' if language == 'zh' else 'en'
    if text in _EXACT[language]:
        return _EXACT[language][text]
    if depth < 3:
        for pattern, fields, target in _TARGET_TEMPLATES[language]:
            match = pattern.fullmatch(text)
            if match:
                values = {field: localize_text(value, language, depth+1) for field, value in zip(fields, match.groups())}
                return re.sub(r'\{(\d+)\}', lambda m: values[m[1]], target)
        for pattern, fields, target in _TEMPLATES[language]:
            match = pattern.fullmatch(text)
            if match:
                values = {field: localize_text(value, language, depth+1)
                          for field, value in zip(fields, match.groups())}
                return re.sub(r'\{(\d+)\}', lambda m: values[m[1]], target)
    return text


def language_of(widget) -> str:
    current = widget
    while current is not None:
        if hasattr(current, 'language'):
            return current.language
        if hasattr(current, 'owner') and current.owner is not current:
            return language_of(current.owner)
        current = current.parent() if hasattr(current, 'parent') else None
    return 'en'


def set_qt_language(owner) -> None:
    app = QApplication.instance()
    # Qt keeps the installed translator pointer. Give it application lifetime,
    # rather than allowing a closed window's Python wrapper to collect it.
    if not hasattr(app, '_collector_zh_translator'):
        app._collector_zh_translator = QTranslator(app)
        translations = QLibraryInfo.location(QLibraryInfo.TranslationsPath)
        app._collector_zh_loaded = (app._collector_zh_translator.load('qtbase_zh_CN', translations)
                                   or app._collector_zh_translator.load('qt_zh_CN', translations))
    owner._qt_zh_loaded = app._collector_zh_loaded
    app.setAttribute(Qt.AA_DontUseNativeDialogs, True)
    desired = 'zh' if owner.language == 'zh' else 'en'
    QLocale.setDefault(QLocale(QLocale.Chinese, QLocale.China) if desired == 'zh' else QLocale(QLocale.English, QLocale.UnitedStates))
    if getattr(app, '_collector_qt_language', None) != desired:
        app.removeTranslator(app._collector_zh_translator)
        if desired == 'zh' and app._collector_zh_loaded:
            app.installTranslator(app._collector_zh_translator)
        app._collector_qt_language = desired


class LocalizedMessageBox:
    Ok, Cancel, Yes, No = QMessageBox.Ok, QMessageBox.Cancel, QMessageBox.Yes, QMessageBox.No

    @staticmethod
    def _show(icon, owner, title, text, buttons=QMessageBox.Ok, defaultButton=QMessageBox.NoButton):
        language = language_of(owner)
        box = QMessageBox(icon, localize_text(title, language), localize_text(text, language), buttons, owner)
        if defaultButton != QMessageBox.NoButton:
            box.setDefaultButton(defaultButton)
        for flag, zh, en in [(QMessageBox.Ok, '确定', 'OK'), (QMessageBox.Cancel, '取消', 'Cancel'),
                             (QMessageBox.Yes, '是', 'Yes'), (QMessageBox.No, '否', 'No')]:
            button = box.button(flag)
            if button:
                button.setText(zh if language == 'zh' else en)
        return box.exec_()

    @staticmethod
    def warning(owner, title, text, *args, **kwargs):
        return LocalizedMessageBox._show(QMessageBox.Warning, owner, title, text, *args, **kwargs)

    @staticmethod
    def information(owner, title, text, *args, **kwargs):
        return LocalizedMessageBox._show(QMessageBox.Information, owner, title, text, *args, **kwargs)

    @staticmethod
    def critical(owner, title, text, *args, **kwargs):
        return LocalizedMessageBox._show(QMessageBox.Critical, owner, title, text, *args, **kwargs)

    @staticmethod
    def question(owner, title, text, *args, **kwargs):
        if not args and 'buttons' not in kwargs:
            kwargs['buttons'] = QMessageBox.Yes | QMessageBox.No
        return LocalizedMessageBox._show(QMessageBox.Question, owner, title, text, *args, **kwargs)


class LocalizedFileDialog:
    @staticmethod
    def _dialog(owner, title, directory, filters='', save=False, folder=False):
        language = language_of(owner)
        dialog = QFileDialog(owner, localize_text(title, language), directory, filters)
        # Native dialogs follow Windows display language, not the GUI selector.
        dialog.setOption(QFileDialog.DontUseNativeDialog, True)
        dialog.setAcceptMode(QFileDialog.AcceptSave if save else QFileDialog.AcceptOpen)
        dialog.setFileMode(QFileDialog.Directory if folder else QFileDialog.AnyFile if save else QFileDialog.ExistingFile)
        for label, zh, en in [(QFileDialog.LookIn, '位置：', 'Look in:'),
                (QFileDialog.FileName, '文件夹：' if folder else '文件名：', 'Folder:' if folder else 'File name:'),
                (QFileDialog.FileType, '文件类型：', 'Files of type:'),
                (QFileDialog.Accept, '保存' if save else '选择' if folder else '打开', 'Save' if save else 'Choose' if folder else 'Open'),
                (QFileDialog.Reject, '取消', 'Cancel')]:
            dialog.setLabelText(label, zh if language == 'zh' else en)
        if dialog.exec_():
            return dialog.selectedFiles()[0], dialog.selectedNameFilter()
        return '', ''

    @staticmethod
    def getOpenFileName(owner, title, directory='', filter=''):
        return LocalizedFileDialog._dialog(owner, title, directory, filter)

    @staticmethod
    def getSaveFileName(owner, title, directory='', filter=''):
        return LocalizedFileDialog._dialog(owner, title, directory, filter, save=True)

    @staticmethod
    def getExistingDirectory(owner, title, directory=''):
        return LocalizedFileDialog._dialog(owner, title, directory, folder=True)[0]


class DisplayTranslationDelegate(QStyledItemDelegate):
    """Translate exporter labels without changing keys used by pyqtgraph."""
    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        app = QApplication.instance()
        option.text = localize_text(option.text, getattr(app, '_collector_qt_language', 'en'))


def localize_widget(widget, language: str) -> None:
    if isinstance(widget, QMenu):
        for action in widget.actions():
            text = action.text()
            translated = localize_text(text, language)
            if translated != text:
                action.setText(translated)
    if isinstance(widget, (QListWidget, QTreeWidget)) and not hasattr(widget, '_translation_delegate'):
        widget._translation_delegate = DisplayTranslationDelegate(widget)
        widget.setItemDelegate(widget._translation_delegate)
    title = widget.windowTitle()
    if title:
        translated = localize_text(title, language)
        if translated != title:
            widget.setWindowTitle(translated)
    if isinstance(widget, (QLabel, QAbstractButton)):
        value = widget.text()
        translated = localize_text(value, language)
        if translated != value:
            widget.setText(translated)
    if isinstance(widget, QGroupBox):
        value = widget.title()
        translated = localize_text(value, language)
        if translated != value:
            widget.setTitle(translated)
    if isinstance(widget, QLineEdit):
        value = widget.placeholderText()
        translated = localize_text(value, language)
        if translated != value:
            widget.setPlaceholderText(translated)
    for getter, setter in [('toolTip', 'setToolTip'), ('statusTip', 'setStatusTip'), ('accessibleName', 'setAccessibleName')]:
        value = getattr(widget, getter)()
        translated = localize_text(value, language)
        if translated != value:
            getattr(widget, setter)(translated)


def localize_existing_widgets(owner) -> None:
    set_qt_language(owner)
    for widget in owner.findChildren(QWidget):
        localize_widget(widget, owner.language)


class LocalizationFilter(QObject):
    """Translate asynchronous status labels without touching operator inputs."""
    def __init__(self, owner):
        super().__init__(owner)
        self.owner = owner
        self.busy = False

    def eventFilter(self, obj, event):
        if (not self.busy and event.type() in (QEvent.Show, QEvent.Paint, QEvent.ToolTip)
                and isinstance(obj, QWidget)):
            self.busy = True
            try:
                localize_widget(obj, self.owner.language)
            finally:
                self.busy = False
        return False
