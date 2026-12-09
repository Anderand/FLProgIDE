"""FLProg Club palette and shared controls; no external UI dependency."""
import base64
import math
import struct
import tkinter as tk
import zlib
from pathlib import Path
from tkinter import font, ttk

# Read only: appearance_profile never initializes or writes on import. Existing
# imports of these constants remain compatible throughout the editor.
try:
    from appearance_profile import load_theme_profile
except ImportError:  # package import
    from .appearance_profile import load_theme_profile
try:
    from deployment import app_data_root
except ImportError:  # package import
    from .deployment import app_data_root

# Studio.initialize() stores the standard user's profile under the same stable
# AppData root as its other settings. Passing it explicitly keeps import-time
# palette selection aligned with the profile and shared defaults it uses.
_root = Path(__file__).resolve().parents[2]
_common_defaults = _root.parent / 'FLProg_Common' / 'appearance' / 'v1' / 'defaults.json'
_profile = load_theme_profile(app_root=app_data_root(), common_defaults_path=_common_defaults)
_palette = (_profile or {}).get('palette', {})
_fonts = (_profile or {}).get('fonts', {})
BG, PANEL, SURFACE = (_palette.get(k, default) for k, default in (
    ('bg', '#0b1d31'), ('panel', '#10243a'), ('surface', '#08172a')))
FG, MUTED, ACCENT = (_palette.get(k, default) for k, default in (
    ('fg', '#d3dfef'), ('muted', '#91a6c1'), ('accent', '#397fd2')))
BORDER, CONTROL, HOVER = (_palette.get(k, default) for k, default in (
    ('border', '#29425e'), ('control', '#183454'), ('hover', '#21466d')))
SELECT, DISABLED, ERROR = (_palette.get(k, default) for k, default in (
    ('select', '#234569'), ('disabled', '#6f85a0'), ('error', '#dc8e9c')))
NAVY, NAV_TEXT, NAV_MUTED, CYAN = (_palette.get(k, default) for k, default in (
    ('navy', '#031b40'), ('nav_text', '#d9e6f5'), ('nav_muted', '#97b2d3'), ('cyan', '#58b4cf')))
SUCCESS = _palette.get('success', '#79bfa7')
UI_FAMILY, CODE_FAMILY = _fonts.get('ui_family', 'Arial'), _fonts.get('code_family', 'Consolas')
_ui_size = (_profile or {}).get('ui_font_size', 10)
_code_size = _fonts.get('code_size', 10)
FONT_UI = (UI_FAMILY, _ui_size)
FONT_SMALL = (UI_FAMILY, max(9, _ui_size - 1))
FONT_STRONG = (UI_FAMILY, _ui_size, 'bold')
FONT_HEADING = (UI_FAMILY, _ui_size + 2, 'bold')
FONT_TITLE = (UI_FAMILY, 18, 'bold')
FONT_HERO = (UI_FAMILY, 24, 'bold')
FONT_LOG = (CODE_FAMILY, _code_size)
DIALOG_PAD = 24
SECTION_PAD = 16
CONTROL_GAP = 8


def _mix_color(color, target, amount):
    """Blend validated palette colors to derive quiet hover/pressed surfaces."""
    amount = max(0.0, min(1.0, float(amount)))
    rgb = lambda value: tuple(int(value[i:i+2], 16) for i in (1, 3, 5))
    left, right = rgb(color), rgb(target)
    return '#%02x%02x%02x' % tuple(round(a * (1.0 - amount) + b * amount) for a, b in zip(left, right))


def dialog_header(parent, title, description='', compact=False):
    """Shared navy heading for dialogs and the embedded find panel."""
    header = tk.Frame(parent, bg=NAVY, padx=SECTION_PAD if compact else DIALOG_PAD,
                      pady=10 if compact else 16)
    header.pack(fill='x')
    copy = tk.Frame(header, bg=NAVY)
    copy.pack(side='left', fill='x', expand=True)
    tk.Label(copy, text=title, bg=NAVY, fg=NAV_TEXT,
             font=FONT_HEADING if compact else FONT_TITLE, anchor='w').pack(fill='x')
    if description:
        tk.Label(copy, text=description, bg=NAVY, fg=NAV_MUTED, font=FONT_SMALL,
                 anchor='w', justify='left').pack(fill='x', pady=(6, 0))
    tk.Frame(parent, bg=BORDER, height=1).pack(fill='x')
    return header


