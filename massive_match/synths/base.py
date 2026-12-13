from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import queue
import struct
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET

import numpy as np

from .. import config, core, winutil


@dataclass(frozen=True)
class Preset:
    name: str
    key: str
    source: str
    bank: str
    offset: int = -1
    size: int = 0
    payload: bytes = b''
    library: str = 'User'
    categories: tuple[str, ...] = ('Uncategorized',)

    def read(self) -> bytes:
        if self.payload:
            return self.payload
        if self.offset < 0:
            return Path(self.source).read_bytes()
        with open(self.source, 'rb') as stream:
            stream.seek(self.offset)
            data = stream.read(self.size)
        if len(data) != self.size:
            raise ValueError('Preset library is truncated.')
        return data


def file_identity(path: Path) -> str:
    stat = Path(path).stat()
    return f'{Path(path).name}:{stat.st_size}:{int(stat.st_mtime)}'


def unique(presets):
    found = {}
    for preset in presets:
        found.setdefault(preset.key.casefold(), preset)
    return sorted(found.values(), key=lambda p: (p.name.casefold(), p.key.casefold()))


def select_presets(presets, library='', category=''):
    return [p for p in presets if (not library or p.library == library)
            and (not category or category in p.categories)]


class Backend:
    name = ''
    label = ''
    plugin_paths: tuple = ()
    extensions: tuple = ()
    version = ''
    workers = 4
    discovery_stats: dict = {}
    progress = None

    def __init__(self):
        self.options = {}

    @property
    def plugin(self) -> Path:
        return config.find_plugin(self.name, *self.plugin_paths)

    def problem(self) -> str | None:
        if not self.plugin.exists():
            return (f'{self.label} was not found (expected {self.plugin}). If it is installed elsewhere, add '
                    f"{self.name} = '<path>' under [plugins] in {config.CONFIG}.")
        return None

    def identity(self):
        return file_identity(self.plugin) + (':' + self.version if self.version else '')

    def library_roots(self) -> list[Path]:
        return []

    def roots(self, roots=None) -> list[Path]:
        return [Path(r) for r in (roots or [*self.library_roots(), *config.extra_presets(self.name)])]

    def files(self, roots=None):
        for root in self.roots(roots):
            if root.is_file():
                yield root.resolve()
            elif root.is_dir():
                for path in root.rglob('*'):
                    if path.suffix.lower() in self.extensions and path.is_file():
                        yield path.resolve()

    def discover(self, roots=None) -> list[Preset]:
        raise NotImplementedError

    def prepare(self):
        return None

    def open(self, spec):
        raise NotImplementedError


JUCE_BASE64 = '.ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+'


def juce_base64(data: bytes) -> str:
    accumulator = bits = 0
    out = []
    for value in data:
        accumulator |= value << bits
        bits += 8
        while bits >= 6:
            out.append(JUCE_BASE64[accumulator & 63])
            accumulator >>= 6
            bits -= 6
    if bits:
        out.append(JUCE_BASE64[accumulator & 63])
    return f'{len(data)}.' + ''.join(out)


def juce_unbase64(text: str) -> bytes:
    count, _, encoded = text.partition('.')
    accumulator = bits = 0
    out = bytearray()
    for ch in encoded:
        accumulator |= JUCE_BASE64.index(ch) << bits
        bits += 6
        while bits >= 8:
            out.append(accumulator & 255)
            accumulator >>= 8
            bits -= 8
    return bytes(out[:int(count)])


class VST3State:

    def __init__(self, template: bytes):
        if template[:4] != b'VC2!':
            raise ValueError('Unexpected VST3 state layout.')
        size = struct.unpack_from('<I', template, 4)[0]
        self.xml = template[8:8 + size].rstrip(b'\0')
        self.trailer = template[8 + size:]
        if ET.fromstring(self.xml).find('IComponent') is None:
            raise ValueError('VST3 state has no component block.')

    def component(self) -> bytes:
        return juce_unbase64(ET.fromstring(self.xml).find('IComponent').text)

    def with_component(self, component: bytes) -> bytes:
        root = ET.fromstring(self.xml)
        root.find('IComponent').text = juce_base64(component)
        xml = ET.tostring(root, encoding='utf-8', xml_declaration=True)
        return b'VC2!' + struct.pack('<I', len(xml)) + xml + self.trailer


