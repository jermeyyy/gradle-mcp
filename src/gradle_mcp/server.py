"""MCP Server for running Gradle tasks."""

import json
import os
import signal
import sys
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastmcp import Context, FastMCP, Skill
from fastmcp.exceptions import ToolError
from fastmcp.skills.provider import SkillCatalogProvider
from fastmcp.tools.feedback import FeedbackReport, create_feedback_tool
from fastmcp.utilities.tasks import TaskConfig
from fastmcp_tasks import TasksExtension
from mcp.types import ToolAnnotations
from pydantic import BaseModel

from gradle_mcp import gradle as gradle_module
from gradle_mcp.build_output import shorten
from gradle_mcp.dashboard import DaemonMonitor, DashboardServer, log_store
from gradle_mcp.gradle import (
    CompilationError,  # noqa: F401  (re-exported for external use)
    ErrorInfo,
    FailedTask,  # noqa: F401  (re-exported for external use)
    GradleWrapper,
    TaskWithDescription,
    stop_running_builds,
)
from gradle_mcp.safety import redact_command

# MCP Server instructions for AI agents
MCP_INSTRUCTIONS = """
# *gradle-mcp*

This MCP server provides tools to interact with Gradle projects without using command-line operations.
Use these tools instead of running `./gradlew` or `gradle` commands directly in the terminal.

## Usage Guidelines
- use `list_projects` to explore available projects
- use `list_project_tasks` to see tasks before running them
- Use `run_task` for building, testing, assembling, etc.
- Always use `clean` tool for cleaning operations, never `run_task` with clean tasks
- Use qualified task names (e.g., ':app:build') when targeting specific subprojects
- Pass '--info' or '--debug' in args for verbose output when troubleshooting
- Pass '--offline' in args to build with cached dependencies only, when downloads fail or aren't wanted
- `run_task` and `clean` report progress while they run. Long silent stretches are normal
- Clients that support MCP background tasks can run `run_task` and `clean` in the background
- When a build fails, follow the `fix-gradle-build` skill (`skill://fix-gradle-build/SKILL.md`)
- Pass project properties in args as '-Pname=value'. '-D' accepts common Gradle switches such as
  '-Dorg.gradle.caching=true'. Unsafe names and values are rejected with an explanation

## Available Tools

### Project & Task Management
- `list_projects`: List all Gradle projects in the workspace
- `list_project_tasks`: List available tasks for a project (with optional filtering by group)
- `run_task`: Execute one or more Gradle tasks
- `clean`: Clean build artifacts for a project
- `get_build_log`: Read or search the full output of a recent or running build
- `cancel_build`: Stop a running build. Use it after giving up on a `run_task` or `clean` call,
  because the build may still be running

### Daemon Management
- `daemon_status`: Check the status of running Gradle daemons (memory usage, state, etc.)
- `stop_daemon`: Stop all Gradle daemons (useful for freeing memory or resolving daemon issues)

### Configuration
- `get_gradle_config`: View current Gradle configuration including JVM memory settings and environment

## Troubleshooting Memory Issues

If builds are slow, hanging, or running out of memory:

1. Use `get_gradle_config` to check if JVM args (Xmx, Xms) are properly configured
2. Use `daemon_status` to see running daemons and their memory consumption
3. Use `stop_daemon` to kill all daemons and free up memory
4. Check the web dashboard for real-time visibility into daemon activity

Common memory-related settings in gradle.properties:
- `org.gradle.jvmargs=-Xmx2048m -XX:+HeapDumpOnOutOfMemoryError`
- `org.gradle.daemon=true` (daemon reuses JVM, improving performance)

## Web Dashboard

The MCP server includes a web dashboard for monitoring Gradle activity:

- **Automatic startup**: The dashboard starts automatically when the MCP server runs
- **Access URL**: http://localhost:3333 (or next available port if 3333 is in use)
- **Features**:
  - Real-time daemon status monitoring
  - Running and recent builds with their result, duration and daemon
  - Output of each build
  - Memory usage visualization

Use the dashboard for continuous monitoring during long build sessions.

## Environment Variables

The following environment variables are supported:
- `GRADLE_PROJECT_ROOT`: Root directory of the Gradle project (default: current directory)
- `GRADLE_WRAPPER`: Custom path to Gradle wrapper script (auto-detected if not set)
- `GRADLE_OPTS`: JVM options for the Gradle client (passed to Gradle automatically)
- `JAVA_OPTS`: General Java options (may affect Gradle execution)
- `GRADLE_MCP_FEEDBACK_FILE`: If set, adds a `submit_feedback` tool that appends reports to this file
- `GRADLE_MCP_ALLOWED_PROJECT_PROPERTIES`: Extra `-P` names to allow, comma-separated (`name` or `prefix.*`)
- `GRADLE_MCP_ALLOWED_SYSTEM_PROPERTIES`: Extra `-D` names to allow, comma-separated (`name` or `prefix.*`)
"""

