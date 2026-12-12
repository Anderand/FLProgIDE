"""Stdlib-only runner that passes build-local linker paths as relative arguments."""
from __future__ import print_function

import os
import ntpath
import re
import json
import subprocess
import sys


def _inside_build(path, build_path):
    """Return a relative path only for an absolute path contained by build_path."""
    if not path or not os.path.isabs(path):
        return None
    build_root = os.path.abspath(build_path)
    candidate = os.path.abspath(path)
    comparison_root = os.path.normcase(build_root)
    comparison_candidate = os.path.normcase(candidate)
    try:
        common = os.path.commonpath((comparison_root, comparison_candidate))
    except (ValueError, OSError):
        return None
    if common != comparison_root:
        return None
    relative = os.path.relpath(candidate, build_root)
    return '.' if relative == os.curdir else relative


def _supported_compiler(path):
    name = os.path.basename(path).casefold()
    return bool(re.fullmatch(r'.+-g\+\+(?:\.exe)?', name))


def _ui_language(build_path):
    try:
        current = os.path.abspath(build_path)
        while True:
            if os.path.basename(current).casefold() == 'ide':
                settings = os.path.join(current, 'config', 'settings.json')
                try:
                    with open(settings, 'r', encoding='utf-8-sig') as stream:
                        value = json.loads(stream.read())
                except (OSError, ValueError):
                    return 'ru'
                return 'en' if isinstance(value, dict) and value.get('language') == 'en' else 'ru'
            parent = os.path.dirname(current)
            if parent == current:
                break
            current = parent
    except (OSError, TypeError, ValueError):
        pass
    return 'ru'


def _relative_token(path, build_path):
    relative = _inside_build(path, build_path)
    if relative is None:
        return path
    # Keep a file whose basename starts with an option/response marker from
    # being interpreted as another compiler argument.
    if relative.startswith(('-', '@')):
        return os.path.join('.', relative)
    return relative


def _standard_core_archive(path, build_path):
    """Relativize only Arduino CLI's standard cached core.a beside sketches/<id>."""
    build_path = str(build_path)
    path = str(path)
    windows_paths = os.name == 'nt' or bool(ntpath.splitdrive(build_path)[0]) or '\\' in build_path
    pathmod = ntpath if windows_paths else os.path
    normalized_build = pathmod.normpath(pathmod.abspath(build_path))
    if pathmod.basename(pathmod.dirname(normalized_build)).casefold() != 'sketches':
        return None
    cache_root = pathmod.dirname(pathmod.dirname(normalized_build))
    candidate = pathmod.normpath(pathmod.abspath(pathmod.join(normalized_build, path)))
    if pathmod.basename(candidate).casefold() != 'core.a':
        return None
    digest = pathmod.basename(pathmod.dirname(candidate))
    if not re.fullmatch(r'[0-9a-fA-F]{32}', digest):
        return None
    expected = pathmod.normpath(pathmod.join(cache_root, 'cores', digest, 'core.a'))
    if pathmod.normcase(candidate) != pathmod.normcase(expected):
        return None
    return pathmod.relpath(expected, normalized_build)


def _rewrite_wl_argument(argument, build_path):
    for prefix in ('-Wl,--script=', '-Wl,--script,', '-Wl,-Map,', '-Wl,-Map='):
        if argument.startswith(prefix):
            path = argument[len(prefix):]
            return prefix + _relative_token(path, build_path)
    return argument


def _rewrite_arguments(arguments, build_path):
    rewritten = []
    index = 0
    while index < len(arguments):
        argument = str(arguments[index])
        if argument == '-L' and index + 1 < len(arguments):
            rewritten.extend((argument, _relative_token(str(arguments[index + 1]), build_path)))
            index += 2
            continue
        if argument == '-o' and index + 1 < len(arguments):
            rewritten.extend((argument, _relative_token(str(arguments[index + 1]), build_path)))
            index += 2
            continue
        if argument.startswith('-L') and len(argument) > 2:
            rewritten.append('-L' + _relative_token(argument[2:], build_path))
        elif argument.startswith('-o') and len(argument) > 2:
            candidate = argument[2:]
            if os.path.isabs(candidate):
                rewritten.append('-o' + _relative_token(candidate, build_path))
            else:
                rewritten.append(argument)
        elif argument.startswith('@') and len(argument) > 1:
            rewritten.append('@' + _relative_token(argument[1:], build_path))
        elif argument.startswith('-Wl,'):
            rewritten.append(_rewrite_wl_argument(argument, build_path))
        elif argument.casefold().endswith('.a'):
            standard_core = _standard_core_archive(argument, build_path)
            rewritten.append(standard_core if standard_core is not None else _relative_token(argument, build_path))
        elif argument.casefold().endswith(('.o', '.obj')):
            rewritten.append(_relative_token(argument, build_path))
        else:
            rewritten.append(argument)
        index += 1
    return rewritten


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) < 2:
        print('Usage: rp2040_link_runner.py <build.path> <g++> [arguments...]', file=sys.stderr)
        return 2
    build_path, compiler = argv[0], argv[1]
    language = _ui_language(build_path)
    if not os.path.isabs(build_path) or not os.path.isdir(build_path):
        message = ('RP2040 linker wrapper: build.path must be an existing absolute directory.'
                   if language == 'en' else
                   'Обёртка компоновщика RP2040: build.path должен быть существующей абсолютной папкой.')
        print(message, file=sys.stderr)
        return 2
    if not os.path.isabs(compiler):
        message = ('RP2040 linker wrapper: compiler path must be absolute.' if language == 'en' else
                   'Обёртка компоновщика RP2040: путь к компилятору должен быть абсолютным.')
        print(message, file=sys.stderr)
        return 2
    if not _supported_compiler(compiler):
        message = ('RP2040 linker wrapper: expected an *-g++ or *-g++.exe compiler.'
                   if language == 'en' else
                   'Обёртка компоновщика RP2040: ожидался компилятор с именем *-g++ или *-g++.exe.')
        print(message, file=sys.stderr)
        return 2
    command = [compiler] + _rewrite_arguments(argv[2:], build_path)
    try:
        result = subprocess.run(command, cwd=build_path, shell=False, check=False)
    except OSError as exc:
        prefix = ('RP2040 linker wrapper: could not start the linker: '
                  if language == 'en' else
                  'Обёртка компоновщика RP2040: не удалось запустить компоновщик: ')
        print(prefix + str(exc), file=sys.stderr)
        return getattr(exc, 'winerror', None) or getattr(exc, 'errno', None) or 127
    return int(result.returncode)


if __name__ == '__main__':
    sys.exit(main())
