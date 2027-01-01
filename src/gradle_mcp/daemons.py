"""Reads the state of Gradle daemons."""

import re
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path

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


class DaemonFinder:
    """Finds the daemon that runs a build.

    Gradle doesn't tell its caller which daemon it picked. But each daemon writes the names of the
    client's environment variables to its own log when it starts a build, so a variable with a
    unique name identifies the daemon, also when several builds run at once. The variable's value
    isn't logged, and the configuration cache ignores variables that the build doesn't read.
    """

    def __init__(self, gradle_user_home: str | Path) -> None:
        """Remember how long the daemon logs are now, so that only what follows is searched.

        Args:
            gradle_user_home: GRADLE_USER_HOME of the build.
        """
        self.variable = f"GRADLE_MCP_BUILD_{uuid.uuid4().hex}"
        self._home = Path(gradle_user_home)
        self._searched = {log: log.stat().st_size for log in self._logs()}

    def _logs(self) -> list[Path]:
        return list(self._home.glob("daemon/*/daemon-*.out.log"))

    def find(self) -> str | None:
        """Get the PID of the daemon that runs the build, or None if none has started it yet."""
        needle = self.variable.encode()
        for log in self._logs():
            start = self._searched.get(log, 0)
            try:
                with log.open("rb") as file:
                    file.seek(start)
                    text = file.read()
            except OSError:  # Deleted or not readable
                continue
            if needle in text:
                return log.name.removeprefix("daemon-").removesuffix(".out.log")
            # The name can be half written, so its possible start is read again next time
            self._searched[log] = start + max(0, len(text) - len(needle))
        return None
