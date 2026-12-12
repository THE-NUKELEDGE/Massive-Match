from __future__ import annotations

from collections import Counter
from dataclasses import replace
import html
from pathlib import Path
import re
import xml.etree.ElementTree as ET

from .. import config
from ..omni_metadata import require_sphereone_preset, require_trilian_preset, sphereone_eligibility, trilian_eligibility
from .base import Backend, HostedRenderer, Preset, unique


def steam_folder() -> Path | None:
    candidates = [config.PROGRAM_DATA / 'Spectrasonics/STEAM', config.APP_DATA / 'Spectrasonics/STEAM',
                  *(drive / 'Spectrasonics/STEAM' for drive in config.drives())]
    return next((path for path in candidates if path.is_dir()), None)


def db_entries(path: Path, extension):
    head = b''
    with open(path, 'rb') as stream:
        while b'</FileSystem>' not in head:
            chunk = stream.read(1 << 20)
            if not chunk or len(head) > 64 << 20:
                raise ValueError(f'No file table in {path.name}.')
            head += chunk
    if not head.startswith(b'<FileSystem>'):
        raise ValueError(f'Not a Spectrasonics library: {path.name}.')
    end = head.index(b'</FileSystem>') + len(b'</FileSystem>')
    base = end + 1
    folders = []
    for match in re.finditer(rb'<(/?)(DIR|FILE)\b([^>]*)>', head[:end]):
        closing, tag, attributes = match.groups()
        if tag == b'DIR':
            if closing:
                folders.pop()
            elif not attributes.rstrip().endswith(b'/'):
                folders.append(html.unescape(re.search(rb'name="([^"]*)"', attributes)[1].decode('utf-8', 'replace')))
            continue
        fields = dict(re.findall(rb'(\w+)="([^"]*)"', attributes))
        name = html.unescape(fields[b'name'].decode('utf-8', 'replace'))
        if name.lower().endswith(extension):
            yield '/'.join(folders), name, base + int(fields[b'offset']), int(fields[b'size'])


class SteamBackend(Backend):
    product = ''
    patch = ''
    workers = 2

    def library_roots(self):
        steam = steam_folder()
        return [steam / self.product / 'Settings Library/Patches'] if steam else []

    def library_files(self, path: Path) -> bool:
        return True

    def patches(self, roots, counts):
        for path in self.files(roots):
            if path.suffix.lower() == self.patch:
                preset = Preset(path.stem, str(path), str(path), str(path.parent))
                yield preset, preset.read(), None
                continue
            if not self.library_files(path):
                continue
            try:
                entries = list(db_entries(path, self.patch))
            except (ValueError, OSError):
                continue
            with path.open('rb') as stream:
                for folder, name, offset, size in entries:
                    inner = f'{folder}/{name}' if folder else name
                    preset = Preset(name[:-len(self.patch)], f'{path}::{inner}', str(path),
                                    f'{path.stem} / {folder}' if folder else path.stem, offset, size)
                    stream.seek(offset)
                    data = stream.read(size)
                    if len(data) != size:
                        counts['truncated'] += 1
                        continue
                    yield preset, data, folder

    def discover(self, roots=None):
        presets, counts = [], Counter()
        for preset, data, folder in self.patches(roots, counts):
            allowed, reason = self.eligibility(data, preset.source)
            counts[reason] += 1
            if allowed:
                presets.append(self.describe(preset, data, folder))
        self.discovery_stats = dict(counts)
        return unique(presets)


class SphereOneBackend(SteamBackend):
    name, label = 'sphereone', 'Omnisphere 1 (SphereOne)'
    plugin_paths = (config.PROGRAM_FILES_X86 / 'Steinberg/VSTPlugins/SphereOne.dll',)
    product, patch = 'Omnisphere', '.prt_omn'
    extensions = ('.prt_omn', '.db')
    version = 'omni1-metadata-policy-v1'
    eligibility = staticmethod(sphereone_eligibility)

    def describe(self, preset, data, folder):
        descriptions = list(ET.fromstring(data).iter('ENTRYDESCR'))
        names = (' '.join(e.get('library', '') for e in descriptions) + ' ' + Path(preset.source).stem).casefold()
        library = 'Atmosphere' if 'atmosphere' in names else 'Omni' if 'omnisphere' in names else 'User'
        folder = preset.bank.partition(' / ')[2].split('/')[0].strip()
        types = [tag[5:] for e in descriptions for tag in e.get('ATTRIB_VALUE_DATA', '').split(';')
                 if tag.startswith('Type=') and tag[5:]]
        categories = (folder,) if folder else tuple(sorted(set(types))) or ('Uncategorized',)
        return replace(preset, library=library, categories=categories)

    def open(self, spec):
        return SphereOneRenderer(spec, self.plugin)


class SphereOneRenderer(HostedRenderer):
    KIND, NAME, SUFFIX = 'sphereone', 'Omnisphere', '.prt_omn'
    SILENT_MESSAGE = 'Silent render for this Omnisphere 1/legacy patch at these settings.'

    def prepare(self, preset):
        data = preset.read()
        require_sphereone_preset(data, preset.source)
        if not data.lstrip().startswith(b'<AmberPart'):
            raise ValueError('Not a readable Omnisphere patch (encrypted or unsupported library).')
        return data


class TrilianBackend(SteamBackend):
    name, label = 'trilian', 'Spectrasonics Trilian'
    plugin_paths = (config.PROGRAM_DATA / 'Spectrasonics/plug-ins/64bit/Trilian.dll',)
    product, patch = 'Trilian', '.prt_trl'
    extensions = ('.prt_trl', '.db')
    eligibility = staticmethod(trilian_eligibility)

    def library_files(self, path):
        return path.parent.name.casefold() == 'factory'

    def describe(self, preset, data, folder):
        if folder is None:
            library, folder = 'User', Path(preset.source).parent.name
        else:
            library = Path(preset.source).stem
        category = folder.split('/')[0].strip() if folder else ''
        return replace(preset, library=library, categories=(category or 'Uncategorized',))

    def open(self, spec):
        return TrilianRenderer(spec, self.plugin)


class TrilianRenderer(HostedRenderer):
    KIND, NAME, SUFFIX = 'trilian', 'Trilian', '.prt_trl'
    SILENT_MESSAGE = 'Silent Trilian render at these notes/velocities.'
    X86 = False
    SETTLES = (.3, 2.0)

    def prepare(self, preset):
        data = preset.read()
        require_trilian_preset(data, preset.source)
        return data
