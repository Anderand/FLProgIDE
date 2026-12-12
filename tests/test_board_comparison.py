import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))

from board_comparison import (avr_identity_from_config, avr_profile_identity_from_config,
                              compare_board, parse_avrdude_conf,
                              parse_capacity)


class BoardComparisonTests(unittest.TestCase):
    def test_esp_model_and_physical_flash_must_both_be_exact(self):
        profile = {'fqbn': 'esp32:esp32:board', 'mcu': 'esp32c3',
                   'board_properties': {'build.mcu': 'esp32c3', 'build.flash_size': '4MB',
                                        'upload.maximum_size': '1310720'}}
        result = compare_board(profile, {'chip': 'ESP32-C3 (QFN32)', 'flash': '4MB'})
        self.assertEqual(result['status'], 'match')
        self.assertIn('совпадают', result['text'])
        self.assertIn('неизвестно', result['text'].casefold())

        mismatch = compare_board(profile, {'chip': 'ESP32-S3', 'flash': '8MB'})
        self.assertEqual(mismatch['status'], 'mismatch')
        self.assertIn('Модель контроллера не совпадает', mismatch['text'])

    def test_esp_prefix_lookalike_and_unknown_chip_are_not_confirmed(self):
        profile = {'fqbn': 'esp32:esp32:board', 'mcu': 'esp32c3',
                   'board_properties': {'build.flash_size': '4MB'}}
        result = compare_board(profile, {'chip': 'ESP32-C31', 'flash': '4MB'})
        self.assertEqual(result['status'], 'unknown')
        self.assertIn('однозначно', result['text'])

    def test_stm32_mask_is_conservative_and_distinct_families_are_mismatch(self):
        report = {'name': 'STM32F407VG', 'flash': '1024 KBytes'}
        broad_profile = {'fqbn': 'stm32:stm32:board',
                         'board_properties': {'build.product_line': 'STM32F407xx',
                                              'build.flash_size': '1024K'}}
        self.assertEqual(compare_board(broad_profile, report)['status'], 'unknown')
        precise_profile = {'fqbn': 'stm32:stm32:board',
                           'board_properties': {'build.product_line': 'STM32F407VG',
                                                'build.flash_size': '1MB'}}
        self.assertEqual(compare_board(precise_profile, report)['status'], 'match')
        other_profile = {'fqbn': 'stm32:stm32:board',
                         'board_properties': {'build.product_line': 'STM32F405VG',
                                              'build.flash_size': '1MB'}}
        self.assertEqual(compare_board(other_profile, report)['status'], 'mismatch')
        short_profile = {'fqbn': 'stm32:stm32:board',
                         'board_properties': {'build.product_line': 'STM32F407',
                                              'build.flash_size': '1MB'}}
        self.assertEqual(compare_board(short_profile, report)['status'], 'unknown')
        short_report = compare_board(precise_profile,
                                     {'name': 'STM32F407', 'flash': '1MB'})
        self.assertEqual(short_report['status'], 'unknown')
        variant_profile = {'fqbn': 'stm32:stm32:board',
                           'board_properties': {'build.product_line': 'STM32F407xx',
                                                'build.variant': 'STM32F407VGT6',
                                                'build.flash_size': '1MB'}}
        self.assertEqual(compare_board(variant_profile,
            {'name': 'STM32F407VGT6', 'flash': '1MB'})['status'], 'match')
        family_report = compare_board(precise_profile, {'name': 'STM32F4xx', 'flash': '1MB'})
        self.assertEqual(family_report['status'], 'unknown')
        composite = compare_board(precise_profile,
            {'name': 'STM32F405xx / STM32F407xx', 'flash': '1MB'})
        self.assertEqual(composite['status'], 'unknown')
        list_profile = {'fqbn': 'stm32:stm32:board',
                        'board_properties': {'build.product_line': 'STM32F405xx/STM32F407xx',
                                             'build.flash_size': '1MB'}}
        self.assertEqual(compare_board(list_profile, report)['status'], 'unknown')

    def test_avrdude_parts_without_braces_and_parent_inheritance(self):
        config = '''
part
  id = "m328";
  desc = "ATmega328";
  signature = 0x1e 0x95 0x14;
  memory "flash"
    size = 32768;
  ;
;
part parent "m328"
  id = "m328p";
  desc = "ATmega328P";
  signature = 0x1e 0x95 0x0F;
;
'''
        parts = parse_avrdude_conf(config)
        part = next(item for item in parts if item['id'] == 'm328p')
        self.assertEqual(part['physical_flash_bytes'], 32768)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'avrdude.conf'
            path.write_text(config, encoding='utf-8')
            self.assertEqual(avr_identity_from_config(path, '1E950F'), part)
            self.assertEqual(avr_profile_identity_from_config(path, 'atmega328p'), part)
            self.assertEqual(avr_identity_from_config(path, 'FFFFFF'), {})

    def test_avr_comparison_needs_confident_signature_and_capacity(self):
        profile = {'fqbn': 'arduino:avr:uno', 'mcu': 'ATmega328P',
                   'board_properties': {'build.mcu': 'ATmega328P'}}
        actual = {'signature': '1E950F', 'mcu': 'ATmega328P', 'physical_flash_bytes': 32768}
        self.assertEqual(compare_board(profile, actual)['status'], 'unknown')
        actual['expected_avr_identity'] = {'mcu': 'ATmega328P', 'physical_flash_bytes': 32768}
        self.assertEqual(compare_board(profile, actual)['status'], 'match')
        profile['board_properties']['build.flash_size'] = '32K'
        self.assertEqual(compare_board(profile, actual)['status'], 'match')
        self.assertEqual(compare_board(profile, dict(actual, signature='FFFFFF'))['status'], 'unknown')

    def test_rp_family_must_come_from_profile_chip_not_architecture(self):
        report = {'bootsel_family': 'RP2350', 'model': 'Raspberry Pi RP2350'}
        unknown = {'fqbn': 'rp2040:rp2040:rpipico2'}
        self.assertEqual(compare_board(unknown, report)['status'], 'unknown')
        profile = {'fqbn': 'rp2040:rp2040:rpipico2',
                   'board_properties': {'build.chip': 'rp2350-riscv'}}
        result = compare_board(profile, report)
        self.assertEqual(result['status'], 'unknown')  # no exact chip or physical capacity claim
        self.assertIn('семейство BOOTSEL', result['text'])

    def test_capacity_parser_rejects_linker_limits_and_ambiguous_units(self):
        self.assertEqual(parse_capacity('64 KBytes'), 65536)
        self.assertEqual(parse_capacity('0x10000'), 65536)
        self.assertIsNone(parse_capacity('about 64K'))
        result = compare_board({'fqbn': 'stm32:stm32:board',
                                'board_properties': {'upload.maximum_size': '65536'}},
                               {'name': 'STM32F103C8', 'flash': '64K'})
        self.assertEqual(result['status'], 'unknown')

    def test_sam_exact_profile_macro_compares_model_without_using_upload_maximum(self):
        profile = {'fqbn': 'arduino:sam:arduino_due_x', 'mcu': 'cortex-m3',
                   'board_properties': {'build.mcu': 'cortex-m3',
                                        'build.extra_flags': '-D__SAM3X8E__',
                                        'upload.maximum_size': '524288'}}
        report = {'device': 'ATSAM3X8E', 'chip_id': '285e0a60',
                  'physical_flash_bytes': 524288, 'security': 'false'}
        result = compare_board(profile, report)
        self.assertEqual(result['status'], 'unknown')
        self.assertIn('Модель SAM-BA совпадает', result['text'])
        self.assertIn('не подтверждена с обеих сторон', result['text'])
        self.assertIn('состояние защиты: отключена', result['text'].casefold())

        profile['board_properties']['build.flash_size'] = '512K'
        self.assertEqual(compare_board(profile, report)['status'], 'match')
        profile['board_properties'].pop('build.extra_flags')
        self.assertEqual(compare_board(profile, report)['status'], 'unknown')

    def test_sam_short_bossa_identifier_is_family_only_not_false_mismatch(self):
        profile = {'fqbn': 'arduino:sam:arduino_due_x', 'mcu': 'cortex-m3',
                   'board_properties': {'build.extra_flags': '-D__SAM3X8E__',
                                        'upload.maximum_size': '524288'}}
        result = compare_board(profile, {'device': 'ATSAM3X8',
                                        'physical_flash_bytes': 524288})
        self.assertEqual(result['status'], 'unknown')
        self.assertIn('семейство SAM', result['text'])

    def test_sam_model_aliases_require_complete_suffix_for_match(self):
        profile = {'fqbn': 'arduino:sam:arduino_due_x',
                   'board_properties': {'build.extra_flags': '-D__SAM3X8E__',
                                        'build.flash_size': '512K'}}
        full = {'device': 'SAM3X8E', 'physical_flash_bytes': 524288}
        family_without_vendor = {'device': 'SAM3X8', 'physical_flash_bytes': 524288}
        family = {'device': 'ATSAM3X8', 'physical_flash_bytes': 524288}
        different = {'device': 'ATSAM3X8C', 'physical_flash_bytes': 524288}
        self.assertEqual(compare_board(profile, full)['status'], 'match')
        self.assertEqual(compare_board(profile, family_without_vendor)['status'], 'unknown')
        self.assertEqual(compare_board(profile, family)['status'], 'unknown')
        self.assertEqual(compare_board(profile, different)['status'], 'mismatch')


if __name__ == '__main__':
    unittest.main()
