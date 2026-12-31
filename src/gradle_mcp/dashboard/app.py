"""Flask application for the Gradle MCP Dashboard with WebSocket support."""

import asyncio
import socket
import threading
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from flask import Flask, jsonify, render_template, request
from flask_socketio import SocketIO, emit, join_room

from .daemon_monitor import DaemonMonitor, DaemonStatusError
from . import log_store


# How often the daemon list is refreshed while a page is open
REFRESH_SECONDS = 15.0
# How many log entries a log page shows
LOG_PAGE_SIZE = 500
# How long new log entries are collected before they are sent to the log pages
LOG_BATCH_SECONDS = 0.2
# Socket.IO room of the pages that show logs
LOG_ROOM = "logs"

# Global SocketIO instance for emitting events from other modules
_socketio: SocketIO | None = None
_app: Flask | None = None

# Held while sending logs, so that a batch read before a clear can't arrive after it
_log_send_lock = threading.Lock()
_last_sent_log_id = 0
_log_batch_scheduled = threading.Event()


def get_socketio() -> SocketIO | None:
    """Get the global SocketIO instance."""
    return _socketio


def daemons_event(monitor: DaemonMonitor, fresh: bool = False) -> tuple[str, Any]:
    """Get the event that tells pages about the daemons, or why they are unknown."""
    try:
        return "daemons_update", [d.to_dict() for d in monitor.get_daemons(fresh=fresh)]
    except DaemonStatusError as e:
        return "daemons_error", {"error": str(e)}


def schedule_log_batch() -> None:
    """Send new log entries to the open log pages soon, together with others that follow."""
    if not (_app and _app.config["log_viewers"]) or _log_batch_scheduled.is_set():
        return
    _log_batch_scheduled.set()
    timer = threading.Timer(LOG_BATCH_SECONDS, _send_log_batch)
    timer.daemon = True
    timer.start()


def _send_log_batch() -> None:
    """Send the entries added since the last batch, skipping any a page would drop right away."""
    global _last_sent_log_id
    # Cleared before reading, so an entry added from now on schedules the next batch
    _log_batch_scheduled.clear()
    with _log_send_lock:
        entries = log_store.get_logs(limit=LOG_PAGE_SIZE, after_id=_last_sent_log_id)
        if entries and _socketio:
            _last_sent_log_id = entries[-1]["id"]
            _socketio.emit("new_logs", entries, namespace="/", to=LOG_ROOM)


def emit_builds_changed() -> None:
    """Notify clients that active builds have changed."""
    if _socketio:
        # Get builds immediately to capture current state
        builds = log_store.get_active_builds()
        
        # Emit from a background thread to ensure it works from async context
        def do_emit():
            if _socketio:
                _socketio.emit("builds_update", builds, namespace="/")
        
        threading.Thread(target=do_emit, daemon=True).start()


def emit_daemons_changed() -> None:
    """Notify clients that daemon status may have changed."""
    if _socketio and _app and _app.config["clients"]:
        # Schedule a delayed refresh to allow daemon status to update
        import time
        
        def delayed_emit():
            time.sleep(0.5)  # Small delay to let gradle daemon status update
            if _socketio and _app:
                monitor: DaemonMonitor = _app.config.get("daemon_monitor")
                if monitor:
                    _socketio.emit(*daemons_event(monitor, fresh=True), namespace="/")
        
        # Run in a separate thread to not block
        import threading
        threading.Thread(target=delayed_emit, daemon=True).start()


def find_available_port(start_port: int = 3333) -> int:
    """Find an available port starting from the given port.

    Args:
        start_port: Port number to start searching from.

    Returns:
        An available port number.
    """
    port = start_port
    max_attempts = 100

    for _ in range(max_attempts):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", port))
                return port
        except OSError:
            port += 1

    raise RuntimeError(f"Could not find an available port after {max_attempts} attempts")


