# `ags` — Session Mission Control & Embedded Terminal for `agy` + `claude` + `codex`

`ags` (**A**nti**g**ravity **S**essions) is a fast, zero-dependency, 24-bit Truecolor + mouse-enabled **Terminal-in-Terminal Mission Control** for orchestrating **Google Antigravity (`agy`)**, **Claude Code (`claude`)**, and **OpenAI Codex (`codex`)** CLI sessions on **macOS and Linux**.

Every active session runs inside a lightweight, detached background PTY daemon (~15 MB RAM/session) — meaning **closing a Terminal tab, quitting `ags`, or accidentally closing a window never kills your running agent turns**.

---

## 1. Requirements & 30-Second Installation

### Requirements
- **macOS** (`Terminal.app`, `iTerm2`, `WezTerm`, `Kitty`, `Ghostty`) or **Linux** (`Kitty`, `WezTerm`, `Alacritty`, `Ghostty`, `GNOME Terminal`, `Konsole`, `tmux`, etc.)
- **Python 3.11+** (`python3 --version` — uses 100% Python standard library; **zero `pip` dependencies**)
- One or more agent CLIs installed in your `$PATH` (or `~/.local/bin`):
  - **`agy`** (Google Antigravity CLI)
  - **`claude`** (Anthropic Claude Code CLI)
  - **`codex`** (OpenAI Codex CLI — `npm install -g @openai/codex`)

### Install via `uv` or `pipx` (1-Command Global Install)
```bash
uv tool install git+https://github.com/potaytoe-one/ags.git
# or:
pipx install git+https://github.com/potaytoe-one/ags.git
```

### Install from `git clone` or `.zip`
```bash
git clone https://github.com/potaytoe-one/ags.git
cd ags
./install.sh
ags
```

> **Note:** `./install.sh` symlinks `ags` into `~/.local/bin/ags`. If `~/.local/bin` is not in your `$PATH` yet, run:
> ```bash
> echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.zshrc && source ~/.zshrc
> ```

---

## 2. How to Use `ags` (Daily Workflow)