# Initialize FastMCP server
mcp = FastMCP(
    name="gradle-mcp",
    instructions=MCP_INSTRUCTIONS,
    providers=[SkillCatalogProvider([Skill.from_package("gradle_mcp", "skills/fix-gradle-build")])],
)

# Lets clients that support MCP background tasks start a build and poll for its result.
# Task state must outlive a long build, so keep it for longer than the default 15 minutes.
mcp.add_extension(TasksExtension(execution_ttl=timedelta(hours=2)))

# Builds run in the background only if the client asks for it
BUILD_TASK_CONFIG = TaskConfig(mode="optional", poll_interval=timedelta(seconds=3))

READ_ONLY = ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False)


def _save_feedback(report: FeedbackReport) -> None:
    """Append an agent's feedback report to the file in GRADLE_MCP_FEEDBACK_FILE."""
    path = Path(os.environ["GRADLE_MCP_FEEDBACK_FILE"]).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = {"timestamp": datetime.now(UTC).isoformat(), **asdict(report)}
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


if os.getenv("GRADLE_MCP_FEEDBACK_FILE"):
    mcp.add_tool(create_feedback_tool(handler=_save_feedback))

# Global dashboard components
_dashboard_server: DashboardServer | None = None
_daemon_monitor: DaemonMonitor | None = None


def _get_daemon_monitor() -> DaemonMonitor:
    """Get or create the global DaemonMonitor instance.

    Returns:
        DaemonMonitor instance.
    """
    global _daemon_monitor
    if _daemon_monitor is None:
        project_root = os.getenv("GRADLE_PROJECT_ROOT") or os.getcwd()
        _daemon_monitor = DaemonMonitor(project_root)
    return _daemon_monitor


def _start_dashboard() -> str:
    """Start the dashboard server if not already running.

    Returns:
        URL where the dashboard is running.
    """
    global _dashboard_server
    if _dashboard_server is None or not _dashboard_server.is_running:
        daemon_monitor = _get_daemon_monitor()
        _dashboard_server = DashboardServer(daemon_monitor)
        url = _dashboard_server.start()
        return url
    return _dashboard_server.url or "Dashboard already running"


class TaskResult(BaseModel):
    """Result of running a Gradle task."""

    success: bool
    error: ErrorInfo | None = None
    output: str = ""  # What the build printed, without Gradle's own status lines
    omitted_lines: int = 0  # Lines cut from the middle of output to keep it short
    build_id: str | None = None  # Pass to get_build_log to read the full output


def _build_result(result: dict) -> TaskResult:
    """Convert the result of a build to the tool's response."""
    return TaskResult(
        success=result["success"],
        error=result["error"],
        output=result["output"],
        omitted_lines=result["omitted_lines"],
        build_id=result["build_id"],
    )


class BuildLogResult(BaseModel):
    """Part of the output of a build."""

    build_id: str
    task: str
    running: bool
    total_lines: int
    lines: list[str]  # Each starts with its line number, such as "120: > Task :app:test"


def _failure(summary: str) -> TaskResult:
    """Build a failed TaskResult that has only a summary."""
    return TaskResult(
        success=False,
        error=ErrorInfo(summary=summary, failed_tasks=[], compilation_errors=[]),
    )


