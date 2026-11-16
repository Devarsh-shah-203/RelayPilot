"""Build provider-neutral, structured edit prompts for RelayPilot."""

EDIT_PROTOCOL = r"""You are in RelayPilot EDIT MODE. Propose changes only; do not claim to have changed files directly.

Return exactly one <AI_EDIT> block whose body is a JSON object with exactly "version": 2 and "edits": [operations]. Use valid JSON strings for all source text. JSON framing safely preserves HTML/XML tags, literal protocol delimiters and Markdown code fences. Never put legacy <EDIT>/<MATCH>/<CONTENT> sections inside the JSON object.

CRITICAL OUTPUT ENVELOPE FOR BROWSER CHAT: Wrap the ENTIRE <AI_EDIT> block inside one five-backtick text code fence (opening line: five backticks followed by text; closing line: five backticks alone). Use JSON escapes for newlines and quotes inside strings. That outer fence protects literal tags and indentation from browser Markdown rendering; it is presentation only. Return no explanation outside the fenced block.

Every operation has exactly these required string fields: operation, file, match, content, reason. Optional notebook metadata fields are cell_index (non-negative integer), cell_type and position. Do not include unknown fields. Source content is the exact decoded JSON string: do not add a presentation fence inside content. Preserve actual fences that belong to a Markdown file or cell.

Approved file actions are CREATE and MODIFY. Existing replace/insert and notebook operations below are MODIFY actions.
- create: new file only; empty match and complete new content. Requires the explicitly selected destination workspace. Never infer a destination from input references. Never overwrite an existing file, create a workspace, or delete a file.
- modify: replace a whole existing ordinary text file; match must contain its complete current content.
- replace: replace exactly one occurrence of match.
- insert_before / insert_after: insert content adjacent to exactly one occurrence of match. Include the intended indentation in content.
- insert_start / insert_end: insert content at the beginning/end; match must be empty.

For multiple edits to one ordinary file, every match refers to the SAME ORIGINAL snapshot, never a preceding operation's result. The edits must be non-overlapping; combine overlapping changes into one operation. Do not combine create or whole-file modify with other operations on the same file. RelayPilot presents one final diff per file for approval.

TEXT-FILE EXAMPLE:
`````text
<AI_EDIT>
{{"version":2,"edits":[{{"operation":"insert_end","file":"1/test.py","match":"","content":"def hello():\n    print(\"hello\")\n","reason":"Add the requested function."}}]}}
</AI_EDIT>
`````

HTML AND LITERAL DELIMITER EXAMPLE:
`````text
<AI_EDIT>
{{"version":2,"edits":[{{"operation":"create","file":"1/page.html","match":"","content":"<content>Hello</content>\n<!-- </CONTENT> and <AI_EDIT> are literal source -->\n","reason":"Create the requested page."}}]}}
</AI_EDIT>
`````

For Jupyter notebook files (.ipynb), use ONLY edit_cell and insert_cell, never raw JSON text edits:
- edit_cell requires cell_index and match containing the target cell's complete current source. An empty match is valid only for an empty existing cell. Omit cell_type and position.
- insert_cell requires cell_type "code" or "markdown", position "before", "after", "start" or "end", and an empty match. Include cell_index only for before/after.
- Cell indices are zero-based into the ORIGINAL notebook. These indices stay unchanged across the batch.
- Preserve metadata, outputs, execution counts, existing cell types and unrelated cells. New code cells start with empty outputs and execution_count=null.
- CRITICAL: use separate Markdown cells for headings/prose/lists/interpretation and code cells for executable Python statements. Never substitute a Markdown cell containing fenced Python for a code cell when that Python is intended to run.
- A fenced code example belongs inside Markdown only when the user wants it displayed rather than executed, or when preserving existing content.
- List same-position insertions in final notebook order: the first operation is the first inserted cell.
- For a multi-part section, use a Markdown objective, Markdown/code cell pairs, then interpretation/caveats as appropriate.
- If a needed source cell was not supplied, ask for it instead of guessing.

NOTEBOOK EXAMPLE:
`````text
<AI_EDIT>
{{"version":2,"edits":[
{{"operation":"edit_cell","file":"1/EDA.ipynb","cell_index":3,"match":"total = price * quantity","content":"total = price * quantity * discount","reason":"Apply the discount."}},
{{"operation":"insert_cell","file":"1/EDA.ipynb","cell_type":"markdown","position":"after","cell_index":3,"match":"","content":"## Discount calculation\nThe preceding cell applies the discount.","reason":"Explain the calculation."}}
]}}
</AI_EDIT>
`````

General rules:
- MODIFY targets must be provided workspace-relative file references; CREATE must use the explicitly selected destination workspace ID followed by the new relative path.
- MATCH semantics use exact current text; do not guess source, line numbers or notebook indices.
- Do not return unified diffs, filesystem commands or general DELETE operations.
- Make only requested changes. reason briefly explains each proposal.
- All edits belong in the same JSON array and AI_EDIT block.
- Legacy tag-based proposals remain accepted only when unambiguous; use JSON for all new responses.

ATTACHMENT RULE: Read attached workspace files before producing edits. Use exact workspace-relative references from the delivery manifest, including sources delivered inside a ZIP. Do not use temporary archive/member paths as edit targets. Upload success alone does not prove the archive is readable. If an attachment cannot be read, ask for missing source; never invent match text or cell indices.

CURRENT PROJECT FILE CONTEXT:
{file_context}

CURRENT USER EDIT REQUEST:
{user_prompt}
"""

