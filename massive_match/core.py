from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import tempfile
import time

import numpy as np
import soundfile as sf

from .config import DATA, load_settings, update_settings, write_json

ANALYSIS_RATE = 22050
FEATURE_VERSION = 3
CACHE_DIRNAME = 'MassiveMatchCache'
CACHE_MARKER = '.massive-match-cache'


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class RenderSpec:
    note: int = 60
    velocity: int = 100
    hold: float = 1.0
    tail: float = 1.0
    rate: int = 44100
    bpm: float = 120.0
    transpose: int = 0
    midi: str = ''

    def validate(self):
        if not 0 <= self.note <= 127 or not 1 <= self.velocity <= 127:
            raise ValueError('Note must be 0 to 127 and velocity 1 to 127.')
        if not 0.01 <= self.hold <= 120 or not 0 <= self.tail <= 30:
            raise ValueError('Hold must be 0.01 to 120 seconds; tail 0 to 30 seconds.')
        if not 20 <= self.bpm <= 400 or not -48 <= self.transpose <= 48:
            raise ValueError('Tempo must be 20 to 400 BPM; transpose -48 to 48 semitones.')
        if self.rate not in (22050, 44100, 48000):
            raise ValueError('Supported render rates: 22050, 44100, 48000.')
        if self.midi and not Path(self.midi).is_file():
            raise ValueError('MIDI file does not exist.')


def parse_note(text) -> int:
    text = str(text).strip()
    if text.isdigit():
        return int(text)
    match = re.fullmatch(r'([A-Ga-g])([#b]?)(-?\d+)', text)
    if not match:
        raise ValueError(f'{text!r} is not a note: use an FL note such as E7 or C#5, or a MIDI number 0 to 127.')
    base = {'C': 0, 'D': 2, 'E': 4, 'F': 5, 'G': 7, 'A': 9, 'B': 11}[match[1].upper()]
    return int(match[3]) * 12 + base + {'': 0, '#': 1, 'b': -1}[match[2]]


def midi_notes(spec: RenderSpec):
    if not spec.midi:
        pitch = spec.note + spec.transpose
        if not 0 <= pitch <= 127:
            raise ValueError('Transposed note falls outside MIDI range.')
        return [(pitch, spec.velocity, 0.1, spec.hold)], spec.hold + spec.tail + 0.1
    import mido
    mid = mido.MidiFile(spec.midi)
    if mid.type == 2:
        raise ValueError('Type-2 MIDI is not supported; export a type-0 or type-1 file.')
    active, notes, elapsed = {}, [], 0.1
    for msg in mid:
        elapsed += msg.time
        if msg.type not in ('note_on', 'note_off'):
            continue
        key = (msg.channel, msg.note)
        if msg.type == 'note_on' and msg.velocity:
            active.setdefault(key, []).append((elapsed, msg.velocity))
        elif active.get(key):
            start, velocity = active[key].pop(0)
            pitch = msg.note + spec.transpose
            if not 0 <= pitch <= 127:
                raise ValueError('Transposed MIDI note falls outside MIDI range.')
            notes.append((pitch, velocity, start, max(.001, elapsed - start)))
    if any(active.values()):
        raise ValueError('MIDI contains notes without note-off events.')
    if not notes:
        raise ValueError('MIDI contains no complete notes.')
    duration = max(n[2] + n[3] for n in notes) + spec.tail
    if duration > 180:
        raise ValueError('Use a short MIDI excerpt (maximum rendered length: 180 seconds).')
    return notes, duration


