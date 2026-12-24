"""Detached per-session PTY daemon, embedded high-speed socket client, and pop-out Terminal client.

Each active `ags` terminal session runs inside its own lightweight background `pty_daemon` process
(`~/.gemini/antigravity-cli/ags_tabs/<key>.sock` + `<key>.json`), giving `ags` native `tmux`-class
capabilities with zero external dependencies:
- Survives quitting/restarting `ags` or closing a popped-out `Terminal.app` window.
- Hot-switches instantaneously between **Embedded inside `ags`** (Center Stage / Full-Zoom)
  and **Popped-out standalone `Terminal.app` window** (`Option+O` / `Ctrl+]`) without restarting
  `agy` or `claude` or breaking `presence/*.lock`.
"""

from __future__ import annotations

import argparse
import base64
import errno
import hashlib
import json
import os
import platform
import re
import select
import shutil
import signal
import socket
import sqlite3
import struct
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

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

from .ansi import WIDE_CONT, _EMOJI_MONO_MAP, char_width, normalize_cell_glyph, short_session_key
from .vt_emu import DEFAULT_BG, DEFAULT_FG, RowRuns, VTCell, VTScreen, _is_color_emoji
from .win_compat import (
    IS_WINDOWS,
    WinConsoleVTBridge,
    connect_daemon_socket,
    is_pid_alive,
    is_valid_external_tty,
    platform_daemon_binary_name,
    read_selectable,
    try_download_prebuilt_go_daemon,
    write_stdout_bytes,
)

AGY_DATA_DIR = Path(
    os.path.expanduser(os.environ.get("AGY_DATA_DIR", "~/.gemini/antigravity-cli"))
)
CLAUDE_DATA_DIR = Path(
    os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR", "~/.claude"))
)
CLAUDE_SESSIONS_DIR = CLAUDE_DATA_DIR / "sessions"
CODEX_DATA_DIR = Path(
    os.path.expanduser(os.environ.get("CODEX_HOME", "~/.codex"))
)
PI_AGENT_DIR = Path(
    os.path.expanduser(os.environ.get("PI_CODING_AGENT_DIR", "~/.pi/agent"))
)
PRESENCE_DIR = AGY_DATA_DIR / "presence"
TABS_DIR = AGY_DATA_DIR / "ags_tabs"
AGS_STATE_PATH = AGY_DATA_DIR / "ags_state.json"

_CODEX_ROLLOUT_UUID_RE = re.compile(
    r"rollout-.*?([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\.jsonl$"
)


def _pi_sessions_dir() -> Path:
    s_env = os.environ.get("PI_CODING_AGENT_SESSION_DIR", "").strip()
    if s_env:
        return Path(os.path.expanduser(s_env))
    a_env = os.environ.get("PI_CODING_AGENT_DIR", "").strip()
    base = Path(os.path.expanduser(a_env)) if a_env else PI_AGENT_DIR
    return base / "sessions"


def _parse_pi_session_header_fast(jpath: Path) -> tuple[str, str]:
    try:
        with jpath.open("rb") as fp:
            first_ln = fp.readline(4096)
        if first_ln:
            hdr = json.loads(first_ln.decode("utf-8", errors="replace"))
            if isinstance(hdr, dict) and hdr.get("type") == "session":
                sid = str(hdr.get("id") or "").strip()
                cwd = str(hdr.get("cwd") or "").strip()
                if len(sid) >= 8:
                    return sid, cwd
    except (OSError, ValueError):
        pass
    stem = jpath.stem
    if "_" in stem:
        cand = stem.split("_", 1)[1].strip()
        if len(cand) >= 8:
            return cand, ""
    return "", ""


def _find_pi_bin() -> str:
    env_bin = os.environ.get("PI_BIN", "").strip()
    if env_bin and os.path.isfile(env_bin) and (IS_WINDOWS or os.access(env_bin, os.X_OK)):
        return env_bin
    found = shutil.which("pi")
    if found:
        return found
    home = Path.home()
    candidates = [
        home / ".local" / "bin" / "pi",
        Path("/opt/homebrew/bin/pi"),
        Path("/usr/local/bin/pi"),
        Path("/usr/bin/pi"),
    ]
    if IS_WINDOWS:
        appdata = os.environ.get("APPDATA", "")
        if appdata:
            candidates.insert(0, Path(appdata) / "npm" / "pi.cmd")
            candidates.insert(1, Path(appdata) / "npm" / "pi.exe")
        candidates.append(home / ".local" / "bin" / "pi.exe")
        candidates.append(home / ".local" / "bin" / "pi.cmd")
    nvm_bins = sorted(home.glob(".nvm/versions/node/*/bin/pi"))
    if nvm_bins:
        candidates.append(nvm_bins[-1])
    for cand in candidates:
        if cand.is_file() and (IS_WINDOWS or os.access(cand, os.X_OK)):
            return str(cand)
    return str(home / ".local" / "bin" / "pi")


def _find_codex_bin() -> str:
    env_bin = os.environ.get("CODEX_BIN", "").strip()
    if env_bin and os.path.isfile(env_bin) and os.access(env_bin, os.X_OK):
        return env_bin
    found = shutil.which("codex")
    if found:
        return found
    home = Path.home()
    candidates = [
        home / ".local" / "bin" / "codex",
        Path("/opt/homebrew/bin/codex"),
        Path("/usr/local/bin/codex"),
        Path("/usr/bin/codex"),
    ]
    if IS_WINDOWS:
        appdata = os.environ.get("APPDATA", "")
        if appdata:
            candidates.insert(0, Path(appdata) / "npm" / "codex.cmd")
            candidates.insert(1, Path(appdata) / "npm" / "codex.exe")
        candidates.append(home / ".local" / "bin" / "codex.exe")
    nvm_bins = sorted(home.glob(".nvm/versions/node/*/bin/codex"))
    if nvm_bins:
        candidates.append(nvm_bins[-1])
    candidates.extend([
        Path("/Applications/Codex.app/Contents/Resources/codex"),
        Path("/Applications/ChatGPT.app/Contents/Resources/codex"),
    ])
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return str(home / ".local" / "bin" / "codex")


DEFAULT_AGY_BIN = shutil.which("agy") or str(Path.home() / ".local" / "bin" / "agy")
DEFAULT_CLAUDE_BIN = shutil.which("claude") or str(Path.home() / ".local" / "bin" / "claude")
DEFAULT_CODEX_BIN = _find_codex_bin()
DEFAULT_PI_BIN = _find_pi_bin()

_GO_DAEMON_CACHE: tuple[float, str] = (0.0, "")


def _platform_arch_tag() -> str:
    return f"{sys.platform}-{platform.machine().lower()}"


def _find_go_compiler() -> str:
    found = shutil.which("go")
    if found:
        return found
    win_go = os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Go", "bin", "go.exe")
    for cand in ("/opt/homebrew/bin/go", "/usr/local/go/bin/go", "/usr/local/bin/go", "/usr/bin/go", win_go):
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return ""


def find_go_pty_daemon(allow_jit_build: bool = True) -> str:
    """Locate (or auto-compile / download on Windows) the compiled native Go `ags-pty-daemon` binary.

    Returns `""` when `AGS_PTY_ENGINE=python` (on POSIX) or when neither a prebuilt binary nor Go compiler is present,
    causing `spawn_pty_daemon` to fall back transparently to pure-Python stdlib `pty_daemon` on macOS/Linux.
    """
    global _GO_DAEMON_CACHE
    engine_pref = os.environ.get("AGS_PTY_ENGINE", "auto").strip().lower()
    if engine_pref in ("python", "py", "off", "0") and not IS_WINDOWS:
        return ""
    env_bin = os.environ.get("AGS_GO_DAEMON_BIN", "").strip()
    if env_bin and os.path.isfile(env_bin):
        return env_bin

    now_m = time.monotonic()
    if _GO_DAEMON_CACHE[1] and (now_m - _GO_DAEMON_CACHE[0]) < 30.0 and os.path.isfile(_GO_DAEMON_CACHE[1]):
        return _GO_DAEMON_CACHE[1]

    tag = _platform_arch_tag()
    std_bin_name = platform_daemon_binary_name()
    exe_ext = ".exe" if IS_WINDOWS else ""
    pkg_dir = Path(__file__).resolve().parent
    repo_root = pkg_dir.parent
    go_src_dir = repo_root / "go_daemon"
    user_bin_dir = AGY_DATA_DIR / "bin"

    candidates = [
        pkg_dir / "bin" / std_bin_name,
        pkg_dir / "bin" / f"ags-pty-daemon-{tag}{exe_ext}",
        user_bin_dir / std_bin_name,
        user_bin_dir / f"ags-pty-daemon-{tag}{exe_ext}",
    ]
    path_bin = shutil.which("ags-pty-daemon")
    if path_bin:
        candidates.append(Path(path_bin))

    src_hash = ""
    go_files = sorted(go_src_dir.glob("*.go")) if go_src_dir.is_dir() else []
    if go_files:
        h = hashlib.sha256()
        for gf in go_files:
            try:
                h.update(gf.name.encode("utf-8"))
                h.update(gf.read_bytes())
            except OSError:
                pass
        src_hash = h.hexdigest()[:12]

    if allow_jit_build and go_files and src_hash:
        go_bin = _find_go_compiler()
        stamped_bin = user_bin_dir / f"ags-pty-daemon-{tag}-{src_hash}{exe_ext}"
        if stamped_bin.is_file() and (IS_WINDOWS or os.access(stamped_bin, os.X_OK)):
            _GO_DAEMON_CACHE = (now_m, str(stamped_bin))
            return str(stamped_bin)
        newest_src_mt = max((gf.stat().st_mtime for gf in go_files), default=0.0)
        for pkg_pre in (pkg_dir / "bin" / std_bin_name, pkg_dir / "bin" / f"ags-pty-daemon-{tag}{exe_ext}"):
            if pkg_pre.is_file() and (IS_WINDOWS or os.access(pkg_pre, os.X_OK)) and pkg_pre.stat().st_mtime >= newest_src_mt - 0.5:
                _GO_DAEMON_CACHE = (now_m, str(pkg_pre))
                return str(pkg_pre)
        if go_bin:
            try:
                user_bin_dir.mkdir(parents=True, exist_ok=True)
                tmp_out = user_bin_dir / f".ags-pty-daemon-{tag}.{os.getpid()}.tmp{exe_ext}"
                env_b = os.environ.copy()
                env_b["CGO_ENABLED"] = "0"
                proc = subprocess.run(
                    [go_bin, "build", "-trimpath", "-ldflags=-s -w", "-o", str(tmp_out), "."],
                    cwd=str(go_src_dir),
                    env=env_b,
                    capture_output=True,
                    timeout=25.0,
                    check=False,
                )
                if proc.returncode == 0 and tmp_out.is_file():
                    if not IS_WINDOWS:
                        os.chmod(tmp_out, 0o755)
                    os.replace(tmp_out, stamped_bin)
                    for old_b in user_bin_dir.glob(f"ags-pty-daemon-{tag}-*{exe_ext}"):
                        if old_b != stamped_bin:
                            try:
                                old_b.unlink()
                            except OSError:
                                pass
                    _GO_DAEMON_CACHE = (now_m, str(stamped_bin))
                    return str(stamped_bin)
                try:
                    if tmp_out.exists():
                        tmp_out.unlink()
                except OSError:
                    pass
            except (OSError, subprocess.SubprocessError):
                pass

    for cand in candidates:
        if cand.is_file() and (IS_WINDOWS or os.access(cand, os.X_OK)):
            _GO_DAEMON_CACHE = (now_m, str(cand))
            return str(cand)

    if IS_WINDOWS and allow_jit_build:
        dl = try_download_prebuilt_go_daemon(user_bin_dir)
        if dl:
            _GO_DAEMON_CACHE = (now_m, dl)
            return dl
    return ""


def pty_engine_summary() -> str:
    go_d = find_go_pty_daemon(allow_jit_build=True)
    if go_d:
        return "go native"
    return "python stdlib"


def _set_winsize(fd: int, cols: int, rows: int) -> None:
    if fcntl is None or termios is None:
        return
    try:
        cols_c = max(10, min(500, int(cols)))
        rows_c = max(4, min(250, int(rows)))
        packed = struct.pack("HHHH", rows_c, cols_c, 0, 0)
        fcntl.ioctl(fd, termios.TIOCSWINSZ, packed)
    except OSError:
        pass


def _get_winsize(fd: int, fallback: tuple[int, int] = (120, 36)) -> tuple[int, int]:
    if fcntl is not None and termios is not None:
        try:
            packed = fcntl.ioctl(fd, termios.TIOCGWINSZ, struct.pack("HHHH", 0, 0, 0, 0))
            rows, cols, _, _ = struct.unpack("HHHH", packed)
            if cols > 0 and rows > 0:
                return cols, rows
        except OSError:
            pass
    sz = shutil.get_terminal_size(fallback)
    return sz.columns, sz.lines


def _is_real_external_tty(tty_val: str) -> bool:
    """Return True only if `tty_val` is an active external `/dev/tty*`, `/dev/pts/*`, or `win-console:<pid>`."""
    return is_valid_external_tty(tty_val)


def _write_all(fd: int, data: bytes) -> bool:
    if not data:
        return True
    view = memoryview(data)
    total = len(view)
    sent = 0
    while sent < total:
        try:
            n = os.write(fd, view[sent:])
            if n <= 0:
                return False
            sent += n
        except OSError as exc:
            if exc.errno in (errno.EINTR, errno.EAGAIN):
                time.sleep(0.003)
                continue
            return False
    return True


def _sock_sendall(sock: socket.socket, data: bytes) -> bool:
    """Reliably deliver full payload over blocking or non-blocking AF_UNIX sockets (>8KB macOS sendspace safe)."""
    if not data:
        return True
    view = memoryview(data)
    total = len(view)
    sent = 0
    deadline = time.monotonic() + 2.5
    while sent < total:
        try:
            n = sock.send(view[sent:])
            if n <= 0:
                return False
            sent += n
        except BlockingIOError:
            rem_t = deadline - time.monotonic()
            if rem_t <= 0:
                return False
            try:
                _, w_rdy, _ = select.select([], [sock], [], min(0.25, rem_t))
                if not w_rdy and time.monotonic() >= deadline:
                    return False
            except (OSError, ValueError):
                return False
        except InterruptedError:
            continue
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                time.sleep(0.004)
                continue
            return False
    return True


def _list_open_files_for_pid(pid: int, include_pgrp: bool = False) -> list[str]:
    """Return open file paths for `pid` (or process group `pid`) via `/proc` on Linux or `lsof` on macOS."""
    if pid <= 1:
        return []
    paths: list[str] = []
    if sys.platform.startswith("linux") and os.path.isdir("/proc"):
        target_pids = [pid]
        if include_pgrp:
            try:
                for entry in os.scandir("/proc"):
                    if not entry.name.isdigit():
                        continue
                    ep = int(entry.name)
                    if ep == pid or ep <= 1:
                        continue
                    try:
                        st_raw = Path(f"/proc/{ep}/stat").read_text(encoding="utf-8", errors="ignore")
                        rparen = st_raw.rfind(")")
                        if rparen != -1:
                            fields = st_raw[rparen + 2 :].split()
                            # fields[1] = ppid, fields[2] = pgrp
                            if len(fields) >= 3 and (int(fields[1]) == pid or int(fields[2]) == pid):
                                target_pids.append(ep)
                    except (OSError, ValueError):
                        continue
            except OSError:
                pass
        for tp in target_pids:
            fd_dir = f"/proc/{tp}/fd"
            try:
                for fde in os.scandir(fd_dir):
                    try:
                        dest = os.readlink(fde.path)
                        if dest.endswith(" (deleted)"):
                            dest = dest[:-10]
                        if dest and dest.startswith("/"):
                            paths.append(dest)
                    except OSError:
                        continue
            except OSError:
                continue
        return paths

    lsof_bin = "/usr/sbin/lsof" if os.path.isfile("/usr/sbin/lsof") else (shutil.which("lsof") or "")
    if not lsof_bin:
        return []
    try:
        flag = "-g" if include_pgrp else "-p"
        proc = subprocess.run(
            [lsof_bin, "-n", "-P", "-F", "n", flag, str(pid)],
            capture_output=True,
            text=True,
            timeout=0.85,
            check=False,
        )
        for ln in (proc.stdout or "").splitlines():
            if ln.startswith("n"):
                p_str = ln[1:].strip()
                if p_str:
                    paths.append(p_str)
    except (OSError, subprocess.SubprocessError):
        pass
    return paths


