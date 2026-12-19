#!/usr/bin/env python3
"""Build a deterministic portable FLProg IDE archive from a verified base."""
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import sys
import zipfile


ROOT = Path(__file__).resolve().parents[1]
CHUNK_SIZE = 1024 * 1024
FIXED_ZIP_TIME = (2026, 1, 1, 0, 0, 0)
BASE_ROOTS = ('runtime', 'tools', 'security')
EXCLUDED_SUFFIXES = ('.bak', '.pyc', '.log', '.tmp')
PRIVATE_PARTS = {
    'appdata', 'handoff', 'identities', 'private', 'profiles', 'projects',
    'secrets', 'user-data', 'userdata', '.ssh', '.gnupg',
}
PRIVATE_SUFFIXES = ('.ino', '.flproj', '.flprecovery.json', '.p12', '.pfx', '.ppk')
PRIVATE_STEMS = ('id_rsa', 'id_ed25519', 'private_key', 'owner_identity')
SOURCE_CREDENTIAL_SUFFIXES = ('.key', '.pem', '.p12', '.pfx', '.ppk')
SOURCE_NON_RUNTIME_EXCLUDES = {
    'FLProgIDE/src/editor/README.md',
    'FLProgIDE/src/editor/flprog_editor_legacy.py',
}
WINDOWS_RESERVED = {'con', 'prn', 'aux', 'nul'} | {
    '%s%d' % (prefix, number) for prefix in ('com', 'lpt') for number in range(1, 10)
}


class PackageError(ValueError):
    pass


def _load_release_config(root):
    manifest_path = root / 'packaging' / 'portable' / 'package-manifest.json'
    editor_path = root / 'src' / 'editor' / 'flprog_editor.py'
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    title_source = editor_path.read_text(encoding='utf-8')
    title_match = re.search(r"^APP_TITLE\s*=\s*['\"]FLProg IDE ([^'\"]+)['\"]",
                            title_source, re.MULTILINE)
    if not title_match:
        raise PackageError('APP_TITLE was not found in src/editor/flprog_editor.py')
    version = str(manifest.get('version', ''))
    if title_match.group(1) != version:
        raise PackageError('package-manifest.json version does not match APP_TITLE')
    expected_hash = str(manifest.get('base_archive_sha256', '')).upper()
    if not re.fullmatch(r'[0-9A-F]{64}', expected_hash):
        raise PackageError('package-manifest.json has an invalid base_archive_sha256')
    if manifest.get('source_manifest') != 'SHA256SUMS.txt':
        raise PackageError('package-manifest.json source_manifest must be SHA256SUMS.txt')
    return manifest, expected_hash


def _sha256(path):
    digest = hashlib.sha256()
    with path.open('rb') as source:
        while True:
            block = source.read(CHUNK_SIZE)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest().upper()


def _safe_relative_path(name, is_dir=False):
    if not isinstance(name, str) or not name or '\x00' in name or '\\' in name:
        raise PackageError('unsafe ZIP path: %r' % name)
    if name.startswith('/') or re.match(r'^[A-Za-z]:', name):
        raise PackageError('absolute ZIP path is forbidden: %r' % name)
    raw_parts = name.split('/')
    if is_dir and raw_parts[-1] == '':
        raw_parts.pop()
    if not raw_parts or any(part in ('', '.', '..') for part in raw_parts):
        raise PackageError('ZIP path traversal or empty component: %r' % name)
    for part in raw_parts:
        if any(ord(char) < 32 or char in '<>:"|?*' for char in part):
            raise PackageError('invalid Windows path component: %r' % name)
        if part.endswith(('.', ' ')):
            raise PackageError('ambiguous Windows path component: %r' % name)
        if part.split('.', 1)[0].casefold() in WINDOWS_RESERVED:
            raise PackageError('reserved Windows path component: %r' % name)
    return PurePosixPath(*raw_parts)


def _is_excluded(path):
    parts = tuple(part.casefold() for part in PurePosixPath(path).parts)
    if '__pycache__' in parts:
        return True
    return PurePosixPath(path).name.casefold().endswith(EXCLUDED_SUFFIXES)


