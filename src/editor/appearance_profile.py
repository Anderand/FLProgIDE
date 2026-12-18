"""Validated, toolkit-independent v1 appearance profile storage.

Importing this module is side-effect free. Call ``initialize`` explicitly from
application startup; it writes only the per-application appearance snapshot.
"""
import copy
import json
import os
import re
import tempfile
from pathlib import Path

SCHEMA_VERSION = 1
DEFAULTS_REVISION = 1
THEMES = ('dark', 'night', 'light', 'white', 'black')
UI_FONT_MIN = 9
UI_FONT_MAX = 13
_COLOR = re.compile(r'^#[0-9a-fA-F]{6}$')
_FAMILY = re.compile(r'^[\w .-]{1,64}$', re.UNICODE)
_PALETTE_KEYS = frozenset(('bg', 'panel', 'surface', 'fg', 'muted', 'accent',
    'border', 'control', 'hover', 'select', 'disabled', 'error', 'navy',
    'nav_text', 'nav_muted', 'cyan', 'success'))

_PALETTES = {
    'dark': {'bg':'#0b1d31','panel':'#10243a','surface':'#08172a','fg':'#d3dfef','muted':'#91a6c1','accent':'#397fd2','border':'#29425e','control':'#183454','hover':'#21466d','select':'#234569','disabled':'#6f85a0','error':'#dc8e9c','navy':'#031b40','nav_text':'#d9e6f5','nav_muted':'#97b2d3','cyan':'#58b4cf','success':'#79bfa7'},
    'night': {'bg':'#171b24','panel':'#202632','surface':'#121720','fg':'#d7dce5','muted':'#a1a9b8','accent':'#7188b5','border':'#394454','control':'#2a3443','hover':'#354154','select':'#3c4c66','disabled':'#788394','error':'#c98791','navy':'#171d2a','nav_text':'#d7dce5','nav_muted':'#a1adbf','cyan':'#82a9ba','success':'#83aa98'},
    'light': {'bg':'#e8edf3','panel':'#f0f3f7','surface':'#dfe6ee','fg':'#202b38','muted':'#596a7d','accent':'#356da8','border':'#c3ceda','control':'#e3eaf2','hover':'#d4e1ef','select':'#c3d9ef','disabled':'#718096','error':'#a53e50','navy':'#d5e1ef','nav_text':'#26384d','nav_muted':'#536b83','cyan':'#267e96','success':'#2f765c'},
    'white': {'bg': '#ffffff', 'panel': '#ffffff', 'surface': '#ffffff', 'fg': '#000000', 'muted': '#444444', 'accent': '#767676', 'border': '#aaaaaa', 'control': '#ffffff', 'hover': '#eeeeee', 'select': '#dddddd', 'disabled': '#777777', 'error': '#990000', 'navy': '#ffffff', 'nav_text': '#000000', 'nav_muted': '#444444', 'cyan': '#333333', 'success': '#006633'},
    'black': {'bg': '#000000', 'panel': '#000000', 'surface': '#000000', 'fg': '#ffffff', 'muted': '#bbbbbb', 'accent': '#767676', 'border': '#666666', 'control': '#111111', 'hover': '#222222', 'select': '#333333', 'disabled': '#888888', 'error': '#ff9999', 'navy': '#000000', 'nav_text': '#ffffff', 'nav_muted': '#bbbbbb', 'cyan': '#cccccc', 'success': '#99ddaa'},
}
_FONTS = {'ui_family': 'Arial', 'code_family': 'Consolas', 'ui_size': 10, 'code_size': 10}


def _module_defaults_path():
    return Path(__file__).resolve().parents[2] / 'resources' / 'appearance' / 'defaults.json'


