"""Stage complete per-file proposals before requesting approval or writing."""
from collections import OrderedDict
import difflib

from files.edit_parser import EditParser, NOTEBOOK_OPERATIONS
from files.edit_validator import EditValidator
from files.edit_engine import EditEngine
from files.diff_generator import DiffGenerator
from files.notebook_diff import NotebookDiffFormatter
from files.structured_edit import StructuredEditAdapter
from files.writer import FileWriter


class EditWorkflow:
    """One snapshot, final diff, approval and reviewed write per canonical file."""

    def __init__(self, workspace_manager, approval_function, target_workspace_id=None):
        self.parser = EditParser()
        self.structured_edit_adapter = StructuredEditAdapter()
        self.validator = EditValidator(workspace_manager, structured_edit_adapter=self.structured_edit_adapter)
        self.engine = EditEngine(self.structured_edit_adapter)
        self.diff_generator = DiffGenerator()
        self.notebook_diff_formatter = NotebookDiffFormatter()
        self.writer = FileWriter()
        self.approval_function = approval_function
        self.target_workspace_id = target_workspace_id

    @staticmethod
    def _changed_span(original, proposed, validated):
        """Locate the operation's actual splice without shifting repeated text."""
        operation = validated.edit.operation
        start, end = validated.match_start, validated.match_end
        if operation == "insert_start":
            start = end = 0
        elif operation == "insert_end":
            start = end = len(original)
        elif operation in {"insert_before", "insert_after"}:
            line_start = original.rfind("\n", 0, start) + 1
            on_line_start = not original[line_start:start].strip(" \t")
            if operation == "insert_before":
                start = end = line_start if on_line_start else start
            else:
                if on_line_start and end < len(original) and original[end] == "\n":
                    end += 1
                start = end
        replacement_end = len(proposed) - (len(original) - end)
        if proposed[:start] != original[:start] or proposed[replacement_end:] != original[end:]:
            raise ValueError("Text operation changed data outside its validated span.")
        return start, end, proposed[start:replacement_end]

    def _apply_text_batch(self, original, validated_edits):
        if len(validated_edits) == 1:
            return self.engine.apply(validated_edits[0], original)
        if any(v.edit.operation in {"create", "modify"} for v in validated_edits):
            raise ValueError("CREATE or whole-file MODIFY cannot be combined with another edit of the same file.")
        changes = []
        for validated in validated_edits:
            proposed = self.engine.apply(validated, original)
            if proposed == original:
                continue
            start, end, replacement = self._changed_span(original, proposed, validated)
            for previous_start, previous_end, _ in changes:
                if start == end and previous_start == previous_end:
                    conflict = start == previous_start
                elif start == end:
                    conflict = previous_start < start < previous_end
                elif previous_start == previous_end:
                    conflict = start < previous_start < end
                else:
                    conflict = max(start, previous_start) < min(end, previous_end)
                if conflict:
                    raise ValueError(
                        f"Overlapping edits in {validated.edit.file}; propose one combined change."
                    )
            changes.append((start, end, replacement))
        result = original
        # Right-to-left splices retain the original coordinate system. At the
        # same boundary a replacement runs before an adjacent insertion.
        for start, end, replacement in sorted(changes, key=lambda item: (item[0], item[1]), reverse=True):
            result = result[:start] + replacement + result[end:]
        return result

    def run(self, response):
        edits = self.parser.parse(response)
        if not edits:
            raise ValueError("The model returned no edits.")
        self.validator.target_workspace_id = self.target_workspace_id
        groups = OrderedDict()
        for edit in edits:
            validated = self.validator.validate(edit)
            key = validated.path
            group = groups.get(key)
            if group is None:
                group = groups[key] = {
                    "path": key, "validated": validated, "original": validated.original_text,
                    "file_display": edit.file, "edits": [], "validated_edits": [],
                }
            else:
                if edit.operation == "create" or group["edits"][0].operation == "create":
                    raise ValueError(f"Duplicate or conflicting CREATE target: {edit.file}")
                first = group["validated"]
                if (validated.original_bytes != first.original_bytes
                        or validated.safe_target.file_identity != first.safe_target.file_identity):
                    raise RuntimeError(f"File changed while staging its edits: {edit.file}")
                if (edit.operation in NOTEBOOK_OPERATIONS) != (group["edits"][0].operation in NOTEBOOK_OPERATIONS):
                    raise ValueError(f"Cannot mix notebook and text operations: {edit.file}")
            group["edits"].append(edit)
            group["validated_edits"].append(validated)

        # Finish validation and every final diff before any file is approved.
        # A failed later operation on a target can never leave partial changes.
        staged = []
        for group in groups.values():
            original = group["original"]
            creating = group["edits"][0].operation == "create"
            notebook = group["edits"][0].operation in NOTEBOOK_OPERATIONS
            if notebook:
                proposed = self.engine.apply_structured_batch(group["path"], original, group["edits"])
                diff = self.notebook_diff_formatter.generate(
                    original, proposed, group["file_display"], group["edits"]
                )
            else:
                proposed = self._apply_text_batch(original, group["validated_edits"])
                if creating:
                    diff = "".join(difflib.unified_diff(
                        [], proposed.splitlines(keepends=True),
                        fromfile="/dev/null", tofile=f"b/{group['file_display']}",
                    ))
                    if not diff:
                        diff = f"--- /dev/null\n+++ b/{group['file_display']}\n(New empty file)\n"
                else:
                    diff = self.diff_generator.generate(original, proposed, group["file_display"])
            if not diff:
                raise ValueError(f"Edit produced no changes: {group['file_display']}")
            reason = (group["edits"][0].reason if len(group["edits"]) == 1
                      else "\n".join(f"- {e.reason}" for e in group["edits"]))
            if creating:
                reason = f"New file request\n{reason}"
            staged.append({**group, "proposed": proposed, "diff": diff, "reason": reason, "creating": creating})

        results = []
        for group in staged:
            try:
                if not self.approval_function(group["file_display"], group["reason"], group["diff"]):
                    results.append({"file": group["file_display"], "status": "REJECTED"})
                    continue
                self.writer.write_reviewed(group["validated"], group["proposed"], create=group["creating"])
                results.append({"file": group["file_display"], "status": "APPLIED"})
            except Exception as error:
                # Earlier successful files remain reported; this is per-file
                # review/commit, not a cross-file filesystem transaction.
                results.append({"file": group["file_display"], "status": "FAILED", "message": str(error)})
        return results
