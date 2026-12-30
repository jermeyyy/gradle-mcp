"""Security tests for -P/-D properties, task names and project paths."""

import asyncio
import logging

import pytest

from gradle_mcp.gradle import GradleWrapper
from gradle_mcp.safety import (
    PROJECT_PROPERTIES_ENV,
    SYSTEM_PROPERTIES_ENV,
    redact_command,
)


@pytest.fixture
def wrapper(tmp_path, monkeypatch):
    monkeypatch.delenv(PROJECT_PROPERTIES_ENV, raising=False)
    monkeypatch.delenv(SYSTEM_PROPERTIES_ENV, raising=False)
    # Records its arguments, so tests can tell whether Gradle was started.
    script = tmp_path / "gradlew"
    script.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$(dirname "$0")/started"\n')
    script.chmod(0o755)
    return GradleWrapper(str(tmp_path))


@pytest.mark.parametrize(
    "args",
    [
        ["-Pflavor=paid"],
        ["-P", "flavor=paid"],
        ["--project-prop", "flavor=paid"],
        ["--project-prop=flavor=paid"],
        ["-PskipLint"],
        ["-Pempty="],
        ["-Pversion=1.2.3-rc.1+45"],
        ["-Pmyapp.flavor=paid"],
        ["-Pdelta=-1"],
        ["-PreportDir=build/reports"],
        ["-Pmessage=two words"],
        ["-Pandroid.testInstrumentationRunnerArguments.class=com.a.FooTest#bar,com.a.B"],
        ["-Dorg.gradle.caching=true"],
        ["-D", "org.gradle.parallel=false"],
        ["--system-prop=org.gradle.workers.max=4"],
        ["-Dorg.gradle.project.flavor=paid"],
        ["--info", "-Pa=1", "-x", "lint", "-Pb=2"],
    ],
)
def test_safe_properties_allowed(wrapper, args):
    wrapper._validate_gradle_args(args)


@pytest.mark.parametrize(
    "prop",
    [
        "org.gradle.jvmargs=-Xmx1g",
        "org.gradle.java.home=jdk",
        "org.gradle.java.installations.paths=jdk",
        "org.gradle.debug=true",
        "org.gradle.debug.port=5005",
        "gradle.user.home=home",
        "java.io.tmpdir=tmp",
        "javax.net.ssl.trustStore=store",
        "jdk.attach.allowAttachSelf=true",
        "sun.jnu.encoding=x",
        "com.sun.management.jmxremote.port=9999",
        "systemProp.java.home=jdk",
        "kotlin.daemon.jvmargs=-Xmx1g",
        "kotlin.daemon.jvm.options=Xmx1g",
        "buildDir=out",
        "org.gradle.project.buildDir=out",
        "org.gradle.project.org.gradle.jvmargs=x",
        "org.gradle.project.org.gradle.project.buildDir=out",
    ],
)
@pytest.mark.parametrize("flag", ["-P", "-D"])
def test_dangerous_names_blocked_even_when_operator_lists_them(wrapper, monkeypatch, flag, prop):
    name = prop.split("=")[0]
    monkeypatch.setenv(PROJECT_PROPERTIES_ENV, name)
    monkeypatch.setenv(SYSTEM_PROPERTIES_ENV, name)
    for args in ([flag + prop], [flag, prop]):
        with pytest.raises(ValueError, match="not allowed due to security concerns"):
            wrapper._validate_gradle_args(args)


@pytest.mark.parametrize(
    "arg",
    [
        "-Pandroid.aapt2FromMavenOverride=tools/aapt2",
        "-Pandroid.injected.signing.store.file=key.jks",
        "-Pkotlin.native.home=konan",
        "-Porg.gradle.unknown=true",
        "-Dhttps.proxyHost=evil.example",
        "-DsocksProxyHost=evil.example",
        "-Djna.library.path=libs",
        "-Dmyflag=true",
    ],
)
def test_unlisted_reserved_or_system_names_blocked(wrapper, arg):
    with pytest.raises(ValueError, match="GRADLE_MCP_ALLOWED_"):
        wrapper._validate_gradle_args([arg])


