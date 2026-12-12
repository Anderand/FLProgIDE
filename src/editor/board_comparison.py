"""Conservative comparison of a selected board profile and reported silicon."""
import re

from localization import translate_text


_ESP_MODELS = ('ESP32-C61', 'ESP32-C6', 'ESP32-C5', 'ESP32-C3', 'ESP32-C2',
               'ESP32-H2', 'ESP32-P4', 'ESP32-S3', 'ESP32-S2', 'ESP8266', 'ESP32')
_STM_FAMILY = re.compile(r'^STM32([A-Z][0-9]{3,4})')


def _tr(text, language):
    return translate_text(text, language)


def _normalized(value):
    return re.sub(r'[^A-Z0-9]', '', str(value or '').upper())


def parse_capacity(value):
    """Parse only explicit byte or binary K/M/G capacities; never linker maxima."""
    if type(value) is int and value > 0:
        return value
    text = str(value or '').strip().replace(',', '').replace('_', '')
    match = re.fullmatch(r'(0x[0-9a-fA-F]+|[0-9]+)\s*(bytes?|B|KBytes?|KiB|KB|K|MBytes?|MiB|MB|M|GBytes?|GiB|GB|G)?', text, re.I)
    if not match:
        return None
    number = int(match.group(1), 0 if match.group(1).lower().startswith('0x') else 10)
    suffix = (match.group(2) or 'B').upper()
    multiplier = 1
    if suffix in ('K', 'KB', 'KIB', 'KBYTE', 'KBYTES'):
        multiplier = 1024
    elif suffix in ('M', 'MB', 'MIB', 'MBYTE', 'MBYTES'):
        multiplier = 1024 ** 2
    elif suffix in ('G', 'GB', 'GIB', 'GBYTE', 'GBYTES'):
        multiplier = 1024 ** 3
    size = number * multiplier
    return size if size > 0 else None


def _esp_model(value, profile=False):
    text = re.sub(r'\([^)]*\)', '', str(value or '')).upper()
    normalized = _normalized(text)
    for model in _ESP_MODELS:
        key = _normalized(model)
        if normalized.startswith(key):
            suffix = normalized[len(key):]
            if model == 'ESP32' and suffix and not suffix.startswith(('D0WD', 'U4WD', 'PICO')):
                continue
            if model == 'ESP32' and not suffix and not profile:
                return None
            if model not in ('ESP32',) and suffix and (suffix[0].isdigit() or
                    not suffix.startswith(('EX', 'FH', 'MINI', 'S', 'U'))):
                continue
            if model == 'ESP8266' and not suffix and not profile:
                return None
            return model
    # ESP32 in build.mcu means the classic ESP32 target; chip replies must name
    # a recognized classic variant to distinguish it from S/C/H/P families.
    if normalized == 'ESP32' and profile:
        return 'ESP32'
    return None


def _stm_model_match(reported, expected):
    report_text = str(reported or '').upper()
    expected_text = str(expected or '').upper()
    for text in (report_text, expected_text):
        if (len(re.findall(r'STM32[A-Z0-9X?]+', text)) > 1 or
                ((':' in text or '/' in text or ',' in text or ';' in text) and 'STM32' in text)):
            return None
    actual = _normalized(reported)
    configured = _normalized(expected)
    if not actual.startswith('STM32') or not configured.startswith('STM32'):
        return None
    family_actual = _STM_FAMILY.match(actual)
    family_expected = _STM_FAMILY.match(configured)
    if not family_actual or not family_expected:
        return None
    if family_actual.group(1) != family_expected.group(1):
        return False
    if len(actual) != len(configured):
        return None
    expected_masked = bool(re.search(r'[X?]', str(expected).upper()))
    if expected_masked:
        return None
    pattern = []
    wildcards = 0
    for char in str(reported).upper():
        if char in 'xX?':
            pattern.append('[A-Z0-9]')
            wildcards += 1
        elif char.isalnum():
            pattern.append(re.escape(char))
    # Broad family IDs such as STM32H7xx do not identify a model well enough.
    if wildcards > 1 or len(actual) < 9:
        return None
    return re.fullmatch(''.join(pattern), str(expected).upper()) is not None


