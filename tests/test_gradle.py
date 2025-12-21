"""Tests for the Gradle wrapper."""

import pytest
import os
from pathlib import Path
from gradle_mcp.gradle import GradleWrapper, GradleTask, GradleProject


class TestGradleWrapper:
    """Test suite for GradleWrapper."""

    def test_is_cleaning_task_with_clean(self):
        """Test that 'clean' is recognized as a cleaning task."""
        wrapper = GradleWrapper.__new__(GradleWrapper)
        assert wrapper._is_cleaning_task("clean") is True

    def test_is_cleaning_task_with_clean_build(self):
        """Test that 'cleanBuild' is recognized as a cleaning task."""
        wrapper = GradleWrapper.__new__(GradleWrapper)
        assert wrapper._is_cleaning_task("cleanBuild") is True

    def test_is_cleaning_task_with_clean_test(self):
        """Test that 'cleanTest' is recognized as a cleaning task."""
        wrapper = GradleWrapper.__new__(GradleWrapper)
        assert wrapper._is_cleaning_task("cleanTest") is True

    def test_is_not_cleaning_task_with_build(self):
        """Test that 'build' is not recognized as a cleaning task."""
        wrapper = GradleWrapper.__new__(GradleWrapper)
        assert wrapper._is_cleaning_task("build") is False

    def test_is_not_cleaning_task_with_test(self):
        """Test that 'test' is not recognized as a cleaning task."""
        wrapper = GradleWrapper.__new__(GradleWrapper)
        assert wrapper._is_cleaning_task("test") is False

    def test_is_not_cleaning_task_with_assemble(self):
        """Test that 'assemble' is not recognized as a cleaning task."""
        wrapper = GradleWrapper.__new__(GradleWrapper)
        assert wrapper._is_cleaning_task("assemble") is False

    def test_cleaning_task_case_insensitive(self):
        """Test that cleaning task detection is case-insensitive."""
        wrapper = GradleWrapper.__new__(GradleWrapper)
        assert wrapper._is_cleaning_task("Clean") is True
        assert wrapper._is_cleaning_task("CLEAN") is True
        assert wrapper._is_cleaning_task("CLEANBUILD") is True


class TestGradleWrapperEnvConfig:
    """Test suite for environment configuration."""

    def test_gradle_project_root_env_var(self):
        """Test that GRADLE_PROJECT_ROOT environment variable is respected."""
        # Save original env var if it exists
        original = os.getenv("GRADLE_PROJECT_ROOT")
        
        try:
            # Set custom project root
            os.environ["GRADLE_PROJECT_ROOT"] = "/tmp/test-project"
            # This would fail because gradlew doesn't exist, but that's expected
            # We're just testing that the env var is read
            with pytest.raises(FileNotFoundError):
                wrapper = GradleWrapper("/tmp/test-project")
        finally:
            # Restore original
            if original:
                os.environ["GRADLE_PROJECT_ROOT"] = original
            else:
                os.environ.pop("GRADLE_PROJECT_ROOT", None)

    def test_gradle_wrapper_custom_path(self):
        """Test that custom wrapper path can be set after initialization."""
        wrapper = GradleWrapper.__new__(GradleWrapper)
        wrapper.project_root = Path(".")
        
        # Simulate setting a custom wrapper path
        custom_path = Path("/custom/path/gradlew")
        wrapper.wrapper_script = custom_path
        
        assert wrapper.wrapper_script == custom_path

    def test_validate_gradle_args_rejects_tests_for_non_test_task(self):
        """_validate_gradle_args should reject --tests when not running a test task."""
        wrapper = GradleWrapper.__new__(GradleWrapper)
        # args with --tests should be rejected if tasks do not include a test task
        with pytest.raises(ValueError):
            wrapper._validate_gradle_args(["--tests", "com.example.MyTest"], tasks=["build"])

    def test_validate_gradle_args_allows_tests_for_test_task(self):
        """_validate_gradle_args should allow --tests when running a test task."""
        wrapper = GradleWrapper.__new__(GradleWrapper)
        # Should not raise for test tasks
        wrapper._validate_gradle_args(["--tests", "com.example.MyTest"], tasks=[":module:test"])

    def test_validate_gradle_args_allows_tests_with_equals_syntax(self):
        """--tests=... syntax should also be allowed for test tasks."""
        wrapper = GradleWrapper.__new__(GradleWrapper)
        wrapper._validate_gradle_args(["--tests=com.example.MyTest"], tasks=["test"])

    def test_validate_gradle_args_allows_multiple_tests_flags(self):
        """Multiple --tests occurrences should be allowed for test tasks."""
        wrapper = GradleWrapper.__new__(GradleWrapper)
        # Two separate --tests flags should both be accepted
        wrapper._validate_gradle_args([
            "--tests",
            "com.example.FirstTest",
            "--tests",
            "com.example.SecondTest",
        ], tasks=["test"])

    def test_validate_gradle_args_allows_tests_with_comma_list(self):
        """--tests with a comma-separated list should be allowed for test tasks."""
        wrapper = GradleWrapper.__new__(GradleWrapper)
        # A single --tests with comma-separated patterns
        wrapper._validate_gradle_args([
            "--tests=com.example.FirstTest,com.example.SecondTest"
        ], tasks=[":module:test"])


