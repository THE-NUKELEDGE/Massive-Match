from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from contextlib import contextmanager
import atexit
import multiprocessing as mp
from multiprocessing.util import Finalize
import os

from . import core


def worker_count(requested, backend, total):
    if not isinstance(requested, int) or not 0 <= requested <= 16:
        raise ValueError('Workers must be 0 (automatic) or an integer from 1 to 16.') # Sorry if you have more than 16 cores, I don't.
    return max(1, min(requested or min(os.cpu_count() or 1, backend.workers), total))


class LazyRenderer:

    def __init__(self, backend, spec, prepared=None):
        self.backend, self.spec, self.prepared = backend, spec, prepared
        self.renderer = None

    def render(self, preset):
        if self.renderer is None:
            self.renderer = (self.backend.open(self.spec, self.prepared) if self.prepared is not None
                             else self.backend.open(self.spec))
            atexit.register(self.close)
        return self.renderer.render(preset)

    def close(self):
        atexit.unregister(self.close)
        if self.renderer is not None:
            self.renderer.close()
            self.renderer = None


_worker = None


def _initialize(backend, spec, cache, plugin, prepared):
    global _worker
    renderer = LazyRenderer(backend, spec, prepared)
    _worker = renderer, spec, cache, plugin
    Finalize(None, renderer.close, exitpriority=10)


def _render(preset):
    renderer, spec, cache, plugin = _worker
    try:
        return core.cached_render(preset, spec, renderer, cache, renderer.backend.name, plugin), None
    except Exception as exc:
        return None, str(exc)


@contextmanager
def _single_math_thread():
    keys = ('OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS', 'MKL_NUM_THREADS', 'NUMEXPR_NUM_THREADS')
    previous = {key: os.environ.get(key) for key in keys}
    os.environ.update({key: '1' for key in keys})
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def render_jobs(presets, spec, backend, cache, plugin, workers=1):
    if workers == 1:
        renderer = LazyRenderer(backend, spec)
        try:
            for preset in presets:
                try:
                    yield preset, core.cached_render(preset, spec, renderer, cache, backend.name, plugin), None
                except Exception as exc:
                    yield preset, None, str(exc)
        finally:
            renderer.close()
        return

    d = {}
    for preset in presets:
        try:
            d.setdefault(core.cache_key(preset, spec, backend.name, plugin), []).append(preset)
        except Exception as exc:
            yield preset, None, str(exc)
    if not d:
        return
    prepared = backend.prepare()
    jobs = iter(d.values())
    with _single_math_thread(), ProcessPoolExecutor(
            max_workers=min(workers, len(d)), mp_context=mp.get_context('spawn'),
            initializer=_initialize, initargs=(backend, spec, cache, plugin, prepared)) as pool:
        pending = {}

        def submit():
            group = next(jobs, None)
            if group is not None:
                pending[pool.submit(_render, group[0])] = group
            return group is not None

        for _ in range(workers * 2):
            if not submit():
                break
        while pending:
            completed, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in completed:
                group = pending.pop(future)
                result, error = future.result()
                for preset in group:
                    yield preset, result, error
                submit()
