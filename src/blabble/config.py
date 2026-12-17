import os
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


def _platform_paths() -> tuple[Path, Path]:
    """(config_dir, data_dir) per OS, following each platform's convention."""
    home = Path.home()
    if sys.platform == "win32":
        appdata = Path(os.environ.get("APPDATA", home / "AppData" / "Roaming"))
        local = Path(os.environ.get("LOCALAPPDATA", home / "AppData" / "Local"))
        return appdata / "blabble", local / "blabble"
    if sys.platform == "darwin":
        base = home / "Library" / "Application Support" / "blabble"
        return base, base
    # Linux / other POSIX
    xdg_config = Path(os.environ.get("XDG_CONFIG_HOME", home / ".config"))
    xdg_data = Path(os.environ.get("XDG_DATA_HOME", home / ".local" / "share"))
    return xdg_config / "blabble", xdg_data / "blabble"


CONFIG_DIR, LOCAL_DATA = _platform_paths()
CONFIG_PATH = CONFIG_DIR / "config.toml"
SOUNDS_DIR = LOCAL_DATA / "sounds"
RECORDINGS_DIR = LOCAL_DATA / "recordings"


def _default_hotkey() -> str:
    if sys.platform == "win32":
        # Win+Space is taken by Windows IME switcher; Ctrl+Shift+Space is free.
        return "Ctrl+Shift+Space"
    if sys.platform == "darwin":
        # Cmd+Space is Spotlight; Ctrl+Shift+Space avoids the system grabs.
        return "Ctrl+Shift+Space"
    # Linux: Meta+Space is the existing default and is portal-managed by KDE.
    return "Meta+Space"


def _default_recording_device() -> str:
    # Linux uses PulseAudio's "pulse" device explicitly; Win/Mac use the
    # system default mic ("" is normalized to None for sounddevice).
    return "pulse" if sys.platform.startswith("linux") else ""


def _default_paste_method() -> str:
    # Only meaningful on Linux today (clipboard/ydotool/wtype). Win/Mac
    # backends ignore this field — they have one canonical paste path.
    return "clipboard"


@dataclass
class ServerConfig:
    url: str = "http://localhost:8080"
    connect_timeout: float = 3.0      # fail fast if backend is unreachable
    read_timeout: float = 60.0        # how long to wait for transcription
    retries: int = 1                  # extra attempts on transient errors (0 = no retry)


DEFAULT_HALLUCINATION_PATTERNS = [
    r"^\s*\*[^*]+\*\s*$",           # *punch*, *cough*, *music*
    r"^\s*\[[^\]]+\]\s*$",          # [BLANK_AUDIO], [Music], [silence]
    r"^\s*\(\s*[^)]*\s*\)\s*$",     # ( ), (silence)
    r"^\s*Thanks?\s+for\s+watching.*$",
    r"^\s*Thank\s+you\.?\s*$",
    r"^\s*you\.?\s*$",
    r"^\s*\.?\s*$",                 # bare period or empty
]


@dataclass
class RecordingConfig:
    device: str = field(default_factory=_default_recording_device)
    sample_rate: int = 16000
    keep_local_copies: bool = False
    max_local_copies: int = 50
    silence_rms_threshold: float = 200.0
    min_duration_ms: int = 250
    max_duration_sec: int = 300
    discard_if_matches: list[str] = field(default_factory=lambda: list(DEFAULT_HALLUCINATION_PATTERNS))


@dataclass
class HotkeyConfig:
    toggle: str = field(default_factory=_default_hotkey)


@dataclass
class SoundsConfig:
    enabled: bool = True
    start: str = "auto"
    stop: str = "auto"
    volume: float = 0.5


@dataclass
class PasteConfig:
    method: str = field(default_factory=_default_paste_method)
    press_enter_after: bool = False
    restore_clipboard: bool = True
    restore_delay_ms: int = 400


@dataclass
class TrayConfig:
    enabled: bool = True
    icon_idle: str = "audio-input-microphone"
    icon_recording: str = "media-record"
    icon_error: str = "dialog-warning"


@dataclass
class TransformationCfg:
    name: str
    find: str
    replace: str
    regex: bool = False


@dataclass
class Config:
    server: ServerConfig = field(default_factory=ServerConfig)
    recording: RecordingConfig = field(default_factory=RecordingConfig)
    hotkey: HotkeyConfig = field(default_factory=HotkeyConfig)
    sounds: SoundsConfig = field(default_factory=SoundsConfig)
    paste: PasteConfig = field(default_factory=PasteConfig)
    tray: TrayConfig = field(default_factory=TrayConfig)
    transformations: list[TransformationCfg] = field(default_factory=list)


def load(path: Path = CONFIG_PATH) -> Config:
    if not path.exists():
        return Config()
    with path.open("rb") as f:
        raw = tomllib.load(f)

    return Config(
        server=ServerConfig(**raw.get("server", {})),
        recording=RecordingConfig(**raw.get("recording", {})),
        hotkey=HotkeyConfig(**raw.get("hotkey", {})),
        sounds=SoundsConfig(**raw.get("sounds", {})),
        paste=PasteConfig(**raw.get("paste", {})),
        tray=TrayConfig(**raw.get("tray", {})),
        transformations=[TransformationCfg(**t) for t in raw.get("transformations", [])],
    )


def save_values(updates: dict[str, dict[str, Any]], path: Path = CONFIG_PATH) -> None:
    """Write {section: {key: value}} into config.toml, keeping comments,
    layout and every key not named. Creates the file if it's missing."""
    import tomlkit  # only needed when writing; keeps startup imports lean

    if path.exists():
        doc = tomlkit.parse(path.read_text(encoding="utf-8"))
    else:
        doc = tomlkit.document()
        doc.add(tomlkit.comment("blabble config: keys left out use built-in defaults."))
        doc.add(tomlkit.comment("See config.toml.example in the repo for every option."))

    for section, values in updates.items():
        if section not in doc:
            doc.add(tomlkit.nl())
            doc.add(section, tomlkit.table())
        table = doc[section]
        for key, value in values.items():
            if key in table:
                _replace_keeping_comment(table, key, value)
            else:
                table.add(key, value)

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(tomlkit.dumps(doc), encoding="utf-8")
    os.replace(tmp, path)


def _replace_keeping_comment(table, key: str, value: Any) -> None:
    """Swap a value in place; keep its trailing comment in the same column."""
    import tomlkit

    old = table.item(key)  # table[key] unwraps bools to plain Python values
    new = tomlkit.item(value)
    comment = getattr(getattr(old, "trivia", None), "comment", "")
    if comment:
        width = len(old.as_string()) + len(old.trivia.comment_ws)
        new.trivia.comment = comment
        new.trivia.comment_ws = " " * max(1, width - len(new.as_string()))
    table[key] = new


def update_press_enter_after(value: bool, path: Path = CONFIG_PATH) -> None:
    save_values({"paste": {"press_enter_after": value}}, path)