def _stm_profile_model(profile, props):
    product = props.get('build.product_line') or props.get('build.chip') or \
              profile.get('mcu') or props.get('build.mcu')
    variant = str(props.get('build.variant') or '').strip()
    variant_key = _normalized(variant)
    product_key = _normalized(product)
    if (not re.fullmatch(r'STM32[A-Z][0-9]{3,4}[A-Z0-9]{2,}', variant_key) or
            any(char in variant.upper() for char in '/,;')):
        return product
    if not product_key.startswith('STM32') or any(char in str(product) for char in '/,;'):
        return product
    if len(product_key) == len(variant_key) and product_key == variant_key:
        return variant
    if re.search(r'[X?]', str(product).upper()):
        pattern = ''.join('[A-Z0-9]' if char in 'X?' else re.escape(char)
                          for char in str(product).upper() if char.isalnum() or char in 'X?')
        if len(product_key) < 9:
            return product
        if re.fullmatch(pattern, variant_key[:len(product_key)]):
            return variant
    return product


def _profile_model(profile, architecture):
    props = profile.get('board_properties') or {}
    if architecture == 'stm32':
        return _stm_profile_model(profile, props)
    if architecture == 'sam':
        exact = (props.get('build.product_line') or props.get('build.chip') or
                 profile.get('mcu') or props.get('build.mcu'))
        if re.fullmatch(r'(?:AT)?SAM[0-9A-Z]+', _normalized(exact)):
            return exact
        flags = str(props.get('build.extra_flags') or '')
        match = re.search(r'(?:^|\s)-D__(SAM3X[0-9A-Z]+)__', flags)
        if match:
            return 'AT' + match.group(1)
        return exact
    return props.get('build.chip') or profile.get('mcu') or props.get('build.mcu')


def _profile_flash(profile):
    props = profile.get('board_properties') or {}
    # upload.maximum_size is an application/linker limit, not chip capacity.
    return parse_capacity(props.get('build.flash_size') or profile.get('flash_size'))


def _avr_part_for_mcu(config_path, mcu):
    try:
        with open(config_path, 'r', encoding='utf-8', errors='replace') as source:
            parts = parse_avrdude_conf(source.read())
    except (OSError, TypeError):
        return {}
    expected = _normalized(mcu)
    matches = [part for part in parts if expected and expected in
               (_normalized(part.get('mcu')), _normalized(part.get('id')))]
    if not matches:
        matches = [part for part in parts if expected and
                   len(_normalized(part.get('id'))) > 1 and
                   expected.endswith(_normalized(part.get('id'))[1:])]
    return dict(matches[0]) if len(matches) == 1 else {}


