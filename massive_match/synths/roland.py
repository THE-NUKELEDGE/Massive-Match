from __future__ import annotations

from dataclasses import asdict
import json
from pathlib import Path
import struct
import sys
import tempfile
import xml.etree.ElementTree as ET

import numpy as np

from .. import config, core, winutil
from .base import Backend, HelperProcess, PluginRenderer, Preset, VST3State, file_identity, unique

RECORD_SIZE = 23255
CATEGORIES = ('Uncategorized', 'Acoustic Piano', 'Electric Piano', 'Keyboards', 'Bell',
              'Mallet', 'Organ', 'Accordion', 'Harmonica', 'Acoustic Guitar', 'Electric Guitar',
              'Distorted Guitar', 'Bass', 'Synth Bass', 'Strings', 'Orchestra', 'Hit & Stab',
              'Wind', 'Flute', 'Acoustic Brass', 'Synth Brass', 'Sax', 'Hard Lead', 'Soft Lead',
              'Techno Synth', 'Pulsating', 'Synth FX', 'Other Synth', 'Bright Pad', 'Soft Pad',
              'Vox', 'Plucked', 'Ethnic', 'Fretted', 'Percussion', 'Sound FX', 'Beat & Groove',
              'Drums', 'Combination')


def address(text):
    value = 0
    for part in text.split():
        value = value * 128 + int(part, 16)
    return value


class RolandLayout:
    def __init__(self, path):
        root = ET.parse(path).getroot()
        types = {t.findtext('type'): t for t in root.findall('structType')}
        self.fields = []
        position = 12

        def walk(typename, base):
            nonlocal position
            node = types[typename]
            offset = 0
            if node.findall('struct'):
                for child in node.findall('struct'):
                    for item in child.findall('address') or [None]:
                        if item is not None:
                            offset = address(item.text)
                        offset += walk(child.findtext('type'), base + offset)
            else:
                for field in node.findall('value'):
                    if field.findtext('address'):
                        offset = address(field.findtext('address'))
                    kind = field.findtext('type', 'int1x7')
                    if kind == 'stringNx7':
                        count, bits = address(field.findtext('size')), 7
                    else:
                        count, bits = int(kind[3]), int(kind[5])
                    if kind != 'stringNx7' and not field.findtext('name', '').startswith('name['):
                        self.fields.append((base + offset, position + offset, count, bits))
                    offset += count
                position += address(node.findtext('size')) if node.findtext('size') else offset
            return address(node.findtext('size')) if node.findtext('size') else offset

        walk('fm', 0)
        if position != RECORD_SIZE:
            raise ValueError('Unsupported Roland bank schema size.')

    def values(self, record):
        if len(record) != RECORD_SIZE:
            raise ValueError('Truncated Roland bank record.')
        result = {}
        for key, offset, count, bits in self.fields:
            value = 0
            for byte in record[offset:offset + count]:
                if byte >= 1 << bits:
                    raise ValueError('Invalid Roland packed parameter.')
                value = (value << bits) | byte
            result[key] = value
        return result


def bank_records(path, model):
    data = Path(path).read_bytes()
    header = b'KoaBankFile00003PG-' + model.replace('-', '').encode()
    if not data.startswith(header) or len(data) != len(header) + 128 * RECORD_SIZE:
        raise ValueError('Unsupported Roland bank format or instrument.')
    for index in range(128):
        offset = len(header) + index * RECORD_SIZE
        record = data[offset:offset + RECORD_SIZE]
        name = record[:12].decode('ascii').strip(' \0')
        if not name or name == '------------':
            continue
        yield index, offset, name, 37 if record[12] == 1 else record[96]


def bank_folder(model):
    return config.PROGRAM_DATA / 'Roland Cloud' / model


class RolandBackend(Backend):
    extensions = ('.bin',)
    workers = 2

    def __init__(self, model):
        super().__init__()
        self.model = model
        self.name, self.label = model.lower().replace('-', ''), f'Roland {model}'
        self.plugin_paths = (config.COMMON_FILES / 'VST3/Roland' / model / f'{model}(VST3 64bit).vst3',)

    @property
    def script(self):
        return self.plugin.parent / 'Script/Script.xml'

    def identity(self):
        return super().identity() + ':' + file_identity(self.script) + ':roland-bank-v1'

    def library_roots(self):
        return [bank_folder(self.model), config.DOCUMENTS / 'Roland Cloud' / self.model]

    def discover(self, roots=None):
        presets, skipped = [], 0
        for path in self.files(roots):
            try:
                entries = list(bank_records(path, self.model))
            except (ValueError, UnicodeError):
                skipped += 1
                continue
            for index, offset, name, category in entries:
                presets.append(Preset(name, f'{path}#{index:03d}', str(path), path.stem,
                                      offset=offset, size=RECORD_SIZE, library=path.stem,
                                      categories=(CATEGORIES[category] if category < len(CATEGORIES) else 'Uncategorized',)))
        self.discovery_stats = {'presets': len(presets), 'unsupported_banks': skipped}
        return unique(presets)

    def open(self, spec):
        return RolandRenderer(spec, self)


