"""Tests for the MCP server, run through a real MCP client."""

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from fastmcp_tasks import call_tool_task

from gradle_mcp import gradle as gradle_module
from gradle_mcp.dashboard import log_store
from gradle_mcp.server import mcp

# Stands in for the Gradle wrapper. `exec` keeps the PID, as the real wrapper does.
FAKE_GRADLEW = """#!/bin/sh
echo $$ > gradlew.pid
case "$*" in
  *nested*) sleep 60 & echo $! > child.pid; wait ;;
  *slow*) echo "> Task :app:slow"; exec sleep 60 ;;
  *broken*)
    echo "> Task :app:broken FAILED"
    echo "e: file:///src/Main.kt:3:7 Unresolved reference 'foo'."
    echo "BUILD FAILED" >&2; exit 1 ;;
  *longline*) head -c 200000 /dev/zero | tr '\\0' 'x'; echo; exit 0 ;;
  *stdin*) cat; exit 0 ;;
  *leaves*) sleep 30 & echo "left a child"; exit 0 ;;
  *noisy*) seq -f "line %g" 1 3000; exit 0 ;;
  *--status*) echo "   PID STATUS   INFO"; echo " $$ IDLE     8.14"
    echo " 7 STOPPED  (after running out of JVM memory)" ;;
  *--stop*) echo "cannot stop" >&2; exit 1 ;;
  *projects*) sleep 1; echo "Root project 'demo'"; echo "+--- Project ':app'" ;;
  *) echo "> Task :app:one"; sleep 0.3; echo "> Task :app:two"; sleep 0.3 ;;
esac
"""


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A project whose wrapper is the fake one."""
    wrapper = tmp_path / "gradlew"
    wrapper.write_text(FAKE_GRADLEW)
    wrapper.chmod(0o755)
    monkeypatch.setenv("GRADLE_PROJECT_ROOT", str(tmp_path))
    monkeypatch.delenv("GRADLE_WRAPPER", raising=False)
    monkeypatch.setattr(gradle_module, "PROGRESS_INTERVAL_SECONDS", 0.05)
    return tmp_path


async def _wait_until(condition, timeout: float = 8) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition not met in time"
        await asyncio.sleep(0.05)


def _is_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


async def test_tools_describe_their_effects():
    async with Client(mcp) as client:
        tools = {t.name: t for t in await client.list_tools()}
    read_only = {name for name, t in tools.items() if t.annotations.read_only_hint}
    assert read_only == {
        "list_projects",
        "list_project_tasks",
        "daemon_status",
        "get_gradle_config",
        "get_build_log",
    }
    assert tools["clean"].annotations.destructive_hint
    assert "description" in tools["run_task"].input_schema["properties"]["task"]
    # Only offered when GRADLE_MCP_FEEDBACK_FILE is set
    assert "submit_feedback" not in tools


async def test_run_task_reports_each_step(project: Path):
    """Clients without background tasks get progress while the call is open."""
    updates: list[tuple[float, str]] = []

    async def on_progress(progress: float, total: float | None, message: str | None) -> None:
        updates.append((progress, message or ""))

    async with Client(mcp, mode="legacy") as client:
        result = await client.call_tool("run_task", {"task": "build"}, progress_handler=on_progress)

    assert result.data.success
    values = [value for value, _ in updates]
    assert values == sorted(set(values))
    assert any(":app:one" in message for _, message in updates)
    assert any(":app:two" in message for _, message in updates)


async def test_heartbeat_during_a_silent_task(project: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(gradle_module, "PROGRESS_HEARTBEAT_SECONDS", 0.1)
    updates: list[str] = []

    async def on_progress(progress: float, total: float | None, message: str | None) -> None:
        updates.append(message or "")

    async with Client(mcp, mode="legacy") as client:
        await client.call_tool("run_task", {"task": "build"}, progress_handler=on_progress)
    assert len([m for m in updates if ":app:two" in m]) >= 2


async def test_failed_build_returns_structured_error(project: Path):
    async with Client(mcp) as client:
        result = await client.call_tool("run_task", {"task": "broken"})
    assert not result.data.success
    error = result.structured_content["error"]
    assert error["failed_tasks"][0]["name"] == ":app:broken"
    assert error["compilation_errors"][0]["line"] == 3


async def test_blocked_requests_say_what_to_do(project: Path):
    async with Client(mcp) as client:
        for task in ("clean", ":app:cleanTest", ["build", ":app:cleanTest"]):
            with pytest.raises(ToolError, match="use the clean tool"):
                await client.call_tool("run_task", {"task": task})
        with pytest.raises(ToolError, match="not allowed"):
            await client.call_tool("run_task", {"task": "build", "args": ["--init-script", "x"]})


async def test_stop_daemon_failure_is_reported(project: Path):
    async with Client(mcp) as client:
        result = await client.call_tool("stop_daemon", {})
    assert not result.data.success
    assert "cannot stop" in result.structured_content["error"]["summary"]


async def test_timeout_returns_structured_error(project: Path):
    result = await gradle_module.GradleWrapper(str(project)).run_task("slow", timeout=1)
    assert result["error"].summary == "Task timed out after 1 seconds"
    assert not _is_alive(int((project / "gradlew.pid").read_text()))
    assert log_store.get_active_builds() == []


async def test_long_output_line_does_not_fail_the_build(project: Path):
    async with Client(mcp) as client:
        result = await client.call_tool("run_task", {"task": "longline"})
    assert result.data.success


async def test_output_is_short_but_the_full_log_can_be_read(project: Path):
    async with Client(mcp) as client:
        result = (await client.call_tool("run_task", {"task": "noisy"})).structured_content
        assert result["output"].startswith("line 1\n") and result["output"].endswith("line 3000")
        assert len(result["output"]) < 5000
        assert result["omitted_lines"] > 2000

        async def read(**arguments) -> list[str]:
            arguments = {"build_id": result["build_id"], **arguments}
            return (await client.call_tool("get_build_log", arguments)).structured_content["lines"]

        assert await read(start_line=1500, max_lines=2) == ["1500: line 1500", "1501: line 1501"]
        assert await read(contains="LINE 2999") == ["2999: line 2999"]
        assert await read(max_lines=1) == ["3000: line 3000"]
        with pytest.raises(ToolError, match="Only the last 20 builds"):
            await read(build_id="build_0")


async def test_process_left_behind_does_not_hang_the_build(project: Path):
    async with Client(mcp) as client:
        started = time.monotonic()
        result = await client.call_tool("run_task", {"task": "leaves"})
    assert time.monotonic() - started < 10
    assert result.data.success
    assert result.data.output == "left a child"


async def test_daemon_status_separates_stopped_daemons(project: Path):
    async with Client(mcp) as client:
        status = (await client.call_tool("daemon_status", {})).structured_content
    assert status["running"]
    assert [d["gradle_version"] for d in status["daemons"]] == ["8.14"]
    assert status["recently_stopped"] == [{"pid": "7", "reason": "after running out of JVM memory"}]


async def test_run_task_timeout(project: Path):
    async with Client(mcp) as client:
        result = await client.call_tool("run_task", {"task": "slow", "timeout_seconds": 1})
    assert result.structured_content["error"]["summary"] == "Task timed out after 1 seconds"


async def test_listing_projects_does_not_block_other_calls(project: Path):
    async with Client(mcp) as client:
        listing = asyncio.create_task(client.call_tool("list_projects", {}))
        await asyncio.sleep(0.2)
        await client.call_tool("get_gradle_config", {})
        assert not listing.done()
        assert len((await listing).data) == 2


async def test_cancelled_call_stops_gradle(project: Path):
    pid_file = project / "gradlew.pid"
    async with Client(mcp, mode="legacy") as client:
        call = asyncio.create_task(client.call_tool("run_task", {"task": "slow"}))
        await _wait_until(lambda: pid_file.exists() and pid_file.read_text().strip())
        pid = int(pid_file.read_text())
        call.cancel()
        await _wait_until(lambda: not _is_alive(pid))
        await _wait_until(lambda: log_store.get_active_builds() == [])


async def test_cancel_build_stops_what_a_default_client_leaves_running(project: Path):
    """FastMCP's client only stops polling when a call that became a task is cancelled."""
    pid_file = project / "gradlew.pid"
    async with Client(mcp) as client:
        call = asyncio.create_task(client.call_tool("run_task", {"task": "slow"}))
        await _wait_until(lambda: pid_file.exists() and pid_file.read_text().strip())
        pid = int(pid_file.read_text())
        call.cancel()
        result = await client.call_tool("cancel_build", {})
        assert result.data.startswith("Stopped build_")
        await _wait_until(lambda: not _is_alive(pid))
        await _wait_until(lambda: log_store.get_active_builds() == [])
        assert (await client.call_tool("cancel_build", {})).data == "No build is running."
        with pytest.raises(ToolError, match="isn't running"):
            await client.call_tool("cancel_build", {"build_id": "build_0"})


