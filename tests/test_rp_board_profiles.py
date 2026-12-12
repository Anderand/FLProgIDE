"""Synthetic regression for RP board profile handoff and BOOTSEL comparison."""
import json
import sys
import tempfile
import tkinter as tk
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))
from board_comparison import compare_board
from board_info_dialog import BoardInfoDialog
from board_service import BoardService
from flprog_transfer import compilation_profile


class RpBoardProfilesTests(unittest.TestCase):
    def _fixture(self, root):
        data = root / 'data'
        user = root / 'user'
        platform = data / 'packages' / 'rp2040' / 'hardware' / 'rp2040' / '6.0.0'
        platform.mkdir(parents=True)
        user.mkdir()
        (platform / 'platform.txt').write_text(
            'name=Raspberry Pi RP2040/RP2350 Boards\nversion=6.0.0\n', encoding='utf-8')
        (platform / 'boards.txt').write_text(
            'menu.arch=Architecture\n'
            'flp_rpipicow.name=FLProg Pico W\n'
            'flp_rpipicow.menu.arch=Architecture\n'
            'flp_rpipicow.menu.arch.arm=Arm\n'
            'flp_rpipicow.menu.arch.arm.build.mcu=cortex-m0plus\n'
            'flp_rpipicow.menu.arch.arm.build.chip=rp2040\n'
            'flp_rpipico2w.name=FLProg Pico 2 W\n'
            'flp_rpipico2w.menu.arch=Architecture\n'
            'flp_rpipico2w.menu.arch.arm=Arm\n'
            'flp_rpipico2w.menu.arch.arm.build.mcu=cortex-m33\n'
            'flp_rpipico2w.menu.arch.arm.build.chip=rp2350\n'
            'flp_rpipico2w.menu.arch.riscv=RISC-V\n'
            'flp_rpipico2w.menu.arch.riscv.build.mcu=cortex-m33\n'
            'flp_rpipico2w.menu.arch.riscv.build.chip=rp2350-riscv\n',
            encoding='utf-8')
        cli_config = root / 'arduino-cli.json'
        cli_config.write_text(json.dumps({'directories': {
            'data': str(data), 'user': str(user)}}), encoding='utf-8')
        return data, cli_config, platform

    @staticmethod
    def _properties_for(platform, fqbn):
        parts = fqbn.split(':', 3)
        board = parts[2]
        options = {}
        if len(parts) == 4:
            options = dict(item.split('=', 1) for item in parts[3].split(',') if '=' in item)
        properties = {}
        prefix = board + '.'
        for line in (platform / 'boards.txt').read_text(encoding='utf-8').splitlines():
            if line.startswith(prefix) and '=' in line:
                key, value = line.split('=', 1)
                scoped = key[len(prefix):]
                if not scoped.startswith('menu.'):
                    properties[scoped] = value
        for menu, value in options.items():
            selected_prefix = 'menu.%s.%s.' % (menu, value)
            for line in (platform / 'boards.txt').read_text(encoding='utf-8').splitlines():
                if line.startswith(prefix + selected_prefix) and '=' in line:
                    key, content = line.split('=', 1)
                    properties[key[len(prefix + selected_prefix):]] = content
        return properties

    def test_preferences_keep_pico_w_and_pico_2w_distinct_and_select_bootsel_family(self):
        with tempfile.TemporaryDirectory(prefix='rp-profile-synthetic-') as folder:
            root = Path(folder)
            _data, cli_config, platform = self._fixture(root)
            service = BoardService(root / 'unused-cli.exe', cli_config, root / 'logs')

            w_preferences = root / 'w' / 'preferences.txt'
            w_preferences.parent.mkdir()
            w_preferences.write_text(
                'target_package=rp2040\ntarget_platform=rp2040\nboard=flp_rpipicow\n'
                'custom_arch=flp_rpipicow_arm\n', encoding='utf-8')
            w = compilation_profile(w_preferences, service)
            self.assertEqual(w['fqbn'], 'rp2040:rp2040:flp_rpipicow:arch=arm')

            two_w_preferences = root / '2w' / 'preferences.txt'
            two_w_preferences.parent.mkdir()
            two_w_preferences.write_text(
                'target_package=rp2040\ntarget_platform=rp2040\nboard=flp_rpipico2w\n'
                'custom_arch=flp_rpipico2w_arm\n', encoding='utf-8')
            two_w = compilation_profile(two_w_preferences, service)
            self.assertEqual(two_w['fqbn'], 'rp2040:rp2040:flp_rpipico2w:arch=arm')
            self.assertNotIn('flp_rpipicow:', two_w['fqbn'])

            profiles = []
            for compiled, expected_chip, expected_mcu, expected_mode in (
                    (w, 'rp2040', 'cortex-m0plus', 'RP2040'),
                    (two_w, 'rp2350', 'cortex-m33', 'RP2350')):
                properties = self._properties_for(platform, compiled['fqbn'])
                self.assertEqual(properties['build.chip'], expected_chip)
                self.assertEqual(properties['build.mcu'], expected_mcu)
                profile = {'fqbn': compiled['fqbn'], 'mcu': properties['build.mcu'],
                           'board_properties': properties}
                profiles.append(profile)

                root_window = tk.Tk()
                root_window.withdraw()
                dialog = None
                try:
                    dialog = BoardInfoDialog(root_window, profile['fqbn'], profile=profile,
                                             device_loader=lambda _mode: [],
                                             on_probe=lambda *_args: {})
                    # The dialog's async profile path calls this after loading local metadata.
                    dialog._replace_profile(profile, None)
                    self.assertEqual(dialog._mode_code(), expected_mode)
                finally:
                    if dialog is not None:
                        dialog.destroy()
                    root_window.destroy()

            observed_same_family = {'bootsel_family': 'RP2350',
                                    'board_id': 'RP2350',
                                    'model': 'Raspberry Pi RP2350'}
            same = compare_board(profiles[1], observed_same_family)
            self.assertEqual(same['status'], 'unknown')
            self.assertIn('точная модель не определена', same['text'])

            observed_other_family = {'bootsel_family': 'RP2040', 'board_id': 'RPI-RP2',
                                     'model': 'Raspberry Pi RP2'}
            different = compare_board(profiles[1], observed_other_family)
            self.assertEqual(different['status'], 'mismatch')
            self.assertIn('Семейство BOOTSEL не совпадает', different['text'])


if __name__ == '__main__':
    unittest.main()