def create_app(daemon_monitor: DaemonMonitor) -> tuple[Flask, SocketIO]:
    """Create and configure the Flask application with SocketIO.

    Args:
        daemon_monitor: DaemonMonitor instance for daemon management.

    Returns:
        Tuple of (Flask application, SocketIO instance).
    """
    global _socketio, _app

    # Get the template and static directories relative to this file
    template_dir = Path(__file__).parent / "templates"
    static_dir = Path(__file__).parent / "static"

    app = Flask(
        __name__,
        template_folder=str(template_dir),
        static_folder=str(static_dir),
    )
    app.config["SECRET_KEY"] = "gradle-mcp-dashboard"

    # Initialize SocketIO with threading mode - important for background emits
    socketio = SocketIO(
        app, 
        async_mode="threading",
        # No cors_allowed_origins, so only the dashboard's own pages can connect
        logger=False,
        engineio_logger=False,
    )
    _socketio = socketio
    _app = app

    # Store monitor in app config for access in routes
    app.config["daemon_monitor"] = daemon_monitor
    # IDs of connected pages. Without any, there is no need to ask Gradle for its status
    app.config["clients"] = set()
    # IDs of connected pages that show logs. Without any, new log lines aren't sent at all
    app.config["log_viewers"] = set()

    @app.before_request
    def reject_other_websites() -> Any:
        """Refuse changes requested by a page of another website."""
        origin = request.headers.get("Origin")
        if request.method == "POST" and origin and urlsplit(origin).netloc != request.host:
            return jsonify({"success": False, "error": "Request from another website"}), 403
        return None

    @app.errorhandler(DaemonStatusError)
    def status_check_failed(error: DaemonStatusError) -> Any:
        """Answer API requests that need the daemons with why they are unknown."""
        return jsonify({"error": str(error)}), 503

    @app.route("/")
    def index() -> str:
        """Dashboard index page."""
        return render_template("index.html")

    @app.route("/logs/<daemon_id>")
    def log_viewer(daemon_id: str) -> str:
        """Log viewer page for a specific daemon."""
        return render_template("logs.html", daemon_id=daemon_id, page_size=LOG_PAGE_SIZE)

    @app.route("/api/daemons")
    def api_daemons() -> Any:
        """API endpoint to get list of daemons."""
        monitor: DaemonMonitor = app.config["daemon_monitor"]
        daemons = monitor.get_daemons()
        return jsonify([d.to_dict() for d in daemons])

    @app.route("/api/sessions")
    def api_sessions() -> Any:
        """API endpoint to get active sessions."""
        monitor: DaemonMonitor = app.config["daemon_monitor"]
        sessions = monitor.get_active_sessions()
        return jsonify([s.to_dict() for s in sessions])

    @app.route("/api/builds")
    def api_builds() -> Any:
        """API endpoint to get active builds."""
        builds = log_store.get_active_builds()
        return jsonify(builds)

    @app.route("/api/logs/<daemon_pid>")
    def api_logs(daemon_pid: str) -> Any:
        """API endpoint to get build logs."""
        limit = request.args.get("limit", 500, type=int)
        # Gradle doesn't say which daemon ran a build, so all daemons share the build logs
        logs = log_store.get_logs(limit=limit)
        return jsonify(logs)

    @app.route("/api/logs/<daemon_pid>/clear", methods=["POST"])
    def api_clear_logs(daemon_pid: str) -> Any:
        """API endpoint to clear logs."""
        with _log_send_lock:
            log_store.clear_logs()
            socketio.emit("logs_cleared", {}, to=LOG_ROOM)
        return jsonify({"success": True})

    @app.route("/api/daemons/stop", methods=["POST"])
    def api_stop_all_daemons() -> Any:
        """API endpoint to stop all daemons."""
        monitor: DaemonMonitor = app.config["daemon_monitor"]

        try:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            result = loop.run_until_complete(monitor.stop_daemon())
            loop.close()
            socketio.emit("daemons_changed", {})
        except Exception as e:
            result = {"success": False, "error": str(e)}

        return jsonify(result)

    @app.route("/api/daemons/<pid>/stop", methods=["POST"])
    def api_stop_daemon(pid: str) -> Any:
        """API endpoint to stop a specific daemon."""
        monitor: DaemonMonitor = app.config["daemon_monitor"]

        try:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            result = loop.run_until_complete(monitor.stop_daemon(pid))
            loop.close()
            socketio.emit("daemons_changed", {})
        except Exception as e:
            result = {"success": False, "error": str(e)}

        return jsonify(result)

    @app.route("/api/daemons/<pid>/details")
    def api_daemon_details(pid: str) -> Any:
        """API endpoint to get detailed daemon configuration and status."""
        monitor: DaemonMonitor = app.config["daemon_monitor"]

        # Get daemon info
        daemons = monitor.get_daemons()
        daemon = next((d for d in daemons if d.pid == pid), None)

        if not daemon:
            return jsonify({"error": "Daemon not found"}), 404

        # Get Gradle configuration (including runtime JVM args for this daemon)
        from gradle_mcp.gradle import GradleWrapper
        wrapper = GradleWrapper(str(monitor.project_root))
        
        try:
            config = wrapper.get_daemon_specific_config(pid)
        except Exception:
            # Fall back to basic config if daemon-specific extraction fails
            config = wrapper.get_config()
            config["runtime_jvm_args"] = []

        # Get builds for this daemon
        builds = log_store.get_active_builds()
        daemon_builds = [b for b in builds if b.get("daemon_pid") == pid]

        return jsonify({
            "daemon": daemon.to_dict(),
            "config": config,
            "active_builds": daemon_builds
        })

    @app.route("/daemon/<daemon_pid>")
    def daemon_details(daemon_pid: str) -> str:
        """Daemon details page for a specific daemon."""
        return render_template("daemon_details.html", daemon_pid=daemon_pid)

    # SocketIO event handlers
    @socketio.on("connect")
    def handle_connect() -> None:
        """Handle client connection - send initial data."""
        app.config["clients"].add(request.sid)  # type: ignore[attr-defined]
        monitor: DaemonMonitor = app.config["daemon_monitor"]
        emit(*daemons_event(monitor))
        emit("builds_update", log_store.get_active_builds())

    @socketio.on("disconnect")
    def handle_disconnect(*args: object) -> None:
        """Forget a disconnected client."""
        app.config["clients"].discard(request.sid)  # type: ignore[attr-defined]
        app.config["log_viewers"].discard(request.sid)  # type: ignore[attr-defined]

    @socketio.on("request_daemons")
    def handle_request_daemons() -> None:
        """Handle request for daemon status."""
        monitor: DaemonMonitor = app.config["daemon_monitor"]
        emit(*daemons_event(monitor))

    @socketio.on("request_logs")
    def handle_request_logs() -> None:
        """Send the recent logs, and from now on also new ones."""
        with _log_send_lock:
            join_room(LOG_ROOM)
            app.config["log_viewers"].add(request.sid)  # type: ignore[attr-defined]
            emit("logs_update", log_store.get_logs(limit=LOG_PAGE_SIZE))

    return app, socketio


