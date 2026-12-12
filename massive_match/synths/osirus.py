from __future__ import annotations

import re


from .. import config, core
from .base import Backend, PluginRenderer, Preset, VST3State, unique
VIRUS_HEADER = b'\x00\x20\x33\x01'
VIRUS_SINGLE = 0x10
VIRUS_CATEGORIES = ('', 'Lead', 'Bass', 'Pad', 'Decay', 'Pluck', 'Acid', 'Classic',
                    'Arpeggiator', 'Effects', 'Drums', 'Percussion', 'Input', 'Vocoder',
                    'Favourite 1', 'Favourite 2', 'Favourite 3')


def virus_categories(single):
    return tuple(dict.fromkeys(VIRUS_CATEGORIES[i] for i in single[251:253]
                               if 0 < i < len(VIRUS_CATEGORIES))) or ('Uncategorized',)


VIRUS_ARP_MODE, VIRUS_ARP_PATTERN = 129, 130
VIRUS_ARP_PATTERNS = 64
VIRUS_ARP_UP = 1
ARP_CHOICES = ('patch', 'off', *map(str, range(1, VIRUS_ARP_PATTERNS + 1)))
PLAY_MODE_SINGLE = bytes.fromhex('f0002033011072007a00f7')


def virus_with_arp(single: bytes, mode: str) -> bytes:
    if mode == 'patch':
        return single
    data = bytearray(single)
    if mode == 'off':
        data[VIRUS_ARP_MODE] = 0
    else:
        data[VIRUS_ARP_MODE] = data[VIRUS_ARP_MODE] or VIRUS_ARP_UP
        data[VIRUS_ARP_PATTERN] = int(mode) - 1
    return bytes(data)


def virus_singles(data: bytes):
    for match in re.finditer(re.escape(VIRUS_HEADER) + b'[\x00-\x7f]' + bytes([VIRUS_SINGLE]), data):
        start = match.start()
        message = data[start:start + 266]
        if len(message) < 266 or message[265] != 0xF7:
            continue
        body = message[4:264]
        if any(b > 0x7F for b in body) or (sum(body) & 0x7F) != message[264]:
            continue
        yield message[6], message[7], bytes(message[8:264])


def virus_name(single: bytes) -> str:
    name = single[240:250].decode('ascii', 'replace').strip()
    return ''.join(ch if ch.isprintable() else '?' for ch in name) or 'Unnamed'


def virus_edit_buffer_dump(single: bytes) -> bytes:
    if len(single) != 256 or any(b > 0x7F for b in single):
        raise ValueError('Not a 256-byte Virus single.')
    message = bytes([0xF0]) + VIRUS_HEADER + bytes([0x10, VIRUS_SINGLE, 0x00, 0x40]) + single
    return message + bytes([sum(message[5:]) & 0x7F, 0xF7])


class OsirusBackend(Backend):
    name, label = 'osirus', 'Access Virus C (Osirus)'
    plugin_paths = (config.COMMON_FILES_X86 / 'VST3/Osirus.vst3', config.COMMON_FILES / 'VST3/Osirus.vst3')
    extensions = ('.syx', '.mid', '.midi')

    def __init__(self):
        super().__init__()
        self.options = {'arp': 'patch'}

    def identity(self):
        arp = self.options['arp']
        return super().identity() + ('' if arp == 'patch' else ':arp-' + arp)

    def library_roots(self):
        return [config.DOCUMENTS / 'The Usual Suspects']

    def discover(self, roots=None):
        presets, seen = [], set()
        for path in sorted(self.files(roots), key=lambda p: str(p).casefold()):
            if path.stat().st_size > 16 << 20:
                continue
            for index, (bank, program, single) in enumerate(virus_singles(path.read_bytes())):
                if single in seen:
                    continue
                seen.add(single)
                presets.append(Preset(virus_name(single), f'{path}#{index + 1}', str(path),
                                      f'{path.name} #{index + 1}', payload=single,
                                      library='Access Virus', categories=virus_categories(single)))
        return unique(presets)

    def open(self, spec):
        return OsirusRenderer(spec, self)


class OsirusRenderer(PluginRenderer):
    SILENCE = 1e-3

    def __init__(self, spec, backend):
        super().__init__(spec, backend.plugin, 'osirus')
        self.arp = backend.options['arp']
        self.state = VST3State(self.save_state().read_bytes())

    def render(self, preset):
        single = virus_with_arp(preset.read(), self.arp)
        self.load_state(self.state.with_component(b'\x01\x01' + PLAY_MODE_SINGLE + virus_edit_buffer_dump(single)))
        return self.play(), core.sha(single)
