"""Safety checks for values that agents can put on the Gradle command line.

Gradle properties are not inert data. Some start programs or open debug ports
(``org.gradle.jvmargs``), some replace tools (``android.aapt2FromMavenOverride``),
and ``-PbuildDir`` redirects build output outside the project. The policy is:

* Names that can run code or move output are always blocked.
* ``-D`` accepts only known Gradle switches, because any library in the build can
  give a system property a dangerous meaning.
* ``-P`` accepts the project's own properties, but not reserved tool namespaces.
* Values must be plain: no URLs, no paths outside the project, no shell syntax.
* The person who configures the server can list more names in environment
  variables. Their values may be paths or URLs. Always-blocked names stay blocked.
"""

import os
import re

PROJECT_PROPERTIES_ENV = "GRADLE_MCP_ALLOWED_PROJECT_PROPERTIES"
SYSTEM_PROPERTIES_ENV = "GRADLE_MCP_ALLOWED_SYSTEM_PROPERTIES"

PROJECT_FLAGS = ("-P", "--project-prop")
SYSTEM_FLAGS = ("-D", "--system-prop")

# -Dorg.gradle.project.foo=bar is another way to write -Pfoo=bar.
_PROJECT_VIA_SYSTEM = "org.gradle.project."

_BLOCKED_NAMES = {
    "buildDir",
    "gradle.user.home",
    "org.gradle.jvmargs",
    "org.gradle.projectcachedir",
    "org.gradle.debug",
}
_BLOCKED_PREFIXES = (
    "com.sun.",
    "java.",
    "javax.",
    "jdk.",
    "sun.",
    "systemProp.",
    "kotlin.daemon.jvm",
    "org.gradle.debug.",
    "org.gradle.java.",
    "org.gradle.project.",
)

_GRADLE_SWITCHES = {
    "org.gradle.caching",
    "org.gradle.configuration-cache",
    "org.gradle.configureondemand",
    "org.gradle.continue",
    "org.gradle.daemon",
    "org.gradle.logging.level",
    "org.gradle.parallel",
    "org.gradle.priority",
    "org.gradle.vfs.watch",
    "org.gradle.warning.mode",
    "org.gradle.workers.max",
}

# Tool namespaces where -P can replace binaries, keys or download locations.
_RESERVED_PROJECT_PREFIXES = ("android.", "gradle.", "kotlin.", "org.gradle.", "org.jetbrains.")
_ALLOWED_PROJECT_PREFIXES = ("android.testInstrumentationRunnerArguments.",)

_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.\-]*")
_PLAIN_VALUE = re.compile(r"[\w .,:+@#=/\-]*")
_URL_OR_DRIVE = re.compile(r"://|(?:^|[,= ])(?:file|jar|https?|ftp|data|[a-z]):", re.IGNORECASE)
_ROOTED_PATH = re.compile(r"(?:^|[,:= ])/")
_PARENT_DIR = re.compile(r"(?:^|[/,:= ])\.\.(?:$|[/,:= ])")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def split_property_flag(arg: str) -> tuple[str, str | None] | None:
    """Split a property argument into its flag and attached ``name=value``.

    Returns:
        None if ``arg`` is not a property flag. The second item is None when the
        property is expected in the next argument.
    """
    for flag in PROJECT_FLAGS + SYSTEM_FLAGS:
        if arg == flag:
            return flag, None
        if flag.startswith("--"):
            if arg.startswith(flag + "="):
                return flag, arg[len(flag) + 1 :]
        elif arg.startswith(flag):
            return flag, arg[len(flag) :]
    return None


def _operator_allows(name: str, env_var: str) -> bool:
    """Check a name against the operator's list: exact names or ``prefix.*``."""
    for entry in os.getenv(env_var, "").split(","):
        entry = entry.strip()
        if entry.endswith(".*") and _NAME.fullmatch(entry[:-2]):
            if name.startswith(entry[:-1]):
                return True
        elif entry and entry == name:
            return True
    return False


def _is_plain(value: str) -> bool:
    if not _PLAIN_VALUE.fullmatch(value):
        return False
    # Build scripts may hand values to other tools, where these start an option
    # or an argument file.
    if value.startswith("@") or (value.startswith("-") and not re.fullmatch(r"-[0-9.]+", value)):
        return False
    return not (
        _URL_OR_DRIVE.search(value) or _ROOTED_PATH.search(value) or _PARENT_DIR.search(value)
    )


def validate_property(flag: str, prop: str) -> None:
    """Validate one ``name=value`` property.

    Error messages never contain the value, because it can be a secret.

    Raises:
        ValueError: If the property is malformed or unsafe.
    """
    name, _, value = prop.partition("=")
    if not _NAME.fullmatch(name):
        raise ValueError(f"'{flag}' needs a property written as name=value with a plain name.")

    is_project = flag in PROJECT_FLAGS
    if not is_project and name.startswith(_PROJECT_VIA_SYSTEM):
        name = name[len(_PROJECT_VIA_SYSTEM) :]
        is_project = True
        if not _NAME.fullmatch(name):
            raise ValueError(f"'{flag}' needs a property written as name=value with a plain name.")

    if name in _BLOCKED_NAMES or name.startswith(_BLOCKED_PREFIXES):
        raise ValueError(
            f"Property '{name}' is not allowed due to security concerns. "
            "It could run code or write outside the project."
        )

    env_var = PROJECT_PROPERTIES_ENV if is_project else SYSTEM_PROPERTIES_ENV
    if _operator_allows(name, env_var):
        if _CONTROL.search(value):
            raise ValueError(f"The value of property '{name}' contains control characters.")
        return

    if name not in _GRADLE_SWITCHES and (
        not is_project
        or (
            name.startswith(_RESERVED_PROJECT_PREFIXES)
            and not name.startswith(_ALLOWED_PROJECT_PREFIXES)
        )
    ):
        raise ValueError(
            f"Property '{name}' is not on the allowed list. The person who configures this "
            f"server can allow it by adding the name to {env_var}."
        )

    if not _is_plain(value):
        raise ValueError(
            f"The value of property '{name}' is not allowed. Use plain text without URLs, "
            "absolute paths, '..' or shell characters. The person who configures this server "
            f"can allow other values by adding the name to {env_var}."
        )


def validate_task_name(task: str) -> None:
    """Reject task names or project paths that Gradle would read as an option.

    Raises:
        ValueError: If the name is empty, starts with '-' or has control characters.
    """
    if not task.strip() or task.startswith("-") or _CONTROL.search(task):
        raise ValueError(
            f"{task!r} is not a valid task or project path. Pass options through 'args'."
        )


def redact_command(cmd: list[str]) -> str:
    """Join a command for logging, with property values hidden."""
    parts: list[str] = []
    value_next = False
    for arg in cmd:
        split = None if value_next else split_property_flag(arg)
        if value_next or (split and split[1] is not None):
            name, eq, _ = arg.partition("=")
            if split and split[0].startswith("--"):
                # --project-prop=name=value: keep the flag and the name.
                prop_name, eq, _ = (split[1] or "").partition("=")
                name = f"{split[0]}={prop_name}"
            parts.append(f"{name}=***" if eq else arg)
        else:
            parts.append(arg)
        value_next = bool(split and split[1] is None)
    return " ".join(parts)
