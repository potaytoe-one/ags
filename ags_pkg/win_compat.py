"""Cross-platform Windows (Win32 ConPTY / Console VT / Winsock) & WSL2 compatibility layer for `ags`.

Zero external dependencies — uses only Python's standard library (`ctypes`, `msvcrt`, `socket`, `subprocess`).
"""

from __future__ import annotations

import json
import os
import select
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

IS_WINDOWS = sys.platform == "win32"
IS_WSL = (not IS_WINDOWS) and bool(os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP"))

GITHUB_RELEASE_BASE = "https://github.com/potaytoe-one/ags/releases/latest/download"


def normalized_arch() -> str:
    import platform

    m = platform.machine().lower()
    if m in ("x86_64", "amd64", "x64"):
        return "amd64"
    if m in ("arm64", "aarch64"):
        return "arm64"
    return m or "amd64"


def platform_daemon_binary_name() -> str:
    arch = normalized_arch()
    if IS_WINDOWS:
        return f"ags-pty-daemon-windows-{arch}.exe"
    if sys.platform == "darwin":
        return f"ags-pty-daemon-darwin-{arch}"
    return f"ags-pty-daemon-linux-{arch}"


def try_download_prebuilt_go_daemon(dest_dir: Path) -> str:
    """Download the prebuilt zero-dependency Go PTY/ConPTY binary from GitHub Releases (used on Windows when `go` isn't installed)."""
    bin_name = platform_daemon_binary_name()
    url = os.environ.get("AGS_PREBUILT_DAEMON_URL", f"{GITHUB_RELEASE_BASE}/{bin_name}").strip()
    if not url:
        return ""
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_path = dest_dir / bin_name
        if dest_path.is_file() and dest_path.stat().st_size > 100_000:
            return str(dest_path)
        tmp_path = dest_dir / f".{bin_name}.{os.getpid()}.tmp"
        req = urllib.request.Request(url, headers={"User-Agent": "ags-cli/1.2.0"})
        with urllib.request.urlopen(req, timeout=12.0) as resp:
            payload = resp.read()
        if len(payload) < 100_000:
            return ""
        tmp_path.write_bytes(payload)
        if not IS_WINDOWS:
            os.chmod(tmp_path, 0o755)
        os.replace(tmp_path, dest_path)
        return str(dest_path)
    except Exception:
        return ""


def is_pid_alive(pid: int) -> bool:
    if pid <= 1:
        return False
    if IS_WINDOWS:
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            h_proc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not h_proc:
                return False
            try:
                exit_code = ctypes.c_ulong(0)
                ok = kernel32.GetExitCodeProcess(h_proc, ctypes.byref(exit_code))
                return bool(ok and exit_code.value == STILL_ACTIVE)
            finally:
                kernel32.CloseHandle(h_proc)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def terminate_process_tree(pid: int) -> None:
    if pid <= 1:
        return
    if IS_WINDOWS:
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2.5,
                check=False,
            )
            return
        except (OSError, subprocess.SubprocessError):
            pass
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
        return
    try:
        os.killpg(pid, signal.SIGTERM)
    except OSError:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass


def is_valid_external_tty(tty_val: str) -> bool:
    t = (tty_val or "").strip()
    if not t or t in ("/dev/tty", "/dev/null"):
        return False
    if t.startswith("win-console:"):
        pid_part = t[len("win-console:") :].strip()
        if pid_part.isdigit():
            return is_pid_alive(int(pid_part))
        return IS_WINDOWS
    return bool((t.startswith("/dev/tty") or t.startswith("/dev/pts/")) and os.path.exists(t))


def resolve_daemon_tcp_addr(sock_path: str) -> str:
    """If `sock_path` is a Windows TCP pointer (`tcp://127.0.0.1:<port>`) or `<key>.json` has `tcp_addr`, return `host:port`."""
    if not sock_path:
        return ""
    p = Path(sock_path)
    try:
        if p.is_file() and p.stat().st_size < 128:
            head = p.read_text(encoding="utf-8", errors="ignore").strip()
            if head.startswith("tcp://"):
                return head[6:].strip()
    except OSError:
        pass
    for jp in (p.with_suffix(".json"), Path(os.path.realpath(sock_path)).with_suffix(".json")):
        if jp.is_file():
            try:
                md = json.loads(jp.read_text(encoding="utf-8"))
                if isinstance(md, dict):
                    addr = str(md.get("tcp_addr") or "").strip()
                    if addr:
                        return addr
            except (OSError, ValueError):
                continue
    return ""


