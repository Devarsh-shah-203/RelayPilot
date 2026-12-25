"""Bounded request ZIPs, tracked ownership and safe request-lifetime cleanup."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import time
import warnings
from uuid import uuid4
import zipfile

from files.safe_paths import prepare_target, _parent, _leaf
from .eligibility import RootWorkspace, _plain_path, _signature
from .policy import bulk_max_bytes, bulk_max_files, classify_file, FileKind

ZIP_THRESHOLD = 5
# Budget previews and staged archives must use the same filename length.
ARCHIVE_NAME_FORMAT = "relaypilot-context-{:.16}.zip"
# Recognize both old leases and the shorter, human-readable new names.
_OWNED_NAME = re.compile(r"(?:upload-[0-9a-f]{32}|relaypilot-context-[0-9a-f]{16})\.zip\Z")
_ACTIVE_ARCHIVES = {}


@dataclass(frozen=True)
class ArchiveSource:
    path: Path
    original_path: Path
    archive_path: str
    references: tuple[str, ...] = ()
    workspace_id: int | None = None
    relative_path: str = ""
    memory_path: str = ""

    def __post_init__(self):
        object.__setattr__(self, "path", Path(self.path).absolute())
        object.__setattr__(self, "original_path", Path(self.original_path).absolute())
        object.__setattr__(self, "references", tuple(self.references))


@dataclass(frozen=True)
class StagedArchive:
    path: Path
    sources: tuple[ArchiveSource, ...]
    manifest: dict

    @property
    def source_count(self):
        return len(self.sources)


def _member_name(value):
    if not isinstance(value, str) or not value or "\\" in value:
        raise ValueError("Archive members must use portable relative POSIX paths.")
    parts = value.split("/")
    if (any(not p or p in {".", ".."} or p.endswith((" ", ".")) for p in parts)
            or any(ord(c) < 32 or c in '<>:"|?*' for c in value)
            or PurePosixPath(value).is_absolute()):
        raise ValueError("Unsafe archive member path.")
    if value.casefold() == "manifest.json":
        raise ValueError("manifest.json is reserved for archive metadata.")
    return value


def deduplicate_sources(sources):
    unique = {}
    names = {}
    for source in sources:
        _plain_path(source.original_path)
        _plain_path(source.path)
        original = source.original_path.resolve(strict=True)
        member = _member_name(source.archive_path)
        if source.memory_path:
            if (not source.memory_path.startswith(".ai/")
                    or len(source.memory_path.split("/")) != 2
                    or member != "memory/" + source.memory_path[4:]):
                raise ValueError("Memory ZIP members must identify one direct registered Markdown file.")
        elif (not isinstance(source.workspace_id, int) or source.workspace_id < 1
                or not source.relative_path
                or member != f"workspaces/{source.workspace_id}/{source.relative_path}"):
            raise ValueError("Workspace ZIP members require their workspace ID and relative path.")
        for reference in source.references:
            if not isinstance(reference, str) or len(reference) > 4096 or "\x00" in reference:
                raise ValueError("Invalid archive source reference.")
            if ":" in reference or "\\" in reference or reference.startswith("/"):
                raise ValueError("Absolute host paths cannot appear in the archive manifest.")
        if original in unique:
            old = unique[original]
            if source.path != old.path:
                raise ValueError("One source has conflicting prepared payloads.")
            unique[original] = replace(old, references=tuple(dict.fromkeys(old.references + source.references)))
            continue
        if member.casefold() in names:
            raise ValueError("Selected files collide in the portable archive layout; rename or narrow selection.")
        names[member.casefold()] = original
        unique[original] = source
    return tuple(unique.values())


def _source_target(path):
    # Parent redirects are checked before constructing the anchored target.
    _plain_path(path)
    return prepare_target(RootWorkspace(path.parent), "1/" + path.name)


def _stream_source(archive, source, remaining):
    before = _plain_path(source.path)
    original_before = _plain_path(source.original_path)
    digest = hashlib.sha256()
    total = 0
    target = _source_target(source.path)
    with _parent(target) as parent:
        descriptor = _leaf(target, parent)
        with os.fdopen(descriptor, "rb") as stream, archive.open(source.archive_path, "w") as member:
            while True:
                chunk = stream.read(min(1024 * 1024, remaining - total + 1))
                if not chunk:
                    break
                total += len(chunk)
                if total > remaining:
                    raise ValueError("ZIP source bytes exceed RELAYPILOT_BULK_MAX_BYTES; narrow the selection.")
                member.write(chunk)
                digest.update(chunk)
            if _signature(os.fstat(stream.fileno())) != _signature(before):
                raise ValueError(f"Source changed while archiving: {source.archive_path}.")
    if (_signature(_plain_path(source.path)) != _signature(before)
            or _signature(_plain_path(source.original_path)) != _signature(original_before)):
        raise ValueError(f"Source changed while archiving: {source.archive_path}.")
    row = {"archive_path": source.archive_path,
           "source_kind": "memory" if source.memory_path else "workspace",
           "references": list(source.references), "type": classify_file(source.path).value,
           "bytes": total, "sha256": digest.hexdigest()}
    if source.memory_path:
        row["memory_path"] = source.memory_path
    else:
        row.update(workspace_id=source.workspace_id, relative_path=source.relative_path)
    return row


def _unlink_owned(path, parent, expected):
    info = _plain_path(path)
    if (info.st_dev, info.st_ino) != tuple(expected):
        raise ValueError("Owned upload staging file was replaced; refusing cleanup.")
    if os.name == "nt":
        path.unlink()
    else:
        os.unlink(path.name, dir_fd=parent)


def _pid_alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        return True
    if pid == os.getpid():
        return True
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x1000, False, pid)
        if handle:
            kernel.CloseHandle(handle)
            return True
        return ctypes.get_last_error() != 87  # access denied is conservatively live
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def cleanup_abandoned_archives(project_root, *, warn=None, minimum_age=24 * 60 * 60):
    """Remove only old, identity-matched owned ZIPs whose owner process exited."""
    warnings = []
    def notice(message):
        warnings.append(message)
        if warn:
            warn(message)
    root = Path(project_root).absolute()
    dump = root / ".relaypilot" / "dump"
    if not dump.exists():
        return warnings
    try:
        _plain_path(dump, directory=True)
        names = list(dump.iterdir())
        for marker in names:
            if not marker.name.endswith(".lease") or not _OWNED_NAME.fullmatch(marker.name[:-6]):
                continue
            try:
                if time.time() - _plain_path(marker).st_mtime < minimum_age:
                    continue
                target = prepare_target(RootWorkspace(root), "1/.relaypilot/dump/" + marker.name)
                with _parent(target) as parent:
                    descriptor = _leaf(target, parent)
                    with os.fdopen(descriptor, "rb") as stream:
                        raw = stream.read(4097)
                    if len(raw) > 4096:
                        raise ValueError("invalid ownership marker")
                    data = json.loads(raw)
                    if data.get("owner") != "RelayPilot" or data.get("version") != 1 or data.get("zip") != marker.name[:-6]:
                        raise ValueError("unrecognized ownership marker")
                    if _pid_alive(data.get("pid")):
                        continue
                    archive_path = dump / data["zip"]
                    if archive_path in _ACTIVE_ARCHIVES:
                        continue
                    if archive_path.exists():
                        _unlink_owned(archive_path, parent, data["identity"])
                    _unlink_owned(marker, parent, target.file_identity)
            except (OSError, ValueError, KeyError, TypeError) as error:
                notice(f"Could not clean abandoned upload {marker.name}: {error}")
    except (OSError, ValueError) as error:
        notice(f"Could not inspect upload staging safely: {error}")
    return warnings


def is_active_generated_archive(path):
    """A filename alone never grants the generated-archive privacy exemption."""
    path = Path(path).absolute()
    expected = _ACTIVE_ARCHIVES.get(path)
    if expected is None:
        return False
    try:
        return _signature(_plain_path(path)) == expected
    except (OSError, ValueError):
        return False


@contextmanager
def _archive_read_lease(path):
    """Keep a finished Windows archive read-shared but deny changes/deletion."""
    if os.name == "nt":
        import ctypes
        import msvcrt
        from files.safe_paths import _kernel
        handle = _kernel.CreateFileW(str(path), 0x80000000, 1, None, 3, 0x00200000, None)
        if handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            descriptor = msvcrt.open_osfhandle(int(handle), os.O_RDONLY | os.O_BINARY)
        except BaseException:
            _kernel.CloseHandle(handle)
            raise
    else:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        if _signature(os.fstat(descriptor)) != _signature(_plain_path(path)):
            raise ValueError("Generated archive changed while acquiring its read lease.")
        yield
    finally:
        os.close(descriptor)


def _zip_max_bytes():
    raw = os.environ.get("RELAYPILOT_ZIP_MAX_BYTES", "")
    try:
        return max(1, int(raw)) if raw else bulk_max_bytes()
    except ValueError:
        return bulk_max_bytes()


@contextmanager
def stage_archive(project_root, sources, *, eligibility_policy=None, warn=None):
    if eligibility_policy is None:
        raise ValueError("ZIP staging requires the request eligibility policy.")
    if warn is None:
        warn = lambda message: warnings.warn(message, RuntimeWarning, stacklevel=2)
    sources = deduplicate_sources(sources)
    if not sources:
        raise ValueError("Cannot stage an empty archive.")
    if len(sources) > bulk_max_files():
        raise ValueError(f"ZIP contains {len(sources)} sources; RELAYPILOT_BULK_MAX_FILES={bulk_max_files()}.")
    if eligibility_policy:
        eligibility_policy.assert_unchanged()
    for source in sources:
        if classify_file(source.path) == FileKind.ARCHIVE or classify_file(source.original_path) == FileKind.ARCHIVE:
            raise ValueError("Opaque pre-existing archives cannot be included in a generated ZIP.")
        if eligibility_policy:
            reason = eligibility_policy.exclusion_reason(source.original_path, memory=bool(source.memory_path), notebook=True)
            if reason:
                raise ValueError(f"Cannot archive {source.archive_path}: {reason}.")
    original_size = sum(_plain_path(source.original_path).st_size for source in sources)
    payload_size = sum(_plain_path(source.path).st_size for source in sources)
    maximum_bytes = bulk_max_bytes()
    if max(original_size, payload_size) > maximum_bytes:
        raise ValueError(f"ZIP candidate has {original_size} source bytes and {payload_size} prepared bytes; RELAYPILOT_BULK_MAX_BYTES={maximum_bytes}. Narrow the selection.")
    root = Path(project_root).absolute()
    filename = ARCHIVE_NAME_FORMAT.format(uuid4().hex)
    target = prepare_target(RootWorkspace(root), "1/.relaypilot/dump/" + filename, selected_workspace_id=1, creating=True)
    marker = target.path.with_name(filename + ".lease")
    marker_identity = None
    identity = None
    descriptor = None
    with _parent(target, create=True) as parent:
        if os.name != "nt":
            os.fchmod(parent, 0o700)
        try:
            descriptor = _leaf(target, parent, write=True, create=True)
            if os.name != "nt":
                os.fchmod(descriptor, 0o600)
            if os.name != "nt":
                os.fchmod(descriptor, 0o600)
            info = os.fstat(descriptor)
            identity = (info.st_dev, info.st_ino)
            ownership = {"version": 1, "owner": "RelayPilot", "zip": filename,
                         "pid": os.getpid(), "identity": list(identity), "created_at": time.time()}
            marker_target = prepare_target(RootWorkspace(root), "1/.relaypilot/dump/" + marker.name, selected_workspace_id=1, creating=True)
            marker_fd = _leaf(marker_target, parent, write=True, create=True)
            if os.name != "nt":
                os.fchmod(marker_fd, 0o600)
            if os.name != "nt":
                os.fchmod(marker_fd, 0o600)
            marker_info = os.fstat(marker_fd)
            marker_identity = (marker_info.st_dev, marker_info.st_ino)
            with os.fdopen(marker_fd, "wb") as stream:
                stream.write(json.dumps(ownership).encode("utf-8"))
                stream.flush()
                os.fsync(stream.fileno())
            stream = os.fdopen(descriptor, "wb")
            descriptor = None
            with stream:
                with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=False) as archive:
                    rows = []
                    total = 0
                    for source in sources:
                        row = _stream_source(archive, source, maximum_bytes - total)
                        total += row["bytes"]
                        rows.append(row)
                    manifest = {"version": 1, "created_at": datetime.now(timezone.utc).isoformat(), "files": rows}
                    manifest_bytes = json.dumps(manifest, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                    if total + len(manifest_bytes) > maximum_bytes:
                        raise ValueError("ZIP payload plus manifest exceeds RELAYPILOT_BULK_MAX_BYTES.")
                    archive.writestr("manifest.json", manifest_bytes)
                stream.flush()
                os.fsync(stream.fileno())
            if target.path.stat().st_size > _zip_max_bytes():
                raise ValueError(f"Generated ZIP is {target.path.stat().st_size} bytes; RELAYPILOT_ZIP_MAX_BYTES={_zip_max_bytes()}. Narrow the selection.")
            with zipfile.ZipFile(target.path) as check:
                expected_names = [source.archive_path for source in sources] + ["manifest.json"]
                if check.namelist() != expected_names or check.testzip() is not None:
                    raise ValueError("Generated ZIP failed inventory/integrity verification.")
                for row in manifest["files"]:
                    digest = hashlib.sha256()
                    with check.open(row["archive_path"]) as member:
                        for chunk in iter(lambda: member.read(1024 * 1024), b""):
                            digest.update(chunk)
                    if digest.hexdigest() != row["sha256"]:
                        raise ValueError("Generated ZIP member hash verification failed.")
            if eligibility_policy:
                eligibility_policy.assert_unchanged()
            with _archive_read_lease(target.path):
                _ACTIVE_ARCHIVES[target.path] = _signature(_plain_path(target.path))
                yield StagedArchive(target.path, sources, manifest)
        finally:
            if descriptor is not None:
                os.close(descriptor)
            _ACTIVE_ARCHIVES.pop(target.path, None)
            cleaned = identity is None
            if identity is not None:
                try:
                    _unlink_owned(target.path, parent, identity)
                    cleaned = True
                except FileNotFoundError:
                    cleaned = True
                except (OSError, ValueError) as error:
                    if warn:
                        warn(f"Temporary ZIP cleanup failed for {filename}: {error}; ownership marker retained for recovery.")
            if cleaned and marker_identity is not None:
                try:
                    _unlink_owned(marker, parent, marker_identity)
                except FileNotFoundError:
                    pass
                except (OSError, ValueError) as error:
                    if warn:
                        warn(f"Upload ownership-marker cleanup failed for {marker.name}: {error}")
