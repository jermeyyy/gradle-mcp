"""Gradle wrapper interface for executing Gradle commands."""

import asyncio
import codecs
import logging
import os
import re
import signal
import subprocess
import sys
import time
from collections import deque
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING

import anyio

from gradle_mcp.build_output import (
    CompilationError,
    ErrorInfo,
    FailedTask,
    condense_output,
    extract_error,
    parse_compilation_errors,
    parse_failed_tasks,
    summarize,
)
from gradle_mcp.daemons import DaemonFinder, parse_daemon_status, read_memory_mb
from gradle_mcp.safety import (
    redact_command,
    split_property_flag,
    validate_property,
    validate_task_name,
)

if TYPE_CHECKING:
    from fastmcp import Context

    from gradle_mcp.dashboard.daemon_monitor import DaemonMonitor

# Import log_store at runtime (not just type checking) for actual logging
_log_store: ModuleType | None
_emit_daemons_changed: Callable[[], None] | None
try:
    from gradle_mcp.dashboard import emit_daemons_changed as _emit_daemons_changed
    from gradle_mcp.dashboard import log_store as _log_store
except ImportError:
    _log_store = None
    _emit_daemons_changed = None

# Configure logger for Gradle output
logger = logging.getLogger("gradle_mcp.gradle")
logger.setLevel(logging.DEBUG)

# Add handler to stderr if not already configured
if not logger.handlers:
    handler = logging.StreamHandler(sys.stderr)
    handler.setLevel(logging.DEBUG)
    formatter = logging.Formatter("%(message)s")
    handler.setFormatter(formatter)
    logger.addHandler(handler)


@dataclass
class GradleProject:
    """Represents a Gradle project."""

    name: str
    path: str
    description: str | None = None


@dataclass
class GradleTask:
    """Represents a Gradle task."""

    name: str
    project: str
    description: str | None = None
    group: str | None = None


@dataclass
class TaskWithDescription:
    """Represents a task with its description."""

    name: str
    description: str


@dataclass
class GroupedTasks:
    """Represents tasks grouped by their group name.

    When include_descriptions is True, tasks is a list of TaskWithDescription.
    When include_descriptions is False, tasks is a list of task names (strings).
    """

    group: str
    tasks: list[TaskWithDescription] | list[str]


# Longest piece of one output line we keep
MAX_LINE_CHARS = 10_000

# How many lines of each stream are kept to work out why a build failed
MAX_KEPT_LINES = 50_000
# How often the daemon logs are searched for a build that just started
DAEMON_SEARCH_SECONDS = 0.5

# How long to wait for the rest of the output once Gradle has exited. A process that the build
# left behind can hold the pipe open forever.
OUTPUT_DRAIN_SECONDS = 2.0

# Listing projects and tasks configures the whole build, and may download Gradle first
QUERY_TIMEOUT_SECONDS = 600
DAEMON_COMMAND_TIMEOUT_SECONDS = 60

# How often a running build checks for progress, and how long it may stay silent
PROGRESS_INTERVAL_SECONDS = 1.0
PROGRESS_HEARTBEAT_SECONDS = 15.0

# How long a cancelled or timed-out build gets to stop before it is killed
TERMINATE_GRACE_SECONDS = 5.0


def _simple_error(summary: str) -> ErrorInfo:
    """Build an ErrorInfo that has only a summary."""
    return ErrorInfo(summary=summary, failed_tasks=[], compilation_errors=[])


# Gradle processes started by this server that haven't exited yet
_running_processes: set[asyncio.subprocess.Process] = set()


# The same for builds only, by build ID, and the builds that cancel_build was called for
_running_builds: dict[str, asyncio.subprocess.Process] = {}
_cancelled_builds: set[str] = set()


def running_builds() -> list[str]:
    """IDs of the builds that are running now, oldest first."""
    return list(_running_builds)


async def cancel_build(build_id: str) -> bool:
    """Stop a running build. The call that started it returns a failed result.

    Returns:
        False if the build isn't running.
    """
    process = _running_builds.get(build_id)
    if process is None:
        return False
    _cancelled_builds.add(build_id)
    await _terminate_build(process)
    return True


def stop_running_builds() -> None:
    """Stop every Gradle process this server started. Safe to call from a signal handler."""
    for process in list(_running_processes):
        _signal_group(process, force=False)


async def _read_lines(stream: asyncio.StreamReader) -> AsyncIterator[str]:
    """Yield decoded lines of any length, cutting very long ones to MAX_LINE_CHARS.

    StreamReader.readline fails on a line over its limit, which would end the whole build.
    """
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    pending = ""
    while chunk := await stream.read(64 * 1024):
        *lines, rest = decoder.decode(chunk).split("\n")
        if lines:
            lines[0] = pending + lines[0]
            pending = rest
        else:
            pending += rest
        for line in lines:
            yield line[:MAX_LINE_CHARS].rstrip()
        pending = pending[:MAX_LINE_CHARS]
    pending += decoder.decode(b"", final=True)
    if pending:
        yield pending[:MAX_LINE_CHARS].rstrip()


class BuildProgress:
    """Tracks how far a Gradle build has come, based on its plain console output.

    Gradle prints a task's line when the task first writes output or finishes, not when it
    starts. So the last line seen doesn't always name the task that is running now.
    """

    TASK_LINE = re.compile(r"^> Task (:\S+)")

    def __init__(self, label: str) -> None:
        """Initialize progress for a build.

        Args:
            label: Task names the build was started with.
        """
        self.tasks_seen = 0
        self.label = label
        self.last_task: str | None = None
        self._started = time.monotonic()

    def observe(self, line: str) -> None:
        """Update progress from one line of Gradle output."""
        if match := self.TASK_LINE.match(line):
            self.tasks_seen += 1
            self.last_task = match.group(1)

    def message(self) -> str:
        """Describe the current state in one short line."""
        elapsed = int(time.monotonic() - self._started)
        if self.last_task is None:
            return f"Running {self.label} ({elapsed}s, no task finished yet)"
        return f"Running {self.label} ({elapsed}s, {self.tasks_seen} tasks, last: {self.last_task})"


