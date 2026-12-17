import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src/editor'))
import board_manager
import flprog_editor
from flprog_editor import Studio


class HiddenCoreSelectorTests(unittest.TestCase):
    def make_studio(self):
        studio = Studio.__new__(Studio)
        studio._esp32_core_unlocked = False
        studio._esp32_core_clicks = 0
        studio._esp32_core_last_click = 0
        studio.menu_bar = Mock()
        studio.toolbar = Mock()
        studio.make_menus = Mock()
        studio.update_menu_states = Mock()
        return studio

    def test_menu_is_hidden_until_fifth_rapid_click(self):
        studio = self.make_studio()
        def labels():
            return [entry[0] for group in studio.command_groups().values() for entry in group]
        self.assertNotIn('Ядро Arduino ESP32…', labels())
        with patch.object(flprog_editor.time, 'monotonic', side_effect=[10, 10.1, 10.2, 10.3, 10.4]):
            for _ in range(4):
                studio._click_app_version()
                self.assertNotIn('Ядро Arduino ESP32…', labels())
            studio._click_app_version()
        self.assertIn('Ядро Arduino ESP32…', labels())
        studio.make_menus.assert_called_once_with()
        studio.update_menu_states.assert_called_once_with()
        studio.menu_bar.pack_configure.assert_called_once_with(before=studio.toolbar)
        studio._click_app_version()
        studio.make_menus.assert_called_once_with()
        self.assertNotIn('Ядро Arduino ESP32…', [entry[0] for group in
                         self.make_studio().command_groups().values() for entry in group])

    def test_slow_clicks_reset_sequence(self):
        studio = self.make_studio()
        with patch.object(flprog_editor.time, 'monotonic', side_effect=[10, 10.1, 11, 11.1, 11.2, 11.3, 11.4]):
            for _ in range(6):
                studio._click_app_version()
            self.assertFalse(studio._esp32_core_unlocked)
            studio._click_app_version()
        self.assertTrue(studio._esp32_core_unlocked)

    def test_locked_command_cannot_open_dialog(self):
        studio = self.make_studio()
        with patch('esp32_core_dialog.show_core_dialog') as show:
            studio.show_esp32_core_dialog()
        show.assert_not_called()

    def test_unlocked_command_keeps_idle_guard(self):
        studio = self.make_studio()
        studio._esp32_core_unlocked = True
        studio.ensure_idle = Mock(return_value=False)
        with patch('esp32_core_dialog.show_core_dialog') as show:
            studio.show_esp32_core_dialog()
        show.assert_not_called()

    def test_unlocked_command_opens_dialog(self):
        studio = self.make_studio()
        studio._esp32_core_unlocked = True
        studio.ensure_idle = Mock(return_value=True)
        studio.hardware_dialog = None
        studio.cancel_auto = Mock()
        with patch('esp32_core_dialog.show_core_dialog') as show:
            studio.show_esp32_core_dialog()
        studio.cancel_auto.assert_called_once_with()
        show.assert_called_once_with(studio, studio)

    def test_board_page_only_shows_selector_when_unlocked(self):
        for unlocked in (False, True):
            with self.subTest(unlocked=unlocked):
                widget = Mock()
                widget.create_window.return_value = 1
                page = SimpleNamespace(app=SimpleNamespace(_esp32_core_unlocked=unlocked),
                    board_page=widget, book=widget, label=Mock(return_value=widget),
                    button=Mock(return_value=widget), tree=Mock(return_value=widget),
                    schedule_filter_boards=Mock(), select_board=Mock(), scroll_options=Mock(),
                    reset_options=Mock(), apply_board=Mock())
                with patch.object(board_manager.tk, 'PanedWindow', return_value=widget), \
                     patch.object(board_manager.tk, 'Frame', return_value=widget), \
                     patch.object(board_manager.tk, 'StringVar', return_value=widget), \
                     patch.object(board_manager.tk, 'Canvas', return_value=widget), \
                     patch.object(board_manager.ttk, 'Entry', return_value=widget), \
                     patch.object(board_manager.ttk, 'Scrollbar', return_value=widget):
                    board_manager.BoardManager.make_board_page(page)
                labels = [call.args[1] for call in page.button.call_args_list]
                self.assertEqual('Ядро Arduino ESP32…' in labels, unlocked)


if __name__ == '__main__':
    unittest.main()
