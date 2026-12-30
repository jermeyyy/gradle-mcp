"""Turns Gradle's console output into something an agent can act on."""

import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlparse
from xml.etree.ElementTree import ParseError

import defusedxml.ElementTree as ET
from defusedxml import DefusedXmlException
from pydantic import BaseModel

# Limits that keep a tool result small. The full output stays available in the build log.
MAX_OUTPUT_CHARS = 4000
MAX_OUTPUT_LINE_CHARS = 500
MAX_REASON_CHARS = 1000
MAX_LISTED_ERRORS = 50
MAX_LISTED_TESTS = 20
MAX_LISTED_WARNINGS = 10

MAX_TEST_REPORT_BYTES = 20 * 1024 * 1024


class CompilationError(BaseModel):
    """A single compilation error."""

    file: str  # Full path without file:// prefix
    line: int
    column: int | None
    message: str


class FailedTask(BaseModel):
    """Information about a failed task."""

    name: str  # e.g., ":composeApp:compileTestKotlinIosArm64"
    reason: str  # What Gradle said went wrong


class FailedTest(BaseModel):
    """A single failed test."""

    name: str  # e.g., "com.example.LoginTest.rejectsEmptyPassword"
    message: str
    location: str | None = None  # e.g., "LoginTest.kt:42"


class ErrorInfo(BaseModel):
    """Structured error information."""

    summary: str  # e.g., "Build failed: 2 tasks failed with 12 compilation errors"
    failed_tasks: list[FailedTask]  # List of failed tasks
    compilation_errors: list[CompilationError]  # Deduplicated, first occurrence only
    failed_tests: list[FailedTest] = []
    other_failures: list[str] = []  # Failures outside a task, such as a broken build script


@dataclass
class _Failure:
    """One "What went wrong" section."""

    message: str
    task: str | None = None
    where: str | None = None
    full_text: str = field(default="", repr=False)


def shorten(text: str, limit: int) -> str:
    """Cut text to a maximum length, marking the cut."""
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


# --- Failure sections -------------------------------------------------------------------------

_TASK_IN_MESSAGE = re.compile(r"^Execution failed for task '([^']+)'[^\n]*\n?")


def parse_failures(output: str) -> list[_Failure]:
    """Parse every "* What went wrong:" section, including those of a `--continue` build."""
    failures: list[_Failure] = []
    where: str | None = None
    section: str | None = None
    lines: list[str] = []

    def finish() -> None:
        nonlocal where
        text = "\n".join(lines).strip()
        if section == "where":
            where = " ".join(text.split()) or None
        elif section == "wrong" and text:
            match = _TASK_IN_MESSAGE.match(text)
            message = (text[match.end() :] if match else text).strip().removeprefix("> ")
            failures.append(
                _Failure(
                    message=message or text,
                    task=match.group(1) if match else None,
                    where=where,
                    full_text=text,
                )
            )
            where = None
        lines.clear()

    for line in output.split("\n"):
        if line.startswith("* "):
            finish()
            section = {"* Where:": "where", "* What went wrong:": "wrong"}.get(line.strip())
        elif line.startswith(("BUILD FAILED", "=====", "FAILURE:")):
            finish()
            section = None
        elif section:
            lines.append(line.rstrip())
    finish()
    return failures


_FAILED_TASK_LINE = re.compile(r"^>\s*Task\s+(:\S+)\s+FAILED")


def parse_failed_tasks(output: str) -> list[FailedTask]:
    """List failed tasks with the reason Gradle gave for each."""
    reasons = {f.task: f.message for f in reversed(parse_failures(output)) if f.task}
    names = [m.group(1) for line in output.split("\n") if (m := _FAILED_TASK_LINE.match(line.strip()))]
    # With --quiet, Gradle prints no task lines, so the failure sections are the only source
    names += [f.task for f in parse_failures(output) if f.task]
    return [
        FailedTask(
            name=name,
            reason=shorten(
                reasons.get(name, "Gradle gave no reason. See the build output."), MAX_REASON_CHARS
            ),
        )
        for name in dict.fromkeys(names)
    ]


# --- Compiler errors --------------------------------------------------------------------------

