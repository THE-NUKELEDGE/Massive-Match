import copy
import ctypes as c
from ctypes import wintypes as w
import hashlib
import json
import os
import struct
import sys
import time
import traceback
import xml.etree.ElementTree as ET

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from omni_metadata import require_sphereone_preset, require_trilian_preset
from winutil import DIALOGS, QUIET, PROCESS_LOCAL_WINDOWS, guard_foreground, pump_messages, silence_dialogs

BLOCK = 512
SSIZE = c.c_ssize_t
Callback = c.CFUNCTYPE(SSIZE, c.c_void_p, c.c_int32, c.c_int32, SSIZE, c.c_void_p, c.c_float)
Process = c.CFUNCTYPE(None, c.c_void_p, c.POINTER(c.POINTER(c.c_float)), c.POINTER(c.POINTER(c.c_float)), c.c_int32)


class Effect(c.Structure):
    _fields_ = [('magic', c.c_int32), ('dispatcher', Callback), ('process', c.c_void_p),
                ('setParameter', c.c_void_p), ('getParameter', c.c_void_p), ('numPrograms', c.c_int32),
                ('numParams', c.c_int32), ('numInputs', c.c_int32), ('numOutputs', c.c_int32),
                ('flags', c.c_int32), ('r1', c.c_void_p), ('r2', c.c_void_p), ('initialDelay', c.c_int32),
                ('realQualities', c.c_int32), ('offQualities', c.c_int32), ('ioRatio', c.c_float),
                ('object', c.c_void_p), ('user', c.c_void_p), ('uniqueID', c.c_int32), ('version', c.c_int32),
                ('processReplacing', c.c_void_p), ('processDoubleReplacing', c.c_void_p),
                ('future', c.c_char * 56)]


class TimeInfo(c.Structure):
    _fields_ = [('samplePos', c.c_double), ('sampleRate', c.c_double), ('nanoSeconds', c.c_double),
                ('ppqPos', c.c_double), ('tempo', c.c_double), ('barStartPos', c.c_double),
                ('cycleStartPos', c.c_double), ('cycleEndPos', c.c_double), ('timeSigNumerator', c.c_int32),
                ('timeSigDenominator', c.c_int32), ('smpteOffset', c.c_int32), ('smpteFrameRate', c.c_int32),
                ('samplesToNextClock', c.c_int32), ('flags', c.c_int32)]


class MidiEvent(c.Structure):
    _fields_ = [('type', c.c_int32), ('byteSize', c.c_int32), ('deltaFrames', c.c_int32), ('flags', c.c_int32),
                ('noteLength', c.c_int32), ('noteOffset', c.c_int32), ('midiData', c.c_ubyte * 4),
                ('detune', c.c_byte), ('noteOffVelocity', c.c_ubyte), ('r1', c.c_byte), ('r2', c.c_byte)]


def legacy_soundsources(engine):
    synth = engine.find('SYNTHENG')
    if synth is None:
        return
    oscillators = [voice.find('OSC') for voice in synth.findall('VOICE')]
    for multisample, oscillator in zip(synth.findall('MULTISAMPLE'), oscillators):
        if oscillator is None:
            continue
        for key, value in multisample.attrib.items():
            oscillator.set(key, value)
        source = multisample.find('MS_IM_0')
        if source is not None:
            for key in ('name', 'library'):
                if source.get(key) is not None:
                    oscillator.set(key, source.get(key))
        thin = multisample.find('ThinRule')
        if thin is not None and oscillator.find('ThinRule') is None:
            oscillator.insert(0, copy.deepcopy(thin))


BLOCK_MODAL_DIALOGS = False
MODAL_ERROR_PATH = None


