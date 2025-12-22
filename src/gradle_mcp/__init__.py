"""Gradle MCP Server - Model Context Protocol server for running Gradle tasks."""

__version__ = "0.1.0"

# Export error models for external use
from gradle_mcp.gradle import CompilationError, ErrorInfo, FailedTask

__all__ = ["CompilationError", "ErrorInfo", "FailedTask"]