_COMPILER_ERRORS = (
    # Kotlin 1.x: "e: /src/Main.kt: (3, 7): message"
    re.compile(r"^e:\s*(?:\[\w+\]\s*)?(?P<file>.+?): \((?P<line>\d+), (?P<col>\d+)\):\s*(?P<msg>.+)$", re.I),
    # Kotlin 2.x and KSP: "e: file:///src/Main.kt:3:7 message", "e: [ksp] /src/Main.kt:3: message"
    re.compile(
        r"^e:\s*(?:\[\w+\]\s*)?(?P<file>.+?):(?P<line>\d+):(?P<col>\d+)?:?\s*(?P<msg>.+)$", re.I
    ),
    # javac, AAPT and C compilers: "/src/Main.java:3: error: message"
    re.compile(
        r"^(?:ERROR:\s*)?(?P<file>[^\s:](?:[^:]|:(?=[\\/]))*):(?P<line>\d+):(?:(?P<col>\d+):)?"
        r"\s*(?:AAPT:\s*)?error:\s*(?P<msg>.+)$"
    ),
)


def parse_compilation_errors(output: str) -> list[CompilationError]:
    """Parse compiler errors, dropping duplicates."""
    errors: dict[tuple[str, int, int | None, str], CompilationError] = {}
    for raw_line in output.split("\n"):
        line = raw_line.strip()
        if "error:" not in line and line[:2] not in ("e:", "E:"):
            continue
        for pattern in _COMPILER_ERRORS:
            if match := pattern.match(line):
                file = match["file"]
                if file.startswith("file://"):
                    file = unquote(file.removeprefix("file://"))
                error = CompilationError(
                    file=file,
                    line=int(match["line"]),
                    column=int(match["col"]) if match["col"] else None,
                    message=match["msg"].strip(),
                )
                errors.setdefault((error.file, error.line, error.column, error.message), error)
                break
    return list(errors.values())


# --- Failed tests -----------------------------------------------------------------------------

_REPORT_URL = re.compile(r"See the re(?:port|sults) at: (file:\S+)")
_CONSOLE_TEST = re.compile(r"^(?!> Task )(\S.*?) > (.+) FAILED$")


def _results_dir(url: str) -> Path | None:
    """Find the XML results that belong to a test report named in Gradle's output."""
    path = Path(unquote(urlparse(url).path))
    if path.suffix == ".html":
        path = path.parent
    if "test-results" in path.parts:
        return path
    # <build dir>/reports/tests/<task> -> <build dir>/test-results/<task>
    if path.parent.name == "tests" and path.parent.parent.name == "reports":
        return path.parents[2] / "test-results" / path.name
    return None


def _read_test_report(report: Path) -> list[FailedTest]:
    """Read the failed tests from one JUnit XML file."""
    failed: list[FailedTest] = []
    for case in ET.parse(report).getroot().iter("testcase"):
        problem = case.find("failure")
        if problem is None:
            problem = case.find("error")
        if problem is None:
            continue
        class_name = case.get("classname", "")
        stack = problem.text or ""
        # The first stack frame inside the test class is where to look
        frame = re.search(
            # Kotlin/Native writes "Class#method(/full/path/File.kt:14)"
            rf"at (?:\S+/)?{re.escape(class_name)}[.$#][^(\n]*\((?:[^()\n]*/)?([^():/\n]+:\d+)\)",
            stack,
        )
        message = problem.get("message") or stack.split("\n", 1)[0] or "Test failed"
        failed.append(
            FailedTest(
                name=f"{class_name}.{case.get('name', '')}".strip("."),
                message=shorten(message.strip(), MAX_OUTPUT_LINE_CHARS),
                location=frame.group(1) if frame else None,
            )
        )
    return failed