def mono_at_rate(audio, rate):
    from scipy import signal
    audio = np.asarray(audio, dtype=np.float32)
    if audio.ndim == 2:
        mono = audio.mean(axis=1)
        if np.linalg.norm(mono) < .1 * np.linalg.norm(audio[:, 0]):
            mono = audio[:, np.argmax(np.mean(audio ** 2, axis=0))]
        audio = mono
    if not len(audio) or not np.isfinite(audio).all():
        raise ValueError('Empty or invalid reference audio.')
    if rate != ANALYSIS_RATE:
        divisor = math.gcd(int(rate), ANALYSIS_RATE)
        audio = signal.resample_poly(audio, ANALYSIS_RATE // divisor, int(rate) // divisor)
    peak = np.max(np.abs(audio))
    if peak < 1e-7:
        raise ValueError('Audio is silent.')
    return audio / peak


def features(audio, rate, length=None):
    from scipy import signal, ndimage
    y = mono_at_rate(audio, rate)
    active = np.flatnonzero(np.abs(y) > .01)
    y = y[max(0, active[0] - 110):] if len(active) else y
    if length is not None:
        samples = max(1, round(length * ANALYSIS_RATE))
        y = np.pad(y[:samples], (0, max(0, samples - len(y))))
    y = np.pad(y, (0, max(0, 2048 - len(y))))
    y /= max(float(np.sqrt(np.mean(y * y))), 1e-7)
    result = {}
    edges = np.geomspace(30, ANALYSIS_RATE / 2, 97)
    for size in (512, 2048):
        freqs, times, z = signal.stft(y, ANALYSIS_RATE, nperseg=size, noverlap=size * 3 // 4, boundary='zeros')
        magnitude = np.abs(z)
        bands = []
        for lo, hi in zip(edges[:-1], edges[1:]):
            bins = np.flatnonzero((freqs >= lo) & (freqs < hi))
            if not len(bins):
                bins = [np.argmin(abs(freqs - (lo + hi) / 2))]
            bands.append(np.sqrt(np.mean(magnitude[bins] ** 2, axis=0)))
        bands = np.asarray(bands)
        log = np.log1p(100 * bands)
        grid = np.linspace(0, min(len(y) / ANALYSIS_RATE, 12), 96)
        result[f's{size}'] = np.asarray([np.interp(grid, times, row) for row in log], dtype=np.float32)
        mean = np.mean(bands, axis=1)
        result[f'm{size}'] = (mean / max(np.linalg.norm(mean), 1e-9)).astype(np.float32)
    hop = 220
    n = len(y) // hop
    env = np.sqrt(np.mean(y[:n * hop].reshape(n, hop) ** 2, axis=1))
    env = env / max(float(env.max()), 1e-8)
    result['env'] = np.interp(np.linspace(0, len(env) - 1, 96), np.arange(len(env)), env).astype(np.float32)
    padded = np.pad(y, (0, max(0, 8192 - len(y))))
    _, power = signal.welch(padded, ANALYSIS_RATE, nperseg=8192, noverlap=4096)
    detail = ndimage.gaussian_filter1d(np.sqrt(power), 1)
    result['detail'] = (detail / max(np.linalg.norm(detail), 1e-9)).astype(np.float32)
    result['seconds'] = np.float32(len(y) / ANALYSIS_RATE)
    return result


def _cosine_distance(a, b):
    return 1 - float(np.dot(a, b) / max(np.linalg.norm(a) * np.linalg.norm(b), 1e-9))


def distance(reference, candidate, bandwidth=11025):
    edges = np.geomspace(30, ANALYSIS_RATE / 2, 97)
    mask = np.sqrt(edges[:-1] * edges[1:]) <= bandwidth
    if mask.sum() < 8:
        raise ValueError('Comparison bandwidth is too low.')
    spectral = []
    for size in (512, 2048):
        a, b = reference[f's{size}'][mask], candidate[f's{size}'][mask]
        choices = []
        for shift in (-2, -1, 0, 1, 2):
            aa, bb = (a[:, -shift:], b[:, :shift]) if shift < 0 else ((a[:, :-shift], b[:, shift:]) if shift else (a, b))
            weights = np.linspace(1.5, 1, aa.shape[1])[None, :]
            choices.append(float(np.mean(abs(aa - bb) * weights)))
        cosine = _cosine_distance(reference[f'm{size}'][mask], candidate[f'm{size}'][mask])
        spectral.append(.8 * min(choices) + .2 * max(0, cosine))
    envelope = float(np.mean(abs(reference['env'] - candidate['env'])))
    frequencies = np.fft.rfftfreq(8192, 1 / ANALYSIS_RATE)
    detail = (frequencies >= 40) & (frequencies <= bandwidth)
    fine = _cosine_distance(reference['detail'][detail], candidate['detail'][detail])
    return .65 * max(0, fine) + .30 * float(np.mean(spectral)) + .05 * envelope


def cache_root(folder=None) -> Path:
    folder = Path(folder or DATA).expanduser().resolve()
    if folder.name == CACHE_DIRNAME:
        folder = folder.parent
    return folder / CACHE_DIRNAME


def clear_cache(root: Path) -> int:
    root = Path(root)
    if not root.exists():
        return 0
    if (root.name != CACHE_DIRNAME or not (root / CACHE_MARKER).is_file() or root.is_symlink()
            or root.resolve() == Path(root.anchor).resolve()):
        raise ValueError(f'Refusing to delete {root}: it is not a Massive Match cache folder.')
    freed = sum(p.stat().st_size for p in root.rglob('*') if p.is_file())
    shutil.rmtree(root, ignore_errors=True)
    return freed


def use_temp_folder(folder=None) -> Path:
    root = cache_root(folder).parent / 'MassiveMatchTemp'
    root.mkdir(parents=True, exist_ok=True)
    os.environ['TEMP'] = os.environ['TMP'] = str(root)
    tempfile.tempdir = str(root)
    return root


def prepare_cache(folder, reference, settings_path=None):
    root = cache_root(folder)
    settings = load_settings(settings_path)
    known = [Path(p) for p in settings.get('cache_roots', [])]
    freed, cleared, changes = 0, False, {}
    if reference:
        identity = sha(Path(reference).read_bytes())
        if settings.get('last_reference_sha256') != identity:
            for old in {*known, root}:
                try:
                    freed += clear_cache(old)
                except (ValueError, OSError):
                    pass
            cleared, known = True, []
        changes = {'last_reference_sha256': identity, 'last_reference': str(Path(reference).resolve())}
    root.mkdir(parents=True, exist_ok=True)
    if not (root / CACHE_MARKER).exists():
        (root / CACHE_MARKER).write_text('Render cache created by Massive Match. Safe to delete.\n', encoding='utf-8')
    update_settings(settings_path, cache_roots=sorted({str(p) for p in [*known, root]}), **changes)
    return root, cleared, freed


def cache_key(preset, spec: RenderSpec, synth, plugin):
    config = asdict(spec)
    config['midi'] = sha(Path(spec.midi).read_bytes()) if spec.midi else ''
    config.update(synth=synth, plugin=plugin, adapter=1, feature_version=1)
    return sha(preset.read() + json.dumps(config, sort_keys=True).encode())


def cached_render(preset, spec, renderer, cache, synth, plugin):
    key = cache_key(preset, spec, synth, plugin)
    directory = Path(cache) / key[:2]
    directory.mkdir(parents=True, exist_ok=True)
    wav, npz, meta = [directory / (key + suffix) for suffix in ('.wav', '.npz', '.json')]
    if wav.exists() and npz.exists() and meta.exists():
        try:
            with np.load(npz, allow_pickle=False) as saved:
                feat = dict(saved)
            info = json.loads(meta.read_text())
            if info.get('feature_version') != FEATURE_VERSION:
                audio, rate = sf.read(wav, dtype='float32')
                feat = features(audio, rate)
                np.savez_compressed(npz, **feat)
                info['feature_version'] = FEATURE_VERSION
                write_json(meta, info)
            return wav, feat, info, True
        except (ValueError, OSError, json.JSONDecodeError):
            pass
    audio, fingerprint = renderer.render(preset)
    feat = features(audio, spec.rate)
    sf.write(str(wav.with_suffix('.tmp.wav')), audio, spec.rate, subtype='FLOAT')
    wav.with_suffix('.tmp.wav').replace(wav)
    np.savez_compressed(npz, **feat)
    info = {'preset': preset.key, 'parameter_hash': fingerprint, 'peak': float(np.max(abs(audio))),
            'render': asdict(spec), 'feature_version': FEATURE_VERSION}
    write_json(meta, info)
    return wav, feat, info, False


def save_report(output, reference, results, errors, spec, synth_label):
    import csv
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    if reference:
        audio, rate = sf.read(reference)
        sf.write(output / 'reference.wav', audio, rate)
        width = max(2, len(str(len(results))))
        for i, result in enumerate(results, 1):
            copy = output / f'{i:0{width}d}.wav'
            shutil.copyfile(result['audio'], copy)
            result['audio'] = str(copy)
    write_json(output / 'results.json', {
        'reference': str(reference or ''), 'synth': synth_label, 'render': asdict(spec),
        'results': results, 'errors': errors,
        'score_note': 'Lower distance is better; scores are not confidence probabilities.'})
    with (output / 'results.csv').open('w', newline='', encoding='utf-8-sig') as stream:
        writer = csv.DictWriter(stream, fieldnames=['rank', 'name', 'score', 'bank', 'preset', 'audio'])
        writer.writeheader()
        for rank, result in enumerate(results, 1):
            writer.writerow({'rank': rank, **{k: result.get(k, '') for k in writer.fieldnames[1:]}})
    return output / 'results.json'


def search(reference, spec: RenderSpec, synth='massive', *, roots=None, library='', category='', name_filter='',
           limit=0, top=30, bandwidth=11025, workers=0, cache_folder=None, output=None, events=None):
    from . import synths
    from .catalog import discover
    from .workers import render_jobs, worker_count
    emit = events or (lambda event, **details: None)
    spec.validate()
    if limit < 0 or top < 1 or not 500 <= bandwidth <= 11025:
        raise ValueError('Limit must be nonnegative, top positive, bandwidth 500 to 11025 Hz.')
    backend = synths.get(synth) if isinstance(synth, str) else synth
    problem = backend.problem()
    if problem:
        raise ValueError(problem)
    reference = Path(reference).resolve() if reference else None
    if reference:
        audio, rate = sf.read(reference, dtype='float32')
        if len(audio) / rate > 180:
            raise ValueError('Use a reference excerpt shorter than 180 seconds.')
        ref_features = features(audio, rate)
        t = float(ref_features['seconds'])
        t2 = midi_notes(spec)[1]
        if t2 < t + 0.1:
            spec = replace(spec, tail=round(spec.tail + t + 0.1 - t2, 4))
    def catalog_progress(done, total, name):
        emit('catalog', synth=backend.label, done=done, total=total, preset=name)
    presets = [p for p in synths.select_presets(discover(backend, roots, progress=catalog_progress), library, category)
               if name_filter.casefold() in p.name.casefold()]
    if backend.discovery_stats:
        emit('discovery', synth=backend.name, counts=backend.discovery_stats)
    if limit:
        presets = presets[:limit]
    if not presets:
        raise ValueError(f'No compatible {backend.label} presets match the selected library/category and folders.')
    workers = worker_count(workers, backend, len(presets))
    cache, cleared, freed = prepare_cache(cache_folder, reference)
    if cleared:
        emit('cache', cleared=True, freed=freed, folder=str(cache))
    output = Path(output or DATA / 'runs' / time.strftime('%Y%m%d-%H%M%S'))
    plugin = backend.identity()
    errors, results, audio_prints = [], [], set()
    started = time.time()
    emit('start', total=len(presets), output=str(output.resolve()), synth=backend.label, workers=workers)
    jobs = render_jobs(presets, spec, backend, cache, plugin, workers)
    try:
        for i, (preset, rendered, error) in enumerate(jobs, 1):
            try:
                if error is not None:
                    raise RuntimeError(error)
                wav, feat, meta, hit = rendered
                if reference and abs(float(feat.get('seconds', -1)) - t) > 0.02:
                    audio, rate = sf.read(wav, dtype='float32')
                    feat = dict(feat, **features(audio, rate, t))
                score = distance(ref_features, feat, bandwidth) if reference else 0.0
                results.append({'name': preset.name, 'preset': preset.key, 'bank': preset.bank,
                                'audio': str(wav.resolve()), 'score': score, 'parameter_hash': meta['parameter_hash']})
                audio_prints.add(np.round(feat['m2048'], 4).tobytes())
                emit('progress', done=i, total=len(presets), preset=preset.name, cached=hit,
                     elapsed=round(time.time() - started, 1))
            except Exception as exc:
                errors.append({'preset': preset.key, 'error': str(exc)})
                emit('error', preset=preset.name, error=str(exc), done=i, total=len(presets))
        if not results:
            raise RuntimeError('Every preset failed to render: ' + str(errors[:3]))
        unique = len({r['parameter_hash'] for r in results})
        if len(results) >= 5 and (unique == 1 or len(audio_prints) == 1):
            raise RuntimeError('All loaded presets sound or load identically; refusing a misleading ranking.')
        results.sort(key=lambda r: (r['score'], r['name'].casefold(), r['preset'].casefold()))
        report = save_report(output, reference, results[:top] if reference else results, errors, spec, backend.label)
        emit('complete', report=str(report), successful=len(results), failed=len(errors),
             unique_parameter_sets=unique, elapsed=round(time.time() - started, 1))
        return results, errors, report
    finally:
        jobs.close()
