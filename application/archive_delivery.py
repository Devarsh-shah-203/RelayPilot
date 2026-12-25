"""Map a single transport archive back to the selected context files."""
from __future__ import annotations

from hashlib import sha256
import os
import json
from pathlib import Path, PurePosixPath
import re
import zipfile

from attachments.archive import ArchiveSource
from attachments.eligibility import RootWorkspace
from files.safe_paths import prepare_target, _parent, _leaf
from attachments.integration import UploadDecision
from attachments.models import AttachmentRecord, AttachmentStatus, UploadReport
from attachments.policy import FileKind, bulk_max_bytes, bulk_max_files, classify_file, estimate_tokens


class ArchiveBudgetError(ValueError):
    """A local ZIP request limit failed before any browser upload."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _size_label(size: int) -> str:
    if size < 1024 * 1024:
        return f"{size:,} bytes"
    return f"{size / (1024 * 1024):,.2f} MiB"


def check_archive_budget(plan, labels: dict[Path, str], preview: str, *, pending_cells=False):
    """Check distinct original files plus the exact text sent alongside a successful ZIP."""
    max_files, max_bytes = bulk_max_files(), bulk_max_bytes()
    sizes = {path: path.stat().st_size for path in labels}
    total = sum(sizes.values())
    tokens = estimate_tokens(len(preview))[1]
    if len(sizes) > max_files:
        code = "BULK_COUNT_EXCEEDED"
        reason = f"Selected {len(sizes):,} files. The limit is {max_files:,}."
    elif total > max_bytes:
        code = "BULK_SIZE_EXCEEDED"
        reason = f"Selected files total {_size_label(total)}, above the {_size_label(max_bytes)} source limit."
    elif tokens > plan.token_threshold:
        code = "PROMPT_BUDGET_EXCEEDED"
        reason = f"The ZIP prompt needs about {tokens:,} tokens, above the {plan.token_threshold:,} token limit."
    else:
        return

    lines = [
        reason,
        "No files were uploaded and no request was sent.",
        f"File count      {len(sizes):,} / {max_files:,}  (RELAYPILOT_BULK_MAX_FILES)",
        f"Source bytes    {total:,} / {max_bytes:,}  (RELAYPILOT_BULK_MAX_BYTES)",
        f"Prompt tokens   {tokens:,} / {plan.token_threshold:,} estimated"
        + (" before notebook selection" if pending_cells else "")
        + "  (RELAYPILOT_INLINE_TOKEN_THRESHOLD)",
    ]
    if total > max_bytes:
        lines.append("LARGEST SELECTED FILES")
        for path in sorted(sizes, key=sizes.get, reverse=True)[:5]:
            lines.append(f"- {_size_label(sizes[path])}  {labels[path]}")
    lines.append("SELECTED FILES - NONE DELIVERED")
    lines.extend(f"- {label}: not delivered" for label in labels.values())
    if plan.excluded_references:
        lines.append("EXCLUDED SELECTIONS")
        lines.extend(f"- {item.reference}: {item.reason}" for item in plan.excluded_references)
    raise ArchiveBudgetError(code, "\n".join(lines))


def archive_sources(upload_paths, upload_to_original, plan, memories):
    refs_by_path = {}
    for ref in plan.references:
        refs_by_path.setdefault(ref.path.resolve(), []).append(ref)
    result = []
    for payload in upload_paths:
        payload = Path(payload).resolve()
        original = upload_to_original.get(payload, payload)
        refs = refs_by_path.get(original, ())
        aliases = tuple(dict.fromkeys(
            f"<{label}>" for ref in refs
            for label in (ref.raw_reference, ref.source_reference) if label
        ))
        if original in memories:
            document = memories[original]
            result.append(ArchiveSource(
                path=payload, original_path=original,
                archive_path="memory/" + document.path.name,
                references=aliases + (document.relative_path,),
                memory_path=document.relative_path,
            ))
        else:
            if not refs:
                raise ValueError("Cannot archive a context file without its original workspace reference.")
            workspace_id, relative = refs[0].raw_reference.split("/", 1)
            relative = str(PurePosixPath(relative.replace("\\", "/")))
            result.append(ArchiveSource(
                path=payload, original_path=original,
                archive_path=f"workspaces/{int(workspace_id)}/{relative}",
                references=aliases, workspace_id=int(workspace_id), relative_path=relative,
            ))
    return result


def archive_inline_payloads(archive, prepared_text, *, max_characters):
    """Offer recovery only when the complete archive has a safe text equivalent.

    Read immutable staged bytes, never a newly changed source. Rich media or a
    notebook without an approved text representation disables this fallback.
    """
    payloads = {}
    total = 0
    with zipfile.ZipFile(archive.path) as handle:
        for source in archive.sources:
            payload = Path(source.path).resolve()
            text = prepared_text.get(payload)
            if text is None:
                if classify_file(source.original_path) != FileKind.TEXT:
                    return {}, None
                info = handle.getinfo(source.archive_path)
                if info.file_size > max_characters * 4:
                    return {}, None
                try:
                    text = handle.read(source.archive_path).decode("utf-8-sig")
                except UnicodeError:
                    return {}, None
            total += len(text) + len(source.archive_path) + 250
            if total > max_characters:
                return {}, None
            payloads[payload] = text
    # JSON carries exact content and source labels without fence/tag collisions.
    bundled = json.dumps([
        {"file": source.archive_path, "references": list(source.references),
         "content": payloads[Path(source.path).resolve()]}
        for source in archive.sources
    ], ensure_ascii=False)
    return (payloads, bundled) if len(bundled) <= max_characters else ({}, None)


def expand_archive_decision(decision, archive):
    """Expand archive evidence atomically; one failed ZIP means all members failed."""
    transport_path = archive.path.resolve()
    payloads = [Path(source.path).resolve() for source in archive.sources]
    records = [
        record for record in (decision.report.records if decision.report else ())
        if record.path.resolve() == transport_path
    ]
    verified = len(records) == 1 and records[0].status == AttachmentStatus.ATTACHED
    attached = transport_path in {Path(p).resolve() for p in decision.attached_paths}
    inlined = transport_path in {Path(p).resolve() for p in decision.inline_paths}
    if attached and not verified:
        return UploadDecision(False, omitted_paths=payloads, reason="ZIP attachment verification evidence is missing.")
    expanded = None
    if records:
        record = records[0]
        expanded = UploadReport(decision.report.provider_name, [
            AttachmentRecord(
                path=payload, status=record.status, attempts=record.attempts,
                message=f"Archive {archive.path.name}: {record.message or record.status.value}",
                verification_method="archive:" + (record.verification_method or ""),
            ) for payload in payloads
        ])
    return UploadDecision(
        proceed=decision.proceed,
        attached_paths=payloads if attached and verified else [],
        omitted_paths=[] if attached and verified or inlined else payloads,
        report=expanded, reason=decision.reason,
        inline_paths=payloads if inlined else [],
    )


def reports_unreadable_archive(response):
    """Recognize explicit first-person failures, without claiming positive readability."""
    # The prompt requests a stable marker. Also cover obvious natural-language
    # refusals; an unrecognized response leaves readability unverified.
    if re.search(r"(?m)^\s*RELAYPILOT_ARCHIVE_UNREADABLE\s*(?::|$)", response):
        return True
    return bool(re.search(
        r"\b(?:I|we)\s+(?:(?:am|are)\s+)?(?:cannot|can't|can\u2019t|unable to|could not|couldn't)\s+"
        r"(?:directly\s+)?(?:open|read|extract|access|inspect|unzip)\b"
        r"[^.\n]{0,120}\b(?:zip|archive)\b",
        response, re.IGNORECASE,
    ))


def source_fingerprint(path):
    """Hash a source with a pinned regular-file handle and bounded memory."""
    path = Path(path).absolute()
    target = prepare_target(RootWorkspace(path.parent), "1/" + path.name)
    digest = sha256()
    with _parent(target) as parent:
        descriptor = _leaf(target, parent)
        with os.fdopen(descriptor, "rb") as source:
            before = os.fstat(source.fileno())
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
            after = os.fstat(source.fileno())
            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                raise ValueError(f"Source changed during fingerprinting: {path.name}")
    return digest.hexdigest()
