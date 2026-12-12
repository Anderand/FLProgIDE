"""Read-only inventory and strict revalidation for saved FLProg work copies."""
import json
import os
import queue
import threading
from datetime import datetime
from pathlib import Path
import tkinter as tk
from tkinter import ttk

from flprog_transfer import (GENERATED_NAME, WORKSPACE_NAME, has_reparse_ancestor,
                             is_reparse, owned_child, tree_fingerprint)


def _strict_container(work_root):
    root = Path(work_root).absolute()
    projects = root / 'projects'
    container = projects / 'from-flprog'
    try:
        if (has_reparse_ancestor(root) or not root.is_dir() or
                is_reparse(projects) or not projects.is_dir() or
                is_reparse(container) or not container.is_dir()):
            raise ValueError('Каталог рабочих копий FLProg недоступен или содержит ссылку.')
        resolved_root = root.resolve(strict=True)
        if (projects.resolve(strict=True) != resolved_root / 'projects' or
                container.resolve(strict=True) != resolved_root / 'projects' / 'from-flprog'):
            raise ValueError('Каталог рабочих копий FLProg находится вне ожидаемого контейнера.')
    except OSError as exc:
        raise ValueError('Не удалось проверить каталог рабочих копий FLProg: ' + str(exc))
    return resolved_root, container.resolve(strict=True)