class RolandNativeRenderer(PluginRenderer):

    def __init__(self, spec, model, plugin, script):
        from .roland_isolation import BankIsolation
        self.bank_temp = tempfile.TemporaryDirectory(prefix=f'massive-match-{model}-banks-')
        self.isolation = BankIsolation(plugin, model, self.bank_temp.name, bank_folder(model))
        super().__init__(spec, plugin, model.lower().replace('-', ''))
        if self.isolation.errors:
            raise RuntimeError('Roland bank isolation failed: ' + '; '.join(self.isolation.errors))
        self.layout = RolandLayout(script)
        self.state = VST3State(self.save_state().read_bytes())
        self.component = self.state.component()
        if len(self.component) < 4 or (len(self.component) - 4) % 8:
            raise ValueError('Unsupported Roland component state.')
        keys = [key for key, _ in struct.iter_unpack('>II', self.component[4:])]
        fields = {field[0] for field in self.layout.fields}
        if len(fields & set(keys)) < .9 * len(fields):
            raise ValueError(f'Unsupported Roland state layout: {len(fields & set(keys))}/{len(fields)} fields, '
                             f'{len(self.component)} bytes, head {self.component[:4].hex()}, '
                             f'keys {[hex(key) for key in keys[:8]]}')

    def close(self):
        super().close()
        self.bank_temp.cleanup()

    def render(self, preset):
        data = preset.read()
        values = self.layout.values(data)
        component = self.component[:4] + b''.join(
            struct.pack('>II', key, values.get(key, value))
            for key, value in struct.iter_unpack('>II', self.component[4:]))
        self.plugin.clear_midi()
        self.load_state(self.state.with_component(component))
        winutil.pump_messages(.5)
        return self.play(), core.sha(data)


class RolandRenderer:

    def __init__(self, spec, backend):
        spec.validate()
        self.spec, self.backend = spec, backend
        self.temp = tempfile.TemporaryDirectory(prefix=f'massive-match-{backend.name}-client-')
        self.host = None
        try:
            self.start()
        except Exception:
            self.close()
            raise

    def start(self):
        self.host = HelperProcess([sys.executable, '-u', '-m', __name__], self.backend.label,
                                  Path(self.temp.name) / 'helper.log', cwd=str(config.PACKAGE.parent))
        self.host_info = self.host.ask({'cmd': 'init', 'model': self.backend.model, 'plugin': str(self.backend.plugin),
                                        'script': str(self.backend.script), 'spec': asdict(self.spec)}, 60)

    def render(self, preset):
        if not self.host.running():
            self.start()
        target = Path(self.temp.name) / 'audio.npy'
        record = dict(asdict(preset), payload=preset.payload.hex())
        result = self.host.ask({'cmd': 'render', 'preset': record, 'output': str(target)},
                               max(90, self.spec.hold + self.spec.tail + 30))
        return np.load(target, allow_pickle=False), result['fingerprint']

    def close(self):
        if self.host:
            self.host.stop()
        self.temp.cleanup()


def serve():
    import os
    renderer = None
    try:
        for line in sys.stdin:
            try:
                request = json.loads(line)
                if request['cmd'] == 'quit':
                    break
                if request['cmd'] == 'init':
                    renderer = RolandNativeRenderer(core.RenderSpec(**request['spec']), request['model'],
                                                    Path(request['plugin']), Path(request['script']))
                    reply = {'ok': True, 'bank_directory': renderer.bank_temp.name,
                             'redirected_operations': len(renderer.isolation.events)}
                elif request['cmd'] == 'render':
                    record = request['preset']
                    record['payload'] = bytes.fromhex(record['payload'])
                    record['categories'] = tuple(record['categories'])
                    audio, fingerprint = renderer.render(Preset(**record))
                    np.save(request['output'], audio, allow_pickle=False)
                    reply = {'ok': True, 'fingerprint': fingerprint}
                else:
                    raise ValueError('Unknown Roland host command.')
            except Exception as exc:
                reply = {'ok': False, 'error': str(exc)}
            print(json.dumps(reply), flush=True)
    finally:
        if renderer is not None:
            renderer.close()
    os._exit(0)


if __name__ == '__main__':
    serve()
