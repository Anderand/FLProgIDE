"""Load UTF-8 catalogs for editor messages and widget text."""
import json
import re
import string
from functools import lru_cache
from pathlib import Path

_RESOURCE_ROOT = Path(__file__).resolve().parents[2] / 'resources' / 'locales'
_FORMATTER = string.Formatter()
_FIELD = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')
_MESSAGE_ID = re.compile(r'[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)+')
_LOCALE = re.compile(r'^[A-Za-z]{2,3}(?:-[A-Za-z]{4})?(?:-(?:[A-Za-z]{2}|[0-9]{3}))?$')
_PRINTF_PATTERNS = {
    '%s': r'(.*?)',
    '%d': r'(-?[0-9]+)',
    '%i': r'(-?[0-9]+)',
    '%u': r'(-?[0-9]+)',
    '%x': r'(-?[0-9a-f]+)',
    '%X': r'(-?[0-9A-F]+)',
    '%08X': r'([0-9A-F]{8})',
    '%.1f': r'(-?(?:[0-9]+\.[0-9]|inf|nan))',
    '%.2f': r'(-?(?:[0-9]+\.[0-9]{2}|inf|nan))',
    '%%': '%',
}
_PRINTF_TOKEN = re.compile('(' + '|'.join(map(re.escape, _PRINTF_PATTERNS)) + ')')
_CATALOGS = {}


def _product_name(text):
    """Keep legacy catalog entries compatible with the current product name."""
    if not isinstance(text, str):
        return text
    for previous in ('Среда прошивки для FLProg', 'FLProg Firmware Studio',
                     'FLP2 Studio', 'ARDUINO CLI', 'Arduino CLI'):
        text = text.replace(previous, 'FLProg IDE')
    return text


def _current_catalog(catalog, locale):
    result = {}
    for source, translated in catalog.items():
        shown = _product_name(translated)
        result[source] = shown
        result.setdefault(_product_name(source), shown)
    if locale.split('-', 1)[0] == 'en':
        result.update({
            'Инструмент сборки FLProg IDE': 'FLProg IDE build tool',
            'Файл конфигурации сборки': 'Build configuration file',
            'Интеграция FLProg — start.bat, preferences.txt / preferenses.txt': 'FLProg integration — start.bat, preferences.txt / preferenses.txt',
            'Открыть проект FLProg IDE': 'Open FLProg IDE project',
            'Оформление FLProg IDE': 'FLProg IDE appearance',
            'Проверьте путь к инструменту сборки FLProg IDE и файлу конфигурации в настройках.':
                'Check the paths to the FLProg IDE build tool and its configuration file in Settings.',
            'Рабочие данные, проекты, журналы, кэш и временные файлы: %s\nВ папке интеграции bin — start.bat, preferences.txt или preferenses.txt.\nПути применяются после сохранения. Относительные пути считаются от папки приложения.':
                'Working data, projects, logs, cache and temporary files: %s\nThe bin integration folder contains start.bat, preferences.txt or preferenses.txt.\nPaths apply after saving. Relative paths are resolved from the application folder.',
            'Кэш сборки': 'Build cache',
            'Размер: неизвестен': 'Size: unknown',
            'Размер: недоступен': 'Size: unavailable',
            'Общий размер кэшей: %s': 'Total cache size: %s',
            'Старые профили и брошенные временные папки удаляются автоматически. Большой кэш компилятора сохраняется для ускорения сборки, пока вы явно не очистите его.':
                'Old profiles and abandoned temporary folders are removed automatically. The large compiler cache stays to speed up builds until you explicitly clear it.',
            'Очистить кэш компилятора и сохранённый кэш скетчей?\nЭто сбросит ускорение следующих сборок.':
                'Clear the compiler cache and retained sketch cache?\nThis will remove the build speedup for later builds.',
            'Очистить кэш компилятора и сохранённый кэш скетчей размером %s?\nЭто сбросит ускорение следующих сборок.':
                'Clear the compiler cache and retained sketch cache (%s)?\nThis will remove the build speedup for later builds.',
            'неизвестного размера': 'unknown size',
            'Очистить кэш сборки': 'Clear build cache',
            'Очистка недоступна во время сборки или операции с пакетами.':
                'Cache clearing is unavailable during a build or package operation.',
            'Обслуживание кэша недоступно.': 'Cache maintenance is unavailable.',
            'Кэш компилятора и сохранённый кэш скетчей очищены':
                'Compiler cache and retained sketch cache cleared',
            'Освобождено: %s': 'Freed: %s',
            'Кэш очищен. Освобождено: %s': 'Cache cleared. Freed: %s',
            'Удалена только часть кэша. Освобождено: %s':
                'Only part of the cache was cleared. Freed: %s',
            'Удалена только часть кэша. Освобождено: %s\nПричина: %s':
                'Only part of the cache was cleared. Freed: %s\nReason: %s',
            'Очистка не выполнена. Освобождено: %s\nПричина: %s':
                'Cache was not cleared. Freed: %s\nReason: %s',
            'Причина не указана.': 'No reason was provided.',
            'Не удалось очистить кэш: %s': 'Could not clear the cache: %s',
        })
    return result


