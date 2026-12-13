from __future__ import annotations

import csv
import json
from pathlib import Path
import queue
import struct
import subprocess
import sys
import tempfile
import threading
import xml.etree.ElementTree as ET
import zlib

import mido

from .. import config, core, winutil
from .base import Backend, PluginRenderer, Preset, VST3State, file_identity, unique


def mode_counts(presets, program_length=3):
    return {'factory_programs': sum(len(p.payload) == program_length for p in presets),
            'factory_combinations': sum(len(p.payload) != program_length for p in presets)}


class KorgRenderer(PluginRenderer):
    def select(self, bank_msb, bank_lsb, program, reset=False, pump=True):
        resets = [mido.Message('control_change', control=120, value=0),
                  mido.Message('control_change', control=121, value=0)] if reset else []
        self.send_midi(*resets, mido.Message('control_change', control=0, value=bank_msb),
                       mido.Message('control_change', control=32, value=bank_lsb),
                       mido.Message('program_change', program=program, time=10))
        if pump:
            winutil.pump_messages(.02)


def triton_information(path):
    state = Path(path).read_bytes()
    if state[:4] != b'CcnK' or state[8:12] != b'FBCh' or state[16:20] != b'KLTR':
        raise ValueError(f'Unsupported TRITON host state ({len(state):,} bytes); '
                         f'check free space on the drive holding {Path(path).parent}.')
    try:
        return json.loads(state[160:].rstrip(b'\0'))['general_program_information']
    except (ValueError, KeyError):
        raise ValueError(f'Truncated TRITON host state ({len(state):,} bytes); '
                         f'check free space on the drive holding {Path(path).parent}.') from None


class TritonBackend(Backend):
    name, label = 'triton', 'KORG TRITON'
    plugin_paths = (config.PROGRAM_FILES / 'Steinberg/VSTPlugins/KORG/TRITON.dll',)
    extensions = ('.dll',)
    version = 'triton-program-combi-v1'
    workers = 2
    combi_template = config.RESOURCES / 'EmptyCombiState.fxb'
    SCAN_STALL = 180

    def library_roots(self):
        return [self.plugin]

    def discover(self, roots=None):
        if self.plugin.resolve() not in set(self.files(roots)):
            return []
        with tempfile.TemporaryDirectory(prefix='massive-match-triton-catalog-') as temp:
            output = Path(temp) / 'catalog.json'
            log = Path(temp) / 'catalog.log'
            with log.open('w+', encoding='utf-8', errors='replace') as errors:
                process = subprocess.Popen([sys.executable, '-m', __name__, str(self.plugin), str(output)],
                                           cwd=str(config.PACKAGE.parent), stdout=subprocess.PIPE, stderr=errors,
                                           stdin=subprocess.DEVNULL, text=True, encoding='utf-8', errors='replace',
                                           creationflags=winutil.NO_WINDOW, startupinfo=winutil.quiet_startupinfo())
                try:
                    self.follow_scan(process)
                finally:
                    if process.poll() is None:
                        process.kill()
                    process.wait()
                    process.stdout.close()
                    errors.seek(0)
                    message = errors.read()[-2000:]
            if process.returncode or not output.exists():
                raise RuntimeError(f'TRITON catalog failed (exit code {process.returncode}): {message}')
            records = json.loads(output.read_text(encoding='utf-8'))
        presets = []
        for r in records:
            library = ('Combi ' if len(r['address']) == 4 else '') + r['bank']
            presets.append(Preset(r['name'], f'{self.plugin}#{"/".join(map(str, r["address"]))}',
                                  str(self.plugin), library, payload=bytes(r['address']),
                                  library=library, categories=(r['category'],)))
        self.discovery_stats = mode_counts(presets)
        return sorted(unique(presets), key=lambda p: len(p.payload))

    def follow_scan(self, process):
        lines = queue.Queue()
        threading.Thread(target=lambda: [lines.put(line) for line in process.stdout] + [lines.put(None)],
                         daemon=True).start()
        while True:
            try:
                line = lines.get(timeout=self.SCAN_STALL)
            except queue.Empty:
                raise RuntimeError(f'TRITON catalog stopped responding (no progress for {self.SCAN_STALL} s).') from None
            if line is None:
                return
            if SCAN_MARK not in line:
                continue
            done, total, name = (line.split(SCAN_MARK, 1)[1].strip().split(' ', 2) + [''])[:3]
            if self.progress and done.isdigit() and total.isdigit():
                self.progress(int(done), int(total), name)

    def open(self, spec):
        return TritonRenderer(spec, self.plugin)


