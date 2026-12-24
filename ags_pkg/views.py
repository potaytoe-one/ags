"""@programmergrind Bento Grid & Constellation Topology TUI renderers for ags."""

from __future__ import annotations

import datetime as dt
import os
import re
from dataclasses import dataclass

from typing import Any

from . import __version__
from .ansi import (
    BG_CANVAS,
    BG_CARD,
    BG_CARD_BUSY,
    BG_CARD_COMPLETED,
    BG_CARD_DECISION,
    BG_CARD_HOVER,
    BG_CARD_IDLE,
    BG_CARD_LIVE,
    BG_CARD_SEL,
    BG_DIFF_ADD,
    BG_DIFF_DEL,
    BG_INSPECTOR,
    BG_MODAL,
    BG_PILL,
    BG_PILL_ACTIVE,
    BG_PILL_AGY,
    BG_PILL_BOOT_ON,
    BG_PILL_BUSY,
    BG_PILL_CLAUDE,
    BG_PILL_CODEX,
    BG_PILL_COMPLETED,
    BG_PILL_CORAL,
    BG_PILL_DECISION,
    BG_PILL_DECISION_BRIGHT,
    BG_PILL_DISABLE,
    BG_PILL_IDLE,
    BG_PILL_PI,
    BG_PILL_RESUME,
    BG_RIBBON,
    BG_TOPBAR,
    BORDER_BUSY,
    BORDER_BUSY_SEL,
    BORDER_COMPLETED,
    BORDER_COMPLETED_SEL,
    BORDER_DECISION,
    BORDER_DECISION_PULSE,
    BORDER_DECISION_SEL,
    BORDER_DIM,
    BORDER_DISABLED,
    BORDER_HOVER,
    BORDER_IDLE,
    BORDER_IDLE_SEL,
    BORDER_LIVE,
    BORDER_SEL,
    BORDER_WIRE,
    BORDER_WIRE_LIVE,
    BORDER_WIRE_SEL,
    FG_AGY,
    FG_AMBER,
    FG_BOLD,
    FG_BUSY,
    FG_CLAUDE,
    FG_CLOCK,
    FG_CODEX,
    FG_COMPLETED,
    FG_CORAL,
    FG_CYAN,
    FG_DECISION,
    FG_DECISION_TEXT,
    FG_DIFF_ADD,
    FG_DIFF_DEL,
    FG_DIM,
    FG_EMERALD,
    FG_FAINT,
    FG_GOLD,
    FG_IDLE,
    FG_MUTED,
    FG_PI,
    FG_PILL_BOOT_ON,
    FG_PILL_DISABLE,
    FG_PILL_RESUME,
    FG_RED,
    FG_SUB,
    FG_TEXT,
    Canvas,
    short_session_key,
    str_width,
    truncate_to_width,
    wrap_preserve_indent,
    wrap_to_width,
)
from .data import SessionRecord, StageEvent, format_age, format_duration, format_tokens, load_stage_feed
from .mux import get_worktree_badge

_SPINNER_FRAMES = ("✻", "✢", "✳", "✶")


@dataclass
class ViewState:
    view_mode: str = "grid"  # "grid" | "constellation" | "stage"
    prev_overview_mode: str = "grid"  # remembers "grid" or "constellation" when entering "stage"
    selected_idx: int = 0
    hovered_idx: int = -1
    scroll_row: int = 0
    follow_selection: bool = True  # True on keyboard cursor movement; False during free trackpad scrolling
    side_scroll: int = 0
    stage_scroll: int = 0  # lines scrolled up in embedded terminal scrollback (or transcript feed)
    stage_zoom: bool = False  # Ctrl+E toggles full-width embedded terminal zoom inside ags
    pty_snap: Any = None  # Latest PtySnapshot for active embedded terminal
    pty_mode: str = ""  # "pty" | "detached" | "external" | "closed"
    sel_start: tuple[int, int] | None = None  # (doc_row, col) 0-based in scrollback+screen document space
    sel_end: tuple[int, int] | None = None
    sel_dragging: bool = False
    stage_input: str = ""
    stage_drafts: dict[str, str] | None = None
    local_shell_events: dict[str, list[StageEvent]] | None = None
    attachments: dict[str, list[str]] | None = None
    attach_results: list[tuple[str, str, str]] | None = None
    attach_idx: int = 0
    provider_filter: str = "all"  # "all" | "agy" | "claude" | "codex" | "pi"
    new_provider: str = "agy"     # "agy" | "claude" | "codex" | "pi"
    fork_provider: str = ""       # "" (same as source) | "agy" | "claude" | "codex" | "pi"
    use_worktree: bool = False    # Isolate forked/new session in a dedicated Git worktree + branch
    new_auto_approve: bool = False  # Launch new/forked session with safeguarded Auto-Approve (^S)
    pending_auto_dock_cids: set[str] | None = None  # External sessions queued to auto-dock once idle
    confirm_dock_cid: str = ""    # External busy session awaiting dock confirmation
    manual_order: list[str] | None = None  # User-arranged explicit session order
    anchor_cid: str = ""          # User-starred Top-Left quick-access anchor session (`S` / `ags star`)
    notify_mode: str = "bell"     # "bell" | "desktop" | "off"
    anim_tick: int = 0
    hide_disabled: bool = False
    show_archive: bool = False  # False = Clean active Board (<72h + ALL Pins); True = Archive Vault (killed + >72h unpinned)
    only_questions: bool = False
    only_open_windows: bool = True
    search_query: str = ""
    input_mode: str = ""  # "" | "search" | "rename" | "fork_provider" | "fork_name" | "fork_prompt" | "fork_worktree" | "new_provider" | "new_name" | "new_ws" | "new_prompt" | "new_worktree" | "prompt" | "answer" | "attach" | "help"
    rename_cid: str = ""
    input_buf: str = ""
    input_buf2: str = ""
    input_buf3: str = ""
    option_idx: int = -1  # -1 = custom text input, >=0 = quick-reply option index
    toast_msg: str = ""
    toast_kind: str = "ok"  # "ok" | "warn" | "err" | "decision"
    toast_cid: str = ""
    mux_backend_name: str = "term-tab"
    total_unfiltered: int = 0
    disabled_hidden_count: int = 0
    board_cards: int = 6  # Persistent board zoom preset: 4 (2x2) | 6 (3x2, default) | 9 (3x3) | 12 (4x3)
    stage_fixed_cids: list[str] | None = None  # Locks session slot positions while inside Highlight/Stage view
    engaged_mru: list[str] | None = None       # MRU list of engaged conversation_ids
    top_left_cid: str = ""                     # Latched Top-Left "Last Engaged" chat (never hops on tab clicks!)
    fork_name_selected: bool = False           # Highlights pre-filled fork name so typing replaces immediately
    clock_override: str = ""  # For deterministic headless tests if needed


def project_doc_selection_to_viewport(
    sel_start: tuple[int, int] | None,
    sel_end: tuple[int, int] | None,
    snap: Any,
    pty_w: int,
) -> tuple[tuple[int, int], tuple[int, int]] | None:
    """Project document-space `(doc_row, col)` selection endpoints onto the current visible PTY viewport."""
    if sel_start is None or sel_end is None or sel_start == sel_end or snap is None:
        return None
    rle_rows = getattr(snap, "rle_rows", None) or []
    n_vis = len(rle_rows)
    if n_vis <= 0:
        return None
    sb_len = max(0, int(getattr(snap, "scrollback_len", 0) or 0))
    off = max(0, int(getattr(snap, "scroll_offset", 0) or 0))
    end_idx = max(0, (sb_len + n_vis) - off)
    start_idx = max(0, end_idx - n_vis)

    (d0, c0), (d1, c1) = (sel_start, sel_end) if sel_start <= sel_end else (sel_end, sel_start)
    if d1 < start_idx or d0 >= end_idx:
        return None
    vr0, vc0 = (0, 0) if d0 < start_idx else (d0 - start_idx, c0)
    vr1, vc1 = (n_vis - 1, max(0, pty_w - 1)) if d1 >= end_idx else (d1 - start_idx, c1)
    return ((vr0, vc0), (vr1, vc1))


def compute_stage_pty_geometry(
    term_w: int, term_h: int, zoom_full: bool = False, has_banner: bool = False
) -> tuple[int, int, int, int, int, int]:
    """Return (stage_x, stage_w, pty_x, pty_y, pty_w, pty_h) for exact PTY-to-Canvas cell alignment.

    Always uses a single Left Rail (when `term_w >= 88` and not in Full Zoom `^E`) and dedicates
    100% of the remaining horizontal width to the embedded terminal (zero wasted right-side space).
    """
    body_y = 3
    total_h = max(10, term_h - body_y)
    if zoom_full or term_w < 88:
        stage_x = 1
        stage_w = max(36, term_w - 2)
    else:
        rail_w = max(24, min(30, int(term_w * 0.18)))
        stage_x = 1 + rail_w + 2
        stage_w = max(48, term_w - stage_x - 1)

    pty_x = stage_x + 2
    pty_w = max(20, stage_w - 4)
    pty_y = body_y + 3
    pty_h = max(5, total_h - 4)
    return stage_x, stage_w, pty_x, pty_y, pty_w, pty_h


def _short_path(path: str) -> str:
    home = os.path.expanduser("~")
    if path.startswith(home):
        rel = path[len(home) :]
        return "~" + rel if rel else "~"
    return path


def _provider_style(provider: str, dimmed: bool = False) -> tuple[str, str, str]:
    """Return (label, fg_color, pill_bg) for 'agy' vs 'claude' vs 'codex' vs 'pi'."""
    if provider == "claude":
        return ("claude", FG_DIM if dimmed else FG_CLAUDE, BG_PILL_CLAUDE)
    if provider == "codex":
        return ("codex", FG_DIM if dimmed else FG_CODEX, BG_PILL_CODEX)
    if provider == "pi":
        return ("pi", FG_DIM if dimmed else FG_PI, BG_PILL_PI)
    return ("agy", FG_DIM if dimmed else FG_AGY, BG_PILL_AGY)


def _status_theme(
    s: SessionRecord, selected: bool = False, anim_tick: int = 0
) -> tuple[str, str, str, str, str, str]:
    """Return (glyph, fg_color, pill_bg, border_fg, card_bg, status_label).

    Strict 3-color status model:
      - Busy      -> Yellow/Orange (`FG_BUSY`)
      - Completed -> Green (`FG_COMPLETED`): completed a task given by user
      - Idle      -> Blue (`FG_IDLE`): idle
      - (Disabled -> Dim gray if explicitly turned off)
    """
    spin = _SPINNER_FRAMES[anim_tick % len(_SPINNER_FRAMES)]
    if s.is_archived and not s.is_live:
        b_fg = BORDER_HOVER if selected else BORDER_DISABLED
        lbl_a = "ARCHIVED >72h" if s.archive_reason == "72h" else "ARCHIVED"
        return ("⊘", FG_DIM, BG_PILL, b_fg, BG_CANVAS, lbl_a)
    if s.disabled or s.session_state == "disabled":
        b_fg = BORDER_HOVER if selected else BORDER_DISABLED
        return ("⊘", FG_DIM, BG_PILL, b_fg, BG_CANVAS, "DISABLED")
    if s.needs_decision and s.is_live:
        pulse_on = (anim_tick % 2) == 0
        b_fg = BORDER_DECISION_SEL if selected else (BORDER_DECISION_PULSE if pulse_on else BORDER_DECISION)
        p_bg = BG_PILL_DECISION_BRIGHT if pulse_on else BG_PILL_DECISION
        return ("◆", FG_BOLD, p_bg, b_fg, BG_CARD_DECISION, "NEEDS DECISION")
    if s.sending_prompt or s.is_thinking or s.session_state == "busy":
        b_fg = BORDER_BUSY_SEL if selected else BORDER_BUSY
        sub_lbl = (
            f"BUSY · {s.active_subagents} SUB{'S' if s.active_subagents > 1 else ''}"
            if s.active_subagents > 0
            else "BUSY"
        )
        return (spin, FG_BUSY, BG_PILL_BUSY, b_fg, BG_CARD_BUSY, sub_lbl)
    if s.session_state == "closed" or not s.is_live:
        b_fg = BORDER_HOVER if selected else BORDER_DIM
        return ("○", FG_MUTED, BG_PILL, b_fg, BG_CARD, "CLOSED")
    if s.session_state == "completed":
        b_fg = BORDER_COMPLETED_SEL if selected else BORDER_COMPLETED
        return ("●", FG_COMPLETED, BG_PILL_COMPLETED, b_fg, BG_CARD_COMPLETED, "COMPLETED")
    b_fg = BORDER_IDLE_SEL if selected else BORDER_IDLE
    return ("●", FG_IDLE, BG_PILL_IDLE, b_fg, BG_CARD_IDLE, "IDLE")


def _status_visuals(s: SessionRecord, anim_tick: int = 0) -> tuple[str, str, str, str, str]:
    """Return (glyph, fg_color, pill_bg, full_label, short_label)."""
    glyph, fg_c, pill_bg, _b_fg, _c_bg, lbl = _status_theme(s, selected=False, anim_tick=anim_tick)
    if lbl == "NEEDS DECISION":
        short_l = "DECIDE"
    elif lbl.startswith("BUSY · ") and s.active_subagents > 0:
        short_l = f"BUSY+{s.active_subagents}"
    elif lbl == "COMPLETED":
        short_l = "DONE"
    elif lbl.startswith("ARCHIVED"):
        short_l = "ARCH"
    elif lbl == "DISABLED":
        short_l = "OFF"
    elif lbl == "CLOSED":
        short_l = "SHUT"
    else:
        short_l = lbl
    return (glyph, fg_c, pill_bg, lbl, short_l)


def _status_badge(s: SessionRecord, anim_tick: int = 0) -> tuple[str, str, str]:
    """Return (glyph, fg_color, status_word)."""
    glyph, fg_c, _bg_c, full_lbl, _short_lbl = _status_visuals(s, anim_tick)
    return (glyph, fg_c, full_lbl.lower())


def _resume_cmd_pair(s: SessionRecord, cid_override: str = "") -> tuple[str, str]:
    """Return (full_copy_paste_cmd, compact_copy_paste_cmd) for crash-proof session recovery."""
    cid = (cid_override or s.conversation_id or "").strip()
    sid = (short_session_key(cid) if cid_override else (s.short_id or short_session_key(cid))).strip()
    if not cid or cid.startswith(("new", "frk")):
        c = f"ags resume {sid}"
        return c, c
    if s.provider == "claude":
        return f"claude -r {cid}", f"claude -r {sid}"
    if s.provider == "codex":
        return f"codex resume {cid}", f"ags resume {sid}"
    if s.provider == "pi":
        return f"pi --session {cid}", f"ags resume {sid}"
    # Inside any new `agy` session, `/resume <full-uuid>` and `/resume <8-char-prefix>` both work natively!
    return f"/resume {cid}", f"/resume {sid}"


def _draw_top_border_header(
    canvas: Canvas,
    x: int,
    y: int,
    w: int,
    s: SessionRecord,
    bg: str,
    anim_tick: int = 0,
    dimmed: bool = False,
    selected: bool = False,
    card_idx: int | None = None,
    inline_rename_buf: str | None = None,
    show_pin_chip: bool = False,
    show_repo: bool = True,
    live_cid_override: str = "",
) -> bool:
    """Embed prominent bold white title + distinct `agy`/`claude` badge + copy-paste `/resume` in top border."""
    if w < 18:
        return False
    glyph, glyph_fg, _ = _status_badge(s, anim_tick)
    prov_lbl, prov_fg, _ = _provider_style(s.provider, dimmed=dimmed)

    # Inline 'then-and-there' title editing directly in the card / Center Stage top border!
    if inline_rename_buf is not None:
        hint = " Enter↵ · Esc✕ "
        hw = str_width(hint)
        right_lim = (x + w - 2 - hw) if (w > hw + 24) else (x + w - 2)
        if right_lim < x + w - 2:
            canvas.put_text(right_lim, y, hint, max_w=hw, fg=FG_MUTED, bg=BG_MODAL)
        cx = x + 1
        cx += canvas.put_text(cx, y, " ✎ ", fg=FG_GOLD, bg=BG_MODAL, bold=True)
        edit_w = max(6, right_lim - cx - 1)
        canvas.fill_rect(cx, y, edit_w, 1, bg=BG_CANVAS)
        disp = inline_rename_buf + "█"
        if str_width(disp) > edit_w - 2:
            disp = "…" + disp[-(max(2, edit_w - 4)) :]
        canvas.put_text(cx + 1, y, disp, max_w=max(1, edit_w - 1), fg=FG_BOLD, bg=BG_CANVAS, bold=True)
        return False

    # Right-aligned optional pin badge + repo tag inside top border
    right_anchor = x + w - 2
    if show_repo:
        repo_str = f" {truncate_to_width(s.repo_tag, max(5, min(18, w // 4)))} "
        repo_w = str_width(repo_str)
        if right_anchor - repo_w > x + 18:
            right_anchor -= repo_w
            canvas.put_text(right_anchor, y, repo_str, max_w=repo_w, fg=FG_DIM if dimmed else FG_MUTED, bg=bg)

    if show_pin_chip and card_idx is not None:
        if s.pinned_slot >= 0:
            pin_lbl = " ◈ PINNED (^P) "
            pin_fg = FG_GOLD
            pin_bg = BG_PILL_BUSY
        else:
            pin_lbl = " + Pin (^P) "
            pin_fg = FG_GOLD
            pin_bg = BG_PILL
        pin_w = str_width(pin_lbl)
        if right_anchor - pin_w > x + 22:
            right_anchor -= pin_w
            canvas.draw_pill(
                right_anchor,
                y,
                pin_lbl,
                fg=pin_fg,
                bg=pin_bg,
                bold=True,
                action="card_toggle_pin",
                payload=card_idx,
            )

    # Left-aligned ` [1] [▸] ● agy · Bold Prominent White Title ✎ `
    cx = x + 1
    if selected:
        cx += canvas.put_text(cx, y, " ▸", fg=FG_BOLD, bg=bg, bold=True)
    if card_idx is not None and not show_pin_chip:
        cx += canvas.put_text(
            cx,
            y,
            f" [{card_idx + 1}]",
            fg=FG_GOLD if selected else (FG_DIM if dimmed else FG_SUB),
            bg=bg,
            bold=selected,
        )
    cx += canvas.put_text(cx, y, f" {glyph} ", fg=FG_DIM if dimmed else glyph_fg, bg=bg, bold=True)
    cx += canvas.put_text(cx, y, prov_lbl, fg=prov_fg, bg=bg, bold=True)
    cx += canvas.put_text(cx, y, " · ", fg=FG_DIM, bg=bg)

    title_start = cx
    title_avail = max(4, right_anchor - cx - 3)
    written = canvas.put_text(
        cx,
        y,
        s.title,
        max_w=title_avail,
        fg=FG_DIM if dimmed else FG_BOLD,
        bg=bg,
        bold=not dimmed,
    )
    cx += written
    if cx + 2 <= right_anchor and not dimmed:
        ew = canvas.put_text(cx, y, " ✎ ", max_w=max(1, right_anchor - cx), fg=FG_MUTED if not selected else FG_SUB, bg=bg)
        cx += ew
    elif cx < right_anchor:
        canvas.put_char(cx, y, " ", fg=FG_DIM, bg=bg)
        cx += 1

    # Clicking directly on the title or `✎` renames right then and there!
    if card_idx is not None and cx > title_start:
        canvas.register_hitbox(title_start, y, cx - 1, y, "card_rename", card_idx)

    # Alongside every heading: show directly copy-pasteable `/resume <conversation-id>` command!
    full_rcmd, short_rcmd = _resume_cmd_pair(s, cid_override=live_cid_override)
    rem_hdr = right_anchor - cx - 1
    chosen_rcmd = ""
    if rem_hdr >= str_width(full_rcmd) + 2:
        chosen_rcmd = full_rcmd
    elif rem_hdr >= str_width(short_rcmd) + 2:
        chosen_rcmd = short_rcmd
    if chosen_rcmd:
        pill_txt = f" {chosen_rcmd} "
        canvas.draw_pill(
            cx,
            y,
            pill_txt,
            fg=FG_DIM if dimmed else FG_CYAN,
            bg=BG_PILL,
            bold=False,
            action="copy_resume_cmd" if card_idx is not None else None,
            payload=card_idx,
            max_w=rem_hdr,
        )
        return True
    return False