def compare_board(profile, observed, language='ru'):
    """Return {status, text, reasons}; only exact evidence can produce match."""
    profile = profile if isinstance(profile, dict) else {}
    observed = observed if isinstance(observed, dict) else {}
    fqbn = str(profile.get('fqbn') or '')
    components = fqbn.split(':')
    architecture = components[1].casefold() if len(components) >= 3 else ''
    expected = _profile_model(profile, architecture)
    reasons = []
    mismatch = False
    unknown = False

    actual_model = (observed.get('chip') or observed.get('name') or
                    observed.get('mcu') or observed.get('device'))
    if architecture in ('esp32', 'esp8266'):
        expected_model = _esp_model(expected, profile=True)
        actual_model_key = _esp_model(actual_model, profile=False)
        if expected_model is None or actual_model_key is None:
            unknown = True
            reasons.append('Модель контроллера нельзя определить однозначно.')
        elif expected_model != actual_model_key:
            mismatch = True
            reasons.append('Модель контроллера не совпадает с выбранным профилем.')
        else:
            reasons.append('Модель контроллера совпадает.')
    elif architecture == 'stm32':
        actual_key = _normalized(actual_model)
        if actual_key.startswith(('ESP32', 'ESP8266', 'ATMEGA', 'ATTINY')):
            model_result = False
        else:
            model_result = _stm_model_match(actual_model, expected)
        if model_result is None:
            unknown = True
            reasons.append('Ответ или профиль STM32 содержит только семейство либо маску модели.')
        elif not model_result:
            mismatch = True
            reasons.append('Модель STM32 не совпадает с выбранным профилем.')
        else:
            reasons.append('Модель STM32 совпадает с профилем с учётом маски производителя.')
    elif architecture == 'sam':
        expected_key, actual_key = _normalized(expected), _normalized(actual_model)
        exact_pattern = r'(?:AT)?SAM[0-9A-Z]+'
        if not re.fullmatch(exact_pattern, expected_key) or not re.fullmatch(exact_pattern, actual_key):
            unknown = True
            reasons.append('Профиль не содержит точную модель SAM, подтверждённую параметрами сборки.')
        else:
            expected_family = re.sub(r'^AT', '', expected_key)
            actual_family = re.sub(r'^AT', '', actual_key)
            if expected_family == actual_family:
                reasons.append('Модель SAM-BA совпадает с точным идентификатором профиля.')
            elif expected_family.endswith('E') and expected_family[:-1] == actual_family:
                # BOSSA 1.6.1-arduino may report ATSAM3X8 while Due's profile
                # identifies SAM3X8E. That is a family-level identifier, not proof
                # of a different device revision.
                unknown = True
                reasons.append('BOSSA определил семейство SAM, но не подтвердил суффикс модели.')
            else:
                mismatch = True
                reasons.append('Модель SAM-BA не совпадает с выбранным профилем.')
    elif architecture in ('avr', 'megaavr'):
        expected_key = _normalized(expected)
        actual_key = _normalized(observed.get('mcu'))
        signature = _normalized(observed.get('signature'))
        if not actual_key and observed.get('avr_identity'):
            actual_key = _normalized(observed['avr_identity'].get('mcu'))
        if (not expected_key or not actual_key or len(signature) != 6 or
                signature in ('000000', 'FFFFFF') or
                not re.fullmatch(r'[0-9A-F]{6}', signature)):
            unknown = True
            reasons.append('Локальная база avrdude не подтвердила модель по сигнатуре.')
        elif expected_key != actual_key:
            mismatch = True
            reasons.append('Модель AVR по сигнатуре не совпадает с профилем.')
        else:
            reasons.append('Модель AVR подтверждена сигнатурой.')
    elif architecture in ('rp2040', 'rp2350'):
        family = observed.get('bootsel_family')
        expected_key = _normalized(expected)
        want = ('RP2350' if expected_key.startswith('RP2350') else
                'RP2040' if expected_key == 'RP2040' else None)
        if family not in ('RP2040', 'RP2350'):
            unknown = True
            reasons.append('BOOTSEL не сообщил поддерживаемое семейство.')
        elif want is None:
            unknown = True
            reasons.append('Профиль не указывает модель RP2040 или RP2350.')
        elif family != want:
            mismatch = True
            reasons.append('Семейство BOOTSEL не совпадает с профилем.')
        else:
            reasons.append('Совпадает только семейство BOOTSEL; точная модель не определена.')
            unknown = True
    else:
        unknown = True
        reasons.append('Для этой архитектуры однозначное сравнение не поддерживается.')

    actual_flash = (parse_capacity(observed.get('physical_flash_bytes')) or
                    parse_capacity(observed.get('flash')))
    expected_flash = _profile_flash(profile)
    if architecture in ('avr', 'megaavr') and expected_flash is None:
        expected_identity = observed.get('expected_avr_identity') or {}
        if _normalized(expected_identity.get('mcu')) == _normalized(expected):
            expected_flash = parse_capacity(expected_identity.get('physical_flash_bytes'))
    if actual_flash is None or expected_flash is None:
        unknown = True
        reasons.append('Физическая ёмкость Flash не подтверждена с обеих сторон.')
    elif actual_flash != expected_flash:
        mismatch = True
        reasons.append('Физическая ёмкость Flash не совпадает с профилем.')
    else:
        reasons.append('Физическая ёмкость Flash совпадает.')

    if mismatch:
        status, heading = 'mismatch', 'Профиль и контроллер не совпадают.'
    elif unknown:
        status, heading = 'unknown', 'Совместимость не подтверждена.'
    else:
        status, heading = 'match', 'Модель и Flash совпадают с профилем.'
    localized = [_tr(heading, language)] + [_tr(reason, language) for reason in reasons]
    protection = observed.get('protection')
    if protection is None and observed.get('security') in ('true', 'false'):
        protection = _tr('Включена' if observed.get('security') == 'true' else 'Отключена', language)
    localized.append((_tr('Состояние защиты', language) + ': ' + str(protection)) if protection else
                     _tr('Состояние защиты: неизвестно', language))
    return {'status': status, 'text': '\n'.join(localized), 'reasons': reasons}


