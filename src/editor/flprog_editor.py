"""FLProg IDE: project editor, compilation and firmware workspace."""
from __future__ import annotations
import json
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import tkinter as tk
import warnings
from copy import deepcopy
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
from settings_store import load_settings, save_settings
from project_display import project_display_name
from build_service import BuildService, diagnostic
from editor_widgets import ACCENT, BG, FG, MUTED, PANEL, CodeTab
from editor_features import EditorFeatures
from board_manager import HardwareFeatures
from board_service import BoardService, CliError, split_fqbn, version_key
from deployment import (portable_defaults, sketch_path, path_values, save_path_settings,
                        resolve_path, flprog_path_values, FLPROG_DIRECTORIES,
                        PATH_FIELDS,
                        app_data_root, integration_directory, user_settings_path,
                        load_user_settings)
from flprog_transfer import (WorkspaceLease, acknowledge_transfer, cleanup_transfers, is_reparse,
                            tree_fingerprint, validate_transfer, remove_received_source,
                            confirmation_key, confirmed_legacy_fqbn)
from flprog_transfer import (validate_launch_request, LaunchRequestLock,
                            atomic_json_write)
from rt_hw_formatter import format_rt_hw_board_headers, has_formatted_rt_hw_board_headers
from upload_manager import UploadFeatures
from firmware_dialog import FirmwareManagerDialog
from port_service import upload_target
from editor_theme import (SURFACE, BORDER, ERROR, SELECT, NAVY, NAV_TEXT, NAV_MUTED, CYAN, SUCCESS,
                          FONT_UI, FONT_SMALL, FONT_STRONG, FONT_HEADING, FONT_TITLE, FONT_HERO,
                          FONT_LOG, CONTROL_GAP, configure_theme, center_dialog,
                          dialog_header, dialog_footer, dialog_body)
from appearance_profile import AppearanceProfile, THEMES
from localization import load_catalog, supported_locales, translate_text
from tk_localization import install_tk_translation
from board_info_dialog import BoardInfoDialog
from board_probe import (discover_devices, device_key, probe_esp, probe_stm32,
                         probe_avr, resolve_current_device, resolve_esptool_path,
                         discover_bootsel_targets, probe_bootsel, probe_sam)
from port_service import UploadPortLock
from project_archive import (ArchiveCancelled, create_project_archive, destination_signature,
                             project_archive_entries, project_archive_snapshot,
                             project_file_snapshot, project_zip_snapshot)
from window_layout import validate_window_layout
try:
    from cache_maintenance import inspect_cache, clear_cache, prune_cache
except ImportError:
    inspect_cache = clear_cache = prune_cache = None

ROOT = Path(__file__).resolve().parents[2]
APP_TITLE = 'FLProg IDE 0.18.11'
WINDOWS_APP_ID = 'FLProg.FLProgIDE'
CONFIG = user_settings_path(ROOT)
BOARDS = {"ESP32S · FLProg": "esp32:esp32:esp32s_dev_eis", "ESP32 Dev Module": "esp32:esp32:esp32",
          "ESP32-S3 Dev Module": "esp32:esp32:esp32s3", "ESP32-C3 Dev Module": "esp32:esp32:esp32c3"}
TEXT_EXTENSIONS = {".ino", ".h", ".hpp", ".c", ".cpp", ".s", ".txt", ".json", ".csv", ".md", ".yaml", ".properties", ".log"}

