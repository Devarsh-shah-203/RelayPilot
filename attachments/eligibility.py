"""Request-scoped, cached .pilotignore eligibility shared by every delivery route.

Version one deliberately rejects negation so excluded directories can be pruned
without silently discarding a re-included child. Missing files use the shipped
conservative defaults; a present unreadable or invalid file fails closed.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from collections import OrderedDict
import hashlib
import os
from pathlib import Path
import stat

from pathspec import GitIgnoreSpec
from files.safe_paths import prepare_target, safe_read_bytes, safe_write_bytes

DEFAULT_PILOTIGNORE = """# RelayPilot attachment exclusions (gitignore syntax; negation is unsupported).
.env
.env.*
*.pem
*.key
*.p12
*.pfx
.git/
.venv/
venv/
node_modules/
__pycache__/
.pytest_cache/
.mypy_cache/
.ruff_cache/
.relaypilot/
.ai-gateway/
chrome-data/
chrome-data-default/
dist/
build/
target/
coverage/
site-packages/
private/
secrets/
.secrets/
credentials/
.credentials/
keys/
.ssh/
.aws/
.azure/
"""
_CACHE = OrderedDict()
_ACTIVE = ContextVar("relaypilot_eligibility", default=None)
_HARD_DIRECTORIES = {".git", ".relaypilot", ".ai-gateway", "chrome-data", "chrome-data-default", ".ssh", ".aws", ".azure"}


class RootWorkspace:
    def __init__(self, root):
        self.root = Path(root).absolute()

    def list_directories(self):
        return [{"id": 1, "path": str(self.root)}]


def _signature(info):
    # Windows fstat and lstat disagree about legacy ctime on Python 3.14.
    # Identity, length and mtime are stable; Windows source leases deny writes.
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, (0 if os.name == "nt" else info.st_ctime_ns)


def _plain_path(path, *, directory=False):
    path = Path(path).absolute()
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise ValueError("Attachment paths cannot be symlinks, junctions or reparse points.")
    if path.resolve(strict=True) != path:
        raise ValueError("An attachment path was redirected by an ancestor.")
    if not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)):
        raise ValueError("Attachment source is not a regular file/directory.")
    return info


def initialize_pilotignore(project_root):
    """Create conservative defaults exclusively; never replace user policy."""
    root = Path(project_root).absolute()
    _plain_path(root, directory=True)
    path = root / ".pilotignore"
    if path.exists() or path.is_symlink():
        _plain_path(path)
        return False
    target = prepare_target(RootWorkspace(root), "1/.pilotignore", selected_workspace_id=1, creating=True)
    try:
        safe_write_bytes(target, DEFAULT_PILOTIGNORE.encode("utf-8"), create=True)
    except FileExistsError:
        _plain_path(path)
        return False
    return True


class EligibilityPolicy:
    def __init__(self, project_root, workspace_manager=None):
        self.project_root = Path(project_root).absolute()
        self.root_identity = _signature(_plain_path(self.project_root, directory=True))[:2]
        self.workspace_manager = workspace_manager
        self.workspaces = tuple((int(e["id"]), Path(e["path"]).absolute())
                                for e in (workspace_manager.list_directories() if workspace_manager else ()))
        self.workspace_identities = {root: _signature(_plain_path(root, directory=True))[:2]
                                     for _, root in self.workspaces if root.exists()}
        self.ignore_path = self.project_root / ".pilotignore"
        self._file_signature, raw = self._read_policy()
        self._digest = hashlib.sha256(raw).digest()
        key = (str(self.project_root), self._file_signature, self._digest)
        matcher = _CACHE.get(key)
        if matcher is None:
            try:
                text = raw.decode("utf-8-sig", errors="strict")
                if "\x00" in text:
                    raise ValueError("NUL is not allowed in .pilotignore.")
                for line in text.splitlines():
                    if line.startswith("!"):
                        raise ValueError(".pilotignore negation (!) is unsupported; remove the exclusion instead.")
                matcher = GitIgnoreSpec.from_lines(text.splitlines())
            except (UnicodeError, ValueError) as error:
                raise ValueError(f"Cannot compile .pilotignore: {error}") from error
            _CACHE[key] = matcher
            while len(_CACHE) > 32:
                _CACHE.popitem(last=False)
        self.matcher = matcher

    def _read_policy(self):
        try:
            info = _plain_path(self.ignore_path)
        except FileNotFoundError:
            return None, DEFAULT_PILOTIGNORE.encode("utf-8")
        if info.st_size > 1024 * 1024:
            raise ValueError(".pilotignore exceeds the 1 MiB policy limit.")
        target = prepare_target(RootWorkspace(self.project_root), "1/.pilotignore")
        raw = safe_read_bytes(target)
        after = _plain_path(self.ignore_path)
        if _signature(after) != _signature(info):
            raise ValueError(".pilotignore changed while it was being read; retry the request.")
        return _signature(after), raw

    def assert_unchanged(self):
        if _signature(_plain_path(self.project_root, directory=True))[:2] != self.root_identity:
            raise ValueError("The project root changed during the request.")
        signature, raw = self._read_policy()
        if signature != self._file_signature or hashlib.sha256(raw).digest() != self._digest:
            raise ValueError(".pilotignore changed during the request; cancel and retry with the new policy.")
        for root, identity in self.workspace_identities.items():
            if _signature(_plain_path(root, directory=True))[:2] != identity:
                raise ValueError("A registered workspace changed during the request.")
        if self.workspace_manager is not None:
            current = tuple((int(e["id"]), Path(e["path"]).absolute()) for e in self.workspace_manager.list_directories())
            if current != self.workspaces:
                raise ValueError("Workspace configuration changed during the request.")

    def _aliases(self, path):
        aliases = []
        try:
            aliases.append(path.relative_to(self.project_root).as_posix())
        except ValueError:
            pass
        for workspace_id, root in self.workspaces:
            try:
                relative = path.relative_to(root)
            except ValueError:
                continue
            # Every alias is checked, preventing overlapping workspaces from
            # providing a route around an ignored virtual workspace path.
            aliases.append(f"workspaces/{workspace_id}/{relative.as_posix()}")
        return tuple(dict.fromkeys(aliases))

    def exclusion_reason(self, path, *, is_directory=False, memory=False, notebook=False):
        from .policy import (FileKind, classify_file, SENSITIVE_EXACT_NAMES,
                             SENSITIVE_SUFFIXES, SENSITIVE_NAME_PATTERN)
        path = Path(path).absolute()
        aliases = self._aliases(path)
        if not aliases:
            return "file is outside the project and registered workspaces"
        # Reject redirects before reading/sniffing contents.
        _plain_path(path, directory=is_directory)
        component_sets = [Path(alias).parts if is_directory else Path(alias).parts[:-1] for alias in aliases]
        if any(part.casefold() in _HARD_DIRECTORIES for parts in component_sets for part in parts):
            return "internal, browser-profile or credential directory is always excluded"
        memory_path = self.project_root / ".ai" / path.name
        if any(".ai" in {part.casefold() for part in parts} for parts in component_sets):
            if not memory or path != memory_path or path.suffix.casefold() != ".md":
                return "project memory must be explicitly selected through its registry"
        name = path.name.casefold()
        if (name in SENSITIVE_EXACT_NAMES or path.suffix.casefold() in SENSITIVE_SUFFIXES
                or SENSITIVE_NAME_PATTERN.search(name)
                or (name.startswith(".env") and name != ".env.example")):
            return "sensitive credential filename is always excluded"
        if any(self.matcher.match_file(alias + ("/" if is_directory else "")) for alias in aliases):
            return "excluded by .pilotignore"
        if not is_directory:
            kind = classify_file(path)
            if kind == FileKind.ARCHIVE:
                return "pre-existing archives are blocked because their members have not been privacy-checked"
            if kind in {FileKind.UNKNOWN, FileKind.BINARY}:
                return "binary or unsupported file type"
            if kind == FileKind.NOTEBOOK and not notebook:
                return "notebook files require an explicit cell-aware selection"
        return None

    @contextmanager
    def activate(self, prepared_sources=None):
        """Carry the same policy through manager, provider and inline recovery.

        Staged notebook/memory payloads are explicitly bound to their already
        eligible originals. Arbitrary temporary files gain no exemption.
        """
        self.assert_unchanged()
        prepared = {}
        for payload, original in (prepared_sources or {}).items():
            payload, original = Path(payload).absolute(), Path(original).absolute()
            reason = self.exclusion_reason(original, memory=original.parent == self.project_root / ".ai", notebook=True)
            if reason:
                raise ValueError(f"Cannot stage {original.name}: {reason}.")
            prepared[payload] = (original, _signature(_plain_path(payload)))
        token = _ACTIVE.set((self, prepared))
        try:
            yield self
        finally:
            _ACTIVE.reset(token)


def active_exclusion_reason(path):
    """Return (handled, reason), keeping legacy standalone callers compatible."""
    from .archive import is_active_generated_archive
    path = Path(path).absolute()
    active = _ACTIVE.get()
    if active is not None:
        active[0].assert_unchanged()
    if is_active_generated_archive(path):
        return True, None
    if active is None:
        return False, None
    policy, prepared = active
    if path in prepared:
        original, signature = prepared[path]
        if _signature(_plain_path(path)) != signature:
            return True, "prepared attachment changed after validation"
        return True, policy.exclusion_reason(original, memory=original.parent == policy.project_root / ".ai", notebook=True)
    return True, policy.exclusion_reason(path, notebook=True)
