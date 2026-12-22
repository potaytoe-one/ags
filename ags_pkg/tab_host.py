"""Zero-overhead POSIX PTY passthrough & local Unix socket bridge for live Terminal tabs.

Runs `agy` natively inside a real macOS Terminal/iTerm/WezTerm/Ghostty tab without
GNU screen's escape-sequence mangling, while exposing a user-only Unix domain socket
so `ags` can inject prompts, answer questions, check liveness, or stop the session remotely.
"""

from __future__ import annotations

import argparse
import errno
import json
import os
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path

try:
    import fcntl
    import pty
    import termios
    import tty
except ImportError:
    fcntl = None  # type: ignore[assignment]
    pty = None  # type: ignore[assignment]
    termios = None  # type: ignore[assignment]
    tty = None  # type: ignore[assignment]

from .win_compat import IS_WINDOWS

AGY_DATA_DIR = Path(
    os.path.expanduser(os.environ.get("AGY_DATA_DIR", "~/.gemini/antigravity-cli"))
)
TABS_DIR = AGY_DATA_DIR / "ags_tabs"
DEFAULT_AGY_BIN = shutil.which("agy") or str(Path.home() / ".local" / "bin" / "agy")
DEFAULT_CLAUDE_BIN = shutil.which("claude") or str(Path.home() / ".local" / "bin" / "claude")
DEFAULT_CODEX_BIN = shutil.which("codex") or str(Path.home() / ".local" / "bin" / "codex")
DEFAULT_PI_BIN = shutil.which("pi") or str(Path.home() / ".local" / "bin" / "pi")


def _write_meta(meta_path: Path, meta: dict[str, object]) -> None:
    try:
        tmp_meta = meta_path.with_suffix(".json.tmp")
        tmp_meta.write_text(json.dumps(meta, indent=2), encoding="utf-8")
        os.replace(tmp_meta, meta_path)
    except OSError:
        pass


def _copy_winsize(src_fd: int, dst_fd: int) -> None:
    if fcntl is None or termios is None:
        return
    try:
        packed = fcntl.ioctl(src_fd, termios.TIOCGWINSZ, struct.pack("HHHH", 0, 0, 0, 0))
        fcntl.ioctl(dst_fd, termios.TIOCSWINSZ, packed)
    except OSError:
        pass


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    total = len(data)
    sent = 0
    while sent < total:
        try:
            n = os.write(fd, view[sent:])
            if n <= 0:
                break
            sent += n
        except OSError as exc:
            if exc.errno in (errno.EINTR, errno.EAGAIN):
                time.sleep(0.005)
                continue
            break


def _handle_client(conn: socket.socket, master_fd: int, child_pid: int) -> bool:
    """Process one local JSON command from `ags`. Returns False if session should quit."""
    keep_running = True
    try:
        conn.settimeout(0.5)
        raw = b""
        while len(raw) < 65536:
            chunk = conn.recv(8192)
            if not chunk:
                break
            raw += chunk
            if b"\n" in chunk:
                break
        msg = json.loads(raw.decode("utf-8", errors="replace").strip() or "{}")
        action = msg.get("action", "")

        if action == "ping":
            conn.sendall(b'{"ok":true}\n')
        elif action == "send_prompt":
            text = str(msg.get("text") or "").strip("\r\n")
            if text:
                if "\n" in text:
                    payload = f"\x1b[200~{text}\x1b[201~".encode("utf-8")
                else:
                    payload = text.encode("utf-8")
                _write_all(master_fd, payload)
                time.sleep(0.045)
                _write_all(master_fd, b"\r")
            conn.sendall(b'{"ok":true}\n')
        elif action == "send_keys":
            seq = str(msg.get("keys") or "")
            if seq:
                _write_all(master_fd, seq.encode("utf-8"))
            conn.sendall(b'{"ok":true}\n')
        elif action == "quit":
            keep_running = False
            try:
                os.killpg(child_pid, signal.SIGTERM)
            except OSError:
                try:
                    os.kill(child_pid, signal.SIGTERM)
                except OSError:
                    pass
            conn.sendall(b'{"ok":true}\n')
        else:
            conn.sendall(b'{"ok":false,"error":"unknown action"}\n')
    except Exception as exc:
        try:
            err_msg = json.dumps({"ok": False, "error": str(exc)}).encode("utf-8") + b"\n"
            conn.sendall(err_msg)
        except OSError:
            pass
    finally:
        try:
            conn.close()
        except OSError:
            pass
    return keep_running


