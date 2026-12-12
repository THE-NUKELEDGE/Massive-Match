from __future__ import annotations

from collections import Counter
import struct

from .. import config, core
from .base import Backend, PluginRenderer, Preset, VST3State, file_identity, juce_base64, unique


VOICE_SIZE = 155
OP_LIMITS = (99,) * 11 + (3, 3, 7, 3, 7, 99, 1, 31, 99, 14)
VOICE_LIMITS = OP_LIMITS * 6 + (99,) * 8 + (31, 7, 1, 99, 99, 99, 99, 1, 5, 7, 48) + (127,) * 10


def validate_voice(voice):
    if len(voice) != VOICE_SIZE or any(v > maximum for v, maximum in zip(voice, VOICE_LIMITS)):
        raise ValueError('Invalid DX7 voice length or parameter range.')
    return bytes(voice)


def unpack_voice(packed):
    if len(packed) != 128 or any(v > 127 for v in packed):
        raise ValueError('Invalid packed DX7 voice.')
    out = bytearray()
    for op in range(6):
        b = packed[op * 17:(op + 1) * 17]
        out.extend(b[:11])
        out.extend((b[11] & 3, (b[11] >> 2) & 3, b[12] & 7,
                    b[13] & 3, (b[13] >> 2) & 7, b[14],
                    b[15] & 1, (b[15] >> 1) & 31, b[16], (b[12] >> 3) & 15))
    out.extend(packed[102:110])
    out.extend((packed[110] & 31, packed[111] & 7, (packed[111] >> 3) & 1))
    out.extend(packed[112:116])
    out.extend((packed[116] & 1, (packed[116] >> 1) & 7,
                (packed[116] >> 4) & 7, packed[117]))
    out.extend(packed[118:128])
    return validate_voice(out)


def voice_name(voice):
    validate_voice(voice)
    special = {92: 'Y', 126: '>', 127: '<'}
    return ''.join(special.get(c, chr(c) if 32 <= c < 127 else ' ') for c in voice[145:155]).strip()


def read_sysex(data):
    records, counts = [], Counter()
    cursor = message_number = 0
    while True:
        start = data.find(b'\xf0', cursor)
        if start < 0:
            break
        end = data.find(b'\xf7', start + 1)
        nested = data.find(b'\xf0', start + 1)
        if nested >= 0 and (end < 0 or nested < end):
            counts['truncated message'] += 1
            cursor = nested
            continue
        if end < 0:
            counts['truncated message'] += 1
            break
        cursor = end + 1
        message_number += 1
        msg = data[start:cursor]
        if len(msg) < 8 or msg[1] != 0x43 or msg[2] > 15 or msg[3] not in (0, 9):
            counts['unsupported message'] += 1
            continue
        size = 155 if msg[3] == 0 else 4096
        if len(msg) != size + 8 or msg[4:6] != bytes((size >> 7, size & 127)):
            counts['invalid message length'] += 1
            continue
        body = msg[6:-2]
        if any(v > 127 for v in msg[1:-1]) or (sum(body) + msg[-2]) & 127:
            counts['invalid checksum or data'] += 1
            continue
        for slot in range(1 if size == 155 else 32):
            try:
                voice = validate_voice(body) if size == 155 else unpack_voice(body[slot * 128:(slot + 1) * 128])
            except ValueError:
                counts['invalid voice'] += 1
                continue
            records.append((message_number, slot + 1, voice))
    if not message_number and not counts:
        counts['no SysEx messages'] += 1
    return records, counts


def juce_binary_xml(xml):
    encoded = xml.encode('utf-8')
    return b'VC2!' + struct.pack('<I', len(encoded)) + encoded + b'\0'


def voice_component(voice, encode_memory_block):
    voice = validate_voice(voice)
    blob = encode_memory_block(voice + bytes(6))
    xml = ('<dexedState cutoff="1" reso="0" gain="1" currentProgram="0" '
           'engineType="0" masterTune="0" opSwitch="111111" monoMode="0" '
           'portamento="0" glissando="0" transpose12AsScale="0" '
           'wheelMod="0 0 0 0" footMod="0 0 0 0" breathMod="0 0 0 0" aftertouchMod="0 0 0 0">'
           f'<dexedBlob base64:program="{blob}"/><midiCC/></dexedState>')
    return juce_binary_xml(xml)


class DexedBackend(Backend):
    name, label = 'dexed', 'Dexed (Yamaha DX7)'
    plugin_paths = (config.COMMON_FILES / 'VST3/Dexed.vst3',)
    extensions = ('.syx',)
    version = 'dexed-vced-legacy-state-v1'

    def identity(self):
        binary = self.plugin / 'Contents/x86_64-win/Dexed.vst3' if self.plugin.is_dir() else self.plugin
        return file_identity(binary) + ':' + self.version

    def discover(self, roots=None):
        folders = self.roots(roots)
        for folder in folders:
            if not folder.exists():
                raise ValueError(f'Dexed patch folder does not exist: {folder}')
        presets, counts = [], Counter()
        root_dirs = {p.resolve() for p in folders if p.is_dir()}
        for path in sorted(set(self.files(roots)), key=lambda p: str(p).casefold()):
            try:
                voices, diagnostics = read_sysex(path.read_bytes())
            except OSError:
                counts['unreadable file'] += 1
                continue
            counts.update(diagnostics)
            counts['files scanned'] += 1
            for message, slot, voice in voices:
                name = voice_name(voice) or f'{path.stem} {slot:02}'
                presets.append(Preset(name, f'{path}#message{message}-voice{slot:02}', str(path),
                                      f'{path.stem} / message {message} / voice {slot:02}', payload=voice,
                                      library=path.stem,
                                      categories=(path.parent.name if path.parent not in root_dirs else 'Uncategorized',)))
                counts['usable'] += 1
        self.discovery_stats = dict(counts)
        return unique(presets)

    def open(self, spec):
        return DexedRenderer(spec, self.plugin)


class DexedRenderer(PluginRenderer):
    def __init__(self, spec, plugin):
        super().__init__(spec, plugin, 'dexed')
        self.state = VST3State(self.save_state().read_bytes())

    def render(self, preset):
        voice = preset.read()
        self.plugin.clear_midi()
        self.load_state(self.state.with_component(voice_component(voice, juce_base64)))
        return self.play(), core.sha(voice[:145])
