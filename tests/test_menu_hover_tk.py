"""Exercise the editor menu through Tk events and visible popup windows."""
import gc
import sys
import tkinter as tk
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src' / 'editor'))
from editor_features import EditorFeatures


class MenuWindow(tk.Tk, EditorFeatures):
    def command_groups(self):
        return {'File': [('Open', '', self.open_command)],
                'Edit': [('Disabled', '', self.noop)]}

    def command_available(self, command):
        return command != self.noop

    def open_command(self):
        self.calls.append('open')

    def noop(self):
        pass

    settings_dialog = noop


class MenuHoverTests(unittest.TestCase):
    @staticmethod
    def dispose_window(app):
        # Tk callbacks must not outlive the interpreter that registered them.
        for job in app.tk.splitlist(app.tk.call('after', 'info')):
            app.after_cancel(job)
        app.destroy()

    def make_window(self):
        # Collect destroyed Tk widget cycles on the Tk thread before creating
        # another interpreter. Worker threads in other tests may otherwise
        # trigger collection of those interpreters.
        gc.collect()
        try:
            app = MenuWindow()
        except tk.TclError as exc:
            self.skipTest('Tk display unavailable: %s' % exc)
        self.addCleanup(gc.collect)
        self.addCleanup(self.dispose_window, app)
        app.calls = []
        app.make_menus()
        app.update()
        app.focus_force()
        app.update()
        return app

    @staticmethod
    def center(widget):
        return (widget.winfo_rootx() + widget.winfo_width() // 2,
                widget.winfo_rooty() + widget.winfo_height() // 2)

    @staticmethod
    def send(app, widget, event, x, y):
        widget.event_generate(event, x=x - widget.winfo_rootx(),
                              y=y - widget.winfo_rooty(), rootx=x, rooty=y)
        app.update()

    def click(self, app, widget, point=None):
        x, y = point or self.center(widget)
        for event in ('<ButtonPress-1>', '<ButtonRelease-1>'):
            # The popup can be destroyed by the press.
            target = widget if widget.winfo_exists() else app
            self.send(app, target, event, x, y)

    def assert_open(self, app, button):
        self.assertIs(app._open_menu_button, button)
        popup = app._menu_popup
        self.assertIsNotNone(popup)
        self.assertTrue(popup.winfo_ismapped())
        self.assertEqual(str(app.grab_current()), str(popup))
        return popup

    def assert_closed(self, app):
        self.assertIsNone(app._menu_popup)
        self.assertIsNone(app._open_menu_button)
        self.assertIsNone(app.grab_current())

    def test_hover_only_switches_an_already_open_menu(self):
        app = self.make_window()
        first, second = app._menu_buttons
        self.send(app, second, '<Motion>', *self.center(second))
        self.assert_closed(app)
        self.click(app, first)
        popup = self.assert_open(app, first)
        self.send(app, popup, '<Motion>', *self.center(second))
        self.assert_open(app, second)
        self.assertEqual(app._menu_models[second].entries[0]['state'], 'disabled')

    def test_reopen_after_escape_and_switch_by_click(self):
        app = self.make_window()
        first, second = app._menu_buttons
        for button in (first, first, second, first):
            self.click(app, button)
            popup = self.assert_open(app, button)
            popup.focus_force()
            app.update()
            popup.event_generate('<Escape>')
            app.update()
            self.assert_closed(app)

    def test_click_open_menu_then_reopen(self):
        app = self.make_window()
        first, second = app._menu_buttons
        for button in (first, second, first):
            self.click(app, button)
            self.assert_open(app, button)
            self.click(app, button)
            self.assert_closed(app)

    def test_click_other_bar_button_with_popup_grab(self):
        app = self.make_window()
        first, second = app._menu_buttons
        self.click(app, first)
        popup = self.assert_open(app, first)
        self.click(app, popup, self.center(second))
        self.assert_open(app, second)

    def test_select_command_then_reopen(self):
        app = self.make_window()
        first = app._menu_buttons[0]
        self.click(app, first)
        popup = self.assert_open(app, first)
        self.click(app, app._menu_rows[0][1])
        self.assertEqual(app.calls, ['open'])
        self.assert_closed(app)
        self.click(app, first)
        self.assert_open(app, first)

    def test_outside_click_then_reopen(self):
        app = self.make_window()
        first = app._menu_buttons[0]
        self.click(app, first)
        popup = self.assert_open(app, first)
        self.click(app, popup, (popup.winfo_rootx() - 20, popup.winfo_rooty() - 20))
        self.assert_closed(app)
        self.click(app, first)
        self.assert_open(app, first)

    def test_keyboard_selection_and_disabled_entry(self):
        app = self.make_window()
        app.first_editor_menu()
        app.update()
        popup = self.assert_open(app, app._menu_buttons[0])
        popup.focus_force()
        app.update()
        popup.event_generate('<Right>')
        app.update()
        popup = self.assert_open(app, app._menu_buttons[1])
        popup.focus_force()
        app.update()
        popup.event_generate('<Down>')
        popup.event_generate('<Return>')
        app.update()
        self.assertEqual(app.calls, [])
        self.assert_open(app, app._menu_buttons[1])
        popup.event_generate('<Left>')
        app.update()
        popup = self.assert_open(app, app._menu_buttons[0])
        popup.focus_force()
        app.update()
        popup.event_generate('<Return>')
        app.update()
        self.assertEqual(app.calls, ['open'])
        self.assert_closed(app)


if __name__ == '__main__':
    unittest.main()
