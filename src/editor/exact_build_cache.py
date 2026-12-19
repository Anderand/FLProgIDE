"""Conservative reuse of successful, isolated Arduino CLI output directories.

Project, explicit library and active platform files are content hashed. Global
library collections and installed tools use names, sizes and modification times.
This is a local performance cache, not a security boundary. A tool replaced
while preserving its metadata must be followed by clearing the cache.
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path


def _link(path):
    return path.is_symlink() or bool(getattr(path.lstat(), 'st_file_attributes', 0) & 0x400)


def _files(root, omit_build=False):
    """Enumerate an owned tree without following symlinks or junctions."""
    root = Path(root)
    if not root.exists():
        if os.path.lexists(root):
            raise ValueError('Dangling link')
        return
    if _link(root):
        raise ValueError('Linked input')
    if root.is_file():
        yield '', root
        return
    if not root.is_dir():
        raise ValueError('Unsupported input')
    def fail(error):
        raise error
    for parent, dirs, names in os.walk(root, topdown=True, followlinks=False, onerror=fail):
        folder = Path(parent)
        if omit_build and folder == root:
            dirs[:] = [name for name in dirs if name.casefold() != 'build']
        dirs.sort(key=str.casefold)
        names.sort(key=str.casefold)
        for name in dirs + names:
            if _link(folder / name):
                raise ValueError('Linked input')
        for name in names:
            path = folder / name
            if not path.is_file():
                raise ValueError('Non-regular input')
            yield path.relative_to(root).as_posix(), path


def _part(digest, value):
    raw = str(value).encode('utf-8', 'surrogatepass')
    digest.update(len(raw).to_bytes(8, 'big'))
    digest.update(raw)


def _tree(digest, root, *, metadata=False, omit_build=False, check_source=False, flprog_guard=False):
    root = Path(root).absolute()
    _part(digest, os.path.normcase(str(root)))
    _part(digest, root.exists())
    if metadata:
        _metadata_tree(digest, root)
        return
    for name, path in _files(root, omit_build):
        _part(digest, name)
        if metadata:
            stat = path.stat()
            _part(digest, stat.st_size)
            _part(digest, stat.st_mtime_ns)
        else:
            content = hashlib.sha256()
            with path.open('rb') as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                    content.update(chunk)
            digest.update(content.digest())
        if check_source and path.suffix.casefold() in (
                '.ino', '.h', '.hpp', '.hh', '.hxx', '.c', '.cpp', '.cc', '.cxx', '.s', '.asm'):
            # External file directives and volatile macros cannot be keyed from
            # the sketch tree alone. Reject even occurrences in comments.
            raw = path.read_bytes()
            if flprog_guard:
                # FLProg emits this optional hook. Its contract is that the
                # macro is defined in the sketch or command flags only.
                guarded = (rb'^[ \t]*#[ \t]*ifdef[ \t]+RT_HW_SPECIAL_INCLUDE[ \t]*\r?\n'
                           rb'[ \t]*#[ \t]*include[ \t]+RT_HW_SPECIAL_INCLUDE[ \t]*\r?\n'
                           rb'[ \t]*#[ \t]*endif[ \t]*\r?$')
                remainder = re.sub(guarded, b'', raw, flags=re.MULTILINE)
                if re.search(rb'\bRT_HW_SPECIAL_INCLUDE\b', remainder):
                    raise ValueError('Defined FLProg include hook')
                raw = remainder
            if re.search(rb'__DATE__|__TIME__|__TIMESTAMP__|__has_include|__has_embed|'
                         rb'\.incbin|\.include|\?\?/|\\\r?\n|'
                         rb'^\s*#\s*(?:include_next|embed)\b|'
                         rb'^\s*#\s*pragma[ \t]+(?!once\b|pack\b)',
                         raw, re.MULTILINE):
                raise ValueError('Unsupported source dependency')
            for directive in re.finditer(rb'^[ \t]*#[ \t]*include\b([^\r\n]*)', raw, re.MULTILINE):
                operand = directive.group(1).strip()
                match = re.match(rb'(?:<([^>]+)>|"([^"]+)")', operand)
                if not match:
                    raise ValueError('Unsupported include')
                header = match.group(1) or match.group(2)
                if header.startswith((b'/', b'\\')) or b':' in header or b'..' in header:
                    raise ValueError('External include')


def _metadata_tree(digest, root):
    """Use DirEntry metadata to avoid repeated Windows filesystem queries."""
    if not root.exists():
        return
    if _link(root):
        raise ValueError('Linked input')
    stack = [(str(root), '')]
    while stack:
        folder, prefix = stack.pop()
        with os.scandir(folder) as iterator:
            entries = sorted(iterator, key=lambda entry: entry.name.casefold())
        children = []
        for entry in entries:
            stat = entry.stat(follow_symlinks=False)
            if entry.is_symlink() or getattr(stat, 'st_file_attributes', 0) & 0x400:
                raise ValueError('Linked input')
            name = prefix + entry.name
            _part(digest, name)
            if entry.is_dir(follow_symlinks=False):
                children.append((entry.path, name + '/'))
            elif entry.is_file(follow_symlinks=False):
                _part(digest, stat.st_size)
                _part(digest, stat.st_mtime_ns)
            else:
                raise ValueError('Non-regular input')
        stack.extend(reversed(children))


def _tool_roots(packages, platform):
    """Resolve tool names appearing in the platform's recipes and board menus."""
    recipes = b'\n'.join(path.read_bytes() for name in
                         ('platform.txt', 'platform.local.txt', 'boards.txt', 'boards.local.txt')
                         for path in [platform / name] if path.is_file())
    names = {name.decode('ascii') for name in
             re.findall(rb'runtime\.tools\.([A-Za-z0-9_.+-]+)\.path', recipes)}
    if b'runtime.tools.{' in recipes:
        if b'runtime.tools.{build.chip_variant}-libs.path' not in recipes:
            raise ValueError('Unsupported dynamic tool reference')
        names.add('*-libs')
    if not packages.is_dir():
        return []
    roots = []
    for vendor in packages.iterdir():
        tools = vendor / 'tools'
        if not tools.is_dir():
            continue
        for tool in tools.iterdir():
            if (tool.name in names or any(name.startswith(tool.name + '-') for name in names) or
                    ('*-libs' in names and tool.name.endswith('-libs'))):
                roots.append(tool)
    return sorted(roots, key=lambda path: str(path).casefold())