def _validated_payload(value):
    if not isinstance(value, dict) or value.get('schema_version') != SCHEMA_VERSION:
        raise ValueError('unsupported appearance schema')
    if set(value) - {'schema_version', 'defaults_revision', 'theme', 'ui_font_size', 'palette', 'fonts'}:
        raise ValueError('unknown appearance fields')
    theme = value.get('theme')
    size = value.get('ui_font_size')
    if theme not in THEMES or type(size) is not int or not UI_FONT_MIN <= size <= UI_FONT_MAX:
        raise ValueError('invalid theme or UI font size')
    palette = value.get('palette')
    fonts = value.get('fonts')
    if not isinstance(palette, dict) or set(palette) != _PALETTE_KEYS:
        raise ValueError('invalid palette keys')
    if not all(isinstance(v, str) and _COLOR.fullmatch(v) for v in palette.values()):
        raise ValueError('invalid palette color')
    if not isinstance(fonts, dict) or set(fonts) != set(_FONTS):
        raise ValueError('invalid font keys')
    for key in ('ui_family', 'code_family'):
        if not isinstance(fonts[key], str) or not _FAMILY.fullmatch(fonts[key]):
            raise ValueError('invalid font family')
    if type(fonts['ui_size']) is not int or not UI_FONT_MIN <= fonts['ui_size'] <= UI_FONT_MAX:
        raise ValueError('invalid UI font size')
    if fonts['ui_size'] != size:
        raise ValueError('inconsistent UI font size')
    if type(fonts['code_size']) is not int or not 8 <= fonts['code_size'] <= 16:
        raise ValueError('invalid code font size')
    revision = value.get('defaults_revision', DEFAULTS_REVISION)
    if type(revision) is not int or revision < 1:
        raise ValueError('invalid defaults revision')
    return {'schema_version': SCHEMA_VERSION, 'defaults_revision': revision,
            'theme': theme, 'ui_font_size': size, 'palette': dict(palette), 'fonts': dict(fonts)}


def _load_json(path):
    with open(path, 'r', encoding='utf-8') as stream:
        return json.load(stream)


def _defaults(path, fallback_palettes=None):
    value = _load_json(path)
    # Defaults define both palettes. Validate each palette through a canonical profile.
    if not isinstance(value, dict) or value.get('schema_version') != SCHEMA_VERSION:
        raise ValueError('unsupported defaults schema')
    palettes = value.get('palettes')
    fonts = value.get('fonts')
    if (not isinstance(palettes, dict) or not palettes
            or set(palettes) - set(THEMES)):
        raise ValueError('invalid defaults palettes')
    if not isinstance(fonts, dict):
        raise ValueError('invalid defaults fonts')
    default_theme = value.get('theme', 'dark')
    default_size = value.get('ui_font_size', 10)
    if default_theme not in THEMES or type(default_size) is not int or not UI_FONT_MIN <= default_size <= UI_FONT_MAX:
        raise ValueError('invalid default theme or font size')
    common = {}
    for theme in THEMES:
        palette = palettes.get(theme)
        if palette is None and fallback_palettes is not None:
            palette = fallback_palettes.get(theme)
        if palette is None:
            # A shipped defaults file from an older release may not yet define
            # the newest theme. Keep the profile usable with its built-in copy.
            palette = _PALETTES[theme]
        common[theme] = _validated_payload({'schema_version':SCHEMA_VERSION,
            'defaults_revision':value.get('defaults_revision', DEFAULTS_REVISION),
            'theme':theme, 'ui_font_size':default_size,
            'palette':palette, 'fonts':dict(fonts, ui_size=default_size)})
    common['_default_theme'] = default_theme
    common['_default_size'] = default_size
    return common


def _builtin_defaults():
    """Last-resort validated profile defaults, independent of resource files."""
    return {
        **{theme: {'schema_version': SCHEMA_VERSION, 'defaults_revision': DEFAULTS_REVISION,
                   'theme': theme, 'ui_font_size': 10, 'palette': copy.deepcopy(_PALETTES[theme]),
                   'fonts': copy.deepcopy(_FONTS)} for theme in THEMES},
        '_default_theme': 'dark', '_default_size': 10,
    }


def _default_paths(app_root, common_defaults_path, shipped_defaults_path):
    root = Path(app_root).resolve()
    shipped = Path(shipped_defaults_path).resolve() if shipped_defaults_path else _module_defaults_path()
    common = Path(common_defaults_path).resolve() if common_defaults_path else None
    # Common defaults are consulted only for the canonical installed layout.
    if common is None and root.name.casefold() == 'arduino_cli' and root.parent.name.casefold() == 'bin':
        common = root.parent / 'FLProg_Common' / 'appearance' / 'v1' / 'defaults.json'
    return root, common, shipped


def _snapshot_path(root, config_path):
    candidate = Path(config_path) if config_path is not None else Path(root) / 'config' / 'appearance.json'
    snapshot = candidate.resolve()
    try:
        snapshot.relative_to(Path(root).resolve())
    except ValueError:
        raise ValueError('appearance snapshot must stay inside app_root')
    return snapshot


def _read_current_defaults(common, shipped):
    try:
        shipped_defaults = _defaults(shipped)
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        shipped_defaults = _builtin_defaults()
    if common is not None:
        try:
            fallback_palettes = {theme: shipped_defaults[theme]['palette'] for theme in THEMES}
            return _defaults(common, fallback_palettes)
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            pass
    return shipped_defaults


