"""Prepare and observe real editor windows for the Close All integration check."""
import hashlib
import json
import os
import runpy
import sys
import tkinter as tk
from pathlib import Path

launcher, label = Path(sys.argv[1]).resolve(), sys.argv[2]
work = Path(__file__).resolve().parent
profile = work / '0200_AppData'
if Path(os.environ.get('APPDATA', '')).resolve() != profile:
    raise SystemExit('APPDATA must point to 0200_AppData next to this test script.')
project = Path(sys.argv[3]).resolve()
if label not in ('A', 'B', 'C') or profile not in project.parents:
    raise SystemExit('Provide a scratch project in the isolated profile.')
original_mainloop = tk.Tk.mainloop


def mainloop(window, *args, **kwargs):
    window.update()
    assert window._window_group is not None
    state = {key: window.config_data[key] for key in ('jobs', 'auto_build')}
    changes = {'A': {'jobs': 7}, 'B': {'auto_build': True}}.get(label, {})
    window.config_data.update(changes)
    if label == 'B':
        document = window.active_doc()
        document.text.insert('end', '\n// unsaved diagnostic change\n')
        document.modified()
        assert document.dirty
    if label == 'C':
        assert state == {'jobs': 7, 'auto_build': True}, state
    result = {'pid': os.getpid(), 'hwnd': window._window_group.hwnd, 'title': window.title(),
              'display': window.project_display, 'tree': window.project_tree.item(window.project_tree.get_children()[0], 'text'),
              'starting_settings': state, 'changes': changes, 'file_hash': hashlib.sha256(project.read_bytes()).hexdigest()}
    (work / (label + '.json')).write_text(json.dumps(result), encoding='utf-8')
    original_mainloop(window, *args, **kwargs)
    (work / (label + '.closed')).touch()


tk.Tk.mainloop = mainloop
sys.argv[:] = [str(launcher), '--project', str(project)]
runpy.run_path(str(launcher), run_name='__main__')