def _discover_child_conversation_id(
    child_pid: int,
    provider: str,
    exclude_cid: str = "",
    started_at: float = 0.0,
    workspace: str = "",
) -> str:
    """Detect newly minted conversation ID for a forked or newly created `agy` / `claude` / `codex` child (~7ms)."""
    if child_pid <= 1:
        return ""
    if provider == "claude":
        cfile = CLAUDE_SESSIONS_DIR / f"{child_pid}.json"
        if cfile.is_file():
            try:
                meta = json.loads(cfile.read_text(encoding="utf-8"))
                sid = str(meta.get("sessionId") or "").strip()
                if len(sid) >= 8 and sid != exclude_cid:
                    return sid
            except (OSError, ValueError):
                pass
        return ""

    if provider == "codex":
        codex_dir = Path(os.path.expanduser(os.environ.get("CODEX_HOME", str(CODEX_DATA_DIR))))
        # 1. Check open `rollout-...-<uuid>.jsonl` file descriptors across the Codex Node->Rust process group
        for p_str in _list_open_files_for_pid(child_pid, include_pgrp=True):
            if ".jsonl" not in p_str:
                continue
            m_ro = _CODEX_ROLLOUT_UUID_RE.search(p_str)
            if m_ro:
                cand_u = m_ro.group(1)
                if cand_u != exclude_cid:
                    return cand_u

        # 2. If Codex flushes/closes rollout JSONL between turns (e.g. after `codex fork` or first prompt),
        #    check `state_*.sqlite` `threads` rows created since `started_at` in `workspace` (excluding claimed IDs).
        if started_at > 0 and codex_dir.is_dir():
            claimed: set[str] = set()
            if TABS_DIR.is_dir():
                my_pid = os.getpid()
                try:
                    for ent in os.scandir(TABS_DIR):
                        if not ent.name.endswith(".json"):
                            continue
                        try:
                            md_o = json.loads(Path(ent.path).read_text(encoding="utf-8"))
                            if int(md_o.get("pid") or 0) != my_pid and int(md_o.get("child_pid") or 0) != child_pid:
                                oc = str(md_o.get("cid") or "").strip()
                                if len(oc) >= 16:
                                    claimed.add(oc)
                        except (OSError, ValueError):
                            continue
                except OSError:
                    pass
            ws_norm = os.path.realpath(workspace) if workspace else ""
            dbs = sorted(codex_dir.glob("state_*.sqlite"))
            if dbs:
                try:
                    con = sqlite3.connect(f"file:{dbs[-1]}?mode=ro", uri=True, timeout=0.4)
                    rows = con.execute(
                        "SELECT id, cwd, created_at FROM threads WHERE created_at >= ? ORDER BY created_at DESC LIMIT 8",
                        (int(started_at) - 3,),
                    ).fetchall()
                    con.close()
                    fallback_fork_cid = ""
                    for r_id, r_cwd, _r_ts in rows:
                        cid_c = str(r_id or "").strip()
                        if len(cid_c) < 16 or cid_c == exclude_cid or cid_c in claimed:
                            continue
                        if ws_norm and r_cwd and os.path.realpath(str(r_cwd)) != ws_norm:
                            if exclude_cid and not fallback_fork_cid:
                                fallback_fork_cid = cid_c
                            continue
                        return cid_c
                    if fallback_fork_cid:
                        return fallback_fork_cid
                except sqlite3.Error:
                    pass
            # 3. Also check recent `sessions/YYYY/MM/DD/rollout-*.jsonl` files created since `started_at`
            sess_root = codex_dir / "sessions"
            if sess_root.is_dir():
                recent_rollouts: list[tuple[float, str]] = []
                try:
                    for jf in sess_root.rglob("rollout-*.jsonl"):
                        try:
                            mt = jf.stat().st_mtime
                        except OSError:
                            continue
                        if mt < (started_at - 1.5):
                            continue
                        m_ro2 = _CODEX_ROLLOUT_UUID_RE.search(jf.name)
                        if m_ro2:
                            u_cand = m_ro2.group(1)
                            if u_cand != exclude_cid and u_cand not in claimed:
                                recent_rollouts.append((mt, u_cand))
                except OSError:
                    pass
                if recent_rollouts:
                    recent_rollouts.sort(key=lambda x: x[0], reverse=True)
                    return recent_rollouts[0][1]
        return ""

    if provider == "pi":
        pi_sdir = _pi_sessions_dir()
        for p_str in _list_open_files_for_pid(child_pid, include_pgrp=True):
            if p_str.endswith(".jsonl") and "sessions" in p_str:
                sid_p, _ = _parse_pi_session_header_fast(Path(p_str))
                if len(sid_p) >= 8 and sid_p != exclude_cid:
                    return sid_p
        if started_at > 0 and pi_sdir.is_dir():
            claimed_pi: set[str] = set()
            if TABS_DIR.is_dir():
                my_pid = os.getpid()
                try:
                    for ent in os.scandir(TABS_DIR):
                        if not ent.name.endswith(".json"):
                            continue
                        try:
                            md_o = json.loads(Path(ent.path).read_text(encoding="utf-8"))
                            if int(md_o.get("pid") or 0) != my_pid and int(md_o.get("child_pid") or 0) != child_pid:
                                oc = str(md_o.get("cid") or "").strip()
                                if len(oc) >= 8:
                                    claimed_pi.add(oc)
                        except (OSError, ValueError):
                            continue
                except OSError:
                    pass
            ws_norm = os.path.realpath(workspace) if workspace else ""
            recent_pi: list[tuple[bool, float, str]] = []
            try:
                for jf in pi_sdir.rglob("*.jsonl"):
                    try:
                        mt = jf.stat().st_mtime
                    except OSError:
                        continue
                    if mt < (started_at - 2.0):
                        continue
                    sid_p, cwd_p = _parse_pi_session_header_fast(jf)
                    if len(sid_p) < 8 or sid_p == exclude_cid or sid_p in claimed_pi:
                        continue
                    same_ws = True
                    if ws_norm and cwd_p:
                        same_ws = os.path.realpath(cwd_p) == ws_norm
                    recent_pi.append((same_ws, mt, sid_p))
            except OSError:
                pass
            if recent_pi:
                recent_pi.sort(key=lambda x: (x[0], x[1]), reverse=True)
                return recent_pi[0][2]
        return ""

    # Fast per-PID open-file check (~0.2ms `/proc` on Linux, ~7ms `lsof` on macOS): strictly check
    # `/presence/<uuid>.lock` (the exclusive active conversation lock held by `agy` — never `/conversations/*.db`!)
    if PRESENCE_DIR.is_dir():
        lock_cands: list[str] = []
        for p_str in _list_open_files_for_pid(child_pid, include_pgrp=False):
            if "/presence/" in p_str and p_str.endswith(".lock"):
                cand = os.path.basename(p_str)[:-5]
                if len(cand) >= 32 and cand != exclude_cid and cand not in lock_cands:
                    lock_cands.append(cand)
        if len(lock_cands) == 1:
            return lock_cands[0]
        if len(lock_cands) > 1:
            best_cid = lock_cands[-1]
            best_mt = -1.0
            brain_d = AGY_DATA_DIR / "brain"
            for c_id in lock_cands:
                tf = brain_d / c_id / ".system_generated" / "logs" / "transcript_full.jsonl"
                try:
                    mt = tf.stat().st_mtime
                except OSError:
                    mt = 0.0
                if mt >= best_mt:
                    best_mt = mt
                    best_cid = c_id
            return best_cid
    return ""


def resolve_live_pty_conversation_id(parent_cid: str, provider: str = "agy") -> str:
    """If `parent_cid` has a live `pty_daemon` whose child switched conversations (via `/resume`, `/new`, `/fork`),
    return the actual live conversation UUID currently open inside that PTY; otherwise return `parent_cid`.
    """
    raw_cid = (parent_cid or "").strip()
    if not raw_cid:
        return ""
    short_k = short_session_key(raw_cid)
    sock_p = TABS_DIR / f"{short_k}.sock"
    cand_jsons = [TABS_DIR / f"{short_k}.json"]
    if sock_p.exists():
        real_sp = os.path.realpath(str(sock_p))
        if real_sp:
            cand_jsons.insert(0, Path(real_sp).with_suffix(".json"))
    for mp in cand_jsons:
        if not mp.is_file():
            continue
        try:
            md = json.loads(mp.read_text(encoding="utf-8"))
            cpid = int(md.get("child_pid") or 0)
            prov_m = str(md.get("provider") or provider or "agy").strip() or "agy"
            if cpid > 1:
                live_cid = _discover_child_conversation_id(cpid, prov_m)
                if len(live_cid) >= 16:
                    return live_cid
        except (OSError, ValueError):
            continue
    return raw_cid


def _vt_screen_is_trust_prompt(vt: VTScreen) -> bool:
    start_r = max(0, vt.rows - 12)
    joined = "\n".join(
        "".join(c[0] for c in vt.grid[r] if c[0]).strip()
        for r in range(start_r, vt.rows)
    )
    return "Yes, I trust this folder" in joined and "No, exit" in joined


def _vt_screen_has_prompt(vt: VTScreen, provider: str = "agy") -> bool:
    """Return True once `agy` / `claude` has finished loading history and mounted its input prompt."""
    if _vt_screen_is_trust_prompt(vt):
        return False
    for r_all in range(vt.rows):
        row_txt = "".join(c[0] for c in vt.grid[r_all] if c[0])
        if "Loading conversation" in row_txt:
            return False
    start_r = max(0, vt.rows - 12)
    tail_lines: list[str] = []
    for r in range(start_r, vt.rows):
        txt = "".join(c[0] for c in vt.grid[r] if c[0]).strip()
        if txt:
            tail_lines.append(txt)
    joined = "\n".join(tail_lines)
    if provider == "agy":
        return "? for shortcuts" in joined
    return ("? for shortcuts" in joined) or any(ln.startswith(("❯", "›")) for ln in tail_lines)