def _private_reason(path):
    posix = PurePosixPath(path)
    parts = [part.casefold() for part in posix.parts]
    if any(part in PRIVATE_PARTS for part in parts):
        return 'private or user-data path'
    name = posix.name.casefold()
    if re.search(r'(^|[._-])(user|user-data|userdata|personal|appdata)([._-]|$)', name):
        return 'user-specific settings or document'
    if name.endswith(PRIVATE_SUFFIXES) or any(stem in name for stem in PRIVATE_STEMS):
        return 'private project or credential file'
    return None


def _source_credential_reason(path):
    name = PurePosixPath(path).name.casefold()
    if name.endswith(SOURCE_CREDENTIAL_SUFFIXES):
        return 'credential or certificate source file'
    return None


def _source_files(root):
    entries = {}
    for source_root, destination_root in ((root / 'src', 'src'),
                                         (root / 'resources', 'resources'),
                                         (root / 'packaging' / 'portable', '')):
        if not source_root.is_dir() or source_root.is_symlink():
            raise PackageError('required source directory is missing or is a symlink: %s' % source_root)
        for path in sorted(source_root.rglob('*'), key=lambda item: item.as_posix().casefold()):
            relative = path.relative_to(source_root).as_posix()
            if path.is_symlink():
                raise PackageError('source symlinks are not included: %s' % path)
            if path.is_dir():
                continue
            target = (PurePosixPath('FLProgIDE') / PurePosixPath(destination_root) /
                      PurePosixPath(relative)).as_posix()
            if target in SOURCE_NON_RUNTIME_EXCLUDES:
                continue
            if _is_excluded(target):
                continue
            reason = _private_reason(target)
            if reason:
                raise PackageError('unexpected private source document (%s): %s' % (reason, target))
            reason = _source_credential_reason(target)
            if reason:
                continue
            if target in entries:
                raise PackageError('duplicate package path: %s' % target)
            entries[target] = ('file', path)
    return entries


def _base_files(base_path, expected_hash):
    if base_path.is_symlink() or not base_path.is_file():
        raise PackageError('base archive must be a regular file')
    actual = _sha256(base_path)
    if actual != expected_hash:
        raise PackageError('base archive SHA-256 mismatch: expected %s, got %s' % (expected_hash, actual))
    try:
        archive = zipfile.ZipFile(str(base_path), 'r')
    except (OSError, zipfile.BadZipFile) as exc:
        raise PackageError('base file is not a valid ZIP archive: %s' % exc)
    entries = {}
    folded_names = set()
    available_roots = set()
    try:
        for info in archive.infolist():
            relative = _safe_relative_path(info.filename, info.is_dir())
            canonical = relative.as_posix()
            folded = canonical.casefold()
            if folded in folded_names:
                raise PackageError('duplicate or case-colliding base archive path: %s' % canonical)
            folded_names.add(folded)
            mode = (info.external_attr >> 16) & 0xFFFF
            if stat.S_ISLNK(mode):
                raise PackageError('base archive symlink is forbidden: %s' % canonical)
            parts = relative.parts
            if len(parts) < 2 or parts[0] != 'FLProgIDE' or parts[1] not in BASE_ROOTS:
                continue
            reason = _private_reason(canonical)
            if reason:
                raise PackageError('unexpected private document in base archive (%s): %s' % (reason, canonical))
            if info.is_dir():
                continue
            if _is_excluded(canonical):
                continue
            root_name = parts[1]
            available_roots.add(root_name)
            target = PurePosixPath(*parts).as_posix()
            if target in entries:
                raise PackageError('duplicate base package path: %s' % target)
            entries[target] = ('zip', archive, info)
        missing = set(BASE_ROOTS) - available_roots
        if missing:
            raise PackageError('base archive is missing required tree(s): %s' % ', '.join(sorted(missing)))
        corrupt = archive.testzip()
        if corrupt:
            raise PackageError('base archive CRC check failed at %s' % corrupt)
    except Exception:
        archive.close()
        raise
    return archive, entries


def _zip_info(name):
    info = zipfile.ZipInfo(name, FIXED_ZIP_TIME)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.create_system = 3
    info.external_attr = (stat.S_IFREG | 0o644) << 16
    info.flag_bits |= 0x800
    return info


def _validate_checksum_member_names(entries):
    reserved = {'sha256sums.txt', 'flprogide/sha256sums.txt'}
    collisions = [name for name in entries if name.casefold() in reserved]
    if collisions:
        raise PackageError('source files may not supply SHA256SUMS.txt: %s' % collisions[0])


