"""Settings dialog (Tkinter), run as its own process: `python -m blabble --settings`.

A separate process keeps Tk off the service's threads: asyncio + D-Bus on
Linux, pystray's worker on Windows, and macOS wants the GUI on the main
thread. The dialog writes only the fields the user changed into
config.toml (comments and hand edits survive via tomlkit); the service
reloads the file when this process exits.

Rarely-touched or list-shaped options (transformations, discard patterns,
tray icon names) stay file-only; "Open config file" is the way there.
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import font as tkfont
from tkinter import messagebox, ttk
from typing import Any

from . import config as config_mod

log = logging.getLogger(__name__)

IS_LINUX = sys.platform.startswith("linux")
IS_WINDOWS = sys.platform == "win32"

DEFAULT_MIC_LABEL = "System default"
HOTKEY_PRESETS = ["Ctrl+Shift+Space", "RightCtrl", "RightAlt", "RightShift"]
PASTE_METHODS = ["clipboard", "ydotool", "wtype"]


def input_devices() -> list[str]:
    """Input device names, as values that select exactly that device.

    sounddevice matches a name substring and errors when several devices
    match. Windows lists each mic once per host API (MME, DirectSound,
    WASAPI...), so ambiguous names get ", <host API>" appended, which
    sounddevice treats as an exact match.
    """
    try:
        import sounddevice as sd

        devices = sd.query_devices()
        hostapis = sd.query_hostapis()
    except Exception:
        log.exception("couldn't list audio devices")
        return []
    inputs = [d for d in devices if d["max_input_channels"] > 0]
    counts: dict[str, int] = {}
    for d in inputs:
        counts[d["name"]] = counts.get(d["name"], 0) + 1
    out: list[str] = []
    for d in inputs:
        name = d["name"]
        if counts[name] > 1:
            name = f"{name}, {hostapis[d['hostapi']]['name']}"
        if name not in out:
            out.append(name)
    return out


def open_in_editor(path) -> None:
    if not path.exists():
        config_mod.save_values({}, path)  # write the stub so there's something to open
    if IS_WINDOWS:
        os.startfile(path)  # noqa: S606 — opens with the .toml handler, else prompts
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-t", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


class SettingsDialog:
    def __init__(self, root: tk.Tk, cfg: config_mod.Config):
        self.root = root
        self.cfg = cfg
        self.saved = False
        # (section, key) -> (tk variable, converter from widget text to config value)
        self.fields: dict[tuple[str, str], tuple[tk.Variable, Any]] = {}
        self.labels: dict[tuple[str, str], str] = {}
        self.initial: dict[tuple[str, str], Any] = {}

        root.title("blabble settings")
        self.bold = tkfont.nametofont("TkDefaultFont").copy()
        self.bold.configure(weight="bold")
        root.resizable(False, False)

        outer = ttk.Frame(root, padding=12)
        outer.pack(fill="both", expand=True)

        notebook = ttk.Notebook(outer)
        notebook.pack(fill="both", expand=True)
        notebook.add(self._general_tab(notebook), text="General")
        notebook.add(self._audio_tab(notebook), text="Audio")
        notebook.add(self._advanced_tab(notebook), text="Advanced")

        buttons = ttk.Frame(outer, padding=(0, 12, 0, 0))
        buttons.pack(fill="x")
        ttk.Button(buttons, text="Open config file…", command=self._open_file).pack(side="left")
        ttk.Button(buttons, text="Save", command=self._save, default="active").pack(side="right")
        ttk.Button(buttons, text="Cancel", command=root.destroy).pack(side="right", padx=(0, 6))

        root.bind("<Escape>", lambda _e: root.destroy())
        root.bind("<Return>", lambda _e: self._save())

        for key, (var, conv) in self.fields.items():
            self.initial[key] = self._read(var, conv, quiet=True)

    # ---- tabs ---------------------------------------------------------

    def _general_tab(self, parent) -> ttk.Frame:
        f = self._tab(parent)
        c = self.cfg

        self._heading(f, "Transcription server")
        url = self._entry(f, "Server URL", ("server", "url"), c.server.url, _url, width=36)
        self.test_label = ttk.Label(f, text="")
        ttk.Button(f, text="Test connection", command=lambda: self._test_server(url.get())).grid(
            row=self._row(f), column=1, sticky="w", pady=(2, 0))
        self.test_label.grid(row=self._row(f, same=True), column=2, sticky="w", padx=(8, 0))

        self._heading(f, "Hotkey")
        if IS_LINUX:
            r = self._row(f)
            ttk.Label(f, text="Start/stop").grid(row=r, column=0, sticky="w", padx=(0, 12))
            ttk.Label(f, text="Set in KDE: System Settings > Shortcuts > blabble").grid(
                row=r, column=1, columnspan=2, sticky="w")
            ttk.Button(f, text="Open Shortcuts settings", command=_open_kde_shortcuts).grid(
                row=self._row(f), column=1, sticky="w", pady=(2, 0))
        else:
            var = tk.StringVar(value=c.hotkey.toggle)
            self.fields[("hotkey", "toggle")] = (var, _hotkey)
            self.labels[("hotkey", "toggle")] = "Hotkey"
            r = self._row(f)
            ttk.Label(f, text="Start/stop").grid(row=r, column=0, sticky="w", padx=(0, 12))
            ttk.Combobox(f, textvariable=var, values=HOTKEY_PRESETS, width=22).grid(
                row=r, column=1, sticky="w")
            self._hint(f, "A chord like Ctrl+Shift+Space, or RightCtrl / RightAlt / RightShift\n"
                          "to start and stop with a lone tap of that key.")

        self._heading(f, "Pasting")
        self._check(f, "Press Enter after pasting", ("paste", "press_enter_after"),
                    c.paste.press_enter_after)
        self._check(f, "Restore the clipboard after pasting", ("paste", "restore_clipboard"),
                    c.paste.restore_clipboard)
        if IS_LINUX:
            self._combo(f, "Paste method", ("paste", "method"), c.paste.method, PASTE_METHODS)
            self._hint(f, "clipboard is fastest; ydotool types key by key; wtype is for wlroots.")
        return f

    def _audio_tab(self, parent) -> ttk.Frame:
        f = self._tab(parent)
        c = self.cfg

        self._heading(f, "Microphone")
        devices = input_devices()
        current = c.recording.device
        if current and current not in devices:
            devices.insert(0, current)  # keep what's configured, even if unplugged
        var = tk.StringVar(value=current or DEFAULT_MIC_LABEL)
        self.fields[("recording", "device")] = (var, _device)
        r = self._row(f)
        ttk.Label(f, text="Input device").grid(row=r, column=0, sticky="w", padx=(0, 12))
        ttk.Combobox(f, textvariable=var, values=[DEFAULT_MIC_LABEL, *devices],
                     state="readonly", width=40).grid(row=r, column=1, columnspan=2, sticky="w")
        self._hint(f, "If the chosen device is missing (Bluetooth names drift), blabble\n"
                      "falls back to the system default.")

        self._heading(f, "Start/stop sounds")
        self._check(f, "Play sounds", ("sounds", "enabled"), c.sounds.enabled)
        vol = tk.DoubleVar(value=c.sounds.volume)
        self.fields[("sounds", "volume")] = (vol, lambda v: round(float(v), 2))
        r = self._row(f)
        ttk.Label(f, text="Volume").grid(row=r, column=0, sticky="w", padx=(0, 12))
        pct = ttk.Label(f, width=5)
        ttk.Scale(f, from_=0.0, to=1.0, variable=vol, length=200,
                  command=lambda v: pct.configure(text=f"{float(v):.0%}")).grid(row=r, column=1, sticky="w")
        pct.grid(row=r, column=2, sticky="w", padx=(8, 0))
        pct.configure(text=f"{c.sounds.volume:.0%}")

        self._heading(f, "Recording")
        self._entry(f, "Silence threshold", ("recording", "silence_rms_threshold"),
                    c.recording.silence_rms_threshold, _nonneg_float)
        self._hint(f, "Recordings quieter than this are skipped. The log shows each\n"
                      "recording's level, which helps pick a value.")
        self._entry(f, "Ignore taps shorter than (ms)", ("recording", "min_duration_ms"),
                    c.recording.min_duration_ms, _nonneg_int)
        self._entry(f, "Auto-stop after (seconds)", ("recording", "max_duration_sec"),
                    c.recording.max_duration_sec, _nonneg_int)
        self._hint(f, "0 turns auto-stop off.")
        return f

    def _advanced_tab(self, parent) -> ttk.Frame:
        f = self._tab(parent)
        c = self.cfg

        self._heading(f, "Server")
        self._entry(f, "Connect timeout (seconds)", ("server", "connect_timeout"),
                    c.server.connect_timeout, _pos_float)
        self._entry(f, "Read timeout (seconds)", ("server", "read_timeout"),
                    c.server.read_timeout, _pos_float)
        self._entry(f, "Retries", ("server", "retries"), c.server.retries, _nonneg_int)

        self._heading(f, "Recordings on disk")
        self._check(f, "Keep copies of recordings", ("recording", "keep_local_copies"),
                    c.recording.keep_local_copies)
        self._entry(f, "Copies to keep", ("recording", "max_local_copies"),
                    c.recording.max_local_copies, _pos_int)
        self._hint(f, f"Saved in {config_mod.RECORDINGS_DIR}")

        self._heading(f, "Everything else")
        self._hint(f, "Text transformations, discard patterns and tray icons are\n"
                      "edited in the config file (Open config file… below).")
        return f

    # ---- widget helpers -------------------------------------------------

    def _tab(self, parent) -> ttk.Frame:
        f = ttk.Frame(parent, padding=12)
        f.columnconfigure(2, weight=1)
        f._next_row = 0  # type: ignore[attr-defined]
        return f

    def _row(self, f, same: bool = False) -> int:
        if same:
            return f._next_row - 1
        f._next_row += 1
        return f._next_row - 1

    def _heading(self, f, text: str) -> None:
        r = self._row(f)
        ttk.Label(f, text=text, font=self.bold).grid(
            row=r, column=0, columnspan=3, sticky="w", pady=(10 if r else 0, 4))

    def _hint(self, f, text: str) -> None:
        ttk.Label(f, text=text, foreground="gray40").grid(
            row=self._row(f), column=1, columnspan=2, sticky="w", pady=(1, 2))

    def _entry(self, f, label, key, value, conv, width=10) -> tk.StringVar:
        var = tk.StringVar(value=str(value))
        self.fields[key] = (var, conv)
        self.labels[key] = label
        r = self._row(f)
        ttk.Label(f, text=label).grid(row=r, column=0, sticky="w", padx=(0, 12), pady=2)
        ttk.Entry(f, textvariable=var, width=width).grid(row=r, column=1, columnspan=2, sticky="w")
        return var

    def _check(self, f, label, key, value) -> None:
        var = tk.BooleanVar(value=value)
        self.fields[key] = (var, bool)
        ttk.Checkbutton(f, text=label, variable=var).grid(
            row=self._row(f), column=0, columnspan=3, sticky="w", pady=2)

    def _combo(self, f, label, key, value, options) -> None:
        var = tk.StringVar(value=value)
        self.fields[key] = (var, str)
        r = self._row(f)
        ttk.Label(f, text=label).grid(row=r, column=0, sticky="w", padx=(0, 12), pady=2)
        ttk.Combobox(f, textvariable=var, values=options, state="readonly", width=12).grid(
            row=r, column=1, sticky="w")

    # ---- actions ----------------------------------------------------------

    def _read(self, var, conv, quiet=False):
        try:
            return conv(var.get())
        except (ValueError, tk.TclError):
            if quiet:
                return None
            raise

    def _save(self) -> None:
        updates: dict[str, dict[str, Any]] = {}
        for (section, key), (var, conv) in self.fields.items():
            try:
                value = self._read(var, conv)
            except (ValueError, tk.TclError) as e:
                label = self.labels.get((section, key), key.replace("_", " ").capitalize())
                messagebox.showerror("blabble settings", f"{label}: {e}", parent=self.root)
                return
            if value != self.initial[(section, key)]:
                updates.setdefault(section, {})[key] = value
        if updates:
            try:
                config_mod.save_values(updates)
            except Exception as e:
                messagebox.showerror("blabble settings", f"Couldn't save the config file:\n{e}",
                                     parent=self.root)
                return
            self.saved = True
        self.root.destroy()

    def _open_file(self) -> None:
        try:
            open_in_editor(config_mod.CONFIG_PATH)
        except Exception as e:
            messagebox.showerror("blabble settings", f"Couldn't open the config file:\n{e}",
                                 parent=self.root)

    def _test_server(self, url: str) -> None:
        self.test_label.configure(text="Testing…", foreground="")
        result: list[tuple[str, str]] = []

        def work():
            import httpx

            try:
                r = httpx.get(url, timeout=5.0, follow_redirects=True)
                result.append((f"Reachable (HTTP {r.status_code})", "dark green"))
            except Exception as e:
                result.append((f"Failed: {type(e).__name__}", "firebrick"))

        def poll():
            if result:
                text, color = result[0]
                self.test_label.configure(text=text, foreground=color)
            else:
                self.root.after(100, poll)

        threading.Thread(target=work, daemon=True).start()
        poll()


# ---- converters: widget text -> config value (raise ValueError on bad input) ----

def _nonempty(v: str) -> str:
    v = v.strip()
    if not v:
        raise ValueError("can't be empty")
    return v


def _hotkey(v: str) -> str:
    v = _nonempty(v)
    if IS_WINDOWS:
        from pynput import keyboard

        from .platforms.windows.hotkey import _tap_key, _to_pynput

        if _tap_key(v) is None:
            try:
                keyboard.HotKey.parse(_to_pynput(v))
            except ValueError as e:
                raise ValueError(f"{v!r} isn't a key combination blabble understands ({e})")
    return v


def _device(v: str) -> str:
    return "" if v == DEFAULT_MIC_LABEL else v


def _nonneg_int(v) -> int:
    try:
        n = int(str(v).strip())
    except ValueError:
        raise ValueError("must be a whole number") from None
    if n < 0:
        raise ValueError("must be 0 or more")
    return n


def _pos_int(v) -> int:
    n = _nonneg_int(v)
    if n == 0:
        raise ValueError("must be more than 0")
    return n


def _nonneg_float(v) -> float:
    try:
        n = float(str(v).strip())
    except ValueError:
        raise ValueError("must be a number") from None
    if n < 0:
        raise ValueError("must be 0 or more")
    return n


def _pos_float(v) -> float:
    n = _nonneg_float(v)
    if n == 0:
        raise ValueError("must be more than 0")
    return n


def _open_kde_shortcuts() -> None:
    for cmd in (["systemsettings", "kcm_keys"], ["kcmshell6", "kcm_keys"]):
        try:
            subprocess.Popen(cmd)
            return
        except FileNotFoundError:
            continue


def _url(v: str) -> str:
    v = v.strip()
    if not v.startswith(("http://", "https://")):
        raise ValueError("must start with http:// or https://")
    return v


def run() -> int:
    """Show the dialog. Exit code 0 = saved, 1 = closed without saving."""
    if IS_WINDOWS:
        try:  # crisp text on high-DPI screens instead of bitmap-scaled blur
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    try:
        cfg = config_mod.load()
    except Exception as e:
        # A hand edit broke the file: say so, and still offer the way to fix it.
        root = tk.Tk()
        root.withdraw()
        if messagebox.askyesno("blabble settings",
                               f"config.toml couldn't be read:\n{e}\n\nOpen it to fix it?"):
            open_in_editor(config_mod.CONFIG_PATH)
        return 1
    root = tk.Tk()
    if IS_LINUX and "clam" in ttk.Style().theme_names():
        ttk.Style().theme_use("clam")  # Tk's Linux default theme looks dated
    dialog = SettingsDialog(root, cfg)
    root.mainloop()
    return 0 if dialog.saved else 1