def _draw_top_bars(
    canvas: Canvas, sessions: list[SessionRecord], all_sessions: list[SessionRecord], vs: ViewState
) -> None:
    w = canvas.width
    canvas.fill_rect(0, 0, w, 1, bg=BG_TOPBAR)
    canvas.fill_rect(0, 1, w, 1, bg=BG_RIBBON)

    # Reserve far top-right ` v<version> ` badge first so it is ALWAYS visible at every window width!
    ver_pill = f" v{__version__} "
    ver_w = str_width(ver_pill)
    ver_x = max(1, w - ver_w - 1) if w >= 36 else w
    left_pill_cap = max(24, ver_x - 1)

    # Row 0 Left: 0:ags* · ~/developer + view badge + filter badges
    cx = 1
    cx += canvas.put_text(cx, 0, "0:ags*", fg=FG_CORAL, bg=BG_TOPBAR, bold=True)
    cx += canvas.put_text(cx, 0, " · ", fg=FG_DIM, bg=BG_TOPBAR)
    cwd_short = _short_path(os.getcwd())
    cx += canvas.put_text(cx, 0, cwd_short, max_w=min(20, max(6, left_pill_cap - cx - 16)), fg=FG_SUB, bg=BG_TOPBAR)
    cx += 2

    def _draw_r0_pill(lbl_p: str, fg_p: str, bg_p: str, bold_p: bool, act_p: str) -> None:
        nonlocal cx
        pw_p = str_width(lbl_p)
        if cx + 1 + pw_p <= left_pill_cap:
            cx += 1
            cx += canvas.draw_pill(cx, 0, lbl_p, fg=fg_p, bg=bg_p, bold=bold_p, action=act_p)

    if vs.view_mode == "stage":
        view_label = " ↗ FULL TERM " if vs.stage_zoom else " ▣ TERMINAL "
    elif vs.show_archive:
        view_label = " ⊘ ARCHIVE VAULT "
    elif vs.view_mode == "constellation":
        view_label = " ✦ TOPOLOGY "
    else:
        view_label = " ▣ BOARD "
    if cx + str_width(view_label) <= left_pill_cap:
        cx += canvas.draw_pill(
            cx,
            0,
            view_label,
            fg=FG_GOLD if vs.show_archive else FG_BOLD,
            bg=BG_PILL_BUSY if vs.show_archive else (BG_PILL_CORAL if vs.view_mode in ("constellation", "stage") else BG_PILL_ACTIVE),
            bold=True,
            action="toggle_archive" if vs.show_archive else "toggle_view",
        )

    if vs.search_query:
        _draw_r0_pill(f" ⌕ {truncate_to_width(vs.search_query, 16)} ✕ ", FG_GOLD, BG_PILL_BOOT_ON, False, "clear_search")
    if vs.hide_disabled and vs.disabled_hidden_count > 0:
        _draw_r0_pill(f" ⊘ {vs.disabled_hidden_count} hidden ", FG_MUTED, BG_PILL, False, "toggle_hide_disabled")

    # Provider filter pill (`ALL` | `agy` | `claude` | `codex` | `pi`)
    if vs.provider_filter == "agy":
        pf_lbl, pf_fg, pf_bg = " ● agy only (g) ", FG_AGY, BG_PILL_AGY
    elif vs.provider_filter == "claude":
        pf_lbl, pf_fg, pf_bg = " ● claude only (g) ", FG_CLAUDE, BG_PILL_CLAUDE
    elif vs.provider_filter == "codex":
        pf_lbl, pf_fg, pf_bg = " ● codex only (g) ", FG_CODEX, BG_PILL_CODEX
    elif vs.provider_filter == "pi":
        pf_lbl, pf_fg, pf_bg = " ● pi only (g) ", FG_PI, BG_PILL_PI
    else:
        pf_lbl, pf_fg, pf_bg = " all agents (g) ", FG_SUB, BG_PILL
    _draw_r0_pill(pf_lbl, pf_fg, pf_bg, (vs.provider_filter != "all"), "cycle_provider_filter")

    if vs.view_mode == "grid":
        _draw_r0_pill(f" ⊞ {vs.board_cards}/board (-/+) ", FG_IDLE, BG_PILL_IDLE, True, "cycle_board_cards")

    n_archived = sum(1 for s in all_sessions if s.is_archived)
    n_open = sum(1 for s in all_sessions if (s.is_live or s.sending_prompt or s.is_thinking) and not s.is_archived)
    n_closed = sum(
        1 for s in all_sessions if not (s.is_live or s.sending_prompt or s.is_thinking) and not s.is_archived
    )
    if not vs.show_archive:
        n_decide = sum(1 for s in all_sessions if s.is_live and not s.disabled and not s.is_archived and s.needs_decision)
        if n_decide > 0 or vs.only_questions:
            dec_pulse = (vs.anim_tick % 2) == 0
            dec_lbl = f" ◆ {n_decide} DECIDE (Q) " if n_decide > 0 else " ◆ Waiting filter (Q) "
            dec_bg = (BG_PILL_DECISION_BRIGHT if dec_pulse else BG_PILL_DECISION) if n_decide > 0 else BG_PILL_BUSY
            _draw_r0_pill(dec_lbl, FG_BOLD, dec_bg, True, "toggle_only_questions")
        open_filter_lbl = (
            f" ● {n_open} live (w) "
            if vs.only_open_windows
            else f" ○ +{n_closed} closed (w) "
        )
        _draw_r0_pill(
            open_filter_lbl,
            FG_PILL_RESUME if vs.only_open_windows else FG_GOLD,
            BG_PILL_RESUME if vs.only_open_windows else BG_PILL_BUSY,
            True,
            "toggle_only_open",
        )
    arch_pill_lbl = (
        f" ← BACK TO BOARD ({n_open} active · z/Esc) "
        if vs.show_archive
        else f" ⊘ Archive: {n_archived} (z) "
    )
    _draw_r0_pill(
        arch_pill_lbl,
        FG_BOLD if vs.show_archive else (FG_GOLD if n_archived else FG_MUTED),
        BG_PILL_CORAL if vs.show_archive else BG_PILL,
        vs.show_archive or bool(n_archived),
        "toggle_archive",
    )
    if not vs.show_archive:
        if vs.notify_mode == "desktop":
            nf_lbl, nf_fg, nf_bg = " ✦ Alert (!) ", FG_GOLD, BG_PILL_BOOT_ON
        elif vs.notify_mode == "off":
            nf_lbl, nf_fg, nf_bg = " ⊘ Mute (!) ", FG_MUTED, BG_PILL
        else:
            nf_lbl, nf_fg, nf_bg = " ♪ Bell (!) ", FG_CYAN, BG_PILL
        _draw_r0_pill(nf_lbl, nf_fg, nf_bg, (vs.notify_mode == "desktop"), "cycle_notify_mode")

    # Row 0 Right: always-visible top-right `v<version>` pill + live status counts to its left!
    right_edge = w - 1
    if w >= 36:
        canvas.draw_pill(
            ver_x,
            0,
            ver_pill,
            fg=FG_CYAN,
            bg=BG_PILL_AGY,
            bold=True,
            action="toggle_help",
        )
        right_edge = ver_x - 2

    live_pool = [s for s in all_sessions if (s.is_live or s.sending_prompt or s.is_thinking) and not s.disabled]
    n_agy = sum(1 for s in live_pool if s.provider == "agy")
    n_claude = sum(1 for s in live_pool if s.provider == "claude")
    n_codex = sum(1 for s in live_pool if s.provider == "codex")
    n_pi = sum(1 for s in live_pool if s.provider == "pi")
    n_busy = sum(
        1 for s in live_pool if s.sending_prompt or s.is_thinking or s.session_state == "busy"
    )
    n_done = sum(
        1
        for s in live_pool
        if not (s.sending_prompt or s.is_thinking)
        and s.session_state == "completed"
    )
    n_idle = sum(
        1
        for s in live_pool
        if not (s.sending_prompt or s.is_thinking)
        and s.session_state == "idle"
    )
    n_pinned = sum(1 for s in sessions if s.pinned_slot >= 0)
    tot_tokens = sum(s.tokens for s in sessions)
    pin_part = f" · ◈ {n_pinned} pinned" if n_pinned else ""
    right_str = (
        f"{n_agy} agy · {n_claude} claude · {n_codex} codex · {n_pi} pi{pin_part} · "
        f"✻ {n_busy} busy · ● {n_done} completed · ● {n_idle} idle · ↓ {format_tokens(tot_tokens)}"
    )
    rw = str_width(right_str)
    if right_edge - rw > cx + 2:
        rx = right_edge - rw
        rx += canvas.put_text(rx, 0, f"{n_agy} agy", fg=FG_AGY, bg=BG_TOPBAR, bold=True)
        rx += canvas.put_text(rx, 0, " · ", fg=FG_DIM, bg=BG_TOPBAR)
        rx += canvas.put_text(rx, 0, f"{n_claude} claude", fg=FG_CLAUDE, bg=BG_TOPBAR, bold=True)
        rx += canvas.put_text(rx, 0, " · ", fg=FG_DIM, bg=BG_TOPBAR)
        rx += canvas.put_text(rx, 0, f"{n_codex} codex", fg=FG_CODEX, bg=BG_TOPBAR, bold=True)
        rx += canvas.put_text(rx, 0, " · ", fg=FG_DIM, bg=BG_TOPBAR)
        rx += canvas.put_text(rx, 0, f"{n_pi} pi", fg=FG_PI, bg=BG_TOPBAR, bold=True)
        if n_pinned:
            rx += canvas.put_text(rx, 0, " · ", fg=FG_DIM, bg=BG_TOPBAR)
            rx += canvas.put_text(rx, 0, f"◈ {n_pinned} pinned", fg=FG_GOLD, bg=BG_TOPBAR, bold=True)
        rx += canvas.put_text(rx, 0, " · ", fg=FG_DIM, bg=BG_TOPBAR)
        rx += canvas.put_text(rx, 0, f"✻ {n_busy} busy", fg=FG_BUSY, bg=BG_TOPBAR, bold=True)
        rx += canvas.put_text(rx, 0, " · ", fg=FG_DIM, bg=BG_TOPBAR)
        rx += canvas.put_text(rx, 0, f"● {n_done} completed", fg=FG_COMPLETED, bg=BG_TOPBAR, bold=True)
        rx += canvas.put_text(rx, 0, " · ", fg=FG_DIM, bg=BG_TOPBAR)
        rx += canvas.put_text(rx, 0, f"● {n_idle} idle", fg=FG_IDLE, bg=BG_TOPBAR, bold=True)
        rx += canvas.put_text(rx, 0, " · ", fg=FG_DIM, bg=BG_TOPBAR)
        canvas.put_text(rx, 0, f"↓ {format_tokens(tot_tokens)}", fg=FG_SUB, bg=BG_TOPBAR, bold=True)
    else:
        compact_str = f"✻ {n_busy} busy · ● {n_done} completed · ● {n_idle} idle"
        cw = str_width(compact_str)
        mini_str = f"✻{n_busy} · ●{n_done} · ●{n_idle}"
        mw_s = str_width(mini_str)
        if right_edge - cw > cx + 1:
            rx = right_edge - cw
            rx += canvas.put_text(rx, 0, f"✻ {n_busy} busy", fg=FG_BUSY, bg=BG_TOPBAR, bold=True)
            rx += canvas.put_text(rx, 0, " · ", fg=FG_DIM, bg=BG_TOPBAR)
            rx += canvas.put_text(rx, 0, f"● {n_done} completed", fg=FG_COMPLETED, bg=BG_TOPBAR, bold=True)
            rx += canvas.put_text(rx, 0, " · ", fg=FG_DIM, bg=BG_TOPBAR)
            canvas.put_text(rx, 0, f"● {n_idle} idle", fg=FG_IDLE, bg=BG_TOPBAR, bold=True)
        elif right_edge - mw_s > cx + 1:
            rx = right_edge - mw_s
            rx += canvas.put_text(rx, 0, f"✻{n_busy}", fg=FG_BUSY, bg=BG_TOPBAR, bold=True)
            rx += canvas.put_text(rx, 0, " · ", fg=FG_DIM, bg=BG_TOPBAR)
            rx += canvas.put_text(rx, 0, f"●{n_done}", fg=FG_COMPLETED, bg=BG_TOPBAR, bold=True)
            rx += canvas.put_text(rx, 0, " · ", fg=FG_DIM, bg=BG_TOPBAR)
            canvas.put_text(rx, 0, f"●{n_idle}", fg=FG_IDLE, bg=BG_TOPBAR, bold=True)

    # Row 1: Airy action pills (2-col spacing) or active inline search bar
    if vs.input_mode == "search":
        sx = 1
        sx += canvas.put_text(sx, 1, "⌕ SEARCH / FILTER: ", fg=FG_GOLD, bg=BG_RIBBON, bold=True)
        sx += canvas.put_text(sx, 1, vs.input_buf + "█", max_w=max(10, w - sx - 28), fg=FG_BOLD, bg=BG_RIBBON)
        hint = "Enter: keep · Esc: cancel"
        canvas.put_text(max(sx + 2, w - len(hint) - 2), 1, hint, fg=FG_MUTED, bg=BG_RIBBON)
        return

    bx = 1
    cur_sel = sessions[vs.selected_idx] if sessions and 0 <= vs.selected_idx < len(sessions) else None
    cur_is_live = bool(cur_sel and cur_sel.is_live)
    if vs.view_mode == "stage":
        zoom_lbl = " ⊟ RAILS (^E) " if vs.stage_zoom else " ↗ FULL ZOOM (^E) "
        pos_lbl = f"{vs.selected_idx + 1}/{max(1, len(sessions))}"
        is_cur_pinned = bool(cur_sel and cur_sel.pinned_slot >= 0)
        pin_top_lbl = " ◈ PINNED (^P) " if is_cur_pinned else " ◈ PIN (^P) "
        is_cur_auto = bool(
            cur_sel
            and (
                cur_sel.auto_approve
                or (vs.pty_snap is not None and getattr(vs.pty_snap, "auto_approve", False))
            )
        )
        auto_top_lbl = " ⚡ AUTO-SAFE (^S) " if is_cur_auto else " ⚡ AUTO: OFF (^S) "
        pills = [
            (" ← BOARD (^B) ", FG_BOLD, BG_PILL_CORAL, True, "exit_stage"),
            (" + NEW (^T) ", FG_EMERALD, BG_PILL_COMPLETED, True, "new_session"),
            (" ◀ PREV (⌥↑) ", FG_TEXT, BG_PILL_ACTIVE, True, "stage_prev_session"),
            (f" {pos_lbl} ▶ (⌥↓) ", FG_TEXT, BG_PILL_ACTIVE, True, "stage_next_session"),
            (auto_top_lbl, FG_EMERALD if is_cur_auto else FG_SUB, BG_PILL_COMPLETED if is_cur_auto else BG_PILL, is_cur_auto, "toggle_auto_approve"),
            (pin_top_lbl, FG_GOLD, BG_PILL_BUSY if is_cur_pinned else BG_PILL, True, "toggle_pin_current"),
            (" ⎘ COPY (^Y) ", FG_CYAN, BG_PILL_AGY, True, "copy_terminal_text"),
            (zoom_lbl, FG_IDLE, BG_PILL_IDLE, True, "toggle_stage_zoom"),
            (" ↗ WINDOW (⌥O) ", FG_PILL_RESUME, BG_PILL_RESUME, True, "reopen_window"),
            (" ├ FORK (^F) ", FG_GOLD, BG_PILL_BUSY, True, "start_fork"),
            (" + FILE (^A) ", FG_CYAN, BG_PILL, False, "start_attach"),
            (" ? ", FG_MUTED, BG_PILL, False, "toggle_help"),
        ]
    elif vs.show_archive:
        pills = [
            (" ← BACK TO BOARD (z / Esc) ", FG_BOLD, BG_PILL_CORAL, True, "toggle_archive"),
            (" ↺ RESTORE TO BOARD (d) ", FG_EMERALD, BG_PILL_COMPLETED, True, "kill_archive_current"),
            (" ▶ PEEK / OPEN (Enter) ", FG_TEXT, BG_PILL_ACTIVE, True, "enter_stage"),
            (" ◈ PIN TO BOARD (f) ", FG_GOLD, BG_PILL_BUSY, True, "toggle_pin_current"),
            (" ├ FORK (F) ", FG_GOLD, BG_PILL, False, "start_fork"),
            (" ⌕ (/) ", FG_SUB, BG_PILL, False, "start_search"),
            (" ? ", FG_MUTED, BG_PILL, False, "toggle_help"),
        ]
    else:
        open_pill = (
            (" ↗ WINDOW (o) ", FG_PILL_RESUME, BG_PILL_RESUME, True, "open_window")
            if cur_is_live
            else (" ↺ REOPEN (O) ", FG_SUB, BG_PILL, False, "reopen_window")
        )
        closed_pins_n = sum(
            1
            for s_it in all_sessions
            if (s_it.pinned_slot >= 0 or s_it.boot_enabled) and not s_it.is_live and not s_it.disabled
        )
        pills = [
            (" ▶ TERMINAL (Enter) ", FG_BOLD, BG_PILL_CORAL, True, "enter_stage"),
        ]
        if closed_pins_n > 0:
            pills.append((f" ✦ WAKE {closed_pins_n} PINNED (R) ", FG_GOLD, BG_PILL_BOOT_ON, True, "boot_restore"))
        pills.extend([
            open_pill,
            (" ├ FORK (F) ", FG_GOLD, BG_PILL_BUSY, True, "start_fork"),
            (" ◈ PIN (f) ", FG_GOLD, BG_PILL, True, "toggle_pin_current"),
            (" ⊘ KILL & ARCHIVE (d) ", FG_PILL_DISABLE, BG_PILL_DISABLE, True, "kill_archive_current"),
            (" ✎ RENAME (n) ", FG_TEXT, BG_PILL_ACTIVE, False, "start_rename"),
            (" + NEW (c) ", FG_PILL_RESUME, BG_PILL, False, "new_session"),
            (" ⌕ (/) ", FG_SUB, BG_PILL, False, "start_search"),
            (" ? ", FG_MUTED, BG_PILL, False, "toggle_help"),
        ])
    # Reserve space on the right side of Row 1 whenever a toast/decision notification is active
    # so trailing toolbar pills NEVER squeeze out or clip notifications in Stage mode!
    toast_pill = ""
    if vs.toast_msg and w >= 48:
        max_toast_w = min(max(26, (w * 46) // 100), max(22, w - 30))
        toast_body = truncate_to_width(vs.toast_msg, max(12, max_toast_w - 2))
        toast_pill = f" {toast_body} "
    pill_right_lim = (w - str_width(toast_pill) - 3) if toast_pill else (w - 1)

    for label, fg, bg, is_bold, act in pills:
        pw = str_width(label)
        if bx + pw >= pill_right_lim:
            break
        bx += canvas.draw_pill(bx, 1, label, fg=fg, bg=bg, bold=is_bold, action=act)
        bx += 2

    # Right side of Row 1: crisp boxed toast / clickable decision alert banner
    if toast_pill:
        tw = str_width(toast_pill)
        tx_toast = max(bx, w - tw - 1)
        if vs.toast_kind == "decision":
            pulse_t = (vs.anim_tick % 2) == 0
            canvas.draw_pill(
                tx_toast,
                1,
                toast_pill,
                fg=FG_BOLD,
                bg=BG_PILL_DECISION_BRIGHT if pulse_t else BG_PILL_DECISION,
                bold=True,
                action="jump_to_decision",
                payload=vs.toast_cid,
            )
        else:
            t_fg = FG_EMERALD if vs.toast_kind == "ok" else (FG_GOLD if vs.toast_kind == "warn" else FG_RED)
            t_bg = BG_PILL_COMPLETED if vs.toast_kind == "ok" else (BG_PILL_BUSY if vs.toast_kind == "warn" else BG_PILL_DISABLE)
            canvas.draw_pill(tx_toast, 1, toast_pill, fg=t_fg, bg=t_bg, bold=True)


def _fit_wt_badge(raw_badge: str, avail_inner_w: int) -> str:
    """Compact a worktree badge (`⎇ <branch> [+NΔ]`) to fit `avail_inner_w` without clipping `+NΔ`."""
    if not raw_badge or avail_inner_w < 5:
        return ""
    if str_width(raw_badge) <= avail_inner_w:
        return raw_badge
    tail = ""
    head = raw_badge
    plus_idx = raw_badge.rfind(" +")
    if plus_idx > 0 and raw_badge.endswith("Δ"):
        tail = raw_badge[plus_idx:]
        head = raw_badge[:plus_idx]
    branch = head[2:].strip() if head.startswith("⎇") else head.strip()
    prefix = "⎇ "
    rem_for_branch = avail_inner_w - str_width(prefix) - str_width(tail)
    if rem_for_branch >= 3:
        return f"{prefix}{truncate_to_width(branch, rem_for_branch)}{tail}"
    if tail and avail_inner_w >= str_width("⎇" + tail):
        return f"⎇{tail}"
    if avail_inner_w >= 5:
        return truncate_to_width(head, avail_inner_w)
    return ""


def _draw_tool_call_line(
    canvas: Canvas, x: int, y: int, max_w: int, call_str: str, bg: str, dimmed: bool = False
) -> None:
    if max_w <= 4:
        return
    dot_fg = FG_DIM if dimmed else FG_SUB
    name_fg = FG_DIM if dimmed else FG_BOLD
    arg_fg = FG_DIM if dimmed else FG_MUTED

    cx = x
    cx += canvas.put_text(cx, y, "● ", max_w=2, fg=dot_fg, bg=bg)
    paren = call_str.find("(")
    if paren != -1:
        tname = call_str[:paren]
        targ = call_str[paren:]
        nw = canvas.put_text(cx, y, tname, max_w=max(1, max_w - 2), fg=name_fg, bg=bg, bold=not dimmed)
        cx += nw
        rem = max_w - (cx - x)
        if rem > 1:
            canvas.put_text(cx, y, targ, max_w=rem, fg=arg_fg, bg=bg)
    else:
        canvas.put_text(cx, y, call_str, max_w=max_w - 2, fg=name_fg, bg=bg, bold=not dimmed)


def _draw_bento_card(
    canvas: Canvas,
    x: int,
    y: int,
    w: int,
    h: int,
    s: SessionRecord,
    idx: int,
    selected: bool,
    hovered: bool,
    anim_tick: int = 0,
    inline_rename_buf: str | None = None,
) -> None:
    if w < 18 or h < 7:
        return

    st_glyph, st_fg, st_pill_bg, border_fg, card_bg, st_lbl = _status_theme(
        s, selected=selected, anim_tick=anim_tick
    )
    is_busy = not s.disabled and (s.sending_prompt or s.is_thinking or s.session_state == "busy")
    is_decision = bool(not s.disabled and s.is_live and s.needs_decision)
    if hovered and not selected and not s.disabled and not is_decision:
        card_bg = BG_CARD_HOVER

    # Register whole-card selection hitbox first so inner action pills override it
    canvas.register_hitbox(x, y, x + w - 1, y + h - 1, "select_card", idx)
    canvas.draw_box(
        x,
        y,
        w,
        h,
        border_fg=border_fg,
        bg=card_bg,
        bold_border=selected or is_decision or is_busy or s.session_state == "completed",
        heavy_border=selected or is_decision,
    )

    pad_x = 3 if w >= 44 else 2
    ix = x + pad_x
    iw = max(1, w - pad_x * 2)
    dim = s.disabled and not selected

    # 1. Prominent Title + `agy`/`claude` + inline `✎` rename + `/resume <id>` across Top Border (`y`)
    drew_hdr_resume = _draw_top_border_header(
        canvas,
        x,
        y,
        w,
        s,
        bg=card_bg,
        anim_tick=anim_tick,
        dimmed=dim,
        selected=selected,
        card_idx=idx,
        inline_rename_buf=inline_rename_buf,
        show_pin_chip=False,
        show_repo=False,
    )

    # Sub-header strip on `y + 1`: clean 3-color status pill + mode badge + latest activity age (+ `/resume` if top border had a long title)
    hy = y + 1
    act_ts = max(s.last_engaged_ts, s.last_modified_ts)
    eng_age = format_age(act_ts)
    eng_lbl = "just now" if eng_age == "now" else eng_age
    _, short_rcmd_b = _resume_cmd_pair(s)
    res_pill_b = f" {short_rcmd_b} "
    res_reserve = (str_width(res_pill_b) + 1) if (not drew_hdr_resume and iw >= 34) else 0
    right_lim_hy = ix + iw - res_reserve
    sx = ix
    sx += canvas.draw_pill(
        sx,
        hy,
        f" {st_glyph} {st_lbl} ",
        fg=FG_DIM if dim else st_fg,
        bg=BG_PILL if dim else st_pill_bg,
        bold=not dim,
        action="card_toggle_seen",
        payload=idx,
        max_w=max(6, iw - 10),
    )
    if s.is_live and not dim and sx + 9 < right_lim_hy:
        sx += 1
        is_emb_pty = s.mux_backend == "pty" and not s.mux_attached
        host_badge = " ▣ TERM " if is_emb_pty else " ↗ WIN "
        host_act = "card_stage" if is_emb_pty else "card_window"
        sx += canvas.draw_pill(
            sx,
            hy,
            host_badge,
            fg=FG_CYAN if is_emb_pty else FG_PILL_RESUME,
            bg=BG_PILL_AGY if is_emb_pty else BG_PILL_RESUME,
            bold=True,
            action=host_act,
            payload=idx,
        )
    if s.pinned_slot >= 0 and not dim and sx + 8 < right_lim_hy:
        sx += 1
        sx += canvas.draw_pill(
            sx,
            hy,
            " ◈ PIN ",
            fg=FG_GOLD,
            bg=BG_PILL_BUSY,
            bold=True,
            action="card_toggle_pin",
            payload=idx,
        )
    if s.auto_approve and not dim and sx + 9 < right_lim_hy:
        sx += 1
        sx += canvas.draw_pill(
            sx,
            hy,
            " ⚡ AUTO ",
            fg=FG_EMERALD,
            bg=BG_PILL_COMPLETED,
            bold=True,
            action="card_toggle_auto",
            payload=idx,
        )
    wt_badge_raw = get_worktree_badge(s.workspace)
    wt_avail_inner = (right_lim_hy - sx) - 4
    wt_badge_card = _fit_wt_badge(wt_badge_raw, wt_avail_inner) if (wt_badge_raw and not dim) else ""
    if wt_badge_card:
        sx += 1
        wt_dirty = "+" in wt_badge_card and wt_badge_card.endswith("Δ")
        sx += canvas.draw_pill(
            sx,
            hy,
            f" {wt_badge_card} ",
            fg=FG_GOLD if wt_dirty else FG_EMERALD,
            bg=BG_PILL_BUSY if wt_dirty else BG_PILL_COMPLETED,
            bold=True,
            max_w=max(6, right_lim_hy - sx - 1),
        )
    sub_meta = f"  {eng_lbl} · {s.repo_tag} · {s.model_tag}"
    if right_lim_hy - sx > 4:
        sx += canvas.put_text(sx, hy, sub_meta, max_w=max(4, right_lim_hy - sx - 1), fg=FG_DIM if dim else FG_MUTED, bg=card_bg)
    if res_reserve > 0:
        rx_b = ix + iw - str_width(res_pill_b)
        canvas.draw_pill(
            rx_b,
            hy,
            res_pill_b,
            fg=FG_DIM if dim else FG_CYAN,
            bg=BG_PILL,
            action="copy_resume_cmd",
            payload=idx,
        )
    elif s.boot_enabled and sx + 2 <= ix + iw:
        canvas.put_text(ix + iw - 1, hy, "✦", fg=FG_GOLD, bg=card_bg)

    # Uncluttered, instantly recognizable card interior:
    #   1. Breathing whitespace row (`y + 2` when `h >= 11`)
    #   2. Your Last Prompt (`❯ ...`) — up to 2 full wrapped lines in bright readable text
    #   3. Breathing whitespace separator
    #   4. If WIP (`is_busy`): Live Thinking Process (`│ thinking...` + current tool + amber elapsed ticker)
    #      Else (`COMPLETED` / `IDLE`): Instance's Last Reply (`✻ ...` or `? ...`) — up to 3 readable lines!
    footer_y = y + h - 2
    content_top = y + (3 if h >= 11 else 2)
    content_bot = footer_y - (1 if h >= 12 else 0)
    avail_rows = max(2, content_bot - content_top)

    cur_y = content_top
    prompt_max_lines = 2 if avail_rows >= 5 else 1
    user_txt = s.last_user if (s.last_user and s.last_user != "—") else s.summary
    user_lines = wrap_to_width(user_txt, max(8, iw - 2), max_lines=prompt_max_lines) or ["—"]
    for li, uln in enumerate(user_lines):
        if cur_y >= content_bot:
            break
        pref = "❯ " if li == 0 else "  "
        pw = canvas.put_text(ix, cur_y, pref, fg=FG_DIM if dim else st_fg, bg=card_bg, bold=not dim)
        canvas.put_text(
            ix + pw,
            cur_y,
            uln,
            max_w=max(1, iw - pw),
            fg=FG_DIM if dim else FG_BOLD,
            bg=card_bg,
            bold=(li == 0 and not dim),
        )
        cur_y += 1

    # 1 blank breathing row between your prompt and the agent's thinking/reply when space permits
    if avail_rows >= 5 and cur_y + 2 <= content_bot:
        cur_y += 1

    rem_rows = max(0, content_bot - cur_y)
    if rem_rows > 0:
        if is_busy and not dim:
            # WIP Session: Show live @programmergrind thinking process + active tool + live elapsed ticker!
            ticker_y = content_bot - 1
            think_budget = max(0, ticker_y - cur_y)
            if think_budget > 0 and s.thinking_snippet:
                t_lines = wrap_to_width(
                    s.thinking_snippet,
                    max(8, iw - 2),
                    max_lines=min(2, think_budget),
                )
                for tln in t_lines:
                    if cur_y >= ticker_y:
                        break
                    gw = canvas.put_text(ix, cur_y, "│ ", fg=FG_BUSY, bg=card_bg)
                    canvas.put_text(ix + gw, cur_y, tln, max_w=max(1, iw - gw), fg=FG_SUB, bg=card_bg)
                    cur_y += 1
            if cur_y < ticker_y and s.tool_traces:
                _draw_tool_call_line(canvas, ix, cur_y, iw, s.tool_traces[-1].call, bg=card_bg, dimmed=False)
                cur_y += 1

            spin = _SPINNER_FRAMES[anim_tick % len(_SPINNER_FRAMES)]
            el = format_duration(s.active_turn_elapsed) if s.active_turn_elapsed > 0 else "now"
            tk = format_tokens(s.tokens)
            verb = (s.thinking_headline or "Thinking").rstrip("….") + "…"
            pg_line = f"{verb} ({el} · ↓{tk})"
            aw = canvas.put_text(ix, ticker_y, f"{spin} ", fg=FG_BUSY, bg=card_bg, bold=True)
            canvas.put_text(ix + aw, ticker_y, pg_line, max_w=max(1, iw - aw), fg=FG_BUSY, bg=card_bg, bold=True)

        elif (s.needs_decision or s.pending_question) and not dim:
            q_src = s.decision_prompt if s.needs_decision else s.pending_question
            q_lines = wrap_to_width(q_src, max(8, iw - 3), max_lines=min(3, rem_rows))
            for li, qln in enumerate(q_lines):
                if cur_y >= content_bot:
                    break
                if s.needs_decision:
                    canvas.fill_rect(ix, cur_y, iw, 1, bg=BG_PILL_DECISION)
                    pref = " ◆ " if li == 0 else "   "
                    qw = canvas.put_text(ix, cur_y, pref, fg=FG_DECISION, bg=BG_PILL_DECISION, bold=True)
                    canvas.put_text(
                        ix + qw,
                        cur_y,
                        qln,
                        max_w=max(1, iw - qw - 1),
                        fg=FG_DECISION_TEXT,
                        bg=BG_PILL_DECISION,
                        bold=True,
                    )
                else:
                    pref = "? " if li == 0 else "  "
                    qw = canvas.put_text(ix, cur_y, pref, fg=FG_GOLD, bg=card_bg, bold=True)
                    canvas.put_text(ix + qw, cur_y, qln, max_w=max(1, iw - qw), fg=FG_GOLD, bg=card_bg)
                cur_y += 1

        else:
            reply_txt = s.last_assistant if (s.last_assistant and s.last_assistant != "—") else s.summary
            r_lines = wrap_to_width(reply_txt, max(8, iw - 2), max_lines=min(3, rem_rows)) or ["—"]
            for li, rln in enumerate(r_lines):
                if cur_y >= content_bot:
                    break
                pref = "✻ " if li == 0 else "  "
                rw = canvas.put_text(ix, cur_y, pref, fg=FG_DIM if dim else st_fg, bg=card_bg)
                canvas.put_text(
                    ix + rw,
                    cur_y,
                    rln,
                    max_w=max(1, iw - rw),
                    fg=FG_DIM if dim else FG_SUB,
                    bg=card_bg,
                )
                cur_y += 1

    # 5. Clean, Uncrowded Card Footer: [◈ #N / Pin] on left · [▶ Term] [├ Fork] [⤢ Win] [⊘] on right
    if footer_y > hy:
        active_look = selected or hovered
        is_pinned = s.pinned_slot >= 0
        pin_txt = f" ◈ #{s.pinned_slot + 1} " if is_pinned else " ◈ Pin "
        stg_txt = " ▶ Term " if s.is_live else (" ▶ Peek " if s.is_archived else " ▶ Open ")
        frk_txt = " ├ Fork "
        win_txt = " ↗ Win " if s.is_live else " ↺ Win "
        dis_txt = " ↺ Restore " if s.is_archived else " ⊘ "
        win_act = "card_window" if s.is_live else "card_reopen"

        lx = ix
        lx += canvas.draw_pill(
            lx,
            footer_y,
            pin_txt,
            fg=FG_GOLD if is_pinned else (FG_SUB if active_look else FG_MUTED),
            bg=BG_PILL_BUSY if is_pinned else BG_PILL,
            bold=is_pinned,
            action="card_toggle_pin",
            payload=idx,
            max_w=max(1, iw // 3),
        )

        right_w = str_width(stg_txt) + str_width(frk_txt) + str_width(win_txt) + str_width(dis_txt) + 3
        rx = max(lx + 1, ix + iw - right_w)
        if rx + str_width(stg_txt) <= ix + iw:
            rx += canvas.draw_pill(
                rx,
                footer_y,
                stg_txt,
                fg=FG_BOLD if active_look else st_fg,
                bg=st_pill_bg if active_look else BG_PILL,
                bold=active_look,
                action="card_stage",
                payload=idx,
            )
            rx += 1
        if rx + str_width(frk_txt) <= ix + iw:
            rx += canvas.draw_pill(
                rx,
                footer_y,
                frk_txt,
                fg=FG_GOLD if active_look else FG_SUB,
                bg=BG_PILL,
                action="card_fork",
                payload=idx,
            )
            rx += 1
        if rx + str_width(win_txt) <= ix + iw:
            rx += canvas.draw_pill(
                rx,
                footer_y,
                win_txt,
                fg=FG_PILL_RESUME if s.is_live else (FG_SUB if active_look else FG_MUTED),
                bg=BG_PILL_RESUME if (s.is_live and s.mux_tty) else BG_PILL,
                bold=bool(s.is_live and s.mux_tty),
                action=win_act,
                payload=idx,
            )
            rx += 1
        if rx + str_width(dis_txt) <= ix + iw:
            canvas.draw_pill(
                rx,
                footer_y,
                dis_txt,
                fg=FG_EMERALD if s.is_archived else (FG_PILL_DISABLE if active_look else FG_MUTED),
                bg=BG_PILL_COMPLETED if s.is_archived else (BG_PILL_DISABLE if active_look else BG_PILL),
                bold=s.is_archived,
                action="card_toggle_disable",
                payload=idx,
            )


def _draw_inspector(
    canvas: Canvas, y: int, h: int, sessions: list[SessionRecord], vs: ViewState
) -> None:
    """Slim, airy 3-row bottom action dock (eliminates duplicate wall-of-text congestion)."""
    w = canvas.width
    if h < 3:
        return
    mx = 1
    mw = max(10, w - 2)

    if not sessions or not (0 <= vs.selected_idx < len(sessions)):
        canvas.draw_box(mx, y, mw, h, border_fg=BORDER_DIM, bg=BG_INSPECTOR)
        empty_msg = (
            "Archive Vault is empty — no killed or >72h inactive sessions. Press 'z' or Esc to return to Board."
            if vs.show_archive
            else "No matching sessions on Board. Press 'z' to check Archive (>72h / killed), '/' to clear filter, or 'c' for new chat."
        )
        canvas.put_text(
            mx + 2,
            y + 1,
            empty_msg,
            max_w=mw - 4,
            fg=FG_MUTED,
            bg=BG_INSPECTOR,
        )
        return

    s = sessions[vs.selected_idx]
    st_glyph, st_fg, st_pill_bg, b_fg, _c_bg, st_lbl = _status_theme(s, selected=True, anim_tick=vs.anim_tick)
    canvas.draw_box(mx, y, mw, h, border_fg=b_fg, bg=BG_INSPECTOR)

    ix = mx + 3
    iw = max(1, mw - 6)
    inline_buf = vs.input_buf if (vs.input_mode == "rename" and vs.rename_cid == s.conversation_id) else None
    _draw_top_border_header(
        canvas,
        mx,
        y,
        mw,
        s,
        bg=BG_INSPECTOR,
        anim_tick=vs.anim_tick,
        dimmed=False,
        selected=False,
        card_idx=vs.selected_idx,
        inline_rename_buf=inline_buf,
        show_pin_chip=True,
    )

    # Single airy interior command row (`btn_y = y + h - 2`)
    btn_y = y + h - 2
    bx = ix
    is_pinned = s.pinned_slot >= 0
    pin_txt = f" ◈ Unpin #{s.pinned_slot + 1} (f) " if is_pinned else " ◈ Pin Chat (f) "
    win_txt = " ↗ Focus Window (o) " if s.is_live else " ↺ Reopen Window (Shift+O) "
    win_act_dock = "card_window" if s.is_live else "card_reopen"
    dis_txt = (
        " ↺ Restore to Board (d) "
        if s.is_archived
        else (" ⊘ Kill & Archive (d) " if s.is_live else " ⊘ Archive (d) ")
    )
    boot_txt = " ✦ Boot: ON (b) " if s.boot_enabled else " ✦ Boot: OFF (b) "

    auto_insp_txt = " ⚡ Auto-Safe: ON (u) " if s.auto_approve else " ⚡ Auto-Safe: OFF (u) "
    actions = [
        (f" {st_glyph} {st_lbl} (m) ", st_fg, st_pill_bg, True, "card_toggle_seen", vs.selected_idx),
        (" ▶ Embedded Terminal (Enter) ", FG_BOLD, BG_PILL_CORAL, True, "card_stage", vs.selected_idx),
        (auto_insp_txt, FG_EMERALD if s.auto_approve else FG_SUB, BG_PILL_COMPLETED if s.auto_approve else BG_PILL, s.auto_approve, "toggle_auto_approve", vs.selected_idx),
        (" ↑ (<) ", FG_GOLD, BG_PILL, True, "reorder_session_up", vs.selected_idx),
        (" ↓ (>) ", FG_GOLD, BG_PILL, True, "reorder_session_down", vs.selected_idx),
        (win_txt, FG_PILL_RESUME if s.is_live else FG_SUB, BG_PILL_RESUME if s.is_live else BG_PILL, s.is_live, win_act_dock, vs.selected_idx),
        (" ├ Fork (F) ", FG_GOLD, BG_PILL_BUSY, True, "card_fork", vs.selected_idx),
        (pin_txt, FG_GOLD if is_pinned else FG_TEXT, BG_PILL_BUSY if is_pinned else BG_PILL, is_pinned, "card_toggle_pin", vs.selected_idx),
        (dis_txt, FG_EMERALD if s.is_archived else FG_PILL_DISABLE, BG_PILL_COMPLETED if s.is_archived else BG_PILL_DISABLE, True, "card_toggle_disable", vs.selected_idx),
        (" ✎ Rename (n) ", FG_TEXT, BG_PILL_ACTIVE, False, "card_rename", vs.selected_idx),
    ]
    for lbl, fg, bg, bld, act, pay in actions:
        pw = str_width(lbl)
        if bx + pw > ix + iw:
            break
        bx += canvas.draw_pill(bx, btn_y, lbl, fg=fg, bg=bg, bold=bld, action=act, payload=pay)
        bx += 2

    ws_meta = f"{_short_path(s.workspace)} · {s.step_count} steps"
    wm_w = str_width(ws_meta)
    if ix + iw - wm_w > bx + 2:
        canvas.put_text(ix + iw - wm_w, btn_y, ws_meta, max_w=wm_w, fg=FG_MUTED, bg=BG_INSPECTOR)


def _render_grid_body(
    canvas: Canvas, top_y: int, body_h: int, sessions: list[SessionRecord], vs: ViewState
) -> tuple[int, int]:
    """Render spacious fixed Bento Grid (defaulting to 6 cards = 3x2) with persistent board zoom."""
    w = canvas.width
    target_n = vs.board_cards if vs.board_cards in (4, 6, 9, 12) else 6

    if w < 84:
        cols = 1
        desired_rows = 2 if body_h >= 19 else 1
    elif target_n <= 4:
        cols = 2
        desired_rows = 2
    elif target_n == 6:
        cols = 3 if w >= 116 else 2
        desired_rows = 2 if cols == 3 else 3
    elif target_n == 9:
        cols = 3 if w >= 116 else 2
        desired_rows = 3
    else:  # 12 cards
        cols = 4 if w >= 156 else (3 if w >= 116 else 2)
        desired_rows = 3 if cols == 4 else 4

    if not sessions:
        canvas.put_text(
            4,
            top_y + max(1, body_h // 2),
            "No sessions match the current filter.",
            fg=FG_MUTED,
        )
        return cols, 1

    margin_x = 1
    col_gap = 2 if cols > 1 else 0

    max_fit_rows = max(1, (body_h + 1) // 9)
    vis_rows = max(1, min(desired_rows, max_fit_rows))
    row_gap = 2 if (vis_rows == 2 and body_h >= 28) else 1

    avail_h = max(8, body_h - row_gap * (vis_rows - 1))
    card_h = min(16, max(8, avail_h // vis_rows))

    if vs.follow_selection:
        sel_row = vs.selected_idx // cols
        if sel_row < vs.scroll_row:
            vs.scroll_row = sel_row
        elif sel_row >= vs.scroll_row + vis_rows:
            vs.scroll_row = sel_row - vis_rows + 1
        vs.follow_selection = False
    max_start_row = max(0, (len(sessions) - 1) // cols - vis_rows + 1)
    vs.scroll_row = max(0, min(vs.scroll_row, max_start_row))

    usable_w = max(20, w - (margin_x * 2) - col_gap * (cols - 1))
    col_w = usable_w // cols
    remainder = usable_w - (col_w * cols)

    for r in range(vis_rows):
        data_row = vs.scroll_row + r
        cy = top_y + r * (card_h + row_gap)
        if cy + card_h > top_y + body_h:
            break
        cx = margin_x
        for c in range(cols):
            cw = col_w + (1 if c < remainder else 0)
            idx = data_row * cols + c
            if idx < len(sessions):
                s_item = sessions[idx]
                inline_buf = (
                    vs.input_buf
                    if (vs.input_mode == "rename" and vs.rename_cid == s_item.conversation_id)
                    else None
                )
                _draw_bento_card(
                    canvas,
                    x=cx,
                    y=cy,
                    w=cw,
                    h=card_h,
                    s=s_item,
                    idx=idx,
                    selected=(idx == vs.selected_idx),
                    hovered=(idx == vs.hovered_idx),
                    anim_tick=vs.anim_tick,
                    inline_rename_buf=inline_buf,
                )
            cx += cw + col_gap

    # Subtle scrollbar indicator on right margin + unobtrusive page hint if more rows exist
    total_rows = (len(sessions) + cols - 1) // cols
    if total_rows > vis_rows and body_h > 4:
        first_i = min(len(sessions), vs.scroll_row * cols + 1)
        last_i = min(len(sessions), (vs.scroll_row + vis_rows) * cols)
        if top_y >= 3:
            nav_hint = f"Showing {first_i}–{last_i} of {len(sessions)} · ↑/↓ or Scroll"
            nw = str_width(nav_hint)
            if w > nw + 4:
                canvas.put_text(w - nw - 2, top_y - 1, nav_hint, max_w=nw, fg=FG_MUTED, bg=BG_CANVAS)
        track_h = vis_rows * card_h + (vis_rows - 1) * row_gap
        thumb_h = max(1, (vis_rows * track_h) // total_rows)
        thumb_y = top_y + ((vs.scroll_row * (track_h - thumb_h)) // max(1, total_rows - vis_rows))
        for yy in range(thumb_y, min(top_y + track_h, thumb_y + thumb_h)):
            canvas.put_char(w - 1, yy, "┃", fg=FG_IDLE)

    return cols, vis_rows


def _draw_satellite_card(
    canvas: Canvas,
    x: int,
    y: int,
    w: int,
    h: int,
    s: SessionRecord,
    idx: int,
    selected: bool,
    hovered: bool,
    anim_tick: int = 0,
) -> None:
    glyph, glyph_fg, _pill_bg, b_fg, bg, _lbl = _status_theme(s, selected=selected, anim_tick=anim_tick)
    actively_thinking = not s.disabled and (s.sending_prompt or s.is_thinking or s.session_state == "busy")
    is_sat_decision = bool(not s.disabled and s.is_live and s.needs_decision)
    if hovered and not selected and not s.disabled and not is_sat_decision:
        bg = BG_CARD_HOVER

    canvas.register_hitbox(x, y, x + w - 1, y + h - 1, "select_card", idx)
    canvas.draw_box(
        x,
        y,
        w,
        h,
        border_fg=b_fg,
        bg=bg,
        bold_border=selected or is_sat_decision or actively_thinking or s.session_state == "completed",
        heavy_border=selected or is_sat_decision,
    )

    ix = x + 2
    iw = max(1, w - 4)
    dim = s.disabled and not selected
    _g, _g_fg, _p_bg, _full_l, short_l = _status_visuals(s, anim_tick)
    prov_lbl, prov_fg, _ = _provider_style(s.provider, dimmed=dim)

    # Top border: ` [1] ● agy · COMPLETED ── repo `
    tx = x + 1
    tx += canvas.put_text(
        tx,
        y,
        f" [{idx + 1}]",
        fg=FG_GOLD if selected else (FG_DIM if dim else FG_SUB),
        bg=bg,
        bold=selected,
    )
    tx += canvas.put_text(tx, y, f" {glyph} ", fg=FG_DIM if dim else glyph_fg, bg=bg, bold=True)
    tx += canvas.put_text(tx, y, prov_lbl, fg=prov_fg, bg=bg, bold=True)
    tx += canvas.put_text(tx, y, "·", fg=FG_DIM, bg=bg)
    tx += canvas.put_text(tx, y, f"{short_l} ", fg=FG_DIM if dim else glyph_fg, bg=bg, bold=True)
    r_short = truncate_to_width(s.repo_tag, max(4, w - (tx - x) - 4))
    rw_s = str_width(r_short)
    if x + w - 2 - rw_s > tx + 1:
        canvas.put_text(x + w - 2 - rw_s, y, r_short, max_w=rw_s, fg=FG_DIM if dim else FG_MUTED, bg=bg)

    # Row 1: Prominent bold white title across full satellite width + ✦
    boot_pad = 2 if s.boot_enabled else 0
    hx = ix
    hx += canvas.put_text(
        hx,
        y + 1,
        s.title,
        max_w=max(4, iw - boot_pad),
        fg=FG_DIM if dim else FG_BOLD,
        bg=bg,
        bold=not dim,
    )
    if s.boot_enabled and hx + 1 <= ix + iw:
        canvas.put_text(hx + 1, y + 1, "✦", fg=FG_GOLD, bg=bg)

    # Row 2: age · model · ↓tokens
    if h >= 4:
        meta = f"{format_age(s.last_modified_ts)} · {s.model_tag} · ↓{format_tokens(s.tokens)}"
        canvas.put_text(ix, y + 2, meta, max_w=iw, fg=FG_DIM if dim else FG_MUTED, bg=bg)

    # Row 3: live thinking ticker OR latest tool call OR prompt
    if h >= 5:
        if is_sat_decision and not dim:
            q_sat = s.decision_prompt or s.pending_question or "Waiting for your decision"
            canvas.fill_rect(ix, y + 3, iw, 1, bg=BG_PILL_DECISION)
            qw_s = canvas.put_text(ix, y + 3, "◆ ", max_w=2, fg=FG_DECISION, bg=BG_PILL_DECISION, bold=True)
            canvas.put_text(ix + qw_s, y + 3, q_sat, max_w=max(1, iw - qw_s), fg=FG_DECISION_TEXT, bg=BG_PILL_DECISION, bold=True)
        elif actively_thinking and not dim:
            spin = _SPINNER_FRAMES[anim_tick % len(_SPINNER_FRAMES)]
            canvas.put_text(
                ix,
                y + 3,
                f"{spin} {s.thinking_headline or 'Thinking…'}",
                max_w=iw,
                fg=FG_CORAL,
                bg=bg,
                bold=True,
            )
        elif s.tool_traces:
            _draw_tool_call_line(canvas, ix, y + 3, iw, s.tool_traces[-1].call, bg=bg, dimmed=dim)
        else:
            canvas.put_text(ix, y + 3, f"> {s.last_user}", max_w=iw, fg=FG_DIM if dim else FG_SUB, bg=bg)

    # Row 4 (on taller screens h >= 6): quick 1-click pills right on satellite!
    if h >= 6:
        rx = ix
        rx += canvas.draw_pill(
            rx,
            y + h - 2,
            " ▶Stage ",
            fg=FG_BOLD if selected else FG_CORAL,
            bg=BG_PILL_CORAL if selected else BG_PILL,
            bold=selected,
            action="card_stage",
            payload=idx,
            max_w=iw,
        )
        rx += 1
        if rx + 7 <= ix + iw:
            rx += canvas.draw_pill(
                rx,
                y + h - 2,
                " ⤢Win ",
                fg=FG_PILL_RESUME,
                bg=BG_PILL_RESUME if (selected or s.is_live) else BG_PILL,
                action="card_window",
                payload=idx,
            )
            rx += 1
        has_q = bool(s.pending_question and not s.disabled)
        ml = " ?Ans " if has_q else " ✉Msg "
        if rx + str_width(ml) <= ix + iw:
            rx += canvas.draw_pill(
                rx,
                y + h - 2,
                ml,
                fg=FG_GOLD if has_q else FG_CYAN,
                bg=BG_PILL_BOOT_ON if has_q else BG_PILL,
                bold=has_q,
                action="card_answer" if has_q else "card_prompt",
                payload=idx,
            )


def _render_constellation_body(
    canvas: Canvas,
    top_y: int,
    body_h: int,
    sessions: list[SessionRecord],
    all_sessions: list[SessionRecord],
    vs: ViewState,
) -> None:
    """Render Tile 1 & Tile 7 Constellation Topology + Retro Block Clock."""
    w = canvas.width

    # 1. Constellation Header + Tile 7 Retro Block-Character Digital Clock (rows top_y .. top_y+2)
    now_str = vs.clock_override or dt.datetime.now().strftime("%I:%M %p").lstrip("0")
    from .ansi import render_block_clock_lines

    clk_rows = render_block_clock_lines(now_str)
    clk_w = len(clk_rows[0]) if clk_rows else 0
    clk_x = max(2, w - clk_w - 2)
    if clk_x > 36:
        lbl_x = clk_x - 7
        canvas.put_text(lbl_x, top_y, "clock", fg=FG_MUTED)
        canvas.draw_retro_clock(clk_x, top_y, now_str, fg=FG_CLOCK)

    # Top-left constellation title + ring pagination
    per_page = 8
    total_pages = max(1, (len(sessions) + per_page - 1) // per_page)
    cur_page = vs.selected_idx // per_page if sessions else 0
    page_start = cur_page * per_page
    page_items = list(enumerate(sessions[page_start : page_start + per_page], start=page_start))

    tx = 2
    tx += canvas.put_text(tx, top_y, "✦ ags-topology · mission control", fg=FG_SUB, bold=True)
    if total_pages > 1:
        tx += 2
        tx += canvas.draw_pill(tx, top_y, " ◀ ", fg=FG_SUB, bg=BG_PILL, action="page_prev")
        tx += 1
        tx += canvas.put_text(tx, top_y, f"ring {cur_page + 1}/{total_pages}", fg=FG_CORAL, bold=True)
        tx += 1
        canvas.draw_pill(tx, top_y, " ▶ ", fg=FG_SUB, bg=BG_PILL, action="page_next")
    n_done_all = sum(1 for s in all_sessions if not s.disabled and s.session_state == "completed")
    n_idle_all = sum(1 for s in all_sessions if not s.disabled and s.session_state == "idle")
    merged_txt = f"{n_done_all} completed (green) · {n_idle_all} idle (blue) · click node to inspect, double-click for Stage"
    canvas.put_text(2, top_y + 1, merged_txt, max_w=max(10, clk_x - 10), fg=FG_MUTED)

    # 2. Compute 3x3 ring geometry below the 3-row clock header
    ring_y = top_y + 3
    ring_h = max(12, body_h - 3)

    sat_h = 6 if ring_h >= 22 else 5
    sat_w = min(38, max(24, (w - 14) // 3))
    col_x = [
        2,
        max(2, (w - sat_w) // 2),
        max(2, w - sat_w - 2),
    ]
    row_y = [
        ring_y,
        ring_y + (ring_h - sat_h) // 2,
        ring_y + ring_h - sat_h,
    ]

    # 8-satellite slot positions around center (1, 1):
    # 0=TL, 1=TC, 2=TR, 3=MR, 4=BR, 5=BC, 6=BL, 7=ML
    slot_rc = [
        (0, 0),
        (0, 1),
        (0, 2),
        (1, 2),
        (2, 2),
        (2, 1),
        (2, 0),
        (1, 0),
    ]

    hub_w = min(34, sat_w)
    hub_h = 5
    hub_x = (w - hub_w) // 2
    hub_y = row_y[1] + (sat_h - hub_h) // 2
    hub_cx = hub_x + hub_w // 2
    hub_cy = hub_y + hub_h // 2

    top_bus_y = max(row_y[0] + sat_h, (row_y[0] + sat_h + hub_y) // 2)
    bot_bus_y = min(row_y[2] - 1, (hub_y + hub_h - 1 + row_y[2]) // 2)

    # 3. Draw orthogonal wires FIRST (Pass 1: idle, Pass 2: completed/busy, Pass 3: selected on top!)
    def _wire_for_slot(slot_idx: int, s: SessionRecord, is_sel: bool) -> None:
        r_idx, c_idx = slot_rc[slot_idx]
        sx = col_x[c_idx]
        sy = row_y[r_idx]
        scx = sx + sat_w // 2
        is_done = (not s.disabled) and s.session_state == "completed"
        is_busy = (not s.disabled) and (s.sending_prompt or s.is_thinking or s.session_state == "busy")
        w_fg = BORDER_BUSY if is_busy else (BORDER_WIRE_LIVE if is_done else (BORDER_IDLE if is_sel else BORDER_WIRE))
        dot_fg = FG_BUSY if is_busy else (FG_COMPLETED if is_done else (FG_DIM if s.disabled else FG_IDLE))
        active_dot = is_sel or is_busy or is_done

        if r_idx == 0:
            canvas.draw_wire_v(hub_cx, top_bus_y, hub_y - 1, fg=w_fg)
            canvas.draw_wire_h(hub_cx, scx, top_bus_y, fg=w_fg)
            canvas.draw_wire_v(scx, sy + sat_h, top_bus_y, fg=w_fg)
            canvas.put_char(scx, top_bus_y, "●" if active_dot else "•", fg=dot_fg)
        elif r_idx == 2:
            canvas.draw_wire_v(hub_cx, hub_y + hub_h, bot_bus_y, fg=w_fg)
            canvas.draw_wire_h(hub_cx, scx, bot_bus_y, fg=w_fg)
            canvas.draw_wire_v(scx, bot_bus_y, sy - 1, fg=w_fg)
            canvas.put_char(scx, bot_bus_y, "●" if active_dot else "•", fg=dot_fg)
        elif c_idx == 0:
            x_start = sx + sat_w
            x_end = hub_x - 1
            if x_end >= x_start:
                canvas.draw_wire_h(x_start, x_end, hub_cy, fg=w_fg)
                mid_x = (x_start + x_end) // 2
                canvas.put_char(mid_x, hub_cy, "●" if active_dot else "•", fg=dot_fg)
        elif c_idx == 2:
            x_start = hub_x + hub_w
            x_end = sx - 1
            if x_end >= x_start:
                canvas.draw_wire_h(x_start, x_end, hub_cy, fg=w_fg)
                mid_x = (x_start + x_end) // 2
                canvas.put_char(mid_x, hub_cy, "●" if active_dot else "•", fg=dot_fg)

    ordered_slots = sorted(
        enumerate(page_items),
        key=lambda pair: (
            1 if pair[1][1].session_state in ("completed", "busy") else 0,
            2 if pair[1][0] == vs.selected_idx else 0,
        ),
    )
    for slot_idx, (data_idx, s) in ordered_slots:
        _wire_for_slot(slot_idx, s, is_sel=(data_idx == vs.selected_idx))

    # 4. Draw Central Orchestrator Hub Box
    n_busy_all = sum(1 for s in all_sessions if not s.disabled and (s.sending_prompt or s.is_thinking or s.session_state == "busy"))
    hub_border = BORDER_BUSY if n_busy_all > 0 else (BORDER_COMPLETED if n_done_all > 0 else BORDER_IDLE)
    canvas.draw_box(hub_x, hub_y, hub_w, hub_h, border_fg=hub_border, bg=BG_MODAL, bold_border=True)
    hix = hub_x + 2
    hiw = max(1, hub_w - 4)
    c1 = canvas.put_text(hix, hub_y + 1, "✻ ", fg=FG_BUSY, bg=BG_MODAL, bold=True)
    canvas.put_text(hix + c1, hub_y + 1, "orchestrator · ags", max_w=hiw - c1, fg=FG_BOLD, bg=BG_MODAL, bold=True)
    canvas.put_text(
        hix,
        hub_y + 2,
        f"you · {len(sessions)} sessions · {n_busy_all} busy",
        max_w=hiw,
        fg=FG_SUB,
        bg=BG_MODAL,
    )
    hx2 = hix
    hx2 += canvas.put_text(hx2, hub_y + 3, f"● {n_done_all} done", max_w=hiw, fg=FG_COMPLETED, bg=BG_MODAL, bold=bool(n_done_all))
    if hiw - (hx2 - hix) > 6:
        hx2 += canvas.put_text(hx2, hub_y + 3, " · ", fg=FG_DIM, bg=BG_MODAL)
        canvas.put_text(hx2, hub_y + 3, f"● {n_idle_all} idle", max_w=hiw - (hx2 - hix), fg=FG_IDLE, bg=BG_MODAL)

    # 5. Draw Surrounding Satellite Session Cards
    for slot_idx, (data_idx, s) in enumerate(page_items):
        r_idx, c_idx = slot_rc[slot_idx]
        _draw_satellite_card(
            canvas,
            x=col_x[c_idx],
            y=row_y[r_idx],
            w=sat_w,
            h=sat_h,
            s=s,
            idx=data_idx,
            selected=(data_idx == vs.selected_idx),
            hovered=(data_idx == vs.hovered_idx),
            anim_tick=vs.anim_tick,
        )


def _draw_minimized_stage_tile(
    canvas: Canvas,
    x: int,
    y: int,
    w: int,
    h: int,
    s: SessionRecord,
    idx: int,
    hovered: bool,
    anim_tick: int,
    is_last_engaged: bool = False,
    is_active_stage: bool = False,
    is_quick_pinned: bool = False,
) -> None:
    """Compact Apple Stage Manager minimized-session tile with 3-color status (Busy/Completed/Idle)."""
    if w < 14 or h < 4:
        return
    glyph, g_fg, _pill_bg, b_fg, bg, st_lbl = _status_theme(
        s, selected=(hovered or is_active_stage), anim_tick=anim_tick
    )
    is_decision = bool(not s.disabled and s.is_live and s.needs_decision)
    is_busy = (not is_decision) and (not s.disabled) and (s.sending_prompt or s.is_thinking or s.session_state == "busy")
    is_done = (not is_decision) and (not is_busy) and (not s.disabled) and s.session_state == "completed"
    if is_decision:
        bg = BG_CARD_DECISION
    elif is_active_stage:
        bg = BG_CARD_SEL
    elif hovered and not s.disabled:
        bg = BG_CARD_HOVER

    canvas.register_hitbox(x, y, x + w - 1, y + h - 1, "stage_pick_card", idx)
    canvas.draw_box(
        x,
        y,
        w,
        h,
        border_fg=b_fg,
        bg=bg,
        bold_border=(is_decision or is_busy or is_done or hovered or is_last_engaged or is_quick_pinned or is_active_stage),
        heavy_border=(is_active_stage or is_decision),
    )

    ix = x + 2
    iw = max(1, w - 4)
    _g, _gfg, _pbg, _fl, short_l = _status_visuals(s, anim_tick)
    prov_lbl, prov_fg, _ = _provider_style(s.provider, dimmed=s.disabled)

    # Top border: ` [1] ★ TOP·agy ` or ` [1] ★ ⚠ DECIDE agy ` or ` [2] ⚠ DECIDE agy `
    age_s = format_age(s.last_engaged_ts or s.last_modified_ts).replace(" ago", "")
    idx_tag = f" [{idx + 1}]"
    tx = x + 1
    tx += canvas.put_text(
        tx,
        y,
        idx_tag,
        fg=FG_DECISION_TEXT if is_decision else (FG_GOLD if is_active_stage else FG_SUB),
        bg=bg,
        bold=(is_active_stage or is_decision),
    )
    if is_decision:
        if is_quick_pinned:
            tx += canvas.put_text(tx, y, "★", fg=FG_GOLD if is_active_stage else FG_CYAN, bg=bg, bold=True)
        dec_chip_bg = BG_PILL_DECISION_BRIGHT if (anim_tick % 2) == 0 else BG_PILL_DECISION
        tx += canvas.put_text(tx, y, " ◆ DECIDE ", fg=FG_BOLD, bg=dec_chip_bg, bold=True)
        tx += canvas.put_text(tx, y, f" {prov_lbl} ", fg=prov_fg, bg=bg, bold=True)
    elif is_quick_pinned:
        lbl_q = "▶TOP·" if is_active_stage else "★TOP·"
        tx += canvas.put_text(tx, y, lbl_q, fg=FG_GOLD if is_active_stage else FG_CYAN, bg=bg, bold=True)
        tx += canvas.put_text(tx, y, f"{prov_lbl} ", fg=prov_fg, bg=bg, bold=True)
    elif is_last_engaged:
        lbl_l = "▶LAST·" if is_active_stage else "↺LAST·"
        tx += canvas.put_text(tx, y, lbl_l, fg=FG_GOLD if is_active_stage else FG_CYAN, bg=bg, bold=True)
        tx += canvas.put_text(tx, y, f"{prov_lbl} ", fg=prov_fg, bg=bg, bold=True)
    elif is_active_stage:
        tx += canvas.put_text(tx, y, "▶OPEN·", fg=FG_GOLD, bg=bg, bold=True)
        tx += canvas.put_text(tx, y, f"{prov_lbl} ", fg=prov_fg, bg=bg, bold=True)
    else:
        tx += canvas.put_text(tx, y, f"{glyph} ", fg=g_fg, bg=bg, bold=True)
        tx += canvas.put_text(tx, y, prov_lbl, fg=prov_fg, bg=bg, bold=True)
        tx += canvas.put_text(tx, y, "·", fg=FG_DIM, bg=bg)
        tx += canvas.put_text(tx, y, f"{short_l} ", fg=g_fg, bg=bg, bold=True)
    auto_chip = "⚡" if s.auto_approve else ""
    pin_tag = "◈ " if s.pinned_slot >= 0 else ""
    r_short = f" {auto_chip}{pin_tag}{age_s} " if (auto_chip or pin_tag or age_s) else f" {s.repo_tag} "
    rw_s = str_width(r_short)
    if x + w - 1 - rw_s > tx:
        canvas.put_text(x + w - 1 - rw_s, y, r_short, max_w=rw_s, fg=FG_GOLD if pin_tag else FG_MUTED, bg=bg)

    # Row 1: Prominent bold white session title across full inner width!
    canvas.put_text(ix, y + 1, s.title, max_w=iw, fg=FG_BOLD if not s.disabled else FG_DIM, bg=bg, bold=not s.disabled)

    # Row 2 & Row 3 (h >= 5): ALWAYS show `> my last prompt` AND decision/question prompt (or latest reply / thinking)!
    if h >= 5:
        user_snip = s.last_user if (s.last_user and s.last_user != "—") else s.summary
        upw = canvas.put_text(ix, y + 2, "> ", fg=FG_DECISION if is_decision else (FG_IDLE if not s.disabled else FG_DIM), bg=bg, bold=True)
        canvas.put_text(
            ix + upw,
            y + 2,
            user_snip,
            max_w=max(1, iw - upw),
            fg=FG_TEXT if (is_active_stage or hovered or is_decision) else FG_SUB,
            bg=bg,
        )
        if is_decision:
            q_tile_txt = s.decision_prompt or s.pending_question or "Waiting for your decision…"
            canvas.fill_rect(ix, y + 3, iw, 1, bg=BG_PILL_DECISION)
            qpw = canvas.put_text(ix, y + 3, "◆ ", max_w=2, fg=FG_DECISION, bg=BG_PILL_DECISION, bold=True)
            canvas.put_text(
                ix + qpw,
                y + 3,
                q_tile_txt,
                max_w=max(1, iw - qpw),
                fg=FG_DECISION_TEXT,
                bg=BG_PILL_DECISION,
                bold=True,
            )
        elif is_busy:
            spin = _SPINNER_FRAMES[anim_tick % len(_SPINNER_FRAMES)]
            canvas.put_text(
                ix,
                y + 3,
                f"{spin} {s.thinking_headline or 'Thinking…'}",
                max_w=iw,
                fg=FG_BUSY,
                bg=bg,
                bold=True,
            )
        else:
            asst_snip = s.last_assistant if (s.last_assistant and s.last_assistant != "—") else s.summary
            apw = canvas.put_text(ix, y + 3, "✻ ", fg=g_fg if not s.disabled else FG_DIM, bg=bg, bold=is_done)
            canvas.put_text(
                ix + apw,
                y + 3,
                asst_snip,
                max_w=max(1, iw - apw),
                fg=FG_SUB if (is_done or is_active_stage) else FG_MUTED,
                bg=bg,
            )
    elif h == 4:
        if is_decision:
            q_tile_txt = s.decision_prompt or s.pending_question or "Waiting for your decision…"
            canvas.fill_rect(ix, y + 2, iw, 1, bg=BG_PILL_DECISION)
            canvas.put_text(ix, y + 2, f"◆ {q_tile_txt}", max_w=iw, fg=FG_DECISION_TEXT, bg=BG_PILL_DECISION, bold=True)
        else:
            user_snip = s.last_user if (s.last_user and s.last_user != "—") else s.summary
            canvas.put_text(ix, y + 2, f"> {user_snip}", max_w=iw, fg=FG_SUB, bg=bg)

    # Embed copy-paste `/resume <short-id>` on bottom border of every Left Rail card for instant crash recovery!
    _, short_tile_rcmd = _resume_cmd_pair(s)
    tile_r_lbl = f" {short_tile_rcmd} "
    if w - 4 >= str_width(tile_r_lbl):
        canvas.draw_pill(
            x + 2,
            y + h - 1,
            tile_r_lbl,
            fg=FG_CYAN if (is_active_stage or hovered) else FG_MUTED,
            bg=bg,
            action="copy_resume_cmd",
            payload=idx,
            max_w=w - 4,
        )


def _format_md_table_block(table_lines: list[str], max_w: int) -> list[tuple[str, bool]]:
    """Format consecutive Markdown `| a | b | c |` lines into clean, wrapped `│`-aligned rows.

    Returns list of `(formatted_line, is_header_or_rule)`.
    """
    parsed: list[list[str]] = []
    for ln in table_lines:
        raw_cells = [c.strip() for c in ln.strip().strip("|").split("|")]
        if raw_cells and any(raw_cells):
            parsed.append(raw_cells)
    if not parsed:
        return []
    ncols = max(len(r) for r in parsed)
    if ncols <= 1 or max_w < ncols * 10:
        out_fb: list[tuple[str, bool]] = []
        for ri, r in enumerate(parsed):
            joined = " · ".join(c for c in r if c)
            for wl in wrap_preserve_indent(joined, max_w):
                out_fb.append((wl, ri == 0))
        return out_fb

    for r in parsed:
        while len(r) < ncols:
            r.append("")

    sep_total = 3 * (ncols - 1)
    avail = max(ncols * 6, max_w - sep_total)
    nat_w = [max(6, min(64, max(str_width(r[ci]) for r in parsed))) for ci in range(ncols)]
    sum_nat = max(1, sum(nat_w))
    if sum_nat <= avail:
        col_w = nat_w[:]
    else:
        min_col = max(6, min(14, avail // (ncols + 1)))
        col_w = [max(min_col, int(avail * (nw / sum_nat))) for nw in nat_w]
        diff = avail - sum(col_w)
        if diff != 0:
            longest_ci = max(range(ncols), key=lambda ci: nat_w[ci])
            col_w[longest_ci] = max(6, col_w[longest_ci] + diff)

    out_rows: list[tuple[str, bool]] = []
    for ri, r in enumerate(parsed):
        wrapped_cols = [wrap_preserve_indent(r[ci], col_w[ci]) if r[ci] else [""] for ci in range(ncols)]
        height = max(len(wc) for wc in wrapped_cols)
        for sub_y in range(height):
            parts: list[str] = []
            for ci in range(ncols):
                seg = wrapped_cols[ci][sub_y] if sub_y < len(wrapped_cols[ci]) else ""
                pad_n = max(0, col_w[ci] - str_width(seg))
                parts.append(seg + (" " * pad_n))
            out_rows.append((" │ ".join(parts).rstrip(), ri == 0))
        if ri == 0 and len(parsed) > 1:
            rule = "─┼─".join("─" * cw for cw in col_w)
            out_rows.append((rule[:max_w], True))
    return out_rows


FG_INLINE_CODE = "#7dd3fc"
FG_HEADING_PURPLE = "#c084fc"


def tokenize_inline_code_spans(
    text: str, base_fg: str, code_fg: str = FG_INLINE_CODE
) -> list[tuple[str, str]]:
    """Split `text` on backtick inline-code markers `\x1f` / `` ` `` into `(segment_str, fg_color)` runs."""
    if not text:
        return []
    marker = "\x1f" if "\x1f" in text else ("`" if "`" in text else "")
    if not marker:
        return [(text, base_fg)]
    parts = text.split(marker)
    if len(parts) < 3:
        return [(text.replace("\x1f", ""), base_fg)]
    runs: list[tuple[str, str]] = []
    for idx, seg in enumerate(parts):
        if not seg:
            continue
        runs.append((seg, code_fg if (idx % 2 == 1) else base_fg))
    return runs


def _wrap_with_inline_code(raw_para: str, max_w: int, max_lines: int = 400) -> list[str]:
    """Wrap paragraph to `max_w` based on visible stripped width while preserving inline `` `code` `` spans."""
    if "`" not in raw_para or raw_para.count("`") < 2:
        return wrap_preserve_indent(raw_para, max_w, max_lines=max_lines)
    # Tokenize backtick spans with Private-Use zero-width sentinel U+E000 so wrapping uses visible width
    stripped_chars: list[str] = []
    span_ranges: list[tuple[int, int]] = []
    in_c = False
    c_start = 0
    vis_pos = 0
    for ch in raw_para:
        if ch == "`":
            if not in_c:
                in_c = True
                c_start = vis_pos
            else:
                in_c = False
                if vis_pos > c_start:
                    span_ranges.append((c_start, vis_pos))
            continue
        stripped_chars.append(ch)
        vis_pos += 1
    clean_s = "".join(stripped_chars)
    wrapped = wrap_preserve_indent(clean_s, max_w, max_lines=max_lines)
    if not span_ranges:
        return wrapped
    # Re-inject backticks via single longest-first regex pass so shorter tokens never nest inside longer ones
    code_tokens = sorted({clean_s[a:b] for a, b in span_ranges if b - a >= 2}, key=len, reverse=True)
    if not code_tokens:
        return wrapped
    tok_re = re.compile("|".join(re.escape(tok) for tok in code_tokens))
    return [tok_re.sub(lambda m: f"`{m.group(0)}`", wl) for wl in wrapped]


def _compile_stage_stream_rows(
    events: list[StageEvent], inner_w: int
) -> list[tuple[str, str, str, str, str]]:
    """Compile StageEvents into styled display lines: (kind_tag, prefix, prefix_fg, text, text_fg)."""
    rows: list[tuple[str, str, str, str, str]] = []
    text_w = max(16, inner_w - 3)

    for ev in events:
        if ev.kind == "user":
            if rows:
                rows.append(("blank", "", FG_TEXT, "", FG_TEXT))
                rows.append(("rule", "  ", FG_FAINT, "─" * min(text_w, max(24, text_w - 2)), BORDER_HOVER))
            first_u = True
            for u_para in ev.text.splitlines():
                if not u_para.strip():
                    rows.append(("blank", "", FG_TEXT, "", FG_TEXT))
                    continue
                for wl in wrap_preserve_indent(u_para, text_w, max_lines=400):
                    pref = "❯ " if first_u else "  "
                    first_u = False
                    rows.append(("user", pref, FG_CORAL, wl, FG_BOLD))
            rows.append(("blank", "", FG_TEXT, "", FG_TEXT))

        elif ev.kind == "thinking":
            rows.append(("think_hdr", "  ✻ ", FG_AMBER, "thinking", FG_SUB))
            for ln in wrap_preserve_indent(ev.text, max(12, inner_w - 6), max_lines=12):
                rows.append(("think", "  │ ", FG_MUTED, ln, FG_SUB))

        elif ev.kind == "tool" and ev.tool is not None:
            tr = ev.tool
            rows.append(("tool", "  ● ", FG_CYAN, tr.call, FG_SUB))
            if tr.diff_del:
                rows.append(("diff_del", "    ", FG_DIFF_DEL, tr.diff_del, FG_DIFF_DEL))
            if tr.diff_add:
                rows.append(("diff_add", "    ", FG_DIFF_ADD, tr.diff_add, FG_DIFF_ADD))
            elif tr.sub and not tr.diff_del:
                s_fg = FG_EMERALD if tr.sub_kind == "ok" else (FG_RED if tr.sub_kind == "err" else FG_MUTED)
                rows.append(("tool_sub", "    └ ", FG_MUTED, tr.sub, s_fg))

        elif ev.kind == "assistant":
            if rows and rows[-1][0] in ("tool", "tool_sub", "diff_add", "diff_del", "think"):
                rows.append(("blank", "", FG_TEXT, "", FG_TEXT))
            raw_lines = ev.text.splitlines()
            li_idx = 0
            first_asst_line = True
            while li_idx < len(raw_lines):
                raw_para = raw_lines[li_idx].rstrip()
                st_para = raw_para.strip()
                if not st_para:
                    if rows and rows[-1][0] != "blank":
                        rows.append(("blank", "", FG_TEXT, "", FG_TEXT))
                    li_idx += 1
                    continue
                # Group consecutive Markdown table rows (`| ... |`) and align columns cleanly!
                if st_para.startswith("|") and st_para.count("|") >= 2:
                    tbl_block: list[str] = []
                    while li_idx < len(raw_lines):
                        cand_t = raw_lines[li_idx].strip()
                        if cand_t.startswith("|") and cand_t.count("|") >= 2:
                            tbl_block.append(cand_t)
                            li_idx += 1
                        else:
                            break
                    for t_ln, is_hdr in _format_md_table_block(tbl_block, text_w):
                        is_rule_ln = "─┼─" in t_ln
                        t_fg = BORDER_HOVER if is_rule_ln else (FG_GOLD if is_hdr else FG_TEXT)
                        rows.append(("asst_hdr" if (is_hdr and not is_rule_ln) else "asst", "  ", FG_AMBER, t_ln, t_fg))
                    first_asst_line = False
                    continue

                is_heading = st_para.startswith(("§HDR§ ", "▸ "))
                if st_para.startswith("§HDR§ "):
                    raw_para = (" " * (len(raw_para) - len(raw_para.lstrip(" ")))) + st_para[6:]
                    rows.append(("asst_rule", "  ", FG_MUTED, "──────", BORDER_HOVER))
                is_code_line = raw_para.startswith("    ") and not st_para.startswith(("§HDR§", "▸", "•", "-", "*"))
                wrapped_lines = (
                    wrap_preserve_indent(raw_para, text_w, max_lines=400)
                    if (is_code_line or is_heading)
                    else _wrap_with_inline_code(raw_para, text_w, max_lines=400)
                )
                for wl in wrapped_lines:
                    pref = "  " if is_heading else ("✻ " if first_asst_line else "  ")
                    if not is_heading:
                        first_asst_line = False
                    fg_c = FG_CYAN if is_code_line else (FG_HEADING_PURPLE if is_heading else FG_TEXT)
                    tag = "asst_hdr" if is_heading else "asst"
                    rows.append((tag, pref, FG_AMBER, wl, fg_c))
                li_idx += 1

        elif ev.kind == "shell":
            if rows:
                rows.append(("blank", "", FG_TEXT, "", FG_TEXT))
            for li, sl in enumerate(ev.text.splitlines()[:40]):
                if li == 0:
                    rows.append(("shell_cmd", "$ ", FG_EMERALD, sl, FG_BOLD))
                else:
                    for wl in wrap_preserve_indent(sl, text_w, max_lines=10):
                        rows.append(("shell_out", "  ", FG_MUTED, wl, FG_SUB))

    return rows


def _render_stage_manager_body(
    canvas: Canvas,
    top_y: int,
    total_h: int,
    sessions: list[SessionRecord],
    all_sessions: list[SessionRecord],
    vs: ViewState,
) -> None:
    """Render Embedded Terminal Workspace: Stage Manager (~60% center + side rails) OR Full-Width Zoom (^E)."""
    w = canvas.width
    if not sessions or not (0 <= vs.selected_idx < len(sessions)):
        canvas.put_text(4, top_y + 3, "No sessions available to stage.", fg=FG_MUTED)
        return

    active = sessions[vs.selected_idx]
    fixed_all = list(enumerate(sessions))

    # Dedicated Top-Left quick-access anchor slot (`S` on Board / `^S` in Stage / `ags star`)
    quick_top_pair: tuple[int, SessionRecord] | None = None
    if len(sessions) >= 2 and vs.anchor_cid:
        anc_short = short_session_key(vs.anchor_cid)
        quick_top_pair = next(
            (
                (i, s)
                for i, s in fixed_all
                if s.conversation_id == vs.anchor_cid or s.short_id == anc_short
            ),
            None,
        )

    snap = vs.pty_snap
    has_live_pty = bool(snap is not None and getattr(snap, "ok", False) and getattr(snap, "rle_rows", None))
    is_popped_out = bool(has_live_pty and getattr(snap, "detached", False))
    is_external_win = (not has_live_pty) and (vs.pty_mode == "external" or (active.is_live and active.mux_backend != "pty"))
    has_banner = is_popped_out

    stage_x, stage_w, pty_x, pty_y, pty_w, pty_h = compute_stage_pty_geometry(
        w, canvas.height, zoom_full=vs.stage_zoom, has_banner=has_banner
    )
    show_rails = (not vs.stage_zoom) and (w >= 88)

    # 1. Draw Single Minimized Left-Rail Session Stack when not in Full-Zoom (^E):
    #    - Top-Left quick slot (`left_x, top_y + 1`): Anchored to the starred `★ TOP` session (`vs.anchor_cid`) when set
    #    - Below Top-Left: Indexed `[1]..[N]`, reorderable (`↑/↓` or `< / >`), zero wasted right-hand "FIXED" column!
    if show_rails:
        rail_w = stage_x - 3
        left_x, left_w = 1, rail_w

        tile_h = 5 if total_h >= 24 else 4
        tile_gap = 1 if total_h >= 37 else 0
        tile_stride = tile_h + tile_gap
        slots_per_rail = max(1, (total_h - 1 + tile_gap) // tile_stride)

        has_quick_top = (quick_top_pair is not None) and (slots_per_rail >= 2)
        if has_quick_top and quick_top_pair is not None:
            q_idx, q_sess = quick_top_pair
            ordered_below = [(i, s) for i, s in fixed_all if i != q_idx]
            avail_no_sep = max(0, total_h - (1 + tile_h))
            avail_with_sep = max(0, total_h - (1 + tile_h + 1))
            slots_no_sep = max(1, (avail_no_sep + tile_gap) // tile_stride)
            slots_with_sep = (avail_with_sep + tile_gap) // tile_stride
            if slots_with_sep >= 1 and (slots_with_sep == slots_no_sep or total_h >= 33):
                sep_rows = 1
                left_fixed_slots = slots_with_sep
            else:
                sep_rows = 0
                left_fixed_slots = slots_no_sep
            list_start_y = top_y + 1 + tile_h + sep_rows
        else:
            ordered_below = fixed_all
            sep_rows = 0
            left_fixed_slots = slots_per_rail
            list_start_y = top_y + 1

        fixed_capacity = max(1, left_fixed_slots)
        max_side_scroll = max(0, len(ordered_below) - fixed_capacity)
        vs.side_scroll = max(0, min(vs.side_scroll, max_side_scroll))
        visible_fixed = ordered_below[vs.side_scroll : vs.side_scroll + fixed_capacity]

        canvas.register_hitbox(left_x, top_y, left_x + left_w - 1, top_y + total_h - 1, "side_rail_zone", None)
        end_vis = min(len(ordered_below), vs.side_scroll + fixed_capacity)
        start_vis = min(end_vis, vs.side_scroll + 1) if ordered_below else 0
        reorder_w = 8 if (len(sessions) >= 2 and left_w >= 22) else 0
        pager_w = (8 if max_side_scroll > 0 else 0) + reorder_w
        if has_quick_top:
            left_hdr = f"★ TOP · {start_vis}–{end_vis}/{len(ordered_below)}"
        else:
            left_hdr = f"SESSIONS · {start_vis}–{end_vis}/{len(ordered_below)}"
        canvas.put_text(left_x + 1, top_y, left_hdr, max_w=max(6, left_w - 2 - pager_w), fg=FG_MUTED, bold=True)
        btn_cursor = left_x + left_w - pager_w
        if reorder_w > 0:
            canvas.draw_pill(
                btn_cursor,
                top_y,
                " ↑ ",
                fg=FG_GOLD if vs.selected_idx > 0 else FG_DIM,
                bg=BG_PILL,
                bold=vs.selected_idx > 0,
                action="reorder_session_up",
            )
            canvas.draw_pill(
                btn_cursor + 4,
                top_y,
                " ↓ ",
                fg=FG_GOLD if vs.selected_idx + 1 < len(sessions) else FG_DIM,
                bg=BG_PILL,
                bold=vs.selected_idx + 1 < len(sessions),
                action="reorder_session_down",
            )
            btn_cursor += 8
        if max_side_scroll > 0 and left_w >= 18:
            canvas.draw_pill(
                btn_cursor,
                top_y,
                " ▲ ",
                fg=FG_BOLD if vs.side_scroll > 0 else FG_DIM,
                bg=BG_PILL,
                bold=vs.side_scroll > 0,
                action="side_rail_prev",
            )
            canvas.draw_pill(
                btn_cursor + 4,
                top_y,
                " ▼ ",
                fg=FG_BOLD if vs.side_scroll < max_side_scroll else FG_DIM,
                bg=BG_PILL,
                bold=vs.side_scroll < max_side_scroll,
                action="side_rail_next",
            )

        if has_quick_top and quick_top_pair is not None:
            q_idx, q_sess = quick_top_pair
            _draw_minimized_stage_tile(
                canvas,
                x=left_x,
                y=top_y + 1,
                w=left_w,
                h=tile_h,
                s=q_sess,
                idx=q_idx,
                hovered=(q_idx == vs.hovered_idx),
                anim_tick=vs.anim_tick,
                is_active_stage=(q_idx == vs.selected_idx),
                is_quick_pinned=True,
            )
            if sep_rows > 0:
                sep_y = top_y + 1 + tile_h
                for sx in range(left_x + 1, left_x + left_w - 1):
                    canvas.put_char(sx, sep_y, "─", fg=BORDER_DIM)

        for row_slot, (orig_idx, s_item) in enumerate(visible_fixed[:left_fixed_slots]):
            ty = list_start_y + row_slot * tile_stride
            if ty + tile_h <= top_y + total_h:
                _draw_minimized_stage_tile(
                    canvas,
                    x=left_x,
                    y=ty,
                    w=left_w,
                    h=tile_h,
                    s=s_item,
                    idx=orig_idx,
                    hovered=(orig_idx == vs.hovered_idx),
                    anim_tick=vs.anim_tick,
                    is_active_stage=(orig_idx == vs.selected_idx),
                )

    # 2. Draw Embedded Terminal Frame with Status Border (syncing live PTY decision state immediately!)
    snap_waiting = bool((has_live_pty and getattr(snap, "waiting_decision", False)) or active.needs_decision)
    snap_auto = bool(active.auto_approve or (has_live_pty and getattr(snap, "auto_approve", False)))
    if snap_waiting and not active.disabled:
        pulse_st = (vs.anim_tick % 2) == 0
        st_glyph = "◆"
        st_fg = FG_BOLD
        st_pill_bg = BG_PILL_DECISION_BRIGHT if pulse_st else BG_PILL_DECISION
        stage_border = BORDER_DECISION_PULSE if pulse_st else BORDER_DECISION
        st_lbl = "NEEDS DECISION"
    else:
        st_glyph, st_fg, st_pill_bg, stage_border, _c_bg, st_lbl = _status_theme(
            active, selected=True, anim_tick=vs.anim_tick
        )
    thinking = not active.disabled and (active.sending_prompt or active.is_thinking or active.session_state == "busy")
    canvas.register_hitbox(stage_x, top_y, stage_x + stage_w - 1, top_y + total_h - 1, "center_stage_zone", None)
    canvas.draw_box(
        stage_x,
        top_y,
        stage_w,
        total_h,
        border_fg=stage_border,
        bg=BG_CARD_SEL,
        bold_border=True,
        heavy_border=True,
    )

    ix = stage_x + 2
    iw = max(12, stage_w - 4)
    inline_buf = vs.input_buf if (vs.input_mode == "rename" and vs.rename_cid == active.conversation_id) else None

    snap_live_cid = (
        str(getattr(snap, "cid", "") or "").strip()
        if (has_live_pty and len(str(getattr(snap, "cid", "") or "").strip()) >= 16)
        else ""
    )
    if snap_live_cid.startswith(("new", "frk")):
        snap_live_cid = ""

    _draw_top_border_header(
        canvas,
        stage_x,
        top_y,
        stage_w,
        active,
        bg=BG_CARD_SEL,
        anim_tick=vs.anim_tick,
        dimmed=False,
        selected=False,
        card_idx=vs.selected_idx,
        inline_rename_buf=inline_buf,
        show_pin_chip=True,
        live_cid_override=snap_live_cid,
    )

    # Slim 1-row Terminal Toolbar (`top_y + 1`) — Explicit DOCKED vs DETACHED Status & 1-Click Dock/Pop-Out
    hy = top_y + 1
    det_tty_short = os.path.basename(str(getattr(snap, "detached_tty", "") or active.mux_tty or "").strip())
    if stage_w >= 88:
        btn_zoom = " ⊟ Rails (^E) " if vs.stage_zoom else " ↗ Zoom (^E) "
        btn_frk = " ├ Fork (^F) "
        btn_att = " + File (^A) "
        if is_popped_out or is_external_win:
            btn_dock = " ↓ Dock (^D) "
            btn_win = " ↗ Focus (⌥O) "
        elif has_live_pty:
            btn_dock = ""
            btn_win = " ↗ Pop Out (⌥O) "
        else:
            btn_dock = ""
            btn_win = " ↗ Window (⌥O) "
        btn_min = " ← Board (^B) "
    else:
        btn_zoom = " ↗ ^E "
        btn_frk = " ├ ^F "
        btn_att = " + ^A "
        btn_dock = " ↓ ^D " if (is_popped_out or is_external_win) else ""
        btn_win = " ↗ ⌥O "
        btn_min = " ← ^B "
    btns_w = (
        str_width(btn_zoom)
        + str_width(btn_frk)
        + str_width(btn_att)
        + (str_width(btn_dock) + 1 if btn_dock else 0)
        + str_width(btn_win)
        + str_width(btn_min)
        + 4
    )
    bx = max(ix + 14, stage_x + stage_w - btns_w - 2)
    tx = ix
    tx += canvas.draw_pill(
        tx,
        hy,
        f" {st_glyph} {st_lbl} ",
        fg=st_fg,
        bg=st_pill_bg,
        bold=True,
        action="card_toggle_seen",
        payload=vs.selected_idx,
        max_w=max(6, bx - tx - 1),
    )
    if has_live_pty and not is_popped_out and bx - tx > 15:
        tx += 1
        tx += canvas.draw_pill(tx, hy, " ▣ DOCKED IN AGS ", fg=FG_CYAN, bg=BG_PILL_AGY, bold=True)
        if bx - tx > 16:
            tx += 1
            auto_b_lbl = " ⚡ AUTO-SAFE " if snap_auto else " ⚡ Auto (^S) "
            tx += canvas.draw_pill(
                tx,
                hy,
                auto_b_lbl,
                fg=FG_EMERALD if snap_auto else FG_MUTED,
                bg=BG_PILL_COMPLETED if snap_auto else BG_PILL,
                bold=snap_auto,
                action="toggle_auto_approve",
            )
    elif (is_popped_out or is_external_win) and bx - tx > 14:
        det_lbl = f" ↗ DETACHED ({det_tty_short}) " if det_tty_short else " ↗ DETACHED WIN "
        tx += 1
        tx += canvas.draw_pill(
            tx,
            hy,
            det_lbl,
            fg=FG_GOLD,
            bg=BG_PILL_BUSY,
            bold=True,
            action="dock_into_ags",
            max_w=max(10, bx - tx - 1),
        )
    wt_stage_raw = get_worktree_badge(active.workspace)
    wt_stage_b = _fit_wt_badge(wt_stage_raw, (bx - tx) - 4)
    if wt_stage_b:
        tx += 1
        wt_st_dirty = "+" in wt_stage_b and wt_stage_b.endswith("Δ")
        tx += canvas.draw_pill(
            tx,
            hy,
            f" {wt_stage_b} ",
            fg=FG_GOLD if wt_st_dirty else FG_EMERALD,
            bg=BG_PILL_BUSY if wt_st_dirty else BG_PILL_COMPLETED,
            bold=True,
            max_w=max(6, bx - tx - 1),
        )
    if bx - tx > 8:
        dim_meta = f" {pty_w}×{pty_h} · {_short_path(active.workspace)}" if has_live_pty else f" {_short_path(active.workspace)}"
        canvas.put_text(tx + 1, hy, dim_meta, max_w=max(4, bx - tx - 2), fg=FG_SUB, bg=BG_CARD_SEL)

    bx += canvas.draw_pill(bx, hy, btn_zoom, fg=FG_IDLE, bg=BG_PILL_IDLE, bold=True, action="toggle_stage_zoom")
    bx += 1
    bx += canvas.draw_pill(bx, hy, btn_frk, fg=FG_GOLD, bg=BG_PILL_BUSY, bold=True, action="start_fork")
    bx += 1
    bx += canvas.draw_pill(bx, hy, btn_att, fg=FG_CYAN, bg=BG_PILL, action="start_attach")
    bx += 1
    if btn_dock:
        bx += canvas.draw_pill(bx, hy, btn_dock, fg=FG_GOLD, bg=BG_PILL_BOOT_ON, bold=True, action="dock_into_ags")
        bx += 1
    bx += canvas.draw_pill(bx, hy, btn_win, fg=FG_PILL_RESUME, bg=BG_PILL_RESUME, bold=True, action="reopen_window")
    bx += 1
    canvas.draw_pill(bx, hy, btn_min, fg=FG_SUB, bg=BG_PILL, action="exit_stage")

    div_y = top_y + 2
    for xx in range(stage_x + 1, stage_x + stage_w - 1):
        canvas.put_char(xx, div_y, "─", fg=BORDER_DIM, bg=BG_CARD_SEL)

    # 3A. LIVE EMBEDDED VT100 TERMINAL RENDERING!
    if has_live_pty:
        sel_rng = project_doc_selection_to_viewport(vs.sel_start, vs.sel_end, snap, pty_w)
        canvas.blit_vt_rle(
            x=pty_x,
            y=pty_y,
            max_w=pty_w,
            max_h=pty_h,
            rle_rows=snap.rle_rows,
            cursor_x=snap.cx,
            cursor_y=snap.cy,
            show_cursor=(snap.cursor_visible and not is_popped_out and vs.input_mode == ""),
            sel_range=sel_rng,
        )
        if is_popped_out:
            ban_y = top_y + total_h - 2
            canvas.draw_pill(
                pty_x,
                ban_y,
                " ↓ Popped out in separate Terminal window — press ^D (or click here) to Dock Back into ags, or ⌥O to Focus Window ",
                fg=FG_GOLD,
                bg=BG_PILL_BUSY,
                bold=True,
                action="dock_into_ags",
                max_w=pty_w,
            )

        # Visual proportional scrollbar thumb on right inner margin when scrolled up in history!
        if snap.scroll_offset > 0 and snap.scrollback_len > 0 and pty_h >= 6:
            sb_x = stage_x + stage_w - 2
            total_lines = max(1, snap.scrollback_len + pty_h)
            thumb_h = max(1, min(pty_h - 1, (pty_h * pty_h) // total_lines))
            frac_from_top = max(0.0, min(1.0, 1.0 - (float(snap.scroll_offset) / float(max(1, snap.scrollback_len)))))
            thumb_top = pty_y + int(round(frac_from_top * (pty_h - thumb_h)))
            for sy_i in range(pty_y, pty_y + pty_h):
                in_thumb = thumb_top <= sy_i < thumb_top + thumb_h
                canvas.put_char(sb_x, sy_i, "┃" if in_thumb else "│", fg=FG_GOLD if in_thumb else BORDER_DIM, bg=BG_CARD_SEL)

        # Embed clean key legend + optional scrollback pill directly into bottom border (`top_y + total_h - 1`)
        bot_y = top_y + total_h - 1
        if vs.sel_dragging and snap.scrollback_len > 0:
            sb_lbl = (
                f" ↕ Auto-Scroll Select (-{snap.scroll_offset}/{snap.scrollback_len} lines · hold top/bottom edge to scroll, release to copy) "
                if snap.scroll_offset > 0
                else f" ↕ Selecting (at live bottom · drag to top edge to scroll up {snap.scrollback_len} lines, release to copy) "
            )
            canvas.draw_pill(
                stage_x + 3,
                bot_y,
                sb_lbl,
                fg=FG_CYAN,
                bg=BG_PILL_AGY,
                bold=True,
                max_w=max(10, stage_w - 6),
            )
        elif snap.scroll_offset > 0:
            sb_lbl = f" ↑ History -{snap.scroll_offset}/{snap.scrollback_len} lines (PgUp/PgDn · click or End for live prompt) "
            canvas.draw_pill(
                stage_x + 3,
                bot_y,
                sb_lbl,
                fg=FG_GOLD,
                bg=BG_PILL_BOOT_ON,
                bold=True,
                action="stage_scroll_bottom",
                max_w=max(10, stage_w - 6),
            )
        else:
            leg = " ^B Board · ⌥↑/↓ or ^1-9 Switch · ^S Auto-Safe · Drag/^Y Copy · ⌘V/^V Paste · ^E Zoom · ⌥O Win "
            lw = str_width(leg)
            if stage_w > lw + 4:
                canvas.put_text(stage_x + (stage_w - lw) // 2, bot_y, leg, max_w=lw, fg=FG_MUTED, bg=BG_CARD_SEL)
        return

    # 3B. External Pre-Existing Window OR Read-Only Closed Transcript Inspection (`Enter` on closed chat)
    cur_atts = (vs.attachments or {}).get(active.conversation_id, [])
    footer_hint_y = top_y + total_h - 2
    input_y1 = footer_hint_y - 2
    input_y0 = input_y1 - 1
    input_div_y = input_y0 - 1
    att_y = input_div_y - 1 if cur_atts else -1
    dock_bar_y = (att_y - 1) if cur_atts else (input_div_y - 1)

    feed_top_y = div_y + 1
    feed_bot_y = dock_bar_y
    feed_h = max(2, feed_bot_y - feed_top_y)

    events = list(
        load_stage_feed(
            active.conversation_id,
            max_events=750,
            provider=active.provider,
            transcript_path=active.transcript_path,
        )
    )
    if vs.local_shell_events and active.conversation_id in vs.local_shell_events:
        events.extend(vs.local_shell_events[active.conversation_id][-6:])

    compiled = _compile_stage_stream_rows(events, iw)
    max_scroll = max(0, len(compiled) - feed_h)
    vs.stage_scroll = max(0, min(vs.stage_scroll, max_scroll))

    end_row = len(compiled) - vs.stage_scroll
    start_row = max(0, end_row - feed_h)
    visible_rows = compiled[start_row:end_row]

    ry = feed_top_y
    for kind_tag, pref, pref_fg, body_txt, body_fg in visible_rows:
        if ry >= feed_bot_y:
            break
        if kind_tag == "diff_del":
            pill = f" {truncate_to_width(body_txt, max(4, iw - 6))} "
            canvas.fill_rect(ix + 4, ry, min(iw - 4, str_width(pill)), 1, bg=BG_DIFF_DEL)
            canvas.put_text(ix + 4, ry, pill, max_w=iw - 4, fg=FG_DIFF_DEL, bg=BG_DIFF_DEL)
        elif kind_tag == "diff_add":
            pill = f" {truncate_to_width(body_txt, max(4, iw - 6))} "
            canvas.fill_rect(ix + 4, ry, min(iw - 4, str_width(pill)), 1, bg=BG_DIFF_ADD)
            canvas.put_text(ix + 4, ry, pill, max_w=iw - 4, fg=FG_DIFF_ADD, bg=BG_DIFF_ADD)
        elif kind_tag != "blank":
            is_bold_row = kind_tag in ("user", "shell_cmd", "asst_hdr")
            pw = canvas.put_text(ix, ry, pref, fg=pref_fg, bg=BG_CARD_SEL, bold=is_bold_row)
            cx_cur = ix + pw
            rem_w = max(1, iw - pw)
            for seg_txt, seg_fg in tokenize_inline_code_spans(body_txt, body_fg):
                if rem_w <= 0:
                    break
                drawn_w = canvas.put_text(
                    cx_cur,
                    ry,
                    seg_txt,
                    max_w=rem_w,
                    fg=seg_fg,
                    bg=BG_CARD_SEL,
                    bold=is_bold_row,
                )
                cx_cur += drawn_w
                rem_w -= drawn_w
        ry += 1

    # Prominent 1-Click Dock / Launch Embedded Terminal Strip!
    if dock_bar_y > feed_top_y:
        if is_external_win:
            is_queued_dock = active.conversation_id in (vs.pending_auto_dock_cids or set())
            ext_lbl = (
                " ⏳ Auto-Dock Queued — will pull into ags automatically as soon as current turn/subagents finish (^D to force now) "
                if is_queued_dock
                else " ↓ Running in external Terminal window — press ^D (or click here) to Pull Terminal Into ags, or ⌥O to Focus Window "
            )
            canvas.draw_pill(
                ix,
                dock_bar_y,
                ext_lbl,
                fg=FG_GOLD if is_queued_dock else FG_PILL_RESUME,
                bg=BG_PILL_BUSY if is_queued_dock else BG_PILL_RESUME,
                bold=True,
                action="dock_into_ags",
                max_w=iw,
            )
        else:
            canvas.draw_pill(
                ix,
                dock_bar_y,
                " ▶ Closed session preview — press ^D (or click here) to Launch Live Embedded Terminal Inside ags ",
                fg=FG_BOLD,
                bg=BG_PILL_CORAL,
                bold=True,
                action="dock_into_ags",
                max_w=iw,
            )

    if cur_atts and att_y > feed_top_y:
        ax = ix
        ax += canvas.put_text(ax, att_y, f"+ Files ({len(cur_atts)}): ", fg=FG_GOLD, bg=BG_CARD_SEL, bold=True)
        for ai, apath in enumerate(cur_atts):
            bname = os.path.basename(apath.rstrip("/")) or apath
            chip = f" {truncate_to_width(bname, 22)} ✕ "
            if ax + str_width(chip) > ix + iw - 8:
                rem_n = len(cur_atts) - ai
                canvas.put_text(ax, att_y, f"+{rem_n} more", fg=FG_MUTED, bg=BG_CARD_SEL)
                break
            ax += canvas.draw_pill(ax, att_y, chip, fg=FG_CYAN, bg=BG_PILL_AGY, bold=True, action="remove_attachment", payload=ai)
            ax += 1

    for xx in range(stage_x + 1, stage_x + stage_w - 1):
        canvas.put_char(xx, input_div_y, "─", fg=BORDER_DIM, bg=BG_CARD_SEL)

    canvas.fill_rect(stage_x + 1, input_y0, stage_w - 2, 2, bg=BG_CANVAS)
    raw_in = vs.stage_input
    is_shell_cmd = raw_in.lstrip().startswith("!")
    prompt_glyph = "$ " if is_shell_cmd else "❯ "
    prompt_fg = FG_EMERALD if is_shell_cmd else FG_CORAL

    if raw_in:
        disp = raw_in + "█"
        if len(disp) > (iw - 4) * 2:
            disp = "…" + disp[-((iw - 6) * 2) :]
        in_lines = wrap_to_width(disp, max(8, iw - 3), max_lines=2) or ["█"]
        for li in range(2):
            txt_l = in_lines[li] if li < len(in_lines) else ""
            pf = prompt_glyph if li == 0 else "  "
            pw = canvas.put_text(ix, input_y0 + li, pf, fg=prompt_fg, bg=BG_CANVAS, bold=True)
            canvas.put_text(ix + pw, input_y0 + li, txt_l, max_w=iw - pw, fg=FG_BOLD, bg=BG_CANVAS, bold=True)
    else:
        pw = canvas.put_text(ix, input_y0, prompt_glyph, fg=prompt_fg, bg=BG_CANVAS, bold=True)
        placeholder = (
            "█ Press ^D to embed full terminal here, ⌥O to focus external window, or type a quick prompt…"
            if is_external_win
            else "█ Press ^D to start live embedded terminal here, or type a prompt & press Enter…"
        )
        canvas.put_text(ix + pw, input_y0, placeholder, max_w=iw - pw, fg=FG_DIM, bg=BG_CANVAS)

    hint = "^D: embed live terminal in ags · ⌥O: external window · ^E: full zoom · ^F: fork · ^B / Esc: board"
    canvas.put_text(ix, footer_hint_y, hint, max_w=iw, fg=FG_MUTED, bg=BG_CARD_SEL)


def _draw_modal_overlay(canvas: Canvas, vs: ViewState, active_session: SessionRecord | None = None) -> None:
    w, h = canvas.width, canvas.height
    if vs.input_mode == "rename":
        mw = min(68, w - 6)
        mh = 6
        mx = (w - mw) // 2
        my = (h - mh) // 2
        canvas.draw_box(mx, my, mw, mh, border_fg=BORDER_SEL, bg=BG_MODAL, bold_border=True)
        canvas.put_text(mx + 2, my, " ✎ RENAME SESSION ", fg=FG_CORAL, bg=BG_MODAL, bold=True)
        canvas.put_text(mx + 2, my + 2, f"> {vs.input_buf}█", max_w=mw - 4, fg=FG_BOLD, bg=BG_MODAL, bold=True)
        canvas.put_text(
            mx + 2,
            my + 4,
            "Enter: save custom title · Backspace: edit (empty resets) · Esc: cancel",
            max_w=mw - 4,
            fg=FG_MUTED,
            bg=BG_MODAL,
        )

    elif vs.input_mode in ("fork_provider", "fork_name", "fork_prompt", "fork_worktree") and active_session is not None:
        s = active_session
        mw = min(88, w - 4)
        mh = 16
        mx = (w - mw) // 2
        my = max(1, (h - mh) // 2)
        eff_fp = vs.fork_provider if vs.fork_provider in ("agy", "claude", "codex", "pi") else s.provider
        is_cross_fp = eff_fp != s.provider
        _, src_fg, _ = _provider_style(s.provider)
        _, dst_fg, _ = _provider_style(eff_fp)
        fork_mech = (
            f"handoff {s.provider} → {eff_fp} (full context)"
            if is_cross_fp
            else (
                "native pi --fork"
                if s.provider == "pi"
                else (
                    "native codex fork"
                    if s.provider == "codex"
                    else ("native --fork-session" if s.provider == "claude" else "native /fork")
                )
            )
        )
        hdr_verb = (
            f" ├ CROSS-FORK {s.provider.upper()} → [{eff_fp.upper()}] (MAIN CHAT UNDISTURBED) "
            if is_cross_fp
            else f" ├ FORK [{eff_fp.upper()}] SESSION (MAIN CHAT UNDISTURBED) "
        )
        canvas.draw_box(mx, my, mw, mh, border_fg=dst_fg, bg=BG_MODAL, bold_border=True)
        canvas.put_text(
            mx + 2,
            my,
            hdr_verb,
            max_w=mw - 4,
            fg=dst_fg,
            bg=BG_MODAL,
            bold=True,
        )
        f0 = vs.input_mode == "fork_provider"
        f1 = vs.input_mode == "fork_name"
        f2 = vs.input_mode == "fork_prompt"
        f3 = vs.input_mode == "fork_worktree"
        canvas.put_text(
            mx + 2,
            my + 2,
            f"  Source     : {s.title[:26]} ({s.short_id}) · {fork_mech}",
            max_w=mw - 4,
            fg=src_fg,
            bg=BG_MODAL,
            bold=True,
        )
        px = mx + 2
        px += canvas.put_text(
            px,
            my + 4,
            "▸ Target CLI : " if f0 else "  Target CLI : ",
            fg=FG_GOLD if f0 else FG_SUB,
            bg=BG_MODAL,
            bold=f0,
        )
        for idx_p, (p_id, p_col) in enumerate((("agy", FG_AGY), ("claude", FG_CLAUDE), ("codex", FG_CODEX), ("pi", FG_PI)), start=1):
            sel_p = eff_fp == p_id
            lbl_p = f" ▶ [● {idx_p}:{p_id.upper()}] " if sel_p else f" ○ {idx_p}:{p_id} "
            px += canvas.draw_pill(
                px,
                my + 4,
                lbl_p,
                fg="#06090d" if sel_p else FG_MUTED,
                bg=p_col if sel_p else BG_CANVAS,
                bold=sel_p,
                action="set_fork_provider",
                payload=p_id,
            )
            px += 1
        canvas.put_text(
            px,
            my + 4,
            "←/→" if f0 else "^N",
            max_w=max(1, mw - (px - mx) - 2),
            fg=FG_GOLD if f0 else FG_MUTED,
            bg=BG_MODAL,
            bold=f0,
        )

        if f1 and vs.fork_name_selected and vs.input_buf:
            nx = mx + 2
            nx += canvas.put_text(nx, my + 6, "▸ Fork Name  : ", fg=FG_GOLD, bg=BG_MODAL, bold=True)
            nx += canvas.draw_pill(
                nx,
                my + 6,
                f" {vs.input_buf} ",
                fg=FG_BOLD,
                bg=BG_PILL_IDLE,
                bold=True,
                max_w=max(8, mw - (nx - mx) - 22),
            )
            if mw - (nx - mx) > 16:
                canvas.put_text(
                    nx + 1,
                    my + 6,
                    "(type to rename · ↑ Target CLI)",
                    max_w=mw - (nx - mx) - 3,
                    fg=FG_MUTED,
                    bg=BG_MODAL,
                )
        else:
            canvas.put_text(
                mx + 2,
                my + 6,
                f"{'▸' if f1 else ' '} Fork Name  : {vs.input_buf}{'█' if f1 else ''}",
                max_w=mw - 4,
                fg=FG_BOLD if f1 else FG_SUB,
                bg=BG_MODAL,
                bold=f1,
            )
        canvas.register_hitbox(mx + 2, my + 6, mx + mw - 3, my + 6, "focus_fork_field", "fork_name")

        canvas.put_text(
            mx + 2,
            my + 8,
            f"{'▸' if f2 else ' '} First Task : {vs.input_buf2}{'█' if f2 else ''}"
            if (f2 or vs.input_buf2)
            else "  First Task : (optional — ↓/Tab to add an initial prompt, or leave blank)",
            max_w=mw - 4,
            fg=FG_CYAN if f2 else FG_MUTED,
            bg=BG_MODAL,
            bold=f2,
        )
        canvas.register_hitbox(mx + 2, my + 8, mx + mw - 3, my + 8, "focus_fork_field", "fork_prompt")

        wx = mx + 2
        wx += canvas.put_text(
            wx,
            my + 10,
            "▸ Isolation  : " if f3 else "  Isolation  : ",
            fg=FG_GOLD if f3 else FG_SUB,
            bg=BG_MODAL,
            bold=f3,
        )
        wt_lbl = (
            " ☑ Git Worktree (^T) "
            if vs.use_worktree
            else " ☐ Same Dir (^T Worktree) "
        )
        wx += canvas.draw_pill(
            wx,
            my + 10,
            wt_lbl,
            fg=FG_EMERALD if vs.use_worktree else (FG_BOLD if f3 else FG_SUB),
            bg=BG_PILL_COMPLETED if vs.use_worktree else (BG_PILL_ACTIVE if f3 else BG_PILL),
            bold=vs.use_worktree or f3,
            action="toggle_worktree",
            max_w=max(12, (mw - (wx - mx)) // 2),
        )
        wx += 1
        aa_frk_lbl = " ⚡ Auto-Safe: ON (^S) " if vs.new_auto_approve else " ⚡ Auto-Safe: OFF (^S) "
        canvas.draw_pill(
            wx,
            my + 10,
            aa_frk_lbl,
            fg=FG_EMERALD if vs.new_auto_approve else FG_SUB,
            bg=BG_PILL_COMPLETED if vs.new_auto_approve else BG_PILL,
            bold=vs.new_auto_approve,
            action="toggle_modal_auto_approve",
            max_w=max(10, mw - (wx - mx) - 2),
        )
        canvas.put_text(
            mx + 2,
            my + 11,
            f"  Will Launch: ▶ {eff_fp.upper()} fork  ·  ↑/↓ rows  ·  ←/→ or ^N switch LLM  ·  Enter launch",
            max_w=mw - 4,
            fg=dst_fg,
            bg=BG_MODAL,
            bold=True,
        )
        bx = mx + 2
        bx += canvas.draw_pill(
            bx,
            my + 13,
            f" ▣ Open {eff_fp.upper()} Fork in ags (Enter) ",
            fg="#06090d",
            bg=dst_fg,
            bold=True,
            action="fork_submit_here",
        )
        bx += 1
        bx += canvas.draw_pill(
            bx,
            my + 13,
            " ↗ New Window + ags (^E / ⌥O) ",
            fg=FG_BOLD,
            bg=BG_PILL_IDLE,
            bold=True,
            action="fork_submit_window",
        )
        bx += 1
        canvas.draw_pill(bx, my + 13, " Cancel (Esc) ", fg=FG_MUTED, bg=BG_PILL, action="modal_cancel")

    elif vs.input_mode in ("new_provider", "new_name", "new_ws", "new_prompt", "new_worktree"):
        mw = min(88, w - 4)
        mh = 16
        mx = (w - mw) // 2
        my = max(1, (h - mh) // 2)
        _, p_fg, _ = _provider_style(vs.new_provider)
        canvas.draw_box(mx, my, mw, mh, border_fg=p_fg, bg=BG_MODAL, bold_border=True)
        canvas.put_text(
            mx + 2,
            my,
            f" + LAUNCH NEW [{vs.new_provider.upper()}] SESSION ",
            fg=p_fg,
            bg=BG_MODAL,
            bold=True,
        )
        f0 = vs.input_mode == "new_provider"
        f1 = vs.input_mode == "new_name"
        f2 = vs.input_mode == "new_ws"
        f3 = vs.input_mode == "new_prompt"
        f4 = vs.input_mode == "new_worktree"

        px = mx + 2
        px += canvas.put_text(
            px,
            my + 2,
            "▸ Agent Harness  : " if f0 else "  Agent Harness  : ",
            fg=FG_GOLD if f0 else FG_SUB,
            bg=BG_MODAL,
            bold=f0,
        )
        for idx_p, (p_id, p_col) in enumerate((("agy", FG_AGY), ("claude", FG_CLAUDE), ("codex", FG_CODEX), ("pi", FG_PI)), start=1):
            sel_p = vs.new_provider == p_id
            lbl_p = f" ▶ [● {idx_p}:{p_id.upper()}] " if sel_p else f" ○ {idx_p}:{p_id} "
            px += canvas.draw_pill(
                px,
                my + 2,
                lbl_p,
                fg="#06090d" if sel_p else FG_MUTED,
                bg=p_col if sel_p else BG_CANVAS,
                bold=sel_p,
                action="set_new_provider",
                payload=p_id,
            )
            px += 1
        canvas.put_text(
            px,
            my + 2,
            "←/→" if f0 else "^N",
            max_w=max(1, mw - (px - mx) - 2),
            fg=FG_GOLD if f0 else FG_MUTED,
            bg=BG_MODAL,
            bold=f0,
        )

        lbl_placeholder = f"(optional — ↓ to name, or Enter for 'New {vs.new_provider} Session')"
        canvas.put_text(
            mx + 2,
            my + 4,
            f"{'▸' if f1 else ' '} Session Label  : {vs.input_buf}{'█' if f1 else ''}"
            if (f1 or vs.input_buf)
            else f"  Session Label  : {lbl_placeholder}",
            max_w=mw - 4,
            fg=FG_BOLD if f1 else (FG_SUB if vs.input_buf else FG_MUTED),
            bg=BG_MODAL,
            bold=f1,
        )
        canvas.register_hitbox(mx + 2, my + 4, mx + mw - 3, my + 4, "focus_new_field", "new_name")

        canvas.put_text(
            mx + 2,
            my + 6,
            f"{'▸' if f2 else ' '} Workspace Dir  : {vs.input_buf2}{'█' if f2 else ''}",
            max_w=mw - 4,
            fg=FG_CYAN if f2 else FG_SUB,
            bg=BG_MODAL,
            bold=f2,
        )
        canvas.register_hitbox(mx + 2, my + 6, mx + mw - 3, my + 6, "focus_new_field", "new_ws")

        canvas.put_text(
            mx + 2,
            my + 8,
            f"{'▸' if f3 else ' '} Initial Prompt : {vs.input_buf3}{'█' if f3 else ''}"
            if (f3 or vs.input_buf3)
            else "  Initial Prompt : (optional — leave blank for interactive prompt)",
            max_w=mw - 4,
            fg=FG_GOLD if f3 else (FG_SUB if vs.input_buf3 else FG_MUTED),
            bg=BG_MODAL,
            bold=f3,
        )
        canvas.register_hitbox(mx + 2, my + 8, mx + mw - 3, my + 8, "focus_new_field", "new_prompt")

        wx = mx + 2
        wx += canvas.put_text(
            wx,
            my + 10,
            "▸ Git Worktree   : " if f4 else "  Git Worktree   : ",
            fg=FG_GOLD if f4 else FG_SUB,
            bg=BG_MODAL,
            bold=f4,
        )
        wt_new_lbl = (
            " ☑ Git Worktree (^T) "
            if vs.use_worktree
            else " ☐ Direct Folder (^T Worktree) "
        )
        wx += canvas.draw_pill(
            wx,
            my + 10,
            wt_new_lbl,
            fg=FG_EMERALD if vs.use_worktree else (FG_BOLD if f4 else FG_SUB),
            bg=BG_PILL_COMPLETED if vs.use_worktree else (BG_PILL_ACTIVE if f4 else BG_PILL),
            bold=vs.use_worktree or f4,
            action="toggle_worktree",
            max_w=max(12, (mw - (wx - mx)) // 2),
        )
        wx += 1
        aa_new_lbl = " ⚡ Auto-Safe: ON (^S) " if vs.new_auto_approve else " ⚡ Auto-Safe: OFF (^S) "
        canvas.draw_pill(
            wx,
            my + 10,
            aa_new_lbl,
            fg=FG_EMERALD if vs.new_auto_approve else FG_SUB,
            bg=BG_PILL_COMPLETED if vs.new_auto_approve else BG_PILL,
            bold=vs.new_auto_approve,
            action="toggle_modal_auto_approve",
            max_w=max(10, mw - (wx - mx) - 2),
        )
        canvas.put_text(
            mx + 2,
            my + 11,
            f"  Will Launch    : ▶ {vs.new_provider.upper()} · ←/→, 1-4, or ^N switch LLM · ↑/↓ rows · Enter launch",
            max_w=mw - 4,
            fg=p_fg,
            bg=BG_MODAL,
            bold=True,
        )
        bx = mx + 2
        bx += canvas.draw_pill(
            bx,
            my + 13,
            f" ▶ Launch {vs.new_provider.upper()} in ags (Enter) ",
            fg="#06090d",
            bg=p_fg,
            bold=True,
            action="new_submit_tab",
        )
        bx += 1
        bx += canvas.draw_pill(
            bx,
            my + 13,
            " ↗ Detached Window (⌥O / ^E) ",
            fg=FG_PILL_RESUME,
            bg=BG_PILL_RESUME,
            bold=True,
            action="new_submit_bg",
        )
        bx += 1
        canvas.draw_pill(bx, my + 13, " Cancel (Esc) ", fg=FG_MUTED, bg=BG_PILL, action="modal_cancel")

    elif vs.input_mode in ("prompt", "answer") and active_session is not None:
        s = active_session
        is_ans = vs.input_mode == "answer"
        opts = s.question_options if is_ans else []
        mw = min(92, max(44, w - 6))
        iw = mw - 4
        q_text = s.pending_question or s.last_assistant
        q_lines = wrap_to_width(q_text, iw - 3, max_lines=3) if is_ans else []
        opt_rows = len(opts)
        # Compute compact modal height that fits terminal cleanly
        mh = min(h - 2, (13 + len(q_lines) + opt_rows) if is_ans else 14)
        mx = (w - mw) // 2
        my = max(1, (h - mh) // 2)

        border_c = FG_GOLD if is_ans else FG_CYAN
        canvas.draw_box(mx, my, mw, mh, border_fg=border_c, bg=BG_MODAL, bold_border=True)
        hdr_title = (
            f" ? ANSWER QUESTION · {truncate_to_width(s.title, max(12, mw - 36))} ({s.repo_tag}) "
            if is_ans
            else f" ✉ SEND PROMPT · {truncate_to_width(s.title, max(12, mw - 32))} ({s.repo_tag}) "
        )
        canvas.put_text(mx + 2, my, hdr_title, max_w=mw - 4, fg=border_c, bg=BG_MODAL, bold=True)

        cy = my + 2
        if is_ans:
            lbl = "Session asks (ask_question tool):" if s.question_kind == "tool" else "Session's latest question:"
            canvas.put_text(mx + 2, cy, lbl, max_w=iw, fg=FG_MUTED, bg=BG_MODAL)
            cy += 1
            for ql in (q_lines or ["(No pending question detected — you can still send a message below)"]):
                if cy >= my + mh - 6:
                    break
                p = canvas.put_text(mx + 2, cy, "? ", fg=FG_GOLD, bg=BG_MODAL, bold=True)
                canvas.put_text(mx + 2 + p, cy, ql, max_w=iw - p, fg=FG_BOLD, bg=BG_MODAL, bold=True)
                cy += 1
            if opts:
                cy += 0
                for oi, opt_txt in enumerate(opts):
                    if cy >= my + mh - 5:
                        break
                    is_opt_sel = vs.option_idx == oi
                    opt_bg = BG_PILL_BOOT_ON if is_opt_sel else BG_PILL
                    opt_fg = FG_GOLD if is_opt_sel else FG_TEXT
                    prefix = "▶" if is_opt_sel else " "
                    pill_str = f" {prefix} [{oi + 1}] {truncate_to_width(opt_txt, max(10, iw - 10))} "
                    canvas.draw_pill(
                        mx + 2,
                        cy,
                        pill_str,
                        fg=opt_fg,
                        bg=opt_bg,
                        bold=is_opt_sel,
                        action="pick_answer_option",
                        payload=oi,
                        max_w=iw,
                    )
                    cy += 1
        else:
            canvas.put_text(
                mx + 2,
                cy,
                f"Last > {s.last_user}",
                max_w=iw,
                fg=FG_SUB,
                bg=BG_MODAL,
            )
            cy += 1
            canvas.put_text(
                mx + 2,
                cy,
                f"Last ✻ {s.last_assistant}",
                max_w=iw,
                fg=FG_MUTED,
                bg=BG_MODAL,
            )
            cy += 1

        # Input box area
        cy = max(cy + 1, my + mh - 6)
        custom_active = vs.option_idx < 0
        box_lbl = (
            "Your Answer (type custom reply, or ↑/↓ to highlight an option above):"
            if (is_ans and opts)
            else ("Your Answer:" if is_ans else "New Prompt (supports paste):")
        )
        if cy - 1 > my + 2:
            canvas.put_text(mx + 2, cy - 1, box_lbl, max_w=iw, fg=FG_CYAN if custom_active else FG_MUTED, bg=BG_MODAL)

        input_display = vs.input_buf + ("█" if custom_active else "")
        wrapped_in = wrap_to_width(input_display, max(10, iw - 4), max_lines=2) or [("█" if custom_active else "")]
        # If input is long, show the tail 2 lines so cursor at end is always visible!
        if len(input_display) > (iw - 4) * 2:
            tail_chunk = input_display[-((iw - 6) * 2) :]
            wrapped_in = wrap_to_width("…" + tail_chunk, max(10, iw - 4), max_lines=2)

        for li in range(2):
            if cy + li >= my + mh - 3:
                break
            canvas.fill_rect(mx + 2, cy + li, iw, 1, bg=BG_CANVAS)
            txt_line = wrapped_in[li] if li < len(wrapped_in) else ""
            prefix = "> " if li == 0 else "  "
            pw = canvas.put_text(mx + 2, cy + li, prefix, fg=border_c, bg=BG_CANVAS, bold=True)
            canvas.put_text(mx + 2 + pw, cy + li, txt_line, max_w=iw - pw - 1, fg=FG_BOLD, bg=BG_CANVAS, bold=custom_active)

        # Submit action pills row
        btn_y = my + mh - 2
        bx = mx + 2
        send_here_lbl = (
            " ✦ Send to Live Tab (Enter) "
            if s.is_live
            else " ✦ Send Here in Background (Enter) "
        )
        bx += canvas.draw_pill(
            bx,
            btn_y,
            send_here_lbl,
            fg=FG_PILL_RESUME,
            bg=BG_PILL_RESUME,
            bold=True,
            action="modal_submit_here",
        )
        bx += 1
        if bx + 28 < mx + mw - 2:
            bx += canvas.draw_pill(
                bx,
                btn_y,
                " ↗ Send in New Tab (^T) ",
                fg=FG_CYAN,
                bg=BG_PILL_ACTIVE,
                bold=True,
                action="modal_submit_tab",
            )
            bx += 1
        if bx + 15 < mx + mw - 2:
            canvas.draw_pill(
                bx,
                btn_y,
                " Cancel (Esc) ",
                fg=FG_MUTED,
                bg=BG_PILL,
                action="modal_cancel",
            )

    elif vs.input_mode == "attach" and active_session is not None:
        s = active_session
        results = vs.attach_results or []
        cur_atts = (vs.attachments or {}).get(s.conversation_id, [])
        mw = min(90, max(46, w - 6))
        mh = min(h - 2, 16)
        mx = (w - mw) // 2
        my = max(1, (h - mh) // 2)
        iw = mw - 4

        canvas.draw_box(mx, my, mw, mh, border_fg=FG_GOLD, bg=BG_MODAL, bold_border=True)
        canvas.put_text(
            mx + 2,
            my,
            f" + ADD FILES / DOCS TO PROMPT · {s.provider} · {truncate_to_width(s.title, max(10, mw - 48))} ",
            max_w=mw - 4,
            fg=FG_GOLD,
            bg=BG_MODAL,
            bold=True,
        )

        # Search / path input + macOS Finder button
        finder_btn = " ▸ Browse Finder (^F) "
        fw = str_width(finder_btn)
        canvas.fill_rect(mx + 2, my + 2, max(10, iw - fw - 1), 1, bg=BG_CANVAS)
        canvas.put_text(
            mx + 2,
            my + 2,
            f"⌕ {vs.input_buf}█",
            max_w=max(10, iw - fw - 2),
            fg=FG_BOLD,
            bg=BG_CANVAS,
            bold=True,
        )
        canvas.draw_pill(
            mx + 2 + iw - fw,
            my + 2,
            finder_btn,
            fg=FG_PILL_RESUME,
            bg=BG_PILL_RESUME,
            bold=True,
            action="attach_open_finder",
        )

        # Currently attached chips summary
        if cur_atts:
            att_names = ", ".join(os.path.basename(p.rstrip("/")) for p in cur_atts)
            canvas.put_text(
                mx + 2,
                my + 3,
                f"Attached ({len(cur_atts)}): {att_names}  (^X to clear all)",
                max_w=iw,
                fg=FG_CYAN,
                bg=BG_MODAL,
            )
        else:
            canvas.put_text(
                mx + 2,
                my + 3,
                "Tip: You can also drag & drop any PDF, image, CSV, or folder from Finder straight into Terminal!",
                max_w=iw,
                fg=FG_MUTED,
                bg=BG_MODAL,
            )

        list_top = my + 5
        list_h = max(2, (my + mh - 3) - list_top)
        if not results:
            canvas.put_text(mx + 2, list_top, "No matching files in workspace / ~/Downloads / ~/Desktop.", max_w=iw, fg=FG_MUTED, bg=BG_MODAL)
        else:
            for ri, (apath, badge, sz_str) in enumerate(results[:list_h]):
                ry = list_top + ri
                is_sel = ri == vs.attach_idx
                already = apath in cur_atts
                row_bg = BG_PILL_BOOT_ON if is_sel else BG_MODAL
                if is_sel:
                    canvas.fill_rect(mx + 2, ry, iw, 1, bg=row_bg)
                canvas.register_hitbox(mx + 2, ry, mx + 2 + iw - 1, ry, "attach_pick_row", ri)

                mark = "✓" if already else ("▶" if is_sel else " ")
                b_fg = FG_GOLD if badge == "PDF" else (FG_EMERALD if badge == "IMG" else FG_CYAN)
                cx = mx + 2
                cx += canvas.put_text(cx, ry, f"{mark} ", fg=FG_EMERALD if already else FG_GOLD, bg=row_bg, bold=True)
                cx += canvas.put_text(cx, ry, f"[{badge:<4}] ", fg=b_fg, bg=row_bg, bold=True)
                bname = os.path.basename(apath.rstrip("/")) or apath
                parent_short = _short_path(os.path.dirname(apath))
                cx += canvas.put_text(cx, ry, bname, max_w=max(10, iw // 2 - 4), fg=FG_BOLD if is_sel else FG_TEXT, bg=row_bg, bold=is_sel)
                canvas.put_text(
                    cx + 2,
                    ry,
                    f"{parent_short} · {sz_str}",
                    max_w=max(4, mx + 2 + iw - cx - 2),
                    fg=FG_MUTED,
                    bg=row_bg,
                )

        # Bottom hint / Done button
        by = my + mh - 2
        bx = mx + 2
        bx += canvas.draw_pill(bx, by, " ✓ Done (Esc) ", fg=FG_BOLD, bg=BG_PILL_ACTIVE, bold=True, action="modal_cancel")
        canvas.put_text(
            bx + 2,
            by,
            "↑/↓ + Enter (or Click): attach/detach file · Tab: path complete · ^F: Finder",
            max_w=max(4, mx + mw - bx - 4),
            fg=FG_MUTED,
            bg=BG_MODAL,
        )

    elif vs.input_mode == "confirm_dock" and active_session is not None:
        s = active_session
        mw = min(84, max(46, w - 6))
        mh = 11
        mx = (w - mw) // 2
        my = max(1, (h - mh) // 2)
        canvas.draw_box(mx, my, mw, mh, border_fg=FG_CORAL, bg=BG_MODAL, bold_border=True)
        canvas.put_text(
            mx + 2,
            my,
            f" ⚠ ACTIVE WORK IN EXTERNAL TERMINAL · {truncate_to_width(s.title, max(12, mw - 44))} ",
            max_w=mw - 4,
            fg=FG_CORAL,
            bg=BG_MODAL,
            bold=True,
        )
        sub_note = (
            f"{s.active_subagents} active subagent{'s' if s.active_subagents > 1 else ''} running"
            if s.active_subagents > 0
            else (s.thinking_headline or "turn currently in flight")
        )
        canvas.put_text(
            mx + 2,
            my + 2,
            f"Status: ✻ BUSY ({sub_note})",
            max_w=mw - 4,
            fg=FG_BUSY,
            bg=BG_MODAL,
            bold=True,
        )
        warn_lines = wrap_to_width(
            "Pulling an external standalone Terminal window into ags closes its original TTY and restarts the CLI process — which will interrupt active generation or subagents.",
            mw - 4,
            max_lines=3,
        )
        for wi, wln in enumerate(warn_lines):
            canvas.put_text(mx + 2, my + 4 + wi, wln, max_w=mw - 4, fg=FG_TEXT, bg=BG_MODAL)

        by = my + mh - 2
        bx = mx + 2
        bx += canvas.draw_pill(
            bx,
            by,
            " ⏳ Auto-Dock When Idle (Enter) ",
            fg="#06090d",
            bg=FG_EMERALD,
            bold=True,
            action="confirm_dock_queue",
        )
        bx += 1
        bx += canvas.draw_pill(
            bx,
            by,
            " ⚡ Force Pull Now (^D / !) ",
            fg=FG_BOLD,
            bg=BG_PILL_CORAL,
            bold=True,
            action="confirm_dock_force",
        )
        bx += 1
        if bx + 14 < mx + mw - 1:
            canvas.draw_pill(bx, by, " Cancel (Esc) ", fg=FG_MUTED, bg=BG_PILL, action="modal_cancel")

    elif vs.input_mode == "help":
        mw = min(84, w - 4)
        mh = min(23, h - 2)
        mx = (w - mw) // 2
        my = max(1, (h - mh) // 2)
        canvas.draw_box(mx, my, mw, mh, border_fg=BORDER_SEL, bg=BG_MODAL, bold_border=True)
        canvas.put_text(
            mx + 2,
            my,
            f" ✻ AGS v{__version__} MISSION CONTROL · KEYBOARD & MOUSE ",
            fg=FG_CORAL,
            bg=BG_MODAL,
            bold=True,
        )
        rows = [
            ("Enter / [▶ Term]", "Open live interactive terminal directly inside ags"),
            ("Ctrl+B (in Terminal)", "Return to Session Board (Esc stays 100% inside terminal!)"),
            ("⌥↑ / ⌥↓ · ^1-9 / 1-9", "Switch prev/next session (⌥↑/↓) or jump directly by [index] (^1-9 / Esc+1-9 / 1-9 on Board)"),
            ("< / > · ⌥⇧↑/↓ · [↑][↓]", "Rearrange listed session order up/down (swaps pin slots or custom queue order)"),
            ("^S (Term) / u (Board)", "Toggle ⚡ AUTO-SAFE (--dangerously-skip-permissions + destructive-cmd safeguards!)"),
            ("⚠ NEEDS DECISION / Q", "Highlights sessions paused on approval/question; press Q on Board to filter"),
            ("Ctrl+O (in Terminal) · ⌥O", "Ctrl+O expands reasoning/tools in agy & pi · ⌥O (or 'o' on Board) opens window"),
            ("- / + (or #) · , / .", "Board cards (4/6/9/12) · , / . (or ö / ä) lock font size (German Mac friendly!)"),
            ("Mouse Drag or ^Y · ⌘V / ^V", "Drag to copy text (auto-copies!) or ^Y copy screen · ⌘V/^V paste"),
            ("Ctrl+E (inside Terminal)", "Toggle Full-Width Terminal Zoom ↔ Single Left Rail"),
            ("Ctrl+D (on external window)", "Pull external Terminal window into ags (guards active turns & subagents!)"),
            ("F (Board) / Ctrl+F (Term)", "Fork chat (←/→ or 1-4 switches agy/claude/codex/pi · ^T Worktree · ^S Auto-Safe)"),
            ("S (Board) · ! (Alerts)", "Star/unstar Top-Left ★ TOP quick slot (S) · Cycle Bell/Desktop/Mute alerts (!)"),
            ("d / Click [⊘] · z (Archive)", "Kill session & move to Archive · z opens Archive (>72h inactive; Pins never archive!)"),
            ("f / ^P · Click Title / n", "Pin chats (#1, #2…) · Click title / n / ^N to rename inline"),
            ("+ File (^A) or Drag-Drop", "Inject file/PDF/image paths straight into your live terminal"),
            ("w / g / c / q", "Toggle closed <72h chats (w), agy/claude/codex/pi (g), New chat (c), Quit (q)"),
        ]
        ry = my + 2
        for k_txt, desc in rows:
            if ry >= my + mh - 1:
                break
            kw = canvas.put_text(mx + 2, ry, f"{k_txt:<33}", max_w=34, fg=FG_GOLD, bg=BG_MODAL, bold=True)
            canvas.put_text(mx + 3 + kw, ry, desc, max_w=max(1, mw - kw - 5), fg=FG_TEXT, bg=BG_MODAL)
            ry += 1


def render_frame(
    width: int,
    height: int,
    visible_sessions: list[SessionRecord],
    all_sessions: list[SessionRecord],
    vs: ViewState,
) -> tuple[Canvas, int, int]:
    """Render complete TUI frame into a Canvas and return (canvas, grid_cols, grid_vis_rows)."""
    canvas = Canvas(width, height, bg=BG_CANVAS)

    if visible_sessions:
        vs.selected_idx = max(0, min(vs.selected_idx, len(visible_sessions) - 1))
    else:
        vs.selected_idx = 0

    _draw_top_bars(canvas, visible_sessions, all_sessions, vs)

    # Leave 1 full blank row (`y = 2`) below the top bar for visual breathing room
    body_y = 3
    cols = 1
    vis_rows = 1
    if vs.view_mode == "stage":
        _render_stage_manager_body(
            canvas, body_y, max(10, height - body_y), visible_sessions, all_sessions, vs
        )
        cols = 1
        vis_rows = 1
    else:
        inspector_h = 3
        bottom_gap = 1
        body_h = max(7, height - body_y - inspector_h - bottom_gap)
        if vs.view_mode == "constellation":
            _render_constellation_body(canvas, body_y, body_h, visible_sessions, all_sessions, vs)
            cols = 3
            vis_rows = 3
        else:
            cols, vis_rows = _render_grid_body(canvas, body_y, body_h, visible_sessions, vs)
        _draw_inspector(canvas, body_y + body_h + bottom_gap, inspector_h, visible_sessions, vs)

    # Inline rename renders right inside the card / Center Stage top border — no blocking modal needed!
    if vs.input_mode in (
        "fork_provider",
        "fork_name",
        "fork_prompt",
        "fork_worktree",
        "new_provider",
        "new_name",
        "new_ws",
        "new_prompt",
        "new_worktree",
        "prompt",
        "answer",
        "attach",
        "confirm_dock",
        "help",
    ):
        sel_sess = (
            visible_sessions[vs.selected_idx]
            if visible_sessions and 0 <= vs.selected_idx < len(visible_sessions)
            else None
        )
        _draw_modal_overlay(canvas, vs, active_session=sel_sess)

    return canvas, cols, vis_rows