def build_input_key(command, project, *, config_data=None):
    """Return a key, or None if inputs cannot be inspected conservatively.

    The command must be a compile command before output paths are appended.
    Configuration may be supplied as the resolved CLI config for tests.
    """
    try:
        command = [str(value) for value in command]
        if len(command) < 4 or command[1] != 'compile':
            return None
        if any('RT_HW_SPECIAL_INCLUDE' in value for value in command):
            return None
        if any(os.environ.get(name) for name in ('CPATH', 'C_INCLUDE_PATH', 'CPLUS_INCLUDE_PATH',
                'LIBRARY_PATH', 'GCC_EXEC_PREFIX', 'COMPILER_PATH', 'GCC_SPECS')):
            return None
        config = Path(command[command.index('--config-file') + 1]).absolute()
        if not config.is_file() or not Path(command[0]).is_file() or not Path(project).exists():
            return None
        fqbn = command[command.index('--fqbn') + 1]
        vendor, arch, _board = fqbn.split(':', 2)
        if not all(re.fullmatch(r'[\w.-]+', value) and value not in ('.', '..')
                   for value in (vendor, arch)):
            return None
        # Reject unknown options, particularly arbitrary external profiles,
        # keys, or output destinations. Jobs and verbosity do not affect bytes.
        options = []
        libraries = []
        index = 2
        while index < len(command) - 1:
            arg = command[index]
            if arg in ('--config-file', '--fqbn', '--jobs', '--warnings', '--library',
                       '--libraries', '--build-property') and index + 1 < len(command) - 1:
                value = command[index + 1]
                if arg in ('--library', '--libraries'):
                    if ',' in value:
                        return None
                    libraries.append((Path(value), arg == '--libraries'))
                    options.extend((arg, value))
                elif arg == '--build-property':
                    # Only the generated network defines are known to be local.
                    if not re.fullmatch(r'compiler\.cpp\.extra_flags=(?:-D[\w=]+\s*)+', value):
                        return None
                    options.extend((arg, value))
                elif arg != '--jobs':
                    options.extend((arg, value))
                index += 2
            elif arg == '--verbose':
                index += 1
            else:
                return None
        if Path(command[-1]).absolute() != Path(project).absolute():
            return None
        if config_data is None:
            from board_service import BoardService
            config_data = BoardService(command[0], config, config.parent / 'unused-logs').configuration()
        directories = config_data['directories']
        data, user = Path(directories['data']), Path(directories['user'])
        if not data.is_absolute() or not user.is_absolute():
            return None
        user_platform = user / 'hardware' / vendor / arch
        family = data / 'packages' / vendor / 'hardware' / arch
        if (user_platform / 'boards.txt').is_file():
            platform = user_platform
        else:
            from board_service import version_key
            candidates = [path.parent for path in family.glob('*/boards.txt')]
            if not candidates:
                return None
            platform = max(candidates, key=lambda path: version_key(path.name))
        digest = hashlib.sha256()
        _part(digest, 'flprog-exact-v1')
        for item in [os.path.normcase(os.getcwd()), str(Path(command[0]).absolute()),
                     str(config), str(Path(project).absolute()), *options]:
            _part(digest, item)
        # Environment affects compiler discovery and recipe expansion.
        for key, value in sorted(os.environ.items()):
            _part(digest, key)
            _part(digest, value)
        _tree(digest, command[0])
        _tree(digest, config)
        _part(digest, json.dumps(config_data, sort_keys=True))
        _tree(digest, project, omit_build=True, check_source=True, flprog_guard=True)
        _tree(digest, platform)
        # Other platforms may supply cores. Only tools referenced by this
        # platform are inventoried, including all installed matching versions.
        packages = data / 'packages'
        for package in sorted(packages.iterdir(), key=lambda path: str(path).casefold()):
            _tree(digest, package / 'hardware', metadata=True)
        for tool in _tool_roots(packages, platform):
            _tree(digest, tool, metadata=True)
        _tree(digest, user / 'hardware', metadata=True)
        _tree(digest, user / 'libraries', metadata=True)
        builtin = directories.get('builtin', {})
        if builtin:
            builtin_libraries = builtin.get('libraries')
            if not builtin_libraries or not Path(builtin_libraries).is_absolute():
                return None
            _tree(digest, builtin_libraries, metadata=True)
        for library, collection in libraries:
            _tree(digest, library, metadata=collection, check_source=not collection)
        return digest.hexdigest()
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        return None


