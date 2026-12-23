"""24-bit Truecolor ANSI engine, exact Unicode width math, 2D cell canvas, and retro block clock."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any

# @programmergrind 24-bit Truecolor Palette
BG_CANVAS = "#0b0d10"
BG_TOPBAR = "#0f1319"
BG_RIBBON = "#0c0f14"
BG_CARD = "#0e1117"
BG_CARD_HOVER = "#11161f"
BG_CARD_SEL = "#141924"
BG_CARD_LIVE = "#0d1513"
BG_INSPECTOR = "#0e1219"
BG_MODAL = "#151b26"

BORDER_DIM = "#262b36"
BORDER_HOVER = "#3d4659"
BORDER_SEL = "#e07a5f"
BORDER_LIVE = "#34d399"
BORDER_DISABLED = "#1b1f27"
BORDER_WIRE = "#2a3140"
BORDER_WIRE_LIVE = "#235c47"
BORDER_WIRE_SEL = "#9e5340"

FG_TEXT = "#e6edf3"
FG_BOLD = "#ffffff"
FG_SUB = "#b1bac4"
FG_MUTED = "#7d8590"
FG_DIM = "#4b5563"
FG_FAINT = "#353c49"

FG_CORAL = "#e07a5f"
FG_AMBER = "#f59e0b"
FG_GOLD = "#fbbf24"
FG_EMERALD = "#34d399"
FG_RED = "#f87171"
FG_CYAN = "#38bdf8"
FG_CLOCK = "#a3e635"

# 3-Color Status System: Busy = Yellow/Orange, Completed = Green, Idle = Blue
FG_BUSY = "#fbbf24"
BORDER_BUSY = "#d97706"
BORDER_BUSY_SEL = "#fbbf24"
BG_CARD_BUSY = "#14100a"
BG_PILL_BUSY = "#2b1e0a"

FG_COMPLETED = "#34d399"
BORDER_COMPLETED = "#059669"
BORDER_COMPLETED_SEL = "#34d399"
BG_CARD_COMPLETED = "#0c1511"
BG_PILL_COMPLETED = "#0f291e"

FG_IDLE = "#60a5fa"
BORDER_IDLE = "#24519c"
BORDER_IDLE_SEL = "#60a5fa"
BG_CARD_IDLE = "#0c111a"
BG_PILL_IDLE = "#10213d"

# 4th High-Salience Status Theme: Needs User Decision / Question (Vivid Pulsing Magenta-Rose)
FG_DECISION = "#ff4d94"
FG_DECISION_TEXT = "#ffd6e8"
BORDER_DECISION = "#e11d74"
BORDER_DECISION_PULSE = "#ff5ca8"
BORDER_DECISION_SEL = "#ff80bf"
BG_CARD_DECISION = "#1c0b16"
BG_PILL_DECISION = "#3d0e26"
BG_PILL_DECISION_BRIGHT = "#831843"

# Distinct Provider Identity Colors (agy = Electric Aqua-Cyan, claude = Warm Terracotta, codex = Neon Amethyst, pi = Phosphor Lime)
FG_AGY = "#22d3ee"
BG_PILL_AGY = "#0a252e"
FG_CLAUDE = "#fb923c"
BG_PILL_CLAUDE = "#331b0e"
FG_CODEX = "#a78bfa"
BG_PILL_CODEX = "#1f1638"
FG_PI = "#a3e635"
BG_PILL_PI = "#1a290b"

BG_DIFF_ADD = "#11291d"
FG_DIFF_ADD = "#4ade80"
BG_DIFF_DEL = "#301519"
FG_DIFF_DEL = "#f87171"

BG_PILL = "#181e29"
BG_PILL_ACTIVE = "#252e3f"
BG_PILL_RESUME = "#112c22"
FG_PILL_RESUME = "#34d399"
BG_PILL_BOOT_ON = "#2b2110"
FG_PILL_BOOT_ON = "#fbbf24"
BG_PILL_DISABLE = "#28161a"
FG_PILL_DISABLE = "#f87171"
BG_PILL_CORAL = "#2d1a16"

WIDE_CONT = "\x00"
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def short_session_key(cid: str) -> str:
    """Return a collision-free 8-char key for both UUIDv4 (`agy`/`claude`) and UUIDv7 (`codex`)."""
    s = (cid or "").strip()
    if len(s) == 36 and s[8] == "-" and s[13] == "-" and s[14] == "7":
        return s[-8:]
    return s[:8]


def hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    h = hex_color.lstrip("#")
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))


_FG_CACHE: dict[str, str] = {}
_BG_CACHE: dict[str, str] = {}


def ansi_fg(hex_color: str) -> str:
    code = _FG_CACHE.get(hex_color)
    if code is None:
        r, g, b = hex_to_rgb(hex_color)
        code = f"\x1b[38;2;{r};{g};{b}m"
        _FG_CACHE[hex_color] = code
    return code


def ansi_bg(hex_color: str) -> str:
    code = _BG_CACHE.get(hex_color)
    if code is None:
        r, g, b = hex_to_rgb(hex_color)
        code = f"\x1b[48;2;{r};{g};{b}m"
        _BG_CACHE[hex_color] = code
    return code


RESET = "\x1b[0m"
BOLD = "\x1b[1m"
DIM = "\x1b[2m"


def style(
    text: str,
    fg: str | None = None,
    bg: str | None = None,
    bold: bool = False,
    dim: bool = False,
) -> str:
    parts: list[str] = []
    if bold:
        parts.append(BOLD)
    if dim:
        parts.append(DIM)
    if fg:
        parts.append(ansi_fg(fg))
    if bg:
        parts.append(ansi_bg(bg))
    if not parts:
        return text
    return "".join(parts) + text + RESET


def char_width(ch: str) -> int:
    if not ch or ch == WIDE_CONT:
        return 0
    cp = ord(ch)
    if cp < 32 or (0x7F <= cp < 0xA0):
        return 0
    # Variation selectors and zero-width joiners
    if (0xFE00 <= cp <= 0xFE0F) or cp in (0x200B, 0x200C, 0x200D, 0xFEFF):
        return 0
    cat = unicodedata.category(ch)
    if cat in ("Mn", "Me", "Cf"):
        return 0
    eaw = unicodedata.east_asian_width(ch)
    if eaw in ("W", "F"):
        return 2
    if 0x1F300 <= cp <= 0x1FAFF:
        return 2
    return 1


_EMOJI_MONO_MAP: dict[int, str] = {
    0x23BF: "└",   # dentistry symbol light vertical and bottom right -> standard 1-col box-drawing └ (fixes HiraginoSans 1.67x bleed!)
    0x26A0: "!",   # warning sign
    0x26A1: "✦",   # high voltage -> monospaced 4-point star
    0x2705: "✓",   # white heavy check mark
    0x2728: "✦",   # sparkles
    0x274C: "✗",   # cross mark
    0x274E: "✗",   # negative squared cross mark
    0x2753: "?",   # black question mark ornament
    0x2754: "?",   # white question mark ornament
    0x2755: "!",   # white exclamation mark ornament
    0x2757: "!",   # heavy exclamation mark symbol
    0x2B50: "✦",   # white medium star
    0x1F4C1: "▸",  # file folder
    0x1F4C2: "▸",  # open file folder
    0x1F4C4: "▪",  # page facing up
    0x1F4CE: "+",  # paperclip
    0x1F5C2: "▸",  # card index dividers
}

_BRAILLE_SPIN_CHARS = ("✻", "✢", "✳", "✶")


def normalize_cell_glyph(ch: str) -> str:
    """Substitute non-monospaced fallback glyphs (Flags, Enclosed letters, Hiragino 1.67x, AppleBraille, AppleSymbols) with exact 1.00x Monaco glyphs."""
    if not ch or len(ch) != 1:
        return ch
    cp = ord(ch)
    if cp == 0x00A0 or (0x2000 <= cp <= 0x200A) or cp in (0x202F, 0x205F):
        return " "
    if cp in _EMOJI_MONO_MAP:
        return _EMOJI_MONO_MAP[cp]
    # Regional Indicator Flag letters (🇦🇱 -> AL, 🇪🇺 -> EU, 🇬🇧 -> GB — fixes 2.29x AppleColorEmoji overflow!)
    if 0x1F1E6 <= cp <= 0x1F1FF:
        return chr(ord("A") + (cp - 0x1F1E6))
    if cp < 0x2190:
        return ch
    # Enclosed alphanumerics (ⓘ -> i, ①..⑨ -> 1..9 — fixes 1.67x HiraginoSans overflow!)
    if 0x2460 <= cp <= 0x2468:
        return chr(ord("1") + (cp - 0x2460))
    if 0x24B6 <= cp <= 0x24CF:
        return chr(ord("A") + (cp - 0x24B6))
    if 0x24D0 <= cp <= 0x24E9:
        return chr(ord("a") + (cp - 0x24D0))
    if cp in (0x21BB, 0x27F2, 0x27F3):
        return "↺"
    if cp == 0x2922:
        return "↗"
    if cp == 0x2913:
        return "↓"
    if cp == 0x22A2:
        return "├"
    if cp == 0x22B6:
        return "•"
    if cp in (0x21D2, 0x2794, 0x279C, 0x279E, 0x27A1, 0x27F6):
        return "→"
    if cp in (0x2398, 0x29C9):
        return "▣"
    if cp == 0x23BF:
        return "└"
    if 0x2801 <= cp <= 0x28FF:
        return _BRAILLE_SPIN_CHARS[cp & 3]
    return ch


def sanitize_inline(text: str, strip_edges: bool = False) -> str:
    if not text:
        return ""
    out: list[str] = []
    prev_space = False
    for ch in text:
        cp = ord(ch)
        if ch in ("\n", "\r", "\t"):
            if not prev_space:
                out.append(" ")
                prev_space = True
            continue
        # Strip variation selectors and zero-width formatting chars so ambiguous symbols stay 1-col
        if (0xFE00 <= cp <= 0xFE0F) or cp in (0x200B, 0x200C, 0x200D, 0xFEFF):
            continue
        if cp < 32 or (0x7F <= cp < 0xA0):
            continue
        cat = unicodedata.category(ch)
        if cat == "Cf":
            continue
        if cp in _EMOJI_MONO_MAP:
            out.append(_EMOJI_MONO_MAP[cp])
            prev_space = False
            continue
        if (0x1F000 <= cp <= 0x1FAFF) or (
            0x2300 <= cp <= 0x2BFF and unicodedata.east_asian_width(ch) in ("W", "F")
        ):
            out.append("•")
            prev_space = False
            continue
        if ch == " ":
            out.append(" ")
            prev_space = True
        else:
            out.append(ch)
            prev_space = False
    res = "".join(out)
    return res.strip() if strip_edges else res


def str_width(text: str) -> int:
    clean = ANSI_RE.sub("", text) if "\x1b" in text else text
    return sum(char_width(ch) for ch in clean)


def truncate_to_width(text: str, max_w: int, ellipsis: str = "…") -> str:
    text = sanitize_inline(text)
    if max_w <= 0:
        return ""
    if str_width(text) <= max_w:
        return text
    ell_w = str_width(ellipsis)
    if max_w <= ell_w:
        return ellipsis[:max_w]
    target = max_w - ell_w
    acc: list[str] = []
    used = 0
    for ch in text:
        w = char_width(ch)
        if used + w > target:
            break
        acc.append(ch)
        used += w
    return "".join(acc).rstrip() + ellipsis


def wrap_to_width(text: str, max_w: int, max_lines: int = 2) -> list[str]:
    text = sanitize_inline(text, strip_edges=True)
    if max_w <= 0 or max_lines <= 0 or not text:
        return []
    words = text.split(" ")
    lines: list[str] = []
    cur = ""
    cur_w = 0

    for idx, word in enumerate(words):
        ww = str_width(word)
        if not cur:
            if ww <= max_w:
                cur = word
                cur_w = ww
            else:
                if len(lines) + 1 == max_lines:
                    lines.append(truncate_to_width(word, max_w))
                    return lines
                cur = truncate_to_width(word, max_w, "")
                lines.append(cur)
                cur = ""
                cur_w = 0
        elif cur_w + 1 + ww <= max_w:
            cur = f"{cur} {word}"
            cur_w += 1 + ww
        else:
            if len(lines) + 1 == max_lines:
                rem = " ".join([cur] + words[idx:])
                lines.append(truncate_to_width(rem, max_w))
                return lines
            lines.append(cur)
            if ww <= max_w:
                cur = word
                cur_w = ww
            else:
                cur = truncate_to_width(word, max_w)
                cur_w = str_width(cur)

    if cur and len(lines) < max_lines:
        lines.append(cur)
    return lines


def wrap_preserve_indent(raw_line: str, max_w: int, max_lines: int = 400) -> list[str]:
    """Wrap a single paragraph/bullet/code line preserving leading indentation & internal alignment spaces."""
    if max_w <= 4:
        return [raw_line[: max(1, max_w)]]
    # Clean zero-width/control chars without collapsing consecutive spaces
    cleaned_chars: list[str] = []
    for ch in raw_line.expandtabs(4):
        cp = ord(ch)
        if (0xFE00 <= cp <= 0xFE0F) or cp in (0x200B, 0x200C, 0x200D, 0xFEFF):
            continue
        if cp < 32 or (0x7F <= cp < 0xA0):
            continue
        cleaned_chars.append(normalize_cell_glyph(_EMOJI_MONO_MAP.get(cp, ch)))
    line = "".join(cleaned_chars).rstrip()
    if not line:
        return [""]
    if str_width(line) <= max_w:
        return [line]

    # Compute hanging indent for bullets (`- `, `* `, `• `, `1. `) or indented code
    lead_spaces = len(line) - len(line.lstrip(" "))
    stripped = line[lead_spaces:]
    hang_extra = 0
    if stripped.startswith(("- ", "* ", "• ", "▸ ")):
        hang_extra = 2
    else:
        m_num = re.match(r"^(\d{1,3}[.)]\s+)", stripped)
        if m_num:
            hang_extra = len(m_num.group(1))
    hang_pad = " " * min(max_w // 3, lead_spaces + hang_extra)

    out: list[str] = []
    rem = line
    while rem and len(out) < max_lines:
        if str_width(rem) <= max_w:
            out.append(rem)
            break
        # Find last space break within `max_w`
        acc_w = 0
        cut_idx = 0
        last_space_idx = -1
        for idx, ch in enumerate(rem):
            cw = max(1, char_width(ch))
            if acc_w + cw > max_w:
                break
            acc_w += cw
            cut_idx = idx + 1
            if ch == " " and idx > len(hang_pad):
                last_space_idx = idx
        if last_space_idx > 0:
            out.append(rem[:last_space_idx].rstrip())
            rest = rem[last_space_idx + 1 :].lstrip(" ")
        else:
            out.append(rem[: max(1, cut_idx)])
            rest = rem[max(1, cut_idx) :]
        rem = (hang_pad + rest) if rest else ""
    return out or [""]


@dataclass(slots=True)
class Hitbox:
    x1: int
    y1: int
    x2: int
    y2: int
    action: str
    payload: Any = None

    def contains(self, x: int, y: int) -> bool:
        return self.x1 <= x <= self.x2 and self.y1 <= y <= self.y2


# Wire bitmask junction table: N=1, E=2, S=4, W=8
_CHAR_TO_MASK = {
    "─": 2 | 8,
    "│": 1 | 4,
    "┌": 2 | 4,
    "┐": 4 | 8,
    "└": 1 | 2,
    "┘": 1 | 8,
    "├": 1 | 2 | 4,
    "┤": 1 | 4 | 8,
    "┬": 2 | 4 | 8,
    "┴": 1 | 2 | 8,
    "┼": 1 | 2 | 4 | 8,
}
_MASK_TO_CHAR = {v: k for k, v in _CHAR_TO_MASK.items()}
_MASK_TO_CHAR[1] = "│"
_MASK_TO_CHAR[4] = "│"
_MASK_TO_CHAR[2] = "─"
_MASK_TO_CHAR[8] = "─"

# 3x5 pixel font compiled via half-blocks into 3 terminal rows (for Tile 7 retro digital clock)
_CLOCK_FONT: dict[str, list[str]] = {
    "0": ["111", "101", "101", "101", "111"],
    "1": ["010", "110", "010", "010", "111"],
    "2": ["111", "001", "111", "100", "111"],
    "3": ["111", "001", "111", "001", "111"],
    "4": ["101", "101", "111", "001", "001"],
    "5": ["111", "100", "111", "001", "111"],
    "6": ["111", "100", "111", "101", "111"],
    "7": ["111", "001", "001", "010", "010"],
    "8": ["111", "101", "111", "101", "111"],
    "9": ["111", "101", "111", "001", "111"],
    ":": ["0", "1", "0", "1", "0"],
    " ": ["00", "00", "00", "00", "00"],
    "A": ["010", "101", "111", "101", "101"],
    "P": ["110", "101", "110", "100", "100"],
    "M": ["10001", "11011", "10101", "10001", "10001"],
}


def render_block_clock_lines(time_text: str) -> list[str]:
    """Compile '2:05 AM' into 3 crisp half-block terminal rows."""
    cols: list[list[str]] = [[] for _ in range(6)]
    chars = [c for c in time_text.upper() if c in _CLOCK_FONT]
    for idx, ch in enumerate(chars):
        glyph = _CLOCK_FONT[ch]
        w = len(glyph[0])
        for py in range(5):
            cols[py].append(glyph[py])
        cols[5].append("0" * w)
        if idx + 1 < len(chars):
            for py in range(6):
                cols[py].append("0")
    bit_rows = ["".join(r) for r in cols]
    out_rows: list[str] = []
    for row_pair in range(0, 6, 2):
        top = bit_rows[row_pair]
        bot = bit_rows[row_pair + 1]
        line_chars: list[str] = []
        for t, b in zip(top, bot):
            if t == "1" and b == "1":
                line_chars.append("█")
            elif t == "1":
                line_chars.append("▀")
            elif b == "1":
                line_chars.append("▄")
            else:
                line_chars.append(" ")
        out_rows.append("".join(line_chars))
    return out_rows


class Canvas:
    """Flicker-free 2D Truecolor cell buffer with exact wide-character cell accounting."""

    def __init__(self, width: int, height: int, bg: str = BG_CANVAS) -> None:
        self.width = max(20, width)
        self.height = max(10, height)
        self.default_bg = bg
        self.hitboxes: list[Hitbox] = []
        # Each cell is [char, fg, bg, flag] where flag: 0=normal, 1=bold, 2=dim
        self.grid: list[list[tuple[str, str, str, int]]] = [
            [(" ", FG_TEXT, bg, 0) for _ in range(self.width)]
            for _ in range(self.height)
        ]

    def register_hitbox(
        self, x1: int, y1: int, x2: int, y2: int, action: str, payload: Any = None
    ) -> None:
        self.hitboxes.append(Hitbox(x1, y1, x2, y2, action, payload))

    def hit_test(self, x: int, y: int) -> Hitbox | None:
        # Check most recently drawn (topmost) hitboxes first
        for hb in reversed(self.hitboxes):
            if hb.contains(x, y):
                return hb
        return None

    def fill_rect(
        self, x: int, y: int, w: int, h: int, bg: str, fg: str = FG_TEXT, ch: str = " "
    ) -> None:
        x0 = max(0, x)
        y0 = max(0, y)
        x1 = min(self.width, x + w)
        y1 = min(self.height, y + h)
        cell = (ch, fg, bg, 0)
        for yy in range(y0, y1):
            row = self.grid[yy]
            if x0 > 0 and row[x0][0] == WIDE_CONT:
                prev = row[x0 - 1]
                row[x0 - 1] = (" ", prev[1], prev[2], 0)
            if x1 < self.width and row[x1][0] == WIDE_CONT:
                row[x1] = (" ", fg, row[x1][2], 0)
            for xx in range(x0, x1):
                row[xx] = cell

    def put_char(
        self,
        x: int,
        y: int,
        ch: str,
        fg: str = FG_TEXT,
        bg: str | None = None,
        bold: bool = False,
        dim: bool = False,
    ) -> int:
        if not (0 <= y < self.height) or x < 0 or x >= self.width:
            return 0
        w = char_width(ch)
        if w <= 0:
            return 0
        row = self.grid[y]
        cell_bg = bg if bg is not None else row[x][2]
        flag = 1 if bold else (2 if dim else 0)

        if w == 2 and x + 1 >= self.width:
            # Don't split a 2-column glyph across the right edge
            if row[x][0] == WIDE_CONT and x > 0:
                prev = row[x - 1]
                row[x - 1] = (" ", prev[1], prev[2], 0)
            row[x] = (" ", fg, cell_bg, 0)
            return 1

        # Clean up existing wide-char halves if overwriting
        if row[x][0] == WIDE_CONT and x > 0:
            prev = row[x - 1]
            row[x - 1] = (" ", prev[1], prev[2], 0)
        if w == 1 and x + 1 < self.width and row[x + 1][0] == WIDE_CONT:
            nxt = row[x + 1]
            row[x + 1] = (" ", nxt[1], nxt[2], 0)
        if w == 2:
            if x + 2 < self.width and row[x + 2][0] == WIDE_CONT:
                nxt2 = row[x + 2]
                row[x + 2] = (" ", nxt2[1], nxt2[2], 0)
            bg2 = bg if bg is not None else row[x + 1][2]
            row[x] = (ch, fg, cell_bg, flag)
            row[x + 1] = (WIDE_CONT, fg, bg2, flag)
            return 2

        row[x] = (ch, fg, cell_bg, flag)
        return 1

    def put_text(
        self,
        x: int,
        y: int,
        text: str,
        max_w: int | None = None,
        fg: str = FG_TEXT,
        bg: str | None = None,
        bold: bool = False,
        dim: bool = False,
        ellipsis: str = "…",
    ) -> int:
        if not (0 <= y < self.height) or x >= self.width:
            return 0
        if x < 0:
            x = 0
        avail = self.width - x if max_w is None else min(max_w, self.width - x)
        if avail <= 0:
            return 0
        clean = truncate_to_width(text, avail, ellipsis=ellipsis)
        cx = x
        for ch in clean:
            step = self.put_char(cx, y, ch, fg=fg, bg=bg, bold=bold, dim=dim)
            cx += step
        return cx - x

    def draw_box(
        self,
        x: int,
        y: int,
        w: int,
        h: int,
        border_fg: str = BORDER_DIM,
        bg: str | None = BG_CARD,
        bold_border: bool = False,
        heavy_border: bool = False,
    ) -> None:
        if w < 2 or h < 2:
            return
        if bg is not None:
            self.fill_rect(x, y, w, h, bg=bg)
        x2 = x + w - 1
        y2 = y + h - 1
        tl, tr, bl, br, hz, vt = (
            ("┏", "┓", "┗", "┛", "━", "┃")
            if heavy_border
            else ("┌", "┐", "└", "┘", "─", "│")
        )
        bld = bold_border or heavy_border
        self.put_char(x, y, tl, fg=border_fg, bg=bg, bold=bld)
        self.put_char(x2, y, tr, fg=border_fg, bg=bg, bold=bld)
        self.put_char(x, y2, bl, fg=border_fg, bg=bg, bold=bld)
        self.put_char(x2, y2, br, fg=border_fg, bg=bg, bold=bld)
        for xx in range(x + 1, x2):
            self.put_char(xx, y, hz, fg=border_fg, bg=bg, bold=bld)
            self.put_char(xx, y2, hz, fg=border_fg, bg=bg, bold=bld)
        for yy in range(y + 1, y2):
            self.put_char(x, yy, vt, fg=border_fg, bg=bg, bold=bld)
            self.put_char(x2, yy, vt, fg=border_fg, bg=bg, bold=bld)

    def _put_wire_mask(self, x: int, y: int, mask: int, fg: str) -> None:
        if not (0 <= x < self.width and 0 <= y < self.height):
            return
        cur_ch = self.grid[y][x][0]
        cur_mask = _CHAR_TO_MASK.get(cur_ch, 0)
        merged = cur_mask | mask
        ch = _MASK_TO_CHAR.get(merged, "┼")
        self.put_char(x, y, ch, fg=fg)

    def draw_wire_h(self, x1: int, x2: int, y: int, fg: str = BORDER_WIRE) -> None:
        if x1 == x2:
            return
        lo, hi = (x1, x2) if x1 < x2 else (x2, x1)
        for xx in range(lo, hi + 1):
            mask = 0
            if xx > lo:
                mask |= 8  # West
            if xx < hi:
                mask |= 2  # East
            self._put_wire_mask(xx, y, mask, fg)

    def draw_wire_v(self, x: int, y1: int, y2: int, fg: str = BORDER_WIRE) -> None:
        if y1 == y2:
            return
        lo, hi = (y1, y2) if y1 < y2 else (y2, y1)
        for yy in range(lo, hi + 1):
            mask = 0
            if yy > lo:
                mask |= 1  # North
            if yy < hi:
                mask |= 4  # South
            self._put_wire_mask(x, yy, mask, fg)

    def draw_pill(
        self,
        x: int,
        y: int,
        label: str,
        fg: str,
        bg: str,
        bold: bool = False,
        action: str | None = None,
        payload: Any = None,
        max_w: int | None = None,
    ) -> int:
        if not (0 <= y < self.height) or x >= self.width:
            return 0
        avail = self.width - x if max_w is None else min(max_w, self.width - x)
        w = str_width(label)
        if w > avail:
            label = truncate_to_width(label, avail)
            w = str_width(label)
        if w <= 0:
            return 0
        self.fill_rect(x, y, w, 1, bg=bg, fg=fg)
        written = self.put_text(x, y, label, max_w=w, fg=fg, bg=bg, bold=bold)
        if action is not None and written > 0:
            self.register_hitbox(x, y, x + written - 1, y, action, payload)
        return written

    def draw_retro_clock(
        self, x: int, y: int, time_text: str, fg: str = FG_CLOCK, bg: str | None = None
    ) -> int:
        rows = render_block_clock_lines(time_text)
        w = len(rows[0]) if rows else 0
        for dy, line in enumerate(rows):
            self.put_text(x, y + dy, line, fg=fg, bg=bg, bold=True)
        return w

    def blit_vt_rle(
        self,
        x: int,
        y: int,
        max_w: int,
        max_h: int,
        rle_rows: list[list[list]],
        cursor_x: int = -1,
        cursor_y: int = -1,
        show_cursor: bool = False,
        sel_range: tuple[tuple[int, int], tuple[int, int]] | None = None,
    ) -> None:
        """Blit run-length encoded VT100 Truecolor rows directly onto the Canvas with optional cursor & selection."""
        if max_w <= 0 or max_h <= 0:
            return
        y_end = min(self.height, y + max_h)
        x_end = min(self.width, x + max_w)
        for ry, runs in enumerate(rle_rows):
            cy = y + ry
            if cy >= y_end:
                break
            if cy < 0:
                continue
            cx = x
            for run in runs:
                if cx >= x_end:
                    break
                txt, fg, bg, flag = run[0], run[1], run[2], int(run[3])
                is_bold = flag == 1
                # Unify default terminal cell background with Center Stage background (`BG_CARD_SEL`)
                eff_bg = BG_CARD_SEL if bg in ("", "#141924", "#131d31") else bg
                # Boost low-contrast/faint foregrounds and avoid SGR `;2` double-dimming so chat text
                # stays crisp and readable even in 8pt non-antialiased Monaco!
                eff_fg = fg or FG_TEXT
                if eff_fg.startswith("#") and len(eff_fg) == 7:
                    rf, gf, bf = hex_to_rgb(eff_fg)
                    peak = max(rf, gf, bf)
                    if 0 < peak < 132 and txt.strip() and not all(c in "─━│┃┌┐└┘├┤┬┴┼" for c in txt.strip()):
                        boost = 138.0 / float(peak)
                        eff_fg = f"#{min(255, int(rf * boost)):02x}{min(255, int(gf * boost)):02x}{min(255, int(bf * boost)):02x}"
                for ch in txt:
                    if cx >= x_end:
                        break
                    norm_ch = normalize_cell_glyph(ch)
                    step = self.put_char(cx, cy, norm_ch, fg=eff_fg, bg=eff_bg, bold=is_bold, dim=False)
                    cx += step if step > 0 else 1

        if sel_range is not None:
            (r0, c0), (r1, c1) = sel_range
            if (r0, c0) > (r1, c1):
                (r0, c0), (r1, c1) = (r1, c1), (r0, c0)
            for ry in range(max(0, r0), min(max_h, r1 + 1)):
                cy = y + ry
                if not (0 <= cy < self.height):
                    continue
                sx = c0 if ry == r0 else 0
                ex = c1 if ry == r1 else (max_w - 1)
                for rx in range(max(0, sx), min(max_w, ex + 1)):
                    tx = x + rx
                    if 0 <= tx < self.width:
                        ch_s, _fg_s, _bg_s, _fl_s = self.grid[cy][tx]
                        self.grid[cy][tx] = (ch_s, "#ffffff", "#1d4ed8", 1)

        if show_cursor and 0 <= cursor_y < max_h and 0 <= cursor_x < max_w:
            tx = x + cursor_x
            ty = y + cursor_y
            if 0 <= ty < self.height and 0 <= tx < self.width:
                ch_c, _fg_c, bg_c, _fl_c = self.grid[ty][tx]
                if ch_c == WIDE_CONT and tx > x:
                    tx -= 1
                    ch_c, _fg_c, bg_c, _fl_c = self.grid[ty][tx]
                cur_ch = " " if ch_c == WIDE_CONT else ch_c
                # Crisp high-contrast inverted cursor block
                self.grid[ty][tx] = (cur_ch, bg_c or BG_CANVAS, FG_BOLD, 1)

    @staticmethod
    def _encode_span(row: list[Cell], first_x: int, last_x: int) -> str:
        buf: list[str] = []
        cur_fg = ""
        cur_bg = ""
        cur_flag = -1
        for x in range(first_x, last_x + 1):
            ch, fg, bg, flag = row[x]
            if ch == WIDE_CONT:
                continue
            if ch == " " and cur_flag != -1:
                if bg != cur_bg:
                    buf.append(ansi_bg(bg))
                    cur_bg = bg
                buf.append(" ")
                continue
            if flag != cur_flag:
                r1, g1, b1 = hex_to_rgb(fg)
                r2, g2, b2 = hex_to_rgb(bg)
                mod = ";1" if flag == 1 else (";2" if flag == 2 else "")
                buf.append(f"\x1b[0{mod};38;2;{r1};{g1};{b1};48;2;{r2};{g2};{b2}m")
                cur_fg = fg
                cur_bg = bg
                cur_flag = flag
            else:
                if fg != cur_fg:
                    buf.append(ansi_fg(fg))
                    cur_fg = fg
                if bg != cur_bg:
                    buf.append(ansi_bg(bg))
                    cur_bg = bg
            buf.append(ch)
        buf.append(RESET)
        return "".join(buf)

    def serialize_lines(self) -> list[str]:
        if self.width <= 0:
            return ["" for _ in range(self.height)]
        last_col = self.width - 1
        return [self._encode_span(self.grid[y], 0, last_col) for y in range(self.height)]

    def render_ansi(
        self, prev_lines: list[str] | None = None, full: bool = False
    ) -> tuple[str, list[str]]:
        lines = self.serialize_lines()
        # Hide cursor during frame paint + home cleanly to prevent any partial-line cursor flicker in Terminal.app
        out: list[str] = ["\x1b[?2026h\x1b[?25l"]
        if full or prev_lines is None or len(prev_lines) != len(lines):
            for idx, line in enumerate(lines):
                out.append(f"\x1b[{idx + 1};1H{line}")
        else:
            for idx, (old, new) in enumerate(zip(prev_lines, lines)):
                if old != new:
                    out.append(f"\x1b[{idx + 1};1H{new}")
        out.append("\x1b[?2026l")
        return "".join(out), lines

    def render_ansi_diff_cells(
        self,
        prev_grid: list[list[Cell]] | None = None,
        full: bool = False,
        hw_cursor: tuple[int, int] | None = None,
    ) -> tuple[bytes, list[list[Cell]]]:
        """Emit minimal cell-span diffs as a single UTF-8 byte buffer for tear-free atomic `os.write`."""
        snapshot = [row[:] for row in self.grid]
        park_seq = (
            f"\x1b[{hw_cursor[1] + 1};{hw_cursor[0] + 1}H"
            if (hw_cursor is not None and 0 <= hw_cursor[0] < self.width and 0 <= hw_cursor[1] < self.height)
            else "\x1b[1;1H"
        )
        if full or prev_grid is None or len(prev_grid) != self.height:
            lines = self.serialize_lines()
            out = ["\x1b[?2026h\x1b[?25l"]
            for idx, line in enumerate(lines):
                out.append(f"\x1b[{idx + 1};1H{line}")
            out.append(f"{park_seq}\x1b[?2026l")
            return "".join(out).encode("utf-8"), snapshot

        out_parts: list[str] = ["\x1b[?2026h\x1b[?25l"]
        w = self.width
        for y in range(self.height):
            cur_row = self.grid[y]
            old_row = prev_grid[y]
            if cur_row == old_row:
                continue
            # Count changed cells: if >14 cells changed on this row (e.g. scrolling or table update),
            # emit the full row from col 1 so borders (`┃`) and columns never drift in Terminal.app!
            diff_n = 0
            for x_i in range(w):
                if cur_row[x_i] != old_row[x_i]:
                    diff_n += 1
                    if diff_n > 14:
                        break
            if diff_n > 14:
                out_parts.append(f"\x1b[{y + 1};1H{self._encode_span(cur_row, 0, w - 1)}")
                continue

            col = 0
            while col < w:
                while col < w and cur_row[col] == old_row[col]:
                    col += 1
                if col >= w:
                    break
                span_start = col
                if span_start > 0 and (
                    cur_row[span_start][0] == WIDE_CONT or old_row[span_start][0] == WIDE_CONT
                ):
                    span_start -= 1
                span_end = col
                unchanged_run = 0
                col += 1
                while col < w:
                    if cur_row[col] == old_row[col]:
                        unchanged_run += 1
                        if unchanged_run >= 18:
                            break
                    else:
                        unchanged_run = 0
                        span_end = col
                    col += 1
                if span_end + 1 < w and (
                    (cur_row[span_end][0] != WIDE_CONT and cur_row[span_end + 1][0] == WIDE_CONT)
                    or (old_row[span_end][0] != WIDE_CONT and old_row[span_end + 1][0] == WIDE_CONT)
                ):
                    span_end += 1
                out_parts.append(
                    f"\x1b[{y + 1};{span_start + 1}H{self._encode_span(cur_row, span_start, span_end)}"
                )

        if len(out_parts) == 1:
            return b"", snapshot
        out_parts.append(f"{park_seq}\x1b[?2026l")
        return "".join(out_parts).encode("utf-8"), snapshot