class TritonRenderer(KorgRenderer):
    def __init__(self, spec, plugin):
        super().__init__(spec, plugin, 'triton')
        self.initial = self.save_state()
        if self.information()['mode'] != 'Program':
            raise ValueError('TRITON did not start in Program mode.')
        template = TritonBackend.combi_template.read_bytes()
        if template[:4] != b'CcnK' or template[8:12] != b'FBCh' or template[16:20] != b'KLTR':
            raise ValueError('Unsupported TRITON Combi template.')
        chunk = template[156:156 + struct.unpack_from('>I', template, 152)[0]]
        if json.loads(chunk.rstrip(b'\0'))['data_type'] != 'combi':
            raise ValueError('Unsupported TRITON Combi template.')
        self.states = {False: self.initial, True: self.file('combi-mode.state')}
        self.states[True].write_bytes(self.initial.read_bytes()[:156] + struct.pack('>I', len(chunk)) + chunk)
        self.combination = False

    def use_mode(self, combination):
        if combination != self.combination:
            self.load_state(self.states[combination])
            self.run(.05, 'TRITON mode change')
            winutil.pump_messages(.02)
            self.combination = combination

    def information(self):
        return triton_information(self.save_state('check.state'))

    def render(self, preset):
        if len(preset.payload) not in (3, 4):
            raise ValueError('Invalid TRITON program address.')
        combination = len(preset.payload) == 4
        self.plugin.clear_midi()
        self.use_mode(combination)
        self.select(*preset.payload[:3], reset=True)
        info = self.information()
        if (info['name'].strip() != preset.name or info['number'] != preset.payload[2]
                or info['mode'] != ('Combi' if combination else 'Program')
                or info['bank'].strip() != preset.bank.removeprefix('Combi ')):
            raise ValueError('TRITON selected a different preset; rebuild the catalog.')
        return self.play(), core.sha(preset.payload)


SCAN_MARK = '@massive-match-progress'


def scan_triton(plugin, output):
    banks = [(0, i, f'INT-{chr(65 + i)}') for i in range(4)]
    banks += [(0, i + 8, f'EXB-{chr(65 + i)}') for i in range(9)]
    total = 128 * (2 * len(banks) + 1)
    print(SCAN_MARK, 0, total, flush=True)
    data = Path(plugin).read_bytes()
    signatures = (b'Noisy Stabber   \0\0\0\0\0\x0a',
                  b'Romance Layers  \0\0\0\0\0\0',
                  b'Keyboard        \0\0Organ           \0\0Bell/Mallet     \0\0')
    records = []
    try:
        if any(data.count(signature) != 1 for signature in signatures):
            raise ValueError('Unrecognized TRITON factory tables.')
        program_start, combi_start, category_start = map(data.index, signatures)

        def label(raw):
            text, separator, padding = raw.partition(b'\0')
            if (len(raw) != 18 or not separator or padding.strip(b'\0') or not text.strip()
                    or any(byte < 32 or byte > 126 for byte in text)):
                raise ValueError('Invalid TRITON factory label.')
            return text.decode('ascii').strip()

        categories = [label(data[category_start + i * 18:category_start + (i + 1) * 18])
                      for i in range(32)]
        for combination, start in ((False, program_start), (True, combi_start)):
            for msb, lsb, bank in banks + ([] if combination else [(121, 0, 'G')]):
                if msb == 121:
                    index = 5
                else:
                    index = lsb if lsb < 4 else lsb - 8 + (5 if combination else 16)
                for program in range(128):
                    offset = start + (index * 128 + program) * 22
                    row = data[offset:offset + 22]
                    if (len(row) != 22 or row[18:21] != bytes((msb, lsb, program)) or row[21] >= 16):
                        raise ValueError('Invalid TRITON factory address/category.')
                    records.append(dict(name=label(row[:18]), bank=bank,
                                        category=categories[16 * combination + row[21]],
                                        address=[msb, lsb, program] + ([1] if combination else [])))
    except ValueError:
        records = []
    if records:
        for done, record in enumerate(records, 1):
            print(SCAN_MARK, done, total, record['name'], flush=True)
        Path(output).write_text(json.dumps(records), encoding='utf-8')
        return

    renderer = TritonRenderer(core.RenderSpec(), plugin)
    records = []
    try:
        for combination in (False, True):
            renderer.use_mode(combination)
            for msb, lsb, bank in banks + ([] if combination else [(121, 0, 'G')]):
                for program in range(128):
                    renderer.select(msb, lsb, program, reset=True)
                    info = renderer.information()
                    if (info['number'] != program or info['bank'].strip() != bank
                            or info['mode'] != ('Combi' if combination else 'Program')):
                        raise ValueError(f'TRITON rejected bank/program {msb}/{lsb}/{program}: {info}')
                    records.append(dict(name=info['name'].strip(), bank=bank, category=info['category'].strip(),
                                        address=[msb, lsb, program] + ([1] if combination else [])))
                    print(SCAN_MARK, len(records), total, records[-1]['name'], flush=True)
        Path(output).write_text(json.dumps(records), encoding='utf-8')
    finally:
        renderer.close()


