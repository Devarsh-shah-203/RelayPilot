"""Scrollable conversation region and empty-state welcome panel."""

from __future__ import annotations

from textual.app import ComposeResult
from textual.containers import VerticalScroll, Vertical
from textual.css.query import NoMatches
from textual.widgets import Static

from terminal.widgets.message import ConversationMessage
from terminal.widgets.edit_review import InlineEditReview
from terminal.widgets.context_review import ContextReview
from terminal.widgets.error_review import ErrorReview


class ConversationView(VerticalScroll):
    """Persistent scrollable history; only the active message is updated."""

    def __init__(self, *, id: str = "conversation") -> None:
        super().__init__(id=id)

    def compose(self) -> ComposeResult:
        with Vertical(id="welcome-panel"):
            yield Static("RELAYPILOT", id="welcome-title", markup=False)
            yield Static(
                "A focused terminal for your AI workflows.",
                id="welcome-subtitle",
                markup=False,
            )
            yield Static(
                "Enter sends  ·  Shift+Enter / Alt+N adds a new line  ·  Alt+P commands",
                id="welcome-hint",
                markup=False,
            )

    async def _remove_welcome(self) -> None:
        try:
            welcome = self.query_one("#welcome-panel", Vertical)
        except NoMatches:
            return
        await welcome.remove()

    async def add_diagnostic(
        self, title: str, text: str, *, request_id: str | None = None,
        code: str = "", severity: str = "error",
    ) -> ErrorReview:
        """Keep a failure in history even if the request never started streaming."""
        await self._remove_welcome()
        # Archive and memory failures can arrive as both a notice and a review.
        last = self.children[-1] if self.children else None
        if (request_id and isinstance(last, ErrorReview)
                and last.message_id == request_id and last.raw_content == text
                and last.code == code):
            return last
        review = ErrorReview(title, text, request_id=request_id, code=code, severity=severity)
        await self.mount(review)
        self.scroll_end(animate=False)
        return review

    async def add_message(
        self,
        role: str,
        content: str = "",
        *,
        message_id: str | None = None,
    ) -> ConversationMessage:
        await self._remove_welcome()

        message = ConversationMessage(role, content, message_id=message_id)
        await self.mount(message)
        self.scroll_end(animate=False)
        return message

    async def add_edit_explanation(self, text: str) -> ConversationMessage:
        """Display the model's prose separately from the structured diffs."""
        message = ConversationMessage(
            "assistant", text, display_label="AI EXPLANATION"
        )
        await self.mount(message)
        await message.finalize_markdown()
        self.scroll_end(animate=False)
        return message

    async def add_edit_review(
        self, approval_id: str, file_name: str, reason: str, diff: str
    ) -> InlineEditReview:
        """Append a proposed edit after the prompt; preserve earlier reviews."""
        review = InlineEditReview(approval_id, file_name, reason, diff)
        await self.mount(review)
        self.scroll_end(animate=False)
        return review

    async def add_context_review(self, event) -> ContextReview:
        review = ContextReview(event)
        await self.mount(review)
        self.scroll_end(animate=False)
        return review