def fxp(vst_id: bytes | int, chunk: bytes, name: bytes = b'') -> bytes:
    vst_id = vst_id if isinstance(vst_id, bytes) else struct.pack('>I', vst_id)
    return struct.pack('>4sI4sI4sII28sI', b'CcnK', 52 + len(chunk), b'FPCh', 1, vst_id, 1, 1, name[:27], len(chunk)) + chunk


class PluginRenderer:
    PREROLL = .5
    SILENCE = 1e-4

    def __init__(self, spec, plugin, name='synth'):
        import dawdreamer as dd
        winutil.keep_windows_inactive()
        spec.validate()
        self.spec = spec
        self.notes, self.duration = core.midi_notes(spec)
        self.engine = dd.RenderEngine(spec.rate, 512)
        self.engine.set_bpm(spec.bpm)
        self.plugin = self.engine.make_plugin_processor(name, str(plugin))
        self.engine.load_graph([(self.plugin, [])])
        self.temp = tempfile.TemporaryDirectory(prefix=f'massive-match-{name}-')

    def file(self, name) -> Path:
        return Path(self.temp.name) / name

    def save_state(self, name='initial.state') -> Path:
        path = self.file(name)
        self.plugin.save_state(str(path))
        return path

    def load_state(self, state: bytes | Path):
        if isinstance(state, bytes):
            path = self.file('load.state')
            path.write_bytes(state)
            state = path
        self.plugin.load_state(str(state))

    def run(self, seconds, what='Audio rendering'):
        if not self.engine.render(seconds):
            raise RuntimeError(f'{what} failed.')

    def send_midi(self, *messages):
        import mido
        midi = mido.MidiFile()
        midi.tracks.append(mido.MidiTrack(messages))
        path = self.file('select.mid')
        midi.save(path)
        self.plugin.clear_midi()
        if not self.plugin.load_midi(str(path), all_events=True):
            raise RuntimeError('Host rejected the program selection.')
        self.run(.05, 'Program selection')
        self.plugin.clear_midi()

    def play(self, settle=None):
        self.plugin.clear_midi()
        if self.PREROLL:
            self.run(self.PREROLL)
        if settle:
            settle()
        for note in self.notes:
            self.plugin.add_midi_note(*note)
        self.run(self.duration)
        self.plugin.clear_midi()
        audio = self.engine.get_audio().T.copy()
        if not audio.size or not np.isfinite(audio).all():
            raise RuntimeError('Plugin produced invalid audio.')
        if np.max(np.abs(audio)) < self.SILENCE:
            raise ValueError('Silent render at these notes/velocities.')
        return audio

    def close(self):
        self.engine.load_graph([])
        self.plugin = self.engine = None
        self.temp.cleanup()


