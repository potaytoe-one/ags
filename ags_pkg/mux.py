"""Native Terminal Tab launcher, Unix-socket live bridge, and async background prompt runner for ags."""

from __future__ import annotations

import errno
try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .ansi import short_session_key
from .win_compat import (
    IS_WINDOWS,
    IS_WSL,
    connect_daemon_socket,
    find_windows_terminal_wt,
    is_pid_alive,
    is_valid_external_tty,
    resolve_daemon_tcp_addr,
    terminate_process_tree,
)


def _popen_detached_kwargs() -> dict[str, Any]:
    if IS_WINDOWS:
        # DETACHED_PROCESS (0x08) | CREATE_NEW_PROCESS_GROUP (0x200)
        return {"creationflags": 0x00000008 | 0x00000200}
    return {"start_new_session": True}

def _resolve_default_workspace() -> str:
    env_ws = os.environ.get("AGS_WORKSPACE", "").strip()
    if env_ws and os.path.isdir(os.path.expanduser(env_ws)):
        return os.path.abspath(os.path.expanduser(env_ws))
    home = Path.home()
    for cand in (home / "developer", home / "Developer", home / "Code", home / "Projects", home):
        if cand.is_dir():
            return str(cand)
    return str(home)


DEFAULT_WORKSPACE = _resolve_default_workspace()
AGY_DEFAULT_BIN = shutil.which("agy") or str(Path.home() / ".local" / "bin" / "agy")
CLAUDE_DEFAULT_BIN = shutil.which("claude") or str(Path.home() / ".local" / "bin" / "claude")
AGY_DATA_DIR = Path(
    os.path.expanduser(os.environ.get("AGY_DATA_DIR", "~/.gemini/antigravity-cli"))
)
CLAUDE_DATA_DIR = Path(
    os.environ.get("CLAUDE_CONFIG_DIR", os.path.expanduser("~/.claude"))
)
CLAUDE_SESSIONS_DIR = CLAUDE_DATA_DIR / "sessions"
CODEX_DATA_DIR = Path(
    os.path.expanduser(os.environ.get("CODEX_HOME", "~/.codex"))
)
TABS_DIR = AGY_DATA_DIR / "ags_tabs"
PRESENCE_DIR = AGY_DATA_DIR / "presence"
AGS_ROOT_DIR = str(Path(__file__).resolve().parent.parent)
_CODEX_ROLLOUT_RE = re.compile(
    r"rollout-.*?([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\.jsonl$"
)


@dataclass(slots=True)
class LiveMuxSession:
    mux_name: str
    short_id: str
    backend: str          # "tab" | "tmux" | "agy" | "claude"
    attached: bool = True
    pid: int = 0
    tty: str = ""
    sock_path: str = ""
    full_id: str = ""
    session_name: str = ""
    waiting_decision: bool = False
    decision_text: str = ""
    auto_approve: bool = False


@dataclass
class BgPromptJob:
    conversation_id: str
    title: str
    workspace: str
    prompt: str
    proc: subprocess.Popen[str]
    started_at: float


class BackgroundPromptManager:
    """Manages non-blocking background `agy --conversation <id> -p <prompt>` turns."""

    def __init__(self) -> None:
        self.jobs: dict[str, BgPromptJob] = {}

    def is_running(self, conversation_id: str) -> bool:
        job = self.jobs.get(conversation_id)
        return job is not None and job.proc.poll() is None

    def active_count(self) -> int:
        return sum(1 for j in self.jobs.values() if j.proc.poll() is None)

    def submit(
        self,
        conversation_id: str,
        title: str,
        workspace: str | None,
        prompt: str,
        provider: str = "agy",
        extra_dirs: list[str] | None = None,
    ) -> tuple[bool, str]:
        text = prompt.strip()
        if not text:
            return False, "Empty prompt"
        if self.is_running(conversation_id):
            return False, "A background prompt is already running on this session"

        ws = _safe_workspace(workspace)
        if provider == "claude":
            cmd = [find_claude(), "--resume", conversation_id]
            for d in (extra_dirs or []):
                if d and os.path.isdir(d):
                    cmd.extend(["--add-dir", d])
            cmd.extend(["-p", text])
        elif provider == "codex":
            cmd = [find_codex(), "exec", "resume", "--skip-git-repo-check"]
            cmd.extend([conversation_id, text])
        elif provider == "pi":
            cmd = [find_pi(), "--session", conversation_id, "-p", text]
        else:
            cmd = [find_agy(), "--conversation", conversation_id]
            for d in (extra_dirs or []):
                if d and os.path.isdir(d):
                    cmd.extend(["--add-dir", d])
            cmd.extend(["-p", text])
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=ws,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                **_popen_detached_kwargs(),
            )
        except OSError as exc:
            return False, str(exc)

        self.jobs[conversation_id] = BgPromptJob(
            conversation_id=conversation_id,
            title=title,
            workspace=ws,
            prompt=text,
            proc=proc,
            started_at=time.time(),
        )
        return True, "running"

    def submit_new_conversation(
        self,
        title: str,
        workspace: str | None,
        prompt: str,
        provider: str = "agy",
        extra_dirs: list[str] | None = None,
    ) -> tuple[bool, str]:
        text = prompt.strip()
        if not text:
            return False, "Empty prompt"
        ws = _safe_workspace(workspace)
        key = f"new-{int(time.time() * 1000) % 1000000}"
        if provider == "codex":
            cmd = [find_codex(), "exec", "--skip-git-repo-check"]
            for d in (extra_dirs or []):
                if d and os.path.isdir(d):
                    cmd.extend(["--add-dir", d])
            cmd.append(text)
        elif provider == "pi":
            cmd = [find_pi()]
            if title and not title.lower().startswith("new "):
                cmd.extend(["-n", title])
            cmd.extend(["-p", text])
        else:
            bin_p = find_claude() if provider == "claude" else find_agy()
            cmd = [bin_p]
            for d in (extra_dirs or []):
                if d and os.path.isdir(d):
                    cmd.extend(["--add-dir", d])
            cmd.extend(["-p", text])
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=ws,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                **_popen_detached_kwargs(),
            )
        except OSError as exc:
            return False, str(exc)

        self.jobs[key] = BgPromptJob(
            conversation_id=key,
            title=title or "New Session",
            workspace=ws,
            prompt=text,
            proc=proc,
            started_at=time.time(),
        )
        return True, key

    def poll_finished(self) -> list[tuple[BgPromptJob, int, str]]:
        """Return list of (job, returncode, error_snippet) for jobs that completed."""
        done: list[tuple[BgPromptJob, int, str]] = []
        for cid, job in list(self.jobs.items()):
            rc = job.proc.poll()
            if rc is not None:
                self.jobs.pop(cid, None)
                err_txt = ""
                try:
                    if job.proc.stderr:
                        err_txt = (job.proc.stderr.read() or "").strip()
                    if not err_txt and rc != 0 and job.proc.stdout:
                        err_txt = (job.proc.stdout.read() or "").strip()
                except OSError:
                    pass
                done.append((job, rc, err_txt[:140]))
        return done

    def cancel(self, conversation_id: str) -> bool:
        job = self.jobs.pop(conversation_id, None)
        if job is None:
            return False
        if job.proc.poll() is None:
            terminate_process_tree(job.proc.pid)
        return True


def find_agy() -> str:
    found = shutil.which("agy")
    if found:
        return found
    if IS_WINDOWS:
        appdata = os.environ.get("APPDATA", "")
        local_app = os.environ.get("LOCALAPPDATA", "")
        for cand in (
            os.path.join(appdata, "npm", "agy.cmd") if appdata else "",
            os.path.join(local_app, "Programs", "Antigravity", "bin", "agy.cmd") if local_app else "",
            str(Path.home() / ".local" / "bin" / "agy.exe"),
            str(Path.home() / ".local" / "bin" / "agy.cmd"),
        ):
            if cand and os.path.isfile(cand):
                return cand
    if os.path.isfile(AGY_DEFAULT_BIN) and (IS_WINDOWS or os.access(AGY_DEFAULT_BIN, os.X_OK)):
        return AGY_DEFAULT_BIN
    return AGY_DEFAULT_BIN


def find_claude() -> str:
    found = shutil.which("claude")
    if found:
        return found
    if IS_WINDOWS:
        appdata = os.environ.get("APPDATA", "")
        local_app = os.environ.get("LOCALAPPDATA", "")
        for cand in (
            str(Path.home() / ".local" / "bin" / "claude.exe"),
            str(Path.home() / ".local" / "bin" / "claude.cmd"),
            os.path.join(appdata, "npm", "claude.cmd") if appdata else "",
            os.path.join(local_app, "AnthropicClaude", "claude.exe") if local_app else "",
        ):
            if cand and os.path.isfile(cand):
                return cand
    if os.path.isfile(CLAUDE_DEFAULT_BIN) and (IS_WINDOWS or os.access(CLAUDE_DEFAULT_BIN, os.X_OK)):
        return CLAUDE_DEFAULT_BIN
    return CLAUDE_DEFAULT_BIN


def find_codex() -> str:
    from .pty_daemon import _find_codex_bin

    return _find_codex_bin()


def find_pi() -> str:
    from .pty_daemon import _find_pi_bin

    return _find_pi_bin()


def _preferred_login_shell() -> str:
    if IS_WINDOWS:
        for cand in (shutil.which("pwsh") or "", shutil.which("powershell.exe") or "", os.environ.get("COMSPEC", "")):
            if cand and os.path.isfile(cand):
                return cand
        return "cmd.exe"
    for cand in ("/bin/zsh", shutil.which("zsh") or "", "/bin/bash", shutil.which("bash") or "", "/bin/sh"):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return "/bin/sh"


def copy_to_system_clipboard(text: str) -> bool:
    """Copy `text` to OS clipboard on macOS (`pbcopy`), Windows/WSL2 (`clip.exe` / PowerShell), or Linux (`wl-copy` / `xclip` / `xsel`)."""
    if not text:
        return False
    if IS_WINDOWS:
        if text.isascii() and shutil.which("clip.exe"):
            try:
                proc_c = subprocess.run(["clip.exe"], input=text, text=True, timeout=1.5, check=False)
                if proc_c.returncode == 0:
                    return True
            except (OSError, subprocess.SubprocessError):
                pass
        ps_bin = shutil.which("powershell.exe") or shutil.which("pwsh")
        if ps_bin:
            try:
                proc_p = subprocess.run(
                    [
                        ps_bin,
                        "-NoProfile",
                        "-NonInteractive",
                        "-Command",
                        "[Console]::InputEncoding = [System.Text.Encoding]::UTF8; Set-Clipboard -Value ([Console]::In.ReadToEnd())",
                    ],
                    input=text.encode("utf-8"),
                    timeout=2.0,
                    check=False,
                )
                if proc_p.returncode == 0:
                    return True
            except (OSError, subprocess.SubprocessError):
                pass
        if shutil.which("clip.exe"):
            try:
                proc_c2 = subprocess.run(["clip.exe"], input=text, text=True, timeout=1.5, check=False)
                if proc_c2.returncode == 0:
                    return True
            except (OSError, subprocess.SubprocessError):
                pass
        return False

    cmds: list[list[str]] = []
    if sys.platform == "darwin" and os.path.isfile("/usr/bin/pbcopy"):
        cmds.append(["/usr/bin/pbcopy"])
    else:
        if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-copy"):
            cmds.append(["wl-copy"])
        if os.environ.get("DISPLAY"):
            if shutil.which("xclip"):
                cmds.append(["xclip", "-selection", "clipboard"])
            if shutil.which("xsel"):
                cmds.append(["xsel", "--clipboard", "--input"])
        if IS_WSL and shutil.which("clip.exe"):
            cmds.append(["clip.exe"])
        if shutil.which("xclip") and ["xclip", "-selection", "clipboard"] not in cmds:
            cmds.append(["xclip", "-selection", "clipboard"])
        if shutil.which("xsel") and ["xsel", "--clipboard", "--input"] not in cmds:
            cmds.append(["xsel", "--clipboard", "--input"])
        if shutil.which("wl-copy") and ["wl-copy"] not in cmds:
            cmds.append(["wl-copy"])
        if os.path.isfile("/usr/bin/pbcopy"):
            cmds.append(["/usr/bin/pbcopy"])
    for cmd in cmds:
        try:
            proc = subprocess.run(cmd, input=text, text=True, timeout=1.5, check=False)
            if proc.returncode == 0:
                return True
        except (OSError, subprocess.SubprocessError):
            continue
    return False


def paste_from_system_clipboard() -> str:
    """Read plain text from OS clipboard on macOS (`pbpaste`), Windows/WSL2 (`Get-Clipboard`), or Linux (`wl-paste` / `xclip` / `xsel`)."""
    if IS_WINDOWS:
        ps_bin = shutil.which("powershell.exe") or shutil.which("pwsh")
        if ps_bin:
            try:
                proc_w = subprocess.run(
                    [
                        ps_bin,
                        "-NoProfile",
                        "-NonInteractive",
                        "-Command",
                        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; Get-Clipboard -Raw",
                    ],
                    capture_output=True,
                    timeout=1.8,
                    check=False,
                )
                if proc_w.returncode == 0 and proc_w.stdout:
                    return proc_w.stdout.decode("utf-8", errors="replace").replace("\r\n", "\n").rstrip("\n")
            except (OSError, subprocess.SubprocessError):
                pass
        return ""

    cmds: list[list[str]] = []
    if sys.platform == "darwin" and os.path.isfile("/usr/bin/pbpaste"):
        cmds.append(["/usr/bin/pbpaste"])
    else:
        if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-paste"):
            cmds.append(["wl-paste", "--no-newline"])
        if os.environ.get("DISPLAY"):
            if shutil.which("xclip"):
                cmds.append(["xclip", "-selection", "clipboard", "-o"])
            if shutil.which("xsel"):
                cmds.append(["xsel", "--clipboard", "--output"])
        if IS_WSL and shutil.which("powershell.exe"):
            cmds.append(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; Get-Clipboard -Raw",
                ]
            )
        if shutil.which("xclip") and ["xclip", "-selection", "clipboard", "-o"] not in cmds:
            cmds.append(["xclip", "-selection", "clipboard", "-o"])
        if shutil.which("xsel") and ["xsel", "--clipboard", "--output"] not in cmds:
            cmds.append(["xsel", "--clipboard", "--output"])
        if shutil.which("wl-paste") and ["wl-paste", "--no-newline"] not in cmds:
            cmds.append(["wl-paste", "--no-newline"])
        if os.path.isfile("/usr/bin/pbpaste"):
            cmds.append(["/usr/bin/pbpaste"])
    for cmd in cmds:
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1.5, check=False)
            if proc.returncode == 0 and proc.stdout:
                out = proc.stdout
                if cmd[0].endswith("powershell.exe"):
                    out = out.replace("\r\n", "\n").rstrip("\n")
                return out
        except (OSError, subprocess.SubprocessError):
            continue
    return ""