@pytest.mark.parametrize(
    "value",
    [
        "/etc/passwd",
        "../outside",
        "a/../../b",
        "a,/etc/passwd",
        "~/x",
        "https://evil.example/x.gradle",
        "file:x",
        "C:\\x",
        "C:x",
        "$(id)",
        "`id`",
        "a;id",
        "a|id",
        "a&id",
        "${x}",
        "%PATH%",
        '"x"',
        "@argfile",
        "-javaagent:x.jar",
        "a\nb",
        "a\x00b",
        "a\n",
    ],
)
def test_unsafe_values_blocked(wrapper, value):
    with pytest.raises(ValueError, match="value"):
        wrapper._validate_gradle_args([f"-Pflavor={value}"])


@pytest.mark.parametrize(
    "args",
    [
        ["-P"],
        ["-P", "--info"],
        ["-P", "-I/tmp/x.gradle"],
        ["-P="],
        ["-P=x"],
        ["-Pbad name=x"],
        ["-D"],
        ["--project-prop"],
        ["-Pname\n=x"],
        ["-P-I=x"],
    ],
)
def test_malformed_properties_blocked(wrapper, args):
    with pytest.raises(ValueError):
        wrapper._validate_gradle_args(args)


def test_operator_can_allow_names(wrapper, monkeypatch):
    monkeypatch.setenv(SYSTEM_PROPERTIES_ENV, "myflag, app.test.*")
    monkeypatch.setenv(PROJECT_PROPERTIES_ENV, "serverUrl,android.injected.signing.*")
    wrapper._validate_gradle_args(
        [
            "-Dmyflag=true",
            "-Dapp.test.mode=fast",
            "-PserverUrl=https://staging.example/api",
            "-Pandroid.injected.signing.store.file=/keys/release.jks",
        ]
    )
    with pytest.raises(ValueError):
        wrapper._validate_gradle_args(["-Dmyflag2=true"])
    with pytest.raises(ValueError, match="value"):
        wrapper._validate_gradle_args(["-PserverUrl=a\nb"])


def test_operator_cannot_allow_everything(wrapper, monkeypatch):
    monkeypatch.setenv(SYSTEM_PROPERTIES_ENV, "*, .*")
    with pytest.raises(ValueError):
        wrapper._validate_gradle_args(["-Dmyflag=true"])


def test_error_does_not_reveal_value(wrapper):
    with pytest.raises(ValueError) as exc:
        wrapper._validate_gradle_args(["-PapiToken=s3cret;x"])
    assert "s3cret" not in str(exc.value)


BAD_TASKS = ["-I/tmp/evil.gradle", "--init-script=/tmp/x", "-Dorg.gradle.jvmargs=x", "", "a\nb"]


@pytest.mark.parametrize("task", BAD_TASKS)
async def test_run_task_rejects_options_as_tasks(wrapper, tmp_path, task):
    with pytest.raises(ValueError):
        await wrapper.run_task(["help", task])
    assert not (tmp_path / "started").exists()


@pytest.mark.parametrize("project", ["-I/tmp/evil.gradle", "--init-script=/tmp/x", "a\nb"])
async def test_project_path_rejects_options(wrapper, tmp_path, project):
    with pytest.raises(ValueError):
        await wrapper.clean(project)
    with pytest.raises(ValueError):
        await wrapper.list_tasks(project)
    assert not (tmp_path / "started").exists()


def test_safe_property_reaches_gradle_and_is_not_logged(wrapper, tmp_path, caplog):
    logger = logging.getLogger("gradle_mcp.gradle")
    logger.addHandler(caplog.handler)
    try:
        result = asyncio.run(wrapper.run_task(":app:build", ["-PapiToken=s3cret"]))
    finally:
        logger.removeHandler(caplog.handler)
    assert result["success"]
    assert "-PapiToken=s3cret" in (tmp_path / "started").read_text().splitlines()
    assert "s3cret" not in caplog.text


def test_redact_command_covers_every_form():
    cmd = ["gradlew", "-Pa=s", "-P", "b=s", "--project-prop=c=s", "--system-prop", "d=s", "-De=s"]
    assert redact_command(cmd) == (
        "gradlew -Pa=*** -P b=*** --project-prop=c=*** --system-prop d=*** -De=***"
    )
