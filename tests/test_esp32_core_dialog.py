import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src/editor'))
import esp32_core_dialog as ui


class Widget:
    def __init__(self, *args, **kwargs):
        self.options = kwargs
        self.callbacks = []
        self.destroyed = False

    def pack(self, **kwargs): pass
    def pack_forget(self): pass
    def configure(self, **kwargs): self.options.update(kwargs)
    def transient(self, *args): pass
    def title(self, *args): pass
    def resizable(self, *args): pass
    def grab_set(self): pass
    def protocol(self, name, callback): self.close = callback
    def after(self, delay, callback): self.callbacks.append(callback)
    def destroy(self): self.destroyed = True
    def start(self, *args): pass
    def stop(self): pass


class Variable:
    def __init__(self, *args, value=''):
        self.value = value
    def get(self): return self.value
    def set(self, value): self.value = value


class DialogTests(unittest.TestCase):
    def setUp(self):
        self.widgets = []
        self.threads = []
        self.installed = {'3.3.11'}
        self.saved = []
        self.calls = []
        def widget(*args, **kwargs):
            result = Widget(*args, **kwargs)
            self.widgets.append(result)
            return result
        def thread(target, **kwargs):
            return SimpleNamespace(start=lambda: self.threads.append(target))
        def status(config, version, fqbn=None, cli=None):
            return {'available': version in self.installed, 'reason': '' if version in self.installed else 'missing'}
        def install(config, cli, version, on_output, cancel_event):
            self.calls.append(version)
            on_output('Downloading')
            self.installed.add(version)
        self.patches = [
            patch.object(ui.tk, 'Toplevel', widget), patch.object(ui.tk, 'StringVar', Variable),
            patch.object(ui.threading, 'Thread', thread),
            patch.object(ui, 'load_project_core', return_value='3.3.11'),
            patch.object(ui, 'save_project_core', side_effect=lambda p, v: self.saved.append(v)),
            patch.object(ui, 'esp32_core_status', side_effect=status),
            patch.object(ui, 'install_esp32_core', side_effect=install),
            patch.object(ui, 'esp32_core_config', return_value='config'),
            patch.object(ui, 'validate_esp32_board'),
        ]
        for name in ('Frame', 'Label', 'Radiobutton', 'Progressbar', 'Button'):
            self.patches.append(patch.object(ui.ttk, name, widget))
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        self.app = SimpleNamespace(project=SimpleNamespace(name='test'),
            config_data={'cli_config': 'config', 'arduino_cli': 'cli', 'fqbn': 'esp32:esp32:esp32c3'},
            core_changed=lambda: None)
        ui.show_core_dialog(self.app, self.app)
        self.dialog = self.widgets[0]
        self.run_worker()
        self.poll()

    def run_worker(self):
        self.threads.pop(0)()

    def poll(self):
        self.dialog.callbacks.pop(0)()

    def button(self, text):
        return next(w for w in self.widgets if w.options.get('text') == text)

    def select(self, version):
        radio = next(w for w in self.widgets if w.options.get('text', '').startswith(version + ' ·'))
        radio.options['variable'].set(version)
        radio.options['command']()

    def test_install_then_save_requires_explicit_actions(self):
        self.select('2.0.17')
        self.assertEqual(self.calls, [])
        self.button('Установить').options['command']()
        self.assertEqual(self.saved, [])
        self.run_worker()
        self.poll()
        self.assertEqual(self.calls, ['2.0.17'])
        self.assertEqual(self.saved, [])
        self.button('Сохранить').options['command']()
        self.run_worker()
        self.poll()
        self.assertEqual(self.saved, ['2.0.17'])
        self.assertTrue(self.dialog.destroyed)

    def test_cancel_signals_worker_and_waits(self):
        self.select('2.0.9')
        self.button('Установить').options['command']()
        self.dialog.close()
        self.assertFalse(self.dialog.destroyed)
        def cancelled(config, cli, version, on_output, cancel_event):
            self.assertTrue(cancel_event.is_set())
            raise ui.CoreInstallCancelled('cancelled')
        with patch.object(ui, 'install_esp32_core', side_effect=cancelled):
            self.run_worker()
        self.poll()
        self.assertEqual(self.saved, [])
        self.dialog.close()
        self.assertTrue(self.dialog.destroyed)

    def test_install_error_leaves_project_unchanged_and_allows_retry(self):
        self.select('2.0.9')
        self.button('Установить').options['command']()
        with patch.object(ui, 'install_esp32_core', side_effect=ui.CoreInstallError('network')):
            self.run_worker()
        self.poll()
        self.assertEqual(self.saved, [])
        self.assertEqual(self.button('Установить').options['state'], 'normal')
        self.assertEqual(self.button('Сохранить').options['state'], 'disabled')

    def test_repair_is_explicit_and_rechecks_board(self):
        self.installed.add('2.0.17')
        self.app.config_data['fqbn'] = 'esp32:esp32:esp32c3_eis'
        repaired = []
        def status(config, version, fqbn=None, cli=None):
            return {'available': version in self.installed and (not fqbn or bool(repaired)),
                    'data_root': str(Path('portable') / version), 'reason': ''}
        with patch.object(ui, 'esp32_core_status', side_effect=status), \
             patch.object(ui, 'repair_flprog_boards', side_effect=lambda a, b: repaired.append((a, b))):
            ui.show_core_dialog(self.app, self.app)
            dialog = next(w for w in reversed(self.widgets) if w.callbacks)
            self.run_worker()
            dialog.callbacks.pop(0)()
            radio = next(w for w in reversed(self.widgets)
                         if w.options.get('text', '').startswith('2.0.17 ·'))
            radio.options['variable'].set('2.0.17')
            radio.options['command']()
            repair = next(w for w in reversed(self.widgets)
                          if w.options.get('text') == 'Подготовить платы FLProg')
            self.assertEqual(repair.options['state'], 'normal')
            self.assertEqual(repaired, [])
            repair.options['command']()
            self.run_worker()
            dialog.callbacks.pop(0)()
            self.assertEqual(len(repaired), 1)
            self.assertEqual(repair.options['state'], 'disabled')
            self.assertEqual(self.saved, [])

    def test_save_prepares_legacy_board_before_saving(self):
        self.installed.add('2.0.17')
        self.app.config_data['fqbn'] = 'esp32:esp32:esp32c3_eis'
        prepared = []
        def status(config, version, fqbn=None, cli=None):
            return {'available': version in self.installed and (not fqbn or bool(prepared)),
                    'data_root': str(Path('portable') / version), 'reason': ''}
        with patch.object(ui, 'esp32_core_status', side_effect=status), \
             patch.object(ui, 'repair_flprog_boards', side_effect=lambda a, b: prepared.append((a, b))):
            ui.show_core_dialog(self.app, self.app)
            dialog = next(w for w in reversed(self.widgets) if w.callbacks)
            self.run_worker()
            dialog.callbacks.pop(0)()
            radio = next(w for w in reversed(self.widgets)
                         if w.options.get('text', '').startswith('2.0.17 ·'))
            radio.options['variable'].set('2.0.17')
            radio.options['command']()
            save = next(w for w in reversed(self.widgets) if w.options.get('text') == 'Сохранить')
            self.assertEqual(save.options['state'], 'normal')
            save.options['command']()
            self.assertEqual(self.saved, [])
            self.run_worker()
            dialog.callbacks.pop(0)()
            self.assertEqual(len(prepared), 1)
            self.assertEqual(self.saved, ['2.0.17'])

    def test_save_does_not_change_project_when_preparation_fails(self):
        self.installed.add('2.0.17')
        self.app.config_data['fqbn'] = 'esp32:esp32:esp32c3_eis'
        def status(config, version, fqbn=None, cli=None):
            return {'available': version in self.installed and not fqbn,
                    'data_root': str(Path('portable') / version), 'reason': ''}
        with patch.object(ui, 'esp32_core_status', side_effect=status), \
             patch.object(ui, 'repair_flprog_boards', side_effect=OSError('access denied')):
            ui.show_core_dialog(self.app, self.app)
            dialog = next(w for w in reversed(self.widgets) if w.callbacks)
            self.run_worker()
            dialog.callbacks.pop(0)()
            radio = next(w for w in reversed(self.widgets)
                         if w.options.get('text', '').startswith('2.0.17 ·'))
            radio.options['variable'].set('2.0.17')
            radio.options['command']()
            save = next(w for w in reversed(self.widgets) if w.options.get('text') == 'Сохранить')
            save.options['command']()
            self.run_worker()
            dialog.callbacks.pop(0)()
            self.assertEqual(self.saved, [])


if __name__ == '__main__':
    unittest.main()