class DaemonStatusResult(BaseModel):
    """Result of daemon status query."""

    running: bool
    daemons: list[dict]  # List of daemon info
    recently_stopped: list[dict] = []  # PID and reason, such as running out of memory
    error: str | None = None


class GradleConfigResult(BaseModel):
    """Result of Gradle configuration query."""

    jvm_args: str | None
    daemon_enabled: bool | None
    parallel_enabled: bool | None
    caching_enabled: bool | None
    max_workers: int | None
    distribution_url: str | None
    gradle_version: str | None


class ProjectInfo(BaseModel):
    """Information about a Gradle project."""

    name: str
    path: str
    description: str | None = None


class TaskInfo(BaseModel):
    """Information about a Gradle task."""

    name: str
    project: str
    description: str | None = None
    group: str | None = None


class TaskWithDescriptionInfo(BaseModel):
    """Task with its description."""

    name: str
    description: str


class GroupedTasksInfo(BaseModel):
    """Tasks grouped by their group name.

    When include_descriptions is True, tasks contains TaskWithDescriptionInfo objects.
    When include_descriptions is False, tasks contains task name strings.
    """

    group: str
    tasks: list[TaskWithDescriptionInfo] | list[str]


def _get_gradle_wrapper(ctx: Context | None = None) -> GradleWrapper:
    """Get a GradleWrapper instance, optionally using context to determine project root.

    Respects the following environment variables:
    - GRADLE_PROJECT_ROOT: Root directory of Gradle project (default: current directory)
    - GRADLE_WRAPPER: Path to Gradle wrapper script (optional, auto-detected if not set)
    - GRADLE_OPTS: JVM options for the Gradle client (logged for visibility)
    - JAVA_OPTS: General Java options (logged for visibility)

    Args:
        ctx: MCP Context (optional).

    Returns:
        GradleWrapper instance.

    Raises:
        FileNotFoundError: If Gradle wrapper cannot be found.
    """
    import logging

    logger = logging.getLogger(__name__)

    project_root = os.getenv("GRADLE_PROJECT_ROOT") or os.getcwd()
    wrapper_path = os.getenv("GRADLE_WRAPPER")

    # Log environment variables for debugging visibility
    gradle_opts = os.getenv("GRADLE_OPTS")
    java_opts = os.getenv("JAVA_OPTS")

    if gradle_opts:
        logger.debug(f"GRADLE_OPTS is set: {gradle_opts}")
    if java_opts:
        logger.debug(f"JAVA_OPTS is set: {java_opts}")
    if wrapper_path:
        logger.debug(f"GRADLE_WRAPPER is set: {wrapper_path}")

    logger.debug(f"Using project root: {project_root}")

    gradle = GradleWrapper(project_root)

    # If a custom wrapper path is specified, override the auto-detected one
    if wrapper_path:
        wrapper_path_obj = Path(wrapper_path)
        if not wrapper_path_obj.exists():
            raise FileNotFoundError(
                f"Gradle wrapper not found at specified path: {wrapper_path}. "
                "Please verify GRADLE_WRAPPER environment variable."
            )
        gradle.wrapper_script = wrapper_path_obj

    return gradle


@mcp.tool(annotations=READ_ONLY)
async def list_projects(ctx: Context) -> list[ProjectInfo]:
    """List all Gradle projects in the workspace.

    Returns:
        List of Gradle projects.
    """
    try:
        await ctx.info("Listing all Gradle projects")
        gradle = _get_gradle_wrapper(ctx)
        projects = await gradle.list_projects()
        await ctx.info(f"Found {len(projects)} projects: {', '.join(p.name for p in projects)}")
        return [
            ProjectInfo(
                name=p.name,
                path=p.path,
                description=p.description,
            )
            for p in projects
        ]
    except Exception as e:
        raise ToolError(f"Failed to list projects: {e}") from e