def connect_daemon_socket(sock_path: str, timeout: float = 0.85) -> socket.socket:
    """Connect to a `pty_daemon` over either Unix Domain Socket (macOS/Linux) or 127.0.0.1 TCP (Windows)."""
    tcp_addr = resolve_daemon_tcp_addr(sock_path)
    if tcp_addr and ":" in tcp_addr:
        host, port_s = tcp_addr.rsplit(":", 1)
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        for opt in (socket.SO_SNDBUF, socket.SO_RCVBUF):
            try:
                s.setsockopt(socket.SOL_SOCKET, opt, 1048576)
            except OSError:
                pass
        s.settimeout(timeout)
        s.connect((host, int(port_s)))
        return s

    if not hasattr(socket, "AF_UNIX"):
        raise OSError("AF_UNIX unavailable and no tcp_addr found for daemon")
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    for opt in (socket.SO_SNDBUF, socket.SO_RCVBUF):
        try:
            s.setsockopt(socket.SOL_SOCKET, opt, 1048576)
        except OSError:
            pass
    s.settimeout(timeout)
    s.connect(sock_path)
    return s


def read_selectable(sel_target: Any, max_bytes: int = 16384) -> bytes:
    """Read raw bytes from either a POSIX file descriptor (`int`) or a Winsock `socket.socket`."""
    if isinstance(sel_target, socket.socket):
        return sel_target.recv(max_bytes)
    return os.read(int(sel_target), max_bytes)


def write_stdout_bytes(stdout_fd: int, data: bytes) -> None:
    """Atomically write UTF-8 / ANSI frame bytes to stdout across macOS, Linux, and Windows."""
    if not data:
        return
    if IS_WINDOWS:
        try:
            buf = getattr(sys.stdout, "buffer", None)
            if buf is not None:
                buf.write(data)
                buf.flush()
                return
        except OSError:
            pass
        mv_w = memoryview(data)
        sent_w = 0
        while sent_w < len(mv_w):
            n_w = os.write(stdout_fd, mv_w[sent_w:])
            if n_w <= 0:
                break
            sent_w += n_w
        return

    mv = memoryview(data)
    total = len(mv)
    sent = 0
    deadline = time.monotonic() + 1.5
    while sent < total:
        try:
            n = os.write(stdout_fd, mv[sent:])
            if n <= 0:
                break
            sent += n
        except BlockingIOError:
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            select.select([], [stdout_fd], [], min(0.08, rem))
        except InterruptedError:
            continue
        except OSError as exc:
            if exc.errno in (11, 35):
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                select.select([], [stdout_fd], [], min(0.08, rem))
                continue
            break


