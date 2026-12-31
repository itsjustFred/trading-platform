"""PROTOTYPE: run ``runner.cli`` commands without paying for the imports each time.

    python -m runner.warm_run serve            # keep this running
    python -m runner.warm_run run --strategy … # same arguments as runner.cli

The server has imported ``runner.cli`` and forks one child per command, so every
run still gets its own process and starts from the same clean state. The client
is a small process that hands over its arguments and its stdin/stdout/stderr.

A command runs warm only when the server is a stand-in for a new process: same
interpreter, checkout, working directory rules and environment, and no loaded
source file changed since. In every other case the client runs the normal
``python -m runner.cli`` itself. ``TP_WARM_RUN_DEBUG=1`` says which one it was.
"""

from __future__ import annotations

import array
import contextlib
import gc
import hashlib
import json
import os
import select
import signal
import socket
import stat
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
#: Differ between two shells without meaning anything to a backtest.
_IGNORED_ENV = frozenset({"_", "PWD", "OLDPWD", "SHLVL", "COLUMNS", "LINES", "TP_WARM_RUN_DEBUG"})
IDLE_SECONDS = 900.0
_PEER = struct.Struct("3i")


def _environment() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if key not in _IGNORED_ENV}


def _socket_path() -> Path:
    """One socket per interpreter, checkout and environment, in a private directory."""
    identity = json.dumps([sys.executable, repr(sys.flags), str(ROOT), sorted(_environment().items())])
    digest = hashlib.sha256(identity.encode()).hexdigest()[:20]
    base = os.environ.get("XDG_RUNTIME_DIR")
    if not base:
        raise PermissionError("XDG_RUNTIME_DIR is not set, so there is no private place")
    folder = Path(base) / f"tp-warm-run-{os.getuid()}"
    folder.mkdir(mode=0o700, exist_ok=True)
    info = folder.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError(f"{folder} is not a private directory")
    return folder / f"{digest}.sock"


def _peer_is_me(connection: socket.socket) -> bool:
    raw = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, _PEER.size)
    return _PEER.unpack(raw)[1] == os.getuid()


# ─── client ──────────────────────────────────────────────────────────────────


def _debug(text: str) -> None:
    if os.environ.get("TP_WARM_RUN_DEBUG"):
        print(f"warm_run: {text}", file=sys.stderr, flush=True)


def _run_cold(arguments: list[str], reason: str) -> None:
    _debug(f"cold ({reason})")
    os.execv(sys.executable, [sys.executable, "-m", "runner.cli", *arguments])


def _client(arguments: list[str]) -> int:
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        connection.connect(str(_socket_path()))
    except OSError as error:
        _run_cold(arguments, type(error).__name__)
    if not _peer_is_me(connection):
        _run_cold(arguments, "the server belongs to another user")
    request = json.dumps({"arguments": arguments, "cwd": os.getcwd(), "umask": _umask()}).encode()
    descriptors = array.array("i", [0, 1, 2])
    connection.sendmsg(
        [struct.pack("!I", len(request))],
        [(socket.SOL_SOCKET, socket.SCM_RIGHTS, descriptors)],
    )
    connection.sendall(request)
    # A signal ends this process, the connection closes, the server stops the run.
    answer = connection.recv(1)
    if answer != b"y":
        _run_cold(arguments, "the server's code is out of date")
    _debug("warm")
    result = connection.recv(4)
    if len(result) < 4:
        print("warm_run: the server went away during the run", file=sys.stderr)
        return 1
    code = struct.unpack("!i", result)[0]
    if code < 0:
        signal.signal(-code, signal.SIG_DFL)
        os.kill(os.getpid(), -code)
    return code


def _umask() -> int:
    current = os.umask(0o077)
    os.umask(current)
    return current


# ─── server ──────────────────────────────────────────────────────────────────


def _source_stamps() -> dict[str, tuple[int, int]]:
    """Size and mtime of every loaded file of this checkout, plus its settings files."""
    files = {
        str(path)
        # A copy: reading an attribute of a lazy module can import more modules.
        for module in list(sys.modules.values())
        if (path := getattr(module, "__file__", None)) and str(path).startswith(f"{ROOT}/")
    }
    stamps = {}
    for name in sorted({*files, *(str(ROOT / n) for n in (".env", ".accounts.env", "uv.lock"))}):
        try:
            info = os.stat(name)
        except OSError:
            stamps[name] = (-1, -1)
        else:
            stamps[name] = (info.st_size, info.st_mtime_ns)
    return stamps