def _atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix='.appearance-', suffix='.tmp', dir=str(path.parent))
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, str(path))
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


class AppearanceProfile:
    """Validated appearance snapshot with explicit save and reset operations."""
    def __init__(self, payload, snapshot_path, source, common_path, shipped_path):
        self.schema_version = SCHEMA_VERSION
        self.theme = payload['theme']
        self.ui_font_size = payload['ui_font_size']
        self.palette = copy.deepcopy(payload['palette'])
        self.fonts = copy.deepcopy(payload['fonts'])
        self.defaults_revision = payload['defaults_revision']
        self.source = source  # Runtime-only diagnostic; never serialized.
        self._snapshot_path = Path(snapshot_path)
        self._common_path = common_path
        self._shipped_path = shipped_path

    @classmethod
    def initialize(cls, app_root, *, common_defaults_path=None, shipped_defaults_path=None, config_path=None):
        root, common, shipped = _default_paths(app_root, common_defaults_path, shipped_defaults_path)
        snapshot = _snapshot_path(root, config_path)
        # A valid personal snapshot must remain usable even when shared/shipped
        # defaults are temporarily missing or damaged.
        if snapshot.exists():
            try:
                payload = _validated_payload(_load_json(snapshot))
                return cls(payload, snapshot, 'snapshot', common, shipped)
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                # Preserve the rejected file exactly; only derive an in-memory fallback.
                defaults = _read_current_defaults(common, shipped)
                payload = copy.deepcopy(defaults[defaults['_default_theme']])
                return cls(payload, snapshot, 'fallback-invalid-snapshot', common, shipped)
        else:
            defaults = _read_current_defaults(common, shipped)
            payload = copy.deepcopy(defaults[defaults['_default_theme']])
            _atomic_json(snapshot, payload)
            source = 'initialized-from-common' if common is not None and Path(common).is_file() else 'initialized-from-shipped'
        return cls(payload, snapshot, source, common, shipped)

    def to_dict(self):
        return {'schema_version': self.schema_version, 'defaults_revision': self.defaults_revision,
                'theme': self.theme, 'ui_font_size': self.ui_font_size,
                'palette': copy.deepcopy(self.palette), 'fonts': copy.deepcopy(self.fonts)}

    def save(self, *, theme=None, ui_font_size=None):
        payload = self.to_dict()
        if theme is not None and theme not in THEMES:
            raise ValueError('invalid theme')
        if theme is not None and theme != self.theme:
            defaults = _read_current_defaults(self._common_path, self._shipped_path)
            payload['palette'] = copy.deepcopy(defaults[theme]['palette'])
            payload['theme'] = theme
        if ui_font_size is not None:
            payload['ui_font_size'] = ui_font_size
            payload['fonts']['ui_size'] = ui_font_size
        payload = _validated_payload(payload)
        _atomic_json(self._snapshot_path, payload)
        self.__init__(payload, self._snapshot_path, 'snapshot', self._common_path, self._shipped_path)
        return self

    def reset_to_common(self):
        defaults = _read_current_defaults(self._common_path, self._shipped_path)
        payload = copy.deepcopy(defaults[defaults['_default_theme']])
        _atomic_json(self._snapshot_path, payload)
        self.__init__(payload, self._snapshot_path, 'reset-from-common', self._common_path, self._shipped_path)
        return self


def load_theme_profile(app_root=None, *, common_defaults_path=None, shipped_defaults_path=None, config_path=None):
    """Read validated profile/defaults for theme constants, without creating or writing files."""
    if app_root is not None:
        root, common, shipped = _default_paths(app_root, common_defaults_path, shipped_defaults_path)
        snapshot = _snapshot_path(root, config_path)
        try:
            return _validated_payload(_load_json(snapshot))
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            pass
        try:
            defaults = _read_current_defaults(common, shipped)
            return copy.deepcopy(defaults[defaults['_default_theme']])
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return None
    try:
            app_root = Path(__file__).resolve().parents[2]
            return _validated_payload(_load_json(app_root / 'config' / 'appearance.json'))
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        try:
            app_root = Path(__file__).resolve().parents[2]
            _, common, shipped = _default_paths(app_root, common_defaults_path, shipped_defaults_path)
            defaults = _read_current_defaults(common, shipped)
            return copy.deepcopy(defaults[defaults['_default_theme']])
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return None
