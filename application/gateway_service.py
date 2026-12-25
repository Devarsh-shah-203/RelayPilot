"""Application services for RelayPilot's browser-backed terminal client.

All instances are created and used by GatewayRuntime on its owning runtime
thread. This module deliberately has no Textual or Playwright imports.
"""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass
from difflib import unified_diff
from hashlib import sha256
import logging
import re
from tempfile import TemporaryDirectory
from pathlib import Path
from urllib.parse import urlsplit
from threading import Event
from typing import Callable

from attachments.integration import (
    build_delivery_prompt,
    build_inline_context,
    inline_fallback_base_characters,
    plan_referenced_files,
    upload_and_confirm,
)
from context.builder import ContextBuilder
from context.conversation_files import ConversationFiles, capture_snapshot
from context.session import MemoryContextSession
from files.context import FileContextBuilder
from files.edit_prompt import build_edit_prompt
from files.edit_workflow import EditWorkflow
from files.structured_context import StructuredContextBuilder
from files.notebook_delivery import NotebookPreparationService, NotebookSelectionCancelled
from attachments.models import AttachmentRecord, UploadReport
from attachments.manager import request_upload_limit_reason
from attachments.eligibility import EligibilityPolicy, initialize_pilotignore
from attachments.archive import ARCHIVE_NAME_FORMAT, stage_archive, cleanup_abandoned_archives
from application.archive_delivery import (
    archive_sources, archive_inline_payloads, expand_archive_decision, check_archive_budget,
    reports_unreadable_archive, source_fingerprint,
)
from attachments.policy import FileKind, estimate_tokens, inline_token_threshold
from memory.prompts import build_save_prompt
from memory.saver import MemorySaver
from memory.registry import MemoryRegistry
from browser.provider_identity import provider_name_from_url
from application.command_registry import render_command_help
from workspace.manager import WorkspaceManager
from application.contracts import ContextDeliveryChanged

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ServiceResult:
    """Result of a local command or a browser-backed request."""

    state: str | None = None
    response: str = ""
    submitted: bool = False
    message: str = ""


