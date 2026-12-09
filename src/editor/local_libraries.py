"""Resolve project-local Arduino library roots without touching global installs."""
import hashlib
import os
from pathlib import Path


def canonical_path(path):
    return os.path.normcase(str(Path(path).resolve()))


def _is_reparse(path):
    path = Path(path)
    return path.is_symlink() or bool(getattr(path.lstat(), 'st_file_attributes', 0) & 0x400)


def regular_library_files(folder):
    """List and validate regular files in one library tree; never follow links."""
    folder = Path(folder).absolute()
    if not folder.is_dir() or _is_reparse(folder):
        raise ValueError('Папка локальной библиотеки должна быть обычным каталогом: ' + str(folder))
    files = []
    for parent, directories, names in os.walk(str(folder), followlinks=False):
        for name in directories + names:
            path = Path(parent) / name
            if _is_reparse(path):
                raise ValueError('Ссылки в локальной библиотеке не поддерживаются: ' + str(path))
        for name in names:
            path = Path(parent) / name
            if path.is_file():
                files.append(path)
    return sorted(files, key=lambda path: path.relative_to(folder).as_posix().casefold())


def library_fingerprint(folder):
    """Hash relative names and file bytes, independent of timestamps."""
    folder = Path(folder).absolute()
    digest = hashlib.sha256()
    for path in regular_library_files(folder):
        relative = path.relative_to(folder).as_posix().encode('utf-8')
        digest.update(len(relative).to_bytes(4, 'big'))
        digest.update(relative)
        raw = path.read_bytes()
        digest.update(len(raw).to_bytes(8, 'big'))
        digest.update(raw)
    return digest.hexdigest()


def project_library_roots(project):
    """Return immediate, valid library roots in `<sketch folder>/libraries`."""
    if project is None:
        return []
    project = Path(project).absolute()
    if project.is_file() and project.suffix.casefold() == '.ino':
        project = project.parent
    collection = project / 'libraries'
    if os.path.lexists(str(collection)) and _is_reparse(collection):
        raise ValueError('Папка libraries проекта не должна быть ссылкой: ' + str(collection))
    if not collection.exists():
        return []
    if not collection.is_dir() or _is_reparse(collection):
        raise ValueError('Папка libraries проекта должна быть обычным каталогом: ' + str(collection))

    result = []
    for entry in sorted(collection.iterdir(), key=lambda path: path.name.casefold()):
        if _is_reparse(entry):
            raise ValueError('Ссылки в папке libraries проекта не поддерживаются: ' + str(entry))
        if not entry.is_dir():
            continue
        properties = entry / 'library.properties'
        if properties.exists() and (_is_reparse(properties) or not properties.is_file()):
            raise ValueError('Некорректный library.properties: ' + str(properties))
        files = regular_library_files(entry)
        has_header = any(path.suffix.casefold() in ('.h', '.hpp') for path in files)
        if properties.exists() and not has_header:
            raise ValueError('В локальной библиотеке нет заголовков .h/.hpp: ' + str(entry))
        if properties.is_file() or has_header:
            result.append(entry.resolve())
    return result


def project_folder(project):
    project = Path(project).absolute()
    if project.is_file() and project.suffix.casefold() == '.ino':
        return project.parent
    return project


def remap_project_library_arguments(command, project, cached_sketch):
    """Use the synchronized private copies for local libs in a cached build."""
    source_collection = project_folder(project) / 'libraries'
    cached_collection = Path(cached_sketch) / 'libraries'
    for index, option in enumerate(command[:-1]):
        if option != '--library':
            continue
        original = Path(command[index + 1]).resolve()
        if canonical_path(original.parent) != canonical_path(source_collection):
            continue
        cached = cached_collection / original.name
        if not cached.is_dir():
            raise ValueError('Локальная библиотека отсутствует в синхронизированном кэше: ' + str(original))
        command[index + 1] = str(cached)
    return command


def compile_library_arguments(project, configured_roots):
    """Return CLI options with project libraries before configured collections."""
    options = []
    seen = set()
    local_roots = project_library_roots(project)
    for folder in local_roots:
        key = canonical_path(folder)
        if key in seen:
            continue
        seen.add(key)
        options.extend(['--library', str(folder)])
    global_roots = []
    for folder in configured_roots or []:
        path = Path(folder).expanduser()
        if not path.is_dir():
            continue
        key = canonical_path(path)
        if key in seen:
            continue
        seen.add(key)
        global_roots.append(path.resolve())
    for folder in global_roots:
        options.extend(['--libraries', str(folder)])
    return options, local_roots
