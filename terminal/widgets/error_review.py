"""Persistent, bounded diagnostics for the terminal conversation."""

from __future__ import annotations

from textual.app import ComposeResult
from textual.containers import VerticalScroll
from textual.widgets import Collapsible, Static

from terminal.widgets.message import ConversationMessage


# These headings are emitted by the attachment planner. Unknown formats
# stay intact in one scrollable pane, including multiline provider errors.
_INVENTORIES = {
    "LARGEST SELECTED FILES": "Largest files",
    "SELECTED FILES - NONE DELIVERED": "Undelivered files",
    "EXCLUDED SELECTIONS": "Excluded entries",
    "Excluded from selection:": "Excluded entries",
}


def _sections(text: str):
    heading = None
    lines = []
    for line in text.splitlines():
        if line in _INVENTORIES:
            if lines:
                yield heading, "\n".join(lines)
            heading = _INVENTORIES[line]
            lines = []
        else:
            lines.append(line)
    if lines or heading:
        yield heading, "\n".join(lines)


class ErrorReview(ConversationMessage):
    """Render a short summary and keep the complete diagnostic as plain text."""

    DEFAULT_CSS = """
    ErrorReview {
        height: auto; width: 100%; margin: 0 0 1 0; padding: 0 1;
        background: #18191d; border-left: thick #c77570;
    }
    ErrorReview .diagnostic-title { color: #f09a91; text-style: bold; }
    ErrorReview.warning { border-left: thick #c39961; }
    ErrorReview.warning .diagnostic-title { color: #e6bd83; }
    ErrorReview.information { border-left: thick #76889b; }
    ErrorReview.information .diagnostic-title { color: #b7c9db; }
    ErrorReview .diagnostic-summary { height: auto; max-height: 3; color: #e0e2e4; }
    ErrorReview Collapsible { padding: 0; background: transparent; border: none; }
    ErrorReview CollapsibleTitle { padding: 0; color: #aebdce; }
    ErrorReview CollapsibleTitle:hover, ErrorReview CollapsibleTitle:focus {
        background: #303c43; color: #eef2f3;
    }
    ErrorReview Contents { padding: 0 0 0 2; }
    ErrorReview .diagnostic-scroll {
        height: auto; max-height: 30vh; background: #121519;
        scrollbar-size-vertical: 1; scrollbar-color: #636f7e;
    }
    ErrorReview .diagnostic-text { height: auto; padding: 0 1; color: #c5ccd5; }
    """

    def __init__(
        self, title: str, text: str, *, request_id: str | None = None,
        code: str = "", severity: str = "error",
    ) -> None:
        super().__init__("system", text, message_id=request_id, display_label=title)
        self.add_class(severity)
        self.code = code

    def compose(self) -> ComposeResult:
        text = self.raw_content.strip() or self.code or "No details available."
        first_line = text.partition("\n")[0].strip()
        summary = first_line
        if len(summary) > 120:
            sentence, separator, _ = first_line.partition(". ")
            if separator and len(sentence) < 120:
                summary = sentence + "."
            else:
                prefix = first_line[:119]
                summary = (prefix.rpartition(" ")[0] or prefix).rstrip() + "…"
        yield Static(self.display_label, classes="diagnostic-title", markup=False)
        yield Static(summary, classes="diagnostic-summary", markup=False)
        with Collapsible(title="Details", collapsed=True):
            if self.code:
                yield Static(f"Error code  {self.code}", markup=False)
            for heading, body in _sections(text):
                pane = VerticalScroll(
                    Static(body, classes="diagnostic-text", markup=False),
                    classes="diagnostic-scroll",
                )
                if heading:
                    count = sum(line.startswith("- ") for line in body.splitlines())
                    label = f"{heading} ({count})" if count else heading
                    yield Collapsible(pane, title=label, collapsed=True)
                else:
                    yield pane