def dialog_footer(parent):
    """Reserve a consistent action row before packing expanding content."""
    outer = tk.Frame(parent, bg=BORDER)
    outer.pack(side='bottom', fill='x')
    footer = tk.Frame(outer, bg=PANEL, padx=DIALOG_PAD, pady=12)
    footer.pack(fill='x', pady=(1, 0))
    return footer


def dialog_body(parent):
    body = tk.Frame(parent, bg=PANEL, padx=DIALOG_PAD, pady=SECTION_PAD)
    body.pack(fill='both', expand=True)
    return body


def rounded_png(fill, edge, backdrop=PANEL, width=16, height=16, radius=8):
    """Prepare four fixed corner masks; large surfaces stay native solid fills."""
    rgb = lambda color: tuple(int(color[i:i+2], 16) for i in (1, 3, 5))
    fill, edge, backdrop = rgb(fill), rgb(edge), rgb(backdrop)
    rows = []
    for y in range(height):
        color = edge if y in (0, height-1) else fill
        row = bytearray(bytes(color)*width)
        row[:3] = row[-3:] = bytes(edge)
        cy = min(y, height-1-y)
        if cy < radius:
            for x in range(radius):
                outer = inner = 0
                for sy in (.125, .375, .625, .875):
                    for sx in (.125, .375, .625, .875):
                        distance = math.hypot(radius-x-sx, radius-cy-sy)
                        outer += distance <= radius
                        inner += distance <= radius-1
                # Preblend the edge with its panel. Fractional alpha makes Tk's
                # Windows backend composite every pixel of the large surface.
                pixel = bytes(round((fill[k]*inner+edge[k]*(outer-inner)+backdrop[k]*(16-outer))/16) for k in range(3))
                row[x*3:x*3+3] = row[(width-1-x)*3:(width-x)*3] = pixel
        rows.append(b'\0'+row)
    def chunk(kind, payload):
        return struct.pack('!I', len(payload))+kind+payload+struct.pack('!I', zlib.crc32(kind+payload)&0xffffffff)
    return (b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('!2I5B',width,height,8,2,0,0,0))+
            chunk(b'IDAT',zlib.compress(b''.join(rows)))+chunk(b'IEND',b''))


