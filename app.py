#!/usr/bin/env python3
"""WorkIt: a small, persistent work-stack app served only on localhost."""

from __future__ import annotations

import argparse
import contextlib
import errno
import fcntl
import json
import os
import signal
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import urlparse


APP_DIR = Path(__file__).resolve().parent
DATA_HOME = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
DATA_DIR = DATA_HOME / "wrkit"
DB_PATH = DATA_DIR / "workstack.sqlite3"
INSTANCE_LOCK_PATH = DATA_DIR / "server.lock"
INSTANCE_STATE_PATH = DATA_DIR / "server.json"
WINDOW_STATE_PATH = DATA_DIR / "window.json"

HOST = "127.0.0.1"
DEFAULT_PORT = 8765
MAX_TASK_LENGTH = 5_000
ALLOWED_LOCK_DAYS = {1, 3, 5, 7}
PRIORITIES = {"high", "low"}


class ApiError(Exception):
    """An expected API error that can be shown directly in the interface."""

    def __init__(self, status: HTTPStatus, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def ensure_data_dir() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)


def connect_db() -> sqlite3.Connection:
    ensure_data_dir()
    connection = sqlite3.connect(DB_PATH, timeout=10)
    connection.row_factory = sqlite3.Row
    return connection


def initialise_database() -> None:
    with connect_db() as connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                text TEXT NOT NULL,
                position INTEGER NOT NULL,
                priority TEXT NOT NULL DEFAULT 'high',
                created_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )
        task_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(tasks)").fetchall()
        }
        if "priority" not in task_columns:
            # Existing single-stack installations become High Priority without
            # dropping or rewriting any task text.
            connection.execute(
                "ALTER TABLE tasks ADD COLUMN priority TEXT NOT NULL DEFAULT 'high'"
            )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS tasks_priority_position_idx "
            "ON tasks(priority, position)"
        )


@contextlib.contextmanager
def write_transaction() -> Iterator[sqlite3.Connection]:
    """Use an immediate SQLite transaction for each ordering mutation."""
    connection = connect_db()
    try:
        connection.execute("BEGIN IMMEDIATE")
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def get_active_lock(connection: sqlite3.Connection) -> float | None:
    row = connection.execute(
        "SELECT value FROM settings WHERE key = 'lock_expires_at'"
    ).fetchone()
    if row is None:
        return None

    try:
        expires_at = float(row["value"])
    except (TypeError, ValueError):
        return None
    return expires_at if expires_at > time.time() else None


def get_saved_priority(connection: sqlite3.Connection) -> str:
    row = connection.execute(
        "SELECT value FROM settings WHERE key = 'view_priority'"
    ).fetchone()
    if row is not None and row["value"] in PRIORITIES:
        return str(row["value"])
    return "high"


def get_effective_priority(connection: sqlite3.Connection) -> str:
    if get_active_lock(connection) is not None:
        return "high"
    return get_saved_priority(connection)


def ordered_tasks(
    connection: sqlite3.Connection, priority: str
) -> list[sqlite3.Row]:
    return connection.execute(
        "SELECT id, text, position FROM tasks "
        "WHERE priority = ? ORDER BY position ASC, id ASC",
        (priority,),
    ).fetchall()


def renumber_tasks(connection: sqlite3.Connection, task_ids: list[int]) -> None:
    connection.executemany(
        "UPDATE tasks SET position = ? WHERE id = ?",
        ((position, task_id) for position, task_id in enumerate(task_ids)),
    )


def make_state(connection: sqlite3.Connection) -> dict[str, Any]:
    expires_at = get_active_lock(connection)
    saved_priority = get_saved_priority(connection)
    priority = "high" if expires_at is not None else saved_priority
    tasks = ordered_tasks(connection, priority)
    return {
        "tasks": [{"id": row["id"], "text": row["text"]} for row in tasks],
        "priority": priority,
        "saved_priority": saved_priority,
        "locked": expires_at is not None,
        "lock_expires_at": expires_at,
        "server_time": time.time(),
    }


def load_state() -> dict[str, Any]:
    connection = connect_db()
    try:
        return make_state(connection)
    finally:
        connection.close()


