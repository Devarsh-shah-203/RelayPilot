"""Compatibility facade over registered memory; all appends need approval."""
from pathlib import Path
from .registry import MemoryRegistry
from .parser import LEGACY_NAMES


class MemoryManager:
    MEMORY_FILES = {name: path[4:] for name, path in LEGACY_NAMES.items()}

    def __init__(self, project_dir=None):
        self.registry = MemoryRegistry(project_dir or Path(__file__).resolve().parents[1])
        self.project_dir = self.registry.project_root
        self.memory_dir = self.registry.memory_dir

    @staticmethod
    def _canonical(name):
        return LEGACY_NAMES.get(name, name)

    def read(self, name):
        entry = self.registry.resolve_entry(self._canonical(name))
        documents = self.registry.load_current(names=[entry["path"]])
        return documents[0].content if documents else ""

    def read_all(self):
        return {document.relative_path: document.content for document in self.registry.load_current()}

    def append(self, name, content, *, approved=False, expected_content=None, eligibility=None):
        return self.registry.append_approved(
            self._canonical(name), content, approved=approved,
            expected_content=expected_content, eligibility=eligibility,
        ).path
