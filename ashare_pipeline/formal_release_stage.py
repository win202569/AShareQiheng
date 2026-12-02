"""Windows same-volume staging. The caller holds the database fence during commit."""
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import hashlib
import os
from pathlib import Path
import tempfile

from .formal_feature_store import _SecureDirectory
from .formal_release_tree import _identity, _verify_tree_bytes
from .formal_release_types import canonical_preparation_bytes, load_preparation_bytes


class _RenameInfo(ctypes.Structure):
    _fields_ = [('flags', wintypes.DWORD), ('parent', wintypes.HANDLE),
                ('length', wintypes.DWORD), ('name', wintypes.WCHAR * 1)]


class _OwnedHandle:
    """Pin an object against replacement and operate on the same object by handle."""

    def __init__(self, path, *, directory, expected):
        api = ctypes.WinDLL('kernel32', use_last_error=True)
        create = api.CreateFileW
        create.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                           wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
        create.restype = wintypes.HANDLE
        self._close = api.CloseHandle
        self._close.argtypes = (wintypes.HANDLE,)
        self._set = api.SetFileInformationByHandle
        self._set.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
        # DELETE | FILE_READ_ATTRIBUTES, share read/write (no delete), OPEN_EXISTING,
        # FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT.
        self.handle = create(str(path), 0x10080, 3, None, 3, 0x02200000, None)
        if self.handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if _identity(path, directory=directory)[:2] != expected:
                raise ValueError('staging object was replaced')
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.handle is not None:
            self._close(self.handle)
            self.handle = None

    def remove(self):
        disposition = ctypes.c_ubyte(1)
        if not self._set(self.handle, 4, ctypes.byref(disposition), 1):
            raise ctypes.WinError(ctypes.get_last_error())

    def rename(self, target):
        encoded = str(target).encode('utf-16-le')
        size = max(ctypes.sizeof(_RenameInfo), _RenameInfo.name.offset + len(encoded) + 2)
        info = ctypes.create_string_buffer(size)
        # Zero flags select no replacement. A null parent selects an absolute name.
        _RenameInfo.from_buffer(info).length = len(encoded)
        ctypes.memmove(ctypes.addressof(info) + _RenameInfo.name.offset, encoded, len(encoded))
        if not self._set(self.handle, 3, info, size):
            raise ctypes.WinError(ctypes.get_last_error())


class _Stage:
    def __init__(self, path, prepared, handle):
        self.path = path
        self._prepared = prepared
        self._handle = handle
        self._directories = {}
        self._files = {}
        self._committed = False

    def _write(self, name, raw, expected_hash, expected_size):
        path = self.path / name
        for parent in reversed(path.relative_to(self.path).parents):
            if parent == Path('.') or parent in self._directories:
                continue
            directory = self.path / parent
            directory.mkdir()
            identity = _identity(directory, directory=True)[:2]
            self._directories[parent] = (identity, _OwnedHandle(
                directory, directory=True, expected=identity))
        with path.open('xb') as stream:
            opened = os.fstat(stream.fileno())
            self._files[path] = (opened.st_dev, opened.st_ino)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        if (_identity(path, directory=False)[:2] != self._files[path]
                or path.stat().st_size != expected_size
                or hashlib.sha256(path.read_bytes()).hexdigest() != expected_hash):
            raise ValueError('staged file differs from preparation: ' + name)

    def commit(self):
        if self._handle.handle is None or self._committed:
            raise ValueError('staging attempt is closed')
        _verify_tree_bytes(self.path, self._prepared)
        # Windows requires child directory handles closed when renaming their parent.
        for _, handle in self._directories.values():
            handle.close()
        target = Path(self._prepared.target_path)
        self._handle.rename(target)
        self._committed = True
        return target

    def _cleanup(self):
        # Re-pin a directory released for a failed rename before touching its children.
        # A foreign or unexpectedly nonempty directory is left in place.
        skipped = set()
        for relative, (identity, handle) in self._directories.items():
            if handle.handle is None:
                try:
                    if relative.parent in skipped:
                        skipped.add(relative)
                        continue
                    self._directories[relative] = (identity, _OwnedHandle(
                        self.path / relative, directory=True, expected=identity))
                except (OSError, ValueError):
                    skipped.add(relative)
        for path, identity in self._files.items():
            if path.parent.relative_to(self.path) in skipped:
                continue
            try:
                handle = _OwnedHandle(path, directory=False, expected=identity)
                try:
                    handle.remove()
                finally:
                    handle.close()
            except (OSError, ValueError):
                continue
        for relative, (_, handle) in reversed(self._directories.items()):
            if relative not in skipped:
                try:
                    handle.remove()
                except OSError:
                    pass
                finally:
                    handle.close()
        try:
            self._handle.remove()
        except OSError:
            pass


@contextmanager
def _stage(root, prepared, package):
    if os.name != 'nt':
        raise ValueError('atomic release staging requires Windows')
    root = Path(root)
    prepared = load_preparation_bytes(canonical_preparation_bytes(prepared))
    target = root / ('20260831-formal-v3-' + prepared.release_identity_hash)
    if not root.is_absolute() or target.as_posix() != prepared.target_path:
        raise ValueError('release target differs from configured root')
    manifest = 'release_manifest.json'
    if type(package) is not dict:
        raise ValueError('exact rendered package required')
    package = package.copy()
    expected = {item.path for item in prepared.files} | {manifest}
    if (set(package) != expected or any(type(raw) is not bytes for raw in package.values())
            or package[manifest] != prepared.manifest_json.encode('utf-8')):
        raise ValueError('rendered package differs from preparation')
    with _SecureDirectory(root, create=True):
        path = Path(tempfile.mkdtemp(prefix='.formal-stage-', dir=root))
        identity = _identity(path, directory=True)[:2]
        handle = _OwnedHandle(path, directory=True, expected=identity)
        stage = _Stage(path, prepared, handle)
        try:
            for item in prepared.files:
                stage._write(item.path, package[item.path], item.sha256, item.byte_size)
            stage._write(manifest, package[manifest], prepared.manifest_sha256,
                         prepared.manifest_byte_size)
            _verify_tree_bytes(path, prepared)
            yield stage
        finally:
            try:
                if not stage._committed:
                    stage._cleanup()
            finally:
                handle.close()


__all__ = []
