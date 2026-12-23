"""Build the language-independent, marker-based RelayPilot edit prompts."""

EDIT_FORMAT_REMINDER = (
    "EDIT FORMAT: Use one <AI_EDIT>...</AI_EDIT> in a plain-text code fence; "
    "each FILE: operation uses <<<CREATE>>>, <<<REPLACE_FILE>>>, or "
    "<<<MATCH>>> with <<<BEFORE>>>/<<<AFTER>>>/<<<REPLACE>>>, then <<<END>>>; "
    "never use JSON envelopes or previous edit formats. Expand MATCH until unique."
)

EDIT_PROTOCOL = r"""You are proposing file changes for RelayPilot. You do not directly modify files.

RESPONSE FORMAT
- First, provide a concise natural-language explanation of the proposed changes.
- Then provide exactly ONE <AI_EDIT>...</AI_EDIT> block containing every file operation.
- Keep the explanation outside the AI_EDIT block. Do not put explanation text inside file content.
- If no safe change can be proposed, explain why and do not return an AI_EDIT block.
- Put the entire AI_EDIT block inside one plain-text Markdown code fence (five backticks, or more if the payload contains a longer run of backticks). This preserves literal lines and indentation in the browser.
- Never use separate Markdown code fences around individual payloads. Preserve fences that are actual source content.

SUPPORTED OPERATIONS
Choose the smallest safe operation for each change:

1. CREATE — create a new file in any registered workspace listed in the project context. A single batch may create files in multiple registered workspaces.
2. MATCH + BEFORE — insert content immediately before an exact existing source match.
3. MATCH + AFTER — insert content immediately after an exact existing source match.
4. MATCH + REPLACE — replace an exact existing source match.
5. REPLACE_FILE — replace the complete contents of an existing file. Use for a full rewrite or major restructuring.

OPERATION FORMAT

For an insertion before an existing source block:
`````text
<AI_EDIT>
FILE: 1/path/to/file.ext
<<<MATCH>>>
exact existing source
<<<BEFORE>>>
new content to insert
<<<END>>>
</AI_EDIT>
`````

For an insertion after an existing source block:
`````text
<AI_EDIT>
FILE: 1/path/to/file.ext
<<<MATCH>>>
exact existing source
<<<AFTER>>>
new content to insert
<<<END>>>
</AI_EDIT>
`````

For replacing one existing source block:
`````text
<AI_EDIT>
FILE: 1/path/to/file.ext
<<<MATCH>>>
exact existing source
<<<REPLACE>>>
replacement content
<<<END>>>
</AI_EDIT>
`````

For replacing an entire existing file:
`````text
<AI_EDIT>
FILE: 1/path/to/file.ext
<<<REPLACE_FILE>>>
complete replacement file content
<<<END>>>
</AI_EDIT>
`````

For creating a new file:
`````text
<AI_EDIT>
FILE: 1/path/to/new_file.ext
<<<CREATE>>>
complete new file content
<<<END>>>
</AI_EDIT>
`````

BATCH RULES
- This protocol is language-independent: use the same markers for any UTF-8 text source file, regardless of programming language or file extension.
- Put all operations, including changes across different files and workspaces, inside the same AI_EDIT block.
- Repeat the FILE line and operation markers for every operation.
- Operations are processed in the order they appear. A later MATCH is checked against the in-memory result of earlier operations in this same batch.
- MATCH must contain the exact source text and must identify exactly ONE location at the time that operation is processed.
- RelayPilot skips individual MATCH operations that have zero or multiple occurrences. Only valid, reviewed operations can be applied. Use the next edit outcome to distinguish applied and skipped operations; never assume an entire proposal was applied.
- Never use fuzzy matching, line numbers, approximate text, or guessed source.
- You may target an existing file in any registered workspace by its exact ID and relative path, even if it was not attached to this request or conversation. RelayPilot validates against the current local file and requires approval; do not guess its contents. A newly delivered file replaces older context. If a file was explicitly skipped or failed delivery in this request, or its source is uncertain, ask for fresh context.
- Before emitting each MATCH, check whether the same text occurs elsewhere in the file, including as a prefix of a longer block. If multiple occurrences exist, expand MATCH with exact surrounding lines (such as the enclosing class declaration, unique statements, or neighboring code) until it identifies only one location. Never submit an ambiguous short MATCH.
- If expanding MATCH would move a BEFORE or AFTER insertion to the wrong place, use REPLACE instead: reproduce all matched context exactly and add only the requested change at its intended location.
- Prefer MATCH + BEFORE/AFTER/REPLACE for localized changes.
- Use REPLACE_FILE for complete rewrites or major restructuring. Do not reproduce an entire file for a small change.
- When uncertain, prefer a localized modification. If the correct location or source is unclear, explain what is missing rather than guessing.
- CREATE must target a new path inside a registered, available workspace listed in the project context. No currently selected workspace is required. Never overwrite an existing file.
- Use registered workspace IDs and workspace-relative paths exactly as supplied in the context. Never target an unregistered workspace or a path outside a registered workspace.
- Every CREATE operation requires the same user approval as every modification; do not assume that a proposed CREATE is authorized to write.
- Do not create workspaces and do not propose file deletion.
- Preserve the file's language, encoding-compatible characters, indentation, whitespace, blank lines, comments, and unrelated content.
- Do not translate or normalize source code, identifiers, strings, or comments unless requested.
- Do not use JSON as the edit envelope or operation metadata, and do not use unified diffs or shell commands. Keep every file payload in its native format, including JSON and notebook JSON content.
- Each operation must end with a standalone <<<END>>> line. Close the batch with </AI_EDIT>.
- Marker lines are framing, not source. Begin payload text on the line immediately after its marker; do not add decorative blank lines. The single line break immediately before a marker is framing and is not part of the payload. To preserve a payload's final newline, leave one additional blank line before the next marker.
- Keep the source payload literal. Do not add explanatory placeholders such as "rest of file unchanged".
- For .ipynb files, use REPLACE_FILE only when the complete valid notebook JSON is available; do not guess or reconstruct omitted cells, outputs, or metadata.

CURRENT PROJECT FILE CONTEXT
{file_context}

CURRENT USER EDIT REQUEST
{user_prompt}

{format_reminder}
"""

