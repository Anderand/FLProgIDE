"""Adapt FLProg board identities to the recipes of a stock ESP32 2.x platform.

The 3.x platform recipes and boards.local SDK overrides are deliberately never
copied. Only stock 2.x board properties and a small set of hardware identity
fields are used. All output goes to the target's boards.local.txt.
"""
import os
import re
import tempfile
import uuid
from pathlib import Path


_BASES = {
    'esp32s_dev_eis': 'esp32', 'esp32s_bth': 'esp32',
    'esp32s2_eis': 'esp32s2', 'esp32s3_eis': 'esp32s3',
    'esp32s3_eis_ble': 'esp32s3',
    'esp32c3_eis': 'esp32c3', 'esp32c3_eis_ble': 'esp32c3',
    'esp32c3_sm_eis': 'esp32c3', 'esp32c3_sm_ble_eis': 'esp32c3',
    'eis_stamp_c3': 'esp32c3', 'eis_stamp_c3u': 'esp32c3',
    'ttgo-t-oi-eis': 'ttgo-t-oi-plus',
    'luatos-usb-eis': 'esp32c3', 'luatos-classic-eis': 'esp32c3',
    'm5stack-core-esp32_eis': 'm5stack-core-esp32',
    'm5stack-core-esp32_eis_bth': 'm5stack-core-esp32',
    'm5stack-atom_eis': 'm5stack-atom',
    'm5stack-atom_eis_bth': 'm5stack-atom',
    'esp32_pico_eis': 'm5stamp-pico',
}
# STAMP-PICO was added after 2.0.9. FLProg's definition uses the ATOM
# variant, so the ATOM recipe is a suitable fallback when that variant
# and MCU match exactly.
_FALLBACKS = {'esp32_pico_eis': 'm5stack-atom'}
_BEGIN = '# BEGIN FLPROG ESP32 LEGACY BOARDS'
_END = '# END FLPROG ESP32 LEGACY BOARDS'
_PROPERTY = re.compile(r'^([A-Za-z0-9_-]+)\.([^=\s]+)=(.*)$')


class BoardOverlayResult(tuple):
    """Installed IDs, with reasons for boards that could not be adapted."""

    def __new__(cls, installed, skipped):
        result = super().__new__(cls, installed)
        result.skipped = tuple(skipped)
        return result


def _properties(path):
    result = {}
    for line in path.read_text(encoding='utf-8-sig').splitlines():
        match = _PROPERTY.match(line)
        if match:
            board, key, value = match.groups()
            result.setdefault(board, {})[key] = value
    return result


def _render(source, target):
    original = _properties(source / 'boards.txt')
    stock = _properties(target / 'boards.txt')
    lines, installed, skipped = [_BEGIN], [], []
    for ident, props in original.items():
        if ident not in _BASES and re.match(r'FLPr(?:o|po)g:', props.get('name', ''), re.I):
            skipped.append((ident, 'Нет совместимой базовой платы ESP32 2.x.'))
    for ident, base in _BASES.items():
        if ident not in original:
            continue
        if ident in stock:
            raise ValueError('Плата уже существует в штатном ядре: ' + ident)
        src = original[ident]
        props = dict(stock.get(base, {}))
        if not props.get('name') and ident in _FALLBACKS:
            fallback = stock.get(_FALLBACKS[ident], {})
            if (fallback.get('build.mcu') == src.get('build.mcu') and
                    fallback.get('build.variant') == src.get('build.variant')):
                props = dict(fallback)
        if not props.get('name') or not src.get('name'):
            skipped.append((ident, 'Отсутствует базовая плата ' + base))
            continue
        if not src.get('build.mcu') or src['build.mcu'] != props.get('build.mcu'):
            skipped.append((ident, 'Несовместимый микроконтроллер.'))
            continue
        variant = src.get('build.variant', '')
        if not re.fullmatch(r'[A-Za-z0-9_-]+', variant) or not (target / 'variants' / variant).is_dir():
            skipped.append((ident, 'В ядре отсутствует вариант платы: ' + variant))
            continue
        props['name'] = src['name']
        props['build.variant'] = variant
        if src.get('build.board'):
            props['build.board'] = src['build.board']
        lines.extend(ident + '.' + key + '=' + value for key, value in props.items())
        installed.append(ident)
    if not installed:
        details = '; '.join(ident + ': ' + reason for ident, reason in skipped)
        raise ValueError('Нет совместимых плат FLProg. ' + details)
    lines.append(_END)
    return '\n'.join(lines) + '\n', BoardOverlayResult(installed, skipped)


def repair_flprog_boards(source_platform, target_platform):
    """Explicitly update the managed overlay, retaining unrelated local settings.

    Existing local settings are backed up before replacement. Repeated calls
    with identical content make no changes.
    """
    source, target = Path(source_platform).resolve(), Path(target_platform).resolve()
    if source == target or not target.name.startswith('2.0.'):
        raise ValueError('Нужно отдельное ядро ESP32 2.0.x.')
    if not (target / 'platform.txt').is_file():
        raise ValueError('Не найден platform.txt: ' + str(target))
    block, installed = _render(source, target)
    local = target / 'boards.local.txt'
    previous = local.read_bytes() if local.exists() else None
    content = previous.decode('utf-8-sig') if previous is not None else ''
    if _BEGIN in content or _END in content:
        if content.count(_BEGIN) != 1 or content.count(_END) != 1 or content.index(_END) < content.index(_BEGIN):
            raise ValueError('Повреждены границы блока FLProg в ' + str(local))
        before, rest = content.split(_BEGIN, 1)
        _, after = rest.split(_END, 1)
        if any(_PROPERTY.match(line) and _PROPERTY.match(line).group(1) in installed
               for line in (before + '\n' + after).splitlines()):
            raise ValueError('Вне блока FLProg найдены конфликтующие определения плат.')
        content = before + block.rstrip('\n') + after
    else:
        # Never silently shadow unrelated local definitions of these boards.
        if any(_PROPERTY.match(line) and _PROPERTY.match(line).group(1) in installed
               for line in content.splitlines()):
            raise ValueError('В boards.local.txt уже есть определения плат FLProg.')
        content = content + ('\n' if content and not content.endswith('\n') else '') + block
    encoded = content.encode('utf-8')
    if previous == encoded:
        return installed
    if previous is not None:
        backup = local.with_name(local.name + '.' + uuid.uuid4().hex + '.bak')
        with backup.open('xb') as stream:
            stream.write(previous)
    fd, name = tempfile.mkstemp(prefix='boards.local.', suffix='.tmp', dir=str(target))
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(encoded)
        os.replace(name, local)
    finally:
        if os.path.exists(name):
            os.unlink(name)
    return installed


def migrate_flprog_boards(source_platform, target_platform):
    """Apply the same overlay to a newly staged installation."""
    return repair_flprog_boards(source_platform, target_platform)
