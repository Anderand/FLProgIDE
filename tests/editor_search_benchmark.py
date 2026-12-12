"""Synthetic Tk benchmark for synchronous vs background editor search.

Run with the portable Python/Tk runtime: python tests/editor_search_benchmark.py
It creates one in-memory Text widget and performs no IDE, filesystem-project,
build, or device operations.
"""
import sys
import time
import tkinter as tk
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))
from editor_search import SearchWorker, find_matches


def main():
    root = tk.Tk()
    root.withdraw()
    text = tk.Text(root, undo=False)
    source = ('x 😀 слово\n' * 125000)  # 1.25M chars; 125k very frequent matches
    text.insert('1.0', source)
    snapshot = text.get('1.0', 'end-1c')

    heartbeat = []
    root.after(1, lambda: heartbeat.append(time.perf_counter()))
    before = time.perf_counter()
    legacy = find_matches(snapshot, '😀')
    sync_ms = (time.perf_counter() - before) * 1000
    root.update()
    sync_heartbeat_delay_ms = (heartbeat[0] - before) * 1000 if heartbeat else float('nan')

    del legacy
    heartbeat[:] = []
    worker = SearchWorker()
    root.after(1, lambda: heartbeat.append(time.perf_counter()))
    before = time.perf_counter()
    token = worker.submit(('bench', 1), snapshot, '😀')
    result = None
    deadline = time.perf_counter() + 20
    while time.perf_counter() < deadline:
        root.update()
        result = worker.take_result()
        if result:
            break
        time.sleep(.001)
    async_ms = (time.perf_counter() - before) * 1000
    if not result or result[0] != token:
        raise RuntimeError('background search did not complete in time')
    matches = result[2]
    print('Synthetic document: %d chars, %d repeated hits' % (len(snapshot), len(matches)))
    print('Synchronous primary scan: %.1f ms; Tk heartbeat delayed: %.1f ms' %
          (sync_ms, sync_heartbeat_delay_ms))
    print('Background scan incl. Tk polling: %.1f ms; heartbeat during scan: %s' %
          (async_ms, bool(heartbeat)))
    print('Compact result storage: %.2f MiB' % (matches.starts.buffer_info()[1] * matches.starts.itemsize / (1024 * 1024)))
    root.destroy()


if __name__ == '__main__':
    main()
