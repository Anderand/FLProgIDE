import sys
import tempfile
import time
import tkinter as tk
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))
import flprog_editor


class _Harness(tk.Tk):
    def __init__(self, root, fqbn):
        super().__init__()
        self.withdraw()
        self.busy = False
        self.hardware_busy = False
        self.language = 'ru'
        self.work_root = Path(root) / 'work'
        self.config_data = {
            'fqbn': fqbn, 'arduino_cli': str(Path(root) / 'arduino-cli.exe'),
            'cli_config': str(Path(root) / 'arduino-cli.json'),
            'packages_dir': str(Path(root) / 'packages'),
            'sketchbook_dir': str(Path(root) / 'sketchbook')}
        self.board_labels = {}
        self.service = SimpleNamespace(running=False, log_dir=Path(root) / 'logs' / 'studio')
        self.board_info_dialog = None

    def ensure_idle(self):
        return True

    def board_name(self):
        return self.config_data['fqbn']


def _create_profiles(root):
    folder = Path(root) / 'packages' / 'esp32' / 'hardware' / 'esp32' / '3.0.0'
    folder.mkdir(parents=True)
    folder.joinpath('boards.txt').write_text(
        'esp32c3.name=ESP32-C3 Dev Module\n'
        'menu.CPUFreq=CPU Frequency\n'
        'esp32c3.menu.CPUFreq=CPU Frequency\n'
        'menu.PartitionScheme=Partition Scheme\n'
        'esp32c3.menu.CPUFreq.160=160 MHz\n'
        'esp32c3.menu.CPUFreq.80=80 MHz\n'
        'esp32c3.menu.PartitionScheme=Partition Scheme\n'
        'esp32c3.menu.PartitionScheme.default=Default 4MB with spiffs\n'
        'esp32c3.menu.PartitionScheme.min_spiffs=Minimal SPIFFS\n', encoding='utf-8')
    (Path(root) / 'sketchbook').mkdir()
    return folder


def _create_family_profile(root, vendor, architecture, board, name, extras=''):
    folder = (Path(root) / 'packages' / vendor / 'hardware' / architecture / '1.0.0')
    folder.mkdir(parents=True)
    folder.joinpath('boards.txt').write_text(
        '%s.name=%s\n%s\n' % (board, name, extras), encoding='utf-8')
    (Path(root) / 'sketchbook').mkdir(exist_ok=True)
    return folder


