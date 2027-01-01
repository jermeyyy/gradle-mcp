"""Simple shared log storage for Gradle build output."""

import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field, replace
from datetime import datetime
from itertools import takewhile
from threading import Lock
from typing import Any, NamedTuple

# How many builds are kept, with their output, for the dashboard and for get_build_log
MAX_KEPT_BUILDS = 20
MAX_BUILD_LINES = 50_000


class LogEntry(NamedTuple):
    """One printed line."""

    id: int
    timestamp: float
    level: str
    message: str
    build_id: str | None

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary for JSON serialization."""
        return {
            **self._asdict(),
            "timestamp": datetime.fromtimestamp(self.timestamp).astimezone().isoformat(),
        }


@dataclass
class BuildLog:
    """A build and its output."""

    build_id: str
    task: str
    status: str = "running"  # Then succeeded, failed, timed_out or cancelled
    start_time: float = field(default_factory=time.time)
    duration: float | None = None  # Seconds, known once the build ended
    daemon_pid: str | None = None  # None as long as it is unknown
    total_lines: int = 0
    lines: deque[LogEntry] = field(default_factory=lambda: deque(maxlen=MAX_BUILD_LINES))

    @property
    def running(self) -> bool:
        """Whether the build hasn't ended yet."""
        return self.status == "running"

    @property
    def first_line(self) -> int:
        """Number of the oldest line still kept, counting from 1."""
        return self.total_lines - len(self.lines) + 1

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary for JSON serialization, without the output."""
        return {
            "id": self.build_id,
            "task": self.task,
            "status": self.status,
            "start_time": datetime.fromtimestamp(self.start_time).astimezone().isoformat(),
            "duration": self.duration,
            "daemon_pid": self.daemon_pid,
        }


# Module-level shared storage - this will be shared across all imports
_logs: deque[LogEntry] = deque(maxlen=5000)  # Output of all builds together
_log_counter = 0  # ID of the newest entry, never reset, so a page can tell old entries from new
_lock = Lock()
_build_logs: OrderedDict[str, BuildLog] = OrderedDict()
_build_counter = 0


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
        _build_logs[build_id] = BuildLog(build_id, task)
        for old_id in list(_build_logs)[:-MAX_KEPT_BUILDS]:
            if not _build_logs[old_id].running:
                del _build_logs[old_id]

    # Notify dashboard
    _emit_builds_update()
    return build_id


def end_build(build_id: str, status: str) -> None:
    """Mark a build as completed.

    Args:
        build_id: The build ID from start_build.
        status: How it ended: succeeded, failed, timed_out or cancelled.
    """
    with _lock:
        if build := _build_logs.get(build_id):
            build.status = status
            build.duration = max(0.0, time.time() - build.start_time)

    # Notify dashboard
    _emit_builds_update()


def has_daemon(build_id: str) -> bool:
    """Check if the daemon that runs a build is known."""
    with _lock:
        build = _build_logs.get(build_id)
        return build is not None and build.daemon_pid is not None


def set_build_daemon(build_id: str, pid: str | None) -> None:
    """Record which daemon runs a build.

    Args:
        build_id: The build ID from start_build.
        pid: PID of the daemon, or None if it couldn't be found.
    """
    with _lock:
        build = _build_logs.get(build_id)
        if build is None or build.daemon_pid == pid:
            return
        build.daemon_pid = pid
    _emit_builds_update()


def get_builds() -> list[dict[str, Any]]:
    """Get the running and the recently finished builds, newest first."""
    with _lock:
        return [build.to_dict() for build in reversed(_build_logs.values())]


def get_build(build_id: str) -> dict[str, Any] | None:
    """Get one build, or None if it is unknown or no longer kept."""
    with _lock:
        build = _build_logs.get(build_id)
        return build.to_dict() if build else None


def get_active_builds() -> list[dict[str, Any]]:
    """Get the builds that are running, newest first."""
    return [build for build in get_builds() if build["status"] == "running"]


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
        numbered = [(n, entry.message) for n, entry in enumerate(log.lines, log.first_line)]
        details = replace(log, lines=deque())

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
    global _log_counter
    with _lock:
        _log_counter += 1
        entry = LogEntry(_log_counter, time.time(), level, message, build_id)
        if build_id and (build := _build_logs.get(build_id)):
            build.total_lines += 1
            build.lines.append(entry)
        if not message.strip():
            return
        _logs.append(entry)

    # Let open log pages know, in batches
    try:
        from .app import schedule_log_batch
        schedule_log_batch()
    except Exception:
        pass  # Ignore if socketio not available


def get_logs(
    limit: int = 500, after_id: int = 0, build_id: str | None = None
) -> list[dict[str, Any]]:
    """Get recent logs, without blank lines.

    Args:
        limit: Maximum number of log entries to return.
        after_id: Return only entries newer than the one with this ID.
        build_id: Return only the output of this build. Without it, builds are mixed.

    Returns:
        List of log entry dictionaries.
    """
    with _lock:
        if build_id is None:
            source = _logs
        elif build := _build_logs.get(build_id):
            source = build.lines
        else:
            return []
        new = list(takewhile(lambda entry: entry.id > after_id, reversed(source)))
    new = [entry for entry in new if entry.message.strip()]
    return [entry.to_dict() for entry in reversed(new[:limit])]


def clear_logs() -> None:
    """Clear the logs of all builds together. Each build keeps its own output."""
    with _lock:
        _logs.clear()


def log_count() -> int:
    """Get the number of logs."""
    with _lock:
        return len(_logs)
