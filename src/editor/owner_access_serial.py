"""One-action localhost TCP to UART byte relay for the recovery TLS client."""
from __future__ import absolute_import

import re
import select
import socket
import sys
import threading
import time
from pathlib import Path


_VENDOR = Path(__file__).resolve().parent / '_vendor'
if str(_VENDOR) not in sys.path:
    sys.path.insert(0, str(_VENDOR))

UART_OPEN_PRELUDE = b'FLPOPEN1'
SERIAL_WRITE_TIMEOUT = 2.0


class SerialTransportError(Exception):
    """Sanitized UART failures safe to display without underlying exception text."""


def validate_serial_settings(port, baudrate):
    if not isinstance(port, str) or not re.fullmatch(r'COM(?:[1-9][0-9]{0,2})', port.upper()):
        raise ValueError('Укажите существующий COM-порт в формате COM1, COM12 и т. п.')
    if type(baudrate) is not int or baudrate not in (9600, 19200, 38400, 57600, 115200, 230400, 460800, 921600):
        raise ValueError('Выберите поддерживаемую скорость UART.')


class SerialRecoveryRelay(object):
    """Open the selected COM only after the authenticated worker connects locally."""

    def __init__(self, port, baudrate=115200, serial_factory=None):
        validate_serial_settings(port, baudrate)
        self.port = port.upper()
        self.baudrate = baudrate
        self.serial_factory = serial_factory
        self._stop = threading.Event()
        self._listener = None
        self._connection = None
        self._serial = None
        self._lock = threading.Lock()
        self._thread = None
        self._error = None
        self._error_stage = None
        self._done = threading.Event()

    def run(self, operation):
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind(('127.0.0.1', 0))
        self._listener.listen(1)
        self._listener.settimeout(0.1)
        host, port = self._listener.getsockname()
        self._thread = threading.Thread(target=self._serve, name='FLP2-owner-uart-relay', daemon=True)
        self._thread.start()
        try:
            return operation(host, port)
        except Exception as exc:
            self._done.wait(0.25)
            code = getattr(exc, 'code', None)
            if self._error is not None and code != 'erase_state_unknown' and code in (None, 'adapter_unavailable'):
                if self._error_stage == 'open':
                    raise SerialTransportError(
                        'Не удалось открыть COM-порт. Проверьте имя порта и отсутствие другого подключённого приложения.')
                raise SerialTransportError(
                    'UART-соединение прервано; состояние операции уточните повторной ручной проверкой статуса.')
            raise
        finally:
            self.close()

    def _open_serial(self):
        if self._stop.is_set():
            return None
        factory = self.serial_factory
        if factory is None:
            from serial import Serial
            factory = Serial
        channel = factory(port=None, baudrate=self.baudrate, timeout=0.05, write_timeout=1.0,
                          xonxoff=False, rtscts=False, dsrdtr=False)
        # Explicitly hold both modem-control lines inactive; never request a reset pulse.
        channel.dtr = False
        channel.rts = False
        channel.port = self.port
        channel.open()
        with self._lock:
            if self._stop.is_set():
                try:
                    channel.close()
                finally:
                    return None
            self._serial = channel
        return channel

    def _serve(self):
        try:
            while not self._stop.is_set():
                try:
                    connection, address = self._listener.accept()
                    break
                except socket.timeout:
                    continue
            else:
                return
            if address[0] != '127.0.0.1':
                connection.close()
                return
            listener, self._listener = self._listener, None
            if listener is not None:
                listener.close()
            connection.settimeout(0.1)
            self._connection = connection
            if self._stop.is_set():
                return
            self._error_stage = 'open'
            serial_channel = self._open_serial()
            if serial_channel is None:
                return
            if self._stop.is_set():
                return
            self._error_stage = 'prelude'
            self._write_serial(serial_channel, UART_OPEN_PRELUDE,
                               time.monotonic() + SERIAL_WRITE_TIMEOUT)
            self._error_stage = 'pump'
            self._pump(connection, serial_channel)
        except Exception as exc:
            self._error = exc
        finally:
            self._close_channels()
            self._done.set()

    def _write_serial(self, channel, data, deadline):
        offset = 0
        while offset < len(data) and not self._stop.is_set():
            if time.monotonic() >= deadline:
                raise OSError('UART write deadline expired')
            count = channel.write(data[offset:])
            if time.monotonic() >= deadline:
                raise OSError('UART write deadline expired')
            if type(count) is not int or count <= 0:
                raise OSError('UART write made no progress')
            offset += count
        if offset != len(data) and not self._stop.is_set():
            raise OSError('UART write incomplete')

    def _pump(self, connection, channel):
        while not self._stop.is_set():
            readable, _, _ = select.select([connection], [], [], 0.05)
            if readable:
                try:
                    data = connection.recv(4096)
                except socket.timeout:
                    data = None
                if data == b'':
                    return
                if data:
                    self._write_serial(channel, data, time.monotonic() + SERIAL_WRITE_TIMEOUT)
            response = channel.read(4096)
            if response:
                connection.sendall(response)

    def _close_channels(self):
        with self._lock:
            for channel in (self._connection, self._serial, self._listener):
                if channel is None:
                    continue
                try:
                    channel.close()
                except Exception:
                    pass
            self._connection = self._serial = self._listener = None

    def close(self):
        self._stop.set()
        self._close_channels()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(1.0)
