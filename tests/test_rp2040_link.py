import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))
import rp2040_link
import rp2040_link_runner


FQBN = 'rp2040:rp2040:flp_rpipico2w:arch=arm,dbglvl=None,dbgport=Disabled,exceptions=Disabled,flash=4194304_0,freq=150,ipbtstack=ipv4only,opt=Small,os=none,profile=Disabled,rtti=Disabled,stackprotect=Disabled,uploadmethod=default,usbstack=picosdk,wificountry=worldwide'


class Rp2040PrepareTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='rp2040_Привет_中文_')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.work_root = self.root / 'APPDATA_Пользователь_中文' / 'flprog' / 'ide'
        self.work_root.mkdir(parents=True)
        self.config_path = self.work_root / 'config' / 'arduino-cli.json'
        self.config_path.parent.mkdir(parents=True)
        self.data = self.root / 'данные' / 'arduino'
        self.user = self.root / 'скетчбук'
        self.platform = self.data / 'packages' / 'rp2040' / 'hardware' / 'rp2040' / '6.0.0'
        self.platform.mkdir(parents=True)
        (self.platform / 'boards.txt').write_text('flp_rpipico2w.name=FLProg Pico 2W\n', encoding='utf-8')
        (self.platform / 'platform.txt').write_text(
            'name=Raspberry Pi RP2040/RP2350 Boards\nversion=6.0.0\n' +
            'recipe.c.combine.pattern=' + rp2040_link.RECOGNIZED_RECIPE + '\n', encoding='utf-8')
        self.cache_path = self.work_root / 'cache' / 'compiler'
        (self.work_root / 'config').mkdir(exist_ok=True)
        (self.work_root / 'config' / 'settings.json').write_text(
            json.dumps({'language': 'ru'}), encoding='utf-8')
        self.config_path.write_text(json.dumps({
            'directories': {'data': str(self.data), 'user': str(self.user)},
            'build_cache': {'path': str(self.cache_path)},
            'board_manager': {'additional_urls': []},
        }), encoding='utf-8')
        self.cli = self.root / 'arduino-cli.exe'
        self.command = [str(self.cli), 'compile', '--config-file', str(self.config_path),
                        '--fqbn', FQBN, str(self.root / 'sketch')]

    def prepare(self, command=None, work_root=None):
        return rp2040_link.prepare_rp2040_link(command or self.command,
            self.work_root if work_root is None else work_root)

    def test_wraps_only_the_exact_installed_600_recipe_without_mutating_command(self):
        original = list(self.command)
        with patch.object(rp2040_link, '_windows_runtime', return_value=True), \
                patch.object(subprocess, 'run', side_effect=AssertionError('must not launch Arduino CLI')):
            prepared, message = self.prepare()
        self.assertEqual(self.command, original)
        self.assertEqual(prepared[:len(original)], original)
        self.assertIn('--build-property', prepared)
        self.assertTrue(message)
        property_value = prepared[-1]
        self.assertTrue(property_value.startswith('recipe.c.combine.pattern="'))
        self.assertIn('"{build.path}" ' + rp2040_link.RECOGNIZED_RECIPE, property_value)
        self.assertIn(' -I -B -X utf8 ', property_value)
        self.assertIn('-Wl,--script={build.path}/memmap_default.ld', property_value)
        self.assertIn('-Wl,-Map,{build.path}/{build.project_name}.map', property_value)
        self.assertIn('-lm -lc {build.flags.libstdcpp}', property_value)

    def test_build_cache_unicode_alone_triggers_wrapper(self):
        ascii_root = self.root / 'ASCII'
        ascii_root.mkdir()
        config = json.loads(self.config_path.read_text(encoding='utf-8'))
        config['build_cache']['path'] = str(self.root / 'cache_缓存')
        self.config_path.write_text(json.dumps(config), encoding='utf-8')
        with patch.object(rp2040_link, '_windows_runtime', return_value=True):
            prepared, message = self.prepare(work_root=ascii_root)
        self.assertEqual(prepared[-2], '--build-property')
        self.assertTrue(message)

    def test_non_rp2040_and_ascii_paths_are_noops(self):
        with patch.object(rp2040_link, '_windows_runtime', return_value=True), \
                patch.object(rp2040_link, '_read_cli_config',
                             side_effect=AssertionError('irrelevant profiles must return early')):
            non_rp = list(self.command)
            non_rp[non_rp.index('--fqbn') + 1] = 'esp32:esp32:esp32'
            self.assertEqual(self.prepare(non_rp), (non_rp, ''))
        config = json.loads(self.config_path.read_text(encoding='utf-8'))
        ascii_temp = Path(tempfile.gettempdir())
        config['build_cache']['path'] = str(ascii_temp / 'FLProgAsciiCache')
        self.config_path.write_text(json.dumps(config), encoding='utf-8')
        with patch.object(rp2040_link, '_windows_runtime', return_value=True):
            self.assertEqual(self.prepare(work_root=ascii_temp / 'FLProgAsciiWorkRoot'),
                             (self.command, ''))

    def test_unsupported_version_and_local_override_are_preserved_with_diagnostic(self):
        with patch.object(rp2040_link, '_windows_runtime', return_value=True):
            (self.platform / 'platform.txt').write_text(
                'version=5.9.0\nrecipe.c.combine.pattern=' + rp2040_link.RECOGNIZED_RECIPE + '\n',
                encoding='utf-8')
            prepared, message = self.prepare()
            self.assertEqual(prepared, self.command)
            self.assertIn('версия платформы 5.9.0', message)
            (self.platform / 'platform.txt').write_text(
                'version=6.0.0\nrecipe.c.combine.pattern=' + rp2040_link.RECOGNIZED_RECIPE + '\n',
                encoding='utf-8')
            (self.platform / 'platform.local.txt').write_text(
                'recipe.c.combine.pattern=custom linker command\n', encoding='utf-8')
            prepared, message = self.prepare()
        self.assertEqual(prepared, self.command)
        self.assertIn('не совпадает', message)

    def test_existing_explicit_recipe_override_is_never_replaced(self):
        custom = list(self.command) + ['--build-property',
                                       'recipe.c.combine.pattern=custom linker command']
        with patch.object(rp2040_link, '_windows_runtime', return_value=True), \
                patch.object(rp2040_link, '_read_cli_config',
                             side_effect=AssertionError('do not inspect or overwrite user override')):
            prepared, message = self.prepare(custom)
        self.assertEqual(prepared, custom)
        self.assertIn('пользовательское свойство', message)

    def test_wrapper_and_python_paths_with_spaces_are_quoted(self):
        spaced_python = self.root / 'Python Runtime' / 'python.exe'
        spaced_runner = self.root / 'editor tools' / 'rp2040_link_runner.py'
        spaced_python.parent.mkdir()
        spaced_runner.parent.mkdir()
        spaced_python.write_bytes(b'fake python')
        spaced_runner.write_text('# temporary path fixture\n', encoding='utf-8')
        with patch.object(rp2040_link, '_windows_runtime', return_value=True), \
                patch.object(rp2040_link, 'PYTHON_EXECUTABLE', str(spaced_python)), \
                patch.object(rp2040_link, 'RUNNER_PATH', spaced_runner):
            prepared, _message = self.prepare()
        value = prepared[-1]
        self.assertIn('"%s" -I -B -X utf8 "%s" "{build.path}"' %
                      (spaced_python, spaced_runner), value)

    def test_pythonw_uses_sibling_console_python(self):
        runtime = self.root / 'Python Runtime'
        runtime.mkdir()
        pythonw = runtime / 'pythonw.exe'
        python = runtime / 'python.exe'
        pythonw.write_bytes(b'pythonw fixture')
        python.write_bytes(b'python fixture')
        with patch.object(rp2040_link, 'PYTHON_EXECUTABLE', str(pythonw)):
            self.assertEqual(rp2040_link._python_executable(), str(python))
            with patch.object(rp2040_link, '_windows_runtime', return_value=True):
                prepared, _message = self.prepare()
        self.assertIn('"%s" -I -B -X utf8' % python, prepared[-1])

    def test_pythonw_without_sibling_python_leaves_command_unchanged(self):
        pythonw = self.root / 'Python Runtime' / 'pythonw.exe'
        pythonw.parent.mkdir()
        pythonw.write_bytes(b'pythonw fixture')
        with patch.object(rp2040_link, 'PYTHON_EXECUTABLE', str(pythonw)), \
                patch.object(rp2040_link, '_windows_runtime', return_value=True):
            prepared, message = self.prepare()
        self.assertEqual(prepared, self.command)
        self.assertIn('встроенный Python runner', message)

    def test_english_diagnostic_uses_local_settings(self):
        (self.work_root / 'config' / 'settings.json').write_text(
            json.dumps({'language': 'en'}), encoding='utf-8')
        with patch.object(rp2040_link, '_windows_runtime', return_value=True):
            (self.platform / 'platform.txt').write_text(
                'version=5.9.0\nrecipe.c.combine.pattern=' + rp2040_link.RECOGNIZED_RECIPE + '\n',
                encoding='utf-8')
            prepared, message = self.prepare()
        self.assertEqual(prepared, self.command)
        self.assertIn('platform version 5.9.0 is unsupported', message)


