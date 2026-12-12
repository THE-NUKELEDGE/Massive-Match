from __future__ import annotations

from collections import Counter
import re
import struct


from .. import config
from .base import Backend, HostedRenderer, Preset, unique


VANGUARD_PARAMETERS = 102
VANGUARD_EMPTY = {'', 'init', 'default', 'empty preset'}
ALIAS_FREE_MODES = ('on', 'patch', 'off')
VANGUARD_PREFIXES = {
    'Lead': ('LD', 'LED', 'LEAD'), 'Pad': ('PAD', 'PD'), 'Atmosphere': ('ATM',), 'Arp': ('ARP', 'AR'),
    'FX': ('FX', 'SFX'), 'Synth': ('SYN', 'SY', 'SYNTH'), 'Gate': ('GAT', 'GATE', 'GT', 'TG'),
    'Bass': ('BS', 'BASS', 'BA', 'BAS', 'BASSPSY'), 'Drums': ('DRUM', 'DRM'), 'Sequence': ('SEQ',),
    'Keys': ('KBD', 'KEY'), 'Pluck': ('PL',), 'Acid': ('303', 'ACID', 'ACD'), 'Stab': ('STAB',),
    'Organ': ('ORG',)}
VANGUARD_TOKENS = {token: category for category, tokens in VANGUARD_PREFIXES.items() for token in tokens}
VANGUARD_WORDS = {'Lead': 'lead', 'Pad': 'pad', 'Arp': 'arp', 'Bass': 'bass', 'Pluck': 'pluck', 'Stab': 'stab',
                  'Organ': 'organ', 'Gate': 'gate|gat', 'Acid': 'acid|303', 'FX': 'fx|sfx', 'Sequence': 'seq',
                  'Keys': 'keys|piano', 'Drums': 'drum|kick|snare|hihat|hat|clap|perc'}


def vanguard_programs(data: bytes):
    if len(data) < 156 or data[:4] != b'CcnK' or data[8:12] != b'FxBk' or data[16:20] != b'VGRD':
        raise ValueError('Not a reFX Vanguard bank.')
    count, position = struct.unpack('>i', data[24:28])[0], 156 if data[156:160] == b'CcnK' else 152
    for index in range(count):
        header = data[position:position + 56]
        if len(header) < 56 or header[:4] != b'CcnK' or header[8:12] != b'FxCk' or header[16:20] != b'VGRD':
            raise ValueError('Vanguard bank is truncated.')
        parameters = struct.unpack('>i', header[24:28])[0]
        if not 0 < parameters <= VANGUARD_PARAMETERS or position + 56 + 4 * parameters > len(data):
            raise ValueError('Vanguard bank is truncated.')
        name = header[28:56].split(b'\0')[0].decode('latin-1').strip()
        yield index, name, data[position + 56:position + 56 + 4 * parameters]
        position += 56 + 4 * parameters


def vanguard_category(name, bank=''):
    token = re.split(r'[\s\-_:.]+', name.upper())[0]
    if token in VANGUARD_TOKENS:
        return VANGUARD_TOKENS[token]
    for text in (name, bank):
        for category, words in VANGUARD_WORDS.items():
            if re.search(rf'\b(?:{words})s?\b', text, re.IGNORECASE):
                return category
    return 'Uncategorized'


class VanguardBackend(Backend):
    name, label = 'vanguard', 'reFX Vanguard'
    plugin_paths = (config.PROGRAM_FILES_X86 / 'Steinberg/VSTPlugins/Vanguard.dll',)
    extensions = ('.fxb',)

    def __init__(self):
        super().__init__()
        self.options = {'reboot': True, 'alias_free': 'on'}

    def identity(self):
        return (super().identity() + ':wavetables-v1' + (':reboot-per-patch' if self.options['reboot'] else ':single-instance')
                + ':alias-free-' + self.options['alias_free'])

    def library_roots(self):
        return [self.plugin.parent / 'Vanguard/Presets']

    def discover(self, roots=None):
        presets, seen = [], set()
        counts = Counter()
        for path in self.files(roots):
            try:
                programs = list(vanguard_programs(path.read_bytes()))
            except (ValueError, OSError):
                counts['not a Vanguard bank'] += 1
                continue
            for index, name, parameters in programs:
                if name.strip('_ .').casefold() in VANGUARD_EMPTY:
                    counts['empty slot'] += 1
                elif any(value != value for value in struct.unpack('>%df' % (len(parameters) // 4), parameters)):
                    counts['NaN parameter'] += 1
                elif parameters in seen:
                    counts['duplicate'] += 1
                else:
                    seen.add(parameters)
                    counts['usable'] += 1
                    presets.append(Preset(name, f'{path}#{index + 1}', str(path), f'{path.stem} #{index + 1}',
                                          payload=parameters, library=path.stem,
                                          categories=(vanguard_category(name, path.stem),)))
        self.discovery_stats = dict(counts)
        return unique(presets)

    def open(self, spec):
        return VanguardRenderer(spec, self)


class VanguardRenderer(HostedRenderer):
    KIND, NAME, SUFFIX = 'vanguard', 'Vanguard', '.vgparams'
    SILENT_MESSAGE = 'Silent Vanguard render at these notes/velocities.'
    RECYCLE = 2000

    def __init__(self, spec, backend):
        self.options = dict(backend.options)
        super().__init__(spec, backend.plugin)

    def init_options(self):
        return dict(self.options)

    def prepare(self, preset):
        data = preset.read()
        if len(data) % 4 or not 0 < len(data) // 4 <= VANGUARD_PARAMETERS:
            raise ValueError('Not a Vanguard program.')
        return data
