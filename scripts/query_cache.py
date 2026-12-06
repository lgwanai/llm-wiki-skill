"""Reuse the local search indexes between nearby Agent CLI queries."""

from __future__ import annotations

import hashlib
import json
import os
import signal
import socket
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from time import monotonic, sleep

_IDLE_SECONDS = 120
_SCRIPT = Path(__file__).resolve()


def _socket_path() -> Path | None:
    if os.name != "posix" or not hasattr(socket, "AF_UNIX"):
        return None

    from config import get_config, get_wiki_dir

    identity = hashlib.sha256()
    context = (
        str(get_wiki_dir()), str(Path.cwd()), sys.executable, sys.path,
        get_config(), os.getenv("TZ"),
        {key: value for key, value in os.environ.items() if key.startswith("LLM_WIKI_")},
    )
    identity.update(json.dumps(context, sort_keys=True, default=str).encode("utf-8"))
    for path in sorted(_SCRIPT.parent.rglob("*.py")):
        revision = path.stat()
        identity.update(os.fsencode(path))
        identity.update(f"{revision.st_mtime_ns}:{revision.st_ctime_ns}:{revision.st_size}".encode())

    directory = Path(tempfile.gettempdir()) / f"llm-wiki-query-{os.getuid()}"
    try:
        directory.mkdir(mode=0o700)
    except FileExistsError:
        pass
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        return None

    endpoint = directory / (identity.hexdigest()[:20] + ".sock")
    return endpoint if len(os.fsencode(endpoint)) < 104 else None


def _connect(endpoint: Path, timeout: float) -> socket.socket:
    client = socket.socket(socket.AF_UNIX)
    client.settimeout(timeout)
    try:
        client.connect(str(endpoint))
    except OSError:
        client.close()
        raise
    return client


def query_with_cached_index(options: dict, timeout: float) -> dict | None:
    """Return None only before sending a query, so fallback never repeats a search."""
    deadline = monotonic() + timeout
    try:
        endpoint = _socket_path()
        if endpoint is None:
            return None
        try:
            client = _connect(endpoint, 0.05)
        except (FileNotFoundError, ConnectionRefusedError):
            subprocess.Popen(
                [sys.executable, str(_SCRIPT), str(endpoint)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            startup_deadline = min(deadline, monotonic() + 0.35)
            while True:
                try:
                    client = _connect(endpoint, 0.05)
                    break
                except (FileNotFoundError, ConnectionRefusedError):
                    if monotonic() >= startup_deadline:
                        return None
                    sleep(0.01)
    except OSError:
        return None

    with client:
        try:
            client.settimeout(max(0.001, deadline - monotonic()))
            request = {"options": options, "deadline": deadline}
            client.sendall(json.dumps(request, ensure_ascii=False).encode("utf-8") + b"\n")
            client.settimeout(max(0.001, deadline - monotonic()))
            with client.makefile("rb") as response:
                line = response.readline()
        except TimeoutError:
            raise
        except OSError as exc:
            raise RuntimeError("The local Wiki query worker disconnected.") from exc
    if not line:
        raise RuntimeError("The local Wiki query worker stopped before returning a result.")
    result = json.loads(line)
    if "error" in result:
        raise RuntimeError(result["error"])
    return result


def _serve(endpoint: Path) -> None:
    # The lock elects one worker per endpoint and permits recovery from a killed worker.
    import fcntl

    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    with endpoint.with_suffix(".lock").open("ab") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        endpoint.unlink(missing_ok=True)
        try:
            with socket.socket(socket.AF_UNIX) as server:
                server.bind(str(endpoint))
                server.listen(4)
                server.settimeout(_IDLE_SECONDS)
                while True:
                    try:
                        client, _ = server.accept()
                    except TimeoutError:
                        return
                    with client:
                        _serve_query(client)
        finally:
            endpoint.unlink(missing_ok=True)


def _serve_query(client: socket.socket) -> None:
    client.settimeout(1.0)
    try:
        with client.makefile("rb") as stream:
            request = json.loads(stream.readline())
        timeout = float(request["deadline"]) - monotonic()
        if not 0 < timeout < float("inf"):
            return
        options = request["options"]
    except (OSError, KeyError, TypeError, ValueError):
        return

    signal.setitimer(signal.ITIMER_REAL, timeout)
    try:
        from query import query_wiki

        result = query_wiki(**options)
        response = {
            key: result[key]
            for key in ("answer", "verification", "filed", "file_back_skipped")
            if key in result
        }
    except Exception as exc:
        response = {"error": str(exc)}
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
    try:
        client.sendall(json.dumps(response, ensure_ascii=False).encode("utf-8") + b"\n")
    except OSError:
        pass


if __name__ == "__main__":
    _serve(Path(sys.argv[1]))