def _manifest(root):
    result = {}
    for name, path in _files(root):
        if not name:
            raise ValueError('Artifact root must be a directory')
        digest = hashlib.sha256()
        with path.open('rb') as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(chunk)
        result[name] = [path.stat().st_size, digest.hexdigest()]
    return result


_SIZE_LINE = re.compile(
    r'^(?:Sketch uses|Скетч использует|Global variables use|Глобальные переменные используют)'
    r'\s+[\d, ]+\s*(?:bytes|байт(?:а|ов)?)\b.*?\(\d+%\)', re.I)
_FLASH_LINE = re.compile(r'^(?:Sketch uses|Скетч использует)\b', re.I)
_RAM_LINE = re.compile(r'^(?:Global variables use|Глобальные переменные используют)\b', re.I)


def size_report_line(line):
    """Return a compiler size summary line, or None for unrelated output."""
    if not isinstance(line, str):
        return None
    line = line.strip()
    if len(line) > 512 or '\n' in line or '\r' in line or not _SIZE_LINE.match(line):
        return None
    return line


def _size_report(report):
    if not isinstance(report, list) or len(report) != 2:
        return None
    lines = [size_report_line(line) for line in report]
    if not all(lines) or not any(_FLASH_LINE.match(line) for line in lines) or not any(
            _RAM_LINE.match(line) for line in lines):
        return None
    return lines