def _record_custom_title_in_state(
    cid: str, title: str, workspace: str, replace_temp_key: str = ""
) -> None:
    if not cid or not title:
        return
    try:
        raw: dict[str, Any] = {}
        if AGS_STATE_PATH.exists():
            raw = json.loads(AGS_STATE_PATH.read_text(encoding="utf-8"))
        cnames = dict(raw.get("custom_names") or {})
        if replace_temp_key and replace_temp_key != cid and replace_temp_key.startswith(("frk", "new")):
            cnames.pop(replace_temp_key, None)
        cnames[cid] = title
        raw["custom_names"] = cnames
        wmap = dict(raw.get("workspaces") or {})
        if replace_temp_key and replace_temp_key != cid and replace_temp_key.startswith(("frk", "new")):
            wmap.pop(replace_temp_key, None)
        if workspace:
            wmap[cid] = workspace
        raw["workspaces"] = wmap
        eng = dict(raw.get("engaged_ts") or {})
        eng[cid] = time.time()
        raw["engaged_ts"] = eng
        tmp = AGS_STATE_PATH.with_suffix(f".json.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(raw, indent=2), encoding="utf-8")
        os.replace(tmp, AGS_STATE_PATH)
    except (OSError, ValueError):
        pass


class _RpcConn:
    """Line-buffered non-blocking JSON RPC connection to the PTY daemon."""

    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self.buf = bytearray()
        self.raw_mode = False
        self.tty_path = ""


def run_daemon(
    bin_path: str,
    cid: str,
    short_key: str,
    title: str,
    workspace: str,
    initial_prompt: str = "",
    provider: str = "agy",
    extra_dirs: list[str] | None = None,
    cols: int = 84,
    rows: int = 30,
    fork_session: bool = False,
    auto_slash: str = "",
    parent_cid: str = "",
    respawn_parent_cid: str = "",
    respawn_parent_title: str = "",
    auto_approve: bool = False,
) -> int:
    """Run detached background PTY server hosting `agy`, `claude`, `codex`, or `pi`."""
    from .safeguard import check_dangerous_approval, detect_vt_decision_prompt, ensure_auto_safe_shim_dir
    if workspace and os.path.isdir(workspace):
        os.chdir(workspace)

    TABS_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(TABS_DIR, 0o700)
    except OSError:
        pass

    sock_path = TABS_DIR / f"{short_key}.sock"
    meta_path = TABS_DIR / f"{short_key}.json"
    alias_sock_path: Path | None = None
    alias_meta_path: Path | None = None

    for stale in (sock_path,):
        try:
            if stale.exists() or stale.is_symlink():
                stale.unlink()
        except OSError:
            pass

    cmd: list[str] = [bin_path]
    if provider == "claude":
        if auto_approve:
            cmd.append("--dangerously-skip-permissions")
        if cid:
            cmd.extend(["--resume", cid])
            if fork_session:
                cmd.append("--fork-session")
        for d in extra_dirs or []:
            if d and os.path.isdir(d):
                cmd.extend(["--add-dir", d])
        if initial_prompt:
            cmd.append(initial_prompt)
    elif provider == "codex":
        cx_flags = ["--no-daemon", "--no-alt-screen"]
        if auto_approve:
            cx_flags.append("--full-auto")
        if cid and fork_session:
            cmd.extend(["fork", *cx_flags])
            for d in extra_dirs or []:
                if d and os.path.isdir(d):
                    cmd.extend(["--add-dir", d])
            cmd.append(cid)
        elif cid:
            cmd.extend(["resume", *cx_flags])
            for d in extra_dirs or []:
                if d and os.path.isdir(d):
                    cmd.extend(["--add-dir", d])
            cmd.append(cid)
        else:
            cmd.extend(cx_flags)
            for d in extra_dirs or []:
                if d and os.path.isdir(d):
                    cmd.extend(["--add-dir", d])
        if initial_prompt:
            cmd.append(initial_prompt)
    elif provider == "pi":
        if cid and fork_session:
            cmd.extend(["--fork", cid])
            if title:
                cmd.extend(["-n", title])
        elif cid:
            cmd.extend(["--session", cid])
        elif title and not title.lower().startswith("new "):
            cmd.extend(["-n", title])
        if initial_prompt:
            cmd.append(initial_prompt)
    else:
        if auto_approve:
            cmd.append("--dangerously-skip-permissions")
        if cid:
            cmd.extend(["--conversation", cid])
        for d in extra_dirs or []:
            if d and os.path.isdir(d):
                cmd.extend(["--add-dir", d])
        if initial_prompt and not auto_slash:
            cmd.extend(["-i", initial_prompt])

    if pty is None or not hasattr(socket, "AF_UNIX"):
        sys.stderr.write("ags: Python POSIX pty_daemon requires Go ConPTY daemon on Windows.\n")
        return 1

    server_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server_sock.bind(str(sock_path))
    try:
        os.chmod(sock_path, 0o600)
    except OSError:
        pass
    server_sock.listen(12)
    server_sock.setblocking(False)

    child_pid, master_fd = pty.fork()
    if child_pid == 0:
        try:
            server_sock.close()
        except OSError:
            pass
        os.environ["TERM"] = "xterm-256color"
        os.environ["COLORTERM"] = "truecolor"
        os.environ.pop("NO_COLOR", None)
        if auto_approve:
            safebin = ensure_auto_safe_shim_dir()
            os.environ["AGS_AUTO_SAFE"] = "1"
            if safebin:
                os.environ["PATH"] = safebin + os.pathsep + os.environ.get("PATH", "")
        _set_winsize(0, cols, rows)
        os.execvp(cmd[0], cmd)
        os._exit(127)

    _set_winsize(master_fd, cols, rows)
    fl = fcntl.fcntl(master_fd, fcntl.F_GETFL)
    fcntl.fcntl(master_fd, fcntl.F_SETFL, fl | os.O_NONBLOCK)

    vt = VTScreen(cols=cols, rows=rows, scrollback_limit=12000)
    conns: dict[int, _RpcConn] = {}

    started_at = time.time()
    first_out_ts = 0.0
    last_out_ts = 0.0
    last_in_ts = started_at
    last_type_echo_ts = 0.0
    last_submit_ts = 0.0
    last_resize_ts = 0.0
    recent_out_bytes = 0
    recent_window_ts = time.monotonic()

    resolved_cid = "" if (fork_session or auto_slash or not cid) else cid
    parent_exclude = cid if (fork_session or auto_slash) else ""
    eff_parent_cid = parent_cid or (cid if (fork_session or auto_slash) else "")
    last_id_probe = 0.0
    # 0 = waiting for prompt, 1 = sent `/fork` text (waiting 160ms to send `\r`), 2 = sent `\r`
    auto_slash_stage = 0 if auto_slash else 2
    post_slash_prompt_sent = not (bool(auto_slash) and bool(initial_prompt))
    auto_slash_sent_ts = 0.0
    resolved_at_ts = 0.0
    parent_respawned = not bool(respawn_parent_cid)
    auto_approve_enabled = bool(auto_approve)
    waiting_decision = False
    decision_text = ""
    last_decision_check_mono = 0.0
    last_auto_approve_ts = 0.0

    def _active_raw_clients() -> list[_RpcConn]:
        return [c for c in conns.values() if c.raw_mode]

    def _is_genuinely_busy(now_w: float) -> bool:
        # Ignore small prompt line-editor echo bursts right after typing printable characters
        if (now_w - last_type_echo_ts) < 0.55 and last_submit_ts < last_type_echo_ts and recent_out_bytes < 1800:
            return False
        # Ignore SIGWINCH viewport redraw bursts when no new prompt was submitted after the resize
        if (now_w - last_resize_ts) < 1.8 and last_submit_ts < last_resize_ts:
            return False
        return (now_w - last_out_ts) < 1.25 and recent_out_bytes > 420

    def _write_meta() -> None:
        raw_list = _active_raw_clients()
        ext_raw = [c for c in raw_list if _is_real_external_tty(c.tty_path)]
        det_tty = ext_raw[-1].tty_path if ext_raw else ""
        now_w = time.time()
        is_busy_now = _is_genuinely_busy(now_w)
        # Never report parent_exclude as this daemon's cid while `/fork` is still minting the new UUID!
        reported_cid = resolved_cid if (fork_session or auto_slash) else (resolved_cid or cid)
        meta = {
            "pid": os.getpid(),
            "child_pid": child_pid,
            "key": short_key,
            "cid": reported_cid,
            "parent_cid": eff_parent_cid,
            "title": title,
            "workspace": workspace,
            "provider": provider,
            "tty": det_tty,
            "detached": bool(ext_raw),
            "sock": str(sock_path),
            "started_at": started_at,
            "last_out_ts": last_out_ts,
            "last_in_ts": last_in_ts,
            "busy": is_busy_now,
            "waiting_decision": waiting_decision,
            "decision_text": decision_text,
            "auto_approve": auto_approve_enabled,
            "daemon": True,
        }
        payload = json.dumps(meta)
        for mp in (meta_path, alias_meta_path):
            if mp is not None:
                try:
                    tmp_mp = mp.with_suffix(f".json.{os.getpid()}.tmp")
                    tmp_mp.write_text(payload, encoding="utf-8")
                    os.replace(tmp_mp, mp)
                except OSError:
                    pass

    _write_meta()

    def _close_conn(fd_key: int) -> None:
        c = conns.pop(fd_key, None)
        if c is not None:
            was_raw = c.raw_mode
            try:
                c.sock.close()
            except OSError:
                pass
            if was_raw:
                _write_meta()

    pending_resize: tuple[int, int] | None = None
    pending_resize_since_mono = 0.0
    last_resize_mono = 0.0

    def _resize_pty(new_c: int, new_r: int) -> None:
        nonlocal last_resize_mono, last_resize_ts
        new_c = max(16, min(400, int(new_c)))
        new_r = max(5, min(200, int(new_r)))
        if new_c == vt.cols and new_r == vt.rows:
            return
        last_resize_mono = time.monotonic()
        last_resize_ts = time.time()
        vt.resize(new_c, new_r)
        _set_winsize(master_fd, new_c, new_r)
        try:
            os.killpg(child_pid, signal.SIGWINCH)
        except OSError:
            try:
                os.kill(child_pid, signal.SIGWINCH)
            except OSError:
                pass

    def _request_resize_pty(new_c: int, new_r: int, immediate: bool = False) -> None:
        """Coalesce rapid window-drag resizes without starving column-width sync during continuous spinners."""
        nonlocal pending_resize, pending_resize_since_mono
        new_c = max(16, min(400, int(new_c)))
        new_r = max(5, min(200, int(new_r)))
        if new_c == vt.cols and new_r == vt.rows:
            pending_resize = None
            pending_resize_since_mono = 0.0
            return
        now_rm = time.monotonic()
        too_soon = (now_rm - last_resize_mono) < 0.12
        # Column mismatch (`new_c != vt.cols`) wraps Ink spinner lines onto multiple rows and corrupts `\x1b[1A`
        # cursor-up redraws if deferred across spinner ticks — only coalesce <120ms drag bursts!
        if not immediate and too_soon:
            if pending_resize is None:
                pending_resize_since_mono = now_rm
            pending_resize = (new_c, new_r)
            return
        pending_resize = None
        pending_resize_since_mono = 0.0
        _resize_pty(new_c, new_r)

    # Ignore SIGHUP and SIGPIPE completely so closing any attached window/client NEVER disturbs the daemon!
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        signal.signal(signal.SIGPIPE, signal.SIG_IGN)
    except (AttributeError, ValueError):
        pass

    keep_running = True

    def _signal_child_group(sig_num: int) -> None:
        try:
            os.killpg(child_pid, sig_num)
        except OSError:
            try:
                os.kill(child_pid, sig_num)
            except OSError:
                pass

    def _on_term(_sig, _frm) -> None:
        nonlocal keep_running
        keep_running = False
        if hasattr(signal, "SIGHUP"):
            _signal_child_group(signal.SIGHUP)
        _signal_child_group(signal.SIGTERM)

    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)

    try:
        while keep_running:
            now_m = time.monotonic()
            now_wall = time.time()
            if now_m - recent_window_ts >= 0.8:
                recent_out_bytes = int(recent_out_bytes * 0.35)
                recent_window_ts = now_m
                if last_out_ts > 0 and (now_wall - last_out_ts) < 4.0:
                    _write_meta()

            # Detect paused tool-approval / decision prompts & apply safeguarded Auto-Approve when armed
            if first_out_ts > 0 and (now_m - last_decision_check_mono) >= 0.32:
                last_decision_check_mono = now_m
                recently_answered = last_submit_ts > 0 and (now_wall - last_submit_ts) < 1.25 and last_out_ts <= last_submit_ts + 0.05
                if not recently_answered and not _is_genuinely_busy(now_wall) and (now_wall - last_out_ts) >= 0.45:
                    all_nonblank = [
                        ln
                        for ln in ("".join(c[0] for c in vt.grid[r] if c[0]).strip() for r in range(vt.rows))
                        if ln
                    ]
                    tail_rows = all_nonblank[-16:]
                    is_wait, d_txt, app_keys = detect_vt_decision_prompt(tail_rows, provider=provider)
                    if is_wait and auto_approve_enabled and app_keys:
                        danger_reason = check_dangerous_approval(tail_rows)
                        if danger_reason:
                            d_txt = f"SAFEGUARD PAUSED ({danger_reason}): {d_txt}"
                        elif (now_wall - last_auto_approve_ts) >= 1.4:
                            _write_all(master_fd, app_keys.encode("utf-8"))
                            last_auto_approve_ts = now_wall
                            last_in_ts = now_wall
                            last_submit_ts = now_wall
                            is_wait = False
                            d_txt = ""
                    if is_wait != waiting_decision or d_txt != decision_text:
                        waiting_decision = is_wait
                        decision_text = d_txt
                        _write_meta()
                elif waiting_decision:
                    waiting_decision = False
                    decision_text = ""
                    _write_meta()

            if pending_resize is not None:
                if (now_m - last_resize_mono) >= 0.12 or (
                    pending_resize_since_mono > 0 and (now_m - pending_resize_since_mono) >= 0.25
                ):
                    pc, pr = pending_resize
                    pending_resize = None
                    pending_resize_since_mono = 0.0
                    _resize_pty(pc, pr)

            # Two-stage non-blocking `/fork` injection once `agy` prompt (`? for shortcuts`) renders on screen
            if auto_slash_stage == 0 and first_out_ts > 0:
                quiet_for = now_wall - last_out_ts
                since_first = now_wall - first_out_ts
                prompt_ready = _vt_screen_has_prompt(vt, provider=provider)
                on_trust = _vt_screen_is_trust_prompt(vt)
                if not on_trust and ((prompt_ready and quiet_for >= 0.28) or since_first >= 25.0):
                    _write_all(master_fd, auto_slash.strip().encode("utf-8"))
                    auto_slash_stage = 1
                    auto_slash_sent_ts = now_wall
                    last_in_ts = now_wall
            elif auto_slash_stage == 1 and (now_wall - auto_slash_sent_ts) >= 0.22:
                _write_all(master_fd, b"\r")
                auto_slash_stage = 2
                auto_slash_sent_ts = now_wall
                last_in_ts = now_wall
            elif (
                auto_slash_stage == 2
                and not resolved_cid
                and auto_slash_sent_ts > 0
                and (now_wall - auto_slash_sent_ts) >= 2.8
            ):
                # Safety retry if a SIGWINCH resize arrived mid-slash or `/fork` stayed unsubmitted at prompt
                tail_s = "\n".join(
                    "".join(c[0] for c in vt.grid[r] if c[0]).strip()
                    for r in range(max(0, vt.rows - 8), vt.rows)
                )
                if auto_slash.strip() in tail_s:
                    _write_all(master_fd, b"\r")
                    auto_slash_stage = 3
                    last_in_ts = now_wall
                elif _vt_screen_has_prompt(vt, provider=provider) and (now_wall - last_out_ts) >= 0.30:
                    _write_all(master_fd, auto_slash.strip().encode("utf-8"))
                    time.sleep(0.18)
                    _write_all(master_fd, b"\r")
                    auto_slash_stage = 3
                    last_in_ts = now_wall

            # Discover newly minted or `/resume`-switched conversation ID (~7ms probe)
            probe_iv = 0.35 if not resolved_cid else (2.5 if provider in ("agy", "codex", "pi") else 999999.0)
            if (now_m - last_id_probe) >= probe_iv:
                last_id_probe = now_m
                found_id = _discover_child_conversation_id(
                    child_pid,
                    provider,
                    exclude_cid=parent_exclude,
                    started_at=started_at,
                    workspace=workspace,
                )
                if found_id and found_id != resolved_cid:
                    was_first_resolve = not resolved_cid
                    resolved_cid = found_id
                    if was_first_resolve:
                        resolved_at_ts = now_wall
                    if was_first_resolve and title:
                        _record_custom_title_in_state(
                            resolved_cid, title, workspace, replace_temp_key=short_key
                        )
                    new_short = short_session_key(resolved_cid)
                    if new_short != short_key:
                        cand_sock = TABS_DIR / f"{new_short}.sock"
                        cand_meta = TABS_DIR / f"{new_short}.json"
                        # Never clobber a real non-symlink socket owned by another live daemon!
                        owned_by_other = False
                        if cand_sock.exists() and not cand_sock.is_symlink():
                            owned_by_other = True
                        elif cand_meta.is_file():
                            try:
                                ex_md = json.loads(cand_meta.read_text(encoding="utf-8"))
                                ex_pid = int(ex_md.get("pid") or 0)
                                if ex_pid > 1 and ex_pid != os.getpid():
                                    os.kill(ex_pid, 0)
                                    owned_by_other = True
                            except (OSError, ValueError):
                                pass
                        if not owned_by_other:
                            try:
                                if cand_sock.exists() or cand_sock.is_symlink():
                                    cand_sock.unlink()
                                os.symlink(sock_path.name, cand_sock)
                                alias_sock_path = cand_sock
                                alias_meta_path = cand_meta
                            except OSError:
                                pass
                    _write_meta()
                    # Bring the temporarily paused parent session right back online in the background (~2ms, non-blocking)!
                    if was_first_resolve and respawn_parent_cid and not parent_respawned:
                        parent_respawned = True
                        try:
                            spawn_pty_daemon(
                                conversation_id=respawn_parent_cid,
                                title=respawn_parent_title or respawn_parent_cid[:8],
                                workspace=workspace,
                                provider=provider,
                                cols=cols,
                                rows=rows,
                                wait_ready=False,
                            )
                        except Exception:
                            pass

            # Only send optional `First Task` prompt AFTER `/fork` has switched `resolved_cid` off the parent!
            if (
                auto_slash_stage == 2
                and not post_slash_prompt_sent
                and resolved_cid
                and resolved_at_ts > 0
                and (now_wall - resolved_at_ts) >= 0.28
            ):
                pay_p = initial_prompt.strip().encode("utf-8")
                if pay_p:
                    _write_all(master_fd, pay_p)
                    time.sleep(0.05)
                    _write_all(master_fd, b"\r")
                post_slash_prompt_sent = True
                last_in_ts = time.time()

            watch_fds: list[int] = [master_fd, server_sock.fileno()]
            watch_fds.extend(conns.keys())
            try:
                rdy, _, _ = select.select(watch_fds, [], [], 0.25)
            except (OSError, ValueError):
                rdy = []

            # 1. Child PTY output
            if master_fd in rdy:
                try:
                    chunk = os.read(master_fd, 32768)
                except OSError as exc:
                    if exc.errno in (errno.EIO, errno.EBADF):
                        break
                    chunk = b""
                if not chunk:
                    break

                now_wall = time.time()
                if first_out_ts <= 0:
                    first_out_ts = now_wall
                last_out_ts = now_wall
                if (now_wall - last_type_echo_ts) > 0.45 or len(chunk) > 1200 or last_submit_ts >= last_type_echo_ts:
                    recent_out_bytes += len(chunk)

                vt.feed(chunk)
                # Coalesce consecutive in-flight PTY bursts (up to 4 extra reads) so atomic `?25l ... ?25h`
                # rewrites from BubbleTea/Ink complete BEFORE any `snap` client samples intermediate cursor coordinates!
                for _ in range(4):
                    try:
                        more_rdy, _, _ = select.select([master_fd], [], [], 0.0012 if not vt.cursor_visible else 0.0)
                    except (OSError, ValueError):
                        break
                    if not more_rdy:
                        break
                    try:
                        more_chunk = os.read(master_fd, 32768)
                    except OSError:
                        break
                    if not more_chunk:
                        break
                    chunk += more_chunk
                    recent_out_bytes += len(more_chunk)
                    vt.feed(more_chunk)

                replies = vt.pop_replies()
                raw_clients = _active_raw_clients()
                ext_tty_clients = [c for c in raw_clients if _is_real_external_tty(c.tty_path)]
                # If no external Terminal.app window is raw-attached, answer DSR/DA/OSC queries immediately!
                if replies and not ext_tty_clients:
                    _write_all(master_fd, replies)

                # Forward raw stream to any attached raw clients (internal `ags` local-VT or detached Terminal window)
                for rc in raw_clients:
                    if not _sock_sendall(rc.sock, chunk):
                        _close_conn(rc.sock.fileno())

            # 2. Accept new local socket connections (raise AF_UNIX buffer from 8KB default to 1MB!)
            if server_sock.fileno() in rdy:
                while True:
                    try:
                        csock, _ = server_sock.accept()
                        for opt in (socket.SO_SNDBUF, socket.SO_RCVBUF):
                            try:
                                csock.setsockopt(socket.SOL_SOCKET, opt, 1048576)
                            except OSError:
                                pass
                        csock.setblocking(False)
                        conns[csock.fileno()] = _RpcConn(csock)
                    except BlockingIOError:
                        break
                    except OSError:
                        break

            # 3. Handle client messages (RPC JSON lines or raw stdin from detached window)
            for cfd in list(conns.keys()):
                if cfd not in rdy:
                    continue
                conn = conns.get(cfd)
                if conn is None:
                    continue
                try:
                    incoming = conn.sock.recv(32768)
                except BlockingIOError:
                    continue
                except OSError:
                    _close_conn(cfd)
                    continue
                if not incoming:
                    _close_conn(cfd)
                    continue

                if conn.raw_mode:
                    # Check for magic out-of-band resize packet `\x00RESIZE:cols,rows\x00`
                    if b"\x00RESIZE:" in incoming:
                        while b"\x00RESIZE:" in incoming:
                            s_i = incoming.find(b"\x00RESIZE:")
                            e_i = incoming.find(b"\x00", s_i + 8)
                            if e_i == -1:
                                break
                            before = incoming[:s_i]
                            spec = incoming[s_i + 8 : e_i].decode("ascii", errors="ignore")
                            incoming = before + incoming[e_i + 1 :]
                            if "," in spec:
                                cs, rs = spec.split(",", 1)
                                if cs.isdigit() and rs.isdigit():
                                    _request_resize_pty(int(cs), int(rs))
                    if incoming:
                        _write_all(master_fd, incoming)
                        last_in_ts = time.time()
                    continue

                conn.buf.extend(incoming)
                if len(conn.buf) > 262144:
                    _close_conn(cfd)
                    continue

                while b"\n" in conn.buf:
                    nl = conn.buf.index(b"\n")
                    line_bytes = bytes(conn.buf[:nl])
                    del conn.buf[: nl + 1]
                    if not line_bytes.strip():
                        continue
                    try:
                        req = json.loads(line_bytes.decode("utf-8", errors="replace"))
                    except ValueError:
                        _sock_sendall(conn.sock, b'{"ok":false,"error":"bad json"}\n')
                        continue

                    act = str(req.get("action") or "")
                    if act == "ping":
                        rep_cid = resolved_cid if (fork_session or auto_slash) else (resolved_cid or cid)
                        ext_raw_p = [c for c in _active_raw_clients() if _is_real_external_tty(c.tty_path)]
                        resp = {
                            "ok": True,
                            "cid": rep_cid,
                            "detached": bool(ext_raw_p),
                            "tty": ext_raw_p[-1].tty_path if ext_raw_p else "",
                        }
                        _sock_sendall(conn.sock, (json.dumps(resp) + "\n").encode("utf-8"))

                    elif act == "in":
                        b64 = str(req.get("b64") or "")
                        if b64:
                            try:
                                raw_in = base64.b64decode(b64)
                                _write_all(master_fd, raw_in)
                                now_in = time.time()
                                last_in_ts = now_in
                                if b"\r" in raw_in or b"\n" in raw_in:
                                    last_submit_ts = now_in
                                else:
                                    last_type_echo_ts = now_in
                                if waiting_decision and any(ch in raw_in for ch in (b"\r", b"\n", b"\x1b", b"\x03", b"y", b"Y", b"n", b"N")):
                                    waiting_decision = False
                                    decision_text = ""
                                    last_submit_ts = now_in
                                    _write_meta()
                            except ValueError:
                                pass
                        if req.get("ack"):
                            _sock_sendall(conn.sock, b'{"ok":true}\n')

                    elif act == "send_keys":
                        seq_s = str(req.get("keys") or "")
                        if seq_s:
                            _write_all(master_fd, seq_s.encode("utf-8"))
                            last_in_ts = time.time()
                        _sock_sendall(conn.sock, b'{"ok":true}\n')

                    elif act == "send_prompt":
                        txt = str(req.get("text") or "").strip("\r\n")
                        if txt:
                            if "\n" in txt and vt.bracketed_paste:
                                pay = f"\x1b[200~{txt}\x1b[201~".encode("utf-8")
                            else:
                                pay = txt.encode("utf-8")
                            _write_all(master_fd, pay)
                            time.sleep(0.035)
                            _write_all(master_fd, b"\r")
                            last_in_ts = time.time()
                        _sock_sendall(conn.sock, b'{"ok":true}\n')

                    elif act == "resize":
                        if not [c for c in _active_raw_clients() if _is_real_external_tty(c.tty_path)]:
                            _request_resize_pty(int(req.get("cols") or vt.cols), int(req.get("rows") or vt.rows))
                        _sock_sendall(conn.sock, b'{"ok":true}\n')

                    elif act == "set_auto_approve":
                        auto_approve_enabled = bool(req.get("enabled", False))
                        last_decision_check_mono = 0.0
                        _write_meta()
                        _sock_sendall(
                            conn.sock,
                            (json.dumps({"ok": True, "auto_approve": auto_approve_enabled}) + "\n").encode("utf-8"),
                        )

                    elif act == "detach_kick":
                        kicked_ttys: list[str] = []
                        for r_fd, r_c in list(conns.items()):
                            if r_c.raw_mode and _is_real_external_tty(r_c.tty_path):
                                kicked_ttys.append(r_c.tty_path)
                                _close_conn(r_fd)
                        _write_meta()
                        resp = {"ok": True, "kicked_ttys": kicked_ttys}
                        _sock_sendall(conn.sock, (json.dumps(resp) + "\n").encode("utf-8"))

                    elif act == "snap":
                        raw_clients = _active_raw_clients()
                        ext_raw = [c for c in raw_clients if _is_real_external_tty(c.tty_path)]
                        req_c = int(req.get("cols") or 0)
                        req_r = int(req.get("rows") or 0)
                        if not ext_raw and req_c >= 16 and req_r >= 5:
                            if (req_c, req_r) != (vt.cols, vt.rows):
                                _request_resize_pty(req_c, req_r)

                        req_seq = int(req.get("seq") or 0)
                        req_off = int(req.get("off") or 0)
                        is_busy_stream = _is_genuinely_busy(now_wall)
                        rep_cid = resolved_cid if (fork_session or auto_slash) else (resolved_cid or cid)
                        if req_seq == vt.seq and req.get("prev_off", -1) == req_off and (req_c, req_r) == (vt.cols, vt.rows):
                            resp = {
                                "ok": True,
                                "unchanged": True,
                                "seq": vt.seq,
                                "cid": rep_cid,
                                "detached": bool(ext_raw),
                                "detached_tty": ext_raw[-1].tty_path if ext_raw else "",
                                "busy": is_busy_stream,
                                "waiting_decision": waiting_decision,
                                "decision_text": decision_text,
                                "auto_approve": auto_approve_enabled,
                                "last_out_ts": last_out_ts,
                                "last_in_ts": last_in_ts,
                                "sb_len": len(vt.scrollback),
                                "pushed_sb": vt.total_pushed_scrollback,
                                "native_sb": vt.native_pushed_sb,
                                "sb_epoch": vt.sb_epoch,
                                "vt_cvis": vt.cursor_visible,
                            }
                        else:
                            rle_rows, actual_off = vt.export_viewport_rle(scroll_offset=req_off)
                            eff_cx, eff_cy, eff_cvis = vt.effective_cursor()
                            resp = {
                                "ok": True,
                                "unchanged": False,
                                "seq": vt.seq,
                                "cid": rep_cid,
                                "cols": vt.cols,
                                "rows": vt.rows,
                                "cx": eff_cx,
                                "cy": eff_cy,
                                "cvis": eff_cvis and (actual_off == 0),
                                "vt_cvis": vt.cursor_visible,
                                "app_cursor": vt.app_cursor_keys,
                                "bpaste": vt.bracketed_paste,
                                "alt": vt.alt_screen,
                                "sb_len": len(vt.scrollback),
                                "pushed_sb": vt.total_pushed_scrollback,
                                "native_sb": vt.native_pushed_sb,
                                "sb_epoch": vt.sb_epoch,
                                "off": actual_off,
                                "detached": bool(ext_raw),
                                "detached_tty": ext_raw[-1].tty_path if ext_raw else "",
                                "busy": is_busy_stream,
                                "waiting_decision": waiting_decision,
                                "decision_text": decision_text,
                                "auto_approve": auto_approve_enabled,
                                "last_out_ts": last_out_ts,
                                "last_in_ts": last_in_ts,
                                "rle": rle_rows,
                            }
                        _sock_sendall(conn.sock, (json.dumps(resp, separators=(",", ":")) + "\n").encode("utf-8"))

                    elif act == "attach_raw":
                        rc_cols = int(req.get("cols") or vt.cols)
                        rc_rows = int(req.get("rows") or vt.rows)
                        conn.tty_path = str(req.get("tty") or "")
                        conn.raw_mode = True
                        conn.buf.clear()
                        has_ext = bool([c for c in _active_raw_clients() if _is_real_external_tty(c.tty_path)])
                        if _is_real_external_tty(conn.tty_path) or not has_ext:
                            _request_resize_pty(rc_cols, rc_rows, immediate=True)
                        _write_meta()
                        # Replay full VT screen immediately so the popped-out Terminal window is populated
                        conn.sock.setblocking(True)
                        _sock_sendall(conn.sock, vt.render_full_ansi())
                        conn.sock.setblocking(False)
                        break

                    elif act in ("quit", "shutdown"):
                        keep_running = False
                        _sock_sendall(conn.sock, b'{"ok":true}\n')
                        if hasattr(signal, "SIGHUP"):
                            _signal_child_group(signal.SIGHUP)
                        _signal_child_group(signal.SIGTERM)
                        break
                    else:
                        _sock_sendall(conn.sock, b'{"ok":false,"error":"unknown action"}\n')

            # 4. Check if child process exited
            try:
                wpid, _ = os.waitpid(child_pid, os.WNOHANG)
                if wpid == child_pid:
                    break
            except ChildProcessError:
                break
    finally:
        for cfd in list(conns.keys()):
            _close_conn(cfd)
        try:
            server_sock.close()
        except OSError:
            pass
        try:
            os.close(master_fd)
        except OSError:
            pass
        # Guarantee child process group exits cleanly and releases presence/*.lock before removing .sock/.json
        child_reaped = False
        try:
            wpid_f, _ = os.waitpid(child_pid, os.WNOHANG)
            child_reaped = (wpid_f == child_pid)
        except ChildProcessError:
            child_reaped = True
        if not child_reaped:
            if hasattr(signal, "SIGHUP"):
                _signal_child_group(signal.SIGHUP)
            _signal_child_group(signal.SIGTERM)
            reap_deadline = time.monotonic() + 0.34
            while time.monotonic() < reap_deadline:
                try:
                    wpid_f, _ = os.waitpid(child_pid, os.WNOHANG)
                    if wpid_f == child_pid:
                        child_reaped = True
                        break
                except ChildProcessError:
                    child_reaped = True
                    break
                time.sleep(0.025)
            if not child_reaped and hasattr(signal, "SIGKILL"):
                _signal_child_group(signal.SIGKILL)
                kill_deadline = time.monotonic() + 0.16
                while time.monotonic() < kill_deadline:
                    try:
                        wpid_f, _ = os.waitpid(child_pid, os.WNOHANG)
                        if wpid_f == child_pid:
                            break
                    except ChildProcessError:
                        break
                    time.sleep(0.02)
        for p in (sock_path, meta_path, alias_sock_path, alias_meta_path):
            if p is not None:
                try:
                    if p.exists() or p.is_symlink():
                        p.unlink()
                except OSError:
                    pass
        if respawn_parent_cid and not parent_respawned:
            try:
                spawn_pty_daemon(
                    conversation_id=respawn_parent_cid,
                    title=respawn_parent_title or respawn_parent_cid[:8],
                    workspace=workspace,
                    provider=provider,
                    cols=cols,
                    rows=rows,
                    wait_ready=False,
                )
            except Exception:
                pass

    return 0