def require_object(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ApiError(HTTPStatus.BAD_REQUEST, "Expected a JSON object.")
    return value


def require_task_id(payload: dict[str, Any]) -> int:
    task_id = payload.get("task_id")
    if isinstance(task_id, bool) or not isinstance(task_id, int) or task_id < 1:
        raise ApiError(HTTPStatus.BAD_REQUEST, "A valid task id is required.")
    return task_id


def require_current_top_task(
    connection: sqlite3.Connection, task_id: int, priority: str
) -> sqlite3.Row:
    task = connection.execute(
        "SELECT id, text FROM tasks WHERE priority = ? "
        "ORDER BY position ASC, id ASC LIMIT 1",
        (priority,),
    ).fetchone()
    if task is None:
        raise ApiError(HTTPStatus.CONFLICT, "The stack is already empty.")
    if task["id"] != task_id:
        raise ApiError(HTTPStatus.CONFLICT, "The next task changed. The stack has been refreshed.")
    return task


def create_task(payload: dict[str, Any]) -> dict[str, Any]:
    text = payload.get("text")
    placement = payload.get("placement")
    if not isinstance(text, str):
        raise ApiError(HTTPStatus.BAD_REQUEST, "A task needs some text.")
    text = text.strip()
    if not text:
        raise ApiError(HTTPStatus.BAD_REQUEST, "Write a task before adding it to the stack.")
    if len(text) > MAX_TASK_LENGTH:
        raise ApiError(HTTPStatus.BAD_REQUEST, "That task is a little too long.")
    if placement not in {"top", "bottom"}:
        raise ApiError(HTTPStatus.BAD_REQUEST, "Choose whether to enter the task at the top or bottom.")

    with write_transaction() as connection:
        priority = get_effective_priority(connection)
        if placement == "top":
            connection.execute(
                "UPDATE tasks SET position = position + 1 WHERE priority = ?",
                (priority,),
            )
            position = 0
        else:
            row = connection.execute(
                "SELECT COALESCE(MAX(position), -1) AS last "
                "FROM tasks WHERE priority = ?",
                (priority,),
            ).fetchone()
            position = int(row["last"]) + 1

        connection.execute(
            "INSERT INTO tasks (text, position, priority, created_at) "
            "VALUES (?, ?, ?, ?)",
            (text, position, priority, time.time()),
        )
        return make_state(connection)


def finish_task(payload: dict[str, Any]) -> dict[str, Any]:
    task_id = require_task_id(payload)
    with write_transaction() as connection:
        priority = get_effective_priority(connection)
        require_current_top_task(connection, task_id, priority)
        connection.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        renumber_tasks(
            connection,
            [row["id"] for row in ordered_tasks(connection, priority)],
        )
        return make_state(connection)


def defer_task(payload: dict[str, Any]) -> dict[str, Any]:
    task_id = require_task_id(payload)
    with write_transaction() as connection:
        if get_active_lock(connection) is not None:
            raise ApiError(
                HTTPStatus.CONFLICT,
                "Defer is unavailable while Lock In is active.",
            )
        priority = get_saved_priority(connection)
        require_current_top_task(connection, task_id, priority)
        task_ids = [row["id"] for row in ordered_tasks(connection, priority)]
        if len(task_ids) > 1:
            renumber_tasks(connection, task_ids[1:] + task_ids[:1])
        return make_state(connection)


def reorder_tasks(payload: dict[str, Any]) -> dict[str, Any]:
    submitted_ids = payload.get("ids")
    if not isinstance(submitted_ids, list) or any(
        isinstance(task_id, bool) or not isinstance(task_id, int) for task_id in submitted_ids
    ):
        raise ApiError(HTTPStatus.BAD_REQUEST, "The new order is invalid.")

    with write_transaction() as connection:
        if get_active_lock(connection) is not None:
            raise ApiError(
                HTTPStatus.CONFLICT,
                "Reordering is unavailable while Lock In is active.",
            )
        priority = get_saved_priority(connection)
        current_ids = [
            row["id"] for row in ordered_tasks(connection, priority)
        ]
        if len(submitted_ids) != len(current_ids) or set(submitted_ids) != set(current_ids):
            raise ApiError(HTTPStatus.CONFLICT, "The stack changed. The order has been refreshed.")
        renumber_tasks(connection, submitted_ids)
        return make_state(connection)


def set_priority(payload: dict[str, Any]) -> dict[str, Any]:
    priority = payload.get("priority")
    if not isinstance(priority, str) or priority not in PRIORITIES:
        raise ApiError(
            HTTPStatus.BAD_REQUEST,
            "Choose either High or Low priority.",
        )

    with write_transaction() as connection:
        if get_active_lock(connection) is not None:
            raise ApiError(
                HTTPStatus.CONFLICT,
                "Priority is fixed to High while Lock In is active.",
            )
        connection.execute(
            "INSERT INTO settings (key, value) VALUES ('view_priority', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (priority,),
        )
        return make_state(connection)


def start_lock_in(payload: dict[str, Any]) -> dict[str, Any]:
    days = payload.get("days")
    confirmed = payload.get("confirmed")
    if isinstance(days, bool) or not isinstance(days, int) or days not in ALLOWED_LOCK_DAYS:
        raise ApiError(HTTPStatus.BAD_REQUEST, "Choose a Lock In duration of 1, 3, 5, or 7 days.")
    if confirmed is not True:
        raise ApiError(HTTPStatus.BAD_REQUEST, "Confirm that you are ready to Lock In.")

    with write_transaction() as connection:
        active_lock = get_active_lock(connection)
        if active_lock is not None:
            raise ApiError(
                HTTPStatus.CONFLICT,
                "A Lock In session is already running.",
            )
        expires_at = time.time() + days * 24 * 60 * 60
        connection.execute(
            "INSERT INTO settings (key, value) VALUES ('lock_expires_at', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(expires_at),),
        )
        return make_state(connection)


STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
}


class WorkItServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class RequestHandler(SimpleHTTPRequestHandler):
    server_version = "WorkIt/1.0"

    def log_message(self, format: str, *args: object) -> None:
        # Keep the detached launcher quiet; unexpected errors still go to stderr.
        return

    def send_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_api_error(self, error: ApiError) -> None:
        self.send_json(error.status, {"error": error.message})

    def read_json_body(self) -> dict[str, Any]:
        content_length = self.headers.get("Content-Length")
        try:
            length = int(content_length or "0")
        except ValueError as error:
            raise ApiError(HTTPStatus.BAD_REQUEST, "Invalid request body.") from error
        if length < 1 or length > 65_536:
            raise ApiError(HTTPStatus.BAD_REQUEST, "Invalid request body.")
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ApiError(HTTPStatus.BAD_REQUEST, "Invalid JSON.") from error
        return require_object(data)

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        try:
            if path == "/api/health":
                self.send_json(HTTPStatus.OK, {"ok": True})
                return
            if path == "/api/state":
                self.send_json(HTTPStatus.OK, load_state())
                return
            if path in STATIC_FILES:
                filename, content_type = STATIC_FILES[path]
                body = (APP_DIR / filename).read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_error(HTTPStatus.NOT_FOUND)
        except ApiError as error:
            self.send_api_error(error)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception:
            self.send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Something went wrong on the local server."})

    def do_POST(self) -> None:
        self.handle_api_mutation()

    def do_PUT(self) -> None:
        self.handle_api_mutation()

    def handle_api_mutation(self) -> None:
        path = urlparse(self.path).path
        endpoints: dict[tuple[str, str], Callable[[dict[str, Any]], dict[str, Any]]] = {
            ("POST", "/api/tasks"): create_task,
            ("POST", "/api/tasks/finish"): finish_task,
            ("POST", "/api/tasks/defer"): defer_task,
            ("PUT", "/api/tasks/order"): reorder_tasks,
            ("PUT", "/api/priority"): set_priority,
            ("POST", "/api/lock"): start_lock_in,
        }
        handler = endpoints.get((self.command, path))
        if handler is None:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        try:
            self.send_json(HTTPStatus.OK, handler(self.read_json_body()))
        except ApiError as error:
            self.send_api_error(error)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception:
            self.send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Something went wrong on the local server."})


class InstanceLock:
    """Keep one background server alive and let later launches reuse it."""

    def __init__(self) -> None:
        self.file: Any | None = None

    def acquire(self) -> bool:
        ensure_data_dir()
        self.file = INSTANCE_LOCK_PATH.open("a+", encoding="utf-8")
        try:
            fcntl.flock(self.file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.file.close()
            self.file = None
            return False
        return True

    def release(self) -> None:
        if self.file is not None:
            fcntl.flock(self.file.fileno(), fcntl.LOCK_UN)
            self.file.close()
            self.file = None


def write_instance_state(port: int) -> None:
    ensure_data_dir()
    payload = {"pid": os.getpid(), "port": port, "url": f"http://{HOST}:{port}"}
    temporary_path = INSTANCE_STATE_PATH.with_suffix(".json.tmp")
    temporary_path.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(temporary_path, INSTANCE_STATE_PATH)


def read_instance_url() -> str | None:
    try:
        payload = json.loads(INSTANCE_STATE_PATH.read_text(encoding="utf-8"))
        url = payload.get("url")
        parsed = urlparse(url) if isinstance(url, str) else None
        if parsed and parsed.scheme == "http" and parsed.hostname == HOST and parsed.port:
            return url
    except (OSError, ValueError, json.JSONDecodeError):
        pass
    return None


def clear_own_instance_state() -> None:
    try:
        payload = json.loads(INSTANCE_STATE_PATH.read_text(encoding="utf-8"))
        if payload.get("pid") == os.getpid():
            INSTANCE_STATE_PATH.unlink(missing_ok=True)
    except (OSError, ValueError, json.JSONDecodeError):
        pass


def server_is_healthy(url: str) -> bool:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"{url}/api/health", timeout=0.4) as response:
            return response.status == HTTPStatus.OK
    except (OSError, urllib.error.URLError, ValueError):
        return False


