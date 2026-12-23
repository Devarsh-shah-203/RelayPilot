"""Verified file knowledge scoped to a single browser conversation.

An entry is evidence of delivery, not permission to write: the edit workflow
still validates source, paths and the user's approval for every operation.
"""
from dataclasses import dataclass
from hashlib import sha256

from files.safe_paths import SafeTarget, prepare_target, safe_read_bytes


@dataclass(frozen=True)
class SourceSnapshot:
    target: SafeTarget
    digest: str

    @property
    def reference(self):
        return f"{self.target.workspace_id}/{'/'.join(self.target.parts)}"

    def matches(self, target, raw):
        return self.target == target and self.digest == sha256(raw).hexdigest()


def capture_snapshot(workspace, reference):
    target = prepare_target(workspace, reference)
    raw = safe_read_bytes(target)
    # A notebook may have been delivered with only selected cells/outputs.
    # Never infer complete notebook knowledge from that selection.
    if target.path.suffix.casefold() == ".ipynb":
        raise ValueError("Notebooks require current explicit cell-aware context.")
    if b"\x00" in raw:
        raise ValueError("Binary files cannot be reused for text edits.")
    raw.decode("utf-8")
    return SourceSnapshot(target, sha256(raw).hexdigest())


class ConversationFiles:
    def __init__(self):
        self.identity = None
        self.files = {}
        self.receipt = ""

    @staticmethod
    def stable_identity(identity):
        # Routes such as "/" or "/app" do not identify a conversation.
        if identity and len(identity) == 3 and identity[1] and not identity[1].startswith("/"):
            return identity
        return None

    def sync(self, identity):
        identity = self.stable_identity(identity)
        if identity != self.identity or identity is None:
            self.files.clear()
            self.receipt = ""
        self.identity = identity

    def forget_paths(self, paths):
        paths = set(paths)
        self.files = {
            ref: snapshot for ref, snapshot in self.files.items()
            if snapshot.target.path not in paths
        }

    def forget_workspace(self, workspace_id):
        self.files = {
            ref: snapshot for ref, snapshot in self.files.items()
            if snapshot.target.workspace_id != workspace_id
        }

    def remember(self, snapshot):
        if self.identity is not None:
            self.files[snapshot.reference] = snapshot

    def require(self, workspace, reference, policy):
        if self.identity is None:
            raise ValueError(f"Edit target {reference} was not delivered in a verified conversation; reference <{reference}> again.")
        target = prepare_target(workspace, reference)
        key = f"{target.workspace_id}/{'/'.join(target.parts)}"
        snapshot = self.files.get(key)
        if snapshot is None:
            raise ValueError(f"Edit target {reference} was not delivered by this request or earlier in this conversation; reference <{reference}> again.")
        try:
            policy.assert_unchanged()
            if policy.exclusion_reason(target.path):
                raise ValueError("File is no longer eligible for context.")
            if not snapshot.matches(target, safe_read_bytes(target)):
                raise ValueError("File content or identity changed.")
        except (OSError, ValueError, RuntimeError) as error:
            self.files.pop(key, None)
            raise ValueError(
                f"Cached context for {reference} is stale or no longer eligible; "
                f"send <{reference}> again. ({error})"
            ) from error
        return snapshot

    def prepare_local_edit(self, workspace, reference, policy):
        """Resolve and pin the live source without requiring past delivery.

        Delivery history is advisory: a stale or missing record only changes
        the review notice. Workspace and eligibility checks remain mandatory.
        """
        target = prepare_target(workspace, reference)
        policy.assert_unchanged()
        reason = policy.exclusion_reason(target.path)
        if reason:
            raise ValueError(f"Edit target {reference} is not eligible: {reason}.")
        current = capture_snapshot(workspace, reference)
        previous = self.files.get(current.reference)
        if previous == current:
            return current, ""
        if previous is not None:
            self.files.pop(current.reference, None)
        return current, (
            "The model's file context is not verified against the current local version. "
            "Any MATCH is checked against the live file; review the proposed diff carefully."
        )

    def set_receipt(self, results):
        if self.identity is None:
            return
        if results:
            lines = []
            for item in results:
                lines.append(f"- {item['file']}: {item['status']}")
                skipped = item.get("skipped_operations", ())
                if skipped:
                    lines.append(f"  Applied operations in this file: {item['applied_operations']}.")
                    for operation in skipped:
                        lines.append(
                            f"  Operation #{operation['number']} ({operation['file']}, "
                            f"{operation['operation']}): SKIPPED — {operation['message']}"
                        )
            self.receipt = (
                "PREVIOUS RELAYPILOT EDIT OUTCOME (local application status)\n"
                + "\n".join(lines)
                + "\nOnly the approved, non-skipped operations in APPLIED files are confirmed on disk. "
                "SKIPPED and REJECTED operations were not applied; "
                "for FAILED changes, request fresh file context before relying on them."
            )
        else:
            self.receipt = "PREVIOUS RELAYPILOT EDIT OUTCOME: the previous proposal was not applied."