def keep_windows_inactive():
    guard_foreground()
    hook_type = c.WINFUNCTYPE(SSIZE, c.c_int, w.WPARAM, w.LPARAM)
    user32 = c.WinDLL('user32', use_last_error=True)
    user32.SetWindowsHookExW.argtypes = [c.c_int, hook_type, w.HINSTANCE, w.DWORD]
    user32.SetWindowsHookExW.restype = w.HHOOK
    user32.CallNextHookEx.argtypes = [w.HHOOK, c.c_int, w.WPARAM, w.LPARAM]
    user32.CallNextHookEx.restype = SSIZE

    def hook(code, wparam, lparam):
        if code == 3 and BLOCK_MODAL_DIALOGS:
            name = c.create_unicode_buffer(256)
            user32.GetClassNameW(w.HWND(wparam), name, len(name))
            if name.value in ('#32770', 'SteinbergModalWindowClass'):
                title = c.create_unicode_buffer(1024)
                user32.GetWindowTextW(w.HWND(wparam), title, len(title))
                print('HALION MODAL', name.value, repr(title.value), file=sys.stderr, flush=True)
                DIALOGS.append('HALionOne requested a modal dialog (missing or unreadable preset/content).')
                if MODAL_ERROR_PATH and name.value == 'SteinbergModalWindowClass':
                    with open(MODAL_ERROR_PATH, 'w', encoding='utf-8') as stream:
                        stream.write(DIALOGS[-1])
                return 1
        if code in (5, 9):
            return 1
        return user32.CallNextHookEx(None, code, wparam, lparam)

    callback = hook_type(hook)
    if user32.SetWindowsHookExW(5, callback, None, c.windll.kernel32.GetCurrentThreadId()):
        KEEP.append(callback)


KEEP = []


def events_type(count):
    class Events(c.Structure):
        _fields_ = [('numEvents', c.c_int32), ('reserved', SSIZE), ('events', c.c_void_p * max(2, count))]
    return Events


