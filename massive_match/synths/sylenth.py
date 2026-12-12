from __future__ import annotations

from collections import Counter
from pathlib import Path
import re
import struct
import zlib


from .. import config, core, winutil
from .vanguard import vanguard_category
from .base import Backend, PluginRenderer, Preset, VST3State, unique


SYLENTH_PARAMETERS = 244
SYLENTH_RECORD = 4 + 4 * SYLENTH_PARAMETERS + 32
SYLENTH_PREFIXES = {
    'Lead': ('LD', 'LEAD', 'LED', 'SCREECH'), 'Bass': ('BS', 'BA', 'BAS', 'BASS'), 'Arp': ('ARP',),
    'Pad': ('PD', 'PAD'), 'Keys': ('KEY', 'KEYS'), 'FX': ('SFX', 'FX', 'EFX'), 'Sequence': ('SEQ',),
    'Drums': ('DR', 'DRUM', 'PERC'), 'Chord': ('CHD', 'CHORD'), 'Pluck': ('PLK', 'PL', 'PLUCK'),
    'Synth': ('SYN', 'SY'), 'Texture': ('TEX',), 'Gate': ('GAT', 'GATE'), 'Brass': ('BRS',),
    'Hoover': ('HOV',), 'Organ': ('ORG',)}
SYLENTH_HEADER = re.compile(r'^(=/|///)')
SYLENTH_TOKENS = {token: category for category, tokens in SYLENTH_PREFIXES.items() for token in tokens}


def sylenth_data_folder() -> Path:
    return Path(config.registry(r'Software\LennarDigital\Sylenth1', 'DataPath') or config.DOCUMENTS / 'LennarDigital/Sylenth1')


def sylenth_bank(data: bytes):
    if len(data) < 168 or data[:4] != b'CcnK' or data[8:12] != b'FBCh' or data[16:20] != b'syl1':
        raise ValueError('Not a Sylenth1 bank.')
    size = struct.unpack('>i', data[156:160])[0]
    chunk = data[160:160 + size]
    if len(chunk) != size or chunk[:4] != b'1lys':
        raise ValueError('Unsupported or truncated Sylenth1 bank.')
    try:
        raw = zlib.decompress(chunk[8:])
    except zlib.error:
        raise ValueError('Unsupported Sylenth1 bank compression.') from None
    count, parameters = struct.unpack('<ii', raw[8:16]) if len(raw) >= 16 else (0, 0)
    if raw[:4] != b'1lys' or parameters != SYLENTH_PARAMETERS or not 0 < count or len(raw) < 16 + count * SYLENTH_RECORD:
        raise ValueError('Unsupported Sylenth1 bank layout.')
    records = [raw[16 + SYLENTH_RECORD * i:16 + SYLENTH_RECORD * (i + 1)] for i in range(count)]
    return data[:160], chunk[4:8], raw, records


def sylenth_name(record: bytes) -> str:
    return record[-32:].split(b'\0')[0].decode('latin-1').strip()


def sylenth_with_program(template: bytes, record: bytes) -> bytes:
    header, version, raw, _ = sylenth_bank(template)
    if len(record) != SYLENTH_RECORD:
        raise ValueError('Not a Sylenth1 program.')
    chunk = b'1lys' + version + zlib.compress(raw[:16] + record + raw[16 + SYLENTH_RECORD:])
    header = bytearray(header)
    header[4:8] = struct.pack('>i', 152 + len(chunk))
    header[156:160] = struct.pack('>i', len(chunk))
    return bytes(header) + chunk


def sylenth_category(name, bank=''):
    token = re.split(r'[\s\-_:.]+', name.upper())[0]
    return SYLENTH_TOKENS.get(token) or vanguard_category(name, bank)


class SylenthBackend(Backend):
    name, label = 'sylenth1', 'LennarDigital Sylenth1'
    plugin_paths = (config.COMMON_FILES / 'VST3/LennarDigital/Sylenth1.vst3', config.COMMON_FILES / 'VST3/Sylenth1.vst3')
    extensions = ('.fxb',)
    version = 'sylenth-slot1-v1'

    def library_roots(self):
        return [sylenth_data_folder() / 'SoundBanks']

    def discover(self, roots=None):
        banks, counts = [], Counter()
        for path in self.files(roots):
            try:
                banks.append((path, sylenth_bank(path.read_bytes())[3]))
            except (ValueError, OSError):
                counts['not a Sylenth1 bank'] += 1
        empty = {record[:-32] for _, records in banks for record in records
                 if sylenth_name(record).casefold() in ('init', 'default', '')}
        presets, seen = [], set()
        for path, records in banks:
            for index, record in enumerate(records):
                name, sound = sylenth_name(record), record[:-32]
                values = struct.unpack(f'<{SYLENTH_PARAMETERS}f', sound[4:])
                if sound in empty:
                    counts['empty slot'] += 1
                elif SYLENTH_HEADER.match(name):
                    counts['section header'] += 1
                elif not all(0 <= value <= 1 for value in values):
                    counts['invalid'] += 1
                elif sound in seen:
                    counts['duplicate'] += 1
                else:
                    seen.add(sound)
                    counts['usable'] += 1
                    presets.append(Preset(name, f'{path}#{index + 1}', str(path), f'{path.stem} #{index + 1}',
                                          payload=record, library=path.stem,
                                          categories=(sylenth_category(name, path.stem),)))
        self.discovery_stats = dict(counts)
        return unique(presets)

    def open(self, spec):
        return SylenthRenderer(spec, self)


class SylenthRenderer(PluginRenderer):
    def __init__(self, spec, backend):
        super().__init__(spec, backend.plugin, 'sylenth1')
        winutil.silence_module('Sylenth1.vst3', 'Sylenth1.dll')
        self.state = VST3State(self.save_state().read_bytes())
        component = self.state.component()
        start = component.find(b'CcnK')
        if start != 16 or component[:4] != b'VstW':
            raise ValueError('Unexpected Sylenth1 state layout.')
        self.prefix, self.template = component[:start], component[start:]
        sylenth_bank(self.template)

    def render(self, preset):
        record = preset.read()
        self.load_state(self.state.with_component(self.prefix + sylenth_with_program(self.template, record)))
        return self.play(), core.sha(record[:-32])
