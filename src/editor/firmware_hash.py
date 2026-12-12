"""Bounded-memory file hashing for export verification and publication."""
import hashlib


def sha256_file(path, chunk_size=1024 * 1024):
    digest = hashlib.sha256()
    size = 0
    with open(str(path), 'rb') as source:
        while True:
            chunk = source.read(chunk_size)
            if not chunk:
                break
            size += len(chunk)
            digest.update(chunk)
    return size, digest.hexdigest()


def read_hashed_file(path, chunk_size=1024 * 1024):
    """Read a parser-required artifact once while updating its digest in chunks."""
    digest = hashlib.sha256()
    data = bytearray()
    with open(str(path), 'rb') as source:
        while True:
            chunk = source.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
            data.extend(chunk)
    return data, len(data), digest.hexdigest()
