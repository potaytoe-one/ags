"""CLI entrypoint and subcommands for ags (list/status, restore, resume, disable, enable, boot, snapshot)."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from dataclasses import asdict

from . import __version__
from .ansi import (
    BORDER_DIM,
    FG_AGY,
    FG_AMBER,
    FG_BOLD,
    FG_BUSY,
    FG_CLAUDE,
    FG_CODEX,
    FG_COMPLETED,
    FG_CORAL,
    FG_CYAN,
    FG_DIM,
    FG_EMERALD,
    FG_GOLD,
    FG_IDLE,
    FG_MUTED,
    FG_PI,
    FG_RED,
    FG_SUB,
    FG_TEXT,
    short_session_key,
    str_width,
    style,
    truncate_to_width,
)
from .data import (
    SessionRecord,
    build_agy_fork_seed,
    find_session_by_query,
    format_age,
    format_tokens,
    load_sessions,
    normalize_pinned_order,
)
from .mux import (
    BackgroundPromptManager,
    attach_interactive,
    create_git_worktree,
    dispatch_prompt_or_answer,
    find_agy,
    find_claude,
    find_codex,
    find_pi,
    fork_session_into_pty,
    format_prompt_with_attachments,
    kill_session,
    list_managed_worktrees,
    open_in_terminal_tab,
    open_in_terminal_window,
    preferred_backend,
    prune_clean_ags_worktree,
    restore_fleet,
    spawn_detached,
)
from .tui import run_tui
from .views import ViewState, render_frame


def _pad_display(text: str, width: int) -> str:
    t = truncate_to_width(text, width)
    pad = max(0, width - str_width(t))
    return t + (" " * pad)


def cmd_list(args: argparse.Namespace) -> int:
    sessions, state = load_sessions(limit=max(args.limit + 40, 80))
    if getattr(args, "archived", False):
        sessions = [s for s in sessions if s.is_archived and s.pinned_slot < 0]
    elif not args.all:
        sessions = [s for s in sessions if not s.is_archived or s.pinned_slot >= 0]
        any_live = any((s.is_live or s.sending_prompt or s.is_thinking) and not s.is_archived for s in sessions)
        if any_live and not state.show_closed:
            sessions = [
                s
                for s in sessions
                if s.pinned_slot >= 0 or ((s.is_live or s.sending_prompt or s.is_thinking) and not s.disabled)
            ]
    if args.boot:
        sessions = [s for s in sessions if s.boot_enabled and not s.disabled]
    if getattr(args, "provider", "all") in ("agy", "claude", "codex", "pi"):
        sessions = [s for s in sessions if s.provider == args.provider]
    if getattr(args, "questions", False):
        sessions = [s for s in sessions if s.pending_question and not s.disabled]
    sessions = sessions[: args.limit]

    if args.json:
        out = [asdict(s) for s in sessions]
        print(json.dumps(out, indent=2))
        return 0

    term_w = shutil.get_terminal_size((120, 36)).columns
    mux = preferred_backend()
    n_agy = sum(1 for s in sessions if s.provider == "agy")
    n_claude = sum(1 for s in sessions if s.provider == "claude")
    n_codex = sum(1 for s in sessions if s.provider == "codex")
    n_pi = sum(1 for s in sessions if s.provider == "pi")
    n_busy = sum(1 for s in sessions if not s.disabled and s.session_state == "busy")
    n_done = sum(1 for s in sessions if not s.disabled and s.session_state == "completed")
    n_idle = sum(1 for s in sessions if not s.disabled and s.session_state == "idle")
    tot_tok = sum(s.tokens for s in sessions)

    # Top @programmergrind header bar
    left_hdr = (
        style("0:ags*", fg=FG_CORAL, bold=True)
        + style(f" v{__version__}", fg=FG_CYAN, bold=True)
        + style(" · ", fg=FG_DIM)
        + style(f"mux:{mux}", fg=FG_SUB)
    )
    right_hdr = (
        style(f"{n_agy} agy", fg=FG_AGY, bold=True)
        + style(" · ", fg=FG_DIM)
        + style(f"{n_claude} claude", fg=FG_CLAUDE, bold=True)
        + style(" · ", fg=FG_DIM)
        + style(f"{n_codex} codex", fg=FG_CODEX, bold=True)
        + style(" · ", fg=FG_DIM)
        + style(f"{n_pi} pi", fg=FG_PI, bold=True)
        + style(" · ", fg=FG_DIM)
        + style(f"✻ {n_busy} busy", fg=FG_BUSY, bold=True)
        + style(" · ", fg=FG_DIM)
        + style(f"● {n_done} completed", fg=FG_COMPLETED, bold=True)
        + style(" · ", fg=FG_DIM)
        + style(f"● {n_idle} idle", fg=FG_IDLE, bold=True)
        + style(" · ", fg=FG_DIM)
        + style(f"↓ {format_tokens(tot_tok)} tokens", fg=FG_SUB, bold=True)
    )
    rule_w = min(max(78, term_w), 144)
    print(f" {left_hdr}    {right_hdr}")
    print(style("─" * rule_w, fg=BORDER_DIM))

    # Column widths
    st_w = 11
    id_w = 8
    boot_w = 4
    repo_w = 20
    tok_w = 8
    age_w = 8
    fixed = 2 + st_w + 2 + 6 + 2 + id_w + 2 + boot_w + 2 + repo_w + 2 + tok_w + 2 + age_w + 2
    title_w = max(16, rule_w - fixed)

    hdr_line = (
        " "
        + style(_pad_display("STATUS", st_w), fg=FG_MUTED)
        + "  "
        + style(_pad_display("AGENT", 6), fg=FG_MUTED)
        + "  "
        + style(_pad_display("ID", id_w), fg=FG_MUTED)
        + "  "
        + style(_pad_display("SESSION", title_w), fg=FG_MUTED)
        + "  "
        + style(_pad_display("PIN", boot_w), fg=FG_MUTED)
        + "  "
        + style(_pad_display("WORKSPACE / MODEL", repo_w), fg=FG_MUTED)
        + "  "
        + style(_pad_display("TOKENS", tok_w), fg=FG_MUTED)
        + "  "
        + style(_pad_display("ENGAGED", age_w), fg=FG_MUTED)
    )
    print(hdr_line)
    print(style("─" * rule_w, fg=BORDER_DIM))

    for s in sessions:
        if s.is_archived and not s.is_live:
            st_col = style(_pad_display("⊘ ARCHIVED", st_w), fg=FG_DIM)
        elif s.disabled or s.session_state == "disabled":
            st_col = style(_pad_display("⊘ DISABLED", st_w), fg=FG_DIM)
        elif s.sending_prompt or s.is_thinking or s.session_state == "busy":
            st_col = style(_pad_display("✻ BUSY", st_w), fg=FG_BUSY, bold=True)
        elif s.session_state == "closed" or not s.is_live:
            st_col = style(_pad_display("○ CLOSED", st_w), fg=FG_MUTED)
        elif s.session_state == "completed":
            st_col = style(_pad_display("● COMPLETED", st_w), fg=FG_COMPLETED, bold=True)
        else:
            st_col = style(_pad_display("● IDLE", st_w), fg=FG_IDLE, bold=True)

        dim = s.disabled and not s.is_live
        prov_fg = (
            FG_DIM
            if dim
            else (
                FG_PI
                if s.provider == "pi"
                else (FG_CODEX if s.provider == "codex" else (FG_CLAUDE if s.provider == "claude" else FG_AGY))
            )
        )
        prov_col = style(_pad_display(s.provider, 6), fg=prov_fg, bold=not dim)
        cid_col = style(_pad_display(s.short_id, id_w), fg=FG_DIM if dim else FG_SUB)
        title_col = style(
            _pad_display(s.title, title_w),
            fg=FG_DIM if dim else FG_BOLD,
            bold=not dim,
        )
        pin_str = f"◈#{s.pinned_slot + 1}" if s.pinned_slot >= 0 else ("✦" if s.boot_enabled else "")
        boot_col = style(_pad_display(pin_str, boot_w), fg=FG_GOLD, bold=(s.pinned_slot >= 0))
        rm_txt = f"{s.repo_tag}·{s.model_tag}"
        repo_col = style(_pad_display(rm_txt, repo_w), fg=FG_DIM if dim else FG_MUTED)
        tok_col = style(
            _pad_display(f"↓{format_tokens(s.tokens)}", tok_w),
            fg=FG_DIM if dim else FG_SUB,
        )
        age_txt = format_age(s.last_engaged_ts or s.last_modified_ts)
        age_fg = FG_BUSY if s.session_state == "busy" else (FG_COMPLETED if s.session_state == "completed" else (FG_DIM if dim else FG_IDLE))
        age_col = style(
            _pad_display(age_txt, age_w),
            fg=age_fg,
            bold=(s.session_state in ("busy", "completed")),
        )
        print(f" {st_col}  {prov_col}  {cid_col}  {title_col}  {boot_col}  {repo_col}  {tok_col}  {age_col}")

        if args.verbose or len(sessions) <= 18:
            sub_w = max(24, rule_w - 8)
            if s.tool_traces:
                tr = s.tool_traces[-1]
                t_line = f"● {tr.call}" + (f"  └ {tr.sub}" if tr.sub else "")
                print("    " + style(truncate_to_width(t_line, sub_w), fg=FG_DIM if dim else FG_MUTED))
            u_line = truncate_to_width(s.last_user, sub_w - 3)
            a_line = truncate_to_width(s.last_assistant, sub_w - 3)
            print(
                "    "
                + style("> ", fg=FG_DIM if dim else FG_CORAL, bold=not dim)
                + style(u_line, fg=FG_DIM if dim else FG_TEXT)
            )
            if s.pending_question and not dim:
                q_line = truncate_to_width(s.pending_question, sub_w - 3)
                print("    " + style("? ", fg=FG_GOLD, bold=True) + style(q_line, fg=FG_GOLD, bold=True))
                for oi, opt in enumerate(s.question_options, start=1):
                    print("      " + style(f"[{oi}] {truncate_to_width(opt, sub_w - 10)}", fg=FG_CYAN))
            else:
                print(
                    "    "
                    + style("✻ ", fg=FG_DIM if dim else FG_AMBER)
                    + style(a_line, fg=FG_DIM if dim else FG_SUB)
                )

    print(style("─" * rule_w, fg=BORDER_DIM))
    hint = (
        style("ags", fg=FG_CORAL, bold=True)
        + style(" open TUI  │  ", fg=FG_MUTED)
        + style("ags resume <id|name>", fg=FG_EMERALD)
        + style("  │  ", fg=FG_MUTED)
        + style("ags restore", fg=FG_GOLD)
        + style("  │  ", fg=FG_MUTED)
        + style("ags disable <id|name>", fg=FG_SUB)
    )
    print(f" {hint}")
    return 0


def cmd_restore(args: argparse.Namespace) -> int:
    sessions, state = load_sessions(limit=80)
    targets = [
        (s.conversation_id, s.title, s.workspace, s.provider)
        for s in sessions
        if (s.pinned_slot >= 0 or s.boot_enabled) and not s.disabled
    ]

    if not targets:
        print(
            style("✦ No pinned or boot-enabled sessions configured.", fg=FG_GOLD)
            + " Pin chats with 'f' / ^P in `ags` or `ags pin <id>`."
        )
        return 0

    mode_lbl = "DRY-RUN " if args.dry_run else ""
    print(
        style(f"✦ {mode_lbl}AGS Fleet Boot Restore (Docked Embedded PTYs)", fg=FG_GOLD, bold=True)
        + style(f" · targets={len(targets)}", fg=FG_MUTED)
    )

    def _on_step(idx: int, total: int, cid: str, title: str, status_msg: str) -> None:
        is_err = status_msg.startswith("ERROR")
        fg = FG_RED if is_err else (FG_CYAN if "already" in status_msg else FG_EMERALD)
        print(
            f"  [{idx}/{total}] "
            + style(short_session_key(cid), fg=FG_CYAN)
            + " "
            + style(truncate_to_width(title, 36), fg=FG_BOLD, bold=True)
            + " → "
            + style(status_msg, fg=fg)
        )

    spawned, already, errors = restore_fleet(
        targets,
        stagger_sec=args.stagger,
        dry_run=args.dry_run,
        on_step=_on_step,
    )
    verb = "Would restore" if args.dry_run else "Restored"
    print(
        style(f"✻ {verb} {spawned} session(s) docked inside ags", fg=FG_EMERALD, bold=True)
        + (style(f" ({already} already live)", fg=FG_MUTED) if already else "")
    )
    if errors:
        for err in errors:
            print(style(f"  ✗ {err}", fg=FG_RED))
        return 1
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    sessions, state = load_sessions(limit=100)
    query = " ".join(args.target).strip()
    target = find_session_by_query(sessions, query)
    if target is None:
        print(style(f"✗ No session matching '{query}'", fg=FG_RED), file=sys.stderr)
        return 1

    cid = target.conversation_id
    state.disabled.discard(cid)
    state.archived.discard(cid)
    state.engaged_ts[cid] = time.time()
    state.boot_enabled.add(cid)
    state.workspaces[cid] = target.workspace
    state.save()

    if getattr(args, "window", False):
        ok, info, label = open_in_terminal_window(
            cid, target.title, target.workspace, focus=not args.detach, provider=target.provider
        )
    else:
        ok, info, label = open_in_terminal_tab(
            cid, target.title, target.workspace, focus=not args.detach, provider=target.provider
        )
    if ok:
        print(
            style(f"↗ Opened {info} ({label})", fg=FG_EMERALD, bold=True)
            + f" for '{target.title}' in {target.workspace} (✦ boot-enabled)"
        )
        return 0
    print(style(f"✗ Failed to open tab: {info}", fg=FG_RED), file=sys.stderr)
    return 1


def cmd_disable(args: argparse.Namespace, enable: bool = False) -> int:
    sessions, state = load_sessions(limit=120)
    query = " ".join(args.target).strip() if isinstance(args.target, list) else str(args.target or "").strip()
    if not query and not enable:
        # `ags archive` with no target lists archived sessions!
        args.limit = 30
        args.all = False
        args.archived = True
        args.boot = False
        args.provider = "all"
        args.questions = False
        args.verbose = False
        args.json = False
        return cmd_list(args)

    target = find_session_by_query(sessions, query)
    if target is None:
        print(style(f"✗ No session matching '{query}'", fg=FG_RED), file=sys.stderr)
        return 1

    cid = target.conversation_id
    if enable:
        state.archived.discard(cid)
        state.disabled.discard(cid)
        state.engaged_ts[cid] = time.time()
        state.save()
        print(style(f"↺ Restored '{target.title}' ({target.short_id}) from Archive to Board", fg=FG_EMERALD, bold=True))
        return 0

    killed, backend = kill_session(cid)
    state.archived.add(cid)
    state.disabled.discard(cid)
    state.boot_enabled.discard(cid)
    was_pinned = cid in state.pinned_slots
    if was_pinned:
        state.pinned_slots.pop(cid, None)
        state.pinned_slots = normalize_pinned_order(state.pinned_slots)
    state.save()
    wt_note = ""
    if target.workspace:
        t_real = os.path.realpath(target.workspace)
        shared = any(
            s.conversation_id != cid
            and not s.is_archived
            and s.workspace
            and os.path.realpath(s.workspace) == t_real
            for s in sessions
        )
        if not shared:
            pruned, wt_msg = prune_clean_ags_worktree(target.workspace)
            if pruned or "kept worktree" in wt_msg:
                wt_note = f" ({wt_msg})"
    extra = f" (killed live {backend})" if killed else ""
    pin_note = " & unpinned" if was_pinned else ""
    print(style(f"⊘ Archived '{target.title}' ({target.short_id}){extra}{pin_note}{wt_note}", fg=FG_GOLD, bold=True))
    return 0


def cmd_boot(args: argparse.Namespace) -> int:
    sessions, state = load_sessions(limit=100)
    target = find_session_by_query(sessions, args.target)
    if target is None:
        print(style(f"✗ No session matching '{args.target}'", fg=FG_RED), file=sys.stderr)
        return 1

    cid = target.conversation_id
    mode = (args.state or "toggle").lower()
    if mode == "on" or (mode == "toggle" and cid not in state.boot_enabled):
        state.disabled.discard(cid)
        state.boot_enabled.add(cid)
        state.workspaces[cid] = target.workspace
        state.save()
        print(style(f"✦ Boot Restore ON for '{target.title}' ({target.short_id})", fg=FG_GOLD, bold=True))
    else:
        state.boot_enabled.discard(cid)
        state.save()
        print(style(f"✦ Boot Restore OFF for '{target.title}' ({target.short_id})", fg=FG_MUTED))
    return 0


def cmd_prompt(args: argparse.Namespace) -> int:
    import subprocess

    sessions, state = load_sessions(limit=100)
    target = find_session_by_query(sessions, args.target)
    if target is None:
        print(style(f"✗ No session matching '{args.target}'", fg=FG_RED), file=sys.stderr)
        return 1

    message = " ".join(args.message).strip()
    atts = [os.path.abspath(os.path.expanduser(f)) for f in (args.file or []) if os.path.exists(os.path.expanduser(f))]
    if not message and not atts:
        print(style("✗ Prompt message (or -f <file>) cannot be empty", fg=FG_RED), file=sys.stderr)
        return 1

    cid = target.conversation_id
    state.disabled.discard(cid)
    state.workspaces[cid] = target.workspace
    state.save()

    if args.tab or target.is_live:
        bg = BackgroundPromptManager()
        ok, info = dispatch_prompt_or_answer(
            bg_manager=bg,
            conversation_id=cid,
            title=target.title,
            workspace=target.workspace,
            text=message,
            open_in_tab=args.tab,
            provider=target.provider,
            attachments=atts,
        )
        if ok:
            print(style(f"✦ {info}", fg=FG_EMERALD, bold=True))
            return 0
        print(style(f"✗ {info}", fg=FG_RED), file=sys.stderr)
        return 1

    full_msg, extra_dirs = format_prompt_with_attachments(message, atts, target.workspace)
    print(
        style(f"✉ Sending to {target.provider} '{target.title}' ({target.short_id})", fg=FG_CYAN, bold=True)
        + style(f" in {target.workspace}…", fg=FG_MUTED)
    )
    if target.provider == "claude":
        cmd = [find_claude(), "--resume", cid]
        for d in extra_dirs:
            cmd.extend(["--add-dir", d])
        cmd.extend(["-p", full_msg])
    elif target.provider == "codex":
        cmd = [find_codex(), "exec", "resume", "--skip-git-repo-check", cid, full_msg]
    elif target.provider == "pi":
        cmd = [find_pi(), "--session", cid, "-p", full_msg]
    else:
        cmd = [find_agy(), "--conversation", cid]
        for d in extra_dirs:
            cmd.extend(["--add-dir", d])
        cmd.extend(["-p", full_msg])
    proc = subprocess.run(cmd, cwd=target.workspace, check=False)
    return proc.returncode


def cmd_snapshot(args: argparse.Namespace) -> int:
    sessions, state = load_sessions(limit=64)
    vis = [s for s in sessions if not (state.hide_disabled and s.disabled)]
    vs = ViewState(
        view_mode=args.view if args.view in ("grid", "constellation", "stage") else "grid",
        hide_disabled=state.hide_disabled,
        mux_backend_name=preferred_backend(),
        total_unfiltered=len(sessions),
        board_cards=state.board_cards if state.board_cards in (4, 6, 9, 12) else 6,
        stage_drafts={},
        local_shell_events={},
    )
    canvas, _, _ = render_frame(args.width, args.height, vis, sessions, vs)
    for line in canvas.serialize_lines():
        sys.stdout.write(line + "\n")
    sys.stdout.flush()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ags",
        description="ags — Antigravity (agy) Session Mission Control & Visualizer TUI/CLI",
    )
    from .pty_daemon import pty_engine_summary

    parser.add_argument(
        "--version",
        action="version",
        version=f"ags {__version__} (pty-engine: {pty_engine_summary()})",
    )
    parser.add_argument(
        "-v",
        "--view",
        choices=("grid", "constellation", "stage"),
        default="grid",
        help="Initial TUI view mode (grid, constellation, or stage)",
    )

    sub = parser.add_subparsers(dest="subcommand")

    # list / status / questions
    for name in ("list", "status", "ls"):
        p_ls = sub.add_parser(name, help="Print @programmergrind-styled session table to stdout")
        p_ls.add_argument("-n", "--limit", type=int, default=12, help="Number of sessions to display")
        p_ls.add_argument("-a", "--all", action="store_true", help="Include archived & closed sessions")
        p_ls.add_argument("--archived", action="store_true", help="Show ONLY archived (>72h inactive or killed) sessions")
        p_ls.add_argument("--provider", choices=("all", "agy", "claude", "codex", "pi"), default="all", help="Filter by agent provider")
        p_ls.add_argument("--boot", action="store_true", help="Only show ✦ boot-enabled sessions")
        p_ls.add_argument("-q", "--questions", action="store_true", help="Only show sessions asking a question")
        p_ls.add_argument("-v", "--verbose", action="store_true", help="Always show tool trace & last exchange")
        p_ls.add_argument("--json", action="store_true", help="Emit machine-readable JSON")

    p_qs = sub.add_parser("questions", help="List sessions currently asking you a question")
    p_qs.add_argument("-n", "--limit", type=int, default=20)
    p_qs.add_argument("-a", "--all", action="store_true")
    p_qs.add_argument("--boot", action="store_true")
    p_qs.add_argument("-v", "--verbose", action="store_true", default=True)
    p_qs.add_argument("--json", action="store_true")
    p_qs.set_defaults(questions=True)

    # prompt / answer
    for name in ("prompt", "answer", "send"):
        p_pr = sub.add_parser(name, help="Send a new prompt or answer a question on a session")
        p_pr.add_argument("target", help="Conversation ID prefix or title substring")
        p_pr.add_argument("message", nargs="*", help="Prompt or answer text to send")
        p_pr.add_argument("-f", "--file", action="append", default=[], help="Attach document/PDF/image file path (repeatable)")
        p_pr.add_argument("-t", "--tab", action="store_true", help="Open in a new Terminal tab interactively")

    # restore
    p_res = sub.add_parser("restore", help="1-command post-reboot restore of all ✦ boot-enabled sessions")
    p_res.add_argument("--dry-run", action="store_true", help="Preview sessions that would be spawned")
    p_res.add_argument("--stagger", type=float, default=0.4, help="Seconds between session spawns (default: 0.4)")

    # resume
    p_go = sub.add_parser("resume", help="Open or focus a session by ID prefix or title")
    p_go.add_argument("target", nargs="+", help="Conversation ID prefix or title substring")
    p_go.add_argument("-w", "--window", action="store_true", help="Open in a brand-new Terminal window (⌥O)")
    p_go.add_argument("-d", "--detach", action="store_true", help="Spawn without focusing")

    # kill / archive / unarchive (plus legacy disable / enable aliases)
    for name in ("archive", "kill", "disable"):
        p_dis = sub.add_parser(name, help="Kill live session (if running) and move off Board to Archive (or list Archive if no target)")
        p_dis.add_argument("target", nargs="*", help="Conversation ID prefix or title substring (omit to list Archive)")

    for name in ("unarchive", "enable"):
        p_en = sub.add_parser(name, help="Restore an archived session back onto the active Board")
        p_en.add_argument("target", nargs="+", help="Conversation ID prefix or title substring")

    # boot
    p_boot = sub.add_parser("boot", help="Toggle or set startup ✦ boot-restore status")
    p_boot.add_argument("target", help="Conversation ID prefix or title substring")
    p_boot.add_argument("state", nargs="?", choices=("on", "off", "toggle"), default="toggle")

    # pin / unpin / rename
    p_pin = sub.add_parser("pin", help="Pin/freeze a chat in place on the grid (1-based slot, defaults to current slot)")
    p_pin.add_argument("target", help="Conversation ID prefix or title substring")
    p_pin.add_argument("slot", nargs="?", type=int, default=0, help="Optional 1-based grid slot position (e.g. 1 = top-left)")

    p_unpin = sub.add_parser("unpin", help="Unpin a chat so it flows dynamically by last engaged")
    p_unpin.add_argument("target", nargs="+", help="Conversation ID prefix or title substring")

    p_ren = sub.add_parser("rename", help="Rename a chat session (pass empty '' to reset)")
    p_ren.add_argument("target", help="Conversation ID prefix or title substring")
    p_ren.add_argument("title", nargs="+", help="New custom title for the chat")

    p_frk = sub.add_parser("fork", help="Fork an agy, claude, codex, or pi session (same or cross-provider!) without disturbing main chat")
    p_frk.add_argument("target", nargs="+", help="Conversation ID prefix or title substring to fork")
    p_frk.add_argument("--provider", choices=("", "agy", "claude", "codex", "pi"), default="", help="Optional target agent harness for cross-provider fork/handoff")
    p_frk.add_argument("-t", "--title", default="", help="Custom title for the forked session")
    p_frk.add_argument("-p", "--prompt", default="", help="Optional initial instruction for the fork")
    p_frk.add_argument("-W", "--worktree", action="store_true", help="Isolate fork in a new Git worktree & branch")
    p_frk.add_argument("-w", "--window", action="store_true", help="Pop the fork straight out into a new Terminal window (default)")
    p_frk.add_argument("--docked", action="store_true", help="Keep the fork docked inside ags without popping an OS window")
    p_frk.add_argument("--here", action="store_true", help="Attach this current terminal directly to the new fork")

    p_new = sub.add_parser("new", help="Start a brand-new agy, claude, codex, or pi session in ags PTY / detached window")
    p_new.add_argument("title", nargs="*", help="Optional custom title for the new chat")
    p_new.add_argument("--provider", choices=("agy", "claude", "codex", "pi"), default="agy", help="Agent harness (agy, claude, codex, or pi)")
    p_new.add_argument("-d", "--dir", default="", help="Workspace directory (defaults to current working directory)")
    p_new.add_argument("-p", "--prompt", default="", help="Optional initial prompt")
    p_new.add_argument("-W", "--worktree", action="store_true", help="Isolate session in a new Git worktree & branch")
    p_new.add_argument("-w", "--window", action="store_true", help="Open directly in a detached Terminal window")

    # splash
    p_spl = sub.add_parser("splash", help="Preview & select retro computer & CRT startup screens + boot chimes")
    p_spl.add_argument("draft", nargs="?", default="", help="Screen number (1-10) or name (vt100|mac128k|bios|c64|floppy|mainframe|cat|cassette|arcade|rocket)")
    p_spl.add_argument("--set", dest="set_theme", default="", help="Set startup mode (shuffle, 1-10, theme name, or off)")
    p_spl.add_argument("--mute", action="store_true", help="Mute retro startup chime")
    p_spl.add_argument("--sound", action="store_true", help="Enable retro startup chime (default)")

    # star (Top-Left quick anchor slot in Highlight View)
    p_star = sub.add_parser("star", help="Set, toggle, or clear the Top-Left ★ TOP quick-anchor session in Highlight View")
    p_star.add_argument("target", nargs="*", help="Conversation ID prefix or title substring (omit with --clear to clear)")
    p_star.add_argument("--clear", action="store_true", help="Clear the Top-Left ★ TOP quick-anchor slot")

    # worktrees
    p_wt = sub.add_parser("worktrees", help="List or prune clean unused ags-managed Git worktrees")
    p_wt.add_argument("--prune", action="store_true", help="Remove clean ags worktrees not used by any active session")

    # notify
    p_nf = sub.add_parser("notify", help="View or set background task completion / question alert mode")
    p_nf.add_argument("mode", nargs="?", choices=("bell", "desktop", "off"), default="", help="Alert mode (bell, desktop, or off)")

    # wrap (spawn external CLI session inside an ags-pty-daemon socket from second zero for zero-interruption docking!)
    p_wrap = sub.add_parser("wrap", help="Run agy/claude/codex/pi inside an ags PTY socket so ^D docks mid-turn without interrupting work")
    p_wrap.add_argument("provider", nargs="?", choices=("agy", "claude", "codex", "pi"), default="agy", help="Agent CLI to launch")
    p_wrap.add_argument("-t", "--title", default="", help="Optional session title")
    p_wrap.add_argument("--auto-safe", action="store_true", help="Enable safeguarded Auto-Approve (--dangerously-skip-permissions + AGS_AUTO_SAFE)")

    # snapshot
    p_snap = sub.add_parser("snapshot", help="Render a static Truecolor TUI frame to stdout")
    p_snap.add_argument("--view", choices=("grid", "constellation", "stage"), default="grid")
    p_snap.add_argument("--width", type=int, default=140)
    p_snap.add_argument("--height", type=int, default=40)

    return parser


def cmd_pin(args: argparse.Namespace, unpin: bool = False) -> int:
    sessions, state = load_sessions(limit=100)
    q = (" ".join(args.target) if isinstance(args.target, list) else str(args.target)).strip()
    target = find_session_by_query(sessions, q)
    if target is None:
        print(style(f"✗ No session matching '{q}'", fg=FG_RED), file=sys.stderr)
        return 1
    cid = target.conversation_id
    state.pinned_slots = normalize_pinned_order(state.pinned_slots)
    if unpin:
        state.pinned_slots.pop(cid, None)
        state.pinned_slots = normalize_pinned_order(state.pinned_slots)
        state.save()
        print(style(f"○ Unpinned '{target.title}' ({target.short_id})", fg=FG_IDLE, bold=True))
        return 0
    if not unpin:
        state.archived.discard(cid)
        state.disabled.discard(cid)
    ordered_keys = [k for k, _ in sorted(state.pinned_slots.items(), key=lambda kv: kv[1]) if k != cid]
    if getattr(args, "slot", 0) and args.slot > 0:
        ins_at = min(len(ordered_keys), max(0, args.slot - 1))
        ordered_keys.insert(ins_at, cid)
    else:
        ordered_keys.append(cid)
    state.pinned_slots = {k: i for i, k in enumerate(ordered_keys)}
    pin_num = state.pinned_slots[cid] + 1
    state.save()
    print(style(f"◈ Pinned '{target.title}' ({target.short_id}) as Pin #{pin_num}", fg=FG_GOLD, bold=True))
    return 0


def cmd_rename(args: argparse.Namespace) -> int:
    sessions, state = load_sessions(limit=100)
    target = find_session_by_query(sessions, args.target)
    if target is None:
        print(style(f"✗ No session matching '{args.target}'", fg=FG_RED), file=sys.stderr)
        return 1
    new_t = " ".join(args.title).strip()
    if new_t:
        state.set_custom_name(target.conversation_id, new_t)
        print(style(f"✎ Renamed '{target.short_id}' to '{new_t}'", fg=FG_COMPLETED, bold=True))
    else:
        state.delete_custom_name(target.conversation_id)
        print(style(f"✎ Reset '{target.short_id}' to automatic title", fg=FG_IDLE, bold=True))
    state.save()
    return 0


def cmd_fork(args: argparse.Namespace) -> int:
    from .pty_daemon import run_attach_client

    sessions, state = load_sessions(limit=100)
    q = (" ".join(args.target) if isinstance(args.target, list) else str(args.target)).strip()
    target = find_session_by_query(sessions, q)
    if target is None:
        print(style(f"✗ No session matching '{q}'", fg=FG_RED), file=sys.stderr)
        return 1
    eff_prov = (args.provider or "").strip() if getattr(args, "provider", "") in ("agy", "claude", "codex", "pi") else target.provider
    is_cross = eff_prov != target.provider
    fork_lbl = (args.title or "").strip() or f"{target.title} (fork)"
    task_txt = (args.prompt or "").strip()
    fork_ws = target.workspace
    wt_note = ""
    if getattr(args, "worktree", False):
        ok_wt, wt_or_err, wt_branch = create_git_worktree(target.workspace, fork_lbl)
        if not ok_wt:
            print(style(f"✗ Git worktree failed: {wt_or_err}", fg=FG_RED), file=sys.stderr)
            return 1
        fork_ws = wt_or_err
        wt_note = f" [worktree {wt_branch} -> {fork_ws}]"
    prov_note = f" [{target.provider} → {eff_prov}]" if is_cross else ""
    seed = (
        build_agy_fork_seed(target, extra_instruction=task_txt, target_provider=eff_prov)
        if (is_cross or target.provider in ("agy", "codex", "pi"))
        else ""
    )
    open_win = (not getattr(args, "docked", False)) and (not getattr(args, "here", False))
    ok, sock_or_err, fork_key = fork_session_into_pty(
        parent_cid=target.conversation_id,
        title=fork_lbl,
        workspace=fork_ws,
        provider=target.provider,
        initial_prompt=task_txt,
        locked_agy_seed=seed,
        open_detached=open_win,
        parent_title=target.title,
        parent_is_busy=bool(target.is_thinking or target.sending_prompt),
        parent_workspace=target.workspace,
        target_provider=eff_prov,
    )
    if not ok:
        print(style(f"✗ Fork failed: {sock_or_err}", fg=FG_RED), file=sys.stderr)
        return 1
    state.set_custom_name(fork_key, fork_lbl)
    state.workspaces[fork_key] = fork_ws
    state.engaged_ts[fork_key] = time.time()
    state.save()
    if getattr(args, "here", False):
        print(style(f"├ Attaching current terminal to full-context fork '{fork_lbl}'{prov_note}{wt_note} (Ctrl+G to dock into ags)…", fg=FG_COMPLETED, bold=True))
        return run_attach_client(sock_or_err, title=fork_lbl, provider=eff_prov)
    dest = "new Terminal window" if open_win else "ags embedded PTY daemon"
    print(style(f"├ Forked '{target.title}' → '{fork_lbl}' ({fork_key}){prov_note}{wt_note} in {dest} (main chat undisturbed)", fg=FG_COMPLETED, bold=True))
    return 0


def cmd_new(args: argparse.Namespace) -> int:
    from .data import AgsState
    from .pty_daemon import spawn_pty_daemon

    ws = os.path.abspath(os.path.expanduser((args.dir or "").strip() or os.getcwd()))
    if not os.path.isdir(ws):
        print(style(f"✗ Directory not found: {ws}", fg=FG_RED), file=sys.stderr)
        return 1
    prov = args.provider if args.provider in ("agy", "claude", "codex", "pi") else "agy"
    label = " ".join(args.title or []).strip() or f"New {prov} Session"
    wt_note = ""
    if getattr(args, "worktree", False):
        ok_wt, wt_or_err, wt_branch = create_git_worktree(ws, label)
        if not ok_wt:
            print(style(f"✗ Git worktree failed: {wt_or_err}", fg=FG_RED), file=sys.stderr)
            return 1
        ws = wt_or_err
        wt_note = f" [worktree {wt_branch} -> {ws}]"
    init_p = (args.prompt or "").strip()
    ok, sock_or_err, short_key = spawn_pty_daemon(
        conversation_id=None,
        title=label,
        workspace=ws,
        provider=prov,
        initial_prompt=init_p,
    )
    if not ok:
        print(style(f"✗ Failed to start {prov} session: {sock_or_err}", fg=FG_RED), file=sys.stderr)
        return 1
    state = AgsState.load()
    state.custom_names[short_key] = label
    state.workspaces[short_key] = ws
    state.save()
    if args.window:
        open_in_terminal_window(
            conversation_id=None,
            title=label,
            workspace=ws,
            mux_override=short_key,
            focus=True,
            provider=prov,
            sock_override=sock_or_err,
        )
        print(style(f"↗ Started new {prov} chat '{label}' ({short_key}){wt_note} in detached window", fg=FG_COMPLETED, bold=True))
    else:
        print(style(f"▣ Started new {prov} chat '{label}' ({short_key}){wt_note} in ags embedded PTY", fg=FG_COMPLETED, bold=True))
    return 0


def cmd_star(args: argparse.Namespace) -> int:
    sessions, state = load_sessions(limit=100)
    if getattr(args, "clear", False):
        state.anchor_cid = ""
        state.save()
        print(style("☆ Cleared Top-Left ★ TOP quick-anchor slot", fg=FG_MUTED, bold=True))
        return 0
    q = " ".join(args.target or []).strip()
    if not q:
        if state.anchor_cid:
            cur = next((s for s in sessions if s.conversation_id == state.anchor_cid or s.short_id == short_session_key(state.anchor_cid)), None)
            lbl = f"'{cur.title}' ({cur.short_id})" if cur else state.anchor_cid
            print(style(f"★ Current Top-Left ★ TOP anchor: {lbl}", fg=FG_CYAN, bold=True))
        else:
            print(style("☆ No Top-Left ★ TOP anchor set (use `ags star <id-or-title>` or press Shift+S on Board)", fg=FG_MUTED))
        return 0
    target = find_session_by_query(sessions, q)
    if target is None:
        print(style(f"✗ No session matching '{q}'", fg=FG_RED), file=sys.stderr)
        return 1
    state.anchor_cid = target.conversation_id
    state.archived.discard(target.conversation_id)
    state.disabled.discard(target.conversation_id)
    state.save()
    print(style(f"★ Starred '{target.title}' ({target.short_id}) to Top-Left ★ TOP quick slot", fg=FG_COMPLETED, bold=True))
    return 0


def cmd_worktrees(args: argparse.Namespace) -> int:
    sessions, _state = load_sessions(limit=120)
    known_ws = [s.workspace for s in sessions if s.workspace] + [os.getcwd()]
    wts = list_managed_worktrees(known_ws)
    if not wts:
        print(style("⎇ No ags-managed Git worktrees found.", fg=FG_MUTED))
        return 0
    active_by_ws: dict[str, list[SessionRecord]] = {}
    for s in sessions:
        if not s.is_archived and s.workspace:
            active_by_ws.setdefault(os.path.realpath(s.workspace), []).append(s)

    pruned_n = 0
    for wt in wts:
        wr = str(wt["wt_root"])
        wr_real = os.path.realpath(wr)
        br = str(wt["branch"] or "detached")
        dirty_n = int(wt["dirty_count"] or 0)
        users = active_by_ws.get(wr_real, [])
        if getattr(args, "prune", False) and not users and dirty_n == 0:
            ok_p, msg_p = prune_clean_ags_worktree(wr)
            if ok_p:
                pruned_n += 1
                print("  " + style(f"✓ {msg_p}", fg=FG_COMPLETED, bold=True))
                continue
        st_lbl = style(f"+{dirty_n} dirty", fg=FG_GOLD, bold=True) if dirty_n else style("clean", fg=FG_EMERALD)
        u_lbl = (
            ", ".join(f"{u.title} ({u.short_id})" for u in users)
            if users
            else "unused"
        )
        print(
            "  "
            + style(f"⎇ {br}", fg=FG_CYAN, bold=True)
            + f"  [{st_lbl}]  {wr}  ·  sessions: {u_lbl}"
        )
    if getattr(args, "prune", False):
        print(style(f"✻ Pruned {pruned_n} clean unused worktree(s).", fg=FG_COMPLETED, bold=True))
    return 0


def cmd_wrap(args: argparse.Namespace) -> int:
    """Launch `agy`/`claude`/`codex`/`pi` in the current terminal backed by `ags-pty-daemon` so `^D` docks losslessly mid-turn."""
    from .data import AgsState
    from .pty_daemon import run_attach_client, spawn_pty_daemon

    ws = os.getcwd()
    prov = args.provider if args.provider in ("agy", "claude", "codex", "pi") else "agy"
    label = (args.title or "").strip() or f"{os.path.basename(ws.rstrip('/')) or prov} ({prov})"
    sz = shutil.get_terminal_size((120, 36))
    auto_s = bool(getattr(args, "auto_safe", False))
    ok, sock_or_err, short_key = spawn_pty_daemon(
        conversation_id=None,
        title=label,
        workspace=ws,
        provider=prov,
        cols=sz.columns,
        rows=sz.lines,
        auto_approve=auto_s,
    )
    if not ok:
        print(style(f"✗ Failed to wrap {prov}: {sock_or_err}", fg=FG_RED), file=sys.stderr)
        return 1
    st = AgsState.load()
    if args.title:
        st.custom_names[short_key] = label
    st.workspaces[short_key] = ws
    if auto_s:
        st.auto_approve.add(short_key)
    st.save()
    return run_attach_client(sock_or_err, title=label, provider=prov)


def cmd_notify(args: argparse.Namespace) -> int:
    from .data import AgsState

    st = AgsState.load()
    chosen = (getattr(args, "mode", "") or "").strip().lower()
    if chosen in ("bell", "desktop", "off"):
        st.notify_mode = chosen
        st.save()
    desc = (
        "bell (Terminal Bell + Toast)"
        if st.notify_mode == "bell"
        else ("desktop (OS Desktop Notification + Bell + Toast)" if st.notify_mode == "desktop" else "off (Muted)")
    )
    print(style(f"♪ Background completion/question alerts: {desc}", fg=FG_COMPLETED if st.notify_mode != "off" else FG_MUTED, bold=True))
    return 0


def cmd_splash(args: argparse.Namespace) -> int:
    from .data import AgsState
    from .splash import SPLASH_THEMES, normalize_splash_theme, run_splash_gallery

    if getattr(args, "mute", False) or getattr(args, "sound", False):
        st_s = AgsState.load()
        st_s.splash_sound = bool(getattr(args, "sound", False) and not getattr(args, "mute", False))
        st_s.save()
        state_lbl = "ON (retro computer chime)" if st_s.splash_sound else "MUTED"
        print(style(f"♪ Startup retro sound: {state_lbl}", fg=FG_COMPLETED if st_s.splash_sound else FG_MUTED, bold=True))
        if not getattr(args, "set_theme", "") and not getattr(args, "draft", ""):
            return 0

    raw_set = str(getattr(args, "set_theme", "") or "").strip().lower()
    if raw_set:
        theme_map = {str(i): k for i, (k, _) in enumerate(SPLASH_THEMES, start=1)}
        theme_map.update({"0": "off", "random": "shuffle", "all": "shuffle"})
        chosen = normalize_splash_theme(theme_map.get(raw_set, raw_set))
        valid = {"shuffle", "off", *(k for k, _ in SPLASH_THEMES)}
        if chosen not in valid:
            names_s = "|".join(k for k, _ in SPLASH_THEMES)
            print(
                style(f"✗ Choose: shuffle, 1-{len(SPLASH_THEMES)} ({names_s}), or off", fg=FG_RED),
                file=sys.stderr,
            )
            return 1
        st = AgsState.load()
        st.splash_theme = chosen
        st.save()
        if chosen == "shuffle":
            lbl = f"SHUFFLE ALL ({len(SPLASH_THEMES)} retro computers)"
        elif chosen == "off":
            lbl = "OFF"
        else:
            lbl = dict(SPLASH_THEMES).get(chosen, chosen)
        print(style(f"✓ Set `ags` startup screen to: {lbl}", fg=FG_COMPLETED, bold=True))
        return 0
    return run_splash_gallery(initial_choice=str(getattr(args, "draft", "") or "").strip().lower())


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    cmd = args.subcommand
    if cmd is None:
        return run_tui(initial_view=args.view)
    if cmd in ("list", "status", "ls", "questions"):
        return cmd_list(args)
    if cmd in ("prompt", "answer", "send"):
        return cmd_prompt(args)
    if cmd == "restore":
        return cmd_restore(args)
    if cmd == "resume":
        return cmd_resume(args)
    if cmd in ("disable", "archive", "kill"):
        return cmd_disable(args, enable=False)
    if cmd in ("enable", "unarchive"):
        return cmd_disable(args, enable=True)
    if cmd == "boot":
        return cmd_boot(args)
    if cmd == "pin":
        return cmd_pin(args, unpin=False)
    if cmd == "unpin":
        return cmd_pin(args, unpin=True)
    if cmd == "rename":
        return cmd_rename(args)
    if cmd == "fork":
        return cmd_fork(args)
    if cmd == "new":
        return cmd_new(args)
    if cmd == "star":
        return cmd_star(args)
    if cmd == "worktrees":
        return cmd_worktrees(args)
    if cmd == "notify":
        return cmd_notify(args)
    if cmd == "wrap":
        return cmd_wrap(args)
    if cmd == "splash":
        return cmd_splash(args)
    if cmd == "snapshot":
        return cmd_snapshot(args)
    return run_tui(initial_view=args.view)
