"""Interactive full-screen Truecolor + SGR-1006 Mouse-Enabled TUI controller for ags."""

from __future__ import annotations

import codecs
import json
import os
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    import termios
    import tty
except ImportError:
    termios = None  # type: ignore[assignment]
    tty = None  # type: ignore[assignment]

from .ansi import Canvas, char_width, short_session_key
from .win_compat import (
    IS_WINDOWS,
    WinConsoleVTBridge,
    connect_daemon_socket,
    is_pid_alive,
    read_selectable,
    write_stdout_bytes,
)
from .data import (
    ARCHIVE_TIMEOUT_SEC,
    DEFAULT_WORKSPACE,
    AgsState,
    SessionRecord,
    StageEvent,
    arrange_sessions_with_pins,
    arrange_stage_queue_sessions,
    build_agy_fork_seed,
    compute_archive_status,
    compute_session_state,
    load_sessions,
    normalize_pinned_order,
)
from .mux import (
    BackgroundPromptManager,
    _current_tty,
    adjust_terminal_profile_font,
    copy_to_system_clipboard,
    create_git_worktree,
    dispatch_prompt_or_answer,
    ensure_embedded_session,
    extract_dropped_paths,
    fork_session_into_pty,
    format_prompt_with_attachments,
    kill_session,
    list_live_sessions,
    open_in_terminal_tab,
    open_in_terminal_window,
    paste_from_system_clipboard,
    pick_files_via_finder,
    preferred_backend,
    prune_clean_ags_worktree,
    relaunch_embedded_session_auto_mode,
    run_quick_shell,
    search_attachable_files,
    send_completion_notification,
)
from .pty_daemon import EmbeddedPtyClient, TABS_DIR, set_daemon_auto_approve, spawn_pty_daemon
from .views import ViewState, compute_stage_pty_geometry, render_frame

_SGR_MOUSE_RE = re.compile(r"^\x1b\[<(\d+);(\d+);(\d+)([Mm])")
_CSI_SEQ_RE = re.compile(r"^\x1b\[[0-9;?]*[ -/]*[A-Za-z~]")
_PARTIAL_CSI_RE = re.compile(r"^\x1b(?:\[[<0-9;?]*)?\Z")
_UTF8_DECODER = codecs.getincrementaldecoder("utf-8")("replace")
_PENDING_INPUT_BUF = ""


@dataclass(slots=True)
class InputEvent:
    kind: str  # "key" | "mouse" | "paste"
    key: str = ""
    btn: int = 0
    x: int = 0
    y: int = 0
    pressed: bool = False
    raw: str = ""


class TerminalGuard:
    """Context manager for raw mode, alt screen, bracketed paste, and SGR-1006 mouse (POSIX + Win32 VT)."""

    def __init__(self) -> None:
        self.fd: Any = sys.stdin.fileno()
        self.orig_attrs: list | None = None
        self._win_bridge: WinConsoleVTBridge | None = None
        self.active = False

    def enter(self) -> None:
        global _PENDING_INPUT_BUF
        if self.active:
            return
        _PENDING_INPUT_BUF = ""
        _UTF8_DECODER.reset()
        if IS_WINDOWS or termios is None or tty is None:
            self._win_bridge = WinConsoleVTBridge()
            self.fd = self._win_bridge.enter()
        else:
            self.orig_attrs = termios.tcgetattr(self.fd)
            tty.setraw(self.fd)
        write_stdout_bytes(
            sys.stdout.fileno(),
            b"\x1b[?1049h\x1b[2J\x1b[H\x1b[?25l\x1b[?2004h\x1b[?1000h\x1b[?1002h\x1b[?1006h",
        )
        self.active = True

    def leave(self) -> None:
        global _PENDING_INPUT_BUF
        if not self.active:
            return
        _PENDING_INPUT_BUF = ""
        _UTF8_DECODER.reset()
        try:
            # 1. Disable SGR mouse & motion tracking FIRST and flush immediately
            write_stdout_bytes(
                sys.stdout.fileno(),
                b"\x1b[?2026l\x1b[?1006l\x1b[?1003l\x1b[?1002l\x1b[?1000l\x1b[?2004l",
            )
        except OSError:
            pass
        # 2. Drain any in-flight trackpad momentum packets so `64;91;10M` never leaks into shell!
        try:
            deadline = time.monotonic() + 0.065
            while time.monotonic() < deadline:
                rdy, _, _ = select.select([self.fd], [], [], 0.018)
                if not rdy:
                    break
                if not read_selectable(self.fd, 16384):
                    break
            if termios is not None and not IS_WINDOWS:
                termios.tcflush(self.fd, termios.TCIFLUSH)
        except Exception:
            pass
        try:
            write_stdout_bytes(sys.stdout.fileno(), b"\x1b[?25h\x1b[0m\x1b[?1049l")
        except OSError:
            pass
        if self._win_bridge is not None:
            self._win_bridge.leave()
            self._win_bridge = None
        elif self.orig_attrs is not None and termios is not None:
            try:
                termios.tcsetattr(self.fd, termios.TCSADRAIN, self.orig_attrs)
            except termios.error:
                pass
        self.active = False

    def __enter__(self) -> "TerminalGuard":
        self.enter()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.leave()


def _parse_event_buffer(buf: str, allow_trailing_esc: bool) -> tuple[list[InputEvent], str]:
    """Parse complete input events from `buf` and return (events, incomplete_tail_leftover)."""
    events: list[InputEvent] = []
    i = 0
    n = len(buf)

    while i < n:
        ch = buf[i]
        if ch == "\x1b":
            rem = buf[i:]
            if rem == "\x1b":
                if allow_trailing_esc:
                    events.append(InputEvent(kind="key", key="ESC"))
                    return events, ""
                return events, rem

            # Bracketed paste block: \x1b[200~ ... \x1b[201~
            if rem.startswith("\x1b[200~"):
                end_idx = rem.find("\x1b[201~", 6)
                if end_idx != -1:
                    pasted = rem[6:end_idx].replace("\r\n", "\n").replace("\r", "\n")
                    pasted_inline = re.sub(r"\s*\n+\s*", " ", pasted)
                    if pasted or pasted_inline:
                        events.append(InputEvent(kind="paste", key=pasted_inline, raw=pasted))
                    i += end_idx + 6
                    continue
                if len(rem) < 262144:
                    return events, rem
                i += 6
                continue

            # Legacy X10 / VT200 mouse packet fallback: \x1b[M<cb><cx><cy>
            if rem.startswith("\x1b[M"):
                if len(rem) < 6:
                    return events, rem
                cb = ord(rem[3]) - 32
                cx = max(0, ord(rem[4]) - 33)
                cy = max(0, ord(rem[5]) - 33)
                is_rel = (cb & 3) == 3 and (cb & 64) == 0
                btn = (cb & ~3) if is_rel else cb
                pressed = not is_rel
                if (btn & 32) and events and events[-1].kind == "mouse" and (events[-1].btn & 32):
                    events[-1] = InputEvent(kind="mouse", btn=btn, x=cx, y=cy, pressed=pressed)
                else:
                    events.append(InputEvent(kind="mouse", btn=btn, x=cx, y=cy, pressed=pressed))
                i += 6
                continue

            if _PARTIAL_CSI_RE.match(rem):
                if len(rem) < 64:
                    return events, rem
                return events, ""

            m_mouse = _SGR_MOUSE_RE.match(rem)
            if m_mouse:
                btn = int(m_mouse.group(1))
                cx = max(0, int(m_mouse.group(2)) - 1)
                cy = max(0, int(m_mouse.group(3)) - 1)
                pressed = m_mouse.group(4) == "M"
                if (btn & 32) and events and events[-1].kind == "mouse" and (events[-1].btn & 32):
                    events[-1] = InputEvent(kind="mouse", btn=btn, x=cx, y=cy, pressed=pressed)
                else:
                    events.append(InputEvent(kind="mouse", btn=btn, x=cx, y=cy, pressed=pressed))
                i += m_mouse.end()
                continue

            # CSI-u / modifyOtherKeys encodings for Esc and Ctrl+G
            if rem.startswith(("\x1b[27u", "\x1b[27;1u", "\x1b[27;1;27~")):
                m_e = _CSI_SEQ_RE.match(rem)
                events.append(InputEvent(kind="key", key="ESC"))
                i += m_e.end() if m_e else 5
                continue
            if rem.startswith(("\x1b[103;5u", "\x1b[27;5;103~")):
                m_g = _CSI_SEQ_RE.match(rem)
                events.append(InputEvent(kind="key", key="CTRL_G"))
                i += m_g.end() if m_g else 9
                continue

            # Option+Shift+Up/Down & Ctrl+Shift+Up/Down: rearrange listed session order!
            if rem.startswith(("\x1b[1;4A", "\x1b[1;6A", "\x1b[1;10A")):
                m_ro_u = _CSI_SEQ_RE.match(rem)
                events.append(InputEvent(kind="key", key="REORDER_UP"))
                i += m_ro_u.end() if m_ro_u else 6
                continue
            if rem.startswith(("\x1b[1;4B", "\x1b[1;6B", "\x1b[1;10B")):
                m_ro_d = _CSI_SEQ_RE.match(rem)
                events.append(InputEvent(kind="key", key="REORDER_DOWN"))
                i += m_ro_d.end() if m_ro_d else 6
                continue

            # Shift+Left/Right: rearrange session order on Board
            if rem.startswith("\x1b[1;2D"):
                events.append(InputEvent(kind="key", key="REORDER_UP"))
                i += 6
                continue
            if rem.startswith("\x1b[1;2C"):
                events.append(InputEvent(kind="key", key="REORDER_DOWN"))
                i += 6
                continue

            # Option+Up/Down, Ctrl+PageUp/PageDown & Ctrl+Up/Down session switcher shortcuts (macOS Mission-Control safe!)
            if rem.startswith(("\x1b[1;3A", "\x1b[1;9A", "\x1b[1;5A", "\x1b[5A", "\x1b[5;5~", "\x1b\x1b[A", "\x1b\x1bOA")):
                m_pv = _CSI_SEQ_RE.match(rem[1:]) if rem.startswith("\x1b\x1b") else _CSI_SEQ_RE.match(rem)
                seq_len = (1 + m_pv.end()) if (rem.startswith("\x1b\x1b") and m_pv) else (m_pv.end() if m_pv else (4 if rem.startswith("\x1b[5A") else 6))
                events.append(InputEvent(kind="key", key="PREV_SESSION"))
                i += seq_len
                continue
            if rem.startswith(("\x1b[1;3B", "\x1b[1;9B", "\x1b[1;5B", "\x1b[5B", "\x1b[6;5~", "\x1b\x1b[B", "\x1b\x1bOB")):
                m_nx = _CSI_SEQ_RE.match(rem[1:]) if rem.startswith("\x1b\x1b") else _CSI_SEQ_RE.match(rem)
                seq_len = (1 + m_nx.end()) if (rem.startswith("\x1b\x1b") and m_nx) else (m_nx.end() if m_nx else (4 if rem.startswith("\x1b[5B") else 6))
                events.append(InputEvent(kind="key", key="NEXT_SESSION"))
                i += seq_len
                continue

            # Direct session index jump `Ctrl+1..9` / `Alt+1..9` via CSI-u, modifyOtherKeys, or Esc+1..9
            m_jmp = re.match(r"^\x1b\[(?:(4[9]|5[0-7]);(?:3|5|9)u|27;(?:3|5|9);(4[9]|5[0-7])~)", rem)
            if m_jmp:
                code_n = int(m_jmp.group(1) or m_jmp.group(2))
                digit_idx = code_n - 48  # 1..9
                events.append(InputEvent(kind="key", key=f"JUMP_{digit_idx}"))
                i += m_jmp.end()
                continue
            if len(rem) >= 2 and "1" <= rem[1] <= "9":
                events.append(InputEvent(kind="key", key=f"JUMP_{rem[1]}"))
                i += 2
                continue

            # Option+O / Alt+O via Meta escape or Kitty/CSI-u protocol
            if rem.startswith(("\x1b[111;3u", "\x1b[79;3u", "\x1b[27;3;111~", "\x1b[27;3;79~")):
                m_u = _CSI_SEQ_RE.match(rem)
                events.append(InputEvent(kind="key", key="OPT_O"))
                i += m_u.end() if m_u else 8
                continue
            if rem.startswith("\x1bo"):
                events.append(InputEvent(kind="key", key="OPT_O"))
                i += 2
                continue

            if rem.startswith(("\x1b[A", "\x1bOA")):
                events.append(InputEvent(kind="key", key="UP"))
                i += 3
                continue
            if rem.startswith(("\x1b[B", "\x1bOB")):
                events.append(InputEvent(kind="key", key="DOWN"))
                i += 3
                continue
            if rem.startswith(("\x1b[C", "\x1bOC")):
                events.append(InputEvent(kind="key", key="RIGHT"))
                i += 3
                continue
            if rem.startswith(("\x1b[D", "\x1bOD")):
                events.append(InputEvent(kind="key", key="LEFT"))
                i += 3
                continue
            if rem.startswith("\x1b[Z"):
                events.append(InputEvent(kind="key", key="SHIFT_TAB"))
                i += 3
                continue
            if rem.startswith("\x1b[5~"):
                events.append(InputEvent(kind="key", key="PGUP"))
                i += 4
                continue
            if rem.startswith("\x1b[6~"):
                events.append(InputEvent(kind="key", key="PGDN"))
                i += 4
                continue
            if rem.startswith(("\x1b[H", "\x1bOH")):
                events.append(InputEvent(kind="key", key="HOME"))
                i += 3
                continue
            if rem.startswith(("\x1b[F", "\x1bOF")):
                events.append(InputEvent(kind="key", key="END"))
                i += 3
                continue

            if rem.startswith("\x1b[3~"):
                events.append(InputEvent(kind="key", key="DELETE", raw="\x1b[3~"))
                i += 4
                continue

            # Bare \x1bO (Alt+Shift+O when not followed by SS3 cursor code)
            if rem == "\x1bO":
                if allow_trailing_esc:
                    events.append(InputEvent(kind="key", key="OPT_O"))
                    return events, ""
                return events, rem

            m_csi = _CSI_SEQ_RE.match(rem)
            if m_csi:
                events.append(InputEvent(kind="key", key="CSI_RAW", raw=m_csi.group(0)))
                i += m_csi.end()
                continue

            if rem.startswith("\x1b["):
                i += 2
                continue

            # Alt / Option + key combinations (e.g. \x1bb, \x1bf, \x1b\x7f Option+Backspace, \x1b\r Option+Enter)
            if len(rem) >= 2 and (rem[1] in ("\r", "\n", "\x7f", "\x08") or (" " <= rem[1] <= "~")):
                events.append(InputEvent(kind="key", key="ALT_RAW", raw=rem[:2]))
                i += 2
                continue

            events.append(InputEvent(kind="key", key="ESC"))
            i += 1
            continue

        # macOS US/German QWERTZ Option+o ('ø') and Option+Shift+O ('Ø'); keep Ctrl+O ('\x0f') distinct so `agy` `ctrl+o to expand` works!
        if ch in ("ø", "Ø"):
            events.append(InputEvent(kind="key", key="OPT_O"))
        elif ch == "\x0f":
            events.append(InputEvent(kind="key", key="CTRL_O"))
        elif ch == "\r":
            events.append(InputEvent(kind="key", key="ENTER"))
        elif ch in ("\n", "\u2028", "\u2029"):
            # Preserve Ctrl+J / Shift+Return / Option+Return linefeed (`\x0a`) as newline insertion (`prompt.insert_newline`), NOT submit (`\r`)!
            events.append(InputEvent(kind="key", key="CTRL_J"))
        elif ch in ("\u00a0", "\u2007", "\u202f"):
            # macOS Option+Space emits NBSP (`\u00a0`) when holding Option after Option+Enter; normalize to clean ASCII space
            events.append(InputEvent(kind="key", key=" "))
        elif ch == "\t":
            events.append(InputEvent(kind="key", key="TAB"))
        elif ch in ("\x7f", "\x08"):
            events.append(InputEvent(kind="key", key="BACKSPACE"))
        elif ch == "\x01":
            events.append(InputEvent(kind="key", key="CTRL_A"))
        elif ch == "\x02":
            events.append(InputEvent(kind="key", key="CTRL_B"))
        elif ch == "\x03":
            events.append(InputEvent(kind="key", key="CTRL_C"))
        elif ch == "\x04":
            events.append(InputEvent(kind="key", key="CTRL_D"))
        elif ch == "\x05":
            events.append(InputEvent(kind="key", key="CTRL_E"))
        elif ch == "\x06":
            events.append(InputEvent(kind="key", key="CTRL_F"))
        elif ch == "\x07":
            events.append(InputEvent(kind="key", key="CTRL_G"))
        elif ch == "\x0b":
            events.append(InputEvent(kind="key", key="CTRL_K"))
        elif ch == "\x0c":
            events.append(InputEvent(kind="key", key="CTRL_L"))
        elif ch == "\x0e":
            events.append(InputEvent(kind="key", key="CTRL_N"))
        elif ch == "\x10":
            events.append(InputEvent(kind="key", key="CTRL_P"))
        elif ch == "\x12":
            events.append(InputEvent(kind="key", key="CTRL_R"))
        elif ch == "\x13":
            events.append(InputEvent(kind="key", key="CTRL_S"))
        elif ch == "\x14":
            events.append(InputEvent(kind="key", key="CTRL_T"))
        elif ch == "\x15":
            events.append(InputEvent(kind="key", key="CTRL_U"))
        elif ch == "\x16":
            events.append(InputEvent(kind="key", key="CTRL_V"))
        elif ch == "\x17":
            events.append(InputEvent(kind="key", key="CTRL_W"))
        elif ch == "\x18":
            events.append(InputEvent(kind="key", key="CTRL_X"))
        elif ch == "\x19":
            events.append(InputEvent(kind="key", key="CTRL_Y"))
        elif ch == "\x1a":
            events.append(InputEvent(kind="key", key="CTRL_Z"))
        elif ch == "\x1d":
            events.append(InputEvent(kind="key", key="CTRL_RBRACKET"))
        elif ord(ch) >= 32:
            events.append(InputEvent(kind="key", key=ch))
        i += 1

    return events, ""


def _read_events(fd: Any) -> list[InputEvent]:
    global _PENDING_INPUT_BUF
    try:
        raw = read_selectable(fd, 16384)
    except OSError:
        return []
    if not raw and not _PENDING_INPUT_BUF:
        return []

    for _ in range(6):
        rdy, _, _ = select.select([fd], [], [], 0.0)
        if not rdy:
            break
        try:
            more = read_selectable(fd, 16384)
            if not more:
                break
            raw += more
        except OSError:
            break

    decoded = _PENDING_INPUT_BUF + _UTF8_DECODER.decode(raw, final=False)
    events, leftover = _parse_event_buffer(decoded, allow_trailing_esc=False)

    if leftover in ("\x1b", "\x1bO"):
        rdy2, _, _ = select.select([fd], [], [], 0.022)
        if rdy2:
            try:
                more2 = read_selectable(fd, 16384)
                if more2:
                    decoded2 = leftover + _UTF8_DECODER.decode(more2, final=False)
                    ev2, leftover = _parse_event_buffer(decoded2, allow_trailing_esc=False)
                    events.extend(ev2)
            except OSError:
                pass
        else:
            ev2, leftover = _parse_event_buffer(leftover, allow_trailing_esc=True)
            events.extend(ev2)

    _PENDING_INPUT_BUF = leftover
    return events


def _write_stdout_atomic(fd: int, data: bytes) -> None:
    """Write an entire ANSI byte frame to `fd` across macOS, Linux, and Windows."""
    write_stdout_bytes(fd, data)


def _pty_snap_has_overlay_or_dialog(snap: Any) -> bool:
    """Return True if the embedded `agy`/`claude` screen currently has an open sub-view or overlay
    (`/usage`, `/model`, `/agents`, `/help`, slash picker, confirmation prompt, etc.) that expects `Esc` to close it!
    """
    if snap is None or not getattr(snap, "ok", False):
        return False
    if getattr(snap, "alt_screen", False):
        return True
    # `agy` hides the text cursor (`?25l` -> cursor_visible == False) whenever `/usage`, `/agents`, `/model`, etc. is open
    # at the live bottom (`scroll_offset == 0`). When `scroll_offset > 0`, `cursor_visible` is False only because the user
    # is scrolled up reading history — NOT because a modal overlay is open!
    if not getattr(snap, "cursor_visible", True) and int(getattr(snap, "scroll_offset", 0) or 0) == 0:
        return True
    rle_rows = getattr(snap, "rle_rows", None) or []
    if not rle_rows:
        return False
    tail_lines = [
        "".join(str(seg[0]) for seg in row).strip().lower()
        for row in rle_rows[-12:]
    ]
    tail_blob = "\n".join(ln for ln in tail_lines if ln)
    overlay_markers = (
        "esc close",
        "esc to close",
        "esc to cancel",
        "esc to exit",
        "esc to go back",
        "esc back",
        "press esc",
        "(esc)",
        "models & quota",
        "enter select",
        "enter confirm",
    )
    return any(m in tail_blob for m in overlay_markers)


_CTRL_KEY_BYTES: dict[str, bytes] = {
    "ENTER": b"\r",
    "CTRL_J": b"\n",
    "TAB": b"\t",
    "SHIFT_TAB": b"\x1b[Z",
    "BACKSPACE": b"\x7f",
    "ESC": b"\x1b",
    "PGUP": b"\x1b[5~",
    "PGDN": b"\x1b[6~",
    "DELETE": b"\x1b[3~",
    "CTRL_B": b"\x02",
    "CTRL_C": b"\x03",
    "CTRL_D": b"\x04",
    "CTRL_K": b"\x0b",
    "CTRL_L": b"\x0c",
    "CTRL_O": b"\x0f",
    "CTRL_R": b"\x12",
    "CTRL_T": b"\x14",
    "CTRL_U": b"\x15",
    "CTRL_V": b"\x16",
    "CTRL_W": b"\x17",
    "CTRL_X": b"\x18",
    "CTRL_Y": b"\x19",
    "CTRL_Z": b"\x1a",
}


def _encode_event_for_pty(ev: InputEvent, app_cursor: bool, bracketed_paste: bool) -> bytes:
    """Translate an `ags` InputEvent into exact raw VT100 bytes for an embedded `agy`/`claude` PTY."""
    if ev.kind == "paste":
        txt = ev.raw if ev.raw else ev.key
        if not txt:
            return b""
        if bracketed_paste:
            return f"\x1b[200~{txt}\x1b[201~".encode("utf-8")
        return txt.replace("\n", "\r").encode("utf-8")

    if ev.kind != "key":
        return b""

    k = ev.key
    if k == "UP":
        return b"\x1bOA" if app_cursor else b"\x1b[A"
    if k == "DOWN":
        return b"\x1bOB" if app_cursor else b"\x1b[B"
    if k == "RIGHT":
        return b"\x1bOC" if app_cursor else b"\x1b[C"
    if k == "LEFT":
        return b"\x1bOD" if app_cursor else b"\x1b[D"
    if k == "HOME":
        return b"\x1bOH" if app_cursor else b"\x1b[H"
    if k == "END":
        return b"\x1bOF" if app_cursor else b"\x1b[F"
    if k in _CTRL_KEY_BYTES:
        return _CTRL_KEY_BYTES[k]
    if k == "CSI_RAW" and ev.raw in ("\x1b[13;2u", "\x1b[13;3u", "\x1b[27;2;13~", "\x1b[27;3;13~"):
        return b"\n"
    if k == "ALT_RAW" and ev.raw == "\x1b\n":
        return b"\x1b\r"
    if ev.raw:
        return ev.raw.encode("utf-8")
    if len(k) == 1:
        return k.encode("utf-8")
    return b""


def _delete_prev_word(s: str) -> str:
    stripped = s.rstrip()
    if not stripped:
        return ""
    idx = stripped.rfind(" ")
    return stripped[: idx + 1] if idx != -1 else ""


def _filter_sessions(
    all_sessions: list[SessionRecord],
    vs: ViewState,
    pinned_slots: dict[str, int] | None = None,
) -> list[SessionRecord]:
    vs.disabled_hidden_count = sum(1 for s in all_sessions if s.is_archived)
    pinned_set = set(pinned_slots.keys()) if pinned_slots else set()
    q = vs.search_query.strip().lower()

    # Archive Vault View (`z`): shows manually killed/archived chats + >72h inactive chats (NEVER pinned chats!)
    if vs.show_archive:
        arch_out: list[SessionRecord] = []
        for s in all_sessions:
            is_pinned_card = (s.pinned_slot >= 0) or (s.conversation_id in pinned_set)
            if is_pinned_card or not s.is_archived:
                continue
            if vs.provider_filter in ("agy", "claude", "codex", "pi") and s.provider != vs.provider_filter:
                continue
            if q:
                hay = (
                    f"{s.provider} {s.title} {s.repo_tag} {s.model_tag} {s.summary} "
                    f"{s.last_user} {s.last_assistant} {s.pending_question} {s.conversation_id}"
                ).lower()
                if q not in hay:
                    continue
            arch_out.append(s)
        arch_out.sort(key=lambda s: max(s.last_engaged_ts, s.last_modified_ts), reverse=True)
        return arch_out

    # Main Active Board: excludes all archived (>72h inactive or killed) chats; Pinned chats NEVER go to Archive!
    any_live = any(
        (s.is_live or s.sending_prompt or s.is_thinking) and not s.is_archived
        for s in all_sessions
    )
    out: list[SessionRecord] = []
    known_stage_set = set(vs.stage_fixed_cids or []) if vs.view_mode == "stage" else set()
    for s in all_sessions:
        is_pinned_card = (s.pinned_slot >= 0) or (s.conversation_id in pinned_set)
        if s.is_archived and not is_pinned_card:
            continue
        if vs.provider_filter in ("agy", "claude", "codex", "pi") and s.provider != vs.provider_filter:
            continue
        if vs.hide_disabled and s.disabled and not is_pinned_card:
            continue
        if (
            vs.only_open_windows
            and any_live
            and not is_pinned_card
            and s.conversation_id not in known_stage_set
            and (not (s.is_live or s.sending_prompt or s.is_thinking) or s.disabled)
        ):
            continue
        if vs.only_questions and (not (s.needs_decision or s.pending_question) or s.disabled):
            continue
        if q:
            hay = (
                f"{s.provider} {s.title} {s.repo_tag} {s.model_tag} {s.summary} "
                f"{s.last_user} {s.last_assistant} {s.pending_question} {s.decision_prompt} {s.conversation_id}"
            ).lower()
            if q not in hay:
                continue
        out.append(s)
    arranged = arrange_sessions_with_pins(out, pinned_slots or {}, vs.manual_order)
    if vs.view_mode == "stage":
        # Stabilize membership against 1-tick background `lsof` blips while sorting the Left Queue
        # dynamically by pinned/manual order + last active / engaged-with session (below `★ TOP` if starred)!
        cur_ids = {s.conversation_id for s in arranged}
        if vs.stage_fixed_cids:
            vs.stage_fixed_cids = list(dict.fromkeys([*vs.stage_fixed_cids, *cur_ids]))
        else:
            vs.stage_fixed_cids = [s.conversation_id for s in arranged]
        return arrange_stage_queue_sessions(
            arranged,
            anchor_cid=vs.anchor_cid,
            known_live_cids=set(vs.stage_fixed_cids),
            manual_order=vs.manual_order,
        )
    return arranged