def _receive(connection: socket.socket) -> tuple[dict, list[int]]:
    header, ancillary, _flags, _address = connection.recvmsg(4, socket.CMSG_SPACE(3 * 4))
    descriptors = array.array("i")
    for level, kind, data in ancillary:
        if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
            descriptors.frombytes(data[: len(data) - len(data) % 4])
    remaining = struct.unpack("!I", header)[0]
    body = b""
    while len(body) < remaining:
        chunk = connection.recv(remaining - len(body))
        if not chunk:
            raise ConnectionError("the client went away")
        body += chunk
    return json.loads(body), list(descriptors)


def _run_in_child(request: dict, descriptors: list[int]) -> None:
    """Become the command: its streams, directory and arguments, then ``runner.cli``."""
    os.setsid()
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    signal.signal(signal.SIGINT, signal.default_int_handler)
    for target, descriptor in enumerate(descriptors):
        os.dup2(descriptor, target)
    for descriptor in descriptors:
        if descriptor > 2:
            os.close(descriptor)
    os.umask(request["umask"])
    os.chdir(request["cwd"])
    sys.path[0] = request["cwd"]
    sys.argv = [str(ROOT / "runner" / "cli.py"), *request["arguments"]]
    from runner import cli

    cli.main()


def _supervise(connection: socket.socket, request: dict, descriptors: list[int]) -> None:
    """Start the command, report its exit code, stop it when the client goes away."""
    child = os.fork()
    if child == 0:
        connection.close()
        code = 1
        try:
            _run_in_child(request, descriptors)
            code = 0
        except SystemExit as stop:
            if stop.code is None or isinstance(stop.code, int):
                code = stop.code or 0
            else:
                print(stop.code, file=sys.stderr)
        except BaseException:  # except-kind: loop-survival - traceback printed, exit code 1, the server goes on
            sys.excepthook(*sys.exc_info())
        finally:
            _finish(code)
    handle = os.pidfd_open(child)
    ready, _, _ = select.select([handle, connection], [], [])
    if handle not in ready:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(child, signal.SIGTERM)
    _pid, status = os.waitpid(child, 0)
    with contextlib.suppress(OSError):
        connection.sendall(struct.pack("!i", os.waitstatus_to_exitcode(status)))


def _finish(code: int) -> None:
    """Leave like an interpreter does, without running the server's own cleanup twice."""
    import atexit

    atexit._run_exitfuncs()
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(OSError, ValueError):
            stream.flush()
    os._exit(code & 0xFF)


def _serve_connection(
    connection: socket.socket, stamps: dict[str, tuple[int, int]], listener: socket.socket
) -> bool:
    """Take one request and fork for it. False means the server's code is out of date."""
    connection.setblocking(True)
    if not _peer_is_me(connection):
        return True
    try:
        request, descriptors = _receive(connection)
    except (OSError, ValueError, struct.error):
        return True
    fresh = _source_stamps() == stamps
    connection.sendall(b"y" if fresh else b"n")
    if fresh and os.fork() == 0:
        listener.close()
        signal.signal(signal.SIGCHLD, signal.SIG_DFL)
        _supervise(connection, request, descriptors)
        os._exit(0)
    for descriptor in descriptors:
        os.close(descriptor)
    return fresh


def _serve() -> int:
    # Before the import: it adds settings from ``.env`` to the environment, and a
    # client that is compared with this server has not imported anything.
    path = _socket_path()
    from runner import cli  # noqa: F401 - the import is what the server is for

    # The children inherit every loaded object; do not let each of them walk through
    # all of these again on every collection.
    gc.collect()
    gc.freeze()
    with contextlib.suppress(FileNotFoundError):
        path.unlink()
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(path))
    listener.listen(16)
    listener.settimeout(IDLE_SECONDS)
    signal.signal(signal.SIGCHLD, signal.SIG_IGN)
    stamps = _source_stamps()
    print(f"warm_run: ready, {len(stamps)} source files, {path}", file=sys.stderr, flush=True)
    try:
        while True:
            try:
                connection, _address = listener.accept()
            except TimeoutError:
                return 0
            with connection:
                if not _serve_connection(connection, stamps, listener):
                    return 0
    finally:
        with contextlib.suppress(FileNotFoundError):
            path.unlink()


if __name__ == "__main__":
    if sys.argv[1:] == ["serve"]:
        sys.exit(_serve())
    sys.exit(_client(sys.argv[1:]))
