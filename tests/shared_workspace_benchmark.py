"""Reproducible temporary-tree comparison: prior and current workspace sync."""
import argparse
import os
import sys
import tempfile
import time
from pathlib import Path


def legacy_regular_files(folder, exclude_build=False):
    """Previous sync walker, retained here only as a benchmark baseline."""
    folder = Path(folder).absolute()
    files = {}
    if not folder.exists():
        return files

    def check(path):
        if path.is_symlink() or getattr(path.lstat(), 'st_file_attributes', 0) & 0x400:
            raise ValueError('Benchmark baseline refuses links: ' + str(path))

    check(folder)
    for parent, directories, names in os.walk(str(folder), followlinks=False):
        for name in directories + names:
            check(Path(parent) / name)
        if exclude_build:
            directories[:] = [name for name in directories if name.casefold() != 'build']
        for name in names:
            path = Path(parent) / name
            relative = path.relative_to(folder).as_posix()
            if exclude_build and relative.split('/', 1)[0].casefold() == 'build':
                continue
            files[relative] = path
    return files


def legacy_sync(workspace, project):
    """Previous sync algorithm, run only inside a temporary benchmark tree."""
    project = Path(project).absolute()
    workspace.original = project
    source = legacy_regular_files(project, exclude_build=True)
    primary = project.name + '.ino'
    if primary not in source:
        raise ValueError('Missing benchmark sketch primary.')
    incoming = {('flp2_sketch.ino' if name == primary else name): path
                for name, path in source.items()}
    workspace.sketch.mkdir(parents=True, exist_ok=True)
    existing = legacy_regular_files(workspace.sketch, exclude_build=True)
    for name in sorted(set(existing) - set(incoming)):
        target = existing[name]
        target.resolve().relative_to(workspace.sketch.resolve())
        target.unlink()
    for parent, directories, _names in os.walk(str(workspace.sketch), topdown=False):
        for name in directories:
            directory = Path(parent) / name
            if not any(directory.iterdir()):
                directory.rmdir()
    changed = unchanged = 0
    for name, path in incoming.items():
        target = workspace.sketch / name
        raw = path.read_bytes()
        if target.is_file() and target.read_bytes() == raw:
            unchanged += 1
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
        changed += 1
    return {'changed': changed, 'unchanged': unchanged}


def populate_compiler_build(workspace, file_count):
    build = workspace.sketch / 'build' / 'core-cache'
    empty_root = workspace.sketch / 'build' / 'empty-cache'
    for index in range(file_count):
        shard = build / ('shard-%04d' % (index // 50))
        shard.mkdir(parents=True, exist_ok=True)
        (shard / ('object-%06d.bin' % index)).write_bytes(b'x' * 128)
    for index in range(max(10, file_count // 50)):
        (empty_root / ('empty-%04d' % index)).mkdir(parents=True, exist_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--files', type=int, default=5000,
                        help='number of small private compiler objects (default: 5000)')
    args = parser.parse_args()
    if args.files < 1:
        parser.error('--files must be positive')

    with tempfile.TemporaryDirectory(prefix='flprog-shared-workspace-bench-') as temporary:
        root = Path(temporary)
        appdata = root / 'APPDATA'
        appdata.mkdir()
        previous_appdata = os.environ.get('APPDATA')
        os.environ['APPDATA'] = str(appdata)
        try:
            editor_src = Path(__file__).resolve().parents[1] / 'src' / 'editor'
            sys.path.insert(0, str(editor_src))
            from shared_build_cache import SharedBuildWorkspace

            project = root / 'SyntheticProject'
            project.mkdir()
            (project / 'SyntheticProject.ino').write_text(
                'void setup() {}\nvoid loop() {}\n', encoding='utf-8')
            (project / 'source.cpp').write_text('int value() { return 42; }\n', encoding='utf-8')
            results = {}
            for label, sync in (('before', legacy_sync),
                                ('after', lambda workspace, folder: workspace.sync(folder))):
                workspace = SharedBuildWorkspace(root / 'APPDATA' / 'shared-inputs',
                                                  {'benchmark': label})
                with workspace:
                    workspace.sync(project)
                    populate_compiler_build(workspace, args.files)
                    started = time.perf_counter()
                    sync(workspace, project)
                    elapsed = time.perf_counter() - started
                    empty_dirs = sum(1 for _path in (workspace.sketch / 'build').rglob('empty-*'))
                    results[label] = (elapsed, empty_dirs)
            before, after = results['before'][0], results['after'][0]
            print('Temporary APPDATA: %s' % appdata)
            print('Synthetic compiler tree: %d files, %d empty cache directories' %
                  (args.files, max(10, args.files // 50)))
            print('Before (walk and cleanup through root build): %.4f s; remaining empty dirs: %d' % results['before'])
            print('After  (root build excluded from sync cleanup): %.4f s; preserved empty dirs: %d' % results['after'])
            print('Speedup: %.2fx' % (before / after if after else float('inf')))
            print('All benchmark files were created under the temporary directory and removed on exit.')
        finally:
            if previous_appdata is None:
                os.environ.pop('APPDATA', None)
            else:
                os.environ['APPDATA'] = previous_appdata


if __name__ == '__main__':
    main()
