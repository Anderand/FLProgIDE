"""Run a trusted ESP vendor OTA Python script with its password on stdin only."""
from contextlib import redirect_stderr, redirect_stdout
import json
from pathlib import Path
import runpy
import sys

MAX_PASSWORD_BYTES = 4096


def _supported_vendor_script(path):
    parts = tuple(part.casefold() for part in path.parts)
    if path.name.casefold() != 'espota.py':
        return False
    for vendor in ('esp32', 'esp8266'):
        pattern = ('packages', vendor, 'hardware', vendor)
        for index in range(max(0, len(parts) - 5)):
            if (parts[index:index + len(pattern)] == pattern and
                    parts[index + 5] == 'tools' and index + 6 == len(parts) - 1):
                return True
    return False


def _read_password(stream):
    data = stream.read(MAX_PASSWORD_BYTES + 1)
    if len(data) > MAX_PASSWORD_BYTES:
        raise ValueError('OTA password exceeds the input limit')
    if not data:
        raise ValueError('OTA password input is empty')
    password = data.decode('utf-8', 'strict')
    if any(char in password for char in ('\0', '\r', '\n')):
        raise ValueError('OTA password contains a forbidden character')
    return password


class _RedactingTextWriter:
    """Forward complete lines promptly, redacting before the OS pipe sees them."""
    def __init__(self, stream, password):
        self.stream = stream
        self.buffer = ''
        self.forms = {password, repr(password)[1:-1],
                      json.dumps(password, ensure_ascii=False)[1:-1],
                      json.dumps(password)[1:-1]} if password else set()

    def _redact(self, value):
        for secret in sorted(self.forms, key=len, reverse=True):
            if secret:
                value = value.replace(secret, '***')
        return value

    def write(self, value):
        self.buffer += str(value)
        # The password cannot contain CR/LF, so it cannot span these boundaries.
        while True:
            positions = [position for position in (self.buffer.find('\n'), self.buffer.find('\r'))
                         if position >= 0]
            if not positions:
                break
            end = min(positions) + 1
            self.stream.write(self._redact(self.buffer[:end]))
            self.stream.flush()
            self.buffer = self.buffer[end:]
        return len(value)

    def flush(self):
        self.stream.flush()

    def finish(self):
        if self.buffer:
            self.stream.write(self._redact(self.buffer))
            self.buffer = ''
        self.stream.flush()


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) < 2:
        sys.stderr.write('ESP OTA helper: invalid invocation.\n')
        return 2
    try:
        script = Path(argv[0]).resolve(strict=True)
        if not script.is_file() or not _supported_vendor_script(script):
            raise ValueError('unsupported vendor script')
        password = _read_password(sys.stdin.buffer)
    except Exception as exc:
        # Never include input, argument values, or exception details in this diagnostic.
        sys.stderr.write('ESP OTA helper: secure startup failed (%s).\n' % type(exc).__name__)
        return 2

    previous_argv = sys.argv
    stdout_writer = _RedactingTextWriter(sys.stdout, password)
    stderr_writer = _RedactingTextWriter(sys.stderr, password)
    code = 0
    try:
        sys.argv = [str(script)] + argv[1:] + ['--auth=' + password]
        with redirect_stdout(stdout_writer), redirect_stderr(stderr_writer):
            try:
                runpy.run_path(str(script), run_name='__main__')
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
            except BaseException as exc:
                code = 1
                stderr_writer.write('ESP OTA uploader failed (%s).\n' % type(exc).__name__)
    finally:
        sys.argv = previous_argv
        stdout_writer.finish()
        stderr_writer.finish()
        del password
    return int(code)


if __name__ == '__main__':
    sys.exit(main())