def create_git_worktree(base_workspace: str | None, label: str) -> tuple[bool, str, str]:
    """Create an isolated sibling Git worktree & branch (`ags/<slug>-<4hex>`) for parallel agent isolation.

    Returns `(ok, new_workspace_or_error, branch_name)`.
    """
    ws = _safe_workspace(base_workspace)
    git_bin = shutil.which("git")
    if not git_bin:
        return False, "git binary not found in PATH", ""
    try:
        top_proc = subprocess.run(
            [git_bin, "-C", ws, "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=2.5,
            check=False,
        )
        if top_proc.returncode != 0 or not (top_proc.stdout or "").strip():
            return False, f"'{os.path.basename(ws.rstrip('/')) or ws}' is not a Git repository", ""
        repo_root = os.path.abspath(top_proc.stdout.strip())
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc), ""

    rel_sub = os.path.relpath(os.path.abspath(ws), repo_root)
    slug_raw = re.sub(r"\s*\(fork(?:\s+\d+)?\)\s*$", "", (label or "branch").strip(), flags=re.IGNORECASE)
    slug = re.sub(r"[^a-z0-9]+", "-", slug_raw.lower()).strip("-")[:22] or "branch"
    short_tag = f"{int(time.time() * 1000) % 0xFFFF:04x}"
    branch_name = f"ags/{slug}-{short_tag}"
    repo_name = os.path.basename(repo_root.rstrip("/")) or "repo"
    parent_dir = os.path.dirname(repo_root)
    if not os.access(parent_dir, os.W_OK):
        wt_base = AGY_DATA_DIR / "worktrees"
        wt_base.mkdir(parents=True, exist_ok=True)
        wt_root = str(wt_base / f"{repo_name}-wt-{slug}-{short_tag}")
    else:
        wt_root = os.path.join(parent_dir, f"{repo_name}-wt-{slug}-{short_tag}")

    try:
        add_proc = subprocess.run(
            [git_bin, "-C", repo_root, "worktree", "add", "-b", branch_name, wt_root, "HEAD"],
            capture_output=True,
            text=True,
            timeout=12.0,
            check=False,
        )
        if add_proc.returncode != 0:
            err_m = (add_proc.stderr or add_proc.stdout or "git worktree add failed").strip()
            return False, err_m[:140], ""
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc), ""

    target_ws = wt_root
    if rel_sub and rel_sub != "." and not rel_sub.startswith(".."):
        cand_sub = os.path.join(wt_root, rel_sub)
        if os.path.isdir(cand_sub):
            target_ws = cand_sub
    _WT_BADGE_CACHE.pop(target_ws, None)
    _WT_BADGE_CACHE.pop(wt_root, None)
    return True, target_ws, branch_name


_WT_BADGE_CACHE: dict[str, tuple[float, str]] = {}


def _locate_worktree_gitfile(workspace: str) -> tuple[str, str] | None:
    """If `workspace` is inside a linked Git worktree (where `.git` is a file, not a directory),
    return `(wt_root, gitdir_path)` in ~4µs (`0` subprocesses!).
    """
    if not workspace or not os.path.isdir(workspace):
        return None
    cur = os.path.abspath(workspace)
    for _ in range(4):
        dot_git = os.path.join(cur, ".git")
        if os.path.isfile(dot_git):
            try:
                raw = Path(dot_git).read_text(encoding="utf-8", errors="replace").strip()
                if raw.startswith("gitdir:"):
                    gd = raw[7:].strip()
                    if not os.path.isabs(gd):
                        gd = os.path.abspath(os.path.join(cur, gd))
                    return cur, gd
            except OSError:
                return None
        elif os.path.isdir(dot_git):
            return None
        parent = os.path.dirname(cur)
        if parent == cur or parent in ("/", "/Users", "/home"):
            break
        cur = parent
    return None


def inspect_git_worktree(workspace: str | None) -> dict[str, Any] | None:
    """Inspect a linked Git worktree, returning branch, main repo, and dirty count (or None if not a worktree)."""
    if not workspace:
        return None
    found = _locate_worktree_gitfile(workspace)
    if found is None:
        return None
    wt_root, gitdir = found
    branch = ""
    head_p = os.path.join(gitdir, "HEAD")
    try:
        head_txt = Path(head_p).read_text(encoding="utf-8", errors="replace").strip()
        if head_txt.startswith("ref: refs/heads/"):
            branch = head_txt[len("ref: refs/heads/") :]
        else:
            branch = head_txt[:8]
    except OSError:
        branch = ""

    # `<main_repo>/.git/worktrees/<name>` -> parent of `.git` is `<main_repo>`
    main_repo = ""
    commondir_p = os.path.join(gitdir, "commondir")
    if os.path.isfile(commondir_p):
        try:
            rel_cd = Path(commondir_p).read_text(encoding="utf-8", errors="replace").strip()
            common_git = os.path.abspath(os.path.join(gitdir, rel_cd))
            if os.path.basename(common_git) == ".git":
                main_repo = os.path.dirname(common_git)
        except OSError:
            pass
    if not main_repo and "/.git/worktrees/" in gitdir.replace("\\", "/"):
        norm_gd = gitdir.replace("\\", "/")
        idx_wt = norm_gd.find("/.git/worktrees/")
        if idx_wt > 0:
            main_repo = gitdir[:idx_wt]

    dirty_count = 0
    git_bin = shutil.which("git")
    if git_bin:
        try:
            st_p = subprocess.run(
                [git_bin, "-C", wt_root, "status", "--porcelain"],
                capture_output=True,
                text=True,
                timeout=0.7,
                check=False,
            )
            if st_p.returncode == 0 and st_p.stdout:
                dirty_count = sum(1 for ln in st_p.stdout.splitlines() if ln.strip())
        except (OSError, subprocess.SubprocessError):
            pass

    base_nm = os.path.basename(wt_root.rstrip("/"))
    wt_home_dir = str((AGY_DATA_DIR / "worktrees").resolve())
    is_ags_managed = bool(
        branch.startswith("ags/")
        or "-wt-" in base_nm
        or os.path.realpath(wt_root).startswith(wt_home_dir + os.sep)
    )
    return {
        "wt_root": wt_root,
        "main_repo": main_repo,
        "branch": branch,
        "is_ags_managed": is_ags_managed,
        "dirty_count": dirty_count,
    }


def get_worktree_badge(workspace: str | None) -> str:
    """Return compact cached badge like `⎇ auth-3a1f +2Δ` for linked Git worktrees, or `""` for normal folders."""
    if not workspace:
        return ""
    found = _locate_worktree_gitfile(workspace)
    if found is None:
        return ""
    wt_root = found[0]
    now_m = time.monotonic()
    cached = _WT_BADGE_CACHE.get(wt_root)
    if cached is not None and (now_m - cached[0]) < 6.0:
        return cached[1]
    info = inspect_git_worktree(wt_root)
    if not info:
        _WT_BADGE_CACHE[wt_root] = (now_m, "")
        return ""
    br = str(info.get("branch") or "worktree")
    if br.startswith("ags/"):
        br = br[4:]
    if len(br) > 18:
        br = br[:17] + "…"
    dc = int(info.get("dirty_count") or 0)
    badge = f"⎇ {br} +{dc}Δ" if dc > 0 else f"⎇ {br}"
    if len(_WT_BADGE_CACHE) > 64:
        _WT_BADGE_CACHE.clear()
    _WT_BADGE_CACHE[wt_root] = (now_m, badge)
    return badge


def prune_clean_ags_worktree(workspace: str | None, force: bool = False) -> tuple[bool, str]:
    """Safely remove an `ags`-created Git worktree ONLY if it has 0 uncommitted/untracked changes (unless `force=True`)."""
    info = inspect_git_worktree(workspace)
    if info is None:
        return False, "not a linked Git worktree"
    if not info["is_ags_managed"] and not force:
        return False, "external non-ags worktree left untouched"
    wt_root = str(info["wt_root"])
    main_repo = str(info["main_repo"])
    branch = str(info["branch"])
    dirty_n = int(info["dirty_count"] or 0)
    if dirty_n > 0 and not force:
        return False, f"kept worktree '{os.path.basename(wt_root)}' ({dirty_n} uncommitted file(s))"
    git_bin = shutil.which("git")
    if not git_bin or not main_repo or not os.path.isdir(main_repo):
        return False, "git main repository not found"
    cmd = [git_bin, "-C", main_repo, "worktree", "remove"]
    if force:
        cmd.append("--force")
    cmd.append(wt_root)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=6.0, check=False)
        if proc.returncode == 0:
            _WT_BADGE_CACHE.pop(wt_root, None)
            return True, f"pruned clean worktree '{os.path.basename(wt_root)}' (branch {branch} kept)"
        err = (proc.stderr or proc.stdout or "git worktree remove failed").strip()
        return False, err[:120]
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)


def list_managed_worktrees(known_workspaces: list[str]) -> list[dict[str, Any]]:
    """Discover all `ags`-managed Git worktrees across session workspaces and sibling `*-wt-*` folders."""
    seen_roots: set[str] = set()
    out: list[dict[str, Any]] = []
    candidates = list(known_workspaces)
    wt_dir_home = AGY_DATA_DIR / "worktrees"
    if wt_dir_home.is_dir():
        try:
            candidates.extend(e.path for e in os.scandir(wt_dir_home) if e.is_dir())
        except OSError:
            pass
    parent_dirs = {os.path.dirname(os.path.abspath(w)) for w in known_workspaces if w and os.path.isdir(w)}
    for pd in parent_dirs:
        if not pd or pd in ("/", "/Users", "/home"):
            continue
        try:
            for ent in os.scandir(pd):
                if ent.is_dir() and "-wt-" in ent.name:
                    candidates.append(ent.path)
        except OSError:
            pass
    for cand in candidates:
        info = inspect_git_worktree(cand)
        if info and info["is_ags_managed"]:
            wr = os.path.realpath(str(info["wt_root"]))
            if wr not in seen_roots:
                seen_roots.add(wr)
                out.append(info)
    out.sort(key=lambda d: str(d.get("wt_root") or ""))
    return out


