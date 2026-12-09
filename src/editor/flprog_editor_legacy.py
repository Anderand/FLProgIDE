"""Small Windows companion editor prototype for FLProg-generated Arduino sketches."""

from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import threading
import tkinter as tk
import uuid
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from localization import supported_locales, translate_text
from tk_localization import install_tk_translation


APP_NAME = "FLProg Editor Prototype"
PROJECT_ROOT = Path(__file__).resolve().parents[2]
CLI_PATH = PROJECT_ROOT / "tools" / "arduino-cli" / "arduino-cli.exe"
CLI_CONFIG = PROJECT_ROOT / "config" / "arduino-cli.yaml"
CONFIG_DIR = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "FLProgEditorPrototype"
CONFIG_PATH = CONFIG_DIR / "settings.json"
KEYWORDS = set("auto bool break case char class const continue default do double else enum extern false float for if int long namespace new nullptr private protected public return short signed sizeof static struct switch template this true typedef typename union unsigned using virtual void volatile while".split())


class Editor(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title(APP_NAME)
        self.geometry("1100x760")
        self.minsize(760, 520)
        self.config_data = self.load_config()
        self.language = self.load_language()
        install_tk_translation(self.language)
        self.sketch_file: Path | None = None
        self.build_thread: threading.Thread | None = None
        self.build_kind: str | None = None
        self.build_events: queue.Queue[tuple[str, str]] = queue.Queue()
        self.compile_after_id: str | None = None
        self.pending_save = False
        self.dirty = False
        self.make_ui()
        self.bind_all("<Control-s>", lambda _event: self.save_file())
        self.bind_all("<Control-o>", lambda _event: self.open_file())
        self.protocol("WM_DELETE_WINDOW", self.close_editor)
        self.after(100, self.poll_build_events)
        last_file = self.config_data.get("last_file")
        if last_file and Path(last_file).is_file():
            self.load_file(Path(last_file))

    @staticmethod
    def load_config() -> dict:
        try:
            return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"arduino_cli": str(CLI_PATH), "fqbn": "esp32:esp32:esp32s_dev_eis", "auto_build": True}

    @staticmethod
    def load_language() -> str:
        config_dir = PROJECT_ROOT / "config"
        if not (config_dir / "portable.json").is_file():
            config_dir = Path(os.environ.get("LOCALAPPDATA", str(PROJECT_ROOT))) / "FLP2Studio"
        try:
            data = json.loads((config_dir / "language.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return "ru"
        language = data.get("language") if isinstance(data, dict) else None
        return language if isinstance(language, str) and language in supported_locales() else "ru"

    def set_status(self, text: str) -> None:
        self.status_var.set(translate_text(text, self.language))

    def save_config(self) -> None:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        self.config_data["arduino_cli"] = self.cli_var.get().strip()
        self.config_data["fqbn"] = self.fqbn_var.get().strip()
        self.config_data["auto_build"] = self.auto_build_var.get()
        if self.sketch_file:
            self.config_data["last_file"] = str(self.sketch_file)
        CONFIG_PATH.write_text(json.dumps(self.config_data, ensure_ascii=False, indent=2), encoding="utf-8")

    def make_ui(self) -> None:
        toolbar = ttk.Frame(self, padding=(8, 8, 8, 4))
        toolbar.pack(fill="x")
        ttk.Button(toolbar, text="Открыть скетч…", command=self.open_file).pack(side="left")
        ttk.Button(toolbar, text="Сохранить", command=self.save_file).pack(side="left", padx=(6, 0))
        ttk.Button(toolbar, text="Собрать", command=self.compile_sketch).pack(side="left", padx=(6, 0))
        ttk.Button(toolbar, text="Подготовить библиотеки", command=self.precompile_libraries).pack(side="left", padx=(6, 0))
        self.status_var = tk.StringVar()
        self.set_status("Откройте .ino файл из проекта FLProg")
        ttk.Label(toolbar, textvariable=self.status_var).pack(side="right")

        settings = ttk.LabelFrame(self, text="Сборка", padding=8)
        settings.pack(fill="x", padx=8, pady=(4, 6))
        ttk.Label(settings, text="Arduino CLI:").grid(row=0, column=0, sticky="w")
        self.cli_var = tk.StringVar(value=self.config_data.get("arduino_cli", ""))
        ttk.Entry(settings, textvariable=self.cli_var).grid(row=0, column=1, sticky="ew", padx=6)
        ttk.Button(settings, text="Обзор…", command=self.choose_cli).grid(row=0, column=2)
        ttk.Label(settings, text="Плата (FQBN):").grid(row=1, column=0, sticky="w", pady=(6, 0))
        self.fqbn_var = tk.StringVar(value=self.config_data.get("fqbn", "arduino:avr:uno"))
        ttk.Entry(settings, textvariable=self.fqbn_var, width=38).grid(row=1, column=1, sticky="w", padx=6, pady=(6, 0))
        self.auto_build_var = tk.BooleanVar(value=self.config_data.get("auto_build", True))
        ttk.Checkbutton(settings, text="Фоновая сборка после сохранения", variable=self.auto_build_var, command=self.save_config).grid(row=1, column=2, sticky="w", pady=(6, 0))
        settings.columnconfigure(1, weight=1)

        self.path_var = tk.StringVar(value="")
        ttk.Label(self, textvariable=self.path_var, padding=(10, 0, 10, 5)).pack(fill="x")
        split = ttk.Panedwindow(self, orient="vertical")
        split.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        editor_frame = ttk.Frame(split)
        output_frame = ttk.LabelFrame(split, text="Вывод компилятора", padding=4)
        split.add(editor_frame, weight=4)
        split.add(output_frame, weight=1)

        self.editor = tk.Text(editor_frame, wrap="none", undo=True, font=("Consolas", 11),
                              background="#1e1e1e", foreground="#d4d4d4", insertbackground="white",
                              selectbackground="#264f78", tabs=(32,))
        yscroll = ttk.Scrollbar(editor_frame, orient="vertical", command=self.editor.yview)
        xscroll = ttk.Scrollbar(editor_frame, orient="horizontal", command=self.editor.xview)
        self.editor.configure(yscrollcommand=yscroll.set, xscrollcommand=xscroll.set)
        self.editor.grid(row=0, column=0, sticky="nsew")
        yscroll.grid(row=0, column=1, sticky="ns")
        xscroll.grid(row=1, column=0, sticky="ew")
        editor_frame.rowconfigure(0, weight=1)
        editor_frame.columnconfigure(0, weight=1)
        self.editor.tag_configure("keyword", foreground="#569cd6")
        self.editor.tag_configure("comment", foreground="#6a9955")
        self.editor.tag_configure("string", foreground="#ce9178")
        self.editor.tag_configure("number", foreground="#b5cea8")
        self.editor.bind("<<Modified>>", self.on_modified)

        self.output = tk.Text(output_frame, height=8, wrap="word", font=("Consolas", 9), state="disabled")
        output_scroll = ttk.Scrollbar(output_frame, orient="vertical", command=self.output.yview)
        self.output.configure(yscrollcommand=output_scroll.set)
        self.output.pack(side="left", fill="both", expand=True)
        output_scroll.pack(side="right", fill="y")

    def choose_cli(self) -> None:
        path = filedialog.askopenfilename(title="Выберите arduino-cli.exe", filetypes=[("Arduino CLI", "arduino-cli.exe"), ("Все файлы", "*.*")])
        if path:
            self.cli_var.set(path)
            self.save_config()

    def open_file(self) -> None:
        if self.build_kind == "prewarm":
            messagebox.showinfo("Подготовка библиотек", "Дождитесь окончания фоновой подготовки перед открытием другого скетча.")
            return
        path = filedialog.askopenfilename(title="Открыть сгенерированный скетч", filetypes=[("Arduino sketches", "*.ino"), ("C++ source", "*.cpp *.h *.hpp"), ("All files", "*.*")])
        if path:
            if self.dirty and not messagebox.askyesno("Несохранённые изменения", "Открыть другой файл и потерять текущие изменения?"):
                return
            self.load_file(Path(path))

    def load_file(self, path: Path) -> None:
        try:
            source = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError) as exc:
            messagebox.showerror("Не удалось открыть файл", str(exc))
            return
        self.sketch_file = path
        self.editor.delete("1.0", "end")
        self.editor.insert("1.0", source)
        self.editor.edit_modified(False)
        self.dirty = False
        self.path_var.set(str(path))
        self.set_status("Готово")
        self.save_config()
        self.highlight()

    def on_modified(self, _event=None) -> None:
        if not self.editor.edit_modified():
            return
        self.editor.edit_modified(False)
        self.dirty = True
        self.set_status("Изменён — Ctrl+S для сохранения")
        self.highlight()

    def highlight(self) -> None:
        content = self.editor.get("1.0", "end-1c")
        for tag in ("keyword", "comment", "string", "number"):
            self.editor.tag_remove(tag, "1.0", "end")
        patterns = (
            ("comment", r"//[^\n]*|/\*[\s\S]*?\*/"),
            ("string", r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\''),
            ("keyword", r"\b(?:" + "|".join(sorted(KEYWORDS)) + r")\b"),
            ("number", r"\b\d+(?:\.\d+)?\b"),
        )
        for tag, pattern in patterns:
            for match in re.finditer(pattern, content):
                start = f"1.0+{match.start()}c"
                end = f"1.0+{match.end()}c"
                self.editor.tag_add(tag, start, end)
        self.editor.tag_raise("comment")
        self.editor.tag_raise("string")

    def save_file(self, schedule_build: bool = True) -> bool:
        if self.build_kind == "prewarm":
            self.pending_save = True
            self.set_status("Подготовка библиотек идёт — сохраню после её завершения")
            return False
        if not self.sketch_file:
            self.open_file()
            if not self.sketch_file:
                return False
        try:
            with self.sketch_file.open("w", encoding="utf-8", newline="\n") as stream:
                stream.write(self.editor.get("1.0", "end-1c"))
        except OSError as exc:
            messagebox.showerror("Не удалось сохранить файл", str(exc))
            return False
        self.dirty = False
        self.set_status("Сохранено")
        self.save_config()
        if schedule_build and self.auto_build_var.get():
            if self.compile_after_id:
                self.after_cancel(self.compile_after_id)
            self.set_status("Сохранено — фоновая сборка через секунду…")
            self.compile_after_id = self.after(1000, self.compile_sketch)
        return True

    def append_output(self, text: str) -> None:
        self.output.configure(state="normal")
        self.output.insert("end", text)
        self.output.see("end")
        self.output.configure(state="disabled")

    def compile_sketch(self) -> None:
        self.compile_after_id = None
        if self.dirty:
            if not self.save_file(schedule_build=False) or self.dirty:
                return
        cli = self.cli_var.get().strip()
        fqbn = self.fqbn_var.get().strip()
        if not self.sketch_file or not cli or not Path(cli).is_file() or not fqbn:
            messagebox.showinfo("Настройка сборки", "Выберите скетч, укажите путь к arduino-cli.exe и задайте FQBN платы.")
            return
        if self.build_thread and self.build_thread.is_alive():
            self.set_status("Сборка уже выполняется; дождитесь её завершения")
            return
        self.save_config()
        project_dir = self.sketch_file.parent
        command = [cli, "compile", "--config-file", str(CLI_CONFIG), "--fqbn", fqbn, "--jobs", "0", str(project_dir)]
        self.remove_stale_prewarm_files(project_dir)
        self.append_output(f"\n> {' '.join(command)}\n")
        self.set_status("Компиляция в фоне…")
        self.build_kind = "compile"
        self.build_thread = threading.Thread(target=self.run_compile, args=(command, "compile", None), daemon=True)
        self.build_thread.start()

    def library_headers(self, source: str) -> list[str]:
        library_root = PROJECT_ROOT / "libraries"
        library_dirs = [path for path in library_root.iterdir() if path.is_dir()] if library_root.is_dir() else []
        headers: list[str] = []
        seen: set[str] = set()
        for match in re.finditer(r"(?m)^\s*#\s*include\s*[<\"]([^>\"]+)[>\"]", source):
            header = match.group(1).replace("/", os.sep)
            if header.lower() in seen:
                continue
            if any((lib / "src" / header).is_file() or (lib / header).is_file() for lib in library_dirs):
                headers.append(header.replace(os.sep, "/"))
                seen.add(header.lower())
        return headers

    @staticmethod
    def remove_stale_prewarm_files(project_dir: Path) -> None:
        marker = "// Generated by FLProg Editor for temporary library precompilation."
        for path in project_dir.glob("__flp2_prewarm_*.ino"):
            try:
                if path.read_text(encoding="utf-8", errors="replace").startswith(marker):
                    path.unlink()
            except OSError:
                pass

    def precompile_libraries(self) -> None:
        if self.compile_after_id:
            self.after_cancel(self.compile_after_id)
            self.compile_after_id = None
        if not self.sketch_file:
            messagebox.showinfo("Подготовка библиотек", "Сначала откройте .ino скетч проекта.")
            return
        if self.build_thread and self.build_thread.is_alive():
            self.set_status("Сборка уже выполняется; дождитесь её завершения")
            return
        if self.dirty and not self.save_file(schedule_build=False):
            return
        cli = self.cli_var.get().strip()
        fqbn = self.fqbn_var.get().strip()
        if not cli or not Path(cli).is_file() or not fqbn:
            messagebox.showinfo("Настройка сборки", "Укажите путь к arduino-cli.exe и FQBN платы.")
            return
        try:
            source = self.sketch_file.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError) as exc:
            messagebox.showerror("Подготовка библиотек", str(exc))
            return
        headers = self.library_headers(source)
        if not headers:
            messagebox.showinfo("Подготовка библиотек", "В скетче не найдены заголовки библиотек из C:\\FLP2\\libraries.")
            return

        project_dir = self.sketch_file.parent
        self.remove_stale_prewarm_files(project_dir)
        temp_file = project_dir / f"__flp2_prewarm_{uuid.uuid4().hex}.ino"
        marker = "// Generated by FLProg Editor for temporary library precompilation."
        try:
            temp_file.write_text(marker + "\n" + "".join(f"#include <{header}>\n" for header in headers), encoding="utf-8", newline="\n")
        except OSError as exc:
            messagebox.showerror("Подготовка библиотек", str(exc))
            return

        command = [cli, "compile", "--config-file", str(CLI_CONFIG), "--fqbn", fqbn, "--jobs", "0", str(project_dir)]
        self.save_config()
        message = translate_text("\n> Подготовка заголовков: %s\n", self.language)
        self.append_output((message % ", ".join(headers)) + f"> {' '.join(command)}\n")
        self.set_status("Библиотеки компилируются в фоне; редактирование можно продолжать")
        self.build_kind = "prewarm"
        self.build_thread = threading.Thread(target=self.run_compile, args=(command, "prewarm", temp_file), daemon=True)
        self.build_thread.start()

    def run_compile(self, command: list[str], task_kind: str, cleanup_path: Path | None) -> None:
        result: tuple[str, str]
        try:
            process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            assert process.stdout is not None
            for line in process.stdout:
                self.build_events.put(("output", line))
            code = process.wait()
            result = ("done", f"{task_kind}:{code}")
        except Exception as exc:
            result = ("error", f"{task_kind}:{exc}")
        finally:
            if cleanup_path:
                try:
                    cleanup_path.unlink(missing_ok=True)
                except OSError as exc:
                    message = translate_text("Не удалось удалить временный файл %s: %s\n", self.language)
                    self.build_events.put(("output", message % (cleanup_path, exc)))
        self.build_events.put(result)

    def close_editor(self) -> None:
        if self.build_kind == "prewarm":
            messagebox.showinfo("Подготовка библиотек", "Дождитесь окончания подготовки: временный файл скетча будет удалён автоматически.")
            return
        self.destroy()

    def poll_build_events(self) -> None:
        try:
            while True:
                kind, value = self.build_events.get_nowait()
                if kind == "output":
                    self.append_output(value)
                elif kind == "done":
                    task_kind, code = value.split(":", 1)
                    self.build_kind = None
                    if task_kind == "prewarm":
                        self.set_status("Подготовка библиотек завершена" if code == "0"
                                        else "Ошибка подготовки библиотек (код %s)" % code)
                    else:
                        self.set_status("Сборка завершена успешно" if code == "0"
                                        else "Ошибка сборки (код %s)" % code)
                    if self.pending_save:
                        self.pending_save = False
                        self.save_file()
                elif kind == "error":
                    task_kind, error = value.split(":", 1)
                    self.build_kind = None
                    self.set_status("Не удалось запустить сборку")
                    self.append_output(error + "\n")
                    if self.pending_save:
                        self.pending_save = False
                        self.save_file()
        except queue.Empty:
            pass
        self.after(100, self.poll_build_events)


if __name__ == "__main__":
    Editor().mainloop()