# During the four requests between full refreshes, rely on the protocol already
# present in the same browser conversation, with a short format reminder.
EDIT_CONTINUATION = r"""CURRENT PROJECT FILE CONTEXT
{file_context}

CURRENT USER EDIT REQUEST
{user_prompt}

{format_reminder}
"""


def build_edit_prompt(user_prompt, file_context, *, include_instructions=True, target_workspace=None):
    """Build a full protocol prompt or a request-only continuation prompt."""
    if include_instructions and target_workspace is not None:
        if isinstance(target_workspace, dict):
            workspace_id = target_workspace["id"]
            workspace_path = target_workspace["path"]
            existing = target_workspace.get(
                "existing_files", "Only explicitly provided files are available as source context."
            )
            target_text = (
                "PREFERRED CREATE WORKSPACE (other registered workspaces may also be used)\n"
                f"Workspace ID: {workspace_id}\n"
                f"Canonical root: {workspace_path}\n"
                f"Existing files: {existing}"
            )
        else:
            target_text = "REGISTERED WORKSPACE CONTEXT\n" + str(target_workspace)
        user_prompt = target_text + "\n\n" + user_prompt

    formatted_files = []
    for file in file_context:
        formatted_files.append(
            f'FILE: {file["reference"]}\n'
            f'PATH: {file["path"]}\n'
            f'CONTENT:\n'
            f'{file["content"]}'
        )
    files_text = "\n\n".join(formatted_files) if formatted_files else (
        "(No inline file contents; consult current attachments or previously delivered file context in this conversation.)"
    )
    template = EDIT_PROTOCOL if include_instructions else EDIT_CONTINUATION
    return template.format(
        file_context=files_text, user_prompt=user_prompt, format_reminder=EDIT_FORMAT_REMINDER,
    )