@mcp.tool(annotations=READ_ONLY)
async def list_project_tasks(
    project: str | None = None,
    include_descriptions: bool = False,
    group: str | None = None,
    ctx: Context | None = None,
) -> list[GroupedTasksInfo]:
    """List all tasks available in a Gradle project.

    Returns a nested structure grouped by task group. This is more compact
    than a flat list and avoids repeating project/group information for each task.

    Args:
        project: Project path (e.g., ':app' or 'lib:module').
                Use None, empty string, or ':' for root project.
        include_descriptions: If True, include task descriptions in the response.
                             If False, return only task names for a more compact response.
        group: Optional group name to filter tasks (e.g., 'Build', 'Verification').
               Case-insensitive. If not provided, all groups are returned.

    Returns:
        List of grouped tasks. Each group contains a group name and list of tasks.
        If include_descriptions is True, tasks include name and description.
        If include_descriptions is False, tasks are just name strings.
    """
    try:
        if ctx:
            await ctx.info(f"Listing tasks for project: {project or 'root'}")
        gradle = _get_gradle_wrapper(ctx)
        # Normalize root project: None, empty, or ":" all mean root
        project_arg = project if project and project != "" else ":"
        grouped_tasks = await gradle.list_tasks(project_arg, include_descriptions, group)
        if ctx:
            total_tasks = sum(len(g.tasks) for g in grouped_tasks)
            group_info = f" (filtered by group '{group}')" if group else ""
            await ctx.info(
                f"Found {total_tasks} tasks in {len(grouped_tasks)} groups for project {project_arg}{group_info}"
            )

        # Convert to response model
        result = []
        tasks: list[TaskWithDescriptionInfo] | list[str]
        for grouped in grouped_tasks:
            if include_descriptions:
                # Tasks are TaskWithDescription objects
                tasks = [
                    TaskWithDescriptionInfo(name=t.name, description=t.description)
                    for t in grouped.tasks
                    if isinstance(t, TaskWithDescription)
                ]
            else:
                # Tasks are already strings
                tasks = [t for t in grouped.tasks if isinstance(t, str)]

            result.append(GroupedTasksInfo(group=grouped.group, tasks=tasks))

        return result
    except Exception as e:
        raise ToolError(f"Failed to list tasks: {e}") from e


@mcp.tool(
    task=BUILD_TASK_CONFIG,
    # A task can do anything the build defines, such as publishing, so claim no safety here
    annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=True
    ),
)
async def run_task(
    task: str | list[str],
    args: list[str] | None = None,
    timeout_seconds: int | None = None,
    ctx: Context | None = None,
) -> TaskResult:
    """Run one or more Gradle tasks.

    Args:
        task: Task(s) to run. Single task, space-separated tasks, or list of tasks.
              Examples: 'build', ':app:build :core:build', [':core:build', ':app:assemble'].
        args: Optional Gradle arguments (e.g., ['--info', '-x', 'test', '-Pflavor=paid']).
              '-P' accepts the project's own properties with plain values.
              '-D' accepts common Gradle switches and names the server's owner has allowed.
        timeout_seconds: Optional limit. Gradle is stopped if the build takes longer.

    Returns:
        TaskResult with what the build printed in `output`. If it failed, `error` has the reason
        for each failed task, compiler errors and failed tests. Use get_build_log with `build_id`
        for the full output.
    """
    try:
        # Normalize to list - handle space-separated string or list
        if isinstance(task, str):
            tasks = task.split()
        else:
            tasks = task
        task_str = ", ".join(tasks)

        if ctx:
            await ctx.info(f"Running task(s): {task_str}" + (f" with args: {redact_command(args)}" if args else ""))

        gradle = _get_gradle_wrapper(ctx)
        daemon_monitor = _get_daemon_monitor()

        # run_task handles multiple tasks and progress reporting
        result = await gradle.run_task(
            tasks, args, ctx, timeout=timeout_seconds, daemon_monitor=daemon_monitor
        )

        if ctx:
            if result["success"]:
                await ctx.info(f"Task(s) {task_str} completed successfully")
            else:
                await ctx.error(f"Task(s) {task_str} failed", extra={"error": result.get("error")})

        return _build_result(result)
    except ValueError as e:
        # A cleaning task or a blocked argument: tell the agent what to change
        raise ToolError(str(e)) from e
    except Exception as e:
        return _failure(str(e))


