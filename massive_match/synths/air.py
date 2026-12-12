from __future__ import annotations

from collections import Counter
import hashlib
from pathlib import Path
import re
import struct

import numpy as np

from .. import config, core, winutil
from .base import Backend, PluginRenderer, Preset, fxp, unique


def air_tfx_chunk(data, instrument, parameter_count, name=''):
    sections, offset = {}, 0
    while offset < len(data):
        if len(data) - offset < 56:
            raise ValueError('Truncated AIR TFX header.')
        size, version = struct.unpack_from('>II', data, offset)
        if size < 56 or offset + size > len(data) or version != 1:
            raise ValueError('Unsupported or truncated AIR TFX record.')
        if data[offset + 8:offset + 20] != b'Wzoo' + instrument * 2:
            raise ValueError('TFX preset belongs to a different AIR instrument.')
        tag = data[offset + 20:offset + 24]
        if tag in sections:
            raise ValueError('Duplicate AIR TFX record.')
        sections[tag] = data[offset + 56:offset + size]
        offset += size
    if not all(tag in sections for tag in (b'elck', b'Wzoo', b'midi', b'ArUI')):
        raise ValueError('AIR TFX preset is missing required records.')
    parameters = sections[b'elck']
    if len(parameters) != 4 + parameter_count * 12 or parameters[:4] != b'\x01' * 4:
        raise ValueError('Unsupported AIR TFX parameter layout.')
    values = []
    for offset in range(4, len(parameters), 12):
        if parameters[offset:offset + 2] != b'd_':
            raise ValueError('Unsupported AIR TFX parameter type.')
        value = struct.unpack_from('>d', parameters, offset + 4)[0]
        if not np.isfinite(value) or not 0 <= value <= 1:
            raise ValueError('Invalid AIR TFX parameter value.')
        values.append(value)
    body = struct.pack('<I', parameter_count) + struct.pack(f'<{parameter_count}f', *values)
    for record in (sections[b'Wzoo'], sections[b'midi'], sections[b'ArUI'], name.encode('utf-8') + b'\0'):
        body += struct.pack('<I', len(record)) + record
    return struct.pack('<IIII', len(body), 0, 0, 0) + body


PART_MAGIC = b'XPART1\0'


def part_entries(path):
    path = Path(path)
    stat = path.stat()
    content_identity = struct.pack('<QQ', stat.st_size, stat.st_mtime_ns)
    with path.open('rb') as stream:
        offset = 0
        while offset < stat.st_size:
            stream.seek(offset)
            header = stream.read(30)
            if len(header) != 30 or header[:4] != b'Wzoo':
                raise ValueError('Invalid Xpand!2 BIG directory.')
            version = struct.unpack_from('<H', header, 4)[0]
            if version == 20:
                return
            if version != 10:
                raise ValueError('Unsupported Xpand!2 BIG entry version.')
            size, unpacked, name_size = struct.unpack_from('<III', header, 18)
            if not 0 < name_size <= 1024 or offset + 30 + name_size + size > stat.st_size:
                raise ValueError('Truncated Xpand!2 BIG entry.')
            entry = stream.read(name_size).decode('latin-1')
            offset += 30 + name_size + size
            match = re.fullmatch(r'Patches/(\d{3}) (.+)', entry)
            if not match or int(match[1]) == 127:
                continue
            if size != unpacked or not 120 <= size <= 16 << 20:
                raise ValueError('Unsupported Xpand!2 Parts bank encoding.')
            data = stream.read(size)
            bank = int(match[1])
            if not data.startswith(f'Milan Bank file P{bank:03d}.'.encode()):
                raise ValueError('Xpand!2 Parts bank identity mismatch.')
            count = struct.unpack_from('<I', data, 88)[0]
            if not 0 < count <= 128 or 108 + count * 48 > size:
                raise ValueError('Invalid Xpand!2 Parts program table.')
            for program in range(count):
                start, length = struct.unpack_from('<II', data, 120 + program * 48)
                if length < 64 or start < 108 + count * 48 or start + length > size:
                    raise ValueError('Invalid Xpand!2 Part record range.')
                record = data[start:start + length]
                if record[:4] != b'StSS':
                    raise ValueError('Unsupported Xpand!2 Part record.')
                name = record[32:64].split(b'\0', 1)[0].decode('latin-1').strip()
                if not name:
                    raise ValueError('Unnamed Xpand!2 Part record.')
                digest = hashlib.sha256(content_identity + record).digest()
                yield bank, program, entry[8:], name, PART_MAGIC + struct.pack('<II', bank, program) + digest


def solo_part_chunk(template, descriptor):
    if len(descriptor) != len(PART_MAGIC) + 40 or not descriptor.startswith(PART_MAGIC):
        raise ValueError('Invalid Xpand!2 Part descriptor.')
    bank, program = struct.unpack_from('<II', descriptor, len(PART_MAGIC))
    if bank >= 127 or program >= 128:
        raise ValueError('Invalid Xpand!2 Part address.')
    if len(template) < 620 or struct.unpack_from('<I', template, 16)[0] != 148:
        raise ValueError('Unsupported Xpand!2 state parameter layout.')
    size = struct.unpack_from('<I', template, 612)[0]
    component = template[616:616 + size]
    if len(component) != size or len(component) < 16:
        raise ValueError('Truncated Xpand!2 instrument state.')
    label_size = struct.unpack_from('>I', component, 4)[0]
    block_offset = 16 + label_size
    if component[block_offset:block_offset + 4] != b'WSL1' or len(component) < block_offset + 80:
        raise ValueError('Unsupported Xpand!2 instrument state layout.')
    chunk = bytearray(template)
    for index in (0, 1, 2, 3, 4, 5, 7, 8, 9, 10, 11, 12):
        struct.pack_into('<f', chunk, 20 + index * 4, .5)
    for index in (40, 65, 90, 107, 110, 28, 53, 78, 103):
        struct.pack_into('<f', chunk, 20 + index * 4, 0)
    struct.pack_into('<f', chunk, 20 + 15 * 4, 1)
    block = 616 + block_offset
    struct.pack_into('<ii', chunk, block + 20, bank, program)
    return bytes(chunk)