class WinConsoleVTBridge:
    """Enable Win32 Truecolor VT Output + VT/Mouse Input and bridge console stdin into a `select()`-ready Winsock pair."""

    def __init__(self) -> None:
        self._orig_in_mode: int | None = None
        self._orig_out_mode: int | None = None
        self._orig_cp: int = 0
        self._orig_out_cp: int = 0
        self._h_in: Any = None
        self._h_out: Any = None
        self.r_sock: socket.socket | None = None
        self._w_sock: socket.socket | None = None
        self._stop_ev = threading.Event()
        self._thread: threading.Thread | None = None

    def enter(self) -> socket.socket:
        try:
            r_s, w_s = (
                socket.socketpair(socket.AF_INET, socket.SOCK_STREAM)
                if IS_WINDOWS
                else socket.socketpair()
            )
        except OSError:
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.bind(("127.0.0.1", 0))
            srv.listen(1)
            w_s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                w_s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            w_s.connect(srv.getsockname())
            r_s, _ = srv.accept()
            srv.close()
        r_s.setblocking(False)
        self.r_sock = r_s
        self._w_sock = w_s
        self._stop_ev.clear()

        if IS_WINDOWS:
            import ctypes

            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            STD_INPUT_HANDLE = -10
            STD_OUTPUT_HANDLE = -11
            ENABLE_PROCESSED_OUTPUT = 0x0001
            ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
            DISABLE_NEWLINE_AUTO_RETURN = 0x0008
            ENABLE_WINDOW_INPUT = 0x0008
            ENABLE_MOUSE_INPUT = 0x0010
            ENABLE_EXTENDED_FLAGS = 0x0080
            ENABLE_VIRTUAL_TERMINAL_INPUT = 0x0200

            self._orig_cp = kernel32.GetConsoleCP()
            self._orig_out_cp = kernel32.GetConsoleOutputCP()
            kernel32.SetConsoleCP(65001)
            kernel32.SetConsoleOutputCP(65001)

            self._h_in = kernel32.GetStdHandle(STD_INPUT_HANDLE)
            self._h_out = kernel32.GetStdHandle(STD_OUTPUT_HANDLE)

            in_mode = ctypes.c_ulong(0)
            if kernel32.GetConsoleMode(self._h_in, ctypes.byref(in_mode)):
                self._orig_in_mode = in_mode.value
                new_in = ENABLE_VIRTUAL_TERMINAL_INPUT | ENABLE_MOUSE_INPUT | ENABLE_WINDOW_INPUT | ENABLE_EXTENDED_FLAGS
                kernel32.SetConsoleMode(self._h_in, new_in)

            out_mode = ctypes.c_ulong(0)
            if kernel32.GetConsoleMode(self._h_out, ctypes.byref(out_mode)):
                self._orig_out_mode = out_mode.value
                new_out = out_mode.value | ENABLE_PROCESSED_OUTPUT | ENABLE_VIRTUAL_TERMINAL_PROCESSING | DISABLE_NEWLINE_AUTO_RETURN
                kernel32.SetConsoleMode(self._h_out, new_out)

            self._thread = threading.Thread(target=self._win_reader_loop, daemon=True)
            self._thread.start()
        return r_s

    def _win_reader_loop(self) -> None:
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        WAIT_OBJECT_0 = 0
        buf = ctypes.create_unicode_buffer(2048)
        n_read = ctypes.c_ulong(0)
        w_s = self._w_sock
        h_in = self._h_in
        if w_s is None or not h_in:
            return
        while not self._stop_ev.is_set():
            rc = kernel32.WaitForSingleObject(h_in, 35)
            if self._stop_ev.is_set():
                break
            if rc != WAIT_OBJECT_0:
                continue
            n_avail = ctypes.c_ulong(0)
            if kernel32.GetNumberOfConsoleInputEvents(h_in, ctypes.byref(n_avail)) and n_avail.value == 0:
                continue
            if kernel32.ReadConsoleW(h_in, buf, 2048, ctypes.byref(n_read), None) and n_read.value > 0:
                data = buf[: n_read.value].encode("utf-8", errors="replace")
                try:
                    w_s.sendall(data)
                except OSError:
                    break

    def leave(self) -> None:
        self._stop_ev.set()
        if self._w_sock is not None:
            try:
                self._w_sock.close()
            except OSError:
                pass
            self._w_sock = None
        if self.r_sock is not None:
            try:
                self.r_sock.close()
            except OSError:
                pass
            self.r_sock = None
        if IS_WINDOWS:
            try:
                import ctypes

                kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
                if self._h_in and self._orig_in_mode is not None:
                    kernel32.SetConsoleMode(self._h_in, self._orig_in_mode)
                if self._h_out and self._orig_out_mode is not None:
                    kernel32.SetConsoleMode(self._h_out, self._orig_out_mode)
                if self._orig_cp:
                    kernel32.SetConsoleCP(self._orig_cp)
                if self._orig_out_cp:
                    kernel32.SetConsoleOutputCP(self._orig_out_cp)
            except Exception:
                pass


def find_windows_terminal_wt() -> str:
    """Locate `wt.exe` on native Windows or WSL2."""
    found = shutil.which("wt.exe") or shutil.which("wt")
    if found:
        return found
    if IS_WINDOWS:
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            cand = os.path.join(local_app, "Microsoft", "WindowsApps", "wt.exe")
            if os.path.isfile(cand):
                return cand
    return ""