def find_failed_tests(output: str, started_at: float = 0) -> list[FailedTest]:
    """List failed tests, from Gradle's XML results or else from the console output.

    By default the console names only the exception type, so the XML results are the better source.

    Args:
        output: Gradle's console output.
        started_at: Time the build started. Older result files belong to an earlier build.
    """
    failed: list[FailedTest] = []
    for url in dict.fromkeys(_REPORT_URL.findall(output)):
        results = _results_dir(url)
        if results is None or not results.is_dir():
            continue
        for report in sorted(results.glob("*.xml")):
            try:
                stat = report.stat()
                # Some file systems store whole seconds only
                if stat.st_mtime >= started_at - 2 and stat.st_size <= MAX_TEST_REPORT_BYTES:
                    failed += _read_test_report(report)
            except (OSError, ParseError, DefusedXmlException):
                continue
    if failed:
        return failed

    lines = output.split("\n")
    for i, line in enumerate(lines):
        if match := _CONSOLE_TEST.match(line.rstrip()):
            detail = lines[i + 1].strip() if i + 1 < len(lines) and lines[i + 1][:1] == " " else ""
            failed.append(
                FailedTest(
                    name=f"{match.group(1)}.{match.group(2)}".replace(" > ", "."),
                    message=shorten(detail or "Test failed", MAX_OUTPUT_LINE_CHARS),
                )
            )
    return failed


# --- Whole result -----------------------------------------------------------------------------


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}{'s' if number != 1 else ''}"


def summarize(
    failed_tasks: list[FailedTask],
    compilation_errors: list[CompilationError],
    failed_tests: list[FailedTest] | None = None,
    other_failures: list[str] | None = None,
) -> str:
    """Describe a failed build in one line."""
    details = []
    if compilation_errors:
        files = len({e.file for e in compilation_errors})
        details.append(
            f"{_count(len(compilation_errors), 'compilation error')} in {_count(files, 'file')}"
        )
    if failed_tests:
        details.append(_count(len(failed_tests), "failed test"))

    if failed_tasks:
        summary = f"Build failed: {_count(len(failed_tasks), 'task')} failed"
        if details:
            return f"{summary} with {' and '.join(details)}"
        return f"{summary}: {failed_tasks[0].name}: {_headline(failed_tasks[0].reason)}"
    if other_failures:
        return f"Build failed: {_headline(other_failures[0])}"
    if details:
        return f"Build failed: {' and '.join(details)}"
    return "Build failed"


def _headline(text: str) -> str:
    """The first line of a message, with what follows it if the line only introduces that."""
    lines = [" ".join(line.split()) for line in text.split("\n") if line.strip()]
    if lines and lines[0].endswith(":"):
        return shorten(" ".join(lines[:3]), 300)
    return shorten(lines[0] if lines else "", 300)


def extract_error(
    stdout: str, stderr: str, default_message: str = "Task failed", started_at: float = 0
) -> ErrorInfo:
    """Work out why a build failed.

    Args:
        stdout: Standard output from Gradle.
        stderr: Standard error from Gradle.
        default_message: Summary to use when Gradle printed nothing that explains the failure.
        started_at: Time the build started, see `find_failed_tests`.
    """
    # Kept apart until here, because interleaved stdout lines would split a failure section
    output = f"{stdout}\n{stderr}"
    failed_tasks = parse_failed_tasks(output)
    errors = parse_compilation_errors(output)
    tests = find_failed_tests(output, started_at)
    others = [
        shorten(f"{f.message}\n({f.where})" if f.where else f.message, MAX_REASON_CHARS)
        for f in parse_failures(output)
        if f.task is None
    ]
    if errors:
        # javac repeats every error in the reason, and they are listed separately already
        for task in failed_tasks:
            if task.reason.startswith("Compilation failed"):
                task.reason = task.reason.split(";", 1)[0].split("\n", 1)[0]

    summary = summarize(failed_tasks, errors, tests, others)
    if summary == "Build failed":
        last_line = next(
            (s for line in reversed(stderr.split("\n")) if (s := line.strip()) and not is_noise(s)),
            None,
        )
        summary = f"{default_message}: {shorten(last_line, 300)}" if last_line else default_message
    return ErrorInfo(
        summary=summary,
        failed_tasks=failed_tasks,
        compilation_errors=errors[:MAX_LISTED_ERRORS],
        failed_tests=tests[:MAX_LISTED_TESTS],
        other_failures=others,
    )


# --- Readable output --------------------------------------------------------------------------

_WELCOME_START = "Welcome to Gradle "
_WELCOME_END = "For more details see https://docs.gradle.org/"