def find_running_instance_url() -> str | None:
    # A concurrent `workit` launch can arrive just before the first process has
    # written its port file, so give it a short, bounded chance to become ready.
    for _ in range(30):
        url = read_instance_url()
        if url is not None and server_is_healthy(url):
            return url
        time.sleep(0.1)
    return None


def workit_windows() -> list[dict[str, int | str]]:
    """Return WorkIt windows and their current desktop geometry."""
    wmctrl = shutil.which("wmctrl")
    if wmctrl is None:
        return []
    try:
        result = subprocess.run(
            [wmctrl, "-lxG"],
            check=False,
            capture_output=True,
            text=True,
            timeout=1,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    windows: list[dict[str, int | str]] = []
    for line in result.stdout.splitlines():
        fields = line.split(maxsplit=8)
        if len(fields) < 8 or fields[6].rsplit(".", 1)[-1].lower() != "workit":
            continue
        try:
            windows.append(
                {
                    "id": fields[0],
                    "x": int(fields[2]),
                    "y": int(fields[3]),
                    "width": int(fields[4]),
                    "height": int(fields[5]),
                }
            )
        except ValueError:
            continue
    return windows


def window_mode(window_id: str) -> str:
    xprop = shutil.which("xprop")
    if xprop is None:
        return "windowed"
    try:
        result = subprocess.run(
            [xprop, "-id", window_id, "_NET_WM_STATE"],
            check=False,
            capture_output=True,
            text=True,
            timeout=1,
        )
    except (OSError, subprocess.SubprocessError):
        return "windowed"
    if "_NET_WM_STATE_FULLSCREEN" in result.stdout:
        return "fullscreen"
    if (
        "_NET_WM_STATE_MAXIMIZED_HORZ" in result.stdout
        and "_NET_WM_STATE_MAXIMIZED_VERT" in result.stdout
    ):
        return "maximized"
    return "windowed"


def window_client_geometry(window_id: str) -> dict[str, int] | None:
    xwininfo = shutil.which("xwininfo")
    if xwininfo is None:
        return None
    try:
        result = subprocess.run(
            [xwininfo, "-id", window_id, "-stats"],
            check=False,
            capture_output=True,
            text=True,
            timeout=1,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    labels = {
        "Absolute upper-left X": "x",
        "Absolute upper-left Y": "y",
        "Width": "width",
        "Height": "height",
    }
    geometry: dict[str, int] = {}
    try:
        for line in result.stdout.splitlines():
            label, separator, value = line.strip().partition(":")
            if separator and label in labels:
                geometry[labels[label]] = int(value.strip())
    except ValueError:
        return None
    return geometry if len(geometry) == 4 else None


def capture_window_state() -> dict[str, int | str] | None:
    windows = workit_windows()
    if not windows:
        return None
    window = windows[0]
    geometry = window_client_geometry(str(window["id"])) or {
        "x": int(window["x"]),
        "y": int(window["y"]),
        "width": int(window["width"]),
        "height": int(window["height"]),
    }
    return {
        "mode": window_mode(str(window["id"])),
        **geometry,
    }


def load_window_state() -> dict[str, int | str]:
    try:
        state = json.loads(WINDOW_STATE_PATH.read_text(encoding="utf-8"))
        mode = state.get("mode")
        dimensions = [state.get(key) for key in ("x", "y", "width", "height")]
        if (
            mode in {"fullscreen", "maximized", "windowed"}
            and all(isinstance(value, int) for value in dimensions)
            and int(state["width"]) >= 320
            and int(state["height"]) >= 240
        ):
            return {
                "mode": mode,
                "x": int(state["x"]),
                "y": int(state["y"]),
                "width": int(state["width"]),
                "height": int(state["height"]),
            }
    except (OSError, ValueError, json.JSONDecodeError):
        pass
    return {"mode": "maximized", "x": 80, "y": 80, "width": 1200, "height": 800}


def save_window_state(state: dict[str, int | str]) -> None:
    ensure_data_dir()
    temporary_path = WINDOW_STATE_PATH.with_suffix(".json.tmp")
    temporary_path.write_text(json.dumps(state), encoding="utf-8")
    os.replace(temporary_path, WINDOW_STATE_PATH)


def monitor_window_state(stop_event: threading.Event) -> None:
    last_saved = load_window_state()
    while not stop_event.wait(0.25):
        current = capture_window_state()
        if current is not None and current != last_saved:
            try:
                save_window_state(current)
            except OSError:
                continue
            last_saved = current


def desktop_scale_factor() -> float:
    xrdb = shutil.which("xrdb")
    if xrdb is None:
        return 1.0
    try:
        result = subprocess.run(
            [xrdb, "-query"],
            check=False,
            capture_output=True,
            text=True,
            timeout=1,
        )
        for line in result.stdout.splitlines():
            if line.lower().startswith("xft.dpi:"):
                return max(1.0, float(line.split(":", 1)[1].strip()) / 96)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return 1.0


def chromium_window_arguments(state: dict[str, int | str]) -> list[str]:
    mode = str(state["mode"])
    if mode == "fullscreen":
        return ["--start-fullscreen"]
    if mode == "maximized":
        return ["--start-maximized"]
    scale = desktop_scale_factor()
    x = round(int(state["x"]) / scale)
    y = round(int(state["y"]) / scale)
    width = round(int(state["width"]) / scale)
    height = round(int(state["height"]) / scale)
    return [
        f"--window-position={x},{y}",
        f"--window-size={width},{height}",
    ]


def open_browser(url: str) -> bool:
    # Give Chromium the saved state before it creates the window. Applying it
    # afterward causes a visible resize flash.
    window_arguments = chromium_window_arguments(load_window_state())
    browser_commands = [
        ("brave-browser", [f"--app={url}", "--class=WorkIt", *window_arguments]),
        ("google-chrome", [f"--app={url}", "--class=WorkIt", *window_arguments]),
        ("chromium", [f"--app={url}", "--class=WorkIt", *window_arguments]),
        ("chromium-browser", [f"--app={url}", "--class=WorkIt", *window_arguments]),
    ]
    for executable, arguments in browser_commands:
        path = shutil.which(executable)
        if path is None:
            continue
        try:
            subprocess.Popen(
                [path, *arguments],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return True
        except OSError:
            continue
    return False


def create_server() -> WorkItServer:
    try:
        return WorkItServer((HOST, DEFAULT_PORT), RequestHandler)
    except OSError as error:
        if error.errno != errno.EADDRINUSE:
            raise
        return WorkItServer((HOST, 0), RequestHandler)


def handle_termination(_signal_number: int, _frame: Any) -> None:
    """Turn a service-manager stop into the same tidy shutdown as Ctrl+C."""
    raise KeyboardInterrupt


def run_server(open_window: bool) -> int:
    initialise_database()
    instance_lock = InstanceLock()
    if not instance_lock.acquire():
        if open_window:
            running_url = find_running_instance_url()
            if running_url is not None:
                open_browser(running_url)
                return 0
        print("WorkIt is already starting or running.", file=sys.stderr)
        return 1

    server: WorkItServer | None = None
    window_monitor_stop = threading.Event()
    window_monitor: threading.Thread | None = None
    previous_sigterm_handler: Any = None
    try:
        server = create_server()
        port = server.server_port
        url = f"http://{HOST}:{port}"
        write_instance_state(port)
        if open_window and not open_browser(url):
            print(f"Open {url} in a browser to use WorkIt.", file=sys.stderr)
        window_monitor = threading.Thread(
            target=monitor_window_state,
            args=(window_monitor_stop,),
            name="workit-window-state",
            daemon=True,
        )
        window_monitor.start()
        previous_sigterm_handler = signal.signal(signal.SIGTERM, handle_termination)
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        return 0
    finally:
        if previous_sigterm_handler is not None:
            signal.signal(signal.SIGTERM, previous_sigterm_handler)
        if server is not None:
            server.server_close()
        window_monitor_stop.set()
        if window_monitor is not None:
            window_monitor.join(timeout=1)
        clear_own_instance_state()
        instance_lock.release()
    return 0


def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the local WorkIt work-stack app.")
    parser.add_argument(
        "--open",
        action="store_true",
        help="open the app in a compact browser window after the server starts",
    )
    return parser.parse_args()


if __name__ == "__main__":
    sys.exit(run_server(parse_arguments().open))