def trinity_program_number(path):
    state = VST3State(Path(path).read_bytes()).component()
    root = ET.fromstring(state[8:8 + struct.unpack_from('<I', state, 4)[0]].rstrip(b'\0'))
    plugin_state = ET.fromstring(root.attrib['PluginState'].lstrip())
    combination = not any(p.get('id') == 'PerfMode' and float(p.get('value')) == 1.0 for p in plugin_state.iter('PARAM'))
    operator = ET.fromstring(root.attrib['CombiOperator' if combination else 'ProgramOperator'].lstrip())
    return int(operator.get('lastLoadedElementNumber')), combination


class TrinityBackend(Backend):
    name, label = 'trinity', 'KORG Trinity'
    plugin_paths = (config.COMMON_FILES / 'VST3/KORG/TRINITY.vst3',)
    extensions = ('.csv',)
    version = 'trinity-program-combi-v2'
    workers = 2
    banks = {'BANK A': 'A', 'BANK B': 'B', 'TR-Rack BANK C': 'C', 'TR-Rack BANK D': 'D',
             'TFD-1S BANK': 'TFD-1S', 'TFD-2S BANK': 'TFD-2S', 'TFD-3S BANK': 'TFD-3S', 'TFD-4S BANK': 'TFD-4S'}
    lsbs = {'Program': dict(zip(banks, (0, 1, 2, 3, 5, 6, 7, 8))),
            'Combi': dict(zip(banks, (0, 1, 2, 3, 4, 5, 6, 7)))}

    @property
    def binary(self):
        return self.plugin / 'Contents/x86_64-win/TRINITY.vst3'

    def identity(self):
        return file_identity(self.binary) + ':' + self.version

    def library_roots(self):
        return [self.plugin, config.COMMON_FILES / 'KORG/TRINITY/Presets/PCGData']

    def files(self, roots=None):
        for root in self.roots(roots):
            if root == self.plugin:
                if self.binary.is_file():
                    yield self.binary.resolve()
            else:
                yield from super().files([root])

    def discover(self, roots=None):
        files = set(self.files(roots))
        if self.binary.resolve() not in files:
            return []
        presets = []
        for path in sorted(files, key=lambda p: str(p).casefold()):
            if path.suffix.lower() != '.csv' or path.stem not in self.banks or path.parent.name not in self.lsbs:
                continue
            combi = path.parent.name == 'Combi'
            bank, lsb = self.banks[path.stem], self.lsbs[path.parent.name][path.stem]
            library = f'Combi {bank}' if combi else bank
            try:
                text = path.read_text(encoding='utf-8-sig')
            except UnicodeDecodeError:
                text = path.read_text(encoding='cp1252')
            for program, row in enumerate(list(csv.reader(text.splitlines()))[1:129]):
                if not row or not row[0].strip():
                    continue
                address = [0, lsb, program] + ([1] if combi else [])
                presets.append(Preset(row[0].strip(), f'{self.plugin}#{"/".join(map(str, address))}', str(self.plugin),
                                      library, payload=bytes(address), library=library,
                                      categories=((row[1].strip() if len(row) > 1 else '') or 'Uncategorized',)))
        self.discovery_stats = mode_counts(presets)
        return unique(presets)

    def open(self, spec):
        return TrinityRenderer(spec, self.plugin)


