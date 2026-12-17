"""Read the board descriptions embedded in a local FLProg Classic image."""
import json
import hashlib
import os
import re
import subprocess
import tempfile
from pathlib import Path


_FORMAT = 2
_IDENTIFIER = re.compile(r'[A-Za-z0-9_.-]+\Z')


def classic_mapping_key(root, ident, name=''):
    """Identify a profile within one Classic installation, including its name."""
    location = os.path.normcase(str(Path(root).resolve()))
    payload = json.dumps([location, ident, name], ensure_ascii=False, separators=(',', ':'))
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def resolve_classic_root(ide_root, configured_root=None):
    """Prefer the Classic installation containing this IDE, if present."""
    ide_root = Path(ide_root).resolve()
    if ide_root.name.casefold() == 'flprogide' and ide_root.parent.name.casefold() == 'bin':
        installation = ide_root.parent.parent
        if (installation / 'flp.im').is_file() and (installation / 'flp.exe').is_file():
            return str(installation)
    return configured_root

# VisualWorks evaluates this expression and exits without saving its image.
# The working directory is a temporary directory owned by FLProg IDE.
_EXPORT = """[| f ns cls rows row opts key platform |
ns := Smalltalk at: #Arduino.
cls := ns at: #UniversalControllerDescriptor.
rows := OrderedCollection new.
cls allInstances do: [:obj |
    row := Dictionary new.
    row at: 'name' put: obj name; at: 'id' put: obj id;
        at: 'board' put: obj board; at: 'package' put: obj package.
    opts := OrderedCollection new. platform := ''.
    obj arduinoIDEStartParametrs do: [:p |
        key := p keys.
        (key size = 1 and: [key first = 'target_platform']) ifTrue: [platform := p value].
        (key size = 2 and: [key first = 'custom']) ifTrue: [opts add: (Array with: key second with: p value)]].
    row at: 'platform' put: platform; at: 'options' put: opts. rows add: row].
f := ('catalog.json' asFilename withEncoding: #utf8) writeStream.
f nextPutAll: (Xtreams.JSON encode: rows). f close. 'ok'] value"""


def _signature(image, engine):
    def fingerprint(path):
        stat = path.stat()
        return [str(path.resolve()), stat.st_size, stat.st_mtime_ns]
    return [fingerprint(image), fingerprint(engine), _FORMAT]


def _valid_rows(rows):
    if not isinstance(rows, list) or len(rows) > 5000:
        raise ValueError('Classic вернул некорректный каталог плат.')
    result, ids = [], set()
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get('name'), str):
            continue
        ident = row.get('id')
        if isinstance(ident, bool) or not isinstance(ident, int) or ident in ids:
            continue
        ids.add(ident)
        clean = {'id': ident, 'name': row['name'][:300]}
        for field in ('package', 'platform', 'board'):
            value = row.get(field)
            clean[field] = value if isinstance(value, str) and value not in ('.', '..') and _IDENTIFIER.fullmatch(value) else ''
        options = row.get('options')
        clean['options'] = [pair for pair in options if isinstance(pair, list) and len(pair) == 2
                            and all(isinstance(v, str) and len(v) <= 160 for v in pair)] if isinstance(options, list) else []
        result.append(clean)
    if not result:
        raise ValueError('Classic не вернул описаний плат.')
    return result


def load_classic_catalog(root, cache_dir, allow_refresh=True):
    """Return (descriptions, message). Refresh only when the image changes."""
    if not root:
        return [], 'Папка FLProg Classic не указана.'
    root, cache_dir = Path(root).resolve(), Path(cache_dir).resolve()
    image, engine = root / 'flp.im', root / 'flp.exe'
    if os.name != 'nt' or not image.is_file() or not engine.is_file():
        return [], 'В выбранной папке не найдены flp.exe и flp.im.'
    cache = cache_dir / 'catalog.json'
    try:
        signature = _signature(image, engine)
        try:
            saved = json.loads(cache.read_text(encoding='utf-8'))
            if saved.get('signature') == signature:
                return _valid_rows(saved.get('rows')), ''
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        if not allow_refresh:
            return [], 'Каталог Classic ещё не обновлён.'
        cache_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='classic-', dir=str(cache_dir)) as work:
            startup = subprocess.STARTUPINFO()
            startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startup.wShowWindow = subprocess.SW_HIDE
            result = subprocess.run([str(engine), str(image.resolve()), '-evaluate', _EXPORT], cwd=work,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    startupinfo=startup, creationflags=subprocess.CREATE_NO_WINDOW, timeout=30)
            output = Path(work) / 'catalog.json'
            if result.returncode or not output.is_file() or _signature(image, engine) != signature:
                raise ValueError('Classic не вернул каталог или образ изменился во время чтения.')
            if output.stat().st_size > 16 * 1024 * 1024:
                raise ValueError('Каталог Classic превышает допустимый размер.')
            rows = _valid_rows(json.loads(output.read_text(encoding='utf-8-sig')))
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=str(cache_dir), delete=False) as stream:
            temporary = Path(stream.name)
            json.dump({'signature': signature, 'rows': rows}, stream, ensure_ascii=False)
        try:
            os.replace(str(temporary), str(cache))
        finally:
            if temporary.exists():
                temporary.unlink()
        return rows, ''
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return [], 'Не удалось прочитать каталог Classic: ' + str(exc)


def classic_options(profile, details):
    """Translate only options confirmed by the installed Arduino board definition."""
    if profile.get('manual_mapping'):
        return {}, []
    allowed = {item['option']: {v['value'] for v in item['values']}
               for item in details.get('config_options', [])}
    options, skipped = {}, []
    prefix = profile['board'] + '_'
    for key, raw in profile.get('options', []):
        value = raw[len(prefix):] if raw.startswith(prefix) else None
        if key in allowed and value in allowed[key]:
            options[key] = value
        else:
            skipped.append(key)
    return options, skipped