def run_attach_client(sock_path_str: str, title: str = "", provider: str = "agy") -> int:
    """Attach a standalone Terminal window (macOS, Linux, or Windows Terminal) directly to an existing `pty_daemon` socket.

    Pressing `Ctrl+G` or `Ctrl+]` (or closing the window) detaches cleanly back to `ags` WITHOUT killing the session!
    """
    stdin_fd = sys.stdin.fileno()
    stdout_fd = sys.stdout.fileno()
    if not os.isatty(stdin_fd):
        sys.stderr.write("ags attach: requires a TTY\n")
        return 1

    if IS_WINDOWS:
        my_tty = f"win-console:{os.getpid()}"
    else:
        try:
            my_tty = os.ttyname(stdin_fd) if hasattr(os, "ttyname") else ""
        except OSError:
            my_tty = ""

    cols, rows = _get_winsize(stdout_fd)
    try:
        sock = connect_daemon_socket(sock_path_str, timeout=1.5)
    except OSError as exc:
        sys.stderr.write(f"ags: session socket unavailable ({exc})\n")
        return 1

    prov_lbl = provider if provider in ("claude", "codex", "pi") else "agy"
    clean_t = (title or prov_lbl).replace("\n", " ").replace("\r", " ")[:54]
    write_stdout_bytes(stdout_fd, f"\x1b]0;● {prov_lbl} · {clean_t} (Ctrl+B to dock back into ags)\x07".encode("utf-8"))

    hello = json.dumps({"action": "attach_raw", "cols": cols, "rows": rows, "tty": my_tty}) + "\n"
    sock.sendall(hello.encode("utf-8"))

    winch_pending = False

    def _on_winch(_s, _f) -> None:
        nonlocal winch_pending
        winch_pending = True

    old_winch = signal.signal(signal.SIGWINCH, _on_winch) if hasattr(signal, "SIGWINCH") else None
    orig_attrs = None
    win_bridge: WinConsoleVTBridge | None = None
    sel_in: Any = stdin_fd
    if IS_WINDOWS or termios is None or tty is None:
        win_bridge = WinConsoleVTBridge()
        sel_in = win_bridge.enter()
    else:
        orig_attrs = termios.tcgetattr(stdin_fd)
    last_dims = (cols, rows)
    try:
        if win_bridge is None and tty is not None:
            tty.setraw(stdin_fd)
        while True:
            cur_dims = _get_winsize(stdout_fd)
            if cur_dims != last_dims:
                last_dims = cur_dims
                winch_pending = True
            if winch_pending:
                winch_pending = False
                nc, nr = last_dims
                try:
                    sock.sendall(f"\x00RESIZE:{nc},{nr}\x00".encode("ascii"))
                except OSError:
                    break

            try:
                rdy, _, _ = select.select([sel_in, sock], [], [], 0.20)
            except (OSError, ValueError):
                continue

            if sock in rdy:
                try:
                    data = sock.recv(32768)
                except OSError:
                    break
                if not data:
                    break
                write_stdout_bytes(stdout_fd, data)

            if sel_in in rdy:
                try:
                    inp = read_selectable(sel_in, 8192)
                except OSError:
                    break
                if not inp:
                    break
                if b"\x02" in inp or b"\x07" in inp or b"\x1d" in inp:
                    break
                try:
                    sock.sendall(inp)
                except OSError:
                    break
    finally:
        if hasattr(signal, "SIGWINCH") and old_winch is not None:
            signal.signal(signal.SIGWINCH, old_winch)
        if win_bridge is not None:
            win_bridge.leave()
        elif orig_attrs is not None and termios is not None:
            try:
                termios.tcsetattr(stdin_fd, termios.TCSADRAIN, orig_attrs)
            except termios.error:
                pass
        try:
            sock.close()
        except OSError:
            pass
        try:
            write_stdout_bytes(stdout_fd, b"\x1b[0m\x1b[?25h\r\n")
        except OSError:
            pass
    return 0


@dataclass
class PtySnapshot:
    ok: bool = False
    alive: bool = False
    seq: int = 0
    cid: str = ""
    cols: int = 80
    rows: int = 28
    cx: int = 0
    cy: int = 0
    cursor_visible: bool = True
    app_cursor: bool = False
    bracketed_paste: bool = False
    alt_screen: bool = False
    scrollback_len: int = 0
    scroll_offset: int = 0
    detached: bool = False
    detached_tty: str = ""
    busy: bool = False
    waiting_decision: bool = False
    decision_text: str = ""
    auto_approve: bool = False
    last_out_ts: float = 0.0
    last_in_ts: float = 0.0
    rle_rows: list[RowRuns] = field(default_factory=list)


