"""Isolated Arduino CLI parser smoke test for the RP2040 link wrapper.

Usage (Windows):
  runtime\\python.exe -I -B -X utf8 tests\\rp2040_link_properties.py \\
      <arduino-cli.exe> <RP2040-platform-folder> [--fqbn <profile>]

The script copies only platform metadata to a temporary Arduino data directory,
uses a temporary APPDATA/config, and asks CLI to print unexpanded properties.
It does not request compilation, upload, package installation, or network access.
"""
from __future__ import print_function

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


FQBN_DEFAULT = (
    'rp2040:rp2040:flp_rpipico2w:arch=arm,dbglvl=None,dbgport=Disabled,'
    'exceptions=Disabled,flash=4194304_0,freq=150,ipbtstack=ipv4only,opt=Small,'
    'os=none,profile=Disabled,rtti=Disabled,stackprotect=Disabled,uploadmethod=default,'
    'usbstack=picosdk,wificountry=worldwide'
)
METADATA_FILES = ('platform.txt', 'platform.local.txt', 'boards.txt', 'boards.local.txt')


def _isolated_environment(root, data, user):
    keep = ('PATH', 'SystemRoot', 'WINDIR', 'COMSPEC', 'PATHEXT')
    env = {key: os.environ[key] for key in keep if key in os.environ}
    for key in ('TEMP', 'TMP', 'TMPDIR'):
        env[key] = str(root / 'temp')
    env.update({
        'APPDATA': str(root / 'appdata'),
        'LOCALAPPDATA': str(root / 'localappdata'),
        'USERPROFILE': str(root / 'userprofile'),
        'HOME': str(root / 'home'),
        'ARDUINO_DIRECTORIES_DATA': str(data),
        'ARDUINO_DIRECTORIES_USER': str(user),
    })
    for name in list(env):
        if name.startswith('ARDUINO_') and name not in (
                'ARDUINO_DIRECTORIES_DATA', 'ARDUINO_DIRECTORIES_USER'):
            del env[name]
    return env


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('arduino_cli', type=Path)
    parser.add_argument('platform_folder', type=Path,
                        help='installed RP2040 package folder containing platform.txt')
    parser.add_argument('--fqbn', default=FQBN_DEFAULT)
    args = parser.parse_args(argv)
    cli = args.arduino_cli.resolve()
    source_platform = args.platform_folder.resolve()
    if not cli.is_file() or not source_platform.is_dir():
        parser.error('CLI executable and platform folder must exist')
    if not (source_platform / 'platform.txt').is_file():
        parser.error('platform folder must contain platform.txt')
    if os.name != 'nt':
        parser.error('this smoke test requires Windows')

    editor_src = Path(__file__).resolve().parents[1] / 'src' / 'editor'
    sys.path.insert(0, str(editor_src))
    import rp2040_link

    with tempfile.TemporaryDirectory(prefix='flprog_rp2040_props_') as temporary:
        root = Path(temporary)
        appdata = root / 'appdata'
        work_root = appdata / 'flprog' / 'ide'
        data = root / 'arduino-data'
        user = root / 'arduino-user'
        package = data / 'packages' / 'rp2040' / 'hardware' / 'rp2040' / '6.0.0'
        builtin_tools = data / 'packages' / 'builtin' / 'tools'
        cli_builtin_tools = cli.parent.parent / 'arduino-builtin' / 'tools'
        for folder in (work_root / 'config', package, user / 'libraries', root / 'temp',
                       root / 'localappdata', root / 'userprofile', root / 'home'):
            folder.mkdir(parents=True, exist_ok=True)
        for name in METADATA_FILES:
            source = source_platform / name
            if source.is_file():
                shutil.copy2(str(source), str(package / name))
        if cli_builtin_tools.is_dir():
            shutil.copytree(str(cli_builtin_tools), str(builtin_tools), dirs_exist_ok=True)
        else:
            raise SystemExit('Arduino builtin tools folder is missing: %s' % cli_builtin_tools)
        portable = source_platform.parents[4]
        for index_name, fallback in (
                ('package_index.json', {'packages': []}),
                ('library_index.json', {'libraries': []})):
            index_source = portable / index_name
            index_target = data / index_name
            if index_source.is_file():
                shutil.copy2(str(index_source), str(index_target))
            else:
                index_target.write_text(json.dumps(fallback), encoding='utf-8')
        (work_root / 'config' / 'settings.json').write_text(
            json.dumps({'language': 'en'}), encoding='utf-8')
        config_path = work_root / 'config' / 'arduino-cli.json'
        config = {
            'directories': {'data': str(data), 'user': str(user),
                            'downloads': str(root / 'downloads')},
            'build_cache': {'path': str(root / 'build-cache_中文')},
            'board_manager': {'additional_urls': []},
            'network': {'proxy': 'http://127.0.0.1:1'},
        }
        config_path.write_text(json.dumps(config), encoding='utf-8')
        sketch = root / 'smoke' / 'smoke.ino'
        sketch.parent.mkdir()
        sketch.write_text('void setup() {}\nvoid loop() {}\n', encoding='utf-8')
        command = [str(cli), 'compile', '--config-file', str(config_path),
                   '--fqbn', args.fqbn, str(sketch)]
        env = _isolated_environment(root, data, user)
        old_env = os.environ.copy()
        try:
            os.environ.clear()
            os.environ.update(env)
            prepared, notice = rp2040_link.prepare_rp2040_link(command, work_root)
        finally:
            os.environ.clear()
            os.environ.update(old_env)
        if '--build-property' not in prepared:
            raise SystemExit('wrapper was not prepared: ' + (notice or 'no diagnostic'))
        if '--only-compilation-database' in prepared:
            raise SystemExit('refusing to run a compilation-database command')
        wrapped = prepared[-1]
        if not wrapped.startswith(rp2040_link.RECIPE_PROPERTY + '="'):
            raise SystemExit('unexpected build-property quoting: ' + wrapped)

        # This command prints properties only. No compile or upload flags are added.
        cli_command = prepared + ['--show-properties=unexpanded']
        try:
            result = subprocess.run(cli_command, cwd=str(root), env=env, shell=False,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    universal_newlines=True, encoding='utf-8', errors='replace',
                                    timeout=30)
        except subprocess.TimeoutExpired:
            raise SystemExit('Arduino CLI property query timed out')
        if result.returncode:
            sys.stderr.write(result.stderr)
            raise SystemExit('Arduino CLI property query failed with code %s' % result.returncode)
        output = result.stdout
        property_lines = [line for line in output.splitlines()
                          if line.startswith(rp2040_link.RECIPE_PROPERTY + '=')]
        if len(property_lines) != 1:
            raise SystemExit('expected exactly one complete recipe.c.combine.pattern line, found %d' %
                             len(property_lines))
        expected_value = wrapped.split('=', 1)[1]
        actual_value = property_lines[0].split('=', 1)[1]
        if actual_value != expected_value:
            raise SystemExit('CLI changed the complete linker recipe property:\nEXPECTED: %s\nACTUAL:   %s' %
                             (expected_value, actual_value))
        if 'rp2040_link_runner.py' not in property_lines[0]:
            raise SystemExit('recipe property line does not reference the wrapper')
        if 'rp2040_link_runner.py' not in wrapped:
            raise SystemExit('prepared recipe does not reference the wrapper')
        print('PASS: CLI retained the complete recipe.c.combine.pattern line unchanged.')
        print(notice)
        return 0


if __name__ == '__main__':
    sys.exit(main())
