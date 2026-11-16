"""One-shot project memory inclusion, independent of persistent edit mode."""

from __future__ import annotations

import os
from pathlib import Path


class MemoryContextSession:
    OFF = "OFF"
    NEXT = "NEXT"
    # Compatibility constant only; enable() now arms one request.
    ON = NEXT

    def __init__(self, project_id=None):
        self.project_id = self._key(project_id)
        self.refresh_pending = False
        self.snapshot_loaded = False
        self._selected = {}

    @staticmethod
    def _key(project_id):
        if project_id is None:
            return None
        return os.path.normcase(str(Path(project_id).expanduser().resolve()))

    @property
    def mode(self):
        return self.NEXT if self.should_include_memory() else self.OFF

    def switch_project(self, project_id):
        """Changing projects clears pending and sent state; nothing leaks."""
        project_id = self._key(project_id)
        if project_id != self.project_id:
            self.project_id = project_id
            self.refresh_pending = False
            self._selected.clear()
            self.snapshot_loaded = False
            return True
        return False

    @property
    def selected_paths(self):
        return tuple(self._selected.values())

    def select(self, relative_path):
        from memory.registry import _validate_name
        name = relative_path[4:] if relative_path.startswith(".ai/") else relative_path
        relative_path = ".ai/" + _validate_name(name)
        if not self.refresh_pending:
            self._selected[relative_path.casefold()] = relative_path
        self.snapshot_loaded = False

    def remove_selection(self, relative_path):
        name = relative_path if relative_path.startswith(".ai/") else ".ai/" + relative_path
        self._selected.pop(name.casefold(), None)

    def refresh(self):
        self._selected.clear()
        self.refresh_pending = True
        self.snapshot_loaded = False

    def should_include_memory(self):
        return self.refresh_pending or bool(self._selected)

    def mark_memory_sent(self, project_id=None):
        """Call only after provider-confirmed submission, never preparation."""
        if project_id is not None and self._key(project_id) != self.project_id:
            return False
        if not self.should_include_memory():
            return False
        self.refresh_pending = False
        self._selected.clear()
        self.snapshot_loaded = True
        return True

    def use_once(self):
        """Compatibility alias; the user-facing use command is retired."""
        self.refresh()

    def enable(self):
        """Compatibility alias with no persistent injection behavior."""
        self.refresh()

    def disable(self):
        self._selected.clear()
        self.refresh_pending = False
        self.snapshot_loaded = False

    def get_status(self):
        return {
            "mode": self.mode,
            "snapshot": (
                "REFRESH PENDING" if self.refresh_pending
                else "SELECTION PENDING" if self._selected
                else "LOADED" if self.snapshot_loaded else "NOT LOADED"
            ),
        }
