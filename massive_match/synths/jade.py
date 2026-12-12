from __future__ import annotations

from pathlib import Path
import re
import struct
import xml.etree.ElementTree as ET


from .. import config, core, winutil
from .base import Backend, PluginRenderer, Preset, VST3State, unique


JADE_HOME = config.DOCUMENTS / 'The Usual Suspects/Jade'
JADE_PATCH_SIZE = 486
JADE_PATCH_AREAS = (0x06, 0x0A)
JADE_EDIT_BUFFER = 0x03
JADE_CHUNKS = ((0, 118), (118, 256), (374, 112))
JADE_CARD_FILES = (
    (r'(?:so|sl)-jd80-(\d+)', 'pcm', 'SO-JD80-{:02d}.bin'),
    (r'so-pcm1-(\d+)', 'pcm', 'SO-PCM1-{:02d}.bin'),
    (r'sr-jv80-(\d+)', 'srjv', 'SR-JV80-{:02d} *'),
)


def jade_patches(data: bytes):
    current = None
    for match in re.finditer(rb'\x41[\x00-\x1f]\x57\x12', data):
        end = data.find(b'\xf7', match.end())
        body = data[match.end():end] if end >= 0 else b''
        if len(body) < 6 or any(b > 0x7F for b in body) or sum(body) & 0x7F:
            continue
        area, slot, high, low = body[:4]
        chunk, offset = body[4:-1], high * 128 + low
        if area not in JADE_PATCH_AREAS:
            continue
        if offset == 0:
            if current and current[3] == JADE_PATCH_SIZE:
                yield current[0], current[1], bytes(current[2])
            current = [area, slot, bytearray(JADE_PATCH_SIZE), 0]
        if current is None or current[:2] != [area, slot] or offset + len(chunk) > JADE_PATCH_SIZE:
            continue
        current[2][offset:offset + len(chunk)] = chunk
        current[3] += len(chunk)
    if current and current[3] == JADE_PATCH_SIZE:
        yield current[0], current[1], bytes(current[2])


def jade_name(patch: bytes) -> str:
    name = ''.join(chr(b) if 32 <= b < 127 else '?' for b in patch[:16]).strip()
    return name or 'Unnamed'


def jade_cards(source) -> tuple[str, str]:
    stem, roms = Path(source).stem.casefold(), JADE_HOME / 'roms'
    cards = {'pcm': '', 'srjv': ''}
    for pattern, slot, template in JADE_CARD_FILES:
        found = re.search(pattern, stem)
        if found:
            matches = sorted(roms.glob(template.format(int(found[1]))))
            if matches:
                cards[slot] = matches[0].name
    return cards['srjv'], cards['pcm']


def jade_configuration() -> dict:
    try:
        return {e.get('name'): e.get('val') for e in ET.parse(JADE_HOME / 'config/Jade.xml').getroot()}
    except (OSError, ET.ParseError):
        return {}


def jade_dt1(area: int, offset: int, data: bytes, slot: int = 0) -> bytes:
    body = bytes([area, slot, offset >> 7, offset & 0x7F]) + data
    return bytes([0xF0, 0x41, 0x10, 0x57, 0x12]) + body + bytes([(128 - sum(body) % 128) % 128, 0xF7])


def jade_edit_buffer(patch: bytes) -> bytes:
    return b''.join(jade_dt1(JADE_EDIT_BUFFER, offset, patch[offset:offset + size]) for offset, size in JADE_CHUNKS)


