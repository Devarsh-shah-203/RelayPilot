"""Parse the provider-neutral RelayPilot edit protocol."""

from __future__ import annotations

import re
from dataclasses import dataclass


EDIT_BLOCK_PATTERN = re.compile(
    r"<AI_EDIT\s*>(.*?)</AI_EDIT\s*>", re.DOTALL | re.IGNORECASE
)
EDIT_PATTERN = re.compile(
    r"<EDIT\s*>(.*?)</EDIT\s*>", re.DOTALL | re.IGNORECASE
)
FENCED_EDIT_BLOCK_PATTERN = re.compile(
    r"(?:^[ \t]*Plain[ \t]+text[ \t]*\r?\n(?:[ \t]*\r?\n)*)?"
    r"^[ \t]*(?P<fence>`{3,}|~{3,})[^\r\n]*\r?\n"
    r"[ \t]*<AI_EDIT\s*>.*?</AI_EDIT\s*>[ \t]*\r?\n"
    r"[ \t]*(?P=fence)[ \t]*\r?$",
    re.DOTALL | re.IGNORECASE | re.MULTILINE,
)
INLINE_WRAPPED_EDIT_BLOCK_PATTERN = re.compile(
    r"(?:^[ \t]*Plain[ \t]+text[ \t]*\r?\n(?:[ \t]*\r?\n)*)?"
    r"^[ \t]*(?P<ticks>`+)[ \t]*<AI_EDIT\s*>.*?</AI_EDIT\s*>"
    r"[ \t]*(?P=ticks)[ \t]*\r?$",
    re.DOTALL | re.IGNORECASE | re.MULTILINE,
)

ALLOWED_OPERATIONS = {
    "create",
    "modify",
    "replace_file",
    "replace",
    "insert_before",
    "insert_after",
    "insert_start",
    "insert_end",
    # Structured Jupyter notebook operations. These are handled by the same
    # validator/workflow, using a document-format adapter.
    "edit_cell",
    "insert_cell",
}

NOTEBOOK_OPERATIONS = {"edit_cell", "insert_cell"}


@dataclass(frozen=True)
class FileEdit:
    operation: str
    file: str
    match: str
    content: str
    reason: str = "Proposed changes"
    cell_index: int | None = None
    cell_type: str | None = None
    position: str | None = None