def xpand_content_file():
    folder = config.registry(r'Software\AirMusicTech\Xpand!2', 'Content', user=True)
    if not folder:
        return None
    path = Path(folder)
    return path if path.suffix.lower() == '.big' else path / 'Xpand2.big'


class AIRBackend(Backend):
    product = ''
    extensions = ('.tfx',)
    version = 'air-tfx-v1'

    def factory_roots(self):
        return [config.PROGRAM_FILES_X86 / 'AIR Music Technology' / self.product / 'Presets',
                config.PROGRAM_DATA / 'AIR Music Technology' / self.product / 'Presets']

    def library_roots(self):
        return [*self.factory_roots(), config.LOCAL_APP_DATA / 'AIR Music Technology' / self.product / 'Presets']

    def discover(self, roots=None):
        presets, counts = [], Counter()
        factory_roots = self.factory_roots()
        for path in self.files(roots):
            if path.suffix.lower() != '.tfx':
                continue
            try:
                air_tfx_chunk(path.read_bytes(), self.instrument, self.parameter_count)
            except (ValueError, OSError):
                counts['unsupported'] += 1
                continue
            factory = next((root for root in factory_roots if path.is_relative_to(root)), None)
            folders = path.relative_to(factory).parts[:-1] if factory else ()
            library = 'Factory' if factory and (not folders or folders[0].casefold() != 'user') else 'User'
            category = re.sub(r'^\d+\s+', '', folders[0] if folders else path.parent.name)
            if category.casefold() in ('user', 'presets'):
                category = 'Uncategorized'
            presets.append(Preset(path.stem, str(path), str(path), str(path.parent),
                                  library=library, categories=(category,)))
            counts['compatible'] += 1
        self.discovery_stats = dict(counts)
        return unique(presets)

    def open(self, spec):
        return AIRRenderer(spec, self)


class XpandBackend(AIRBackend):
    name, label, product = 'xpand2', 'AIR Xpand!2', 'Xpand!2'
    plugin_paths = (config.PROGRAM_FILES / 'Steinberg/VSTPlugins/Xpand!2_x64.dll',)
    instrument, parameter_count, vst_id = b'WSL1', 148, b'2dpX'
    extensions = ('.tfx', '.big')
    workers = 2

    def library_roots(self):
        content = xpand_content_file()
        return super().library_roots() + ([content] if content else [])

    def discover(self, roots=None):
        files = list(self.files(roots))
        tfx = [p for p in files if p.suffix.lower() == '.tfx']
        presets = super().discover(tfx) if tfx else []
        counts = Counter(self.discovery_stats if tfx else {})
        for path in sorted(set(p for p in files if p.suffix.lower() == '.big')):
            for bank, program, category, name, descriptor in part_entries(path):
                presets.append(Preset(name, f'{path}::Parts/{bank:03d}/{program:03d}', str(path),
                                      category, payload=descriptor, library='Parts', categories=(category,)))
                counts['parts'] += 1
        self.discovery_stats = dict(counts)
        return unique(presets)


class VacuumBackend(AIRBackend):
    name, label, product = 'vacuum', 'AIR Vacuum', 'Vacuum'
    plugin_paths = (config.PROGRAM_FILES / 'Steinberg/VSTPlugins/AIR Music Technology/Vacuum_x64.dll',)
    instrument, parameter_count, vst_id = b'Vacu', 56, b'ucaV'


class AIRRenderer(PluginRenderer):
    def __init__(self, spec, backend):
        super().__init__(spec, backend.plugin, backend.name)
        self.backend = backend
        self.xpand = backend.name == 'xpand2'
        if self.xpand:
            state = self.save_state().read_bytes()
            if state[:4] != b'CcnK' or state[8:12] != b'FBCh' or state[16:20] != backend.vst_id:
                raise ValueError('Unsupported Xpand!2 host state container.')
            self.part_template = state[160:]

    def render(self, preset):
        data = preset.read()
        if self.xpand and data.startswith(PART_MAGIC):
            content = xpand_content_file()
            if content is None or Path(preset.source).resolve() != content.resolve():
                raise ValueError('Part library must match the content location configured in Xpand!2.')
            chunk = solo_part_chunk(self.part_template, data)
        else:
            chunk = air_tfx_chunk(data, self.backend.instrument, self.backend.parameter_count, preset.name)
        path = self.file('preset.fxp')
        path.write_bytes(fxp(self.backend.vst_id, chunk))
        if not self.plugin.load_preset(str(path)):
            raise RuntimeError('Host rejected AIR preset container.')
        try:
            audio = self.play(settle=(lambda: winutil.pump_messages(.5)) if self.xpand else None)
        except ValueError as exc:
            raise ValueError(f'{exc} Check that Xpand!2 can find its sample content.' if self.xpand else str(exc)) from None
        return audio, core.sha(chunk)
