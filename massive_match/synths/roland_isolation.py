import ctypes as C
import ntpath
from pathlib import Path
import shutil

ERROR_ACCESS_DENIED = 5


class BankPaths:
    def __init__(self, source, private):
        self.source = ntpath.normcase(ntpath.normpath(str(source)))
        self.private = str(private)

    def redirect(self, path):
        if path is None:
            return path
        binary = isinstance(path, bytes)
        text = path.decode('mbcs') if binary else path
        normalized = ntpath.normcase(ntpath.normpath(text.removeprefix('\\\\?\\')))
        if normalized == self.source:
            result = self.private
        elif normalized.startswith(self.source + '\\'):
            result = ntpath.join(self.private, normalized[len(self.source) + 1:])
        else:
            return path
        return result.encode('mbcs') if binary else result


class BankIsolation:
    def __init__(self, plugin, model, private, source):
        import pefile
        plugin, private, source = Path(plugin), Path(private), Path(source)
        private.mkdir(parents=True, exist_ok=True)
        backup = private.parent / 'roland_bank_backup' / model
        backup.mkdir(parents=True, exist_ok=True)
        for path in source.glob('*'):
            if path.is_file() and (path.suffix.lower() == '.bin' or path.name == 'InstalledBankNames.dat'):
                if not (backup / path.name).exists():
                    shutil.copy2(path, backup / path.name)
                shutil.copy2(path, private / path.name)
        self.paths = BankPaths(source, private)
        self.events = []
        self.errors = []
        self.callbacks = []
        self.hooked = []
        P, W, A, U, B = C.c_void_p, C.c_wchar_p, C.c_char_p, C.c_uint32, C.c_int
        apis = {
            'CreateFileW': (P, [W, U, U, P, U, U, P], (0,)),
            'CreateFileA': (P, [A, U, U, P, U, U, P], (0,)),
            'DeleteFileA': (B, [A], (0,)),
            'GetFileAttributesW': (U, [W], (0,)),
            'GetFileAttributesA': (U, [A], (0,)),
            'GetFileAttributesExW': (B, [W, B, P], (0,)),
            'SetFileAttributesA': (B, [A, U], (0,)),
            'DeleteFileW': (B, [W], (0,)),
            'MoveFileW': (B, [W, W], (0, 1)),
            'MoveFileExW': (B, [W, W, U], (0, 1)),
            'ReplaceFileW': (B, [W, W, W, U, P, P], (0, 1, 2)),
            'FindFirstFileW': (P, [W, P], (0,)),
            'FindFirstFileA': (P, [A, P], (0,)),
            'FindFirstFileExW': (P, [W, B, P, B, P, U], (0,)),
            'CreateDirectoryW': (B, [W, P], (0,)),
            'RemoveDirectoryW': (B, [W], (0,)),
            'MakeSureDirectoryPathExists': (B, [A], (0,)),
        }
        with pefile.PE(str(plugin), fast_load=True) as pe:
            pe.parse_data_directories(directories=[pefile.DIRECTORY_ENTRY['IMAGE_DIRECTORY_ENTRY_IMPORT']])
            imports = getattr(pe, 'DIRECTORY_ENTRY_IMPORT', [])
            prefixes = ('CreateFile', 'OpenFile', 'DeleteFile', 'MoveFile', 'ReplaceFile', 'CopyFile',
                        'SetFileAttributes', 'CreateDirectory', 'RemoveDirectory', 'SHFileOperation',
                        'SHCreateDirectory', 'CreateHardLink', 'CreateSymbolicLink',
                        'MakeSureDirectoryPathExists', 'ReOpenFile', 'EncryptFile', 'DecryptFile', '_wfopen', 'fopen',
                        '_wfreopen', 'freopen', '_wopen', '_open', '_wsopen', '_sopen',
                        '_wcreat', '_creat', '_wremove', 'remove', '_wrename', 'rename',
                        '_wunlink', '_unlink', '_wmkdir', '_mkdir', '_wrmdir', '_rmdir',
                        '_wchmod', '_chmod', '_wutime', '_utime', '_lcreat', '_lopen',
                        'NtCreateFile', 'NtOpenFile', 'NtDeleteFile', 'NtSetInformationFile',
                        'ZwCreateFile', 'ZwOpenFile', 'ZwDeleteFile', 'ZwSetInformationFile')
            unhooked = {entry.name.decode() for dll in imports for entry in dll.imports
                        if entry.name and entry.name.decode().startswith(prefixes)
                        and 'Mapping' not in entry.name.decode() and 'osfhandle' not in entry.name.decode()
                        and entry.name.decode() not in apis}
            if unhooked:
                raise ValueError('Unhooked Roland filesystem APIs: ' + ', '.join(sorted(unhooked)))
            _ACTIVE.append(self)
            self.module = C.WinDLL(str(plugin))
            kernel = C.WinDLL('kernel32', use_last_error=True)
            kernel.VirtualProtect.argtypes = [C.c_void_p, C.c_size_t, C.c_uint32, C.POINTER(C.c_uint32)]
            kernel.VirtualProtect.restype = C.c_int
            for dll in imports:
                for entry in dll.imports:
                    name = entry.name.decode() if entry.name else ''
                    if name not in apis:
                        continue
                    result, args, positions = apis[name]
                    prototype = C.WINFUNCTYPE(result, *args, use_last_error=True)
                    slot = self.module._handle + entry.address - pe.OPTIONAL_HEADER.ImageBase
                    original = prototype(C.c_void_p.from_address(slot).value)
                    callback = prototype(self._forward(name, original, positions))
                    previous = U()
                    if not kernel.VirtualProtect(slot, C.sizeof(P), 4, C.byref(previous)):
                        raise C.WinError(C.get_last_error())
                    C.c_void_p.from_address(slot).value = C.cast(callback, P).value
                    restored = U()
                    if not kernel.VirtualProtect(slot, C.sizeof(P), previous.value, C.byref(restored)):
                        raise C.WinError(C.get_last_error())
                    self.callbacks.append(callback)
                    self.hooked.append(name)
        if not self.hooked:
            raise ValueError('No Roland filesystem APIs were hooked.')

    def _forward(self, name, original, positions):
        def call(*args):
            try:
                forwarded = list(args)
                changed = False
                for index in positions:
                    forwarded[index] = self.paths.redirect(args[index])
                    if forwarded[index] != args[index]:
                        changed = True
                if changed and len(self.events) < 4096:
                    self.events.append((name, [str(args[i]) for i in positions],
                                        [str(forwarded[i]) for i in positions]))
            except Exception as exc:
                self.errors.append(f'{name}: {exc}')
                C.set_last_error(ERROR_ACCESS_DENIED)
                if name.startswith(('CreateFile', 'FindFirstFile')):
                    return C.c_void_p(-1).value
                if name in ('GetFileAttributesW', 'GetFileAttributesA'):
                    return 0xffffffff
                return 0
            return original(*forwarded)
        return call


_ACTIVE = []