class Host:
    IMPORTS = QUIET

    def __init__(self, dll, rate, bpm):
        self.rate, self.bpm = rate, bpm
        self.time = TimeInfo()
        self.callback = Callback(self.host)
        self.lib = c.CDLL(dll)
        silence_dialogs(self.lib._handle, self.IMPORTS)
        self.entry = getattr(self.lib, 'VSTPluginMain', None) or self.lib.main
        self.entry.argtypes, self.entry.restype = [Callback], c.POINTER(Effect)
        self.instantiate()

    def instantiate(self):
        rate = self.rate
        self.effect = self.entry(self.callback)
        if not self.effect or self.effect.contents.magic != 0x56737450:
            raise RuntimeError('DLL did not return a VST2 effect.')
        self.ef = self.effect.contents
        self.process = Process(self.ef.processReplacing)
        self.dispatch(0)
        self.dispatch(10, opt=float(rate))
        self.dispatch(11, value=BLOCK)
        self.capture_template()
        self.outputs = [(c.c_float * BLOCK)() for _ in range(max(2, self.ef.numOutputs))]
        self.inputs = [(c.c_float * BLOCK)() for _ in range(max(1, self.ef.numInputs))]
        self.out_ptrs = (c.POINTER(c.c_float) * len(self.outputs))(*[c.cast(b, c.POINTER(c.c_float)) for b in self.outputs])
        self.in_ptrs = (c.POINTER(c.c_float) * len(self.inputs))(*[c.cast(b, c.POINTER(c.c_float)) for b in self.inputs])
        self.dispatch(12, value=1)
        self.dispatch(71)

    def host(self, effect, op, index, value, ptr, opt):
        if op == 1:
            return 2400
        if op == 6:
            return 1
        if op == 7:
            return c.addressof(self.time)
        if op == 16:
            return int(self.rate)
        if op == 17:
            return BLOCK
        if op in (32, 33):
            c.memmove(ptr, b'Massive Match\0', 14)
            return 1
        if op == 34:
            return 1000
        if op == 37:
            return 1
        if op == 38:
            return 1
        return 0

    def dispatch(self, op, index=0, value=0, ptr=None, opt=0.0):
        return self.ef.dispatcher(self.effect, op, index, value, ptr, opt)

    def capture_template(self):
        size, pointer = self.get_chunk()
        self.template = c.string_at(pointer, size).rstrip(b'\0')

    def get_chunk(self):
        pointer = c.c_void_p()
        size = self.dispatch(23, ptr=c.byref(pointer))
        if size <= 0 or not pointer.value:
            raise RuntimeError('Plugin returned no state chunk.')
        return size, pointer.value

    pump = staticmethod(pump_messages)

    def set_chunk(self, data):
        buffer = c.create_string_buffer(data, len(data))
        self.dispatch(24, value=len(data), ptr=buffer)

    def load(self, preset_path, settle=.3):
        preset = ET.parse(preset_path).getroot()
        require_sphereone_preset(preset, preset_path)
        engine = preset.find('SynthEngine') if preset.tag == 'AmberPart' else None
        if engine is None:
            raise ValueError('Not an Omnisphere part (.prt_omn) file.')
        legacy_soundsources(engine)
        return self.load_engine(engine, settle)

    def load_engine(self, engine, settle):
        master = ET.fromstring(self.template)
        part = master.find('SynthSubEngine')
        part.clear()
        part.append(engine)
        base = master.find('SynthMasterEngineParamBlock/MasterEngineBaseParamBlock')
        if base is not None:
            base.set('pPan0', '3f000000')
        self.set_chunk(self.template + b'\0')
        self.set_chunk(ET.tostring(master, encoding='utf-8') + b'\0')
        self.pump(settle)
        size, pointer = self.get_chunk()
        return hashlib.sha256(c.string_at(pointer, size)).hexdigest()

    def run(self, notes, duration, out_path):
        frames = int(duration * self.rate)
        schedule = []
        for pitch, velocity, start, length in notes:
            schedule.append((int(start * self.rate), 0x90, pitch, velocity))
            schedule.append((int((start + length) * self.rate), 0x80, pitch, 0))
        schedule.sort(key=lambda e: (e[0], e[1] == 0x90))
        self.flush()
        tempo_ppq = self.bpm / 60 / self.rate
        self.time.sampleRate, self.time.tempo = float(self.rate), float(self.bpm)
        self.time.timeSigNumerator, self.time.timeSigDenominator = 4, 4
        channels = [(c.c_float * frames)(), (c.c_float * frames)()]
        for position in range(0, frames, BLOCK):
            block = [(f - position, s, n, v) for f, s, n, v in schedule if position <= f < position + BLOCK]
            if block:
                self.send(block)
            self.time.samplePos = float(position)
            self.time.ppqPos = position * tempo_ppq
            self.time.barStartPos = (self.time.ppqPos // 4) * 4
            self.time.flags = 2 | (1 << 9) | (1 << 10) | (1 << 11) | (1 << 13) | (1 if position == 0 else 0)
            self.process(self.effect, self.in_ptrs, self.out_ptrs, BLOCK)
            count = min(BLOCK, frames - position)
            for channel, source in zip(channels, self.outputs):
                c.memmove(c.addressof(channel) + position * 4, source, count * 4)
        with open(out_path, 'wb') as stream:
            for channel in channels:
                stream.write(bytes(channel))
        return frames

    def flush(self, limit=6.0):
        self.dispatch(12, value=0)
        self.dispatch(12, value=1)
        self.send([(0, 0xB0, 123, 0), (0, 0xB0, 120, 0)])
        self.time.flags = 0
        quiet = 0
        for _ in range(int(limit * self.rate / BLOCK)):
            self.process(self.effect, self.in_ptrs, self.out_ptrs, BLOCK)
            loud = any(abs(x) > 1e-5 for channel in self.outputs[:2] for x in channel)
            quiet = 0 if loud else quiet + 1
            if quiet >= 16:
                return

    def send(self, block):
        Events = events_type(len(block))
        midi = [MidiEvent(1, c.sizeof(MidiEvent), frame, 1, 0, 0, (c.c_ubyte * 4)(status, note, velocity, 0))
                for frame, status, note, velocity in block]
        events = Events(len(midi), 0)
        for i, event in enumerate(midi):
            events.events[i] = c.addressof(event)
        self.dispatch(25, ptr=c.byref(events))

    def close(self):
        self.dispatch(72)
        self.dispatch(12, value=0)
        self.dispatch(1)


class TrilianHost(Host):
    def load(self, preset_path, settle=.3):
        preset = ET.parse(preset_path).getroot()
        require_trilian_preset(preset, preset_path)
        return self.load_engine(preset.find('SynthEngine'), settle)


class HALionOneHost(Host):
    IMPORTS = {**QUIET, **PROCESS_LOCAL_WINDOWS}

    def __init__(self, dll, rate, bpm, dependency_dir):
        c.windll.ole32.CoInitializeEx(None, 2)
        import shutil
        backing = os.path.join(os.environ.get('WINDIR', r'C:\Windows'), 'SysWOW64', 'SYNSOEMU_real.dll') # This may break something since it's not normally named SYNSOEMU_real but just SYNSOEMU.dll
        if os.path.isfile(backing):
            target = os.path.join(dependency_dir, 'SYNSOEMU.DLL') # I mean shhh there's no piracy here. If you doubt I wrote this myself, an LLM would never let me work with pirated plugins.
            shutil.copyfile(backing, target)
            self.dependency = c.WinDLL(target)
        super().__init__(dll, rate, bpm)
        for _ in range(20):
            self.dispatch(19)
            self.dispatch(53)
            self.process(self.effect, self.in_ptrs, self.out_ptrs, BLOCK)
            self.pump(.05)
        silence_dialogs(self.lib._handle, self.IMPORTS)
        if hasattr(self, 'dependency'):
            silence_dialogs(self.dependency._handle)

    HOST_CAN_DO = {b'sendVstEvents', b'sendVstMidiEvent', b'sendVstTimeInfo', b'receiveVstEvents',
                   b'receiveVstMidiEvent', b'receiveVstTimeInfo'}

    def host(self, effect, op, index, value, ptr, opt):
        if op == 37:
            return 1 if ptr and c.string_at(ptr) in self.HOST_CAN_DO else 0
        return super().host(effect, op, index, value, ptr, opt)

    def load(self, preset_path, settle=.3):
        with open(preset_path, 'rb') as stream:
            data = stream.read()
        if ET.fromstring(data).tag != 'HalionSynthEnginePreset':
            raise ValueError('Not a HALionOne engine preset.')
        self.set_chunk(self.template)
        self.set_chunk(data)
        self.pump(settle)
        return hashlib.sha256(data).hexdigest()


class VanguardHost(Host):
    ALIAS_FREE = 94
    KNOWN_BUILD = 'bb36f31808c150d5b034f13f0dcdc53d8e7cbcc06c350f29fc73e3975d586f3d'
    TABLES_RVA, TABLE_SLOTS, TABLES_BUILT = 0x710a8, 32, 26
    SEEDS = {0x5f000: 0x5EED0001, 0x60ca0: 0x5EED0002}

    def __init__(self, dll, rate, bpm, reboot=True, alias_free='on'):
        if alias_free not in ('on', 'patch', 'off'):
            raise ValueError('alias_free must be on, patch or off.')
        self.reboot, self.alias_free = reboot, alias_free
        with open(dll, 'rb') as stream:
            self.known = hashlib.sha256(stream.read()).hexdigest() == self.KNOWN_BUILD
        super().__init__(dll, rate, bpm)
        self.keeper = self.entry(self.callback)
        self.keeper.contents.dispatcher(self.keeper, 0, 0, 0, None, 0.0)
        self.build_tables()

    def tables_built(self):
        base = self.lib._handle + self.TABLES_RVA
        return sum(1 for i in range(self.TABLE_SLOTS) if c.c_uint32.from_address(base + 4 * i).value)

    def build_tables(self, timeout=10.0):
        if not self.known:
            self.pump(4.0)
            return
        deadline = time.time() + timeout
        while self.tables_built() < self.TABLES_BUILT:
            if time.time() > deadline:
                raise RuntimeError('Vanguard did not build its alias-free wavetables (%d of %d).'
                                   % (self.tables_built(), self.TABLES_BUILT))
            self.pump(.1)

    def fresh_instance(self):
        self.close()
        self.instantiate()
        if self.known:
            for rva, seed in self.SEEDS.items():
                c.c_uint32.from_address(self.lib._handle + rva).value = seed

    def scrub(self, seconds=.3):
        for index, value in enumerate(self.template):
            self.set_parameter(self.effect, index, value)
        self.send([(0, 0x90, 60, 100)])
        for block in range(int(seconds * self.rate / BLOCK)):
            if block == int(seconds * self.rate / BLOCK) // 2:
                self.send([(0, 0x80, 60, 0)])
            self.process(self.effect, self.in_ptrs, self.out_ptrs, BLOCK)
        self.flush()

    def capture_template(self):
        self.dispatch(2, value=0)
        self.set_parameter = c.CFUNCTYPE(None, c.c_void_p, c.c_int32, c.c_float)(self.ef.setParameter)
        self.get_parameter = c.CFUNCTYPE(c.c_float, c.c_void_p, c.c_int32)(self.ef.getParameter)
        self.template = [self.get_parameter(self.effect, i) for i in range(self.ef.numParams)]

    def load(self, preset_path, settle=.3):
        with open(preset_path, 'rb') as stream:
            data = stream.read()
        count = len(data) // 4
        if len(data) % 4 or not 0 < count <= len(self.template):
            raise ValueError('Not a Vanguard program (%d bytes; the plugin has %d parameters).'
                             % (len(data), len(self.template)))
        if self.reboot:
            self.fresh_instance()
            self.scrub()
            self.fresh_instance()
        self.pump(0)
        values = list(struct.unpack('>%df' % count, data)) + self.template[count:]
        if self.alias_free != 'patch':
            values[self.ALIAS_FREE] = 1.0 if self.alias_free == 'on' else 0.0
        for index, value in enumerate(values):
            self.set_parameter(self.effect, index, value)
        state = struct.pack('<%df' % len(values), *[self.get_parameter(self.effect, i) for i in range(len(values))])
        return hashlib.sha256(state).hexdigest()


def main():
    global BLOCK_MODAL_DIALOGS, MODAL_ERROR_PATH
    host = None
    keep_windows_inactive()
    out = sys.stdout
    sys.stdout = sys.stderr
    for line in sys.stdin:
        try:
            request = json.loads(line)
            command = request['cmd']
            DIALOGS.clear()
            if command == 'init':
                BLOCK_MODAL_DIALOGS = request.get('kind') == 'halionone'
                if BLOCK_MODAL_DIALOGS:
                    MODAL_ERROR_PATH = os.path.join(request['dependency_dir'], 'modal-error.txt')
                hosts = {'halionone': HALionOneHost, 'vanguard': VanguardHost, 'trilian': TrilianHost}
                kind = hosts.get(request.get('kind'), Host)
                extra = {'dependency_dir': request['dependency_dir']} if kind is HALionOneHost else {}
                if kind is VanguardHost:
                    extra = {'reboot': bool(request.get('reboot', True)), 'alias_free': request.get('alias_free', 'on')}
                host = kind(request['dll'], int(request['rate']), float(request['bpm']), **extra)
                reply = {'ok': True, 'params': host.ef.numParams, 'outputs': host.ef.numOutputs,
                         'unique_id': host.ef.uniqueID & 0xffffffff}
            elif command == 'render':
                fingerprint = host.load(request['preset'], float(request.get('settle', .3)))
                if DIALOGS:
                    raise ValueError('Plugin refused the preset: ' + '; '.join(DIALOGS))
                frames = host.run(request['notes'], float(request['duration']), request['out'])
                reply = {'ok': True, 'frames': frames, 'fingerprint': fingerprint}
            elif command == 'quit':
                if host:
                    host.close()
                out.write(json.dumps({'ok': True}) + '\n')
                out.flush()
                return
            else:
                reply = {'ok': False, 'error': 'unknown command'}
        except Exception as exc:
            traceback.print_exc()
            reply = {'ok': False, 'error': f'{type(exc).__name__}: {exc}', 'fatal': isinstance(exc, OSError)}
        out.write(json.dumps(reply) + '\n')
        out.flush()


if __name__ == '__main__':
    main()