def run_host(
    agy_bin: str,
    cid: str,
    short_key: str,
    title: str,
    workspace: str,
    initial_prompt: str,
    provider: str = "agy",
    extra_dirs: list[str] | None = None,
) -> int:
    if workspace and os.path.isdir(workspace):
        os.chdir(workspace)

    TABS_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(TABS_DIR, 0o700)
    except OSError:
        pass

    sock_path = TABS_DIR / f"{short_key}.sock"
    meta_path = TABS_DIR / f"{short_key}.json"

    for stale in (sock_path,):
        try:
            if stale.exists() or stale.is_symlink():
                stale.unlink()
        except OSError:
            pass

    cmd: list[str] = [agy_bin]
    if provider == "claude":
        if cid:
            cmd.extend(["--resume", cid])
        for d in (extra_dirs or []):
            if d and os.path.isdir(d):
                cmd.extend(["--add-dir", d])
        if initial_prompt:
            cmd.append(initial_prompt)
    elif provider == "codex":
        if cid:
            cmd.extend(["resume", "--no-daemon", "--no-alt-screen"])
            for d in (extra_dirs or []):
                if d and os.path.isdir(d):
                    cmd.extend(["--add-dir", d])
            cmd.append(cid)
        else:
            cmd.extend(["--no-daemon", "--no-alt-screen"])
            for d in (extra_dirs or []):
                if d and os.path.isdir(d):
                    cmd.extend(["--add-dir", d])
        if initial_prompt:
            cmd.append(initial_prompt)
    elif provider == "pi":
        if cid:
            cmd.extend(["--session", cid])
        elif title and not title.lower().startswith("new "):
            cmd.extend(["-n", title])
        if initial_prompt:
            cmd.append(initial_prompt)
    else:
        if cid:
            cmd.extend(["--conversation", cid])
        for d in (extra_dirs or []):
            if d and os.path.isdir(d):
                cmd.extend(["--add-dir", d])
        if initial_prompt:
            cmd.extend(["-i", initial_prompt])

    # Set Terminal tab title cleanly via standard OSC 0 with clear provider prefix
    clean_title = (title or short_key).replace("\n", " ").replace("\r", " ")[:48]
    prov_badge = provider if provider in ("claude", "codex", "pi") else "agy"
    if sys.stdout.isatty():
        sys.stdout.write(f"\x1b]0;● {prov_badge} · {clean_title}\x07")
        sys.stdout.flush()

    stdin_fd = sys.stdin.fileno()
    stdout_fd = sys.stdout.fileno()
    is_tty = os.isatty(stdin_fd)

    if IS_WINDOWS or pty is None or not hasattr(socket, "AF_UNIX"):
        from .pty_daemon import run_attach_client, spawn_pty_daemon

        ok_d, sock_or_err, _ = spawn_pty_daemon(
            conversation_id=cid or None,
            title=title,
            workspace=workspace,
            provider=provider,
            initial_prompt=initial_prompt,
            extra_dirs=extra_dirs,
            key_override=short_key if not cid else "",
        )
        if ok_d and os.path.exists(sock_or_err):
            return run_attach_client(sock_or_err, title=title, provider=provider)
        # Direct console fallback if ConPTY daemon could not start
        started_ts = time.time()
        proc_direct = subprocess.Popen(cmd, cwd=workspace or None)
        _write_meta(
            meta_path,
            {
                "key": short_key,
                "cid": cid,
                "provider": provider,
                "title": title,
                "workspace": workspace,
                "pid": os.getpid(),
                "child_pid": proc_direct.pid,
                "tty": f"win-console:{proc_direct.pid}" if IS_WINDOWS else "",
                "sock": "",
                "started_at": started_ts,
            },
        )
        try:
            return proc_direct.wait()
        finally:
            try:
                if meta_path.exists():
                    meta_path.unlink()
            except OSError:
                pass

    try:
        tty_name = os.ttyname(stdin_fd) if (is_tty and hasattr(os, "ttyname")) else ""
    except OSError:
        tty_name = ""

    server_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server_sock.bind(str(sock_path))
    try:
        os.chmod(sock_path, 0o600)
    except OSError:
        pass
    server_sock.listen(8)
    server_sock.setblocking(False)

    child_pid, master_fd = pty.fork()
    if child_pid == 0:
        # Child process: close inherited server socket & exec native `agy`
        try:
            server_sock.close()
        except OSError:
            pass
        os.execvp(cmd[0], cmd)
        os._exit(127)

    # Parent PTY passthrough process
    if is_tty:
        _copy_winsize(stdin_fd, master_fd)

    _write_meta(
        meta_path,
        {
            "pid": os.getpid(),
            "child_pid": child_pid,
            "tty": tty_name,
            "cid": cid,
            "provider": provider,
            "key": short_key,
            "title": title,
            "workspace": os.getcwd(),
            "sock": str(sock_path),
            "started_at": time.time(),
        },
    )

    def _on_winch(_signum, _frame) -> None:
        if is_tty:
            _copy_winsize(stdin_fd, master_fd)
            try:
                os.killpg(child_pid, signal.SIGWINCH)
            except OSError:
                try:
                    os.kill(child_pid, signal.SIGWINCH)
                except OSError:
                    pass

    old_winch = signal.signal(signal.SIGWINCH, _on_winch)
    orig_attrs = termios.tcgetattr(stdin_fd) if is_tty else None

    exit_code = 0
    try:
        if is_tty:
            tty.setraw(stdin_fd)

        running = True
        watch_fds = [master_fd, server_sock]
        if is_tty:
            watch_fds.append(stdin_fd)

        while running:
            try:
                rdy, _, _ = select.select(watch_fds, [], [], 0.5)
            except InterruptedError:
                continue
            except select.error as exc:
                if getattr(exc, "errno", None) == errno.EINTR:
                    continue
                break

            if master_fd in rdy:
                try:
                    out_bytes = os.read(master_fd, 16384)
                except OSError:
                    out_bytes = b""
                if not out_bytes:
                    break
                _write_all(stdout_fd, out_bytes)

            if is_tty and stdin_fd in rdy:
                try:
                    in_bytes = os.read(stdin_fd, 4096)
                except OSError:
                    in_bytes = b""
                if not in_bytes:
                    watch_fds = [f for f in watch_fds if f != stdin_fd]
                else:
                    _write_all(master_fd, in_bytes)

            if server_sock in rdy:
                try:
                    conn, _ = server_sock.accept()
                    if not _handle_client(conn, master_fd, child_pid):
                        running = False
                except OSError:
                    pass

            wpid, wstatus = os.waitpid(child_pid, os.WNOHANG)
            if wpid == child_pid:
                exit_code = os.waitstatus_to_exitcode(wstatus)
                break
    finally:
        if orig_attrs is not None:
            try:
                termios.tcsetattr(stdin_fd, termios.TCSADRAIN, orig_attrs)
            except termios.error:
                pass
        signal.signal(signal.SIGWINCH, old_winch)
        try:
            os.close(master_fd)
        except OSError:
            pass
        try:
            server_sock.close()
        except OSError:
            pass
        for path in (sock_path, meta_path):
            try:
                if path.exists():
                    path.unlink()
            except OSError:
                pass
        try:
            os.waitpid(child_pid, os.WNOHANG)
        except ChildProcessError:
            pass

    return exit_code


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="ags native Terminal tab PTY host")
    ap.add_argument("--provider", choices=("agy", "claude", "codex", "pi"), default="agy")
    ap.add_argument("--agy-bin", default="")
    ap.add_argument("--cid", default="")
    ap.add_argument("--key", required=True)
    ap.add_argument("--title", default="")
    ap.add_argument("--workspace", default="")
    ap.add_argument("--prompt", default="")
    ap.add_argument("--add-dir", action="append", default=[])
    args = ap.parse_args(argv)
    default_bin = (
        DEFAULT_CLAUDE_BIN
        if args.provider == "claude"
        else (
            DEFAULT_CODEX_BIN
            if args.provider == "codex"
            else (DEFAULT_PI_BIN if args.provider == "pi" else DEFAULT_AGY_BIN)
        )
    )
    bin_path = args.agy_bin or default_bin
    return run_host(
        agy_bin=bin_path,
        cid=args.cid,
        short_key=args.key,
        title=args.title,
        workspace=args.workspace,
        initial_prompt=args.prompt,
        provider=args.provider,
        extra_dirs=args.add_dir,
    )


if __name__ == "__main__":
    raise SystemExit(main())