class TrinityRenderer(KorgRenderer):
    def __init__(self, spec, plugin):
        super().__init__(spec, plugin, 'trinity')
        initial = self.save_state()
        state = VST3State(initial.read_bytes())
        component = state.component()
        marker = b'PerfMode&quot; value=&quot;0.0&quot;'
        if component.count(marker) != 1:
            raise ValueError('Unsupported TRINITY host state.')
        self.states = {True: initial, False: self.file('program-mode.state')}
        self.states[False].write_bytes(state.with_component(component.replace(marker, marker.replace(b'0.0', b'1.0'))))
        self.combination = True

    def render(self, preset):
        if len(preset.payload) not in (3, 4):
            raise ValueError('Invalid TRINITY program address.')
        combination = len(preset.payload) == 4
        self.plugin.clear_midi()
        if combination != self.combination:
            self.load_state(self.states[combination])
            self.combination = combination
        self.select(*preset.payload[:3])
        if trinity_program_number(self.save_state('check.state')) != (preset.payload[1] * 128 + preset.payload[2], combination):
            raise ValueError('TRINITY selected a different program; rebuild the catalog.')
        return self.play(), core.sha(preset.payload)


M1_STATE_SIZE = 3507036


def m1_state(data: bytes) -> bytes:
    start = data.find(b'\x78\x9c', 180)
    if data[:4] != b'CcnK' or data[16:20] != b'KLM1' or start < 0:
        raise ValueError('Unsupported M1 host state.')
    contents = zlib.decompress(data[start:])
    if len(contents) != M1_STATE_SIZE:
        raise ValueError('Unsupported M1 preset state layout.')
    return contents


class M1Backend(Backend):
    name, label = 'm1', 'KORG M1'
    plugin_paths = (config.COMMON_FILES / 'KORG/Collection/M1.dll',)
    extensions = ('.dll',)
    workers = 2
    program_template = config.RESOURCES / 'M1EmptyProgState.fxb'
    k01_template = config.RESOURCES / 'M1K01ProgState.fxb'
    bank_starts = (0, 100, 200, 300, 350, 400, 450, 500, 550, 600, 650,
                   700, 750, 800, 850, 900, 950, 1000, 1050, 1150, 1250)

    def identity(self):
        return (super().identity() + ':' + file_identity(self.program_template) + ':' +
                file_identity(self.k01_template) + ':m1-k01-v4')

    def library_roots(self):
        return [self.plugin]

    def discover(self, roots=None):
        if self.plugin.resolve() not in set(self.files(roots)):
            return []
        data = self.plugin.read_bytes()
        base = data.find(b'FilmScore ')
        if base < 0 or data[base + 100 * 206:base + 100 * 206 + 10] != b'CosmicRain':
            raise ValueError('Unsupported M1 factory bank layout.')
        program_base = data.find(b'Universe  ')
        if program_base < 0 or data[program_base + 100 * 178:program_base + 100 * 178 + 10] != b'One World ':
            raise ValueError('Unsupported M1 factory Program layout.')
        category_start = data.find(b'PIANO         \x00KEYBOARD')
        if category_start < 0:
            raise ValueError('Unsupported M1 browser categories.')
        category_names = tuple(part.decode('ascii').strip() for part in
                               data[category_start:category_start + 260].split(b'\0') if part.strip())[:16]
        if len(category_names) != 16 or category_names[0] != 'PIANO' or category_names[-1] != 'DRUMS/HIT':
            raise ValueError('Unsupported M1 browser categories.')
        k01 = m1_state(self.k01_template.read_bytes())
        if k01[3506977] != 2 or k01[3503251:3503253] != b'\x15\x0b' or k01[3503270:3503283] != b'70s Stage EP\0':
            raise ValueError('M1 K01 reference state selects a different Program.')
        k01_base = data.find(b'70s Stage EP') - 11 * 1869
        if (k01_base < 0 or data[k01_base:k01_base + 11] != b'Water World'
                or data[k01_base + 49 * 1869:k01_base + 49 * 1869 + 12] != b'PrcEthnicKit'):
            raise ValueError('Unsupported M1 K01 Program layout.')

        def categories(tag_mask):
            return tuple(label for bit, label in enumerate(category_names) if tag_mask & (1 << bit)) or ('Uncategorized',)

        presets = []
        for combination, origin, stride in ((False, program_base, 178), (True, base, 206)):
            for bank, start in enumerate(self.bank_starts):
                for program in range(100 if bank < 3 else 50):
                    record = data[origin + (start + program) * stride:origin + (start + program + 1) * stride]
                    raw = record[:10]
                    if any(byte < 32 or byte > 126 for byte in raw):
                        continue
                    name = raw.decode('ascii', 'replace').strip(' \0')
                    if not name or name.startswith('Init ') or name == '------------':
                        continue
                    library = 'Combi' if combination else 'PROG'
                    bank_name = f'{library} Bank {bank:02d}'
                    presets.append(Preset(name, f'{self.plugin}#{bank_name}/{program}', str(self.plugin), bank_name,
                                          payload=bytes((bank, program, int(not combination))), library=library,
                                          categories=categories(int.from_bytes(record[stride - 12:stride - 10], 'little'))))
        for program in range(50):
            record = data[k01_base + program * 1869:k01_base + (program + 1) * 1869]
            name = record[:13].split(b'\0')[0].decode('ascii').strip()
            if not name or any(byte < 32 or byte > 126 for byte in name.encode('ascii')):
                raise ValueError('Invalid M1 K01 Program name.')
            presets.append(Preset(name, f'{self.plugin}#PROG K01/{program}', str(self.plugin), 'PROG K01',
                                  payload=bytes((21, program, 1)), library='PROG',
                                  categories=categories(int.from_bytes(record[166:168], 'little'))))
        self.discovery_stats = {'factory_programs': sum(p.payload[2] == 1 for p in presets),
                                'factory_combinations': sum(p.payload[2] == 0 for p in presets)}
        return unique(presets)

    def open(self, spec):
        return M1Renderer(spec, self)