class BoardInfoDialogTests(unittest.TestCase):
    def _pump_until(self, root, predicate, timeout=3):
        end = time.monotonic() + timeout
        while time.monotonic() < end and not predicate():
            root.update()
            time.sleep(0.02)
        root.update()
        self.assertTrue(predicate())

    def test_show_board_info_and_read_button_use_mocked_two_board_profiles(self):
        with tempfile.TemporaryDirectory() as folder:
            _create_profiles(folder)
            first = 'esp32:esp32:esp32c3:CPUFreq=160,PartitionScheme=min_spiffs'
            harness = _Harness(folder, first)
            fake_ports = [{'protocol': 'serial', 'address': 'COM7', 'vid': '303A',
                           'pid': '1001', 'description': 'USB UART'}]
            try:
                with patch.object(flprog_editor, 'discover_devices', return_value=fake_ports), \
                     patch.object(flprog_editor, 'probe_esp', return_value={
                         'chip': 'ESP32-C3 (QFN32)', 'revision': 'v0.4',
                         'flash': '4MB', 'mac': '00:11:22:33:44:55'}), \
                     patch('board_info_dialog.messagebox.askyesno', return_value=True):
                    dialog = flprog_editor.Studio.show_board_info(harness)
                    self._pump_until(harness, lambda: dialog.device_box['values'])
                    self.assertIn('Partition Scheme: Minimal SPIFFS',
                                  dialog.profile_text.get('1.0', 'end'))
                    self.assertIn('COM7', dialog.device_var.get())
                    dialog.device_box.current(0)
                    dialog.device_box.event_generate('<<ComboboxSelected>>')
                    harness.update()
                    dialog.read_button.invoke()
                    self._pump_until(harness, lambda: 'ESP32-C3 (QFN32)' in
                                     dialog.mcu_text.get('1.0', 'end'))
                    self.assertIn('Адаптер и транспорт', dialog.mcu_text.get('1.0', 'end'))
                    self.assertIn('Порт: COM7', dialog.mcu_text.get('1.0', 'end'))

                    # A second profile with a different partition layout is displayed
                    # from its own current FQBN; previous MCU readings are not reused.
                    dialog.destroy()
                    second = 'esp32:esp32:esp32c3:CPUFreq=80,PartitionScheme=default'
                    harness.config_data['fqbn'] = second
                    dialog2 = flprog_editor.Studio.show_board_info(harness)
                    self._pump_until(harness, lambda: dialog2.device_box['values'])
                    self.assertIn('Partition Scheme: Default 4MB with spiffs',
                                  dialog2.profile_text.get('1.0', 'end'))
                    self.assertIn('Плата не опрашивалась.',
                                  dialog2.mcu_text.get('1.0', 'end'))
                    dialog2.device_box.current(0)
                    dialog2.device_box.event_generate('<<ComboboxSelected>>')
                    harness.update()
                    harness.config_data['fqbn'] = first
                    dialog2.read_button.invoke()
                    self._pump_until(harness, lambda: 'Выбранная плата изменилась' in
                                     dialog2.mcu_text.get('1.0', 'end'))
                    dialog2.destroy()
            finally:
                harness.destroy()

    def test_probe_error_is_shown_without_fabricated_readings(self):
        with tempfile.TemporaryDirectory() as folder:
            _create_profiles(folder)
            harness = _Harness(folder, 'esp32:esp32:esp32c3')
            fake_ports = [{'protocol': 'serial', 'address': 'COM7', 'description': 'Adapter'}]
            try:
                with patch.object(flprog_editor, 'discover_devices', return_value=fake_ports), \
                     patch.object(flprog_editor, 'probe_esp', side_effect=ValueError('timeout')), \
                     patch('board_info_dialog.messagebox.askyesno', return_value=True):
                    dialog = flprog_editor.Studio.show_board_info(harness)
                    self._pump_until(harness, lambda: dialog.device_box['values'])
                    dialog.device_box.current(0)
                    dialog.device_box.event_generate('<<ComboboxSelected>>')
                    harness.update()
                    dialog.read_button.invoke()
                    self._pump_until(harness, lambda: 'timeout' in dialog.mcu_text.get('1.0', 'end'))
                    self.assertIn('Показаний нет.', dialog.mcu_text.get('1.0', 'end'))
                    dialog.destroy()
            finally:
                harness.destroy()

    def test_stm32_uart_read_button_uses_mocked_connect_only_probe(self):
        with tempfile.TemporaryDirectory() as folder:
            _create_family_profile(folder, 'stm32', 'stm32', 'f401', 'STM32 F401',
                                   'f401.build.mcu=STM32F401\n')
            harness = _Harness(folder, 'stm32:stm32:f401')
            cube = (Path(folder) / 'tools' / 'stm32cubeprogrammer' / 'bin' /
                    'STM32_Programmer_CLI.exe')
            cube.parent.mkdir(parents=True)
            cube.write_bytes(b'fake')
            fake_ports = [{'protocol': 'stm32_uart', 'address': 'COM5',
                           'description': 'USB UART', 'vid': '0483', 'pid': '5740'}]
            try:
                with patch.object(flprog_editor, 'ROOT', Path(folder)), \
                     patch.object(flprog_editor, 'discover_devices', return_value=fake_ports), \
                     patch.object(flprog_editor, 'probe_stm32', return_value={
                         'device_id': '0x0433', 'name': 'STM32F401xB', 'flash': '512 KBytes'}), \
                     patch('board_info_dialog.messagebox.askyesno', return_value=True):
                    dialog = flprog_editor.Studio.show_board_info(harness)
                    self._pump_until(harness, lambda: dialog.device_box['values'])
                    dialog.device_box.current(0)
                    dialog.device_box.event_generate('<<ComboboxSelected>>')
                    harness.update()
                    dialog.read_button.invoke()
                    self._pump_until(harness, lambda: 'STM32F401xB' in
                                     dialog.mcu_text.get('1.0', 'end'))
                    self.assertIn('USB PID: 5740', dialog.mcu_text.get('1.0', 'end'))
                    dialog.destroy()
            finally:
                harness.destroy()

    def test_avr_read_button_uses_profile_selected_mega2560_settings(self):
        with tempfile.TemporaryDirectory() as folder:
            _create_family_profile(folder, 'arduino', 'avr', 'mega', 'Arduino Mega',
                'mega.build.mcu=atmega2560\n'
                'mega.upload.protocol=arduino\n'
                'mega.upload.speed=115200\n'
                'menu.cpu=Processor\n'
                'mega.menu.cpu.atmega2560=ATmega2560\n'
                'mega.menu.cpu.atmega2560.build.mcu=atmega2560\n'
                'mega.menu.cpu.atmega2560.upload.protocol=wiring\n'
                'mega.menu.cpu.atmega2560.upload.speed=115200\n')
            avrdude = (Path(folder) / 'packages' / 'arduino' / 'tools' / 'avrdude' /
                       '6.3.0-arduino17' / 'bin' / 'avrdude.exe')
            avrdude.parent.mkdir(parents=True)
            avrdude.write_bytes(b'fake')
            (avrdude.parent.parent / 'etc').mkdir()
            (avrdude.parent.parent / 'etc' / 'avrdude.conf').write_text('', encoding='utf-8')
            harness = _Harness(folder, 'arduino:avr:mega:cpu=atmega2560')
            fake_ports = [{'protocol': 'serial', 'address': 'COM4', 'description': 'USB UART'}]
            seen = []
            def fake_probe(port, tool, config, part, programmer, baud):
                seen.append((port, Path(tool), Path(config), part, programmer, baud))
                return {'signature': '1E9801'}
            try:
                with patch.object(flprog_editor, 'discover_devices', return_value=fake_ports), \
                     patch.object(flprog_editor, 'probe_avr', side_effect=fake_probe), \
                     patch('board_info_dialog.messagebox.askyesno', return_value=True):
                    dialog = flprog_editor.Studio.show_board_info(harness)
                    self._pump_until(harness, lambda: dialog.device_box['values'])
                    dialog.device_box.current(0)
                    dialog.device_box.event_generate('<<ComboboxSelected>>')
                    harness.update()
                    dialog.read_button.invoke()
                    self._pump_until(harness, lambda: bool(seen))
                    self._pump_until(harness, lambda: '1E9801' in dialog.mcu_text.get('1.0', 'end'))
                    self.assertEqual(seen[0][3:], ('atmega2560', 'wiring', '115200'))
                    dialog.destroy()
            finally:
                harness.destroy()

    def test_comparison_mismatch_then_match_and_reset_after_port_change(self):
        from board_info_dialog import BoardInfoDialog
        root = tk.Tk()
        root.withdraw()
        devices = [
            {'protocol': 'serial', 'address': 'COM11', 'description': 'Adapter one'},
            {'protocol': 'serial', 'address': 'COM12', 'description': 'Adapter two'},
        ]
        profile = {'fqbn': 'esp32:esp32:generic', 'mcu': 'esp32',
                   'flash_size': '4MB',
                   'board_properties': {'build.mcu': 'esp32', 'build.flash_size': '4MB'}}
        def probe(key, _mode):
            return {'chip': 'ESP32-C3' if key[1] == 'com11' else 'ESP32-D0WDQ6',
                    'flash': '4MB'}
        dialog = None
        try:
            dialog = BoardInfoDialog(root, profile['fqbn'], 'ru', profile=profile,
                                     devices=devices, on_probe=probe)
            with patch('board_info_dialog.messagebox.askyesno', return_value=True):
                first = dialog.device_labels[0]
                dialog.device_var.set(first)
                dialog._selection_changed()
                dialog.read_button.invoke()
                self._pump_until(root, lambda: 'Профиль и контроллер не совпадают.' in
                                 dialog.comparison_status.get())
                self.assertIn('не совпадает', dialog.comparison_status.get())
                self.assertIn('неизвестно', dialog.comparison_status.get().casefold())
                dialog.copy()
                self.assertIn('Профиль и контроллер не совпадают.', root.clipboard_get())

                second = dialog.device_labels[1]
                dialog.device_var.set(second)
                dialog._selection_changed()
                self.assertIn('Сравнение не выполнено.', dialog.comparison_status.get())
                dialog.read_button.invoke()
                self._pump_until(root, lambda: 'Модель и Flash совпадают с профилем.' in
                                 dialog.comparison_status.get())
                self.assertIn('Состояние защиты: неизвестно', dialog.comparison_status.get())
        finally:
            if dialog is not None:
                dialog.destroy()
            root.destroy()

    def test_rp2350_bootsel_is_loaded_only_after_explicit_refresh(self):
        from board_info_dialog import BoardInfoDialog
        root = tk.Tk()
        root.withdraw()
        family = {'protocol': 'rp_bootsel', 'address': 'E:\\',
                  'bootsel_family': 'RP2350', 'board_id': 'RP2350',
                  'model': 'Raspberry Pi RP2350', 'device_type': 'RP2350 BOOTSEL'}
        loads = []
        def loader(mode):
            loads.append(mode)
            return [dict(family)] if mode == 'RP2350' else []
        profile = {'fqbn': 'rp2040:rp2040:rpipico2', 'mcu': 'rp2350-riscv',
                   'board_properties': {'build.chip': 'rp2350-riscv'}}
        dialog = None
        try:
            dialog = BoardInfoDialog(root, profile['fqbn'], 'ru', profile=profile,
                                     device_loader=loader,
                                     on_probe=lambda _key, _mode: {
                                         'bootsel_family': 'RP2350',
                                         'model': 'Raspberry Pi RP2350',
                                         'board_id': 'RP2350', 'source': 'INFO_UF2.TXT'})
            self.assertEqual(loads, [])
            self.assertEqual(dialog._mode_code(), 'RP2040')
            dialog._replace_profile(profile, None)
            self.assertEqual(dialog._mode_code(), 'RP2350')
            self.assertEqual(loads, [])
            dialog.refresh_button.invoke()
            self._pump_until(root, lambda: bool(dialog.device_labels))
            self.assertEqual(loads, ['RP2350'])
            self.assertIn('BOOTSEL', dialog.device_labels[0])
            self.assertNotIn('disabled', dialog.read_button.state())
            with patch('board_info_dialog.messagebox.askyesno', return_value=True):
                dialog.read_button.invoke()
                self._pump_until(root, lambda: 'Семейство BOOTSEL' in
                                 dialog.mcu_text.get('1.0', 'end'))
            self.assertIn('E:\\', dialog.mcu_text.get('1.0', 'end'))
            self.assertIn('Состояние защиты: неизвестно', dialog.comparison_status.get())
            self.assertIn('не подтверждена', dialog.comparison_status.get())
        finally:
            if dialog is not None:
                dialog.destroy()
            root.destroy()

    def test_expanded_profile_keeps_footer_on_short_displays(self):
        from board_info_dialog import BoardInfoDialog
        root = tk.Tk()
        root.withdraw()
        profile = {'fqbn': 'esp32:esp32:generic', 'name': 'Synthetic profile',
                   'platform': 'ESP32', 'version': 'test', 'mcu': 'esp32',
                   'flash_size': '4MB', 'board_properties': {'build.mcu': 'esp32',
                                                              'build.flash_size': '4MB'}}
        dialog = BoardInfoDialog(root, profile['fqbn'], 'ru', profile=profile,
                                 devices=[{'protocol': 'serial', 'address': 'COM3'}],
                                 on_probe=lambda *_: {})
        try:
            dialog._finish_probe(dialog._serial,
                {'chip': 'ESP32-C3', 'flash': '4MB'}, None)
            dialog.profile_open.set(True)
            def descendants(widget):
                for child in widget.winfo_children():
                    yield child
                    yield from descendants(child)
            close_button = next(widget for widget in descendants(dialog)
                                if widget.winfo_class() == 'TButton' and
                                widget.cget('text') == 'Закрыть')
            for screen_height in (768, 900):
                with patch.object(dialog, 'winfo_screenheight', return_value=screen_height):
                    dialog._toggle_profile()
                    dialog.update_idletasks()
                    self.assertLessEqual(dialog.winfo_height(), screen_height - 100)
                    self.assertLessEqual(close_button.winfo_rooty() + close_button.winfo_height(),
                                         screen_height - 70)
                    self.assertGreaterEqual(int(dialog.mcu_text.cget('height')), 4)
        finally:
            dialog.destroy()
            root.destroy()


if __name__ == '__main__':
    unittest.main()
