from __future__ import annotations

from pathlib import Path
import re
import struct
import xml.etree.ElementTree as ET

from .. import config
from .base import Backend, HostedRenderer, Preset, unique


def engine_xml(chunk):
    chunk = re.sub(rb'&(?!amp;|lt;|gt;|quot;|apos;|#\d+;|#x[0-9a-fA-F]+;)', b'&amp;', chunk)
    root = ET.fromstring(chunk)
    if root.tag != 'HalionSynthEnginePreset' or not any(e.get('name') == 'presetPath' and e.get('value') for e in root):
        raise ValueError('Invalid HALionOne engine state.')
    categories = tuple(e.get('value') for e in root if e.get('name', '').lower() == 'category' and e.get('value'))
    return chunk, categories or ('Uncategorized',)


def decode_preset(data):
    info = None
    if data[:8] == b'VST3\x01   ' and data[8:40] == b'3FA2C928C6234A378A800C4E3C6BD254':
        match = re.search(rb'<HalionSynthEnginePreset>.*?</HalionSynthEnginePreset>', data, re.S)
        if not match:
            raise ValueError('Truncated HALionOne engine XML.')
        return engine_xml(match[0])
    if data[:4] == b'VST3':
        if len(data) < 48 or data[8:40] != b'3FA2C928C6234A378A800C4E3C6BD254':
            raise ValueError('Not a HALionOne preset.')
        offset = struct.unpack_from('<Q', data, 40)[0]
        if data[offset:offset + 4] != b'List' or offset + 8 > len(data):
            raise ValueError('Invalid HALionOne chunk table.')
        count = struct.unpack_from('<I', data, offset + 4)[0]
        if offset + 8 + count * 20 > len(data):
            raise ValueError('Truncated HALionOne chunk table.')
        chunks = {}
        for index in range(count):
            kind, start, size = struct.unpack_from('<4sQQ', data, offset + 8 + index * 20)
            if start < 48 or start + size > offset:
                raise ValueError('Invalid HALionOne chunk bounds.')
            chunks[kind] = data[start:start + size]
        if b'Info' in chunks:
            info = ET.fromstring(chunks[b'Info'])
        data = chunks.get(b'Comp', b'')
    if data[:4] == b'VstW' and len(data) >= 16:
        wrapper_size = struct.unpack_from('>I', data, 4)[0]
        data = data[8 + wrapper_size:]
    if len(data) < 160 or data[:4] != b'CcnK' or data[8:12] != b'FBCh' or data[16:20] not in (b'VsSX', b'VsS0'):
        raise ValueError('Not a HALionOne VST2 bank.')
    size = struct.unpack_from('>I', data, 156)[0]
    if size != len(data) - 160 or struct.unpack_from('>I', data, 4)[0] != len(data) - 8:
        raise ValueError('Truncated HALionOne bank.')
    chunk, engine_categories = engine_xml(data[160:])
    categories = tuple(a.get('value') for a in (info if info is not None else [])
                       if a.get('id') == 'MusicalCategory' and a.get('value'))
    return chunk, categories or engine_categories


class HALionOneBackend(Backend):
    name, label = 'halionone', 'Steinberg HALionOne'
    plugin_paths = (config.COMMON_FILES_X86 / 'Steinberg/VST2/HALionOne.dll',)
    extensions = ('.fxp', '.fxb', '.vstpreset')
    workers = 2

    def library_roots(self):
        return sorted(config.PROGRAM_FILES.glob('Image-Line/FL Studio*/Data/Patches/Plugin presets/VST/HALionOne'))[-1:]

    def discover(self, roots=None):
        presets = []
        for path in self.files(roots):
            try:
                _, categories = decode_preset(path.read_bytes())
            except (ValueError, ET.ParseError):
                continue
            presets.append(Preset(path.stem, str(path), str(path), str(path.parent),
                                  library=path.parent.name, categories=categories))
        return unique(presets)

    def open(self, spec):
        return HALionOneRenderer(spec, self.plugin)


class HALionOneRenderer(HostedRenderer):
    KIND, NAME, SUFFIX = 'halionone', 'HALionOne', '.xml'
    SILENT_MESSAGE = 'Silent HALionOne render; check installed sample content and note range.'

    @property
    def modal_error(self) -> Path:
        return Path(self.temp.name) / 'modal-error.txt'

    def init_options(self):
        self.modal_error.unlink(missing_ok=True)
        return {}

    def abort(self):
        if self.modal_error.exists():
            return 'HALionOne could not load this preset/content; the error dialog was suppressed.'
        return None

    def prepare(self, preset):
        self.modal_error.unlink(missing_ok=True)
        return decode_preset(preset.read())[0]
