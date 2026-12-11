"""Stable display-only numbers for the generated workspace copies."""
import json
from pathlib import Path
import re

from flprog_transfer import WORKSPACE_NAME
from settings_store import SettingsError, _atomic, _lock, _read_locked


def project_display_name(work_root, project):
    project = Path(project).resolve()
    work_root = Path(work_root).resolve()
    container = project.parent
    if (container.parent != work_root / 'projects/from-flprog'
            or not re.fullmatch(WORKSPACE_NAME, container.name)
            or not (container / 'handoff.json').is_file()):
        return project.name

    path = work_root / 'config/project-display-numbers.json'
    with _lock(path):
        numbers = _read_locked(path, {}, None)
        if container.name in numbers:
            number = numbers[container.name]
            if type(number) is not int or number < 1:
                raise SettingsError('Invalid FLProg IDE project number')
        else:
            assigned = set()
            for value in numbers.values():
                if type(value) is not int or value < 1 or value in assigned:
                    raise SettingsError('Invalid FLProg IDE project numbers')
                assigned.add(value)
            number = max(assigned, default=0) + 1
            numbers[container.name] = number
            raw = json.dumps(numbers, indent=2, allow_nan=False).encode('utf-8')
            _atomic(path, raw)
            _atomic(path.with_suffix('.json.bak'), raw)
    return 'pr.%02d' % number