class TestGradlePropertiesReading:
    """Test suite for Gradle properties reading."""

    def test_read_gradle_properties(self, tmp_path):
        """Test reading gradle.properties file."""
        # Create gradle.properties with test content
        props_file = tmp_path / "gradle.properties"
        props_file.write_text("org.gradle.jvmargs=-Xmx2g\norg.gradle.daemon=true\n")
        
        # Create a fake gradlew script to pass initialization
        gradlew = tmp_path / "gradlew"
        gradlew.write_text("#!/bin/bash\necho 'fake gradlew'")
        gradlew.chmod(0o755)
        
        # Create GradleWrapper and verify properties are read
        wrapper = GradleWrapper(str(tmp_path))
        props = wrapper.gradle_properties
        
        assert props.get("org.gradle.jvmargs") == "-Xmx2g"
        assert props.get("org.gradle.daemon") == "true"

    def test_read_gradle_properties_with_comments(self, tmp_path):
        """Test that comments are ignored."""
        # Create file with # comments
        props_file = tmp_path / "gradle.properties"
        props_file.write_text(
            "# This is a comment\n"
            "org.gradle.jvmargs=-Xmx2g\n"
            "# Another comment\n"
            "org.gradle.daemon=true\n"
            "  # Comment with leading spaces\n"
        )
        
        # Create a fake gradlew script
        gradlew = tmp_path / "gradlew"
        gradlew.write_text("#!/bin/bash\necho 'fake gradlew'")
        gradlew.chmod(0o755)
        
        # Verify only key=value pairs are parsed
        wrapper = GradleWrapper(str(tmp_path))
        props = wrapper.gradle_properties
        
        assert len(props) == 2
        assert props.get("org.gradle.jvmargs") == "-Xmx2g"
        assert props.get("org.gradle.daemon") == "true"

    def test_read_gradle_properties_missing_file(self, tmp_path):
        """Test behavior when gradle.properties doesn't exist."""
        # Create a fake gradlew script but no gradle.properties
        gradlew = tmp_path / "gradlew"
        gradlew.write_text("#!/bin/bash\necho 'fake gradlew'")
        gradlew.chmod(0o755)
        
        # Create GradleWrapper with no gradle.properties
        wrapper = GradleWrapper(str(tmp_path))
        
        # Verify empty dict is returned
        props = wrapper.gradle_properties
        assert props == {}

    def test_read_wrapper_properties(self, tmp_path):
        """Test reading gradle-wrapper.properties."""
        # Create gradle/wrapper/gradle-wrapper.properties
        wrapper_dir = tmp_path / "gradle" / "wrapper"
        wrapper_dir.mkdir(parents=True)
        wrapper_props = wrapper_dir / "gradle-wrapper.properties"
        wrapper_props.write_text(
            "distributionUrl=https\\://services.gradle.org/distributions/gradle-8.5-bin.zip\n"
            "distributionBase=GRADLE_USER_HOME\n"
        )
        
        # Create a fake gradlew script
        gradlew = tmp_path / "gradlew"
        gradlew.write_text("#!/bin/bash\necho 'fake gradlew'")
        gradlew.chmod(0o755)
        
        # Verify distributionUrl is read
        wrapper = GradleWrapper(str(tmp_path))
        props = wrapper.wrapper_properties
        
        assert "distributionUrl" in props
        assert "gradle-8.5-bin.zip" in props["distributionUrl"]
        assert props.get("distributionBase") == "GRADLE_USER_HOME"

    def test_read_wrapper_properties_missing_file(self, tmp_path):
        """Test behavior when wrapper properties doesn't exist."""
        # Create a fake gradlew script but no wrapper properties
        gradlew = tmp_path / "gradlew"
        gradlew.write_text("#!/bin/bash\necho 'fake gradlew'")
        gradlew.chmod(0o755)
        
        wrapper = GradleWrapper(str(tmp_path))
        
        # Verify empty dict is returned
        props = wrapper.wrapper_properties
        assert props == {}


