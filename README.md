# `ags` — Session Mission Control & Embedded Terminal for `agy` + `claude` + `codex` + `pi`

`ags` (**A**nti**g**ravity **S**essions) is a fast, zero-dependency, 24-bit Truecolor + mouse-enabled **Terminal-in-Terminal Mission Control** for orchestrating **Google Antigravity (`agy`)**, **Claude Code (`claude`)**, **OpenAI Codex (`codex`)**, and **Pi (`pi` — `@earendil-works/pi-coding-agent`, including local & self-hosted OpenAI-compatible GPU endpoints)** CLI sessions on **macOS, Linux, Windows 10/11 (native ConPTY), and WSL2**.

Every active session runs inside a lightweight, detached background PTY / ConPTY daemon (**~3–4 MB RAM/session** via the compiled native Go hot-path engine `go_daemon/`, with seamless automatic fallback to the zero-dependency Python stdlib daemon on POSIX) — meaning **closing a Terminal tab, quitting `ags`, or accidentally closing a window never kills your running agent turns**.

---

## Why `ags` Exists

Agent CLIs (`agy`, `claude`, `codex`, `pi`) give you raw speed, filesystem ground-level access, and keyboard fluency that bloated Electron IDEs cannot match — **until you try running 6 to 15 concurrent sessions across repositories.**

`ags` was built out of daily frustration with real multi-agent CLI pain points and evolved directly from live daily-driver feature requests:

1. **Lost Sessions, Flaky CLI State & Laptop Reboots:**
   - **The problem:** CLI sessions abruptly quit, vanish when a terminal window closes, or become painful to track down and resume after a crash or laptop shutdown.
   - **How `ags` solves it:** Every session runs inside a persistent detached background PTY/ConPTY daemon (`ags-pty-daemon`) that survives closing `ags` or your terminal tab. Every session card and chat header carries a 1-click crash-proof `/resume <id>` (`claude -r <id>` / `codex resume <id>` / `pi --session <id>`) copy badge, and **`R` (`ags restore`)** wakes your entire pinned fleet straight back into live embedded terminals after a reboot.
2. **Terminal Tab Chaos & Mismatched Windows:**
   - **The problem:** Once you have 10+ terminal tabs open, every tab looks identical — you forget which tab belongs to which repo, which agent asked a question 20 minutes ago, and which CLI harness is running where.
   - **How `ags` solves it:** A fixed **Overview Bento Grid** with prominent custom titles, instant color-coded harness differentiation (**`agy`** cyan · **`claude`** terracotta · **`codex`** violet · **`pi`** phosphor-lime), **your last prompt (`>`)**, **the agent's latest reply**, and `@programmergrind`-inspired **live thinking progress (`✻`)** right on the card.
3. **Status at a Glance (Zero Guesswork — Including Subagents & Approval Pauses):**
   - **Coral / Alert (`⚠ NEEDS DECISION`):** Immediately flags sessions paused on a tool/command approval prompt or interactive question (`Q` filters directly to waiting sessions).
   - **Amber / Orange (`✻ BUSY` / `✻ BUSY · N SUBS`):** Tracks both the main session *and* any spawned background subagents (`agy` `invoke_subagent` & Claude Task subagents), staying busy until all child agents finish.
   - **Green (`● COMPLETED`):** Finished a task (<24h) and waiting for your review (with optional `!` terminal bell or OS desktop alerts when background turns complete or pause for a decision).
   - **Blue (`● IDLE`):** Not engaged with in 24 hours — *or* a Green completed chat you clicked into to inspect and clicked away from without engaging, so reviewed chats settle cleanly out of your attention queue.
   - **Sequential Pinning (`◈ #1, #2, #3…`), Manual Reordering (`< / >` or `⌥⇧↑/↓`), & 72-Hour Auto-Archive Vault (`z`):** Pin core workstreams, rearrange listed session order anytime, and jump directly to any running session `[1]..[9]` via `⌥↑/↓`, `^1..9` / `Esc+1..9`, or `1..9` on the Board.
4. **Safeguarded True Auto-Approve (`⚡ AUTO-SAFE`, `^S` in Terminal / `u` on Board):**
   - Hot-toggles `--dangerously-skip-permissions` (`agy` / `claude`) or `--full-auto` (`codex`) **live on ongoing sessions** while enforcing `ags`'s two-layer destructive-command safeguards (`AGS_AUTO_SAFE=1` OS command shims + live VT prompt denylist blocking `rm -rf /|~`, `git reset --hard`, `git clean -f`, `git push --force`, raw `/dev/` writes, and `curl|sh`).
