"""Keyboard shortcuts follow physical Windows keys, including the RU layout."""
import os

VK_NAMES = {8: 'backspace', 9: 'tab', 13: 'return', 27: 'escape', 32: 'space',
            33: 'prior', 34: 'next', 35: 'end', 36: 'home', 37: 'left', 38: 'up',
            39: 'right', 40: 'down', 45: 'insert', 46: 'delete',
            187: 'equal', 189: 'minus', 191: 'slash', 219: 'bracketleft', 220: 'backslash', 221: 'bracketright'}
RU_KEYS = dict(zip('йцукенгшщзхъфывапролджэячсмитьбю', 'qwertyuiop[]asdfghjkl;\'zxcvbnm,.'))

def key_name(event):
    if os.name == 'nt':
        code = getattr(event, 'keycode', 0)
        if 65 <= code <= 90 or 48 <= code <= 57:
            return chr(code).lower()
        if 112 <= code <= 123:
            return 'f%d' % (code - 111)
        if code in VK_NAMES:
            return VK_NAMES[code]
    name = getattr(event, 'keysym', '').lower()
    return RU_KEYS.get(name, name)

def modifiers(event):
    state = getattr(event, 'state', 0)
    # Tk on Windows: Mod1 (0x8) is NUM LOCK, not Alt. Treating it as Alt
    # disables our Ctrl routing whenever Num Lock is on. English bindings
    # can still work through Tk's class bindings, hiding the bug in EN tests.
    # Alt is Mod2 (0x10) or the extended ALT_MASK (0x20000), depending on Tk.
    alt_mask = (0x10 | 0x20000) if os.name == 'nt' else 8
    return bool(state & 4), bool(state & 1), bool(state & alt_mask)