class TestEnvironmentHandling:
    """Test suite for environment variable handling."""

    def test_build_execution_environment_includes_gradle_opts(self, tmp_path):
        """Test that JVM args from gradle.properties are added to GRADLE_OPTS."""
        # Create gradle.properties with org.gradle.jvmargs
        props_file = tmp_path / "gradle.properties"
        props_file.write_text("org.gradle.jvmargs=-Xmx2g -XX:MaxMetaspaceSize=512m\n")
        
        # Create a fake gradlew script
        gradlew = tmp_path / "gradlew"
        gradlew.write_text("#!/bin/bash\necho 'fake gradlew'")
        gradlew.chmod(0o755)
        
        wrapper = GradleWrapper(str(tmp_path))
        
        # Clear GRADLE_OPTS if present
        import os
        original_opts = os.environ.pop("GRADLE_OPTS", None)
        
        try:
            # Call _build_execution_environment()
            env = wrapper._build_execution_environment()
            
            # Verify GRADLE_OPTS includes the jvm args
            assert "GRADLE_OPTS" in env
            assert "-Xmx2g" in env["GRADLE_OPTS"]
            assert "-XX:MaxMetaspaceSize=512m" in env["GRADLE_OPTS"]
        finally:
            # Restore original
            if original_opts:
                os.environ["GRADLE_OPTS"] = original_opts

    def test_build_execution_environment_merges_existing_opts(self, tmp_path, monkeypatch):
        """Test that existing GRADLE_OPTS are preserved and merged."""
        # Set GRADLE_OPTS in environment
        monkeypatch.setenv("GRADLE_OPTS", "-Xms512m")
        
        # Create gradle.properties with jvm args
        props_file = tmp_path / "gradle.properties"
        props_file.write_text("org.gradle.jvmargs=-Xmx2g\n")
        
        # Create a fake gradlew script
        gradlew = tmp_path / "gradlew"
        gradlew.write_text("#!/bin/bash\necho 'fake gradlew'")
        gradlew.chmod(0o755)
        
        wrapper = GradleWrapper(str(tmp_path))
        env = wrapper._build_execution_environment()
        
        # Verify both are in final GRADLE_OPTS
        assert "-Xms512m" in env["GRADLE_OPTS"]
        assert "-Xmx2g" in env["GRADLE_OPTS"]

    def test_build_execution_environment_sets_gradle_user_home(self, tmp_path, monkeypatch):
        """Test that GRADLE_USER_HOME is set if not present."""
        # Ensure GRADLE_USER_HOME not in env
        monkeypatch.delenv("GRADLE_USER_HOME", raising=False)
        
        # Create a fake gradlew script
        gradlew = tmp_path / "gradlew"
        gradlew.write_text("#!/bin/bash\necho 'fake gradlew'")
        gradlew.chmod(0o755)
        
        wrapper = GradleWrapper(str(tmp_path))
        
        # Call _build_execution_environment()
        env = wrapper._build_execution_environment()
        
        # Verify GRADLE_USER_HOME is set
        assert "GRADLE_USER_HOME" in env
        assert ".gradle" in env["GRADLE_USER_HOME"]

    def test_build_execution_environment_preserves_gradle_user_home(self, tmp_path, monkeypatch):
        """Test that existing GRADLE_USER_HOME is preserved."""
        # Set custom GRADLE_USER_HOME
        custom_home = "/custom/gradle/home"
        monkeypatch.setenv("GRADLE_USER_HOME", custom_home)
        
        # Create a fake gradlew script
        gradlew = tmp_path / "gradlew"
        gradlew.write_text("#!/bin/bash\necho 'fake gradlew'")
        gradlew.chmod(0o755)
        
        wrapper = GradleWrapper(str(tmp_path))
        
        # Call _build_execution_environment()
        env = wrapper._build_execution_environment()
        
        # Verify original value is preserved
        assert env["GRADLE_USER_HOME"] == custom_home
