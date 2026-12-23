from dataclasses import dataclass
from pathlib import Path
import io
import json

from files.edit_parser import FileEdit, ALLOWED_OPERATIONS, NOTEBOOK_OPERATIONS
from files.structured_edit import StructuredEditAdapter
from files.reader import FileReader
from files.safe_paths import SafeTarget, prepare_target, safe_read_bytes
from workspace.manager import WorkspaceManager


class MatchResolutionError(ValueError):
    """Only a localized MATCH's zero/multiple-occurrence failure is skippable."""


@dataclass(frozen=True)
class ValidatedEdit:
    edit: FileEdit
    path: Path
    match_start: int
    match_end: int
    safe_target: SafeTarget | None = None
    original_bytes: bytes | None = None

    @property
    def original_text(self):
        raw = (self.original_bytes or b"").decode("utf-8")
        if self.edit.operation in NOTEBOOK_OPERATIONS:
            return raw
        return io.StringIO(raw, newline=None).read()


class EditValidator:
    def __init__(self, workspace_manager: WorkspaceManager,
                 file_reader: FileReader | None = None,
                 structured_edit_adapter: StructuredEditAdapter | None = None,
                 target_workspace_id=None):
        self.workspace_manager = workspace_manager
        self.file_reader = file_reader or FileReader()
        self.structured_edit_adapter = structured_edit_adapter or StructuredEditAdapter()
        self.target_workspace_id = target_workspace_id

    def validate(self, edit: FileEdit) -> ValidatedEdit:
        """Validate the first operation for a target against its disk snapshot."""
        if edit.operation not in ALLOWED_OPERATIONS:
            raise ValueError(f"Unsupported edit operation: {edit.operation}")
        creating = edit.operation == "create"
        target = prepare_target(
            self.workspace_manager,
            edit.file,
            selected_workspace_id=self.target_workspace_id,
            creating=creating,
        )
        if creating:
            if edit.match:
                raise ValueError("CREATE must not contain MATCH source.")
            self._validate_notebook_replacement(target.path, edit.content)
            return ValidatedEdit(edit, target.path, 0, 0, target, None)

        original_bytes = safe_read_bytes(target)
        try:
            raw_content = original_bytes.decode("utf-8")
        except UnicodeDecodeError as error:
            raise ValueError(f"File is not valid UTF-8 text: {target.path}") from error
        content = io.StringIO(raw_content, newline=None).read()
        is_structured = self.structured_edit_adapter.supports(target.path)

        if edit.operation in NOTEBOOK_OPERATIONS:
            if not is_structured:
                raise ValueError(f"Operation '{edit.operation}' requires a structured document adapter.")
            try:
                notebook = json.loads(raw_content)
            except json.JSONDecodeError as error:
                raise ValueError(
                    f"Notebook is not valid JSON (line {error.lineno}, column {error.colno})."
                ) from error
            if not isinstance(notebook, dict):
                raise ValueError("Notebook JSON must contain a top-level object.")
            self.structured_edit_adapter.validate_edit(target.path, edit, notebook)
            return ValidatedEdit(edit, target.path, 0, 0, target, original_bytes)

        if is_structured:
            if edit.operation != "replace_file":
                raise ValueError(
                    f"{target.path.suffix} must use the notebook-aware workflow or a complete REPLACE_FILE operation."
                )
            self._validate_notebook_replacement(target.path, edit.content)

        if edit.operation == "replace_file":
            if edit.match:
                raise ValueError("REPLACE_FILE must not contain MATCH source.")
            return ValidatedEdit(edit, target.path, 0, len(content), target, original_bytes)

        if edit.operation == "modify":
            if edit.match != content:
                raise ValueError("MODIFY requires MATCH containing the complete current file.")
            return ValidatedEdit(edit, target.path, 0, len(content), target, original_bytes)

        if edit.operation in {"insert_start", "insert_end"}:
            if edit.match:
                raise ValueError(f"{edit.operation} requires an empty MATCH.")
            return ValidatedEdit(edit, target.path, 0, 0, target, original_bytes)

        start, end = self._unique_match(content, edit)
        return ValidatedEdit(edit, target.path, start, end, target, original_bytes)

    def validate_against_content(
        self,
        edit: FileEdit,
        *,
        safe_target: SafeTarget,
        original_bytes: bytes | None,
        current_content: str,
        created: bool = False,
    ) -> ValidatedEdit:
        """Validate a later operation against the current in-memory file state."""
        if edit.operation not in ALLOWED_OPERATIONS:
            raise ValueError(f"Unsupported edit operation: {edit.operation}")
        if edit.operation == "create":
            raise ValueError("CREATE may only be the first operation for a new file.")
        if edit.operation in NOTEBOOK_OPERATIONS:
            raise ValueError("Notebook cell operations cannot be mixed with text operations.")

        candidate = prepare_target(
            self.workspace_manager,
            edit.file,
            selected_workspace_id=self.target_workspace_id,
            creating=created,
        )
        if candidate.path.resolve() != safe_target.path.resolve():
            raise ValueError(f"Operations in one file batch resolved to different targets: {edit.file}.")
        if not created and candidate.file_identity != safe_target.file_identity:
            raise RuntimeError(f"File identity changed while staging operations: {edit.file}.")

        is_structured = self.structured_edit_adapter.supports(safe_target.path)
        if is_structured:
            if edit.operation != "replace_file":
                raise ValueError(
                    f"{safe_target.path.suffix} must use notebook-aware operations or REPLACE_FILE."
                )
            self._validate_notebook_replacement(safe_target.path, edit.content)

        if edit.operation == "replace_file":
            if edit.match:
                raise ValueError("REPLACE_FILE must not contain MATCH source.")
            return ValidatedEdit(edit, safe_target.path, 0, len(current_content), safe_target, original_bytes)

        if edit.operation == "modify":
            if edit.match != current_content:
                raise ValueError("MODIFY requires MATCH containing the complete current in-memory file.")
            return ValidatedEdit(edit, safe_target.path, 0, len(current_content), safe_target, original_bytes)

        if edit.operation in {"insert_start", "insert_end"}:
            if edit.match:
                raise ValueError(f"{edit.operation} requires an empty MATCH.")
            return ValidatedEdit(edit, safe_target.path, 0, 0, safe_target, original_bytes)

        start, end = self._unique_match(current_content, edit)
        return ValidatedEdit(edit, safe_target.path, start, end, safe_target, original_bytes)

    @staticmethod
    def _unique_match(content: str, edit: FileEdit) -> tuple[int, int]:
        if not edit.match:
            raise ValueError("MATCH cannot be empty for a localized edit.")
        matches = EditValidator._find_matches(content, edit.match)
        if not matches:
            raise MatchResolutionError(f"No match found in {edit.file}.")
        if len(matches) > 1:
            raise MatchResolutionError(f"Ambiguous match in {edit.file}: {len(matches)} matches found.")
        return matches[0]

    @staticmethod
    def _validate_notebook_replacement(path: Path, content: str) -> None:
        if path.suffix.casefold() != ".ipynb":
            return
        try:
            notebook = json.loads(content)
        except json.JSONDecodeError as error:
            raise ValueError(
                f"Notebook replacement is not valid JSON (line {error.lineno}, column {error.colno})."
            ) from error
        if not isinstance(notebook, dict) or not isinstance(notebook.get("cells"), list):
            raise ValueError("Notebook replacement must be a JSON object containing a cells list.")

    @staticmethod
    def _find_matches(content: str, match: str) -> list[tuple[int, int]]:
        if not match:
            raise ValueError("Match cannot be empty.")
        matches = []
        start = 0
        while True:
            index = content.find(match, start)
            if index == -1:
                break
            matches.append((index, index + len(match)))
            # Advance one character, not the full match length, so overlapping
            # occurrences are also counted as ambiguous.
            start = index + 1
        return matches

    @staticmethod
    def _validate_position_operation(edit, path, content):
        return ValidatedEdit(edit, path, 0, 0)