def center_dialog(dialog, parent, size=None):
    """Centre a ready dialog and keep its title and footer on screen."""
    dialog.update_idletasks()
    width, height = size or (dialog.winfo_reqwidth(), dialog.winfo_reqheight())
    x = max(0, min(parent.winfo_rootx()+(parent.winfo_width()-width)//2, dialog.winfo_screenwidth()-width))
    y = max(30, min(parent.winfo_rooty()+(parent.winfo_height()-height)//2, dialog.winfo_screenheight()-height-70))
    dialog.geometry(('%dx%d' % size if size else '') + '+%d+%d' % (x, y))


def configure_theme(root):
    """Apply explicit layouts so Windows/clam defaults cannot introduce bevels."""
    for name in ('TkDefaultFont', 'TkTextFont', 'TkMenuFont', 'TkHeadingFont', 'TkCaptionFont'):
        font.Font(root=root, name=name, exists=True).configure(family=UI_FAMILY, size=_ui_size)
    root.option_add('*Font', FONT_UI)
    for name, value in {
        '*Menu.background': PANEL, '*Menu.foreground': FG,
        '*Menu.activeBackground': SELECT, '*Menu.activeForeground': FG,
        '*Menu.relief': 'flat', '*Menu.borderWidth': 1,
        '*Text.highlightThickness': 0, '*Text.relief': 'flat',
        '*TCombobox*Listbox.background': SURFACE, '*TCombobox*Listbox.foreground': FG,
        '*TCombobox*Listbox.selectBackground': SELECT, '*TCombobox*Listbox.selectForeground': FG,
        '*TCombobox*Listbox.font': FONT_UI, '*TCombobox*Listbox.relief': 'flat',
        '*TCombobox*Listbox.borderWidth': 0,
    }.items():
        root.option_add(name, value)

    style = ttk.Style(root)
    style.theme_use('clam')
    images = root._theme_images = []
    corners = {}

    def corner_images(fill, edge, backdrop):
        key = fill, edge, backdrop
        if key not in corners:
            source = tk.PhotoImage(master=root, data=base64.b64encode(rounded_png(fill, edge, backdrop)), format='png')
            result = {}
            for anchor, (x, y) in {'nw': (0, 0), 'ne': (8, 0), 'sw': (0, 8), 'se': (8, 8)}.items():
                image = tk.PhotoImage(master=root, width=8, height=8)
                root.tk.call(image, 'copy', source, '-from', x, y, x+8, y+8)
                result[anchor] = image
                images.append(image)
            corners[key] = result
        return corners[key]

    def rounded_edges(prefix, fill, edge, states, backdrop=PANEL):
        layout = []
        normal = corner_images(fill, edge, backdrop)
        for anchor in ('nw', 'ne', 'sw', 'se'):
            element = prefix + '.' + anchor
            specs = [tuple(state)+(corner_images(colors[0], colors[1], backdrop)[anchor],)
                     for state, colors in states]
            style.element_create(element, 'image', normal[anchor], *specs, sticky=anchor)
            layout.append((element, {'sticky': anchor}))
        return layout

    style.configure('.', background=PANEL, foreground=FG, font=FONT_UI,
                    bordercolor=BORDER, lightcolor=BORDER, darkcolor=BORDER, borderwidth=0)
    style.configure('TFrame', background=BG)
    style.configure('TLabel', background=PANEL, foreground=FG)

    accent_fill = ACCENT
    accent_edge = _mix_color(ACCENT, BORDER, 0.18)
    accent_hover = _mix_color(ACCENT, FG, 0.08)
    accent_pressed = _mix_color(ACCENT, SURFACE, 0.24)
    accent_disabled = _mix_color(PANEL, DISABLED, 0.14)
    header_fill = NAVY
    header_edge = _mix_color(NAVY, BORDER, 0.48)
    header_hover = _mix_color(NAVY, ACCENT, 0.2)
    header_pressed = _mix_color(NAVY, ACCENT, 0.32)
    header_disabled = _mix_color(NAVY, DISABLED, 0.18)
    field_disabled = _mix_color(PANEL, SURFACE, 0.22)
    field_active = _mix_color(BORDER, ACCENT, 0.25)

    for name, fill, edge, active, text, disabled_fill, pressed_fill in (
        ('TButton', CONTROL, BORDER, HOVER, FG, PANEL, SELECT),
        ('Accent.TButton', accent_fill, accent_edge, accent_hover, FG, accent_disabled, accent_pressed),
        ('Quiet.TButton', PANEL, PANEL, CONTROL, FG, PANEL, SELECT),
        ('Header.TButton', header_fill, header_edge, header_hover, NAV_TEXT, header_disabled, header_pressed),
    ):
        backdrop = NAVY if name == 'Header.TButton' else PANEL
        edges = rounded_edges('Club.' + name, fill, edge, [
            (('disabled',), (disabled_fill, BORDER)),
            (('pressed',), (pressed_fill, ACCENT)),
            (('focus',), (fill, CYAN if name == 'Header.TButton' else ACCENT)),
            (('active',), (active, active))], backdrop)
        style.layout(name, [('Button.border', {'sticky': 'nsew', 'children': edges + [
            ('Button.padding', {'sticky': 'nsew', 'children': [('Button.label', {'sticky': 'nsew'})]})]})])
        style.configure(name, padding=(12, 7), foreground=text, font=FONT_UI, anchor='center',
                        background=fill, bordercolor=edge, lightcolor=fill, darkcolor=fill, borderwidth=1, relief='flat')
        backgrounds = [('disabled', disabled_fill), ('pressed', pressed_fill), ('active', active)]
        style.map(name, foreground=[('disabled', DISABLED)], background=backgrounds,
                  lightcolor=backgrounds, darkcolor=backgrounds,
                  bordercolor=[('disabled', disabled_fill), ('focus', ACCENT), ('active', active)])
    style.configure('Icon.TButton', padding=(6, 7), width=2)

    field_edges = rounded_edges('Club.field', BG, BORDER, [
        (('disabled',), (field_disabled, BORDER)), (('focus',), (BG, ACCENT)), (('active',), (BG, field_active))])
    style.layout('TEntry', [('Entry.field', {'sticky': 'nsew', 'children': field_edges + [
        ('Entry.padding', {'sticky': 'nsew', 'children': [('Entry.textarea', {'sticky': 'nsew'})]})]})])
    style.configure('TEntry', padding=(12, 8), fieldbackground=BG, foreground=FG,
                    insertcolor=ACCENT, selectbackground=SELECT, selectforeground=FG,
                    bordercolor=BORDER, lightcolor=SURFACE, darkcolor=SURFACE, borderwidth=1)
    style.map('TEntry', foreground=[('disabled', DISABLED)], bordercolor=[('focus', ACCENT), ('active', HOVER)],
              fieldbackground=[('disabled', PANEL)], lightcolor=[('disabled', PANEL)], darkcolor=[('disabled', PANEL)])

    arrow = tk.PhotoImage(master=root, width=18, height=16)
    for offset in range(4):
        arrow.put(MUTED, to=(4+offset, 5+offset, 6+offset, 7+offset))
        arrow.put(MUTED, to=(10-offset, 5+offset, 12-offset, 7+offset))
    images.append(arrow)
    style.element_create('Studio.downarrow', 'image', arrow)
    style.layout('TCombobox', [('Combobox.field', {'sticky': 'nsew', 'children': field_edges + [
        ('Studio.downarrow', {'side': 'right', 'sticky': ''}),
        ('Combobox.padding', {'sticky': 'nsew', 'children': [('Combobox.textarea', {'sticky': 'nsew'})]})]})])
    style.configure('TCombobox', padding=(12, 8), foreground=FG, fieldbackground=BG,
                    selectbackground=BG, selectforeground=FG, background=BG,
                    bordercolor=BORDER, lightcolor=SURFACE, darkcolor=SURFACE, borderwidth=1)
    style.map('TCombobox', fieldbackground=[('disabled', PANEL), ('readonly', BG)],
              foreground=[('disabled', DISABLED)], selectbackground=[('readonly', BG)],
              selectforeground=[('readonly', FG)], bordercolor=[('focus', ACCENT), ('active', HOVER)],
              lightcolor=[('disabled', PANEL)], darkcolor=[('disabled', PANEL)])

    def checkbox(selected=False, focus=False, disabled=False):
        image = tk.PhotoImage(master=root, width=22, height=18)
        fill = ACCENT if selected else SURFACE
        edge = ACCENT if focus or selected else BORDER
        if disabled:
            fill, edge = PANEL, DISABLED
        image.put(edge, to=(0, 1, 16, 17))
        image.put(fill, to=(1, 2, 15, 16))
        if selected:
            ink = DISABLED if disabled else FG
            for x, y in ((3, 8), (4, 9), (5, 10), (6, 11), (7, 10), (8, 9), (9, 8), (10, 7), (11, 6)):
                image.put(ink, to=(x, y, x+2, y+2))
        images.append(image)
        return image

    style.element_create('Studio.check', 'image', checkbox(),
        ('disabled', 'selected', checkbox(True, disabled=True)), ('disabled', checkbox(disabled=True)),
        ('selected', 'focus', checkbox(True, True)), ('selected', checkbox(True)),
        ('focus', checkbox(focus=True)), ('active', checkbox(focus=True)))
    style.layout('TCheckbutton', [('Checkbutton.padding', {'sticky': 'nsew', 'children': [
        ('Studio.check', {'side': 'left'}), ('Checkbutton.label', {'side': 'left', 'sticky': 'w'})]})])
    style.configure('TCheckbutton', background=PANEL, padding=(0, 4), font=FONT_UI)
    style.map('TCheckbutton', background=[('active', PANEL)], foreground=[('disabled', DISABLED)])
    style.configure('Surface.TCheckbutton', background=SURFACE)
    style.map('Surface.TCheckbutton', background=[('active', SURFACE)])

    style.layout('TNotebook.Tab', [('Notebook.tab', {'sticky': 'nsew', 'children': [
        ('Notebook.padding', {'sticky': 'nsew', 'children': [('Notebook.label', {'sticky': 'nsew'})]})]})])
    style.configure('TNotebook', background=SURFACE, borderwidth=0, tabmargins=0)
    style.configure('TNotebook.Tab', padding=(14, 8), font=FONT_UI, foreground=MUTED,
                    background=SURFACE, bordercolor=SURFACE, lightcolor=SURFACE, darkcolor=SURFACE)
    tab_colors = [('selected', SELECT), ('active', HOVER)]
    style.map('TNotebook.Tab', foreground=[('selected', ACCENT), ('active', FG)],
              background=tab_colors, bordercolor=tab_colors, lightcolor=tab_colors, darkcolor=tab_colors,
              expand=[('selected', (0, 0, 0, 0))])
    style.configure('Side.TNotebook.Tab', padding=(14, 8), font=FONT_UI)

    style.layout('Treeview', [('Treeview.treearea', {'sticky': 'nsew'})])
    style.configure('Treeview', background=PANEL, fieldbackground=PANEL, foreground=FG,
                    font=FONT_UI, rowheight=30, indent=16, borderwidth=0)
    style.map('Treeview', background=[('selected', SELECT)], foreground=[('selected', FG)])
    style.configure('Dialog.Treeview', background=BG, fieldbackground=BG)
    style.layout('Treeview.Heading', [('Treeheading.cell', {'sticky': 'nsew'}),
        ('Treeheading.border', {'sticky': 'nsew', 'children': [
        ('Treeheading.padding', {'sticky': 'nsew', 'children': [
            ('Treeheading.image', {'side': 'right'}), ('Treeheading.text', {'sticky': 'we'})]})]})])
    style.configure('Treeview.Heading', font=FONT_STRONG, foreground=MUTED, padding=(10, 8),
                    background=SURFACE, bordercolor=SURFACE, lightcolor=SURFACE, darkcolor=SURFACE, relief='flat', borderwidth=0)

    scroll_thumb = _mix_color(CONTROL, FG, 0.18)
    for orient, sticky in (('Vertical', 'ns'), ('Horizontal', 'we')):
        style.layout(orient + '.TScrollbar', [(orient + '.Scrollbar.trough', {
            'sticky': sticky, 'children': [(orient + '.Scrollbar.thumb', {'expand': True, 'sticky': 'nsew'})]})])
        style.configure(orient + '.TScrollbar', background=scroll_thumb, troughcolor=SURFACE, bordercolor=SURFACE,
                        lightcolor=scroll_thumb, darkcolor=scroll_thumb, borderwidth=0, arrowsize=10, gripcount=0, sliderlength=28)
        style.map(orient + '.TScrollbar', background=[('active', MUTED), ('pressed', MUTED)],
                  lightcolor=[('active', MUTED), ('pressed', MUTED)], darkcolor=[('active', MUTED), ('pressed', MUTED)])
    style.configure('Horizontal.TProgressbar', troughcolor=PANEL, background=ACCENT,
                    borderwidth=0, thickness=2, lightcolor=ACCENT, darkcolor=ACCENT, bordercolor=PANEL)
    return style
