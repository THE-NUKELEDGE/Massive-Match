from __future__ import annotations

import functools
import json
import os
from pathlib import Path
import tomllib

PACKAGE = Path(__file__).resolve().parent
RESOURCES = PACKAGE / 'resources'


def _data_dir() -> Path:
    if os.environ.get('MASSIVE_MATCH_HOME'):
        return Path(os.environ['MASSIVE_MATCH_HOME']).expanduser()
    portable = PACKAGE.parent / 'data'
    if portable.is_dir():
        return portable
    return Path(os.environ.get('LOCALAPPDATA') or Path.home() / 'AppData/Local') / 'MassiveMatch'


DATA = _data_dir()
SETTINGS = DATA / 'settings.json'
CONFIG = DATA / 'config.toml'


def _folder(variable, fallback) -> Path:
    return Path(os.environ.get(variable) or fallback)


PROGRAM_FILES = _folder('ProgramW6432', _folder('ProgramFiles', r'C:\Program Files'))
PROGRAM_FILES_X86 = _folder('ProgramFiles(x86)', r'C:\Program Files (x86)')
COMMON_FILES = _folder('CommonProgramW6432', PROGRAM_FILES / 'Common Files')
COMMON_FILES_X86 = _folder('CommonProgramFiles(x86)', PROGRAM_FILES_X86 / 'Common Files')
PROGRAM_DATA = _folder('ProgramData', r'C:\ProgramData')
LOCAL_APP_DATA = _folder('LOCALAPPDATA', Path.home() / 'AppData/Local')
APP_DATA = _folder('APPDATA', Path.home() / 'AppData/Roaming')


def registry(key: str, value: str, user=False) -> str | None:
    try:
        import winreg
        hive = winreg.HKEY_CURRENT_USER if user else winreg.HKEY_LOCAL_MACHINE
        with winreg.OpenKey(hive, key) as handle:
            return os.path.expandvars(str(winreg.QueryValueEx(handle, value)[0]))
    except (ImportError, OSError):
        return None


DOCUMENTS = Path(registry(r'Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders', 'Personal', user=True)
                 or Path.home() / 'Documents')


def write_json(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, indent=2), encoding='utf-8')
    temporary.replace(path)


def load_settings(path=None) -> dict:
    try:
        value = json.loads(Path(path or SETTINGS).read_text(encoding='utf-8'))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def update_settings(path=None, **changes) -> dict:
    settings = load_settings(path)
    settings.update(changes)
    write_json(Path(path or SETTINGS), settings)
    return settings


CONFIG_TEMPLATE = """\
# Massive Match configuration. Paths may use %VARIABLES%.
# Run `massive-match doctor` to see what was found.

# Extra folders to search for plugins, in addition to the standard VST2/VST3 folders.
vst_folders = []

[plugins]
# Use these when a plugin is installed somewhere unusual. Keys are synth names from `massive-match synths`.
# massive = 'D:\\VST\\Native Instruments\\Massive.dll'

[presets]
# Extra preset folders, searched in addition to each synth's installed libraries.
# vanguard = ['D:\\Presets\\Vanguard soundbanks']
"""


@functools.cache
def user_config() -> dict:
    try:
        return tomllib.loads(CONFIG.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f'Cannot read {CONFIG}: {exc}') from None


def write_config_template() -> Path:
    if not CONFIG.exists():
        CONFIG.parent.mkdir(parents=True, exist_ok=True)
        CONFIG.write_text(CONFIG_TEMPLATE, encoding='utf-8')
    return CONFIG


def _path(text) -> Path:
    return Path(os.path.expandvars(str(text))).expanduser()


def extra_presets(synth: str) -> list[Path]:
    value = user_config().get('presets', {}).get(synth, [])
    return [_path(p) for p in ([value] if isinstance(value, str) else value)]


def vst_folders() -> list[Path]:
    folders = [_path(p) for p in user_config().get('vst_folders', [])]
    for key in (r'SOFTWARE\VST', r'SOFTWARE\WOW6432Node\VST'):
        if registry(key, 'VSTPluginsPath'):
            folders.append(_path(registry(key, 'VSTPluginsPath')))
    for base in (COMMON_FILES, COMMON_FILES_X86):
        folders += [base / 'VST3', base / 'VST2', base / 'Steinberg/VST2']
    for base in (PROGRAM_FILES, PROGRAM_FILES_X86):
        folders += [base / 'Steinberg/VSTPlugins', base / 'VSTPlugins', base / 'Vstplugins']
    return list(dict.fromkeys(folders))


@functools.cache
def _installed_plugins() -> dict[str, Path]:
    found = {}
    for folder in vst_folders():
        for directory, subdirectories, files in os.walk(folder):
            bundles = [d for d in subdirectories if d.lower().endswith('.vst3')]
            subdirectories[:] = [d for d in subdirectories if d not in bundles]
            for name in bundles + [f for f in files if f.lower().endswith(('.dll', '.vst3'))]:
                found.setdefault(name.casefold(), Path(directory) / name)
    return found


def find_plugin(synth: str, *candidates: Path) -> Path:
    configured = user_config().get('plugins', {}).get(synth)
    if configured:
        return _path(configured)
    for candidate in candidates:
        if candidate.exists():
            return candidate
    for candidate in candidates:
        if candidate.name.casefold() in _installed_plugins():
            return _installed_plugins()[candidate.name.casefold()]
    return candidates[0]


def drives() -> list[Path]:
    return [Path(d) for d in os.listdrives()] if hasattr(os, 'listdrives') else []
