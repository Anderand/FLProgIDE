import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))

import shared_build_cache
from build_service import (_compiler_failure_note, _prepare_rp2040_link,
                           add_network_build_properties, select_network_build_properties)


class EspOtaBuildServiceTests(unittest.TestCase):
    def test_network_flags_stay_before_project_and_local_library_remains_in_cache_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / 'sketch'
            library = project / 'libraries' / 'MyLocalLib'
            library.mkdir(parents=True)
            (project / 'sketch.ino').write_text(
                'FLProgOnBoardWifiInterface wifi;\nArduinoOTA.begin();\n', encoding='utf-8')
            (library / 'MyLocalLib.h').write_text('class MyLocalLib {};\n', encoding='utf-8')
            config = root / 'arduino-cli.yaml'
            config.write_text('directories:\n  data: data\n', encoding='utf-8')
            cli = root / 'arduino-cli.exe'
            cli.write_bytes(b'fake cli')
            command = [str(cli), 'compile', '--config-file', str(config), '--fqbn', 'esp32:esp32:board',
                       '--library', str(library), str(project)]
            network = select_network_build_properties(project, 'esp32:esp32:board', [library])
            self.assertEqual(network, {'profile': 1, 'ota': 1})
            add_network_build_properties(command, network)
            self.assertEqual(command[-1], str(project))
            self.assertEqual(command[command.index('--build-property') + 1],
                             'compiler.cpp.extra_flags=-DFLPROG_NETWORK_BUILD_PROFILE=1 '
                             '-DFLPROG_NETWORK_COMPILE_OTA=1')

            class FakeBoardService:
                def __init__(self, *_args):
                    pass
                def configuration(self):
                    return {}
                def _installed_platform(self, *_args):
                    return None
            with mock.patch('shared_build_cache.BoardService', FakeBoardService):
                identity = shared_build_cache.build_identity(command)
            self.assertEqual(identity['project_libraries'][0][0:2], ['project', 'libraries/MyLocalLib'])

    def test_rp2040_prepare_is_lazy_conditional_and_emits_link_note(self):
        calls = []
        fake_module = types.ModuleType('rp2040_link')
        def prepare(command, app_root):
            calls.append((list(command), app_root))
            return list(command) + ['-T', 'cached.ld'], 'Кэш линковки подготовлен.'
        fake_module.prepare_rp2040_link = prepare
        emitted = []
        with mock.patch.dict(sys.modules, {'rp2040_link': fake_module}):
            result = _prepare_rp2040_link(['arduino-cli', 'compile'], 'rp2040:rp2040:rpipico',
                                          Path('app-root'), emitted.append)
            untouched = _prepare_rp2040_link(['arduino-cli'], 'esp32:esp32:board',
                                               Path('app-root'), emitted.append)
        self.assertEqual(result[-2:], ['-T', 'cached.ld'])
        self.assertEqual(untouched, ['arduino-cli'])
        self.assertEqual(len(calls), 1)
        self.assertEqual(emitted, ['Кэш линковки подготовлен.\n'])

    def test_memmap_linker_error_precedes_generic_collect2_and_warning_volume(self):
        root = r'C:\Users\Имя Фамилия\AppData\Roaming\flprog\ide\cache\compiler\sketches\ABC'
        main = ('ld.exe: cannot open linker script file %s/memmap_default.ld: Invalid argument' % root)
        lines = ['warning: generic warning %d' % i for i in range(64)]
        lines += ['note: generic note %d' % i for i in range(64)]
        lines += [main, 'collect2.exe: error: ld returned 1 exit status']
        note = _compiler_failure_note(lines, 'Компилятор вернул код 1.')
        self.assertIn('Компоновщик не смог открыть memmap_default.ld', note)
        self.assertIn(main, note)
        self.assertIn('Одна из возможных причин — символы, которые не поддерживает компоновщик.', note)
        self.assertNotIn('warning: generic warning', note)
        self.assertNotIn('note: generic note', note)
        self.assertNotIn('collect2.exe', note)


if __name__ == '__main__':
    unittest.main()
