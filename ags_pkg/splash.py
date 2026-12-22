"""Authentic retro computer & vintage CRT startup screens for `ags`.

Includes 10 shuffled retro computer & CRT boot animations (100% 1.00x-width ASCII & box/block
glyphs for razor-sharp alignment on Monaco, Menlo, SF Mono, and JetBrains Mono):
  1. `vt100`     — DEC VT100 Phosphor Video Terminal (1978)
  2. `mac128k`   — Classic Compact 128K Desktop Computer (1984)
  3. `bios`      — IBM PC / AT 640K ROM BIOS POST Screen (1984)
  4. `c64`       — Commodore 64 Home Computer BASIC V2 Loader (1982)
  5. `floppy`    — Disk II 5.25" Floppy Disk Drive Track Loader (1981)
  6. `mainframe` — PDP-11 Dual Magnetic Tape Mainframe & Blinkenlights (1975)
  7. `cat`       — Cozy Pixel Cat on Late-Night CRT Monitor
  8. `cassette`  — C2N Datasette Computer Tape Unit (1982)
  9. `arcade`    — 1981 Coin-Op CRT Arcade Cabinet ROM
 10. `rocket`    — Guidance Computer Telemetry CRT
"""

from __future__ import annotations

import math
import os
import random
import select
import shutil
import struct
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path
from typing import Any, Callable

try:
    import termios
    import tty
except ImportError:
    termios = None  # type: ignore[assignment]
    tty = None  # type: ignore[assignment]

from .win_compat import IS_WINDOWS, WinConsoleVTBridge, read_selectable, write_stdout_bytes

from .ansi import (
    BG_CANVAS,
    BG_PILL_BUSY,
    BORDER_DIM,
    FG_AGY,
    FG_BOLD,
    FG_CLAUDE,
    FG_CODEX,
    FG_CORAL,
    FG_CYAN,
    FG_DIM,
    FG_EMERALD,
    FG_GOLD,
    FG_IDLE,
    FG_MUTED,
    FG_SUB,
    FG_TEXT,
    Canvas,
    str_width,
)

ALT_SCREEN_ON = "\x1b[?1049h"
ALT_SCREEN_OFF = "\x1b[?1049l"
CURSOR_HIDE = "\x1b[?25l"
CURSOR_SHOW = "\x1b[?25h"

SPLASH_THEMES: tuple[tuple[str, str], ...] = (
    ("vt100", "1 · DEC VT100 Phosphor Terminal (1978)"),
    ("mac128k", "2 · Classic Compact 128K Desktop (1984)"),
    ("bios", "3 · IBM PC / AT 640K ROM BIOS POST (1984)"),
    ("c64", "4 · Commodore 64 BASIC V2 Loader (1982)"),
    ("floppy", "5 · Disk II 5.25\" Floppy Drive (1981)"),
    ("mainframe", "6 · PDP-11 Dual Tape Mainframe (1975)"),
    ("cat", "7 · Cozy Pixel Cat on CRT Monitor"),
    ("cassette", "8 · C2N Datasette Computer Tape Unit (1982)"),
    ("arcade", "9 · 1981 Coin-Op CRT Arcade ROM"),
    ("rocket", "10 · Guidance Computer Telemetry CRT"),
)

LEGACY_THEME_MAP: dict[str, str] = {
    "train": "mainframe",
    "slime": "c64",
}

ALL_VALID_SPLASH_SETTINGS: tuple[str, ...] = (
    "shuffle",
    "off",
    *(k for k, _ in SPLASH_THEMES),
    *LEGACY_THEME_MAP.keys(),
)

# Staggered hardware boot progress curve `(normalized_time, progress_pct)` with realistic
# drive spin-up, head-seek, and bus-sync plateaus so the loading bar steps organically
# instead of jumping straight to 100% or sliding linearly.
_BOOT_STAGGER_KEYFRAMES: tuple[tuple[float, float], ...] = (
    (0.00, 0.03),
    (0.10, 0.14),  # Quick ROM POST burst -> 14%
    (0.20, 0.16),  # Drive spin-up plateau (~0.32s)
    (0.33, 0.39),  # Fast sector-read burst -> 39%
    (0.43, 0.41),  # Head-seek plateau (~0.32s)
    (0.59, 0.68),  # Directory & transcript burst -> 68%
    (0.70, 0.70),  # Controller sync plateau (~0.35s)
    (0.86, 0.93),  # Final memory load burst -> 93%
    (0.93, 0.95),  # Pre-ready latch
    (0.97, 1.00),  # Crisp final step to 100% right before opening
    (1.00, 1.00),
)

_LOGO_8BIT = (
    "█▀▀▀█ █▀▀▀▀ █▀▀▀▀",
    "█▄▄▄█ █  ▀█ ▀▀▀▀█",
    "█   █ █▄▄▄█ ▄▄▄▄█",
)

_SOUNDS_DIR = Path(
    os.path.expanduser(os.environ.get("AGY_DATA_DIR", "~/.gemini/antigravity-cli"))
) / "ags_sounds"

