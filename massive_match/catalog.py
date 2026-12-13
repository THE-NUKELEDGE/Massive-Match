from dataclasses import asdict
import json
import os
from pathlib import Path
import tempfile

from . import config, core

SCHEMA = 1


def _manifest(backend, roots):
    files = sorted(set(backend.files(roots)), key=lambda p: str(p).casefold())
    return [[str(path), path.stat().st_size, path.stat().st_mtime_ns, path.stat().st_ctime_ns] for path in files]


def _code_version():
    sources = sorted((config.PACKAGE / 'synths').glob('*.py')) + [config.PACKAGE / 'omni_metadata.py', Path(__file__)]
    return core.sha(b''.join(path.read_bytes() for path in sources))


def discover(backend, roots=None, cache_dir=None, progress=None):
    from .synths import Preset
    roots = sorted({str(p.expanduser().resolve()) for p in backend.roots(roots)}, key=str.casefold)
    identity = {'synth': backend.name, 'roots': roots}
    target = Path(cache_dir or config.DATA / 'catalogs') / f'{backend.name}-{core.sha(json.dumps(identity).encode())}.json' # Fuck this line in particular
    m = _manifest(backend, roots)
    signature = dict(identity, schema=SCHEMA, policy=_code_version(), files=m)
    try:
        saved = json.loads(target.read_text(encoding='utf-8'))
        if saved['signature'] == signature:
            records = saved['presets']
            if core.sha(json.dumps(records, sort_keys=True).encode()) != saved['checksum']:
                raise ValueError('Catalog checksum mismatch')
            backend.discovery_stats = saved['stats']
            return [Preset(**dict(record, payload=bytes.fromhex(record['payload']), categories=tuple(record['categories'])))
                    for record in records]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    backend.progress = progress
    try:
        presets = backend.discover(roots)
    finally:
        backend.progress = None
    if _manifest(backend, roots) != m:
        return presets
    records = [dict(asdict(p), payload=p.payload.hex()) for p in presets]
    value = {'signature': signature, 'presets': records, 'stats': backend.discovery_stats,
             'checksum': core.sha(json.dumps(records, sort_keys=True).encode())}
    temporary = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=target.parent, prefix=target.stem,
                                         suffix='.tmp', delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(value, stream, separators=(',', ':'))
        os.replace(temporary, target)
    except OSError:
        pass
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return presets
