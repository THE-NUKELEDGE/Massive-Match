import argparse
from collections import Counter
import os
from pathlib import Path
import sys

import soundfile

from . import config, core

USAGE = '''
  massive-match search sample.wav --synth massive --note E7
  massive-match synths
  massive-match doctor
  massive-match list --synth fm8 --library "FM8 Factory"
'''


class Unavailable(Exception):
    pass


def parser():
    from .synths import BACKENDS
    from .synths.osirus import ARP_CHOICES
    from .synths.vanguard import ALIAS_FREE_MODES

    root = argparse.ArgumentParser(prog='massive-match', description=USAGE,
                                   formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = root.add_subparsers(dest='command', required=True, metavar='command')

    synth = argparse.ArgumentParser(add_help=False)
    group = synth.add_argument_group('presets')
    group.add_argument('--synth', '-s', default='massive', choices=list(BACKENDS), metavar='NAME',
                       help='synth to search (see `massive-match synths`; default: massive)')
    group.add_argument('--presets', action='append', default=[], metavar='PATH',
                       help='extra preset file or folder; repeat for several')
    group.add_argument('--only', action='store_true',
                       help="search only the --presets folders")
    group.add_argument('--library', default='', help='only this library (see `massive-match libraries`)')
    group.add_argument('--category', default='', help='only this category (see `massive-match categories`)')
    group.add_argument('--filter', default='', metavar='TEXT', help='only presets whose name contains TEXT')

    render = argparse.ArgumentParser(add_help=False)
    group = render.add_argument_group('what to play')
    group.add_argument('--note', '-n', type=core.parse_note, default=60,
                       help='MIDI number or FL Studio note name (C5 = 60, E7 = 88; default 60)')
    group.add_argument('--velocity', type=int, default=100)
    group.add_argument('--hold', type=float, help='seconds the note is held (default: the reference length, else 1)')
    group.add_argument('--tail', type=float, default=0, help='seconds rendered after release (default 0)')
    group.add_argument('--midi', default='', metavar='FILE',
                       help='play MIDI phrase instead (notes, velocities, tempo; controllers ignored)')
    group.add_argument('--transpose', type=int, default=0, help='self-explanatory')
    group.add_argument('--bpm', type=float, default=120, help='self-explanatory')
    group.add_argument('--rate', type=int, default=44100, choices=(22050, 44100, 48000))
    group = render.add_argument_group('rendering')
    group.add_argument('--workers', '-w', type=int, default=0, help='parallel synth hosts: 0 = automatic, 1-16')
    group.add_argument('--cache-folder', metavar='DIR',
                       help='render cache location (default: last used, or the data folder)')
    group.add_argument('--limit', type=int, default=0, help='render at most this many presets (0 = all)')
    group = render.add_argument_group('synth-specific')
    group.add_argument('--osirus-arp', choices=ARP_CHOICES, default='patch', metavar='{patch,off,1-64}',
                       help="Osirus: keep each single's arpeggiator, switch it off, or play pattern 1-64")
    group.add_argument('--vanguard-reboot', action=argparse.BooleanOptionalAction, default=True,
                       help='Vanguard: a new instance per patch, so renders do not depend on order (default on)')
    group.add_argument('--vanguard-alias-free', choices=ALIAS_FREE_MODES, default='on',
                       help='Vanguard: alias-free oscillators always on, as saved in each patch, or off')

    command = commands.add_parser('search', parents=[synth, render], help='rank presets by similarity to a recording',
                                  description='Render presets and rank them by distance to REFERENCE (lower is better).')
    command.add_argument('reference', help='the recording to match (WAV, FLAC, AIFF, OGG)')
    command.add_argument('--top', type=int, default=30, help='results kept in the report (default 30)')
    command.add_argument('--bandwidth', type=float,
                         help='ignore frequencies above this many Hz (default: half the reference sample rate, max 11025)')
    command.add_argument('--output', '-o', metavar='DIR', help='report folder (default: <data>/runs/<time>)')
    command.add_argument('--open', action='store_true', help='open the HTML report when done')
    commands.add_parser('index', parents=[synth, render], help='render presets into the cache without comparing')
    commands.add_parser('list', parents=[synth], help='list the presets a search would use')
    commands.add_parser('libraries', parents=[synth], help="list a synth's libraries and preset counts")
    commands.add_parser('categories', parents=[synth], help="list a synth's categories and preset counts")
    commands.add_parser('synths', help='list supported synths and whether each is installed')
    commands.add_parser('doctor', help='show where plugins, presets and data were looked for')
    command = commands.add_parser('paths', help='show the default location of every plugin, preset folder and data file')
    command.add_argument('name', nargs='?', choices=list(BACKENDS), metavar='SYNTH', help='only this synth')
    commands.add_parser('setup', help='create config.toml, prepare plugins, install the 32-bit host runtime')
    command = commands.add_parser('clear-cache', help='self-explanatory')
    command.add_argument('--cache-folder', metavar='DIR')
    return root


class Progress:
    def __init__(self):
        self.shown = False
        self.cataloging = False

    def bar(self, details):
        filled = 30 * details['done'] // max(details['total'], 1)
        line = f"\r[{'#' * filled}{'.' * (30 - filled)}] {details['done']}/{details['total']} {details['preset'][:40]}"
        sys.stderr.write(line.ljust(100)[:120])
        sys.stderr.flush()
        self.shown = True

    def __call__(self, name, **details):
        if name == 'catalog':
            if not self.cataloging:
                self.cataloging = True
                print(f"Building the {details['synth']} preset catalog. This happens once and can take "
                      f"10 minutes or more.", file=sys.stderr)
            self.bar(details)
            if details['done'] >= details['total']:
                self.end()
        elif name in ('progress', 'error'):
            if name == 'error':
                sys.stderr.write(f"\r  skipped {details['preset']}: {details['error']}".ljust(100) + '\n')
            self.bar(details)
        elif name == 'start':
            print(f"{details['synth']}: {details['total']:,} presets, {details['workers']} worker(s)", file=sys.stderr)
        elif name == 'cache' and details.get('cleared'):
            print(f"New reference: cleared {details['freed'] / 1e6:.0f} MB of old renders.", file=sys.stderr)
        elif name == 'discovery':
            counts = ', '.join(f'{k}: {v:,}' for k, v in details['counts'].items())
            print(f'Discovery: {counts}', file=sys.stderr)
        elif name == 'complete':
            self.end()
            print(f"Rendered {details['successful']:,} presets ({details['failed']:,} skipped) in {details['elapsed']} s.",
                  file=sys.stderr)

    def end(self):
        if self.shown:
            sys.stderr.write('\n')
            self.shown = False


def table(rows, headers):
    rows = [[str(cell) for cell in row] for row in rows]
    widths = [max([len(h)] + [len(r[i]) for r in rows]) for i, h in enumerate(headers)] # Leave a like if you hate arrays
    widths[-1] = 0
    print('  '.join(h.ljust(w) for h, w in zip(headers, widths)).rstrip())
    for row in rows:
        print('  '.join(c.ljust(w) for c, w in zip(row, widths)).rstrip())


def backend_for(args, require=True):
    from . import synths
    backend = synths.get(args.synth)
    if hasattr(args, 'osirus_arp'):
        if backend.name == 'osirus':
            backend.options['arp'] = args.osirus_arp
        if backend.name == 'vanguard':
            backend.options.update(reboot=args.vanguard_reboot, alias_free=args.vanguard_alias_free)
    if require and backend.problem():
        raise Unavailable(backend.problem())
    return backend


def roots_for(args, backend):
    extra = [Path(p) for p in args.presets]
    if args.only and not extra:
        raise ValueError('--only needs at least one --presets folder.')
    return extra if args.only else [*backend.roots(), *extra]


def presets_for(args):
    from .catalog import discover
    from .synths import select_presets
    backend = backend_for(args, require=False)
    progress = Progress()
    try:
        presets = discover(backend, roots_for(args, backend), progress=lambda done, total, name: progress(
            'catalog', synth=backend.label, done=done, total=total, preset=name))
    finally:
        progress.end()
    presets = select_presets(presets, args.library, args.category)
    return [p for p in presets if args.filter.casefold() in p.name.casefold()]


def cache_folder(args):
    return args.cache_folder or config.load_settings().get('cache_folder') or str(config.DATA)


def search(args, reference=None):
    backend = backend_for(args)
    hold = args.hold
    if hold is None:
        hold = round(soundfile.info(reference).duration, 3) if reference and not args.midi else 1.0
    spec = core.RenderSpec(note=args.note, velocity=args.velocity, hold=hold, tail=args.tail, rate=args.rate,
                           bpm=args.bpm, transpose=args.transpose, midi=args.midi)
    bandwidth = getattr(args, 'bandwidth', None)
    if bandwidth is None:
        bandwidth = min(11025, soundfile.info(reference).samplerate // 2) if reference else 11025
    core.use_temp_folder(cache_folder(args))
    progress = Progress()
    try:
        results, _, report = core.search(
            reference, spec, backend, roots=roots_for(args, backend), library=args.library, category=args.category,
            name_filter=args.filter, limit=args.limit, top=getattr(args, 'top', 30), bandwidth=bandwidth,
            workers=args.workers, cache_folder=cache_folder(args), output=getattr(args, 'output', None), events=progress)
    finally:
        progress.end()
    if reference:
        table([(i, f"{r['score']:.5f}", r['name'], r['bank']) for i, r in enumerate(results[:args.top], 1)],
              ['rank', 'distance', 'preset', 'bank'])
        print(f'\nReport: {report.parent / "index.html"}')
        print('Lower distance is better.')
        if args.open:
            os.startfile(report.parent / 'index.html')


def command_search(args):
    if not Path(args.reference).is_file():
        raise ValueError(f'Reference not found: {args.reference}')
    search(args, args.reference)


def command_list(args):
    table([(p.name, p.library, ', '.join(p.categories), p.key) for p in presets_for(args)],
          ['name', 'library', 'categories', 'source'])


def command_counts(args, field):
    counts = Counter()
    for preset in presets_for(args):
        counts.update([preset.library] if field == 'library' else preset.categories)
    table(sorted(counts.items(), key=lambda item: item[0].casefold()), [field, 'presets'])


def command_synths(args):
    from .synths import BACKENDS
    table([(name, b.label, 'not available' if b.problem() else 'ready') for name, b in BACKENDS.items()],
          ['synth', 'name', 'status'])

# I have no idea if the entire following block works on any PC besides mine because I hate installing things at runtime

def command_doctor(args):
    from .synths import BACKENDS
    from .synths.base import python32
    try:
        runtime = python32()
    except RuntimeError as exc:
        runtime = exc
    print(f'Data folder:    {config.DATA}')
    print(f'Config file:    {config.CONFIG}' + ('' if config.CONFIG.exists() else ' (not created; run `massive-match setup`)'))
    print(f'32-bit runtime: {runtime}\n')
    for name, backend in BACKENDS.items():
        problem = backend.problem()
        print(f'{name} ({backend.label})')
        print(f"  plugin   {backend.plugin}  [{'found' if backend.plugin.exists() else 'missing'}]") 
        if hasattr(backend, 'build') and not problem:
            print(f'  build    {backend.build()}')
        if problem and backend.plugin.exists():
            print(f'  problem  {problem}')
        roots = backend.roots()
        for root in roots:
            print(f'  presets  {root}' + ('' if root.exists() else '  [missing]'))
        if not roots:
            print('  presets  (none: pass --presets)')


def command_paths(args):
    from .synths import BACKENDS
    print(f'Data folder     {config.DATA}')
    print(f'Config file     {config.CONFIG}')
    print(f"32-bit runtime  {config.DATA / 'python32/python.exe'}")
    print('VST folders')
    for folder in config.vst_folders():
        print(f'  {folder}')
    for name, backend in BACKENDS.items():
        if args.name in (None, name):
            print(f'\n{name} ({backend.label})')
            for kind, paths in ('plugin', backend.plugin_paths), ('presets', backend.library_roots()):
                for path in {str(p).casefold(): p for p in paths}.values():
                    print(f'  {kind:8} {path}')
            if not backend.library_roots():
                print('  presets  (none: pass --presets)')


PYTHON32_URL = 'https://www.python.org/ftp/python/3.11.9/python-3.11.9-embed-win32.zip' # Hopefully this never goes down lol


def command_setup(args):
    import io
    import urllib.request
    import zipfile
    from .synths import BACKENDS
    from .synths.base import python32
    print(f'Config file: {config.write_config_template()}')
    try:
        python32()
    except RuntimeError:
        target = config.DATA / 'python32'
        print(f'Downloading the 32-bit Python runtime for 32-bit plugins to {target} ...')
        with urllib.request.urlopen(PYTHON32_URL, timeout=120) as response:
            zipfile.ZipFile(io.BytesIO(response.read())).extractall(target)
    print(f'32-bit runtime: {python32()}')
    for name, backend in BACKENDS.items():
        if not backend.problem():
            prepared = backend.prepare()
            if prepared:
                print(f'{name}: prepared {prepared}')
    print('`massive-match synths` to show setup synths.')


def command_clear_cache(args):
    x = {core.cache_root(cache_folder(args)), *map(Path, config.load_settings().get('cache_roots', []))}
    print(f'Freed {sum(core.clear_cache(root) for root in x) / 1e6:.0f} MB.')


COMMANDS = {'search': command_search, 'index': search, 'list': command_list,
            'libraries': lambda args: command_counts(args, 'library'),
            'categories': lambda args: command_counts(args, 'category'),
            'synths': command_synths, 'doctor': command_doctor, 'paths': command_paths, 'setup': command_setup,
            'clear-cache': command_clear_cache}


def main(argv=None):
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    args = parser().parse_args(argv)
    try:
        COMMANDS[args.command](args)
        return 0
    except KeyboardInterrupt:
        print('Interrupted. Renders that have already been run are cached. Run the same search again to resume.', file=sys.stderr) # mfw ran out of disk space
        return 130
    except Exception as exc:
        print(f'error: {exc}', file=sys.stderr)
        return 3 if isinstance(exc, Unavailable) else 1