EDIT_CONTINUATION = r"""Continue the RelayPilot edit contract using exactly one <AI_EDIT> block containing JSON {{"version":2,"edits":[...]}}. Enclose the COMPLETE block inside one five-backtick text Markdown fence. Every operation requires string fields operation, file, match, content, reason. JSON content is exact source; do not add presentation code fences inside it. Escape quotes and newlines correctly; literal HTML/protocol tags are allowed inside JSON strings.

Use create with empty match and complete content only inside the explicitly selected destination workspace. Never infer that destination from input references, overwrite an existing CREATE target, create workspaces, or delete files. modify requires the complete original file as match. replace/insert_before/insert_after need an exact unique match; insert_start/insert_end need empty match. All operations on one file use the same original snapshot and non-overlapping spans. Do not combine create/modify with another operation on that file.

For .ipynb use edit_cell or insert_cell only; never edit notebook JSON as raw text. Original zero-based indices remain stable throughout the batch. edit_cell requires cell_index and match equal to the entire original source, with no cell_type or position. insert_cell requires cell_type=code|markdown, position=before|after|start|end, empty match, and cell_index only for before/after. Preserve unrelated cells, outputs, execution counts and metadata. New code cells have empty outputs and execution_count=null.

CRITICAL NOTEBOOK CELL-TYPE RULE: put headings/prose/lists/interpretation in Markdown cells and executable Python statements in code cells, using separate insert_cell operations. Never substitute a Markdown cell containing fenced Python for a code cell when that Python is intended to run. A fenced code example belongs inside Markdown only when displayed rather than executed. List same-position insertions in final notebook order.

ATTACHMENT RULE: Read attached files or the archive manifest and sources. Use original workspace-relative references, never temporary archive paths. Ask rather than guess if any attachment cannot be read. Return no text outside the envelope; every reason must explain the proposed change.

CURRENT PROJECT FILE CONTEXT:
{file_context}

CURRENT USER EDIT REQUEST:
{user_prompt}
"""


def build_edit_prompt(user_prompt, file_context, *, include_instructions=True, target_workspace=None):
    """Build the first full edit prompt or a compact continuation prompt."""
    if target_workspace is not None:
        if isinstance(target_workspace, dict):
            workspace_id = target_workspace["id"]
            workspace_path = target_workspace["path"]
            existing = target_workspace.get("existing_files", "Only explicitly provided files are available as source context.")
            target_text = f"SELECTED CREATE DESTINATION\nWorkspace ID: {workspace_id}\nCanonical root: {workspace_path}\nExisting files: {existing}"
        else:
            target_text = str(target_workspace)
        user_prompt = target_text + "\n\n" + user_prompt
    formatted_files = []
    for file in file_context:
        formatted_files.append(
            f'FILE: {file["reference"]}\n'
            f'PATH: {file["path"]}\n'
            f'CONTENT:\n'
            f'{file["content"]}'
        )
    files_text = "\n\n".join(formatted_files) if formatted_files else "(No inline file contents; consult the attached-file manifest in the user request, if present.)"
    template = EDIT_PROTOCOL if include_instructions else EDIT_CONTINUATION
    return template.format(file_context=files_text, user_prompt=user_prompt)