class EditParser:
    """Parse proposed edits while keeping Markdown fences out of file data."""

    def parse(self, response: str) -> list[FileEdit]:
        if not isinstance(response, str):
            raise TypeError("Response must be a string.")

        if len(response) > 16 * 1024 * 1024:
            raise ValueError("Edit response exceeds the 16 MiB protocol limit.")
        if "\x00" in response:
            raise ValueError("Edit response must not contain NUL characters.")
        opening = re.search(r"<AI_EDIT\s*>", response, re.IGNORECASE)
        if opening is not None and response[opening.end():].lstrip().startswith(("{", "[")):
            raise ValueError(
                "JSON edit envelopes are not supported. Return one <AI_EDIT> block "
                "using FILE: and <<<CREATE>>>, <<<MATCH>>> with BEFORE/AFTER/REPLACE, "
                "or <<<REPLACE_FILE>>>, followed by <<<END>>>."
            )

        ai_edit_match = EDIT_BLOCK_PATTERN.search(response)
        if not ai_edit_match:
            raise ValueError("No <AI_EDIT> block found.")

        # Reject malformed or multiple outer blocks rather than silently
        # applying only the first proposal.
        remainder = response[:ai_edit_match.start()] + response[ai_edit_match.end():]
        if EDIT_BLOCK_PATTERN.search(remainder):
            raise ValueError("Multiple <AI_EDIT> blocks are not allowed.")

        if (len(re.findall(r"<AI_EDIT\s*>", response, re.IGNORECASE)) != 1
                or len(re.findall(r"</AI_EDIT\s*>", response, re.IGNORECASE)) != 1):
            raise ValueError("The response must contain exactly one complete <AI_EDIT> block.")

        raw_block = ai_edit_match.group(1)
        if re.search(
            r"(?im)^[ \t]*<<<(?:MATCH|BEFORE|AFTER|REPLACE|REPLACE_FILE|CREATE|END)>>>[ \t]*\r?$",
            raw_block,
        ):
            return self._parse_marker_block(raw_block)

        if re.match(r"\s*FILE\s*:", raw_block, re.IGNORECASE):
            raise ValueError(
                "Edit markers are not on separate lines. The edit block lost its "
                "line breaks or is malformed; no source was changed."
            )

        # Backward compatibility for proposals generated with the previous
        # tag-based contract (including existing notebook cell operations).
        # The active prompt uses marker-based V2; JSON envelopes are rejected.
        edit_blocks = EDIT_PATTERN.findall(raw_block)
        if not edit_blocks:
            raise ValueError("No supported FILE/marker operations found inside <AI_EDIT>.")

        open_count = len(re.findall(r"<EDIT\s*>", raw_block, re.IGNORECASE))
        close_count = len(re.findall(r"</EDIT\s*>", raw_block, re.IGNORECASE))
        if open_count != close_count or open_count != len(edit_blocks):
            raise ValueError("Malformed <EDIT> tags in AI_EDIT block.")

        parsed_edits: list[FileEdit] = []
        for index, block in enumerate(edit_blocks):
            # Header metadata must come before MATCH. Read fields only from the
            # header so source code containing text like "cell_index: 3" cannot
            # accidentally become protocol metadata.
            header = re.split(r"<MATCH\s*>", block, maxsplit=1, flags=re.IGNORECASE)[0]
            operation = self._extract_field(header, "operation", index).strip().lower()
            file = self._extract_field(header, "file", index).strip()
            cell_index_raw = self._extract_optional_field(header, "cell_index", index)
            cell_type_raw = self._extract_optional_field(header, "cell_type", index)
            position_raw = self._extract_optional_field(header, "position", index)

            cell_index = None
            if cell_index_raw is not None:
                if not re.fullmatch(r"\d+", cell_index_raw.strip()):
                    raise ValueError(f"Edit {index}: cell_index must be a zero-based non-negative integer.")
                cell_index = int(cell_index_raw.strip())

            cell_type = cell_type_raw.strip().lower() if cell_type_raw is not None else None
            position = position_raw.strip().lower() if position_raw is not None else None

            match_text = self._extract_section(block, "MATCH", index)
            raw_content = self._extract_section(block, "CONTENT", index)
            content = self._unwrap_optional_code_fence(raw_content, index)
            reason = self._extract_section(block, "REASON", index).strip()

            if operation not in ALLOWED_OPERATIONS:
                raise ValueError(f"Edit {index}: unsupported operation '{operation}'.")
            if not file:
                raise ValueError(f"Edit {index}: invalid file.")
            if not reason:
                raise ValueError(f"Edit {index}: reason must not be empty.")

            self._validate_operation_metadata(
                index=index,
                operation=operation,
                cell_index=cell_index,
                cell_type=cell_type,
                position=position,
            )

            parsed_edits.append(
                FileEdit(
                    operation=operation,
                    file=file,
                    match=match_text,
                    content=content,
                    reason=reason,
                    cell_index=cell_index,
                    cell_type=cell_type,
                    position=position,
                )
            )

        return parsed_edits



    @staticmethod
    def contains_edit_block(response: str) -> bool:
        """Return whether the response appears to contain an edit envelope."""
        return bool(re.search(r"<AI_EDIT\s*>", response or "", re.IGNORECASE))

    @staticmethod
    def extract_explanation(response: str) -> str:
        """Preserve natural-language text while excluding every edit envelope.

        If no block was returned, the complete response is ordinary assistant
        text. If a block is incomplete, only text before its opening marker is
        considered safe explanatory text. Multiple blocks are removed here but
        remain a parser error; their contents are never rendered as prose.
        """
        if not isinstance(response, str):
            return ""
        if not re.search(r"<AI_EDIT\s*>", response, re.IGNORECASE):
            return response.strip()

        # The outer code fence is presentation only. Remove it with the edit
        # block, but keep other code fences in the natural-language response.
        explanation = FENCED_EDIT_BLOCK_PATTERN.sub("", response)
        # Older/generic browser renderers may serialize a whole edit widget
        # as inline code. Remove only that paired transport wrapper, optionally
        # including its adjacent language label, not arbitrary prose/backticks.
        explanation = INLINE_WRAPPED_EDIT_BLOCK_PATTERN.sub("", explanation)
        explanation = EDIT_BLOCK_PATTERN.sub("", explanation)
        incomplete = re.search(r"<AI_EDIT\s*>", explanation, re.IGNORECASE)
        if incomplete is not None:
            explanation = explanation[:incomplete.start()]
        explanation = re.sub(r"(?:\r?\n){3,}", "\n\n", explanation)
        return explanation.strip()

    def _parse_marker_block(self, raw_block: str) -> list[FileEdit]:
        """Parse the language-neutral FILE/MATCH/operation marker grammar.

        Markers are recognized only when they occupy a complete line. Payload
        text is otherwise copied verbatim. Delimiter collisions inside payloads
        are a separately deferred protocol problem.
        """
        lines = raw_block.splitlines(keepends=True)
        edits: list[FileEdit] = []
        index = 0

        def line_value(position: int) -> str:
            return lines[position].rstrip("\r\n").strip()

        def marker(position: int) -> str | None:
            value = line_value(position).upper()
            if value.startswith("<<<") and value.endswith(">>>"):
                return value
            return None

        def skip_blank(position: int) -> int:
            while position < len(lines) and not line_value(position):
                position += 1
            return position

        def collect(position: int, stop_markers: set[str]) -> tuple[str, int, str | None]:
            start = position
            while position < len(lines):
                current_marker = marker(position)
                if current_marker in stop_markers:
                    return "".join(lines[start:position]), position, current_marker
                position += 1
            return "".join(lines[start:position]), position, None

        while True:
            index = skip_blank(index)
            if index >= len(lines):
                break
            header = line_value(index)
            file_match = re.fullmatch(r"FILE\s*:\s*(.*?)\s*", header, re.IGNORECASE)
            if file_match is None or not file_match.group(1):
                raise ValueError(
                    f"Edit {len(edits)}: expected a FILE: workspaceId/relative/path header."
                )
            file_name = file_match.group(1).strip()
            index += 1
            index = skip_blank(index)
            if index >= len(lines):
                raise ValueError(f"Edit {len(edits)} ({file_name}): missing operation marker.")

            operation_marker = marker(index)
            if operation_marker == "<<<MATCH>>>":
                index += 1
                match_text, index, boundary = collect(
                    index, {"<<<BEFORE>>>", "<<<AFTER>>>", "<<<REPLACE>>>", "<<<END>>>"}
                )
                match_text = self._remove_marker_separator_newline(match_text)
                if boundary not in {"<<<BEFORE>>>", "<<<AFTER>>>", "<<<REPLACE>>>"}:
                    raise ValueError(
                        f"Edit {len(edits)} ({file_name}): MATCH must be followed by BEFORE, AFTER, or REPLACE."
                    )
                index += 1
                content, index, ending = collect(index, {"<<<END>>>"})
                content = self._remove_marker_separator_newline(content)
                if ending != "<<<END>>>":
                    raise ValueError(f"Edit {len(edits)} ({file_name}): missing <<<END>>>.")
                operation = {
                    "<<<BEFORE>>>": "insert_before",
                    "<<<AFTER>>>": "insert_after",
                    "<<<REPLACE>>>": "replace",
                }[boundary]
                if not match_text:
                    raise ValueError(f"Edit {len(edits)} ({file_name}): MATCH cannot be empty.")
                reason = "Proposed localized change"
            elif operation_marker in {"<<<CREATE>>>", "<<<REPLACE_FILE>>>"}:
                index += 1
                content, index, ending = collect(index, {"<<<END>>>"})
                content = self._remove_marker_separator_newline(content)
                if ending != "<<<END>>>":
                    raise ValueError(f"Edit {len(edits)} ({file_name}): missing <<<END>>>.")
                operation = "create" if operation_marker == "<<<CREATE>>>" else "replace_file"
                match_text = ""
                reason = "New file request" if operation == "create" else "Complete file replacement"
            else:
                raise ValueError(
                    f"Edit {len(edits)} ({file_name}): unsupported or missing operation marker."
                )

            edits.append(FileEdit(
                operation=operation,
                file=file_name,
                match=match_text,
                content=content,
                reason=reason,
            ))
            if len(edits) > 1000:
                raise ValueError("An AI_EDIT block cannot contain more than 1000 operations.")
            index += 1  # consume <<<END>>>

        if not edits:
            raise ValueError("The <AI_EDIT> block contains no file operations.")
        return edits

    @staticmethod
    def _remove_marker_separator_newline(value: str) -> str:
        """Remove the single line break used to separate payload from a marker."""
        if value.endswith("\r\n"):
            return value[:-2]
        if value.endswith(("\n", "\r")):
            return value[:-1]
        return value

    @staticmethod
    def _extract_field(block: str, field_name: str, index: int) -> str:
        values = EditParser._extract_field_values(block, field_name)
        if not values:
            raise ValueError(f"Edit {index}: missing '{field_name}'.")
        if len(values) > 1:
            raise ValueError(f"Edit {index}: duplicate '{field_name}' field.")
        return values[0]

    @staticmethod
    def _extract_optional_field(block: str, field_name: str, index: int) -> str | None:
        values = EditParser._extract_field_values(block, field_name)
        if len(values) > 1:
            raise ValueError(f"Edit {index}: duplicate '{field_name}' field.")
        return values[0] if values else None

    @staticmethod
    def _extract_field_values(block: str, field_name: str) -> list[str]:
        pattern = re.compile(
            rf"^\s*{re.escape(field_name)}\s*:\s*(.*?)\s*$",
            re.MULTILINE | re.IGNORECASE,
        )
        return [match.group(1) for match in pattern.finditer(block)]

    @staticmethod
    def _validate_operation_metadata(
        *, index: int, operation: str, cell_index: int | None,
        cell_type: str | None, position: str | None,
    ) -> None:
        if operation == "edit_cell":
            if cell_index is None:
                raise ValueError(f"Edit {index}: edit_cell requires cell_index.")
            if cell_type is not None or position is not None:
                raise ValueError(f"Edit {index}: edit_cell does not accept cell_type or position.")
            return

        if operation == "insert_cell":
            if cell_type not in {"code", "markdown"}:
                raise ValueError(f"Edit {index}: insert_cell requires cell_type: code or markdown.")
            if position not in {"before", "after", "start", "end"}:
                raise ValueError(f"Edit {index}: insert_cell requires position: before, after, start, or end.")
            if position in {"before", "after"} and cell_index is None:
                raise ValueError(f"Edit {index}: position '{position}' requires cell_index.")
            if position in {"start", "end"} and cell_index is not None:
                raise ValueError(f"Edit {index}: position '{position}' must not specify cell_index.")
            return

        if cell_index is not None or cell_type is not None or position is not None:
            raise ValueError(f"Edit {index}: notebook fields are only valid for edit_cell or insert_cell.")

    @classmethod
    def _extract_section(cls, block: str, section_name: str, index: int) -> str:
        pattern = re.compile(
            rf"<{re.escape(section_name)}\s*>(.*?)</{re.escape(section_name)}\s*>",
            re.DOTALL | re.IGNORECASE,
        )
        # Legacy sections cannot safely contain their own delimiters. Reject
        # ambiguity instead of accepting the first regex match and truncating.
        opening_count = len(re.findall(rf"<{re.escape(section_name)}\s*>", block, re.IGNORECASE))
        closing_count = len(re.findall(rf"</{re.escape(section_name)}\s*>", block, re.IGNORECASE))
        if opening_count != 1 or closing_count != 1:
            raise ValueError(
                f"Edit {index}: ambiguous legacy <{section_name}> delimiter; use the current FILE/marker edit protocol."
            )
        matches = list(pattern.finditer(block))
        if len(matches) != 1:
            raise ValueError(f"Edit {index}: expected exactly one <{section_name}> section.")
        return cls._remove_tag_separator_newlines(matches[0].group(1))

    @staticmethod
    def _remove_tag_separator_newlines(value: str) -> str:
        if value.startswith("\r\n"):
            value = value[2:]
        elif value.startswith(("\n", "\r")):
            value = value[1:]

        if value.endswith("\r\n"):
            value = value[:-2]
        elif value.endswith(("\n", "\r")):
            value = value[:-1]
        return value

    @staticmethod
    def _unwrap_optional_code_fence(content: str, index: int) -> str:
        """Strip one complete outer fence of any length; reject half-fences.

        Supporting four-backtick outer fences permits a Markdown notebook cell
        to contain an ordinary triple-backtick code fence without confusing the
        content fence with the code fence inside the cell.
        """
        if not content:
            return content
        # Rendered browser Markdown often inserts an empty paragraph before or
        # after the fenced CONTENT block. Ignore only those *outside* separator
        # lines when a fence is present; preserve ordinary unfenced content and
        # all whitespace inside the fence. An incomplete fence still fails.
        candidate = content.strip("\r\n")
        if re.match(r"^[ \t]*`{3,}", candidate):
            lines = candidate.splitlines(keepends=True)
        else:
            lines = content.splitlines(keepends=True)
        if not lines:
            return content

        first = lines[0].rstrip("\r\n")
        last = lines[-1].rstrip("\r\n")
        opening_match = re.fullmatch(r"[ \t]*(`{3,})([^\r\n]*)", first)
        closing_any = re.fullmatch(r"[ \t]*`{3,}[ \t]*", last) is not None

        if opening_match:
            fence = opening_match.group(1)
            expected_close = re.fullmatch(re.escape(fence) + r"[ \t]*", last) is not None
            if len(lines) < 2 or not expected_close:
                raise ValueError(
                    f"Edit {index}: CONTENT must use one complete outer fence with a matching closing fence; refusing the edit."
                )
            body = "".join(lines[1:-1])
            # One line ending belongs to the fence layout (the closing fence
            # must start on its own line). Any additional final line ending is
            # intentional content and remains in the payload.
            if body.endswith("\r\n"):
                body = body[:-2]
            elif body.endswith(("\n", "\r")):
                body = body[:-1]
            return body

        if closing_any:
            raise ValueError(f"Edit {index}: CONTENT has a closing fence without an opening fence.")
        return content