class M1Renderer(KorgRenderer):
    def __init__(self, spec, backend):
        super().__init__(spec, backend.plugin, 'm1')
        self.initial = self.save_state()
        template = backend.program_template.read_bytes()
        if template[:4] != b'CcnK' or template[16:20] != b'KLM1':
            raise ValueError('Unsupported M1 Program mode template.')
        self.program_state = self.file('program-mode.state')
        self.program_state.write_bytes(self.initial.read_bytes()[:156] + template[152:])
        self.program_mode = False

    def render(self, preset):
        if len(preset.payload) != 3 or preset.payload[2] not in (0, 1):
            raise ValueError('Invalid M1 mode/bank/program address.')
        program_mode = bool(preset.payload[2])
        if program_mode != self.program_mode:
            self.plugin.clear_midi()
            self.load_state(self.program_state if program_mode else self.initial)
            self.run(.05, 'M1 mode change')
            self.program_mode = program_mode
        self.select(0, *preset.payload[:2], pump=False)
        self.verify(preset)
        return self.play(), core.sha(preset.payload)

    def verify(self, preset):
        contents = m1_state(self.save_state('check.state').read_bytes())
        if contents[3506977] != (2 if self.program_mode else 0):
            raise ValueError('M1 selected the wrong mode.')
        k01 = self.program_mode and preset.payload[0] == 21
        offset = 3503270 if self.program_mode else 3472960
        name = contents[offset:offset + (13 if k01 else 10)].decode('ascii', 'replace').strip(' \0')
        if k01 and contents[3503251:3503253] != preset.payload[:2]:
            raise ValueError('M1 selected a different K01 bank/program.')
        if name != preset.name:
            raise ValueError(f'M1 selected {name!r} instead of {preset.name!r}; rebuild the catalog.')


