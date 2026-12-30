"""Simple shared log storage for Gradle build output."""

from collections import OrderedDict, deque
from dataclasses import dataclass, field
from datetime import datetime
from threading import Lock
from typing import Any

# Module-level shared storage - this will be shared across all imports
_logs: deque = deque(maxlen=5000)
_log_counter = 0  # ID of the newest entry, never reset, so a page can tell old entries from new
_lock = Lock()

# Track active builds
_active_builds: dict[str, dict[str, Any]] = {}  # build_id -> {task, start_time, ...}
_build_counter = 0

# Output of the most recent builds, so an agent can read what a tool result left out
MAX_KEPT_BUILDS = 10
MAX_BUILD_LINES = 50_000


@dataclass
class BuildLog:
    """Output of one build."""

    build_id: str
    task: str
    running: bool = True
    total_lines: int = 0
    lines: deque[str] = field(default_factory=lambda: deque(maxlen=MAX_BUILD_LINES))

    @property
    def first_line(self) -> int:
        """Number of the oldest line still kept, counting from 1."""
        return self.total_lines - len(self.lines) + 1


_build_logs: OrderedDict[str, BuildLog] = OrderedDict()


def start_build(task: str) -> str:
    """Mark a build as started.
    
    Args:
        task: The task(s) being run.
        
    Returns:
        Build ID for tracking.
    """
    global _build_counter
    with _lock:
        _build_counter += 1
        build_id = f"build_{_build_counter}"
        _active_builds[build_id] = {
            "id": build_id,
            "task": task,
            "start_time": datetime.now().isoformat(),
        }
        _build_logs[build_id] = BuildLog(build_id, task)
        for old_id in list(_build_logs)[:-MAX_KEPT_BUILDS]:
            if not _build_logs[old_id].running:
                del _build_logs[old_id]
    
    # Notify dashboard
    _emit_builds_update()
    return build_id


def end_build(build_id: str) -> None:
    """Mark a build as completed.
    
    Args:
        build_id: The build ID from start_build.
    """
    with _lock:
        if build_id in _active_builds:
            del _active_builds[build_id]
        if build_id in _build_logs:
            _build_logs[build_id].running = False
    
    # Notify dashboard
    _emit_builds_update()


def get_active_builds() -> list[dict[str, Any]]:
    """Get list of active builds.
    
    Returns:
        List of active build dictionaries.
    """
    with _lock:
        return list(_active_builds.values())


def find_build_log(
    build_id: str | None = None,
    contains: str | None = None,
    start_line: int | None = None,
    max_lines: int = 200,
) -> tuple[BuildLog, list[tuple[int, str]]] | None:
    """Read lines of a recent build's output.

    Args:
        build_id: Build to read, or None for the latest one.
        contains: Return only lines with this text, ignoring case.
        start_line: First line number to return. Without it, the last lines are returned.
        max_lines: Maximum number of lines to return.

    Returns:
        A copy of the build's details without its lines, and the numbered lines. None if the build
        is unknown.
    """
    with _lock:
        if build_id is None:
            build_id = next(reversed(_build_logs), None)
        log = _build_logs.get(build_id) if build_id else None
        if log is None:
            return None
        numbered = list(enumerate(log.lines, log.first_line))
        details = BuildLog(log.build_id, log.task, log.running, log.total_lines)

    if start_line is not None:
        numbered = [(number, line) for number, line in numbered if number >= start_line]
    if contains:
        needle = contains.lower()
        numbered = [(number, line) for number, line in numbered if needle in line.lower()]
    if max_lines <= 0:
        return details, []
    return details, numbered[-max_lines:] if start_line is None else numbered[:max_lines]


def _emit_builds_update() -> None:
    """Emit builds update via WebSocket."""
    try:
        from .app import emit_builds_changed
        emit_builds_changed()
    except Exception:
        pass


def add_log(message: str, level: str = "INFO", build_id: str | None = None) -> None:
    """Add a log entry.
    
    Args:
        message: Log message.
        level: Log level (INFO, ERROR, WARN, DEBUG).
        build_id: Build that printed the message.
    """
    if build_id:
        with _lock:
            if log := _build_logs.get(build_id):
                log.total_lines += 1
                log.lines.append(message)

    if not message.strip():
        return
    
    global _log_counter
    with _lock:
        _log_counter += 1
        _logs.append(
            {
                "id": _log_counter,
                "timestamp": datetime.now().isoformat(),
                "level": level,
                "message": message,
                "build_id": build_id,
            }
        )
    
    # Let open log pages know, in batches
    try:
        from .app import schedule_log_batch
        schedule_log_batch()
    except Exception:
        pass  # Ignore if socketio not available


def get_logs(limit: int = 500, after_id: int = 0) -> list[dict[str, Any]]:
    """Get recent logs.
    
    Args:
        limit: Maximum number of log entries to return.
        after_id: Return only entries newer than the one with this ID.
        
    Returns:
        List of log entry dictionaries.
    """
    with _lock:
        logs = list(_logs)
    if after_id:
        logs = [entry for entry in logs if entry["id"] > after_id]
    return logs[-limit:] if len(logs) > limit else logs


def clear_logs() -> None:
    """Clear all logs."""
    with _lock:
        _logs.clear()


def log_count() -> int:
    """Get the number of logs."""
    with _lock:
        return len(_logs)