class DashboardServer:
    """Server for the Gradle MCP Dashboard with WebSocket support.

    Runs the Flask-SocketIO application in a background thread.
    """

    def __init__(self, daemon_monitor: DaemonMonitor) -> None:
        """Initialize the dashboard server.

        Args:
            daemon_monitor: DaemonMonitor instance for daemon management.
        """
        self.daemon_monitor = daemon_monitor
        self.app, self.socketio = create_app(daemon_monitor)
        self._server_thread: threading.Thread | None = None
        self._refresh_thread: threading.Thread | None = None
        self._port: int | None = None
        self._running = False

    def start(self, port: int | None = None) -> str:
        """Start the dashboard server in a background thread.

        Args:
            port: Optional port to use. If None, finds an available port.

        Returns:
            URL where the dashboard is running.
        """
        if self._running:
            return f"http://127.0.0.1:{self._port}"

        self._port = port or find_available_port()

        def run_server() -> None:
            """Run the Flask-SocketIO server."""
            import logging

            import flask.cli

            # Flask prints its banner to stdout, which is the MCP protocol channel
            flask.cli.show_server_banner = lambda *args: None

            # Disable verbose logging
            log = logging.getLogger("werkzeug")
            log.setLevel(logging.ERROR)
            engineio_log = logging.getLogger("engineio")
            engineio_log.setLevel(logging.ERROR)
            socketio_log = logging.getLogger("socketio")
            socketio_log.setLevel(logging.ERROR)

            self.socketio.run(
                self.app,
                host="127.0.0.1",
                port=self._port,
                debug=False,
                use_reloader=False,
                allow_unsafe_werkzeug=True,
            )

        def refresh_daemon_status() -> None:
            """Periodically refresh daemon status and push to clients."""
            import time
            while self._running:
                time.sleep(REFRESH_SECONDS)
                if not self._running:
                    break
                if not self.app.config["clients"]:
                    continue
                try:
                    # Sent even if nothing changed since the last refresh, because a page may
                    # have got something else in between, such as an error
                    self.socketio.emit(*daemons_event(self.daemon_monitor), namespace="/")
                except Exception:
                    pass

        # Set before the threads start, because the refresh thread runs only while it is true
        self._running = True

        self._server_thread = threading.Thread(
            target=run_server,
            daemon=True,
            name="gradle-mcp-dashboard",
        )
        self._server_thread.start()

        # Start background daemon status refresh
        self._refresh_thread = threading.Thread(
            target=refresh_daemon_status,
            daemon=True,
            name="gradle-mcp-daemon-refresh",
        )
        self._refresh_thread.start()

        return f"http://127.0.0.1:{self._port}"

    def stop(self) -> None:
        """Stop the dashboard server."""
        self._running = False

    @property
    def url(self) -> str | None:
        """Get the dashboard URL if running."""
        if self._running and self._port:
            return f"http://127.0.0.1:{self._port}"
        return None

    @property
    def is_running(self) -> bool:
        """Check if the server is running."""
        return self._running