@mcp.tool(
    task=BUILD_TASK_CONFIG,
    annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False
    ),
)
async def clean(
    project: str | None = None,
    ctx: Context | None = None,
) -> TaskResult:
    """Clean build artifacts for a Gradle project.

    Args:
        project: Project path (e.g., ':app').
                Use None, empty string, or ':' for root project.

    Returns:
        TaskResult with success status and error message if failed.
    """
    try:
        if ctx:
            await ctx.info(f"Cleaning project: {project or 'root'}")

        gradle = _get_gradle_wrapper(ctx)
        daemon_monitor = _get_daemon_monitor()

        # clean now handles progress reporting internally by parsing Gradle output
        result = await gradle.clean(project, ctx, daemon_monitor=daemon_monitor)

        if ctx:
            if result["success"]:
                await ctx.info(f"Clean completed successfully for project {project or 'root'}")
            else:
                await ctx.error(
                    f"Clean failed for project {project or 'root'}",
                    extra={"error": result.get("error")},
                )

        return _build_result(result)
    except Exception as e:
        return _failure(str(e))


@mcp.tool(annotations=READ_ONLY)
async def daemon_status(ctx: Context | None = None) -> DaemonStatusResult:
    """Get status of Gradle daemon(s).

    Covers daemons of this project's Gradle version. Useful for monitoring daemon health and
    resource usage.

    Returns:
        DaemonStatusResult with each running daemon's PID, status (IDLE or BUSY), version and
        memory in use, and why recent daemons stopped.
    """
    try:
        if ctx:
            await ctx.info("Getting Gradle daemon status")

        gradle = _get_gradle_wrapper(ctx)
        result = await gradle.daemon_status()

        if ctx:
            if result["success"]:
                await ctx.info("Retrieved daemon status successfully")
            else:
                await ctx.error("Failed to get daemon status", extra={"error": result.get("error")})

        daemons = [
            {
                "pid": d.pid,
                "status": d.status,
                "gradle_version": d.gradle_version,
                "memory_mb": result["memory_mb"].get(d.pid),
            }
            for d in result["daemons"]
        ]
        return DaemonStatusResult(
            running=bool(daemons),
            daemons=daemons,
            recently_stopped=[{"pid": d.pid, "reason": d.info} for d in result["stopped"][-5:]],
            error=result["error"],
        )
    except Exception as e:
        return DaemonStatusResult(
            running=False,
            daemons=[],
            error=str(e),
        )


@mcp.tool(
    annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False
    )
)
async def stop_daemon(ctx: Context | None = None) -> TaskResult:
    """Stop all Gradle daemons.

    Stops all running daemons of this project's Gradle version, including busy ones, which ends
    the builds they run. Useful for freeing up memory
    or when experiencing daemon-related issues.

    Returns:
        TaskResult with success status and error message if failed.
    """
    try:
        if ctx:
            await ctx.info("Stopping Gradle daemons")

        gradle = _get_gradle_wrapper(ctx)
        result = await gradle.stop_daemon()

        if ctx:
            if result["success"]:
                await ctx.info("Gradle daemons stopped successfully")
            else:
                await ctx.error("Failed to stop daemons", extra={"error": result.get("error")})

        if result["success"]:
            return TaskResult(success=True, output=result["output"])
        return _failure(result.get("error") or "Failed to stop daemons")
    except Exception as e:
        return _failure(str(e))