def _autocomplete_dir(raw_path: str) -> str:
    expanded = os.path.expanduser(raw_path.strip() or DEFAULT_WORKSPACE)
    if os.path.isdir(expanded) and raw_path.endswith("/"):
        return expanded
    parent = os.path.dirname(expanded)
    prefix = os.path.basename(expanded).lower()
    if not os.path.isdir(parent):
        return raw_path
    try:
        matches = sorted(
            entry.path
            for entry in os.scandir(parent)
            if entry.is_dir() and not entry.name.startswith(".") and entry.name.lower().startswith(prefix)
        )
        if len(matches) == 1:
            return matches[0] + "/"
        if len(matches) > 1:
            common = os.path.commonprefix(matches)
            if len(common) > len(expanded):
                return common
    except OSError:
        pass
    return raw_path


def run_tui(initial_view: str = "grid") -> int:
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        sys.stderr.write("ags: interactive TUI requires a TTY. Use 'ags list' for non-interactive output.\n")
        return 1

    bg_manager = BackgroundPromptManager()
    pty_client = EmbeddedPtyClient()
    active_pty_sock: str = ""
    my_own_tty = _current_tty()
    my_own_cid = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "")

    from .data import AgsState
    from .splash import run_boot_splash_while_loading

    pre_state = AgsState.load()
    picked_splash: list[str] = []
    all_sessions, state = run_boot_splash_while_loading(
        theme=pre_state.splash_theme,
        loader_fn=lambda: load_sessions(limit=72),
        last_shown=pre_state.last_splash_shown,
        on_picked=picked_splash.append,
        play_sound=pre_state.splash_sound,
    )
    if picked_splash and state.last_splash_shown != picked_splash[0]:
        state.last_splash_shown = picked_splash[0]
        state.save()
    init_mode = initial_view if initial_view in ("grid", "constellation", "stage") else "grid"
    seed_mru = [
        s.conversation_id
        for s in sorted(all_sessions, key=lambda x: (x.last_engaged_ts, x.last_modified_ts), reverse=True)
    ]
    vs = ViewState(
        view_mode=init_mode,
        prev_overview_mode="constellation" if init_mode == "constellation" else "grid",
        hide_disabled=state.hide_disabled,
        only_open_windows=not state.show_closed,
        mux_backend_name=preferred_backend(),
        total_unfiltered=len(all_sessions),
        board_cards=state.board_cards if state.board_cards in (4, 6, 9, 12) else 6,
        engaged_mru=seed_mru,
        top_left_cid=seed_mru[0] if seed_mru else "",
        anchor_cid=state.anchor_cid,
        notify_mode=state.notify_mode,
        manual_order=list(state.manual_order),
        pending_auto_dock_cids=set(),
        stage_drafts={},
        local_shell_events={},
        attachments={},
        attach_results=[],
    )
    if init_mode == "stage":
        vs.stage_fixed_cids = [s.conversation_id for s in _filter_sessions(all_sessions, vs, state.pinned_slots)]
    if state.locked_font_size > 0 and os.environ.get("TERM_PROGRAM") == "Apple_Terminal":
        adjust_terminal_profile_font(exact_size=state.locked_font_size)

    sent_history: list[str] = []
    hist_cursor = -1

    resized = False

    def _on_winch(_signum, _frame) -> None:
        nonlocal resized
        resized = True

    old_winch = signal.signal(signal.SIGWINCH, _on_winch) if hasattr(signal, "SIGWINCH") else None
    last_polled_term_sz = shutil.get_terminal_size((120, 36))

    stdout_fd = sys.stdout.fileno()
    prev_grid: list | None = None
    dirty = True
    full_redraw = True
    last_bg_poll = time.monotonic()
    last_anim_step = time.monotonic()
    toast_expire = 0.0
    last_click_time = 0.0
    last_click_idx = -1
    last_wheel_ts = 0.0
    last_wheel_dir = 0
    last_grid_step_ts = 0.0
    wheel_tick_accum = 0
    stage_wheel_accum: float = 0.0
    last_engage_save_mono = 0.0
    grid_cols = 3
    grid_vis_rows = 2
    last_canvas: Canvas | None = None
    pty_unsubmitted_chars = 0
    last_pty_esc_ts = 0.0
    last_pty_keystroke_mono = 0.0
    last_dock_mono = 0.0
    last_auto_attach_mono = 0.0
    last_heavy_reload_mono = time.monotonic()
    last_stage_switch_or_resize_mono = 0.0
    stage_visit_cid = ""
    stage_opened_was_completed = False
    stage_visit_engaged = False
    if init_mode == "stage":
        init_vis = _filter_sessions(all_sessions, vs, state.pinned_slots)
        if init_vis:
            stage_visit_cid = init_vis[0].conversation_id
            stage_opened_was_completed = init_vis[0].session_state == "completed"
    pending_kill_cid = ""
    pending_kill_ts = 0.0

    def _sync_stage_selected_idx(vis_list: list[SessionRecord]) -> None:
        if vs.view_mode != "stage" or not stage_visit_cid or not vis_list:
            return
        sv_short = short_session_key(stage_visit_cid)
        for idx_s, s_item in enumerate(vis_list):
            if s_item.conversation_id == stage_visit_cid or s_item.short_id == sv_short:
                vs.selected_idx = idx_s
                return
    prev_busy_cids: set[str] = {
        s.conversation_id
        for s in all_sessions
        if (s.is_thinking or s.sending_prompt or s.session_state == "busy") and not s.disabled
    }
    prev_question_cids: set[str] = {
        s.conversation_id for s in all_sessions if s.pending_question and not s.disabled
    }
    prev_decision_cids: set[str] = {
        s.conversation_id for s in all_sessions if s.needs_decision and not s.disabled
    }
    decision_dismissed_until: dict[str, float] = {}

    def _dismiss_decision_immediately(target_s: SessionRecord | None) -> None:
        if target_s is None:
            return
        was_dec = bool(
            target_s.needs_decision
            or (vs.pty_snap is not None and getattr(vs.pty_snap, "waiting_decision", False))
            or (target_s.pending_question and target_s.question_kind in ("tool", "approval"))
        )
        if not was_dec:
            return
        decision_dismissed_until[target_s.conversation_id] = time.monotonic() + 3.5
        target_s.needs_decision = False
        target_s.decision_prompt = ""
        if target_s.question_kind in ("tool", "approval"):
            target_s.pending_question = ""
            target_s.question_kind = ""
            target_s.question_options = []
        target_s.is_thinking = True
        target_s.session_state = "busy"
        if vs.pty_snap is not None:
            vs.pty_snap.waiting_decision = False
            vs.pty_snap.decision_text = ""
        if vs.toast_kind == "decision" and (not vs.toast_cid or vs.toast_cid == target_s.conversation_id):
            vs.toast_msg = ""
            vs.toast_cid = ""

    def _is_pty_daemon_alive(sock_p: str) -> bool:
        if not sock_p:
            return False
        cand_jsons = [Path(sock_p).with_suffix(".json")]
        real_sp = os.path.realpath(sock_p)
        if real_sp and real_sp != sock_p:
            cand_jsons.append(Path(real_sp).with_suffix(".json"))
        for mp in cand_jsons:
            if not mp.is_file():
                continue
            try:
                md = json.loads(mp.read_text(encoding="utf-8"))
                for pk in ("child_pid", "pid"):
                    pv = int(md.get(pk) or 0)
                    if pv > 1 and is_pid_alive(pv):
                        return True
            except (OSError, ValueError):
                pass
        if os.path.exists(sock_p):
            try:
                probe_s = connect_daemon_socket(sock_p, timeout=0.05)
                probe_s.close()
                return True
            except OSError:
                pass
        return False

    sel_doc_lines: dict[int, str] = {}
    sel_drag_mouse: tuple[int, int] | None = None
    sel_edge_dir: int = 0
    sel_edge_enter_mono: float = 0.0
    sel_edge_last_mono: float = 0.0
    sel_scroll_accum: float = 0.0

    def _clear_selection() -> None:
        nonlocal sel_drag_mouse, sel_edge_dir, sel_edge_enter_mono, sel_edge_last_mono, sel_scroll_accum
        vs.sel_start = None
        vs.sel_end = None
        vs.sel_dragging = False
        sel_doc_lines.clear()
        sel_drag_mouse = None
        sel_edge_dir = 0
        sel_edge_enter_mono = 0.0
        sel_edge_last_mono = 0.0
        sel_scroll_accum = 0.0

    def _snap_doc_start_idx(snap: Any) -> int:
        rle_rows = getattr(snap, "rle_rows", None) or ()
        n_vis = len(rle_rows)
        sb_len = max(0, int(getattr(snap, "scrollback_len", 0) or 0))
        off = max(0, int(getattr(snap, "scroll_offset", 0) or 0))
        end_idx = max(0, (sb_len + n_vis) - off)
        return max(0, end_idx - n_vis)

    def _ingest_snap_into_sel_cache(snap: Any) -> int:
        rle_rows = getattr(snap, "rle_rows", None) or []
        start_idx = _snap_doc_start_idx(snap)
        for ry, row in enumerate(rle_rows):
            sel_doc_lines[start_idx + ry] = "".join(str(seg[0]) for seg in row)
        return start_idx

    def _mouse_to_doc_pos(
        mx: int, my: int, snap: Any, px0: int, py0: int, pw0: int, ph0: int
    ) -> tuple[int, int]:
        rle_rows = getattr(snap, "rle_rows", None) or ()
        n_vis = max(1, min(ph0, len(rle_rows) if rle_rows else ph0))
        start_idx = _snap_doc_start_idx(snap)
        if my < py0:
            return (start_idx, 0)
        if my >= py0 + n_vis:
            return (start_idx + n_vis - 1, max(0, pw0 - 1))
        ry = my - py0
        rx = max(0, min(pw0 - 1, mx - px0))
        return (start_idx + ry, rx)

    def _slice_line_by_cols(ln: str, start_col: int, end_col_incl: int | None) -> str:
        if start_col <= 0 and end_col_incl is None:
            return ln
        out_chars: list[str] = []
        col = 0
        for ch in ln:
            w = max(1, char_width(ch))
            if end_col_incl is not None and col > end_col_incl:
                break
            if col + w > start_col:
                out_chars.append(ch)
            col += w
        return "".join(out_chars)

    def _extract_doc_selection_text(
        snap: Any,
        sel_a: tuple[int, int] | None = None,
        sel_b: tuple[int, int] | None = None,
    ) -> tuple[str, int]:
        rle_rows = getattr(snap, "rle_rows", None) or []
        if not rle_rows:
            return ("", 0)
        _ingest_snap_into_sel_cache(snap)
        if sel_a is not None and sel_b is not None and sel_a != sel_b:
            (d0, c0), (d1, c1) = (sel_a, sel_b) if sel_a <= sel_b else (sel_b, sel_a)
            d0 = max(0, d0)
            # Zero-gap backfill safeguard if user jumped >1 full screen in a single step (e.g. PgUp/PgDn mid-drag)
            n_vis = len(rle_rows)
            sb_len = max(0, int(getattr(snap, "scrollback_len", 0) or 0))
            total_doc = sb_len + n_vis
            missing = [dr for dr in range(d0, min(total_doc, d1 + 1)) if dr not in sel_doc_lines]
            if missing and active_pty_sock and n_vis > 0 and pty_client.ensure_connected(active_pty_sock):
                saved_off = int(getattr(snap, "scroll_offset", 0) or 0)
                cur_s = (
                    visible[vs.selected_idx]
                    if (visible and 0 <= vs.selected_idx < len(visible))
                    else None
                )
                probe_dr = missing[0]
                guards = 0
                while probe_dr <= min(total_doc - 1, d1) and guards < 64:
                    guards += 1
                    if probe_dr in sel_doc_lines:
                        probe_dr += 1
                        continue
                    end_want = min(total_doc, probe_dr + n_vis)
                    off_want = max(0, min(sb_len, total_doc - end_want))
                    snap_fill = pty_client.poll_frame(
                        int(getattr(snap, "cols", 80) or 80),
                        n_vis,
                        off_want,
                        expected_cid=cur_s.conversation_id if cur_s else "",
                        expected_provider=cur_s.provider if cur_s else "",
                    )
                    if not snap_fill.ok or not snap_fill.rle_rows:
                        break
                    _ingest_snap_into_sel_cache(snap_fill)
                    probe_dr += max(1, len(snap_fill.rle_rows))
                pty_client.poll_frame(
                    int(getattr(snap, "cols", 80) or 80),
                    n_vis,
                    saved_off,
                    expected_cid=cur_s.conversation_id if cur_s else "",
                    expected_provider=cur_s.provider if cur_s else "",
                )

            picked: list[str] = []
            for dr in range(d0, d1 + 1):
                ln = sel_doc_lines.get(dr)
                if ln is None:
                    continue
                sx = max(0, c0) if dr == d0 else 0
                ex = c1 if dr == d1 else None
                picked.append(_slice_line_by_cols(ln, sx, ex).rstrip())
            joined = "\n".join(picked).strip("\n")
            n_lines = joined.count("\n") + 1 if joined else 0
            return (joined, n_lines)

        lines_plain = ["".join(str(seg[0]) for seg in row).rstrip() for row in rle_rows]
        joined_all = "\n".join(lines_plain).strip()
        return (joined_all, joined_all.count("\n") + 1 if joined_all else 0)

    def _copy_to_clipboard(txt: str) -> bool:
        return copy_to_system_clipboard(txt)

    def do_copy_terminal_or_reply(cur: SessionRecord | None) -> None:
        if vs.pty_snap and getattr(vs.pty_snap, "rle_rows", None):
            has_sel = vs.sel_start is not None and vs.sel_end is not None and vs.sel_start != vs.sel_end
            txt, n_ln = _extract_doc_selection_text(
                vs.pty_snap,
                vs.sel_start if has_sel else None,
                vs.sel_end if has_sel else None,
            )
            if _copy_to_clipboard(txt):
                src = f"selection · {n_ln} lines" if (has_sel and n_ln > 1) else ("selection" if has_sel else "visible terminal screen")
                set_toast(f"✓ Copied {len(txt)} chars ({src}) to clipboard", "ok", 2.8)
                return
        if cur is not None:
            fallback = cur.last_assistant if (cur.last_assistant and cur.last_assistant != "—") else cur.summary
            if _copy_to_clipboard(fallback):
                set_toast(f"✓ Copied last reply ({len(fallback)} chars) to clipboard", "ok", 2.8)
                return
        set_toast("Nothing to copy yet", "warn", 2.0)

    def _sync_tab_meta_title(cid: str, new_title: str) -> None:
        if not cid:
            return
        mp = TABS_DIR / f"{short_session_key(cid)}.json"
        if mp.is_file():
            try:
                md = json.loads(mp.read_text(encoding="utf-8"))
                md["title"] = new_title
                mp.write_text(json.dumps(md), encoding="utf-8")
            except (OSError, ValueError):
                pass

    def set_toast(
        msg: str, kind: str = "ok", duration: float = 4.8, target_cid: str = ""
    ) -> None:
        nonlocal toast_expire, dirty
        vs.toast_msg = msg
        vs.toast_kind = kind
        vs.toast_cid = target_cid
        toast_expire = time.monotonic() + duration
        dirty = True

    def refresh_all(reload_transcripts: bool = False, keep_cid: str | None = None) -> None:
        nonlocal all_sessions, dirty
        state.sync_from_disk()
        vs.anchor_cid = state.anchor_cid
        vs.notify_mode = state.notify_mode
        sel_cid = keep_cid
        if sel_cid is None:
            cur_vis = _filter_sessions(all_sessions, vs, state.pinned_slots)
            if cur_vis and 0 <= vs.selected_idx < len(cur_vis):
                sel_cid = cur_vis[vs.selected_idx].conversation_id

        # If currently tracking a temporary `frk*` / `new*` key whose daemon just resolved its real UUID, follow it!
        if sel_cid and sel_cid.startswith(("frk", "new")):
            mp_sel = TABS_DIR / f"{sel_cid}.json"
            if mp_sel.is_file():
                try:
                    md_sel = json.loads(mp_sel.read_text(encoding="utf-8"))
                    rcid_sel = str(md_sel.get("cid") or "").strip()
                    if len(rcid_sel) >= 16:
                        sel_cid = rcid_sel
                except (OSError, ValueError):
                    pass

        vs.mux_backend_name = preferred_backend()
        live = list_live_sessions()

        # Always migrate temporary `frk*`/`new*` IDs in `stage_fixed_cids`, `engaged_mru`, `top_left_cid`, and `state`
        # BEFORE either `reload_transcripts=True` or `False` so a newly resolved fork NEVER drops out of its slot!
        temp_candidates: set[str] = {
            k for k in (vs.stage_fixed_cids or []) if k.startswith(("frk", "new"))
        }
        temp_candidates.update(k for k in (vs.engaged_mru or []) if k.startswith(("frk", "new")))
        if vs.top_left_cid.startswith(("frk", "new")):
            temp_candidates.add(vs.top_left_cid)
        temp_candidates.update(s.conversation_id for s in all_sessions if s.conversation_id.startswith(("frk", "new")))
        resolved_temp_map: dict[str, str] = {}
        state_migrated = False
        for old_tk in temp_candidates:
            mp_tk = TABS_DIR / f"{old_tk}.json"
            if not mp_tk.is_file():
                continue
            try:
                md_tk = json.loads(mp_tk.read_text(encoding="utf-8"))
                rcid_tk = str(md_tk.get("cid") or "").strip()
                if len(rcid_tk) >= 16 and rcid_tk != old_tk:
                    resolved_temp_map[old_tk] = rcid_tk
                    ct_tk = state.custom_names.pop(old_tk, "") or str(md_tk.get("title") or "").strip()
                    if ct_tk:
                        state.custom_names[rcid_tk] = ct_tk
                        state_migrated = True
                    ws_tk = state.workspaces.pop(old_tk, "")
                    if ws_tk:
                        state.workspaces[rcid_tk] = ws_tk
                        state_migrated = True
                    eng_tk = state.engaged_ts.pop(old_tk, 0.0)
                    if eng_tk:
                        state.engaged_ts[rcid_tk] = max(float(eng_tk), state.engaged_ts.get(rcid_tk, 0.0))
                        state_migrated = True
            except (OSError, ValueError):
                pass
        if resolved_temp_map:
            if vs.stage_fixed_cids:
                dedup_fixed: list[str] = []
                for x in vs.stage_fixed_cids:
                    nx = resolved_temp_map.get(x, x)
                    if nx not in dedup_fixed:
                        dedup_fixed.append(nx)
                vs.stage_fixed_cids = dedup_fixed
            if vs.engaged_mru:
                dedup_mru: list[str] = []
                for x in vs.engaged_mru:
                    nx = resolved_temp_map.get(x, x)
                    if nx not in dedup_mru:
                        dedup_mru.append(nx)
                vs.engaged_mru = dedup_mru
            if vs.top_left_cid in resolved_temp_map:
                vs.top_left_cid = resolved_temp_map[vs.top_left_cid]
            nonlocal stage_visit_cid
            if stage_visit_cid in resolved_temp_map:
                stage_visit_cid = resolved_temp_map[stage_visit_cid]
            if state.anchor_cid in resolved_temp_map:
                state.anchor_cid = resolved_temp_map[state.anchor_cid]
                state_migrated = True
            if sel_cid in resolved_temp_map:
                sel_cid = resolved_temp_map[sel_cid]
            if state_migrated:
                state.save()
        vs.anchor_cid = state.anchor_cid
        vs.notify_mode = state.notify_mode

        if reload_transcripts:
            all_sessions, _ = load_sessions(limit=72, state=state, live_map=live)
        else:
            existing_ids = {s.conversation_id for s in all_sessions}
            upgraded_list: list[SessionRecord] = []
            for s in all_sessions:
                rcid_u = resolved_temp_map.get(s.conversation_id, "")
                if rcid_u and rcid_u != s.conversation_id:
                    if rcid_u in state.custom_names:
                        s.title = state.custom_names[rcid_u]
                    if rcid_u in existing_ids:
                        for ex_s in all_sessions:
                            if ex_s.conversation_id == rcid_u and rcid_u in state.custom_names:
                                ex_s.title = state.custom_names[rcid_u]
                        continue
                    s.conversation_id = rcid_u
                    existing_ids.add(rcid_u)
                upgraded_list.append(s)
            all_sessions = upgraded_list

        # Synthesize immediate live cards for freshly spawned/forked `pty_daemon` sessions not yet flushed to disk
        known_shorts = {s.short_id for s in all_sessions}
        for l_key, lm in live.items():
            if lm.backend != "pty" or not lm.sock_path:
                continue
            eff_cid = lm.full_id or l_key
            if short_session_key(eff_cid) in known_shorts or l_key in known_shorts:
                continue
            meta_p = TABS_DIR / f"{l_key}.json"
            ws_m = DEFAULT_WORKSPACE
            prov_m = "agy"
            title_m = lm.session_name or f"New Session ({l_key})"
            started_m = time.time()
            parent_cid_m = ""
            if meta_p.is_file():
                try:
                    md = json.loads(meta_p.read_text(encoding="utf-8"))
                    ws_m = str(md.get("workspace") or ws_m)
                    prov_m = str(md.get("provider") or prov_m)
                    title_m = str(md.get("title") or title_m)
                    started_m = float(md.get("started_at") or started_m)
                    parent_cid_m = str(md.get("parent_cid") or "").strip()
                except (OSError, ValueError):
                    pass
            parent_rec = (
                next(
                    (
                        ps
                        for ps in all_sessions
                        if ps.conversation_id == parent_cid_m or (parent_cid_m and ps.short_id == short_session_key(parent_cid_m))
                    ),
                    None,
                )
                if parent_cid_m
                else None
            )
            repo_m = os.path.basename(ws_m.rstrip("/")) or "developer"
            last_u_s = parent_rec.last_user if parent_rec else "New interactive terminal session"
            last_a_s = parent_rec.last_assistant if parent_rec else f"Ready in {repo_m} — press Enter to chat"
            model_s = parent_rec.model_tag if parent_rec else prov_m
            synth = SessionRecord(
                conversation_id=eff_cid,
                title=state.custom_names.get(eff_cid, title_m),
                summary=last_a_s if last_a_s != "—" else f"Live embedded {prov_m} terminal in {repo_m}",
                workspace=ws_m,
                repo_tag=repo_m,
                model_tag=model_s,
                step_count=parent_rec.step_count if parent_rec else 1,
                tokens=parent_rec.tokens if parent_rec else 0,
                last_modified_ts=started_m,
                first_created_ts=started_m,
                duration_sec=0.0,
                agy_status="RUNNING",
                parent_id=parent_cid_m,
                last_user=last_u_s,
                last_assistant=last_a_s,
                is_live=True,
                mux_backend="pty",
                mux_name=lm.mux_name,
                mux_tty=lm.tty,
                mux_attached=lm.attached,
                provider=prov_m,
                last_engaged_ts=started_m,
            )
            all_sessions.insert(0, synth)
            known_shorts.add(synth.short_id)
        state_changed = False
        for s in all_sessions:
            m = live.get(s.short_id)
            s.is_live = m is not None
            s.mux_backend = m.backend if m else ""
            s.mux_name = m.mux_name if m else f"win:{s.short_id}"
            s.mux_tty = m.tty if m else ""
            s.mux_attached = m.attached if m else False
            s.disabled = s.conversation_id in state.disabled
            s.boot_enabled = (s.conversation_id in state.boot_enabled) and not s.disabled
            s.pinned_slot = state.pinned_slots.get(s.conversation_id, -1)
            if s.conversation_id in state.engaged_ts:
                s.last_engaged_ts = max(s.last_engaged_ts, float(state.engaged_ts[s.conversation_id]))
            s.sending_prompt = bg_manager.is_running(s.conversation_id)
            pty_wait_live = bool(m and getattr(m, "waiting_decision", False))
            pty_dec_txt = str(getattr(m, "decision_text", "") or "").strip() if m else ""
            s.auto_approve = (
                (s.conversation_id in state.auto_approve)
                or (s.short_id in state.auto_approve)
                or bool(m and getattr(m, "auto_approve", False))
            )
            if s.mux_backend == "pty":
                sock_live_p = TABS_DIR / f"{s.short_id}.sock"
                real_meta_p = (
                    Path(os.path.realpath(str(sock_live_p))).with_suffix(".json")
                    if sock_live_p.exists()
                    else (TABS_DIR / f"{s.short_id}.json")
                )
                meta_live_p = real_meta_p if real_meta_p.is_file() else (TABS_DIR / f"{s.short_id}.json")
                if meta_live_p.is_file():
                    try:
                        pmd = json.loads(meta_live_p.read_text(encoding="utf-8"))
                        p_out = float(pmd.get("last_out_ts") or 0.0)
                        if pmd.get("waiting_decision"):
                            pty_wait_live = True
                            pty_dec_txt = str(pmd.get("decision_text") or pty_dec_txt).strip()
                        elif "waiting_decision" in pmd:
                            pty_wait_live = False
                        # Only fall back to raw PTY stdout timestamp for brand-new synthetic sessions without a JSONL file yet;
                        # real sessions use actual conversation transcript timestamps so SIGWINCH redraws never spoof activity!
                        if p_out > 0 and not s.transcript_path:
                            s.last_modified_ts = max(s.last_modified_ts, p_out)
                        now_m_chk = time.monotonic()
                        recently_typing = (now_m_chk - last_pty_keystroke_mono) < 2.2 or pty_unsubmitted_chars > 0
                        recently_resized_or_attached = (
                            (now_m_chk - last_stage_switch_or_resize_mono) < 2.5 and not stage_visit_engaged
                        )
                        if pmd.get("busy") and not recently_typing and not recently_resized_or_attached and not pty_wait_live:
                            s.is_thinking = True
                    except (OSError, ValueError):
                        pass
            allowed_qk = ("tool",) if s.mux_backend == "pty" else ("tool", "approval")
            q_wait_live = bool(s.is_live and s.pending_question and s.question_kind in allowed_qk)
            dismiss_exp = decision_dismissed_until.get(s.conversation_id, 0.0)
            if dismiss_exp > 0:
                if time.monotonic() < dismiss_exp:
                    pty_wait_live = False
                    q_wait_live = False
                else:
                    decision_dismissed_until.pop(s.conversation_id, None)
            s.needs_decision = bool((pty_wait_live or q_wait_live) and s.is_live and not s.disabled)
            if s.needs_decision:
                s.decision_prompt = pty_dec_txt or s.pending_question or "Waiting for your decision"
                if s.active_subagents == 0 and not s.sending_prompt:
                    s.is_thinking = False
            else:
                s.decision_prompt = ""
            if s.sending_prompt:
                job = bg_manager.jobs.get(s.conversation_id)
                if job:
                    s.active_turn_elapsed = max(0.0, time.time() - job.started_at)
            if (s.sending_prompt or s.is_thinking) and s.conversation_id in state.seen_ts:
                seen_prev = float(state.seen_ts.get(s.conversation_id, 0.0))
                latest_act = max(float(s.last_modified_ts or 0.0), float(s.last_engaged_ts or 0.0))
                if s.sending_prompt or latest_act > seen_prev + 0.5:
                    state.seen_ts.pop(s.conversation_id, None)
                    state_changed = True
            s.is_archived, s.archive_reason = compute_archive_status(s, state)
            s.session_state = compute_session_state(s, state)
            if s.conversation_id in state.custom_names:
                s.title = state.custom_names[s.conversation_id]

        all_sessions = arrange_sessions_with_pins(all_sessions, state.pinned_slots, vs.manual_order)
        if sel_cid:
            new_vis = _filter_sessions(all_sessions, vs, state.pinned_slots)
            for ni, ns in enumerate(new_vis):
                if ns.conversation_id == sel_cid or ns.short_id == short_session_key(sel_cid):
                    vs.selected_idx = ni
                    break
        if state_changed:
            state.save()
        dirty = True

    def _record_user_engagement(
        target: SessionRecord, save_now: bool = True, latch_top_left: bool = True
    ) -> None:
        nonlocal last_engage_save_mono, stage_visit_engaged, stage_opened_was_completed
        now_e = time.time()
        now_m = time.monotonic()
        cid = target.conversation_id
        state.engaged_ts[cid] = now_e
        state.seen_ts.pop(cid, None)
        state.archived.discard(cid)
        state.disabled.discard(cid)
        target.last_engaged_ts = max(target.last_engaged_ts, now_e)
        target.is_archived, target.archive_reason = compute_archive_status(target, state, now_ts=now_e)
        if state.manual_order:
            state.manual_order = [cid] + [x for x in state.manual_order if x != cid]
            vs.manual_order = list(state.manual_order)
        is_top_anchor = bool(
            vs.anchor_cid
            and (cid == vs.anchor_cid or short_session_key(cid) == short_session_key(vs.anchor_cid))
        )
        if vs.view_mode == "stage" and (
            cid == stage_visit_cid or short_session_key(cid) == short_session_key(stage_visit_cid)
        ):
            stage_visit_engaged = True
            stage_opened_was_completed = False
            if not is_top_anchor:
                vs.side_scroll = 0
        if vs.engaged_mru is None:
            vs.engaged_mru = [cid]
        elif not vs.engaged_mru or vs.engaged_mru[0] != cid:
            vs.engaged_mru = [cid] + [x for x in vs.engaged_mru if x != cid][:48]
        if latch_top_left:
            vs.top_left_cid = cid
        if save_now or (now_m - last_engage_save_mono) >= 3.0:
            last_engage_save_mono = now_m
            state.save()

    def _acknowledge_reviewed_session(s: SessionRecord, force_reviewed: bool = False) -> None:
        """Settle a completed (green) session to idle (blue) when user opens it and clicks away without engaging."""
        if s.disabled or s.sending_prompt:
            return
        if s.is_thinking and not force_reviewed:
            return
        if s.pending_question and s.question_kind in ("tool", "approval"):
            return
        if s.session_state == "completed" or force_reviewed:
            state.seen_ts[s.conversation_id] = max(
                float(s.last_modified_ts or 0.0),
                float(s.last_engaged_ts or 0.0),
                time.time(),
            )
            state.save()
            s.is_archived, s.archive_reason = compute_archive_status(s, state)
            s.session_state = compute_session_state(s, state)

    def do_toggle_seen(target: SessionRecord) -> None:
        """Toggle a live session between Green ('COMPLETED') and Blue ('IDLE')."""
        if target.disabled:
            set_toast(f"'{target.title}' is disabled — press 'd' to enable first", "warn", 3.0)
            return
        if not (target.is_live or target.sending_prompt or target.is_thinking):
            set_toast(f"○ '{target.title}' is closed — press Shift+O to reopen, or 'w' to hide closed chats", "warn", 3.2)
            return
        if target.sending_prompt or target.is_thinking or target.session_state == "busy":
            set_toast(f"✻ '{target.title}' is busy (yellow/orange) — turns green when completed", "warn", 3.2)
            return
        cid = target.conversation_id
        if target.session_state == "completed":
            state.seen_ts[cid] = max(target.last_modified_ts, time.time())
            state.save()
            target.session_state = compute_session_state(target, state)
            set_toast(f"● Marked '{target.title}' as IDLE (blue)", "ok", 2.8)
        else:
            state.seen_ts.pop(cid, None)
            state.save()
            target.session_state = compute_session_state(target, state)
            set_toast(f"● Marked '{target.title}' as COMPLETED (green)", "ok", 2.8)

    def do_toggle_pin(idx: int, visible: list[SessionRecord]) -> None:
        """Pin/unpin chats numbered sequentially by pin count (Pin #1 .. Pin #N, never skipping numbers)."""
        if not visible or not (0 <= idx < len(visible)):
            return
        target = visible[idx]
        cid = target.conversation_id
        state.pinned_slots = normalize_pinned_order(state.pinned_slots)
        if cid in state.pinned_slots:
            state.pinned_slots.pop(cid, None)
            state.pinned_slots = normalize_pinned_order(state.pinned_slots)
            target.pinned_slot = -1
            is_now_arch, arch_why = compute_archive_status(target, state)
            if vs.view_mode == "stage" and vs.stage_fixed_cids is not None and is_now_arch:
                vs.stage_fixed_cids = [x for x in vs.stage_fixed_cids if x != cid]
            state.save()
            refresh_all(reload_transcripts=False, keep_cid=None if (is_now_arch and vs.view_mode != "stage") else cid)
            if is_now_arch:
                why_lbl = "inactive >72h" if arch_why == "72h" else "previously archived"
                set_toast(
                    f"○ Unpinned '{target.title}' → moved to Archive ({why_lbl}; press 'z' to view)",
                    "warn",
                    4.0,
                )
            else:
                set_toast(f"○ Unpinned '{target.title}'", "warn", 2.8)
        else:
            state.archived.discard(cid)
            state.disabled.discard(cid)
            existing_ordered = [
                k for k, _ in sorted(state.pinned_slots.items(), key=lambda kv: int(kv[1])) if k != cid
            ]
            new_order = existing_ordered + [cid]
            state.pinned_slots = {k: i for i, k in enumerate(new_order)}
            target.pinned_slot = len(existing_ordered)
            if vs.view_mode == "stage" and vs.stage_fixed_cids is not None and cid not in vs.stage_fixed_cids:
                vs.stage_fixed_cids.append(cid)
            state.save()
            if vs.show_archive:
                vs.show_archive = False
            refresh_all(reload_transcripts=False, keep_cid=cid)
            set_toast(f"◈ Pinned '{target.title}' (always shown on Left Rail & protected from 72h auto-archive)", "ok", 3.4)

    def do_toggle_anchor(target: SessionRecord) -> None:
        """Star / unstar `target` as the dedicated Top-Left `★ TOP` quick-access slot in Highlight View."""
        nonlocal dirty
        cid = target.conversation_id
        if state.anchor_cid == cid or (state.anchor_cid and short_session_key(state.anchor_cid) == target.short_id):
            state.anchor_cid = ""
            vs.anchor_cid = ""
            state.save()
            set_toast(f"☆ Unstarred '{target.title}' from Top-Left ★ TOP quick slot", "warn", 3.0)
        else:
            state.anchor_cid = cid
            vs.anchor_cid = cid
            state.archived.discard(cid)
            state.disabled.discard(cid)
            state.save()
            set_toast(f"★ Starred '{target.title}' to Top-Left ★ TOP quick slot in Highlight View!", "ok", 3.4)
        dirty = True

    def do_reorder_session(delta: int, visible: list[SessionRecord]) -> None:
        """Rearrange the selected session up (`delta=-1`) or down (`delta=+1`) in the listed order."""
        nonlocal dirty
        if len(visible) < 2 or not (0 <= vs.selected_idx < len(visible)):
            return
        cur_i = vs.selected_idx
        nxt_i = cur_i + delta
        if not (0 <= nxt_i < len(visible)):
            set_toast("Already at the top of the session list" if delta < 0 else "Already at the bottom of the session list", "warn", 2.0)
            return
        a_s = visible[cur_i]
        b_s = visible[nxt_i]
        if vs.view_mode == "stage" and vs.anchor_cid:
            anc_k = short_session_key(vs.anchor_cid)
            if (
                a_s.conversation_id == vs.anchor_cid
                or a_s.short_id == anc_k
                or b_s.conversation_id == vs.anchor_cid
                or b_s.short_id == anc_k
            ):
                set_toast("★ TOP slot stays anchored at [1] — press 'S' on Board to unstar", "warn", 2.6)
                return

        ordered_cids = [s.conversation_id for s in visible]
        ordered_cids[cur_i], ordered_cids[nxt_i] = ordered_cids[nxt_i], ordered_cids[cur_i]
        seen_u = set(ordered_cids)
        tail_u = [x for x in state.manual_order if x not in seen_u]
        state.manual_order = ordered_cids + tail_u
        vs.manual_order = list(state.manual_order)

        state.save()
        refresh_all(reload_transcripts=False, keep_cid=a_s.conversation_id)
        new_vis = _filter_sessions(all_sessions, vs, state.pinned_slots)
        for ni, ns in enumerate(new_vis):
            if ns.conversation_id == a_s.conversation_id:
                vs.selected_idx = ni
                break
        vs.follow_selection = True
        dir_lbl = "up" if delta < 0 else "down"
        set_toast(f"⇅ Moved '{a_s.title}' {dir_lbl} to [{vs.selected_idx + 1}]", "ok", 2.2)
        dirty = True

    def do_jump_to_index(one_based_idx: int, visible: list[SessionRecord]) -> None:
        """Jump directly to running session `[1]`..`[9]` from Board or inside Stage Terminal."""
        nonlocal dirty
        target_i = one_based_idx - 1
        if not visible or not (0 <= target_i < len(visible)):
            set_toast(f"No session at index [{one_based_idx}] ({len(visible)} visible)", "warn", 2.2)
            return
        if vs.view_mode == "stage":
            if target_i != vs.selected_idx:
                enter_stage_for(target_i, visible, record_engagement=False)
                set_toast(f"▶ [{one_based_idx}] {visible[target_i].title}", "ok", 1.8)
        else:
            vs.selected_idx = target_i
            vs.follow_selection = True
            enter_stage_for(target_i, visible, record_engagement=False)
        dirty = True

    def do_toggle_auto_approve(target: SessionRecord | None) -> None:
        """Toggle safeguarded Auto-Approve (`--dangerously-skip-permissions` + `AGS_AUTO_SAFE=1`) live on an ongoing session!"""
        nonlocal active_pty_sock, dirty, full_redraw
        if target is None:
            return
        cid = target.conversation_id
        currently_on = bool(
            target.auto_approve
            or (cid in state.auto_approve)
            or (
                vs.view_mode == "stage"
                and vs.pty_snap is not None
                and getattr(vs.pty_snap, "auto_approve", False)
            )
        )
        enable_now = not currently_on
        if enable_now:
            state.auto_approve.add(cid)
        else:
            state.auto_approve.discard(cid)
            state.auto_approve.discard(target.short_id)
        target.auto_approve = enable_now
        state.save()

        sock_cand = TABS_DIR / f"{target.short_id}.sock"
        has_daemon = sock_cand.exists() and _is_pty_daemon_alive(str(sock_cand))
        is_mid_turn = bool(
            target.sending_prompt
            or target.is_thinking
            or (vs.view_mode == "stage" and vs.pty_snap is not None and getattr(vs.pty_snap, "busy", False))
            or (vs.view_mode == "stage" and pty_unsubmitted_chars > 0)
        )
        is_paused_on_prompt = bool(
            target.needs_decision
            or (vs.view_mode == "stage" and vs.pty_snap is not None and getattr(vs.pty_snap, "waiting_decision", False))
        )

        # 1. If paused right on an approval prompt OR mid-turn, toggle live inside the daemon via RPC first
        #    so active turns & waiting tool calls are NEVER killed!
        if has_daemon and (is_mid_turn or is_paused_on_prompt or cid.startswith(("new", "frk"))):
            rpc_ok = set_daemon_auto_approve(str(sock_cand), enable_now)
            if vs.pty_snap is not None:
                vs.pty_snap.auto_approve = enable_now
            refresh_all(reload_transcripts=False, keep_cid=cid)
            if enable_now:
                msg_sfx = "approving safe prompts live" if rpc_ok else "press ^S again once idle to hot-relaunch with --dangerously-skip-permissions"
                set_toast(f"⚡ AUTO-SAFE ON for '{target.title}' ({msg_sfx}; destructive cmds blocked!)", "ok", 4.2)
            else:
                set_toast(f"○ AUTO-SAFE OFF for '{target.title}'", "warn", 3.0)
            dirty = True
            return

        # 2. Idle ongoing embedded session with real UUID: seamless <150ms hot-relaunch with/without
        #    `--dangerously-skip-permissions` (agy/claude) or `--full-auto` (codex) + `AGS_AUTO_SAFE=1` shims!
        if has_daemon and len(cid) >= 16 and not cid.startswith(("new", "frk")):
            pw, ph = _current_pty_dims()
            was_active_stage = bool(vs.view_mode == "stage" and active_pty_sock)
            if was_active_stage:
                pty_client.close()
                active_pty_sock = ""
            ok_rel, new_sock = relaunch_embedded_session_auto_mode(
                conversation_id=cid,
                title=target.title,
                workspace=target.workspace,
                provider=target.provider,
                auto_approve=enable_now,
                cols=pw,
                rows=ph,
            )
            if ok_rel and was_active_stage and os.path.exists(new_sock):
                active_pty_sock = new_sock
                if pty_client.ensure_connected(new_sock):
                    vs.pty_snap = pty_client.poll_frame(
                        pw, ph, 0, expected_cid=cid, expected_provider=target.provider
                    )
                    vs.pty_mode = "pty"
            refresh_all(reload_transcripts=False, keep_cid=cid)
            full_redraw = True
            if ok_rel:
                if enable_now:
                    set_toast(
                        f"⚡ AUTO-SAFE ON for '{target.title}' (hot-relaunched with --dangerously-skip-permissions + AGS_AUTO_SAFE guard!)",
                        "ok",
                        4.5,
                    )
                else:
                    set_toast(f"○ AUTO-SAFE OFF for '{target.title}' (restored standard permission prompts)", "warn", 3.4)
            else:
                set_toast(f"✗ Auto-Safe hot-relaunch error: {new_sock}", "err", 4.5)
            dirty = True
            return

        refresh_all(reload_transcripts=False, keep_cid=cid)
        if enable_now:
            set_toast(f"⚡ Armed AUTO-SAFE for '{target.title}' (activates with safeguards when opened in ags)", "ok", 3.5)
        else:
            set_toast(f"○ Disarmed AUTO-SAFE for '{target.title}'", "warn", 2.8)
        dirty = True

    def do_cycle_notify_mode() -> None:
        """Cycle background completion/question alert mode: bell -> desktop -> off."""
        nonlocal dirty
        modes = ("bell", "desktop", "off")
        cur_m = state.notify_mode if state.notify_mode in modes else "bell"
        nxt_m = modes[(modes.index(cur_m) + 1) % len(modes)]
        state.notify_mode = nxt_m
        vs.notify_mode = nxt_m
        state.save()
        desc = (
            "♪ Terminal Bell + Toast (default)"
            if nxt_m == "bell"
            else ("✦ OS Desktop Banner + Bell + Toast" if nxt_m == "desktop" else "⊘ Silent (alerts muted)")
        )
        set_toast(f"Alerts: {desc}", "ok" if nxt_m != "off" else "warn", 3.2)
        dirty = True

    def set_board_zoom(new_count: int) -> None:
        nonlocal dirty
        presets = (4, 6, 9, 12)
        chosen = new_count if new_count in presets else 6
        vs.board_cards = chosen
        state.board_cards = chosen
        state.save()
        set_toast(f"⊞ Board zoom locked to {chosen} sessions on screen (persists across tabs!)", "ok", 3.2)
        dirty = True

    def step_board_zoom(zoom_out: bool) -> None:
        presets = (4, 6, 9, 12)
        cur_i = presets.index(vs.board_cards) if vs.board_cards in presets else 1
        nxt_i = min(len(presets) - 1, cur_i + 1) if zoom_out else max(0, cur_i - 1)
        set_board_zoom(presets[nxt_i])

    def step_terminal_font_lock(delta: int) -> None:
        ok, new_sz, prof_name = adjust_terminal_profile_font(delta=delta)
        if ok and new_sz > 0:
            state.locked_font_size = new_sz
            state.save()
            set_toast(
                f"Aa Locked Terminal '{prof_name}' profile font to {new_sz}pt (won't reset on tab switch!)",
                "ok",
                4.2,
            )
        else:
            set_toast("Use - / + to change board card count (4 / 6 / 9 / 12)", "warn", 3.0)

    def start_inline_rename(target: SessionRecord, idx: int | None = None) -> None:
        """Begin inline 'then-and-there' rename directly in the card or Center Stage top border."""
        nonlocal dirty
        if idx is not None:
            vs.selected_idx = idx
        vs.input_mode = "rename"
        vs.rename_cid = target.conversation_id
        vs.input_buf = target.title
        dirty = True

    def _current_pty_dims() -> tuple[int, int]:
        sz_now = shutil.get_terminal_size((120, 36))
        _, _, _, _, pw, ph = compute_stage_pty_geometry(
            sz_now.columns, sz_now.lines, zoom_full=vs.stage_zoom, has_banner=False
        )
        return pw, ph

    def connect_or_spawn_embedded_pty(
        target: SessionRecord,
        force_pull: bool = False,
        record_engagement: bool = False,
        bypass_busy_warning: bool = False,
    ) -> None:
        """Connect `pty_client` to `target`'s live PTY daemon (guarding active external terminals!)."""
        nonlocal active_pty_sock, dirty, last_dock_mono
        cid = target.conversation_id
        is_real_uuid = len(cid) >= 16 and not cid.startswith(("new", "frk"))
        pw, ph = _current_pty_dims()

        # Before marking a session closed, directly check if its `pty_daemon` `.sock` is alive on disk
        # so a live background PTY NEVER falsely appears shut down or requires `^D` to reattach!
        direct_sock = TABS_DIR / f"{short_session_key(cid)}.sock"
        if not target.is_live and direct_sock.exists() and _is_pty_daemon_alive(str(direct_sock)):
            target.is_live = True
            target.mux_backend = "pty"

        # Closed historical chat: preview read-only unless `force_pull` (`^D`) was explicitly requested!
        if not target.is_live and not force_pull:
            pty_client.close()
            active_pty_sock = ""
            vs.pty_snap = None
            vs.pty_mode = "closed"
            dirty = True
            return

        # Never auto-close an external standalone Terminal.app window unless the user explicitly pressed `^D`!
        is_own_host = bool(
            (my_own_tty and target.mux_tty and target.mux_tty == my_own_tty)
            or (my_own_cid and cid == my_own_cid)
        )
        should_pull = bool(force_pull and not is_own_host)
        if is_own_host and force_pull:
            set_toast("Cannot pull the host terminal running ags itself — press ⌥O to switch tabs", "warn", 3.5)

        # Active-Work & Subagent Guard: warn before killing/restarting an unmanaged external Terminal window!
        is_unmanaged_ext = bool(target.is_live and target.mux_backend != "pty" and not direct_sock.exists())
        is_ext_busy = bool(target.sending_prompt or target.is_thinking or target.active_subagents > 0)
        if should_pull and is_unmanaged_ext and is_ext_busy and not bypass_busy_warning:
            vs.confirm_dock_cid = cid
            vs.input_mode = "confirm_dock"
            dirty = True
            return

        if should_pull:
            if vs.pending_auto_dock_cids:
                vs.pending_auto_dock_cids.discard(cid)
            # Drop `ags`'s own socket cleanly before `detach_kick` so we reconnect fresh without a 1-frame EOF drop!
            pty_client.close()
            last_dock_mono = time.monotonic()

        use_aa = bool(target.auto_approve or (cid in state.auto_approve))
        ok, sock_or_err, tag = ensure_embedded_session(
            conversation_id=cid if is_real_uuid else None,
            title=target.title,
            workspace=target.workspace,
            provider=target.provider,
            cols=pw,
            rows=ph,
            pull_external=should_pull,
            key_override="" if is_real_uuid else cid[:12],
            auto_approve=use_aa,
        )
        if ok and sock_or_err and os.path.exists(sock_or_err):
            active_pty_sock = sock_or_err
            if pty_client.ensure_connected(sock_or_err):
                snap_init = pty_client.poll_frame(
                    pw,
                    ph,
                    vs.stage_scroll,
                    expected_cid=cid,
                    expected_provider=target.provider,
                )
                if not snap_init.ok:
                    time.sleep(0.018)
                    if pty_client.ensure_connected(sock_or_err):
                        snap_init = pty_client.poll_frame(
                            pw,
                            ph,
                            vs.stage_scroll,
                            expected_cid=cid,
                            expected_provider=target.provider,
                        )
                if snap_init.ok:
                    vs.pty_snap = snap_init
                    vs.pty_mode = "detached" if snap_init.detached else "pty"
            if record_engagement or force_pull or tag == "spawned":
                _record_user_engagement(target, save_now=True, latch_top_left=False)
            refresh_all(reload_transcripts=False, keep_cid=cid)
            if tag == "pulled-external":
                set_toast(f"▣ Pulled '{target.title}' into ags embedded terminal (^E zoom · ⌥O detach)", "ok", 3.4)
            elif tag == "docked-back":
                set_toast(f"▣ Docked '{target.title}' back into ags embedded terminal", "ok", 3.0)
            elif force_pull and tag == "pty":
                set_toast(f"▣ '{target.title}' is docked in ags (live cursor ready)", "ok", 2.8)
            elif tag == "spawned":
                set_toast(f"▣ Launched embedded {target.provider} terminal for '{target.title}'", "ok", 3.0)
        elif tag == "external-window":
            pty_client.close()
            active_pty_sock = ""
            vs.pty_snap = None
            vs.pty_mode = "external"
        else:
            pty_client.close()
            active_pty_sock = ""
            vs.pty_snap = None
            vs.pty_mode = "external"
            if sock_or_err:
                set_toast(f"✗ Embedded PTY error: {sock_or_err}", "err", 4.5)
        dirty = True

    def enter_stage_for(
        idx: int,
        visible: list[SessionRecord],
        force_pull: bool = False,
        record_engagement: bool = False,
    ) -> None:
        nonlocal dirty, full_redraw, hist_cursor, pty_unsubmitted_chars, last_pty_esc_ts
        nonlocal stage_visit_cid, stage_opened_was_completed, stage_visit_engaged, last_stage_switch_or_resize_mono
        if not visible or not (0 <= idx < len(visible)):
            return
        entering_from_board = vs.view_mode != "stage"
        target = visible[idx]
        target_cid = target.conversation_id
        if vs.view_mode == "stage" and 0 <= vs.selected_idx < len(visible):
            prev_sess = visible[vs.selected_idx]
            if vs.stage_drafts is not None:
                vs.stage_drafts[prev_sess.conversation_id] = vs.stage_input
            if prev_sess.conversation_id != target_cid and not stage_visit_engaged:
                was_green = prev_sess.session_state == "completed" or (
                    prev_sess.conversation_id == stage_visit_cid and stage_opened_was_completed
                )
                if was_green:
                    _acknowledge_reviewed_session(prev_sess, force_reviewed=True)
        elif vs.view_mode in ("grid", "constellation"):
            vs.prev_overview_mode = vs.view_mode

        if entering_from_board or not vs.stage_fixed_cids:
            vs.stage_fixed_cids = [s.conversation_id for s in visible]
            vs.side_scroll = 0

        was_target_green = target.session_state == "completed"
        stage_visit_cid = target_cid
        stage_opened_was_completed = was_target_green
        stage_visit_engaged = bool(record_engagement or force_pull)
        last_stage_switch_or_resize_mono = time.monotonic()

        vs.selected_idx = idx
        vs.view_mode = "stage"
        vs.stage_scroll = 0
        _clear_selection()
        vs.follow_selection = True
        pty_unsubmitted_chars = 0
        last_pty_esc_ts = 0.0
        hist_cursor = -1
        draft = (vs.stage_drafts or {}).get(target_cid, "")
        vs.stage_input = draft
        vs.option_idx = 0 if (not draft and target.question_options and not target.disabled) else -1
        # Simply opening a chat to read its completed reply does NOT count as user engagement!
        connect_or_spawn_embedded_pty(
            target, force_pull=force_pull, record_engagement=record_engagement
        )
        locked_vis = _filter_sessions(all_sessions, vs, state.pinned_slots)
        for li, ls in enumerate(locked_vis):
            if ls.conversation_id == target_cid or ls.short_id == short_session_key(target_cid):
                vs.selected_idx = li
                break
        full_redraw = True
        dirty = True

    def exit_stage(visible: list[SessionRecord], force_grid: bool = True) -> None:
        nonlocal dirty, full_redraw, active_pty_sock, pty_unsubmitted_chars, last_pty_esc_ts
        nonlocal stage_visit_cid, stage_opened_was_completed, stage_visit_engaged
        keep_id: str | None = None
        if vs.view_mode == "stage" and visible and 0 <= vs.selected_idx < len(visible):
            prev_sess = visible[vs.selected_idx]
            keep_id = prev_sess.conversation_id
            if vs.stage_drafts is not None:
                vs.stage_drafts[prev_sess.conversation_id] = vs.stage_input
            if not stage_visit_engaged:
                was_green = prev_sess.session_state == "completed" or (
                    prev_sess.conversation_id == stage_visit_cid and stage_opened_was_completed
                )
                if was_green:
                    _acknowledge_reviewed_session(prev_sess, force_reviewed=True)
        stage_visit_cid = ""
        stage_opened_was_completed = False
        stage_visit_engaged = False
        if (
            vs.pty_snap
            and getattr(vs.pty_snap, "cid", "")
            and (keep_id is None or keep_id.startswith(("new", "frk")))
        ):
            keep_id = vs.pty_snap.cid
        pty_client.close()
        active_pty_sock = ""
        vs.pty_snap = None
        vs.pty_mode = ""
        _clear_selection()
        vs.stage_fixed_cids = None
        pty_unsubmitted_chars = 0
        last_pty_esc_ts = 0.0
        vs.input_mode = ""
        if force_grid:
            vs.view_mode = "grid"
            vs.prev_overview_mode = "grid"
        else:
            vs.view_mode = vs.prev_overview_mode if vs.prev_overview_mode in ("grid", "constellation") else "grid"
        vs.option_idx = -1
        vs.follow_selection = True
        refresh_all(reload_transcripts=False, keep_cid=keep_id)
        full_redraw = True
        dirty = True

    def add_attachments(cid: str, paths: list[str]) -> int:
        if not paths:
            return 0
        if vs.attachments is None:
            vs.attachments = {}
        cur_list = vs.attachments.setdefault(cid, [])
        added = 0
        for p in paths:
            ap = os.path.abspath(os.path.expanduser(p))
            if os.path.exists(ap) and ap not in cur_list:
                cur_list.append(ap)
                added += 1
        return added

    def open_attach_modal(target: SessionRecord) -> None:
        nonlocal dirty
        vs.input_mode = "attach"
        vs.input_buf = ""
        vs.attach_idx = 0
        vs.attach_results = search_attachable_files("", target.workspace, limit=9)
        dirty = True

    def do_open_window(target: SessionRecord, initial_prompt: str | None = None) -> None:
        """Open (or focus) `target` in a brand-new macOS Terminal WINDOW (Option+O)."""
        cid = target.conversation_id
        state.disabled.discard(cid)
        state.boot_enabled.add(cid)
        state.workspaces[cid] = target.workspace
        _record_user_engagement(target)

        atts = (vs.attachments or {}).pop(cid, []) if initial_prompt or ((vs.attachments or {}).get(cid)) else []
        full_prompt = initial_prompt
        extra_dirs: list[str] = []
        if atts:
            full_prompt, extra_dirs = format_prompt_with_attachments(initial_prompt or "", atts, target.workspace)

        ok, backend_or_err, _label = open_in_terminal_window(
            conversation_id=cid,
            title=target.title,
            workspace=target.workspace,
            initial_prompt=full_prompt,
            focus=True,
            provider=target.provider,
            extra_dirs=extra_dirs,
        )
        time.sleep(0.08)
        refresh_all(reload_transcripts=False)
        if ok:
            if backend_or_err == "focused-window":
                set_toast(f"⤢ Focused existing {target.provider} window for '{target.title}'", "ok")
            elif backend_or_err == "already-open":
                set_toast(f"● '{target.title}' is already open in a {target.provider} window", "ok")
            else:
                set_toast(f"⤢ Opened {target.provider} '{target.title}' in a new Terminal window (⌥O)", "ok")
        else:
            set_toast(f"✗ Window launch failed: {backend_or_err}", "err", 6.0)

    def do_open_tab(target: SessionRecord, initial_prompt: str | None = None) -> None:
        """Open (or focus) `target` in a NEW native Terminal tab (Ctrl+T)."""
        cid = target.conversation_id
        state.disabled.discard(cid)
        state.boot_enabled.add(cid)
        state.workspaces[cid] = target.workspace
        _record_user_engagement(target)

        atts = (vs.attachments or {}).pop(cid, []) if initial_prompt or ((vs.attachments or {}).get(cid)) else []
        full_prompt = initial_prompt
        extra_dirs: list[str] = []
        if atts:
            full_prompt, extra_dirs = format_prompt_with_attachments(initial_prompt or "", atts, target.workspace)

        ok, backend_or_err, _label = open_in_terminal_tab(
            conversation_id=cid,
            title=target.title,
            workspace=target.workspace,
            initial_prompt=full_prompt,
            focus=True,
            provider=target.provider,
            extra_dirs=extra_dirs,
        )
        time.sleep(0.08)
        refresh_all(reload_transcripts=False)
        if ok:
            set_toast(f"↗ Opened {target.provider} '{target.title}' in new Terminal tab ({backend_or_err})", "ok")
        else:
            set_toast(f"✗ Tab launch failed: {backend_or_err}", "err", 6.0)

    def submit_stage_command(target: SessionRecord, visible: list[SessionRecord], forced_opt_idx: int | None = None) -> None:
        """Process Enter inside Center Stage's direct command/prompt bar."""
        nonlocal dirty, hist_cursor
        raw = vs.stage_input.strip()
        cur_atts = list((vs.attachments or {}).get(target.conversation_id, []))
        opts = target.question_options if (target.pending_question and not target.disabled) else []
        chosen_opt = forced_opt_idx if forced_opt_idx is not None else vs.option_idx

        opt_idx_for_tool: int | None = None
        if not raw and not cur_atts and opts and 0 <= chosen_opt < len(opts):
            raw = opts[chosen_opt]
            opt_idx_for_tool = chosen_opt

        if not raw and not cur_atts:
            set_toast("Type a prompt, press ^A (or drag-drop) to attach files, or ⌥O for new window", "warn", 3.4)
            return

        # Built-in quick slash shortcuts inside Center Stage
        low = raw.lower()
        if low == "/rename" or low.startswith("/rename "):
            new_t = raw[7:].strip()
            vs.stage_input = ""
            if not new_t:
                start_inline_rename(target, vs.selected_idx)
                return
            state.set_custom_name(target.conversation_id, new_t)
            _sync_tab_meta_title(target.conversation_id, new_t)
            target.title = new_t
            state.save()
            refresh_all(reload_transcripts=False, keep_cid=target.conversation_id)
            set_toast(f"✎ Renamed chat to '{new_t}'", "ok", 3.2)
            return
        if low in ("/pin", "/freeze", "/unpin"):
            vs.stage_input = ""
            do_toggle_pin(vs.selected_idx, visible)
            return
        if low == "/attach" or low.startswith("/attach "):
            arg_p = raw[7:].strip()
            vs.stage_input = ""
            if not arg_p:
                open_attach_modal(target)
                return
            dropped, _ = extract_dropped_paths(arg_p, target.workspace)
            if dropped:
                n_add = add_attachments(target.conversation_id, dropped)
                set_toast(f"+ Added {n_add} file(s) to '{target.title}'", "ok", 3.5)
            else:
                set_toast(f"✗ File not found: {arg_p}", "err", 4.0)
            dirty = True
            return
        if low in ("/clear-files", "/unattach"):
            vs.stage_input = ""
            if vs.attachments:
                vs.attachments.pop(target.conversation_id, None)
            set_toast("Cleared attached files", "ok", 2.2)
            dirty = True
            return
        if low in ("/grid", "/min", "/back", "/exit"):
            vs.stage_input = ""
            exit_stage(visible)
            return
        if low in ("/window", "/win", "/open"):
            vs.stage_input = ""
            do_open_window(target)
            return
        if low == "/tab":
            vs.stage_input = ""
            do_open_tab(target)
            return
        if low == "/clear":
            vs.stage_input = ""
            if vs.local_shell_events is not None:
                vs.local_shell_events.pop(target.conversation_id, None)
            vs.stage_scroll = 0
            set_toast("Cleared local shell buffer", "ok", 2.0)
            return
        if low == "/stop":
            vs.stage_input = ""
            if bg_manager.cancel(target.conversation_id):
                refresh_all(reload_transcripts=True)
                set_toast(f"⊘ Interrupted running turn on '{target.title}'", "warn")
            else:
                set_toast("No background turn currently running on this session", "warn", 2.5)
            return

        sent_history.append(raw)
        hist_cursor = -1
        vs.stage_input = ""
        vs.option_idx = -1
        vs.stage_scroll = 0
        if vs.stage_drafts is not None:
            vs.stage_drafts.pop(target.conversation_id, None)

        # Direct `!shell` execution right inside the session's workspace!
        if raw.startswith("!"):
            sh_cmd = raw[1:].strip()
            if not sh_cmd:
                return
            set_toast(f"$ Running '{sh_cmd[:32]}' in {target.repo_tag}…", "warn", 2.5)
            rc, out = run_quick_shell(target.workspace, sh_cmd)
            if vs.local_shell_events is None:
                vs.local_shell_events = {}
            vs.local_shell_events.setdefault(target.conversation_id, []).append(
                StageEvent(kind="shell", text=f"{sh_cmd}\n{out}", ts=time.time())
            )
            set_toast(
                f"✓ Shell exit 0 in {target.repo_tag}" if rc == 0 else f"✗ Shell exit {rc} in {target.repo_tag}",
                "ok" if rc == 0 else "err",
                3.5,
            )
            dirty = True
            return

        # Normal prompt / answer dispatch (with any attached documents/images!)
        cid = target.conversation_id
        atts_to_send = (vs.attachments or {}).pop(cid, []) if vs.attachments else []
        state.disabled.discard(cid)
        state.boot_enabled.add(cid)
        state.workspaces[cid] = target.workspace
        _record_user_engagement(target)

        ok, msg = dispatch_prompt_or_answer(
            bg_manager=bg_manager,
            conversation_id=cid,
            title=target.title,
            workspace=target.workspace,
            text=raw,
            open_in_tab=False,
            option_index=opt_idx_for_tool,
            is_tool_question=(target.question_kind == "tool"),
            provider=target.provider,
            attachments=atts_to_send,
        )
        if ok:
            att_prefix = f"[+ {len(atts_to_send)} file(s)] " if atts_to_send else ""
            target.last_user = (att_prefix + (raw or "Analyze attached file(s)"))[:240]
            if bg_manager.is_running(cid):
                target.sending_prompt = True
                target.is_thinking = True
                target.thinking_headline = "Thinking…"
                target.active_turn_elapsed = 0.0
                target.pending_question = ""
            refresh_all(reload_transcripts=False)
            set_toast(f"✻ {msg}", "ok", 4.5)
        else:
            refresh_all(reload_transcripts=False)
            set_toast(f"✗ {msg}", "err", 6.0)

    def do_create_new(
        custom_label: str,
        workspace_raw: str,
        init_prompt: str,
        in_detached_win: bool = False,
        use_worktree: bool = False,
        auto_approve: bool = False,
    ) -> None:
        nonlocal active_pty_sock, full_redraw, pty_unsubmitted_chars, last_pty_esc_ts
        ws = os.path.expanduser(workspace_raw.strip() or DEFAULT_WORKSPACE)
        if not os.path.isdir(ws):
            set_toast(f"✗ Directory not found: {ws}", "err", 5.0)
            return

        prov = vs.new_provider if vs.new_provider in ("agy", "claude", "codex", "pi") else "agy"
        label = custom_label.strip() or f"New {prov} Session"
        wt_note = ""
        if use_worktree:
            ok_wt, wt_or_err, wt_branch = create_git_worktree(ws, label)
            if not ok_wt:
                set_toast(f"✗ Git worktree failed: {wt_or_err}", "err", 5.5)
                return
            ws = wt_or_err
            wt_note = f" [worktree {wt_branch}]"
        prompt_clean = init_prompt.strip()
        pw, ph = _current_pty_dims()

        ok, sock_or_err, short_key = spawn_pty_daemon(
            conversation_id=None,
            title=label,
            workspace=ws,
            provider=prov,
            initial_prompt=prompt_clean,
            cols=pw,
            rows=ph,
            auto_approve=auto_approve,
        )
        if not ok:
            set_toast(f"✗ Failed to spawn {prov} PTY: {sock_or_err}", "err", 6.0)
            return

        if auto_approve:
            state.auto_approve.add(short_key)

        state.set_custom_name(short_key, label)
        state.workspaces[short_key] = ws
        state.engaged_ts[short_key] = time.time()
        if vs.engaged_mru is None:
            vs.engaged_mru = [short_key]
        else:
            vs.engaged_mru = [short_key] + [x for x in vs.engaged_mru if x != short_key][:48]
        if vs.stage_fixed_cids is not None and short_key not in vs.stage_fixed_cids:
            first_unpinned = next(
                (i for i, cid_k in enumerate(vs.stage_fixed_cids) if cid_k not in state.pinned_slots),
                len(vs.stage_fixed_cids),
            )
            vs.stage_fixed_cids.insert(first_unpinned, short_key)
        vs.top_left_cid = short_key
        state.save()

        if in_detached_win:
            open_in_terminal_window(
                conversation_id=None,
                title=label,
                workspace=ws,
                mux_override=short_key,
                focus=True,
                provider=prov,
                sock_override=sock_or_err,
            )
            time.sleep(0.08)
            list_live_sessions(force=True)
            refresh_all(reload_transcripts=False, keep_cid=short_key)
            vis_now = _filter_sessions(all_sessions, vs, state.pinned_slots)
            new_idx = next((i for i, s in enumerate(vis_now) if s.short_id == short_session_key(short_key) or s.conversation_id == short_key), 0)
            vs.selected_idx = new_idx
            vs.follow_selection = True
            set_toast(f"↗ Launched new {prov} session '{label}'{wt_note} in detached window", "ok", 3.8)
            return

        list_live_sessions(force=True)
        refresh_all(reload_transcripts=False, keep_cid=short_key)
        vis_now = _filter_sessions(all_sessions, vs, state.pinned_slots)
        new_idx = next((i for i, s in enumerate(vis_now) if s.short_id == short_key[:8] or s.conversation_id == short_key), 0)
        vs.selected_idx = new_idx
        vs.follow_selection = True
        vs.view_mode = "stage"
        stage_visit_cid = short_key
        stage_visit_engaged = True
        stage_opened_was_completed = False
        last_stage_switch_or_resize_mono = time.monotonic()
        vs.stage_scroll = 0
        pty_unsubmitted_chars = 0
        last_pty_esc_ts = 0.0
        active_pty_sock = sock_or_err
        if pty_client.ensure_connected(sock_or_err):
            vs.pty_snap = pty_client.poll_frame(
                pw,
                ph,
                0,
                expected_cid=short_key,
                expected_provider=prov,
            )
            vs.pty_mode = "pty"
        full_redraw = True
        set_toast(f"▣ Started new embedded {prov} terminal '{label}'{wt_note} (^B Board · ⌥O Detach)", "ok", 4.0)

    def start_fork_modal(target: SessionRecord, idx: int | None = None) -> None:
        nonlocal dirty
        if idx is not None:
            vs.selected_idx = idx
        vs.input_mode = "fork_name"
        base_t = re.sub(r"\s*\(fork(?:\s+\d+)?\)\s*$", "", target.title, flags=re.IGNORECASE).strip() or target.title
        vs.input_buf = f"{base_t} (fork)"
        vs.input_buf2 = ""
        vs.fork_name_selected = True
        vs.use_worktree = False
        vs.new_auto_approve = bool(target.auto_approve or (target.conversation_id in state.auto_approve))
        vs.fork_provider = target.provider
        dirty = True

    def do_fork_session(
        parent: SessionRecord,
        fork_label: str,
        first_task: str,
        open_detached: bool = True,
        use_worktree: bool = False,
        target_provider: str = "",
        auto_approve: bool = False,
    ) -> None:
        nonlocal active_pty_sock, full_redraw, pty_unsubmitted_chars, last_pty_esc_ts
        from .pty_daemon import resolve_live_pty_conversation_id

        eff_target_prov = (
            target_provider
            if target_provider in ("agy", "claude", "codex", "pi")
            else parent.provider
        )
        is_cross_prov = eff_target_prov != parent.provider
        clean_lbl = fork_label.strip() or f"{parent.title} (fork)"
        clean_task = first_task.strip()
        fork_ws = parent.workspace
        wt_note = ""
        if use_worktree:
            ok_wt, wt_or_err, wt_branch = create_git_worktree(parent.workspace, clean_lbl)
            if not ok_wt:
                set_toast(f"✗ Git worktree failed: {wt_or_err}", "err", 5.5)
                return
            fork_ws = wt_or_err
            wt_note = f" [{wt_branch}]"
        prov_note = f" [{parent.provider}→{eff_target_prov}]" if is_cross_prov else ""
        pw, ph = _current_pty_dims()
        eff_parent_cid = parent.conversation_id
        if (
            vs.view_mode == "stage"
            and vs.pty_snap is not None
            and getattr(vs.pty_snap, "ok", False)
            and len(str(getattr(vs.pty_snap, "cid", "") or "")) >= 16
            and not str(vs.pty_snap.cid).startswith(("new", "frk"))
        ):
            eff_parent_cid = str(vs.pty_snap.cid)
        elif eff_parent_cid and not eff_parent_cid.startswith(("new", "frk")):
            eff_parent_cid = resolve_live_pty_conversation_id(eff_parent_cid, provider=parent.provider) or eff_parent_cid

        seed_rec = parent
        if eff_parent_cid != parent.conversation_id:
            seed_rec = next((s for s in all_sessions if s.conversation_id == eff_parent_cid), parent)
        agy_seed = (
            build_agy_fork_seed(seed_rec, extra_instruction=clean_task, target_provider=eff_target_prov)
            if (is_cross_prov or parent.provider in ("agy", "codex", "pi"))
            else ""
        )

        ok, sock_or_err, fork_key = fork_session_into_pty(
            parent_cid=eff_parent_cid,
            title=clean_lbl,
            workspace=fork_ws,
            provider=parent.provider,
            initial_prompt=clean_task,
            locked_agy_seed=agy_seed,
            open_detached=open_detached,
            cols=pw,
            rows=ph,
            parent_title=parent.title,
            parent_is_busy=bool(parent.is_thinking or parent.sending_prompt),
            parent_workspace=parent.workspace,
            target_provider=eff_target_prov,
            auto_approve=auto_approve,
        )
        if not ok:
            set_toast(f"✗ Fork failed: {sock_or_err}", "err", 5.5)
            return

        if auto_approve:
            state.auto_approve.add(fork_key)

        state.set_custom_name(fork_key, clean_lbl)
        state.workspaces[fork_key] = fork_ws
        state.engaged_ts[fork_key] = time.time()
        if vs.engaged_mru is None:
            vs.engaged_mru = [fork_key]
        else:
            vs.engaged_mru = [fork_key] + [x for x in vs.engaged_mru if x != fork_key][:48]
        if vs.stage_fixed_cids is not None and fork_key not in vs.stage_fixed_cids:
            first_unpinned = next(
                (i for i, cid_k in enumerate(vs.stage_fixed_cids) if cid_k not in state.pinned_slots),
                len(vs.stage_fixed_cids),
            )
            vs.stage_fixed_cids.insert(first_unpinned, fork_key)
        was_in_stage = vs.view_mode == "stage"
        # Put the new fork right in the Top-Left `↺ LAST` slot on the Left Rail so it's immediately visible in ags
        # while keeping your active main session right in front of you undisturbed!
        vs.top_left_cid = fork_key if (open_detached or not was_in_stage) else parent.conversation_id
        state.save()
        list_live_sessions(force=True)
        keep_after_fork = parent.conversation_id if open_detached else fork_key
        refresh_all(reload_transcripts=False, keep_cid=keep_after_fork)

        vis_now = _filter_sessions(all_sessions, vs, state.pinned_slots)
        if open_detached:
            p_idx = next(
                (i for i, s in enumerate(vis_now) if s.conversation_id == parent.conversation_id),
                vs.selected_idx,
            )
            vs.selected_idx = p_idx
            full_redraw = True
            set_toast(
                f"├ Opened fork '{clean_lbl}'{prov_note}{wt_note} in new window + ags — '{parent.title}' undisturbed",
                "ok",
                4.2,
            )
            return

        f_idx = next(
            (i for i, s in enumerate(vis_now) if s.short_id == short_session_key(fork_key) or s.conversation_id == fork_key),
            0,
        )
        vs.selected_idx = f_idx
        vs.follow_selection = True

        vs.view_mode = "stage"
        stage_visit_cid = fork_key
        stage_visit_engaged = True
        stage_opened_was_completed = False
        last_stage_switch_or_resize_mono = time.monotonic()
        vs.stage_scroll = 0
        pty_unsubmitted_chars = 0
        last_pty_esc_ts = 0.0
        active_pty_sock = sock_or_err
        if pty_client.ensure_connected(sock_or_err):
            vs.pty_snap = pty_client.poll_frame(
                pw,
                ph,
                0,
                expected_cid=fork_key,
                expected_provider=eff_target_prov,
            )
            vs.pty_mode = "pty"
        full_redraw = True
        set_toast(f"├ Forked '{parent.title}' → '{clean_lbl}'{prov_note}{wt_note} (^B to return to Session Board)", "ok", 4.0)

    def open_prompt_modal(target: SessionRecord, answer_mode: bool = False) -> None:
        nonlocal dirty
        vs.input_mode = "answer" if answer_mode else "prompt"
        vs.input_buf = ""
        vs.option_idx = 0 if (answer_mode and target.question_options) else -1
        dirty = True

    def submit_prompt_or_answer(target: SessionRecord, open_in_tab: bool = False, forced_opt_idx: int | None = None) -> None:
        is_ans = vs.input_mode == "answer"
        opts = target.question_options if is_ans else []
        chosen_opt = forced_opt_idx if forced_opt_idx is not None else vs.option_idx
        typed = vs.input_buf.strip()

        chosen_text = typed
        opt_idx_for_tool: int | None = None
        if not chosen_text and is_ans and opts and 0 <= chosen_opt < len(opts):
            chosen_text = opts[chosen_opt]
            opt_idx_for_tool = chosen_opt

        if not chosen_text:
            set_toast("✗ Type a message (or select an option) first", "warn", 3.5)
            return

        vs.input_mode = ""
        vs.input_buf = ""
        vs.option_idx = -1

        cid = target.conversation_id
        atts_to_send = (vs.attachments or {}).pop(cid, []) if vs.attachments else []
        state.disabled.discard(cid)
        state.workspaces[cid] = target.workspace
        _record_user_engagement(target)

        ok, msg = dispatch_prompt_or_answer(
            bg_manager=bg_manager,
            conversation_id=cid,
            title=target.title,
            workspace=target.workspace,
            text=chosen_text,
            open_in_tab=open_in_tab,
            option_index=opt_idx_for_tool,
            is_tool_question=(target.question_kind == "tool"),
            provider=target.provider,
            attachments=atts_to_send,
        )
        if ok:
            target.last_user = chosen_text[:240]
            if bg_manager.is_running(cid):
                target.sending_prompt = True
                target.is_thinking = True
                target.thinking_headline = "Thinking…"
                target.pending_question = ""
            refresh_all(reload_transcripts=False)
            set_toast(f"✻ {msg}", "ok", 5.0)
        else:
            refresh_all(reload_transcripts=False)
            set_toast(f"✗ {msg}", "err", 6.0)

    def do_kill_and_archive(target: SessionRecord) -> None:
        """Kill a session (if running), unpin if needed, and move it off the Board into the Archive Vault
        — OR restore an archived session back onto the active Board!
        Requires a 2nd `d` confirmation within 4s if the session is LIVE (preventing accidental work loss!).
        """
        nonlocal full_redraw, pending_kill_cid, pending_kill_ts
        cid = target.conversation_id
        if vs.show_archive or target.is_archived:
            pending_kill_cid = ""
            now_r = time.time()
            state.archived.discard(cid)
            state.disabled.discard(cid)
            state.engaged_ts[cid] = now_r
            target.last_engaged_ts = now_r
            state.save()
            refresh_all(reload_transcripts=False, keep_cid=cid if not vs.show_archive else None)
            full_redraw = True
            set_toast(
                f"↺ Restored '{target.title}' to the active Board (press 'z' for Board, or Enter to launch terminal)",
                "ok",
                3.8,
            )
            return

        # Safety confirmation before killing any LIVE running session!
        now_k = time.monotonic()
        if (target.is_live or target.sending_prompt or target.is_thinking) and not (
            pending_kill_cid == cid and (now_k - pending_kill_ts) <= 4.5
        ):
            pending_kill_cid = cid
            pending_kill_ts = now_k
            busy_warn = " (CURRENTLY WORKING!)" if (target.is_thinking or target.sending_prompt) else ""
            set_toast(
                f"! '{target.title}' is LIVE{busy_warn} — press 'd' (or click ⊘) again within 4s to confirm Kill & Archive",
                "warn",
                4.5,
            )
            return
        pending_kill_cid = ""

        killed, backend_used = kill_session(cid, bg_manager=bg_manager)
        state.archived.add(cid)
        state.disabled.discard(cid)
        state.boot_enabled.discard(cid)
        was_pinned = cid in state.pinned_slots
        if was_pinned:
            state.pinned_slots.pop(cid, None)
            state.pinned_slots = normalize_pinned_order(state.pinned_slots)
            target.pinned_slot = -1
        state.save()
        # Safe Git worktree auto-prune if this session owned an isolated `ags` worktree with 0 uncommitted files
        wt_prune_note = ""
        if target.workspace:
            t_ws_real = os.path.realpath(target.workspace)
            shared_ws = any(
                s.conversation_id != cid
                and not s.is_archived
                and s.workspace
                and os.path.realpath(s.workspace) == t_ws_real
                for s in all_sessions
            )
            if not shared_ws:
                pruned_wt, wt_msg = prune_clean_ags_worktree(target.workspace)
                if pruned_wt or "kept worktree" in wt_msg:
                    wt_prune_note = f" · {wt_msg}"
        if vs.view_mode == "stage":
            exit_stage(_filter_sessions(all_sessions, vs, state.pinned_slots))
        else:
            refresh_all(reload_transcripts=False)
            full_redraw = True
        pin_note = " (unpinned)" if was_pinned else ""
        if killed:
            set_toast(
                f"⊘ Killed {backend_used} & archived '{target.title}'{pin_note}{wt_prune_note} ('z' to view)",
                "warn",
                4.5,
            )
        else:
            set_toast(
                f"⊘ Archived '{target.title}'{pin_note}{wt_prune_note} ('z' to view / restore)",
                "warn",
                4.0,
            )

    def do_toggle_boot(target: SessionRecord) -> None:
        cid = target.conversation_id
        if cid in state.boot_enabled:
            state.boot_enabled.discard(cid)
            state.save()
            refresh_all(reload_transcripts=False)
            set_toast(f"✦ Removed '{target.title}' from Boot Restore", "warn")
        else:
            state.disabled.discard(cid)
            state.boot_enabled.add(cid)
            state.workspaces[cid] = target.workspace
            state.save()
            refresh_all(reload_transcripts=False)
            set_toast(f"✦ Added '{target.title}' to 1-Click Boot Restore", "ok")

    def do_boot_restore() -> None:
        nonlocal prev_grid
        from .pty_daemon import spawn_pty_daemon

        live = list_live_sessions(force=True)
        pw, ph = _current_pty_dims()
        # Wake ALL pinned sessions (in pin order #1..#N) + any `✦` boot-enabled sessions straight into embedded PTYs!
        candidates = [
            s
            for s in all_sessions
            if (s.pinned_slot >= 0 or s.conversation_id in state.boot_enabled) and not s.disabled
        ]
        if not candidates:
            candidates = [s for s in all_sessions if not s.disabled and not s.is_archived][:4]
            for s in candidates:
                state.boot_enabled.add(s.conversation_id)
            state.save()

        to_spawn = [s for s in candidates if s.short_id not in live]
        already_live = len(candidates) - len(to_spawn)

        if not to_spawn:
            refresh_all(reload_transcripts=False)
            set_toast(f"✦ All {already_live} pinned / boot sessions are already live!", "ok", 3.4)
            return

        spawned = 0
        errs = 0
        for i, s in enumerate(to_spawn, start=1):
            set_toast(f"✦ Restoring ({i}/{len(to_spawn)}) docked in ags: {s.title[:26]}…", "warn")
            term_sz = shutil.get_terminal_size((120, 36))
            vis_now = _filter_sessions(all_sessions, vs, state.pinned_slots)
            canv, _, _ = render_frame(term_sz.columns, term_sz.lines, vis_now, all_sessions, vs)
            ansi_bytes, prev_grid = canv.render_ansi_diff_cells(prev_grid, full=False)
            _write_stdout_atomic(stdout_fd, ansi_bytes)

            ok, _sock, _key = spawn_pty_daemon(
                conversation_id=s.conversation_id,
                title=s.title,
                workspace=s.workspace,
                provider=s.provider,
                cols=pw,
                rows=ph,
                wait_ready=False,
            )
            if ok:
                spawned += 1
                state.workspaces[s.conversation_id] = s.workspace
            else:
                errs += 1
            if i < len(to_spawn):
                time.sleep(0.18)

        list_live_sessions(force=True)
        refresh_all(reload_transcripts=False)
        state.save()
        if errs:
            set_toast(f"✦ Woke {spawned} session(s) in ags ({errs} failed, {already_live} already live)", "warn", 5.0)
        else:
            set_toast(
                f"✦ Woke {spawned} pinned/boot session(s) docked inside ags!"
                + (f" ({already_live} already live)" if already_live else ""),
                "ok",
                5.0,
            )

    def dispatch_action(action: str, payload, visible: list[SessionRecord]) -> None:
        nonlocal dirty
        cur = visible[vs.selected_idx] if visible and 0 <= vs.selected_idx < len(visible) else None

        if action == "toggle_view":
            if vs.view_mode == "stage":
                exit_stage(visible)
            elif vs.view_mode == "grid":
                vs.view_mode = "constellation"
                vs.prev_overview_mode = "constellation"
                dirty = True
            else:
                vs.view_mode = "grid"
                vs.prev_overview_mode = "grid"
                dirty = True
        elif action == "enter_stage":
            enter_stage_for(vs.selected_idx, visible)
        elif action == "exit_stage":
            exit_stage(visible)
        elif action == "stage_prev_session":
            if visible:
                enter_stage_for((vs.selected_idx - 1) % len(visible), visible)
        elif action == "stage_next_session":
            if visible:
                enter_stage_for((vs.selected_idx + 1) % len(visible), visible)
        elif action == "copy_terminal_text":
            do_copy_terminal_or_reply(cur)
        elif action == "copy_resume_cmd":
            target_r = (
                visible[payload]
                if (isinstance(payload, int) and 0 <= payload < len(visible))
                else cur
            )
            if target_r is not None:
                from .pty_daemon import resolve_live_pty_conversation_id

                cid_r = (target_r.conversation_id or "").strip()
                if (
                    vs.view_mode == "stage"
                    and cur is not None
                    and target_r.conversation_id == cur.conversation_id
                    and vs.pty_snap is not None
                    and len(str(getattr(vs.pty_snap, "cid", "") or "")) >= 16
                    and not str(vs.pty_snap.cid).startswith(("new", "frk"))
                ):
                    cid_r = str(vs.pty_snap.cid)
                elif cid_r and not cid_r.startswith(("new", "frk")):
                    cid_r = resolve_live_pty_conversation_id(cid_r, provider=target_r.provider) or cid_r
                if not cid_r or cid_r.startswith(("new", "frk")):
                    rcmd = f"ags resume {target_r.short_id}"
                elif target_r.provider == "claude":
                    rcmd = f"claude -r {cid_r}"
                elif target_r.provider == "codex":
                    rcmd = f"codex resume {cid_r}"
                elif target_r.provider == "pi":
                    rcmd = f"pi --session {cid_r}"
                else:
                    rcmd = f"/resume {cid_r}"
                if _copy_to_clipboard(rcmd):
                    set_toast(f"✓ Copied '{rcmd}' to clipboard", "ok", 3.2)
        elif action == "toggle_stage_zoom":
            vs.stage_zoom = not vs.stage_zoom
            dirty = True
        elif action == "dock_into_ags" and cur is not None:
            connect_or_spawn_embedded_pty(cur, force_pull=True)
        elif action == "start_fork" and cur is not None:
            start_fork_modal(cur, vs.selected_idx)
        elif action == "card_fork" and isinstance(payload, int) and 0 <= payload < len(visible):
            start_fork_modal(visible[payload], payload)
        elif action == "cycle_provider_filter":
            order = ("all", "agy", "claude", "codex", "pi")
            cur_pf = vs.provider_filter if vs.provider_filter in order else "all"
            vs.provider_filter = order[(order.index(cur_pf) + 1) % len(order)]
            vs.selected_idx = 0
            vs.scroll_row = 0
            vs.follow_selection = True
            set_toast(f"Filter: {vs.provider_filter.upper()} sessions", "ok", 2.2)
        elif action == "cycle_board_cards":
            presets = (4, 6, 9, 12)
            cur_i = presets.index(vs.board_cards) if vs.board_cards in presets else 1
            set_board_zoom(presets[(cur_i + 1) % len(presets)])
        elif action == "set_new_provider" and payload in ("agy", "claude", "codex", "pi"):
            vs.new_provider = payload
            dirty = True
        elif action == "set_fork_provider" and payload in ("agy", "claude", "codex", "pi"):
            vs.fork_provider = payload
            dirty = True
        elif action == "toggle_worktree":
            vs.use_worktree = not vs.use_worktree
            dirty = True
        elif action == "toggle_modal_auto_approve":
            vs.new_auto_approve = not vs.new_auto_approve
            dirty = True
        elif action == "toggle_auto_approve":
            do_toggle_auto_approve(cur)
        elif action == "card_toggle_auto" and isinstance(payload, int) and 0 <= payload < len(visible):
            vs.selected_idx = payload
            do_toggle_auto_approve(visible[payload])
        elif action == "reorder_session_up":
            if isinstance(payload, int) and 0 <= payload < len(visible):
                vs.selected_idx = payload
            do_reorder_session(-1, visible)
        elif action == "reorder_session_down":
            if isinstance(payload, int) and 0 <= payload < len(visible):
                vs.selected_idx = payload
            do_reorder_session(+1, visible)
        elif action == "cycle_notify_mode":
            do_cycle_notify_mode()
        elif action == "start_attach" and cur is not None:
            open_attach_modal(cur)
        elif action == "remove_attachment" and cur is not None and isinstance(payload, int):
            if vs.attachments and cur.conversation_id in vs.attachments:
                lst = vs.attachments[cur.conversation_id]
                if 0 <= payload < len(lst):
                    removed = os.path.basename(lst.pop(payload))
                    if not lst:
                        vs.attachments.pop(cur.conversation_id, None)
                    set_toast(f"Removed attachment '{removed}'", "warn", 2.4)
                    dirty = True
        elif action == "open_window" and cur is not None:
            if not cur.is_live:
                set_toast(
                    f"○ '{cur.title}' is closed — press Enter to inspect here, or Shift+O to reopen in Terminal",
                    "warn",
                    3.8,
                )
            else:
                init_p = vs.stage_input.strip() if vs.view_mode == "stage" else None
                if vs.view_mode == "stage" and init_p:
                    vs.stage_input = ""
                do_open_window(cur, initial_prompt=init_p or None)
        elif action == "reopen_window" and cur is not None:
            init_p = vs.stage_input.strip() if vs.view_mode == "stage" else None
            if vs.view_mode == "stage" and init_p:
                vs.stage_input = ""
            do_open_window(cur, initial_prompt=init_p or None)
        elif action == "open_tab" and cur is not None:
            init_p = vs.stage_input.strip() if vs.view_mode == "stage" else None
            if vs.view_mode == "stage" and init_p:
                vs.stage_input = ""
            do_open_tab(cur, initial_prompt=init_p or None)
        elif action == "boot_restore":
            do_boot_restore()
        elif action == "new_session":
            vs.input_mode = "new_provider"
            vs.input_buf = ""
            vs.input_buf2 = cur.workspace if cur else DEFAULT_WORKSPACE
            vs.input_buf3 = ""
            vs.use_worktree = False
            vs.new_auto_approve = False
            dirty = True
        elif action in ("toggle_archive", "toggle_hide_disabled"):
            vs.show_archive = not vs.show_archive
            if vs.view_mode == "stage":
                exit_stage(visible)
            vs.selected_idx = 0
            vs.scroll_row = 0
            vs.follow_selection = True
            full_redraw = True
            dirty = True
            n_arch = sum(1 for s in all_sessions if s.is_archived)
            set_toast(
                f"⊘ Viewing Archive Vault ({n_arch} killed / >72h inactive chats) — 'd' restore, 'f' pin, 'z'/Esc back"
                if vs.show_archive
                else "▣ Back on Active Session Board (Pinned + <72h active chats)",
                "ok",
                3.5,
            )
        elif action == "kill_archive_current" and cur is not None:
            do_kill_and_archive(cur)
        elif action == "toggle_only_open":
            vs.only_open_windows = not vs.only_open_windows
            state.show_closed = not vs.only_open_windows
            state.save()
            vs.selected_idx = 0
            vs.scroll_row = 0
            vs.follow_selection = True
            set_toast(
                "⤢ Hiding dead/closed chats — showing ONLY live active sessions"
                if vs.only_open_windows
                else "○ Showing closed historical chats too (dim '○ CLOSED') — press 'w' to hide",
                "ok",
                3.2,
            )
        elif action == "jump_to_decision":
            target_dcid = str(payload or vs.toast_cid or "").strip()
            jump_i = -1
            if target_dcid:
                for vi, vs_s in enumerate(visible):
                    if vs_s.conversation_id == target_dcid or vs_s.short_id == short_session_key(target_dcid):
                        jump_i = vi
                        break
            if jump_i < 0:
                for vi, vs_s in enumerate(visible):
                    if vs_s.needs_decision and vs_s.is_live and not vs_s.disabled:
                        jump_i = vi
                        break
            if jump_i >= 0:
                enter_stage_for(jump_i, visible)
                set_toast(f"◆ Opened [{jump_i + 1}] '{visible[jump_i].title}' awaiting your decision", "decision", 3.2, visible[jump_i].conversation_id)
        elif action == "toggle_only_questions":
            waiting_idxs = [
                vi for vi, vs_s in enumerate(visible)
                if vs_s.needs_decision and vs_s.is_live and not vs_s.disabled
            ]
            if vs.view_mode == "stage" and waiting_idxs:
                nxt_wi = next((wi for wi in waiting_idxs if wi > vs.selected_idx), waiting_idxs[0])
                enter_stage_for(nxt_wi, visible)
                set_toast(
                    f"◆ Jumped to [{nxt_wi + 1}] '{visible[nxt_wi].title}'",
                    "decision",
                    3.0,
                    visible[nxt_wi].conversation_id,
                )
            else:
                vs.only_questions = not vs.only_questions
                vs.selected_idx = 0
                vs.scroll_row = 0
                vs.follow_selection = True
                set_toast(
                    "◆ Filtering to sessions waiting on your decision/question"
                    if vs.only_questions
                    else "✓ Showing all sessions",
                    "ok",
                    2.5,
                )
        elif action == "start_search":
            vs.input_mode = "search"
            vs.input_buf = vs.search_query
            dirty = True
        elif action == "clear_search":
            vs.search_query = ""
            vs.selected_idx = 0
            vs.scroll_row = 0
            vs.follow_selection = True
            dirty = True
        elif action == "toggle_help":
            vs.input_mode = "" if vs.input_mode == "help" else "help"
            dirty = True
        elif action == "page_prev":
            vs.selected_idx = max(0, vs.selected_idx - 8)
            dirty = True
        elif action == "page_next":
            if visible:
                vs.selected_idx = min(len(visible) - 1, vs.selected_idx + 8)
            dirty = True
        elif action == "select_card" and isinstance(payload, int) and 0 <= payload < len(visible):
            vs.selected_idx = payload
            dirty = True
        elif action == "stage_pick_card" and isinstance(payload, int) and 0 <= payload < len(visible):
            if vs.view_mode == "stage" and payload == vs.selected_idx:
                return
            enter_stage_for(payload, visible, record_engagement=False)
        elif action == "stage_pick_option" and isinstance(payload, int) and cur is not None:
            submit_stage_command(cur, visible, forced_opt_idx=payload)
        elif action == "stage_scroll_bottom":
            vs.stage_scroll = 0
            dirty = True
        elif action == "side_rail_prev":
            vs.side_scroll = max(0, vs.side_scroll - 2)
            dirty = True
        elif action == "side_rail_next":
            vs.side_scroll += 2
            dirty = True
        elif action == "card_stage" and isinstance(payload, int) and 0 <= payload < len(visible):
            enter_stage_for(payload, visible, record_engagement=False)
        elif action == "card_window" and isinstance(payload, int) and 0 <= payload < len(visible):
            vs.selected_idx = payload
            target_w = visible[payload]
            if target_w.is_live:
                do_open_window(target_w)
            else:
                set_toast(
                    f"○ '{target_w.title}' is closed — click [▶ Peek] to inspect, or [↻ Reopen] (Shift+O) to revive",
                    "warn",
                    3.8,
                )
        elif action == "card_reopen" and isinstance(payload, int) and 0 <= payload < len(visible):
            vs.selected_idx = payload
            do_open_window(visible[payload])
        elif action == "card_resume" and isinstance(payload, int) and 0 <= payload < len(visible):
            vs.selected_idx = payload
            do_open_tab(visible[payload])
        elif action == "card_prompt" and isinstance(payload, int) and 0 <= payload < len(visible):
            vs.selected_idx = payload
            open_prompt_modal(visible[payload], answer_mode=False)
        elif action == "card_answer" and isinstance(payload, int) and 0 <= payload < len(visible):
            vs.selected_idx = payload
            open_prompt_modal(visible[payload], answer_mode=True)
        elif action == "start_prompt" and cur is not None:
            open_prompt_modal(cur, answer_mode=False)
        elif action == "start_answer" and cur is not None:
            open_prompt_modal(cur, answer_mode=True)
        elif action == "card_toggle_seen" and isinstance(payload, int) and 0 <= payload < len(visible):
            vs.selected_idx = payload
            do_toggle_seen(visible[payload])
        elif action == "card_toggle_pin" and isinstance(payload, int) and 0 <= payload < len(visible):
            do_toggle_pin(payload, visible)
        elif action == "toggle_pin_current" and cur is not None:
            do_toggle_pin(vs.selected_idx, visible)
        elif action == "card_rename" and isinstance(payload, int) and 0 <= payload < len(visible):
            start_inline_rename(visible[payload], payload)
        elif action == "card_toggle_disable" and isinstance(payload, int) and 0 <= payload < len(visible):
            vs.selected_idx = payload
            do_kill_and_archive(visible[payload])
        elif action == "card_toggle_boot" and isinstance(payload, int) and 0 <= payload < len(visible):
            vs.selected_idx = payload
            do_toggle_boot(visible[payload])
        elif action == "start_rename" and cur is not None:
            start_inline_rename(cur, vs.selected_idx)

    try:
        with TerminalGuard() as guard:
            running = True
            while running:
                now_mono = time.monotonic()
                cur_term_sz = shutil.get_terminal_size((120, 36))
                if cur_term_sz != last_polled_term_sz:
                    last_polled_term_sz = cur_term_sz
                    resized = True
                if resized:
                    resized = False
                    last_stage_switch_or_resize_mono = now_mono
                    _clear_selection()
                    prev_grid = None
                    full_redraw = True
                    dirty = True

                if vs.toast_msg and now_mono >= toast_expire:
                    vs.toast_msg = ""
                    dirty = True

                completed_jobs = bg_manager.poll_finished()
                if completed_jobs:
                    for done_job, done_rc, _ in completed_jobs:
                        if done_rc == 0:
                            state.seen_ts.pop(done_job.conversation_id, None)
                    state.save()
                    refresh_all(reload_transcripts=True)
                    job, rc, err_snip = completed_jobs[-1]
                    if rc == 0:
                        send_completion_notification(job.title, "Completed background prompt turn", mode=state.notify_mode)
                        set_toast(f"✓ Completed task on '{job.title}'!", "ok", 5.5)
                    else:
                        set_toast(f"✗ Prompt error on '{job.title}': {err_snip or f'exit {rc}'}", "err", 6.5)

                live_stage_active = bool(vs.view_mode == "stage" and active_pty_sock)
                any_thinking = bg_manager.active_count() > 0 or any(s.is_thinking for s in all_sessions)
                any_decision = any(s.needs_decision and s.is_live and not s.disabled for s in all_sessions)
                # In live Stage with Full Zoom (or narrow window without side rails), skip useless 4Hz card spinner redraws!
                stage_shows_rails = (not vs.stage_zoom) and shutil.get_terminal_size((120, 36)).columns >= 88
                need_spinner_tick = (any_thinking or any_decision) and ((not live_stage_active) or stage_shows_rails or any_decision)
                anim_cadence = 0.36 if any_thinking else 0.55
                if need_spinner_tick and (now_mono - last_anim_step) >= anim_cadence:
                    last_anim_step = now_mono
                    vs.anim_tick = (vs.anim_tick + 1) % 64
                    for s in all_sessions:
                        if s.sending_prompt:
                            job = bg_manager.jobs.get(s.conversation_id)
                            if job:
                                s.active_turn_elapsed = max(0.0, time.time() - job.started_at)
                    dirty = True

                # Responsive background refresh cadence (light JSON check takes <0.5ms, heavy SQLite reload every 5-12s)
                typing_active = live_stage_active and (now_mono - last_pty_keystroke_mono) < 2.2
                poll_interval = (1.8 if (any_thinking or any_decision) else 3.0) if live_stage_active else (1.8 if (any_thinking or any_decision) else 3.2)
                if (not typing_active) and (now_mono - last_bg_poll >= poll_interval):
                    last_bg_poll = now_mono
                    heavy_interval = (6.0 if (any_thinking or any_decision) else 12.0) if live_stage_active else (4.5 if (any_thinking or any_decision) else 8.5)
                    do_heavy_reload = (now_mono - last_heavy_reload_mono) >= heavy_interval
                    if do_heavy_reload:
                        last_heavy_reload_mono = now_mono
                    old_sig = [
                        (
                            s.conversation_id,
                            s.is_live,
                            s.sending_prompt,
                            s.is_thinking,
                            s.session_state,
                            s.pending_question,
                            s.needs_decision,
                            s.active_subagents,
                            s.auto_approve,
                        )
                        for s in all_sessions
                    ]
                    was_dirty = dirty
                    refresh_all(reload_transcripts=do_heavy_reload)
                    # Auto-dock any external terminal windows queued via `confirm_dock` once their turn + subagents finish!
                    if vs.pending_auto_dock_cids:
                        for s_qd in list(all_sessions):
                            if s_qd.conversation_id not in vs.pending_auto_dock_cids:
                                continue
                            if not (s_qd.sending_prompt or s_qd.is_thinking or s_qd.active_subagents > 0):
                                vs.pending_auto_dock_cids.discard(s_qd.conversation_id)
                                is_own_q = bool(
                                    (my_own_tty and s_qd.mux_tty and s_qd.mux_tty == my_own_tty)
                                    or (my_own_cid and s_qd.conversation_id == my_own_cid)
                                )
                                if not is_own_q and s_qd.is_live and s_qd.mux_backend != "pty":
                                    pw_q, ph_q = _current_pty_dims()
                                    ok_qd, sock_qd, _ = ensure_embedded_session(
                                        conversation_id=s_qd.conversation_id,
                                        title=s_qd.title,
                                        workspace=s_qd.workspace,
                                        provider=s_qd.provider,
                                        cols=pw_q,
                                        rows=ph_q,
                                        pull_external=True,
                                        auto_approve=bool(s_qd.auto_approve or (s_qd.conversation_id in state.auto_approve)),
                                    )
                                    refresh_all(reload_transcripts=False)
                                    if ok_qd:
                                        if (
                                            vs.view_mode == "stage"
                                            and visible
                                            and 0 <= vs.selected_idx < len(visible)
                                            and visible[vs.selected_idx].conversation_id == s_qd.conversation_id
                                        ):
                                            active_pty_sock = sock_qd
                                        set_toast(f"▣ Auto-docked '{s_qd.title}' into ags now that its work finished!", "ok", 4.5)
                                        was_dirty = True
                    # Detect background busy->completed or newly surfaced questions for instant user alerts!
                    cur_vis_chk = _filter_sessions(all_sessions, vs, state.pinned_slots)
                    focused_stage_cid = (
                        cur_vis_chk[vs.selected_idx].conversation_id
                        if (live_stage_active and cur_vis_chk and 0 <= vs.selected_idx < len(cur_vis_chk))
                        else ""
                    )
                    now_busy_cids: set[str] = set()
                    now_q_cids: set[str] = set()
                    now_dec_cids: set[str] = set()
                    alerted_sess: tuple[SessionRecord, str] | None = None
                    for s_al in all_sessions:
                        if s_al.disabled or s_al.is_archived:
                            continue
                        scid = s_al.conversation_id
                        is_b = bool(s_al.is_thinking or s_al.sending_prompt or s_al.session_state == "busy")
                        if is_b and not s_al.needs_decision:
                            now_busy_cids.add(scid)
                        elif scid in prev_busy_cids and s_al.session_state == "completed" and not s_al.needs_decision:
                            if scid == focused_stage_cid and scid == stage_visit_cid:
                                # Turn completed while user has this chat open: mark as unengaged completed response
                                # so clicking away without sending another prompt settles it cleanly to IDLE (blue)!
                                stage_opened_was_completed = True
                                stage_visit_engaged = False
                            elif scid != focused_stage_cid and alerted_sess is None:
                                alerted_sess = (s_al, "completed")
                        if s_al.needs_decision:
                            now_dec_cids.add(scid)
                            if scid not in prev_decision_cids and scid != focused_stage_cid:
                                alerted_sess = (s_al, "decision")
                        elif s_al.pending_question:
                            now_q_cids.add(scid)
                            if scid not in prev_question_cids and scid != focused_stage_cid and alerted_sess is None:
                                alerted_sess = (s_al, "question")
                    prev_busy_cids = now_busy_cids
                    prev_question_cids = now_q_cids
                    prev_decision_cids = now_dec_cids
                    if alerted_sess is not None:
                        al_s, al_kind = alerted_sess
                        q_desc_al = al_s.decision_prompt or al_s.pending_question or "Waiting for your input"
                        sub_al = (
                            f"Decision needed: {q_desc_al[:72]}"
                            if al_kind in ("decision", "question")
                            else "Finished task & waiting for you"
                        )
                        send_completion_notification(al_s.title, sub_al, mode=state.notify_mode)
                        if state.notify_mode != "off" and not vs.input_mode:
                            if al_kind == "decision":
                                al_idx = next(
                                    (vi + 1 for vi, vs_i in enumerate(cur_vis_chk) if vs_i.conversation_id == al_s.conversation_id),
                                    0,
                                )
                                idx_pref = f"[{al_idx}] " if al_idx > 0 else ""
                                set_toast(
                                    f"◆ DECIDE {idx_pref}{al_s.title}: {q_desc_al[:36]}",
                                    "decision",
                                    7.5,
                                    target_cid=al_s.conversation_id,
                                )
                                was_dirty = True
                            elif not vs.toast_msg:
                                set_toast(
                                    f"✦ '{al_s.title}' ({al_s.provider}) {('asked a question!' if al_kind == 'question' else 'finished its turn!')}",
                                    "warn" if al_kind == "question" else "ok",
                                    4.5,
                                )
                                was_dirty = True
                    new_sig = [
                        (
                            s.conversation_id,
                            s.is_live,
                            s.sending_prompt,
                            s.is_thinking,
                            s.session_state,
                            s.pending_question,
                            s.needs_decision,
                            s.active_subagents,
                            s.auto_approve,
                        )
                        for s in all_sessions
                    ]
                    if new_sig != old_sig or vs.view_mode == "constellation":
                        dirty = True
                    else:
                        # Suppress unnecessary full-screen re-renders from background poll when nothing visually changed!
                        dirty = was_dirty

                visible = _filter_sessions(all_sessions, vs, state.pinned_slots)
                _sync_stage_selected_idx(visible)
                if visible:
                    vs.selected_idx = max(0, min(vs.selected_idx, len(visible) - 1))
                else:
                    vs.selected_idx = 0

                # Auto-attach live `pty_daemon` sockets immediately in Highlight View (NEVER drop to `^D` preview!)
                if (
                    vs.view_mode == "stage"
                    and (not active_pty_sock or vs.pty_snap is None or not getattr(vs.pty_snap, "ok", False))
                    and visible
                    and 0 <= vs.selected_idx < len(visible)
                    and (now_mono - last_auto_attach_mono) >= 0.45
                ):
                    cur_auto = visible[vs.selected_idx]
                    cand_auto_sock = TABS_DIR / f"{cur_auto.short_id}.sock"
                    if cand_auto_sock.exists() and _is_pty_daemon_alive(str(cand_auto_sock)):
                        last_auto_attach_mono = now_mono
                        active_pty_sock = str(cand_auto_sock)
                        cur_auto.is_live = True
                        cur_auto.mux_backend = "pty"
                        dirty = True

                # Continuous edge auto-scroll while drag-selecting text inside Embedded Terminal (both down & up!)
                if (
                    vs.view_mode == "stage"
                    and vs.sel_dragging
                    and sel_drag_mouse is not None
                    and vs.pty_snap is not None
                    and getattr(vs.pty_snap, "ok", False)
                    and getattr(vs.pty_snap, "rle_rows", None)
                ):
                    was_det_as = bool(getattr(vs.pty_snap, "detached", False))
                    _, _, px_as, py_as, pw_as, ph_as = compute_stage_pty_geometry(
                        cur_term_sz.columns, cur_term_sz.lines, zoom_full=vs.stage_zoom, has_banner=was_det_as
                    )
                    mx_as, my_as = sel_drag_mouse
                    max_sb_as = max(0, int(getattr(vs.pty_snap, "scrollback_len", 0) or 0))
                    n_vis_as = max(1, min(ph_as, len(vs.pty_snap.rle_rows)))
                    start_doc_as = _snap_doc_start_idx(vs.pty_snap)
                    bot_doc_as = start_doc_as + n_vis_as - 1
                    start_r_as = vs.sel_start[0] if vs.sel_start is not None else start_doc_as

                    want_dir = 0  # -1 = scroll DOWN toward off=0; +1 = scroll UP toward max_sb
                    outer_edge = False
                    overshoot_rows = 1
                    if my_as >= py_as + n_vis_as and vs.stage_scroll > 0:
                        want_dir = -1
                        outer_edge = True
                        overshoot_rows = 1 + max(0, my_as - (py_as + n_vis_as))
                    elif my_as == py_as + n_vis_as - 1 and vs.stage_scroll > 0 and start_r_as < bot_doc_as:
                        want_dir = -1
                        outer_edge = False
                    elif my_as < py_as and vs.stage_scroll < max_sb_as:
                        want_dir = 1
                        outer_edge = True
                        overshoot_rows = min(5, py_as - my_as)
                    elif my_as == py_as and vs.stage_scroll < max_sb_as and start_r_as > start_doc_as:
                        want_dir = 1
                        outer_edge = False

                    if want_dir == 0:
                        sel_edge_dir = 0
                        sel_edge_enter_mono = 0.0
                        sel_edge_last_mono = 0.0
                        sel_scroll_accum = 0.0
                    else:
                        if want_dir != sel_edge_dir:
                            sel_edge_dir = want_dir
                            sel_edge_enter_mono = now_mono
                            sel_edge_last_mono = now_mono
                            sel_scroll_accum = 0.65 * float(want_dir) if outer_edge else 0.0
                        dt_as = min(0.09, max(0.0, now_mono - sel_edge_last_mono))
                        sel_edge_last_mono = now_mono
                        hold_s = max(0.0, now_mono - sel_edge_enter_mono)
                        ramp = min(1.0, hold_s / 1.5)
                        if outer_edge:
                            rate_lps = (24.0 + 6.0 * float(overshoot_rows - 1)) + (28.0 * ramp)
                            sel_scroll_accum += float(want_dir) * rate_lps * dt_as
                        elif hold_s >= 0.12:
                            rate_lps = 15.0 + (18.0 * min(1.0, (hold_s - 0.12) / 1.5))
                            sel_scroll_accum += float(want_dir) * rate_lps * dt_as
                        step_as = int(sel_scroll_accum)
                        if step_as != 0:
                            sel_scroll_accum -= float(step_as)
                            max_step = max(1, n_vis_as - 2)
                            if step_as > max_step:
                                step_as = max_step
                            elif step_as < -max_step:
                                step_as = -max_step
                            new_sc_as = max(0, min(max_sb_as, vs.stage_scroll + step_as))
                            if new_sc_as != vs.stage_scroll:
                                vs.stage_scroll = new_sc_as
                                dirty = True

                # Poll active Embedded VT100 Terminal at 30-60fps (0.025ms unchanged check!)
                if vs.view_mode == "stage" and active_pty_sock:
                    if pty_client.ensure_connected(active_pty_sock):
                        sz_p = shutil.get_terminal_size((120, 36))
                        was_det = bool(vs.pty_snap and getattr(vs.pty_snap, "detached", False))
                        _, _, px_p, py_p, p_w, p_h = compute_stage_pty_geometry(
                            sz_p.columns, sz_p.lines, zoom_full=vs.stage_zoom, has_banner=was_det
                        )
                        prev_seq = pty_client.last_snap.seq
                        prev_off = pty_client.last_snap.scroll_offset
                        prev_det = pty_client.last_snap.detached
                        cur_stage_s = (
                            visible[vs.selected_idx]
                            if (visible and 0 <= vs.selected_idx < len(visible))
                            else None
                        )
                        snap_now = pty_client.poll_frame(
                            p_w,
                            p_h,
                            vs.stage_scroll,
                            expected_cid=cur_stage_s.conversation_id if cur_stage_s else "",
                            expected_provider=cur_stage_s.provider if cur_stage_s else "",
                        )
                        if snap_now.ok:
                            vs.pty_snap = snap_now
                            vs.stage_scroll = snap_now.scroll_offset
                            vs.pty_mode = "detached" if snap_now.detached else "pty"
                            if vs.sel_dragging or (vs.sel_start is not None and vs.sel_end is not None):
                                _ingest_snap_into_sel_cache(snap_now)
                            if vs.sel_dragging and sel_drag_mouse is not None and snap_now.rle_rows:
                                synced_end = _mouse_to_doc_pos(
                                    sel_drag_mouse[0], sel_drag_mouse[1], snap_now, px_p, py_p, p_w, p_h
                                )
                                if synced_end != vs.sel_end:
                                    vs.sel_end = synced_end
                                    dirty = True
                            if (
                                snap_now.seq != prev_seq
                                or snap_now.scroll_offset != prev_off
                                or snap_now.detached != prev_det
                            ):
                                dirty = True
                            # If daemon discovered a newly minted conversation UUID (e.g. fork/new), sync focus!
                            if (
                                snap_now.cid
                                and visible
                                and 0 <= vs.selected_idx < len(visible)
                                and visible[vs.selected_idx].conversation_id.startswith(("new", "frk"))
                                and snap_now.cid != visible[vs.selected_idx].conversation_id
                            ):
                                old_k = visible[vs.selected_idx].conversation_id
                                if stage_visit_cid == old_k:
                                    stage_visit_cid = snap_now.cid
                                if vs.stage_fixed_cids is not None:
                                    vs.stage_fixed_cids = [
                                        snap_now.cid if c_k == old_k else c_k for c_k in vs.stage_fixed_cids
                                    ]
                                if old_k in state.custom_names:
                                    state.set_custom_name(snap_now.cid, state.custom_names.pop(old_k))
                                    state.save()
                                refresh_all(reload_transcripts=True, keep_cid=snap_now.cid)
                                vs.follow_selection = True
                                visible = _filter_sessions(all_sessions, vs, state.pinned_slots)
                        else:
                            # Only exit to Board if the child process genuinely exited (never on a transient socket hiccup!)
                            if not _is_pty_daemon_alive(active_pty_sock):
                                pty_client.close()
                                active_pty_sock = ""
                                vs.pty_snap = None
                                refresh_all(reload_transcripts=True)
                                exit_stage(visible)
                                set_toast("✓ Terminal session exited — returned to Board", "ok", 3.0)
                                visible = _filter_sessions(all_sessions, vs, state.pinned_slots)
                            else:
                                pty_client._drop_socket()
                    elif not _is_pty_daemon_alive(active_pty_sock):
                        active_pty_sock = ""
                        vs.pty_snap = None
                        dirty = True

                if dirty:
                    sz = shutil.get_terminal_size((120, 36))
                    last_canvas, grid_cols, grid_vis_rows = render_frame(
                        sz.columns, sz.lines, visible, all_sessions, vs
                    )
                    hw_cur: tuple[int, int] | None = None
                    if (
                        vs.view_mode == "stage"
                        and vs.input_mode == ""
                        and vs.pty_snap is not None
                        and getattr(vs.pty_snap, "ok", False)
                        and not getattr(vs.pty_snap, "detached", False)
                        and vs.pty_snap.cursor_visible
                    ):
                        _, _, px_c, py_c, pw_c, ph_c = compute_stage_pty_geometry(
                            sz.columns, sz.lines, zoom_full=vs.stage_zoom, has_banner=False
                        )
                        if 0 <= vs.pty_snap.cx < pw_c and 0 <= vs.pty_snap.cy < ph_c:
                            hw_cur = (px_c + vs.pty_snap.cx, py_c + vs.pty_snap.cy)
                    ansi_bytes, prev_grid = last_canvas.render_ansi_diff_cells(
                        prev_grid, full=full_redraw, hw_cursor=hw_cur
                    )
                    if full_redraw:
                        ansi_bytes = b"\x1b[?2004h\x1b[?1000h\x1b[?1002h\x1b[?1006h" + ansi_bytes
                    _write_stdout_atomic(stdout_fd, ansi_bytes)
                    dirty = False
                    full_redraw = False

                sel_timeout = (
                    0.026
                    if (vs.view_mode == "stage" and vs.sel_dragging)
                    else (
                        0.032
                        if (vs.view_mode == "stage" and active_pty_sock)
                        else 0.20
                    )
                )
                rdy, _, _ = select.select([guard.fd], [], [], sel_timeout)
                if not rdy:
                    continue

                batch_grid_steps = 0
                batch_side_steps = 0
                batch_stage_lines = 0
                sz_batch = shutil.get_terminal_size((120, 36))
                visible = _filter_sessions(all_sessions, vs, state.pinned_slots)
                _sync_stage_selected_idx(visible)
                for ev in _read_events(guard.fd):
                    if ev.kind != "mouse" or not (ev.btn & 96):
                        visible = _filter_sessions(all_sessions, vs, state.pinned_slots)
                        _sync_stage_selected_idx(visible)
                    cur_target = (
                        visible[vs.selected_idx]
                        if visible and 0 <= vs.selected_idx < len(visible)
                        else None
                    )

                    # 1. Modal Overlays (help, confirm_dock, prompt, answer, search, rename, new)
                    if vs.input_mode == "confirm_dock":
                        dock_target = next(
                            (s for s in all_sessions if s.conversation_id == vs.confirm_dock_cid),
                            cur_target,
                        )
                        if ev.kind == "mouse" and ev.pressed and (ev.btn & 3) == 0 and last_canvas is not None:
                            hb = last_canvas.hit_test(ev.x, ev.y)
                            if hb is not None:
                                if hb.action == "modal_cancel":
                                    vs.input_mode = ""
                                    vs.confirm_dock_cid = ""
                                    dirty = True
                                elif hb.action == "confirm_dock_queue" and dock_target is not None:
                                    if vs.pending_auto_dock_cids is None:
                                        vs.pending_auto_dock_cids = set()
                                    vs.pending_auto_dock_cids.add(dock_target.conversation_id)
                                    vs.input_mode = ""
                                    vs.confirm_dock_cid = ""
                                    set_toast(f"⏳ Queued '{dock_target.title}' to auto-dock as soon as its turn/subagents finish!", "ok", 4.0)
                                    dirty = True
                                elif hb.action == "confirm_dock_force" and dock_target is not None:
                                    vs.input_mode = ""
                                    vs.confirm_dock_cid = ""
                                    connect_or_spawn_embedded_pty(dock_target, force_pull=True, bypass_busy_warning=True)
                            continue
                        if ev.kind == "key":
                            if ev.key == "ESC":
                                vs.input_mode = ""
                                vs.confirm_dock_cid = ""
                                dirty = True
                            elif ev.key == "ENTER" and dock_target is not None:
                                if vs.pending_auto_dock_cids is None:
                                    vs.pending_auto_dock_cids = set()
                                vs.pending_auto_dock_cids.add(dock_target.conversation_id)
                                vs.input_mode = ""
                                vs.confirm_dock_cid = ""
                                set_toast(f"⏳ Queued '{dock_target.title}' to auto-dock as soon as its turn/subagents finish!", "ok", 4.0)
                                dirty = True
                            elif ev.key in ("CTRL_D", "!", "f", "F") and dock_target is not None:
                                vs.input_mode = ""
                                vs.confirm_dock_cid = ""
                                connect_or_spawn_embedded_pty(dock_target, force_pull=True, bypass_busy_warning=True)
                        continue

                    if vs.input_mode == "help":
                        if ev.kind == "key" or (ev.kind == "mouse" and ev.pressed and (ev.btn & 32) == 0):
                            vs.input_mode = ""
                            dirty = True
                        continue

                    if vs.input_mode == "attach":
                        results = vs.attach_results or []

                        def _inject_or_attach_files(paths: list[str]) -> None:
                            nonlocal dirty
                            if cur_target is None or not paths:
                                return
                            live_emb = bool(
                                vs.view_mode == "stage"
                                and active_pty_sock
                                and vs.pty_snap is not None
                                and getattr(vs.pty_snap, "ok", False)
                                and not getattr(vs.pty_snap, "detached", False)
                            )
                            if live_emb and pty_client.ensure_connected(active_pty_sock):
                                refs = " ".join(f"@{os.path.abspath(os.path.expanduser(p))}" for p in paths) + " "
                                pty_client.send_input(refs.encode("utf-8"))
                                names = ", ".join(os.path.basename(p.rstrip("/")) for p in paths[:2])
                                set_toast(f"+ Injected {names} into live terminal prompt", "ok", 3.0)
                                dirty = True
                            else:
                                n_add = add_attachments(cur_target.conversation_id, paths)
                                set_toast(f"+ Added {n_add} file(s)", "ok", 3.0)
                                dirty = True

                        def _toggle_attach_row(row_i: int) -> None:
                            nonlocal dirty
                            if cur_target is None or not (0 <= row_i < len(results)):
                                return
                            ap = results[row_i][0]
                            live_emb = bool(
                                vs.view_mode == "stage"
                                and active_pty_sock
                                and vs.pty_snap is not None
                                and getattr(vs.pty_snap, "ok", False)
                                and not getattr(vs.pty_snap, "detached", False)
                            )
                            if live_emb:
                                _inject_or_attach_files([ap])
                                return
                            if vs.attachments is None:
                                vs.attachments = {}
                            lst = vs.attachments.setdefault(cur_target.conversation_id, [])
                            bname = os.path.basename(ap.rstrip("/")) or ap
                            if ap in lst:
                                lst.remove(ap)
                                if not lst:
                                    vs.attachments.pop(cur_target.conversation_id, None)
                                set_toast(f"Detached '{bname}'", "warn", 2.4)
                            else:
                                lst.append(ap)
                                set_toast(f"+ Added '{bname}'", "ok", 2.8)
                            dirty = True

                        if ev.kind == "mouse" and ev.pressed and (ev.btn & 3) == 0 and last_canvas is not None:
                            hb = last_canvas.hit_test(ev.x, ev.y)
                            if hb is not None:
                                if hb.action == "modal_cancel":
                                    vs.input_mode = ""
                                    dirty = True
                                elif hb.action == "attach_open_finder" and cur_target is not None:
                                    picked = pick_files_via_finder()
                                    if picked:
                                        _inject_or_attach_files(picked)
                                        vs.input_mode = ""
                                    dirty = True
                                elif hb.action == "attach_pick_row" and isinstance(hb.payload, int):
                                    vs.attach_idx = hb.payload
                                    _toggle_attach_row(hb.payload)
                            continue

                        if ev.kind == "paste" and cur_target is not None:
                            dropped, rem_txt = extract_dropped_paths(ev.key, cur_target.workspace)
                            if dropped:
                                _inject_or_attach_files(dropped)
                                vs.input_mode = ""
                            else:
                                vs.input_buf += rem_txt
                                vs.attach_results = search_attachable_files(vs.input_buf, cur_target.workspace, limit=9)
                                vs.attach_idx = 0
                            dirty = True
                            continue

                        if ev.kind == "key" and cur_target is not None:
                            if ev.key == "ESC":
                                vs.input_mode = ""
                                dirty = True
                            elif ev.key == "CTRL_F":
                                picked = pick_files_via_finder()
                                if picked:
                                    _inject_or_attach_files(picked)
                                    vs.input_mode = ""
                                dirty = True
                            elif ev.key == "CTRL_X":
                                if vs.attachments:
                                    vs.attachments.pop(cur_target.conversation_id, None)
                                set_toast("Cleared all attachments", "warn", 2.4)
                                dirty = True
                            elif ev.key == "UP" and results:
                                vs.attach_idx = max(0, vs.attach_idx - 1)
                                dirty = True
                            elif ev.key == "DOWN" and results:
                                vs.attach_idx = min(len(results) - 1, vs.attach_idx + 1)
                                dirty = True
                            elif ev.key == "TAB":
                                ac = _autocomplete_dir(vs.input_buf)
                                if ac != vs.input_buf:
                                    vs.input_buf = ac
                                    vs.attach_results = search_attachable_files(vs.input_buf, cur_target.workspace, limit=9)
                                    vs.attach_idx = 0
                                dirty = True
                            elif ev.key == "ENTER":
                                typed_p = os.path.expanduser(vs.input_buf.strip())
                                if vs.input_buf.strip() and os.path.exists(typed_p):
                                    _inject_or_attach_files([typed_p])
                                    vs.input_mode = ""
                                elif results and 0 <= vs.attach_idx < len(results):
                                    _toggle_attach_row(vs.attach_idx)
                                    vs.input_mode = ""
                                dirty = True
                            elif ev.key == "CTRL_U":
                                vs.input_buf = ""
                                vs.attach_results = search_attachable_files("", cur_target.workspace, limit=9)
                                vs.attach_idx = 0
                                dirty = True
                            elif ev.key == "BACKSPACE":
                                vs.input_buf = vs.input_buf[:-1]
                                vs.attach_results = search_attachable_files(vs.input_buf, cur_target.workspace, limit=9)
                                vs.attach_idx = 0
                                dirty = True
                            elif len(ev.key) == 1:
                                vs.input_buf += ev.key
                                vs.attach_results = search_attachable_files(vs.input_buf, cur_target.workspace, limit=9)
                                vs.attach_idx = 0
                                dirty = True
                        continue

                    if vs.input_mode in ("prompt", "answer"):
                        opts = (cur_target.question_options if (cur_target and vs.input_mode == "answer") else [])
                        if ev.kind == "mouse" and ev.pressed and (ev.btn & 3) == 0 and last_canvas is not None:
                            hb = last_canvas.hit_test(ev.x, ev.y)
                            if hb is not None:
                                if hb.action == "modal_cancel":
                                    vs.input_mode = ""
                                    dirty = True
                                elif hb.action == "modal_submit_here" and cur_target is not None:
                                    submit_prompt_or_answer(cur_target, open_in_tab=False)
                                elif hb.action == "modal_submit_tab" and cur_target is not None:
                                    submit_prompt_or_answer(cur_target, open_in_tab=True)
                                elif hb.action == "pick_answer_option" and isinstance(hb.payload, int) and cur_target is not None:
                                    submit_prompt_or_answer(cur_target, open_in_tab=False, forced_opt_idx=hb.payload)
                            continue

                        if ev.kind == "paste":
                            if cur_target is not None:
                                dropped, rem_txt = extract_dropped_paths(ev.key, cur_target.workspace)
                                if dropped:
                                    n_add = add_attachments(cur_target.conversation_id, dropped)
                                    set_toast(f"+ Added {n_add} dropped file(s)!", "ok", 3.5)
                                    if rem_txt:
                                        vs.input_buf += (" " if vs.input_buf else "") + rem_txt
                                    dirty = True
                                    continue
                            vs.input_buf += ev.key
                            vs.option_idx = -1
                            dirty = True
                            continue

                        if ev.kind == "key":
                            if ev.key == "ESC":
                                vs.input_mode = ""
                                dirty = True
                            elif ev.key == "CTRL_A" and cur_target is not None:
                                open_attach_modal(cur_target)
                            elif ev.key in ("OPT_O", "CTRL_O") and cur_target is not None:
                                txt = vs.input_buf.strip()
                                vs.input_mode = ""
                                vs.input_buf = ""
                                do_open_window(cur_target, initial_prompt=txt or None)
                            elif ev.key == "ENTER" and cur_target is not None:
                                submit_prompt_or_answer(cur_target, open_in_tab=False)
                            elif ev.key == "CTRL_T" and cur_target is not None:
                                submit_prompt_or_answer(cur_target, open_in_tab=True)
                            elif ev.key == "UP" and opts:
                                if vs.option_idx == -1:
                                    vs.option_idx = len(opts) - 1
                                elif vs.option_idx > 0:
                                    vs.option_idx -= 1
                                dirty = True
                            elif ev.key == "DOWN" and opts:
                                if vs.option_idx >= 0 and vs.option_idx + 1 < len(opts):
                                    vs.option_idx += 1
                                else:
                                    vs.option_idx = -1
                                dirty = True
                            elif ev.key == "TAB" and opts and 0 <= vs.option_idx < len(opts):
                                vs.input_buf = opts[vs.option_idx]
                                vs.option_idx = -1
                                dirty = True
                            elif ev.key == "CTRL_U":
                                vs.input_buf = ""
                                vs.option_idx = -1
                                dirty = True
                            elif ev.key == "CTRL_W":
                                vs.input_buf = _delete_prev_word(vs.input_buf)
                                vs.option_idx = -1
                                dirty = True
                            elif ev.key == "BACKSPACE":
                                vs.input_buf = vs.input_buf[:-1]
                                vs.option_idx = -1
                                dirty = True
                            elif len(ev.key) == 1:
                                vs.input_buf += ev.key
                                vs.option_idx = -1
                                dirty = True
                        continue

                    if vs.input_mode == "search":
                        if ev.kind == "paste":
                            vs.input_buf += ev.key
                            vs.search_query = vs.input_buf
                            vs.selected_idx = 0
                            vs.scroll_row = 0
                            vs.follow_selection = True
                            dirty = True
                            continue
                        if ev.kind == "key":
                            if ev.key == "ESC":
                                vs.input_mode = ""
                                dirty = True
                            elif ev.key == "ENTER":
                                vs.search_query = vs.input_buf
                                vs.input_mode = ""
                                vs.follow_selection = True
                                dirty = True
                            elif ev.key == "CTRL_U":
                                vs.input_buf = ""
                                vs.search_query = ""
                                vs.selected_idx = 0
                                vs.scroll_row = 0
                                vs.follow_selection = True
                                dirty = True
                            elif ev.key == "CTRL_W":
                                vs.input_buf = _delete_prev_word(vs.input_buf)
                                vs.search_query = vs.input_buf
                                vs.selected_idx = 0
                                vs.scroll_row = 0
                                vs.follow_selection = True
                                dirty = True
                            elif ev.key == "BACKSPACE":
                                vs.input_buf = vs.input_buf[:-1]
                                vs.search_query = vs.input_buf
                                vs.selected_idx = 0
                                vs.scroll_row = 0
                                vs.follow_selection = True
                                dirty = True
                            elif len(ev.key) == 1:
                                vs.input_buf += ev.key
                                vs.search_query = vs.input_buf
                                vs.selected_idx = 0
                                vs.scroll_row = 0
                                vs.follow_selection = True
                                dirty = True
                        continue

                    if vs.input_mode == "rename":
                        ren_target = next(
                            (s for s in all_sessions if s.conversation_id == vs.rename_cid),
                            cur_target,
                        )
                        if ev.kind == "mouse" and ev.pressed and (ev.btn & 3) == 0:
                            # Clicking outside cancels inline edit cleanly and processes the click
                            vs.input_mode = ""
                            vs.rename_cid = ""
                            dirty = True
                        elif ev.kind == "paste":
                            vs.input_buf += ev.key
                            dirty = True
                            continue
                        elif ev.kind == "key":
                            if ev.key == "ESC":
                                vs.input_mode = ""
                                vs.rename_cid = ""
                                dirty = True
                            elif ev.key == "ENTER":
                                if ren_target is not None:
                                    new_title = vs.input_buf.strip()
                                    if new_title:
                                        state.set_custom_name(ren_target.conversation_id, new_title)
                                        _sync_tab_meta_title(ren_target.conversation_id, new_title)
                                        ren_target.title = new_title
                                        set_toast(f"✎ Renamed to '{new_title}'", "ok")
                                    else:
                                        state.delete_custom_name(ren_target.conversation_id)
                                        set_toast("✎ Reset to automatic session title", "ok")
                                    state.save()
                                    refresh_all(reload_transcripts=True, keep_cid=ren_target.conversation_id)
                                vs.input_mode = ""
                                vs.rename_cid = ""
                                dirty = True
                            elif ev.key == "CTRL_U":
                                vs.input_buf = ""
                                dirty = True
                            elif ev.key == "CTRL_W":
                                vs.input_buf = _delete_prev_word(vs.input_buf)
                                dirty = True
                            elif ev.key == "BACKSPACE":
                                vs.input_buf = vs.input_buf[:-1]
                                dirty = True
                            elif len(ev.key) == 1:
                                vs.input_buf += ev.key
                                dirty = True
                            continue
                        else:
                            continue

                    if vs.input_mode in ("fork_provider", "fork_name", "fork_prompt", "fork_worktree"):
                        fork_fields = ("fork_provider", "fork_name", "fork_prompt", "fork_worktree")
                        fp_order = ("agy", "claude", "codex", "pi")
                        if ev.kind == "mouse" and ev.pressed and (ev.btn & 96) == 0 and (ev.btn & 3) == 0 and last_canvas is not None:
                            hb = last_canvas.hit_test(ev.x, ev.y)
                            if hb is not None:
                                if hb.action == "modal_cancel":
                                    vs.input_mode = ""
                                    vs.fork_name_selected = False
                                    dirty = True
                                elif hb.action == "set_fork_provider" and hb.payload in fp_order:
                                    vs.fork_provider = hb.payload
                                    vs.input_mode = "fork_provider"
                                    dirty = True
                                elif hb.action == "focus_fork_field" and hb.payload in fork_fields:
                                    if hb.payload != "fork_name":
                                        vs.fork_name_selected = False
                                    vs.input_mode = hb.payload
                                    dirty = True
                                elif hb.action == "toggle_worktree":
                                    vs.use_worktree = not vs.use_worktree
                                    vs.input_mode = "fork_worktree"
                                    dirty = True
                                elif hb.action == "toggle_modal_auto_approve":
                                    vs.new_auto_approve = not vs.new_auto_approve
                                    dirty = True
                                elif hb.action == "fork_submit_here" and cur_target is not None:
                                    f_lbl, f_prm, f_wt, f_pv, f_aa = vs.input_buf, vs.input_buf2, vs.use_worktree, vs.fork_provider, vs.new_auto_approve
                                    vs.input_mode = ""
                                    vs.fork_name_selected = False
                                    do_fork_session(cur_target, f_lbl, f_prm, open_detached=False, use_worktree=f_wt, target_provider=f_pv, auto_approve=f_aa)
                                elif hb.action == "fork_submit_window" and cur_target is not None:
                                    f_lbl, f_prm, f_wt, f_pv, f_aa = vs.input_buf, vs.input_buf2, vs.use_worktree, vs.fork_provider, vs.new_auto_approve
                                    vs.input_mode = ""
                                    vs.fork_name_selected = False
                                    do_fork_session(cur_target, f_lbl, f_prm, open_detached=True, use_worktree=f_wt, target_provider=f_pv, auto_approve=f_aa)
                            continue

                        if ev.kind == "paste":
                            if vs.input_mode == "fork_prompt":
                                vs.input_buf2 += ev.key
                            else:
                                vs.input_mode = "fork_name"
                                if vs.fork_name_selected:
                                    vs.input_buf = ev.key
                                    vs.fork_name_selected = False
                                else:
                                    vs.input_buf += ev.key
                            dirty = True
                            continue

                        if ev.kind == "key":
                            cur_ffi = fork_fields.index(vs.input_mode)
                            cur_fp = vs.fork_provider if vs.fork_provider in fp_order else (cur_target.provider if cur_target else "agy")
                            if ev.key == "ESC":
                                vs.input_mode = ""
                                vs.fork_name_selected = False
                                dirty = True
                            elif ev.key in ("TAB", "DOWN"):
                                vs.fork_name_selected = False
                                vs.input_mode = fork_fields[(cur_ffi + 1) % len(fork_fields)]
                                dirty = True
                            elif ev.key in ("SHIFT_TAB", "UP"):
                                vs.fork_name_selected = False
                                vs.input_mode = fork_fields[(cur_ffi - 1) % len(fork_fields)]
                                dirty = True
                            elif ev.key in ("CTRL_N", "CTRL_G") and cur_target is not None:
                                vs.fork_provider = fp_order[(fp_order.index(cur_fp) + 1) % len(fp_order)]
                                dirty = True
                            elif ev.key == "CTRL_T":
                                vs.use_worktree = not vs.use_worktree
                                dirty = True
                            elif ev.key == "CTRL_S":
                                vs.new_auto_approve = not vs.new_auto_approve
                                dirty = True
                            elif vs.input_mode == "fork_provider" and ev.key in ("RIGHT", "LEFT", " ", "1", "2", "3", "4", "a", "A", "c", "C", "x", "X", "p", "P"):
                                if ev.key in ("RIGHT", " "):
                                    vs.fork_provider = fp_order[(fp_order.index(cur_fp) + 1) % len(fp_order)]
                                elif ev.key == "LEFT":
                                    vs.fork_provider = fp_order[(fp_order.index(cur_fp) - 1) % len(fp_order)]
                                elif ev.key in ("1", "a", "A"):
                                    vs.fork_provider = "agy"
                                elif ev.key in ("2", "c", "C"):
                                    vs.fork_provider = "claude"
                                elif ev.key in ("3", "x", "X"):
                                    vs.fork_provider = "codex"
                                elif ev.key in ("4", "p", "P"):
                                    vs.fork_provider = "pi"
                                dirty = True
                            elif vs.input_mode == "fork_worktree" and ev.key in (" ", "LEFT", "RIGHT"):
                                vs.use_worktree = not vs.use_worktree
                                dirty = True
                            elif ev.key in ("RIGHT", "END", "LEFT", "HOME") and vs.input_mode == "fork_name":
                                vs.fork_name_selected = False
                                dirty = True
                            elif ev.key == "ENTER" and cur_target is not None:
                                f_lbl, f_prm, f_wt, f_pv, f_aa = vs.input_buf, vs.input_buf2, vs.use_worktree, vs.fork_provider, vs.new_auto_approve
                                vs.input_mode = ""
                                vs.fork_name_selected = False
                                do_fork_session(cur_target, f_lbl, f_prm, open_detached=False, use_worktree=f_wt, target_provider=f_pv, auto_approve=f_aa)
                            elif ev.key in ("CTRL_E", "OPT_O", "CTRL_O", "CTRL_B") and cur_target is not None:
                                f_lbl, f_prm, f_wt, f_pv, f_aa = vs.input_buf, vs.input_buf2, vs.use_worktree, vs.fork_provider, vs.new_auto_approve
                                vs.input_mode = ""
                                vs.fork_name_selected = False
                                do_fork_session(cur_target, f_lbl, f_prm, open_detached=True, use_worktree=f_wt, target_provider=f_pv, auto_approve=f_aa)
                            elif ev.key == "CTRL_U":
                                if vs.input_mode == "fork_name":
                                    vs.input_buf = ""
                                    vs.fork_name_selected = False
                                elif vs.input_mode == "fork_prompt":
                                    vs.input_buf2 = ""
                                dirty = True
                            elif ev.key == "CTRL_W":
                                if vs.input_mode == "fork_name":
                                    vs.input_buf = "" if vs.fork_name_selected else _delete_prev_word(vs.input_buf)
                                    vs.fork_name_selected = False
                                elif vs.input_mode == "fork_prompt":
                                    vs.input_buf2 = _delete_prev_word(vs.input_buf2)
                                dirty = True
                            elif ev.key == "BACKSPACE":
                                if vs.input_mode == "fork_name":
                                    vs.input_buf = "" if vs.fork_name_selected else vs.input_buf[:-1]
                                    vs.fork_name_selected = False
                                elif vs.input_mode == "fork_prompt":
                                    vs.input_buf2 = vs.input_buf2[:-1]
                                dirty = True
                            elif len(ev.key) == 1 and vs.input_mode in ("fork_name", "fork_prompt"):
                                if vs.input_mode == "fork_name":
                                    if vs.fork_name_selected:
                                        vs.input_buf = ev.key
                                        vs.fork_name_selected = False
                                    else:
                                        vs.input_buf += ev.key
                                else:
                                    vs.input_buf2 += ev.key
                                dirty = True
                        continue

                    if vs.input_mode in ("new_provider", "new_name", "new_ws", "new_prompt", "new_worktree"):
                        fields_order = ("new_provider", "new_name", "new_ws", "new_prompt", "new_worktree")
                        np_order = ("agy", "claude", "codex", "pi")
                        if ev.kind == "mouse" and ev.pressed and (ev.btn & 96) == 0 and (ev.btn & 3) == 0 and last_canvas is not None:
                            hb = last_canvas.hit_test(ev.x, ev.y)
                            if hb is not None:
                                if hb.action == "modal_cancel":
                                    vs.input_mode = ""
                                    dirty = True
                                elif hb.action == "toggle_worktree":
                                    vs.use_worktree = not vs.use_worktree
                                    vs.input_mode = "new_worktree"
                                    dirty = True
                                elif hb.action == "toggle_modal_auto_approve":
                                    vs.new_auto_approve = not vs.new_auto_approve
                                    dirty = True
                                elif hb.action == "focus_new_field" and hb.payload in fields_order:
                                    vs.input_mode = hb.payload
                                    dirty = True
                                elif hb.action == "new_submit_tab":
                                    lbl, ws_d, prm, n_wt, n_aa = vs.input_buf, vs.input_buf2, vs.input_buf3, vs.use_worktree, vs.new_auto_approve
                                    vs.input_mode = ""
                                    do_create_new(lbl, ws_d, prm, in_detached_win=False, use_worktree=n_wt, auto_approve=n_aa)
                                elif hb.action == "new_submit_bg":
                                    lbl, ws_d, prm, n_wt, n_aa = vs.input_buf, vs.input_buf2, vs.input_buf3, vs.use_worktree, vs.new_auto_approve
                                    vs.input_mode = ""
                                    do_create_new(lbl, ws_d, prm, in_detached_win=True, use_worktree=n_wt, auto_approve=n_aa)
                                elif hb.action == "set_new_provider" and hb.payload in np_order:
                                    vs.new_provider = hb.payload
                                    vs.input_mode = "new_provider"
                                    dirty = True
                            continue

                        if ev.kind == "paste":
                            if vs.input_mode == "new_ws":
                                vs.input_buf2 += ev.key
                            elif vs.input_mode == "new_prompt":
                                vs.input_buf3 += ev.key
                            else:
                                vs.input_mode = "new_name"
                                vs.input_buf += ev.key
                            dirty = True
                            continue

                        if ev.kind == "key":
                            cur_fi = fields_order.index(vs.input_mode)
                            cur_np = vs.new_provider if vs.new_provider in np_order else "agy"
                            if ev.key == "ESC":
                                vs.input_mode = ""
                                dirty = True
                            elif ev.key in ("CTRL_N", "CTRL_G"):
                                vs.new_provider = np_order[(np_order.index(cur_np) + 1) % len(np_order)]
                                dirty = True
                            elif ev.key == "CTRL_T":
                                vs.use_worktree = not vs.use_worktree
                                dirty = True
                            elif ev.key == "CTRL_S":
                                vs.new_auto_approve = not vs.new_auto_approve
                                dirty = True
                            elif vs.input_mode == "new_provider" and ev.key in ("RIGHT", "LEFT", " ", "1", "2", "3", "4", "a", "A", "c", "C", "x", "X", "p", "P"):
                                if ev.key in ("RIGHT", " "):
                                    vs.new_provider = np_order[(np_order.index(cur_np) + 1) % len(np_order)]
                                elif ev.key == "LEFT":
                                    vs.new_provider = np_order[(np_order.index(cur_np) - 1) % len(np_order)]
                                elif ev.key in ("1", "a", "A"):
                                    vs.new_provider = "agy"
                                elif ev.key in ("2", "c", "C"):
                                    vs.new_provider = "claude"
                                elif ev.key in ("3", "x", "X"):
                                    vs.new_provider = "codex"
                                elif ev.key in ("4", "p", "P"):
                                    vs.new_provider = "pi"
                                dirty = True
                            elif vs.input_mode == "new_worktree" and ev.key in (" ", "LEFT", "RIGHT"):
                                vs.use_worktree = not vs.use_worktree
                                dirty = True
                            elif ev.key in ("TAB", "DOWN"):
                                if vs.input_mode == "new_ws" and ev.key == "TAB":
                                    ac = _autocomplete_dir(vs.input_buf2)
                                    if ac != vs.input_buf2:
                                        vs.input_buf2 = ac
                                    else:
                                        vs.input_mode = fields_order[(cur_fi + 1) % len(fields_order)]
                                else:
                                    vs.input_mode = fields_order[(cur_fi + 1) % len(fields_order)]
                                dirty = True
                            elif ev.key in ("SHIFT_TAB", "UP"):
                                vs.input_mode = fields_order[(cur_fi - 1) % len(fields_order)]
                                dirty = True
                            elif ev.key == "ENTER":
                                lbl, ws_d, prm, n_wt, n_aa = vs.input_buf, vs.input_buf2, vs.input_buf3, vs.use_worktree, vs.new_auto_approve
                                vs.input_mode = ""
                                do_create_new(lbl, ws_d, prm, in_detached_win=False, use_worktree=n_wt, auto_approve=n_aa)
                            elif ev.key in ("CTRL_E", "CTRL_B", "OPT_O", "CTRL_O"):
                                lbl, ws_d, prm, n_wt, n_aa = vs.input_buf, vs.input_buf2, vs.input_buf3, vs.use_worktree, vs.new_auto_approve
                                vs.input_mode = ""
                                do_create_new(lbl, ws_d, prm, in_detached_win=True, use_worktree=n_wt, auto_approve=n_aa)
                            elif ev.key == "CTRL_U":
                                if vs.input_mode == "new_name":
                                    vs.input_buf = ""
                                elif vs.input_mode == "new_ws":
                                    vs.input_buf2 = ""
                                elif vs.input_mode == "new_prompt":
                                    vs.input_buf3 = ""
                                dirty = True
                            elif ev.key == "CTRL_W":
                                if vs.input_mode == "new_name":
                                    vs.input_buf = _delete_prev_word(vs.input_buf)
                                elif vs.input_mode == "new_ws":
                                    vs.input_buf2 = _delete_prev_word(vs.input_buf2)
                                elif vs.input_mode == "new_prompt":
                                    vs.input_buf3 = _delete_prev_word(vs.input_buf3)
                                dirty = True
                            elif ev.key == "BACKSPACE":
                                if vs.input_mode == "new_name":
                                    vs.input_buf = vs.input_buf[:-1]
                                elif vs.input_mode == "new_ws":
                                    vs.input_buf2 = vs.input_buf2[:-1]
                                elif vs.input_mode == "new_prompt":
                                    vs.input_buf3 = vs.input_buf3[:-1]
                                dirty = True
                            elif len(ev.key) == 1 and vs.input_mode in ("new_name", "new_ws", "new_prompt"):
                                if vs.input_mode == "new_name":
                                    vs.input_buf += ev.key
                                elif vs.input_mode == "new_ws":
                                    vs.input_buf2 += ev.key
                                else:
                                    vs.input_buf3 += ev.key
                                dirty = True
                        continue

                    # 2. Mouse Events (SGR-1006)
                    if ev.kind == "mouse":
                        if ev.btn & 64:
                            # SGR-1006 wheel buttons: low 2 bits 0=Up (64), 1=Down (65), 2=Left (66), 3=Right (67).
                            # Ignore horizontal trackpad drift (2 & 3), which previously flipped scroll direction mid-swipe!
                            wheel_code = ev.btn & 3
                            if wheel_code not in (0, 1):
                                continue
                            now_w = time.monotonic()
                            # Palm-rejection: ignore accidental MacBook trackpad brushes while actively typing in terminal
                            if vs.view_mode == "stage" and (now_w - last_pty_keystroke_mono) < 0.38:
                                continue
                            scroll_up = wheel_code == 0
                            w_dir = -1 if scroll_up else 1
                            dt_wheel = now_w - last_wheel_ts
                            if (dt_wheel > 0.28) or (w_dir != last_wheel_dir):
                                wheel_tick_accum = 0
                                stage_wheel_accum = 0.0
                            last_wheel_ts = now_w
                            last_wheel_dir = w_dir

                            if vs.view_mode == "stage" and last_canvas is not None:
                                st_x, _, _, _, _, _ = compute_stage_pty_geometry(
                                    sz_batch.columns, sz_batch.lines, zoom_full=vs.stage_zoom, has_banner=False
                                )
                                # Only scroll the Left Rail session list when holding Shift/Option (`ev.btn & 12`) over it
                                # (or clicking ▲/▼) — normal two-finger trackpad scrolling ALWAYS scrolls the active chat
                                # smoothly so the Left Rail NEVER hops and chat scrolling NEVER feels dead after clicking a tab!
                                mod_rail_scroll = ((ev.btn & 12) != 0) and (ev.x < st_x)
                                if mod_rail_scroll:
                                    wheel_tick_accum += 1
                                    if (
                                        batch_side_steps < 1
                                        and wheel_tick_accum >= 2
                                        and (now_w - last_grid_step_ts) >= 0.045
                                    ):
                                        vs.side_scroll = max(0, vs.side_scroll + w_dir)
                                        wheel_tick_accum = 0
                                        last_grid_step_ts = now_w
                                        batch_side_steps += 1
                                        dirty = True
                                else:
                                    # Smooth 1-line MacBook trackpad physics: accumulate 0.55 lines per SGR-1006
                                    # wheel tick (zero intra-batch 4x/6x jump multiplier!) and cap per-frame steps
                                    # so small swipes advance 1 line at a time smoothly instead of flying way up!
                                    if abs(batch_stage_lines) >= 4:
                                        continue
                                    stage_wheel_accum += 0.55 if scroll_up else -0.55
                                    delta_line = int(stage_wheel_accum)
                                    if delta_line == 0:
                                        continue
                                    stage_wheel_accum -= float(delta_line)
                                    rem_budget = 4 - abs(batch_stage_lines)
                                    if abs(delta_line) > rem_budget:
                                        delta_line = rem_budget if delta_line > 0 else -rem_budget
                                    max_sb = (
                                        int(getattr(vs.pty_snap, "scrollback_len", 0) or 12000)
                                        if (vs.pty_snap and getattr(vs.pty_snap, "ok", False))
                                        else 12000
                                    )
                                    new_sc = max(0, min(max_sb, vs.stage_scroll + delta_line))
                                    if new_sc != vs.stage_scroll:
                                        batch_stage_lines += delta_line
                                        vs.stage_scroll = new_sc
                                        dirty = True
                                continue

                            wheel_tick_accum += 1
                            if vs.view_mode == "constellation":
                                if (
                                    visible
                                    and batch_grid_steps < 1
                                    and wheel_tick_accum >= 2
                                    and (now_w - last_grid_step_ts) >= 0.05
                                ):
                                    vs.selected_idx = max(0, min(len(visible) - 1, vs.selected_idx + w_dir))
                                    wheel_tick_accum = 0
                                    last_grid_step_ts = now_w
                                    batch_grid_steps += 1
                                    dirty = True
                                continue

                            if (
                                visible
                                and batch_grid_steps < 1
                                and wheel_tick_accum >= 2
                                and (now_w - last_grid_step_ts) >= 0.05
                            ):
                                cols_eff = max(1, grid_cols)
                                rows_eff = max(1, grid_vis_rows)
                                max_sr = max(0, (len(visible) - 1) // cols_eff - rows_eff + 1)
                                new_sr = max(0, min(max_sr, vs.scroll_row + w_dir))
                                if new_sr != vs.scroll_row:
                                    vs.scroll_row = new_sr
                                    vs.follow_selection = False
                                    dirty = True
                                wheel_tick_accum = 0
                                last_grid_step_ts = now_w
                                batch_grid_steps += 1
                            continue

                        if ev.btn & 32:
                            # Left-button drag inside Embedded Terminal selects text (with edge auto-scroll!) for native Copy!
                            if (
                                vs.view_mode == "stage"
                                and vs.sel_dragging
                                and (ev.btn & 3) == 0
                                and vs.pty_snap is not None
                                and getattr(vs.pty_snap, "rle_rows", None)
                            ):
                                sel_drag_mouse = (ev.x, ev.y)
                                _ingest_snap_into_sel_cache(vs.pty_snap)
                                sz_m = shutil.get_terminal_size((120, 36))
                                was_det_m = bool(getattr(vs.pty_snap, "detached", False))
                                _, _, px0, py0, pw0, ph0 = compute_stage_pty_geometry(
                                    sz_m.columns, sz_m.lines, zoom_full=vs.stage_zoom, has_banner=was_det_m
                                )
                                new_end = _mouse_to_doc_pos(ev.x, ev.y, vs.pty_snap, px0, py0, pw0, ph0)
                                if new_end != vs.sel_end:
                                    vs.sel_end = new_end
                                    dirty = True
                                continue
                            if last_canvas is not None:
                                hb = last_canvas.hit_test(ev.x, ev.y)
                                new_hover = -1
                                if hb and hb.action in (
                                    "select_card",
                                    "stage_pick_card",
                                    "card_stage",
                                    "card_window",
                                    "card_resume",
                                    "card_prompt",
                                    "card_answer",
                                    "card_rename",
                                    "card_toggle_pin",
                                    "card_toggle_seen",
                                    "card_toggle_disable",
                                    "card_toggle_boot",
                                ) and isinstance(hb.payload, int):
                                    new_hover = hb.payload
                                if new_hover != vs.hovered_idx:
                                    vs.hovered_idx = new_hover
                                    dirty = True
                            continue

                        # Mouse button release: finalize drag-selection inside Embedded Terminal & auto-copy to clipboard!
                        if (not ev.pressed) and vs.sel_dragging:
                            vs.sel_dragging = False
                            sel_drag_mouse = None
                            sel_edge_dir = 0
                            sel_edge_enter_mono = 0.0
                            sel_edge_last_mono = 0.0
                            sel_scroll_accum = 0.0
                            if (
                                vs.sel_start is not None
                                and vs.sel_end is not None
                                and vs.sel_start != vs.sel_end
                                and vs.pty_snap is not None
                                and getattr(vs.pty_snap, "rle_rows", None)
                            ):
                                copied_txt, n_copied_lines = _extract_doc_selection_text(
                                    vs.pty_snap, vs.sel_start, vs.sel_end
                                )
                                if _copy_to_clipboard(copied_txt):
                                    ln_tag = f" · {n_copied_lines} lines" if n_copied_lines > 1 else ""
                                    set_toast(
                                        f"✓ Copied {len(copied_txt)} chars{ln_tag} to clipboard (Cmd+V or ^V to paste)",
                                        "ok",
                                        2.8,
                                    )
                                dirty = True
                            else:
                                if vs.sel_start is not None or vs.sel_end is not None:
                                    _clear_selection()
                                    dirty = True
                            continue

                        if ev.pressed and (ev.btn & 3) == 0 and last_canvas is not None:
                            # Check if click starts inside Embedded Terminal text area (for drag-to-copy selection)
                            if (
                                vs.view_mode == "stage"
                                and vs.pty_snap is not None
                                and getattr(vs.pty_snap, "rle_rows", None)
                            ):
                                sz_c = shutil.get_terminal_size((120, 36))
                                was_det_c = bool(getattr(vs.pty_snap, "detached", False))
                                _, _, px0, py0, pw0, ph0 = compute_stage_pty_geometry(
                                    sz_c.columns, sz_c.lines, zoom_full=vs.stage_zoom, has_banner=was_det_c
                                )
                                if px0 <= ev.x < px0 + pw0 and py0 <= ev.y < py0 + ph0:
                                    hb_in = last_canvas.hit_test(ev.x, ev.y)
                                    if hb_in is None or hb_in.action == "center_stage_zone":
                                        _clear_selection()
                                        _ingest_snap_into_sel_cache(vs.pty_snap)
                                        vs.sel_start = _mouse_to_doc_pos(
                                            ev.x, ev.y, vs.pty_snap, px0, py0, pw0, ph0
                                        )
                                        vs.sel_end = None
                                        vs.sel_dragging = True
                                        sel_drag_mouse = (ev.x, ev.y)
                                        dirty = True
                                        continue
                            hb = last_canvas.hit_test(ev.x, ev.y)
                            if hb is not None:
                                if hb.action == "select_card" and isinstance(hb.payload, int):
                                    now_click = time.monotonic()
                                    if (
                                        hb.payload == last_click_idx
                                        and (now_click - last_click_time) <= 0.42
                                        and 0 <= hb.payload < len(visible)
                                    ):
                                        last_click_idx = -1
                                        target_card = visible[hb.payload]
                                        if target_card.is_live:
                                            do_open_window(target_card)
                                        else:
                                            enter_stage_for(hb.payload, visible)
                                    else:
                                        last_click_idx = hb.payload
                                        last_click_time = now_click
                                        vs.selected_idx = hb.payload
                                        dirty = True
                                elif hb.action not in ("center_stage_zone", "side_rail_zone"):
                                    dispatch_action(hb.action, hb.payload, visible)
                        continue

                    # 3. Direct Typing & Controls inside Embedded Terminal / Stage Manager (`vs.view_mode == "stage"`)
                    if vs.view_mode == "stage":
                        live_emb_pty = bool(
                            active_pty_sock
                            and vs.pty_snap is not None
                            and getattr(vs.pty_snap, "ok", False)
                            and not getattr(vs.pty_snap, "detached", False)
                        )
                        is_popped_pty = bool(
                            active_pty_sock
                            and vs.pty_snap is not None
                            and getattr(vs.pty_snap, "ok", False)
                            and getattr(vs.pty_snap, "detached", False)
                        )

                        # 3A. LIVE EMBEDDED VT100 TERMINAL: raw keystrokes & pastes stream straight to `agy`/`claude`!
                        if live_emb_pty:
                            if ev.kind == "paste":
                                _clear_selection()
                                if cur_target is not None:
                                    dropped, rem_txt = extract_dropped_paths(ev.raw or ev.key, cur_target.workspace)
                                    if dropped and not rem_txt:
                                        refs = " ".join(f"@{os.path.abspath(p)}" for p in dropped) + " "
                                        pty_client.send_input(refs.encode("utf-8"))
                                        pty_unsubmitted_chars += len(refs)
                                        last_pty_keystroke_mono = time.monotonic()
                                        names = ", ".join(os.path.basename(p.rstrip("/")) for p in dropped[:2])
                                        set_toast(f"+ Injected {names} into live terminal", "ok", 3.0)
                                        vs.stage_scroll = 0
                                        dirty = True
                                        continue
                                raw_p = _encode_event_for_pty(
                                    ev,
                                    app_cursor=bool(vs.pty_snap.app_cursor),
                                    bracketed_paste=bool(vs.pty_snap.bracketed_paste),
                                )
                                if raw_p:
                                    pty_client.send_input(raw_p)
                                    raw_txt = ev.raw or ev.key
                                    is_sub = raw_txt.endswith(("\n", "\r"))
                                    if is_sub:
                                        pty_unsubmitted_chars = 0
                                        if cur_target is not None:
                                            _record_user_engagement(cur_target, save_now=True, latch_top_left=True)
                                            visible = _filter_sessions(all_sessions, vs, state.pinned_slots)
                                            _sync_stage_selected_idx(visible)
                                    else:
                                        pty_unsubmitted_chars += len(raw_txt)
                                        last_pty_keystroke_mono = time.monotonic()
                                    vs.stage_scroll = 0
                                    dirty = True
                                continue

                            if ev.kind == "key":
                                k = ev.key
                                if k == "CTRL_D":
                                    if (time.monotonic() - last_dock_mono) < 1.8 or pty_unsubmitted_chars == 0:
                                        # Never forward raw EOF (\x04) on an empty prompt inside ags — prevents
                                        # accidental `^D` presses from shutting down a live agy/claude session!
                                        if pty_unsubmitted_chars == 0 and (time.monotonic() - last_dock_mono) >= 1.8:
                                            set_toast(
                                                "▣ Already docked & live in ags (^B Board · ⌥O Pop Out)",
                                                "ok",
                                                2.2,
                                            )
                                        continue
                                if k in ("CTRL_B", "CTRL_G", "CTRL_RBRACKET"):
                                    exit_stage(visible)
                                elif k == "PREV_SESSION":
                                    if len(visible) > 1:
                                        enter_stage_for((vs.selected_idx - 1) % len(visible), visible)
                                elif k == "NEXT_SESSION":
                                    if len(visible) > 1:
                                        enter_stage_for((vs.selected_idx + 1) % len(visible), visible)
                                elif k.startswith("JUMP_") and k[5:].isdigit():
                                    do_jump_to_index(int(k[5:]), visible)
                                elif k == "REORDER_UP":
                                    do_reorder_session(-1, visible)
                                elif k == "REORDER_DOWN":
                                    do_reorder_session(+1, visible)
                                elif k == "CTRL_S":
                                    do_toggle_auto_approve(cur_target)
                                elif k == "CTRL_Y":
                                    do_copy_terminal_or_reply(cur_target)
                                elif k == "CTRL_V":
                                    # Support Ctrl+V text paste via OS clipboard (and fall back to \x16 image paste if empty!)
                                    clip_txt = paste_from_system_clipboard()
                                    if clip_txt:
                                        fake_ev = InputEvent(kind="paste", key=clip_txt, raw=clip_txt)
                                        pay_v = _encode_event_for_pty(
                                            fake_ev,
                                            app_cursor=bool(vs.pty_snap.app_cursor),
                                            bracketed_paste=bool(vs.pty_snap.bracketed_paste),
                                        )
                                        pty_client.send_input(pay_v)
                                        pty_unsubmitted_chars += len(clip_txt)
                                        last_pty_keystroke_mono = time.monotonic()
                                        vs.stage_scroll = 0
                                        dirty = True
                                    else:
                                        pty_client.send_input(b"\x16")
                                        dirty = True
                                elif k == "CTRL_L":
                                    # Force crisp full-screen repaint AND forward ^L to child PTY
                                    pty_client.send_input(b"\x0c")
                                    prev_grid = None
                                    full_redraw = True
                                    dirty = True
                                elif k == "ESC":
                                    if vs.sel_start is not None and vs.sel_end is not None:
                                        _clear_selection()
                                        dirty = True
                                        continue
                                    # Esc belongs 100% exclusively to the live terminal (cancelling turns, closing /usage,
                                    # /model, /agents, slash menus, clearing input). Return to Board uses Ctrl+G (^G).
                                    pty_client.send_input(b"\x1b")
                                    _dismiss_decision_immediately(cur_target)
                                    pty_unsubmitted_chars = 0
                                    last_pty_esc_ts = 0.0
                                    dirty = True
                                elif k == "CTRL_E":
                                    _clear_selection()
                                    vs.stage_zoom = not vs.stage_zoom
                                    last_stage_switch_or_resize_mono = time.monotonic()
                                    full_redraw = True
                                    dirty = True
                                elif k in ("OPT_O", "CTRL_W") and cur_target is not None:
                                    # Wait: keep CTRL_W for word-delete inside terminal; OPT_O (⌥O -> 'ø' on German & US Mac!) detaches window
                                    if k == "OPT_O":
                                        do_open_window(cur_target)
                                    else:
                                        pty_client.send_input(b"\x17")
                                        dirty = True
                                elif k == "CTRL_F" and cur_target is not None:
                                    start_fork_modal(cur_target, vs.selected_idx)
                                elif k == "CTRL_P" and cur_target is not None:
                                    do_toggle_pin(vs.selected_idx, visible)
                                elif k == "CTRL_T":
                                    dispatch_action("new_session", None, visible)
                                elif k == "CTRL_A" and cur_target is not None:
                                    open_attach_modal(cur_target)
                                elif k == "CTRL_N" and cur_target is not None:
                                    start_inline_rename(cur_target, vs.selected_idx)
                                elif k in ("PGUP", "PGDN") and not _pty_snap_has_overlay_or_dialog(vs.pty_snap):
                                    # Smooth keyboard page-scroll through full conversation history without dropping to bottom!
                                    max_sb_k = int(getattr(vs.pty_snap, "scrollback_len", 0) or 0)
                                    half_page = max(6, int(getattr(vs.pty_snap, "rows", 28) or 28) // 2)
                                    if k == "PGUP" and max_sb_k > 0:
                                        vs.stage_scroll = min(max_sb_k, vs.stage_scroll + half_page)
                                        dirty = True
                                    elif k == "PGDN" and vs.stage_scroll > 0:
                                        vs.stage_scroll = max(0, vs.stage_scroll - half_page)
                                        dirty = True
                                    else:
                                        raw_pg = _encode_event_for_pty(
                                            ev,
                                            app_cursor=bool(vs.pty_snap.app_cursor),
                                            bracketed_paste=bool(vs.pty_snap.bracketed_paste),
                                        )
                                        if raw_pg:
                                            pty_client.send_input(raw_pg)
                                            dirty = True
                                elif vs.stage_scroll > 0 and k in ("UP", "DOWN", "HOME", "END"):
                                    # While scrolled up reading chat history, arrow/home/end navigate scrollback
                                    # instead of yanking you back down to the bottom by surprise!
                                    max_sb_k = int(getattr(vs.pty_snap, "scrollback_len", 0) or 0)
                                    if k == "UP":
                                        vs.stage_scroll = min(max_sb_k, vs.stage_scroll + 3)
                                    elif k == "DOWN":
                                        vs.stage_scroll = max(0, vs.stage_scroll - 3)
                                    elif k == "HOME":
                                        vs.stage_scroll = max_sb_k
                                    elif k == "END":
                                        vs.stage_scroll = 0
                                    dirty = True
                                else:
                                    _clear_selection()
                                    raw_k = _encode_event_for_pty(
                                        ev,
                                        app_cursor=bool(vs.pty_snap.app_cursor),
                                        bracketed_paste=bool(vs.pty_snap.bracketed_paste),
                                    )
                                    if raw_k:
                                        if k == "CTRL_O":
                                            pty_client.notify_ctrl_o_sent(vs.stage_scroll)
                                        pty_client.send_input(raw_k)
                                        is_typing_key = False
                                        if k in ("ENTER", "CTRL_C", "CTRL_U"):
                                            pty_unsubmitted_chars = 0
                                            last_pty_keystroke_mono = 0.0
                                            is_typing_key = True
                                        elif k == "CTRL_J" or (k == "ALT_RAW" and ev.raw in ("\x1b\r", "\x1b\n")):
                                            pty_unsubmitted_chars += 1
                                            last_pty_keystroke_mono = time.monotonic()
                                            is_typing_key = True
                                        elif k == "BACKSPACE":
                                            pty_unsubmitted_chars = max(0, pty_unsubmitted_chars - 1)
                                            last_pty_keystroke_mono = time.monotonic()
                                            is_typing_key = True
                                        elif len(k) == 1 and ord(k) >= 32:
                                            pty_unsubmitted_chars += 1
                                            last_pty_keystroke_mono = time.monotonic()
                                            is_typing_key = True
                                        # Only return to live bottom prompt when user actually types at the prompt!
                                        if vs.stage_scroll > 0 and is_typing_key:
                                            vs.stage_scroll = 0
                                        if cur_target is not None and (
                                            k == "ENTER" or (len(k) == 1 and k in ("y", "Y", "n", "N"))
                                        ):
                                            _dismiss_decision_immediately(cur_target)
                                        if cur_target is not None and k == "ENTER":
                                            _record_user_engagement(cur_target, save_now=True, latch_top_left=True)
                                            visible = _filter_sessions(all_sessions, vs, state.pinned_slots)
                                            _sync_stage_selected_idx(visible)
                                        dirty = True
                            continue

                        # 3B. Popped-out detached window OR busy external window OR read-only closed preview
                        if ev.kind == "key" and ev.key == "CTRL_E":
                            vs.stage_zoom = not vs.stage_zoom
                            dirty = True
                            continue
                        if ev.kind == "key" and ev.key == "CTRL_F" and cur_target is not None:
                            start_fork_modal(cur_target, vs.selected_idx)
                            continue
                        if ev.kind == "key" and ev.key == "CTRL_P" and cur_target is not None:
                            do_toggle_pin(vs.selected_idx, visible)
                            continue
                        if ev.kind == "key" and ev.key == "CTRL_D" and cur_target is not None:
                            connect_or_spawn_embedded_pty(cur_target, force_pull=True)
                            continue
                        if is_popped_pty and ev.kind == "key" and ev.key == "ENTER" and cur_target is not None:
                            connect_or_spawn_embedded_pty(cur_target, force_pull=True)
                            continue

                        if ev.kind == "paste":
                            if cur_target is not None:
                                dropped, rem_txt = extract_dropped_paths(ev.key, cur_target.workspace)
                                if dropped:
                                    n_add = add_attachments(cur_target.conversation_id, dropped)
                                    names = ", ".join(os.path.basename(p.rstrip("/")) for p in dropped[:2])
                                    set_toast(f"+ Added {n_add} file(s): {names}", "ok", 3.8)
                                    if rem_txt:
                                        vs.stage_input += (" " if vs.stage_input else "") + rem_txt
                                    dirty = True
                                    continue
                            vs.stage_input += ev.key
                            vs.option_idx = -1
                            dirty = True
                            continue

                        if ev.kind == "key":
                            k = ev.key
                            opts = (
                                cur_target.question_options
                                if (cur_target and cur_target.pending_question and not cur_target.disabled)
                                else []
                            )
                            if k in ("ESC", "CTRL_B", "CTRL_G", "CTRL_RBRACKET"):
                                exit_stage(visible)
                            elif k == "PREV_SESSION":
                                if len(visible) > 1:
                                    enter_stage_for((vs.selected_idx - 1) % len(visible), visible)
                            elif k == "NEXT_SESSION":
                                if len(visible) > 1:
                                    enter_stage_for((vs.selected_idx + 1) % len(visible), visible)
                            elif k.startswith("JUMP_") and k[5:].isdigit():
                                do_jump_to_index(int(k[5:]), visible)
                            elif k == "REORDER_UP":
                                do_reorder_session(-1, visible)
                            elif k == "REORDER_DOWN":
                                do_reorder_session(+1, visible)
                            elif k == "CTRL_S":
                                do_toggle_auto_approve(cur_target)
                            elif k == "CTRL_Y":
                                do_copy_terminal_or_reply(cur_target)
                            elif k == "CTRL_N" and cur_target is not None:
                                start_inline_rename(cur_target, vs.selected_idx)
                            elif k == "CTRL_A" and cur_target is not None:
                                open_attach_modal(cur_target)
                            elif k == "CTRL_X" and cur_target is not None:
                                if vs.attachments and cur_target.conversation_id in vs.attachments:
                                    vs.attachments.pop(cur_target.conversation_id, None)
                                    set_toast("Cleared attached files", "warn", 2.4)
                                    dirty = True
                            elif k in ("OPT_O", "CTRL_O") and cur_target is not None:
                                dispatch_action("reopen_window", None, visible)
                            elif k == "CTRL_T":
                                dispatch_action("new_session", None, visible)
                            elif k == "CTRL_C":
                                if cur_target is not None and bg_manager.cancel(cur_target.conversation_id):
                                    refresh_all(reload_transcripts=True)
                                    set_toast(f"⊘ Interrupted running turn on '{cur_target.title}'", "warn")
                                elif vs.stage_input:
                                    vs.stage_input = ""
                                    dirty = True
                                else:
                                    exit_stage(visible)
                            elif k == "ENTER" and cur_target is not None:
                                submit_stage_command(cur_target, visible)
                            elif k == "PGUP":
                                vs.stage_scroll += 6
                                dirty = True
                            elif k == "PGDN":
                                vs.stage_scroll = max(0, vs.stage_scroll - 6)
                                dirty = True
                            elif k == "END":
                                vs.stage_scroll = 0
                                dirty = True
                            elif k == "TAB":
                                if not vs.stage_input and opts and 0 <= vs.option_idx < len(opts):
                                    vs.stage_input = opts[vs.option_idx]
                                    vs.option_idx = -1
                                    dirty = True
                                elif len(visible) > 1:
                                    enter_stage_for((vs.selected_idx + 1) % len(visible), visible)
                            elif k == "SHIFT_TAB":
                                if len(visible) > 1:
                                    enter_stage_for((vs.selected_idx - 1) % len(visible), visible)
                            elif k == "UP":
                                if not vs.stage_input and opts:
                                    vs.option_idx = (len(opts) - 1) if vs.option_idx <= 0 else (vs.option_idx - 1)
                                    dirty = True
                                elif sent_history:
                                    if hist_cursor == -1:
                                        hist_cursor = len(sent_history) - 1
                                    elif hist_cursor > 0:
                                        hist_cursor -= 1
                                    vs.stage_input = sent_history[hist_cursor]
                                    dirty = True
                            elif k == "DOWN":
                                if not vs.stage_input and opts:
                                    if 0 <= vs.option_idx < len(opts) - 1:
                                        vs.option_idx += 1
                                    else:
                                        vs.option_idx = -1
                                    dirty = True
                                elif hist_cursor != -1:
                                    if hist_cursor + 1 < len(sent_history):
                                        hist_cursor += 1
                                        vs.stage_input = sent_history[hist_cursor]
                                    else:
                                        hist_cursor = -1
                                        vs.stage_input = ""
                                    dirty = True
                            elif k == "CTRL_U":
                                vs.stage_input = ""
                                vs.option_idx = -1
                                dirty = True
                            elif k == "CTRL_W":
                                vs.stage_input = _delete_prev_word(vs.stage_input)
                                vs.option_idx = -1
                                dirty = True
                            elif k == "BACKSPACE":
                                vs.stage_input = vs.stage_input[:-1]
                                vs.option_idx = -1
                                dirty = True
                            elif len(k) == 1:
                                vs.stage_input += k
                                vs.option_idx = -1
                                dirty = True
                        continue

                    if ev.kind != "key":
                        continue

                    # 4. Overview (Bento Grid / Constellation) Keyboard Controls
                    k = ev.key
                    if k in ("q", "Q", "CTRL_C"):
                        running = False
                        break
                    if k == "ESC":
                        if vs.search_query or vs.only_questions:
                            vs.search_query = ""
                            vs.only_questions = False
                            vs.selected_idx = 0
                            vs.scroll_row = 0
                            vs.follow_selection = True
                            dirty = True
                        elif vs.show_archive:
                            vs.show_archive = False
                            vs.selected_idx = 0
                            vs.scroll_row = 0
                            vs.follow_selection = True
                            full_redraw = True
                            dirty = True
                        elif vs.view_mode == "constellation":
                            vs.view_mode = "grid"
                            vs.prev_overview_mode = "grid"
                            vs.follow_selection = True
                            full_redraw = True
                            dirty = True
                        else:
                            set_toast("Press 'q' (or Ctrl+C) to quit ags", "warn", 2.0)
                    elif k == "o":
                        if cur_target is not None:
                            if cur_target.is_live:
                                do_open_window(cur_target)
                            else:
                                set_toast(
                                    f"○ '{cur_target.title}' is closed — press Enter to inspect here, or Shift+O to reopen",
                                    "warn",
                                    3.8,
                                )
                    elif k in ("OPT_O", "CTRL_O", "O"):
                        if cur_target is not None:
                            do_open_window(cur_target)
                    elif k in ("w", "W"):
                        dispatch_action("toggle_only_open", None, visible)
                    elif k in ("c", "C", "CTRL_T"):
                        dispatch_action("new_session", None, visible)
                    elif k in ("TAB", "v", "V"):
                        dispatch_action("toggle_view", None, visible)
                    elif k in ("LEFT", "h"):
                        if visible:
                            cols_eff = max(1, grid_cols)
                            sel_r = vs.selected_idx // cols_eff
                            if (
                                vs.view_mode == "grid"
                                and not vs.follow_selection
                                and not (vs.scroll_row <= sel_r < vs.scroll_row + max(1, grid_vis_rows))
                            ):
                                vs.selected_idx = min(len(visible) - 1, vs.scroll_row * cols_eff)
                            else:
                                vs.selected_idx = max(0, vs.selected_idx - 1)
                            vs.follow_selection = True
                            dirty = True
                    elif k in ("RIGHT", "l"):
                        if visible:
                            cols_eff = max(1, grid_cols)
                            sel_r = vs.selected_idx // cols_eff
                            if (
                                vs.view_mode == "grid"
                                and not vs.follow_selection
                                and not (vs.scroll_row <= sel_r < vs.scroll_row + max(1, grid_vis_rows))
                            ):
                                vs.selected_idx = min(len(visible) - 1, vs.scroll_row * cols_eff)
                            else:
                                vs.selected_idx = min(len(visible) - 1, vs.selected_idx + 1)
                            vs.follow_selection = True
                            dirty = True
                    elif k in ("UP", "k"):
                        if visible:
                            cols_eff = max(1, grid_cols)
                            sel_r = vs.selected_idx // cols_eff
                            if (
                                vs.view_mode == "grid"
                                and not vs.follow_selection
                                and not (vs.scroll_row <= sel_r < vs.scroll_row + max(1, grid_vis_rows))
                            ):
                                vs.selected_idx = min(len(visible) - 1, vs.scroll_row * cols_eff)
                            else:
                                step = 1 if vs.view_mode == "constellation" else cols_eff
                                vs.selected_idx = max(0, vs.selected_idx - step)
                            vs.follow_selection = True
                            dirty = True
                    elif k in ("DOWN", "j"):
                        if visible:
                            cols_eff = max(1, grid_cols)
                            sel_r = vs.selected_idx // cols_eff
                            if (
                                vs.view_mode == "grid"
                                and not vs.follow_selection
                                and not (vs.scroll_row <= sel_r < vs.scroll_row + max(1, grid_vis_rows))
                            ):
                                vs.selected_idx = min(len(visible) - 1, vs.scroll_row * cols_eff)
                            else:
                                step = 1 if vs.view_mode == "constellation" else cols_eff
                                vs.selected_idx = min(len(visible) - 1, vs.selected_idx + step)
                            vs.follow_selection = True
                            dirty = True
                    elif k == "PGUP":
                        if visible:
                            cols_eff = max(1, grid_cols)
                            rows_eff = max(1, grid_vis_rows)
                            vs.scroll_row = max(0, vs.scroll_row - rows_eff)
                            vs.selected_idx = min(len(visible) - 1, vs.scroll_row * cols_eff)
                            vs.follow_selection = True
                            dirty = True
                    elif k == "PGDN":
                        if visible:
                            cols_eff = max(1, grid_cols)
                            rows_eff = max(1, grid_vis_rows)
                            max_sr = max(0, (len(visible) - 1) // cols_eff - rows_eff + 1)
                            vs.scroll_row = min(max_sr, vs.scroll_row + rows_eff)
                            vs.selected_idx = min(len(visible) - 1, vs.scroll_row * cols_eff)
                            vs.follow_selection = True
                            dirty = True
                    elif k == "HOME":
                        vs.selected_idx = 0
                        vs.scroll_row = 0
                        vs.follow_selection = True
                        dirty = True
                    elif k in ("-", "_"):
                        step_board_zoom(zoom_out=True)
                    elif k in ("+", "="):
                        step_board_zoom(zoom_out=False)
                    elif k in ("0", "#"):
                        # `#` is right next to Return on German QWERTZ Mac keyboards (easy 1-key Board Zoom cycle!)
                        if k == "#":
                            dispatch_action("cycle_board_cards", None, visible)
                        else:
                            set_board_zoom(6)
                    elif k in ("[", ",", "ö", "Ö"):
                        # `,` / `ö` work effortlessly on German Mac QWERTZ (where `[` requires Option+5)!
                        step_terminal_font_lock(-1)
                    elif k in ("]", ".", "ä", "Ä"):
                        # `.` / `ä` work effortlessly on German Mac QWERTZ (where `]` requires Option+6)!
                        step_terminal_font_lock(+1)
                    elif k == "CTRL_L":
                        prev_grid = None
                        full_redraw = True
                        dirty = True
                    elif k == "g":
                        dispatch_action("cycle_provider_filter", None, visible)
                    elif k == "CTRL_A":
                        if cur_target is not None:
                            enter_stage_for(vs.selected_idx, visible)
                            open_attach_modal(cur_target)
                    elif k in ("END", "G"):
                        if visible:
                            vs.selected_idx = len(visible) - 1
                            vs.follow_selection = True
                            dirty = True
                    elif k == "PREV_SESSION":
                        if visible:
                            vs.selected_idx = (vs.selected_idx - 1) % len(visible)
                            vs.follow_selection = True
                            dirty = True
                    elif k == "NEXT_SESSION":
                        if visible:
                            vs.selected_idx = (vs.selected_idx + 1) % len(visible)
                            vs.follow_selection = True
                            dirty = True
                    elif k.startswith("JUMP_") and k[5:].isdigit():
                        do_jump_to_index(int(k[5:]), visible)
                    elif len(k) == 1 and "1" <= k <= "9":
                        do_jump_to_index(int(k), visible)
                    elif k in ("REORDER_UP", "<"):
                        do_reorder_session(-1, visible)
                    elif k in ("REORDER_DOWN", ">"):
                        do_reorder_session(+1, visible)
                    elif k in ("u", "U", "CTRL_S"):
                        do_toggle_auto_approve(cur_target)
                    elif k == "ENTER":
                        enter_stage_for(vs.selected_idx, visible)
                    elif k in ("CTRL_F", "F", "y", "Y"):
                        if cur_target is not None:
                            start_fork_modal(cur_target, vs.selected_idx)
                    elif k in ("p", "i"):
                        if cur_target is not None:
                            open_prompt_modal(cur_target, answer_mode=False)
                    elif k in ("P", "f", "CTRL_P"):
                        if cur_target is not None:
                            do_toggle_pin(vs.selected_idx, visible)
                    elif k in ("a", "A"):
                        if cur_target is not None:
                            open_prompt_modal(cur_target, answer_mode=True)
                    elif k == "Q":
                        dispatch_action("toggle_only_questions", None, visible)
                    elif k in ("m", "M"):
                        if cur_target is not None:
                            do_toggle_seen(cur_target)
                    elif k in ("d", "D", "K"):
                        if cur_target is not None:
                            do_kill_and_archive(cur_target)
                    elif k in ("z", "Z", "x", "X"):
                        dispatch_action("toggle_archive", None, visible)
                    elif k in ("b", "B"):
                        if cur_target is not None:
                            do_toggle_boot(cur_target)
                    elif k == "R":
                        do_boot_restore()
                    elif k == "r":
                        refresh_all(reload_transcripts=True)
                        set_toast("↻ Refreshed transcripts & live status", "ok", 2.5)
                    elif k in ("n", "N"):
                        dispatch_action("start_rename", None, visible)
                    elif k == "/":
                        dispatch_action("start_search", None, visible)
                    elif k == "S":
                        if cur_target is not None:
                            do_toggle_anchor(cur_target)
                    elif k == "!":
                        do_cycle_notify_mode()
                    elif k == "?":
                        dispatch_action("toggle_help", None, visible)
    finally:
        if hasattr(signal, "SIGWINCH") and old_winch is not None:
            signal.signal(signal.SIGWINCH, old_winch)

    return 0