async def test_cancelled_build_reports_why_it_failed(project: Path):
    build = asyncio.create_task(gradle_module.GradleWrapper(str(project)).run_task("slow"))
    await _wait_until(gradle_module.running_builds)
    assert await gradle_module.cancel_build(gradle_module.running_builds()[0])
    assert (await build)["error"].summary == "Task was stopped by cancel_build"


async def test_cancel_stops_children_of_a_wrapper_without_exec(project: Path):
    child_file = project / "child.pid"
    build = asyncio.create_task(gradle_module.GradleWrapper(str(project)).run_task("nested"))
    await _wait_until(lambda: child_file.exists() and child_file.read_text().strip())
    child = int(child_file.read_text())
    build.cancel()
    with pytest.raises(asyncio.CancelledError):
        await build
    await _wait_until(lambda: not _is_alive(child))
    assert log_store.get_active_builds() == []


async def test_build_runs_in_background_and_reports_status(project: Path):
    async with Client(mcp) as client:
        started = time.monotonic()
        task = await call_tool_task(client, "run_task", {"task": "slow"})
        assert time.monotonic() - started < 2

        async def reports_current_task() -> bool:
            return ":app:slow" in ((await task.status()).status_message or "")

        while not await reports_current_task():
            assert time.monotonic() - started < 8
            await asyncio.sleep(0.05)
        # The server stays usable during the build
        await client.call_tool("get_gradle_config", {})

        pid = int((project / "gradlew.pid").read_text())
        await task.cancel()
        await _wait_until(lambda: not _is_alive(pid))
        await _wait_until(lambda: log_store.get_active_builds() == [])