# Authentic retro computer startup chimes & POST tones `(lead_hz, bass_hz, duration_sec, duty_cycle)`
_THEME_MELODIES: dict[str, tuple[tuple[float, float, float, float], ...]] = {
    "vt100": (
        (1200.0, 0.0, 0.025, 0.25),
        (0.0, 0.0, 0.075, 0.25),
        (783.99, 392.00, 0.36, 0.50),
    ),
    "mac128k": (
        (349.23, 174.61, 0.11, 0.50),
        (440.00, 220.00, 0.11, 0.50),
        (523.25, 261.63, 0.11, 0.50),
        (698.46, 349.23, 0.42, 0.50),
    ),
    "bios": (
        (880.00, 0.0, 0.11, 0.50),
        (0.0, 0.0, 0.06, 0.50),
        (880.00, 440.00, 0.26, 0.50),
    ),
    "c64": (
        (261.63, 130.81, 0.09, 0.25),
        (329.63, 164.81, 0.09, 0.25),
        (392.00, 196.00, 0.09, 0.25),
        (523.25, 261.63, 0.11, 0.25),
        (659.25, 329.63, 0.36, 0.50),
    ),
    "floppy": (
        (165.0, 82.5, 0.032, 0.25),
        (0.0, 0.0, 0.035, 0.25),
        (185.0, 92.5, 0.032, 0.25),
        (0.0, 0.0, 0.045, 0.25),
        (523.25, 261.63, 0.12, 0.50),
        (659.25, 329.63, 0.34, 0.50),
    ),
    "mainframe": (
        (587.33, 293.66, 0.12, 0.25),
        (0.0, 0.0, 0.04, 0.25),
        (659.25, 329.63, 0.12, 0.25),
        (880.00, 440.00, 0.38, 0.50),
    ),
    "cat": (
        (349.23, 174.61, 0.13, 0.50),
        (440.00, 220.00, 0.13, 0.50),
        (523.25, 261.63, 0.13, 0.50),
        (659.25, 329.63, 0.15, 0.50),
        (783.99, 349.23, 0.38, 0.50),
    ),
    "cassette": (
        (180.0, 90.0, 0.035, 0.25),
        (0.0, 0.0, 0.05, 0.25),
        (440.00, 220.00, 0.11, 0.25),
        (523.25, 261.63, 0.11, 0.25),
        (659.25, 329.63, 0.11, 0.25),
        (783.99, 392.00, 0.12, 0.25),
        (880.00, 440.00, 0.38, 0.50),
    ),
    "arcade": (
        (987.77, 0.0, 0.075, 0.25),
        (1318.51, 261.63, 0.16, 0.25),
        (0.0, 0.0, 0.04, 0.25),
        (523.25, 261.63, 0.09, 0.25),
        (659.25, 329.63, 0.09, 0.25),
        (783.99, 392.00, 0.09, 0.25),
        (1046.50, 523.25, 0.34, 0.50),
    ),
    "rocket": (
        (783.99, 0.0, 0.07, 0.125),
        (0.0, 0.0, 0.045, 0.125),
        (783.99, 0.0, 0.07, 0.125),
        (0.0, 0.0, 0.045, 0.125),
        (1046.50, 261.63, 0.13, 0.25),
        (1174.66, 293.66, 0.13, 0.25),
        (1567.98, 392.00, 0.40, 0.50),
    ),
}


def normalize_splash_theme(name: str) -> str:
    clean = (name or "").strip().lower()
    return LEGACY_THEME_MAP.get(clean, clean)


def compute_staggered_boot_progress(
    elapsed: float,
    min_duration: float,
    is_done: bool,
) -> tuple[float, str]:
    """Compute realistic staggered hardware boot progress (`0.0..1.0`) and stage status caption.

    Never jumps straight to 100% when background loading finishes early: follows discrete
    hardware burst-and-plateau keyframes across `min_duration`, capping at 94% only if
    `is_done` is still False past `0.88 * min_duration`.
    """
    dur = max(0.6, float(min_duration))
    u = max(0.0, min(1.0, float(elapsed) / dur))

    raw_p = _BOOT_STAGGER_KEYFRAMES[-1][1]
    for idx in range(len(_BOOT_STAGGER_KEYFRAMES) - 1):
        u0, p0 = _BOOT_STAGGER_KEYFRAMES[idx]
        u1, p1 = _BOOT_STAGGER_KEYFRAMES[idx + 1]
        if u <= u1:
            span = max(1e-6, u1 - u0)
            frac = (u - u0) / span
            raw_p = p0 + frac * (p1 - p0)
            break

    if not is_done:
        raw_p = min(0.94, raw_p)

    # Quantize into crisp discrete ~3% hardware steps so blocks click into place naturally
    stepped = round(raw_p * 32.0) / 32.0
    if is_done and u >= 0.965:
        stepped = 1.0
    elif not is_done:
        stepped = min(0.94, stepped)
    stepped = max(0.03, min(1.0, stepped))

    if stepped >= 1.0:
        caption = "System ready."
    elif stepped < 0.20:
        caption = "Initializing video & base memory..."
    elif stepped < 0.45:
        caption = "Reading workspace index..."
    elif stepped < 0.74:
        caption = "Loading session history..."
    else:
        caption = "Restoring active sessions..."
    return stepped, caption


