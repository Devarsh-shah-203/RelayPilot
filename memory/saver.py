"""Prepare exact memory previews; writes require a separate explicit approval."""
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from .parser import MemoryParser
from .registry import MemoryRegistry, MemorySaveResult


@dataclass(frozen=True, slots=True)
class MemoryProposal:
    relative_path: str
    content: str
    existing_content: str
    purpose: str = ""
    expected_identity: tuple[int, int] | None = None
    expected_bytes: bytes | None = None
    timestamp: str = field(default_factory=lambda: datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %z"))

    @property
    def updated_content(self):
        return self.existing_content + f"\n\n## {self.timestamp}\n\n{self.content}\n"

    @property
    def file(self):
        return self.relative_path


class MemorySaver:
    def __init__(self, project_dir=None, *, registry=None):
        self.registry = registry or MemoryRegistry(project_dir or Path(__file__).resolve().parents[1])
        self.parser = MemoryParser()

    def prepare(self, response, documents):
        documents = list(documents)
        inventory = {document.relative_path: document for document in documents}
        updates = self.parser.parse(response, allowed_paths=inventory)
        return [
            MemoryProposal(update["file"], update["content"],
                           inventory[update["file"]].content, inventory[update["file"]].purpose,
                           inventory[update["file"]].file_identity, inventory[update["file"]].raw_bytes)
            for update in updates
        ]

    def apply(self, proposal, *, approved=False, eligibility=None):
        if not isinstance(proposal, MemoryProposal):
            raise TypeError("Expected a validated memory proposal.")
        return self.registry.append_approved(
            proposal.relative_path, proposal.content, approved=approved,
            expected_content=proposal.existing_content, eligibility=eligibility, timestamp=proposal.timestamp,
            expected_identity=proposal.expected_identity, expected_bytes=proposal.expected_bytes,
        )

    def save_from_response(self, response, **_kwargs):
        # Fail closed for callers left on the old immediate-write API.
        raise PermissionError("Automatic memory saving is disabled. Prepare proposals and approve each entry first.")