async def test_background_build_returns_result(project: Path):
    async with Client(mcp) as client:
        task = await call_tool_task(client, "run_task", {"task": "broken"})
        result = await task.result()
    assert result.structured_content["error"]["failed_tasks"][0]["name"] == ":app:broken"


async def test_skill_is_served():
    async with Client(mcp) as client:
        contents = await client.read_resource("skill://fix-gradle-build/SKILL.md")
        tools = {t.name for t in await client.list_tools()}
    text = contents[0].text
    assert "name: fix-gradle-build" in text
    for tool in ("list_projects", "list_project_tasks", "daemon_status", "stop_daemon"):
        assert tool in text and tool in tools


def test_stdout_carries_only_protocol_messages(project: Path):
    """The server must print nothing else to stdout, and Gradle must not read its stdin."""

    def request(id: int, method: str, params: dict) -> str:
        return json.dumps({"jsonrpc": "2.0", "id": id, "method": method, "params": params}) + "\n"

    process = subprocess.Popen(
        [sys.executable, "-m", "gradle_mcp.server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    assert process.stdin and process.stdout
    # Ends the blocking reads below if the server stops answering
    watchdog = threading.Timer(20, process.kill)
    watchdog.start()
    try:
        client_info = {"name": "test", "version": "1"}
        process.stdin.write(
            request(
                1,
                "initialize",
                {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": client_info},
            )
        )
        process.stdin.flush()
        assert json.loads(process.stdout.readline())["id"] == 1
        process.stdin.write('{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
        process.stdin.write(
            request(2, "tools/call", {"name": "run_task", "arguments": {"task": "stdin"}})
        )
        process.stdin.flush()
        while (message := json.loads(process.stdout.readline())).get("id") != 2:
            pass
        assert message["result"]["structuredContent"]["success"]
    finally:
        watchdog.cancel()
        process.kill()
        process.wait()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_stopping_the_server_stops_gradle(project: Path):
    code = (
        "import asyncio\nfrom gradle_mcp import server\n"
        "server._stop_builds_on_signal()\n"
        "asyncio.run(server._get_gradle_wrapper().run_task('slow'))\n"
    )
    process = subprocess.Popen([sys.executable, "-c", code], stderr=subprocess.DEVNULL)
    pid_file = project / "gradlew.pid"
    deadline = time.monotonic() + 20
    while not (pid_file.exists() and pid_file.read_text().strip()):
        assert time.monotonic() < deadline
        time.sleep(0.05)
    process.terminate()
    assert process.wait(10) != 0
    # Once stopped, Gradle can stay visible until init collects the orphan
    asyncio.run(_wait_until(lambda: not _is_alive(int(pid_file.read_text()))))


def test_feedback_is_saved_when_enabled(tmp_path: Path):
    feedback = tmp_path / "logs" / "feedback.jsonl"
    code = (
        "import asyncio\nfrom fastmcp import Client\nfrom gradle_mcp.server import mcp\n"
        "async def main():\n"
        "    async with Client(mcp) as c:\n"
        "        await c.call_tool('submit_feedback', {'task': 't', 'description': 'd'})\n"
        "asyncio.run(main())\n"
    )
    env = {**os.environ, "GRADLE_MCP_FEEDBACK_FILE": str(feedback)}
    subprocess.run([sys.executable, "-c", code], env=env, check=True, timeout=30)
    assert json.loads(feedback.read_text())["task"] == "t"


async def test_finished_builds_keep_their_result_and_duration(project: Path):
    wrapper = gradle_module.GradleWrapper(str(project))
    results = [
        await wrapper.run_task("one"),
        await wrapper.run_task("broken"),
        await wrapper.run_task("slow", timeout=1),
    ]
    stopped = asyncio.create_task(wrapper.run_task("slow"))
    await _wait_until(gradle_module.running_builds)
    await gradle_module.cancel_build(gradle_module.running_builds()[0])
    results.append(await stopped)

    builds = [log_store.get_build(result["build_id"]) for result in results]
    assert [build["status"] for build in builds] == [
        "succeeded",
        "failed",
        "timed_out",
        "cancelled",
    ]
    assert [build["task"] for build in builds] == ["one", "broken", "slow", "slow"]
    assert builds[0]["duration"] >= 0.5
    assert builds[2]["duration"] >= 1

    call = asyncio.create_task(wrapper.run_task("slow"))
    await _wait_until(gradle_module.running_builds)
    build_id = gradle_module.running_builds()[0]
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert log_store.get_build(build_id)["status"] == "cancelled"
