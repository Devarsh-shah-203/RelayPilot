"""Private, session-scoped delivery diagnostics, outside the terminal UI."""
from contextlib import contextmanager
import logging
import os
from pathlib import Path
from uuid import uuid4

from attachments.eligibility import RootWorkspace
from files.safe_paths import prepare_target, _parent, _leaf


@contextmanager
def delivery_diagnostics(project_root):
    """Keep upload diagnostics and runtime exceptions out of the TUI.

    Create a unique log within the already-excluded .relaypilot directory;
    failure to create a diagnostic file must not prevent a request.
    """
    stream = None
    handler = logging.NullHandler()
    try:
        filename = f"relaypilot-{uuid4().hex[:16]}.log"
        target = prepare_target(RootWorkspace(Path(project_root)),
            "1/.relaypilot/logs/" + filename, selected_workspace_id=1, creating=True)
        with _parent(target, create=True) as parent:
            descriptor = _leaf(target, parent, write=True, create=True)
            try:
                if os.name != "nt":
                    os.fchmod(descriptor, 0o600)
                stream = os.fdopen(descriptor, "w", encoding="utf-8")
            except BaseException:
                os.close(descriptor)
                raise
        handler = logging.StreamHandler(stream)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    except (OSError, ValueError, RuntimeError):
        if stream is not None:
            stream.close()
            stream = None
    loggers = [logging.getLogger(name) for name in
               ("application.gateway_service", "runtime.gateway_runtime")]
    previous = [(logger.level, logger.propagate) for logger in loggers]
    for logger in loggers:
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    try:
        yield
    finally:
        for logger, (level, propagate) in zip(loggers, previous):
            logger.removeHandler(handler)
            logger.setLevel(level)
            logger.propagate = propagate
        handler.close()
        if stream is not None:
            stream.close()