def available_locales():
    """Return resource locale identifiers shipped with this application."""
    locales = []
    for path in _RESOURCE_ROOT.glob('*.json'):
        normalized = _normalize_locale(path.stem)
        if path.is_file() and not path.is_symlink() and normalized:
            locales.append(normalized)
    return tuple(sorted(set(locales)))


def supported_locales():
    """Return the locale identifiers with shipped catalogs."""
    return available_locales()


def _normalize_locale(locale):
    if not isinstance(locale, str):
        return None
    locale = locale.strip().replace('_', '-')
    if not _LOCALE.fullmatch(locale):
        return None
    parts = locale.split('-')
    if len(parts) >= 2 and len(parts[1]) == 4:
        parts[1] = parts[1].title()
    if len(parts) >= 2 and len(parts[-1]) == 2:
        parts[-1] = parts[-1].upper()
    return '-'.join([parts[0].lower()] + parts[1:])


def _placeholders(text):
    try:
        names = set()
        for _, field, format_spec, conversion in _FORMATTER.parse(text):
            if field is not None:
                if not _FIELD.fullmatch(field) or format_spec or conversion:
                    return None
                names.add(field)
        return names
    except ValueError:
        return None


def _printf_parts(text):
    """Split a supported format into alternating literal and format specifiers."""
    parts = _PRINTF_TOKEN.split(text)
    if any('%' in literal for literal in parts[::2]):
        return None
    return parts


def _printf_placeholders_match(source, translation):
    if '%' not in source and '%' not in translation:
        return True
    source_parts = _printf_parts(source)
    translation_parts = _printf_parts(translation)
    source_tokens = source_parts[1::2] if source_parts else []
    translation_tokens = translation_parts[1::2] if translation_parts else []
    if not source_tokens and not translation_tokens:
        return True
    # Escaped percent signs are literal text and consume no argument.
    return (
        source_parts is not None
        and translation_parts is not None
        and [token for token in source_tokens if token != '%%']
        == [token for token in translation_tokens if token != '%%']
    )


@lru_cache(maxsize=256)
def _printf_pattern(text):
    parts = _printf_parts(text)
    if parts is None or len(parts) == 1:
        return None
    pattern = ''.join(
        _PRINTF_PATTERNS[part] if index % 2 else re.escape(part)
        for index, part in enumerate(parts)
    )
    return re.compile(pattern, re.DOTALL)


def _is_direct_child(path):
    """Reject symbolic links and paths redirected outside their expected location."""
    try:
        return not path.is_symlink() and path.resolve() == path.parent.resolve() / path.name
    except (OSError, RuntimeError):
        return False


