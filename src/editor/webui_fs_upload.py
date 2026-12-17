"""Prepare and validate the optional WebUI filesystem for a USB upload."""
import hashlib
import json
import re
import struct
from pathlib import Path

from firmware_manager import _partition_csv, parse_partition_table


def generated_webui_sketch(sketch):
    """Return the primary sketch only for an explicitly opted-in V1 payload."""
    if sketch is None:
        return None
    path = Path(sketch)
    if path.is_dir():
        path = path / (path.name + '.ino')
    if path.suffix.casefold() != '.ino' or not path.is_file():
        return None
    # A marker alone (including a mention in a comment) must never cause a write.
    # Ordinary sketches may use a legacy encoding. Only an opted-in UTF-8
    # payload needs decoding for this feature.
    raw = path.read_bytes()
    if raw.startswith(b'\xef\xbb\xbf'):
        raw = raw[3:]
    if not re.search(rb'^/\*FLPROG_WEBUI_EMBEDDED_PAYLOAD_V1:[0-9a-f]{64}:[0-9]+\s*$', raw, re.M):
        return None
    try:
        source = raw.decode('utf-8-sig')
    except UnicodeError as exc:
        raise ValueError('Скетч WebUI LittleFS должен быть в UTF-8.') from exc
    if not re.search(r'^/\*FLPROG_WEBUI_EMBEDDED_PAYLOAD_V1:[0-9a-f]{64}:[0-9]+\s*$', source, re.M):
        return None
    # Strip comments and literals before looking for an actual preprocessor directive.
    from build_service import _mask_non_code
    code = _mask_non_code(source)
    if not re.search(r'^\s*#\s*define\s+FLPROG_WEBUI_FILESYSTEM_ASSETS\s+1\s*$', code, re.M):
        return None
    return path


def is_c3_usb(fqbn, target):
    base = fqbn.split(':', 3)
    return (len(base) >= 3 and base[:2] == ['esp32', 'esp32']
            and base[2].casefold() in ('esp32c3', 'esp32c3_eis') and target.get('protocol') == 'serial')


def compiled_partition_table(artifacts):
    """Select the actual table from this build, never an installed default."""
    tables = [path for path in Path(artifacts).iterdir() if path.is_file()
              and (path.name.casefold() == 'partitions.bin'
                   or path.name.casefold().endswith('.partitions.bin'))]
    if len(tables) != 1:
        raise ValueError('Ожидалась одна бинарная таблица разделов ESP32.')
    if tables[0].stat().st_size > 0x1000:
        raise ValueError('Таблица разделов ESP32 превышает размер сектора.')
    parse_partition_table(tables[0].read_bytes())
    return tables[0]


def tool_paths(cli, config, fqbn):
    from board_service import BoardService, version_key
    service = BoardService(cli, config, Path(config).parent / 'unused-logs')
    configuration = service.configuration()
    platform = service._installed_platform('esp32', 'esp32', configuration)
    if not platform:
        raise ValueError('Не найдено выбранное ядро ESP32.')
    folder = platform['folder']
    # Fail closed if this core would ignore the per-upload extra flags.
    properties = {}
    for line in (folder / 'platform.txt').read_text(encoding='utf-8-sig').splitlines():
        if '=' in line and not line.lstrip().startswith('#'):
            key, value = line.split('=', 1)
            properties[key.strip()] = value.strip()
    pattern = properties.get('tools.esptool_py.upload.pattern', '')
    arguments = properties.get('tools.esptool_py.upload.pattern_args', '')
    board = fqbn.split(':', 3)[2]
    boards = (folder / 'boards.txt').read_text(encoding='utf-8-sig')
    tool = re.search(r'^' + re.escape(board) + r'\.upload\.tool\s*=\s*(\S+)\s*$', boards, re.M)
    if (not tool or tool.group(1) != 'esptool_py' or '{upload.pattern_args}' not in pattern
            or '{upload.flash_prefix}' not in pattern or '{upload.extra_flags}' not in arguments):
        raise ValueError('Ядро ESP32 не подтверждает поддержку upload.extra_flags для USB.')
    data = Path(configuration['directories']['data'])
    tools = data / 'packages/esp32/tools/mklittlefs'
    versions = sorted((p for p in tools.iterdir() if (p / 'mklittlefs.exe').is_file()),
                      key=lambda p: version_key(p.name), reverse=True) if tools.is_dir() else []
    if not versions:
        raise ValueError('В установленном ядре ESP32 отсутствует mklittlefs.exe.')
    # CLI lives in <bin>/FLProgIDE/tools/arduino-cli/arduino-cli.exe.
    bin_root = Path(cli).resolve().parents[3]
    runtime = bin_root / 'FLProgIDE/runtime/python.exe'
    script = bin_root / 'FLP_SAI/OpenModel/WebUI/tools/webui_fs_auto.py'
    if not runtime.is_file() or not script.is_file():
        raise ValueError('Не найден Python или инструмент сборки WebUI LittleFS.')
    return runtime, script, versions[0] / 'mklittlefs.exe'