def _ensure_chiptune_wav(theme: str) -> Path | None:
    """Synthesize a warm retro computer speaker / CRT startup `.wav` (<60KB, cached on disk)."""
    norm_theme = normalize_splash_theme(theme)
    notes = _THEME_MELODIES.get(norm_theme) or _THEME_MELODIES["vt100"]
    out_p = _SOUNDS_DIR / f"boot_{norm_theme}_v2.wav"
    if out_p.is_file() and out_p.stat().st_size > 1024:
        return out_p
    try:
        _SOUNDS_DIR.mkdir(parents=True, exist_ok=True)
        sr = 22050
        samples: list[float] = []
        ph_lead = 0.0
        ph_bass = 0.0
        lp_state = 0.0
        two_pi = 2.0 * math.pi
        for f_lead, f_bass, dur, duty in notes:
            n_samp = max(1, int(sr * dur))
            att_n = max(1, min(int(sr * 0.008), n_samp // 3))
            for i in range(n_samp):
                t_rel = i / float(n_samp)
                att = (i / float(att_n)) if i < att_n else 1.0
                env = att * math.exp(-2.6 * t_rel)
                val = 0.0
                if f_lead > 1.0:
                    vib = (1.0 + 0.0035 * math.sin(two_pi * 6.0 * (i / float(sr)))) if dur >= 0.30 else 1.0
                    ph_lead = (ph_lead + (f_lead * vib) / sr) % 1.0
                    pulse = 1.0 if ph_lead < duty else -1.0
                    val += 0.56 * pulse * env
                if f_bass > 1.0:
                    ph_bass = (ph_bass + f_bass / sr) % 1.0
                    tri = 4.0 * abs(ph_bass - 0.5) - 1.0
                    val += 0.42 * tri * min(1.0, att) * math.exp(-1.7 * t_rel)
                lp_state += 0.36 * (val - lp_state)
                samples.append(lp_state)

        delay_n = int(sr * 0.095)
        tail_total = len(samples) + int(sr * 0.16)
        pcm = bytearray()
        pack_h = struct.Struct("<h").pack
        for idx in range(tail_total):
            dry = samples[idx] if idx < len(samples) else 0.0
            echo = (samples[idx - delay_n] * 0.20) if (idx >= delay_n and (idx - delay_n) < len(samples)) else 0.0
            s_val = max(-0.95, min(0.95, (dry + echo) * 0.50))
            pcm.extend(pack_h(int(s_val * 32767.0)))

        tmp_p = out_p.with_suffix(f".{os.getpid()}.tmp")
        with wave.open(str(tmp_p), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(bytes(pcm))
        os.replace(tmp_p, out_p)
        return out_p
    except OSError:
        return None


def start_retro_boot_sound(theme: str) -> subprocess.Popen | None:
    """Play the retro computer startup chime asynchronously on macOS, Linux, or Windows."""
    wav_p = _ensure_chiptune_wav(theme)
    if wav_p is None:
        return None
    if IS_WINDOWS:
        try:
            import winsound

            winsound.PlaySound(str(wav_p), winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
        except Exception:
            pass
        return None
    if sys.platform == "darwin" and os.path.isfile("/usr/bin/afplay"):
        cmd = ["/usr/bin/afplay", "-v", "0.34", str(wav_p)]
    else:
        cmd = []
        for bin_name, args in (
            ("paplay", ["paplay", str(wav_p)]),
            ("pw-play", ["pw-play", "--volume", "0.34", str(wav_p)]),
            ("aplay", ["aplay", "-q", str(wav_p)]),
            ("ffplay", ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", "-volume", "34", str(wav_p)]),
        ):
            if shutil.which(bin_name):
                cmd = args
                break
        if not cmd:
            return None
    try:
        return subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        return None


def _stop_sound_proc(proc: subprocess.Popen | None) -> None:
    if IS_WINDOWS:
        try:
            import winsound

            winsound.PlaySound(None, winsound.SND_PURGE)
        except Exception:
            pass
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
    except OSError:
        pass


def _draw_ags_retro_banner(
    canvas: Canvas,
    top_y: int,
    model_title: str,
    spec_line: str,
    accent_fg: str = FG_EMERALD,
    primary_fg: str = FG_GOLD,
) -> None:
    """Draw the 3-row retro `AGS` block badge next to the vintage computer nameplate."""
    logo_w = len(_LOGO_8BIT[0])  # 17 cols
    gap_w = 3
    right_w = max(str_width(model_title), str_width(spec_line), 26)
    rule_str = "─" * min(right_w, max(18, canvas.width - logo_w - gap_w - 6))
    total_w = logo_w + gap_w + max(str_width(model_title), len(rule_str), str_width(spec_line))
    sx = max(2, (canvas.width - total_w) // 2)
    rx = sx + logo_w + gap_w

    row_colors = (primary_fg, accent_fg, accent_fg)
    for ri, l_row in enumerate(_LOGO_8BIT):
        ry = top_y + ri
        if 0 <= ry < canvas.height:
            canvas.put_text(sx, ry, l_row, fg=row_colors[ri], bold=True)

    if 0 <= top_y < canvas.height:
        canvas.put_text(rx, top_y, model_title, max_w=max(1, canvas.width - rx - 1), fg=primary_fg, bold=True)
    if 0 <= top_y + 1 < canvas.height:
        canvas.put_text(rx, top_y + 1, rule_str, max_w=max(1, canvas.width - rx - 1), fg=BORDER_DIM)
    if 0 <= top_y + 2 < canvas.height:
        canvas.put_text(rx, top_y + 2, spec_line, max_w=max(1, canvas.width - rx - 1), fg=accent_fg, bold=True)


def _center_put(
    canvas: Canvas,
    y: int,
    text: str,
    fg: str = FG_TEXT,
    bg: str | None = None,
    bold: bool = False,
    x_offset: int = 0,
) -> int:
    if not (0 <= y < canvas.height):
        return 0
    tw = str_width(text)
    x = max(0, (canvas.width - tw) // 2 + x_offset)
    return canvas.put_text(x, y, text, max_w=max(1, canvas.width - x), fg=fg, bg=bg, bold=bold)


def _draw_retro_progress_bar(
    canvas: Canvas,
    y: int,
    pct: float,
    bar_w: int = 30,
    fill_fg: str = FG_EMERALD,
    frame: int = 0,
    pac_mode: bool = False,
) -> None:
    if not (0 <= y < canvas.height):
        return
    p = max(0.0, min(1.0, pct))
    filled = int(round(p * bar_w))
    if pac_mode:
        pac_ch = "C" if (frame % 2 == 0) else "O"
        cells: list[tuple[str, str]] = []
        for i in range(bar_w):
            if i < filled - 1 or filled >= bar_w:
                cells.append(("█", fill_fg))
            elif i == max(0, filled - 1):
                cells.append((pac_ch, FG_GOLD))
            else:
                dot = "·" if (i % 2 == 0) else " "
                cells.append((dot, FG_SUB))
        total_w = bar_w + 8
        sx = max(1, (canvas.width - total_w) // 2)
        canvas.put_char(sx, y, "[", fg=FG_MUTED, bold=True)
        for idx, (ch, col) in enumerate(cells):
            canvas.put_char(sx + 1 + idx, y, ch, fg=col, bold=True)
        canvas.put_char(sx + 1 + bar_w, y, "]", fg=FG_MUTED, bold=True)
        canvas.put_text(sx + 3 + bar_w, y, f"{int(p * 100):3d}%", fg=FG_GOLD, bold=True)
        return

    bar_str = ("█" * filled) + ("░" * max(0, bar_w - filled))
    full_txt = f"[{bar_str}] {int(p * 100):3d}%"
    sx = max(1, (canvas.width - len(full_txt)) // 2)
    canvas.put_char(sx, y, "[", fg=FG_MUTED, bold=True)
    canvas.put_text(sx + 1, y, "█" * filled, fg=fill_fg, bold=True)
    canvas.put_text(sx + 1 + filled, y, "░" * max(0, bar_w - filled), fg=BORDER_DIM)
    canvas.put_char(sx + 1 + bar_w, y, "]", fg=FG_MUTED, bold=True)
    canvas.put_text(sx + 3 + bar_w, y, f"{int(p * 100):3d}%", fg=FG_BOLD, bold=True)


def render_splash_draft(
    canvas: Canvas,
    theme: str,
    frame: int,
    pct: float,
    status_line: str = "Restoring active sessions...",
    gallery_footer: str = "",
) -> None:
    """Render one frame of a retro computer / CRT boot animation centered on `canvas`."""
    norm_theme = normalize_splash_theme(theme)
    w, h = canvas.width, canvas.height
    cy = max(4, h // 2 - 8)
    blink_on = (frame // 4) % 2 == 0
    p_clamped = max(0.0, min(1.0, pct))

    if norm_theme == "vt100":
        # 1. DEC VT100 Phosphor Video Terminal (1978) — green P1 phosphor CRT bezel + tilt stand + keyboard
        _draw_ags_retro_banner(
            canvas,
            cy - 3,
            "D I G I T A L   V T 1 0 0   T E R M I N A L",
            "9600 BAUD  ·  P1 GREEN PHOSPHOR  ·  ONLINE",
            accent_fg=FG_EMERALD,
            primary_fg=FG_EMERALD,
        )
        cur_blk = "█" if blink_on else " "
        baud_led = "●" if (frame % 3 != 0) else "○"
        l1 = " VT100 ROM V2.4   SELF-TEST ... OK  "
        l2 = " SERIAL LINE .... 9600 8N1 · ONLINE "
        l3 = (
            " AGENTS ...... agy claude codex pi  "
            if p_clamped >= 0.35
            else " AGENTS ......... PROBING BUS       "
        )
        cmd_str = "ags"[: max(1, min(3, int(p_clamped * 4.2)))] if p_clamped >= 0.18 else ""
        l4 = f" $ {cmd_str}{cur_blk}".ljust(36)
        bezel = [
            ("┏━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┓", FG_SUB),
            ("┃ ┌────────────────────────────────────┐ ┃", FG_MUTED),
            (f"┃ │{l1}│ ┃", FG_EMERALD),
            (f"┃ │{l2}│ ┃", FG_EMERALD),
            (f"┃ │{l3}│ ┃", FG_EMERALD),
            (f"┃ │{l4}│ ┃", FG_BOLD),
            ("┃ └────────────────────────────────────┘ ┃", FG_MUTED),
            (f"┃   DEC VT100            ONLINE {baud_led}  PWR ● ┃", FG_GOLD),
            ("┗━━━━━━━━━━━━━━━┳━━━━━━━━┳━━━━━━━━━━━━━━━┛", FG_SUB),
            ("          ┏━━━━━┻━━━━━━━━┻━━━━━┓          ", FG_MUTED),
            ("        ┏━┻━━━━━━━━━━━━━━━━━━━━┻━┓        ", FG_SUB),
            ("        ┗━━━━━━━━━━━━━━━━━━━━━━━━┛        ", FG_MUTED),
        ]
        for idx, (row_s, col_s) in enumerate(bezel):
            _center_put(canvas, cy + 1 + idx, row_s, fg=col_s, bold=(col_s in (FG_EMERALD, FG_BOLD, FG_GOLD)))
        _draw_retro_progress_bar(canvas, cy + 14, p_clamped, bar_w=30, fill_fg=FG_EMERALD)
        _center_put(canvas, cy + 15, status_line, fg=FG_SUB)

    elif norm_theme == "mac128k":
        # 2. Classic Compact 128K All-in-One Desktop (1984) — tall beige chassis, smiling CRT, 3.5" floppy slot
        _draw_ags_retro_banner(
            canvas,
            cy - 3,
            "C L A S S I C   1 2 8 K   W O R K S T A T I O N",
            "SYSTEM 1.0  ·  400K DISKETTE  ·  DESKTOP",
            accent_fg=FG_CYAN,
            primary_fg=FG_BOLD,
        )
        wink = (frame % 18) in (16, 17)
        eyes = "-  -" if wink else "▪  ▪"
        drive_led = "●" if (frame % 2 == 0 and p_clamped < 0.99) else "○"
        chassis = [
            ("    ┏━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┓    ", FG_BOLD),
            ("    ┃  ┌────────────────────────┐  ┃    ", FG_SUB),
            ("    ┃  │       ┌────────┐       │  ┃    ", FG_CYAN),
            (f"    ┃  │       │  {eyes}  │       │  ┃    ", FG_CYAN),
            ("    ┃  │       │   └┘   │       │  ┃    ", FG_CYAN),
            ("    ┃  │       └────────┘       │  ┃    ", FG_CYAN),
            ("    ┃  │     Welcome to AGS     │  ┃    ", FG_BOLD),
            ("    ┃  └────────────────────────┘  ┃    ", FG_SUB),
            ("    ┃                              ┃    ", FG_BOLD),
            (f"    ┃   [::]         [━━━━━━━━] {drive_led}  ┃    ", FG_GOLD),
            ("    ┗━━┳━━━━━━━━━━━━━━━━━━━━━━━━┳━━┛    ", FG_BOLD),
            ("       ┗━━━━━━━━━━━━━━━━━━━━━━━━┛       ", FG_MUTED),
        ]
        for idx, (row_s, col_s) in enumerate(chassis):
            _center_put(canvas, cy + 1 + idx, row_s, fg=col_s, bold=True)
        _draw_retro_progress_bar(canvas, cy + 14, p_clamped, bar_w=28, fill_fg=FG_CYAN)
        _center_put(canvas, cy + 15, status_line, fg=FG_SUB)

    elif norm_theme == "bios":
        # 3. IBM PC / AT 640K ROM BIOS POST (1984) — staggered RAM count-up + hardware POST checklist
        _draw_ags_retro_banner(
            canvas,
            cy - 3,
            "R O M   B I O S   P O S T   V 3 . 1 0",
            "640K BASE MEMORY  ·  COLOR CRT ADAPTER",
            accent_fg=FG_GOLD,
            primary_fg=FG_GOLD,
        )
        ram_kb = min(640, max(64, int(round(min(1.0, p_clamped / 0.72) * 640 / 32.0)) * 32))
        ram_ok = "OK" if ram_kb >= 640 else "  "
        c_und = "_" if blink_on else " "
        step2 = "OK" if p_clamped >= 0.35 else ".."
        step3 = "OK" if p_clamped >= 0.68 else ".."
        post_lines = [
            ("╔════════════════════════════════════════════╗", FG_MUTED),
            ("║  AGS PERSONAL COMPUTER ROM BIOS (C) 1984   ║", FG_GOLD),
            ("╟────────────────────────────────────────────╢", FG_MUTED),
            (f"║  BASE MEMORY TEST : {ram_kb:05d}K {ram_ok}              ║", FG_BOLD),
            (f"║  CRT VIDEO        : 24-BIT COLOR      {step2}   ║", FG_TEXT),
            (f"║  KEYBOARD         : 101-KEY ENHANCED  {step2}   ║", FG_TEXT),
            (f"║  AGENT BUS        : AGY CLAUDE CODEX PI {step3} ║", FG_CYAN),
            ("║                                            ║", FG_MUTED),
            (f"║  BOOTING SYSTEM DISK A: ... {c_und}              ║", FG_EMERALD),
            ("╚════════════════════════════════════════════╝", FG_MUTED),
        ]
        for idx, (row_s, col_s) in enumerate(post_lines):
            _center_put(canvas, cy + 2 + idx, row_s, fg=col_s, bold=(col_s in (FG_GOLD, FG_BOLD, FG_EMERALD)))
        _draw_retro_progress_bar(canvas, cy + 14, p_clamped, bar_w=30, fill_fg=FG_GOLD)
        _center_put(canvas, cy + 15, status_line, fg=FG_SUB)

    elif norm_theme == "c64":
        # 4. Commodore 64 Home Computer BASIC V2 (1982) — classic cyan/blue border + BASIC LOAD "*",8,1
        _draw_ags_retro_banner(
            canvas,
            cy - 3,
            "6 4 K   H O M E   C O M P U T E R   S Y S T E M",
            "BASIC V2  ·  38911 BYTES FREE  ·  CHANNEL 8",
            accent_fg=FG_IDLE,
            primary_fg=FG_CYAN,
        )
        cur_c64 = "█" if blink_on else " "
        l_search = " SEARCHING FOR SESSIONS               " if p_clamped >= 0.20 else "                                      "
        l_load = " LOADING                              " if p_clamped >= 0.45 else "                                      "
        if p_clamped >= 0.85:
            l_run = f" READY. RUN{cur_c64}".ljust(38)
        else:
            l_run = f" {cur_c64}".ljust(38)
        c64_rows = [
            ("████████████████████████████████████████████", FG_IDLE),
            ("███      ****  AGS 64 BASIC V2  ****     ███", FG_CYAN),
            ("███   64K RAM SYSTEM  38911 BYTES FREE   ███", FG_CYAN),
            ("███                                      ███", FG_IDLE),
            ("███ READY.                               ███", FG_BOLD),
            ("███ LOAD \"SESSIONS\",8,1                  ███", FG_BOLD),
            (f"███{l_search}███", FG_CYAN),
            (f"███{l_load}███", FG_CYAN),
            (f"███{l_run}███", FG_BOLD),
            ("████████████████████████████████████████████", FG_IDLE),
        ]
        for idx, (row_s, col_s) in enumerate(c64_rows):
            _center_put(canvas, cy + 2 + idx, row_s, fg=col_s, bold=True)
        _draw_retro_progress_bar(canvas, cy + 14, p_clamped, bar_w=30, fill_fg=FG_IDLE)
        _center_put(canvas, cy + 15, status_line, fg=FG_SUB)

    elif norm_theme == "floppy":
        # 5. 5.25" Floppy Disk Drive Track Loader (1981) — spinning spindle hub + track/sector counter + busy LED
        _draw_ags_retro_banner(
            canvas,
            cy - 3,
            "D I S K   I I   5 . 2 5 \"   F L O P P Y   D R I V E",
            "DRIVE A:  ·  DOUBLE DENSITY  ·  35 TRACKS",
            accent_fg=FG_CORAL,
            primary_fg=FG_GOLD,
        )
        hub = ("|", "/", "─", "\\")[frame % 4]
        busy_led = "●" if (frame % 2 == 0 and p_clamped < 0.99) else "○"
        trk = min(34, int(p_clamped * 35))
        sec = (frame * 3) % 16 if p_clamped < 0.99 else 15
        disk_rows = [
            ("   ┏━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┓   ", FG_SUB),
            ("   ┃  ┌──────────────────────┐   AGS    ┃   ", FG_GOLD),
            ("   ┃  │ SYSTEM DISK #1  v1.1 │  [5.25\"] ┃   ", FG_BOLD),
            ("   ┃  └──────────────────────┘         ─┨   ", FG_GOLD),
            ("   ┃              .──────.              ┃   ", FG_MUTED),
            (f"   ┃             (   {hub}    )             ┃   ", FG_CYAN),
            ("   ┃              '──────'              ┃   ", FG_MUTED),
            ("   ┃                ┌──┐                ┃   ", FG_SUB),
            ("   ┃                │██│                ┃   ", FG_SUB),
            (f"   ┃  IN USE {busy_led}      └──┘    TRK:{trk:02d} S:{sec:02d} ┃   ", FG_CORAL),
            ("   ┗━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┛   ", FG_SUB),
        ]
        for idx, (row_s, col_s) in enumerate(disk_rows):
            _center_put(canvas, cy + 1 + idx, row_s, fg=col_s, bold=(col_s in (FG_GOLD, FG_BOLD, FG_CYAN, FG_CORAL)))
        _draw_retro_progress_bar(canvas, cy + 14, p_clamped, bar_w=28, fill_fg=FG_CORAL)
        _center_put(canvas, cy + 15, status_line, fg=FG_SUB)

    elif norm_theme == "cat":
        # 7. Cozy Pixel Cat curled on top of a warm Late-Night CRT Computer Monitor + coffee mug
        blink = (frame % 16) in (14, 15)
        look_r = (frame // 8) % 2 == 1
        eyes = "-.-" if blink else ("o.o" if look_r else "^.^")
        tail = ("~", "s", "~", "s")[(frame // 3) % 4]
        steam1 = "(  " if (frame // 3) % 2 == 0 else " ) "
        steam2 = " ) " if (frame // 3) % 2 == 0 else "(  "
        zzz = ("z  ", "zZ ", "zZz", " Zz")[(frame // 4) % 4]
        cur_c = "█" if blink_on else " "

        _draw_ags_retro_banner(
            canvas,
            cy - 3,
            "D E S K T O P   C R T   W O R K S T A T I O N",
            "WARM PHOSPHOR  ·  LATE NIGHT MONITOR",
            accent_fg=FG_EMERALD,
            primary_fg=FG_GOLD,
        )
        na = min(10, max(1, int(round(p_clamped * 10))))
        nb = min(10, max(1, int(round(max(0.0, p_clamped - 0.12) * 11.4))))
        scan_a = ("█" * na) + ("░" * (10 - na))
        scan_b = ("█" * nb) + ("░" * (10 - nb))
        crt_cat = [
            (f"             {zzz}                      {steam1}  ", FG_GOLD),
            (f"      /\\_/\\                           {steam2}  ", FG_CORAL),
            (f"     ( {eyes} )__{tail}                     .─────.", FG_CORAL),
            ("   ┏━━∪━━━∪━━━━━━━━━━━━━━━┓         │███│]│", FG_CYAN),
            (f"   ┃ ● agy     {scan_a} ┃         │███│─╯", FG_AGY),
            (f"   ┃ ● claude  {scan_b} ┃         ╰───╯  ", FG_CLAUDE),
            (f"   ┃ $ ags{cur_c}               ┃                ", FG_EMERALD),
            ("   ┗━━━━━━━━┳━━━━┳━━━━━━━━┛                ", FG_CYAN),
            ("         ━━━┻━━━━┻━━━                      ", FG_MUTED),
        ]
        for idx, (row_s, col_s) in enumerate(crt_cat):
            _center_put(canvas, cy + 2 + idx, row_s, fg=col_s, bold=(col_s != FG_MUTED))
        _draw_retro_progress_bar(canvas, cy + 14, p_clamped, bar_w=28, fill_fg=FG_EMERALD)
        _center_put(canvas, cy + 15, status_line, fg=FG_SUB)

    elif norm_theme == "cassette":
        # 8. C2N Datasette Computer Tape Unit (1982) — spinning cassette hubs + live counter & signal VU
        spoke = ("/", "─", "\\", "|")[frame % 4]
        eq_heights = (
            1 + ((frame * 3 + 1) % 3),
            1 + ((frame * 2 + 2) % 3),
            1 + ((frame + 1) % 3),
            1 + ((frame * 3 + 2) % 3),
        )
        tape_cnt = min(142, int(round(p_clamped * 142)))
        _draw_ags_retro_banner(
            canvas,
            cy - 3,
            "C 2 N   D A T A S E T T E   T A P E   U N I T",
            "300 BAUD AUDIO DATA  ·  PROGRAM LOADER",
            accent_fg=FG_CYAN,
            primary_fg=FG_CORAL,
        )
        eq_str = "  ".join("█" * h_v + "░" * (3 - h_v) for h_v in eq_heights)
        tape_rows = [
            ("┏━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┓", FG_CORAL),
            (f"┃  PROGRAM TAPE : SIDE A     COUNTER [{tape_cnt:03d}] ┃", FG_BOLD),
            ("┃  ┌────────────────────────────────────┐  ┃", FG_CYAN),
            (f"┃  │   ( {spoke} )   ██████████████   ( {spoke} )   │  ┃", FG_GOLD),
            ("┃  └────────────────────────────────────┘  ┃", FG_CYAN),
            (f"┃         SIGNAL :: {eq_str}     ┃", FG_EMERALD),
            ("┗━━━━━╱━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━╲━━━━━┛", FG_CORAL),
        ]
        for idx, (row_s, col_s) in enumerate(tape_rows):
            _center_put(canvas, cy + 3 + idx, row_s, fg=col_s, bold=True)
        _draw_retro_progress_bar(canvas, cy + 14, p_clamped, bar_w=28, fill_fg=FG_CORAL)
        _center_put(canvas, cy + 15, status_line, fg=FG_SUB)

    elif norm_theme == "arcade":
        # 9. 1981 Coin-Op CRT Arcade Cabinet ROM — bouncing pixel invader + chomping progress dots
        pose = (frame // 3) % 2
        bob = -1 if ((frame // 6) % 2 == 1 and cy > 4) else 0
        by = cy + bob
        _draw_ags_retro_banner(
            canvas,
            cy - 3,
            "1 9 8 1   C R T   A R C A D E   S Y S T E M",
            "RASTER MONITOR  ·  ROM CHECK OK  ·  CREDIT 01",
            accent_fg=FG_CYAN,
            primary_fg=FG_GOLD,
        )
        if pose == 0:
            sprite = [
                ("      ▀▄   ▄▀      ", FG_GOLD),
                ("     ▄█▀███▀█▄     ", FG_CYAN),
                ("    █▀███▀███▀█    ", FG_CYAN),
                ("    █ █●█ █●█ █    ", FG_BOLD),
                ("    ▀█████████▀    ", FG_CORAL),
                ("     ▄▀ ▀▀▀ ▀▄     ", FG_CORAL),
                ("    ▀         ▀    ", FG_GOLD),
            ]
        else:
            sprite = [
                ("     ▄▀     ▀▄     ", FG_GOLD),
                ("    █ ▄█▀███▀█▄ █  "[:19], FG_CYAN),
                ("    █▄███▀███▄█    ", FG_CYAN),
                ("      █●█ █●█      ", FG_BOLD),
                ("     ▄███████▄     ", FG_CORAL),
                ("    ▄▀ ▄▀ ▀▄ ▀▄    ", FG_CORAL),
                ("      ▀     ▀      ", FG_GOLD),
            ]
        for idx, (row_s, col_s) in enumerate(sprite):
            _center_put(canvas, by + 3 + idx, row_s, fg=col_s, bold=True)
        _center_put(
            canvas,
            cy + 11,
            "1UP  004800     HI-SCORE  099400",
            fg=FG_CYAN if (frame // 4) % 2 == 0 else FG_EMERALD,
            bold=True,
        )
        _draw_retro_progress_bar(canvas, cy + 14, p_clamped, bar_w=28, fill_fg=FG_CORAL, frame=frame, pac_mode=True)
        _center_put(canvas, cy + 15, status_line, fg=FG_SUB)

    elif norm_theme == "rocket":
        # 10. Guidance Computer Telemetry CRT — pixel rocket + range telemetry link
        lift = min(2, int(p_clamped * 3))
        ry = cy + 3 - lift
        flame_seq = (
            ("       ▼███▼       ", "        ▀▼▀        "),
            ("      ▼▼███▼▼      ", "       · ▼ ·       "),
            ("       ▀███▀       ", "      ·  ▼  ·      "),
        )
        fl1, fl2 = flame_seq[frame % len(flame_seq)]
        _draw_ags_retro_banner(
            canvas,
            cy - 3,
            "G U I D A N C E   C O M P U T E R   C R T",
            "TELEMETRY LOCK  ·  DOWNLINK 9600 BAUD",
            accent_fg=FG_CYAN,
            primary_fg=FG_GOLD,
        )
        rocket_rows = [
            ("        ▄█▄        ", FG_CORAL),
            ("       ▄███▄       ", FG_BOLD),
            ("      ██▀●▀██      ", FG_CYAN),
            ("      ███████      ", FG_BOLD),
            ("     ▄███▄███▄     ", FG_CORAL),
            ("    ██▀ ███ ▀██    ", FG_CORAL),
            ("    ▀   ▀▀▀   ▀    ", FG_MUTED),
        ]
        for idx, (rr, rcol) in enumerate(rocket_rows):
            _center_put(canvas, ry + idx, rr, fg=rcol, bold=True)
        _center_put(canvas, ry + 7, fl1, fg=FG_GOLD, bold=True)
        _center_put(canvas, ry + 8, fl2, fg=FG_CORAL, bold=True)
        _center_put(canvas, cy + 12, "═══╦═══════════════╦═══   TELEMETRY ONLINE", fg=FG_EMERALD, bold=True)
        _draw_retro_progress_bar(canvas, cy + 14, p_clamped, bar_w=28, fill_fg=FG_CYAN)
        _center_put(canvas, cy + 15, status_line, fg=FG_SUB)

    else:
        # 6. PDP-11 / IBM Dual Magnetic Tape Mainframe & Front-Panel Blinkenlights (1975)
        _draw_ags_retro_banner(
            canvas,
            cy - 3,
            "P D P - 1 1   M A G T A P E   M A I N F R A M E",
            "DUAL 9-TRACK REELS  ·  CONSOLE REGISTER",
            accent_fg=FG_CYAN,
            primary_fg=FG_GOLD,
        )
        sp_l = ("|", "/", "─", "\\")[frame % 4]
        sp_r = ("─", "\\", "|", "/")[frame % 4]
        addr_bits = " ".join(
            "●" if ((frame * 5 + i * 3) % 7 < 4) else "○" for i in range(10)
        )
        data_bits = " ".join(
            "●" if ((frame * 3 + i * 5 + 2) % 7 < 3) else "○" for i in range(10)
        )
        cabinet = [
            ("  ┏━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┓  ", FG_SUB),
            ("  ┃   UNIT 0 : AGS        UNIT 1 : LOG   ┃  ", FG_MUTED),
            ("  ┃    .────────.          .────────.    ┃  ", FG_CYAN),
            (f"  ┃   (  ( {sp_l}  )  )        (  ( {sp_r}  )  )   ┃  ", FG_BOLD),
            ("  ┃    '────────'          '────────'    ┃  ", FG_CYAN),
            ("  ┃         ╲                  ╱         ┃  ", FG_MUTED),
            ("  ┃          ╲═══[ HEADS ]════╱          ┃  ", FG_GOLD),
            ("  ┠──────────────────────────────────────┨  ", FG_SUB),
            (f"  ┃  ADDR  {addr_bits}           ┃  ", FG_CORAL),
            (f"  ┃  DATA  {data_bits}           ┃  ", FG_EMERALD),
            ("  ┗━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┛  ", FG_SUB),
        ]
        for idx, (row_s, col_s) in enumerate(cabinet):
            _center_put(canvas, cy + 1 + idx, row_s, fg=col_s, bold=(col_s in (FG_BOLD, FG_GOLD, FG_CORAL, FG_EMERALD)))
        _draw_retro_progress_bar(canvas, cy + 14, p_clamped, bar_w=30, fill_fg=FG_CYAN)
        _center_put(canvas, cy + 15, status_line, fg=FG_SUB)

    if gallery_footer:
        _center_put(canvas, min(h - 2, cy + 17), gallery_footer, fg=FG_GOLD, bg=BG_PILL_BUSY, bold=True)


def pick_startup_splash_theme(configured_theme: str, last_shown: str = "") -> str:
    """Resolve `shuffle` to a non-repeating random retro computer boot screen across startups."""
    norm_cfg = normalize_splash_theme(configured_theme)
    norm_last = normalize_splash_theme(last_shown)
    all_keys = [k for k, _ in SPLASH_THEMES]
    if norm_cfg == "off":
        return "off"
    if norm_cfg in all_keys:
        return norm_cfg
    pool = [k for k in all_keys if k != norm_last] or all_keys
    return random.choice(pool)


def run_boot_splash_while_loading(
    theme: str,
    loader_fn: Callable[[], object],
    min_duration: float = 3.2,
    last_shown: str = "",
    on_picked: Callable[[str], None] | None = None,
    play_sound: bool = True,
) -> object:
    """Play the selected (or shuffled) retro computer startup screen + chime while `loader_fn()` runs.

    Progress steps smoothly through realistic hardware burst-and-plateau stages across `min_duration`
    instead of jumping straight to 100% when `loader_fn()` finishes early. Pressing any key skips immediately.
    """
    active_theme = pick_startup_splash_theme(theme, last_shown=last_shown)
    if active_theme == "off" or not sys.stdout.isatty() or not sys.stdin.isatty():
        return loader_fn()
    if on_picked is not None:
        on_picked(active_theme)

    result_box: list[object] = []
    err_box: list[BaseException] = []
    done_ev = threading.Event()

    def _worker() -> None:
        try:
            result_box.append(loader_fn())
        except BaseException as exc:  # noqa: BLE001
            err_box.append(exc)
        finally:
            done_ev.set()

    t = threading.Thread(target=_worker, daemon=True)
    t.start()

    sound_proc = start_retro_boot_sound(active_theme) if play_sound else None
    sfx_tag = " · ♪ AUDIO" if play_sound else ""

    stdin_fd = sys.stdin.fileno()
    stdout_fd = sys.stdout.fileno()
    orig_termios = None
    win_bridge: WinConsoleVTBridge | None = None
    sel_fd: Any = stdin_fd
    if IS_WINDOWS or termios is None or tty is None:
        win_bridge = WinConsoleVTBridge()
        sel_fd = win_bridge.enter()
    else:
        try:
            orig_termios = termios.tcgetattr(stdin_fd)
            tty.setcbreak(stdin_fd)
        except termios.error:
            pass

    prev_grid = None
    t0 = time.monotonic()
    frame = 0
    skipped = False
    try:
        write_stdout_bytes(stdout_fd, (ALT_SCREEN_ON + CURSOR_HIDE).encode("utf-8"))
        while True:
            elapsed = time.monotonic() - t0
            is_done = done_ev.is_set()
            if is_done and (skipped or elapsed >= min_duration):
                break
            pct, status_msg = compute_staggered_boot_progress(
                elapsed=elapsed,
                min_duration=min_duration,
                is_done=is_done,
            )
            sz = shutil.get_terminal_size((120, 36))
            canv = Canvas(sz.columns, sz.lines, bg=BG_CANVAS)
            render_splash_draft(
                canv,
                theme=active_theme,
                frame=frame,
                pct=pct,
                status_line=status_msg,
                gallery_footer=f" press any key to skip{sfx_tag} ",
            )
            ansi_b, prev_grid = canv.render_ansi_diff_cells(prev_grid, full=(frame == 0))
            write_stdout_bytes(stdout_fd, ansi_b)
            frame += 1

            try:
                rdy, _, _ = select.select([sel_fd], [], [], 0.055)
                if rdy:
                    _ = read_selectable(sel_fd, 64)
                    skipped = True
            except OSError:
                time.sleep(0.055)
    finally:
        if skipped:
            _stop_sound_proc(sound_proc)
        try:
            write_stdout_bytes(stdout_fd, (CURSOR_SHOW + ALT_SCREEN_OFF).encode("utf-8"))
        except OSError:
            pass
        if win_bridge is not None:
            win_bridge.leave()
        elif orig_termios is not None and termios is not None:
            try:
                termios.tcsetattr(stdin_fd, termios.TCSADRAIN, orig_termios)
            except termios.error:
                pass

    done_ev.wait()
    if err_box:
        raise err_box[0]
    return result_box[0]


def run_splash_gallery(initial_choice: str = "") -> int:
    """Interactive gallery to preview & pick from all 10 retro computer & CRT startup screens."""
    from .data import AgsState

    state = AgsState.load()
    theme_keys = [k for k, _ in SPLASH_THEMES]
    idx = 0
    norm_init = normalize_splash_theme(initial_choice)
    norm_saved = normalize_splash_theme(state.splash_theme)
    norm_last = normalize_splash_theme(state.last_splash_shown)
    if norm_init in theme_keys:
        idx = theme_keys.index(norm_init)
    elif initial_choice.isdigit() and 1 <= int(initial_choice) <= len(SPLASH_THEMES):
        idx = int(initial_choice) - 1
    elif norm_saved in theme_keys:
        idx = theme_keys.index(norm_saved)
    elif norm_last in theme_keys:
        idx = theme_keys.index(norm_last)

    if not sys.stdout.isatty() or not sys.stdin.isatty():
        for d_i, (t_key, t_title) in enumerate(SPLASH_THEMES, start=1):
            canv = Canvas(92, 24, bg=BG_CANVAS)
            render_splash_draft(canv, theme=t_key, frame=2, pct=0.72, status_line=t_title)
            print(f"=== {t_title} (`ags splash --set {d_i}`) ===")
            for row in canv.grid:
                ln = "".join(c[0] for c in row).rstrip()
                if ln.strip():
                    print(ln)
            print()
        return 0

    stdin_fd = sys.stdin.fileno()
    stdout_fd = sys.stdout.fileno()
    orig_termios = None
    win_bridge_g: WinConsoleVTBridge | None = None
    sel_fd_g: Any = stdin_fd
    if IS_WINDOWS or termios is None or tty is None:
        win_bridge_g = WinConsoleVTBridge()
        sel_fd_g = win_bridge_g.enter()
    else:
        orig_termios = termios.tcgetattr(stdin_fd)
    prev_grid = None
    frame = 0
    t0 = time.monotonic()
    cur_sfx: subprocess.Popen | None = (
        start_retro_boot_sound(SPLASH_THEMES[idx][0]) if state.splash_sound else None
    )
    try:
        if win_bridge_g is None and tty is not None:
            tty.setraw(stdin_fd)
        write_stdout_bytes(stdout_fd, (ALT_SCREEN_ON + CURSOR_HIDE).encode("utf-8"))
        while True:
            t_key, t_label = SPLASH_THEMES[idx]
            cyc_el = (time.monotonic() - t0) % 3.4
            pct, stage_msg = compute_staggered_boot_progress(
                elapsed=cyc_el,
                min_duration=3.2,
                is_done=True,
            )
            sz = shutil.get_terminal_size((120, 36))
            canv = Canvas(sz.columns, sz.lines, bg=BG_CANVAS)
            if state.splash_theme == "shuffle":
                active_tag = " [SHUFFLE]"
            elif normalize_splash_theme(state.splash_theme) == t_key:
                active_tag = " [PINNED]"
            else:
                active_tag = ""
            sfx_lbl = "♪ ON" if state.splash_sound else "♪ OFF"
            footer = (
                f" [{idx + 1}/{len(SPLASH_THEMES)}] {t_label}{active_tag}  ·  "
                f"←→ / Space Switch  ·  M: Audio ({sfx_lbl})  ·  S: Shuffle  ·  Enter: Pin  ·  0: Off  ·  q: Exit "
            )
            render_splash_draft(
                canv,
                theme=t_key,
                frame=frame,
                pct=pct,
                status_line=stage_msg,
                gallery_footer=footer,
            )
            ansi_b, prev_grid = canv.render_ansi_diff_cells(prev_grid, full=(frame == 0))
            write_stdout_bytes(stdout_fd, ansi_b)
            frame += 1

            rdy, _, _ = select.select([sel_fd_g], [], [], 0.065)
            if not rdy:
                continue
            raw = read_selectable(sel_fd_g, 32)
            if not raw:
                break
            if raw in (b"q", b"Q", b"\x03", b"\x1b"):
                break
            if raw in (b"1", b"2", b"3", b"4", b"5", b"6", b"7", b"8", b"9"):
                cand_i = int(raw.decode("ascii")) - 1
                if 0 <= cand_i < len(SPLASH_THEMES):
                    idx = cand_i
                    t0 = time.monotonic()
                    prev_grid = None
                    _stop_sound_proc(cur_sfx)
                    cur_sfx = start_retro_boot_sound(SPLASH_THEMES[idx][0]) if state.splash_sound else None
            elif raw in (b"\x1b[C", b"l", b"n", b" "):
                idx = (idx + 1) % len(SPLASH_THEMES)
                t0 = time.monotonic()
                prev_grid = None
                _stop_sound_proc(cur_sfx)
                cur_sfx = start_retro_boot_sound(SPLASH_THEMES[idx][0]) if state.splash_sound else None
            elif raw in (b"\x1b[D", b"h", b"p"):
                idx = (idx - 1) % len(SPLASH_THEMES)
                t0 = time.monotonic()
                prev_grid = None
                _stop_sound_proc(cur_sfx)
                cur_sfx = start_retro_boot_sound(SPLASH_THEMES[idx][0]) if state.splash_sound else None
            elif raw in (b"m", b"M"):
                state.splash_sound = not state.splash_sound
                state.save()
                _stop_sound_proc(cur_sfx)
                cur_sfx = start_retro_boot_sound(SPLASH_THEMES[idx][0]) if state.splash_sound else None
            elif raw in (b"s", b"S"):
                state.splash_theme = "shuffle"
                state.save()
                break
            elif raw == b"0":
                state.splash_theme = "off"
                state.save()
                break
            elif raw in (b"\r", b"\n"):
                state.splash_theme = SPLASH_THEMES[idx][0]
                state.save()
                break
    finally:
        _stop_sound_proc(cur_sfx)
        write_stdout_bytes(stdout_fd, (CURSOR_SHOW + ALT_SCREEN_OFF).encode("utf-8"))
        if win_bridge_g is not None:
            win_bridge_g.leave()
        elif orig_termios is not None and termios is not None:
            termios.tcsetattr(stdin_fd, termios.TCSADRAIN, orig_termios)

    chosen = normalize_splash_theme(state.splash_theme)
    sfx_note = " (with retro startup chime ♪)" if state.splash_sound else " (sound muted)"
    if chosen == "off":
        print("○ Startup loading screen disabled (`ags splash --set shuffle` to re-enable)")
    elif chosen == "shuffle":
        print(f"✓ Startup loading screen set to SHUFFLE ALL ({len(SPLASH_THEMES)} retro computer & CRT screens){sfx_note}")
    else:
        lbl = dict(SPLASH_THEMES).get(chosen, chosen)
        print(f"✓ Startup loading screen pinned to: {lbl}{sfx_note}")
    return 0