class HelperProcess:

    def __init__(self, command, name, log: Path, cwd=None):
        self.name = name
        with open(log, 'ab') as stream:
            self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stream,
                                            cwd=cwd, creationflags=winutil.NO_WINDOW,
                                            startupinfo=winutil.quiet_startupinfo())
        self.replies = queue.Queue()
        threading.Thread(target=self._read, args=(self.process.stdout, self.replies), daemon=True).start()

    @staticmethod
    def _read(stream, replies):
        for line in stream:
            replies.put(line)
        replies.put(None)

    def ask(self, request, timeout, abort=None):
        self.process.stdin.write((json.dumps(request) + '\n').encode())
        self.process.stdin.flush()
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.stop()
                raise RuntimeError(f'{self.name} host timed out; restarting it.')
            try:
                line = self.replies.get(timeout=min(.1, remaining) if abort else remaining)
                break
            except queue.Empty:
                message = abort() if abort else None
                if message:
                    self.stop(kill=True)
                    raise ValueError(message)
        if line is None:
            self.stop()
            raise RuntimeError(f'{self.name} host exited unexpectedly; restarting it.')
        reply = json.loads(line)
        if not reply.get('ok'):
            if reply.get('fatal'):
                self.stop(kill=True)
                raise RuntimeError(f'{self.name} crashed on this patch; restarting it. ' + reply.get('error', ''))
            raise RuntimeError(reply.get('error', f'{self.name} host error.'))
        return reply

    def running(self):
        return self.process is not None

    def stop(self, kill=False):
        process, self.process = self.process, None
        if process is None:
            return
        if process.poll() is None:
            try:
                if kill:
                    raise OSError
                process.stdin.write(b'{"cmd": "quit"}\n')
                process.stdin.flush()
                process.wait(10)
            except (OSError, subprocess.TimeoutExpired):
                process.kill()
                process.wait()
        for stream in (process.stdin, process.stdout):
            try:
                stream.close()
            except OSError:
                pass


def python32() -> Path:
    for candidate in (config.DATA / 'python32/python.exe', config.PACKAGE.parent / 'runtime/python32/python.exe'):
        if candidate.exists():
            return candidate
    raise RuntimeError('The 32-bit Python runtime for 32-bit plugins is missing; run `massive-match setup`.')


class HostedRenderer:
    KIND, NAME, SUFFIX = '', '', ''
    X86 = True
    TIMEOUT = 90
    RECYCLE = 250
    SETTLES = (.3, .3)
    SILENT_MESSAGE = 'Silent render at these notes/velocities.'

    def __init__(self, spec, plugin):
        spec.validate()
        self.spec, self.plugin = spec, Path(plugin)
        self.notes, self.duration = core.midi_notes(spec)
        self.temp = tempfile.TemporaryDirectory(prefix=f'massive-match-{self.KIND}-')
        self.host = None
        self.count = 0
        self.start()

    def init_options(self):
        return {}

    def start(self):
        if self.host:
            self.host.stop()
        interpreter = python32() if self.X86 else Path(sys.executable)
        self.host = HelperProcess([str(interpreter), '-u', str(config.PACKAGE / 'plugin_host.py')], self.NAME,
                                  Path(self.temp.name) / 'helper.log', cwd=str(self.plugin.parent))
        self.host.ask({'cmd': 'init', 'dll': str(self.plugin), 'kind': self.KIND, 'rate': self.spec.rate,
                       'bpm': self.spec.bpm, 'dependency_dir': self.temp.name, **self.init_options()}, 60, self.abort)
        self.count = 0

    def abort(self):
        return None

    def close(self):
        if self.host:
            self.host.stop()
        self.temp.cleanup()

    def prepare(self, preset) -> bytes:
        return preset.read()

    def render(self, preset):
        data = self.prepare(preset)
        if not self.host.running() or self.count >= self.RECYCLE:
            self.start()
        self.count += 1
        source, target = Path(self.temp.name) / ('preset' + self.SUFFIX), Path(self.temp.name) / 'render.f32'
        source.write_bytes(data)
        for settle in self.SETTLES:
            reply = self.host.ask({'cmd': 'render', 'preset': str(source), 'notes': self.notes,
                                   'duration': self.duration, 'out': str(target), 'settle': settle},
                                  self.TIMEOUT, self.abort)
            audio = np.fromfile(target, dtype=np.float32).reshape(2, reply['frames']).T.copy()
            if audio.size and np.isfinite(audio).all() and np.max(np.abs(audio)) >= 1e-3:
                return audio, self.fingerprint(data, reply)
        if audio.size == 0 or not np.isfinite(audio).all():
            raise RuntimeError('Plugin produced invalid audio.')
        raise ValueError(self.SILENT_MESSAGE)

    def fingerprint(self, data, reply):
        return core.sha(data)
