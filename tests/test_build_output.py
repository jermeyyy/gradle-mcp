"""Tests for reading Gradle's console output. The samples come from real Gradle 8.14 builds."""

from pathlib import Path

from gradle_mcp.build_output import (
    condense_output,
    extract_error,
    parse_compilation_errors,
)
from gradle_mcp.daemons import parse_daemon_status

THREE_FAILURES = """
2 tests completed, 1 failed
/p/lib/src/main/java/Broken.java:1: error: incompatible types: String cannot be converted to int
public class Broken { int x = "s"; }
                              ^
1 error

FAILURE: Build completed with 3 failures.

1: Task failed with an exception.
-----------
* What went wrong:
Execution failed for task ':test'.
> There were failing tests. See the report at: file://REPORT

* Try:
> Run with --scan to get full insights.
==============================================================================

2: Task failed with an exception.
-----------
* What went wrong:
Execution failed for task ':lib:compileJava'.
> Compilation failed; see the compiler output below.
  /p/lib/src/main/java/Broken.java:1: error: incompatible types: String cannot be converted to int
  public class Broken { int x = "s"; }
                                ^
  1 error

* Try:
> Check your code and dependencies to fix the compilation error(s)
==============================================================================

3: Task failed with an exception.
-----------
* What went wrong:
Execution failed for task ':sign'.
> Keystore file '/x/release.jks' not found for signing config 'release'

* Try:
> Run with --stacktrace option to get the stack trace.
==============================================================================

BUILD FAILED in 1s
"""

TEST_CONSOLE = """> Task :compileJava UP-TO-DATE
> Task :test FAILED

ATest > broken FAILED
    java.lang.AssertionError at ATest.java:2

> Task :lib:compileJava FAILED
> Task :sign FAILED
"""

JUNIT_XML = """<?xml version="1.0" encoding="UTF-8"?>
<testsuite name="ATest" tests="2" failures="1">
  <testcase name="ok" classname="ATest"/>
  <testcase name="broken" classname="ATest">
    <failure message="java.lang.AssertionError: one should be two expected:&lt;2&gt; but was:&lt;1&gt;">java.lang.AssertionError: one should be two
	at org.junit.Assert.fail(Assert.java:89)
	at ATest.broken(ATest.java:2)
</failure>
  </testcase>
</testsuite>"""


def test_each_failed_task_gets_its_own_reason(tmp_path: Path):
    build = tmp_path / "my app" / "build"  # Gradle encodes the space in the URL
    results = build / "test-results" / "test"
    results.mkdir(parents=True)
    (results / "TEST-ATest.xml").write_text(JUNIT_XML)
    (results / "TEST-Broken.xml").write_text("<testsuite")
    report = f"{build}/reports/tests/test/index.html".replace(" ", "%20")

    error = extract_error(TEST_CONSOLE, THREE_FAILURES.replace("REPORT", report))

    reasons = {t.name: t.reason for t in error.failed_tasks}
    assert reasons[":test"].startswith("There were failing tests")
    assert reasons[":lib:compileJava"] == "Compilation failed"
    assert reasons[":sign"] == (
        "Keystore file '/x/release.jks' not found for signing config 'release'"
    )
    assert error.summary == (
        "Build failed: 3 tasks failed with 1 compilation error in 1 file and 1 failed test"
    )
    [test] = error.failed_tests
    assert test.name == "ATest.broken"
    assert "one should be two" in test.message
    assert test.location == "ATest.java:2"
    [compiler_error] = error.compilation_errors
    assert compiler_error.file == "/p/lib/src/main/java/Broken.java"


def test_failed_tests_fall_back_to_the_console():
    [test] = extract_error(TEST_CONSOLE, "").failed_tests
    assert test.name == "ATest.broken"
    assert test.message == "java.lang.AssertionError at ATest.java:2"


def test_results_of_an_earlier_build_are_ignored(tmp_path: Path):
    results = tmp_path / "build/test-results/test"
    results.mkdir(parents=True)
    report = results / "TEST-Old.xml"
    report.write_text(JUNIT_XML)
    stderr = f"See the report at: file://{tmp_path}/build/reports/tests/test/index.html"
    assert extract_error("", stderr, started_at=report.stat().st_mtime + 60).failed_tests == []


