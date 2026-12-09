"""Entry point for the bundled Python runtime, including isolated (-I) mode."""
import runpy
import sys
sys.dont_write_bytecode = True
import time
from pathlib import Path

source = Path(__file__).resolve().parent
root = source.parents[1]
sys.path.insert(0, str(source))
from deployment import app_data_root, configure_temporary_directory
configure_temporary_directory(root)
if sys.stderr is None or sys.stdout is None:
    logs = app_data_root(root) / 'logs'
    logs.mkdir(parents=True, exist_ok=True)
    stream = (logs / ('editor-' + time.strftime('%Y%m%d-%H%M%S') + '.log')).open('a', encoding='utf-8', buffering=1)
    sys.stdout = sys.stderr = stream
runpy.run_path(str(source / 'flprog_editor.py'), run_name='__main__')
