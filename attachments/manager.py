"""Coordinate provider-independent validation, attachment upload and safe retry."""

from __future__ import annotations

from pathlib import Path
from typing import Sequence

from .models import AttachmentRecord, AttachmentStatus, UploadReport
from .policy import bulk_max_bytes, bulk_max_files, classify_file, exclusion_reason, FileKind
from .provider import AttachmentProvider



def request_upload_limit_reason(paths: Sequence[str | Path]) -> str:
    """Check the complete local request budget without claiming provider quota."""
    normalized = list(dict.fromkeys(Path(path).expanduser().resolve() for path in paths))
    issues: list[str] = []
    maximum_files, maximum_bytes = bulk_max_files(), bulk_max_bytes()
    if len(normalized) > maximum_files:
        issues.append(
            f"request file count {len(normalized)} exceeds "
            f"RELAYPILOT_BULK_MAX_FILES={maximum_files}"
        )
    try:
        total_bytes = sum(path.stat().st_size for path in normalized)
    except OSError as error:
        return (
            "Local request preflight could not inspect every selected file "
            f"({type(error).__name__}). No selected files were staged."
        )
    if total_bytes > maximum_bytes:
        issues.append(
            f"request total size {total_bytes} bytes exceeds "
            f"RELAYPILOT_BULK_MAX_BYTES={maximum_bytes}"
        )
    if not issues:
        return ""
    return (
        "Local request preflight: " + "; ".join(issues)
        + ". No selected files were staged. These are configured RelayPilot "
        "request limits; provider account availability has not been determined."
    )