5. **Apple Stage Manager inside Your Terminal (~4 MB/session vs 1.5 GB Electron IDEs):**
   - Pressing **`Enter`** focuses the selected chat in **Highlight View** — a single sleek **Left Rail** paired with a full-width interactive embedded VT100/ConPTY terminal on the right (zero wasted right-hand space).
   - **`Esc` stays 100% inside the agent** (**`Ctrl+B`** returns to the Board), with smooth trackpad scrollback, drag-to-copy, `Cmd+V`/`Ctrl+V` paste, Finder/Explorer file attach (`Ctrl+A` or drag-and-drop), pop-out (`Option+O`), active-work-guarded external terminal docking (`Ctrl+D` with **Auto-Dock When Idle**), and `ags wrap <agy|claude|codex|pi>` for zero-interruption external terminal wrapping.
6. **Non-Disruptive Forking, Cross-CLI Handoffs & Isolated Git Worktrees (`Ctrl+F`):**
   - Branch an active conversation **without interrupting or restarting the main running chat**, optionally **hand off full conversation context across providers (`agy` ↔ `claude` ↔ `codex` ↔ `pi`)** when you hit rate limits or want a second model's take (or hand off to a self-hosted GPU model via `pi`), and check **`☑ Isolated Git Worktree + Branch`** (`Ctrl+T`) so parallel forks edit sibling `<repo>-wt-<slug>` directories (`⎇ branch +NΔ`) without stomping on each other's files.

---

## 1. Requirements & 30-Second Installation

### Supported Platforms
- **macOS** (`Terminal.app`, `iTerm2`, `WezTerm`, `Kitty`, `Ghostty`)
- **Windows 10 / 11** (`Windows Terminal`, `PowerShell`, `pwsh`, `cmd.exe` — native Win32 ConPTY + Console VT + SGR mouse, **plus WSL2**)
- **Linux** (`Kitty`, `WezTerm`, `Alacritty`, `Ghostty`, `GNOME Terminal`, `Konsole`, `tmux`, etc.)

### Prerequisites
- **Python 3.11+** (`python3 --version` / `python --version` — uses 100% Python standard library; **zero `pip` dependencies**)
- **Go 1.22+** *(optional)* — compiles the zero-dependency native Go PTY/ConPTY & VT100 hot-path daemon (`ags-pty-daemon`, ~3–4 MB RAM/session). On **Windows** without Go installed, `ags` (and `install.ps1`) automatically downloads the prebuilt signed-release `ags-pty-daemon-windows-<arch>.exe` binary; on **macOS/Linux** without Go, `ags` falls back transparently to its built-in pure-Python stdlib PTY daemon.
- One or more agent CLIs installed in your `PATH`:
  - **`agy`** (Google Antigravity CLI)
  - **`claude`** (Anthropic Claude Code CLI)
  - **`codex`** (OpenAI Codex CLI — `npm install -g @openai/codex`)
  - **`pi`** (Pi Coding Agent CLI — `npm install -g @earendil-works/pi-coding-agent`, supports cloud & local/self-hosted OpenAI-compatible models)

### Option A — 1-Command Global Install (`uv` or `pipx` — macOS, Linux & Windows)
```bash
uv tool install git+https://github.com/potaytoe-one/ags.git
# or:
pipx install git+https://github.com/potaytoe-one/ags.git
```

### Option B — Install on macOS / Linux / WSL2 (`git clone`)
```bash
git clone https://github.com/potaytoe-one/ags.git
cd ags
./install.sh
ags
```

> **Note:** `./install.sh` symlinks `ags` into `~/.local/bin/ags` and compiles `go_daemon/` if `go` is installed. If `~/.local/bin` is not in your `$PATH` yet:
> ```bash
> echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.zshrc && source ~/.zshrc
> ```

