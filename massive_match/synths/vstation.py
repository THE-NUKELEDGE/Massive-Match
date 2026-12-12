from __future__ import annotations

from collections import Counter
from pathlib import Path
import re
import struct
import subprocess
import sys
import tempfile
import time

import numpy as np

from .. import config, core, winutil
from .base import Backend, PluginRenderer, Preset, unique


VSTATION_RECORD, VSTATION_NAME = 128, 21
VSTATION_CURRENT = 10


def vstation_bank(data: bytes):
    if len(data) < 160 or data[:4] != b'CcnK' or data[8:12] != b'FBCh' or data[16:20] != b'NvS0':
        raise ValueError('Not a Novation V-Station bank.')
    count, size = struct.unpack('>i', data[24:28])[0], struct.unpack('>i', data[156:160])[0]
    chunk = data[160:160 + size]
    if (count <= 0 or len(chunk) != size or chunk[:4] != b'tffp'
            or size != VSTATION_CURRENT + 1 + count * (VSTATION_RECORD + VSTATION_NAME) + 7):
        raise ValueError('Unsupported or truncated V-Station bank.')
    start, names = VSTATION_CURRENT + 1, VSTATION_CURRENT + 1 + count * VSTATION_RECORD
    records = [chunk[start + VSTATION_RECORD * i:start + VSTATION_RECORD * (i + 1)] for i in range(count)]
    labels = [chunk[names + VSTATION_NAME * i:names + VSTATION_NAME * (i + 1)].split(b'\0')[0].decode('latin-1').strip()
              for i in range(count)]
    return data[:160 + start], records, labels, chunk[names + count * VSTATION_NAME:]


def vstation_with_program(template: bytes, record: bytes) -> bytes:
    header, records, labels, tail = vstation_bank(template)
    if len(record) != VSTATION_RECORD or max(record) > 0x7f:
        raise ValueError('Not a V-Station program.')
    header = bytearray(header)
    header[160 + VSTATION_CURRENT] = 0
    return (bytes(header) + record + b''.join(records[1:])
            + b''.join(name.encode('latin-1')[:VSTATION_NAME - 1].ljust(VSTATION_NAME, b'\0') for name in labels) + tail)


def vstation_category(name):
    category = re.sub(r'\s*\d+$', '', name).strip()
    return category if category and category.casefold() != 'user' else 'Uncategorized'


def save_factory_bank(plugin, output):
    import dawdreamer as dd
    winutil.keep_windows_inactive()
    engine = dd.RenderEngine(44100, 512)
    processor = engine.make_plugin_processor('vstation', str(plugin))
    engine.load_graph([(processor, [])])
    winutil.silence_module(Path(plugin).name)
    processor.save_state(str(output))


class VStationBackend(Backend):
    name, label = 'vstation', 'Novation V-Station'
    plugin_paths = (config.PROGRAM_FILES / 'Steinberg/VSTPlugins/V-Station.dll',)
    extensions = ('.dll', '.fxb')
    version = 'vstation-slot1-v1'

    def library_roots(self):
        return [self.plugin]

    def factory_bank(self):
        with tempfile.TemporaryDirectory(prefix='massive-match-vstation-catalog-') as temp:
            output = Path(temp) / 'factory.fxb'
            result = subprocess.run([sys.executable, '-m', __name__, str(self.plugin), str(output)],
                                    cwd=str(config.PACKAGE.parent), capture_output=True, text=True,
                                    stdin=subprocess.DEVNULL, timeout=120, creationflags=winutil.NO_WINDOW,
                                    startupinfo=winutil.quiet_startupinfo())
            if result.returncode or not output.exists():
                raise RuntimeError('V-Station factory bank could not be read: ' + (result.stderr or result.stdout)[-2000:])
            return output.read_bytes()

    def discover(self, roots=None):
        files = list(self.files(roots))
        sources = [(path, None) for path in files if path.suffix.lower() == '.fxb']
        if self.plugin.resolve() in files:
            sources.insert(0, (self.plugin.resolve(), self.factory_bank()))
        presets, seen, counts = [], set(), Counter()
        blank = None
        for path, data in sources:
            try:
                _, records, labels, _ = vstation_bank(data if data is not None else path.read_bytes())
            except (ValueError, OSError):
                counts['not a V-Station bank'] += 1
                continue
            if data is not None:
                blank = Counter(records).most_common(1)[0][0]
            factory = data is not None
            for index, (record, name) in enumerate(zip(records, labels)):
                if record == blank:
                    counts['empty slot'] += 1
                elif max(record) > 0x7f:
                    counts['invalid'] += 1
                elif record in seen:
                    counts['duplicate'] += 1
                else:
                    seen.add(record)
                    counts['usable'] += 1
                    library = 'Factory' if factory else path.stem
                    presets.append(Preset(name or f'Program {index + 1}', f'{path}#{index + 1}', str(path),
                                          f'{library} #{index + 1}', payload=record, library=library,
                                          categories=(vstation_category(name),)))
        self.discovery_stats = dict(counts)
        return unique(presets)

    def open(self, spec):
        return VStationRenderer(spec, self)


class VStationRenderer(PluginRenderer):
    READY_TIMEOUT = 15.0
    DRAIN_LIMIT = 10.0

    def __init__(self, spec, backend):
        super().__init__(spec, backend.plugin, 'vstation')
        winutil.silence_module(backend.plugin.name)
        self.template = self.save_state().read_bytes()
        records = vstation_bank(self.template)[1]
        self.blank = self.file('blank.fxb')
        self.blank.write_bytes(vstation_with_program(self.template, Counter(records).most_common(1)[0][0]))
        self.wait_until_ready()

    def wait_until_ready(self):
        end = time.monotonic() + self.READY_TIMEOUT
        while time.monotonic() < end:
            self.plugin.clear_midi()
            self.plugin.add_midi_note(60, 100, 0.0, 0.1)
            self.run(.2)
            if np.max(np.abs(self.engine.get_audio())) > 1e-3:
                self.plugin.clear_midi()
                return
            winutil.pump_messages(.1)
        raise RuntimeError('V-Station stayed silent. Open it once in a DAW to check that it is activated.')

    def drain(self):
        self.load_state(self.blank)
        self.plugin.clear_midi()
        for _ in range(int(self.DRAIN_LIMIT / .1)):
            self.run(.1)
            if np.max(np.abs(self.engine.get_audio())) < 3e-4:
                return
        raise RuntimeError('V-Station did not fall silent before the next patch.')

    def render(self, preset):
        record = preset.read()
        self.drain()
        self.load_state(vstation_with_program(self.template, record))
        return self.play(), core.sha(record)


if __name__ == '__main__':
    save_factory_bank(Path(sys.argv[1]), sys.argv[2])
