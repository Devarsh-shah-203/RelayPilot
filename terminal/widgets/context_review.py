"""One persistent, collapsed-by-default attachment inventory per request."""
from pathlib import PurePosixPath

from textual.containers import Vertical
from textual.widgets import Collapsible, Static


class ContextReview(Vertical):
    DEFAULT_CSS = """
    ContextReview { height: auto; width: 100%; margin: 0 1 1 1; }
    ContextReview Collapsible { height: auto; background: transparent; }
    ContextReview .context-files { height: auto; color: #a5afbd; padding: 0 1; }
    """

    def __init__(self, event):
        super().__init__()
        self.event = event

    def _title(self):
        e = self.event
        count = len(e.files)
        workspaces = sorted({label.split('/')[0] for label, _ in e.files if label.split('/')[0].isdigit()}, key=int)
        details = []
        if e.archive_name:
            details.append("1 ZIP attachment")
        elif e.attachment_count:
            details.append(f"{e.attachment_count} attachment(s)")
        if workspaces:
            details.append("Workspace " + ", ".join(workspaces))
        if any(label.startswith('.ai/') for label, _ in e.files):
            details.append("Memory")
        return f"Context — {count} file{'s' if count != 1 else ''} · {e.stage}" + (" · " + " · ".join(details) if details else "")

    def _details(self):
        groups = {}
        for label, status in self.event.files:
            root, _, relative = label.partition('/')
            heading = "Memory (.ai)" if root == '.ai' else f"Workspace {root}"
            path = PurePosixPath(relative)
            directory = str(path.parent)
            groups.setdefault(heading, {}).setdefault(directory, []).append((path.name, status))
        lines = []
        for heading, directories in groups.items():
            lines.append(heading)
            for directory, files in directories.items():
                if directory != '.':
                    lines.append(f"  {directory}/")
                for name, status in files:
                    lines.append(f"    {name} · {status}")
        return "\n".join(lines)

    def compose(self):
        with Collapsible(title=self._title(), collapsed=True):
            yield Static(self._details(), classes="context-files", markup=False)

    def update_delivery(self, event):
        self.event = event
        self.query_one(Collapsible).title = self._title()
        self.query_one('.context-files', Static).update(self._details())

    def finish_pending(self, stage):
        if self.event.stage in {"Selected", "Preparing ZIP", "Uploading", "Uploading ZIP"}:
            from dataclasses import replace
            self.update_delivery(replace(self.event, stage=stage,
                                         files=tuple((name, "Not delivered") for name, _ in self.event.files)))