### Option C — Install on Native Windows 10 / 11 (PowerShell / Windows Terminal)
```powershell
git clone https://github.com/potaytoe-one/ags.git
cd ags
powershell -ExecutionPolicy Bypass -File .\install.ps1
ags
```
`install.ps1` creates `%USERPROFILE%\.local\bin\ags.cmd`, adds `%USERPROFILE%\.local\bin` to your Windows User `PATH`, and compiles `go_daemon\` locally (if Go is installed) or fetches the prebuilt zero-dependency `ags-pty-daemon-windows-amd64.exe` / `arm64.exe` ConPTY daemon from GitHub Releases.

---

## 2. How to Use `ags` (Daily Workflow)

### A. Launching & Startup Screen
Type `ags` in any terminal (press **any key** during startup to skip straight to the Board):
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
- **Center Pane (~75% width):** A live, interactive VT100 / ConPTY terminal running your actual `agy`, `claude`, or `codex` CLI session directly inside `ags`. Type prompts, run `/model` or `/usage`, answer tool approvals, and paste multi-line text (`Cmd+V` or `Ctrl+V`) normally.
- **Left Bar (~25% width):** Keeps your sessions sorted by **last active / engaged-with session** (below any starred `★ TOP` quick-access card) with live status colors, your last prompt (`>`), and the LLM's latest reply/thinking (`✻`). Click any card on the left (or press `Ctrl+↑` / `Ctrl+↓`) to switch chats instantaneously — opening a Green (`● COMPLETED`) chat and clicking away without engaging automatically settles it to Blue (`● IDLE`).
- **Important — Returning to Board (`Ctrl+B`):**
  - **`Esc`** goes directly to the embedded `agy` / `claude` / `codex` / `pi` terminal (so cancelling turns or closing `/usage` inside the agent works naturally without kicking you out of the chat).
  - Press **`Ctrl+B`** (or click `← Board (^B)`) to return to the Session Board (`Ctrl+]` and `Ctrl+G` also work).
- **Smooth History Scrolling & Copy/Paste:**
  - Two-finger trackpad / mouse wheel scroll (or `PgUp` / `PgDn`) scrolls smoothly line-by-line through thousands of lines of native terminal history; press `End` (or click the bottom `↑ History` pill) to jump back to the live prompt.
  - **Copy text:** Click and drag across any text inside the embedded terminal to select and auto-copy it to your OS clipboard (or press `Ctrl+Y`).
- **Attaching Files (`Ctrl+A` or Drag-and-Drop):**
  - Drag files from macOS Finder or Windows File Explorer directly into the terminal, or press `Ctrl+A` to search workspace files / open a native OS file picker (`Ctrl+F` inside the attach modal) — injects `@/path/to/file` directly into your live prompt.

### D. Forking (Same or Cross-Provider), Git Worktree Isolation, New Chats & Popping Out Windows
- **Full-Context & Cross-Provider Fork (`Ctrl+F`):**
  1. Press `Ctrl+F` inside any chat (or `F` on the Board).
  2. Type immediately to rename the fork (the default `<Title> (fork)` name is pre-selected Finder-style; press `Tab` if you also want to queue an initial instruction).
  3. *(Optional — Cross-Provider Fork)* Press **`↑`** to focus **`Target CLI`** and use **`←` / `→`** or **`1`–`4`** (or press **`Ctrl+N`** from any field, or click a pill) to switch between **`agy`**, **`claude`**, **`codex`**, and **`pi`** — handing off full conversation history from one agent CLI directly into another whenever you hit quota limits or want a second model's opinion.
  4. *(Optional — Git Worktree Isolation)* Press **`Ctrl+T`** (or click **`Isolation`**) inside the fork popup to check **`☑ Isolated Git Worktree + Branch`**. `ags` creates a sibling `<repo>-wt-<slug>` directory on an `ags/<slug>` branch, displays a live `⎇ branch +NΔ` dirty-file badge on the card, and automatically prunes clean unused worktrees when you archive (`d`) the session (preserving any worktree that has uncommitted edits).
  5. Press **`Enter`** to launch the fork **docked directly inside `ags` at the top of your active queue**, leaving your main session completely undisturbed. *(Press **`Ctrl+E`** in the fork popup to also pop the fork out into a new Terminal window + `ags`.)*
- **Star a Dedicated Top-Left `★ TOP` Quick Slot (`Shift+S` or `ags star`):**
  - Press **`S`** on any session on the Board (or run `ags star <id-or-title>`) to anchor that session permanently in Highlight View's dedicated Top-Left `★ TOP` quick-access card above your active session queue.
- **Background Task Completion & Question Alerts (`!` or `ags notify`):**
  - Press **`!`** on the Board (or click `♪ Bell (!)` in the top bar) to cycle alert modes (`bell` = terminal bell + toast, `desktop` = OS desktop notification + bell + toast, `off` = silent) whenever a background session finishes a turn or asks a question.
- **New `agy`, `claude`, `codex`, or `pi` Session (`Ctrl+T` or `c`):**
  - Press `Ctrl+T` from inside any chat (or `c` on the Board) to open the New Session dialog.
  - Use **`←` / `→`** or **`1`–`4`** (or **`Ctrl+N`**, or click the harness pills) to choose **`agy`**, **`claude`**, **`codex`**, or **`pi`** (highlighted with a solid inverted **`▶ [● 4:PI]`** pill), optionally press `↓` / `Tab` to set a name & workspace folder (`Tab` autocompletes directories) or toggle **`☑ Isolated Git Worktree + Branch`** (`Ctrl+T`), and press `Enter` (or `Option+O` / `Ctrl+E` for a detached window).
- **Pop Out (`Option+O` / `Alt+O`) & Dock Back (`Ctrl+D`):**
  - Press **`Option+O`** (`⌥O` on macOS, `Alt+O` on Windows / Linux) to pop the current session out into a standalone OS terminal window (`Terminal.app`, `iTerm2`, `Windows Terminal`, `WezTerm`, `Kitty`, etc.).
  - Press **`Ctrl+D`** (`^D`) (or click `↓ Dock (^D)`) to pull a popped-out window right back into `ags`'s embedded terminal without restarting the agent.

---

## 3. Keyboard & Mouse Shortcuts Cheat Sheet

### Inside Highlight View (Live Embedded Terminal)
| Shortcut | Action |
|---|---|
| *Normal typing / `Enter` / `Esc`* | Sent directly to the live `agy` / `claude` / `codex` terminal |
| `Ctrl+B` (`^B`) | Return to the Session Board (`Ctrl+]` / `Ctrl+G` also supported) |
| `Ctrl+↑` / `Ctrl+↓` | Switch to previous / next session |
| `Ctrl+E` (`^E`) | Toggle Full-Width Terminal Zoom (hide/show Left Bar) |
| `Ctrl+P` (`^P`) | Pin / unpin the currently opened session (`◈ #1 .. #N`) directly from Highlight View |
| `Ctrl+F` (`^F`) | Fork current session (`←/→`, `1-4`, or `^N` cross-provider handoff · `^T` Git worktree) |
| `Ctrl+T` (`^T`) | Start a brand-new `agy`, `claude`, `codex`, or `pi` session (`←/→` or `1-4` selects LLM) |
| `Ctrl+A` (`^A`) | Attach files / images to the active session (search or native OS picker) |
| `Option+O` (`⌥O` / `Alt+O`) | Pop session out into a standalone OS Terminal window (or focus window) |
| `Ctrl+D` (`^D`) | Dock a popped-out / external window into `ags` |
| `Mouse Drag` or `Ctrl+Y` (`^Y`) | Select & copy terminal text to OS clipboard |
| `Cmd+V` or `Ctrl+V` (`^V`) | Paste clipboard text (or dropped file paths) into terminal |
| `Trackpad / Wheel` / `PgUp` / `PgDn` | Scroll up/down through native terminal history (`End` returns to prompt) |