async def _report_progress(ctx: "Context", progress: BuildProgress) -> None:
    """Send progress to the client until cancelled.

    Reports at most once per interval while tasks advance, and sends a heartbeat when one task
    runs for long, so clients that time out on silence keep waiting. Gradle doesn't announce how
    many tasks a build has, so no total is sent.
    """
    sent = 0
    reported_tasks = -1
    last_report = 0.0
    while True:
        now = time.monotonic()
        advanced = progress.tasks_seen != reported_tasks
        if advanced or now - last_report >= PROGRESS_HEARTBEAT_SECONDS:
            sent += 1
            reported_tasks = progress.tasks_seen
            last_report = now
            try:
                # The value must grow with every report, also on a heartbeat
                await ctx.report_progress(progress=sent, message=progress.message())
            except Exception as e:
                logger.debug(f"Stopped reporting progress: {e}")
                return
        await asyncio.sleep(PROGRESS_INTERVAL_SECONDS)


def _signal_group(process: asyncio.subprocess.Process, force: bool) -> bool:
    """Signal a build's process group.

    The group holds the wrapper and any children it started. Gradle daemons detach into their own
    session, so they and other builds are not affected.

    Args:
        process: Process started with start_new_session=True, so its PID is the group ID.
        force: Kill instead of asking the processes to stop.

    Returns:
        True if the group still had running processes.
    """
    if sys.platform == "win32":
        if process.returncode is not None:
            return False
        if force:
            process.kill()
        else:
            process.terminate()
        return True
    try:
        os.killpg(process.pid, signal.SIGKILL if force else signal.SIGTERM)
        return True
    except (ProcessLookupError, PermissionError):
        # macOS answers with a permission error when only exited processes are left
        return False