class Rp2040RunnerTests(unittest.TestCase):
    def test_standard_cli_core_archive_is_relative_for_absolute_and_mixed_paths(self):
        digest = '57add50ec7b1d39230eed4c5d1c05287'
        with tempfile.TemporaryDirectory(prefix='rp2040_cache_Иван_') as folder:
            cache = Path(folder) / 'cache'
            build = cache / 'sketches' / '5E0C4A564A3932DFF75E62394C69D114'
            archive = cache / 'cores' / digest / 'core.a'
            build.mkdir(parents=True)
            archive.parent.mkdir(parents=True)
            archive.write_bytes(b'core archive fixture')
            absolute_mixed = str(archive).replace('\\', '/')
            relative_mixed = '..\\../cores/' + digest + '\\core.a'
            rewritten = rp2040_link_runner._rewrite_arguments(
                [absolute_mixed, relative_mixed], str(build))
        self.assertEqual(rewritten, [os.path.join('..', '..', 'cores', digest, 'core.a')] * 2)

    def test_only_exact_standard_core_cache_archive_gets_special_rewrite(self):
        digest = '57add50ec7b1d39230eed4c5d1c05287'
        with tempfile.TemporaryDirectory(prefix='rp2040_cache_scope_') as folder:
            cache = Path(folder) / 'cache'
            build = cache / 'sketches' / 'build-id'
            build.mkdir(parents=True)
            user_archive = Path(folder) / 'user-libraries' / 'cores' / digest / 'core.a'
            unrelated = cache / 'libraries' / digest / 'core.a'
            bad_hash = cache / 'cores' / 'custom-name' / 'core.a'
            inside_user_archive = build / 'user.a'
            rewritten = rp2040_link_runner._rewrite_arguments(
                [str(user_archive), str(unrelated), str(bad_hash), str(inside_user_archive)], str(build))
        self.assertEqual(rewritten, [str(user_archive), str(unrelated), str(bad_hash), 'user.a'])

    def test_only_build_contained_paths_are_rewritten_across_slash_styles(self):
        with tempfile.TemporaryDirectory(prefix='rp2040_build_中文_') as folder:
            root = Path(folder) / 'build directory'
            root.mkdir()
            inside = root / 'object.o'
            outside = Path(str(root) + '_sibling') / 'object.o'
            args = [
                '-L' + str(root / 'libraries').replace('\\', '/'),
                '-L', str(root / 'core'),
                '-Wl,--script=' + str(root / 'memmap_default.ld').replace('\\', '/'),
                '-Wl,-Map,' + str(root / 'demo.map'),
                '-o', str(root / 'demo.elf'),
                str(inside), str(root / 'archive.a'), '@' + str(root / 'args.rsp'),
                str(root / '-option.o'), str(root / '@response.a'),
                str(outside),
            ]
            rewritten = rp2040_link_runner._rewrite_arguments(args, str(root))
            mixed_case = root / 'SubDirectory' / 'Object.O'
            mixed_case.parent.mkdir()
            mixed_rewrite = rp2040_link_runner._rewrite_arguments([str(mixed_case)], str(root))
        self.assertEqual(rewritten, [
            '-Llibraries', '-L', 'core',
            '-Wl,--script=memmap_default.ld', '-Wl,-Map,demo.map',
            '-o', 'demo.elf', 'object.o', 'archive.a', '@args.rsp',
            '.\\-option.o', '.\\@response.a', str(outside),
        ])
        self.assertEqual(mixed_rewrite, [os.path.join('SubDirectory', 'Object.O')])

    def test_runner_uses_no_shell_and_preserves_linker_exit_stdout_and_stderr(self):
        original_run = subprocess.run
        with tempfile.TemporaryDirectory(prefix='rp2040_runner_Проверка_') as folder:
            build = Path(folder) / 'build with spaces'
            build.mkdir()
            script = ('import sys; print("fake linker stdout"); '
                      'print("fake linker stderr", file=sys.stderr); sys.exit(23)')
            stdout, stderr = StringIO(), StringIO()

            def captured_run(command, **kwargs):
                self.assertFalse(kwargs.get('shell', True))
                self.assertEqual(Path(kwargs['cwd']), build)
                result = original_run(command, capture_output=True, text=True, **kwargs)
                stdout.write(result.stdout)
                stderr.write(result.stderr)
                return result

            with patch.object(rp2040_link_runner, '_supported_compiler', return_value=True), \
                    patch.object(rp2040_link_runner.subprocess, 'run', side_effect=captured_run):
                code = rp2040_link_runner.main([str(build), sys.executable, '-c', script])
        self.assertEqual(code, 23)
        self.assertEqual(stdout.getvalue(), 'fake linker stdout\n')
        self.assertEqual(stderr.getvalue(), 'fake linker stderr\n')

    def test_invalid_build_path_returns_nonzero_without_starting_linker(self):
        stderr = StringIO()
        with patch.object(rp2040_link_runner.subprocess, 'run',
                          side_effect=AssertionError('linker must not be started')), \
                redirect_stderr(stderr):
            code = rp2040_link_runner.main(['relative-build', 'relative-g++'])
        self.assertNotEqual(code, 0)
        self.assertIn('build.path', stderr.getvalue())

    def test_only_gnu_arm_or_riscv_style_gxx_basenames_are_accepted(self):
        for name in ('arm-none-eabi-g++', 'arm-none-eabi-g++.exe',
                     'riscv32-unknown-elf-g++', 'riscv32-unknown-elf-g++.exe'):
            self.assertTrue(rp2040_link_runner._supported_compiler(name))
        for name in ('g++', 'python.exe', 'arm-none-eabi-gcc.exe', '-g++.exe'):
            self.assertFalse(rp2040_link_runner._supported_compiler(name))


if __name__ == '__main__':
    unittest.main()