### On the Session Board (Overview Grid)
| Shortcut | Action |
|---|---|
| `Arrow Keys` / `h j k l` | Navigate across session cards |
| `Enter` | Open selected session in Highlight View (embedded terminal) |
| `Option+O` (`⌥O` / `Alt+O`) | Open / focus selected session in a standalone Terminal window |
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
| `g` | Cycle provider filter (`ALL` → `AGY` → `CLAUDE` → `CODEX` → `PI`) |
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
ags list --provider pi --all                         # Filter by `agy`, `claude`, `codex`, or `pi` (`--json` for JSON)
ags new "Fast Local Refactor" --provider pi -W       # Spawn a new `agy`/`claude`/`codex`/`pi` session (`-W` = Git worktree!)
ags fork "Operator" --provider pi -W --docked        # Cross-fork an `agy`/`claude`/`codex` chat into `pi` in a Git worktree!
ags worktrees                                        # List all `ags` Git worktrees & dirty status (`--prune` cleans unused)
ags star <id-or-title>                               # Pin a session to Highlight View's Top-Left `★ TOP` slot (`--clear` unstars)
ags notify desktop                                   # Set background completion alerts (`bell`, `desktop`, or `off`)
ags resume <id-or-title>                             # Open or focus a session by ID prefix or title (`-w` for new window)
ags pin <id-or-title>                                # Pin a session (`ags unpin <id-or-title>` to unpin)
ags rename <id-or-title> "New Title"                 # Set a custom session title
ags archive <id-or-title>                            # Kill & archive a session (`ags unarchive <id>` to restore)
ags restore                                          # Wake all pinned & `✦` boot sessions straight into `ags` embedded PTYs
ags splash                                           # Interactive startup screen & chime picker
ags splash --set shuffle                             # Choose `shuffle`, `1`–`10`, or `off`
ags splash --mute                                    # Mute retro startup jingle (`--sound` to enable)
```

---

## 5. Architecture & Local Data Paths

`ags` uses a **hybrid Python UI + native Go hot-path architecture**:
- **Single Zero-Dependency Python UI (`ags_pkg/`):** Renders the 60fps differential Truecolor `Canvas`, Bento Overview Grid, Stage Manager Highlight View, modals, and transcript indexing using 100% Python standard library.
- **Native Go PTY / ConPTY + VT100 Hot-Path Daemon (`go_daemon/` → `ags-pty-daemon`):** Each live session runs in its own isolated, zero-dependency Go binary (`CGO_ENABLED=0`) handling POSIX `/dev/ptmx` PTYs (macOS/Linux) and Win32 `CreatePseudoConsole` ConPTYs (Windows 10/11), 24-bit Truecolor VT100 stream parsing, 12,000-line ring scrollback, DSR/OSC terminal queries, and JSON RPC over `~/.gemini/antigravity-cli/ags_tabs/<id>.sock` (Unix domain sockets on POSIX, `127.0.0.1` loopback TCP pointers on Windows).

All per-user runtime state stays strictly on your own machine outside the repo:
- `~/.gemini/antigravity-cli/ags_state.json` — Pinned slots, custom session titles, archived IDs, zoom & splash preferences
- `~/.gemini/antigravity-cli/ags_tabs/` — Per-session background `pty_daemon` sockets (`<id>.sock`) & metadata (`<id>.json`)
- `~/.gemini/antigravity-cli/ags_sounds/` — Locally synthesized 45 KB 8-bit chiptune startup `.wav` files

*(Optional environment variable overrides: `AGY_DATA_DIR`, `CLAUDE_CONFIG_DIR`, `CODEX_HOME`, `CODEX_BIN`, `PI_CODING_AGENT_DIR`, `PI_CODING_AGENT_SESSION_DIR`, `PI_BIN`, `AGS_WORKSPACE`, `AGS_PTY_ENGINE=auto|python`.)*

### Package Layout
- `ags` — Executable CLI entrypoint
- `go_daemon/` — Zero-dependency compiled Go hot-path PTY / Windows ConPTY server & Truecolor VT100 stream parser (`ags-pty-daemon`)
- `pyproject.toml` — Zero-dependency PEP 621 package metadata for `uv tool install` / `pipx install`
- `install.sh` — 1-command macOS, Linux & WSL2 installer (`~/.local/bin/ags` + native Go daemon build)
- `install.ps1` — 1-command native Windows 10/11 PowerShell installer (`~/.local/bin/ags.cmd` + Go ConPTY build / prebuilt fetch)
- `LICENSE` — Non-Commercial Personal Use + NO CLAUDE Software License (`NCPU-NC-1.0`)
- `ags_pkg/cli.py` — CLI argument parser & subcommands
- `ags_pkg/tui.py` — Full-screen Truecolor + SGR-1006 mouse event loop & input router
- `ags_pkg/win_compat.py` — Native Windows Win32 Console VT + mouse input bridge, Winsock TCP bridge, & prebuilt release fetcher
- `ags_pkg/views.py` — Session Board, Highlight View, Left Bar, and modal renderers
- `ags_pkg/pty_daemon.py` — High-speed `EmbeddedPtyClient` (Go RPC fast-path + Python stdlib daemon fallback) & window `attach`
- `ags_pkg/vt_emu.py` — Pure-Python VT100 / xterm terminal emulator & 12,000-line scrollback buffer
- `ags_pkg/ansi.py` — 24-bit Truecolor cell `Canvas`, differential ANSI renderer, and Unicode width normalizer
- `ags_pkg/mux.py` — macOS, Windows, WSL2 & Linux window pop-out, focus, dock, clipboard, and Git worktree isolation engine
- `ags_pkg/data.py` — `agy`, `claude`, and `codex` transcript scanner, pin ordering, and 72-hour auto-archive engine
- `ags_pkg/splash.py` — Startup screen renderer & chime `.wav` synthesizer

---

## 6. License

Licensed for **personal, educational, and non-commercial use only** under the **Non-Commercial Personal Use + NO CLAUDE Software License (`NCPU-NC-1.0`)** — commercial resale, commercial SaaS/hosting, commercial bundling, and use/training by Anthropic (`Claude`) are prohibited. See [`LICENSE`](./LICENSE) for full terms.