def duration(seconds):
    return "%02d:%05.2f" % (int(seconds // 60), seconds % 60)


def _local_message(language, russian, english):
    return russian if language == 'ru' else english


def _cache_size_values(details):
    caches = details.get('caches', {})
    return {name: int((caches.get(name) or {}).get('bytes', 0) or 0)
            for name in ('shared_inputs', 'compiler', 'exact_artifacts')}

def contained(path, parent):
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _path_values_changed(root, current, proposed):
    """Compare resolved paths so unchanged, unavailable development defaults remain untouched."""
    for key in set(PATH_FIELDS) | ({'flprog_root'} if 'flprog_root' in proposed else set()):
        if key not in proposed:
            continue
        before = resolve_path(root, current.get(key, ''))
        after = resolve_path(root, proposed.get(key, ''))
        if before != after:
            return True
    return False


def _save_dialog_paths_and_appearance(root, settings, current_paths, proposed_paths,
                                      appearance_profile, theme, ui_font_size):
    """Validate paths only when changed, then persist the requested appearance."""
    updated = (save_path_settings(root, settings, proposed_paths)
               if _path_values_changed(root, current_paths, proposed_paths) else {})
    appearance_profile.save(theme=theme, ui_font_size=ui_font_size)
    return updated


def _locale_source_map(*catalogs):
    """Map visible text back to its Russian source when the mapping is unique."""
    candidates = {}
    for catalog in catalogs:
        for source, translated in catalog.items():
            if not isinstance(source, str) or not source:
                continue
            candidates.setdefault(source, set()).add(source)
            if isinstance(translated, str) and translated:
                candidates.setdefault(translated, set()).add(source)
    return {shown: next(iter(sources)) for shown, sources in candidates.items()
            if len(sources) == 1}


_ARCHIVE_OMIT_ROOT_DIRS = {'build', '.build', 'cache', '.cache', 'caches', 'logs', '.logs'}
_project_archive_entries = project_archive_entries
_project_file_snapshot = project_file_snapshot
_project_archive_snapshot = project_archive_snapshot
_project_zip_snapshot = project_zip_snapshot


def acknowledged_board_fqbn(status, configured_fqbn, transfer):
    """Only acknowledge a board when the transfer resolved it."""
    if status != 'opened' or (transfer or {}).get('board_warning'):
        return ''
    return str(configured_fqbn or '')


class Studio(UploadFeatures, HardwareFeatures, EditorFeatures, tk.Tk):
    def command_groups(self):
        groups = super().command_groups()
        if self._esp32_core_unlocked:
            groups['Платы'].insert(1, ('Ядро Arduino ESP32…', '', self.show_esp32_core_dialog))
        return groups

    def _click_app_version(self, event=None):
        """Reveal core selection after five consecutive quick clicks in this window."""
        if self._esp32_core_unlocked:
            return
        now = time.monotonic()
        if now - self._esp32_core_last_click > 0.5:
            self._esp32_core_clicks = 0
        self._esp32_core_last_click = now
        self._esp32_core_clicks += 1
        if self._esp32_core_clicks < 5:
            return
        self._esp32_core_unlocked = True
        self.menu_bar.destroy()
        self.make_menus()
        self.menu_bar.pack_configure(before=self.toolbar)
        self.update_menu_states()

    def show_esp32_core_dialog(self):
        if not self._esp32_core_unlocked:
            return
        if not self.ensure_idle():
            return
        if self.hardware_dialog and self.hardware_dialog.winfo_exists():
            self.hardware_dialog.lift()
            return
        self.cancel_auto()
        from esp32_core_dialog import show_core_dialog
        show_core_dialog(self, self)

    def core_changed(self):
        # Board metadata depends on the project's selected core.
        self._board_catalog_cache = None
        self._board_catalog_key = None
        self._board_details_cache = {}
        self.set_status('Версия ядра ESP32 сохранена в проекте.')

    def __init__(self, config_path=CONFIG, startup=True, appearance_root=None):
        super().__init__()
        if os.name == 'nt':
            try:
                icon = str(ROOT / 'resources/FLProgIDE.ico')
                self.iconbitmap(default=icon)
                self.iconbitmap(icon)
            except tk.TclError as exc:
                warnings.warn('FLProg IDE window icon could not be loaded: ' + str(exc), RuntimeWarning)
        self.config_path = Path(config_path)
        self.language_config_path = self.config_path.with_name('language.json')
        self.config_data = self.load_config()
        self.work_root = Path(self.config_data.get('app_data_dir') or app_data_root(ROOT))
        self.language = self.config_data.get('language', 'ru')
        try:
            language_state = json.loads(self.language_config_path.read_text(encoding='utf-8'))
            if isinstance(language_state, dict):
                self.language = language_state.get('language', self.language)
        except (OSError, ValueError, TypeError):
            pass
        if self.language not in supported_locales():
            self.language = 'ru'
        self.config_data['language'] = self.language
        self._window_layout_saved = self.config_data.get('window_layout')
        self._window_layout_has_saved = isinstance(self._window_layout_saved, dict)
        self._window_layout_restore_job = None
        self._window_layout_apply_job = None
        self._window_layout_save_job = None
        self._window_layout_ready = False
        self._window_layout_restore_done = False
        self._window_layout_destroyed = False
        self._window_layout_apply_attempts = 0
        install_tk_translation(self.language)
        self.app_title = APP_TITLE
        self._esp32_core_unlocked = False
        self._esp32_core_clicks = 0
        self._esp32_core_last_click = float('-inf')
        default_config = self.config_path.resolve() == Path(CONFIG).resolve()
        profile_root = Path(appearance_root) if appearance_root else (self.work_root if default_config else self.config_path.parent)
        custom_snapshot = None if appearance_root or default_config else profile_root / 'appearance.json'
        self.appearance_profile = AppearanceProfile.initialize(profile_root, config_path=custom_snapshot,
            common_defaults_path=ROOT.parent / 'FLProg_Common/appearance/v1/defaults.json')
        self.board_labels = self.config_data.get('board_labels', {}).copy()
        self.hardware_busy = False
        self.hardware_dialog = None
        self.upload_dialog = None
        self.firmware_manager = None
        self.title(self.app_title)
        self.configure(bg=SURFACE)
        self.geometry("%dx%d+35+35" % (min(1460, self.winfo_screenwidth()-80), min(940, self.winfo_screenheight()-100)))
        self.minsize(1050, 680)
        self.docs, self.tree_paths, self.lib_paths = {}, {}, {}
        self.closed_tabs = []
        self.diagnostics, self.history = {}, {}
        self.project = self.main_file = None
        self.project_display = None
        self.last_export = None
        self.workspace_lease = None
        self.transfer_keep = 10
        self.busy = self.pending_save = False
        self._archive_job = None
        self._cache_clear_active = False
        self._close_after_background = False
        self.started = self.pending_action = self.auto_job = None
        self.memory = {}
        self.diagnostic_counts = {'error': 0, 'warning': 0}
        self.events = queue.Queue()
        self.service = BuildService(self.events, Path(self.config_data.get('logs_dir') or self.work_root / 'logs') / 'studio')
        self._cache_prune_job = self.after(1200, self._start_cache_prune)
        self.configure_styles()
        self.make_ui()
        self._bind_window_layout_events()
        self.bind_shortcuts()
        self._window_layout_restore_job = self.after_idle(self._restore_window_layout)
        self.protocol("WM_DELETE_WINDOW", self.close_app)
        self._window_group = None
        if os.name == 'nt':
            self.bind('<Map>', self._register_window_group, add='+')
        self.poll_job = self.after(80, self.poll)
        self.load_history()
        self.refresh_libraries()
        if startup:
            candidate = Path(self.config_data.get("last_file", ""))
            if candidate.is_file() and candidate.suffix.lower() == ".ino":
                self.set_project(candidate)
        self._lift_job = self.after(200, self.lift)

    def load_config(self):
        settings = {"arduino_cli": str(ROOT / "tools/arduino-cli/arduino-cli.exe"),
                    "cli_config": str(ROOT / "config/arduino-cli.yaml"), "fqbn": BOARDS["ESP32S · FLProg"],
                    "jobs": 0, "auto_build": False, "language": "ru",
                    "profile_cache_limit_mib": 1024, "total_cache_limit_mib": 0}
        if self.config_path == CONFIG:
            saved = load_user_settings(ROOT)
        else:
            saved = load_settings(self.config_path)
        settings.update(saved)
        settings.update(portable_defaults(ROOT, settings))
        self._settings_baseline = deepcopy(settings)
        return settings

    def persist(self):
        if self.main_file:
            self.config_data["last_file"] = str(self.main_file)
        try:
            save_settings(self.config_path, self.config_data, baseline=self._settings_baseline)
            # Store this window's view, so future writes merge only local changes.
            self._settings_baseline = deepcopy(self.config_data)
            return True
        except OSError as exc:
            self.append_output("Не удалось сохранить настройки: %s\n" % exc, "error")
            return False

    def _bind_window_layout_events(self):
        self.bind('<Configure>', self._window_layout_configured, add='+')
        self.bind('<Map>', self._window_layout_mapped, add='+')
        self.bind('<Destroy>', self._window_layout_destroyed_event, add='+')
        self.outer.bind('<Configure>', self._window_layout_configured, add='+')
        self.workarea.bind('<Configure>', self._window_layout_configured, add='+')
        for pane in (self.outer, self.workarea):
            pane.bind('<ButtonRelease-1>', self._window_layout_sash_released, add='+')

    def _restore_window_layout(self):
        self._window_layout_restore_job = None
        if self._window_layout_destroyed or not self.winfo_exists():
            return
        self.update_idletasks()
        screen_width, screen_height = self.winfo_screenwidth(), self.winfo_screenheight()
        saved = self._window_layout_saved if self._window_layout_has_saved else {
            'window_width': min(1460, screen_width - 80),
            'window_height': min(940, screen_height - 100),
            'sidebar_width': 210, 'output_height': 250,
            'sidebar_visible': True, 'output_visible': True,
        }
        layout = validate_window_layout(saved, screen_width, screen_height)
        width = layout.get('window_width', min(1460, screen_width - 80))
        height = layout.get('window_height', min(940, screen_height - 100))
        width = max(1050, int(width))
        height = max(680, int(height))
        self.geometry('%dx%d+35+35' % (width, height))
        self.sidebar_width = int(layout.get('sidebar_width', 210))
        self.output_height = int(layout.get('output_height', 250))
        sidebar_visible = layout.get('sidebar_visible', True)
        if not sidebar_visible and str(self.sidebar_widget) in tuple(map(str, self.outer.panes())):
            self.outer.forget(self.sidebar_widget)
        if not layout.get('output_visible', True) and str(self.output_area) in tuple(map(str, self.workarea.panes())):
            self.workarea.forget(self.output_area)
        self._window_layout_restore_done = True
        if self.winfo_ismapped():
            self._schedule_window_layout_sash_apply()

    def _window_layout_mapped(self, event=None):
        if (event is not None and event.widget is self and self._window_layout_restore_done
                and not self._window_layout_destroyed):
            self._window_layout_apply_attempts = 0
            self._schedule_window_layout_sash_apply()

    def _window_layout_destroyed_event(self, event):
        if event.widget is not self:
            return
        self._window_layout_destroyed = True
        for name in ('_window_layout_restore_job', '_window_layout_apply_job', '_window_layout_save_job'):
            job = getattr(self, name, None)
            if job is not None:
                try:
                    self.after_cancel(job)
                except tk.TclError:
                    pass
                setattr(self, name, None)

    def _schedule_window_layout_sash_apply(self, delay=None):
        if self._window_layout_destroyed or not self._window_layout_restore_done:
            return
        if self._window_layout_apply_job is not None:
            try:
                self.after_cancel(self._window_layout_apply_job)
            except tk.TclError:
                pass
        if delay is None:
            self._window_layout_apply_job = self.after_idle(self._apply_window_layout_sashes)
        else:
            self._window_layout_apply_job = self.after(delay, self._apply_window_layout_sashes)

    def _apply_window_layout_sashes(self):
        self._window_layout_apply_job = None
        if self._window_layout_destroyed or not self.winfo_exists():
            return
        self.update_idletasks()
        if not self.winfo_ismapped():
            return
        if self.outer.winfo_width() <= 1 or self.workarea.winfo_height() <= 1:
            self._window_layout_apply_attempts += 1
            if self._window_layout_apply_attempts < 4:
                self._schedule_window_layout_sash_apply(100)
            return
        try:
            panes = tuple(map(str, self.outer.panes()))
            if str(self.sidebar_widget) in panes:
                usable = max(170, self.outer.winfo_width() - 650 - int(self.outer.cget('sashwidth')))
                self.outer.sash_place(0, min(max(170, self.sidebar_width), usable), 0)
            panes = tuple(map(str, self.workarea.panes()))
            if str(self.output_area) in panes:
                usable = max(80, self.workarea.winfo_height() - 200 - int(self.workarea.cget('sashwidth')))
                output_height = min(max(80, self.output_height), usable)
                sash_width = int(self.workarea.cget('sashwidth'))
                self.workarea.sash_place(0, 0, max(200, self.workarea.winfo_height() - output_height - sash_width))
            self.update_idletasks()
            self._window_layout_ready = True
            self._window_layout_apply_attempts = 0
            self._schedule_window_layout_save()
        except tk.TclError:
            self._window_layout_apply_attempts += 1
            if self._window_layout_apply_attempts < 4:
                self._schedule_window_layout_sash_apply(100)

    def _window_layout_configured(self, _event=None):
        if self._window_layout_ready:
            self._schedule_window_layout_save()

    def _window_layout_sash_released(self, _event=None):
        if self._window_layout_ready:
            self._schedule_window_layout_save()

    def _capture_window_layout(self):
        if not self._window_layout_ready or not self.winfo_ismapped():
            return None
        self.update_idletasks()
        if self.winfo_width() <= 1 or self.winfo_height() <= 1:
            return None
        sidebar_visible = str(self.sidebar_widget) in tuple(map(str, self.outer.panes()))
        output_visible = str(self.output_area) in tuple(map(str, self.workarea.panes()))
        if sidebar_visible:
            try:
                self.sidebar_width = max(170, self.sidebar_widget.winfo_width())
            except tk.TclError:
                pass
        if output_visible:
            try:
                self.output_height = max(80, self.output_area.winfo_height())
            except tk.TclError:
                pass
        return validate_window_layout({
            'window_width': self.winfo_width(), 'window_height': self.winfo_height(),
            'sidebar_width': getattr(self, 'sidebar_width', 210),
            'output_height': getattr(self, 'output_height', 250),
            'sidebar_visible': sidebar_visible, 'output_visible': output_visible,
        }, self.winfo_screenwidth(), self.winfo_screenheight())

    def _schedule_window_layout_save(self):
        if self._window_layout_destroyed or not self._window_layout_ready:
            return
        if self._window_layout_save_job is not None:
            try:
                self.after_cancel(self._window_layout_save_job)
            except tk.TclError:
                pass
        self._window_layout_save_job = self.after(700, self._save_window_layout)

    def _save_window_layout(self):
        self._window_layout_save_job = None
        if self._window_layout_destroyed:
            return
        layout = self._capture_window_layout()
        if layout is not None and layout != self.config_data.get('window_layout'):
            self.config_data['window_layout'] = layout
            self.persist()

    def _prune_cache_best_effort(self):
        if prune_cache is None:
            return
        try:
            prune_cache(self.work_root,
                        profile_limit_mib=self.config_data.get('profile_cache_limit_mib', 1024),
                        total_cache_limit_mib=self.config_data.get('total_cache_limit_mib', 0))
        except Exception:
            pass

    def _start_cache_prune(self):
        self._cache_prune_job = None
        threading.Thread(target=self._prune_cache_best_effort,
                         name='cache-maintenance', daemon=True).start()

    @staticmethod
    def _format_cache_size(size):
        size = max(0, int(size or 0))
        if size < 1024 * 1024:
            return '%.1f KiB' % (size / 1024)
        if size < 1024 * 1024 * 1024:
            return '%.1f MiB' % (size / (1024 * 1024))
        return '%.2f GiB' % (size / (1024 * 1024 * 1024))

    def configure_styles(self):
        self.style = configure_theme(self)
        for name in ('Compact.TButton', 'Compact.Quiet.TButton', 'Compact.Accent.TButton'):
            self.style.configure(name, padding=(8, 3), font=FONT_UI)
        self.style.configure('Compact.Side.TNotebook.Tab', padding=(8, 4), font=FONT_UI)
        self.style.configure('Compact.TNotebook.Tab', padding=(8, 3), font=FONT_UI)
        self.style.configure('Compact.Treeview', rowheight=24, indent=12, font=FONT_UI)

    def label(self, parent, text="", **kw):
        kw.setdefault('font', FONT_UI)
        kw.setdefault('fg', FG)
        return tk.Label(parent, text=text, bg=parent.cget("bg"), **kw)

    def make_ui(self):
        self.make_menus()
        toolbar = tk.Frame(self, bg=PANEL, pady=4, padx=8)
        self.toolbar = toolbar
        self.action_toolbar = toolbar
        toolbar.pack(fill="x")
        self.open_btn = self.new_btn = self.save_btn = self.settings_btn = None
        self.build_btn = ttk.Button(toolbar, text="Компиляция · F7", style="Compact.Accent.TButton", command=self.start_build)
        self.build_btn.pack(side="left", padx=(0, 6))
        self.upload_btn = ttk.Button(toolbar, text="Компиляция + загрузка · F8", style="Compact.TButton", command=self.start_upload)
        self.upload_btn.pack(side="left", padx=(0, 6))
        self.cancel_btn = ttk.Button(toolbar, text="Прервать", style="Compact.Quiet.TButton", command=self.cancel_build, state="disabled")
        self.cancel_btn.pack(side="left", padx=(0, 8))
        self.board_var = tk.StringVar(value=self.board_name())
        self.board_box = ttk.Button(toolbar, textvariable=self.board_var, width=22, style="Compact.TButton", command=self.boards_dialog)
        self.board_box.pack(side="right", padx=(8, 0))
        self.outer = tk.PanedWindow(self, orient="horizontal", bg=SURFACE, sashwidth=10, bd=0)
        self.outer.pack(fill="both", expand=True, padx=6, pady=0)
        side = tk.Frame(self.outer, bg=PANEL)
        self.sidebar_widget = side
        self.outer.add(side, width=210, minsize=170)
        title = tk.Frame(side, bg=PANEL, padx=10, pady=4)
        title.pack(fill="x")
        self.label(title, "Файлы", font=FONT_STRONG).pack(side="left")
        ttk.Button(title, text="↻", style="Compact.Quiet.TButton", width=2, command=self.refresh_trees).pack(side="right")
        foot = tk.Frame(side, bg=SURFACE, padx=10, pady=8)
        self.sidebar_footer = foot
        foot.pack(side="bottom", fill="x")
        self.cli_heading = self.label(foot, APP_TITLE, font=FONT_STRONG)
        self.cli_heading.pack(anchor="w")
        self.cli_heading.bind('<Button-1>', self._click_app_version)
        self.side_info = self.label(foot, "", justify="left", font=FONT_SMALL)
        self.side_info.configure(fg=MUTED)
        self.side_info.pack(anchor="w", pady=(5, 0))
        self.update_side_info()
        sidebar = ttk.Notebook(side, style="Compact.Side.TNotebook")
        sidebar.pack(fill="both", expand=True)
        project_frame, library_frame = ttk.Frame(sidebar), ttk.Frame(sidebar)
        sidebar.add(project_frame, text="Проект")
        sidebar.add(library_frame, text="Библиотеки")
        self.project_tree = self.make_tree(project_frame, style="Compact.Treeview")
        self.library_tree = self.make_tree(library_frame, style="Compact.Treeview")
        self.library_tree._translate_tree_labels = True
        for event in ("<Double-1>", "<Return>"):
            self.project_tree.bind(event, lambda e: self.open_tree(self.project_tree, self.tree_paths, False))
            self.library_tree.bind(event, lambda e: self.open_tree(self.library_tree, self.lib_paths, True))
        self.library_tree.bind("<<TreeviewOpen>>", self.expand_library)
        self.workarea = tk.PanedWindow(self.outer, orient="vertical", bg=SURFACE, sashwidth=8, bd=0)
        self.outer.add(self.workarea, minsize=650, stretch="always")
        editor_area = tk.Frame(self.workarea, bg=BG)
        self.workarea.add(editor_area, minsize=200, stretch="always")
        breadcrumb = tk.Frame(editor_area, bg=BG, padx=8, pady=2)
        breadcrumb.pack(fill="x")
        self.breadcrumb = self.label(breadcrumb, "РАБОЧАЯ ОБЛАСТЬ", font=FONT_SMALL)
        self.breadcrumb.configure(fg=MUTED)
        self.breadcrumb.pack(side="left")
        ttk.Button(breadcrumb, text="Закрыть вкладку ×", style="Compact.Quiet.TButton", command=self.close_tab).pack(side="right")
        self.make_find_bar(editor_area)
        self.tabs = ttk.Notebook(editor_area, style="Compact.TNotebook")
        self.tabs.pack(fill="both", expand=True)
        self.tabs.bind("<<NotebookTabChanged>>", self.tab_changed)
        self.tabs.bind("<Button-3>", self.tab_menu)
        self.welcome = tk.Frame(self.tabs, bg=BG)
        self.tabs.add(self.welcome, text="Начало работы")
        inner = tk.Frame(self.welcome, bg=BG, padx=28, pady=24)
        inner.pack(expand=True)
        self.label(inner, "От схемы к прошивке", font=FONT_HEADING).pack(anchor="w")
        self.label(inner, "Код FLProg, библиотеки и платы Arduino — в одной рабочей области.", font=FONT_UI, pady=15).pack(anchor="w")
        ttk.Button(inner, text="Открыть скетч .ino", style="Accent.TButton", command=self.open_project).pack(anchor="w", pady=12)
        self.label(inner, "Ctrl+O  открыть    ·    Ctrl+S  сохранить    ·    F7  собрать", font=FONT_UI).pack(anchor="w", pady=12)
        output_area = tk.Frame(self.workarea, bg=BG)
        self.output_area = output_area
        self.workarea.add(output_area, height=250, minsize=80, stretch="never")
        build_header = tk.Frame(output_area, bg=PANEL, padx=8, pady=2)
        build_header.pack(fill="x")
        self.build_status = self.label(build_header, "●  Готов к сборке", font=FONT_STRONG)
        self.build_status.configure(fg=SUCCESS)
        self.build_status.pack(side="left")
        self.memory_label = self.label(build_header, "", font=FONT_SMALL)
        self.memory_label.configure(fg=MUTED)
        self.memory_label.pack(side="left", padx=20)
        self.timer_label = self.label(build_header, "Время  —", font=FONT_STRONG)
        self.timer_label.pack(side="right")
        self.progress = ttk.Progressbar(output_area, mode="determinate", maximum=100)
        self.progress.pack(fill="x")
        self.output_tabs = ttk.Notebook(output_area, style="Compact.TNotebook")
        self.output_tabs.pack(fill="both", expand=True)
        out_frame, issues_frame, history_frame = [ttk.Frame(self.output_tabs) for _ in range(3)]
        for frame, text in ((out_frame, "Вывод сборки"), (issues_frame, "Проблемы · 0"), (history_frame, "История")):
            self.output_tabs.add(frame, text=text)
        self.output = tk.Text(out_frame, bg=BG, fg=MUTED, font=FONT_LOG, state="disabled", wrap="word",
                              bd=0, padx=8, pady=4, height=4, selectbackground=SELECT, selectforeground=FG, highlightthickness=0)
        self.output._translate_output_text = True
        scroll = ttk.Scrollbar(out_frame, command=self.output.yview)
        scroll.pack(side="right", fill="y")
        self.output.pack(fill="both", expand=True)
        self.output.configure(yscrollcommand=scroll.set)
        self.output.bind('<Button-1>', self.open_output_diagnostic, add='+')
        for tag, color in (("accent", ACCENT), ("error", ERROR), ("muted", MUTED)):
            self.output.tag_configure(tag, foreground=color)
        self.issues = self.make_tree(issues_frame, columns=("place", "message"), show="headings")
        self.issues._translate_tree_value_column = 1
        self.issues.heading("place", text="Файл : строка")
        self.issues.heading("message", text="Сообщение — щелчок откроет строку")
        self.issues.column("place", width=200, stretch=False)
        self.issues.column("message", width=650)
        self.issues.bind("<Button-1>", self.open_diagnostic, add='+')
        self.issues.bind("<Return>", self.open_diagnostic)
        self.history_tree = self.make_tree(history_frame, columns=("when", "project", "kind", "duration", "result"), show="headings")
        for col, title, width in (("when", "Начало", 150), ("project", "Проект", 230), ("kind", "Действие", 130),
                                  ("duration", "Время", 130), ("result", "Результат", 110)):
            self.history_tree.heading(col, text=title)
            self.history_tree.column(col, width=width, minwidth=75)
        self.history_tree.bind("<Double-1>", self.open_history)
        self.append_output("Среда работы с прошивками FLProg  •  Arduino\n", "accent")
        self.append_output("F7 — компиляция  |  F8 — компиляция + загрузка  |  Ctrl+S — сохранить\n", "muted")
        self.append_output("Повторные сборки используют постоянный кэш FLProg IDE.\n", "muted")
        status = tk.Frame(self, bg=SURFACE, padx=8, pady=2)
        status.pack(side="bottom", fill="x", before=self.outer)
        self.status_text = self.label(status, "Готов", font=FONT_SMALL)
        self.status_text.pack(side="left")
        self.project_name = self.label(status, "", font=FONT_SMALL, fg=MUTED)
        self.project_name.pack(side="right", padx=(8, 0))
        self.caret_text = self.label(status, "UTF-8    ·    C++", font=FONT_SMALL)
        self.caret_text.pack(side="right")

    def make_tree(self, parent, **kwargs):
        kwargs.setdefault("show", "tree")
        tree = ttk.Treeview(parent, selectmode="browse", **kwargs)
        scroll = ttk.Scrollbar(parent, command=tree.yview)
        scroll.pack(side="right", fill="y")
        tree.pack(fill="both", expand=True)
        tree.configure(yscrollcommand=scroll.set)
        return tree


    def board_name(self):
        try:
            base, options = split_fqbn(self.config_data['fqbn'])
        except ValueError:
            return 'Выбрать плату…'
        name = self.board_labels.get(base) or next((name for name, fqbn in BOARDS.items() if fqbn == base), base)
        return name

    def update_side_info(self):
        jobs = int(self.config_data.get("jobs", 0))
        threads = str(jobs) if jobs else translate_text("авто (ОЗУ и CPU)", self.language)
        auto = ("enabled" if self.config_data.get("auto_build") else "disabled") if self.language == 'en' else (
            "включена" if self.config_data.get("auto_build") else "выключена")
        template = translate_text("Потоки: %s\nАвтосборка: %s\nПостоянный кэш включён", self.language)
        text = template % (threads, auto)
        self.side_info.configure(text=text)

    def active_doc(self):
        return self.docs.get(self.tabs.select())

    def set_status(self, text):
        self.status_text.configure(text=text)

    def apply_live_language(self, locale):
        """Relabel the current window while leaving editor documents in place."""
        previous = self.language
        if locale == previous:
            return
        reverse = _locale_source_map(load_catalog(previous), load_catalog(locale))

        self.language = locale
        self.config_data['language'] = locale
        install_tk_translation(locale)
        self.app_title = APP_TITLE

        # Menu entries are generated from source strings, so rebuilding this small
        # frame gives every command its correct label without touching open tabs.
        if getattr(self, 'menu_bar', None) and self.menu_bar.winfo_exists():
            self.menu_bar.destroy()
        self.make_menus()
        if getattr(self, 'toolbar', None) and self.toolbar.winfo_exists():
            self.menu_bar.pack_configure(before=self.toolbar)

        def descendants(parent):
            for child in parent.winfo_children():
                yield child
                yield from descendants(child)

        widgets = [self, *descendants(self)]
        for widget in widgets:
            if isinstance(widget, tk.Text):
                continue  # Preserve source code and historical build output.
            if isinstance(widget, ttk.Notebook):
                for tab_id in widget.tabs():
                    current = widget.tab(tab_id, 'text')
                    source = reverse.get(current)
                    if source:
                        widget.tab(tab_id, text=source)
            if isinstance(widget, ttk.Treeview):
                for column in widget['columns']:
                    current = widget.heading(column, 'text')
                    source = reverse.get(current)
                    if source:
                        widget.heading(column, text=source)
            try:
                current = widget.cget('text')
            except (tk.TclError, TypeError):
                continue
            source = reverse.get(current)
            if source:
                try:
                    widget.configure(text=source)
                except tk.TclError:
                    pass

        self.board_var.set(translate_text(self.board_name(), locale))
        self.update_side_info()
        self.update_menu_states()
        title = (self.project_display + ' — ' if self.project else '') + self.app_title
        self.title(title)

    def ensure_idle(self):
        if self.upload_dialog and self.upload_dialog.winfo_exists():
            self.set_status('Завершите выбор порта или закройте окно прошивки')
            return False
        if self.hardware_busy:
            self.set_status('Дождитесь завершения операции с платами и пакетами')
            return False
        if self.busy:
            self.set_status("Дождитесь завершения сборки или прошивки для смены проекта или настроек")
            return False
        if self.service.running:
            self.set_status('Дождитесь завершения текущей операции')
            return False
        return True

    def open_project(self):
        if not self.ensure_idle():
            return
        path = filedialog.askopenfilename(parent=self, title="Открыть проект FLProg IDE", initialdir=str(self.project or self.work_root / "projects"),
                                         filetypes=[("Arduino sketch", "*.ino"), ("Все файлы", "*.*")])
        if path:
            self.set_project(Path(path))

    def set_project(self, path):
        path = Path(path).resolve()
        if path.suffix.lower() != ".ino":
            return bool(self.open_doc(path))
        if not self.ensure_idle():
            return False
        primary = path.parent / (path.parent.name + ".ino")
        if not primary.is_file():
            message = translate_text("В папке должен быть основной скетч с тем же именем, что и папка:\n", self.language)
            messagebox.showerror("Arduino проект", message + str(primary), parent=self)
            return False
        switching = self.project != path.parent
        lease = None
        if switching:
            if not self.confirm_documents():
                return False
            try:
                lease = WorkspaceLease(self.work_root, path.parent)
            except (OSError, ValueError) as exc:
                messagebox.showerror('Открытие проекта', str(exc), parent=self)
                return False
        # Open and validate the requested source before discarding any tabs.
        doc = self.open_doc(path, project_context=path.parent)
        if not doc:
            if lease:
                lease.close()
            return False
        if switching:
            for tab_id, old_doc in list(self.docs.items()):
                if old_doc is doc:
                    continue
                self.tabs.forget(tab_id)
                old_doc.destroy()
                self.docs.pop(tab_id, None)
            self.cancel_auto()
            if self.workspace_lease:
                self.workspace_lease.close()
            self.workspace_lease = lease
        self.project, self.main_file = path.parent, primary
        if switching:
            self._unresolved_board_warning = None
            self._pending_legacy_confirmation = None
            self._legacy_defaults_warning = None
        try:
            self.project_display = project_display_name(self.work_root, self.project)
        except OSError as exc:
            self.project_display = self.project.name
            self.append_output(str(exc) + '\n', 'error')
        self.load_project_board()
        self.project_name.configure(text=self.project_display)
        self.title(self.project_display + " — " + self.app_title)
        self.refresh_project()
        self.persist()
        self.set_status("Проект: " + self.project_display + " — " + str(self.project))
        return True

    def new_project(self):
        if not self.ensure_idle():
            return
        name = simpledialog.askstring("Новый проект", "Имя проекта (латинские буквы, цифры и _):", parent=self)
        if name is None:
            return
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,62}", name):
            messagebox.showerror("Имя проекта", "Начните с латинской буквы. Допустимы буквы, цифры и подчёркивание.", parent=self)
            return
        folder = filedialog.askdirectory(parent=self, title="Папка для нового проекта", initialdir=str(self.work_root / "projects"))
        if not folder:
            return
        project = Path(folder) / name
        try:
            project.mkdir(exist_ok=False)
            path = project / (name + ".ino")
            path.write_text("#include <Arduino.h>\n\nvoid setup() {\n    Serial.begin(115200);\n}\n\nvoid loop() {\n    delay(1000);\n}\n", encoding="utf-8")
        except OSError as exc:
            messagebox.showerror("Новый проект", str(exc), parent=self)
            return
        self.set_project(path)

    def open_doc(self, path, readonly=False, project_context=None):
        path = Path(path).resolve()
        for doc in self.docs.values():
            if doc.path == path:
                self.tabs.select(doc)
                return doc
        try:
            raw = path.read_bytes()
            if b"\x00" in raw or len(raw) > 4_000_000:
                raise ValueError("Поддерживаются текстовые файлы размером до 4 МБ.")
            source = raw.decode("utf-8-sig").replace("\r\n", "\n")
            containing_project = project_context if project_context is not None else self.project
            readonly = readonly or not (containing_project and contained(path, containing_project))
            doc = CodeTab(self.tabs, path, source, self.doc_changed, self.cursor_changed, readonly)
            doc.disk_bytes, doc.bom = raw, raw.startswith(b"\xef\xbb\xbf")
            doc.newline_style = "\r\n" if b"\r\n" in raw else "\n"
        except (OSError, UnicodeError, ValueError) as exc:
            messagebox.showerror("Не удалось открыть файл", str(exc), parent=self)
            return False
        if str(self.welcome) in self.tabs.tabs():
            self.tabs.forget(self.welcome)
        self.docs[str(doc)] = doc
        self.install_shortcuts(doc)
        self.tabs.add(doc, text=self.tab_title(doc))
        self.tabs.select(doc)
        doc.text.focus_set()
        return doc

    def tab_title(self, doc):
        return ("● " if doc.dirty else "") + doc.path.name + ("  [чтение]" if doc.readonly else "")

    def doc_changed(self, doc):
        if str(doc) in self.docs:
            self.tabs.tab(doc, text=self.tab_title(doc))
            if doc is self.active_doc() and self.find_var.get():
                self.highlight_matches()

    def cursor_changed(self, doc):
        if hasattr(self, "caret_text") and doc is self.active_doc():
            row, col = doc.text.index("insert").split(".")
            self.caret_text.configure(text="Стр %s, стл %d    ·    UTF-8    ·    %s" % (row, int(col)+1, "Только чтение" if doc.readonly else "C++"))

    def tab_changed(self, _event=None):
        doc = self.active_doc()
        for other in self.docs.values():
            if other is not doc:
                other.close_completion()
        if doc:
            path = doc.path.relative_to(self.project) if self.project and contained(doc.path, self.project) else doc.path
            self.breadcrumb.configure(text=str(path).replace("\\", "  /  "))
            self.cursor_changed(doc)
            self.highlight_matches()

    def tab_menu(self, event):
        try:
            index = self.tabs.index("@%d,%d" % (event.x, event.y))
        except tk.TclError:
            return
        self.tabs.select(index)
        menu = tk.Menu(self, tearoff=False)
        menu.add_command(label="Закрыть вкладку    Ctrl+W", command=self.close_tab)
        menu.add_command(label="Сохранить    Ctrl+S", command=self.save_current)
        menu.tk_popup(event.x_root, event.y_root)

    def save_doc(self, doc):
        if not doc.dirty or doc.readonly:
            return True
        temporary = None
        try:
            disk_before = doc.path.read_bytes() if doc.path.exists() else None
            if disk_before != doc.disk_bytes:
                message = translate_text(
                    "Файл изменился в FLProg или другом редакторе.\nЗаменить его версией из этой вкладки?\n\n", self.language)
                if not messagebox.askyesno("Файл изменён снаружи", message + str(doc.path), parent=self):
                    return False
            data = doc.content().replace("\n", doc.newline_style).encode("utf-8-sig" if doc.bom else "utf-8")
            doc.path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(prefix='.' + doc.path.name + '.',
                                             suffix='.tmp', dir=str(doc.path.parent),
                                             delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            disk_now = doc.path.read_bytes() if doc.path.exists() else None
            if disk_now != disk_before:
                raise OSError('Файл изменился во время сохранения; исходная версия оставлена без изменений.')
            os.replace(str(temporary), str(doc.path))
            temporary = None
            doc.disk_bytes = data
            doc.mark_saved()
            return True
        except OSError as exc:
            messagebox.showerror("Сохранение", str(exc), parent=self)
            return False
        finally:
            if temporary:
                try:
                    temporary.unlink()
                except OSError:
                    pass

    def save_current(self):
        doc = self.active_doc()
        if not doc or doc.readonly:
            return
        if self.busy:
            self.pending_save = True
            if self.config_data.get("auto_build") and not getattr(self, '_cancelled', False):
                self.pending_action = "build"
            self.set_status("Сохранение поставлено в очередь после текущей сборки")
        elif self.save_doc(doc):
            self.set_status("Сохранено: " + doc.path.name)
            self.schedule_auto()

    def save_all(self):
        return all(self.save_doc(doc) for doc in list(self.docs.values()))

    def save_all_action(self):
        if self.busy:
            self.pending_save = True
            if self.config_data.get("auto_build") and not getattr(self, '_cancelled', False):
                self.pending_action = "build"
            self.set_status("Сохранение поставлено в очередь после текущей сборки")
        elif self.save_all():
            self.set_status("Все файлы сохранены")
            self.schedule_auto()

    def confirm_documents(self, docs=None):
        dirty = [doc for doc in (list(self.docs.values()) if docs is None else docs) if doc.dirty]
        if not dirty:
            return True
        message = translate_text("Сохранить изменения?\n\n", self.language)
        decision = messagebox.askyesnocancel("Несохранённые изменения",
                                             message + "\n".join(doc.path.name for doc in dirty), parent=self)
        if decision is None:
            return False
        if decision:
            if self.busy:
                self.set_status("Для сохранения и закрытия дождитесь завершения сборки")
                return False
            return all(self.save_doc(doc) for doc in dirty)
        return True

    def close_tab(self):
        doc = self.active_doc()
        if not doc or not self.confirm_documents([doc]):
            return
        self.closed_tabs.append((doc.path, doc.readonly, doc.text.index('insert')))
        self.closed_tabs = self.closed_tabs[-20:]
        self.tabs.forget(doc)
        self.docs.pop(str(doc))
        doc.destroy()
        if not self.docs:
            self.tabs.add(self.welcome, text="Начало работы")
            self.breadcrumb.configure(text="РАБОЧАЯ ОБЛАСТЬ")

    def refresh_project(self):
        self.project_tree.delete(*self.project_tree.get_children())
        self.tree_paths.clear()
        if self.project:
            root = self.project_tree.insert("", "end", text=self.project_display, open=True)
            self.tree_paths[root] = self.project
            self.populate_tree(self.project_tree, root, self.project, self.tree_paths)

    def populate_tree(self, tree, parent, folder, mapping, depth=0, lazy=False):
        if depth > 6:
            return
        try:
            children = sorted(folder.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        except OSError:
            return
        for path in children:
            if path.name.startswith(".") or path.is_symlink() or path.name in {"build", "node_modules", "__pycache__"}:
                continue
            if path.is_dir():
                item = tree.insert(parent, "end", text=path.name, open=not lazy and depth == 0)
                mapping[item] = path
                if lazy:
                    tree.insert(item, "end", text="…")
                else:
                    self.populate_tree(tree, item, path, mapping, depth+1)
            elif path.suffix.lower() in TEXT_EXTENSIONS:
                item = tree.insert(parent, "end", text=("◇  " if path.suffix.lower() == ".ino" else "   ") + path.name)
                mapping[item] = path

    def refresh_libraries(self):
        self.library_tree.delete(*self.library_tree.get_children())
        self.lib_paths.clear()
        roots = [Path(p) for p in self.config_data.get('library_roots', [str(ROOT / 'libraries')])]
        for index, folder in enumerate(roots):
            if len(roots) == 1:
                self.populate_tree(self.library_tree, '', folder, self.lib_paths, lazy=True)
            elif folder.is_dir():
                label = 'Библиотеки FLProg и RT_HW' if index == 0 else 'Библиотеки Arduino IDE'
                item = self.library_tree.insert('', 'end', text=label, open=index == 0, _translate_text=True)
                self.lib_paths[item] = folder
                self.populate_tree(self.library_tree, item, folder, self.lib_paths, lazy=True)

    def refresh_trees(self):
        self.refresh_project()
        self.refresh_libraries()

    def expand_library(self, _event=None):
        item = self.library_tree.focus()
        path = self.lib_paths.get(item)
        children = self.library_tree.get_children(item)
        if path and children and children[0] not in self.lib_paths:
            self.library_tree.delete(*children)
            self.populate_tree(self.library_tree, item, path, self.lib_paths, lazy=True)

    def open_tree(self, tree, mapping, readonly):
        selection = tree.selection()
        path = mapping.get(selection[0]) if selection else None
        if path and path.is_file():
            self.open_doc(path, readonly)





    def goto_line(self):
        doc = self.active_doc()
        if doc:
            line = simpledialog.askinteger("Перейти к строке", "Номер строки:", parent=self, minvalue=1)
            if line:
                doc.navigate("%d.0" % line)

    def cancel_auto(self):
        if self.auto_job:
            self.after_cancel(self.auto_job)
            self.auto_job = None

    def schedule_auto(self):
        self.cancel_auto()
        if self.config_data.get("auto_build") and self.project and not getattr(self, '_unresolved_board_warning', None):
            self.auto_job = self.after(1000, self.start_build)

    def legacy_board_service(self, fqbn):
        """Validate a confirmation against the project's selected core."""
        config = self.config_data['cli_config']
        cli = self.config_data['arduino_cli']
        if fqbn.startswith('esp32:esp32:'):
            from project_core_settings import load_project_core
            from esp32_core import esp32_core_config
            version = load_project_core(getattr(self, 'project', None))
            config = esp32_core_config(config, version, cli=cli, fqbn=fqbn)
        return BoardService(cli, config, self.service.log_dir)

    def legacy_identity_for_core(self, identity, fqbn):
        """Keep approvals scoped to the core used for this explicit selection."""
        if identity and fqbn.startswith('esp32:esp32:'):
            from project_core_settings import load_project_core
            return dict(identity, core_version=load_project_core(getattr(self, 'project', None)))
        return identity

    def apply_board_profile(self, fqbn, name):
        apply_profile = getattr(super(), 'apply_board_profile', None)
        if not callable(apply_profile):
            raise RuntimeError('Применение профиля платы недоступно.')
        identity = self.__dict__.get('_pending_legacy_confirmation')
        valid = None
        if identity:
            try:
                source_base = split_fqbn(identity['source_fqbn'])[0]
                selected_base = split_fqbn(fqbn)[0]
            except (ValueError, KeyError):
                source_base = selected_base = None
            if source_base == selected_base:
                try:
                    identity = self.legacy_identity_for_core(identity, fqbn)
                    service = self.legacy_board_service(fqbn)
                    valid = confirmed_legacy_fqbn(identity, {confirmation_key(identity): fqbn}, service)
                except (OSError, ValueError, KeyError, CliError):
                    valid = None
                if not valid:
                    self.set_status('Параметры платы не подтверждены. Проверьте установленное ядро в менеджере плат.')
                    return False
        result = apply_profile(fqbn, name)
        if result is not False:
            if identity and valid:
                key = confirmation_key(identity)
                if valid:
                    approvals = self.config_data.setdefault('legacy_board_approvals', {})
                    previous = approvals.get(key)
                    approvals[key] = valid
                    if self.persist() is False:
                        if previous is None:
                            approvals.pop(key, None)
                        else:
                            approvals[key] = previous
                        return False
            self._pending_legacy_confirmation = None
            self._legacy_defaults_warning = None
            self._unresolved_board_warning = None
        return result

    def warn_unmatched_board(self, warning):
        self._unresolved_board_warning = str(warning)[:1000]
        self.cancel_auto()
        self.append_output('Плата Classic не определена: ' + self._unresolved_board_warning + '\n', 'error')
        self.set_status('Выберите плату в менеджере плат перед сборкой.')
        if messagebox.askyesno('Плата Classic', self._unresolved_board_warning +
                '\n\nПлата не выбрана. Открыть менеджер плат?', parent=self):
            self.boards_dialog()

    def warn_board_defaults(self, warning):
        identity = self.__dict__.get('_pending_legacy_confirmation') or {}
        keys = ', '.join(identity.get('skipped_keys', []))
        self._legacy_defaults_warning = str(warning)[:1000]
        if keys and keys not in self._legacy_defaults_warning:
            self._legacy_defaults_warning += ' Параметры Classic: ' + keys + '.'
        self.append_output('Предупреждение: ' + self._legacy_defaults_warning + '\n', 'muted')
        self.set_status('Сборка доступна. Перед прошивкой примените параметры платы.')

    def require_legacy_board_confirmation(self):
        if not getattr(self, '_legacy_defaults_warning', None):
            return True
        if not messagebox.askyesno('Параметры платы',
                self._legacy_defaults_warning + '\n\nИспользовать текущие параметры установленного ядра для прошивки?',
                parent=self):
            self.set_status('Прошивка отменена. Параметры платы не подтверждены.')
            return False
        fqbn = self.config_data['fqbn']
        identity = getattr(self, '_pending_legacy_confirmation', None)
        try:
            identity = self.legacy_identity_for_core(identity, fqbn)
            service = self.legacy_board_service(fqbn)
            valid = identity and confirmed_legacy_fqbn(identity, {confirmation_key(identity): fqbn}, service)
        except (OSError, ValueError, KeyError, CliError):
            valid = None
        if not valid:
            self.set_status('Проверьте и примените параметры платы в менеджере плат.')
            self.boards_dialog()
            return False
        name = self.board_labels.get(split_fqbn(fqbn)[0]) or self.board_name()
        applied = self.apply_board_profile(fqbn, name) is not False
        approved = self.config_data.get('legacy_board_approvals', {}).get(confirmation_key(identity)) == fqbn
        if not applied or not approved:
            self._pending_legacy_confirmation = identity
            self._legacy_defaults_warning = self._legacy_defaults_warning or 'Параметры платы не подтверждены.'
            self.set_status('Не удалось сохранить подтверждение параметров платы.')
            return False
        return True

    def operation_busy(self):
        if self.busy or self.service.running:
            self.set_status('Дождитесь завершения текущей операции; повторный запуск не поставлен в очередь')
            return True
        return False

    def start_upload(self, firmware_package=None, auto_discover=True):
        if self.operation_busy():
            return
        if self.require_legacy_board_confirmation():
            return super().start_upload(firmware_package=firmware_package, auto_discover=auto_discover)

    def start_ota_upload(self, firmware_package=None):
        if self.operation_busy():
            return
        if self.require_legacy_board_confirmation():
            return super().start_ota_upload(firmware_package=firmware_package)

    def start_build(self, kind="build", upload=None, memory_policy=None, firmware_package=None):
        if getattr(self, '_unresolved_board_warning', None):
            self.set_status('Выберите плату в менеджере плат перед сборкой.')
            return
        if self.operation_busy():
            return
        if firmware_package and kind != 'upload':
            self.set_status('Готовый пакет можно использовать только в явно выбранной операции прошивки')
            return
        if kind == 'uf2' and split_fqbn(self.config_data['fqbn'])[0].split(':')[1] != 'rp2040':
            messagebox.showerror('Загрузка UF2', 'Режим UF2 доступен только для семейства RP2040.', parent=self)
            return
        if kind in ('upload', 'uf2') and not self.require_legacy_board_confirmation():
            return
        if kind == 'export':
            if self.busy or self.service.running:
                self.set_status('Дождитесь завершения текущей операции перед экспортом прошивки')
                return
            self.cancel_auto()
            # An accepted explicit export supersedes a queued background build.
            self.pending_action, self.pending_save = None, False
        elif kind == 'uf2':
            self.pending_action, self.pending_save = None, False
            self.cancel_auto()
        else:
            self.cancel_auto()
        if kind == 'upload':
            if upload is None:
                self.start_upload(firmware_package=firmware_package)
                return
            if self.busy or self.service.running:
                self.set_status('Дождитесь завершения текущей операции перед прошивкой')
                return
            try:
                upload = upload_target(upload)
            except ValueError as exc:
                messagebox.showerror('Прошивка контроллера', str(exc), parent=self)
                return
            arch = split_fqbn(self.config_data['fqbn'])[0].split(':')[1]
            if upload['protocol'].startswith('stm32_') and arch != 'stm32':
                messagebox.showerror('Прошивка контроллера', 'Для выбранного способа прошивки нужна плата STM32.', parent=self)
                return
            if upload['protocol'] == 'network' and arch not in ('esp32', 'esp8266'):
                messagebox.showerror('Прошивка контроллера', 'OTA в этой версии поддерживается для ESP32 и ESP8266.', parent=self)
                return
        if self.upload_dialog and self.upload_dialog.winfo_exists():
            self.set_status('Завершите выбор порта перед сборкой')
            return
        if self.hardware_busy or (self.hardware_dialog and self.hardware_dialog.winfo_exists()):
            self.set_status('Завершите настройку платы и закройте окно пакетов перед сборкой')
            return
        package_only = kind == 'upload' and bool(firmware_package)
        if not self.project and not package_only:
            self.set_status("Сначала откройте скетч .ino или создайте проект")
            return
        if self.service.running:
            if kind == 'export':
                self.set_status('Дождитесь завершения текущей операции перед экспортом прошивки')
                return
            self.after(100, lambda: self.start_build(kind))
            return
        from project_core_settings import project_build_core
        try:
            esp32_core_version = project_build_core(self.project, self.config_data.get('fqbn'), firmware_package)
        except (OSError, ValueError) as exc:
            messagebox.showerror('Настройки проекта', str(exc), parent=self)
            return
        if not package_only and not self.save_all():
            return
        cli, config = Path(self.config_data["arduino_cli"]), Path(self.config_data["cli_config"])
        if not cli.is_file() or not config.is_file():
            messagebox.showerror("Сборка", "Проверьте путь к инструменту сборки FLProg IDE и файлу конфигурации в настройках.", parent=self)
            return
        self.busy, self.started, self.build_kind = True, time.perf_counter(), kind
        self.timer_label.configure(text='Время  ' + duration(0))
        self._cancelled = False
        self.memory = {}
        self.diagnostic_counts = {'error': 0, 'warning': 0}
        self.memory_label.configure(text="")
        self.issues.delete(*self.issues.get_children())
        self.diagnostics.clear()
        self.output_tabs.tab(1, text="Проблемы · 0")
        if str(self.output_area) not in tuple(map(str, self.workarea.panes())):
            self.toggle_output()
        self.output_tabs.select(0)
        self.output.configure(state="normal")
        self.output.delete("1.0", "end")
        self.output.configure(state="disabled")
        action = ("Прошивка готового пакета" if kind == 'upload' and package_only else
                  "Сборка и прошивка" if kind == 'upload' else "Экспорт файлов прошивки" if kind == 'export'
                  else "Сборка UF2" if kind == 'uf2'
                  else "Прогрев кэша" if kind == "warmup" else "Сборка")
        action = translate_text(action, self.language)
        operation_name = self.project.name if self.project else Path(firmware_package).name
        self.append_output("[%s] %s · %s\n" % (time.strftime("%H:%M:%S"), action, operation_name), "accent")
        jobs = self.config_data["jobs"] or translate_text("авто", self.language)
        self.append_output("Плата: %s  |  Потоки: %s\n" % (self.config_data["fqbn"], jobs), "muted")
        if getattr(self, '_legacy_defaults_warning', None):
            self.append_output('Предупреждение: ' + self._legacy_defaults_warning + '\n', 'muted')
        if kind == "warmup":
            self.append_output("Собираем текущий проект, чтобы подготовить кэш ядра и подключённых библиотек.\n", "muted")
        if kind == 'upload':
            destination = upload['address'] + (':' + str(upload['ota_port']) if 'ota_port' in upload else '')
            if upload['protocol'].startswith('stm32_'):
                from stm32_service import LABELS
                method = LABELS[upload['protocol']]
            else:
                method = 'OTA' if upload['protocol'] == 'network' else 'COM-порт'
            verify = translate_text('да' if upload['verify'] else 'нет', self.language)
            self.append_output('%s: %s  |  Проверка записи: %s\n' % (
                translate_text(method, self.language), destination, verify), 'accent')
            if upload['protocol'] == 'serial':
                speed = (str(upload['speed']) + translate_text(' бод', self.language) if upload.get('speed')
                         else translate_text('из параметров платы', self.language))
                self.append_output('Скорость прошивки: %s\n' % speed, 'muted')
            self.append_output(('Будет записан проверенный экспорт без повторной компиляции.\n' if package_only else
                                'После успешной сборки будет записана текущая программа.\n'), 'muted')
        self.append_output("\n")
        self.build_status.configure(text="●  " + action + "…", fg=ACCENT)
        self.set_status(action + " · " + operation_name)
        self.set_busy_controls(True)
        self.progress.configure(value=0)
        options = self.config_data.get('project_build_options', {}).get(str(self.project.resolve()).casefold(), {}) if self.project else {}
        if memory_policy is None:
            memory_policy = self.config_data.get('firmware_memory_policies', {}).get(self.config_data['fqbn'], {})
        previous_export = self.last_export
        if kind in ('export', 'uf2'):
            self.last_export = None
        service_project = self.project if self.project else None
        start_error = None
        try:
            self.service.language = self.language
            accepted = self.service.start(cli, config, self.config_data["fqbn"], int(self.config_data["jobs"]), service_project, kind,
                                          libraries=self.config_data.get('extra_libraries', []),
                                          warnings=options.get('warnings'), verbose=options.get('verbose', False),
                                          cache_root=Path(self.config_data.get('build_dir') or self.work_root / 'build') / 'shared-inputs' if self.workspace_lease and self.workspace_lease.managed else None,
                                          upload=upload, memory_policy=memory_policy,
                                          firmware_package=firmware_package,
                                          esp32_core_version=esp32_core_version)
        except ValueError as exc:
            accepted = False
            start_error = str(exc)
        if accepted is False:
            if kind == 'export':
                self.last_export = previous_export
            self.busy = False
            self.started = None
            self.progress.configure(value=0)
            self.set_busy_controls(False)
            self.build_status.configure(text='●  Операция не запущена', fg=ERROR)
            self.set_status(start_error or 'Текущая операция не завершена; команда не запущена')

    def set_busy_controls(self, busy):
        for button in (self.open_btn, self.new_btn, self.settings_btn, self.build_btn, self.upload_btn):
            if button is not None:
                button.configure(state="disabled" if busy else "normal")
        self.board_box.configure(state="normal" if busy and self.busy else "disabled" if busy else "normal")
        if hasattr(self, 'update_menu_states'):
            self.update_menu_states()
        can_cancel = bool(busy and getattr(self.service, 'can_cancel', False))
        if hasattr(self, 'cancel_btn'):
            self.cancel_btn.configure(state='normal' if can_cancel else 'disabled')
        dialog = self.hardware_dialog
        if dialog and dialog.winfo_exists():
            dialog.build_state_changed(bool(self.busy or self.service.running))

    def cancel_build(self):
        if not self.busy or not getattr(self.service, 'can_cancel', False):
            return False
        if not self.service.cancel():
            return False
        self._cancelled = True
        self.pending_action = None
        if hasattr(self, 'cancel_btn'):
            self.cancel_btn.configure(state='disabled')
        if hasattr(self, 'update_menu_states'):
            self.update_menu_states()
        self.set_status('Отмена сборки…')
        return True

    def start_export(self):
        """Compile the current sketch into a separate firmware export directory."""
        return self.start_build('export')

    def start_warmup(self):
        return self.start_build('warmup')

    def open_firmware_manager(self):
        if self.busy or self.service.running:
            self.set_status('Дождитесь завершения текущей операции перед открытием окна прошивок')
            return None
        dialog = self.firmware_manager
        if dialog and dialog.winfo_exists():
            dialog.lift()
            return dialog
        self.firmware_manager = None
        try:
            self.firmware_manager = FirmwareManagerDialog(self)
        except (OSError, ValueError) as exc:
            self.set_status('Не удалось прочитать сведения о плате: ' + str(exc))
            return None
        return self.firmware_manager

    def open_project_folder(self):
        folder = Path(self.project) if self.project else None
        if not folder or not folder.is_dir():
            self.set_status('Папка проекта недоступна. Откройте существующий проект.')
            return False
        try:
            os.startfile(str(folder))
        except (OSError, AttributeError) as exc:
            self.set_status('Не удалось открыть папку проекта: %s' % exc)
            return False
        self.set_status('Папка проекта открыта: ' + str(folder))
        return True

    def show_board_info(self):
        """Show the local board profile and read the explicitly selected MCU."""
        if not self.ensure_idle():
            return False
        initial_fqbn = str(self.config_data.get('fqbn', '') or '')
        fqbn = initial_fqbn
        try:
            _base, _options = split_fqbn(fqbn)
        except (TypeError, ValueError):
            fqbn = ''
        initial = {'fqbn': initial_fqbn}
        if fqbn:
            try:
                base, _options = split_fqbn(fqbn)
                initial.update({'name': self.board_labels.get(base) or self.board_name(),
                                'platform': ':'.join(base.split(':')[:2]),
                                'id': base.split(':')[-1]})
            except (TypeError, ValueError):
                pass
        arch = fqbn.split(':')[1] if len(fqbn.split(':')) >= 3 else ''
        try:
            programmer = Path(ROOT) / 'tools/stm32cubeprogrammer/bin/STM32_Programmer_CLI.exe'
            if not programmer.is_file():
                programmer = None
        except OSError:
            programmer = None

        def load_devices(selected_mode):
            if selected_mode == 'SAM':
                return discover_devices('sam', None)
            if selected_mode in ('RP2040', 'RP2350'):
                return [target for target in discover_bootsel_targets()
                        if target.get('bootsel_family') == selected_mode]
            if selected_mode == 'usb':
                return discover_devices('usb', None)
            selected_arch = {'ESP': 'esp32', 'AVR': 'avr', 'STM32': 'stm32'}.get(selected_mode, arch)
            return discover_devices(selected_arch, programmer)

        dialog = BoardInfoDialog(self, fqbn, self.language, profile=initial,
                                 device_loader=load_devices)
        self.board_info_dialog = dialog

        def adapter_info(device):
            return {key: device.get(key) for key in
                    ('protocol', 'address', 'port', 'device', 'device_type', 'vid', 'pid',
                     'serial', 'manufacturer', 'description') if device.get(key)}

        def esptool_path(selected_mode):
            vendor = 'esp8266' if selected_mode == 'ESP' and arch == 'esp8266' else 'esp32'
            packages = resolve_path(ROOT, self.config_data.get('packages_dir', ''))
            return resolve_esptool_path(ROOT, packages, vendor)

        def bossac_path():
            packages = resolve_path(ROOT, self.config_data.get('packages_dir', ''))
            return packages / 'arduino' / 'tools' / 'bossac' / '1.6.1-arduino' / 'bossac.exe'

        def local_profile():
            settings = self.config_data
            service = BoardService(settings['arduino_cli'], settings['cli_config'],
                                   Path(self.work_root) / 'logs' / 'boards')
            packages = resolve_path(ROOT, settings.get('packages_dir', ''))
            sketchbook = resolve_path(ROOT, settings.get('sketchbook_dir', ''))
            configuration = {'directories': {'data': str(packages.parent),
                                             'user': str(sketchbook)}}
            details = service.details(fqbn, configuration=configuration)
            base, selected = split_fqbn(details['fqbn'])
            vendor, architecture, board = base.split(':')
            details['id'] = board
            platform = service._installed_platform(vendor, architecture, configuration)
            details['platform'] = (platform.get('name') if platform else None) or {
                'esp32': 'ESP32', 'esp8266': 'ESP8266', 'stm32': 'STM32',
                'avr': 'AVR', 'megaavr': 'megaAVR', 'rp2040': 'RP2040'
            }.get(architecture.casefold(), architecture)
            props = {}
            if platform:
                for filename in ('boards.txt', 'boards.local.txt'):
                    source = platform['folder'] / filename
                    if source.is_file():
                        for line in source.read_text(encoding='utf-8-sig').splitlines():
                            if line.startswith(board + '.') and '=' in line:
                                key, value = line.split('=', 1)
                                props[key[len(board) + 1:]] = value.strip()
            menus = {}
            for key in props:
                parts = key.split('.')
                if len(parts) == 3 and parts[0] == 'menu':
                    menus.setdefault(parts[1], []).append(parts[2])
            properties = {key: value for key, value in props.items() if not key.startswith('menu.')}
            for menu, choices in menus.items():
                choice = selected.get(menu, choices[0])
                if choice not in choices:
                    raise ValueError('Неизвестный параметр платы %s=%s' % (menu, choice))
                prefix = 'menu.%s.%s.' % (menu, choice)
                properties.update({key[len(prefix):]: value for key, value in props.items()
                                   if key.startswith(prefix)})
            details['mcu'] = properties.get('build.mcu') or properties.get('build.chip')
            details['flash_size'] = properties.get('build.flash_size')
            details['ram_size'] = properties.get('upload.maximum_data_size')
            details['board_properties'] = properties
            details['fqbn'] = details.get('fqbn') or fqbn
            return details, properties, platform

        def read_device(key, selected_mode):
            if self.busy or self.hardware_busy or self.service.running:
                raise ValueError(translate_text('Дождитесь завершения текущей операции', self.language))
            if str(self.config_data.get('fqbn') or '') != initial_fqbn:
                raise ValueError(translate_text('Выбранная плата изменилась. Закройте окно и откройте его снова.', self.language))
            if selected_mode in ('RP2040', 'RP2350'):
                current_bootsel = discover_bootsel_targets()
                device = resolve_current_device(current_bootsel, key)
                report = probe_bootsel(device)
                report['adapter'] = adapter_info(device)
                return report
            if selected_mode == 'SAM':
                try:
                    base, _options = split_fqbn(initial_fqbn)
                except (TypeError, ValueError):
                    base = ''
                board_id = base.split(':')[-1].casefold() if base else ''
                if base.split(':')[:2] != ['arduino', 'sam'] or board_id not in (
                        'arduino_due_x', 'arduino_due_x_dbg'):
                    raise ValueError('SAM-BA чтение включено только для Arduino Due arduino:sam:arduino_due_x и arduino_due_x_dbg.')
                current_sam = discover_devices('sam', None)
                device = resolve_current_device(current_sam, key)
                if device.get('protocol') != 'serial':
                    raise ValueError('Для SAM-BA требуется явный serial COM-порт.')
                target = {'protocol': 'serial', 'address': device['address']}
                with UploadPortLock(Path(self.service.log_dir).parent / 'upload-locks', target):
                    tool = bossac_path()
                    report = probe_sam(device['address'], tool)
                    report['adapter'] = adapter_info(device)
                    return report
            active_arch = {'ESP': 'esp32', 'AVR': 'avr', 'STM32': 'stm32'}.get(selected_mode, arch)
            current = discover_devices(active_arch, programmer)
            device = resolve_current_device(current, key)
            protocol = device.get('protocol', 'serial')
            if protocol == 'serial':
                target = {'protocol': 'serial', 'address': device['address']}
            elif protocol == 'stm32_uart':
                target = {'protocol': protocol, 'address': device['address'], 'speed': 115200}
            elif protocol == 'stm32_swd':
                target = {'protocol': protocol, 'address': device['address'],
                          'frequency': 1800, 'connect_mode': 'HOTPLUG'}
            elif protocol == 'stm32_dfu':
                target = {'protocol': protocol, 'address': device['address']}
            else:
                raise ValueError('Этот тип подключения не поддерживается для чтения сведений.')
            with UploadPortLock(Path(self.service.log_dir).parent / 'upload-locks', target):
                if selected_mode == 'ESP' and protocol == 'serial':
                    tool = esptool_path(selected_mode)
                    report = probe_esp(device['address'], tool)
                    report['adapter'] = adapter_info(device)
                    return report
                if selected_mode == 'STM32' and protocol.startswith('stm32_'):
                    if not programmer:
                        raise ValueError('Не найден STM32CubeProgrammer.')
                    report = probe_stm32(target, device, programmer)
                    report['adapter'] = adapter_info(device)
                    return report
                if selected_mode == 'AVR' and protocol == 'serial':
                    if len(initial_fqbn.split(':')) < 3 or initial_fqbn.split(':')[1].casefold() not in ('avr', 'megaavr'):
                        raise ValueError('Для чтения AVR выберите профиль платы AVR в меню «Платы».')
                    _profile, properties, platform = local_profile()
                    part = properties.get('build.mcu')
                    programmer_id = properties.get('upload.protocol') or properties.get('upload.tool')
                    baud = properties.get('upload.speed')
                    if not part or programmer_id not in ('arduino', 'wiring', 'stk500v1') or not baud:
                        raise ValueError('Профиль AVR не задаёт поддерживаемый serial bootloader, MCU и скорость.')
                    packages = resolve_path(ROOT, self.config_data.get('packages_dir', ''))
                    tool_root = packages.parent / 'packages' / split_fqbn(initial_fqbn)[0].split(':')[0] / 'tools' / 'avrdude'
                    candidates = sorted(tool_root.glob('*/bin/avrdude.exe'),
                                        key=lambda path: version_key(path.parents[1].name))
                    if not candidates:
                        raise ValueError('Не найден штатный avrdude для AVR.')
                    avrdude = candidates[-1]
                    config = avrdude.parent.parent / 'etc' / 'avrdude.conf'
                    report = probe_avr(device['address'], avrdude, config, part,
                                        programmer=programmer_id, baud=baud)
                    report['adapter'] = adapter_info(device)
                    return report
                raise ValueError('Для этой архитектуры чтение контроллера пока не поддерживается.')

        dialog.on_probe = read_device
        dialog._selection_changed()
        dialog.load_profile(lambda: local_profile()[0])
        return dialog

    def show_main_ino(self):
        if not self.ensure_idle():
            return False
        if not self.project or not self.main_file or not self.main_file.is_file():
            self.set_status('Откройте проект, чтобы показать основной .ino')
            return False
        try:
            subprocess.Popen(['explorer.exe', '/select,', str(self.main_file)])
        except (OSError, AttributeError) as exc:
            self.set_status('Не удалось показать основной .ino: %s' % exc)
            return False
        self.set_status('Основной .ino выделен в Проводнике: %s' % self.main_file.name)
        return True

    def archive_project(self):
        if not self.ensure_idle():
            return False
        if self._archive_job is not None:
            return False
        project = Path(self.project) if self.project else None
        if not project or not project.is_dir():
            self.set_status('Откройте проект для создания ZIP-архива')
            return False
        chosen = filedialog.asksaveasfilename(parent=self, title='Архивировать скетч',
            initialdir=str(project.parent), initialfile=project.name + '.zip',
            defaultextension='.zip', filetypes=[('ZIP архив', '*.zip')])
        if not chosen:
            return False
        destination = Path(chosen).resolve()
        if destination.suffix.casefold() != '.zip':
            destination = destination.with_suffix('.zip')
        try:
            expected_destination = destination_signature(destination)
        except (OSError, ValueError) as exc:
            messagebox.showerror('Архив проекта', str(exc), parent=self)
            return False
        if contained(destination, project):
            messagebox.showerror('Архив проекта', 'ZIP-архив нужно сохранить вне папки проекта.', parent=self)
            return False
        if destination.exists():
            if not destination.is_file():
                messagebox.showerror('Архив проекта', 'Путь назначения не является файлом.', parent=self)
                return False
            if not messagebox.askyesno('Архив проекта',
                    'Заменить существующий архив? Он останется без изменений, если создание нового архива не завершится.',
                    parent=self):
                return False
        if not self.save_all():
            self.set_status('Архивация отменена: сначала сохраните все изменения скетча')
            return False
        dialog = tk.Toplevel(self)
        dialog.title(_local_message(self.language, 'Архивация проекта', 'Archive project'))
        dialog.configure(bg=PANEL)
        dialog.transient(self)
        dialog.resizable(False, False)
        stage_var = tk.StringVar(value=_local_message(self.language, 'Подготовка архива…', 'Preparing archive…'))
        self.label(dialog, textvariable=stage_var, font=FONT_SMALL, fg=FG).pack(
            padx=20, pady=(20, 8), anchor='w')
        progressbar = ttk.Progressbar(dialog, mode='determinate', length=420, maximum=100)
        progressbar.pack(padx=20, pady=4, fill='x')
        cancel_btn = ttk.Button(dialog, text=_local_message(self.language, 'Отмена', 'Cancel'))
        cancel_btn.pack(padx=20, pady=(8, 18), anchor='e')
        center_dialog(dialog, self)
        events = queue.Queue()
        cancel_event = threading.Event()
        job = {'dialog': dialog, 'events': events, 'cancel': cancel_event,
               'cancel_btn': cancel_btn, 'stage_var': stage_var,
               'progressbar': progressbar, 'project': project,
               'destination': destination, 'cancel_requested': False}
        self._archive_job = job

        def cancel_archive():
            if cancel_event.is_set():
                return
            cancel_event.set()
            job['cancel_requested'] = True
            cancel_btn.configure(state='disabled')
            stage_var.set(_local_message(self.language, 'Отмена после завершения текущего шага…',
                                         'Cancelling after the current step…'))

        cancel_btn.configure(command=cancel_archive)
        dialog.protocol('WM_DELETE_WINDOW', cancel_archive)

        def archive_worker():
            try:
                last_progress = [0.0, None]
                def report_progress(stage, done, total):
                    now = time.monotonic()
                    if stage != last_progress[1] or total <= 0 or done >= total or now - last_progress[0] >= 0.15:
                        events.put(('progress', stage, done, total))
                        last_progress[:] = [now, stage]
                result = create_project_archive(project, destination,
                    cancel_event=cancel_event,
                    progress=report_progress, expected_destination=expected_destination)
                events.put(('done', result))
            except ArchiveCancelled as exc:
                events.put(('cancelled', str(exc)))
            except Exception as exc:
                events.put(('error', str(exc)))

        archive_thread = threading.Thread(target=archive_worker, name='project-archive', daemon=True)
        job['thread'] = archive_thread
        archive_thread.start()

        def poll_archive():
            if self._archive_job is not job:
                return
            finished = None
            try:
                while True:
                    item = events.get_nowait()
                    if item[0] == 'progress':
                        _kind, stage, done, total = item
                        stage_text = {
                            'Подготовка снимка': _local_message(self.language, 'Подготовка снимка', 'Scanning project'),
                            'Запись ZIP': _local_message(self.language, 'Запись ZIP', 'Writing ZIP'),
                            'Проверка ZIP': _local_message(self.language, 'Проверка ZIP', 'Verifying ZIP'),
                            'Проверка изменений проекта': _local_message(
                                self.language, 'Проверка изменений проекта', 'Checking project changes'),
                        }.get(stage, stage)
                        stage_var.set(stage_text)
                        progressbar.configure(maximum=max(1, total), value=min(done, max(1, total)))
                    else:
                        finished = item
            except queue.Empty:
                pass
            if finished is None:
                self.after(75, poll_archive)
                return
            self._archive_job = None
            try:
                if dialog.winfo_exists():
                    dialog.destroy()
            except tk.TclError:
                pass
            if finished[0] == 'done':
                result = finished[1]
                omitted = result.get('omitted') or []
                omitted_text = (' Пропущены служебные папки в корне: ' +
                                ', '.join(sorted(path.name for path in omitted)) + '.'
                                if omitted else '')
                self.set_status('ZIP-архив скетча создан: %s%s' % (destination, omitted_text))
            elif finished[0] == 'cancelled':
                self.set_status(_local_message(self.language,
                    'Создание ZIP-архива отменено; прежний архив сохранён.',
                    'ZIP creation cancelled; the previous archive was preserved.'))
            else:
                messagebox.showerror(_local_message(self.language, 'Архив проекта', 'Project archive'),
                    _local_message(self.language, 'Не удалось создать архив: ', 'Could not create archive: ') +
                    finished[1], parent=self)
            if self._close_after_background:
                self._close_after_background = False
                self.after(0, self.close_app)

        self.after(75, poll_archive)
        return True

    def save_as_project(self):
        if not self.ensure_idle():
            return False
        project = Path(self.project) if self.project else None
        if not project or not project.is_dir() or not self.main_file:
            self.set_status('Откройте проект для команды «Сохранить проект как»')
            return False
        parent_text = filedialog.askdirectory(parent=self, title='Папка для копии скетча',
                                              initialdir=str(project.parent), mustexist=True)
        if not parent_text:
            return False
        parent = Path(parent_text).resolve()
        target = parent / project.name
        if target.exists():
            messagebox.showerror('Сохранить скетч как', 'Папка назначения уже существует; файлы не заменены.', parent=self)
            return False
        if contained(target, project):
            messagebox.showerror('Сохранить скетч как', 'Копию скетча нельзя помещать внутрь исходной папки.', parent=self)
            return False
        if not self.save_all():
            self.set_status('Копирование отменено: сначала сохраните все изменения скетча')
            return False
        try:
            source_snapshot = tree_fingerprint(project)
            shutil.copytree(str(project), str(target))
            if (tree_fingerprint(project) != source_snapshot or
                    tree_fingerprint(target) != source_snapshot):
                raise OSError('Копия не совпала с проектом после сохранения. Исходный проект не переключён.')
        except (OSError, ValueError) as exc:
            detail = str(exc)
            if target.exists():
                detail += '\nЧастичная папка оставлена: ' + str(target)
            messagebox.showerror('Сохранить скетч как', detail, parent=self)
            return False
        target_main = target / (target.name + '.ino')
        if not target_main.is_file():
            messagebox.showerror('Сохранить скетч как',
                'В копии не найден основной скетч %s. Копия оставлена; исходный проект открыт.' % target_main.name,
                parent=self)
            return False
        if not self.set_project(target_main):
            self.set_status('Копия скетча создана; переключение не выполнено. Исходный скетч оставлен открытым.')
            return False
        self.set_status('Рабочая копия открыта: %s' % target)
        return True

    def format_rt_hw_header(self):
        if not self.ensure_idle():
            return False
        if not self.project or not self.main_file:
            self.set_status('Откройте скетч, чтобы форматировать заголовки RT_HW')
            return False
        doc = next((item for item in self.docs.values() if item.path.resolve() == self.main_file.resolve()), None)
        if doc is None:
            doc = self.open_doc(self.main_file)
        if doc is None or doc.readonly:
            return False
        formatted, groups = format_rt_hw_board_headers(doc.content())
        if not groups and has_formatted_rt_hw_board_headers(doc.content()):
            self.set_status('Заголовки плат RT_HW уже нормализованы; остальной C++ код не менялся')
            return True
        if not groups:
            self.set_status('Полные группы //Плата, //Наименование и //Комментарии не найдены')
            return False
        with doc.transaction():
            doc.text.delete('1.0', 'end')
            doc.text.insert('1.0', formatted)
        self.set_status('Нормализованы заголовки плат RT_HW: %d. Остальной C++ код не менялся; сохраните проект.' % groups)
        return True

    def open_firmware_folder(self):
        if not self.project:
            self.set_status('Откройте проект, чтобы показать папку с исходным .ino и файлами прошивки')
            return False
        folder = Path(self.project).resolve()
        if not folder.is_dir():
            self.set_status('Папка проекта с исходным .ino недоступна: ' + str(folder))
            return False
        try:
            os.startfile(str(folder))
        except (OSError, AttributeError) as exc:
            self.set_status('Не удалось открыть папку проекта: %s' % exc)
            return False
        self.set_status('Папка проекта открыта; исходный .ino и копии прошивки находятся здесь: ' + str(folder))
        return True

    def append_output(self, line, tag=""):
        self.append_output_batch([(line, tag)])

    def append_output_batch(self, lines):
        if not lines:
            return
        self.output.configure(state="normal")
        previous_tag = None
        batch = []
        for line, tag in lines:
            if len(line) > 8192:
                newline = '\n' if line.endswith('\n') else ''
                content = line[:-1] if newline else line
                line = '\n'.join(content[index:index + 8192]
                                 for index in range(0, len(content), 8192)) + newline
            if batch and tag != previous_tag:
                self.output.insert("end", ''.join(batch), previous_tag or '')
                batch = []
            batch.append(line)
            previous_tag = tag
        if batch:
            self.output.insert("end", ''.join(batch), previous_tag or '')
        try:
            count = int(self.output.count('1.0', 'end-1c', 'chars')[0])
            if count > 600000:
                self.output.delete('1.0', '1.0 + %d chars' % (count - 450000))
        except (tk.TclError, TypeError, IndexError):
            pass
        self.output.configure(state="disabled")
        self.output.see("end")

    def process_line(self, line, output_batch=None):
        issue = diagnostic(line)
        tag = "error" if issue and "error" in issue["level"] else ""
        if "Время сборки" in line or 'Время прошивки' in line:
            tag = "accent" if "УСПЕШНО" in line else "error"
        if output_batch is None:
            self.append_output(line, tag)
        else:
            output_batch.append((line, tag))
        if issue:
            level = issue.get('level')
            if level in ('fatal error', 'error', 'warning'):
                key = 'error' if level == 'fatal error' else level
                self.diagnostic_counts[key] += 1
            message = str(issue.get('message', ''))[:1200]
            item = self.issues.insert("", "end", values=(
                Path(issue["path"]).name + ":" + str(issue["line"]),
                issue["level"] + ": " + message))
            self.diagnostics[item] = issue
            children = self.issues.get_children()
            if len(children) > 1000:
                for old_item in children[:-1000]:
                    self.diagnostics.pop(old_item, None)
                    self.issues.delete(old_item)
            self.output_tabs.tab(1, text="Проблемы · %d" % len(self.diagnostics))
        else:
            plain_level = re.match(r'^\s*(fatal error|error|warning|фатальная ошибка|ошибка|предупреждение):', line, re.I)
            if plain_level:
                level = plain_level.group(1).casefold()
                self.diagnostic_counts['warning' if level in ('warning', 'предупреждение') else 'error'] += 1
        flash = re.search(r"(?:Sketch uses|Скетч использует).*?\((\d+)%\)", line, re.I)
        ram = re.search(r"(?:Global variables use|Глобальные переменные используют).*?\((\d+)%\)",
                        line, re.I)
        if flash:
            self.memory["Flash"] = flash.group(1)
        if ram:
            self.memory["RAM"] = ram.group(1)
        if flash or ram:
            labels = {'Flash': translate_text('Использование Flash: %s%%', self.language),
                      'RAM': translate_text('Использование ОЗУ: %s%%', self.language)}
            self.memory_label.configure(text="   ·   ".join(labels[key] % value
                                                           for key, value in self.memory.items()))

    def poll(self):
        output_batch = []
        def flush_output():
            if output_batch:
                self.append_output_batch(output_batch)
                output_batch[:] = []
        for _ in range(250):
            try:
                event, payload = self.events.get_nowait()
            except queue.Empty:
                break
            if event == "output":
                self.process_line(payload, output_batch)
            elif event == 'stage':
                flush_output()
                label = payload.get('label', '') if isinstance(payload, dict) else payload
                label = translate_text(label, self.language)
                if isinstance(payload, dict) and isinstance(payload.get('progress'), (int, float)):
                    self.progress.configure(value=max(0, min(100, payload['progress'])))
                self.build_status.configure(text='●  ' + label, fg=ACCENT)
                self.set_status(label)
            elif event == 'build_progress':
                self.current_build_stage = payload
                if isinstance(payload, dict):
                    progress = payload.get('progress')
                    if isinstance(progress, (int, float)):
                        self.progress.configure(value=max(0, min(100, progress)))
                    if payload.get('label'):
                        label = translate_text(payload['label'], self.language)
                        self.build_status.configure(text='●  ' + label, fg=ACCENT)
                        self.set_status(label)
            elif event == 'cancellable':
                flush_output()
                if self.busy and hasattr(self, 'cancel_btn'):
                    self.cancel_btn.configure(state='normal' if payload else 'disabled')
                    self.update_menu_states()
            elif event == 'webui_confirm':
                flush_output()
                try:
                    payload['approved'] = messagebox.askyesno(
                        'Запись WebUI LittleFS',
                        'Вместе с программой будет записан раздел LittleFS '
                        '(0x%X, %d байт). Все существующие файлы в этом разделе будут заменены.\n\n'
                        'Продолжить прошивку?' % (payload['offset'], payload['size']),
                        parent=self, default='no', icon='warning')
                finally:
                    payload['ready'].set()
            elif event == "done":
                flush_output()
                self.finish_build(payload)
        flush_output()
        if self.busy and self.started:
            self.timer_label.configure(text="Время  " + duration(time.perf_counter()-self.started))
        self.poll_job = self.after(80, self.poll)

    def finish_build(self, result):
        self.busy = False
        self.started = None
        self._cancelled = bool(result.get('cancelled'))
        self.progress.configure(value=100 if result.get('code') == 0 and not result.get('cancelled') else self.progress['value'])
        self.set_busy_controls(False)
        cancelled = bool(result.get('cancelled'))
        success = result["code"] == 0 and not cancelled
        if cancelled:
            label = 'Сборка прервана'
        else:
            label = ("Кэш подготовлен" if success and result["kind"] == "warmup" else
                     "UF2 собран" if success and result["kind"] == 'uf2' else
                     "Файлы прошивки собраны" if success and result["kind"] == 'export' else
                     "Сборка завершена" if success else "Ошибка экспорта прошивки" if result['kind'] == 'export' else "Ошибка сборки")
        if result['kind'] == 'upload':
            label = ('Сборка прервана' if cancelled else 'Образ принят по OTA; запуск не подтверждён'
                     if success and result.get('upload_outcome') == 'staged'
                     else 'Прошивка завершена' if success else 'Ошибка сборки или прошивки')
        if result['kind'] == 'export':
            if cancelled:
                self.last_export = None
            else:
                same_project = self.project and str(Path(self.project).resolve()) == str(Path(result['project']).resolve())
                same_fqbn = result.get('fqbn') == self.config_data.get('fqbn')
                export_dir = Path(result.get('export_dir', ''))
                if success and same_project and same_fqbn and result.get('export_dir') and export_dir.is_dir():
                    self.last_export = (str(Path(self.project).resolve()), result['fqbn'], str(export_dir.resolve()))
                else:
                    if result['code'] == 0:
                        label = 'Экспорт устарел'
                        result['export_stale'] = True
                    self.last_export = None
        if result['kind'] == 'uf2':
            # Transfer is allowed only from the artifact published by this successful run.
            # In particular, never consult last_export after a failed compile.
            image = Path(result.get('uf2_file', '')) if result.get('uf2_file') else None
            export_dir = Path(result.get('export_dir', '')) if result.get('export_dir') else None
            fresh = bool(success and self.project and result.get('project') and
                         Path(result['project']).resolve() == Path(self.project).resolve() and
                         result.get('fqbn') == self.config_data.get('fqbn') and image and image.is_file() and export_dir)
            if fresh:
                try:
                    image.resolve().relative_to(export_dir.resolve())
                except (OSError, ValueError):
                    fresh = False
            if fresh:
                self.after(100, lambda image=str(image), family=result.get('uf2_family_id'),
                           allow_absolute=result.get('uf2_absolute_block', False):
                           self.open_uf2_transfer(image, family, allow_absolute))
            elif success:
                label = 'Результат UF2 устарел; повторите сборку для текущего проекта и платы'
        self.build_status.configure(text="●  " + label, fg=ACCENT if success else MUTED if cancelled else ERROR)
        self.timer_label.configure(text="Время  " + duration(result["seconds"]))
        self.append_build_summary(result, label)
        self.set_status("%s · %.2f с" % (label, result["seconds"]))
        self.add_history(result)
        if not cancelled:
            self.after(150, self.run_pending)
        elif self.pending_save:
            # Fulfil an explicit save request, but do not let the cancelled
            # operation's auto-build preference start another compile.
            self.pending_save = False
            self.pending_action = None
            if self.save_all():
                self.set_status('Сборка прервана · отложенные изменения сохранены без автосборки')

    def run_pending(self):
        if self.busy:
            return
        action, save = self.pending_action, self.pending_save
        self.pending_action, self.pending_save = None, False
        if save and not self.save_all():
            return
        if action:
            self.start_build(action)

    def add_history(self, result):
        stamp = result.get("time", "")
        try:
            stamp = time.strftime("%d.%m %H:%M:%S", time.strptime(stamp, "%Y%m%d-%H%M%S"))
        except ValueError:
            pass
        outcome = ('Отменено' if result.get('cancelled') else
                   'UF2 готов' if result['kind'] == 'uf2' and result['code'] == 0 else
                   'Образ принят; запуск не подтверждён' if result.get('upload_outcome') == 'staged' else
                   'Результат устарел' if result.get('export_stale') else
                   'Файлы готовы' if result['kind'] == 'export' and result['code'] == 0 else
                   'Успешно' if result['code'] == 0 else 'Ошибка')
        item = self.history_tree.insert("", 0, values=(stamp, Path(result["project"]).name,
            (translate_text('Прошивка · ', self.language) + result.get('upload', {}).get('address', '')) if result['kind'] == 'upload' else
            ('UF2 · ' + result.get('fqbn', '')) if result['kind'] == 'uf2' else
            (translate_text('Экспорт прошивки · ', self.language) + result.get('fqbn', '')) if result['kind'] == 'export' else
            translate_text("Прогрев кэша" if result["kind"] == "warmup" else "Сборка", self.language),
            translate_text("%.2f с" % result["seconds"], self.language), translate_text(outcome, self.language)))
        self.history[item] = result

    def load_history(self):
        try:
            for line in (self.service.log_dir / "history.jsonl").read_text(encoding="utf-8").splitlines()[-100:]:
                try:
                    self.add_history(json.loads(line))
                except (ValueError, KeyError, TypeError):
                    continue
        except OSError:
            pass

    def open_history(self, _event=None):
        selection = self.history_tree.selection()
        result = self.history.get(selection[0]) if selection else None
        if result and result.get("log"):
            self.open_doc(Path(result["log"]), readonly=True)

    def open_diagnostic(self, _event=None):
        if _event is not None and getattr(_event, 'num', None) == 1:
            item = self.issues.identify_row(_event.y)
        else:
            selection = self.issues.selection()
            item = selection[0] if selection else None
        issue = self.diagnostics.get(item)
        if issue:
            if _event is not None and getattr(_event, 'num', None) == 1:
                self.issues.selection_set(item)
                self.issues.focus(item)
            self._open_issue(issue)
            return 'break'

    def open_output_diagnostic(self, event):
        index = self.output.index('@%d,%d' % (event.x, event.y))
        line = self.output.get(index + ' linestart', index + ' lineend')
        issue = diagnostic(line)
        if issue:
            self._open_issue(issue)
            return 'break'

    def _open_issue(self, issue):
        if not issue:
            return
        path = Path(issue["path"])
        if not path.is_absolute() and self.project:
            path = self.project / path
        if not path.is_file():
            self.set_status("Файл из сообщения компилятора недоступен: " + str(path))
            return
        doc = self.open_doc(path)
        if doc:
            doc.navigate("%d.%d" % (max(1, issue["line"]), max(0, issue["column"]-1)))

    def append_build_summary(self, result, label):
        """Show actual stage timings and the actionable failure reason at the end of output."""
        lines = ['\n%s · %s\n' % (translate_text(label, self.language), duration(result.get('total_seconds', result.get('seconds', 0)) or 0))]
        counts = self.diagnostic_counts
        lines.append('%s: %d  ·  %s: %d\n' % (translate_text('Ошибки', self.language), counts['error'],
                     translate_text('Предупреждения', self.language), counts['warning']))
        if self.memory:
            lines.append('  ·  '.join('%s: %s%%' % (name, self.memory[name])
                                      for name in ('Flash', 'RAM') if name in self.memory) + '\n')
        elif result.get('exact_build_cache_hit'):
            lines.append(translate_text('Показатели Flash и RAM недоступны', self.language) + '\n')
        if self.memory and result.get('exact_build_cache_hit'):
            for name in ('Flash', 'RAM'):
                if name not in self.memory:
                    lines.append(translate_text('Показатель %s недоступен', self.language) % name + '\n')
        for key, title in (('compile', 'Компиляция'), ('upload', 'Прошивка'),
                           ('validation', 'Проверка результата'), ('export', 'Экспорт')):
            if key == 'compile' and result.get('exact_build_cache_hit'):
                lines.append(translate_text('Компиляция · из кэша', self.language) + '\n')
                continue
            seconds = result.get(key + '_seconds') if key in ('compile', 'upload') else None
            if seconds is None:
                seconds = (result.get('stage_seconds') or {}).get(key)
            if isinstance(seconds, (int, float)):
                lines.append('%s  ·  %.2f с\n' % (translate_text(title, self.language), seconds))
        upload_status = (result.get('stage_status') or {}).get('upload')
        if result.get('kind') == 'upload' and upload_status in ('skipped', 'not_started'):
            lines.append(translate_text('Прошивка не выполнялась', self.language) + '\n')
        if result.get('failure_reason') and not result.get('cancelled'):
            lines.append('%s: %s\n' % (translate_text('Причина', self.language), result['failure_reason']))
        if result.get('log'):
            lines.append('%s: %s\n' % (translate_text('Полный журнал', self.language), result['log']))
        self.append_output(''.join(lines), 'error' if result.get('code') and not result.get('cancelled') else 'accent')

    def _report_cache_clear_result(self, result, dialog):
        bytes_removed = int(result.get('bytes_removed', 0)) if isinstance(result, dict) else 0
        freed_text = self._format_cache_size(bytes_removed)
        if isinstance(result, dict) and not result.get('ok', True):
            errors = result.get('errors') or []
            first_error = errors[0] if isinstance(errors, (list, tuple)) and errors else None
            if isinstance(first_error, dict):
                reason = first_error.get('error') or first_error.get('message')
            else:
                reason = first_error
            reason = str(reason).splitlines()[0].strip() if reason else ''
            if reason.startswith('Traceback'):
                reason = ''
            reason = reason[:300] or translate_text('Причина не указана.', self.language)
            result_message = ('Удалена только часть кэша. Освобождено: %s\nПричина: %s'
                              if bytes_removed > 0 else
                              'Очистка не выполнена. Освобождено: %s\nПричина: %s')
            messagebox.showerror(translate_text('Кэш сборки', self.language),
                translate_text(result_message, self.language) % (freed_text, reason), parent=dialog)
            return False
        success_text = translate_text('Кэш очищен. Освобождено: %s', self.language) % freed_text
        self.set_status(success_text)
        messagebox.showinfo(translate_text('Кэш сборки', self.language), success_text, parent=dialog)
        return True

    def settings_dialog(self):
        if not self.ensure_idle():
            return
        self.cancel_auto()
        try:
            current_paths = path_values(ROOT, self.config_data)
        except (OSError, ValueError) as exc:
            messagebox.showerror('Настройки', str(exc), parent=self)
            return
        dialog = tk.Toplevel(self)
        dialog.withdraw()
        dialog.title("Настройки · FLProg IDE")
        dialog.configure(bg=PANEL)
        dialog.transient(self)
        dialog.resizable(False, False)
        dialog_header(dialog, "Настройки", "Компилятор, каталоги и оформление.")
        footer = dialog_footer(dialog)
        body = dialog_body(dialog)
        book = ttk.Notebook(body)
        book.pack(fill='both', expand=True)
        build_page, paths_page, appearance_page = [tk.Frame(book, bg=PANEL, padx=16, pady=16) for _ in range(3)]
        book.add(build_page, text='Сборка')
        book.add(paths_page, text='Каталоги')
        book.add(appearance_page, text='Оформление')
        values = {'flprog_root': tk.StringVar(value=current_paths['flprog_root'])}
        filled_root = [current_paths['flprog_root'].strip()]
        root_hint = tk.StringVar(value=translate_text(
            'Выберите папку FLProg — четыре пути ниже заполнятся автоматически.', self.language))
        def fill_flprog_paths(force=False):
            selected = values['flprog_root'].get().strip()
            if not force and selected == filled_root[0]:
                return
            if not selected:
                filled_root[0] = ''
                root_hint.set(translate_text(
                    'Можно указать каталоги вручную. Изменения применятся после сохранения.', self.language))
                return
            detected = flprog_path_values(ROOT, selected)
            for key in FLPROG_DIRECTORIES:
                values[key].set(detected[key])
            if 'integration_dir' in values:
                values['integration_dir'].set(str(Path(detected['flprog_root']) / 'bin/FLProgIDE'))
            filled_root[0] = selected
            root_hint.set(translate_text(
                'Пути заполнены из FLProg. При необходимости измените их и сохраните настройки.', self.language))
        def root_changed(*_args):
            try:
                fill_flprog_paths()
            except (OSError, ValueError) as exc:
                root_hint.set(translate_text(str(exc), self.language))
        def browse(key, directory):
            current = resolve_path(ROOT, values[key].get())
            initial = current if directory else current.parent
            if not initial.is_dir():
                initial = ROOT
            if directory:
                selected = filedialog.askdirectory(parent=dialog, title='Выберите папку', initialdir=str(initial))
            else:
                selected = filedialog.askopenfilename(parent=dialog, title='Выберите файл', initialdir=str(initial))
            if selected:
                values[key].set(selected)
                if key == 'flprog_root':
                    try:
                        fill_flprog_paths(force=True)
                    except (OSError, ValueError) as exc:
                        messagebox.showerror('Папка FLProg', translate_text(str(exc), self.language), parent=dialog)
        self.label(paths_page, 'Папка FLProg', font=FONT_SMALL, fg=MUTED).grid(
            row=0, column=0, columnspan=2, sticky='w', pady=(0, 8))
        ttk.Entry(paths_page, textvariable=values['flprog_root'], width=66).grid(row=1, column=0, sticky='ew')
        ttk.Button(paths_page, text='Обзор…', command=lambda: browse('flprog_root', True)).grid(
            row=1, column=1, padx=(CONTROL_GAP, 0))
        self.label(paths_page, textvariable=root_hint, wraplength=610, justify='left', font=FONT_SMALL, fg=MUTED).grid(
            row=2, column=0, columnspan=2, sticky='w', pady=(8, 16))
        current_paths.setdefault('integration_dir', str(integration_directory(ROOT, self.config_data)))
        groups = [(build_page, [('arduino_cli', 'Инструмент сборки FLProg IDE'), ('cli_config', 'Файл конфигурации сборки'),
                               ('jobs', 'Параллельные процессы · 0 = авто по памяти и CPU')]),
                  (paths_page, [('packages_dir', 'Пакеты ядер — папка packages'),
                                ('flprog_libraries', 'Собственные библиотеки FLProg и RT_HW'),
                                ('ide_libraries', 'Библиотеки Arduino IDE'),
                                ('sketchbook_dir', 'Sketchbook — локальные платы и пользовательские библиотеки'),
                                ('integration_dir', 'Интеграция FLProg — start.bat, preferences.txt / preferenses.txt')])]
        for page, fields in groups:
            page.columnconfigure(0, weight=1)
            for row, (key, title) in enumerate(fields):
                grid_row = row*2 + (3 if page is paths_page else 0)
                self.label(page, title, font=FONT_SMALL, fg=MUTED).grid(row=grid_row, column=0, columnspan=2,
                    sticky='w', pady=(0 if row == 0 else 16, 8))
                values[key] = tk.StringVar(value=str(self.config_data['jobs'] if key == 'jobs' else current_paths[key]))
                ttk.Entry(page, textvariable=values[key], width=66).grid(row=grid_row+1, column=0, sticky='ew')
                if key != 'jobs':
                    ttk.Button(page, text='Обзор…', command=lambda k=key: browse(k, k not in ('arduino_cli', 'cli_config'))).grid(
                        row=grid_row+1, column=1, padx=(CONTROL_GAP, 0))
        values['flprog_root'].trace_add('write', root_changed)
        auto = tk.BooleanVar(value=bool(self.config_data.get("auto_build")))
        ttk.Checkbutton(build_page, text="Собирать автоматически через секунду после сохранения", variable=auto).grid(row=6, column=0, columnspan=2, sticky="w", pady=(20, 12))
        build_help = _local_message(self.language,
            "При 0 число процессов зависит от доступной памяти и CPU.\nПлату и её параметры выберите в меню «Платы».\nКэш повторно используется, если исходники не менялись.",
            "At 0, job count uses available memory and CPU.\nSelect and configure a board in the Boards menu.\nThe cache is reused when sources are unchanged.")
        self.label(build_page, build_help, justify="left", font=FONT_SMALL, fg=MUTED).grid(row=7, column=0, columnspan=2, sticky="w")
        self.label(build_page, 'Кэш сборки', font=FONT_HEADING).grid(row=8, column=0, columnspan=2, sticky='w', pady=(18, 6))
        cache_size_var = tk.StringVar(value=translate_text('Размер: неизвестен', self.language))
        cache_bytes = [None]
        cache_results = queue.Queue()
        cache_state = {'active': True, 'running': False, 'pending': False, 'job': None}
        def refresh_cache_size():
            if inspect_cache is None:
                cache_bytes[0] = None
                cache_size_var.set(translate_text('Размер: недоступен', self.language))
                return
            if not cache_state['active']:
                return
            if cache_state['running']:
                cache_state['pending'] = True
                return
            cache_state['running'] = True
            def worker():
                try:
                    details = inspect_cache(self.work_root)
                    if not details.get('ok', True):
                        raise OSError('Не удалось прочитать размеры всех кэшей.')
                    sizes = _cache_size_values(details)
                    cache_results.put(('ok', sizes))
                except Exception:
                    cache_results.put(('error', None))
            threading.Thread(target=worker, name='cache-size-inspection', daemon=True).start()
        def poll_cache_size():
            if not cache_state['active'] or not dialog.winfo_exists():
                return
            try:
                result, value = cache_results.get_nowait()
            except queue.Empty:
                cache_state['job'] = dialog.after(80, poll_cache_size)
                return
            cache_state['running'] = False
            if result == 'ok':
                cache_bytes[0] = sum(value.values())
                profiles_size = self._format_cache_size(value.get('shared_inputs', 0))
                compiler_size = self._format_cache_size(value.get('compiler', 0))
                artifacts_size = self._format_cache_size(value.get('exact_artifacts', 0))
                cache_size_var.set(translate_text('Общий размер кэшей: %s', self.language) %
                                   self._format_cache_size(cache_bytes[0]) +
                                   _local_message(self.language,
                                       ' (профили скетчей %s, компилятор %s, готовые сборки %s)',
                                       ' (sketch profiles %s, compiler %s, built firmware %s)') %
                                   (profiles_size, compiler_size, artifacts_size))
            else:
                cache_bytes[0] = None
                cache_size_var.set(translate_text('Размер: недоступен', self.language))
            if cache_state['pending']:
                cache_state['pending'] = False
                cache_state['job'] = dialog.after(0, refresh_cache_size)
            elif not cache_results.empty():
                cache_state['job'] = dialog.after(0, poll_cache_size)
        def cache_dialog_destroyed(event):
            if event.widget is not dialog:
                return
            cache_state['active'] = False
            if cache_state['job']:
                try:
                    dialog.after_cancel(cache_state['job'])
                except tk.TclError:
                    pass
        self.label(build_page, textvariable=cache_size_var, font=FONT_SMALL, fg=MUTED).grid(
            row=9, column=0, columnspan=2, sticky='w', pady=(0, 4))
        self.label(build_page, _local_message(self.language,
            'Старые профили и брошенные временные папки удаляются автоматически. Общий лимит компилятора выключен (0) по умолчанию; при включении первыми удаляются давно не использовавшиеся объекты, по три последних каждого типа сохраняются.',
            'Old profiles and abandoned temporary folders are removed automatically. The compiler cache limit is off (0) by default; when enabled, least recently used objects are removed first, keeping the three newest of each type.'),
                   wraplength=610, justify='left', font=FONT_SMALL, fg=MUTED).grid(
                       row=10, column=0, columnspan=2, sticky='w', pady=(0, 8))
        cache_limit_var = tk.StringVar(value=str(self.config_data.get('profile_cache_limit_mib', 1024)))
        cache_clear_state = {'active': False, 'button': None}
        def close_settings_dialog():
            if cache_clear_state['active']:
                messagebox.showinfo(translate_text('Кэш сборки', self.language),
                    _local_message(self.language, 'Дождитесь завершения очистки кэша.',
                                   'Wait for cache clearing to finish.'), parent=dialog)
                return
            dialog.destroy()
        dialog.protocol('WM_DELETE_WINDOW', close_settings_dialog)
        self.label(build_page, 'Лимит кэша проектов, МиБ', font=FONT_SMALL, fg=MUTED).grid(
            row=11, column=0, sticky='w', pady=(2, 6))
        ttk.Spinbox(build_page, from_=64, to=65536, increment=64,
                    textvariable=cache_limit_var, width=10).grid(row=11, column=1, sticky='w')
        total_cache_limit_var = tk.StringVar(value=str(self.config_data.get('total_cache_limit_mib', 0)))
        self.label(build_page, _local_message(self.language,
            'Общий лимит кэша, МиБ (0 — выкл.)', 'Total cache limit, MiB (0 disables)'),
            font=FONT_SMALL, fg=MUTED).grid(row=12, column=0, sticky='w', pady=(2, 6))
        ttk.Spinbox(build_page, from_=0, to=65536, increment=64,
                    textvariable=total_cache_limit_var, width=10).grid(row=12, column=1, sticky='w')
        def clear_build_cache():
            if cache_clear_state['active'] or self._cache_clear_active:
                return
            if self.busy or self.hardware_busy:
                messagebox.showwarning(translate_text('Кэш сборки', self.language),
                                       translate_text('Очистка недоступна во время сборки или операции с пакетами.', self.language),
                                       parent=dialog)
                return
            if clear_cache is None:
                messagebox.showerror(translate_text('Кэш сборки', self.language),
                                     translate_text('Обслуживание кэша недоступно.', self.language), parent=dialog)
                return
            measured_size = (self._format_cache_size(cache_bytes[0]) if cache_bytes[0] is not None
                             else translate_text('неизвестного размера', self.language))
            prompt = _local_message(self.language,
                'Очистить кэши компилятора, ядер, скетчей и готовых сборок размером %s?\nЭто сбросит ускорение следующих сборок.',
                'Clear the compiler, cached cores, sketch and built firmware caches (%s)?\nSubsequent builds will lose cached acceleration.') % measured_size
            if not messagebox.askyesno(translate_text('Очистить кэш сборки', self.language), prompt, parent=dialog):
                return
            self._cache_clear_active = True
            cache_clear_state['active'] = True
            cache_clear_btn.configure(state='disabled')
            cache_events = queue.Queue()

            def clear_worker():
                try:
                    cache_events.put(('done', clear_cache(self.work_root)))
                except Exception as exc:
                    cache_events.put(('error', str(exc)))

            threading.Thread(target=clear_worker, name='manual-cache-clear', daemon=True).start()

            def poll_clear():
                try:
                    kind, result = cache_events.get_nowait()
                except queue.Empty:
                    if self.winfo_exists():
                        self.after(80, poll_clear)
                    return
                cache_clear_state['active'] = False
                self._cache_clear_active = False
                dialog_exists = bool(dialog.winfo_exists())
                if dialog_exists:
                    cache_clear_btn.configure(state='normal' if clear_cache is not None else 'disabled')
                if not dialog_exists:
                    if self._close_after_background:
                        self._close_after_background = False
                        self.after(0, self.close_app)
                    return
                refresh_cache_size()
                if kind == 'error':
                    message = translate_text('Не удалось очистить кэш: %s', self.language) % result
                    messagebox.showerror(translate_text('Кэш сборки', self.language), message, parent=dialog)
                else:
                    self._report_cache_clear_result(result, dialog)
                if self._close_after_background:
                    self._close_after_background = False
                    self.after(0, self.close_app)

            self.after(80, poll_clear)

        cache_clear_btn = ttk.Button(build_page, text='Очистить кэш сборки', command=clear_build_cache,
                                     state='normal' if clear_cache is not None else 'disabled')
        cache_clear_state['button'] = cache_clear_btn
        cache_clear_btn.grid(row=13, column=0, sticky='w')
        dialog.bind('<Destroy>', cache_dialog_destroyed, add='+')
        self.label(appearance_page, 'Оформление FLProg IDE', font=FONT_HEADING).grid(row=0, column=0, columnspan=2, sticky='w', pady=(0, 16))
        self.label(appearance_page, 'Язык интерфейса', font=FONT_SMALL, fg=MUTED).grid(row=1, column=0, sticky='w', pady=6)
        language_labels = {code: translate_text(label, self.language)
                           for code, label in (('ru', 'Русский'), ('en', 'Английский'))}
        language_codes = {label: code for code, label in language_labels.items()}
        interface_language = tk.StringVar(value=language_labels[self.language])
        ttk.Combobox(appearance_page, textvariable=interface_language, values=list(language_labels.values()),
                     state='readonly', width=24).grid(row=1, column=1, sticky='w', padx=12)
        self.label(appearance_page, 'Цветовая схема', font=FONT_SMALL, fg=MUTED).grid(row=2, column=0, sticky='w', pady=6)
        theme_names = {'dark': 'Тёмная', 'night': 'Ночная', 'light': 'Светлая', 'white': 'Белая', 'black': 'Чёрная'}
        theme_labels = {code: translate_text(theme_names.get(code, code), self.language)
                        for code in THEMES}
        theme_codes = {label: code for code, label in theme_labels.items()}
        appearance_theme = tk.StringVar(value=theme_labels.get(self.appearance_profile.theme, theme_labels['dark']))
        ttk.Combobox(appearance_page, textvariable=appearance_theme, values=list(theme_labels.values()),
                     state='readonly', width=24).grid(row=2, column=1, sticky='w', padx=12)
        self.label(appearance_page, 'Размер шрифта интерфейса', font=FONT_SMALL, fg=MUTED).grid(row=3, column=0, sticky='w', pady=6)
        appearance_size = tk.IntVar(value=self.appearance_profile.ui_font_size)
        ttk.Combobox(appearance_page, textvariable=appearance_size, values=('9', '10', '11', '12', '13'),
                     state='readonly', width=8).grid(
            row=3, column=1, sticky='w', padx=12)
        self.label(appearance_page, 'Язык интерфейса применится сразу. Изменения параметров оформления применятся после перезапуска среды прошивки.',
                   wraplength=560, justify='left', font=FONT_SMALL, fg=MUTED).grid(
                       row=4, column=0, columnspan=2, sticky='w', pady=(16, 12))
        def reset_appearance():
            try:
                self.appearance_profile.reset_to_common()
            except (OSError, ValueError) as exc:
                message = translate_text('Не удалось сбросить профиль оформления: ', self.language)
                messagebox.showerror('Оформление', message + str(exc), parent=dialog)
                return
            appearance_theme.set(theme_labels.get(self.appearance_profile.theme, theme_labels['dark']))
            appearance_size.set(self.appearance_profile.ui_font_size)
            self.set_status('Оформление сброшено. Новые параметры применятся после перезапуска среды прошивки.')
        ttk.Button(appearance_page, text='Оформление по умолчанию', command=reset_appearance).grid(
            row=5, column=0, sticky='w', pady=(12, 0))
        self.label(paths_page, 'Рабочие данные, проекты, журналы, кэш и временные файлы: %s\nВ папке интеграции bin — start.bat, preferences.txt или preferenses.txt.\nПути применяются после сохранения. Относительные пути считаются от папки приложения.' % self.work_root,
                   justify='left', wraplength=610, font=FONT_SMALL, fg=MUTED).grid(row=13, column=0, columnspan=2, sticky='w', pady=(16, 0))
        def commit():
            if cache_clear_state['active']:
                close_settings_dialog()
                return
            try:
                jobs = int(values["jobs"].get())
                if not 0 <= jobs <= 256:
                    raise ValueError("Число процессов должно быть от 0 до 256.")
                profile_cache_limit_mib = int(cache_limit_var.get())
                if not 64 <= profile_cache_limit_mib <= 65536:
                    raise ValueError('Лимит кэша проектов должен быть от 64 до 65536 МиБ.')
                total_cache_limit_mib = int(total_cache_limit_var.get())
                if total_cache_limit_mib != 0 and not 64 <= total_cache_limit_mib <= 65536:
                    raise ValueError(_local_message(self.language,
                        'Общий лимит кэша должен быть 0 или от 64 до 65536 МиБ.',
                        'Total cache limit must be 0 or between 64 and 65536 MiB.'))
                fill_flprog_paths()
                updated = _save_dialog_paths_and_appearance(
                    ROOT, self.config_data, current_paths,
                    {key: var.get() for key, var in values.items() if key != 'jobs'},
                    self.appearance_profile, theme_codes[appearance_theme.get()],
                    int(appearance_size.get()))
            except (OSError, ValueError, KeyError, TypeError) as exc:
                messagebox.showerror("Настройки", str(exc), parent=dialog)
                return
            self.config_data.update(updated)
            self.config_data['jobs'] = jobs
            self.config_data["auto_build"] = auto.get()
            self.config_data['profile_cache_limit_mib'] = profile_cache_limit_mib
            self.config_data['total_cache_limit_mib'] = total_cache_limit_mib
            selected_language = language_codes[interface_language.get()]
            self.config_data['language'] = selected_language
            language_temp = None
            try:
                self.language_config_path.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(prefix=self.language_config_path.name + '.',
                        suffix='.tmp', dir=str(self.language_config_path.parent), delete=False,
                        mode='w', encoding='utf-8', newline='') as stream:
                    language_temp = Path(stream.name)
                    stream.write(json.dumps({'schema_version': 1, 'language': selected_language},
                                            ensure_ascii=False, indent=2))
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(str(language_temp), str(self.language_config_path))
                language_temp = None
            except OSError as exc:
                if language_temp:
                    try:
                        language_temp.unlink()
                    except OSError:
                        pass
                message = translate_text('Не удалось сохранить язык интерфейса: ', self.language)
                messagebox.showerror('Настройки', message + str(exc), parent=dialog)
                return
            self.apply_live_language(selected_language)
            self._board_service_key = None
            self.board_var.set(self.board_name())
            self.update_side_info()
            if not self.persist():
                messagebox.showerror('Настройки',
                    translate_text('Настройки не сохранены. Исправьте ошибку записи и повторите попытку.', self.language),
                    parent=dialog)
                return
            self.refresh_libraries()
            self.set_status('Настройки и пути к ядрам и библиотекам сохранены')
            dialog.destroy()
        ttk.Button(footer, text="Сохранить настройки", style="Accent.TButton", command=commit).pack(side="right")
        ttk.Button(footer, text="Отмена", command=close_settings_dialog).pack(side="right", padx=(0, CONTROL_GAP))
        dialog.bind('<Escape>', lambda e: close_settings_dialog())
        self.install_shortcuts(dialog)
        center_dialog(dialog, self)
        dialog.deiconify()
        dialog.grab_set()
        dialog.after_idle(refresh_cache_size)
        dialog.after_idle(poll_cache_size)


    def _register_window_group(self, event):
        if event.widget is self and self._window_group is None:
            from window_group import EditorWindowGroup
            try:
                self._window_group = EditorWindowGroup(self.winfo_id(), ROOT, self.work_root)
            except OSError as exc:
                self.append_output(str(exc) + '\n', 'error')

    def close_all_windows(self):
        if self._window_group is None:
            self.set_status(translate_text('Группа окон FLProg IDE недоступна', self.language))
            return
        try:
            self._window_group.request_peer_closes()
        except OSError as exc:
            self.append_output(str(exc) + '\n', 'error')
            return
        self.close_app()

    def close_app(self):
        if self._archive_job is not None or self._cache_clear_active:
            self._close_after_background = True
            if self._archive_job is not None:
                self._archive_job['cancel'].set()
                self.set_status('Отмена архивации перед закрытием; дождитесь завершения очистки временного файла.')
            else:
                self.set_status('Дождитесь завершения очистки кэша перед закрытием редактора')
            return
        if self.hardware_busy:
            self.set_status('Дождитесь завершения операции с пакетами перед закрытием')
            return
        if self.busy:
            self.set_status("Дождитесь завершения сборки или прошивки перед закрытием редактора")
            return
        if not self.confirm_documents():
            return
        if self._window_layout_save_job is not None:
            try:
                self.after_cancel(self._window_layout_save_job)
            except tk.TclError:
                pass
            self._window_layout_save_job = None
        layout = self._capture_window_layout()
        if layout is not None and layout != self.config_data.get('window_layout'):
            self.config_data['window_layout'] = layout
        if not self.persist():
            return
        if self._window_group is not None:
            self._window_group.unregister()
        self.cancel_chord()
        self.cancel_auto()
        self.after_cancel(self.poll_job)
        if getattr(self, '_lift_job', None):
            try:
                self.after_cancel(self._lift_job)
            except tk.TclError:
                pass
            self._lift_job = None
        if self._cache_prune_job:
            try:
                self.after_cancel(self._cache_prune_job)
            except tk.TclError:
                pass
            self._cache_prune_job = None
        self.destroy()
        if self.workspace_lease:
            self.workspace_lease.close()
        cleanup_transfers(self.work_root, keep=self.transfer_keep)

if __name__ == "__main__":
    import argparse
    if os.name == 'nt':
        import ctypes
        set_app_id = ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID
        set_app_id.argtypes = [ctypes.c_wchar_p]
        set_app_id.restype = ctypes.c_long
        result = set_app_id(WINDOWS_APP_ID)
        if result != 0:
            warnings.warn('FLProg IDE taskbar identity could not be set: %#x' % (result & 0xFFFFFFFF),
                          RuntimeWarning)
    parser = argparse.ArgumentParser(description=APP_TITLE)
    parser.add_argument('--project', type=Path, help='Arduino sketch to open')
    parser.add_argument('--fqbn', help='Board identifier including its options')
    parser.add_argument('--compile', action='store_true', help='Compile the explicitly supplied project on opening')
    parser.add_argument('--flprog-menu', action='store_true', help='Acknowledge a generated FLProg project')
    parser.add_argument('--launch-request-id', help='Unique FLProg launch request identifier')
    parser.add_argument('--launch-result', type=Path, help='Expected absolute JSON acknowledgement path')
    args = parser.parse_args()
    if args.compile and not args.project:
        parser.error('--compile requires --project')
    if args.flprog_menu and not args.project:
        parser.error('--flprog-menu requires --project')
    if bool(args.launch_request_id) != bool(args.launch_result):
        parser.error('--launch-request-id and --launch-result must be supplied together')
    if args.launch_result:
        try:
            if not args.project or not args.launch_result.is_absolute():
                raise ValueError('Launch acknowledgement requires --project and an absolute --launch-result.')
            args.launch_result = validate_launch_request(ROOT, args.launch_request_id, args.launch_result)
        except ValueError as exc:
            parser.error(str(exc))
    if args.project:
        try:
            args.project = sketch_path(args.project)
        except ValueError as exc:
            parser.error(str(exc))
    if args.fqbn:
        try:
            split_fqbn(args.fqbn)
        except ValueError as exc:
            parser.error(str(exc))
    studio = Studio(startup=args.project is None)
    opened = True
    if args.project:
        opened = studio.set_project(args.project)
    if opened and args.fqbn:
        base, _ = split_fqbn(args.fqbn)
        studio.apply_board_profile(args.fqbn, studio.board_labels.get(base, base))
    transfer = None
    if opened and args.flprog_menu:
        try:
            if args.launch_result:
                transfer = validate_transfer(studio.work_root, studio.project)
            else:
                transfer = acknowledge_transfer(studio.work_root, studio.project)
            profile = transfer.get('compilation') or {}
            if profile.get('fqbn') == transfer.get('fqbn') and profile.get('fqbn') != studio.config_data.get('fqbn'):
                studio.apply_board_profile(profile['fqbn'], profile.get('board_name') or profile['fqbn'])
            if transfer.get('rt_hw_headers_formatted'):
                studio.append_output('При импорте нормализованы только заголовки плат RT_HW; остальной C++ код не менялся.\n', 'muted')
            studio.config_data.setdefault('project_build_options', {})[str(studio.project.resolve()).casefold()] = {
                'warnings': profile.get('warnings', 'default'), 'verbose': profile.get('verbose', False)}
            studio.transfer_keep = transfer.get('keep_generated_projects', 10)
            if not studio.persist():
                opened = False
            elif not args.launch_result:
                cleanup_transfers(studio.work_root, keep=studio.transfer_keep, current=studio.project)
        except (OSError, ValueError, KeyError) as exc:
            opened = False
            messagebox.showerror('Передача из FLProg', str(exc), parent=studio)
    if opened and args.launch_result and not studio.persist():
        opened = False
    if args.launch_result:
        result_status = 'opened' if opened and studio.main_file and Path(studio.main_file).resolve() == args.project else 'error'
        result_payload = {
            'request_id': args.launch_request_id,
            'status': result_status,
            'project': str(args.project.resolve()),
            'fqbn': acknowledged_board_fqbn(result_status, studio.config_data.get('fqbn'), transfer),
        }
        if result_status == 'error':
            result_payload['error'] = 'Редактор не смог открыть выбранный проект или применить профиль.'
        try:
            with LaunchRequestLock(args.launch_result):
                if not args.launch_result.exists():
                    if result_status == 'opened' and args.flprog_menu and transfer is not None:
                        try:
                            # Record acceptance without deleting the source until
                            # the bridge has an exclusive opened acknowledgement.
                            transfer = acknowledge_transfer(studio.work_root, studio.project,
                                                            remove_source=False)
                            atomic_json_write(args.launch_result, result_payload, exclusive=True)
                            try:
                                transfer['source_removed'] = remove_received_source(transfer)
                                atomic_json_write(Path(studio.project).parent / 'handoff.json', transfer)
                                studio.transfer_keep = transfer.get('keep_generated_projects', 10)
                                cleanup_transfers(studio.work_root, keep=studio.transfer_keep,
                                                  current=studio.project)
                            except (OSError, ValueError, KeyError) as exc:
                                studio.append_output('Не удалось обновить запись передачи: %s\n' % exc, 'error')
                        except (OSError, ValueError, KeyError) as exc:
                            result_payload['status'] = 'error'
                            result_payload['error'] = ('Передача из FLProg не подтверждена: ' + str(exc))[:1000]
                            try:
                                atomic_json_write(args.launch_result, result_payload, exclusive=True)
                            except OSError:
                                pass
                            opened = False
                    else:
                        atomic_json_write(args.launch_result, result_payload, exclusive=True)
                else:
                    opened = False
                    studio.set_status('Запрос запуска уже завершён; источник передачи не изменён.')
        except (OSError, TimeoutError, ValueError) as exc:
            opened = False
            studio.set_status('Не удалось подтвердить открытие проекта: ' + str(exc))
    board_warning = transfer.get('board_warning') if opened and transfer else None
    defaults_warning = transfer.get('board_defaults_warning') if opened and transfer else None
    if board_warning:
        studio._unresolved_board_warning = str(board_warning)[:1000]
        studio.after(350, lambda: studio.warn_unmatched_board(board_warning))
    elif defaults_warning:
        studio._pending_legacy_confirmation = (transfer.get('compilation') or {}).get('legacy_confirmation')
        studio._legacy_defaults_warning = str(defaults_warning)[:1000]
        def show_defaults_warning():
            if not getattr(studio, '_legacy_defaults_warning', None):
                return
            studio.warn_board_defaults(defaults_warning)
            if args.compile:
                studio.start_build()
        studio.after(350, show_defaults_warning)
    elif opened and args.compile:
        studio.after(350, studio.start_build)
    studio.mainloop()
