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
from flprog_transfer import (atomic_json_write, validate_launch_request,
                             LaunchRequestLock, normalize_direct_sketch_argument)


def _launch_arguments(argv):
    values = {'request_id': '', 'result_path': '', 'project': '', 'fqbn': ''}
    for index, value in enumerate(argv):
        if value in ('--launch-request-id', '--launch-result', '--project', '--fqbn') and index + 1 < len(argv):
            key = {'--launch-request-id': 'request_id', '--launch-result': 'result_path',
                   '--project': 'project', '--fqbn': 'fqbn'}[value]
            values[key] = argv[index + 1]
    return values


def _publish_launch_result(metadata, status, error=''):
    if not metadata['request_id'] or not metadata['result_path']:
        return
    path = validate_launch_request(root, metadata['request_id'], metadata['result_path'])
    payload = {'request_id': metadata['request_id'], 'status': status,
               'project': str(Path(metadata['project']).resolve()) if metadata['project'] else '',
               'fqbn': metadata['fqbn']}
    if error:
        payload['error'] = error[:1000]
    with LaunchRequestLock(path):
        if path.exists():
            return
        atomic_json_write(path, payload, exclusive=True)


# Accept a direct positional .ino when launching the editor executable. The
# FLProg bridge continues to use the explicit --project form.
sys.argv[1:] = normalize_direct_sketch_argument(sys.argv[1:])
metadata = _launch_arguments(sys.argv[1:])
if metadata['request_id'] or metadata['result_path']:
    validate_launch_request(root, metadata['request_id'], metadata['result_path'])
try:
    configure_temporary_directory(root)
except BaseException as exc:
    _publish_launch_result(metadata, 'error', 'Не удалось подготовить временную папку: ' + str(exc))
    raise
if sys.stderr is None or sys.stdout is None:
    logs = app_data_root(root) / 'logs'
    logs.mkdir(parents=True, exist_ok=True)
    stream = (logs / ('editor-' + time.strftime('%Y%m%d-%H%M%S') + '.log')).open('a', encoding='utf-8', buffering=1)
    sys.stdout = sys.stderr = stream
try:
    runpy.run_path(str(source / 'flprog_editor.py'), run_name='__main__')
except BaseException as exc:
    if not (metadata['result_path'] and Path(metadata['result_path']).is_file()):
        _publish_launch_result(metadata, 'error', 'Редактор завершился до подтверждения открытия: ' + str(exc))
    raise
else:
    if metadata['result_path'] and not Path(metadata['result_path']).is_file():
        _publish_launch_result(metadata, 'error', 'Редактор завершился без подтверждения открытия.')
