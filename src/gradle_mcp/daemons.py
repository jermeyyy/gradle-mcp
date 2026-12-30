"""Reads the state of Gradle daemons."""

import re
import subprocess
from dataclasses import dataclass

_STATUS_LINE = re.compile(r"^\s*(\d+)\s+([A-Z_]+)\s*(.*)$")
_VERSION = re.compile(r"^\d+\.\d\S*$")


@dataclass
class DaemonStatus:
    """One line of `gradlew --status`."""

    pid: str
    status: str  # IDLE, BUSY, CANCELED, STOPPED, ...
    info: str  # Gradle version of a running daemon, or why a daemon stopped

    @property
    def is_running(self) -> bool:
        """Whether the daemon still exists. Gradle also lists daemons that stopped recently."""
        return self.status != "STOPPED"

    @property
    def gradle_version(self) -> str | None:
        """Gradle version, known only for running daemons."""
        return self.info if _VERSION.match(self.info) else None


def parse_daemon_status(output: str) -> list[DaemonStatus]:
    """Parse the output of `gradlew --status`, including recently stopped daemons."""
    return [
        DaemonStatus(pid=match[1], status=match[2], info=match[3].strip().strip("()"))
        for line in output.splitlines()
        if (match := _STATUS_LINE.match(line))
    ]


def read_memory_mb(pids: list[str]) -> dict[str, int]:
    """Read how much memory processes use now. Leaves out those that can't be read."""
    if not pids:
        return {}
    try:
        result = subprocess.run(
            ["ps", "-o", "pid=,rss=", "-p", ",".join(pids)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):  # No ps, such as on Windows
        return {}
    rows = (line.split() for line in result.stdout.splitlines())
    return {row[0]: int(row[1]) // 1024 for row in rows if len(row) == 2 and row[1].isdigit()}
