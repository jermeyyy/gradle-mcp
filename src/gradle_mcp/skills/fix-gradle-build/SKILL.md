---
name: fix-gradle-build
description: Diagnose and fix a failing, hanging or slow Gradle build with the gradle-mcp tools. Use when run_task returns success=false, or when a build stalls or runs out of memory.
---
# Fix a Gradle build

Use the gradle-mcp tools for every step. Don't run `./gradlew` in a shell.

## The build fails

1. Read `error` in the `run_task` result. `failed_tasks` gives Gradle's reason for each failed task,
   `compilation_errors` the file, line and message of each compiler error, `failed_tests` the message
   and location of each failed test, and `other_failures` problems outside a task, such as a broken
   build script.
2. If there are compilation errors, fix the first one in each file, because later errors often
   follow from it.
3. If that doesn't explain the failure, read `output`. For the full output, call `get_build_log` with
   the `build_id` from the result, and `contains` to search it. For a stack trace, run the task again
   with `args=["--stacktrace"]`.
4. Verify by running only the failed task, such as `:app:compileKotlin`. That is faster than a
   full `build`. For one test, use `args=["--tests", "com.example.MyTest"]`.
5. When that task passes, run the task that was asked for originally.

To see every failure in one run, pass `args=["--continue"]`.

## The task isn't found

Call `list_projects`, then `list_project_tasks` with the project's path. Use the qualified name,
such as `:app:test`.

## The build is stuck, slow or out of memory

1. Progress names the last task Gradle printed, not always the one running now. A growing time with
   the same last task usually means a long task is working, so wait before you step in.
2. Call `daemon_status`. Many busy daemons compete for memory. `recently_stopped` says why a daemon
   ended, such as running out of memory.
3. Call `get_gradle_config` and check the `-Xmx` value in `jvm_args`.
4. Call `cancel_build` to stop one build. Do this too after a `run_task` call was cancelled, because the
   build may still be running and hold locks that the next build waits for.
5. Call `stop_daemon` only if the daemons are stuck, because it also ends builds that others run on
   this machine.

## Results look out of date

Run the task again with `args=["--rerun-tasks"]` first. Use the `clean` tool only if that doesn't help,
because the next build then starts from nothing.