class EmbeddedPtyClient:
    """Persistent, sub-millisecond Unix socket client used by `ags` TUI for the active embedded terminal.

    Prefers direct `attach_raw` local-VTScreen streaming (`tty=""`) so `ags` always runs the latest
    in-memory `VTScreen` parser (including `CSI Z` CBT, `CSI I` CHT, `CSI b` REP, IRM, NBSP normalization)
    even against pre-existing long-running `pty_daemon` processes without restarting them!
    """

    def __init__(self) -> None:
        self.sock_path: str = ""
        self.sock: socket.socket | None = None
        self._rx_buf = bytearray()
        self.last_snap: PtySnapshot = PtySnapshot()
        self._raw_stream_mode: bool = False
        self._fallback_vt: VTScreen | None = None
        self._daemon_engine: str = ""
        self._go_sb_sig: tuple[str, int, int, int] = ("", 0, 0, 0)
        self._fallback_cid: str = ""
        self._expected_cid: str = ""
        self._expected_provider: str = "agy"
        self._scrollback_cache: dict[str, tuple[int, int, list[list[VTCell]]]] = {}
        self._live_pid_cid_cache: dict[int, tuple[float, str]] = {}
        self._active_raw_sb: list[list[VTCell]] = []
        self._active_sb_sig: tuple[str, int, int, int] = ("", 0, 0, 0)
        self._last_sb_stat_mono: float = 0.0
        self._last_sb_stitch_seq: int = -1
        self._last_sb_stitch_mono: float = 0.0
        self._synced_at_pushed_sb: int = 0
        self._last_pushed_sb: int = 0
        self._last_meta_check_mono: float = 0.0
        self._meta_detached: bool = False
        self._meta_detached_tty: str = ""
        self._meta_busy: bool = False
        self._meta_waiting_decision: bool = False
        self._meta_decision_text: str = ""
        self._meta_auto_approve: bool = False
        self._meta_last_out_ts: float = 0.0
        self._meta_last_in_ts: float = 0.0
        self._stable_cx: int = 0
        self._stable_cy: int = 0
        self._last_cvis_mono: float = 0.0
        self._cursor_hidden_since_mono: float = 0.0
        self._last_heal_mono: float = 0.0
        self._last_resize_mono: float = 0.0
        self._pre_resize_rows: list[RowRuns] = []
        self._pre_resize_cursor: tuple[int, int] = (2, 26)
        self._last_sb_epoch: int = -1
        self._last_raw_rx_mono: float = 0.0
        self._rebuild_active: bool = False
        self._rebuild_started_mono: float = 0.0
        self._pre_rebuild_snap: PtySnapshot | None = None
        self._pre_rebuild_anchors: list[tuple[int, str]] = []
        self._pre_rebuild_scroll: int = 0
        self._pre_rebuild_sb_len: int = 0
        self._ctrl_o_armed_until: float = 0.0

    def _drop_socket(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None
        self._rx_buf.clear()
        self._raw_stream_mode = False
        self._fallback_vt = None
        self._daemon_engine = ""
        self._go_sb_sig = ("", 0, 0, 0)
        self._active_raw_sb = []
        self._active_sb_sig = ("", 0, 0, 0)
        self._last_sb_stat_mono = 0.0
        self._last_sb_stitch_seq = -1
        self._last_sb_stitch_mono = 0.0
        self._synced_at_pushed_sb = 0
        self._last_pushed_sb = 0
        self._last_sb_epoch = -1
        self._last_raw_rx_mono = 0.0
        self._rebuild_active = False
        self._rebuild_started_mono = 0.0
        self._pre_rebuild_snap = None
        self._pre_rebuild_anchors = []
        self._pre_rebuild_scroll = 0
        self._pre_rebuild_sb_len = 0
        self._ctrl_o_armed_until = 0.0
        self._last_meta_check_mono = 0.0
        self._meta_detached = False
        self._meta_detached_tty = ""
        self._meta_busy = False
        self._stable_cx = 0
        self._stable_cy = 0
        self._last_cvis_mono = 0.0
        self._cursor_hidden_since_mono = 0.0

    @staticmethod
    def _normalize_anchor_line(raw: str) -> str:
        st = raw.strip()
        if not st:
            return ""
        low = st.lower().replace("(ctrl+o to expand)", " ").replace("(ctrl+o to collapse)", " ")
        if (
            "─── ↑ full" in low
            or "────────" in low
            or "? for shortcuts" in low
            or "antigravity cli" in low
            or "claude code" in low
            or low.startswith(("~/", "/users/", "/home/", "c:\\"))
        ):
            return ""
        if "@" in low and len(low.split()) <= 2:
            return ""
        words = "".join(ch if (ch.isalnum() or ch == " ") else " " for ch in low).split()
        if len(words) <= 4 and words[:2] in (["gemini", "helium"], ["gemini", "carbon"], ["gemini", "neon"], ["auto", "gemini"]):
            return ""
        return " ".join(words)

    @classmethod
    def _extract_viewport_anchors(cls, rle_rows: list[RowRuns]) -> list[tuple[int, str]]:
        """Extract up to 6 distinctive `(screen_row_y, normalized_phrase)` reading anchors (bottom-up, newest turn first)."""
        if not rle_rows:
            return []
        n = len(rle_rows)
        # Prioritize lines in the lower-middle of the viewport (newest visible turn/tool output) over top startup banners!
        start_bot = max(0, n - 5)
        order = list(range(start_bot, -1, -1)) + list(range(start_bot + 1, n))
        out: list[tuple[int, str]] = []
        seen_p: set[str] = set()
        for sy in order:
            if not (0 <= sy < n):
                continue
            raw_ln = "".join(str(seg[0]) for seg in rle_rows[sy])
            norm = cls._normalize_anchor_line(raw_ln)
            if not norm:
                continue
            words = norm.split()
            if len(words) < 3:
                continue
            phrase = " ".join(words[:7])
            if len(phrase) < 14 or phrase in seen_p:
                continue
            seen_p.add(phrase)
            out.append((sy, phrase))
            if len(out) >= 6:
                break
        return out

    @classmethod
    def _find_offset_in_cells(
        cls,
        sb_rows: list[list[VTCell]],
        grid_rle: list[RowRuns],
        anchors: list[tuple[int, str]],
        rows: int,
    ) -> int | None:
        sb_len = len(sb_rows)
        if sb_len <= 0 or not anchors:
            return None
        norms = [cls._normalize_anchor_line("".join(c[0] for c in r if c[0] != WIDE_CONT)) for r in sb_rows]
        for rr in grid_rle:
            norms.append(cls._normalize_anchor_line("".join(str(seg[0]) for seg in rr)))
        total = len(norms)
        for sy, phrase in anchors:
            if not phrase:
                continue
            for idx in range(total - 1, -1, -1):
                cur_n = norms[idx]
                if not cur_n:
                    continue
                pair_n = f"{cur_n} {norms[idx + 1]}" if (idx + 1 < total and norms[idx + 1]) else cur_n
                if phrase in pair_n:
                    match_i = idx if (phrase in cur_n or cur_n.startswith(phrase[:10])) else min(total - 1, idx + 1)
                    off = total - rows - match_i + int(sy)
                    return max(0, min(sb_len, off))
        return None

    def notify_ctrl_o_sent(self, cur_scroll_offset: int = 0) -> None:
        """Arm smooth `Ctrl+O` expand/collapse frame-hold & reading-line anchor right before `\x0f` hits the PTY."""
        from dataclasses import replace

        now_m = time.monotonic()
        self._ctrl_o_armed_until = now_m + 1.6
        if self.last_snap.ok and self.last_snap.rle_rows and not self._rebuild_active:
            eff_off = max(0, int(cur_scroll_offset))
            self._pre_rebuild_snap = replace(self.last_snap, scroll_offset=eff_off)
            self._pre_rebuild_scroll = eff_off
            self._pre_rebuild_sb_len = max(0, int(self.last_snap.scrollback_len))
            self._pre_rebuild_anchors = self._extract_viewport_anchors(self.last_snap.rle_rows)

    def close(self) -> None:
        self._drop_socket()
        self.sock_path = ""
        self.last_snap = PtySnapshot()
        self._fallback_cid = ""
        self._expected_cid = ""
        self._expected_provider = "agy"

    def ensure_connected(self, sock_path: str) -> bool:
        if not sock_path or not os.path.exists(sock_path):
            self.close()
            return False
        if self.sock is not None and self.sock_path == sock_path:
            return True
        if self.sock_path != sock_path:
            self._fallback_cid = ""
            self._expected_cid = ""
            self._expected_provider = "agy"
        self._drop_socket()
        try:
            s = connect_daemon_socket(sock_path, timeout=0.85)
        except OSError:
            return False
        self.sock = s
        self.sock_path = sock_path
        md_init = self._read_companion_json(sock_path)
        self._daemon_engine = str(md_init.get("engine") or "").strip()
        self.last_snap = PtySnapshot()
        return True

    @staticmethod
    def _read_companion_json(target_path: str) -> dict[str, Any]:
        if not target_path:
            return {}
        for cand in (Path(target_path).with_suffix(".json"), Path(os.path.realpath(target_path)).with_suffix(".json")):
            if cand.is_file():
                try:
                    obj = json.loads(cand.read_text(encoding="utf-8"))
                    if isinstance(obj, dict):
                        return obj
                except (OSError, ValueError):
                    continue
        return {}

    def _probe_live_child_cid(self, child_pid: int, prov_v: str, now_mono: float) -> str:
        """Detect the ACTUAL active conversation open in `child_pid` (catches `/resume`, `/new`, `/clear`, `/fork`!)."""
        if child_pid <= 1:
            return ""
        cached = self._live_pid_cid_cache.get(child_pid)
        if cached is not None and (now_mono - cached[0]) < 1.8:
            return cached[1]
        found = _discover_child_conversation_id(child_pid, prov_v)
        if len(self._live_pid_cid_cache) > 32:
            self._live_pid_cid_cache.clear()
        self._live_pid_cid_cache[child_pid] = (now_mono, found)
        return found

    def _effective_cid_and_provider(self, target_path: str) -> tuple[str, str]:
        exp_c = (self._expected_cid or "").strip()
        exp_p = (self._expected_provider or "").strip()
        md = self._read_companion_json(target_path)
        prov_v = (exp_p if exp_p in ("agy", "claude", "codex", "pi") else str(md.get("provider") or "agy").strip()) or "agy"
        cpid = int(md.get("child_pid") or 0)
        live_cid = self._probe_live_child_cid(cpid, prov_v, time.monotonic()) if cpid > 1 else ""
        if len(live_cid) >= 16:
            cid_v = live_cid
        elif len(exp_c) >= 16 and not exp_c.startswith(("new", "frk")):
            cid_v = exp_c
        else:
            cid_v = str(md.get("cid") or self._fallback_cid or exp_c or "").strip()
        return cid_v, prov_v

    def _refresh_companion_meta(self, now_mono: float) -> None:
        if not self.sock_path or (now_mono - self._last_meta_check_mono) < 0.35:
            return
        self._last_meta_check_mono = now_mono
        md = self._read_companion_json(self.sock_path)
        exp_p = (self._expected_provider or "").strip()
        prov_v = (exp_p if exp_p in ("agy", "claude", "codex", "pi") else str(md.get("provider") or "agy").strip()) or "agy"
        cpid = int(md.get("child_pid") or 0) if md else 0
        live_cid = self._probe_live_child_cid(cpid, prov_v, now_mono) if cpid > 1 else ""
        exp_c = (self._expected_cid or "").strip()
        if len(live_cid) >= 16:
            self._fallback_cid = live_cid
        elif len(exp_c) >= 16 and not exp_c.startswith(("new", "frk")):
            self._fallback_cid = exp_c
        elif md:
            cid_v = str(md.get("cid") or "")
            if cid_v:
                self._fallback_cid = cid_v
        if not md:
            return
        tty_raw = str(md.get("tty") or "").strip()
        is_ext_det = bool(md.get("detached", False)) and _is_real_external_tty(tty_raw)
        self._meta_detached = is_ext_det
        self._meta_detached_tty = tty_raw if is_ext_det else ""
        self._meta_busy = bool(md.get("busy", False))
        self._meta_waiting_decision = bool(md.get("waiting_decision", False))
        self._meta_decision_text = str(md.get("decision_text") or "").strip()
        self._meta_auto_approve = bool(md.get("auto_approve", False))
        self._meta_last_out_ts = float(md.get("last_out_ts") or 0.0)
        self._meta_last_in_ts = float(md.get("last_in_ts") or 0.0)

    @staticmethod
    def _rle_row_to_vt_cells(runs: RowRuns, cols: int) -> list[VTCell]:
        row: list[VTCell] = []
        for run in runs:
            if len(row) >= cols:
                break
            txt = str(run[0])
            fg = str(run[1] or DEFAULT_FG)
            bg = str(run[2] or DEFAULT_BG)
            fl = int(run[3] or 0)
            for ch in txt:
                if len(row) >= cols:
                    break
                cp = ord(ch)
                w = char_width(ch)
                if w <= 0:
                    continue
                is_emoji = _is_color_emoji(cp, ch) and w == 2
                mono_sub = _EMOJI_MONO_MAP.get(cp, "•") if is_emoji else normalize_cell_glyph(ch)
                if w == 2 and len(row) + 1 < cols:
                    if is_emoji:
                        row.append((mono_sub, fg, bg, fl))
                        row.append((" ", fg, bg, fl))
                    else:
                        row.append((ch, fg, bg, fl))
                        row.append((WIDE_CONT, fg, bg, fl))
                elif w == 1:
                    row.append((mono_sub, fg, bg, fl))
        blank: VTCell = (" ", DEFAULT_FG, DEFAULT_BG, 0)
        if len(row) < cols:
            row.extend([blank] * (cols - len(row)))
        return row[:cols]

    @staticmethod
    def _vt_cells_to_rle_row(row: list[VTCell]) -> RowRuns:
        runs: RowRuns = []
        cur_chars: list[str] = []
        cur_fg = ""
        cur_bg = ""
        cur_fl = -1
        for ch, fg, bg, fl in row:
            if ch == WIDE_CONT:
                continue
            if cur_fl == -1:
                cur_chars = [ch]
                cur_fg, cur_bg, cur_fl = fg, bg, fl
            elif fg == cur_fg and bg == cur_bg and fl == cur_fl:
                cur_chars.append(ch)
            else:
                runs.append(["".join(cur_chars), cur_fg, cur_bg, cur_fl])
                cur_chars = [ch]
                cur_fg, cur_bg, cur_fl = fg, bg, fl
        if cur_chars:
            runs.append(["".join(cur_chars), cur_fg, cur_bg, cur_fl])
        return runs

    def _sync_go_daemon_transcript_sb(
        self,
        res: dict[str, Any],
        rle_rpc: list[RowRuns],
        cols: int,
        now_mono: float,
        force: bool = False,
    ) -> int:
        """Seed or refresh pre-session disk transcript history into the native Go daemon's scrollback ring."""
        cur_sb_len = int(res.get("sb_len") or 0)
        cur_off = int(res.get("off") or 0)
        if not force and cur_off > 0 and cur_sb_len > 0:
            # Never replace scrollback or use scrolled-up viewport rows as bottom-grid anchors while
            # the user is scrolled up reading or drag-selecting across history!
            return cur_sb_len
        pushed_sb = int(res.get("pushed_sb") or 0)
        native_sb = int(res["native_sb"]) if "native_sb" in res else (cur_sb_len if pushed_sb > 0 else 0)
        # If child CLI currently holds >=60 lines of genuine native VT100 scrollback (e.g. `agy` `Ctrl+O` expanded view,
        # `claude`, or `codex`), Go's own ring buffer is authoritative — never overwrite it with collapsed transcript!
        if native_sb >= 60 and cur_sb_len >= 60:
            return cur_sb_len
        if not self.sock_path:
            return cur_sb_len
        needs_collapse_reseed = cur_sb_len < 60 and native_sb < 60
        busy_now = bool(res.get("busy", False))
        check_iv = 2.0 if busy_now else 0.75
        if (
            not force
            and not needs_collapse_reseed
            and self._go_sb_sig[0]
            and self._go_sb_sig[3] == cols
            and (now_mono - self._last_sb_stat_mono) < check_iv
        ):
            return cur_sb_len
        self._last_sb_stat_mono = now_mono
        cid_v, prov_v = self._effective_cid_and_provider(self.sock_path)
        if len(cid_v) < 12 or cid_v.startswith(("new", "frk")):
            return cur_sb_len
        try:
            from .data import get_transcript_file_sig

            _tp_s, mtime_ns, f_size = get_transcript_file_sig(cid_v, provider=prov_v)
        except Exception:
            return cur_sb_len
        if f_size <= 0:
            return cur_sb_len
        new_sig = (cid_v, mtime_ns, f_size, cols)
        if not force and new_sig == self._go_sb_sig and cur_sb_len >= 60:
            return cur_sb_len
        _, _, raw_rows = self._load_compiled_transcript_rows(cid_v, prov_v, cols)
        self._go_sb_sig = new_sig
        if not raw_rows:
            return cur_sb_len
        anchor_grid = [self._rle_row_to_vt_cells(rr, cols) for rr in rle_rpc]
        deduped = self._trim_scrollback_overlap(raw_rows, anchor_grid, cols)
        if not deduped:
            return cur_sb_len
        rle_payload = [self._vt_cells_to_rle_row(r) for r in deduped[-4500:]]
        seed_res = self._rpc({
            "action": "seed_sb",
            "only_if_lt": 60,
            "replace": (native_sb < 60),
            "rle": rle_payload,
        })
        if seed_res and seed_res.get("ok"):
            return int(seed_res.get("sb_len") or cur_sb_len)
        return cur_sb_len

    @classmethod
    def _make_history_divider_rows(cls, cols: int, trailing_blank: bool = False) -> list[list[VTCell]]:
        div_txt = "─── ↑ Full Reflowed Chat History · ↓ Live Terminal ───"
        pad_l = max(0, (cols - len(div_txt)) // 2)
        out = [cls._rle_row_to_vt_cells([[(" " * pad_l) + div_txt, "#64748b", DEFAULT_BG, 0]], cols)]
        if trailing_blank:
            out.append(cls._rle_row_to_vt_cells([], cols))
        return out

    @classmethod
    def _trim_scrollback_overlap(
        cls, sb_rows: list[list[VTCell]], grid_rows: list[list[VTCell]], cols: int
    ) -> list[list[VTCell]]:
        """Stitch transcript scrollback seamlessly right above `vt.grid` without cutting off earlier lines or turns."""
        if not sb_rows:
            return []
        if not grid_rows:
            return list(sb_rows) + cls._make_history_divider_rows(cols, trailing_blank=True)

        def _row_plain_and_key(cells: list[VTCell]) -> tuple[str, str]:
            raw_s = "".join(c[0] for c in cells if c[0] != WIDE_CONT)
            if "─── ↑ Full" in raw_s or "────────" in raw_s or "╭────" in raw_s or "╰────" in raw_s:
                return raw_s, ""
            words = "".join(ch.lower() if (ch.isalnum() or ch == " ") else " " for ch in raw_s).split()
            return raw_s, " ".join(words)

        candidates: list[str] = []
        for g_row in grid_rows[:18]:
            raw_g, k = _row_plain_and_key(g_row)
            if len(k) < 16:
                continue
            st_g = raw_g.strip()
            low_g = st_g.lower()
            if st_g.startswith((
                ">",
                "❯",
                "!",
                "● Edited",
                "● Ran ",
                "● Read ",
                "○ Thought for",
                "▸ Thought for",
                "▶ +",
                "└ ",
            )):
                continue
            if "ctrl+o to expand" in low_g or "more actions (" in low_g:
                continue
            if k.startswith((
                "for shortcuts",
                "esc to cancel",
                "press up to",
                "conversation already open",
                "when you opened this conversation",
                "sending messages from both",
                "auto gemini",
                "gemini carbon",
                "gemini neon",
                "claude sonnet",
                "claude opus",
            )):
                continue
            w_list = k.split()
            if len(w_list) >= 5:
                phrase = " ".join(w_list[:5])
            elif len(w_list) == 4 and len(k) >= 20:
                phrase = " ".join(w_list)
            else:
                continue
            if len(phrase) >= 16 and phrase not in candidates:
                candidates.append(phrase)
                if len(candidates) >= 3:
                    break

        if candidates:
            # Strictly bound search to a single screenful at the tail of `sb_rows` and scan BACKWARDS
            # (closest to live tail first, skipping `✻ thinking` lines) so earlier sections are NEVER cut off!
            window_back = min(len(sb_rows), max(38, len(grid_rows) + 12))
            search_start = max(0, len(sb_rows) - window_back)
            tail_info = [_row_plain_and_key(sb_rows[i]) for i in range(search_start, len(sb_rows))]
            for phrase in candidates:
                for rel_i in range(len(tail_info) - 1, -1, -1):
                    raw_i, sk_i = tail_info[rel_i]
                    if not sk_i or raw_i.startswith(("  │ ", "  ✻ thinking")):
                        continue
                    sk_next = ""
                    if rel_i + 1 < len(tail_info) and not tail_info[rel_i + 1][0].startswith(("  │ ", "  ✻ thinking")):
                        sk_next = tail_info[rel_i + 1][1]
                    sk_pair = f"{sk_i} {sk_next}" if sk_next else sk_i
                    if phrase in sk_pair:
                        keep_end = (
                            (search_start + rel_i)
                            if sk_i.startswith(phrase)
                            else (search_start + rel_i + 1)
                        )
                        trimmed = list(sb_rows[:keep_end])
                        if trimmed:
                            trimmed.extend(cls._make_history_divider_rows(cols, trailing_blank=False))
                        return trimmed

        # No overlap line currently visible on `vt.grid`: preserve 100% of transcript (entire last response + history)!
        return list(sb_rows) + cls._make_history_divider_rows(cols, trailing_blank=True)

    @staticmethod
    def _force_daemon_immediate_resize(target_path: str, cols: int, rows: int) -> None:
        """Force immediate SIGWINCH resize even on pre-existing daemons running a continuous spinner."""
        rs: socket.socket | None = None
        try:
            rs = connect_daemon_socket(target_path, timeout=0.15)
            pkt = json.dumps({"action": "attach_raw", "cols": cols, "rows": rows, "tty": "ags-sync"}) + "\n"
            rs.sendall(pkt.encode("utf-8"))
        except OSError:
            pass
        finally:
            if rs is not None:
                try:
                    rs.close()
                except OSError:
                    pass

    def _seed_scrollback_from_daemon(
        self, target_path: str, cols: int, rows: int, force_sync_dims: bool = False
    ) -> tuple[int, int, list[list[VTCell]]]:
        """Pipelined ~25ms fetch of up to 3,600 lines of genuine native VT100 scrollback from `pty_daemon`."""
        ps: socket.socket | None = None
        seeded: list[list[VTCell]] = []
        d_cols, d_rows = cols, rows
        try:
            ps = connect_daemon_socket(target_path, timeout=0.25)
            rx = bytearray()

            def _recv_json() -> dict[str, Any] | None:
                while b"\n" not in rx:
                    c = ps.recv(262144)
                    if not c:
                        return None
                    rx.extend(c)
                nl_i = rx.index(b"\n")
                ln_b = bytes(rx[:nl_i])
                del rx[: nl_i + 1]
                return json.loads(ln_b.decode("utf-8", errors="replace"))

            ps.sendall(b'{"action":"snap","seq":0,"prev_off":-1,"off":0,"cols":0,"rows":0}\n')
            top_res = _recv_json()
            if top_res and top_res.get("ok"):
                d_cols = max(16, int(top_res.get("cols") or cols))
                d_rows = max(5, int(top_res.get("rows") or rows))
                if force_sync_dims and (d_cols, d_rows) != (cols, rows):
                    self._force_daemon_immediate_resize(target_path, cols, rows)
                    time.sleep(0.045)
                    ps.sendall(b'{"action":"snap","seq":0,"prev_off":-1,"off":0,"cols":0,"rows":0}\n')
                    top_res2 = _recv_json()
                    if top_res2 and top_res2.get("ok"):
                        top_res = top_res2
                        d_cols = max(16, int(top_res.get("cols") or cols))
                        d_rows = max(5, int(top_res.get("rows") or rows))
                sb_total = int(top_res.get("sb_len") or 0)
                max_fetch = min(sb_total, 3600)
                plan: list[tuple[int, int]] = []
                off_cur = max_fetch
                while off_cur > 0:
                    take = min(d_rows, off_cur)
                    plan.append((off_cur, take))
                    off_cur -= take
                # Pipeline 4 requests per batch (~25ms for 2,500-3,000 lines, safe on all AF_UNIX sockets)
                for bi in range(0, len(plan), 4):
                    batch = plan[bi : bi + 4]
                    pkt = "".join(
                        f'{{"action":"snap","seq":0,"prev_off":-1,"off":{ov},"cols":0,"rows":0}}\n'
                        for ov, _ in batch
                    ).encode("ascii")
                    ps.sendall(pkt)
                    ok_batch = True
                    for _, take in batch:
                        page_res = _recv_json()
                        if not page_res or not page_res.get("ok"):
                            ok_batch = False
                            break
                        rle_p = page_res.get("rle") or []
                        for r_runs in rle_p[:take]:
                            seeded.append(self._rle_row_to_vt_cells(r_runs, cols))
                    if not ok_batch:
                        break
        except (OSError, ValueError):
            pass
        finally:
            if ps is not None:
                try:
                    ps.close()
                except OSError:
                    pass
        return d_cols, d_rows, seeded

    def _load_compiled_transcript_rows(
        self, cid_v: str, prov_v: str, cols: int
    ) -> tuple[int, int, list[list[VTCell]]]:
        """Compile up to 11,500 lines of full-width chat history from disk transcript, invalidated on file mtime/size."""
        if len(cid_v) < 12 or cid_v.startswith(("new", "frk")):
            return 0, 0, []
        try:
            from .data import get_transcript_file_sig, load_stage_feed
            from .views import _compile_stage_stream_rows, tokenize_inline_code_spans

            tp_str, mtime_ns, f_size = get_transcript_file_sig(cid_v, provider=prov_v)
            if not tp_str or f_size <= 0:
                return 0, 0, []
            cache_k = f"{prov_v}:{cid_v}:{cols}"
            cached = self._scrollback_cache.get(cache_k)
            if cached is not None and cached[0] == mtime_ns and cached[1] == f_size:
                return cached

            events = load_stage_feed(cid_v, max_events=900, provider=prov_v, transcript_path=tp_str)
            if not events:
                return 0, 0, []
            compiled = _compile_stage_stream_rows(events, cols)
            if not compiled:
                return 0, 0, []
        except Exception:
            return 0, 0, []

        rows_out: list[list[VTCell]] = []
        for kind_tag, pref, pref_fg, body_txt, body_fg in compiled[-11500:]:
            if kind_tag == "blank":
                rows_out.append(self._rle_row_to_vt_cells([], cols))
                continue
            fl_p = 1 if kind_tag in ("user", "shell_cmd", "asst_hdr") else 0
            runs_line: RowRuns = []
            if pref:
                runs_line.append([pref, pref_fg or DEFAULT_FG, DEFAULT_BG, fl_p])
            if body_txt:
                for seg_s, seg_fg in tokenize_inline_code_spans(body_txt, body_fg or DEFAULT_FG):
                    runs_line.append([seg_s, seg_fg, DEFAULT_BG, fl_p])
            rows_out.append(self._rle_row_to_vt_cells(runs_line, cols))

        if rows_out:
            if len(self._scrollback_cache) >= 16:
                oldest_k = next(iter(self._scrollback_cache))
                self._scrollback_cache.pop(oldest_k, None)
            self._scrollback_cache[cache_k] = (mtime_ns, f_size, rows_out)
        return mtime_ns, f_size, rows_out

    def _seed_scrollback_from_transcript(self, target_path: str, cols: int) -> tuple[str, int, int, list[list[VTCell]]]:
        """Resolve authoritative `(cid, provider)` and load full untruncated transcript scrollback rows."""
        cid_v, prov_v = self._effective_cid_and_provider(target_path)
        if len(cid_v) < 12 or cid_v.startswith(("new", "frk")):
            return "", 0, 0, []
        mtime_ns, f_size, rows_out = self._load_compiled_transcript_rows(cid_v, prov_v, cols)
        return cid_v, mtime_ns, f_size, rows_out

    @staticmethod
    def _apply_scrollback_rows(vt: VTScreen, deduped_sb: list[list[VTCell]], cols: int) -> None:
        blank_pad: VTCell = (" ", DEFAULT_FG, DEFAULT_BG, 0)
        vt.scrollback.clear()
        for sr in deduped_sb[-11800:]:
            if len(sr) == cols:
                vt.scrollback.append(sr[:])
            elif len(sr) < cols:
                vt.scrollback.append(sr + [blank_pad] * (cols - len(sr)))
            else:
                vt.scrollback.append(sr[:cols])

    def _sync_transcript_scrollback(
        self, vt: VTScreen, now_mono: float, scroll_offset: int, force: bool = False
    ) -> int:
        """Keep `vt.scrollback` continuously synced when new responses land in `transcript_full.jsonl` / `<cid>.jsonl`."""
        if not self.sock_path:
            return scroll_offset
        # Never overwrite genuine native VT100 scrollback (e.g. `agy` `Ctrl+O` expanded mode or `claude`/`codex` stream)!
        if vt.native_pushed_sb >= 40 and len(vt.scrollback) >= 40:
            return scroll_offset
        cid_v, prov_v = self._effective_cid_and_provider(self.sock_path)
        if len(cid_v) < 12 or cid_v.startswith(("new", "frk")):
            return scroll_offset

        needs_reseed = len(vt.scrollback) < 40 and vt.native_pushed_sb < 40
        sig_mismatch = (self._active_sb_sig[0] != cid_v) or (self._active_sb_sig[3] != vt.cols)
        if force or sig_mismatch or needs_reseed:
            interval = 0.0
        elif scroll_offset > 0:
            interval = 0.25
        elif self._meta_busy:
            interval = 2.2
        else:
            interval = 0.75

        if force or sig_mismatch or needs_reseed or (now_mono - self._last_sb_stat_mono) >= interval:
            self._last_sb_stat_mono = now_mono
            try:
                from .data import get_transcript_file_sig

                _tp_s, mtime_ns, f_size = get_transcript_file_sig(cid_v, provider=prov_v)
            except Exception:
                mtime_ns, f_size = 0, 0
            new_sig = (cid_v, mtime_ns, f_size, vt.cols)
            if f_size > 0 and (force or needs_reseed or new_sig != self._active_sb_sig):
                _, _, raw_rows = self._load_compiled_transcript_rows(cid_v, prov_v, vt.cols)
                if raw_rows:
                    old_sb_len = len(vt.scrollback)
                    self._active_raw_sb = raw_rows
                    self._active_sb_sig = new_sig
                    deduped = self._trim_scrollback_overlap(raw_rows, vt.grid, vt.cols)
                    self._apply_scrollback_rows(vt, deduped, vt.cols)
                    self._synced_at_pushed_sb = vt.total_pushed_scrollback
                    self._last_pushed_sb = vt.total_pushed_scrollback
                    vt.seq += 1
                    self._last_sb_stitch_seq = vt.seq
                    self._last_sb_stitch_mono = now_mono
                    if scroll_offset > 0:
                        if old_sb_len > 150 and not sig_mismatch:
                            delta_sb = len(vt.scrollback) - old_sb_len
                            scroll_offset = max(1, min(len(vt.scrollback), scroll_offset + delta_sb))
                        else:
                            scroll_offset = max(1, min(len(vt.scrollback), scroll_offset))
                    return scroll_offset

        # Re-stitch overlap boundary (<0.08ms) ONLY when idle at live prompt AND no un-flushed PTY lines scrolled off `vt.grid`!
        if (
            scroll_offset == 0
            and self._active_raw_sb
            and not self._meta_busy
            and vt.total_pushed_scrollback == self._synced_at_pushed_sb
            and vt.seq != self._last_sb_stitch_seq
            and (now_mono - self._last_sb_stitch_mono) >= 0.45
        ):
            old_len = len(vt.scrollback)
            deduped_live = self._trim_scrollback_overlap(self._active_raw_sb, vt.grid, vt.cols)
            self._apply_scrollback_rows(vt, deduped_live, vt.cols)
            self._synced_at_pushed_sb = vt.total_pushed_scrollback
            self._last_pushed_sb = vt.total_pushed_scrollback
            if len(vt.scrollback) != old_len:
                vt.seq += 1
            self._last_sb_stitch_seq = vt.seq
            self._last_sb_stitch_mono = now_mono

        return scroll_offset

    def _enter_raw_fallback(self, cols: int, rows: int) -> bool:
        """Stream live raw ANSI directly into our local `VTScreen` with synced PTY dimensions & full history."""
        target_path = self.sock_path
        if not target_path or not os.path.exists(target_path):
            return False
        saved_exp_cid = self._expected_cid
        saved_exp_prov = self._expected_provider
        self._drop_socket()
        self.sock_path = target_path
        self._expected_cid = saved_exp_cid
        self._expected_provider = saved_exp_prov
        now_enter = time.monotonic()
        self._refresh_companion_meta(now_enter)
        eff_c = max(16, int(cols or 103))
        eff_r = max(5, int(rows or 29))

        # Always prefer the daemon's own 100% genuine native VT100 scrollback first (zero seam, zero renderer mismatch!).
        # Only prepend disk-transcript history above `daemon_sb` when a freshly spawned daemon (<60 native lines)
        # reopened an older historical conversation from before the PTY started.
        _d_cols, _d_rows, daemon_sb = self._seed_scrollback_from_daemon(
            target_path, eff_c, eff_r, force_sync_dims=(not self._meta_detached)
        )
        raw_sb: list[list[VTCell]] = []
        if len(daemon_sb) < 60:
            _sb_cid, _sb_mtime, _sb_size, raw_sb = self._seed_scrollback_from_transcript(target_path, eff_c)

        s: socket.socket | None = None
        try:
            s = connect_daemon_socket(target_path, timeout=0.85)
            hello = json.dumps({"action": "attach_raw", "cols": eff_c, "rows": eff_r, "tty": ""}) + "\n"
            s.sendall(hello.encode("utf-8"))
            vt = VTScreen(cols=eff_c, rows=eff_r, scrollback_limit=12000)
            if not self._meta_detached:
                s.sendall(f"\x00RESIZE:{eff_c},{eff_r}\x00".encode("ascii"))
            while True:
                rdy, _, _ = select.select([s], [], [], 0.035)
                if not rdy:
                    break
                chunk = s.recv(65536)
                if not chunk:
                    if vt.seq > 0:
                        break
                    self._drop_socket()
                    return False
                vt.feed(chunk)
            if len(daemon_sb) >= 60:
                pre_existing = list(vt.scrollback)
                self._apply_scrollback_rows(vt, daemon_sb, eff_c)
                for pr in pre_existing:
                    vt.scrollback.append(pr)
                vt.native_pushed_sb = len(vt.scrollback)
            elif raw_sb:
                pre_existing = list(vt.scrollback)
                anchor_surface = (daemon_sb + list(vt.grid))[:18]
                deduped_sb = self._trim_scrollback_overlap(raw_sb, anchor_surface, eff_c)
                self._apply_scrollback_rows(vt, deduped_sb + daemon_sb, eff_c)
                for pr in pre_existing:
                    vt.scrollback.append(pr)
            elif daemon_sb:
                pre_existing = list(vt.scrollback)
                self._apply_scrollback_rows(vt, daemon_sb, eff_c)
                for pr in pre_existing:
                    vt.scrollback.append(pr)
            self._synced_at_pushed_sb = vt.total_pushed_scrollback
            s.setblocking(False)
        except OSError:
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass
            return False
        self.sock = s
        self.sock_path = target_path
        self._raw_stream_mode = True
        self._fallback_vt = vt
        self._last_pushed_sb = vt.total_pushed_scrollback
        self._last_sb_epoch = vt.sb_epoch
        self._last_raw_rx_mono = time.monotonic()
        init_rle, _ = vt.export_viewport_rle(scroll_offset=0)
        if not self._pre_resize_rows and sum(1 for rr in init_rle if "".join(str(x[0]) for x in rr).strip()) >= 3:
            self._pre_resize_rows = init_rle
            if self._last_resize_mono <= 0.0:
                self._last_resize_mono = time.monotonic()
        return True

    def _poll_raw_fallback(self, cols: int, rows: int, scroll_offset: int) -> PtySnapshot:
        vt = self._fallback_vt
        s = self.sock
        if vt is None or s is None:
            return PtySnapshot()
        now_mono = time.monotonic()
        self._refresh_companion_meta(now_mono)
        if (cols, rows) != (vt.cols, vt.rows) and cols >= 16 and rows >= 5 and not self._meta_detached:
            old_c = vt.cols
            if self.last_snap.rle_rows:
                self._pre_resize_rows = list(self.last_snap.rle_rows)
                self._pre_resize_cursor = (self.last_snap.cx, self.last_snap.cy)
            self._last_resize_mono = now_mono
            vt.resize(cols, rows)
            _sock_sendall(s, f"\x00RESIZE:{cols},{rows}\x00".encode("ascii"))
            if cols != old_c and self.sock_path:
                self._force_daemon_immediate_resize(self.sock_path, cols, rows)
        while True:
            try:
                wait_s = 0.0035 if (not vt.cursor_visible or now_mono < self._ctrl_o_armed_until) else 0.0
                rdy, _, _ = select.select([s], [], [], wait_s)
                if not rdy:
                    break
                chunk = s.recv(65536)
                if not chunk:
                    target_reconnect = self.sock_path
                    saved_ec, saved_ep = self._expected_cid, self._expected_provider
                    self._drop_socket()
                    self.sock_path = target_reconnect
                    self._expected_cid, self._expected_provider = saved_ec, saved_ep
                    if target_reconnect and os.path.exists(target_reconnect) and self._enter_raw_fallback(cols, rows):
                        vt = self._fallback_vt
                        s = self.sock
                        if vt is not None and s is not None:
                            break
                    return PtySnapshot()
                self._last_raw_rx_mono = time.monotonic()
                vt.feed(chunk)
            except BlockingIOError:
                break
            except OSError:
                self._drop_socket()
                return PtySnapshot()
        replies = vt.pop_replies()
        if replies and not self._meta_detached:
            _sock_sendall(s, replies)

        now_mono = time.monotonic()
        rx_quiet_sec = now_mono - self._last_raw_rx_mono

        # Detect `CSI 3 J` (`Ctrl+O` expand/collapse or expanded live turn refresh) full-history rebuilds!
        epoch_changed = (self._last_sb_epoch >= 0 and vt.sb_epoch != self._last_sb_epoch)
        if self._last_sb_epoch < 0:
            self._last_sb_epoch = vt.sb_epoch
        if epoch_changed:
            self._last_sb_epoch = vt.sb_epoch
            self._last_pushed_sb = vt.total_pushed_scrollback
            if not self._rebuild_active:
                self._rebuild_active = True
                self._rebuild_started_mono = now_mono
                if self._pre_rebuild_snap is None and self.last_snap.ok and self.last_snap.rle_rows:
                    self._pre_rebuild_snap = self.last_snap
                    self._pre_rebuild_scroll = max(0, int(scroll_offset))
                    self._pre_rebuild_sb_len = max(0, int(self.last_snap.scrollback_len))
                    self._pre_rebuild_anchors = self._extract_viewport_anchors(self.last_snap.rle_rows)

        # Hold pre-rebuild frame & scroll_offset steady while `agy`/`claude` streams a multi-chunk `?25l ... ?25h` dump!
        if self._rebuild_active:
            in_flight = (not vt.cursor_visible) and (rx_quiet_sec < 0.090) and ((now_mono - self._rebuild_started_mono) < 1.35)
            if in_flight and self._pre_rebuild_snap is not None:
                self._last_pushed_sb = vt.total_pushed_scrollback
                return self._pre_rebuild_snap
            self._rebuild_active = False
            self._ctrl_o_armed_until = 0.0
            self._last_pushed_sb = vt.total_pushed_scrollback
            if vt.native_pushed_sb < 40 and len(vt.scrollback) < 60:
                self._sync_transcript_scrollback(vt, now_mono, 0, force=True)
            if self._pre_rebuild_scroll <= 0:
                scroll_offset = 0
            else:
                anchored = vt.find_scroll_offset_for_anchors(self._pre_rebuild_anchors)
                if anchored is not None:
                    scroll_offset = anchored
                else:
                    scroll_offset = min(
                        len(vt.scrollback),
                        max(0, round((self._pre_rebuild_scroll / max(1, self._pre_rebuild_sb_len)) * len(vt.scrollback))),
                    )
            self._pre_rebuild_snap = None
        elif now_mono < self._ctrl_o_armed_until and not vt.cursor_visible and self._pre_rebuild_snap is not None:
            if (now_mono - (self._ctrl_o_armed_until - 1.6)) < 0.45:
                return self._pre_rebuild_snap

        # Self-heal ONLY if socket has been completely idle (>0.85s) — NEVER interrupt an active `Ctrl+O` stream!
        if vt.cursor_visible:
            self._cursor_hidden_since_mono = 0.0
            if (now_mono - self._last_resize_mono) > 0.18:
                self._pre_resize_rows = []
        else:
            if self._cursor_hidden_since_mono <= 0.0:
                self._cursor_hidden_since_mono = now_mono
            elif (
                rx_quiet_sec > 0.85
                and now_mono >= self._ctrl_o_armed_until
                and (now_mono - self._cursor_hidden_since_mono) > 0.45
                and not self._meta_busy
                and (now_mono - self._last_heal_mono) > 0.85
                and self.sock_path
            ):
                self._last_heal_mono = now_mono
                saved_pre = list(self._pre_resize_rows)
                if self._enter_raw_fallback(cols, rows):
                    vt = self._fallback_vt
                    if vt is None:
                        return PtySnapshot()
                    if vt.cursor_visible:
                        self._cursor_hidden_since_mono = 0.0
                        self._pre_resize_rows = []
                    else:
                        self._cursor_hidden_since_mono = now_mono
                        self._pre_resize_rows = saved_pre

        # Freeze user's scrollback reading position if normal incremental lines streamed in while scrolled up!
        delta_pushed = max(0, vt.total_pushed_scrollback - self._last_pushed_sb)
        self._last_pushed_sb = vt.total_pushed_scrollback
        if scroll_offset > 0 and delta_pushed > 0 and not epoch_changed:
            scroll_offset = min(len(vt.scrollback), scroll_offset + delta_pushed)

        scroll_offset = self._sync_transcript_scrollback(vt, now_mono, scroll_offset)

        rle_rows, actual_off = vt.export_viewport_rle(scroll_offset=scroll_offset)
        non_blank_n = sum(1 for rr in rle_rows if "".join(str(x[0]) for x in rr).strip())
        # Instant 0-frame heal ONLY when idle (>0.85s since last received bytes)
        if (
            not vt.cursor_visible
            and rx_quiet_sec > 0.85
            and now_mono >= self._ctrl_o_armed_until
            and non_blank_n > 2
            and not self._meta_busy
            and (now_mono - self._last_heal_mono) > 0.85
            and self.sock_path
        ):
            self._last_heal_mono = now_mono
            saved_pre2 = list(self._pre_resize_rows)
            if self._enter_raw_fallback(cols, rows):
                vt = self._fallback_vt
                if vt is None:
                    return PtySnapshot()
                rle_rows, actual_off = vt.export_viewport_rle(scroll_offset=scroll_offset)
                non_blank_n = sum(1 for rr in rle_rows if "".join(str(x[0]) for x in rr).strip())
                if vt.cursor_visible:
                    self._cursor_hidden_since_mono = 0.0
                    self._pre_resize_rows = []
                else:
                    self._pre_resize_rows = saved_pre2

        eff_cx, eff_cy, eff_cvis = vt.effective_cursor()
        # Hold pre-resize frame & cursor steady while `agy` reflows large (30MB+) transcripts across SIGWINCH
        if actual_off == 0 and (now_mono - self._last_resize_mono) < 2.8:
            if non_blank_n <= 2 and self._pre_resize_rows:
                rle_rows = self._pre_resize_rows[: vt.rows]
            if not eff_cvis:
                eff_cx = min(max(0, self._pre_resize_cursor[0]), max(0, vt.cols - 1))
                eff_cy = min(max(0, self._pre_resize_cursor[1]), max(0, vt.rows - 1))
                eff_cvis = True
        eff_wait = self._meta_waiting_decision
        eff_dtxt = self._meta_decision_text
        if not eff_wait and not self._meta_busy and rx_quiet_sec >= 0.75 and rle_rows:
            from .safeguard import detect_vt_decision_prompt

            tail_ln = [ln for ln in ("".join(str(seg[0]) for seg in rr).strip() for rr in rle_rows) if ln][-16:]
            eff_wait, eff_dtxt, _ = detect_vt_decision_prompt(tail_ln, provider=self._expected_provider or "agy")

        snap = PtySnapshot(
            ok=True,
            alive=True,
            seq=vt.seq,
            cid=self._fallback_cid,
            cols=vt.cols,
            rows=vt.rows,
            cx=eff_cx,
            cy=eff_cy,
            cursor_visible=eff_cvis and (actual_off == 0),
            app_cursor=vt.app_cursor_keys,
            bracketed_paste=vt.bracketed_paste,
            alt_screen=vt.alt_screen,
            scrollback_len=len(vt.scrollback),
            scroll_offset=actual_off,
            detached=self._meta_detached,
            detached_tty=self._meta_detached_tty,
            busy=self._meta_busy,
            waiting_decision=eff_wait,
            decision_text=eff_dtxt,
            auto_approve=self._meta_auto_approve,
            last_out_ts=self._meta_last_out_ts,
            last_in_ts=self._meta_last_in_ts,
            rle_rows=rle_rows,
        )
        self.last_snap = snap
        return snap

    def _rpc(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        if self._raw_stream_mode:
            return None
        if self.sock is None and self.sock_path:
            self.ensure_connected(self.sock_path)
        if self.sock is None:
            return None
        try:
            msg = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
            if not _sock_sendall(self.sock, msg):
                self._drop_socket()
                return None
            while b"\n" not in self._rx_buf:
                chunk = self.sock.recv(65536)
                if not chunk:
                    self._drop_socket()
                    return None
                self._rx_buf.extend(chunk)
            nl = self._rx_buf.index(b"\n")
            line = bytes(self._rx_buf[:nl])
            del self._rx_buf[: nl + 1]
            return json.loads(line.decode("utf-8", errors="replace"))
        except (OSError, ValueError):
            self._drop_socket()
            return None

    def send_input(self, data: bytes) -> bool:
        """Chunked fire-and-forget raw input write (<0.05ms, safe for large multi-KB pastes)."""
        if not data:
            return False
        if self.sock is None and self.sock_path:
            self.ensure_connected(self.sock_path)
        if self.sock is None:
            return False
        if self._raw_stream_mode:
            if _sock_sendall(self.sock, data):
                return True
            self._drop_socket()
            return False
        # Send in 3KB slices so each base64 JSON packet stays well under 8KB AF_UNIX sendspace
        for off in range(0, len(data), 3072):
            b64 = base64.b64encode(data[off : off + 3072]).decode("ascii")
            pkt = f'{{"action":"in","b64":"{b64}"}}\n'.encode("ascii")
            if not _sock_sendall(self.sock, pkt):
                self._drop_socket()
                return False
        return True

    def kick_detached_window(self) -> list[str]:
        """Disconnect any popped-out detached Terminal.app window so `ags` reclaims the live PTY."""
        target_p = self.sock_path
        if self._raw_stream_mode:
            self._drop_socket()
            self.sock_path = target_p
        if not self.ensure_connected(target_p):
            return []
        res = self._rpc({"action": "detach_kick"})
        self._drop_socket()
        self.sock_path = target_p
        self.last_snap.seq = 0  # Force fresh full frame on next poll
        if res and isinstance(res.get("kicked_ttys"), list):
            return [str(x) for x in res["kicked_ttys"] if x]
        return []

    def poll_frame(
        self,
        cols: int,
        rows: int,
        scroll_offset: int = 0,
        expected_cid: str = "",
        expected_provider: str = "",
    ) -> PtySnapshot:
        if expected_cid:
            self._expected_cid = expected_cid
        if expected_provider:
            self._expected_provider = expected_provider
        if self._raw_stream_mode and self.sock is not None:
            return self._poll_raw_fallback(cols, rows, scroll_offset)
        if self.sock is None and self.sock_path:
            self.ensure_connected(self.sock_path)
        # Native Go `ags-pty-daemon` runs the full up-to-date VT100 stream engine in compiled Go:
        # stay on the ultra-fast JSON `snap` RPC path (0 Python VT parsing!). Only use `_enter_raw_fallback`
        # for pre-existing Python daemons (`self._daemon_engine != "go"`).
        if self._daemon_engine != "go":
            if self.sock_path and os.path.exists(self.sock_path) and self._enter_raw_fallback(cols, rows):
                return self._poll_raw_fallback(cols, rows, scroll_offset)
        if self.sock is None:
            return PtySnapshot()
        prev = self.last_snap
        if (
            prev.rle_rows
            and (cols, rows) != (prev.cols, prev.rows)
            and cols >= 16
            and rows >= 5
            and not prev.detached
        ):
            self._pre_resize_rows = list(prev.rle_rows)
            self._pre_resize_cursor = (prev.cx, prev.cy)
            self._last_resize_mono = time.monotonic()
        req = {
            "action": "snap",
            "seq": prev.seq if (prev.cols == cols and prev.rows == rows) else 0,
            "prev_off": prev.scroll_offset,
            "off": scroll_offset,
            "cols": cols,
            "rows": rows,
        }
        res = self._rpc(req)
        if not res or not res.get("ok"):
            # If daemon socket is still present on disk (e.g. legacy >8KB live daemon), use raw stream fallback!
            if self._daemon_engine != "go" and self.sock_path and os.path.exists(self.sock_path) and self._enter_raw_fallback(cols, rows):
                return self._poll_raw_fallback(cols, rows, scroll_offset)
            return PtySnapshot()
        now_mono_p = time.monotonic()
        pushed_now = int(res.get("pushed_sb") or 0)
        sb_len_now = int(res.get("sb_len") or 0)
        has_epoch_f = "sb_epoch" in res
        sb_epoch_now = int(res.get("sb_epoch") or 0)
        native_sb_now = int(res["native_sb"]) if "native_sb" in res else (sb_len_now if pushed_now > 0 else 0)
        vt_cvis = bool(res["vt_cvis"]) if "vt_cvis" in res else bool(res.get("cvis", True))
        last_out_w = float(res.get("last_out_ts") or 0.0)
        out_age_s = max(0.0, time.time() - last_out_w) if last_out_w > 0 else 999.0

        raw_delta = max(0, pushed_now - self._last_pushed_sb) if self._last_pushed_sb > 0 else 0
        if has_epoch_f:
            epoch_changed_go = (self._last_sb_epoch >= 0 and sb_epoch_now != self._last_sb_epoch)
            self._last_sb_epoch = sb_epoch_now
        else:
            # Compatibility detection for pre-existing Go daemons without `sb_epoch`
            epoch_changed_go = bool(
                (now_mono_p < self._ctrl_o_armed_until and (raw_delta > 0 or sb_len_now + 15 < prev.scrollback_len))
                or raw_delta >= max(28, rows)
                or (prev.scrollback_len >= 60 and sb_len_now < 20)
            )

        if epoch_changed_go:
            self._last_pushed_sb = pushed_now
            if not self._rebuild_active:
                self._rebuild_active = True
                self._rebuild_started_mono = now_mono_p
                if self._pre_rebuild_snap is None and prev.ok and prev.rle_rows:
                    self._pre_rebuild_snap = prev
                    self._pre_rebuild_scroll = max(0, int(scroll_offset))
                    self._pre_rebuild_sb_len = max(0, int(prev.scrollback_len))
                    self._pre_rebuild_anchors = self._extract_viewport_anchors(prev.rle_rows)

        if self._rebuild_active:
            in_flight_go = (not vt_cvis) and (out_age_s < 0.090) and ((now_mono_p - self._rebuild_started_mono) < 1.35)
            if in_flight_go and self._pre_rebuild_snap is not None:
                self._last_pushed_sb = pushed_now
                return self._pre_rebuild_snap
            self._rebuild_active = False
            self._ctrl_o_armed_until = 0.0
            self._last_pushed_sb = pushed_now
            # Ensure fresh full RLE rows if `res` was `unchanged`
            if res.get("unchanged"):
                res_f = self._rpc({"action": "snap", "seq": 0, "prev_off": -1, "off": 0, "cols": cols, "rows": rows})
                if res_f and res_f.get("ok"):
                    res = res_f
                    sb_len_now = int(res.get("sb_len") or 0)
            if self._daemon_engine == "go" and native_sb_now < 40 and sb_len_now < 60:
                sb_len_now = self._sync_go_daemon_transcript_sb(
                    res, res.get("rle") or prev.rle_rows, cols, now_mono_p, force=True
                )
            if self._pre_rebuild_scroll <= 0:
                target_off = 0
            else:
                target_off = -1
                if self._pre_rebuild_anchors:
                    ys_a = [a[0] for a in self._pre_rebuild_anchors]
                    ph_a = [a[1] for a in self._pre_rebuild_anchors]
                    anc_r = self._rpc({"action": "find_anchor", "ys": ys_a, "phrases": ph_a})
                    if anc_r and anc_r.get("ok"):
                        if anc_r.get("found"):
                            target_off = int(anc_r.get("off") or 0)
                    elif self.sock_path:
                        _, _, leg_sb = self._seed_scrollback_from_daemon(self.sock_path, cols, rows)
                        found_leg = self._find_offset_in_cells(
                            leg_sb, res.get("rle") or [], self._pre_rebuild_anchors, rows
                        )
                        if found_leg is not None:
                            target_off = found_leg
                if target_off < 0:
                    target_off = min(
                        sb_len_now,
                        max(0, round((self._pre_rebuild_scroll / max(1, self._pre_rebuild_sb_len)) * sb_len_now)),
                    )
            self._pre_rebuild_snap = None
            scroll_offset = target_off
            res_post = self._rpc({
                "action": "snap",
                "seq": 0,
                "prev_off": -1,
                "off": scroll_offset,
                "cols": cols,
                "rows": rows,
            })
            if res_post and res_post.get("ok"):
                res = res_post
        elif now_mono_p < self._ctrl_o_armed_until and not vt_cvis and self._pre_rebuild_snap is not None:
            if (now_mono_p - (self._ctrl_o_armed_until - 1.6)) < 0.45:
                self._last_pushed_sb = pushed_now
                return self._pre_rebuild_snap
        else:
            delta_pushed = raw_delta
            self._last_pushed_sb = pushed_now
            if scroll_offset > 0 and delta_pushed > 0:
                sb_cap = int(res.get("sb_len") or 0)
                scroll_offset = min(sb_cap, scroll_offset + delta_pushed)
                res2 = self._rpc({
                    "action": "snap",
                    "seq": 0,
                    "prev_off": -1,
                    "off": scroll_offset,
                    "cols": cols,
                    "rows": rows,
                })
                if res2 and res2.get("ok"):
                    res = res2
        if res.get("unchanged") and prev.rle_rows:
            now_u = time.monotonic()
            prev.cid = str(res.get("cid") or prev.cid)
            det_tty_u = str(res.get("detached_tty") or "").strip()
            is_det_u = bool(res.get("detached")) and _is_real_external_tty(det_tty_u)
            prev.detached = is_det_u
            prev.detached_tty = det_tty_u if is_det_u else ""
            prev.busy = bool(res.get("busy"))
            if "waiting_decision" in res:
                prev.waiting_decision = bool(res.get("waiting_decision"))
                prev.decision_text = str(res.get("decision_text") or "")
            elif not prev.busy and out_age_s >= 0.75 and prev.rle_rows:
                from .safeguard import detect_vt_decision_prompt

                tail_u = [ln for ln in ("".join(str(seg[0]) for seg in rr).strip() for rr in prev.rle_rows) if ln][-16:]
                prev.waiting_decision, prev.decision_text, _ = detect_vt_decision_prompt(
                    tail_u, provider=self._expected_provider or "agy"
                )
            if "auto_approve" in res:
                prev.auto_approve = bool(res.get("auto_approve"))
            prev.last_out_ts = float(res.get("last_out_ts") or prev.last_out_ts)
            prev.last_in_ts = float(res.get("last_in_ts") or prev.last_in_ts)
            sb_u = int(res.get("sb_len") or prev.scrollback_len)
            if self._daemon_engine == "go":
                sb_u = self._sync_go_daemon_transcript_sb(res, prev.rle_rows, cols, now_u)
            prev.scrollback_len = sb_u
            if (
                not prev.cursor_visible
                and self._last_cvis_mono > 0
                and (now_u - self._last_cvis_mono) >= 0.22
            ):
                prev.cursor_visible = False
            return prev

        now_mono = time.monotonic()
        raw_cx = int(res.get("cx") or 0)
        raw_cy = int(res.get("cy") or 0)
        raw_cvis = bool(res.get("cvis", True))
        snap_cols = int(res.get("cols") or cols)
        snap_rows = int(res.get("rows") or rows)
        snap_off = int(res.get("off") or 0)

        # Client-side visible-cursor latching: guarantees 0 cursor hops even for already-running pre-fix
        # daemons whenever BubbleTea/Ink hides the cursor (`?25l`) and jumps rows to tick spinners!
        if raw_cvis:
            self._stable_cx = raw_cx
            self._stable_cy = raw_cy
            self._last_cvis_mono = now_mono
            if (now_mono - self._last_resize_mono) > 0.18:
                self._pre_resize_rows = []
            eff_cx, eff_cy, eff_cvis = raw_cx, raw_cy, (snap_off == 0)
        elif self._last_cvis_mono > 0 and (now_mono - self._last_cvis_mono) < 0.22 and snap_off == 0:
            eff_cx = min(max(0, self._stable_cx), max(0, snap_cols - 1))
            eff_cy = min(max(0, self._stable_cy), max(0, snap_rows - 1))
            eff_cvis = True
        else:
            eff_cx, eff_cy, eff_cvis = raw_cx, raw_cy, False

        rle_rpc = res.get("rle") or []
        sb_total_now = int(res.get("sb_len") or 0)
        if self._daemon_engine == "go":
            sb_total_now = self._sync_go_daemon_transcript_sb(res, rle_rpc, snap_cols, now_mono)
        if snap_off == 0 and (now_mono - self._last_resize_mono) < 2.8:
            nb_rpc = sum(1 for rr in rle_rpc if "".join(str(x[0]) for x in rr).strip())
            if nb_rpc <= 2 and self._pre_resize_rows:
                rle_rpc = self._pre_resize_rows[:snap_rows]
            if not eff_cvis:
                eff_cx = min(max(0, self._pre_resize_cursor[0]), max(0, snap_cols - 1))
                eff_cy = min(max(0, self._pre_resize_cursor[1]), max(0, snap_rows - 1))
                eff_cvis = True

        busy_snap = bool(res.get("busy", False))
        if "waiting_decision" in res:
            wait_snap = bool(res.get("waiting_decision", False))
            dtxt_snap = str(res.get("decision_text") or "")
        elif not busy_snap and out_age_s >= 0.75 and rle_rpc:
            from .safeguard import detect_vt_decision_prompt

            tail_r = [ln for ln in ("".join(str(seg[0]) for seg in rr).strip() for rr in rle_rpc) if ln][-16:]
            wait_snap, dtxt_snap, _ = detect_vt_decision_prompt(
                tail_r, provider=self._expected_provider or "agy"
            )
        else:
            wait_snap = False
            dtxt_snap = ""

        snap = PtySnapshot(
            ok=True,
            alive=True,
            seq=int(res.get("seq") or 0),
            cid=str(res.get("cid") or ""),
            cols=snap_cols,
            rows=snap_rows,
            cx=eff_cx,
            cy=eff_cy,
            cursor_visible=eff_cvis,
            app_cursor=bool(res.get("app_cursor", False)),
            bracketed_paste=bool(res.get("bpaste", False)),
            alt_screen=bool(res.get("alt", False)),
            scrollback_len=sb_total_now,
            scroll_offset=snap_off,
            detached=bool(res.get("detached", False)) and _is_real_external_tty(str(res.get("detached_tty") or "")),
            detached_tty=(
                str(res.get("detached_tty") or "").strip()
                if (bool(res.get("detached", False)) and _is_real_external_tty(str(res.get("detached_tty") or "")))
                else ""
            ),
            busy=busy_snap,
            waiting_decision=wait_snap,
            decision_text=dtxt_snap,
            auto_approve=bool(res.get("auto_approve", False)),
            last_out_ts=float(res.get("last_out_ts") or 0.0),
            last_in_ts=float(res.get("last_in_ts") or 0.0),
            rle_rows=rle_rpc,
        )
        self.last_snap = snap
        return snap


def set_daemon_auto_approve(sock_path: str, enabled: bool) -> bool:
    """Send live out-of-band `set_auto_approve` RPC to a running PTY daemon without disturbing active streams."""
    if not sock_path or not os.path.exists(sock_path):
        return False
    cli = EmbeddedPtyClient()
    if not cli.ensure_connected(sock_path):
        return False
    res = cli._rpc({"action": "set_auto_approve", "enabled": bool(enabled)})
    cli.close()
    return bool(res and res.get("ok"))


def reap_headless_orphan_processes(target_cid: str = "") -> list[int]:
    """Reap orphaned `PPID=1` masterless slave-PTY agent children left behind if a past daemon crashed or was `SIGKILL`ed.

    Safety invariants (never touches real user terminal windows or active `ags` tabs):
    - Requires `ppid == 1` AND `stat` starting with `Ss` (PTY session leader whose master creator process died).
    - Excludes every `pid` and `child_pid` registered in `TABS_DIR/*.json` (and `~/.gemini/antigravity-cli/ags_tabs/*.json`).
    - Requires the slave TTY (`/dev/ttys*` or `/dev/pts/*`) to have NO shell/login/parented process sharing that TTY.
    - When `target_cid` is given, only reaps orphans matching `target_cid` in argv or holding `presence/<target_cid>.lock`.
    """
    if IS_WINDOWS:
        return []
    protected_pids: set[int] = {os.getpid()}
    default_tabs = Path(os.path.expanduser("~/.gemini/antigravity-cli/ags_tabs"))
    scan_dirs = [TABS_DIR]
    if default_tabs != TABS_DIR:
        scan_dirs.append(default_tabs)
    for tdir in scan_dirs:
        if not tdir.is_dir():
            continue
        try:
            for ent in os.scandir(tdir):
                if not ent.name.endswith(".json"):
                    continue
                try:
                    md = json.loads(Path(ent.path).read_text(encoding="utf-8"))
                    p_h = int(md.get("pid") or 0)
                    p_c = int(md.get("child_pid") or 0)
                    if (p_h > 1 and is_pid_alive(p_h)) or (p_c > 1 and is_pid_alive(p_c)):
                        if p_h > 1:
                            protected_pids.add(p_h)
                        if p_c > 1:
                            protected_pids.add(p_c)
                except (OSError, ValueError, TypeError):
                    continue
        except OSError:
            continue

    ps_bin = "/bin/ps" if os.path.isfile("/bin/ps") else (shutil.which("ps") or "ps")
    rows_ps: list[tuple[int, int, str, str, str]] = []
    tty_has_live_host: set[str] = set()
    try:
        proc = subprocess.run(
            [ps_bin, "-eo", "pid=,ppid=,stat=,tty=,command="],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        for ln in (proc.stdout or "").splitlines():
            parts = ln.strip().split(None, 4)
            if len(parts) < 5 or not parts[0].isdigit() or not parts[1].isdigit():
                continue
            pid_v = int(parts[0])
            ppid_v = int(parts[1])
            stat_v = parts[2]
            tty_raw = parts[3]
            cmd_v = parts[4]
            if not tty_raw or tty_raw in ("??", "?"):
                continue
            tty_norm = tty_raw if tty_raw.startswith("/dev/") else f"/dev/{tty_raw}"
            rows_ps.append((pid_v, ppid_v, stat_v, tty_norm, cmd_v))
            if re.search(r"(?:^|/|-)(?:zsh|bash|fish|sh|login|sshd|tmux)\b", cmd_v):
                tty_has_live_host.add(tty_norm)
    except (OSError, subprocess.SubprocessError):
        return []

    pid_set = {r[0] for r in rows_ps}
    for pid_v, ppid_v, _st, tty_norm, _cm in rows_ps:
        if ppid_v > 1 and ppid_v not in pid_set:
            # Parent is a live daemon/terminal emulator without a controlling TTY (e.g. `ags-pty-daemon` on `??`)
            tty_has_live_host.add(tty_norm)

    agent_re = re.compile(r"(?:^|/|\s)(?:agy(?:\.[0-9a-zA-Z._-]+)?|claude|codex|pi)(?:\s|$)")
    candidates: list[int] = []
    short_t = short_session_key(target_cid) if target_cid else ""
    for pid_v, ppid_v, stat_v, tty_norm, cmd_v in rows_ps:
        if pid_v in protected_pids or ppid_v != 1:
            continue
        if not stat_v.startswith("Ss"):
            continue
        if not (tty_norm.startswith("/dev/ttys") or tty_norm.startswith("/dev/pts/")):
            continue
        if tty_norm in tty_has_live_host:
            continue
        if "pty_daemon" in cmd_v or "tab_host" in cmd_v or not agent_re.search(cmd_v):
            continue
        if target_cid:
            matched = (target_cid in cmd_v) or (len(short_t) >= 8 and short_t in cmd_v)
            if not matched:
                for p_open in _list_open_files_for_pid(pid_v, include_pgrp=False):
                    if p_open.endswith(f"/{target_cid}.lock") or (len(short_t) >= 8 and f"/{short_t}" in p_open and p_open.endswith(".lock")):
                        matched = True
                        break
            if not matched:
                continue
        candidates.append(pid_v)

    if not candidates:
        return []

    for cpid in candidates:
        for sig in (getattr(signal, "SIGHUP", signal.SIGTERM), signal.SIGTERM):
            try:
                os.killpg(cpid, sig)
            except OSError:
                try:
                    os.kill(cpid, sig)
                except OSError:
                    pass

    deadline = time.monotonic() + 0.30
    while time.monotonic() < deadline:
        if not any(is_pid_alive(cpid) for cpid in candidates):
            break
        time.sleep(0.025)

    if hasattr(signal, "SIGKILL"):
        for cpid in candidates:
            if is_pid_alive(cpid):
                try:
                    os.killpg(cpid, signal.SIGKILL)
                except OSError:
                    try:
                        os.kill(cpid, signal.SIGKILL)
                    except OSError:
                        pass
        k_deadline = time.monotonic() + 0.16
        while time.monotonic() < k_deadline:
            if not any(is_pid_alive(cpid) for cpid in candidates):
                break
            time.sleep(0.02)

    return candidates


def spawn_pty_daemon(
    conversation_id: str | None,
    title: str,
    workspace: str,
    provider: str = "agy",
    initial_prompt: str = "",
    extra_dirs: list[str] | None = None,
    cols: int = 84,
    rows: int = 30,
    fork_session: bool = False,
    auto_slash: str = "",
    key_override: str = "",
    parent_cid: str = "",
    respawn_parent_cid: str = "",
    respawn_parent_title: str = "",
    wait_ready: bool = True,
    auto_approve: bool = False,
) -> tuple[bool, str, str]:
    """Spawn a detached background `pty_daemon` process and wait (~20-60ms) until its `.sock` is ready.

    Returns (ok, sock_path_or_error, short_key).
    """
    TABS_DIR.mkdir(parents=True, exist_ok=True)
    if key_override:
        short_key = key_override
    elif conversation_id and not fork_session and not auto_slash:
        short_key = short_session_key(conversation_id)
    else:
        short_key = f"new{int(time.time() * 1000) % 1000000:06d}"

    sock_path = TABS_DIR / f"{short_key}.sock"
    meta_check = TABS_DIR / f"{short_key}.json"
    if sock_path.exists() or meta_check.is_file():
        # Verify whether existing daemon is alive (via socket ping OR live PID in .json — NEVER respawn over a live child!)
        test_client = EmbeddedPtyClient()
        if sock_path.exists() and test_client.ensure_connected(str(sock_path)):
            ping_res = test_client._rpc({"action": "ping"})
            test_client.close()
            if ping_res and ping_res.get("ok"):
                return True, str(sock_path), short_key
        if meta_check.is_file():
            try:
                md_chk = json.loads(meta_check.read_text(encoding="utf-8"))
                ex_sock = str(md_chk.get("sock") or sock_path)
                for pk in ("child_pid", "pid"):
                    pv = int(md_chk.get(pk) or 0)
                    if pv > 1 and is_pid_alive(pv) and os.path.exists(ex_sock):
                        return True, ex_sock, short_key
            except (OSError, ValueError):
                pass

    if conversation_id and not fork_session and not auto_slash:
        reaped_orphans = reap_headless_orphan_processes(target_cid=conversation_id)
        if reaped_orphans:
            time.sleep(0.04)

    if provider == "claude":
        bin_path = DEFAULT_CLAUDE_BIN
        if not os.path.isfile(bin_path):
            found = shutil.which("claude")
            if found:
                bin_path = found
    elif provider == "codex":
        bin_path = _find_codex_bin()
    elif provider == "pi":
        bin_path = _find_pi_bin()
    else:
        bin_path = DEFAULT_AGY_BIN
        if not os.path.isfile(bin_path):
            found = shutil.which("agy")
            if found:
                bin_path = found

    ags_root = str(Path(__file__).resolve().parent.parent)
    go_daemon_bin = find_go_pty_daemon(allow_jit_build=True)
    if IS_WINDOWS and not go_daemon_bin:
        return (
            False,
            "Native Windows ConPTY requires ags-pty-daemon.exe (run install.ps1 or install Go 1.22+)",
            short_key,
        )
    serve_args = [
        "serve",
        "--bin",
        bin_path,
        "--provider",
        provider,
        "--cid",
        conversation_id or "",
        "--key",
        short_key,
        "--title",
        title or short_key,
        "--workspace",
        workspace,
        "--cols",
        str(max(20, int(cols))),
        "--rows",
        str(max(6, int(rows))),
    ]
    cmd = (
        [go_daemon_bin, *serve_args]
        if go_daemon_bin
        else [sys.executable, "-m", "ags_pkg.pty_daemon", *serve_args]
    )
    if initial_prompt:
        cmd.extend(["--prompt", initial_prompt])
    if fork_session:
        cmd.append("--fork-session")
    if auto_approve:
        cmd.append("--auto-approve")
    if auto_slash:
        cmd.extend(["--auto-slash", auto_slash])
    if parent_cid:
        cmd.extend(["--parent-cid", parent_cid])
    if respawn_parent_cid:
        cmd.extend(["--respawn-parent-cid", respawn_parent_cid])
    if respawn_parent_title:
        cmd.extend(["--respawn-parent-title", respawn_parent_title])
    for d in extra_dirs or []:
        if d and os.path.isdir(d):
            cmd.extend(["--add-dir", d])

    env = os.environ.copy()
    env["PYTHONPATH"] = ags_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    popen_kwargs: dict[str, Any] = {
        "cwd": workspace if os.path.isdir(workspace) else os.path.expanduser("~"),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "env": env,
    }
    if IS_WINDOWS:
        popen_kwargs["creationflags"] = 0x00000008 | 0x00000200
    else:
        popen_kwargs["start_new_session"] = True
    try:
        subprocess.Popen(cmd, **popen_kwargs)
    except OSError as exc:
        return False, str(exc), short_key

    if not wait_ready:
        return True, str(sock_path), short_key

    deadline = time.monotonic() + 1.8
    while time.monotonic() < deadline:
        if sock_path.exists():
            tc = EmbeddedPtyClient()
            if tc.ensure_connected(str(sock_path)):
                tc.close()
                return True, str(sock_path), short_key
        time.sleep(0.018)

    return False, "Timed out waiting for PTY daemon socket", short_key


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="ags_pkg.pty_daemon")
    sub = p.add_subparsers(dest="mode", required=True)

    ps = sub.add_parser("serve")
    ps.add_argument("--bin", default=DEFAULT_AGY_BIN)
    ps.add_argument("--provider", choices=("agy", "claude", "codex", "pi"), default="agy")
    ps.add_argument("--cid", default="")
    ps.add_argument("--key", required=True)
    ps.add_argument("--title", default="")
    ps.add_argument("--workspace", default=os.getcwd())
    ps.add_argument("--prompt", default="")
    ps.add_argument("--cols", type=int, default=84)
    ps.add_argument("--rows", type=int, default=30)
    ps.add_argument("--fork-session", action="store_true")
    ps.add_argument("--auto-approve", action="store_true")
    ps.add_argument("--auto-slash", default="")
    ps.add_argument("--parent-cid", default="")
    ps.add_argument("--respawn-parent-cid", default="")
    ps.add_argument("--respawn-parent-title", default="")
    ps.add_argument("--add-dir", action="append", default=[])

    pa = sub.add_parser("attach")
    pa.add_argument("--sock", required=True)
    pa.add_argument("--title", default="")
    pa.add_argument("--provider", default="agy")

    args = p.parse_args(argv)
    if args.mode == "serve":
        return run_daemon(
            bin_path=args.bin,
            cid=args.cid,
            short_key=args.key,
            title=args.title,
            workspace=args.workspace,
            initial_prompt=args.prompt,
            provider=args.provider,
            extra_dirs=args.add_dir,
            cols=args.cols,
            rows=args.rows,
            fork_session=args.fork_session,
            auto_slash=args.auto_slash,
            parent_cid=args.parent_cid,
            respawn_parent_cid=args.respawn_parent_cid,
            respawn_parent_title=args.respawn_parent_title,
            auto_approve=args.auto_approve,
        )
    return run_attach_client(args.sock, title=args.title, provider=args.provider)


if __name__ == "__main__":
    raise SystemExit(main())