def _read_manifest(path):
    value = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(value, dict):
        raise ValueError('Invalid cache manifest')
    if isinstance(value.get('files'), dict):
        report = _size_report(value.get('size_report'))
        if report is None:
            raise ValueError('Invalid size report')
        return value['files'], report
    # Legacy entries contain only the file manifest.
    return value, None


def recover_esp32_size_report(command, artifacts):
    """Measure a verified legacy ELF using the selected platform's size recipe.

    Only the size executable is invoked, with fixed arguments. Unknown recipes,
    ambiguous artifacts and missing properties leave the report unavailable.
    """
    try:
        command = [str(value) for value in command]
        fqbn = command[command.index('--fqbn') + 1]
        config = command[command.index('--config-file') + 1]
        if not fqbn.casefold().startswith('esp32:esp32:'):
            return None
        elfs = list(Path(artifacts).glob('*.elf'))
        if len(elfs) != 1 or not elfs[0].is_file() or _link(elfs[0]):
            return None
        flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
        details = subprocess.run([command[0], 'board', 'details', '--config-file', config,
                                  '--fqbn', fqbn, '--show-properties=expanded'],
                                 capture_output=True, text=True, encoding='utf-8', errors='replace',
                                 timeout=30, creationflags=flags, check=True)
        properties = dict(line.split('=', 1) for line in details.stdout.splitlines() if '=' in line)
        maximum = int(properties['upload.maximum_size'])
        ram_maximum = int(properties['upload.maximum_data_size'])
        if maximum <= 0 or ram_maximum <= 0:
            return None
        size_name = properties['compiler.size.cmd']
        if not re.fullmatch(r'(?:xtensa(?:-[a-z0-9]+)*|riscv32(?:-[a-z0-9]+)*)-elf-size(?:\.exe)?',
                            size_name, re.I):
            return None
        if os.name == 'nt' and not size_name.casefold().endswith('.exe'):
            size_name += '.exe'
        compiler_path = Path(properties['compiler.path'])
        if not compiler_path.is_absolute() or not (compiler_path / size_name).is_file():
            return None
        patterns = [re.compile(properties[key]) for key in ('recipe.size.regex', 'recipe.size.regex.data')]
        output = subprocess.run([str(compiler_path / size_name), '-A', str(elfs[0])],
                                capture_output=True, text=True, encoding='utf-8', errors='replace',
                                timeout=15, creationflags=flags, check=True).stdout
        values = []
        for pattern in patterns:
            matches = [match for line in output.splitlines() if (match := pattern.search(line))]
            if not matches:
                return None
            values.append(sum(int(match.group(1)) for match in matches))
        flash, ram = values
        if flash > maximum or ram > ram_maximum or flash < 0 or ram < 0:
            return None
        return [f'Sketch uses {flash} bytes ({flash * 100 // maximum}%) of program storage space. Maximum is {maximum} bytes.',
                f'Global variables use {ram} bytes ({ram * 100 // ram_maximum}%) of dynamic memory, '
                f'leaving {ram_maximum - ram} bytes for local variables. Maximum is {ram_maximum} bytes.']
    except (OSError, ValueError, KeyError, IndexError, TypeError, re.error, subprocess.SubprocessError):
        return None