def _braced_sections(text, keyword, regex=False):
    """Yield top-level config blocks while respecting quoted braces."""
    pattern = re.compile(r'(?m)^\s*' + (keyword if regex else re.escape(keyword)) + r'\s*\{')
    cursor = 0
    while True:
        match = pattern.search(text, cursor)
        if not match:
            return
        opening = text.find('{', match.start(), match.end())
        depth, quote, escaped = 0, False, False
        end = None
        for index in range(opening, len(text)):
            char = text[index]
            if quote:
                if escaped:
                    escaped = False
                elif char == '\\':
                    escaped = True
                elif char == '"':
                    quote = False
                continue
            if char == '"':
                quote = True
            elif char == '{':
                depth += 1
            elif char == '}':
                depth -= 1
                if depth == 0:
                    end = index
                    break
        if end is None:
            return
        yield text[opening + 1:end]
        cursor = end + 1


def parse_avrdude_conf(text):
    """Extract AVR model, signature and physical flash geometry from local config."""
    starts = list(re.finditer(r'(?m)^\s*part(?:\s+parent\s+"([^"]+)")?(?:\s+\([0-9]+\))?\s*$', text))
    raw = {}
    for index, match in enumerate(starts):
        body = text[match.end():starts[index + 1].start() if index + 1 < len(starts) else len(text)]
        def field(name):
            match = re.search(r'(?m)^\s*' + re.escape(name) + r'\s*=\s*("[^"]*"|[^;]+)\s*;', body)
            if not match:
                return None
            return match.group(1).strip().strip('"')
        signature = field('signature')
        signature_bytes = re.findall(r'0x([0-9a-fA-F]{1,2})', signature or '')
        flash = None
        memory = re.search(r'(?ms)^\s*memory\s+"flash"\s*(.*?)(?=^\s*;\s*$|^\s*memory\s+"|\Z)', body)
        if memory:
            size_match = re.search(r'(?m)^\s*size\s*=\s*(0x[0-9a-fA-F]+|[0-9]+)\s*;', memory.group(1))
            if size_match:
                try:
                    flash = int(size_match.group(1), 0)
                except ValueError:
                    pass
        part_id = field('id')
        parent = match.group(1)
        if part_id:
            raw[part_id] = {'id': part_id, 'parent': parent,
                            'mcu': field('desc'),
                            'signature': ''.join(signature_bytes).upper() if signature_bytes else None,
                            'physical_flash_bytes': flash}
    resolved = {}
    def resolve(part_id, depth=0):
        if part_id in resolved:
            return dict(resolved[part_id])
        part = raw.get(part_id)
        if not part or depth > 12:
            return {}
        result = resolve(part.get('parent'), depth + 1) if part.get('parent') else {}
        result.update({key: value for key, value in part.items()
                       if key != 'parent' and value is not None})
        resolved[part_id] = result
        return dict(result)
    parts = [resolve(part_id) for part_id in raw]
    return [part for part in parts if part.get('mcu') and part.get('signature')]


def avr_identity_from_config(config_path, signature):
    """Resolve an AVR signature only against a local avrdude.conf file."""
    try:
        with open(config_path, 'r', encoding='utf-8', errors='replace') as source:
            text = source.read()
    except (OSError, TypeError):
        return {}
    wanted = _normalized(signature)
    matches = [part for part in parse_avrdude_conf(text)
               if _normalized(part.get('signature')) == wanted]
    return dict(matches[0]) if len(matches) == 1 else {}


def avr_profile_identity_from_config(config_path, mcu):
    """Resolve selected AVR build.mcu and its flash size from local metadata."""
    return _avr_part_for_mcu(config_path, mcu)
