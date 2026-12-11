import ctypes
import json
import os
import re
import sys
import traceback
from pathlib import Path

editor, label = sys.argv[1:]
work = Path(__file__).resolve().parent
profile = work / '0200_AppData'
if Path(os.environ.get('APPDATA', '')).resolve() != profile:
    raise SystemExit('APPDATA must point to the 0200_AppData folder next to this test script.')
group = os.environ.get('FLPROG_DIAGNOSTIC_TASKBAR_GROUP', '')
if not re.fullmatch(r'FLProg\.SettingsDiagnostic\.[0-9a-f]{32}', group):
    raise SystemExit('Pass an isolated taskbar AppUserModelID before starting the test.')
if label not in ('A', 'B', 'C'):
    raise SystemExit('Window label must be A, B, or C.')
set_app_id = ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID
set_app_id.argtypes = [ctypes.c_wchar_p]
set_app_id.restype = ctypes.c_long
result = set_app_id(group)
if result != 0:
    raise OSError('Could not isolate taskbar group: %#x' % (result & 0xFFFFFFFF))
sys.path.insert(0, editor)
ready = Path(__file__).with_name(label + '.json')
try:
    from flprog_editor import Studio
    studio = Studio(startup=False)
    initial = {k: studio.config_data[k] for k in ('jobs', 'auto_build')}
    changes = {'A': {'jobs': 7}, 'B': {'auto_build': True}}.get(label, {})
    if label == 'C':
        assert initial == {'jobs': 7, 'auto_build': True}, initial
    studio.config_data.update(changes)
    studio.title('FLProg Python taskbar test ' + group[-8:] + ' ' + label)
    ready.write_text(json.dumps({'pid': os.getpid(), 'taskbar_app_id': group, 'baseline': initial, 'changes': changes}), encoding='utf-8')
    studio.mainloop()
    ready.with_suffix('.closed').touch()
except Exception:
    ready.with_suffix('.error').write_text(traceback.format_exc(), encoding='utf-8')
    raise