@mcp.tool(annotations=READ_ONLY)
async def get_gradle_config(ctx: Context | None = None) -> GradleConfigResult:
    """Get current Gradle configuration including memory settings.

    Returns configuration from gradle.properties and gradle-wrapper.properties
    including JVM args, daemon settings, and Gradle version info.
    Useful for diagnosing memory issues or understanding project configuration.

    Returns:
        GradleConfigResult with JVM args, daemon/parallel/caching settings,
        max workers, distribution URL, and Gradle version.
    """
    try:
        if ctx:
            await ctx.info("Getting Gradle configuration")

        gradle = _get_gradle_wrapper(ctx)
        config = gradle.get_config()

        if ctx:
            await ctx.info("Retrieved Gradle configuration successfully")

        return GradleConfigResult(
            jvm_args=config["jvm_args"],
            daemon_enabled=config["daemon_enabled"],
            parallel_enabled=config["parallel_enabled"],
            caching_enabled=config["caching_enabled"],
            max_workers=config["max_workers"],
            distribution_url=config["distribution_url"],
            gradle_version=config["gradle_version"],
        )
    except Exception as e:
        # Return a result with None values and could log the error
        if ctx:
            await ctx.error("Failed to get Gradle configuration", extra={"error": str(e)})
        # Return empty config - all fields are optional (None)
        return GradleConfigResult(
            jvm_args=None,
            daemon_enabled=None,
            parallel_enabled=None,
            caching_enabled=None,
            max_workers=None,
            distribution_url=None,
            gradle_version=None,
        )


@mcp.tool(annotations=READ_ONLY)
async def get_build_log(
    build_id: str | None = None,
    contains: str | None = None,
    start_line: int | None = None,
    max_lines: int = 200,
) -> BuildLogResult:
    """Read the full output of a recent build, also while it is still running.

    Use it when `omitted_lines` in a result isn't 0, or to search the output of a build.
    The last 20 builds are kept until the server restarts.

    Args:
        build_id: `build_id` from a run_task or clean result. Default: the latest build.
        contains: Return only lines that contain this text, ignoring case.
        start_line: First line number to return. Default: return the last lines.
        max_lines: Maximum number of lines to return, up to 1000.

    Returns:
        BuildLogResult with numbered lines and the total number of lines.
    """
    found = log_store.find_build_log(build_id, contains, start_line, min(max_lines, 1000))
    if found is None:
        raise ToolError(
            f"No log for build '{build_id}'. Only the last {log_store.MAX_KEPT_BUILDS} builds are kept."
            if build_id
            else "No build has run yet."
        )
    log, lines = found
    return BuildLogResult(
        build_id=log.build_id,
        task=log.task,
        running=log.running,
        total_lines=log.total_lines,
        lines=[f"{number}: {shorten(line, 2000)}" for number, line in lines],
    )


@mcp.tool(
    annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False
    )
)
async def cancel_build(build_id: str | None = None) -> str:
    """Stop a running build without stopping the Gradle daemon.

    Use it after you gave up on a run_task or clean call, because some clients only stop waiting
    and leave the build running.

    Args:
        build_id: Build to stop. Default: the only running build.

    Returns:
        What was stopped.
    """
    running = gradle_module.running_builds()
    if build_id is None:
        if len(running) > 1:
            raise ToolError(f"Several builds are running, so pass build_id: {', '.join(running)}")
        if not running:
            return "No build is running."
        build_id = running[0]
    if not await gradle_module.cancel_build(build_id):
        raise ToolError(
            f"Build '{build_id}' isn't running. Running now: {', '.join(running) or 'none'}"
        )
    return f"Stopped {build_id}."


def _stop_builds_on_signal() -> None:
    """Stop running builds when the server is told to exit.

    Without this, Gradle keeps building after the MCP client has stopped the server.
    """

    def handle(signum: int, frame: object) -> None:
        stop_running_builds()
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)

    for name in ("SIGTERM", "SIGHUP"):  # Windows has no SIGHUP
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), handle)


def main() -> None:
    """Run the MCP server."""
    _stop_builds_on_signal()

    # Start the dashboard in the background. Stdout carries MCP messages, so report on stderr
    try:
        dashboard_url = _start_dashboard()
        print(f"🐘 Gradle MCP Dashboard: {dashboard_url}", file=sys.stderr)
    except Exception as e:
        print(f"⚠️  Failed to start dashboard: {e}", file=sys.stderr)

    # Run the MCP server
    mcp.run()


if __name__ == "__main__":
    main()