def _group_is_running(process: asyncio.subprocess.Process) -> bool:
    """Check whether a build's wrapper or any of its children still runs."""
    if process.returncode is None:
        return True
    if sys.platform == "win32":
        return False
    try:
        os.killpg(process.pid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False


async def _wait_for_exit(process: asyncio.subprocess.Process) -> None:
    """Wait until a process has exited.

    Process.wait() can also wait for the output pipes to close, depending on the platform and the
    Python version, and a process that the build left behind can hold those open.
    """
    while process.returncode is None:
        await asyncio.sleep(0.05)


async def _terminate_build(process: asyncio.subprocess.Process) -> None:
    """Stop an unfinished build and its child processes, first gracefully and then by force."""
    if not _signal_group(process, force=False):
        return
    # Shielded, because the surrounding call may already be cancelled
    with anyio.CancelScope(shield=True):
        deadline = time.monotonic() + TERMINATE_GRACE_SECONDS
        while _group_is_running(process):
            if time.monotonic() >= deadline:
                logger.warning("Process did not terminate gracefully, killing...")
                _signal_group(process, force=True)
                break
            await asyncio.sleep(0.05)
        await _wait_for_exit(process)


def _classify_gradle_log_level(message: str, is_stderr: bool = False) -> str:
    """Classify the log level of a Gradle output line.

    With --console=plain, Gradle outputs clean text that's easier to parse.
    This function analyzes the message content to determine the appropriate
    log level based on Gradle's standard output patterns.

    Args:
        message: The log message to classify.
        is_stderr: Whether the message came from stderr (used as a hint, not definitive).

    Returns:
        Log level: 'ERROR', 'WARN', 'INFO', or 'DEBUG'.
    """
    msg_stripped = message.strip()

    # Empty lines are just INFO
    if not msg_stripped:
        return "INFO"

    # Task status lines: "> Task :app:build FAILED" -> ERROR
    if msg_stripped.startswith("> Task"):
        if "FAILED" in msg_stripped:
            return "ERROR"
        return "INFO"

    # Gradle failure sections
    if msg_stripped.startswith("FAILURE:") or msg_stripped.startswith("* What went wrong:"):
        return "ERROR"

    # Build result lines
    if "BUILD FAILED" in msg_stripped:
        return "ERROR"
    if "BUILD SUCCESSFUL" in msg_stripped:
        return "INFO"

    # Compilation/execution errors (e.g., "e: file.kt:10:5 error message")
    if msg_stripped.startswith("e:") or msg_stripped.startswith("E:"):
        return "ERROR"

    # Warnings (e.g., "w: file.kt:10:5 warning message")
    if msg_stripped.startswith("w:") or msg_stripped.startswith("W:"):
        return "WARN"

    # Deprecation warnings typically contain these phrases
    msg_lower = msg_stripped.lower()
    if "deprecated" in msg_lower or "deprecation" in msg_lower:
        return "WARN"

    # Explicit error/warning markers from various tools
    if ": error:" in msg_lower or ": error " in msg_lower:
        return "ERROR"
    if ": warning:" in msg_lower or ": warning " in msg_lower:
        return "WARN"

    # Exception stack traces
    if msg_stripped.startswith("Caused by:") or msg_stripped.startswith("at "):
        return "ERROR"
    if "Exception" in msg_stripped and (":" in msg_stripped or "at " in message):
        return "ERROR"

    # Everything else is INFO - don't assume stderr means error
    return "INFO"


async def _record_daemon(finder: DaemonFinder, build_id: str) -> None:
    """Look for the daemon of a running build until it is found, for the dashboard."""
    while _log_store:
        if pid := await asyncio.to_thread(finder.find):
            _log_store.set_build_daemon(build_id, pid)
            return
        await asyncio.sleep(DAEMON_SEARCH_SECONDS)


class GradleWrapper:
    """Interface for executing Gradle commands using the Gradle wrapper."""

    # Cleaning task patterns that should not be allowed in run_task
    CLEANING_TASK_PATTERNS = [
        r"^clean.*",
        r".*clean$",
        r"^cleanBuild.*",
        r"^cleanTest.*",
    ]

    # Gradle accepts shortened task names, such as 'cle' for 'clean' or 'cC' for 'cleanCache'.
    # This matches names whose first or last word is the start of "clean". A name that leaves the
    # word out, such as 'my' for 'myClean', isn't matched: that would need a lookup for every task.
    SHORT_CLEANING_NAME = re.compile(
        r"^[cC]([lL]([eE][aA]?)?)?(?![a-z])"
        r"|(C|(?<![a-zA-Z])c)([lL]([eE][aA]?)?)?$"
    )

    # Allow-list of safe Gradle arguments that can be passed to run_task
    # These are carefully selected to avoid command injection vulnerabilities
    SAFE_GRADLE_ARGS = {
        # Logging options
        "--debug",
        "-d",
        "--info",
        "-i",
        "--warn",
        "-w",
        "--quiet",
        "-q",
        "--stacktrace",
        "-s",
        "--full-stacktrace",
        "-S",
        "--scan",
        "--no-scan",
        # Performance options
        "--build-cache",
        "--no-build-cache",
        "--configure-on-demand",
        "--no-configure-on-demand",
        "--max-workers",
        "--parallel",
        "--no-parallel",
        # Execution options
        "--continue",
        "--dry-run",
        "-m",
        "--offline",
        "--refresh-dependencies",
        "--rerun-tasks",
        "--profile",
        # Task exclusion (safe as it only limits what runs)
        "-x",
        "--exclude-task",
        # Daemon options
        "--daemon",
        "--no-daemon",
    }

    # Dangerous arguments that should never be allowed
    # These can lead to arbitrary code execution or file system access
    DANGEROUS_GRADLE_ARGS = {
        "--init-script",
        "-I",  # Can execute arbitrary Groovy/Kotlin code
        "--settings-file",
        "-c",  # Can load arbitrary settings
        "--build-file",
        "-b",  # Can load arbitrary build files
        "--gradle-user-home",
        "-g",  # Can access arbitrary directories
        "--project-dir",
        "-p",  # Can access arbitrary directories
        "--include-build",  # Can include arbitrary builds
        "--write-verification-metadata",  # Can write files to arbitrary locations
    }

    def __init__(self, project_root: str | None = None) -> None:
        """Initialize Gradle wrapper.

        Args:
            project_root: Root directory of the Gradle project. Defaults to current directory.
        """
        self.project_root = Path(project_root or ".")
        self.wrapper_script = self._find_wrapper_script()
        self._gradle_properties: dict[str, str] | None = None
        self._wrapper_properties: dict[str, str] | None = None

    def _find_wrapper_script(self) -> Path:
        """Find the Gradle wrapper script.

        Returns:
            Path to the gradlew script.

        Raises:
            FileNotFoundError: If Gradle wrapper is not found.
        """
        gradle_wrapper = self.project_root / "gradlew"
        if not gradle_wrapper.exists():
            raise FileNotFoundError(
                f"Gradle wrapper not found at {gradle_wrapper}. "
                "Please ensure gradlew script exists in the project root."
            )
        return gradle_wrapper

    def _read_gradle_properties(self) -> dict[str, str]:
        """Read gradle.properties from project root.

        Parses key=value pairs from the gradle.properties file,
        ignoring comments (lines starting with #) and empty lines.

        Returns:
            Dictionary of property key-value pairs.
            Returns empty dict if file doesn't exist.
        """
        properties_path = self.project_root / "gradle.properties"
        try:
            properties: dict[str, str] = {}
            with open(properties_path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    # Skip empty lines and comments
                    if not line or line.startswith("#"):
                        continue
                    # Parse key=value pairs
                    if "=" in line:
                        key, _, value = line.partition("=")
                        properties[key.strip()] = value.strip()
            return properties
        except FileNotFoundError:
            return {}

    def _read_wrapper_properties(self) -> dict[str, str]:
        """Read gradle-wrapper.properties from gradle/wrapper directory.

        Parses key=value pairs from the gradle-wrapper.properties file,
        ignoring comments (lines starting with #) and empty lines.

        Returns:
            Dictionary of property key-value pairs.
            Returns empty dict if file doesn't exist.
        """
        properties_path = self.project_root / "gradle" / "wrapper" / "gradle-wrapper.properties"
        try:
            properties: dict[str, str] = {}
            with open(properties_path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    # Skip empty lines and comments
                    if not line or line.startswith("#"):
                        continue
                    # Parse key=value pairs
                    if "=" in line:
                        key, _, value = line.partition("=")
                        properties[key.strip()] = value.strip()
            return properties
        except FileNotFoundError:
            return {}

    @property
    def gradle_properties(self) -> dict[str, str]:
        """Lazily load and return gradle.properties.

        Returns:
            Dictionary of property key-value pairs from gradle.properties.
        """
        if self._gradle_properties is None:
            self._gradle_properties = self._read_gradle_properties()
        return self._gradle_properties

    @property
    def wrapper_properties(self) -> dict[str, str]:
        """Lazily load and return gradle-wrapper.properties.

        Returns:
            Dictionary of property key-value pairs from gradle-wrapper.properties.
        """
        if self._wrapper_properties is None:
            self._wrapper_properties = self._read_wrapper_properties()
        return self._wrapper_properties

    def _build_execution_environment(self) -> dict[str, str]:
        """Build the environment dictionary for subprocess execution.

        Creates a proper execution environment by:
        - Starting with a copy of the current environment
        - Setting GRADLE_USER_HOME if not already set

        org.gradle.jvmargs is left to Gradle, which applies it to the daemon. Passing it to the
        client as well would give the client the daemon's heap, and options that claim a resource,
        such as a debugger port, would stop the daemon from starting.

        Returns:
            Complete environment dictionary for subprocess calls.
        """
        env = os.environ.copy()

        # Set GRADLE_USER_HOME if not already set
        if "GRADLE_USER_HOME" not in env:
            gradle_user_home = os.path.expanduser("~/.gradle")
            env["GRADLE_USER_HOME"] = gradle_user_home

        return env

    def _is_cleaning_task(self, task: str) -> bool:
        """Check if a task is a cleaning task.

        Args:
            task: Task name or path to check, e.g. 'cleanTest' or ':app:cleanTest'.

        Returns:
            True if the task is a cleaning task, False otherwise.
        """
        # Only the last part of a path is the task, the rest are projects
        task_lower = task.rsplit(":", 1)[-1].lower()
        for pattern in self.CLEANING_TASK_PATTERNS:
            if re.match(pattern, task_lower):
                return True
        return False

    @classmethod
    def _may_be_short_for_cleaning(cls, task: str) -> bool:
        """Check if Gradle could expand a task name to a cleaning task, such as 'cle' to 'clean'."""
        return cls.SHORT_CLEANING_NAME.search(task.rsplit(":", 1)[-1]) is not None

    async def _find_task_paths(self, task: str, args: list[str], timeout: float) -> list[str]:
        """Ask Gradle which tasks a name stands for, without running them.

        Args:
            task: Task name or path, possibly shortened.
            args: Validated arguments of the build. Those that can change the answer are used here.
            timeout: Timeout in seconds.

        Returns:
            Full task paths. Empty if Gradle would refuse the name as unknown or ambiguous.

        Raises:
            ValueError: If Gradle can't tell, for example because a build script is broken.
            RuntimeError: If the command times out.
        """
        cmd = ["help", "--task", task, "-q", "--console=plain"]
        for i, arg in enumerate(args):
            prop = split_property_flag(arg)
            if prop is not None:
                cmd += args[i : i + 2] if prop[1] is None else [arg]
            elif arg in {"--offline", "--no-daemon"}:
                cmd.append(arg)

        code, stdout, stderr = await self._run_command(cmd, timeout)
        if code == 0:
            # Gradle 9 adds where the task comes from: ":app:clean (registered by plugin ...)"
            paths = re.findall(r"^\s+(:.+?)(?: \(.*\))?\s*$", stdout, re.MULTILINE)
            if paths:
                return paths
        elif re.search(r"(task|project) '[^']*' (is ambiguous|not found) in ", stderr, re.I):
            return []
        raise ValueError(
            f"Could not check whether '{task}' is short for a cleaning task. "
            "Please use the full task name."
        )

    def _validate_gradle_args(self, args: list[str], tasks: list[str] | None = None) -> None:
        """Validate that all provided Gradle arguments are safe.

        This method prevents command injection by ensuring that only safe,
        pre-approved arguments can be passed to Gradle. Any dangerous arguments
        that could lead to arbitrary code execution or file system access are blocked.

        Args:
            args: List of arguments to validate.

        Raises:
            ValueError: If any dangerous or unknown arguments are detected.
        """
        if not args:
            return

        i = 0
        while i < len(args):
            arg = args[i]

            # Properties are checked by name and value (see gradle_mcp.safety)
            prop = split_property_flag(arg)
            if prop is not None:
                flag, name_value = prop
                if name_value is None:
                    i += 1
                    name_value = args[i] if i < len(args) else ""
                validate_property(flag, name_value)
                i += 1
                continue

            # Check if this is a dangerous argument
            if arg in self.DANGEROUS_GRADLE_ARGS:
                raise ValueError(
                    f"Argument '{arg}' is not allowed due to security concerns. "
                    f"It could enable arbitrary code execution or unauthorized file access."
                )

            # Check for dangerous arguments that might be prefix of a longer string
            # This catches both --arg=value and -Xvalue patterns
            for dangerous in self.DANGEROUS_GRADLE_ARGS:
                if arg.startswith(dangerous + "=") or (
                    len(dangerous) == 2 and arg.startswith(dangerous) and len(arg) > 2
                ):
                    raise ValueError(
                        f"Argument '{arg}' is not allowed due to security concerns. "
                        f"It could enable arbitrary code execution or unauthorized file access."
                    )

            # Check if this is a safe argument
            if arg in self.SAFE_GRADLE_ARGS:
                # Some arguments take values, skip the next arg if it doesn't start with -
                if arg in {"--max-workers", "-x", "--exclude-task"}:
                    i += 1  # Skip next arg (the value)
                    if i < len(args) and args[i].startswith("-"):
                        i -= 1  # Actually it was another flag, don't skip
                i += 1
                continue

            # Check for arguments with = syntax (e.g., --max-workers=4)
            base_arg = arg.split("=")[0]
            if base_arg in self.SAFE_GRADLE_ARGS:
                i += 1
                continue

            # Special-case: allow --tests (and --tests=...) only when running test tasks
            if base_arg == "--tests":
                # Allow only if the requested tasks include at least one test task
                if tasks:
                    def _contains_test_task(task_name: str) -> bool:
                        # "test", ":module:test", and per-target ones such as "jvmTest",
                        # "testDebugUnitTest" and "iosSimulatorArm64Test"
                        return "test" in task_name.split(":")[-1].lower()

                    if any(_contains_test_task(t) for t in tasks):
                        # If --tests is provided without '=' the next arg is its value
                        if arg == "--tests":
                            i += 1
                            if i < len(args) and args[i].startswith("-"):
                                i -= 1
                        i += 1
                        continue

                # Not a test task -> reject
                raise ValueError(
                    f"Argument '{arg}' is not in the allow-list of safe Gradle arguments. "
                    f"Allowed arguments are: {', '.join(sorted(self.SAFE_GRADLE_ARGS))}"
                )

            # Unknown argument - reject it for safety
            raise ValueError(
                f"Argument '{arg}' is not in the allow-list of safe Gradle arguments. "
                f"Allowed arguments are: {', '.join(sorted(self.SAFE_GRADLE_ARGS))}"
            )

    def _parse_compilation_errors(self, output: str) -> list[CompilationError]:
        """Parse compiler errors from Gradle output."""
        return parse_compilation_errors(output)

    def _parse_failed_tasks(self, output: str) -> list[FailedTask]:
        """Parse failed tasks, with their reasons, from Gradle output."""
        return parse_failed_tasks(output)

    def _generate_error_summary(
        self,
        failed_tasks: list[FailedTask],
        compilation_errors: list[CompilationError],
    ) -> str:
        """Generate a concise error summary."""
        return summarize(failed_tasks, compilation_errors)

    def _extract_structured_error(
        self,
        stdout: str,
        stderr: str,
        default_message: str = "Task failed",
        started_at: float = 0,
    ) -> ErrorInfo:
        """Extract structured error information from Gradle output."""
        return extract_error(stdout, stderr, default_message, started_at)

    async def _run_command(self, args: list[str], timeout: float) -> tuple[int, str, str]:
        """Run a short Gradle command to its end.

        Gradle is stopped if the command takes too long or the caller is cancelled.

        Args:
            args: Arguments for the Gradle wrapper.
            timeout: Timeout in seconds.

        Returns:
            Exit code, stdout and stderr.

        Raises:
            RuntimeError: If the command times out.
        """
        cmd = [str(self.wrapper_script), *args]
        logger.info(f"Executing: {redact_command(cmd)}")
        process = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(self.project_root),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
            env=self._build_execution_environment(),
        )
        _running_processes.add(process)
        finished = False
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout)
            finished = True
        except TimeoutError:
            raise RuntimeError(
                f"gradlew {' '.join(args)} timed out after {timeout:g} seconds"
            ) from None
        finally:
            if not finished:
                await _terminate_build(process)
            _running_processes.discard(process)
        return (
            process.returncode or 0,
            stdout.decode(errors="replace"),
            stderr.decode(errors="replace"),
        )

    async def _query(self, args: list[str]) -> str:
        """Run a Gradle command that lists something, and return its stdout.

        Raises:
            RuntimeError: If the command fails, with the reason Gradle gave.
        """
        code, stdout, stderr = await self._run_command(args, QUERY_TIMEOUT_SECONDS)
        if code != 0:
            error = extract_error(stdout, stderr, "Gradle failed")
            reasons = error.other_failures or [t.reason for t in error.failed_tasks]
            raise RuntimeError(reasons[0] if reasons else error.summary)
        return stdout

    async def list_projects(self) -> list[GradleProject]:
        """List all Gradle projects in the workspace.

        Returns:
            List of GradleProject objects.

        Raises:
            RuntimeError: If Gradle command fails.
        """
        output = await self._query(["projects", "-q"])

        projects = []
        root_added = False

        for line in output.split("\n"):
            line = line.strip()

            # Add root project (only once)
            if "Root project" in line and not root_added:
                projects.append(
                    GradleProject(
                        name=":", path=str(self.project_root), description="Root project"
                    )
                )
                root_added = True
                continue

            # Look for subproject lines like "+--- Project ':app'" or "Project ':app'"
            # But skip if it's the root project line we already handled
            if "Project '" in line and "Root project" not in line:
                # Extract project name from various formats
                match = re.search(r"Project '([^']+)'", line)
                if match:
                    project_name = match.group(1)
                    # Skip root project if it appears again
                    if project_name != ":":
                        projects.append(
                            GradleProject(
                                name=project_name,
                                path=str(self.project_root),
                            )
                        )

        return projects

    async def list_tasks(
        self,
        project: str = ":",
        include_descriptions: bool = True,
        group: str | None = None,
    ) -> list[GroupedTasks]:
        """List all available tasks for a specific Gradle project.

        Returns a nested structure grouped by task group. When include_descriptions
        is True, each task includes its description. When False, only task names
        are returned for a more compact response.

        Args:
            project: Project name (e.g., ':app'). Use ':' or empty string for root project.
            include_descriptions: If True, include task descriptions. If False, return
                                  only task names for a more compact response.
            group: Optional group name to filter tasks. If provided, only tasks from
                   this group will be returned. Case-insensitive matching.

        Returns:
            List of GroupedTasks objects, each containing a group name and its tasks.
            Tasks are either TaskWithDescription objects (if include_descriptions=True)
            or plain task name strings (if include_descriptions=False).

        Raises:
            RuntimeError: If Gradle command fails.
        """
        # Use tasks --all to get all tasks including inherited ones
        # For root project (: or empty), use just "tasks", for subprojects use "project:tasks"
        is_root = project == ":" or project == "" or project is None
        if not is_root:
            validate_task_name(project)
        task_cmd = "tasks" if is_root else f"{project}:tasks"
        output = await self._query([task_cmd, "--all"])

        # Use dict to group tasks (name and description) by group name, preserving order
        groups: dict[str, list[tuple[str, str]]] = {}
        in_task_section = False
        current_group: str | None = None

        for line in output.split("\n"):
            line_stripped = line.strip()

            # Skip empty lines
            if not line_stripped:
                continue

            # Look for task group headers (end with "tasks")
            if line_stripped.endswith(" tasks") and line_stripped[0].isupper():
                in_task_section = True
                current_group = line_stripped.replace(" tasks", "").strip()
                if current_group not in groups:
                    groups[current_group] = []
                continue

            # Rules come after all tasks
            if line_stripped == "Rules":
                break

            # Skip separators and rules
            if line_stripped.startswith("-") or "Pattern:" in line_stripped:
                continue

            # Stop at help text
            if "To see all tasks" in line_stripped or line_stripped.startswith("BUILD"):
                break

            # Parse task lines when in a task section
            if in_task_section and current_group is not None:
                # Task lines format: "taskName - description", or only the name. The root project's
                # list also names every subproject's tasks (app:build), which are left out.
                if task_match := re.match(r"^([^\s:]+)(?:\s+-\s+(.+))?$", line_stripped):
                    groups[current_group].append((task_match.group(1), task_match.group(2) or ""))

        # Convert to list of GroupedTasks, optionally filtering by group name
        result = []
        tasks: list[TaskWithDescription] | list[str]
        for group_name, task_list in groups.items():
            # Filter by group if specified (case-insensitive)
            if group is not None and group_name.lower() != group.lower():
                continue
            if task_list:
                if include_descriptions:
                    tasks = [TaskWithDescription(name=n, description=d) for n, d in task_list]
                else:
                    tasks = [n for n, _ in task_list]
                result.append(GroupedTasks(group=group_name, tasks=tasks))

        return result

    async def run_task(
        self,
        tasks: str | list[str],
        args: list[str] | None = None,
        ctx: "Context | None" = None,
        timeout: int | None = None,
        daemon_monitor: "DaemonMonitor | None" = None,
    ) -> dict:
        """Run one or more Gradle tasks with real-time progress reporting.

        Args:
            tasks: Task(s) to run. Single string or list of task names.
            args: Additional Gradle arguments. Daemon is enabled by default.
            ctx: Optional FastMCP Context for progress reporting.
            timeout: Optional timeout in seconds. If specified, the task will be
                     terminated if it exceeds this duration.

        Returns:
            Dictionary with 'success' (bool), 'error' (ErrorInfo or None), 'output' (str, what the
            build printed, condensed), 'omitted_lines' (int) and 'build_id' (str, names the full log).

        Raises:
            ValueError: If any task is a cleaning task, or short for one.
            RuntimeError: If looking up a shortened name times out.
        """
        # Normalize to list
        task_list = tasks if isinstance(tasks, list) else [tasks]

        # Check all tasks for option injection and cleaning patterns
        def refuse_cleaning(task: str) -> ValueError:
            return ValueError(
                f"Task '{task}' is a cleaning task and cannot be run via run_task. "
                "Please use the clean tool instead."
            )

        for task in task_list:
            validate_task_name(task)
            if self._is_cleaning_task(task):
                raise refuse_cleaning(task)

        # Validate arguments to prevent command injection
        if args:
            self._validate_gradle_args(args, task_list)

        # What a shortened name stands for depends on the build, so only Gradle can tell
        for task in filter(self._may_be_short_for_cleaning, task_list):
            paths = await self._find_task_paths(task, args or [], timeout or QUERY_TIMEOUT_SECONDS)
            if any(self._is_cleaning_task(path) for path in paths):
                raise refuse_cleaning(task)

        # Build command with all tasks - daemon is enabled by default in Gradle
        # Use --console=plain for clean, parseable output without ANSI codes
        cmd = [str(self.wrapper_script), "--console=plain"] + task_list

        if args:
            cmd.extend(args)

        return await self._run_build(cmd, " ".join(task_list), "Task", ctx, timeout, daemon_monitor)

    async def clean(
        self,
        project: str | None = None,
        ctx: "Context | None" = None,
        timeout: int | None = None,
        daemon_monitor: "DaemonMonitor | None" = None,
    ) -> dict:
        """Run the clean task for a project.

        Args:
            project: Project path (e.g., ':app'). Use ':' or empty string or None for root project.
            ctx: FastMCP context for progress reporting and logging.
            timeout: Optional timeout in seconds. If specified, the task will be
                     terminated if it exceeds this duration.
            daemon_monitor: Optional DaemonMonitor for logging to the dashboard.

        Returns:
            Dictionary with the same keys as `run_task`.

        Raises:
            RuntimeError: If Gradle command fails.
        """
        # Root project if project is None, empty, or ":"
        is_root = project is None or project == "" or project == ":"
        if project and not is_root:
            validate_task_name(project)
        project_arg = "" if is_root else f"{project}:"
        # Build command - daemon is enabled by default
        # Use --console=plain for clean, parseable output without ANSI codes
        cmd = [str(self.wrapper_script), "--console=plain", f"{project_arg}clean"]

        return await self._run_build(
            cmd, f"{project_arg}clean", "Clean", ctx, timeout, daemon_monitor
        )

    async def _run_build(
        self,
        cmd: list[str],
        label: str,
        kind: str,
        ctx: "Context | None",
        timeout: int | None,
        daemon_monitor: "DaemonMonitor | None",
    ) -> dict:
        """Run a Gradle build, streaming its output to the dashboard and progress to the client.

        Args:
            cmd: Full command line to execute.
            label: Task names shown in the dashboard and in progress messages.
            kind: "Task" or "Clean", used in log and error messages.
            ctx: Optional FastMCP Context for progress reporting.
            timeout: Optional timeout in seconds.
            daemon_monitor: Optional DaemonMonitor for logging to the dashboard.

        Returns:
            Dictionary with 'success' (bool), 'error' (ErrorInfo or None), 'output' (str, what the
            build printed, condensed), 'omitted_lines' (int) and 'build_id' (str, names the full log).

        Raises:
            asyncio.CancelledError: If the client cancels the call. Gradle is stopped first.
        """
        logger.info(f"Executing: {redact_command(cmd)}")

        # Track this build in the dashboard
        build_id: str | None = None
        # How the build ended. Stays like this when the client cancels the call
        status = "cancelled"
        env = self._build_execution_environment()
        finder: DaemonFinder | None = None
        if _log_store:
            build_id = _log_store.start_build(label)
            try:
                finder = DaemonFinder(env["GRADLE_USER_HOME"])
                env[finder.variable] = "1"
            except OSError as e:
                logger.debug(f"Can't read the daemon logs: {e}")

        progress = BuildProgress(label)
        started_at = time.time()
        # What each stream printed, and both in the order they arrived
        stdout_lines: deque[str] = deque(maxlen=MAX_KEPT_LINES)
        stderr_lines: deque[str] = deque(maxlen=MAX_KEPT_LINES)
        all_lines: deque[str] = deque(maxlen=MAX_KEPT_LINES)

        def result(error: ErrorInfo | None, ended: str = "failed") -> dict:
            nonlocal status
            status = ended if error else "succeeded"
            output, omitted = condense_output(
                list(all_lines), root=self.project_root, failed=error is not None
            )
            return {
                "success": error is None,
                "error": error,
                "output": output,
                "omitted_lines": omitted,
                "build_id": build_id,
            }

        readers: list[asyncio.Task[None]] = []
        reporter: asyncio.Task[None] | None = None
        daemon_search: asyncio.Task[None] | None = None
        process: asyncio.subprocess.Process | None = None
        finished = False
        try:
            process = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(self.project_root),
                # The server's own stdin carries MCP messages, so Gradle must not inherit it
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                # Own process group, so that stopping the build also stops the wrapper's children
                start_new_session=True,
                env=env,
            )
            _running_processes.add(process)
            if build_id:
                _running_builds[build_id] = process
                if finder:
                    daemon_search = asyncio.create_task(_record_daemon(finder, build_id))

            # Notify dashboard that a task started (may have spawned a new daemon)
            if _emit_daemons_changed:
                try:
                    _emit_daemons_changed()
                except Exception:
                    pass

            if ctx:
                reporter = asyncio.create_task(_report_progress(ctx, progress))

            async def read_stream(
                stream: asyncio.StreamReader, lines: deque[str], is_stderr: bool = False
            ) -> None:
                async for line in _read_lines(stream):
                    lines.append(line)
                    all_lines.append(line)
                    progress.observe(line)
                    if line:
                        logger.debug(line)
                    # Log to shared log_store for dashboard
                    if _log_store:
                        level = _classify_gradle_log_level(line, is_stderr)
                        _log_store.add_log(line, level, build_id)

            assert process.stdout is not None and process.stderr is not None
            readers = [
                asyncio.create_task(read_stream(process.stdout, stdout_lines)),
                asyncio.create_task(read_stream(process.stderr, stderr_lines, True)),
            ]
            try:
                await asyncio.wait_for(_wait_for_exit(process), timeout=timeout or None)
            except TimeoutError:
                message = f"{kind} timed out after {timeout} seconds"
                logger.warning(f"{message}, terminating process...")
                if daemon_monitor:
                    daemon_monitor.add_log("gradle", message, "ERROR")
                await _terminate_build(process)
                await asyncio.wait(readers, timeout=OUTPUT_DRAIN_SECONDS)
                return result(_simple_error(message), "timed_out")
            finished = True
            await asyncio.wait(readers, timeout=OUTPUT_DRAIN_SECONDS)

            if build_id in _cancelled_builds:
                return result(_simple_error(f"{kind} was stopped by cancel_build"), "cancelled")

            if process.returncode == 0:
                logger.info(f"{kind} {label} completed successfully")
                return result(None)

            # Reads test reports from disk, so keep it off the event loop
            error_info = await asyncio.to_thread(
                self._extract_structured_error,
                "\n".join(stdout_lines),
                "\n".join(stderr_lines),
                f"{kind} failed",
                started_at,
            )
            logger.error(f"{kind} {label} failed: {error_info.summary}")
            return result(error_info)

        except Exception as e:
            logger.error(f"{kind} {label} failed with exception: {e}")
            return result(_simple_error(str(e) or type(e).__name__))
        finally:
            # Also runs when the client cancels, so no build is left running unattended
            if reporter:
                reporter.cancel()
            if process:
                if not finished:
                    await _terminate_build(process)
                _running_processes.discard(process)
            for reader in readers:
                reader.cancel()
            if daemon_search:
                daemon_search.cancel()
            if build_id and _log_store:
                # A short build can end before the search saw its daemon
                if finder and process and not _log_store.has_daemon(build_id):
                    _log_store.set_build_daemon(build_id, finder.find())
                _running_builds.pop(build_id, None)
                _cancelled_builds.discard(build_id)
                _log_store.end_build(build_id, status)
            if process and _emit_daemons_changed:
                _emit_daemons_changed()

    async def daemon_status(self) -> dict:
        """Get status of the daemons of this project's Gradle version.

        Returns:
            dict with 'success' bool, 'output' str (raw status), 'daemons' and 'stopped' (lists of
            DaemonStatus), 'memory_mb' (dict of PID to memory in use), and 'error' (str or None).
        """
        status: dict = {"output": "", "daemons": [], "stopped": [], "memory_mb": {}}
        try:
            code, stdout, stderr = await self._run_command(
                ["--status"], DAEMON_COMMAND_TIMEOUT_SECONDS
            )
        except Exception as e:
            logger.error(f"Daemon status failed with exception: {e}")
            return {**status, "success": False, "error": str(e)}

        status["output"] = stdout
        if code != 0:
            error = stderr.strip() or stdout.strip() or "Failed to get daemon status"
            logger.error(f"Daemon status failed: {error}")
            return {**status, "success": False, "error": error}

        found = parse_daemon_status(stdout)
        status["daemons"] = [d for d in found if d.is_running]
        status["stopped"] = [d for d in found if not d.is_running]
        status["memory_mb"] = await asyncio.to_thread(
            read_memory_mb, [d.pid for d in status["daemons"]]
        )
        return {**status, "success": True, "error": None}

    async def stop_daemon(self) -> dict:
        """Stop all daemons of this project's Gradle version.

        Returns:
            dict with 'success' bool, 'output' str (what Gradle said), and 'error' (str or None).
        """
        try:
            code, stdout, stderr = await self._run_command(
                ["--stop"], DAEMON_COMMAND_TIMEOUT_SECONDS
            )
        except Exception as e:
            logger.error(f"Stop daemon failed with exception: {e}")
            return {"success": False, "output": "", "error": str(e)}

        if code != 0:
            error = stderr.strip() or stdout.strip() or "Failed to stop daemons"
            logger.error(f"Stop daemon failed: {error}")
            return {"success": False, "output": stdout, "error": error}
        output, _ = condense_output(stdout.splitlines())
        return {"success": True, "output": output, "error": None}

    def get_config(self) -> dict:
        """Get current Gradle configuration including memory settings.

        Returns:
            dict with:
            - jvm_args: str | None (from gradle.properties org.gradle.jvmargs)
            - daemon_enabled: bool | None (from org.gradle.daemon)
            - parallel_enabled: bool | None (from org.gradle.parallel)
            - caching_enabled: bool | None (from org.gradle.caching)
            - max_workers: int | None (from org.gradle.workers.max)
            - distribution_url: str | None (from wrapper properties)
            - gradle_version: str | None (extracted from distribution URL)
        """

        def parse_bool(value: str | None) -> bool | None:
            """Parse a boolean string value."""
            if value is None:
                return None
            return value.lower() == "true"

        def parse_int(value: str | None) -> int | None:
            """Parse an integer string value."""
            if value is None:
                return None
            try:
                return int(value)
            except ValueError:
                return None

        def extract_gradle_version(distribution_url: str | None) -> str | None:
            """Extract Gradle version from distribution URL.

            Examples:
                - https://services.gradle.org/distributions/gradle-8.5-bin.zip -> 8.5
                - https://services.gradle.org/distributions/gradle-8.5-all.zip -> 8.5
            """
            if distribution_url is None:
                return None
            # Match patterns like gradle-8.5-bin.zip or gradle-8.5-all.zip
            match = re.search(r"gradle-([\d.]+(?:-\w+)?)-(?:bin|all)\.zip", distribution_url)
            if match:
                return match.group(1)
            return None

        gradle_props = self.gradle_properties
        wrapper_props = self.wrapper_properties

        distribution_url = wrapper_props.get("distributionUrl")

        return {
            "jvm_args": gradle_props.get("org.gradle.jvmargs"),
            "daemon_enabled": parse_bool(gradle_props.get("org.gradle.daemon")),
            "parallel_enabled": parse_bool(gradle_props.get("org.gradle.parallel")),
            "caching_enabled": parse_bool(gradle_props.get("org.gradle.caching")),
            "max_workers": parse_int(gradle_props.get("org.gradle.workers.max")),
            "distribution_url": distribution_url,
            "gradle_version": extract_gradle_version(distribution_url),
        }

    def _parse_jvm_args(self, command_line: str) -> list[str]:
        """Parse JVM arguments from a command line string.

        Extracts arguments that start with -X, -D, or --add-opens from the
        process command line.

        Args:
            command_line: The full command line string from the process.

        Returns:
            List of JVM argument strings.
        """
        jvm_args: list[str] = []
        if not command_line:
            return jvm_args

        # Split by whitespace, handling potential null characters
        parts = command_line.replace("\x00", " ").split()

        for part in parts:
            part = part.strip()
            if not part:
                continue
            # JVM args typically start with -X (heap, gc options), -D (system props),
            # or --add-opens (module access)
            if part.startswith(("-Xmx", "-Xms", "-Xss", "-XX:", "-D", "--add-opens", "--add-exports")):
                jvm_args.append(part)

        return jvm_args

    def get_daemon_specific_config(self, pid: str) -> dict:
        """Get configuration specific to a running daemon process.

        Extracts the actual JVM arguments from the running daemon process
        and combines them with the project configuration.

        Args:
            pid: Process ID of the running daemon.

        Returns:
            dict containing:
            - runtime_jvm_args: list[str] (actual JVM args from the running process)
            - All fields from get_config()
        """
        import platform

        jvm_args: list[str] = []

        if platform.system() == "Darwin":  # macOS
            try:
                result = subprocess.run(
                    ["ps", "-p", pid, "-o", "command="],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if result.returncode == 0:
                    jvm_args = self._parse_jvm_args(result.stdout)
            except (subprocess.TimeoutExpired, subprocess.SubprocessError):
                pass
        elif platform.system() == "Linux":
            try:
                with open(f"/proc/{pid}/cmdline") as f:
                    cmdline = f.read()
                    jvm_args = self._parse_jvm_args(cmdline)
            except (FileNotFoundError, PermissionError, OSError):
                pass
        elif platform.system() == "Windows":
            # Windows: use wmic to get command line
            try:
                result = subprocess.run(
                    ["wmic", "process", "where", f"ProcessId={pid}", "get", "CommandLine"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if result.returncode == 0:
                    # Skip header line
                    lines = result.stdout.strip().split("\n")
                    if len(lines) > 1:
                        jvm_args = self._parse_jvm_args(lines[1])
            except (subprocess.TimeoutExpired, subprocess.SubprocessError):
                pass

        return {
            "runtime_jvm_args": jvm_args,
            **self.get_config()
        }
