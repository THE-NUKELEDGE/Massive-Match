from __future__ import annotations

from functools import cache
from pathlib import Path
import re
import struct

import numpy as np

from .. import config, core
from .base import Backend, PluginRenderer, Preset, fxp, unique

LOADER_SITE = re.compile(rb'\x48\x8d\x8f....\x48\x8b\x01\x41\xb8\x01\x00\x00\x00\x48\x8d\x54\x24.\xff\x90..\x00\x00', re.S)
LOADER_IMMEDIATE = 12
VERIFIED_BUILDS = {
    '630d1f23b1a2b658bb0f13a6df004fb88558e0ff8570975f166d0c7a54bb8e54': 'Massive 1.5.5',
    'd302ec38ba989b79344fe116c9ce528a02e782e06a868bf81053fb4faaed358d': 'FM8 1.4.4',
}

NI_CATEGORIES = {'Piano/Keys', 'Organ', 'Synth Lead', 'Synth Pad', 'Synth Misc',
                 'Bass', 'Drums', 'Percussion', 'Guitar', 'Plucked Strings', 'Bowed Strings',
                 'Brass', 'Flute', 'Reed Instruments', 'Mallet Instruments', 'Vocal',
                 'Soundscapes', 'Sound Effects', 'Sequence/Loop'}


def ni_categories(data):
    end = data.find('\\@color'.encode('utf-16le'))
    tags = {s.decode('utf-16le') for s in re.findall(rb'(?:[ -~]\x00){4,}', data[:end] if end >= 0 else data)}
    return tuple(sorted(tags & NI_CATEGORIES)) or ('Uncategorized',)


@cache
def _inspect(path: Path, size: int, mtime: int):
    data = path.read_bytes()
    sites = [m.start() + LOADER_IMMEDIATE for m in LOADER_SITE.finditer(data)]
    return core.sha(data), (sites[0] if len(sites) == 1 else None), len(sites)


def inspect_build(path: Path):
    stat = path.stat()
    return _inspect(path.resolve(), stat.st_size, int(stat.st_mtime))


def wrap_preset(path: Path, vst_id: int) -> bytes:
    chunk = path.read_bytes()
    if len(chunk) < 48 or chunk[12:16] != b'hsin':
        raise ValueError(f'Not a supported NISound preset: {path}')
    if struct.unpack_from('<Q', chunk)[0] != len(chunk):
        raise ValueError(f'Invalid NISound container length: {path}')
    return fxp(vst_id, chunk, path.stem.encode('ascii', 'replace'))


class NIBackend(Backend):
    product = ''
    dll = ''
    vst_id = 0
    libraries = {}
    reset_parameters = False

    def registry(self, value):
        return config.registry(rf'SOFTWARE\Native Instruments\{self.product}', value)

    @property
    def plugin_paths(self):
        folders = [self.registry('InstallVST64Dir'), *self.default_plugin_folders]
        return tuple(Path(folder) / self.dll for folder in folders if folder)

    def content_dir(self):
        return Path(self.registry('ContentDir') or config.COMMON_FILES_X86 / 'Native Instruments' / self.product)

    def problem(self):
        problem = super().problem()
        if problem:
            return problem
        _, site, candidates = inspect_build(self.plugin)
        if site is None:
            return (f'This {self.label} build is not supported: its preset loader was not recognized '
                    f'({candidates} candidate sites instead of 1).')
        return None

    def build(self) -> str:
        digest = inspect_build(self.plugin)[0]
        return VERIFIED_BUILDS.get(digest) or 'unverified build (loader found by pattern)'

    def identity(self):
        return inspect_build(self.plugin)[0] + (':' + self.version if self.version else '')

    def prepare(self) -> Path:
        problem = self.problem()
        if problem:
            raise ValueError(problem)
        source = self.plugin.resolve()
        digest, site, _ = inspect_build(source)
        data2 = bytearray(source.read_bytes())
        data2[site:site + 4] = bytes(4)
        target = config.DATA / 'plugin' / f'{self.product}-preset-loader.dll'
        if target.resolve() == source:
            raise ValueError('Working copy must be separate from the installed plugin.')
        if not target.exists() or core.sha(target.read_bytes()) != core.sha(data2):
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = target.with_suffix('.tmp')
            temporary.write_bytes(data2)
            temporary.replace(target)
        config.write_json(target.with_suffix('.json'), {
            'source': str(source), 'source_sha256': digest, 'build': self.build(),
            'working_copy': str(target), 'working_copy_sha256': core.sha(data2), 'file_offset': hex(site),
            'original_bytes': '01000000', 'replacement_bytes': '00000000',
            'purpose': 'Use native preset load mode instead of host-state restore mode.'})
        return target

    def discover(self, roots=None):
        presets = []
        for path in self.files(roots):
            library = next((self.libraries[part] for part in path.parts if part in self.libraries), 'User')
            presets.append(Preset(path.stem, str(path), str(path), str(path.parent),
                                  library=library, categories=ni_categories(path.read_bytes())))
        return unique(presets)

    def open(self, spec, plugin=None):
        return NIRenderer(spec, self, plugin or self.prepare())