class JadeComponent:

    def __init__(self, data: bytes):
        if data[4:12] != b'DSP56300':
            raise ValueError('Unexpected Jade state layout.')
        self.data = bytearray(data)

    def replace(self, tag: bytes, body: bytes):
        offset, end = 20, 20 + struct.unpack_from('<I', self.data, 16)[0]
        while offset + 12 <= end:
            size = struct.unpack_from('<I', self.data, offset + 8)[0]
            if self.data[offset:offset + 4] == tag:
                self.data[offset + 8:offset + 12 + size] = struct.pack('<I', len(body)) + body
                struct.pack_into('<I', self.data, 16, end - 20 + len(body) - size)
                return
            offset += 12 + size
        raise ValueError(f'Jade state has no {tag.decode()} chunk.')

    def cards(self) -> tuple[str, str]:
        offset, end = 20, 20 + struct.unpack_from('<I', self.data, 16)[0]
        while offset + 12 <= end:
            size = struct.unpack_from('<I', self.data, offset + 8)[0]
            if self.data[offset:offset + 4] == b'EXPN':
                names, position = [], offset + 12
                for _ in range(2):
                    length = struct.unpack_from('<I', self.data, position)[0]
                    names.append(bytes(self.data[position + 4:position + 4 + length]).decode('utf-8'))
                    position += 4 + length
                return names[0], names[1]
            offset += 12 + size
        raise ValueError('Jade state has no EXPN chunk.')


class JadeBackend(Backend):
    name, label = 'jade', 'Roland JD-990 / expansion cards (Jade)'
    plugin_paths = (config.COMMON_FILES_X86 / 'VST3/Jade.vst3', config.COMMON_FILES / 'VST3/Jade.vst3')
    extensions = ('.syx', '.mid', '.midi')
    workers = 2

    def identity(self):
        configured = jade_configuration()
        return super().identity() + ':jade-v1:' + configured.get('srjvCard', '') + ':' + configured.get('pcmCard', '')

    def library_roots(self):
        return [JADE_HOME / 'patches', JADE_HOME / '_test', config.DATA / 'jade-cards']

    def discover(self, roots=None):
        presets, seen = [], set()
        for path in sorted(self.files(roots), key=lambda p: str(p).casefold()):
            if path.stat().st_size > 16 << 20:
                continue
            srjv, pcm = jade_cards(path)
            cards = f'{srjv}|{pcm}'.encode()
            if srjv:
                library = srjv.rsplit(' - CS', 1)[0]
            elif pcm:
                library = Path(pcm).stem
            else:
                library = path.stem.replace('-', ' ').title() if path.parent.name == 'jade-cards' else 'User'
            for number, (area, slot, patch) in enumerate(jade_patches(path.read_bytes()), 1):
                if (patch, cards) in seen:
                    continue
                seen.add((patch, cards))
                presets.append(Preset(jade_name(patch), f'{path}#{number}', str(path),
                                      f'{path.name} #{number}', payload=patch + b'\0' + cards,
                                      library=library))
        return unique(presets)

    def open(self, spec):
        return JadeRenderer(spec, self.plugin)


class JadeRenderer(PluginRenderer):
    PREROLL = 3.0
    SILENCE = 1e-3

    def __init__(self, spec, plugin):
        super().__init__(spec, plugin, 'jade')
        winutil.silence_module(Path(plugin).name)
        self.state = VST3State(self.save_state().read_bytes())
        self.component = JadeComponent(self.state.component())
        self.default_cards = self.component.cards()

    def render(self, preset):
        payload = preset.read()
        patch, cards = payload[:JADE_PATCH_SIZE], payload[JADE_PATCH_SIZE + 1:]
        if len(patch) != JADE_PATCH_SIZE:
            raise ValueError('Not a Jade patch.')
        srjv, _, pcm = cards.decode().partition('|')
        srjv, pcm = srjv or self.default_cards[0], pcm or self.default_cards[1]
        component = JadeComponent(bytes(self.component.data))
        sysex = jade_edit_buffer(patch)
        component.replace(b'MIDI', struct.pack('<I', 2 + len(sysex)) + b'\x01\x00' + sysex)
        component.replace(b'EXPN', b''.join(struct.pack('<I', len(n.encode())) + n.encode() for n in (srjv, pcm)))
        self.load_state(self.state.with_component(bytes(component.data)))
        return self.play(), core.sha(patch + f'{srjv}|{pcm}'.encode())