def _copy_entry(output_zip, target, entry):
    digest = hashlib.sha256()
    kind = entry[0]
    if kind == 'file':
        source = entry[1].open('rb')
    else:
        source = entry[1].open(entry[2], 'r')
    try:
        with source, output_zip.open(_zip_info(target), 'w') as destination:
            while True:
                block = source.read(CHUNK_SIZE)
                if not block:
                    break
                destination.write(block)
                digest.update(block)
    except (OSError, RuntimeError, zipfile.BadZipFile) as exc:
        raise PackageError('failed reading package member %s: %s' % (target, exc))
    return digest.hexdigest().upper()


def build_portable(base_path, output_path, root=ROOT):
    root = Path(root).resolve()
    base_path = Path(base_path).resolve()
    output_path = Path(output_path).absolute()
    if output_path.suffix.casefold() != '.zip':
        raise PackageError('output filename must end in .zip')
    if not output_path.parent.is_dir():
        raise PackageError('output directory must already exist: %s' % output_path.parent)
    sidecar = Path(str(output_path) + '.sha256')
    if output_path.exists() or sidecar.exists():
        raise FileExistsError('output archive or SHA-256 sidecar already exists')
    if base_path == output_path.resolve():
        raise PackageError('output archive cannot overwrite the base archive')

    _manifest, expected_hash = _load_release_config(root)
    entries = _source_files(root)
    base_archive, base_entries = _base_files(base_path, expected_hash)
    try:
        folded_entries = {name.casefold() for name in entries}
        if len(folded_entries) != len(entries):
            raise PackageError('source contains case-colliding package paths')
        for target, entry in base_entries.items():
            folded = target.casefold()
            if folded in folded_entries:
                raise PackageError('source and base contain the same package path: %s' % target)
            if _private_reason(target):
                raise PackageError('unexpected private document in package: %s' % target)
            entries[target] = entry
            folded_entries.add(folded)
        if not entries:
            raise PackageError('package contains no files')
        _validate_checksum_member_names(entries)
        names = sorted(entries, key=lambda name: (name.casefold(), name))
        checksums = []
        created_output = False
        created_sidecar = False
        try:
            with output_path.open('xb') as output_file:
                created_output = True
                with zipfile.ZipFile(output_file, 'w', allowZip64=True, compresslevel=6) as output_zip:
                    for target in names:
                        digest = _copy_entry(output_zip, target, entries[target])
                        relative = target[len('FLProgIDE/'):]
                        checksums.append('%s  %s\n' % (digest, relative))
                    manifest_bytes = ''.join(checksums).encode('utf-8')
                    output_zip.writestr(_zip_info('FLProgIDE/SHA256SUMS.txt'), manifest_bytes)
                output_file.flush()
                os.fsync(output_file.fileno())
            with zipfile.ZipFile(str(output_path), 'r') as result_zip:
                corrupt = result_zip.testzip()
                if corrupt:
                    raise PackageError('built archive CRC check failed at %s' % corrupt)
            result_hash = _sha256(output_path)
            with sidecar.open('x', encoding='utf-8', newline='\n') as checksum_file:
                created_sidecar = True
                checksum_file.write('%s  %s\n' % (result_hash, output_path.name))
                checksum_file.flush()
                os.fsync(checksum_file.fileno())
        except Exception:
            if created_sidecar:
                sidecar.unlink(missing_ok=True)
            if created_output:
                output_path.unlink(missing_ok=True)
            raise
        return {'archive': output_path, 'sha256_file': sidecar,
                'sha256': result_hash, 'files': len(entries) + 1}
    finally:
        base_archive.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description='Build a portable FLProg IDE ZIP from a verified base.')
    parser.add_argument('--base', required=True, type=Path, help='verified FLProgIDE 0.17.4 r3 ZIP')
    parser.add_argument('--output', required=True, type=Path, help='new ZIP path; existing files are never replaced')
    args = parser.parse_args(argv)
    try:
        result = build_portable(args.base, args.output)
    except (OSError, PackageError, json.JSONDecodeError) as exc:
        parser.error(str(exc))
    print('Created %s (%d files)' % (result['archive'], result['files']))
    print('SHA-256: %s' % result['sha256'])
    print('Checksum: %s' % result['sha256_file'])
    return 0


if __name__ == '__main__':
    sys.exit(main())