_NOISE = re.compile(
    r"Picked up (?:_?JAVA|JDK)_\w*OPTIONS|"
    r"Starting a Gradle Daemon|"
    r"Daemon will be stopped at the end of the build|"
    r"To honour the JVM settings for this build|"
    r"BUILD (?:SUCCESSFUL|FAILED)|"
    r"FAILURE: Build |"
    r"\d+: Task failed with an exception\.|-{11}$|={78}$|"
    r"\d+ actionable tasks?:|"
    rf"{re.escape(_WELCOME_END)}|"
    r"\[Incubating\] Problems report|"
    r".* is an incubating feature\.$|"
    r"Timed out waiting for finished message from client|"
    r"Deprecated Gradle features were used in this build|"
    r"You can use '--warning-mode all'|"
    r"For more on this, please refer to https://docs\.gradle\.org/|"
    # Stack frames inside Gradle, Groovy and the JDK, which hide the few that matter
    r"\s+at (?:org\.gradle\.|org\.codehaus\.groovy\.|groovy\.lang\.|java\.base/|jdk\.)|"
    r"(?:Reusing|Calculating task graph as|Configuration cache entry)\b.*"
)
# Reported in ErrorInfo, or generic advice
_REPORTED_SECTIONS = ("* Where:", "* What went wrong:", "* Try:")
_SECTION_END = ("* ", "=====", "BUILD FAILED")


def is_noise(line: str) -> bool:
    """Whether a line of Gradle's own chatter tells an agent nothing."""
    return bool(_NOISE.match(line))


def condense_output(
    lines: list[str],
    max_chars: int = MAX_OUTPUT_CHARS,
    root: Path | None = None,
    failed: bool = False,
) -> tuple[str, int]:
    """Reduce console output to what the build itself had to say.

    Drops Gradle's chatter and the headers of tasks that printed nothing. If the rest is still too
    long, keeps its start and end.

    Args:
        lines: Console output.
        max_chars: Maximum length of the result.
        root: Project directory. Paths inside it are shortened to relative ones.
        failed: Whether the build failed. Kotlin warnings are left out then.

    Returns:
        The condensed output, and how many lines were cut to make it fit.
    """
    prefix = f"{root.resolve()}/" if root else ""
    max_warnings = 0 if failed else MAX_LISTED_WARNINGS
    warnings: set[str] = set()
    hidden_warnings = 0
    kept: list[str] = []
    header: str | None = None
    skipping: tuple[str, ...] = ()  # Line prefixes that end the block being skipped
    for raw in lines:
        line = raw.rstrip()
        if skipping:
            if not line.startswith(skipping):
                continue
            skipping = ()
        if line.startswith(_WELCOME_START):
            skipping = (_WELCOME_END,)
        elif line in _REPORTED_SECTIONS:
            skipping = _SECTION_END
        elif line.startswith(("> Task ", "> Configure project ")):
            header = line
            if line.endswith(" FAILED"):
                kept.append(line)
                header = None
        elif line and not is_noise(line):
            if prefix:
                line = line.replace(f"file://{prefix}", "").replace(prefix, "")
            if line.startswith("w: "):
                # A multiplatform build repeats each warning for every target
                if line in warnings or len(warnings) >= max_warnings:
                    hidden_warnings += 1
                    continue
                warnings.add(line)
            if header:
                kept.append(header)
                header = None
            kept.append(shorten(line, MAX_OUTPUT_LINE_CHARS))

    if hidden_warnings:
        noun = "more Kotlin warning" if warnings else "Kotlin warning"
        kept.append(f"… {_count(hidden_warnings, noun)} left out …")
    if sum(len(line) + 1 for line in kept) <= max_chars:
        return "\n".join(kept), hidden_warnings

    # Failures come last, so the end gets most of the room
    head: list[str] = []
    room = max_chars // 4
    for line in kept:
        room -= len(line) + 1
        if room < 0:
            break
        head.append(line)
    tail: list[str] = []
    room = max_chars * 3 // 4
    for line in reversed(kept[len(head) :]):
        room -= len(line) + 1
        if room < 0:
            break
        tail.append(line)
    omitted = len(kept) - len(head) - len(tail)
    return "\n".join([*head, f"… {omitted} lines omitted …", *reversed(tail)]), omitted + hidden_warnings