class WavestationBackend(Backend):
    name, label = 'wavestation', 'KORG Wavestation'
    plugin_paths = (config.PROGRAM_FILES / 'Steinberg/VSTPlugins/KORG/WAVESTATION.dll',)
    extensions = ('.fxb',)
    workers = 2
    factory = config.PROGRAM_DATA / 'KORG/WAVESTATION/WAVESTATION.fxb'
    init_bank = config.PROGRAM_DATA / 'KORG/WAVESTATION/WAVESTATION_Init.fxb'
    type_tags = ('Piano', 'Keyboard', 'Organ', 'Bell', 'Strings', 'Woodwinds', 'Brass',
                 'Vocal', 'Guitar', 'Bass', 'Lead', 'Poly', 'Pad', 'Motion', 'SE', 'Drums')
    character_tags = (('Bright', 'Dark'), ('Fast', 'Slow'), ('Fat', 'Soft'),
                      ('Split', 'Layer'), ('Acoustic', 'Electric', 'Ethnic', 'Synth'),
                      ('Dance', 'Pop', 'Jazz', 'Orch'))
    tag_header = bytes.fromhex('0e 01 01 01 01 04 01 0d 02 02 02 02 02 02')

    def problem(self):
        missing = [p for p in (self.factory, self.init_bank) if not p.is_file()]
        return super().problem() or (f'Wavestation factory banks are missing: {missing[0]}' if missing else None)

    def identity(self):
        return (super().identity() + ':' + file_identity(self.factory) + ':' +
                file_identity(self.init_bank) + ':plugin-tags-v3')

    def library_roots(self):
        return [self.factory, self.plugin]

    def discover(self, roots=None):
        path = self.factory.resolve()
        if path not in set(self.files(roots)):
            return []
        plugin_data = self.plugin.read_bytes()
        tag_start = plugin_data.find(self.tag_header)
        if tag_start < 0:
            raise ValueError('Unsupported Wavestation VST browser tags.')
        data = path.read_bytes()
        if data[:4] != b'CcnK' or data[16:20] != b'KLWV' or len(data) < 27523:
            return []
        presets = []
        for library, origin, stride, count in (('Combi', 176, 181, 50), ('PROG', 176 + 150 * 181, 426, 35)):
            for bank in range(3):
                for program in range(count):
                    start = origin + (bank * count + program) * stride
                    name = data[start:start + 16].decode('ascii', 'replace').strip(' \0')
                    if not name or name.startswith('Init '):
                        continue
                    bank_name = f'{library} Bank {bank}'
                    categories = ('Uncategorized',)
                    if library == 'Combi':
                        tag = plugin_data[tag_start + (bank * 50 + program) * 7:tag_start + (bank * 50 + program + 1) * 7]
                        if (len(tag) != 7 or not 1 <= tag[0] <= len(self.type_tags)
                                or any(not 1 <= value <= len(labels) for value, labels in zip(tag[1:], self.character_tags))):
                            raise ValueError('Unsupported Wavestation factory Performance tags.')
                        categories = (self.type_tags[tag[0] - 1],) + tuple(
                            labels[value - 1] for value, labels in zip(tag[1:], self.character_tags))
                    presets.append(Preset(name, f'{path}#{bank_name}/{program}', str(path), bank_name,
                                          payload=bytes((bank, program, int(library == 'PROG'))),
                                          library=library, categories=categories))
        self.discovery_stats = {'factory_performances': sum(p.payload[2] == 0 for p in presets),
                                'factory_patches': sum(p.payload[2] == 1 for p in presets)}
        return unique(presets)

    def open(self, spec):
        return WavestationRenderer(spec, self)


class WavestationRenderer(KorgRenderer):
    def __init__(self, spec, backend):
        super().__init__(spec, backend.plugin, 'wavestation')
        self.initial = self.save_state()
        data = backend.init_bank.read_bytes()
        if data[:4] != b'CcnK' or data[16:20] != b'KLWV' or data[176:180] != b'Init':
            raise ValueError('Unsupported Wavestation Patch template.')
        self.patch_template = data[176:357]
        self.patch_mode = False

    def render(self, preset):
        if len(preset.payload) != 3 or preset.payload[2] not in (0, 1):
            raise ValueError('Invalid Wavestation mode/bank/program address.')
        bank, program, patch_mode = preset.payload
        if patch_mode:
            state = bytearray(self.initial.read_bytes())
            part = bytearray(self.patch_template)
            part[37:39] = bytes((bank, program))
            state[176:357] = part
            self.plugin.clear_midi()
            self.load_state(bytes(state))
            self.select(0, 0, 0, pump=False)
        else:
            if self.patch_mode:
                self.load_state(self.initial)
            self.select(0, bank, program, pump=False)
        self.patch_mode = bool(patch_mode)
        self.verify(preset)
        return self.play(), core.sha(preset.payload)

    def verify(self, preset):
        state = self.save_state('check.state').read_bytes()
        if state[:4] != b'CcnK' or state[16:20] != b'KLWV' or len(state) != 476748:
            raise ValueError('Unsupported Wavestation host state.')
        expected = b'\0\0' if self.patch_mode else preset.payload[:2]
        if state[468216:468218] != expected:
            raise ValueError('Wavestation selected a different bank/program; rebuild the catalog.')
        if self.patch_mode and state[213:215] != preset.payload[:2]:
            raise ValueError('Wavestation selected a different Patch; rebuild the catalog.')


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    scan_triton(Path(sys.argv[1]), sys.argv[2])