class MassiveBackend(NIBackend):
    name, label = 'massive', 'Native Instruments Massive'
    product, dll, vst_id = 'Massive', 'Massive.dll', 0x4e694d61
    default_plugin_folders = (config.PROGRAM_FILES / 'Steinberg/VSTPlugins/Native Instruments',)
    extensions = ('.nmsv',)
    libraries = {'Massive Factory': 'Factory', 'Urban Arsenal 1': 'Urban Arsenal 1', 'Urban Arsenal 2': 'Urban Arsenal 2',
                 'Massive Expansion Vol. 1': 'Massive Expansion Vol. 1',
                 'Massive Expansion Vol. 2': 'Massive Expansion Vol. 2', 'Massive Threat': 'Massive Threat'}

    def library_roots(self):
        return [self.content_dir(), config.DOCUMENTS / 'Native Instruments/Massive/Sounds',
                config.DOCUMENTS / 'Native Instruments/User Content/Massive']


class FM8Backend(NIBackend):
    name, label = 'fm8', 'Native Instruments FM8'
    product, dll, vst_id = 'FM8', 'FM8.dll', 0x4e696638
    default_plugin_folders = (config.PROGRAM_FILES / 'Native Instruments/VSTPlugins 64 bit',)
    extensions = ('.nfm8',)
    libraries = {name: name for name in ('FM8 Factory', 'FM7 Legacy', 'Transient Attacks')}
    reset_parameters = True
    version = 'fresh-parameters-v1'

    def library_roots(self):
        return [self.content_dir() / 'Sounds', config.DOCUMENTS / 'Native Instruments/FM8/Sounds',
                config.DOCUMENTS / 'Native Instruments/User Content/FM8']


class NIRenderer(PluginRenderer):
    PREROLL = 0
    SILENCE = 1e-7

    def __init__(self, spec, backend, plugin):
        super().__init__(spec, plugin)
        self.backend = backend
        if backend.reset_parameters:
            self.initial = [self.plugin.get_parameter(i) for i in range(self.plugin.get_plugin_parameter_size())]

    def render(self, preset):
        if self.backend.reset_parameters:
            for index, value in enumerate(self.initial):
                self.plugin.set_parameter(index, value)
            self.plugin.clear_midi()
            self.run(.05)
        path = self.file('preset.fxp')
        path.write_bytes(wrap_preset(Path(preset.source), self.backend.vst_id))
        if not self.plugin.load_preset(str(path)):
            raise RuntimeError('Host rejected preset container.')
        parameters = np.array([value for _, value in self.plugin.get_patch()], dtype=np.float32)
        return self.play(), core.sha(parameters.tobytes())