def validate_image(output, partitions, artifacts):
    """Match the image to both the source CSV and the actual compiled partition table."""
    output, artifacts = Path(output), Path(artifacts)
    manifest = json.loads((output / 'manifest.json').read_text(encoding='utf-8'))
    if (manifest.get('formatVersion') != 1 or type(manifest.get('offset')) is not int
            or type(manifest.get('size')) is not int
            or not re.fullmatch(r'[0-9a-f]{64}', str(manifest.get('sha256', '')))
            or not re.fullmatch(r'[0-9a-f]{64}', str(manifest.get('payloadSha256', '')))
            or not isinstance(manifest.get('projectId'), str) or not manifest['projectId']):
        raise ValueError('Некорректный manifest LittleFS.')
    image = output / 'littlefs.bin'
    if (not image.is_file() or image.stat().st_size != manifest['size']
            or hashlib.sha256(image.read_bytes()).hexdigest() != manifest['sha256']):
        raise ValueError('Размер или SHA-256 образа LittleFS не совпадает.')
    table_path = compiled_partition_table(artifacts)
    actual = parse_partition_table(table_path.read_bytes())
    layout = Path(partitions)
    expected = (parse_partition_table(layout.read_bytes()) if layout.suffix.casefold() == '.bin'
                else _partition_csv(layout))
    if actual != expected:
        raise ValueError('Бинарная таблица разделов не совпадает с выбранной схемой.')
    matches = [p for p in actual if p['type'] == 1 and p['subtype'] in (0x82, 0x83)
               and p['label'] == 'spiffs' and p['offset'] == manifest['offset'] and p['size'] == manifest['size']]
    if len(matches) != 1 or matches[0]['offset'] < 0x9000:
        raise ValueError('Образ LittleFS не соответствует разделу файловой системы.')
    table = table_path.read_bytes()
    for pos in range(0, len(table), 32):
        entry = table[pos:pos + 32]
        if entry[:2] != b'\xaa\x50':
            continue
        kind, subtype, offset, size = struct.unpack_from('<BBII', entry, 2)
        if kind == 1 and subtype in (0x82, 0x83) and offset == manifest['offset'] and size == manifest['size']:
            # Encrypted and read-only partitions must never be overwritten by this path.
            if struct.unpack_from('<I', entry, 28)[0] != 0:
                raise ValueError('Запись защищённого или зашифрованного раздела запрещена.')
            break
    return image, manifest


def prepare_webui_upload(fqbn, target, sketch, profile, artifacts, cli, config, run_step, emit):
    source = generated_webui_sketch(sketch)
    if source is None:
        return None
    if not is_c3_usb(fqbn, target):
        raise ValueError('WebUI LittleFS можно загрузить только через USB на ESP32-C3. Прошивка отменена.')
    partitions = compiled_partition_table(artifacts)
    runtime, script, tool = tool_paths(cli, config, fqbn)
    output = Path(artifacts) / 'webui-littlefs'
    emit('Подготовка образа WebUI LittleFS.\n')
    # The tool imports sibling modules, so isolated mode (-I) cannot be used.
    code = run_step([str(runtime), '-B', str(script), '--sketch', str(source),
                     '--partitions', str(partitions), '--mklittlefs', str(tool), '--output', str(output)])
    if code:
        raise ValueError('Не удалось подготовить LittleFS. Прошивка отменена.')
    image, manifest = validate_image(output, partitions, artifacts)
    source_text = source.read_text(encoding='utf-8-sig')
    marker = re.search(r'^/\*FLPROG_WEBUI_EMBEDDED_PAYLOAD_V1:([0-9a-f]{64}):[0-9]+\s*$', source_text, re.M)
    if not marker or manifest['payloadSha256'] != marker.group(1):
        raise ValueError('SHA-256 данных WebUI не совпадает со скетчем.')
    emit('LittleFS проверен: раздел 0x%X, %d байт, SHA-256 %s.\n' %
         (manifest['offset'], manifest['size'], manifest['sha256']))
    return image, manifest