class GatewayService:
    """Preserve the original gateway workflows behind a UI-independent facade."""

    def __init__(
        self,
        chat,
        *,
        emit_event: Callable[[object], None],
        request_user_input: Callable[[str], str],
        request_edit_approval: Callable[[str, str, str], bool],
        project_dir: str | Path | None = None,
    ) -> None:
        self.chat = chat
        self.emit_event = emit_event
        self.request_user_input = request_user_input
        self.request_edit_approval = request_edit_approval

        # Memory and RelayPilot metadata live inside the installed clone so a
        # shipped copy remains self-contained regardless of its parent folder.
        self.project_root = Path(project_dir).resolve() if project_dir is not None else Path(__file__).resolve().parents[1]
        self.memory_registry = MemoryRegistry(self.project_root)
        self.workspace = WorkspaceManager(gateway_dir=self.project_root)
        initialize_pilotignore(self.project_root)
        cleanup_abandoned_archives(
            self.project_root,
            warn=lambda message: self._notice(message, title="Archive cleanup", severity="warning"),
        )
        self.context_builder = ContextBuilder(project_dir=self.project_root)
        # Notebook cell selection is interactive. Route its prompt and summary
        # through the runtime/UI bridge instead of calling input()/print() while
        # Textual owns the terminal.
        self._notebook_output_lines: list[str] = []
        structured_context = StructuredContextBuilder(
            input_fn=self._request_notebook_selection,
            output_fn=self._capture_notebook_output,
        )
        self.file_context_builder = FileContextBuilder(
            self.workspace,
            structured_context_builder=structured_context,
        )
        self.memory_session = MemoryContextSession(self.project_root)
        self.memory_saver = MemorySaver(registry=self.memory_registry)
        for warning in self.memory_registry.recover_removals():
            self._notice(warning, title="Memory", severity="warning")
        self.target_workspace_id: int | None = None
        self.edit_workflow = EditWorkflow(
            workspace_manager=self.workspace,
            approval_function=self.request_edit_approval,
        )
        self.edit_mode = False
        self.edit_protocol_sent = False  # Compatibility/status flag; cadence uses the request counter.
        self.edit_request_count = 0
        self._edit_context_fingerprint = self._current_edit_context_identity()
        self._conversation_file_cache = ConversationFiles()
        self._publish_memory_status()
        self._publish_workspace_status()

    def replace_chat(self, chat) -> None:
        """Attach a browser chat and refresh edit instructions if its context changed."""
        previous = getattr(self, "_edit_context_fingerprint", None)
        self.chat = chat
        current = self._current_edit_context_identity()
        self._conversation_files().sync(current)
        if chat is None or current is None:
            if previous is not None or getattr(self, "edit_request_count", 0):
                self._reset_edit_prompt_state()
            self._edit_context_fingerprint = None
            return
        if previous is None:
            # A reconnect after losing the page context starts a fresh prompt
            # window even when the browser happens to reopen the same URL.
            if getattr(self, "edit_request_count", 0):
                self._reset_edit_prompt_state()
        elif current != previous:
            self._reset_edit_prompt_state()
        self._edit_context_fingerprint = current

    def _current_edit_context_identity(self):
        """Best-effort provider/conversation/model identity for prompt refreshes."""
        chat = getattr(self, "chat", None)
        page = getattr(chat, "page", None)
        try:
            url = getattr(page, "url", "") if page is not None else ""
        except Exception:
            return None
        if not url:
            return None

        provider = provider_name_from_url(url)
        path = urlsplit(url).path or "/"
        conversation = path.rstrip("/") or "/"
        for pattern in (r"/c/([^/]+)", r"/chat/([^/]+)", r"/app/([^/]+)"):
            match = re.search(pattern, path, re.IGNORECASE)
            if match:
                conversation = match.group(1)
                break

        try:
            model = str(
                getattr(chat, "selected_model", None)
                or getattr(chat, "model_name", None)
                or ""
            ).strip()
        except Exception:
            model = ""
        if not model and page is not None:
            try:
                model = page.evaluate(r"""() => {
                    const nodes = Array.from(document.querySelectorAll('button, [role="button"]'));
                    const node = nodes.find(el => {
                        const testId = el.getAttribute('data-testid') || '';
                        const label = el.getAttribute('aria-label') || '';
                        const title = el.getAttribute('title') || '';
                        return /model/i.test(testId) || /model/i.test(label) || /model/i.test(title);
                    });
                    return node ? (node.innerText || node.getAttribute('aria-label') || node.title || '')
                        .replace(/\s+/g, ' ').trim() : '';
                }""") or ""
            except Exception:
                model = ""
        return provider, conversation, str(model).strip()

    def _reset_edit_prompt_state(self) -> None:
        self.edit_request_count = 0
        self.edit_protocol_sent = False

    def _conversation_files(self):
        cache = getattr(self, "_conversation_file_cache", None)
        if cache is None:
            cache = self._conversation_file_cache = ConversationFiles()
        return cache

    def _sync_edit_context_identity(self) -> None:
        current = self._current_edit_context_identity()
        if current is None:
            return
        previous = getattr(self, "_edit_context_fingerprint", None)
        if previous is not None and current != previous:
            self._reset_edit_prompt_state()
        self._edit_context_fingerprint = current

    def _should_send_full_edit_protocol(self) -> bool:
        """Send on request 1, then every fifth request thereafter (6, 11, ...)."""
        count = max(0, int(getattr(self, "edit_request_count", 0)))
        return count == 0 or count % 5 == 0

    def _capture_notebook_output(self, *values: object) -> None:
        """Capture notebook context instructions for the next UI input dialog."""
        line = " ".join(str(value) for value in values)
        if "NOTEBOOK CONTEXT SELECTION" in line:
            # A new explicit notebook reference starts a fresh selection summary.
            self._notebook_output_lines.clear()
        self._notebook_output_lines.append(line)

    def _request_notebook_selection(self, prompt: str) -> str:
        """Show notebook cell map and selection prompt in a Textual modal."""
        details = "\n".join(self._notebook_output_lines).strip()
        full_prompt = f"{details}\n\n{prompt}" if details else prompt
        return self.request_user_input(full_prompt)

    def _notice(self, message: str, *, title: str = "RelayPilot", severity: str = "information") -> None:
        from application.contracts import AppNotice

        if message:
            self.emit_event(AppNotice(title=title, message=message, severity=severity))

    def _publish_memory_status(self) -> None:
        from application.contracts import MemoryStatusChanged

        status = self.memory_session.get_status()
        self.emit_event(
            MemoryStatusChanged(mode=status["mode"], snapshot=status["snapshot"])
        )

    def _publish_workspace_status(self) -> None:
        from application.contracts import WorkspaceStatusChanged

        directories = tuple(
            f"[{entry['id']}] {Path(entry['path']).name}"
            for entry in self.workspace.get_status()
        )
        self.emit_event(WorkspaceStatusChanged(directories=directories))

    def submit_prompt(
        self,
        request_id: str,
        prompt: str,
        *,
        cancel_event: Event,
        on_state: Callable[[str, str | None], None],
        on_response_start: Callable[[], None],
        on_response_change: Callable[[object], None],
    ) -> ServiceResult:
        return self._run_prompt(
            request_id,
            prompt,
            cancel_event=cancel_event,
            on_state=on_state,
            on_response_start=on_response_start,
            on_response_change=on_response_change,
        )

    def execute_command(
        self,
        command_text: str,
        request_id: str,
        *,
        cancel_event: Event,
        on_state: Callable[[str, str | None], None],
        on_response_start: Callable[[], None],
        on_response_change: Callable[[object], None],
    ) -> ServiceResult:
        """Route local commands and explicit one-shot model requests."""
        prompt = command_text.strip()
        if prompt and prompt.split(None, 1)[0].casefold() == "memory":
            prompt = "/" + prompt
        command = prompt.casefold()

        if command == "/commands" or command.startswith("/commands "):
            from application.contracts import HelpRequested

            category = prompt[len("/commands"):].strip()
            lines: list[str] = []
            render_command_help(
                category or None,
                output=lambda *parts: lines.append(" ".join(map(str, parts))),
            )
            self.emit_event(HelpRequested(text="\n".join(lines)))
            return ServiceResult(message="Command reference opened.")

        if command == "/edit" or command.startswith("/edit "):
            selected = prompt[len("/edit"):].strip()
            if selected:
                if not selected.isdigit():
                    raise ValueError("Usage: /edit [existing_workspace_id]")
                workspace_id = int(selected)
                entries = self.workspace.list_directories()
                destination = next((entry for entry in entries if entry["id"] == workspace_id), None)
                if destination is None or not Path(destination["path"]).is_dir():
                    raise ValueError("Select an existing registered workspace for file creation.")
                if getattr(self, "target_workspace_id", None) != workspace_id:
                    self._reset_edit_prompt_state()
                self.target_workspace_id = workspace_id
                self.edit_workflow.target_workspace_id = workspace_id
                self._notice(
                    f"Preferred CREATE workspace [{workspace_id}] {destination['path']}. "
                    "CREATE may also target any other registered workspace; every file requires approval.",
                    title="Edit destination",
                )
            if self.edit_mode:
                message = "Already in EDIT MODE."
            else:
                self.edit_mode = True
                self._reset_edit_prompt_state()
                self._sync_edit_context_identity()
                message = (
                    "EDIT MODE enabled. Reference files with <workspace_id/relative/path>. "
                    "CREATE may target any registered workspace; every file requires approval. "
                    "Use /cancel to leave edit mode."
                )
            from application.contracts import EditModeChanged
            self.emit_event(EditModeChanged(enabled=self.edit_mode))
            self._notice(message, title="Edit mode")
            return ServiceResult(message=message)

        if command == "/cancel":
            if self.edit_mode:
                self.edit_mode = False
                self._reset_edit_prompt_state()
                self._edit_context_fingerprint = self._current_edit_context_identity()
                self.target_workspace_id = None
                self.edit_workflow.target_workspace_id = None
                message = "EDIT MODE disabled."
            else:
                message = "Not currently in EDIT MODE."
            from application.contracts import EditModeChanged
            self.emit_event(EditModeChanged(enabled=self.edit_mode))
            self._notice(message, title="Edit mode")
            return ServiceResult(message=message)

        if command == "/workspace":
            entries = self.workspace.get_status()
            if entries:
                message = "\n".join(
                    f"[{entry['id']}] {Path(entry['path']).name} — {entry['status']}\n    {entry['path']}"
                    for entry in entries
                )
            else:
                message = "No workspace directories configured. Add one with /workspace add <directory>."
            self._notice(message, title="Workspace")
            self._publish_workspace_status()
            return ServiceResult(message=message)

        if command.startswith("/workspace add"):
            raw_path = prompt[len("/workspace add"):].strip()
            if not raw_path:
                raise ValueError("Usage: /workspace add <directory>")
            path = raw_path.strip('"')
            entry = self.workspace.add_directory(path)
            if self.edit_mode:
                self._reset_edit_prompt_state()
            message = f"Workspace directory added: [{entry['id']}] {entry['path']}"
            self._notice(message, title="Workspace")
            self._publish_workspace_status()
            return ServiceResult(message=message)

        if command.startswith("/workspace remove"):
            raw_id = prompt[len("/workspace remove"):].strip()
            if not raw_id or not raw_id.isdigit():
                raise ValueError("Usage: /workspace remove <id>")
            removed = self.workspace.remove_directory(int(raw_id))
            self._conversation_files().forget_workspace(int(raw_id))
            if self.edit_mode:
                self._reset_edit_prompt_state()
            message = f"Workspace entry removed: [{removed['id']}] {removed['path']}"
            self._notice(message, title="Workspace")
            self._publish_workspace_status()
            return ServiceResult(message=message)

        if command == "/workspace clear":
            count = len(self.workspace.list_directories())
            self.workspace.clear()
            self._conversation_files().sync(None)
            if self.edit_mode:
                self._reset_edit_prompt_state()
            message = f"Workspace cleared. {count} director{'y' if count == 1 else 'ies'} removed."
            self._notice(message, title="Workspace")
            self._publish_workspace_status()
            return ServiceResult(message=message)

        if command == "/memory":
            entries = self.memory_registry.list_entries()
            message = "Registered project memory:\n" + "\n".join(
                f"- {entry['path']} ({entry.get('status', 'active')}"
                + (", disabled" if not entry["enabled"] else "") + ")"
                for entry in entries
            ) if entries else "No registered memory files. Use memory add or memory renew."
            self._notice(message, title="Memory")
            return ServiceResult(message=message)

        if command == "/memory renew":
            result = self.memory_registry.renew()
            lines = [f"Registered {len(result.added)} new Markdown memory file(s)."]
            lines.extend(f"- {name}" for name in result.added)
            lines.extend(f"Warning: {warning}" for warning in result.warnings)
            lines.extend(f"Missing registered memory: {name}" for name in result.missing)
            message = "\n".join(lines)
            self._notice(message, title="Memory")
            return ServiceResult(message=message)

        if command == "/memory add" or command.startswith("/memory add "):
            name = prompt[len("/memory add"):].strip().strip('"')
            if not name:
                name = self.request_user_input(
                    "MEMORY FILENAME\nName the new memory file (for example architecture). "
                    "RelayPilot adds .md automatically."
                ).strip()
            if name == "CANCEL_MEMORY":
                return ServiceResult(message="Memory creation cancelled.")
            content = self.request_user_input("MEMORY INITIAL CONTENT\nOptional Markdown content. Leave blank to create an empty file, then Continue.")
            if content == "CANCEL_MEMORY" or cancel_event.is_set():
                return ServiceResult(message="Memory creation cancelled.")
            created = self.memory_registry.add(name, content)
            message = f"Created and registered .ai/{created.name}."
            self._notice(message, title="Memory")
            return ServiceResult(message=message)

        if command == "/memory refresh" or command.startswith("/memory refresh "):
            self.memory_session.refresh()
            self._publish_memory_status()
            if command == "/memory refresh":
                message = "Project memory is queued for the next model request only, including /edit."
                self._notice(message, title="Memory")
                return ServiceResult(message=message)
            prompt = prompt[len("/memory refresh"):].strip()
            return self._run_prompt(
                request_id, prompt, cancel_event=cancel_event,
                on_state=on_state, on_response_start=on_response_start,
                on_response_change=on_response_change,
            )

        if command == "/memory remove" or command.startswith("/memory remove "):
            name = prompt[len("/memory remove"):].strip()
            if not name:
                raise ValueError("Usage: /memory remove <name>")
            snapshot = self.memory_registry.prepare_removal(name)
            action = "unregister the already missing file" if snapshot.already_missing else "permanently delete the file"
            answer = self.request_user_input(
                f"REMOVE MEMORY\n{snapshot.relative_path}\n"
                f"This will {action} and remove its memory registry entry. "
                "This cannot be undone. Type DELETE to confirm; Cancel keeps everything unchanged."
            )
            if answer.strip() != "DELETE" or cancel_event.is_set():
                return ServiceResult(message="Memory removal cancelled.")
            try:
                removed = self.memory_registry.remove(name, confirmed=True, expected=snapshot)
            except Exception:
                # Registry commit may succeed while physical staging cleanup
                # fails. Keep the explicit error, but never retain a stale queue.
                try:
                    still_registered = any(
                        entry["path"].casefold() == snapshot.relative_path.casefold()
                        for entry in self.memory_registry.list_entries()
                    )
                except Exception:
                    # Preserve the original removal/recovery error if the
                    # registry itself is no longer safe to inspect.
                    pass
                else:
                    if not still_registered:
                        self.memory_session.remove_selection(snapshot.relative_path)
                        self._publish_memory_status()
                raise
            self.memory_session.remove_selection(removed.relative_path)
            self._publish_memory_status()
            message = (
                f"Unregistered {removed.relative_path}; the file was already missing."
                if removed.already_missing else
                f"Deleted {removed.relative_path} and removed its registry entry."
            )
            self._notice(message, title="Memory")
            return ServiceResult(message=message)

        if command.startswith("/memory "):
            name = prompt[len("/memory "):].strip()
            if name.casefold() in {"on", "off", "use"}:
                raise ValueError("Persistent memory commands are retired. Use memory refresh or /memory <name>.")
            policy = EligibilityPolicy(self.project_root, self.workspace)
            entry = self.memory_registry.resolve_entry(
                name, eligibility=lambda path: policy.exclusion_reason(path, memory=True)
            )
            self.memory_session.select(entry["path"])
            self._publish_memory_status()
            message = f"{entry['path']} is queued for the next normal task request only."
            self._notice(message, title="Memory")
            return ServiceResult(message=message)

        if command == "/save":
            return self._run_save(
                request_id, cancel_event, on_state, on_response_start, on_response_change
            )

        # Preserve the legacy behavior: unrecognized slash commands are treated as
        # ordinary prompt text and sent to the selected browser chat.
        return self._run_prompt(
            request_id, prompt, cancel_event=cancel_event,
            on_state=on_state, on_response_start=on_response_start,
            on_response_change=on_response_change,
        )

    def _memory_eligibility(self, policy):
        def check(path):
            policy.assert_unchanged()
            return policy.exclusion_reason(path, memory=True)
        return check

    def _validate_pending_memory(self, documents, policy):
        if not documents:
            return
        current = self.memory_registry.load_current(
            names=[document.relative_path for document in documents],
            eligibility=self._memory_eligibility(policy),
            on_warning=lambda message: self._notice(message, title="Memory", severity="warning"),
        )
        current_by_name = {document.relative_path: document for document in current}
        for document in documents:
            latest = current_by_name.get(document.relative_path)
            if latest is None:
                raise ValueError(f"Selected memory became unavailable: {document.relative_path}; retry selection.")
            if latest.raw_bytes != document.raw_bytes or latest.file_identity != document.file_identity:
                raise ValueError(f"Selected memory changed: {document.relative_path}; retry selection.")

    def _run_save(self, request_id, cancel_event, on_state, on_response_start, on_response_change):
        if cancel_event.is_set():
            return ServiceResult(state="CANCELLED")
        if self.chat is None:
            return ServiceResult(state="NOT_READY", response="Connect a browser chat before using /save.")
        policy = EligibilityPolicy(self.project_root, self.workspace)
        documents = self.memory_registry.load_current(
            eligibility=self._memory_eligibility(policy),
            on_warning=lambda message: self._notice(message, title="Memory", severity="warning"),
        )
        if not documents:
            message = "No eligible registered memory destinations. Use memory add or memory renew first."
            self._notice(message, title="Memory save", severity="warning")
            return ServiceResult(message=message)
        on_state("PREPARING", "Preparing memory proposals for approval")
        prompt = build_save_prompt(
            documents=documents,
            max_context_chars=max(0, inline_token_threshold() * 3 - 6000),
        )
        cache = self._conversation_files()
        cache.sync(self._current_edit_context_identity())
        receipt = cache.receipt
        if receipt:
            prompt += "\n\n" + receipt
        if estimate_tokens(len(prompt))[1] > inline_token_threshold():
            raise ValueError("The /save destination list exceeds the prompt budget. Reduce eligible memory destinations.")
        policy.assert_unchanged()
        from application.contracts import MemoryProposalStarted
        self.emit_event(MemoryProposalStarted(request_id=request_id))
        return self._send_prepared_request(
            request_id, prompt, cancel_event, on_state, on_response_start, on_response_change,
            [], [], False, True, save_documents=documents, save_policy=policy,
            receipt_sent=receipt,
        )

    def _target_workspace_context(self):
        """List every registered workspace that may receive an approved CREATE."""
        entries = self.workspace.list_directories()
        if not entries:
            return (
                "REGISTERED WORKSPACES AVAILABLE FOR CREATE\n"
                "No workspaces are registered. Do not propose CREATE until a workspace is registered."
            )

        lines = ["REGISTERED WORKSPACES AVAILABLE FOR CREATE"]
        preferred_id = getattr(self, "target_workspace_id", None)
        for entry in entries:
            root = Path(entry["path"])
            try:
                if (
                    root.is_symlink()
                    or (hasattr(root, "is_junction") and root.is_junction())
                    or not root.is_dir()
                ):
                    status = "unavailable (not a safe existing directory)"
                    canonical = str(root)
                else:
                    canonical = str(root.resolve(strict=True))
                    status = "available"
                    if next(root.iterdir(), None) is None:
                        status += " (empty workspace; CREATE is allowed)"
            except OSError:
                status = "unavailable (cannot inspect directory)"
                canonical = str(root)
            preferred = " — preferred workspace" if entry["id"] == preferred_id else ""
            lines.append(
                f"- Workspace ID: {entry['id']}{preferred}\n"
                f"  Canonical root: {canonical}\n"
                f"  Status: {status}"
            )
        lines.append(
            "CREATE may target any available workspace ID listed above, including multiple IDs in one batch. "
            "Every created file still requires user approval."
        )
        return "\n".join(lines)

    def _run_prompt(
        self,
        request_id: str,
        prompt: str,
        *,
        cancel_event: Event,
        on_state: Callable[[str, str | None], None],
        on_response_start: Callable[[], None],
        on_response_change: Callable[[object], None],
        save_result: bool = False,
    ) -> ServiceResult:
        if not prompt.strip():
            raise ValueError("Prompt cannot be empty.")
        if cancel_event.is_set():
            return ServiceResult(state="CANCELLED")
        if self.chat is None:
            return ServiceResult(
                state="NOT_READY",
                response=(
                    "No supported browser chat is connected. Open ChatGPT in the "
                    "remote-debugging Chrome window, then use Ctrl+R to reconnect."
                ),
                submitted=False,
            )

        on_state("PREPARING", "Preparing prompt and project context")
        cache = self._conversation_files()
        cache.sync(self._current_edit_context_identity())
        receipt = cache.receipt
        if self.edit_mode and not save_result:
            self._sync_edit_context_identity()
            include_edit_instructions = self._should_send_full_edit_protocol()
        else:
            include_edit_instructions = False
        session = getattr(self, "memory_session", None)
        include_memory = not save_result and session is not None and session.should_include_memory()
        eligibility_policy = EligibilityPolicy(self.project_root, self.workspace)
        memory_documents = self.memory_registry.load_current(
            names=None if session.refresh_pending else session.selected_paths,
            eligibility=self._memory_eligibility(eligibility_policy),
            on_warning=lambda message: self._notice(message, title="Memory", severity="warning"),
        ) if include_memory else []
        memory_by_source = {document.path.resolve(): document for document in memory_documents}
        # Memory uploads do not occupy inline space unless recovery selects them.
        # Reserve the manifest labels in both notebook and fallback calculations.
        memory_characters = 0
        memory_manifest_reserve = sum(500 + 3 * len(doc.relative_path) for doc in memory_documents)
        # Workspace inventory is part of the same conversation-scoped refresh
        # as the edit protocol, not part of every model-bound edit request.
        target_workspace = self._target_workspace_context() if include_edit_instructions else None

        attachment_plan = plan_referenced_files(
            prompt,
            self.workspace,
            memory_characters=memory_characters,
            edit_mode=self.edit_mode,
            trusted_memory_paths=tuple(memory_by_source),
            eligibility_policy=eligibility_policy,
        )
        selected_labels = {}
        for reference in attachment_plan.references:
            selected_labels.setdefault(reference.path.resolve(), reference.raw_reference)
        for source, document in memory_by_source.items():
            selected_labels[source] = document.relative_path

        def render_prompt(file_context, notebooks, **delivery):
            # Both the preview and the final verified delivery use this renderer.
            delivery_prompt = build_delivery_prompt(
                prompt, attachment_plan,
                memory_paths={source: doc.relative_path for source, doc in memory_by_source.items()},
                include_memory=include_memory, **delivery,
            )
            if receipt:
                delivery_prompt += "\n\n" + receipt
            if notebooks:
                # Include a concise provider-neutral index manifest in
                # ordinary and edit prompts. Unselected source/output data
                # is never included. Full mappings are in filtered metadata.
                origin_lines = [
                    'NOTEBOOK ORIGINAL CELL MAPPING',
                    '==============================',
                    'Notebook attachments are CONTEXT ONLY. For edits, target the original local notebook',
                    'using original zero-based indices and IDs (not filtered attachment positions).',
                ]
                for prepared in notebooks.values():
                    indices = ','.join(map(str, prepared.selected_indices)) or 'none'
                    outputs = ','.join(map(str, prepared.output_indices)) or 'none'
                    reference = prepared.reference
                    origin_lines.append(
                        f'- {reference}: selected original indices [{indices}], approved outputs [{outputs}]'
                    )
                delivery_prompt += '\n\n' + '\n'.join(origin_lines)
            if self.edit_mode:
                return build_edit_prompt(
                    delivery_prompt, file_context, include_instructions=include_edit_instructions,
                    target_workspace=target_workspace,
                )
            return self.context_builder.build(
                delivery_prompt, include_memory=False, file_context=file_context,
            )

        def preflight_archive(notebooks):
            # The formatter needs member keys only. No archive has been staged
            # and the preview is never used as evidence of successful delivery.
            preview = render_prompt(
                [], notebooks, attached_paths=selected_labels, archive_members=selected_labels,
                archive_filename=ARCHIVE_NAME_FORMAT.format("0" * 16),
            )
            check_archive_budget(
                attachment_plan, selected_labels, preview,
                pending_cells=not notebooks and any(p.suffix.casefold() == ".ipynb" for p in selected_labels),
            )

        use_archive = attachment_plan.use_archive
        if use_archive:
            # Avoid full snapshots of large datasets when a local cap already fails.
            preflight_archive({})
        else:
            # Reject a request whose known attachment labels and instructions
            # already cannot fit before spending provider upload capacity. Final
            # serialized fallback content is checked again immediately before send.
            memory_budget_lines = ["PROJECT MEMORY DELIVERY", "======================="]
            for number, document in enumerate(memory_documents, 1):
                staged_name = f"memory-{number:03d}-{document.path.name}"
                memory_budget_lines.append(
                    f"- {document.relative_path}: planned attachment: {staged_name}"
                )
            budget_prompt = prompt
            if receipt:
                budget_prompt += "\n\n" + receipt
            if memory_documents:
                budget_prompt += "\n\n" + "\n".join(memory_budget_lines)
            if self.edit_mode:
                budget_prompt = build_edit_prompt(
                    budget_prompt, [], include_instructions=include_edit_instructions,
                    target_workspace=target_workspace,
                )
            if estimate_tokens(len(budget_prompt))[1] > attachment_plan.token_threshold:
                inventory = "\n".join(
                    f"- {label}: not delivered; complete prompt metadata exceeds inline budget"
                    for label in selected_labels.values()
                )
                raise ValueError(
                    "Request preflight: the prompt, memory manifest, and edit instructions "
                    "exceed the inline budget. No files were uploaded and no request was sent.\n"
                    + inventory
                )

        # Explicit selection is a fresh delivery attempt, never a cache hit.
        cache.forget_paths(attachment_plan.paths)
        snapshots = {}
        for reference in attachment_plan.references:
            if reference.kind != FileKind.TEXT:
                continue
            try:
                snapshot = capture_snapshot(self.workspace, reference.raw_reference)
                snapshots[snapshot.target.path] = snapshot
            except (OSError, ValueError, RuntimeError):
                # Unsupported or partial sources retain current-request-only behavior.
                continue
        if attachment_plan.preflight_issues:
            self._notice("\n".join(attachment_plan.preflight_issues), title="Workspace files", severity="warning")
        if attachment_plan.excluded_references:
            self._notice(
                "Excluded from selection:\n" + "\n".join(
                    f"- {item.reference}: {item.reason}" for item in attachment_plan.excluded_references
                ), title="Workspace files", severity="warning",
            )
        if attachment_plan.skipped_count:
            self._notice(
                f"Bulk selection skipped {attachment_plan.skipped_count} generated, sensitive, unsupported, binary, or notebook file(s).",
                title="Workspace files",
                severity="warning",
            )


        def publish_context(stage, *, statuses=None, archive_name=None, attachment_count=0):
            if selected_labels:
                self.emit_event(ContextDeliveryChanged(
                    request_id=request_id, stage=stage, references=tuple(attachment_plan.source_references),
                    files=tuple((label, (statuses or {}).get(source, "Selected"))
                                for source, label in selected_labels.items()),
                    archive_name=archive_name, attachment_count=attachment_count,
                ))

        publish_context("Selected")

        # Notebook selection is the one exception to blanket upload-first:
        # selections fitting the budget are inlined; larger selections upload
        # the original notebook if fully approved, else a filtered copy.
        # Every temporary attachment is deleted after the request completes.
        from application.contracts import EditProposalStarted
        if self.edit_mode:
            self.emit_event(EditProposalStarted(request_id=request_id))

        attached_paths: list[Path] = []
        inline_paths: list[Path] = []
        inline_contexts: list[dict] = []
        upload_report = None
        filename_overrides: dict[Path, str] = {}

        # Reserve room for the structured edit protocol before choosing inline
        # notebook delivery. Without this, a small selection can appear to fit
        # but overflow after EDIT_PROTOCOL is wrapped around the final prompt.
        edit_prompt_reserve = 0
        if self.edit_mode:
            edit_prompt_reserve = max(
                0,
                len(build_edit_prompt(
                    prompt, [], include_instructions=include_edit_instructions,
                    target_workspace=target_workspace,
                )) - len(prompt),
            )
        if receipt:
            edit_prompt_reserve += len(receipt) + 2
        notebook_count = sum(
            1 for path in attachment_plan.paths if path.suffix.casefold() == '.ipynb'
        )
        notebook_manifest_reserve = notebook_count * 500


        with TemporaryDirectory(prefix="relaypilot-context-") as temp_dir, ExitStack() as delivery_stack:
            # Validated .ai sources are snapshotted rather than weakening the
            # browser provider's exclusion of arbitrary .ai directories.
            memory_uploads: dict[Path, Path] = {}
            memory_payloads: dict[Path, str] = {}
            for number, document in enumerate(memory_documents, 1):
                staged = Path(temp_dir) / f"memory-{number:03d}-{document.path.name}"
                reason = self._memory_eligibility(eligibility_policy)(document.path)
                if reason:
                    raise ValueError(f"Memory became ineligible before staging: {document.relative_path}: {reason}")
                payload = document.raw_bytes if document.raw_bytes is not None else document.content.encode("utf-8")
                if document.path.read_bytes() != payload:
                    raise ValueError(f"Memory changed before staging: {document.relative_path}; retry the request.")
                staged.write_bytes(payload)
                memory_uploads[staged.resolve()] = document.path.resolve()
                memory_payloads[staged.resolve()] = document.content
            archived_members = {}
            active_archive = None
            archive_attached = False
            source_fingerprints = {}
            for selection_attempt in range(3):
                # A quota-specific 'fewer cells' decision restarts notebook
                # selection without submitting the original prompt.
                attached_paths.clear()
                inline_paths.clear()
                inline_contexts.clear()
                filename_overrides.clear()
                selected_notebooks = {}
                upload_paths = [p for p in attachment_plan.attachment_paths
                                if p.suffix.casefold() != '.ipynb' and p.resolve() not in memory_by_source]
                upload_paths.extend(memory_uploads)
                upload_to_original: dict[Path, Path] = dict(memory_uploads)
                inline_fallback_payloads: dict[Path, str] = dict(memory_payloads)
                filename_overrides.update({source: staged.name for staged, source in memory_uploads.items()})
                notebook_preparer = NotebookPreparationService(
                    self.file_context_builder.structured_context_builder
                ) if any(p.suffix.casefold() == '.ipynb' for p in attachment_plan.paths) else None

                try:
                    for reference in attachment_plan.references:
                        source = reference.path.resolve()
                        if source.suffix.casefold() != '.ipynb' or source in selected_notebooks:
                            continue
                        assert notebook_preparer is not None
                        selected = notebook_preparer.prepare(
                            source, f"<{reference.raw_reference}>",
                            inline_budget_chars=max(
                                0, attachment_plan.token_threshold * 3
                                - inline_fallback_base_characters(prompt, attachment_plan, memory_characters)
                                - edit_prompt_reserve - notebook_manifest_reserve - memory_manifest_reserve
                                - sum(len(item['content']) for item in inline_contexts)
                            ),
                            temporary_directory=Path(temp_dir),
                            force_attachment=use_archive,
                            notice=lambda text: self._notice(text, title="Notebook delivery"),
                        )
                        selected_notebooks[source] = selected
                        if selected.upload_path is not None:
                            upload = selected.upload_path.resolve()
                            upload_paths.append(upload)
                            upload_to_original[upload] = source
                            filename_overrides[source] = upload.name
                            if selected.fallback_text is not None:
                                inline_fallback_payloads[upload] = selected.fallback_text
                        else:
                            inline_paths.append(source)
                            inline_contexts.append({
                                'reference': selected.reference,
                                'path': str(source), 'content': selected.inline_text,
                            })
                except NotebookSelectionCancelled as error:
                    self._notice(str(error), title="Notebook cancelled", severity="warning")
                    return ServiceResult(state="CANCELLED", submitted=False)

                if cancel_event.is_set():
                    return ServiceResult(state="CANCELLED", submitted=False)

                # One policy snapshot governs direct files, prepared notebooks,
                # memory snapshots, fallback and generated archives.
                delivery_stack.enter_context(eligibility_policy.activate(
                    prepared_sources=upload_to_original,
                ))
                eligibility_policy.assert_unchanged()
                self._validate_pending_memory(memory_documents, eligibility_policy)
                active_archive = None
                archived_members = {}
                archive_attached = False
                transport_paths = upload_paths
                transport_payloads = inline_fallback_payloads
                transport_candidates = [
                    path for path in attachment_plan.attachment_paths
                    if path.suffix.casefold() != ".ipynb" and path.resolve() not in memory_by_source
                    and any(ref.path == path and ref.kind == FileKind.TEXT for ref in attachment_plan.references)
                ] + list(inline_fallback_payloads)
                if use_archive and upload_paths:
                    if selected_notebooks:
                        # Cell indices and approved outputs are known only after selection.
                        preflight_archive(selected_notebooks)
                    publish_context("Preparing ZIP")
                    # Fingerprints refer to originals, including the full source
                    # notebook rather than the filtered context copy.
                    original_paths = [
                        upload_to_original.get(Path(path).resolve(), Path(path).resolve())
                        for path in upload_paths
                    ]
                    limit = request_upload_limit_reason(original_paths)
                    if limit:
                        raise ValueError(limit)
                    source_fingerprints = {path: source_fingerprint(path) for path in original_paths}
                    active_archive = delivery_stack.enter_context(stage_archive(
                        self.project_root,
                        archive_sources(upload_paths, upload_to_original, attachment_plan, memory_by_source),
                        eligibility_policy=eligibility_policy,
                        warn=lambda message: self._notice(message, title="Archive cleanup", severity="warning"),
                    ))
                    archived_members = {
                        Path(source.original_path).resolve(): source.archive_path
                        for source in active_archive.sources
                    }
                    archived_hashes = {row["archive_path"]: row["sha256"]
                                       for row in active_archive.manifest["files"]}
                    for source in active_archive.sources:
                        if (source.path == source.original_path or source.memory_path):
                            if archived_hashes[source.archive_path] != source_fingerprints[source.original_path.resolve()]:
                                raise ValueError(f"Source changed before archiving: {source.archive_path}; retry the request.")

                    filename_overrides.update({
                        source: f"{active_archive.path.name}!/{member}"
                        for source, member in archived_members.items()
                    })
                    recovered_payloads, bundled_text = archive_inline_payloads(
                        active_archive, inline_fallback_payloads,
                        max_characters=attachment_plan.token_threshold * 3,
                    )
                    inline_fallback_payloads.update(recovered_payloads)
                    transport_paths = [active_archive.path]
                    transport_candidates = [active_archive.path] if bundled_text is not None else []
                    transport_payloads = {active_archive.path.resolve(): bundled_text} if bundled_text is not None else {}
                    logger.info("Packaged %s context files into %s", active_archive.source_count, active_archive.path.name)

                if transport_paths:
                    publish_context("Uploading ZIP" if active_archive else "Uploading", archive_name=active_archive.path.name if active_archive else None)
                    on_state("PREPARING", "Uploading and verifying referenced files")
                    recovery_lines: list[str] = []

                    def show_recovery_line(line: str) -> None:
                        recovery_lines.append(line)

                    def request_recovery_choice(question: str) -> str:
                        explanation = "\n".join(recovery_lines)
                        if active_archive is not None:
                            explanation = (
                                "This ZIP contains all of these selected files; skipping it omits ALL of them:\n"
                                + "\n".join(f"- {selected_labels[source]}" for source in archived_members)
                                + "\n\n" + explanation
                            )
                        recovery_lines.clear()
                        return self.request_user_input(
                            f"{explanation}\n\n{question}" if explanation else question
                        )

                    upload_decision = upload_and_confirm(
                        transport_paths, self.chat.page,
                        fallback_candidates=transport_candidates,
                        inline_payloads=transport_payloads,
                        allow_notebook_reselect=bool(selected_notebooks) and active_archive is None,
                        inline_base_characters=(inline_fallback_base_characters(
                            prompt, attachment_plan, memory_characters
                        ) + edit_prompt_reserve + notebook_manifest_reserve + memory_manifest_reserve
                          + sum(len(item['content']) for item in inline_contexts)),
                        token_threshold=attachment_plan.token_threshold,
                        input_fn=request_recovery_choice,
                        output_fn=show_recovery_line,
                    )
                    if active_archive is not None:
                        upload_decision = expand_archive_decision(upload_decision, active_archive)
                        archive_attached = bool(upload_decision.attached_paths)
                    if upload_decision.reason == 'RESELECT_NOTEBOOK':
                        if selection_attempt == 2:
                            self._notice("Notebook selection retry limit reached; no request sent.",
                                         title="Notebook", severity="warning")
                            return ServiceResult(state="CANCELLED", submitted=False)
                        continue

                    upload_report = upload_decision.report
                    if upload_report is not None:
                        # The service and edit validator must always see the
                        # authoritative source path, not a temporary notebook.
                        converted = []
                        for record in upload_report.records:
                            source = upload_to_original.get(record.path.resolve(), record.path.resolve())
                            converted.append(AttachmentRecord(
                                path=source, status=record.status,
                                attempts=record.attempts, message=record.message,
                                verification_method=record.verification_method,
                            ))
                        upload_report = UploadReport(upload_report.provider_name, converted)
                        for record in upload_report.records:
                            logger.info("Attachment %s: %s (%s; %s)", record.path.name,
                                        record.status.value, record.message, record.verification_method)
                    if not upload_decision.proceed:
                        publish_context("Upload failed", statuses={source: "Not delivered" for source in selected_labels})
                        self._notice(
                            "The prompt was not sent. Resolve any staged attachment cards "
                            "in Chrome before retrying.",
                            title="Attachment request cancelled", severity="warning",
                        )
                        return ServiceResult(state="CANCELLED", submitted=False)
                    attached_paths.extend(upload_to_original.get(Path(p).resolve(), Path(p).resolve())
                                          for p in upload_decision.attached_paths)
                    for path in upload_decision.inline_paths:
                        upload = Path(path).resolve()
                        original = upload_to_original.get(upload, upload)
                        inline_paths.append(original)
                        if upload in inline_fallback_payloads:
                            if original in memory_by_source:
                                ref = memory_by_source[original].relative_path
                            else:
                                ref = next(r.raw_reference for r in attachment_plan.references if r.path == original)
                                ref = f'<{ref}>'
                            inline_contexts.append({
                                'reference': ref, 'path': str(original),
                                'content': inline_fallback_payloads[upload],
                            })

                delivered = {p.resolve() for p in attached_paths + inline_paths}
                omitted_paths = [p for p in attachment_plan.paths if p.resolve() not in delivered]
                # Do not repeat notebook selection. Its approved exact payload
                # was already prepared above, and is never taken from a staged
                # temporary file after upload completion.
                file_context = build_inline_context(
                    self.file_context_builder, attachment_plan,
                    [p for p in inline_paths if p.suffix.casefold() != '.ipynb'
                     and p.resolve() not in memory_by_source
                     and p.resolve() not in {Path(item["path"]).resolve() for item in inline_contexts}]
                ) + inline_contexts
                if selected_labels:
                    records = {record.path.resolve(): record for record in upload_report.records} if upload_report else {}
                    outcomes = {}
                    for source, label in selected_labels.items():
                        if source in inline_paths:
                            state_label = "Inline"
                        elif source in attached_paths:
                            record = records.get(source)
                            state_label = (
                                "Uploaded" if record and record.status.value == "ATTACHED" else "Unverified"
                            )
                        else:
                            state_label = "Not delivered"
                        outcomes[source] = state_label
                    stage = ("No files delivered" if all(state == "Not delivered" for state in outcomes.values()) else
                             "Partial delivery" if "Not delivered" in outcomes.values() else
                             "Delivery unverified" if "Unverified" in outcomes.values() else
                             "ZIP uploaded" if archive_attached else "Uploaded" if attached_paths else "Included inline")
                    publish_context(stage, statuses=outcomes,
                                    archive_name=active_archive.path.name if archive_attached else None,
                                    attachment_count=1 if archive_attached else len(attached_paths))
                # A workspace notebook can be edited while the user is
                # selecting other files. Abort rather than sending stale
                # indices to the model.
                for source, prepared in selected_notebooks.items():
                    if sha256(source.read_bytes()).hexdigest() != prepared.source_sha256:
                        raise ValueError(f'Notebook {source.name} changed during selection; please reselect cells.')
                final_prompt = render_prompt(
                    file_context, selected_notebooks,
                    attached_paths=attached_paths,
                    inline_paths=inline_paths,
                    omitted_paths=omitted_paths, report=upload_report,
                    display_filenames=filename_overrides,
                    archive_members=archived_members if archive_attached else None,
                    archive_filename=active_archive.path.name if archive_attached else None,
                )
                if estimate_tokens(len(final_prompt))[1] > attachment_plan.token_threshold:
                    raise ValueError(
                        'The complete prompt, memory, file context, and edit instructions exceed the inline budget. '
                        'No context was truncated and no request was sent. Reduce the selection; '
                        'clear staged attachment cards in Chrome before retrying.'
                    )
                break

            if cancel_event.is_set():
                return ServiceResult(state="CANCELLED", submitted=False)

            eligibility_policy.assert_unchanged()
            self._validate_pending_memory(memory_documents, eligibility_policy)
            for path in attached_paths + inline_paths:
                reason = eligibility_policy.exclusion_reason(
                    path, memory=path in memory_by_source,
                    notebook=path.suffix.casefold() == ".ipynb",
                )
                if reason:
                    raise ValueError(f"Context eligibility changed for {path.name}: {reason}. Clear staged cards before retrying.")
            for source, digest in source_fingerprints.items():
                if source_fingerprint(source) != digest:
                    raise ValueError(f"{source.name} changed during archive delivery. Clear staged cards and retry.")

            # All staging files must remain alive through send_prompt, because
            # browser-side upload confirmation and submission may be asynchronous.
            return self._send_prepared_request(
                request_id, final_prompt, cancel_event, on_state,
                on_response_start, on_response_change,
                [p for p in attached_paths if p in attachment_plan.paths],
                [p for p in inline_paths if p in attachment_plan.paths], include_memory, save_result,
                {**source_fingerprints,
                 **{source: delivery.source_sha256 for source, delivery in selected_notebooks.items()}},
                archive_filename=active_archive.path.name if archive_attached else None,
                delivery_snapshots=snapshots,
                selected_paths=attachment_plan.paths,
                verified_paths=({
                    record.path.resolve() for record in (upload_report.records if upload_report else ())
                    if record.status.value == "ATTACHED"
                } & set(attached_paths)) | set(inline_paths),
                context_policy=eligibility_policy,
                receipt_sent=receipt,
            )

    def _send_prepared_request(
        self, request_id, final_prompt, cancel_event, on_state,
        on_response_start, on_response_change,
        attached_paths, inline_paths, include_memory, save_result,
        notebook_source_fingerprints=None, *, save_documents=(), save_policy=None,
        archive_filename=None,
        delivery_snapshots=None, selected_paths=(), verified_paths=(),
        context_policy=None, receipt_sent="",
    ) -> ServiceResult:
        if cancel_event.is_set():
            return ServiceResult(state="CANCELLED", submitted=False)

        submitted = False
        cache = self._conversation_files()
        start_identity = cache.stable_identity(self._current_edit_context_identity())
        cache.sync(start_identity)

        def state_callback(state: str, message: str | None = None) -> None:
            nonlocal submitted
            if state == "SUBMITTED" and not submitted:
                submitted = True
                if receipt_sent and cache.receipt == receipt_sent:
                    cache.receipt = ""
                if include_memory:
                    self.memory_session.mark_memory_sent()
                    self._publish_memory_status()
                if self.edit_mode and not save_result:
                    self.edit_request_count = getattr(self, "edit_request_count", 0) + 1
                    self.edit_protocol_sent = True
            on_state(state, message)

        state, result = self.chat.send_prompt(
            final_prompt,
            cancel_event=cancel_event,
            on_state=state_callback,
            on_response_start=on_response_start,
            on_response_change=on_response_change,
        )
        end_identity = cache.stable_identity(self._current_edit_context_identity())
        context_changed = start_identity is not None and start_identity != end_identity
        cache.sync(end_identity)
        if self.edit_mode and not save_result:
            current_identity = self._current_edit_context_identity()
            if current_identity is not None:
                self._edit_context_fingerprint = current_identity

        if state == "COMPLETED":
            if archive_filename and reports_unreadable_archive(result):
                message = (
                    f"The model reported it could not read {archive_filename}. "
                    "The browser verified the ZIP upload, but its contents were not confirmed readable. "
                    "Narrow the selection or use explicit text fallback; no edits from this response were applied."
                )
                self._notice(message, title="Archive delivery", severity="warning")
                if self.edit_mode and not save_result:
                    from application.contracts import EditReviewResult
                    self.emit_event(EditReviewResult(request_id=request_id, successful=False, message=message))
                return ServiceResult(state=state, response=result, submitted=submitted)
            if submitted and not context_changed:
                for path, snapshot in (delivery_snapshots or {}).items():
                    if path not in verified_paths:
                        continue
                    try:
                        current = capture_snapshot(self.workspace, snapshot.reference)
                        if current == snapshot:
                            cache.remember(snapshot)
                    except (OSError, ValueError, RuntimeError):
                        continue
            if save_result:
                self._save_memory(result, save_documents, save_policy, request_id, cancel_event)
            elif self.edit_mode:
                from application.contracts import EditExplanationReceived, EditReviewResult

                parser = self.edit_workflow.parser
                explanation = parser.extract_explanation(result)
                if not parser.contains_edit_block(result):
                    if explanation:
                        self.emit_event(EditExplanationReceived(
                            request_id=request_id,
                            text=explanation,
                            is_plain_response=True,
                        ))
                    # A normal model answer is not an edit failure. Display it
                    # as ordinary assistant prose and do not open an approval batch.
                    return ServiceResult(state=state, response=result, submitted=submitted)
                if explanation:
                    self.emit_event(EditExplanationReceived(
                        request_id=request_id,
                        text=explanation,
                        is_plain_response=False,
                    ))

                try:
                    if context_changed:
                        raise ValueError("Browser conversation or model changed during the request; regenerate the edit.")
                    # Edited notebook sources must not have changed since the
                    # selected cell mapping was generated for this request.
                    from hashlib import sha256
                    for source, fingerprint in (notebook_source_fingerprints or {}).items():
                        if source_fingerprint(source) != fingerprint:
                            raise ValueError(
                                f"Source {source.name} changed after context preparation; "
                                "select context again and generate a new proposal before editing."
                            )
                    proposed_edits = self.edit_workflow.parser.parse(result)
                    if not proposed_edits:
                        raise ValueError("The model did not provide a valid edit proposal.")
                    delivered_files = {path.resolve() for path in attached_paths + inline_paths}
                    selected_files = {path.resolve() for path in selected_paths}
                    expected_sources = {}
                    source_notices = {}
                    local_policy = context_policy
                    for edit in proposed_edits:
                        if edit.operation == "create":
                            # The validator checks that CREATE resolves inside
                            # any registered workspace root and does not exist.
                            continue
                        target = self.workspace.resolve_path(edit.file).resolve()
                        if target in delivered_files:
                            snapshot = (delivery_snapshots or {}).get(target)
                            if snapshot is not None:
                                expected_sources[target] = snapshot
                            continue
                        if target in selected_files:
                            raise ValueError(
                                f"Edit target {edit.file} was not delivered by this request; "
                                "refusing to apply a change to a skipped file."
                            )
                        # A registered, valid live target is sufficient. A
                        # missing or stale delivery record never blocks a
                        # localized edit; its MATCH and final diff are checked
                        # against the current file instead.
                        if local_policy is None:
                            local_policy = EligibilityPolicy(self.project_root, self.workspace)
                        snapshot, notice = cache.prepare_local_edit(
                            self.workspace, edit.file, local_policy,
                        )
                        expected_sources[target] = snapshot
                        if notice:
                            source_notices[target] = notice
                    # The language-neutral parser, validator, preview and
                    # approval workflow are authoritative for accepted proposals.
                    self.edit_workflow.target_workspace_id = getattr(self, "target_workspace_id", None)
                    edit_results = self.edit_workflow.run(
                        result, expected_sources=expected_sources, source_notices=source_notices,
                    )
                    cache.set_receipt(edit_results)
                    applied_sources = getattr(self.edit_workflow, "applied_sources", {})
                    for item in edit_results:
                        if item["status"] not in {"APPLIED", "FAILED"}:
                            continue
                        try:
                            path = self.workspace.resolve_path(item["file"]).resolve()
                            cache.forget_paths([path])
                            # A localized edit to an unverified file does not
                            # prove that the model knows the rest of the file.
                            if (item["status"] == "APPLIED" and path not in source_notices
                                    and isinstance(applied_sources, dict)):
                                snapshot = capture_snapshot(self.workspace, item["file"])
                                if (snapshot.digest == applied_sources.get(item["file"])
                                        and context_policy is not None
                                        and not context_policy.exclusion_reason(path)):
                                    context_policy.assert_unchanged()
                                    cache.remember(snapshot)
                        except (OSError, ValueError, RuntimeError):
                            continue
                    summaries = []
                    skipped_count = 0
                    for item in edit_results:
                        summaries.append(f"{item['file']}: {item['status']}")
                        if item.get("message"):
                            summaries.append(f"  Error for {item['file']}: {item['message']}")
                        skipped = item.get("skipped_operations", ())
                        if skipped:
                            skipped_count += len(skipped)
                            summaries.append(
                                f"  {item['applied_operations']} operation(s) applied; {len(skipped)} skipped."
                            )
                            for operation in skipped:
                                summaries.append(
                                    f"  SKIPPED #{operation['number']} ({operation['operation']}): "
                                    f"{operation['message']} Anchor: {operation['anchor']}"
                                )
                    text = "\n".join(summaries) if summaries else "No edit operations were applied."
                    if skipped_count:
                        text += "\nSkipped MATCH operations were not applied. Refine the ambiguous or missing anchors to retry them."
                    self.emit_event(EditReviewResult(
                        request_id=request_id,
                        successful=all(item['status'] != 'FAILED' for item in edit_results), message=text,
                        skipped_operations=skipped_count,
                    ))
                    if cancel_event.is_set():
                        return ServiceResult(state="CANCELLED", response=result, submitted=True)
                except Exception as error:
                    cache.set_receipt([])
                    # A transient toast used to swallow these failures. Keep the
                    # precise failure visible in the conversation instead.
                    self.emit_event(EditReviewResult(
                        request_id=request_id,
                        successful=False,
                        message=(
                            f"No files were changed from this edit proposal: {error}\n"
                            "Check that the model returned one complete <AI_EDIT> block "
                            "using CREATE, MATCH with BEFORE/AFTER/REPLACE, or REPLACE_FILE."
                        ),
                    ))
        # Browser-backed failures are converted into typed runtime events by
        # GatewayRuntime. Avoid emitting a second toast from the service layer.

        return ServiceResult(state=state, response=result, submitted=submitted)

    def _save_memory(self, response, documents, policy, request_id, cancel_event):
        from application.contracts import EditReviewResult
        outcomes = []
        successful = True
        try:
            policy.assert_unchanged()
            proposals = self.memory_saver.prepare(response, documents)
            for proposal in proposals:
                if cancel_event.is_set():
                    break
                diff = "".join(unified_diff(
                    proposal.existing_content.splitlines(keepends=True),
                    proposal.updated_content.splitlines(keepends=True),
                    fromfile=proposal.relative_path, tofile=proposal.relative_path,
                ))
                approved = self.request_edit_approval(
                    proposal.relative_path,
                    "Memory addition\nAppend this exact Markdown to registered project memory.",
                    diff,
                )
                if not approved or cancel_event.is_set():
                    outcomes.append(f"{proposal.relative_path}: REJECTED")
                    continue
                try:
                    outcome = self.memory_saver.apply(
                        proposal, approved=True, eligibility=self._memory_eligibility(policy),
                    )
                    outcomes.append(f"{proposal.relative_path}: "
                                    + ("APPLIED" if outcome.status == "saved" else "DUPLICATE"))
                except Exception as error:
                    successful = False
                    outcomes.extend((f"{proposal.relative_path}: FAILED", f"  {error}"))
            message = "\n".join(outcomes) or "No new durable memory entries were proposed."
        except Exception as error:
            successful = False
            message = f"Memory proposal rejected before writing: {error}. Use /save to regenerate."
        self.emit_event(EditReviewResult(
            request_id=request_id, successful=successful, message=message,
        ))
        self._notice(message, title="Memory save", severity="information" if successful else "warning")
