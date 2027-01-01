"""Checks against a real Gradle, which fake wrappers can't cover. Skipped if `gradle` is missing."""

import asyncio
import shutil
import socket
import subprocess
from pathlib import Path

import pytest

from gradle_mcp.dashboard import log_store
from gradle_mcp.gradle import GradleWrapper

GRADLE = shutil.which("gradle")
pytestmark = pytest.mark.skipif(GRADLE is None, reason="needs gradle on the PATH")

BUILD_SCRIPT = """
plugins { id "base" }
tasks.register("cleanCache") { doLast { println "cache deleted" } }
tasks.register("myClean") { doLast { println "mine deleted" } }
tasks.register("copyThings") { doLast { println "things copied" } }
if (providers.gradleProperty("extra").present) tasks.register("clear") { }
tasks.register("hello") { doLast { println "hello result 42" } }
tasks.register("sign") { doLast { throw new GradleException("Keystore not found") } }
tasks.register("mode") {
    def offline = gradle.startParameter.offline
    doLast { println "offline is $offline" }
}
tasks.register("slow-task") {
    def ticks = file("ticks")
    doLast { 600.times { ticks << "x"; Thread.sleep(100) } }
}
"""


@pytest.fixture(scope="module")
def project(tmp_path_factory: pytest.TempPathFactory):
    """A Gradle project with its own daemon, which is stopped afterwards."""
    root = tmp_path_factory.mktemp("real")
    wrapper = root / "gradlew"
    wrapper.write_text(f'#!/bin/sh\nexec "{GRADLE}" "$@"\n')
    wrapper.chmod(0o755)
    (root / "settings.gradle").write_text("rootProject.name = 'demo'\n")
    (root / "build.gradle").write_text(BUILD_SCRIPT)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    # A daemon with options that only one process can have, see _build_execution_environment
    (root / "gradle.properties").write_text(
        "org.gradle.jvmargs=-Xmx512m "
        f"-agentlib:jdwp=transport=dt_socket,server=y,suspend=n,address=127.0.0.1:{port}\n"
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("GRADLE_USER_HOME", str(root / "home"))
        yield root
        subprocess.run([str(wrapper), "--stop"], cwd=root, timeout=60)


async def test_success_returns_what_the_build_printed(project: Path):
    result = await GradleWrapper(str(project)).run_task("hello")
    assert result["success"], result
    assert "hello result 42" in result["output"]


async def test_failure_returns_the_reason(project: Path):
    result = await GradleWrapper(str(project)).run_task("sign")
    assert [(t.name, t.reason) for t in result["error"].failed_tasks] == [
        (":sign", "Keystore not found")
    ]


async def test_offline_reaches_gradle(project: Path):
    result = await GradleWrapper(str(project)).run_task("mode", ["--offline"])
    assert result["success"], result
    assert "offline is true" in result["output"]


@pytest.mark.parametrize("task", ["cle", ":cl", "cC", "mC"])
async def test_short_name_of_a_cleaning_task_is_refused(project: Path, task: str):
    kept = project / "build" / "kept"
    kept.parent.mkdir(exist_ok=True)
    kept.touch()
    with pytest.raises(ValueError, match=f"'{task}' is a cleaning task .* use the clean tool"):
        await GradleWrapper(str(project)).run_task(["hello", task])
    assert kept.exists()


async def test_other_short_names_still_work(project: Path):
    # 'cT' could be short for a cleanThings, but this build only has copyThings
    result = await GradleWrapper(str(project)).run_task(["cT", "hell"])
    assert result["success"], result
    assert "things copied" in result["output"]
    assert "hello result 42" in result["output"]


async def test_short_name_is_looked_up_with_the_same_properties(project: Path):
    # With the property, 'cle' is ambiguous: clean or clear
    result = await GradleWrapper(str(project)).run_task("cle", ["-Pextra=1"])
    assert not result["success"]
    assert "ambiguous" in str(result["error"])


async def test_task_names_with_a_dash_are_listed(project: Path):
    groups = await GradleWrapper(str(project)).list_tasks(":", include_descriptions=False)
    names = [name for group in groups for name in group.tasks]
    assert "slow-task" in names
    assert "Rules" not in names  # A heading, not a task


async def test_cancelling_stops_the_build_and_keeps_the_daemon(project: Path):
    gradle = GradleWrapper(str(project))
    ticks = project / "ticks"
    build = asyncio.create_task(gradle.run_task("slow-task"))
    while not ticks.exists():
        assert not build.done(), build.result()
        await asyncio.sleep(0.1)
    build.cancel()
    with pytest.raises(asyncio.CancelledError):
        await build

    await asyncio.sleep(1)
    stopped_at = ticks.stat().st_size
    await asyncio.sleep(1)
    assert ticks.stat().st_size == stopped_at
    status = await gradle.daemon_status()
    assert [d.status for d in status["daemons"]] == ["IDLE"]
    assert all(status["memory_mb"].values())


async def test_builds_name_the_daemon_that_ran_them(project: Path, tmp_path: Path):
    """Builds that run at once need two daemons, and a later build reuses one of them."""
    (tmp_path / "gradlew").symlink_to(project / "gradlew")
    (tmp_path / "settings.gradle").write_text("rootProject.name = 'parallel'\n")
    (tmp_path / "build.gradle").write_text(
        """
        def own = ProcessHandle.current().pid()
        ["a", "b"].each { name ->
            tasks.register(name) {
                def (mine, other) = [file("$name-started"), file("${name == "a" ? "b" : "a"}-started")]
                doLast {
                    println "daemon $own"
                    mine.text = ""
                    while (!other.exists()) Thread.sleep(50)
                }
            }
        }
        tasks.register("last") { doLast { println "daemon $own" } }
        """
    )
    # One project directory each, because builds of the same one wait for each other
    other = tmp_path / "other"
    other.mkdir()
    for name in ("gradlew", "settings.gradle", "build.gradle"):
        (other / name).symlink_to(tmp_path / name)
    script = (tmp_path / "build.gradle").read_text().replace('file("', f'new File("{tmp_path}/')
    (tmp_path / "build.gradle").write_text(script)

    wrapper = GradleWrapper(str(tmp_path))
    results = await asyncio.gather(
        wrapper.run_task("a", timeout=90),
        GradleWrapper(str(other)).run_task("b", timeout=90),
    )
    results.append(await wrapper.run_task("last"))

    pids = []
    for result in results:
        assert result["success"], result
        pid = log_store.get_build(result["build_id"])["daemon_pid"]
        assert f"daemon {pid}" in result["output"]
        pids.append(pid)
    assert pids[0] != pids[1]
    assert pids[2] in pids[:2]
