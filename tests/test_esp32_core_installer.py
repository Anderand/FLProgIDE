import json
import io
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src/editor'))
from esp32_core_installer import (CoreInstallCancelled, CoreInstallError, ESP32_INDEX_URL,
                                  _run_cli, install_esp32_core)


class CoreInstallerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.data = self.root / 'portable'
        self.config = self.root / 'cli.json'
        self.settings = {'directories': {'data': str(self.data),
            'user': str(self.root / 'sketchbook'), 'downloads': str(self.root / 'downloads')},
            'board_manager': {'additional_urls': ['https://example.org/index.json']}}
        self.config.write_text(json.dumps(self.settings), encoding='utf-8')
        self.data.mkdir()
        source = self.data / 'packages/esp32/hardware/esp32/3.3.11'
        source.mkdir(parents=True)
        (source / 'boards.txt').write_text(
            'esp32c3_eis.name=FLProg C3\nesp32c3_eis.build.mcu=esp32c3\n'
            'esp32c3_eis.build.variant=esp32c3\nesp32c3_eis.build.board=FLP_C3\n',
            encoding='utf-8')
        (self.data / 'package_esp32_index.json').write_text(json.dumps({
            'packages': [{'name': 'esp32', 'platforms': [
                {'version': '2.0.17', 'toolsDependencies': [
                    {'packager': 'arduino', 'name': 'dfu-util', 'version': '0.11'}]},
                {'version': '2.0.9'}]}]}), encoding='utf-8')
        for name in ('package_index.json', 'library_index.json', 'package_index.json.sig'):
            (self.data / name).write_text('original', encoding='utf-8')
        builtin = self.data / 'packages/builtin/tools/ctags/1'
        builtin.mkdir(parents=True)
        (builtin / 'tool').write_text('tool', encoding='utf-8')
        tool = self.data / 'packages/arduino/tools/dfu-util/0.11'
        tool.mkdir(parents=True)
        (tool / 'tool').write_text('dependency', encoding='utf-8')
        self.destination = self.data / 'core-data/esp32-2.0.17'
        self.commands = []

    def fake_cli(self, command, output, cancel):
        self.commands.append(command)
        private = json.loads(Path(command[2]).read_text(encoding='utf-8'))
        stage = Path(private['directories']['data'])
        self.assertEqual(stage, Path(command[2]).parent)
        self.assertEqual(Path(private['directories']['downloads']), stage / 'downloads')
        self.assertEqual(Path(private['directories']['user']), stage / 'sketchbook')
        self.assertEqual(private['board_manager']['additional_urls'], [])
        self.assertEqual((stage / 'package_index.json').read_text(encoding='utf-8'), 'original')
        self.assertTrue((stage / 'packages/builtin/tools/ctags/1/tool').is_file())
        self.assertEqual((stage / 'packages/arduino/tools/dfu-util/0.11/tool').read_text(
            encoding='utf-8'), 'dependency')
        if command[-2:] == ['core', 'update-index']:
            return
        platform = stage / 'packages/esp32/hardware/esp32/2.0.17'
        platform.mkdir(parents=True)
        for file in ('boards.txt', 'platform.txt'):
            (platform / file).touch()
        (platform / 'boards.txt').write_text(
            'esp32c3.name=ESP32 C3\nesp32c3.build.mcu=esp32c3\n', encoding='utf-8')
        (platform / 'variants/esp32c3').mkdir(parents=True)

    def test_install_publishes_private_data_and_preserves_original_settings(self):
        original = self.config.read_bytes()
        with patch('esp32_core_installer._run_cli', side_effect=self.fake_cli):
            selected = install_esp32_core(self.config, 'arduino-cli', '2.0.17')
        self.assertEqual(selected, self.destination / 'arduino-cli.json')
        self.assertEqual(len(self.commands), 1)
        self.assertEqual(self.commands[0][3:], ['core', 'install', '--no-overwrite',
                                               '--skip-post-install', 'esp32:esp32@2.0.17'])
        final = json.loads(selected.read_text(encoding='utf-8'))
        self.assertEqual(final['directories']['data'], str(self.destination))
        self.assertEqual(final['directories']['user'], self.settings['directories']['user'])
        self.assertEqual(self.config.read_bytes(), original)
        overlay = self.destination / 'packages/esp32/hardware/esp32/2.0.17/boards.local.txt'
        self.assertIn('esp32c3_eis.build.board=FLP_C3', overlay.read_text(encoding='utf-8'))
        self.assertFalse((self.root / 'sketchbook').exists())
        self.assertEqual(list(self.destination.parent.iterdir()), [self.destination])

    def test_failed_or_cancelled_install_never_publishes(self):
        for error in (CoreInstallError('failed'), CoreInstallCancelled('cancelled')):
            with self.subTest(error=error):
                with patch('esp32_core_installer._run_cli', side_effect=error):
                    with self.assertRaises(type(error)):
                        install_esp32_core(self.config, 'cli', '2.0.17')
                self.assertFalse(self.destination.exists())
                self.assertEqual(list(self.destination.parent.iterdir()), [])

    def test_existing_destination_and_lock_preserved(self):
        self.destination.mkdir(parents=True)
        sentinel = self.destination / 'user-file'
        sentinel.write_text('keep', encoding='utf-8')
        with patch('esp32_core_installer._run_cli') as cli:
            with self.assertRaises(CoreInstallError):
                install_esp32_core(self.config, 'cli', '2.0.17')
            cli.assert_not_called()
        self.assertEqual(sentinel.read_text(encoding='utf-8'), 'keep')
        lock = self.destination.with_name(self.destination.name + '.install.lock')
        lock.write_text('other process', encoding='utf-8')
        with self.assertRaises(CoreInstallError):
            install_esp32_core(self.config, 'cli', '2.0.17')
        self.assertEqual(lock.read_text(encoding='utf-8'), 'other process')

    def test_invalid_version_and_incomplete_install_are_rejected(self):
        for version in ('3.3.11', '../other'):
            with self.assertRaises(CoreInstallError):
                install_esp32_core(self.config, 'cli', version)
        with patch('esp32_core_installer._run_cli'):
            with self.assertRaises(CoreInstallError):
                install_esp32_core(self.config, 'cli', '2.0.17')
        self.assertFalse(self.destination.exists())

    def test_missing_esp32_index_fetches_only_esp32(self):
        index = self.data / 'package_esp32_index.json'
        original = index.read_bytes()
        index.unlink()
        with patch('esp32_core_installer.urllib.request.urlopen',
                   return_value=io.BytesIO(original)) as fetch, \
             patch('esp32_core_installer._run_cli', side_effect=self.fake_cli):
            install_esp32_core(self.config, 'cli', '2.0.17')
        fetch.assert_called_once_with(ESP32_INDEX_URL, timeout=30)
        self.assertFalse(index.exists())

    def test_invalid_fetched_index_cleans_up(self):
        (self.data / 'package_esp32_index.json').write_text('{}', encoding='utf-8')
        with patch('esp32_core_installer.urllib.request.urlopen',
                   return_value=io.BytesIO(b'{}')), \
             patch('esp32_core_installer._run_cli') as cli:
            with self.assertRaisesRegex(CoreInstallError, 'отсутствует версия'):
                install_esp32_core(self.config, 'cli', '2.0.17')
            cli.assert_not_called()
        self.assertEqual(list(self.destination.parent.iterdir()), [])

    def test_missing_base_index_fails_before_cli(self):
        (self.data / 'library_index.json').unlink()
        with patch('esp32_core_installer._run_cli') as cli:
            with self.assertRaisesRegex(CoreInstallError, 'library_index.json'):
                install_esp32_core(self.config, 'cli', '2.0.17')
            cli.assert_not_called()
        self.assertEqual(list(self.destination.parent.iterdir()), [])

    def test_concurrent_install_is_rejected_without_disturbing_first(self):
        entered = threading.Event()
        release = threading.Event()
        errors = []

        def blocked_cli(command, output, cancel):
            if 'install' in command:
                entered.set()
                if not release.wait(5):
                    raise RuntimeError('test timed out')
            self.fake_cli(command, output, cancel)

        def first_install():
            try:
                install_esp32_core(self.config, 'cli', '2.0.17')
            except Exception as exc:
                errors.append(exc)

        with patch('esp32_core_installer._run_cli', side_effect=blocked_cli):
            worker = threading.Thread(target=first_install)
            worker.start()
            try:
                self.assertTrue(entered.wait(5))
                self.assertFalse(self.destination.exists())
                with self.assertRaisesRegex(CoreInstallError, 'уже запущена'):
                    install_esp32_core(self.config, 'cli', '2.0.17')
            finally:
                release.set()
                worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(self.destination.exists())

    def test_cancel_before_publish_removes_staging(self):
        cancel = threading.Event()

        def cancel_after_install(command, output, event):
            self.fake_cli(command, output, event)
            if 'install' in command:
                event.set()

        with patch('esp32_core_installer._run_cli', side_effect=cancel_after_install):
            with self.assertRaises(CoreInstallCancelled):
                install_esp32_core(self.config, 'cli', '2.0.17', cancel_event=cancel)
        self.assertEqual(list(self.destination.parent.iterdir()), [])

    def test_cli_streams_and_scrubs_environment(self):
        lines = []
        with patch.dict(os.environ, {'ARDUINO_DIRECTORIES_DATA': 'unwanted'}):
            _run_cli([sys.executable, '-c',
                "import os; print(os.getenv('ARDUINO_DIRECTORIES_DATA', 'isolated'))"], lines.append, None)
        self.assertEqual(lines, ['isolated'])
        with self.assertRaisesRegex(CoreInstallError, 'failure'):
            _run_cli([sys.executable, '-c', "print('failure'); raise SystemExit(2)"], None, None)

    def test_cancel_silent_process(self):
        cancel = threading.Event()
        timer = threading.Timer(0.2, cancel.set)
        timer.start()
        try:
            start = time.monotonic()
            with self.assertRaises(CoreInstallCancelled):
                _run_cli([sys.executable, '-c', 'import time; time.sleep(30)'], None, cancel)
            self.assertLess(time.monotonic() - start, 8)
        finally:
            timer.cancel()