def test_results_that_declare_entities_are_skipped(tmp_path: Path):
    """The files come from the project being built, so they must not be able to exhaust memory."""
    results = tmp_path / "build/test-results/test"
    results.mkdir(parents=True)
    entities = '<!DOCTYPE t [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;">]>'
    (results / "TEST-Bad.xml").write_text(JUNIT_XML.replace("<testsuite", entities + "<testsuite", 1))
    stderr = f"See the report at: file://{tmp_path}/build/reports/tests/test/index.html"
    assert extract_error("", stderr).failed_tests == []


def test_failure_outside_a_task():
    stderr = """
FAILURE: Build failed with an exception.

* Where:
Build file '/p/build.gradle.kts' line: 4

* What went wrong:
Task 'nosuch' not found in root project 'demo' and its subprojects.

* Try:
> Run gradle tasks to get a list of available tasks.

BUILD FAILED in 759ms
"""
    error = extract_error("", stderr)
    assert error.summary == (
        "Build failed: Task 'nosuch' not found in root project 'demo' and its subprojects."
    )
    assert error.other_failures[0].endswith("(Build file '/p/build.gradle.kts' line: 4)")
    assert error.failed_tasks == []


def test_failure_without_a_gradle_message():
    """Such as a wrapper that can't find Java."""
    error = extract_error("", "\nERROR: JAVA_HOME is not set\n")
    assert error.summary == "Task failed: ERROR: JAVA_HOME is not set"


def test_compiler_error_formats():
    output = """
e: file:///src/My%20App/Main.kt:3:7 Unresolved reference 'foo'.
e: /src/Old.kt: (3, 7): unresolved reference: foo
e: [ksp] /src/Dao.kt:12: Not sure how to convert a Cursor
src/Main.java:9: error: ';' expected
ERROR: /src/res/layout/main.xml:5: AAPT: error: attribute not found.
/src/native.c:4:2: error: unknown type name 'x'
Main.java:9: warning: [deprecation] old
e: file:///src/My%20App/Main.kt:3:7 Unresolved reference 'foo'.
"""
    errors = [(e.file, e.line, e.column, e.message) for e in parse_compilation_errors(output)]
    assert errors == [
        ("/src/My App/Main.kt", 3, 7, "Unresolved reference 'foo'."),
        ("/src/Old.kt", 3, 7, "unresolved reference: foo"),
        ("/src/Dao.kt", 12, None, "Not sure how to convert a Cursor"),
        ("src/Main.java", 9, None, "';' expected"),
        ("/src/res/layout/main.xml", 5, None, "attribute not found."),
        ("/src/native.c", 4, 2, "unknown type name 'x'"),
    ]


def test_output_keeps_only_what_the_build_said():
    lines = """
Welcome to Gradle 8.14.9!

Here are the highlights of this release:
 - Java 24 support

For more details see https://docs.gradle.org/8.14.9/release-notes.html

Starting a Gradle Daemon (subsequent builds will be faster)
> Task :compileJava UP-TO-DATE
> Task :processResources NO-SOURCE

> Task :hello
hello result 42

BUILD SUCCESSFUL in 709ms
1 actionable task: 1 executed""".split("\n")
    assert condense_output(lines) == ("> Task :hello\nhello result 42", 0)


def test_output_of_a_failed_build_leaves_out_what_the_error_has():
    output, _ = condense_output((TEST_CONSOLE + THREE_FAILURES).split("\n"))
    assert "Keystore" not in output and "Run with" not in output
    assert "ATest > broken FAILED" in output


def test_stack_trace_is_kept():
    lines = ["* Try:", "> Advice", "", "* Exception is:", "org.gradle.X: boom"]
    lines += ["\tat org.gradle.internal.Y.run(Y.java:1)", "Caused by: a.Z: why", "\tat a.B.c(B.java:1)"]
    assert condense_output(lines)[0] == (
        "* Exception is:\norg.gradle.X: boom\nCaused by: a.Z: why\n\tat a.B.c(B.java:1)"
    )


def test_daemon_status_lines():
    daemons = parse_daemon_status(
        "   PID STATUS   INFO\n 23447 BUSY     8.14.9\n 21751 STOPPED  (stop command received)\n\n"
        "Only Daemons for the current Gradle version are displayed.\n"
    )
    assert [(d.pid, d.is_running, d.gradle_version) for d in daemons] == [
        ("23447", True, "8.14.9"),
        ("21751", False, None),
    ]
    assert daemons[1].info == "stop command received"