def _validate_copy_path(work_root, project_path):
    root, container = _strict_container(work_root)
    path = Path(os.path.abspath(str(project_path)))
    workspace, project = path.parent.parent, path.parent
    try:
        try:
            path.relative_to(container)
        except ValueError:
            raise ValueError('Рабочая копия выходит за пределы контейнера from-flprog.')
        if path.suffix.casefold() != '.ino' or path.name != project.name + '.ino':
            raise ValueError('Основной файл копии должен быть .ino с именем папки проекта.')
        if (not owned_child(workspace, container, WORKSPACE_NAME) or
                not owned_child(project, workspace, GENERATED_NAME) or
                is_reparse(path) or not path.is_file() or
                path.resolve(strict=True).parent != project.resolve(strict=True)):
            raise ValueError('Путь не является проверенной рабочей копией внутри from-flprog.')
        record_path = workspace / 'handoff.json'
        if is_reparse(record_path) or not record_path.is_file():
            raise ValueError('Для рабочей копии не найдена обычная запись handoff.json.')
        record = json.loads(record_path.read_text(encoding='utf-8'))
        recorded = Path(record.get('project', ''))
        recorded_path = os.path.abspath(str(recorded))
        if (not recorded.is_absolute() or
                os.path.normcase(recorded_path) != os.path.normcase(str(path.resolve(strict=True))) or
                not isinstance(record.get('files'), dict)):
            raise ValueError('Запись handoff.json не соответствует выбранной рабочей копии.')
        current = tree_fingerprint(project)
    except (OSError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError('Не удалось проверить рабочую копию: ' + str(exc))
    matches = current == record['files']
    status = ('Изменён пользователем' if not matches else
              'Принят' if record.get('accepted') is True else 'Не подтверждён')
    try:
        created_ns = int(record.get('created_at_ns'))
        if created_ns < 0:
            created_ns = None
    except (TypeError, ValueError):
        created_ns = None
    try:
        date = datetime.fromtimestamp(created_ns / 1_000_000_000).astimezone().strftime('%d.%m.%Y %H:%M:%S')
    except (TypeError, ValueError, OSError, OverflowError):
        date = str(record.get('imported') or '—')
    return {'project': str(path.resolve()), 'name': project.name, 'date': date,
            'created_at_ns': created_ns, 'accepted': record.get('accepted') is True,
            'files_match': matches, 'status': status}


def scan_transfer_history(work_root):
    """Fingerprint only owned copies under work_root/projects/from-flprog."""
    _root, container = _strict_container(work_root)
    result = []
    for workspace in container.iterdir():
        try:
            if not owned_child(workspace, container, WORKSPACE_NAME):
                continue
            handoff = workspace / 'handoff.json'
            if is_reparse(handoff) or not handoff.is_file():
                continue
            record = json.loads(handoff.read_text(encoding='utf-8'))
            project_path = Path(record.get('project', ''))
            if not project_path.is_absolute():
                continue
            entry = _validate_copy_path(work_root, project_path)
            result.append(entry)
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            continue
    return sorted(result, key=lambda item: (item.get('created_at_ns') or 0,
                                             item['name'].casefold()), reverse=True)


def verify_transfer_copy(work_root, project_path):
    """Recheck a selected copy and its full fingerprint immediately before opening."""
    return _validate_copy_path(work_root, project_path)


_EN = {
    'Проекты из FLProg': 'Projects from FLProg', 'Дата': 'Date', 'Копия': 'Copy',
    'Статус': 'Status', 'Обновить': 'Refresh', 'Открыть копию': 'Open copy',
    'Закрыть': 'Close', 'Проверяю рабочие копии…': 'Checking saved copies…',
    'Сохранённых рабочих копий не найдено.': 'No saved work copies found.',
    'Изменён пользователем': 'Modified by user', 'Принят': 'Accepted',
    'Не подтверждён': 'Not confirmed', 'Копия изменена после проверки.': 'The copy changed after verification.',
    'Текущий проект изменился. Повторите проверку списка.': 'The current project changed. Refresh the list.',
    'Копия открыта. Компиляция не запускалась.': 'Copy opened. No build was started.',
    'Открытие отменено или не удалось; открытые проекты сохранены.': 'Opening was cancelled or failed; open projects were kept.',
}


def _ui_text(app, value):
    language = str(getattr(app, 'language', 'ru')).casefold()
    return _EN.get(value, value) if language.startswith('en') else value


class TransferHistoryDialog(tk.Toplevel):
    """Read-only history window; the only write-capable action opens a copy."""
    def __init__(self, app):
        super().__init__(app)
        self.app = app
        self.title(_ui_text(app, 'Проекты из FLProg'))
        self.transient(app)
        self.geometry('760x430')
        self.minsize(600, 300)
        self.events = queue.Queue()
        self.generation = 0
        self.busy = False
        self.closed = False
        self.project_snapshot = str(Path(app.project).resolve()) if app.project else None
        self.rows = {}
        self.status = ttk.Label(self, text='')
        self.status.pack(fill='x', padx=12, pady=(12, 6))
        self.tree = ttk.Treeview(self, columns=('date', 'status'), show='tree headings',
                                 selectmode='browse')
        self.tree.heading('#0', text=_ui_text(app, 'Копия'))
        self.tree.heading('date', text=_ui_text(app, 'Дата'))
        self.tree.heading('status', text=_ui_text(app, 'Статус'))
        self.tree.column('#0', width=280, minwidth=180)
        self.tree.column('date', width=165, stretch=False)
        self.tree.column('status', width=160, stretch=False)
        self.tree.pack(fill='both', expand=True, padx=12, pady=6)
        self.tree.bind('<<TreeviewSelect>>', self._selection_changed)
        footer = ttk.Frame(self)
        footer.pack(fill='x', padx=12, pady=(6, 12))
        self.refresh_button = ttk.Button(footer, text=_ui_text(app, 'Обновить'), command=self.refresh)
        self.refresh_button.pack(side='left')
        self.open_button = ttk.Button(footer, text=_ui_text(app, 'Открыть копию'),
                                      command=self.open_selected, state='disabled')
        self.open_button.pack(side='right', padx=(6, 0))
        ttk.Button(footer, text=_ui_text(app, 'Закрыть'), command=self.close).pack(side='right')
        self.protocol('WM_DELETE_WINDOW', self.close)
        self.poll_job = self.after(80, self.poll)
        self.refresh()
        self.grab_set()

    def _set_busy(self, busy, message=None):
        self.busy = bool(busy)
        self.refresh_button.configure(state='disabled' if busy else 'normal')
        self.open_button.configure(state='disabled' if busy or not self.tree.selection() else 'normal')
        if message is not None:
            self.status.configure(text=message)

    def _start(self, kind, operation):
        if self.closed or self.busy:
            return
        self.generation += 1
        generation = self.generation
        self._set_busy(True, _ui_text(self.app, 'Проверяю рабочие копии…'))
        def worker():
            try:
                payload = ('ok', operation())
            except Exception as exc:
                payload = ('error', str(exc))
            self.events.put((generation, kind, payload))
        try:
            threading.Thread(target=worker, name='transfer-history-' + kind, daemon=True).start()
        except Exception as exc:
            self._set_busy(False, str(exc))

    def refresh(self):
        root = self.app.work_root
        self._start('list', lambda: scan_transfer_history(root))

    def _selection_changed(self, _event=None):
        self.open_button.configure(state='normal' if not self.busy and self.tree.selection() else 'disabled')

    def open_selected(self):
        if self.busy or not self.tree.selection():
            return
        entry = self.rows.get(self.tree.selection()[0])
        if not entry:
            return
        selected_path = entry['project']
        root = self.app.work_root
        self._start('open', lambda: verify_transfer_copy(root, selected_path))

    def poll(self):
        if self.closed:
            return
        while True:
            try:
                generation, kind, payload = self.events.get_nowait()
            except queue.Empty:
                break
            if generation != self.generation or self.closed:
                continue
            self._set_busy(False)
            if payload[0] == 'error':
                self.status.configure(text=payload[1])
                continue
            if kind == 'list':
                self._render_rows(payload[1])
            else:
                result = payload[1]
                current = str(Path(self.app.project).resolve()) if self.app.project else None
                if current != self.project_snapshot:
                    self.status.configure(text=_ui_text(self.app, 'Текущий проект изменился. Повторите проверку списка.'))
                    continue
                self.grab_release()
                opened = self.app.set_project(Path(result['project']))
                if opened:
                    self.status.configure(text=_ui_text(self.app, 'Копия открыта. Компиляция не запускалась.'))
                    self.destroy()
                    self.closed = True
                    return
                if not self.closed:
                    self.grab_set()
                    self.status.configure(text=_ui_text(self.app, 'Открытие отменено или не удалось; открытые проекты сохранены.'))
        self.poll_job = self.after(80, self.poll)

    def _render_rows(self, entries):
        self.tree.delete(*self.tree.get_children())
        self.rows = {}
        status_text = {'Принят': _ui_text(self.app, 'Принят'),
                       'Не подтверждён': _ui_text(self.app, 'Не подтверждён'),
                       'Изменён пользователем': _ui_text(self.app, 'Изменён пользователем')}
        for index, entry in enumerate(entries):
            iid = str(index)
            self.rows[iid] = entry
            self.tree.insert('', 'end', iid=iid, text=entry['name'],
                             values=(entry['date'], status_text[entry['status']]))
        self.status.configure(text='' if entries else _ui_text(self.app, 'Сохранённых рабочих копий не найдено.'))
        self._selection_changed()

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.generation += 1
        try:
            self.after_cancel(self.poll_job)
        except tk.TclError:
            pass
        self.grab_release()
        self.destroy()