def send_completion_notification(title: str, subtitle: str, mode: str = "bell") -> None:
    """Emit non-blocking terminal bell (`\\a`) and optional OS desktop notification on background completion."""
    if mode == "off":
        return
    try:
        if sys.stdout.isatty():
            os.write(sys.stdout.fileno(), b"\x07")
    except OSError:
        pass
    if mode != "desktop":
        return
    clean_t = re.sub(r"[\r\n\t]+", " ", title or "Session").strip()[:64]
    clean_sub = re.sub(r"[\r\n\t]+", " ", subtitle or "Ready for your input").strip()[:120]
    if sys.platform == "darwin" and os.path.isfile("/usr/bin/osascript"):
        script = "on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run"
        try:
            subprocess.Popen(
                ["/usr/bin/osascript", "-e", script, f"ags · {clean_t}", clean_sub],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            pass
    elif shutil.which("notify-send"):
        try:
            subprocess.Popen(
                ["notify-send", f"ags · {clean_t}", clean_sub],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            pass


def find_tmux() -> str | None:
    found = shutil.which("tmux")
    if found and os.access(found, os.X_OK):
        return found
    for candidate in ("/opt/homebrew/bin/tmux", "/usr/local/bin/tmux"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def preferred_backend() -> str:
    if IS_WINDOWS or (IS_WSL and os.environ.get("WT_SESSION")):
        if os.environ.get("WT_SESSION") or find_windows_terminal_wt():
            return "wt-tab"
        if IS_WINDOWS:
            return "win-console"
    term_prog = os.environ.get("TERM_PROGRAM", "")
    if term_prog == "iTerm.app":
        return "iterm-tab"
    if term_prog == "WezTerm":
        return "wezterm-tab"
    if term_prog == "ghostty":
        return "ghostty-tab"
    if os.environ.get("KITTY_PID"):
        return "kitty-tab"
    if os.environ.get("TMUX") and find_tmux():
        return "tmux-tab"
    return "term-tab"


def mux_session_name(conversation_id: str) -> str:
    return f"agy-{short_session_key(conversation_id)}"


def _safe_workspace(workspace: str | None) -> str:
    if workspace and os.path.isdir(workspace):
        return workspace
    if os.path.isdir(DEFAULT_WORKSPACE):
        return DEFAULT_WORKSPACE
    return os.path.expanduser("~")


def _pid_alive(pid: int) -> bool:
    return is_pid_alive(pid)


def is_conversation_flocked(conversation_id: str) -> bool:
    """Return True if an `agy` process currently holds an OS lock on presence/<cid>.lock."""
    if not conversation_id:
        return False
    lock_file = PRESENCE_DIR / f"{conversation_id}.lock"
    if not lock_file.exists():
        return False
    if fcntl is None:
        # Windows lock check via msvcrt non-blocking byte-range lock / exclusive share check
        try:
            import msvcrt

            fd_w = os.open(str(lock_file), os.O_RDWR)
            try:
                msvcrt.locking(fd_w, msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
                msvcrt.locking(fd_w, msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
                return False
            except OSError:
                return True
            finally:
                try:
                    os.close(fd_w)
                except OSError:
                    pass
        except PermissionError:
            return True
        except OSError:
            return False
    fd = -1
    try:
        fd = os.open(str(lock_file), os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        except BlockingIOError:
            return True
        except OSError as exc:
            return exc.errno in (errno.EACCES, errno.EAGAIN)
    except OSError:
        return False
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _socket_rpc(sock_path: str, payload: dict, timeout: float = 1.2) -> tuple[bool, str]:
    if not sock_path or not os.path.exists(sock_path):
        return False, "tab socket not found"
    try:
        s = connect_daemon_socket(sock_path, timeout=timeout)
    except OSError as exc:
        return False, str(exc)
    try:
        s.settimeout(timeout)
        s.sendall((json.dumps(payload) + "\n").encode("utf-8"))
        resp_raw = s.recv(4096).decode("utf-8", errors="replace").strip()
        if not resp_raw:
            return True, "sent"
        resp = json.loads(resp_raw)
        if resp.get("ok"):
            return True, "sent"
        return False, str(resp.get("error") or "socket rpc failed")
    except OSError as exc:
        return False, str(exc)
    except ValueError:
        return True, "sent"
    finally:
        try:
            s.close()
        except OSError:
            pass


_LIVE_CACHE_TS: float = 0.0
_LIVE_CACHE_MAP: dict[str, LiveMuxSession] = {}
_LAST_AGY_LOCK_MAP: dict[str, LiveMuxSession] = {}
_SUPERSEDED_WRAPPERS: dict[str, tuple[str, str]] = {}


def get_superseded_wrappers() -> dict[str, tuple[str, str]]:
    """Return `{wrapper_cid: (resumed_real_cid, wrapper_creation_title)}` for `+ NEW` wrappers superseded by `/resume`."""
    return dict(_SUPERSEDED_WRAPPERS)


def _terminate_pid_reliable(pid: int, grace_sec: float = 0.34) -> bool:
    """Terminate `pid` cleanly (`SIGHUP` + `SIGTERM`), escalating to `SIGKILL` if still alive after `grace_sec`."""
    if pid <= 1 or pid == os.getpid():
        return False
    if not _pid_alive(pid):
        return False
    if IS_WINDOWS:
        terminate_process_tree(pid)
        return True
    use_pg = False
    try:
        use_pg = hasattr(os, "getpgid") and os.getpgid(pid) == pid
    except OSError:
        use_pg = False
    for sig in (getattr(signal, "SIGHUP", signal.SIGTERM), signal.SIGTERM):
        try:
            if use_pg:
                os.killpg(pid, sig)
            else:
                os.kill(pid, sig)
        except OSError:
            try:
                os.kill(pid, sig)
            except OSError:
                pass
    deadline = time.monotonic() + max(0.08, grace_sec)
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.025)
    if hasattr(signal, "SIGKILL") and _pid_alive(pid):
        try:
            if use_pg:
                os.killpg(pid, signal.SIGKILL)
            else:
                os.kill(pid, signal.SIGKILL)
        except OSError:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        k_deadline = time.monotonic() + 0.16
        while time.monotonic() < k_deadline and _pid_alive(pid):
            time.sleep(0.02)
    return True


def _scan_ps_table() -> tuple[dict[int, str], dict[int, str], set[int]]:
    """Return `(pid_to_tty, pid_to_command, headless_orphan_pids)` for all running user processes in ~5ms."""
    pid_to_tty: dict[int, str] = {}
    pid_to_cmd: dict[int, str] = {}
    headless_orphan_pids: set[int] = set()
    if IS_WINDOWS:
        # On Windows, `ags_tabs/*.json` & `.claude/sessions/*.json` check Win32 `OpenProcess` directly in <10µs
        return pid_to_tty, pid_to_cmd, headless_orphan_pids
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
            if len(parts) >= 4 and parts[0].isdigit() and parts[1].isdigit():
                pid = int(parts[0])
                ppid = int(parts[1])
                stat_v = parts[2]
                tty_raw = parts[3]
                cmd_v = parts[4] if len(parts) > 4 else ""
                tty_norm = ""
                if tty_raw and tty_raw not in ("??", "?"):
                    tty_norm = tty_raw if tty_raw.startswith("/dev/") else f"/dev/{tty_raw}"
                    pid_to_tty[pid] = tty_norm
                    if re.search(r"(?:^|/|-)(?:zsh|bash|fish|sh|login|sshd|tmux)\b", cmd_v):
                        tty_has_live_host.add(tty_norm)
                pid_to_cmd[pid] = cmd_v
                rows_ps.append((pid, ppid, stat_v, tty_norm, cmd_v))
    except (OSError, subprocess.SubprocessError):
        return pid_to_tty, pid_to_cmd, headless_orphan_pids

    all_tty_pids = {r[0] for r in rows_ps if r[3]}
    for _pid, ppid, _st, tty_norm, _cmd in rows_ps:
        if tty_norm and ppid > 1 and ppid not in all_tty_pids:
            tty_has_live_host.add(tty_norm)

    agent_re = re.compile(r"(?:^|/|\s)(?:agy(?:\.[0-9a-zA-Z._-]+)?|claude|codex|pi)(?:\s|$)")
    for pid, ppid, stat_v, tty_norm, cmd_v in rows_ps:
        if (
            ppid == 1
            and stat_v.startswith("Ss")
            and (tty_norm.startswith("/dev/ttys") or tty_norm.startswith("/dev/pts/"))
            and tty_norm not in tty_has_live_host
            and "pty_daemon" not in cmd_v
            and "tab_host" not in cmd_v
            and agent_re.search(cmd_v)
        ):
            headless_orphan_pids.add(pid)
    return pid_to_tty, pid_to_cmd, headless_orphan_pids


def list_live_sessions(force: bool = False) -> dict[str, LiveMuxSession]:
    """Return map keyed by 8-char conversation prefix of ALL open Terminal windows/tabs & processes."""
    global _LIVE_CACHE_TS, _LIVE_CACHE_MAP
    now_m = time.monotonic()
    if not force and _LIVE_CACHE_MAP and (now_m - _LIVE_CACHE_TS) < 0.55:
        return dict(_LIVE_CACHE_MAP)

    live: dict[str, LiveMuxSession] = {}
    pid_to_tty, pid_to_cmd, headless_orphan_pids = _scan_ps_table()

    # 1. Check ags-managed Terminal tabs (`~/.gemini/antigravity-cli/ags_tabs/*.json`)
    global _SUPERSEDED_WRAPPERS
    superseded_now: dict[str, tuple[str, str]] = {}
    raw_tab_entries: list[tuple[str, dict, LiveMuxSession]] = []
    if TABS_DIR.is_dir():
        try:
            for entry in os.scandir(TABS_DIR):
                if not entry.name.endswith(".json"):
                    continue
                try:
                    file_stem = entry.name[:-5]
                    meta = json.loads(Path(entry.path).read_text(encoding="utf-8"))
                    pid = int(meta.get("pid") or 0)
                    child_pid = int(meta.get("child_pid") or 0)
                    key = str(meta.get("key") or file_stem)
                    cid = str(meta.get("cid") or "")
                    short_id = short_session_key(cid) if cid else (file_stem if len(file_stem) == 8 else key)
                    sock_p = str(meta.get("sock") or "")
                    if not sock_p or not os.path.exists(sock_p):
                        cand_s = TABS_DIR / f"{file_stem}.sock"
                        if cand_s.exists():
                            sock_p = str(cand_s)
                    if (pid and pid in pid_to_cmd) or (child_pid and child_pid in pid_to_cmd) or _pid_alive(pid) or _pid_alive(child_pid):
                        is_daemon = bool(meta.get("daemon"))
                        raw_tty_m = str(meta.get("tty") or "").strip()
                        is_detached = bool(meta.get("detached")) and is_valid_external_tty(raw_tty_m)
                        if is_daemon:
                            tty_val = raw_tty_m if is_detached else ""
                            b_kind = "pty"
                            is_att = is_detached
                        else:
                            tty_val = (
                                str(meta.get("tty") or "")
                                or pid_to_tty.get(child_pid, "")
                                or pid_to_tty.get(pid, "")
                            )
                            b_kind = "tab"
                            is_att = True
                        real_sock = os.path.realpath(sock_p) if (sock_p and os.path.exists(sock_p)) else ""
                        entry_live = LiveMuxSession(
                            mux_name=f"{b_kind}:{short_id}",
                            short_id=short_id,
                            backend=b_kind,
                            attached=is_att,
                            pid=child_pid or pid,
                            tty=tty_val,
                            sock_path=real_sock,
                            full_id=cid,
                            session_name=str(meta.get("title") or "").strip(),
                            waiting_decision=bool(meta.get("waiting_decision", False)),
                            decision_text=str(meta.get("decision_text") or "").strip(),
                            auto_approve=bool(meta.get("auto_approve", False)),
                        )
                        raw_tab_entries.append((file_stem, meta, entry_live))
                    else:
                        is_dead_old = (time.time() - float(meta.get("started_at") or 0.0)) > 5.0
                        if is_dead_old:
                            try:
                                os.unlink(entry.path)
                            except OSError:
                                pass
                            if sock_p and os.path.exists(sock_p):
                                try:
                                    os.unlink(sock_p)
                                except OSError:
                                    pass
                except (OSError, ValueError, TypeError):
                    continue
        except OSError:
            pass

    # Detect `+ NEW` wrapper sessions (`key == "new*"`) that were superseded when `/resume <real_cid>` ran inside
    # the same socket: `<real_short>.json` / `<real_short>.sock` points to the same underlying `new*.sock`!
    by_real_sock: dict[str, list[tuple[str, dict, LiveMuxSession]]] = {}
    for item_t in raw_tab_entries:
        sp_r = item_t[2].sock_path
        if sp_r:
            grp_key = sp_r
            if IS_WINDOWS:
                tcp_a = resolve_daemon_tcp_addr(sp_r)
                if tcp_a:
                    grp_key = f"tcp://{tcp_a}"
            by_real_sock.setdefault(grp_key, []).append(item_t)

    superseded_short_ids: set[str] = set()
    for sp_r, group in by_real_sock.items():
        if len(group) < 2:
            continue
        explicit_targets = [
            g
            for g in group
            if len(g[0]) == 8
            and g[2].full_id.startswith(g[0])
            and (
                (IS_WINDOWS and g[0] != str(g[1].get("key", "")))
                or (
                    os.path.islink(str(TABS_DIR / f"{g[0]}.sock"))
                    and not os.path.islink(str(TABS_DIR / f"{g[1].get('key', '')}.sock"))
                )
            )
        ]
        distinct_cids = {g[2].full_id for g in group if len(g[2].full_id) >= 32}
        if len(distinct_cids) >= 2 and explicit_targets:
            new_key_cids = {
                str(g[1].get("cid") or "")
                for g in group
                if g[0].startswith("new") and len(str(g[1].get("cid") or "")) >= 32
            }
            real_candidates = [g for g in explicit_targets if g[2].full_id not in new_key_cids]
            if real_candidates:
                chosen_real = real_candidates[0][2]
                chosen_real.session_name = ""
                for g_stem, g_meta, g_live in group:
                    w_cid = g_live.full_id
                    if w_cid and w_cid != chosen_real.full_id:
                        w_title = str(g_meta.get("title") or "").strip()
                        superseded_now[w_cid] = (chosen_real.full_id, w_title)
                        superseded_short_ids.add(w_cid[:8])

    _SUPERSEDED_WRAPPERS = superseded_now

    for file_stem, meta, entry_live in raw_tab_entries:
        short_id = entry_live.short_id
        key = str(meta.get("key") or file_stem)
        if short_id in superseded_short_ids:
            continue
        live[short_id] = entry_live
        if len(file_stem) == 8 and file_stem not in superseded_short_ids and file_stem not in live:
            live[file_stem] = entry_live
        if key and key != short_id and not key.startswith("new") and key not in live:
            live[key] = entry_live

    # Reap any unreachable headless `PPID=1` masterless-PTY orphans not tracked by `ags_tabs` so they never
    # masquerade as ghost external windows or hold `presence/<cid>.lock` when a conversation reopens!
    tracked_tab_pids: set[int] = set()
    for _fs, md_t, _el in raw_tab_entries:
        for pk in ("pid", "child_pid"):
            pv = int(md_t.get(pk) or 0)
            if pv > 1:
                tracked_tab_pids.add(pv)
    default_tabs_dir = Path(os.path.expanduser("~/.gemini/antigravity-cli/ags_tabs"))
    is_primary_tabs_dir = True
    try:
        is_primary_tabs_dir = os.path.realpath(str(TABS_DIR)) == os.path.realpath(str(default_tabs_dir))
    except OSError:
        is_primary_tabs_dir = True
    dead_orphan_pids = {p for p in headless_orphan_pids if p not in tracked_tab_pids}
    if dead_orphan_pids:
        for opid in list(dead_orphan_pids):
            pid_to_cmd.pop(opid, None)
            pid_to_tty.pop(opid, None)
            if is_primary_tabs_dir:
                _terminate_pid_reliable(opid, grace_sec=0.22)

    # 2. Fast `/proc` (Linux <1ms) or `lsof -c agy` (macOS ~22ms) scan -> maps EVERY open `agy` process
    #    to its exact active conversation_id AND its exact TTY!
    global _LAST_AGY_LOCK_MAP
    agy_pids_with_lock: set[int] = set()
    lsof_succeeded = False
    fresh_agy_locks: dict[str, LiveMuxSession] = {}
    if PRESENCE_DIR.is_dir():
        if sys.platform.startswith("linux") and os.path.isdir("/proc"):
            from .pty_daemon import _list_open_files_for_pid

            for pid_cand, cmd_cand in pid_to_cmd.items():
                if "agy" not in cmd_cand:
                    continue
                for p_str in _list_open_files_for_pid(pid_cand, include_pgrp=False):
                    if "/presence/" in p_str and p_str.endswith(".lock"):
                        cid = os.path.basename(p_str)[:-5]
                        if len(cid) >= 8 and cid[:8] not in superseded_short_ids:
                            agy_pids_with_lock.add(pid_cand)
                            short_id = cid[:8]
                            tty_val = pid_to_tty.get(pid_cand, "")
                            lm_agy = LiveMuxSession(
                                mux_name=f"agy:{short_id}",
                                short_id=short_id,
                                backend="agy",
                                attached=True,
                                pid=pid_cand,
                                tty=tty_val,
                                full_id=cid,
                            )
                            fresh_agy_locks[short_id] = lm_agy
                            existing = live.get(short_id)
                            if existing is None:
                                live[short_id] = lm_agy
                            elif existing.backend != "pty" and not existing.tty and tty_val:
                                existing.tty = tty_val
                                existing.full_id = existing.full_id or cid
                            elif existing.backend == "pty" and not existing.full_id:
                                existing.full_id = cid
            lsof_succeeded = bool(fresh_agy_locks)
        elif IS_WINDOWS:
            # Check Win32 lock state on `presence/*.lock` for externally-opened `agy` windows
            try:
                for l_ent in os.scandir(PRESENCE_DIR):
                    if not l_ent.name.endswith(".lock"):
                        continue
                    cid = l_ent.name[:-5]
                    short_id = cid[:8]
                    if len(cid) < 8 or short_id in superseded_short_ids or short_id in live:
                        continue
                    if is_conversation_flocked(cid):
                        lm_agy = LiveMuxSession(
                            mux_name=f"agy:{short_id}",
                            short_id=short_id,
                            backend="agy",
                            attached=True,
                            pid=0,
                            tty="",
                            full_id=cid,
                        )
                        fresh_agy_locks[short_id] = lm_agy
                        live[short_id] = lm_agy
                lsof_succeeded = bool(fresh_agy_locks)
            except OSError:
                pass
        else:
            lsof_bin = "/usr/sbin/lsof" if os.path.isfile("/usr/sbin/lsof") else (shutil.which("lsof") or "")
            if lsof_bin:
                try:
                    proc = subprocess.run(
                        [lsof_bin, "-n", "-P", "-F", "pn", "-c", "agy"],
                        capture_output=True,
                        text=True,
                        timeout=2.5,
                        check=False,
                    )
                    cur_pid = 0
                    for ln in (proc.stdout or "").splitlines():
                        if ln.startswith("p") and ln[1:].isdigit():
                            cur_pid = int(ln[1:])
                        elif ln.startswith("n") and "/presence/" in ln and ln.endswith(".lock") and cur_pid > 0:
                            if cur_pid in dead_orphan_pids:
                                continue
                            cid = os.path.basename(ln[1:].strip())[:-5]
                            if len(cid) >= 8 and cid[:8] not in superseded_short_ids:
                                agy_pids_with_lock.add(cur_pid)
                                short_id = cid[:8]
                                tty_val = pid_to_tty.get(cur_pid, "")
                                lm_agy = LiveMuxSession(
                                    mux_name=f"agy:{short_id}",
                                    short_id=short_id,
                                    backend="agy",
                                    attached=True,
                                    pid=cur_pid,
                                    tty=tty_val,
                                    full_id=cid,
                                )
                                fresh_agy_locks[short_id] = lm_agy
                                existing = live.get(short_id)
                                if existing is None:
                                    live[short_id] = lm_agy
                                elif existing.backend != "pty" and not existing.tty and tty_val:
                                    existing.tty = tty_val
                                    existing.full_id = existing.full_id or cid
                                elif existing.backend == "pty" and not existing.full_id:
                                    existing.full_id = cid
                    lsof_succeeded = proc.returncode == 0 and bool(fresh_agy_locks)
                except (OSError, subprocess.SubprocessError):
                    pass

    if lsof_succeeded and fresh_agy_locks:
        _LAST_AGY_LOCK_MAP = fresh_agy_locks
    elif not lsof_succeeded and _LAST_AGY_LOCK_MAP:
        # If `lsof` ever times out under heavy disk load, keep every cached `agy` session whose PID is still in `ps`!
        for short_id, prev_lm in _LAST_AGY_LOCK_MAP.items():
            if prev_lm.pid in pid_to_cmd and short_id not in live:
                agy_pids_with_lock.add(prev_lm.pid)
                live[short_id] = prev_lm

    # 2b. Fallback: check `agy --resume/-r/--conversation <cid>` in `ps` for any `agy` PID without an lsof lock
    for pid, cmd in pid_to_cmd.items():
        if pid in agy_pids_with_lock or "agy" not in cmd:
            continue
        m = re.search(r"\bagy\b.*?(?:--resume|-r|--conversation)\s+([0-9a-fA-F-]{8,36})", cmd)
        if m:
            cid_arg = m.group(1)
            short_id = cid_arg[:8]
            if short_id not in live:
                live[short_id] = LiveMuxSession(
                    mux_name=f"agy:{short_id}",
                    short_id=short_id,
                    backend="agy",
                    attached=True,
                    pid=pid,
                    tty=pid_to_tty.get(pid, ""),
                    full_id=cid_arg if len(cid_arg) > 8 else "",
                )

    # 3. Check ALL live Claude Code sessions (`~/.claude/sessions/<pid>.json`) + resolve their exact TTY & user name!
    if CLAUDE_SESSIONS_DIR.is_dir():
        try:
            for entry in os.scandir(CLAUDE_SESSIONS_DIR):
                if not entry.name.endswith(".json"):
                    continue
                try:
                    cmeta = json.loads(Path(entry.path).read_text(encoding="utf-8"))
                    cpid = int(cmeta.get("pid") or 0)
                    csid = str(cmeta.get("sessionId") or "")
                    if csid and ((cpid in pid_to_cmd) or _pid_alive(cpid)):
                        cshort = csid[:8]
                        tty_val = pid_to_tty.get(cpid, "")
                        raw_nm = str(cmeta.get("name") or "").strip()
                        nm_src = str(cmeta.get("nameSource") or "")
                        clean_nm = raw_nm if (raw_nm and nm_src != "derived") else ""
                        if cshort not in live:
                            live[cshort] = LiveMuxSession(
                                mux_name=f"claude:{cshort}",
                                short_id=cshort,
                                backend="claude",
                                attached=True,
                                pid=cpid,
                                tty=tty_val,
                                full_id=csid,
                                session_name=clean_nm,
                            )
                        else:
                            if live[cshort].backend != "pty" and not live[cshort].tty and tty_val:
                                live[cshort].tty = tty_val
                            if clean_nm and not live[cshort].session_name:
                                live[cshort].session_name = clean_nm
                except (OSError, ValueError, TypeError):
                    continue
        except OSError:
            pass

    # 3b. Detect externally-opened OpenAI Codex CLI (`codex`) processes (`ps` args + open `rollout-*.jsonl`)
    managed_pids = {lm.pid for lm in live.values() if lm.pid > 0}
    for pid, cmd in pid_to_cmd.items():
        if pid in managed_pids or "codex" not in cmd or "pty_daemon" in cmd or "tab_host" in cmd:
            continue
        if not re.search(r"(?:^|/|\s)codex(?:\s|$)", cmd):
            continue
        found_cx_cid = ""
        m_cx = re.search(r"\bcodex\b.*?\b(?:resume|fork)\b.*?([0-9a-fA-F]{8}-[0-9a-fA-F-]{27})", cmd)
        if m_cx:
            found_cx_cid = m_cx.group(1)
        else:
            from .pty_daemon import _list_open_files_for_pid

            for p_str in _list_open_files_for_pid(pid, include_pgrp=False):
                m_ro = _CODEX_ROLLOUT_RE.search(p_str)
                if m_ro:
                    found_cx_cid = m_ro.group(1)
                    break
        if found_cx_cid:
            cx_short = short_session_key(found_cx_cid)
            tty_val = pid_to_tty.get(pid, "")
            if cx_short not in live:
                live[cx_short] = LiveMuxSession(
                    mux_name=f"codex:{cx_short}",
                    short_id=cx_short,
                    backend="codex",
                    attached=True,
                    pid=pid,
                    tty=tty_val,
                    full_id=found_cx_cid,
                )
            elif live[cx_short].backend != "pty" and not live[cx_short].tty and tty_val:
                live[cx_short].tty = tty_val

    # 3c. Detect externally-opened Pi (`pi`) processes (`ps` args + open `~/.pi/agent/sessions/**/*.jsonl`)
    for pid, cmd in pid_to_cmd.items():
        if pid in managed_pids or "pty_daemon" in cmd or "tab_host" in cmd:
            continue
        if not re.search(r"(?:^|/|\s)pi(?:\s|$)|pi-coding-agent|coding-agent/dist/bundle/cli\.js", cmd):
            continue
        found_pi_cid = ""
        m_pi = re.search(r"\b(?:--session|--session-id|--fork)\s+([^\s]+)", cmd)
        if m_pi:
            arg_s = m_pi.group(1).strip("'\"")
            if arg_s.endswith(".jsonl") and os.path.isfile(arg_s):
                from .pty_daemon import _parse_pi_session_header_fast

                found_pi_cid, _ = _parse_pi_session_header_fast(Path(arg_s))
            elif len(arg_s) >= 8:
                found_pi_cid = arg_s
        if not found_pi_cid:
            from .pty_daemon import _list_open_files_for_pid, _parse_pi_session_header_fast

            for p_str in _list_open_files_for_pid(pid, include_pgrp=False):
                if p_str.endswith(".jsonl") and "sessions" in p_str:
                    sid_p, _ = _parse_pi_session_header_fast(Path(p_str))
                    if len(sid_p) >= 8:
                        found_pi_cid = sid_p
                        break
        if found_pi_cid:
            pi_short = short_session_key(found_pi_cid)
            tty_val = pid_to_tty.get(pid, "")
            if pi_short not in live:
                live[pi_short] = LiveMuxSession(
                    mux_name=f"pi:{pi_short}",
                    short_id=pi_short,
                    backend="pi",
                    attached=True,
                    pid=pid,
                    tty=tty_val,
                    full_id=found_pi_cid,
                )
            elif live[pi_short].backend != "pty" and not live[pi_short].tty and tty_val:
                live[pi_short].tty = tty_val

    # 4. Also detect any tmux `agy-*` sessions if user runs tmux
    tmux_bin = find_tmux()
    if tmux_bin:
        try:
            proc = subprocess.run(
                [tmux_bin, "list-sessions", "-F", "#{session_name}\t#{session_attached}"],
                capture_output=True,
                text=True,
                timeout=1.2,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                for line in proc.stdout.splitlines():
                    parts = line.strip().split("\t")
                    if not parts or not parts[0].startswith("agy-"):
                        continue
                    name = parts[0]
                    short_id = name[4:]
                    if short_id not in live:
                        live[short_id] = LiveMuxSession(
                            mux_name=name,
                            short_id=short_id,
                            backend="tmux",
                            attached=len(parts) > 1 and parts[1] not in ("0", ""),
                        )
        except (OSError, subprocess.SubprocessError):
            pass

    _LIVE_CACHE_TS = time.monotonic()
    _LIVE_CACHE_MAP = dict(live)
    return live


def _current_tty() -> str:
    if not hasattr(os, "ttyname"):
        return ""
    for fd in (0, 1, 2):
        try:
            if os.isatty(fd):
                return os.ttyname(fd)
        except OSError:
            continue
    return ""


def adjust_terminal_profile_font(delta: int = 0, exact_size: int = 0) -> tuple[bool, int, str]:
    """Persistently set the active Terminal.app profile's real font size so tab switches never reset zoom."""
    if sys.platform != "darwin":
        return False, 0, "macOS Terminal only"
    tty_p = _current_tty()
    script = """
    on run argv
        set targetTTY to item 1 of argv
        set dVal to (item 2 of argv) as integer
        set exactVal to (item 3 of argv) as integer
        tell application "Terminal"
            set targetTab to missing value
            if targetTTY is not "" then
                repeat with wi from 1 to (count of windows)
                    try
                        set w to window wi
                        repeat with t in tabs of w
                            if (tty of t) is targetTTY then
                                set targetTab to t
                                exit repeat
                            end if
                        end repeat
                    end try
                    if targetTab is not missing value then exit repeat
                end repeat
            end if
            if targetTab is missing value and (count of windows) > 0 then
                set targetTab to selected tab of front window
            end if
            if targetTab is missing value then return "err:0:no window"
            set prof to current settings of targetTab
            set curSize to font size of prof
            if exactVal > 0 then
                set newSize to exactVal
            else
                set newSize to curSize + dVal
            end if
            if newSize < 7 then set newSize to 7
            if newSize > 22 then set newSize to 22
            set font size of prof to newSize
            return "ok:" & newSize & ":" & (name of prof)
        end tell
    end run
    """
    try:
        proc = subprocess.run(
            ["/usr/bin/osascript", "-e", script, tty_p, str(delta), str(exact_size)],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        out = (proc.stdout or "").strip()
        if proc.returncode == 0 and out.startswith("ok:"):
            parts = out.split(":", 2)
            return True, int(parts[1]), parts[2] if len(parts) > 2 else "Profile"
        return False, 0, (proc.stderr or out or "osascript failed").strip()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return False, 0, str(exc)


def focus_existing_terminal_tab(tty_path: str, title_hint: str = "") -> bool:
    """Bring an already-open macOS Terminal.app (or iTerm2) window & tab matching `tty_path` to the front."""
    if sys.platform != "darwin" or not tty_path:
        return False
    term_prog = os.environ.get("TERM_PROGRAM", "")
    if term_prog == "iTerm.app":
        iterm_focus = """
        on run argv
            set targetTTY to item 1 of argv
            tell application "iTerm"
                repeat with w in windows
                    repeat with t in tabs of w
                        repeat with s in sessions of t
                            try
                                if (tty of s) is targetTTY then
                                    select t
                                    select s
                                    set index of w to 1
                                    activate
                                    return "focused"
                                end if
                            end try
                        end repeat
                    end repeat
                end repeat
            end tell
            return "not-found"
        end run
        """
        try:
            p = subprocess.run(["/usr/bin/osascript", "-e", iterm_focus, tty_path], capture_output=True, text=True, timeout=2.5, check=False)
            if p.returncode == 0 and "focused" in (p.stdout or ""):
                return True
        except (OSError, subprocess.SubprocessError):
            pass

    applescript = """
    on run argv
        set targetTTY to item 1 of argv
        tell application "Terminal"
            set wc to count of windows
            repeat with wi from 1 to wc
                try
                    set w to window wi
                    set tc to count of tabs of w
                    repeat with ti from 1 to tc
                        set t to tab ti of w
                        if (tty of t) is targetTTY then
                            try
                                if miniaturized of w then
                                    set miniaturized of w to false
                                end if
                            end try
                            set selected of t to true
                            set index of w to 1
                            activate
                            return "focused"
                        end if
                    end repeat
                end try
            end repeat
        end tell
        return "not-found"
    end run
    """
    try:
        proc = subprocess.run(
            ["/usr/bin/osascript", "-e", applescript, tty_path],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        return proc.returncode == 0 and "focused" in (proc.stdout or "")
    except (OSError, subprocess.SubprocessError):
        return False


def _write_tab_launcher_script(
    short_key: str,
    cid: str | None,
    title: str,
    workspace: str,
    initial_prompt: str | None = None,
    provider: str = "agy",
    extra_dirs: list[str] | None = None,
) -> Path:
    TABS_DIR.mkdir(parents=True, exist_ok=True)
    if not IS_WINDOWS:
        try:
            os.chmod(TABS_DIR, 0o700)
        except OSError:
            pass

    py_exe = sys.executable or shutil.which("python3") or shutil.which("python") or "python"
    bin_path = (
        find_claude()
        if provider == "claude"
        else (find_codex() if provider == "codex" else (find_pi() if provider == "pi" else find_agy()))
    )

    if IS_WINDOWS:
        script_path = TABS_DIR / f"launch_{short_key}.cmd"
        win_args = [
            py_exe,
            "-m",
            "ags_pkg.tab_host",
            "--provider",
            provider,
            "--agy-bin",
            bin_path,
            "--key",
            short_key,
            "--title",
            title or short_key,
            "--workspace",
            workspace,
        ]
        if cid:
            win_args.extend(["--cid", cid])
        for d in (extra_dirs or []):
            if d and os.path.isdir(d):
                win_args.extend(["--add-dir", d])
        if initial_prompt:
            win_args.extend(["--prompt", initial_prompt])
        cmd_line = subprocess.list2cmdline(win_args)
        script_body = (
            "@echo off\r\n"
            f'set "PYTHONPATH={AGS_ROOT_DIR};%PYTHONPATH%"\r\n'
            f'cd /d "{workspace}" 2>nul\r\n'
            "cls\r\n"
            f"{cmd_line}\r\n"
        )
        script_path.write_text(script_body, encoding="utf-8")
        return script_path

    script_path = TABS_DIR / f"launch_{short_key}.sh"
    shell_bin = _preferred_login_shell()

    cmd_parts = [
        shlex.quote(py_exe),
        "-m",
        "ags_pkg.tab_host",
        "--provider",
        shlex.quote(provider),
        "--agy-bin",
        shlex.quote(bin_path),
        "--key",
        shlex.quote(short_key),
        "--title",
        shlex.quote(title or short_key),
        "--workspace",
        shlex.quote(workspace),
    ]
    if cid:
        cmd_parts.extend(["--cid", shlex.quote(cid)])
    for d in (extra_dirs or []):
        if d and os.path.isdir(d):
            cmd_parts.extend(["--add-dir", shlex.quote(d)])
    if initial_prompt:
        cmd_parts.extend(["--prompt", shlex.quote(initial_prompt)])

    script_body = (
        f"#!{shell_bin}\n"
        f"export PYTHONPATH={shlex.quote(AGS_ROOT_DIR)}${{PYTHONPATH:+:$PYTHONPATH}}\n"
        f"cd {shlex.quote(workspace)} || exit 1\n"
        "clear\n"
        f"exec {' '.join(cmd_parts)}\n"
    )
    script_path.write_text(script_body, encoding="utf-8")
    os.chmod(script_path, 0o700)
    return script_path


def _write_pty_attach_script(
    short_key: str,
    sock_path: str,
    title: str,
    workspace: str,
    provider: str = "agy",
) -> Path:
    """Write a `.sh` / `.cmd` wrapper that attaches a detached Terminal window to a live `pty_daemon` socket."""
    TABS_DIR.mkdir(parents=True, exist_ok=True)
    py_bin = sys.executable or shutil.which("python3") or shutil.which("python") or "python"
    if IS_WINDOWS:
        script_path = TABS_DIR / f"attach_{short_key}.cmd"
        win_args = [
            py_bin,
            "-m",
            "ags_pkg.pty_daemon",
            "attach",
            "--sock",
            sock_path,
            "--title",
            title or short_key,
            "--provider",
            provider,
        ]
        cmd_line = subprocess.list2cmdline(win_args)
        script_body = (
            "@echo off\r\n"
            f'set "PYTHONPATH={AGS_ROOT_DIR};%PYTHONPATH%"\r\n'
            f'cd /d "{workspace}" 2>nul\r\n'
            "cls\r\n"
            f"{cmd_line}\r\n"
        )
        script_path.write_text(script_body, encoding="utf-8")
        return script_path

    script_path = TABS_DIR / f"attach_{short_key}.sh"
    shell_bin = _preferred_login_shell()
    cmd_parts = [
        shlex.quote(py_bin),
        "-m",
        "ags_pkg.pty_daemon",
        "attach",
        "--sock",
        shlex.quote(sock_path),
        "--title",
        shlex.quote(title or short_key),
        "--provider",
        shlex.quote(provider),
    ]
    script_body = (
        f"#!{shell_bin}\n"
        f"export PYTHONPATH={shlex.quote(AGS_ROOT_DIR)}${{PYTHONPATH:+:$PYTHONPATH}}\n"
        f"cd {shlex.quote(workspace)} 2>/dev/null || true\n"
        "clear\n"
        f"exec {' '.join(cmd_parts)}\n"
    )
    script_path.write_text(script_body, encoding="utf-8")
    os.chmod(script_path, 0o700)
    return script_path


def close_terminal_window_by_tty(target_tty: str) -> bool:
    """Close a dedicated single-tab macOS Terminal.app window matching `target_tty` (never ags's own TTY)."""
    if sys.platform != "darwin" or not target_tty or not target_tty.startswith("/dev/tty"):
        return False
    my_tty = _current_tty()
    if my_tty and target_tty == my_tty:
        return False
    close_script = """
    on run argv
        set targetTTY to item 1 of argv
        tell application "Terminal"
            repeat with wi from 1 to (count of windows)
                try
                    set w to window wi
                    if (count of tabs of w) is 1 then
                        if (tty of tab 1 of w) is targetTTY then
                            close w
                            return "closed"
                        end if
                    end if
                end try
            end repeat
        end tell
        return "kept"
    end run
    """
    try:
        proc = subprocess.run(
            ["/usr/bin/osascript", "-e", close_script, target_tty],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        return "closed" in (proc.stdout or "")
    except (OSError, subprocess.SubprocessError):
        return False


def open_in_terminal_window(
    conversation_id: str | None,
    title: str,
    workspace: str | None,
    initial_prompt: str | None = None,
    mux_override: str | None = None,
    focus: bool = True,
    provider: str = "agy",
    extra_dirs: list[str] | None = None,
    sock_override: str | None = None,
) -> tuple[bool, str, str]:
    """Pop out or focus an `agy` / `claude` session in a standalone Terminal WINDOW (Option+O)."""
    from .pty_daemon import spawn_pty_daemon

    ws = _safe_workspace(workspace)
    short_key = (
        mux_override[4:]
        if mux_override and mux_override.startswith("agy-")
        else (mux_override if mux_override else (short_session_key(conversation_id) if conversation_id else f"new{int(time.time() * 1000) % 1000000:06d}"))
    )
    clean_title = re.sub(r"[\r\n\t]+", " ", title or short_key).strip()[:44]

    live = list_live_sessions(force=True)
    attach_sock = sock_override or ""
    if not attach_sock and short_key in live:
        existing = live[short_key]
        if initial_prompt:
            if existing.sock_path:
                _socket_rpc(existing.sock_path, {"action": "send_prompt", "text": initial_prompt})
            else:
                copy_to_system_clipboard(initial_prompt)
        if existing.tty and focus_existing_terminal_tab(existing.tty, clean_title):
            return True, "focused-window", f"win:{short_key}"
        if existing.backend == "pty" and existing.sock_path:
            attach_sock = existing.sock_path
        elif existing.backend != "pty":
            return True, "already-open", f"{existing.backend}:{short_key}"

    # Host new/closed sessions inside `pty_daemon` so any popped-out window can dock back into `ags` anytime!
    if not attach_sock:
        ok_d, sock_or_err, short_key = spawn_pty_daemon(
            conversation_id=conversation_id,
            title=clean_title,
            workspace=ws,
            provider=provider,
            initial_prompt=initial_prompt or "",
            extra_dirs=extra_dirs,
            key_override=short_key if not conversation_id else "",
        )
        if ok_d and os.path.exists(sock_or_err):
            attach_sock = sock_or_err

    if attach_sock:
        script_path = _write_pty_attach_script(
            short_key=short_key,
            sock_path=attach_sock,
            title=clean_title,
            workspace=ws,
            provider=provider,
        )
    else:
        script_path = _write_tab_launcher_script(
            short_key=short_key,
            cid=conversation_id,
            title=clean_title,
            workspace=ws,
            initial_prompt=initial_prompt,
            provider=provider,
            extra_dirs=extra_dirs,
        )
    shell_bin = _preferred_login_shell()
    run_cmd = f"exec {shlex.quote(shell_bin)} {shlex.quote(str(script_path))}"
    term_prog = os.environ.get("TERM_PROGRAM", "")

    if term_prog == "WezTerm" and shutil.which("wezterm"):
        proc = subprocess.run(
            ["wezterm", "cli", "spawn", "--new-window", "--cwd", ws, "--", shell_bin, str(script_path)],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        if proc.returncode == 0:
            return True, "wezterm-window", f"win:{short_key}"

    if os.environ.get("KITTY_PID") and shutil.which("kitty"):
        proc = subprocess.run(
            ["kitty", "@", "launch", "--type=os-window", "--title", f"✻ {clean_title}", "--cwd", ws, shell_bin, str(script_path)],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        if proc.returncode == 0:
            return True, "kitty-window", f"win:{short_key}"

    if sys.platform == "darwin" and term_prog == "iTerm.app":
        iterm_win = """
        on run argv
            set runCmd to item 1 of argv
            tell application "iTerm"
                create window with default profile command runCmd
                activate
            end tell
        end run
        """
        proc = subprocess.run(
            ["/usr/bin/osascript", "-e", iterm_win, f"/bin/zsh {shlex.quote(str(script_path))}"],
            capture_output=True,
            text=True,
            timeout=4.0,
            check=False,
        )
        if proc.returncode == 0:
            return True, "iterm-window", f"win:{short_key}"

    if sys.platform == "darwin":
        # Inherit the `ags` tab's profile & bounds so new windows match Pro/font size instead of default Silver Aerogel
        src_tty = _current_tty()
        apple_win = """
        on run argv
            set runCmd to item 1 of argv
            set winTitle to item 2 of argv
            set shouldFocus to (item 3 of argv) is "1"
            set srcTTY to item 4 of argv
            tell application "Terminal"
                set srcSettings to missing value
                set srcBounds to missing value
                if srcTTY is not "" then
                    repeat with wi from 1 to (count of windows)
                        try
                            set w to window wi
                            repeat with t in tabs of w
                                if (tty of t) is srcTTY then
                                    set srcSettings to current settings of t
                                    set srcBounds to bounds of w
                                    exit repeat
                                end if
                            end repeat
                        end try
                        if srcSettings is not missing value then exit repeat
                    end repeat
                end if
                set newTab to do script runCmd
                try
                    if srcSettings is not missing value then
                        set current settings of newTab to srcSettings
                    end if
                end try
                try
                    if srcBounds is not missing value then
                        set bounds of front window to srcBounds
                    end if
                end try
                try
                    set custom title of newTab to winTitle
                    set title displays custom title of newTab to true
                end try
                if shouldFocus then
                    activate
                end if
            end tell
            return "ok"
        end run
        """
        try:
            proc = subprocess.run(
                [
                    "/usr/bin/osascript",
                    "-e",
                    apple_win,
                    run_cmd,
                    f"✻ {clean_title}",
                    "1" if focus else "0",
                    src_tty,
                ],
                capture_output=True,
                text=True,
                timeout=5.0,
                check=False,
            )
            if proc.returncode == 0:
                return True, "term-window", f"win:{short_key}"
            err = (proc.stderr or proc.stdout or "osascript new window failed").strip()
        except (OSError, subprocess.SubprocessError) as exc:
            err = str(exc)

        cmd_file = TABS_DIR / f"win_{short_key}.command"
        try:
            cmd_file.write_text(script_path.read_text(encoding="utf-8"), encoding="utf-8")
            os.chmod(cmd_file, 0o700)
            proc2 = subprocess.run(
                ["/usr/bin/open", "-a", "Terminal", str(cmd_file)],
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
            if proc2.returncode == 0:
                return True, "term-window", f"win:{short_key}"
        except OSError:
            pass
        return False, err, f"win:{short_key}"

    # Native Windows standalone window (`wt.exe -w new` or `cmd.exe /c start`)
    if IS_WINDOWS:
        wt_bin = find_windows_terminal_wt()
        if wt_bin:
            try:
                subprocess.Popen(
                    [wt_bin, "-w", "new", "--title", f"✻ {clean_title}", "-d", ws, "cmd.exe", "/c", str(script_path)],
                    cwd=ws,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    **_popen_detached_kwargs(),
                )
                return True, "wt-window", f"win:{short_key}"
            except OSError:
                pass
        try:
            subprocess.Popen(
                ["cmd.exe", "/c", "start", f"✻ {clean_title}", "/D", ws, "cmd.exe", "/c", str(script_path)],
                cwd=ws,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                **_popen_detached_kwargs(),
            )
            return True, "win-window", f"win:{short_key}"
        except OSError as exc:
            return False, str(exc), f"win:{short_key}"

    # WSL2 inside Windows Terminal (`wt.exe -w new wsl.exe ...`)
    if IS_WSL:
        wt_bin = find_windows_terminal_wt()
        if wt_bin:
            distro = os.environ.get("WSL_DISTRO_NAME", "").strip()
            d_args = ["-d", distro] if distro else []
            try:
                subprocess.Popen(
                    [wt_bin, "-w", "new", "--title", f"✻ {clean_title}", "wsl.exe", *d_args, "--cd", ws, "--", shell_bin, str(script_path)],
                    cwd=ws,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    **_popen_detached_kwargs(),
                )
                return True, "wt-wsl-window", f"win:{short_key}"
            except OSError:
                pass

    # Cross-platform Linux standalone terminal window launchers
    if sys.platform != "darwin":
        linux_launchers: list[tuple[str, list[str]]] = [
            ("ghostty", ["ghostty", "--working-directory=" + ws, "-e", shell_bin, str(script_path)]),
            ("alacritty", ["alacritty", "--working-directory", ws, "-T", f"✻ {clean_title}", "-e", shell_bin, str(script_path)]),
            ("kitty", ["kitty", "--directory", ws, "--title", f"✻ {clean_title}", shell_bin, str(script_path)]),
            ("wezterm", ["wezterm", "start", "--cwd", ws, "--", shell_bin, str(script_path)]),
            ("gnome-terminal", ["gnome-terminal", "--working-directory=" + ws, "--title", f"✻ {clean_title}", "--", shell_bin, str(script_path)]),
            ("konsole", ["konsole", "--workdir", ws, "-e", shell_bin, str(script_path)]),
            ("xfce4-terminal", ["xfce4-terminal", "--working-directory=" + ws, "--title", f"✻ {clean_title}", "-x", shell_bin, str(script_path)]),
            ("foot", ["foot", "--working-directory=" + ws, "--title", f"✻ {clean_title}", shell_bin, str(script_path)]),
            ("x-terminal-emulator", ["x-terminal-emulator", "-e", shell_bin, str(script_path)]),
            ("xterm", ["xterm", "-T", f"✻ {clean_title}", "-e", shell_bin, str(script_path)]),
        ]
        for bin_name, argv in linux_launchers:
            if shutil.which(bin_name):
                try:
                    subprocess.Popen(
                        argv,
                        cwd=ws,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        **_popen_detached_kwargs(),
                    )
                    return True, f"{bin_name}-window", f"win:{short_key}"
                except OSError:
                    continue

    return open_in_terminal_tab(
        conversation_id=conversation_id,
        title=title,
        workspace=workspace,
        initial_prompt=initial_prompt,
        mux_override=mux_override,
        focus=focus,
        provider=provider,
    )


def run_quick_shell(workspace: str | None, shell_cmd: str, timeout: float = 12.0) -> tuple[int, str]:
    """Execute a local `!cmd` shell command inside the session's workspace for Center Stage."""
    ws = _safe_workspace(workspace)
    if IS_WINDOWS:
        ps_bin = shutil.which("pwsh") or shutil.which("powershell.exe")
        argv = [ps_bin, "-NoProfile", "-NonInteractive", "-Command", shell_cmd] if ps_bin else ["cmd.exe", "/d", "/s", "/c", shell_cmd]
    else:
        shell_bin = _preferred_login_shell()
        argv = [shell_bin, "-lc", shell_cmd]
    try:
        proc = subprocess.run(
            argv,
            cwd=ws,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        out = ((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).strip()
        out = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", out)
        return proc.returncode, out[:1800] if out else "(exit 0, no output)"
    except subprocess.TimeoutExpired:
        return 124, f"(command timed out after {int(timeout)}s — open full window with ⌥O for long tasks)"
    except OSError as exc:
        return 1, str(exc)


def open_in_terminal_tab(
    conversation_id: str | None,
    title: str,
    workspace: str | None,
    initial_prompt: str | None = None,
    mux_override: str | None = None,
    focus: bool = True,
    provider: str = "agy",
    extra_dirs: list[str] | None = None,
) -> tuple[bool, str, str]:
    """Open (or focus) an `agy` or `claude` session in a NEW native Terminal tab while keeping `ags` running."""
    ws = _safe_workspace(workspace)
    short_key = (
        mux_override[4:]
        if mux_override and mux_override.startswith("agy-")
        else (short_session_key(conversation_id) if conversation_id else f"new-{int(time.time() * 1000) % 1000000}")
    )
    clean_title = re.sub(r"[\r\n\t]+", " ", title or short_key).strip()[:44]

    # 1. If already open in ANY live window/tab, bring it straight to the front!
    live = list_live_sessions(force=True)
    if conversation_id and short_key in live:
        existing = live[short_key]
        if initial_prompt:
            if existing.sock_path:
                _socket_rpc(existing.sock_path, {"action": "send_prompt", "text": initial_prompt})
            else:
                copy_to_system_clipboard(initial_prompt)
        if existing.tty and focus_existing_terminal_tab(existing.tty, clean_title):
            return True, "focused-window", f"tab:{short_key}"
        return True, "already-open", f"{existing.backend}:{short_key}"

    script_path = _write_tab_launcher_script(
        short_key=short_key,
        cid=conversation_id,
        title=clean_title,
        workspace=ws,
        initial_prompt=initial_prompt,
        provider=provider,
        extra_dirs=extra_dirs,
    )
    shell_bin = _preferred_login_shell()
    run_cmd = f"exec {shlex.quote(shell_bin)} {shlex.quote(str(script_path))}"

    # 2. If running inside tmux, open a sibling tmux window (tab) cleanly
    tmux_bin = find_tmux()
    if os.environ.get("TMUX") and tmux_bin:
        win_flag = ["-n", f"✻ {clean_title[:24]}"]
        if not focus:
            win_flag.insert(0, "-d")
        proc = subprocess.run(
            [tmux_bin, "new-window", *win_flag, "-c", ws, str(script_path)],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        if proc.returncode == 0:
            return True, "tmux-tab", f"tab:{short_key}"

    term_prog = os.environ.get("TERM_PROGRAM", "")

    # 3. WezTerm native tab
    if term_prog == "WezTerm" and shutil.which("wezterm"):
        proc = subprocess.run(
            ["wezterm", "cli", "spawn", "--cwd", ws, "--", shell_bin, str(script_path)],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        if proc.returncode == 0:
            return True, "wezterm-tab", f"tab:{short_key}"

    # 4. Kitty native tab
    if os.environ.get("KITTY_PID") and shutil.which("kitty"):
        proc = subprocess.run(
            ["kitty", "@", "launch", "--type=tab", "--tab-title", f"✻ {clean_title}", "--cwd", ws, shell_bin, str(script_path)],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        if proc.returncode == 0:
            return True, "kitty-tab", f"tab:{short_key}"

    # 5. iTerm2 native tab via AppleScript
    if sys.platform == "darwin" and term_prog == "iTerm.app":
        iterm_script = """
        on run argv
            set runCmd to item 1 of argv
            tell application "iTerm"
                if (count of windows) = 0 then
                    create window with default profile command runCmd
                else
                    tell current window
                        create tab with default profile command runCmd
                    end tell
                end if
                activate
            end tell
        end run
        """
        proc = subprocess.run(
            ["/usr/bin/osascript", "-e", iterm_script, f"/bin/zsh {shlex.quote(str(script_path))}"],
            capture_output=True,
            text=True,
            timeout=4.0,
            check=False,
        )
        if proc.returncode == 0:
            return True, "iterm-tab", f"tab:{short_key}"

    # 6. macOS Terminal.app (Apple_Terminal — user's primary terminal!)
    if sys.platform == "darwin":
        src_tty = _current_tty()
        apple_script = """
        on run argv
            set runCmd to item 1 of argv
            set tabTitle to item 2 of argv
            set shouldFocus to (item 3 of argv) is "1"
            set srcTTY to item 4 of argv
            tell application "Terminal"
                set srcSettings to missing value
                if srcTTY is not "" then
                    repeat with wi from 1 to (count of windows)
                        try
                            set w to window wi
                            repeat with t in tabs of w
                                if (tty of t) is srcTTY then
                                    set srcSettings to current settings of t
                                    exit repeat
                                end if
                            end repeat
                        end try
                        if srcSettings is not missing value then exit repeat
                    end repeat
                end if
                if srcSettings is missing value and (count of windows) > 0 then
                    try
                        set srcSettings to current settings of selected tab of front window
                    end try
                end if
                if shouldFocus then
                    activate
                end if
                set newTab to missing value
                if (count of windows) > 0 then
                    try
                        if not frontmost then
                            activate
                            delay 0.08
                        end if
                        tell application "System Events"
                            tell process "Terminal"
                                keystroke "t" using command down
                            end tell
                        end tell
                        delay 0.16
                        set newTab to selected tab of front window
                        if srcSettings is not missing value then
                            set current settings of newTab to srcSettings
                        end if
                        do script runCmd in newTab
                    on error
                        set newTab to missing value
                    end try
                end if
                if newTab is missing value then
                    set newTab to do script runCmd
                    try
                        if srcSettings is not missing value then
                            set current settings of newTab to srcSettings
                        end if
                    end try
                end if
                try
                    set custom title of newTab to tabTitle
                    set title displays custom title of newTab to true
                end try
            end tell
            return "ok"
        end run
        """
        try:
            proc = subprocess.run(
                [
                    "/usr/bin/osascript",
                    "-e",
                    apple_script,
                    run_cmd,
                    f"✻ {clean_title}",
                    "1" if focus else "0",
                    src_tty,
                ],
                capture_output=True,
                text=True,
                timeout=5.0,
                check=False,
            )
            if proc.returncode == 0:
                return True, "term-tab", f"tab:{short_key}"
            err = (proc.stderr or proc.stdout or "osascript Terminal launch failed").strip()
        except (OSError, subprocess.SubprocessError) as exc:
            err = str(exc)

        # Fallback: macOS `open -a Terminal <script.command>` (never requires Accessibility permissions)
        cmd_file = TABS_DIR / f"open_{short_key}.command"
        try:
            cmd_file.write_text(script_path.read_text(encoding="utf-8"), encoding="utf-8")
            os.chmod(cmd_file, 0o700)
            proc2 = subprocess.run(
                ["/usr/bin/open", "-a", "Terminal", str(cmd_file)],
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
            if proc2.returncode == 0:
                return True, "term-window", f"tab:{short_key}"
        except OSError:
            pass
        return False, err, f"tab:{short_key}"

    # Native Windows Terminal tab (`wt.exe -w 0 new-tab`) or standalone console fallback
    if IS_WINDOWS:
        wt_bin = find_windows_terminal_wt()
        if wt_bin:
            try:
                subprocess.Popen(
                    [wt_bin, "-w", "0", "new-tab", "--title", f"✻ {clean_title}", "-d", ws, "cmd.exe", "/c", str(script_path)],
                    cwd=ws,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    **_popen_detached_kwargs(),
                )
                return True, "wt-tab", f"tab:{short_key}"
            except OSError:
                pass
        try:
            subprocess.Popen(
                ["cmd.exe", "/c", "start", f"✻ {clean_title}", "/D", ws, "cmd.exe", "/c", str(script_path)],
                cwd=ws,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                **_popen_detached_kwargs(),
            )
            return True, "win-window", f"tab:{short_key}"
        except OSError as exc:
            return False, str(exc), f"tab:{short_key}"

    # WSL2 inside Windows Terminal (`wt.exe -w 0 new-tab wsl.exe ...`)
    if IS_WSL:
        wt_bin = find_windows_terminal_wt()
        if wt_bin:
            distro = os.environ.get("WSL_DISTRO_NAME", "").strip()
            d_args = ["-d", distro] if distro else []
            try:
                subprocess.Popen(
                    [wt_bin, "-w", "0", "new-tab", "--title", f"✻ {clean_title}", "wsl.exe", *d_args, "--cd", ws, "--", shell_bin, str(script_path)],
                    cwd=ws,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    **_popen_detached_kwargs(),
                )
                return True, "wt-wsl-tab", f"tab:{short_key}"
            except OSError:
                pass

    # Linux tab / window fallbacks (`gnome-terminal --tab`, `xfce4-terminal --tab`, `konsole --new-tab`, or standalone window)
    if shutil.which("gnome-terminal"):
        proc = subprocess.run(
            ["gnome-terminal", "--tab", "--working-directory=" + ws, "--title", f"✻ {clean_title}", "--", shell_bin, str(script_path)],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        if proc.returncode == 0:
            return True, "gnome-tab", f"tab:{short_key}"
    if shutil.which("xfce4-terminal"):
        proc = subprocess.run(
            ["xfce4-terminal", "--tab", "--working-directory=" + ws, "--title", f"✻ {clean_title}", "-x", shell_bin, str(script_path)],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        if proc.returncode == 0:
            return True, "xfce-tab", f"tab:{short_key}"
    for bin_name, argv in (
        ("alacritty", ["alacritty", "--working-directory", ws, "-T", f"✻ {clean_title}", "-e", shell_bin, str(script_path)]),
        ("ghostty", ["ghostty", "--working-directory=" + ws, "-e", shell_bin, str(script_path)]),
        ("kitty", ["kitty", "--directory", ws, "--title", f"✻ {clean_title}", shell_bin, str(script_path)]),
        ("wezterm", ["wezterm", "start", "--cwd", ws, "--", shell_bin, str(script_path)]),
        ("konsole", ["konsole", "--new-tab", "--workdir", ws, "-e", shell_bin, str(script_path)]),
        ("x-terminal-emulator", ["x-terminal-emulator", "-e", shell_bin, str(script_path)]),
    ):
        if shutil.which(bin_name):
            try:
                subprocess.Popen(
                    argv,
                    cwd=ws,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    **_popen_detached_kwargs(),
                )
                return True, f"{bin_name}-tab", f"tab:{short_key}"
            except OSError:
                continue

    return False, "No supported terminal tab launcher available", f"tab:{short_key}"


# Backwards-compatible aliases used by CLI subcommands
def spawn_detached(
    conversation_id: str | None,
    title: str,
    workspace: str | None,
    mux_override: str | None = None,
) -> tuple[bool, str, str]:
    return open_in_terminal_tab(
        conversation_id=conversation_id,
        title=title,
        workspace=workspace,
        mux_override=mux_override,
        focus=False,
    )


def attach_interactive(
    conversation_id: str | None,
    title: str,
    workspace: str | None,
    mux_override: str | None = None,
) -> tuple[bool, str]:
    ok, info, label = open_in_terminal_tab(
        conversation_id=conversation_id,
        title=title,
        workspace=workspace,
        mux_override=mux_override,
        focus=True,
    )
    return ok, f"{info}:{label}" if ok else info


def extract_dropped_paths(pasted: str, workspace: str | None = None) -> tuple[list[str], str]:
    """Detect file/folder paths dragged from Finder into Terminal paste text.

    Returns (detected_existing_paths, remaining_non_path_text).
    """
    s = pasted.strip()
    if not s:
        return [], ""

    # Quick check: does the paste look like one or more paths?
    if not ("/" in s or s.startswith("~") or (IS_WINDOWS and ("\\" in s or (len(s) >= 3 and s[1] == ":")))):
        return [], pasted

    ws = _safe_workspace(workspace)
    found_paths: list[str] = []
    # First check if the whole trimmed string is a single unquoted path
    whole = os.path.expanduser(s.strip("'\""))
    if os.path.exists(whole) and os.path.isabs(whole):
        return [os.path.abspath(whole)], ""

    try:
        tokens = [t.strip("'\"") for t in shlex.split(s, posix=(not IS_WINDOWS))] if IS_WINDOWS else shlex.split(s)
    except ValueError:
        tokens = [s.strip("'\"")]

    rem_tokens: list[str] = []
    for tok in tokens:
        cand = os.path.expanduser(tok)
        if not os.path.isabs(cand) and (tok.startswith(("./", ".\\")) or "/" in tok or (IS_WINDOWS and "\\" in tok)):
            cand_rel = os.path.abspath(os.path.join(ws, cand))
            if os.path.exists(cand_rel):
                found_paths.append(cand_rel)
                continue
        if os.path.isabs(cand) and os.path.exists(cand):
            found_paths.append(os.path.abspath(cand))
        else:
            rem_tokens.append(tok)

    if not found_paths:
        return [], pasted
    return found_paths, " ".join(rem_tokens).strip()


def format_prompt_with_attachments(
    prompt_text: str, attachments: list[str], workspace: str | None
) -> tuple[str, list[str]]:
    """Build combined prompt with `@/abs/path` manifest + list of external `--add-dir` dirs."""
    clean_atts = [os.path.abspath(os.path.expanduser(p)) for p in attachments if p and os.path.exists(os.path.expanduser(p))]
    if not clean_atts:
        return prompt_text.strip(), []

    ws_abs = os.path.normcase(os.path.abspath(_safe_workspace(workspace))).rstrip("/\\") + os.sep
    extra_dirs: list[str] = []
    att_lines: list[str] = []
    for ap in clean_atts:
        parent_d = ap if os.path.isdir(ap) else os.path.dirname(ap)
        if parent_d and not (os.path.normcase(parent_d).rstrip("/\\") + os.sep).startswith(ws_abs):
            if parent_d not in extra_dirs:
                extra_dirs.append(parent_d)
        att_lines.append(f"- @{ap}")

    body = prompt_text.strip() or "Please read and analyze the attached file(s)."
    manifest = (
        "Attached files/documents in focus (read these exact paths using your file/PDF/image reader tool):\n"
        + "\n".join(att_lines)
        + "\n\n"
        + body
    )
    return manifest, extra_dirs


def search_attachable_files(query: str, workspace: str | None, limit: int = 9) -> list[tuple[str, str, str]]:
    """Fast local search across workspace + ~/Downloads + ~/Desktop for file attachment picker.

    Returns list of (abs_path, type_badge, human_size).
    """
    ws = _safe_workspace(workspace)
    q_raw = query.strip()
    if q_raw.startswith("@"):
        q_raw = q_raw[1:].strip()

    # If user typed an explicit path prefix like ~/Downloads/foo or /Users/...
    expanded = os.path.expanduser(q_raw)
    roots: list[str] = []
    name_filter = q_raw.lower()
    if q_raw.startswith(("/", "~", "./", "../", ".\\", "..\\")) or (len(q_raw) >= 2 and q_raw[1] == ":"):
        if os.path.isdir(expanded):
            roots = [expanded]
            name_filter = ""
        else:
            pdir = os.path.dirname(expanded)
            if os.path.isdir(pdir):
                roots = [pdir]
                name_filter = os.path.basename(expanded).lower()

    if not roots:
        home = os.path.expanduser("~")
        for r in (ws, os.path.join(home, "Downloads"), os.path.join(home, "Desktop"), os.path.join(home, "Documents")):
            if r and os.path.isdir(r) and r not in roots:
                roots.append(r)

    candidates: list[tuple[float, str, int, bool]] = []
    seen: set[str] = set()
    skip_dirs = {".git", "node_modules", "__pycache__", ".venv", "venv", ".next", "dist", "build"}

    for root_idx, rdir in enumerate(roots):
        try:
            with os.scandir(rdir) as it:
                for entry in it:
                    if entry.name.startswith("."):
                        continue
                    ap = os.path.abspath(entry.path)
                    if ap in seen:
                        continue
                    is_d = entry.is_dir(follow_symlinks=False)
                    if is_d and entry.name in skip_dirs:
                        continue
                    if name_filter and name_filter not in entry.name.lower():
                        # Check 1 level deeper inside workspace subdirectories when filtering
                        if is_d and root_idx == 0:
                            try:
                                for sub_e in os.scandir(ap):
                                    if sub_e.name.startswith("."):
                                        continue
                                    rel_match = f"{entry.name}/{sub_e.name}".lower()
                                    if name_filter in rel_match:
                                        sap = os.path.abspath(sub_e.path)
                                        if sap not in seen:
                                            seen.add(sap)
                                            sst = sub_e.stat()
                                            candidates.append((sst.st_mtime + 1e8, sap, sst.st_size, sub_e.is_dir(follow_symlinks=False)))
                            except OSError:
                                pass
                        continue
                    seen.add(ap)
                    st = entry.stat()
                    boost = 1e8 if root_idx == 0 else 0.0
                    candidates.append((st.st_mtime + boost, ap, st.st_size, is_d))
        except OSError:
            continue

    candidates.sort(key=lambda x: x[0], reverse=True)
    results: list[tuple[str, str, str]] = []
    for _, ap, sz, is_d in candidates[:limit]:
        if is_d:
            badge = "DIR"
            sz_str = "folder"
        else:
            ext = os.path.splitext(ap)[1].lower()
            if ext == ".pdf":
                badge = "PDF"
            elif ext in (".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".heic"):
                badge = "IMG"
            elif ext in (".csv", ".tsv", ".xlsx", ".parquet", ".json", ".jsonl"):
                badge = "DATA"
            elif ext in (".md", ".txt", ".docx", ".html", ".rtf"):
                badge = "DOC"
            else:
                badge = "FILE"
            if sz >= 1024 * 1024:
                sz_str = f"{sz / (1024 * 1024):.1f}MB"
            elif sz >= 1024:
                sz_str = f"{sz // 1024}KB"
            else:
                sz_str = f"{sz}B"
        results.append((ap, badge, sz_str))
    return results


def pick_files_via_finder() -> list[str]:
    """Open native macOS Finder, Windows File Explorer, or Linux zenity/kdialog multi-file chooser dialog."""
    if IS_WINDOWS:
        ps_bin = shutil.which("powershell.exe") or shutil.which("pwsh")
        if not ps_bin:
            return []
        ps_script = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$dlg = New-Object System.Windows.Forms.OpenFileDialog; "
            "$dlg.Title = 'Attach documents, PDFs, or images to session'; "
            "$dlg.Multiselect = $true; "
            "if ($dlg.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { "
            "$dlg.FileNames | ForEach-Object { Write-Output $_ } }"
        )
        try:
            proc_w = subprocess.run(
                [ps_bin, "-NoProfile", "-STA", "-Command", ps_script],
                capture_output=True,
                text=True,
                timeout=120.0,
                check=False,
            )
            if proc_w.returncode == 0 and proc_w.stdout:
                return [
                    ln.strip()
                    for ln in proc_w.stdout.splitlines()
                    if ln.strip() and os.path.exists(ln.strip())
                ]
        except (OSError, subprocess.SubprocessError):
            pass
        return []
    if sys.platform != "darwin":
        for cmd in (
            ["zenity", "--file-selection", "--multiple", "--separator=\n", "--title=Attach files to session"],
            ["kdialog", "--multiple", "--separate-output", "--getopenfilename", os.path.expanduser("~")],
        ):
            if shutil.which(cmd[0]):
                try:
                    proc_l = subprocess.run(cmd, capture_output=True, text=True, timeout=120.0, check=False)
                    if proc_l.returncode == 0 and proc_l.stdout:
                        return [
                            ln.strip()
                            for ln in proc_l.stdout.splitlines()
                            if ln.strip() and os.path.exists(ln.strip())
                        ]
                except (OSError, subprocess.SubprocessError):
                    pass
        return []
    script = """
    try
        set picked to choose file with prompt "Attach documents, PDFs, or images to session:" with multiple selections allowed
        set outList to ""
        repeat with f in picked
            set outList to outList & (POSIX path of f) & linefeed
        end repeat
        return outList
    on error
        return ""
    end try
    """
    try:
        proc = subprocess.run(
            ["/usr/bin/osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=120.0,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout:
            return []
        return [
            ln.strip()
            for ln in proc.stdout.splitlines()
            if ln.strip() and os.path.exists(ln.strip())
        ]
    except (OSError, subprocess.SubprocessError):
        return []


def dispatch_prompt_or_answer(
    bg_manager: BackgroundPromptManager,
    conversation_id: str,
    title: str,
    workspace: str | None,
    text: str,
    open_in_tab: bool = False,
    option_index: int | None = None,
    is_tool_question: bool = False,
    provider: str = "agy",
    attachments: list[str] | None = None,
) -> tuple[bool, str]:
    """Send a new prompt or answer (with optional attached files/docs) to an `agy` or `claude` session."""
    raw_clean = text.strip()
    atts = attachments or []
    if not raw_clean and not atts and option_index is None:
        return False, "Prompt is empty"

    clean, extra_dirs = format_prompt_with_attachments(raw_clean, atts, workspace)

    if open_in_tab:
        ok, info, _ = open_in_terminal_tab(
            conversation_id=conversation_id,
            title=title,
            workspace=workspace,
            initial_prompt=clean,
            focus=True,
            provider=provider,
            extra_dirs=extra_dirs,
        )
        if ok:
            return True, f"Opened tab & sent prompt ({info})"
        return False, info

    live = list_live_sessions()
    short_id = short_session_key(conversation_id)
    live_sess = live.get(short_id)

    # Case 1: Live ags-hosted Terminal window/tab with Unix socket bridge!
    if live_sess and live_sess.sock_path:
        if is_tool_question and option_index is not None and option_index >= 0 and not raw_clean and not atts:
            keys = ("\x1b[B" * option_index) + "\r"
            ok, msg = _socket_rpc(live_sess.sock_path, {"action": "send_keys", "keys": keys})
        else:
            ok, msg = _socket_rpc(live_sess.sock_path, {"action": "send_prompt", "text": clean})
        if ok:
            return True, f"Sent live to open {provider} window/tab ({live_sess.mux_name})"
        return False, f"Live tab socket error: {msg}"

    # Case 2: Live tmux session
    if live_sess and live_sess.backend == "tmux":
        tmux_bin = find_tmux()
        if tmux_bin:
            subprocess.run(
                [tmux_bin, "send-keys", "-t", live_sess.mux_name, "-l", clean],
                capture_output=True,
                check=False,
            )
            proc = subprocess.run(
                [tmux_bin, "send-keys", "-t", live_sess.mux_name, "Enter"],
                capture_output=True,
                check=False,
            )
            if proc.returncode == 0:
                return True, f"Sent live to tmux ({live_sess.mux_name})"

    # Case 3: Locked by a manual `agy`, `claude`, `codex`, or `pi` window opened outside `ags` -> copy + bring window forward!
    if (
        (provider == "agy" and (is_conversation_flocked(conversation_id) or (live_sess and live_sess.backend == "agy")))
        or (provider == "claude" and live_sess is not None and live_sess.backend == "claude")
        or (provider == "codex" and live_sess is not None and live_sess.backend == "codex")
        or (provider == "pi" and live_sess is not None and live_sess.backend == "pi")
    ):
        if copy_to_system_clipboard(clean):
            if live_sess and live_sess.tty:
                focus_existing_terminal_tab(live_sess.tty, title)
                return True, f"Brought {provider} window forward & copied prompt to clipboard (Cmd+V / ^V)"
            return True, f"Session is open in another {provider} window — copied message to clipboard (Cmd+V / ^V)"
        return False, f"Session is currently locked in another open {provider} window"

    # Case 4: Idle / saved session -> run background `-p` turn!
    ok, msg = bg_manager.submit(
        conversation_id, title, workspace, clean, provider=provider, extra_dirs=extra_dirs
    )
    if ok:
        att_note = f" (+{len(atts)} file{'s' if len(atts) != 1 else ''})" if atts else ""
        return True, f"Running {provider} turn{att_note} in background — live thinking streaming"
    return False, msg


def kill_session(
    conversation_id: str, bg_manager: BackgroundPromptManager | None = None
) -> tuple[bool, str]:
    """Stop any live tab, background prompt job, or tmux/screen session for `conversation_id`."""
    short_id = short_session_key(conversation_id)
    mux_name = mux_session_name(conversation_id)
    killed_any = False
    backends: list[str] = []

    if bg_manager and bg_manager.cancel(conversation_id):
        killed_any = True
        backends.append("bg-prompt")

    # 1. Stop ags-hosted Terminal tab via socket / PID (unless that PID now hosts a different `/resume`d conversation!)
    live_check = list_live_sessions(force=True)
    meta_path = TABS_DIR / f"{short_id}.json"
    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            sock_p = str(meta.get("sock") or "")
            child_pid = int(meta.get("child_pid") or 0)
            host_pid = int(meta.get("pid") or 0)
            shared_by_other = any(
                lm.pid in (child_pid, host_pid) and lm.full_id and lm.full_id != conversation_id
                for lm in live_check.values()
            )
            if not shared_by_other:
                if sock_p and os.path.exists(sock_p):
                    ok, _ = _socket_rpc(sock_p, {"action": "quit"}, timeout=0.8)
                    if ok:
                        killed_any = True
                        backends.append("tab")
                        time.sleep(0.08)
                for pid in (child_pid, host_pid):
                    if _pid_alive(pid):
                        if _terminate_pid_reliable(pid, grace_sec=0.34):
                            killed_any = True
                            if "tab" not in backends:
                                backends.append("tab")
        except (OSError, ValueError):
            pass

    # 2. Also stop tmux if running
    tmux_bin = find_tmux()
    if tmux_bin:
        proc = subprocess.run(
            [tmux_bin, "kill-session", "-t", mux_name],
            capture_output=True,
            timeout=1.5,
            check=False,
        )
        if proc.returncode == 0:
            killed_any = True
            backends.append("tmux")

    # 3. Clean any legacy screen session if one existed
    if os.path.isfile("/usr/bin/screen"):
        proc = subprocess.run(
            ["/usr/bin/screen", "-S", mux_name, "-X", "quit"],
            capture_output=True,
            timeout=1.5,
            check=False,
        )
        if proc.returncode == 0:
            killed_any = True
            backends.append("screen")

    # 4. Also stop an externally-opened `agy` or `claude` process (and close its dedicated Terminal tab if not ags's own TTY)
    live = list_live_sessions(force=True)
    live_sess = live.get(short_id)
    my_tty = _current_tty()
    if live_sess and live_sess.pid > 1 and live_sess.pid != os.getpid():
        if not (my_tty and live_sess.tty and live_sess.tty == my_tty):
            if _terminate_pid_reliable(live_sess.pid, grace_sec=0.34):
                killed_any = True
                if live_sess.backend not in backends:
                    backends.append(live_sess.backend)
            if sys.platform == "darwin" and live_sess.tty and live_sess.tty.startswith("/dev/tty"):
                close_script = """
                on run argv
                    set targetTTY to item 1 of argv
                    tell application "Terminal"
                        repeat with wi from 1 to (count of windows)
                            try
                                set w to window wi
                                if (count of tabs of w) is 1 then
                                    if (tty of tab 1 of w) is targetTTY then
                                        close w
                                        return "closed"
                                    end if
                                end if
                            end try
                        end repeat
                    end tell
                    return "kept"
                end run
                """
                try:
                    subprocess.run(
                        ["/usr/bin/osascript", "-e", close_script, live_sess.tty],
                        capture_output=True,
                        text=True,
                        timeout=2.0,
                        check=False,
                    )
                except (OSError, subprocess.SubprocessError):
                    pass

    list_live_sessions(force=True)
    return killed_any, ",".join(backends) if backends else "not-running"


def ensure_embedded_session(
    conversation_id: str | None,
    title: str,
    workspace: str | None,
    provider: str = "agy",
    cols: int = 84,
    rows: int = 30,
    pull_external: bool = False,
    initial_prompt: str = "",
    extra_dirs: list[str] | None = None,
    key_override: str = "",
    auto_approve: bool = False,
) -> tuple[bool, str, str]:
    """Ensure a session is running in `pty_daemon` for embedded terminal use inside `ags`.

    Returns (ok, sock_path_or_err, status_tag) where status_tag is one of:
      - 'pty'             : ready in embedded PTY daemon
      - 'docked-back'     : pulled popped-out detached window back into `ags`
      - 'pulled-external' : migrated external Terminal.app session into `ags` embedded PTY
      - 'external-window' : currently open in external standalone Terminal.app window (awaiting `^D` pull-in)
      - 'spawned'         : freshly started embedded PTY daemon
    """
    from .pty_daemon import EmbeddedPtyClient, spawn_pty_daemon

    ws = _safe_workspace(workspace)
    short_key = key_override or (short_session_key(conversation_id) if conversation_id else f"new{int(time.time() * 1000) % 1000000:06d}")
    live = list_live_sessions(force=True)
    existing = live.get(short_key)

    if existing and existing.backend == "pty" and existing.sock_path and os.path.exists(existing.sock_path):
        if pull_external:
            cli = EmbeddedPtyClient()
            kicked_ttys: list[str] = []
            if cli.ensure_connected(existing.sock_path):
                kicked_ttys = cli.kick_detached_window()
                cli.close()
            for kt in kicked_ttys:
                if kt and kt.startswith("/dev/tty"):
                    close_terminal_window_by_tty(kt)
            if existing.tty and existing.tty.startswith("/dev/tty") and existing.tty not in kicked_ttys:
                close_terminal_window_by_tty(existing.tty)
            list_live_sessions(force=True)
            return True, existing.sock_path, "docked-back" if (existing.attached or kicked_ttys) else "pty"
        return True, existing.sock_path, "pty"

    if existing and existing.backend != "pty":
        if not pull_external:
            return True, "", "external-window"
        # Gracefully close external window/process, wait for lock release, then launch inside embedded PTY
        if conversation_id:
            kill_session(conversation_id)
            if provider == "agy":
                deadline = time.monotonic() + 1.4
                while time.monotonic() < deadline and is_conversation_flocked(conversation_id):
                    time.sleep(0.06)
            else:
                time.sleep(0.15)
        ok, sock_or_err, _ = spawn_pty_daemon(
            conversation_id=conversation_id,
            title=title,
            workspace=ws,
            provider=provider,
            initial_prompt=initial_prompt,
            extra_dirs=extra_dirs,
            cols=cols,
            rows=rows,
            key_override=short_key if not conversation_id else "",
            auto_approve=auto_approve,
        )
        list_live_sessions(force=True)
        return ok, sock_or_err, "pulled-external" if ok else "error"

    ok, sock_or_err, _ = spawn_pty_daemon(
        conversation_id=conversation_id,
        title=title,
        workspace=ws,
        provider=provider,
        initial_prompt=initial_prompt,
        extra_dirs=extra_dirs,
        cols=cols,
        rows=rows,
        key_override=short_key if not conversation_id else "",
        auto_approve=auto_approve,
    )
    list_live_sessions(force=True)
    return ok, sock_or_err, "spawned" if ok else "error"


def relaunch_embedded_session_auto_mode(
    conversation_id: str,
    title: str,
    workspace: str | None,
    provider: str,
    auto_approve: bool,
    cols: int = 84,
    rows: int = 30,
) -> tuple[bool, str]:
    """Hot-swap an idle embedded PTY session cleanly between standard permissions and `--dangerously-skip-permissions` + `AGS_AUTO_SAFE=1`."""
    from .pty_daemon import EmbeddedPtyClient, spawn_pty_daemon

    ws = _safe_workspace(workspace)
    short_key = short_session_key(conversation_id)
    sock_p = TABS_DIR / f"{short_key}.sock"
    meta_p = TABS_DIR / f"{short_key}.json"
    old_pid = 0
    old_child = 0
    if meta_p.is_file():
        try:
            md = json.loads(meta_p.read_text(encoding="utf-8"))
            old_pid = int(md.get("pid") or 0)
            old_child = int(md.get("child_pid") or 0)
        except (OSError, ValueError):
            pass

    if sock_p.exists():
        cli = EmbeddedPtyClient()
        if cli.ensure_connected(str(sock_p)):
            cli._rpc({"action": "quit"})
            cli.close()
        time.sleep(0.08)

    for pv in (old_child, old_pid):
        if pv > 1 and _pid_alive(pv):
            _terminate_pid_reliable(pv, grace_sec=0.34)

    deadline = time.monotonic() + 1.1
    while time.monotonic() < deadline:
        still_up = (old_pid > 1 and _pid_alive(old_pid)) or (old_child > 1 and _pid_alive(old_child))
        if not still_up and (provider != "agy" or not is_conversation_flocked(conversation_id)):
            break
        time.sleep(0.04)

    for stale_p in (sock_p, meta_p):
        try:
            if stale_p.exists() or stale_p.is_symlink():
                stale_p.unlink()
        except OSError:
            pass

    ok, sock_or_err, _ = spawn_pty_daemon(
        conversation_id=conversation_id,
        title=title,
        workspace=ws,
        provider=provider,
        cols=cols,
        rows=rows,
        auto_approve=auto_approve,
    )
    list_live_sessions(force=True)
    return ok, sock_or_err


def fork_session_into_pty(
    parent_cid: str,
    title: str,
    workspace: str | None,
    provider: str = "agy",
    initial_prompt: str = "",
    locked_agy_seed: str = "",
    open_detached: bool = False,
    cols: int = 84,
    rows: int = 30,
    parent_title: str = "",
    parent_is_busy: bool = False,
    parent_workspace: str = "",
    target_provider: str = "",
    auto_approve: bool = False,
) -> tuple[bool, str, str]:
    """Fork an `agy`, `claude`, or `codex` conversation into a new embedded PTY (same or cross-provider!)."""
    from .pty_daemon import resolve_live_pty_conversation_id, spawn_pty_daemon

    ws = _safe_workspace(workspace)
    fork_key = f"frk{int(time.time() * 1000) % 1000000:06d}"
    if parent_cid and not parent_cid.startswith(("new", "frk")):
        parent_cid = resolve_live_pty_conversation_id(parent_cid, provider=provider) or parent_cid

    eff_target_prov = (
        target_provider
        if target_provider in ("agy", "claude", "codex", "pi")
        else provider
    )

    if eff_target_prov != provider:
        # Cross-provider handoff (e.g. agy -> codex, claude -> agy, agy -> claude):
        # launches `eff_target_prov` interactively with the full multi-turn context handoff prompt!
        cross_seed = (
            locked_agy_seed
            or initial_prompt
            or f"Cross-provider fork from {provider} session {parent_cid[:8]}."
        )
        ok, sock_or_err, _ = spawn_pty_daemon(
            conversation_id=None,
            title=title,
            workspace=ws,
            provider=eff_target_prov,
            initial_prompt=cross_seed,
            cols=cols,
            rows=rows,
            key_override=fork_key,
            parent_cid=parent_cid,
            auto_approve=auto_approve,
        )
    elif provider == "claude":
        # If forking into a brand-new Git worktree directory, seed `<parent_cid>.jsonl` into Claude's
        # new project bucket (`~/.claude/projects/<encoded-ws>/`) so `--resume <parent_cid> --fork-session` resolves!
        if parent_cid and CLAUDE_DATA_DIR.is_dir():
            proj_slug = re.sub(r"[^a-zA-Z0-9]", "-", os.path.realpath(ws))
            dest_proj = CLAUDE_DATA_DIR / "projects" / proj_slug
            dest_jsonl = dest_proj / f"{parent_cid}.jsonl"
            if not dest_jsonl.exists():
                for src_jsonl in (CLAUDE_DATA_DIR / "projects").glob(f"*/{parent_cid}.jsonl"):
                    try:
                        dest_proj.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(src_jsonl, dest_jsonl)
                    except OSError:
                        pass
                    break
        ok, sock_or_err, _ = spawn_pty_daemon(
            conversation_id=parent_cid,
            title=title,
            workspace=ws,
            provider="claude",
            initial_prompt=initial_prompt,
            cols=cols,
            rows=rows,
            fork_session=True,
            key_override=fork_key,
            parent_cid=parent_cid,
            auto_approve=auto_approve,
        )
    elif provider == "codex":
        same_dir = (
            not parent_workspace
            or os.path.realpath(ws) == os.path.realpath(parent_workspace)
        )
        can_native_codex_fork = bool(
            same_dir
            and parent_cid
            and len(parent_cid) >= 16
            and not parent_cid.startswith(("new", "frk"))
        )
        cx_prompt = initial_prompt if can_native_codex_fork else (
            locked_agy_seed or initial_prompt or f"Forked from Codex session {parent_cid[:8]}."
        )
        ok, sock_or_err, _ = spawn_pty_daemon(
            conversation_id=parent_cid if can_native_codex_fork else None,
            title=title,
            workspace=ws,
            provider="codex",
            initial_prompt=cx_prompt,
            cols=cols,
            rows=rows,
            fork_session=can_native_codex_fork,
            key_override=fork_key,
            parent_cid=parent_cid,
            auto_approve=auto_approve,
        )
    elif provider == "pi":
        # `pi --fork <id|path>` natively clones the parent session tree into a new session in `ws`
        # (including across isolated Git worktrees!) without disturbing the live parent session!
        can_native_pi_fork = bool(
            parent_cid and len(parent_cid) >= 8 and not parent_cid.startswith(("new", "frk"))
        )
        pi_prompt = initial_prompt if can_native_pi_fork else (
            locked_agy_seed or initial_prompt or f"Forked from Pi session {parent_cid[:8]}."
        )
        ok, sock_or_err, _ = spawn_pty_daemon(
            conversation_id=parent_cid if can_native_pi_fork else None,
            title=title,
            workspace=ws,
            provider="pi",
            initial_prompt=pi_prompt,
            cols=cols,
            rows=rows,
            fork_session=can_native_pi_fork,
            key_override=fork_key,
            parent_cid=parent_cid,
            auto_approve=auto_approve,
        )
    else:
        # `agy` natively allows opening `agy --conversation <parent_cid>` in a second terminal while the
        # main chat stays open & undisturbed (showing a non-blocking advisory banner pointing to `/fork`).
        # `pty_daemon` then automatically executes `/fork`, branching 100% of full conversation context
        # & artifact links into a brand-new conversation ID without touching the parent chat!
        can_use_native_fork = bool(
            parent_cid and len(parent_cid) >= 16 and not parent_cid.startswith(("new", "frk"))
        )
        if can_use_native_fork:
            ok, sock_or_err, _ = spawn_pty_daemon(
                conversation_id=parent_cid,
                title=title,
                workspace=ws,
                provider="agy",
                initial_prompt=initial_prompt,
                cols=cols,
                rows=rows,
                auto_slash="/fork",
                key_override=fork_key,
                parent_cid=parent_cid,
            )
        else:
            seed = locked_agy_seed or initial_prompt or f"Forked from session {parent_cid[:8]}."
            ok, sock_or_err, _ = spawn_pty_daemon(
                conversation_id=None,
                title=title,
                workspace=ws,
                provider="agy",
                initial_prompt=seed,
                cols=cols,
                rows=rows,
                key_override=fork_key,
                parent_cid=parent_cid,
            )

    if not ok:
        return False, sock_or_err, fork_key

    if open_detached:
        open_in_terminal_window(
            conversation_id=None,
            title=title,
            workspace=ws,
            mux_override=fork_key,
            focus=True,
            provider=eff_target_prov,
            sock_override=sock_or_err,
        )
    list_live_sessions(force=True)
    return True, sock_or_err, fork_key


def restore_fleet(
    targets: list[tuple[str, ...]],
    stagger_sec: float = 0.20,
    dry_run: bool = False,
    on_step: Callable[[int, int, str, str, str], None] | None = None,
) -> tuple[int, int, list[str]]:
    """Wake each pinned / boot-enabled session into its own persistent background `pty_daemon` inside `ags`."""
    from .pty_daemon import spawn_pty_daemon

    live = list_live_sessions(force=True)
    spawned = 0
    already = 0
    errors: list[str] = []
    total = len(targets)

    for idx, item in enumerate(targets, start=1):
        cid, title, ws = item[0], item[1], item[2]
        prov = item[3] if len(item) >= 4 else "agy"
        short_id = short_session_key(cid)
        if short_id in live:
            already += 1
            if on_step:
                on_step(idx, total, cid, title, f"already live ({live[short_id].backend}:{short_id})")
            continue
        if dry_run:
            spawned += 1
            if on_step:
                on_step(idx, total, cid, title, f"[dry-run] would start embedded pty_daemon ({prov}) in {ws}")
            continue

        ok, info, _ = spawn_pty_daemon(
            conversation_id=cid,
            title=title,
            workspace=ws,
            provider=prov,
            wait_ready=False,
        )
        if ok:
            spawned += 1
            if on_step:
                on_step(idx, total, cid, title, f"woke embedded pty:{short_id} in {ws}")
            if idx < total and stagger_sec > 0:
                time.sleep(stagger_sec)
        else:
            errors.append(f"{short_id}: {info}")
            if on_step:
                on_step(idx, total, cid, title, f"ERROR: {info}")

    list_live_sessions(force=True)
    return spawned, already, errors
