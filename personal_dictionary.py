"""Local phrase rules shared by the Python translation clients."""
import json
import os
from pathlib import Path
import re
import tempfile
import unicodedata


DEFAULT_RULES = (
    dict(stage='exact', source_lang='*', target_lang='vi', match=':)', replace='mặt cười'),
    dict(stage='post', source_lang='*', target_lang='vi', match='oke', replace='ô kê'),
)


def dictionary_path():
    return Path(os.environ.get('LOCALAPPDATA', Path.home())) / 'Tranlate' / 'dictionary.json'


def load_rules():
    try:
        data = json.loads(dictionary_path().read_text(encoding='utf-8'))
        if data.get('schema_version') == 1 and isinstance(data.get('rules'), list):
            return [r for r in data['rules'] if isinstance(r, dict)]
    except (OSError, ValueError, AttributeError):
        pass
    return []


def remember(source, translation, source_lang, target_lang):
    from PySide6.QtCore import QLockFile

    path = dictionary_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = QLockFile(str(path) + '.lock')
    if not lock.tryLock(1000):
        raise OSError('Từ điển đang được cập nhật. Hãy thử lại.')
    temporary = None
    try:
        rules = load_rules()
        rule = dict(stage='exact', source_lang=source_lang, target_lang=target_lang,
                    match=unicodedata.normalize('NFC', source.strip()), replace=translation.strip())
        keys = ('stage', 'source_lang', 'target_lang', 'match')
        rules = [r for r in rules if any(r.get(k) != rule[k] for k in keys)]
        rules.append(rule)
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as file:
            temporary = Path(file.name)
            json.dump(dict(schema_version=1, rules=rules), file, ensure_ascii=False, indent=2)
        os.replace(temporary, path)
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)
        lock.unlock()


def translate_with_rules(translate, text, source_lang, target_lang, *args, **kwargs):
    rules = [
        r for r in [*reversed(load_rules()), *DEFAULT_RULES]
        if r.get('enabled', True) and r.get('source_lang') in ('*', source_lang)
        and r.get('target_lang') == target_lang
        and isinstance(r.get('match'), str) and r['match']
        and isinstance(r.get('replace'), str)
    ]
    rules.sort(key=lambda r: (r['source_lang'] == source_lang, len(r['match'])), reverse=True)
    normalized = unicodedata.normalize('NFC', text.strip())
    for rule in rules:
        if rule.get('stage') == 'exact' and normalized == rule['match']:
            return dict(source=text, translation=rule['replace'])
    result = translate(text, *args, **kwargs)
    replacements = {}
    for rule in rules:
        if rule.get('stage') == 'post':
            replacements.setdefault(rule['match'].casefold(), rule['replace'])
    if replacements and result.get('translation'):
        alternatives = '|'.join(re.escape(term) for term in replacements)
        translation = unicodedata.normalize('NFC', result['translation'])
        result = dict(result, translation=re.sub(
            rf'(?<!\w)(?:{alternatives})(?!\w)',
            lambda match: replacements.get(match[0].casefold(), match[0]), translation, flags=re.I))
    return result
