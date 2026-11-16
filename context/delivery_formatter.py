"""Presentation of an already-resolved delivery; no file IO or upload decisions."""
from collections import Counter
from pathlib import Path


def display_request(prompt, resolved_references=()):
    """Return the user's request verbatim; file references are part of the request.

    The context inventory is displayed separately. Removing standalone
    references here made reference-only messages appear as "(Selected context)"
    and silently changed mixed requests in both the terminal and provider prompt.
    """
    return prompt


def format_delivery(prompt, plan, *, attached, inline, omitted, records,
                    filenames, archive_members, archive_filename, memory_paths,
                    include_memory=False):
    """One inventory for source and memory; display only original reference names."""
    refs = {}
    aliases = {}
    for ref in plan.references:
        path = ref.path.resolve()
        refs.setdefault(path, ref.raw_reference)
        aliases.setdefault(path, [])
        if ref.raw_reference not in aliases[path]:
            aliases[path].append(ref.raw_reference)
    for path, label in memory_paths.items():
        refs[path] = label
    selected = list(dict.fromkeys([*refs, *attached, *inline, *omitted]))
    labels = {path: refs.get(path, path.name) for path in selected}
    counts = Counter(path.name.casefold() for path in selected)
    sections = []
    if selected or include_memory or plan.excluded_references or plan.is_bulk_reference:
        count = len(selected)
        sections.append(f"ATTACHED CONTEXT — {count} selected file{'s' if count != 1 else ''}")
    if archive_filename and attached:
        archived = [p for p in attached if p in archive_members]
        if archived:
            sections.append(f"ZIP: {archive_filename} ({len(archived)} files + manifest.json)\n"
                            "Read manifest.json and the selected files before answering. Use original workspace "
                            "references for edits, never archive paths. Upload verification does not establish readability. "
                            "If unreadable, begin with RELAYPILOT_ARCHIVE_UNREADABLE: and do not infer contents or propose edits.")
            for heading, group in (("Workspace files", [p for p in archived if p not in memory_paths]),
                                   ("Memory files", [p for p in archived if p in memory_paths])):
                if group:
                    sections.append(f"{heading} ({len(group)}):\n" + "\n".join(
                        f"- {labels[p] if p in memory_paths or counts[p.name.casefold()] > 1 else p.name}"
                        for p in group))
    direct = [p for p in attached if p not in archive_members]
    if direct:
        rows = {False: [], True: []}
        for path in direct:
            name = filenames.get(path, path.name)
            label = labels[path]
            extra = f" → `{name}`" if Path(label).name != name else ""
            if path not in records:
                extra += " (verification evidence unavailable)"
            other_refs = [ref for ref in aliases.get(path, []) if ref != label]
            if other_refs:
                extra += " (aliases: " + ", ".join(other_refs) + ")"
            rows[path in memory_paths].append(f"- `{label}`{extra}")
        sections.append("FILES ATTACHED TO THIS CHAT\nRead these browser attachments before answering; do not access local paths.\n" + "\n".join(
            f"{heading} ({len(rows[is_memory])}):\n" + "\n".join(rows[is_memory])
            for is_memory, heading in ((False, "Workspace files"), (True, "Memory files")) if rows[is_memory]))
    if inline:
        sections.append("FILES INCLUDED INLINE\nRead the complete inline contents supplied in PROJECT FILES:\n" + "\n".join(f"- `{labels[p]}`" for p in inline))
    if omitted:
        sections.append("FILES NOT DELIVERED\nDo not infer their contents:\n" + "\n".join(
            f"- `{labels[p]}`: {records[p].status.value}: {records[p].message or 'no verified delivery'}"
            if p in records else f"- `{labels[p]}`: not delivered" for p in omitted))
    if include_memory and not memory_paths:
        sections.append("No eligible memory files were delivered.")
    if plan.excluded_references:
        sections.append("FILES EXCLUDED BY SELECTION POLICY\n" + "\n".join(
            f"- `{item.reference}`: {item.reason}" for item in plan.excluded_references))
    if plan.is_bulk_reference:
        empty = [key for key, source in plan.source_references.items() if source.is_bulk
                 and not any(ref.source_reference == key for ref in plan.references)]
        sections.append("Bulk references select only the eligible files listed above."
                        + ("\nEmpty eligible-file selection: " + ", ".join(empty) if empty else ""))
    request = display_request(prompt, plan.source_references)
    return "\n\n".join([*sections, request] if request else sections) or prompt