class ExactBuildCache:
    """Publish and restore complete output directories with integrity checks."""
    MAX_ENTRIES = 16
    MAX_BYTES = 2 * 1024 ** 3
    def __init__(self, root, key):
        if not re.fullmatch(r'[0-9a-f]{64}', key):
            raise ValueError('Invalid cache key')
        self.root = Path(root)
        self.entry = self.root / key
        self.size_report = None

    def restore(self, destination, *, require_size_report=False):
        destination = Path(destination)
        self.size_report = None
        try:
            if not destination.is_dir() or _link(destination) or any(destination.iterdir()):
                return False
            if not self.entry.is_dir() or _link(self.entry):
                return False
            expected, report = _read_manifest(self.entry / 'manifest.json')
            if require_size_report and report is None:
                return False
            source = self.entry / 'payload'
            if not expected or _manifest(source) != expected:
                return False
            with tempfile.TemporaryDirectory(prefix='.restore-', dir=destination.parent) as temporary:
                staged = Path(temporary) / 'payload'
                shutil.copytree(source, staged)
                if _manifest(staged) != expected:
                    return False
                destination.rmdir()
                try:
                    staged.rename(destination)
                except OSError:
                    destination.mkdir(exist_ok=True)
                    return False
            self.size_report = report
            return True
        except (OSError, ValueError, TypeError):
            return False

    def store(self, source, size_report=None):
        try:
            report = _size_report(size_report) if size_report is not None else None
            if size_report is not None and report is None:
                return False
            source = Path(source)
            expected = _manifest(source)
            if not expected:
                return False
            self.root.mkdir(parents=True, exist_ok=True)
            if _link(self.root):
                return False
            with tempfile.TemporaryDirectory(prefix='.store-', dir=self.root) as temporary:
                staged = Path(temporary) / 'entry'
                staged.mkdir()
                shutil.copytree(source, staged / 'payload')
                if _manifest(staged / 'payload') != expected:
                    return False
                manifest = {'files': expected, 'size_report': report} if report else expected
                (staged / 'manifest.json').write_text(json.dumps(manifest, sort_keys=True), encoding='utf-8')
                try:
                    staged.rename(self.entry)
                except OSError:
                    # A legacy entry can be enriched only when its verified
                    # payload is byte-for-byte identical to this compilation.
                    if not report or not self.entry.is_dir() or _link(self.entry):
                        return False
                    old_files, old_report = _read_manifest(self.entry / 'manifest.json')
                    if old_report or old_files != expected or _manifest(self.entry / 'payload') != expected:
                        return False
                    replacement = self.entry / ('.manifest-' + os.path.basename(temporary) + '.tmp')
                    try:
                        with replacement.open('x', encoding='utf-8') as stream:
                            json.dump(manifest, stream, sort_keys=True)
                        os.replace(replacement, self.entry / 'manifest.json')
                    finally:
                        replacement.unlink(missing_ok=True)
            self._prune()
            return True
        except (OSError, ValueError, TypeError):
            return False

    def add_size_report(self, report):
        """Enrich a verified legacy entry after measuring its restored ELF."""
        report = _size_report(report)
        if not report:
            return False
        replacement = None
        try:
            if not self.entry.is_dir() or _link(self.entry):
                return False
            files, previous = _read_manifest(self.entry / 'manifest.json')
            if previous or not files or _manifest(self.entry / 'payload') != files:
                return False
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', prefix='.manifest-',
                                             suffix='.tmp', dir=self.entry, delete=False) as stream:
                replacement = Path(stream.name)
                json.dump({'files': files, 'size_report': report}, stream, sort_keys=True)
            os.replace(replacement, self.entry / 'manifest.json')
            return True
        except (OSError, ValueError, TypeError):
            return False
        finally:
            if replacement is not None:
                replacement.unlink(missing_ok=True)

    def _prune(self):
        """Remove only validated cache entries, oldest first, on a best-effort basis."""
        entries = []
        try:
            for entry in self.root.iterdir():
                if (not re.fullmatch(r'[0-9a-f]{64}', entry.name) or
                        not entry.is_dir() or _link(entry)):
                    continue
                try:
                    # Refuse to traverse links or remove unrelated directory layouts.
                    files = dict(_files(entry))
                    if 'manifest.json' not in files or any(
                            name != 'manifest.json' and not name.startswith('payload/')
                            for name in files):
                        continue
                    manifest, _report = _read_manifest(files['manifest.json'])
                    if not manifest or _manifest(entry / 'payload') != manifest:
                        continue
                    size = sum(item[0] for item in manifest.values())
                    entries.append((files['manifest.json'].stat().st_mtime_ns, size, entry))
                except (OSError, ValueError, TypeError, KeyError):
                    continue
            total = sum(size for _stamp, size, _entry in entries)
            count = len(entries)
            for _stamp, size, entry in sorted(entries):
                if count <= self.MAX_ENTRIES and total <= self.MAX_BYTES:
                    break
                if entry == self.entry:
                    continue
                try:
                    shutil.rmtree(entry)
                except OSError:
                    continue
                total -= size
                count -= 1
        except OSError:
            pass