### A. Launching & Startup Screen
Type `ags` in any terminal:
- Plays one of **10 shuffled retro computer & vintage CRT boot screens** (DEC VT100 phosphor terminal, 1984 compact 128K desktop, IBM PC 640K ROM BIOS POST, Commodore 64 BASIC V2, 5.25" floppy disk drive, PDP-11 dual magtape mainframe, cozy pixel cat on CRT, C2N Datasette tape loader, 1981 CRT arcade ROM, and guidance computer telemetry CRT — with staggered hardware boot progress & retro startup chimes) while restoring your sessions. Press **any key** to skip straight to the Board.
- Customize or mute the startup screen anytime:
  ```bash
  ags splash                 # Interactive gallery (←→ / Space preview, M mute/unmute, S shuffle, 0 off)
  ags splash --mute          # Mute startup sound (`ags splash --sound` to re-enable)
  ags splash --set off       # Disable startup splash (`--set shuffle` or `--set 1..10` to enable)
  ```

### B. The Session Board (Overview Grid)
When `ags` opens, your sessions are arranged on a clean, fixed Bento grid:
- **Status by Color:**
  - **Yellow / Orange (`✻ BUSY`):** Agent is actively thinking or running tools (displays live thinking progress right on the card).
  - **Green (`● COMPLETED`):** Agent finished a response (<24h) and is waiting for you to review or engage.
  - **Blue (`● IDLE`):** Live session not engaged/active in 24 hours, OR opened while Green and clicked away without engaging.
  - **Dim Gray (`○ CLOSED`):** Historical closed chat (press `w` to toggle hiding/showing closed chats).
- **Pinning Chats (`f`):** Press `f` on any card (or click its pin badge) to pin it in sequential order (`◈ #1, #2, #3…`).
  - Pinned sessions stay locked at the top of the Overview Board.
  - Pinned sessions are **permanently protected** from auto-archiving.
- **Unpinned Ordering:** Unpinned sessions automatically sort with your most recently active/engaged chat first.
- **72-Hour Auto-Archive & Manual Kill/Archive (`d` / `z`):**
  - Unpinned sessions inactive for >72 hours automatically move to the **Archive Vault** so your Board stays clean.
  - Press `d` on a session to kill & archive it (live sessions require pressing `d` twice within 4s as a safety guard).
  - Press `z` to open the Archive Vault (press `d` or `f` inside Archive to restore any session back to the Board).
- **Crash-Proof `/resume` Badges:** Every session heading and card displays a `/resume <id>`, `claude -r <id>`, or `codex resume <id>` badge. Click it once to copy the exact resume command to your clipboard, or drag-select it as plain text.

### C. Highlight View (Embedded Terminal-in-Terminal)
Press **`Enter`** on any session card to open **Highlight View** (Apple Stage Manager layout):
- **Center Pane (~75% width):** A live, interactive VT100 terminal running your actual `agy`, `claude`, or `codex` CLI session directly inside `ags`. Type prompts, run `/model` or `/usage`, answer tool approvals, and paste multi-line text (`Cmd+V` or `Ctrl+V`) normally.
- **Left Bar (~25% width):** Keeps your sessions sorted by **last active / engaged-with session** (below any starred `★ TOP` quick-access card) with live status colors, your last prompt (`>`), and the LLM's latest reply/thinking (`✻`). Click any card on the left (or press `Ctrl+↑` / `Ctrl+↓`) to switch chats instantaneously — opening a Green (`● COMPLETED`) chat and clicking away without engaging automatically settles it to Blue (`● IDLE`).
- **Important — Returning to Board (`Ctrl+G`):**
  - **`Esc`** goes directly to the embedded `agy` / `claude` / `codex` terminal (so cancelling turns or closing `/usage` inside the agent works naturally without kicking you out of the chat).
  - Press **`Ctrl+G`** (or click `← Board (^G)`) to return to the Session Board.
- **Smooth History Scrolling & Copy/Paste:**
  - Two-finger trackpad scroll (or `PgUp` / `PgDn`) scrolls smoothly line-by-line through thousands of lines of native terminal history; press `End` (or click the bottom `↑ History` pill) to jump back to the live prompt.
  - **Copy text:** Click and drag across any text inside the embedded terminal to select and auto-copy it to your macOS clipboard (or press `Ctrl+Y`).
- **Attaching Files (`Ctrl+A` or Drag-and-Drop):**
  - Drag files from Finder directly into the terminal, or press `Ctrl+A` to search workspace files / open a native macOS Finder picker (`Ctrl+F` inside the attach modal) — injects `@/path/to/file` directly into your live prompt.

### D. Forking (Same or Cross-Provider), Git Worktree Isolation, New Chats & Popping Out Windows
- **Full-Context & Cross-Provider Fork (`Ctrl+F`):**
  1. Press `Ctrl+F` inside any chat (or `F` on the Board).
  2. Type immediately to rename the fork (the default `<Title> (fork)` name is pre-selected Finder-style; press `Tab` if you also want to queue an initial instruction).
  3. *(Optional — Cross-Provider Fork)* Press **`Ctrl+G`** (or click **`Target CLI`**) inside the fork popup to switch between **`agy`**, **`claude`**, and **`codex`** — handing off full conversation history from one agent CLI directly into another whenever you hit quota limits or want a second model's opinion.
  4. *(Optional — Git Worktree Isolation)* Press **`Ctrl+T`** (or click **`Isolation`**) inside the fork popup to check **`☑ Isolated Git Worktree + Branch`**. `ags` creates a sibling `<repo>-wt-<slug>` directory on an `ags/<slug>` branch, displays a live `⎇ branch +NΔ` dirty-file badge on the card, and automatically prunes clean unused worktrees when you archive (`d`) the session (preserving any worktree that has uncommitted edits).
  5. Press **`Enter`** to launch the fork **docked directly inside `ags` at the top of your active queue**, leaving your main session completely undisturbed. *(Press **`Ctrl+E`** in the fork popup to also pop the fork out into a new Terminal window + `ags`.)*
- **Star a Dedicated Top-Left `★ TOP` Quick Slot (`Shift+S` or `ags star`):**
  - Press **`S`** on any session on the Board (or run `ags star <id-or-title>`) to anchor that session permanently in Highlight View's dedicated Top-Left `★ TOP` quick-access card above your active session queue.
- **Background Task Completion & Question Alerts (`!` or `ags notify`):**
  - Press **`!`** on the Board (or click `♪ Bell (!)` in the top bar) to cycle alert modes (`bell` = terminal bell + toast, `desktop` = OS desktop notification + bell + toast, `off` = silent) whenever a background session finishes a turn or asks a question.
- **New `agy`, `claude`, or `codex` Session (`Ctrl+T` or `c`):**
  - Press `Ctrl+T` from inside any chat (or `c` on the Board) to open the New Session dialog.
  - Press `Ctrl+G` inside the dialog (or click the harness pills) to cycle between **`agy`**, **`claude`**, and **`codex`**, optionally toggle **`☑ Isolated Git Worktree + Branch`** (`Ctrl+T`), pick a name & workspace folder (`Tab` autocompletes directories), and press `Enter` (or `Option+O` for a detached window).
- **Pop Out (`Option+O`) & Dock Back (`Ctrl+D`):**
  - Press **`Option+O`** (`⌥O`) to pop the current session out into a standalone OS terminal window.
  - Press **`Ctrl+D`** (`^D`) (or click `↓ Dock (^D)`) to pull a popped-out window right back into `ags`'s embedded terminal without restarting the agent.

---

## 3. Keyboard & Mouse Shortcuts Cheat Sheet

### Inside Highlight View (Live Embedded Terminal)
| Shortcut | Action |
|---|---|
| *Normal typing / `Enter` / `Esc`* | Sent directly to the live `agy` / `claude` / `codex` terminal |
| `Ctrl+G` (`^G`) | Return to the Session Board |
| `Ctrl+↑` / `Ctrl+↓` | Switch to previous / next session |
| `Ctrl+E` (`^E`) | Toggle Full-Width Terminal Zoom (hide/show Left Bar) |
| `Ctrl+P` (`^P`) | Pin / unpin the currently opened session (`◈ #1 .. #N`) directly from Highlight View |
| `Ctrl+F` (`^F`) | Fork current session (`^G` cross-provider handoff · `^T` Git worktree isolation) |
| `Ctrl+T` (`^T`) | Start a brand-new `agy`, `claude`, or `codex` session |
| `Ctrl+A` (`^A`) | Attach files / images to the active session (search or Finder picker) |
| `Option+O` (`⌥O`) | Pop session out into a standalone macOS Terminal window (or focus window) |
| `Ctrl+D` (`^D`) | Dock a popped-out / external window into `ags` |
| `Mouse Drag` or `Ctrl+Y` (`^Y`) | Select & copy terminal text to macOS clipboard |
| `Cmd+V` or `Ctrl+V` (`^V`) | Paste clipboard text (or dropped file paths) into terminal |
| `Trackpad Scroll` / `PgUp` / `PgDn` | Scroll up/down through native terminal history (`End` returns to prompt) |

### On the Session Board (Overview Grid)
| Shortcut | Action |
|---|---|
| `Arrow Keys` / `h j k l` | Navigate across session cards |
| `Enter` | Open selected session in Highlight View (embedded terminal) |
| `Option+O` (`⌥O`) | Open / focus selected session in a standalone Terminal window |
| `f` / `Ctrl+P` | Pin / unpin selected session (`◈ #1 .. #N`, protected from 72h archive & auto-included in Boot Restore) |
| `R` | 1-click Boot Restore: wake all closed pinned / `✦` boot sessions straight into `ags` embedded terminals |
| `r` | Refresh transcripts & live status |
| `n` | Rename selected session inline (`Enter` to save, `Esc` to cancel) |
| `c` or `Ctrl+T` | Create a new `agy`, `claude`, or `codex` session (with optional Git worktree) |
| `F` / `Ctrl+F` | Fork selected session (`^G` cross-provider handoff · `^T` Git worktree isolation) |
| `S` (`Shift+S`) | Star / unstar selected session into Highlight View's Top-Left `★ TOP` quick slot |
| `!` | Cycle background completion/question alerts (`Bell` → `Desktop` → `Muted`) |
| `d` | Kill & move session to Archive Vault (auto-prunes clean `ags` Git worktrees) |
| `z` | Toggle Archive Vault view (`d` or `f` inside Archive restores to Board) |
| `w` | Toggle showing / hiding closed historical sessions |
| `g` | Cycle provider filter (`ALL` → `AGY` → `CLAUDE` → `CODEX`) |
| `/` | Live search across titles, prompts, replies, repos, and conversation IDs |
| `-` / `+` / `#` | Lock Board density to `4`, `6`, `9`, or `12` cards per screen |
| `v` | Toggle Constellation topology view |
| `?` | Show built-in interactive keyboard help overlay |
| `q` | Quit `ags` UI (all background `pty_daemon` sessions continue running!) |

---

## 4. CLI Subcommands Reference

Everything in the TUI can also be scripted from the command line:

```bash
ags                                                  # Launch interactive TUI Mission Control
ags --view stage                                     # Launch directly into Highlight View
ags list                                             # Print Truecolor summary table of active sessions
ags list --provider codex --all                      # Filter by `agy`, `claude`, or `codex` (`--json` for JSON)
ags new "Auth Refactor" --provider codex -W          # Spawn a new `agy`/`claude`/`codex` session (`-W` = Git worktree!)
ags fork "Operator" --provider codex -W --docked     # Cross-fork an `agy`/`claude` chat into `codex` in a Git worktree!
ags worktrees                                        # List all `ags` Git worktrees & dirty status (`--prune` cleans unused)
ags star <id-or-title>                               # Pin a session to Highlight View's Top-Left `★ TOP` slot (`--clear` unstars)
ags notify desktop                                   # Set background completion alerts (`bell`, `desktop`, or `off`)
ags resume <id-or-title>                             # Open or focus a session by ID prefix or title (`-w` for new window)
ags pin <id-or-title>                                # Pin a session (`ags unpin <id-or-title>` to unpin)
ags rename <id-or-title> "New Title"                 # Set a custom session title
ags archive <id-or-title>                            # Kill & archive a session (`ags unarchive <id>` to restore)
ags restore                                          # Wake all pinned & `✦` boot sessions straight into `ags` embedded PTYs
ags splash                                           # Interactive retro computer boot screen & chime picker
ags splash --set shuffle                             # Choose `shuffle`, `1`–`10`, or `off`
ags splash --mute                                    # Mute retro startup jingle (`--sound` to enable)
```

---

## 5. Pushing This Package to Git (For Repo Maintainer)

This zip package contains zero personal data, tokens, or machine-specific paths:

```bash
unzip ags.zip
cd ags
git init -b main
git add -A
git commit -m "Initial commit: ags session mission control"
git remote add origin https://github.com/potaytoe-one/ags.git
git push -u origin main
```

---

## 6. Local Data Paths & Architecture

All per-user runtime state stays strictly on the developer's own machine outside the repo:
- `~/.gemini/antigravity-cli/ags_state.json` — Pinned slots, custom session titles, archived IDs, zoom & splash preferences
- `~/.gemini/antigravity-cli/ags_tabs/` — Per-session background `pty_daemon` Unix domain sockets (`<id>.sock`) & metadata (`<id>.json`)
- `~/.gemini/antigravity-cli/ags_sounds/` — Locally synthesized 45 KB 8-bit chiptune startup `.wav` files

*(Optional environment variable overrides: `AGY_DATA_DIR`, `CLAUDE_CONFIG_DIR`, `CODEX_HOME`, `CODEX_BIN`, `AGS_WORKSPACE`.)*

### Package Layout
- `ags` — Executable Python entrypoint
- `pyproject.toml` — Zero-dependency PEP 621 package metadata for `uv tool install` / `pipx install`
- `install.sh` — 1-command macOS & Linux symlink installer (`~/.local/bin/ags` + harness check)
- `LICENSE` — MIT License
- `ags_pkg/cli.py` — CLI argument parser & subcommands
- `ags_pkg/tui.py` — Full-screen Truecolor + SGR-1006 mouse event loop & input router
- `ags_pkg/views.py` — Session Board, Highlight View, Left Bar, and modal renderers
- `ags_pkg/pty_daemon.py` — Detached background PTY server (`serve`), high-speed `EmbeddedPtyClient`, and window `attach`
- `ags_pkg/vt_emu.py` — Pure-Python VT100 / xterm terminal emulator & 12,000-line scrollback buffer
- `ags_pkg/ansi.py` — 24-bit Truecolor cell `Canvas`, differential ANSI renderer, and Unicode width normalizer
- `ags_pkg/mux.py` — macOS & Linux window pop-out, focus, dock, clipboard, and Git worktree isolation engine
- `ags_pkg/data.py` — `agy`, `claude`, and `codex` transcript scanner, pin ordering, and 72-hour auto-archive engine
- `ags_pkg/splash.py` — 10 animated retro computer & CRT boot screens, staggered boot progress, & startup chime WAV synthesizer