class AttachmentManager:
    """Orchestrate uploads without knowing provider-specific browser details.

    No upload failures are retried without permission, including confirmed
    failures. UNKNOWN statuses require extra care because a file may be staged.
    Known account/session quota warnings are checked before any file selection.
    """

    def __init__(self, provider: AttachmentProvider, *, max_retries: int = 1) -> None:
        if max_retries < 0:
            raise ValueError("max_retries cannot be negative")
        self.provider = provider
        self.max_retries = min(max_retries, 1)

    def upload(
        self,
        paths: Sequence[str | Path],
        *,
        retry_failed: bool = False,
        preflight: bool = True,
    ) -> UploadReport:
        records: dict[Path, AttachmentRecord] = {}
        normalized: list[Path] = []
        valid_paths: list[Path] = []
        seen: set[Path] = set()

        for raw_path in paths:
            path = Path(raw_path).expanduser().resolve()
            if path in seen:
                continue
            seen.add(path)
            normalized.append(path)
            record = AttachmentRecord(path=path)
            records[path] = record

            if not path.exists() or not path.is_file():
                record.status = AttachmentStatus.FAILED
                record.message = "File does not exist or is not a regular file."
                continue

            # Explicit notebook references may be offered to the provider as
            # attachments. EditValidator still enforces cell-aware notebook edits.
            kind = classify_file(path)

            # Explicit .ipynb selections are prepared by NotebookPreparationService.
            # The generic exclusion text predates that adapter; do not classify
            # an explicitly selected notebook as UNSUPPORTED solely for its type.
            reason = exclusion_reason(path)
            if kind == FileKind.NOTEBOOK and reason == "notebook files use the existing cell-aware context workflow":
                reason = None
            if reason:
                record.status = (
                    AttachmentStatus.BLOCKED
                    if any(token in reason.casefold() for token in (
                        "excluded", "secret", "credential", "environment", "private-key",
                    ))
                    else AttachmentStatus.UNSUPPORTED
                )
                record.message = reason
                continue

            if kind == FileKind.UNKNOWN:
                record.status = AttachmentStatus.UNSUPPORTED
                record.message = "File type is not supported by the default attachment policy."
                continue

            valid_paths.append(path)

        if not valid_paths:
            return UploadReport(self.provider.name, list(records.values()))

        # Check the deduplicated, complete upload set before staging any file.
        # UNSUPPORTED is local request policy, never evidence of account quota.
        # Recovery can still offer complete text under the shared inline budget.
        local_limit = request_upload_limit_reason(valid_paths)
        if local_limit:
            for path in valid_paths:
                records[path].status = AttachmentStatus.UNSUPPORTED
                records[path].message = local_limit
                records[path].verification_method = "local_request_preflight"
            return UploadReport(self.provider.name, list(records.values()))

        # Providers can only preflight limits that are explicitly visible in the
        # active UI. An invisible account quota cannot be reliably queried through
        # browser automation, so a clear preflight is not proof of available quota.
        if preflight:
            checker = getattr(self.provider, "preflight_upload_limit", None)
            if callable(checker):
                try:
                    warning = checker(valid_paths)
                except Exception:
                    # A failed preflight probe must not falsely claim quota or block
                    # the upload. Normal verification remains mandatory afterwards.
                    warning = None
                if warning:
                    message = f"Preflight detected a provider upload quota warning: {str(warning).strip()}"
                    for path in valid_paths:
                        records[path].status = AttachmentStatus.LIMIT_EXCEEDED
                        records[path].message = message
                    return UploadReport(self.provider.name, list(records.values()))

        self._run_provider_upload(valid_paths, records)

        retry_paths = [
            path for path in valid_paths
            if retry_failed
            and records[path].status == AttachmentStatus.FAILED
            and records[path].attempts < 1 + self.max_retries
        ]
        if retry_paths and self.max_retries:
            self._run_provider_upload(retry_paths, records, is_retry=True)

        # Omitted/pending provider records are ambiguous, never successes.
        for path in valid_paths:
            if records[path].status in {AttachmentStatus.PENDING, AttachmentStatus.UPLOADING}:
                records[path].status = AttachmentStatus.UNKNOWN
                records[path].message = "Provider did not return a final per-file status."

        return UploadReport(self.provider.name, list(records.values()))

    def _run_provider_upload(
        self,
        paths: list[Path],
        records: dict[Path, AttachmentRecord],
        *,
        is_retry: bool = False,
    ) -> None:
        requested = set(paths)
        result_map: dict[Path, tuple[AttachmentStatus, str, str]] = {}
        conflicting: set[Path] = set()
        result_error: str | None = None
        try:
            # Iterate inside the guard too: adapters can yield a confirmed result
            # before a later browser failure. Keep that file's actual outcome.
            results = self.provider.upload_files(paths)
            for item in results:
                if not isinstance(item, AttachmentRecord):
                    result_error = "Provider returned a malformed attachment record."
                    continue
                try:
                    result_path = Path(item.path).expanduser().resolve()
                except (TypeError, ValueError, OSError):
                    result_error = "Provider returned an invalid attachment path."
                    continue
                if result_path not in requested:
                    # A result for another file is never evidence for this batch.
                    continue
                if result_path in result_map or result_path in conflicting:
                    conflicting.add(result_path)
                    result_map.pop(result_path, None)
                    continue
                if (not isinstance(item.status, AttachmentStatus)
                        or not isinstance(item.message, str)
                        or not isinstance(item.verification_method, str)):
                    conflicting.add(result_path)
                    result_error = "Provider returned invalid attachment status/evidence fields."
                    continue
                # Copy fields as each result arrives: an adapter must not change
                # an earlier receipt by reusing its mutable record object.
                result_map[result_path] = (
                    item.status,
                    item.message,
                    item.verification_method,
                )
        except Exception as error:
            result_error = (
                "Provider could not return all upload results; remaining file states are uncertain "
                f"({type(error).__name__})."
            )

        for path in paths:
            current = records[path]
            current.attempts += 1
            result = result_map.get(path)
            if path in conflicting:
                current.status = AttachmentStatus.UNKNOWN
                current.message = "Provider returned duplicate or invalid results for this file; upload status is uncertain."
                current.verification_method = "invalid_provider_result"
                continue
            if result is None:
                current.status = AttachmentStatus.UNKNOWN
                current.message = result_error or "Provider did not report this file; upload status is uncertain."
                current.verification_method = "incomplete_provider_result"
                continue
            current.status, current.message, current.verification_method = result
            if is_retry and current.status == AttachmentStatus.FAILED:
                current.message = f"Retry failed: {current.message}".strip()
