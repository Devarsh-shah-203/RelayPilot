"""Stage, review and apply complete language-independent edit batches."""

from collections import OrderedDict
import difflib

from files.edit_parser import EditParser, NOTEBOOK_OPERATIONS
from files.edit_validator import EditValidator, MatchResolutionError
from files.edit_engine import EditEngine
from files.diff_generator import DiffGenerator
from files.notebook_diff import NotebookDiffFormatter
from files.structured_edit import StructuredEditAdapter
from files.writer import FileWriter


class EditWorkflow:
    """Validate sequential in-memory edits and require approval for the whole batch."""

    def __init__(self, workspace_manager, approval_function, target_workspace_id=None):
        self.parser = EditParser()
        self.structured_edit_adapter = StructuredEditAdapter()
        self.validator = EditValidator(
            workspace_manager,
            structured_edit_adapter=self.structured_edit_adapter,
        )
        self.engine = EditEngine(self.structured_edit_adapter)
        self.diff_generator = DiffGenerator()
        self.notebook_diff_formatter = NotebookDiffFormatter()
        self.writer = FileWriter()
        self.workspace_manager = workspace_manager
        self.approval_function = approval_function
        self.target_workspace_id = target_workspace_id
        self.applied_sources = {}

    def _stage_groups(self, edits):
        self.validator.target_workspace_id = self.target_workspace_id
        groups = OrderedDict()
        skipped = OrderedDict()

        def record_skip(key, number, edit, error):
            skipped.setdefault(key, []).append({
                "number": number,
                "file": edit.file,
                "operation": edit.operation,
                "anchor": " ".join(edit.match.splitlines()[:2])[:160],
                "message": str(error),
            })

        for number, edit in enumerate(edits, 1):
            if edit.operation not in NOTEBOOK_OPERATIONS and edit.operation not in {
                "create", "modify", "replace_file", "replace",
                "insert_before", "insert_after", "insert_start", "insert_end",
            }:
                raise ValueError(f"Unsupported edit operation: {edit.operation}")

            if edit.operation in NOTEBOOK_OPERATIONS:
                validated = self.validator.validate(edit)
                key = validated.path.resolve()
                group = groups.get(key)
                if group is None:
                    original = validated.original_text
                    group = groups[key] = {
                        "path": key,
                        "validated": validated,
                        "original": original,
                        "working": original,
                        "file_display": edit.file,
                        "edits": [],
                        "creating": False,
                        "notebook": True,
                    }
                elif not group["notebook"]:
                    raise ValueError(f"Cannot mix notebook and text operations: {edit.file}")
                else:
                    first = group["validated"]
                    if (
                        validated.original_bytes != first.original_bytes
                        or validated.safe_target.file_identity != first.safe_target.file_identity
                    ):
                        raise RuntimeError(f"File changed while staging its notebook edits: {edit.file}")
                group["edits"].append(edit)
                continue

            group = None
            # Resolve aliases through their canonical target path, so a file
            # referenced through overlapping registered workspaces is reviewed once.
            if edit.operation == "create":
                validated = self.validator.validate(edit)
                key = validated.path.resolve()
                group = groups.get(key)
                if group is not None:
                    raise ValueError(f"Duplicate or conflicting CREATE target: {edit.file}")
                original = ""
                group = groups[key] = {
                    "path": key,
                    "validated": validated,
                    "original": original,
                    "working": original,
                    "file_display": edit.file,
                    "edits": [],
                    "creating": True,
                    "notebook": False,
                }
                current_validated = validated
            else:
                # Locate an existing staged group without validating MATCH
                # against disk: later MATCH text is intentionally allowed to
                # refer to content introduced by an earlier in-memory edit.
                from files.safe_paths import prepare_target
                try:
                    candidate_target = prepare_target(
                        self.workspace_manager,
                        edit.file,
                        selected_workspace_id=self.target_workspace_id,
                        creating=False,
                    )
                    candidate_is_created = False
                except FileNotFoundError:
                    candidate_target = prepare_target(
                        self.workspace_manager,
                        edit.file,
                        selected_workspace_id=self.target_workspace_id,
                        creating=True,
                    )
                    candidate_is_created = True
                key = candidate_target.path.resolve()
                group = groups.get(key)
                if group is None:
                    if candidate_is_created:
                        raise FileNotFoundError(f"Edit target does not exist: {edit.file}")
                    try:
                        validated = self.validator.validate(edit)
                    except MatchResolutionError as error:
                        record_skip(key, number, edit, error)
                        continue
                    original = validated.original_text
                    group = groups[key] = {
                        "path": key,
                        "validated": validated,
                        "original": original,
                        "working": original,
                        "file_display": edit.file,
                        "edits": [],
                        "creating": False,
                        "notebook": False,
                    }
                    current_validated = validated
                else:
                    if group["notebook"]:
                        raise ValueError(f"Cannot mix notebook and text operations: {edit.file}")
                    if candidate_is_created != group["creating"]:
                        raise RuntimeError(f"File state changed while staging operations: {edit.file}")
                    if group["creating"]:
                        raise ValueError("CREATE must be the only operation for a new file.")
                    if edit.operation == "modify" or any(
                        previous.operation == "modify" for previous in group["edits"]
                    ):
                        raise ValueError("CREATE or whole-file MODIFY cannot be combined with another edit of the same file.")
                    if edit.operation in {"insert_start", "insert_end"} and any(
                        previous.operation == edit.operation for previous in group["edits"]
                    ):
                        raise ValueError(f"Overlapping {edit.operation} operations require one combined change.")
                    # Revalidate against the current in-memory result. The
                    # original disk snapshot remains pinned for the final write.
                    try:
                        current_validated = self.validator.validate_against_content(
                            edit,
                            safe_target=group["validated"].safe_target,
                            original_bytes=group["validated"].original_bytes,
                            current_content=group["working"],
                            created=group["creating"],
                        )
                    except MatchResolutionError as error:
                        record_skip(key, number, edit, error)
                        continue

            group["edits"].append(edit)
            group["working"] = self.engine.apply(current_validated, group["working"])

        return groups, skipped

    def _build_staged_reviews(self, groups, skipped, source_notices=None):
        staged = []
        for group in groups.values():
            if group["notebook"]:
                proposed = self.engine.apply_structured_batch(
                    group["path"], group["original"], group["edits"]
                )
                diff = self.notebook_diff_formatter.generate(
                    group["original"], proposed, group["file_display"], group["edits"]
                )
            else:
                proposed = group["working"]
                if group["creating"]:
                    diff = "".join(difflib.unified_diff(
                        [], proposed.splitlines(keepends=True),
                        fromfile="/dev/null", tofile=f"b/{group['file_display']}",
                    ))
                    if not diff:
                        diff = f"--- /dev/null\n+++ b/{group['file_display']}\n(New empty file)\n"
                else:
                    diff = self.diff_generator.generate(
                        group["original"], proposed, group["file_display"]
                    )
            if not diff:
                raise ValueError(f"Edit produced no changes: {group['file_display']}")

            reasons = [
                edit.reason.strip()
                for edit in group["edits"]
                if edit.reason and edit.reason.strip() not in {
                    "Proposed changes", "Proposed localized change", "Complete file replacement"
                }
            ]
            reason = "\n".join(f"- {item}" for item in reasons) if reasons else "Proposed changes"
            if group["creating"]:
                reason = f"New file request\n{reason}"
            notice = (source_notices or {}).get(group["path"])
            if notice:
                if any(edit.operation == "replace_file" for edit in group["edits"]):
                    notice += " REPLACE_FILE replaces the entire file without a MATCH anchor."
                reason += "\n" + notice
            if skipped.get(group["path"]):
                reason += (
                    f"\n{len(group['edits'])} valid operation(s); "
                    f"{len(skipped[group['path']])} skipped due to unresolved MATCH. "
                    "Only the valid changes appear in this diff."
                )
            staged.append({**group, "proposed": proposed, "diff": diff, "reason": reason})
        if not staged:
            raise ValueError("The model returned no edit operations.")
        return staged

    def _preflight_batch(self, staged):
        """Check every original snapshot and CREATE destination before writing any file."""
        from files.safe_paths import prepare_target, safe_read_bytes

        for group in staged:
            validated = group["validated"]
            target = validated.safe_target
            if target is None:
                raise ValueError("A safe workspace target is required for every proposed file.")
            if group["creating"]:
                fresh = prepare_target(
                    self.workspace_manager,
                    group["file_display"],
                    selected_workspace_id=self.target_workspace_id,
                    creating=True,
                )
                if (
                    fresh.root_identity != target.root_identity
                    or fresh.parent_identities != target.parent_identities
                    or fresh.path.resolve() != target.path.resolve()
                ):
                    raise RuntimeError(
                        f"The CREATE destination changed after review began: {group['file_display']}"
                    )
            else:
                current = safe_read_bytes(target)
                if current != validated.original_bytes:
                    raise RuntimeError(
                        f"File changed after its diff was reviewed: {group['file_display']}. "
                        "The complete batch was not written."
                    )

    def _rollback_written(self, attempted):
        """Restore only files that still contain the exact bytes written by this batch."""
        from files.safe_paths import safe_read_bytes, safe_remove_created_file, safe_write_bytes

        failures = []
        for group in reversed(attempted):
            validated = group["validated"]
            target = validated.safe_target
            expected_written = self.writer.reviewed_bytes(
                validated, group["proposed"], create=group["creating"]
            )
            try:
                if group["creating"]:
                    try:
                        current = safe_read_bytes(target)
                    except FileNotFoundError:
                        continue
                    if current == expected_written:
                        safe_remove_created_file(target, expected_bytes=expected_written)
                    else:
                        raise RuntimeError("Created file no longer matches the batch output.")
                else:
                    current = safe_read_bytes(target)
                    if current == validated.original_bytes:
                        continue
                    if current != expected_written:
                        raise RuntimeError("File no longer matches the batch output.")
                    safe_write_bytes(
                        target,
                        validated.original_bytes,
                        expected_bytes=expected_written,
                        create=False,
                    )
            except Exception as error:
                failures.append(f"{group['file_display']}: {error}")
        return failures

    def run(self, response, *, expected_sources=None, source_notices=None):
        from hashlib import sha256

        self.applied_sources = {}
        edits = self.parser.parse(response)
        if not edits:
            raise ValueError("The model returned no edits.")

        groups, skipped = self._stage_groups(edits)
        # Recheck cached source against the exact snapshot used for staging,
        # closing the gap between the service's precheck and review.
        for path, snapshot in (expected_sources or {}).items():
            group = groups.get(path)
            if group is None and path in skipped:
                # No operation for this file will be written, but still verify
                # its source snapshot to preserve the batch freshness guard.
                from files.safe_paths import prepare_target, safe_read_bytes
                target = prepare_target(self.workspace_manager, snapshot.reference)
                if not snapshot.matches(target, safe_read_bytes(target)):
                    raise ValueError(f"Source changed before review: {snapshot.reference}. Reattach the file.")
                continue
            if group is None or not snapshot.matches(
                group["validated"].safe_target, group["validated"].original_bytes
            ):
                raise ValueError(f"Source changed before review: {snapshot.reference}. Reattach the file.")
        def outcomes(items):
            by_path = {group["path"]: item for group, item in zip(staged, items)}
            for path, operations in skipped.items():
                item = by_path.get(path)
                if item is None:
                    item = {"file": operations[0]["file"], "status": "SKIPPED"}
                    items.append(item)
                item["skipped_operations"] = operations
                item["applied_operations"] = (
                    len(groups[path]["edits"]) if item["status"] == "APPLIED" else 0
                )
            return items

        staged = self._build_staged_reviews(groups, skipped, source_notices) if groups else []
        if not staged:
            return outcomes([])

        # Collect every file decision before writing anything. Rejecting one
        # file rejects the complete batch, including files approved earlier.
        decisions = []
        for group in staged:
            approved = bool(self.approval_function(
                group["file_display"], group["reason"], group["diff"]
            ))
            decisions.append(approved)

        if not all(decisions):
            return outcomes([
                {
                    "file": group["file_display"],
                    "status": "REJECTED",
                    "message": "The edit batch was rejected; no files were changed.",
                }
                for group in staged
            ])

        # All files have been approved. Verify every snapshot before the first
        # write, then roll back earlier writes if a later write fails.
        try:
            self._preflight_batch(staged)
        except Exception as error:
            return outcomes([
                {
                    "file": group["file_display"],
                    "status": "FAILED",
                    "message": f"The complete batch was not written. {error}",
                }
                for group in staged
            ])
        attempted = []
        try:
            for group in staged:
                attempted.append(group)
                self.writer.write_reviewed(
                    group["validated"],
                    group["proposed"],
                    create=group["creating"],
                )
        except Exception as error:
            rollback_failures = self._rollback_written(attempted)
            if rollback_failures:
                detail = "Batch write failed and rollback was incomplete: " + "; ".join(rollback_failures)
            else:
                detail = "Batch write failed; all changes from this batch were rolled back."
            return outcomes([
                {
                    "file": group["file_display"],
                    "status": "FAILED",
                    "message": f"{detail} Cause: {error}",
                }
                for group in staged
            ])

        # Record the exact reviewed bytes, not whatever happens to be on
        # disk later. The service verifies this digest before caching it.
        self.applied_sources = {
            group["file_display"]: sha256(self.writer.reviewed_bytes(
                group["validated"], group["proposed"], create=group["creating"]
            )).hexdigest()
            for group in staged
        }
        return outcomes([
            {"file": group["file_display"], "status": "APPLIED"}
            for group in staged
        ])