def _read_catalog_file(path, canonical):
    try:
        if not _is_direct_child(path) or not path.is_file():
            return {}
        raw = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError, TypeError):
        return {}
    catalog = {}
    if isinstance(raw, dict) and raw.get('schema_version') == 1 and isinstance(raw.get('messages'), dict):
        for key, value in raw['messages'].items():
            if not isinstance(key, str) or not isinstance(value, str):
                continue
            placeholders = _placeholders(value)
            if placeholders is None:
                continue
            source = key
            message_id = _MESSAGE_ID.fullmatch(key)
            if canonical is not None:
                if key not in canonical and message_id:
                    continue
                source = canonical.get(key, key)
                if placeholders != _placeholders(source):
                    continue
            if not message_id or canonical is not None:
                printf_source = source if message_id else key
                if not _printf_placeholders_match(printf_source, value):
                    continue
            catalog[key] = value
    return catalog


def _read_catalog(code, canonical=None):
    catalog = _read_catalog_file(_RESOURCE_ROOT / (code + '.json'), canonical)
    directory = _RESOURCE_ROOT / code
    try:
        if not _is_direct_child(directory) or not directory.is_dir():
            return catalog
        paths = sorted(directory.glob('*.json'), key=lambda path: path.name)
    except OSError:
        return catalog
    for path in paths:
        for key, value in _read_catalog_file(path, canonical).items():
            catalog.setdefault(key, value)
    return catalog


def load_catalog(locale):
    """Load exact safe locale id, then language id, then the Russian fallback."""
    code = _normalize_locale(locale)
    if code is None:
        code = 'ru'
    candidates = [code]
    language = code.split('-', 1)[0]
    if language != code:
        candidates.append(language)
    candidates.append('ru')
    available = set(available_locales())
    if 'ru' not in _CATALOGS and 'ru' in available:
        _CATALOGS['ru'] = _read_catalog('ru')
    canonical = _CATALOGS.get('ru', {})
    for candidate in candidates:
        if candidate not in available:
            continue
        if candidate not in _CATALOGS:
            _CATALOGS[candidate] = _read_catalog(candidate, canonical if candidate != 'ru' else None)
        return _current_catalog(_CATALOGS[candidate], candidate)
    return {}


def get_text(key, locale='ru', **params):
    """Format a stable message key; invalid translations/arguments fall back safely."""
    if not isinstance(key, str):
        raise TypeError('localization key must be str')
    requested = load_catalog(locale).get(key)
    russian = load_catalog('ru').get(key)
    template = requested or russian or key
    expected = _placeholders(template)
    if expected is None or expected != set(params):
        if requested and russian and _placeholders(requested) != set(params):
            template = russian
            expected = _placeholders(template)
        if expected is None or expected != set(params):
            return key
    try:
        return template.format(**params)
    except (KeyError, IndexError, ValueError, TypeError, AttributeError):
        return key


def get_text_for(locale, key, default=None, **params):
    """Format a message, falling back to its Russian entry, default, or key."""
    fallback = key if default is None else default
    if not isinstance(key, str):
        return fallback

    requested = load_catalog(locale).get(key)
    russian = load_catalog('ru').get(key)
    names = set(params)
    for template in (requested, russian, default):
        if not isinstance(template, str) or _placeholders(template) != names:
            continue
        try:
            return template.format(**params)
        except Exception:
            # Parameter values may implement their own formatting methods.
            continue
    return fallback


def translate_text(text, locale):
    """Translate literal widget text and match already formatted printf text."""
    if not isinstance(text, str):
        return text
    catalog = load_catalog(locale)
    if text in catalog:
        return catalog[text] or text
    for source, translation in catalog.items():
        if '%' not in source or not translation:
            continue
        pattern = _printf_pattern(source)
        match = pattern.fullmatch(text) if pattern is not None else None
        if match is None:
            continue
        # Reuse the displayed values so their original spelling and precision survive.
        values = iter(match.groups())
        return _PRINTF_TOKEN.sub(
            lambda token: '%' if token.group() == '%%' else next(values), translation
        )
    return _product_name(text)
