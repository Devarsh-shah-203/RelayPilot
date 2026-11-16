"""Project-local Markdown memory registry and safe, explicit file management.

The content lives in .ai; .relaypilot/memory.json only identifies eligible
files. Reading never creates or automatically registers memory files.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
import hashlib
import threading
import warnings
import json
import os
import re
from pathlib import Path
import stat
from uuid import uuid4


@dataclass(frozen=True, slots=True)
class MemoryDocument:
    path: Path
    relative_path: str
    content: str
    purpose: str = ""
    raw_bytes: bytes | None = None
    file_identity: tuple[int, int] | None = None


@dataclass(frozen=True, slots=True)
class MemoryRenewal:
    added: tuple[str, ...]
    warnings: tuple[str, ...]
    missing: tuple[str, ...]


def _is_redirect(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & 0x400
    )


def _identity(info) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def _validate_name(name: str) -> str:
    if not isinstance(name, str) or not name or name != name.strip():
        raise ValueError("Memory filename must be a nonempty name.")
    if any(ord(char) < 32 or char in '<>:"/\\|?*' for char in name):
        raise ValueError("Memory filename must not contain paths or reserved characters.")
    if name.endswith((" ", ".")) or name.casefold() == ".md":
        raise ValueError("Memory filename is invalid.")
    suffix = Path(name).suffix
    if not suffix:
        name += ".md"
    elif suffix.casefold() != ".md":
        raise ValueError("Memory files use the .md extension; omit the extension or use .md.")
    reserved = {"con", "prn", "aux", "nul"} | {
        f"{prefix}{index}" for prefix in ("com", "lpt") for index in range(1, 10)
    }
    if name.split(".", 1)[0].casefold() in reserved:
        raise ValueError("Memory filename is reserved by the filesystem.")
    return name


class _DirectoryLease:
    """Keep writes anchored to checked directories for the entire operation."""

    def __init__(self, registry, *, create: bool):
        self.registry = registry
        self.create = create
        self.descriptors: dict[Path, int] = {}
        self.handles: dict[Path, int] = {}
        self.identities: dict[Path, tuple[int, int]] = {}

    def __enter__(self):
        try:
            self._acquire(self.registry.project_root)
            self.check()
            for directory in (self.registry.memory_dir, self.registry.registry_path.parent):
                if _is_redirect(directory):
                    raise ValueError(f"Memory directory must not be a symlink or junction: {directory}")
                if not directory.exists() and self.create:
                    if os.name == "nt":
                        directory.mkdir()
                    else:
                        os.mkdir(directory.name, dir_fd=self.descriptors[self.registry.project_root])
                if directory.exists():
                    self._acquire(directory)
            self.check()
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def _acquire(self, path: Path) -> None:
        if _is_redirect(path) or not path.is_dir():
            raise ValueError(f"Unsafe memory directory: {path}")
        before = path.lstat()
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.CreateFileW.argtypes = [
                wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
            ]
            kernel.CreateFileW.restype = wintypes.HANDLE
            # Directory read access, read/write sharing, OPEN_EXISTING, and do not
            # traverse a reparse point. Denying delete sharing prevents replacing
            # a held directory; write sharing permits atomic child renames.
            handle = kernel.CreateFileW(
                str(path), 0x80000000, 0x3, None, 3, 0x02000000 | 0x00200000, None
            )
            if handle == ctypes.c_void_p(-1).value:
                raise ctypes.WinError(ctypes.get_last_error())
            self.handles[path] = handle
        else:
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            if path == self.registry.project_root:
                descriptor = os.open(path, flags)
            else:
                descriptor = os.open(
                    path.name, flags,
                    dir_fd=self.descriptors[self.registry.project_root],
                )
            self.descriptors[path] = descriptor
            if _identity(os.fstat(descriptor)) != _identity(before):
                raise ValueError(f"Memory directory changed while opening: {path}")
        self.identities[path] = _identity(before)

    def check(self) -> None:
        for directory, expected in self.identities.items():
            if _is_redirect(directory) or not directory.is_dir():
                raise ValueError(f"Memory directory was redirected: {directory}")
            if _identity(directory.lstat()) != expected:
                raise ValueError(f"Memory directory changed during the operation: {directory}")
            if directory.resolve(strict=True) != directory:
                raise ValueError(f"Memory directory no longer has its approved path: {directory}")
        if self.identities[self.registry.project_root] != self.registry._root_identity:
            raise ValueError("The selected project root changed; select the project again.")

    def open_file(self, path: Path, flags: int) -> int:
        self.check()
        if path.parent not in self.identities:
            raise FileNotFoundError(f"Memory directory is missing: {path.parent}")
        if _is_redirect(path):
            raise ValueError(f"Memory paths must not be symlinks or junctions: {path}")
        flags |= getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        if os.name == "nt":
            return os.open(path, flags, 0o600)
        return os.open(path.name, flags, 0o600, dir_fd=self.descriptors[path.parent])

    def rename_checked(self, source, destination, identity, digest):
        """Rename the reviewed inode, never an unreviewed replacement."""
        self.check()
        if source.parent not in self.identities or destination.parent not in self.identities:
            raise ValueError("Removal staging must remain in leased project directories.")
        if destination.exists() or _is_redirect(destination):
            raise FileExistsError("Removal staging destination already exists.")
        descriptor = None
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            import msvcrt
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                         ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
            kernel.CreateFileW.restype = wintypes.HANDLE
            handle = kernel.CreateFileW(str(source), 0x80010000, 0, None, 3, 0x00200000, None)
            if handle == ctypes.c_void_p(-1).value:
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                descriptor = msvcrt.open_osfhandle(int(handle), os.O_RDONLY | os.O_BINARY)
            except BaseException:
                kernel.CloseHandle(handle)
                raise
        else:
            descriptor = self.open_file(source, os.O_RDONLY)
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or _identity(info) != tuple(identity):
                raise ValueError("Memory changed after confirmation; refusing removal.")
            if getattr(info, "st_file_attributes", 0) & 0x400 or _is_redirect(source):
                raise ValueError("Memory must not be a symlink or junction.")
            if hashlib.sha256(stream.read()).hexdigest() != digest:
                raise ValueError("Memory content changed after confirmation; refusing removal.")
            self.check()
            if _identity(source.lstat()) != tuple(identity):
                raise ValueError("Memory was replaced before removal.")
            if os.name == "nt":
                filename = str(destination)
                class RenameInfo(ctypes.Structure):
                    _fields_ = [("replace", wintypes.BOOLEAN), ("root", wintypes.HANDLE),
                                ("length", wintypes.DWORD), ("filename", wintypes.WCHAR * (len(filename) + 1))]
                rename = RenameInfo()
                rename.replace = False
                rename.root = None
                rename.length = len(filename.encode("utf-16-le"))
                rename.filename = filename
                kernel.SetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                                              ctypes.c_void_p, wintypes.DWORD]
                kernel.SetFileInformationByHandle.restype = wintypes.BOOL
                if not kernel.SetFileInformationByHandle(handle, 3, ctypes.byref(rename), ctypes.sizeof(rename)):
                    raise ctypes.WinError(ctypes.get_last_error())
            else:
                # Destination is an unpredictable owned name in a pinned directory.
                os.rename(source.name, destination.name,
                          src_dir_fd=self.descriptors[source.parent],
                          dst_dir_fd=self.descriptors[destination.parent])
        self.check()
        if _is_redirect(destination) or _identity(destination.lstat()) != tuple(identity):
            raise ValueError("Memory staging identity changed; recovery required.")

    def replace(self, source: Path, destination: Path) -> None:
        self.check()
        if _is_redirect(destination):
            raise ValueError("Memory registry must not be a symlink or junction.")
        if destination.exists() and not destination.is_file():
            raise ValueError("Memory registry is not a regular file.")
        if os.name == "nt":
            os.replace(source, destination)
        else:
            directory_fd = self.descriptors[source.parent]
            os.replace(
                source.name, destination.name,
                src_dir_fd=directory_fd, dst_dir_fd=directory_fd,
            )
        self.check()


    def remove_temporary(self, path: Path) -> None:
        if os.name == "nt":
            path.unlink(missing_ok=True)
        else:
            try:
                os.unlink(path.name, dir_fd=self.descriptors[path.parent])
            except FileNotFoundError:
                pass

    def __exit__(self, *_args):
        for descriptor in self.descriptors.values():
            os.close(descriptor)
        self.descriptors.clear()
        if self.handles:
            import ctypes
            from ctypes import wintypes

            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel.CloseHandle.restype = wintypes.BOOL
            for handle in reversed(list(self.handles.values())):
                kernel.CloseHandle(handle)
            self.handles.clear()


class MemoryRegistry:
    def __init__(self, project_root):
        requested = Path(project_root).expanduser().absolute()
        if _is_redirect(requested):
            raise ValueError("The project root must not be a symlink or junction.")
        self.project_root = requested.resolve(strict=True)
        if self.project_root != requested:
            raise ValueError("The project root must not be redirected by an ancestor path.")
        if not self.project_root.is_dir():
            raise ValueError("The selected project root must be an existing directory.")
        self._root_identity = _identity(self.project_root.lstat())
        self.memory_dir = self.project_root / ".ai"
        self.registry_path = self.project_root / ".relaypilot" / "memory.json"
        self.last_warnings = []

    def _relative(self, value: str) -> str:
        if not isinstance(value, str) or not value.startswith(".ai/"):
            raise ValueError("Registered memory paths must be direct .ai/*.md paths.")
        name = _validate_name(value[4:])
        return f".ai/{name}"

    def _document_path(self, relative: str, lease: _DirectoryLease) -> Path:
        relative = self._relative(relative)
        lease.check()
        path = self.project_root / relative
        if _is_redirect(path):
            raise ValueError(f"Registered memory must not be a symlink or junction: {relative}")
        if not path.exists():
            raise FileNotFoundError(f"Registered memory file is missing: {relative}. Run memory renew.")
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError(f"Registered memory is not a regular file: {relative}")
        if path.resolve(strict=True).parent != self.memory_dir:
            raise ValueError(f"Registered memory escapes .ai: {relative}")
        return path

    def _read(self, path: Path, lease: _DirectoryLease) -> bytes:
        if _is_redirect(path):
            raise ValueError(f"Memory paths must not be symlinks or junctions: {path}")
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode):
            raise ValueError(f"Memory path is not a regular file: {path}")
        descriptor = lease.open_file(path, os.O_RDONLY)
        with os.fdopen(descriptor, "rb") as stream:
            opened = os.fstat(stream.fileno())
            if _identity(opened) != _identity(before):
                raise ValueError(f"Memory file changed while opening: {path.name}")
            lease.check()
            if _is_redirect(path) or _identity(path.lstat()) != _identity(opened):
                raise ValueError(f"Memory file was redirected: {path.name}")
            data = stream.read()
            after = os.fstat(stream.fileno())
        lease.check()
        if _is_redirect(path) or _identity(path.lstat()) != _identity(opened):
            raise ValueError(f"Memory file changed during reading: {path.name}")
        if (opened.st_size, opened.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise ValueError(f"Memory file changed during reading: {path.name}; retry the request.")
        return data

    def _load_entries(self, lease: _DirectoryLease) -> list[dict]:
        if _is_redirect(self.registry_path):
            raise ValueError("Memory registry must not be a symlink or junction.")
        if not self.registry_path.exists():
            return []
        try:
            document = json.loads(self._read(self.registry_path, lease).decode("utf-8-sig"))
        except (UnicodeError, json.JSONDecodeError) as error:
            raise ValueError(f"Memory registry contains invalid JSON: {error}") from error
        if not isinstance(document, dict) or type(document.get("version")) is not int or document["version"] != 1:
            raise ValueError("Memory registry must have supported version 1.")
        entries = document.get("memories")
        if not isinstance(entries, list):
            raise ValueError("Memory registry must contain a memories list.")
        checked = []
        seen = set()
        for entry in entries:
            if not isinstance(entry, dict) or type(entry.get("enabled")) is not bool:
                raise ValueError("Each registered memory needs a path and a boolean enabled field.")
            relative = self._relative(entry.get("path"))
            if relative.casefold() in seen:
                raise ValueError(f"Duplicate memory registry entry: {relative}")
            seen.add(relative.casefold())
            status = entry.get("status", "active")
            purpose = entry.get("purpose", "")
            if status not in {"active", "missing"}:
                raise ValueError(f"Invalid memory status: {relative}")
            if not isinstance(purpose, str) or "\x00" in purpose or len(purpose) > 2000:
                raise ValueError(f"Invalid memory purpose: {relative}")
            checked_entry = dict(entry)
            checked_entry.update(path=relative, enabled=entry["enabled"])
            checked.append(checked_entry)
        return checked

    def list_entries(self, *, enabled_only: bool = False) -> list[dict]:
        with _DirectoryLease(self, create=False) as lease:
            entries = self._load_entries(lease)
            return [entry for entry in entries if entry["enabled"] or not enabled_only]

    def _warn(self, message, on_warning):
        self.last_warnings.append(message)
        if on_warning is not None:
            on_warning(message)
        else:
            warnings.warn(message, RuntimeWarning, stacklevel=3)

    def _entry_name(self, name):
        return self._relative(name) if isinstance(name, str) and name.startswith(".ai/") else ".ai/" + _validate_name(name)

    def resolve_entry(self, name, *, active_only=True, eligibility=None):
        relative = self._entry_name(name)
        with _DirectoryLease(self, create=False) as lease:
            matches = [e for e in self._load_entries(lease) if e["path"].casefold() == relative.casefold()]
            if len(matches) != 1:
                raise ValueError(f"Unknown or ambiguous registered memory: {relative}")
            entry = matches[0]
            if active_only:
                if not entry["enabled"]:
                    raise ValueError(f"Memory is disabled: {entry['path']}")
                if entry.get("status", "active") == "missing":
                    raise FileNotFoundError(f"Memory is marked missing: {entry['path']}. Run memory renew.")
                path = self._document_path(entry["path"], lease)
                reason = eligibility(path) if eligibility else None
                if reason:
                    raise ValueError(f"Memory is ignored: {entry['path']}: {reason}")
            return dict(entry)

    def load_current(self, *, names=None, eligibility=None, on_warning=None) -> list[MemoryDocument]:
        self.last_warnings = []
        selected = None if names is None else {self._entry_name(n).casefold() for n in names}
        with _DirectoryLease(self, create=False) as lease:
            documents = []
            entries = self._load_entries(lease)
            known = {entry["path"].casefold() for entry in entries}
            if selected is not None and selected - known:
                raise ValueError("Selected memory is no longer registered: " + ", ".join(sorted(selected - known)))
            for entry in entries:
                if selected is not None and entry["path"].casefold() not in selected:
                    continue
                if not entry["enabled"]:
                    if selected is not None:
                        self._warn(f"Disabled memory omitted: {entry['path']}", on_warning)
                    continue
                if entry.get("status", "active") == "missing":
                    self._warn(f"Missing memory omitted: {entry['path']}. Run memory renew after restoring it.", on_warning)
                    continue
                try:
                    path = self._document_path(entry["path"], lease)
                    reason = eligibility(path) if eligibility else None
                    if reason:
                        self._warn(f"Ignored memory omitted: {entry['path']}: {reason}", on_warning)
                        continue
                    raw_bytes = self._read(path, lease)
                    content = raw_bytes.decode("utf-8-sig")
                except FileNotFoundError:
                    lease.check()
                    self._warn(f"Missing memory omitted: {entry['path']}. Run memory renew.", on_warning)
                    continue
                except UnicodeError as error:
                    raise ValueError(f"Memory file is not valid UTF-8: {entry['path']}") from error
                documents.append(MemoryDocument(path, entry["path"], content, entry.get("purpose", ""), raw_bytes, _identity(path.lstat())))
            return documents

    def _write_registry(self, entries: list[dict], lease: _DirectoryLease) -> None:
        temporary = self.registry_path.with_name(f".memory-{uuid4().hex}.tmp")
        descriptor = lease.open_file(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                payload = json.dumps(
                    {"version": 1, "memories": entries}, indent=2, ensure_ascii=False
                ) + "\n"
                stream.write(payload.encode("utf-8"))
                stream.flush()
                os.fsync(stream.fileno())
            lease.replace(temporary, self.registry_path)
        finally:
            lease.remove_temporary(temporary)

    def add(self, name: str, content: str = "", *, purpose: str = "") -> Path:
        name = _validate_name(name)
        if not isinstance(content, str) or "\x00" in content:
            raise ValueError("Initial memory content must be Markdown text without null bytes.")
        if not isinstance(purpose, str) or "\x00" in purpose or len(purpose) > 2000:
            raise ValueError("Memory purpose must be text up to 2000 characters without null bytes.")
        relative = f".ai/{name}"
        with self._mutation() as lease:
            entries = self._load_entries(lease)
            if any(entry["path"].casefold() == relative.casefold() for entry in entries):
                raise FileExistsError(f"Memory is already registered: {name}")
            # Case-insensitive duplicate protection also keeps registries portable.
            if any(path.name.casefold() == name.casefold() for path in self.memory_dir.iterdir()):
                raise FileExistsError(f"Memory file already exists: {name}. Use memory renew to register it.")
            path = self.memory_dir / name
            descriptor = lease.open_file(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
            with os.fdopen(descriptor, "wb") as stream:
                lease.check()
                if _is_redirect(path) or _identity(path.lstat()) != _identity(os.fstat(stream.fileno())):
                    raise ValueError("Memory path changed before writing.")
                stream.write(content.encode("utf-8"))
                stream.flush()
                os.fsync(stream.fileno())
            lease.check()
            try:
                self._write_registry(entries + [{"path": relative, "enabled": True, **({"purpose": purpose} if purpose else {})}], lease)
            except Exception as error:
                raise OSError(
                    f"Memory file {name} was created but could not be registered: {error}. "
                    "Run memory renew after fixing the registry."
                ) from error
            return path

    def renew(self) -> MemoryRenewal:
        with self._mutation() as lease:
            entries = self._load_entries(lease)
            known = {entry["path"].casefold() for entry in entries}
            original_entries = json.dumps(entries, sort_keys=True)
            warnings = []
            missing = []
            for entry in entries:
                try:
                    self._document_path(entry["path"], lease)
                    entry["status"] = "active"
                except FileNotFoundError:
                    entry["status"] = "missing"
                    missing.append(entry["path"])
                    warnings.append(f"Registered memory file is missing: {entry['path']}")
                except ValueError as error:
                    warnings.append(str(error))
            added = []
            for path in sorted(self.memory_dir.iterdir(), key=lambda item: (item.name.casefold(), item.name)):
                if _is_redirect(path):
                    warnings.append(f"Unsafe memory entry skipped (symlink or junction): {path.name}")
                    continue
                if not path.is_file():
                    warnings.append(f"Unsupported memory entry {path.name}: only direct .md files can be registered.")
                    continue
                try:
                    if path.suffix.casefold() != ".md":
                        raise ValueError("Only Markdown files can be registered.")
                    name = _validate_name(path.name)
                except ValueError:
                    warnings.append(f"Unsupported memory file {path.name}: use a valid .md filename.")
                    continue
                relative = f".ai/{name}"
                if relative.casefold() not in known:
                    entries.append({"path": relative, "enabled": True, "status": "active"})
                    known.add(relative.casefold())
                    added.append(relative)
            if added or original_entries != json.dumps(entries, sort_keys=True) or not self.registry_path.exists():
                self._write_registry(entries, lease)
            return MemoryRenewal(tuple(added), tuple(warnings), tuple(missing))


    _locks_guard = threading.Lock()
    _locks = {}

    @contextmanager
    def _mutation(self):
        with self._locks_guard:
            lock = self._locks.setdefault(str(self.project_root), threading.RLock())
        with lock, _DirectoryLease(self, create=True) as lease:
            lock_path = self.registry_path.parent / "memory.lock"
            descriptor = lease.open_file(lock_path, os.O_RDWR | os.O_CREAT)
            locked = False
            try:
                info = os.fstat(descriptor)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError("Unsafe memory registry lock.")
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                lease.check()
                yield lease
            finally:
                if locked:
                    if os.name == "nt":
                        os.lseek(descriptor, 0, os.SEEK_SET)
                        msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(descriptor, fcntl.LOCK_UN)
                os.close(descriptor)

    def _registry_fingerprint(self, lease):
        return hashlib.sha256(self._read(self.registry_path, lease)).hexdigest()

    def prepare_removal(self, name):
        relative = self._entry_name(name)
        with _DirectoryLease(self, create=False) as lease:
            matches = [e for e in self._load_entries(lease) if e["path"].casefold() == relative.casefold()]
            if len(matches) != 1:
                raise ValueError(f"Unknown or ambiguous registered memory: {relative}")
            entry = matches[0]
            try:
                path = self._document_path(entry["path"], lease)
                content = self._read(path, lease)
                info = path.lstat()
                if info.st_nlink != 1:
                    raise ValueError("Hard-linked memories cannot be removed.")
                identity = _identity(info)
                digest = hashlib.sha256(content).hexdigest()
            except FileNotFoundError:
                lease.check()
                identity = None
                digest = None
            return MemoryRemoval(entry["path"], identity, digest, self._registry_fingerprint(lease))

    def _write_removal_marker(self, path, payload, lease):
        descriptor = lease.open_file(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())

    def _unlink_staged(self, path, identity, digest, lease):
        lease.check()
        if _is_redirect(path):
            raise ValueError("Removal staging was redirected.")
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or _identity(info) != tuple(identity):
            raise ValueError("Removal staging changed; refusing cleanup.")
        if hashlib.sha256(self._read(path, lease)).hexdigest() != digest:
            raise ValueError("Removal staging content changed; refusing cleanup.")
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            import msvcrt
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                         ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
            kernel.CreateFileW.restype = wintypes.HANDLE
            handle = kernel.CreateFileW(str(path), 0x80010000, 0, None, 3, 0x00200000, None)
            if handle == ctypes.c_void_p(-1).value:
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                descriptor = msvcrt.open_osfhandle(int(handle), os.O_RDONLY | os.O_BINARY)
            except BaseException:
                kernel.CloseHandle(handle)
                raise
            with os.fdopen(descriptor, "rb") as stream:
                opened = os.fstat(stream.fileno())
                if (_identity(opened) != tuple(identity) or opened.st_nlink != 1
                        or getattr(opened, "st_file_attributes", 0) & 0x400
                        or hashlib.sha256(stream.read()).hexdigest() != digest):
                    raise ValueError("Removal staging changed before deletion.")
                lease.check()
                class DispositionInfo(ctypes.Structure):
                    _fields_ = [("delete", wintypes.BOOLEAN)]
                disposition = DispositionInfo(True)
                kernel.SetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                                              ctypes.c_void_p, wintypes.DWORD]
                kernel.SetFileInformationByHandle.restype = wintypes.BOOL
                if not kernel.SetFileInformationByHandle(handle, 4, ctypes.byref(disposition), ctypes.sizeof(disposition)):
                    raise ctypes.WinError(ctypes.get_last_error())
        else:
            lease.remove_temporary(path)
        if path.exists() or _is_redirect(path):
            raise OSError("Physical memory deletion could not be verified.")

    def remove(self, name, *, confirmed=False, expected=None):
        if confirmed is not True:
            raise PermissionError("Physical memory deletion requires explicit user confirmation.")
        if expected is None or not isinstance(expected, MemoryRemoval):
            raise ValueError("Removal requires the snapshot shown in the confirmation.")
        if self._entry_name(name).casefold() != expected.relative_path.casefold():
            raise ValueError("Confirmation does not match the requested memory.")
        with self._mutation() as lease:
            entries = self._load_entries(lease)
            matches = [e for e in entries if e["path"] == expected.relative_path]
            if len(matches) != 1 or self._registry_fingerprint(lease) != expected.registry_fingerprint:
                raise ValueError("Memory registry changed after confirmation; confirm again.")
            path = self.project_root / expected.relative_path
            remaining = [e for e in entries if e["path"] != expected.relative_path]
            if expected.file_identity is None:
                if path.exists() or _is_redirect(path):
                    raise ValueError("Memory reappeared after confirmation; refusing removal.")
                self._write_registry(remaining, lease)
                return MemoryRemovalResult(expected.relative_path, already_missing=True)
            token = uuid4().hex
            staged = self.registry_path.parent / f".memory-removal-{token}.data"
            marker = self.registry_path.parent / f".memory-removal-{token}.json"
            payload = {"version": 1, "path": expected.relative_path, "staged": staged.name,
                       "identity": list(expected.file_identity), "sha256": expected.sha256}
            self._write_removal_marker(marker, payload, lease)
            renamed = False
            try:
                lease.rename_checked(path, staged, expected.file_identity, expected.sha256)
                renamed = True
                if self._registry_fingerprint(lease) != expected.registry_fingerprint:
                    raise ValueError("Memory registry changed during removal.")
                self._write_registry(remaining, lease)
            except BaseException as operation_error:
                # Atomic replacement can commit before a subsequent fsync/check fails.
                # Inspect the durable registry before choosing rollback versus cleanup.
                if renamed:
                    try:
                        committed = self._load_entries(lease) == remaining
                    except BaseException as state_error:
                        raise OSError(f"Memory removal commit is uncertain; journal retained for recovery: {marker.name}: {state_error}") from operation_error
                    if committed:
                        try:
                            self._unlink_staged(staged, expected.file_identity, expected.sha256, lease)
                            lease.remove_temporary(marker)
                        except BaseException as cleanup_error:
                            raise OSError(f"Memory was unregistered but physical deletion is incomplete. Recovery marker {marker.name}: {cleanup_error}") from operation_error
                        return MemoryRemovalResult(expected.relative_path)
                    try:
                        lease.rename_checked(staged, path, expected.file_identity, expected.sha256)
                        lease.remove_temporary(marker)
                    except BaseException as recovery_error:
                        raise OSError(f"Memory removal failed and rollback needs recovery: {marker.name}: {recovery_error}") from operation_error
                elif not staged.exists():
                    lease.remove_temporary(marker)
                raise
            try:
                self._unlink_staged(staged, expected.file_identity, expected.sha256, lease)
                lease.remove_temporary(marker)
            except (OSError, ValueError) as error:
                raise OSError(f"Memory was unregistered but physical deletion is incomplete. Recovery marker {marker.name}: {error}") from error
            if path.exists() or _is_redirect(path):
                raise OSError("A new file appeared at the removed memory path; it was not deleted.")
            return MemoryRemovalResult(expected.relative_path)

    def recover_removals(self):
        """Recover only journaled, identity-checked removals while holding the lock."""
        notices = []
        if not self.registry_path.parent.exists():
            return notices
        with self._mutation() as lease:
            entries = self._load_entries(lease)
            known = {entry["path"] for entry in entries}
            for marker in sorted(self.registry_path.parent.glob(".memory-removal-*.json")):
                match = re.fullmatch(r"\.memory-removal-([0-9a-f]{32})\.json", marker.name)
                if not match:
                    continue
                try:
                    data = json.loads(self._read(marker, lease).decode("utf-8"))
                    relative = self._relative(data["path"])
                    staged_name = f".memory-removal-{match.group(1)}.data"
                    if data.get("version") != 1 or data.get("staged") != staged_name:
                        raise ValueError("Invalid removal journal.")
                    identity = data["identity"]
                    digest = data["sha256"]
                    if not (isinstance(identity, list) and len(identity) == 2 and all(type(v) is int for v in identity)
                            and isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest)):
                        raise ValueError("Invalid removal identity.")
                    staged = marker.parent / staged_name
                    original = self.project_root / relative
                    if staged.exists() or _is_redirect(staged):
                        if relative in known:
                            lease.rename_checked(staged, original, identity, digest)
                            notices.append(f"Recovered interrupted memory removal: {relative}; file restored.")
                        else:
                            self._unlink_staged(staged, identity, digest, lease)
                            notices.append(f"Completed physical memory deletion: {relative}.")
                    elif relative in known and not original.exists():
                        raise ValueError("Registered memory and staged copy are both missing.")
                    lease.remove_temporary(marker)
                except (OSError, ValueError, KeyError, TypeError) as error:
                    notices.append(f"Memory removal recovery needs attention ({marker.name}): {error}")
        return notices

    def append_approved(self, relative, content, *, approved=False, expected_content=None, eligibility=None, timestamp=None, expected_identity=None, expected_bytes=None):
        if approved is not True:
            raise PermissionError("Memory append requires explicit user approval.")
        if not isinstance(content, str) or not content.strip() or "\x00" in content or len(content) > 20000:
            raise ValueError("Memory addition must be nonempty text up to 20000 characters without null bytes.")
        relative = self._entry_name(relative)
        with self._mutation() as lease:
            entry = next((e for e in self._load_entries(lease) if e["path"] == relative), None)
            if entry is None or not entry["enabled"] or entry.get("status", "active") != "active":
                raise ValueError(f"Memory is no longer an active registered destination: {relative}")
            path = self._document_path(relative, lease)
            reason = eligibility(path) if eligibility else None
            if reason:
                raise ValueError(f"Memory is ignored: {relative}: {reason}")
            raw = self._read(path, lease)
            existing = raw.decode("utf-8-sig")
            if expected_identity is not None and _identity(path.lstat()) != tuple(expected_identity):
                raise ValueError("Memory file identity changed since its proposal preview.")
            if expected_bytes is not None and raw != expected_bytes:
                raise ValueError("Memory bytes changed since its proposal preview.")
            if expected_content is None or existing != expected_content:
                raise ValueError("Memory changed since its proposal preview; review a new proposal.")
            normalized = " ".join(content.casefold().split())
            if normalized in " ".join(existing.casefold().split()):
                return MemorySaveResult(relative, "duplicate", path)
            from files.safe_paths import prepare_target, safe_write_bytes
            class ProjectWorkspace:
                def list_directories(inner):
                    return [{"id": 1, "path": str(self.project_root)}]
            target = prepare_target(ProjectWorkspace(), f"<1/{relative}>")
            if expected_identity is not None and target.file_identity != tuple(expected_identity):
                raise ValueError("Memory file identity changed before append.")
            timestamp = timestamp or datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %z")
            if not isinstance(timestamp, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} [+-]\d{4}", timestamp):
                raise ValueError("Invalid memory proposal timestamp.")
            suffix = f"\n\n## {timestamp}\n\n{content.strip()}\n".encode("utf-8")
            safe_write_bytes(target, raw + suffix, expected_bytes=raw)
            return MemorySaveResult(relative, "saved", path)


@dataclass(frozen=True, slots=True)
class MemoryRemoval:
    relative_path: str
    file_identity: tuple[int, int] | None
    sha256: str | None
    registry_fingerprint: str

    @property
    def already_missing(self):
        return self.file_identity is None


@dataclass(frozen=True, slots=True)
class MemoryRemovalResult:
    relative_path: str
    already_missing: bool = False


@dataclass(frozen=True, slots=True)
class MemorySaveResult:
    relative_path: str
    status: str
    path: Path
