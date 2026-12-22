"""Pure-Python Truecolor VT100 / xterm Virtual Terminal Emulator for ags.

Engineered specifically for embedding `agy` (BubbleTea / Lipgloss) and `claude` (Ink)
interactive CLI sessions inside `ags` on macOS Terminal.app (`Monaco`):
- 24-bit Truecolor, xterm-256, and 16-color ANSI SGR + bold/dim/reverse/underline
- Primary & Alternate screen buffers (`?1049h/l`, `?1047h/l`, `?47h/l`) + 2,500-line scrollback
- Differential cursor rewrites (`CSI A/B/C/D/E/F/G/H/J/K/L/M/@/P/X/S/T/d/r`) & `xenl` pending wrap
- Instant terminal query responses (`DSR 6n`, `DSR 5n`, `DA1`, `DA2`, `OSC 10/11` dark theme)
- Monospaced-safe emoji cell expansion so 2-col emojis preserve `wcwidth == 2` column alignment
  for the child process without triggering Apple Color Emoji border jitter in `Terminal.app`.
"""

from __future__ import annotations

import codecs
import unicodedata
from collections import deque

from .ansi import BG_CARD_SEL, FG_TEXT, WIDE_CONT, _EMOJI_MONO_MAP, char_width, normalize_cell_glyph

DEFAULT_FG = FG_TEXT
DEFAULT_BG = BG_CARD_SEL

# Standard 16-color xterm / Campbell-dark palette tuned for `#0c1322` / `#131d31` dark surface
_ANSI_16: tuple[str, ...] = (
    "#1e293b",  # 0 black
    "#f87171",  # 1 red
    "#34d399",  # 2 green
    "#fbbf24",  # 3 yellow
    "#60a5fa",  # 4 blue
    "#c084fc",  # 5 magenta
    "#22d3ee",  # 6 cyan
    "#cbd5e1",  # 7 white
    "#64748b",  # 8 bright black (gray)
    "#fca5a5",  # 9 bright red
    "#6ee7b7",  # 10 bright green
    "#fde68a",  # 11 bright yellow
    "#93c5fd",  # 12 bright blue
    "#e879f9",  # 13 bright magenta
    "#67e8f9",  # 14 bright cyan
    "#f8fafc",  # 15 bright white
)


def _build_xterm_256() -> tuple[str, ...]:
    table = list(_ANSI_16)
    levels = (0, 95, 135, 175, 215, 255)
    for r in levels:
        for g in levels:
            for b in levels:
                table.append(f"#{r:02x}{g:02x}{b:02x}")
    for i in range(24):
        v = 8 + i * 10
        table.append(f"#{v:02x}{v:02x}{v:02x}")
    return tuple(table)


_XTERM_256 = _build_xterm_256()

# Cell format: (ch, fg_hex, bg_hex, flag) where flag: 0=normal, 1=bold, 2=dim
VTCell = tuple[str, str, str, int]
RowRuns = list[list]  # [[text, fg, bg, flag], ...]


def _blank_cell(bg: str = DEFAULT_BG) -> VTCell:
    return (" ", DEFAULT_FG, bg, 0)


def _is_color_emoji(cp: int, ch: str) -> bool:
    if cp in _EMOJI_MONO_MAP:
        return True
    if 0x1F000 <= cp <= 0x1FAFF:
        return True
    if 0x2300 <= cp <= 0x2BFF and unicodedata.east_asian_width(ch) in ("W", "F"):
        return True
    return False


class VTScreen:
    """Stateful VT100 / xterm screen + scrollback buffer."""

    def __init__(self, cols: int = 80, rows: int = 28, scrollback_limit: int = 2500) -> None:
        self.cols = max(10, int(cols))
        self.rows = max(4, int(rows))
        self.scrollback_limit = scrollback_limit
        self.scrollback: deque[list[VTCell]] = deque(maxlen=scrollback_limit)
        self.total_pushed_scrollback: int = 0
        self.native_pushed_sb: int = 0
        self.sb_epoch: int = 0

        self.grid: list[list[VTCell]] = self._make_grid(self.cols, self.rows)
        self._saved_primary_grid: list[list[VTCell]] | None = None
        self._saved_primary_cursor: tuple[int, int, bool] = (0, 0, False)

        self.cx = 0
        self.cy = 0
        self.pending_wrap = False

        self.scroll_top = 0
        self.scroll_bottom = self.rows - 1

        # Current SGR attributes
        self._fg: str = ""  # "" means DEFAULT_FG
        self._bg: str = ""  # "" means DEFAULT_BG
        self._bold: bool = False
        self._dim: bool = False
        self._reverse: bool = False

        # Saved cursor state (DECSC / CSI s)
        self._saved_cursor: tuple[int, int, bool, str, str, bool, bool, bool] = (
            0,
            0,
            False,
            "",
            "",
            False,
            False,
            False,
        )

        # DEC Private modes
        self.alt_screen = False
        self.auto_wrap = True
        self.insert_mode = False
        self.cursor_visible = True
        self._last_ch: str = ""
        self._last_cp: int = 0
        # Latch last cursor position while cursor IS visible (`?25h`) so mid-frame `?25l ... ?25h`
        # background spinner rewrites NEVER hop or blink the user's typing cursor!
        self.stable_cx = 0
        self.stable_cy = 0
        self.last_cursor_visible_ts = 0.0
        self.app_cursor_keys = False
        self.bracketed_paste = False
        self.mouse_tracking = False
        self.title = ""

        # Incremental UTF-8 + escape parser state
        self._utf8 = codecs.getincrementaldecoder("utf-8")("replace")
        self._state = "ground"  # "ground" | "esc" | "csi" | "osc" | "osc_esc" | "dcs" | "dcs_esc" | "charset"
        self._buf: list[str] = []

        # Outgoing query replies to write back to master PTY fd
        self._replies: list[bytes] = []
        self.seq: int = 1

    @staticmethod
    def _make_grid(cols: int, rows: int) -> list[list[VTCell]]:
        blank = _blank_cell()
        return [[blank for _ in range(cols)] for _ in range(rows)]

    def _erase_cell(self) -> VTCell:
        # BCE (Background Color Erase): erase fills with active background color
        if self._reverse:
            eff_bg = self._fg or DEFAULT_FG
        else:
            eff_bg = self._bg or DEFAULT_BG
        return (" ", DEFAULT_FG, eff_bg, 0)

    def _active_style(self) -> tuple[str, str, int]:
        fg = self._fg or DEFAULT_FG
        bg = self._bg or DEFAULT_BG
        if self._reverse:
            fg, bg = bg, fg
        flag = 1 if self._bold else (2 if self._dim else 0)
        return fg, bg, flag

    def pop_replies(self) -> bytes:
        if not self._replies:
            return b""
        out = b"".join(self._replies)
        self._replies.clear()
        return out

    def resize(self, new_cols: int, new_rows: int) -> None:
        new_cols = max(10, int(new_cols))
        new_rows = max(4, int(new_rows))
        if new_cols == self.cols and new_rows == self.rows:
            return

        old_rows = self.rows
        old_grid = self.grid
        blank = _blank_cell()

        # Adjust row widths first
        resized_rows: list[list[VTCell]] = []
        for r in old_grid:
            if new_cols >= len(r):
                nr = r + [blank] * (new_cols - len(r))
            else:
                nr = r[:new_cols]
                if nr and nr[-1][0] != WIDE_CONT and new_cols < len(r) and r[new_cols][0] == WIDE_CONT:
                    # Truncated the second half of a 2-col CJK character
                    nr[-1] = blank
            resized_rows.append(nr)

        if not self.alt_screen:
            if new_rows < old_rows:
                # Push top rows into scrollback if cursor is near the bottom so active prompt never clips
                drop_top = max(0, min(old_rows - new_rows, (self.cy + 1) - new_rows))
                for i in range(drop_top):
                    self.scrollback.append(resized_rows[i])
                kept = resized_rows[drop_top : drop_top + new_rows]
                while len(kept) < new_rows:
                    kept.append([blank for _ in range(new_cols)])
                self.grid = kept
                self.cy = max(0, min(new_rows - 1, self.cy - drop_top))
            else:
                need = new_rows - old_rows
                pull = min(need, len(self.scrollback))
                pulled: list[list[VTCell]] = []
                for _ in range(pull):
                    sr = self.scrollback.pop()
                    if len(sr) < new_cols:
                        sr = sr + [blank] * (new_cols - len(sr))
                    else:
                        sr = sr[:new_cols]
                    pulled.append(sr)
                pulled.reverse()
                extra = [[blank for _ in range(new_cols)] for _ in range(need - pull)]
                self.grid = pulled + resized_rows + extra
                self.cy = min(new_rows - 1, self.cy + pull)
        else:
            if new_rows < old_rows:
                self.grid = resized_rows[:new_rows]
            else:
                self.grid = resized_rows + [
                    [blank for _ in range(new_cols)] for _ in range(new_rows - old_rows)
                ]
            self.cy = min(new_rows - 1, self.cy)

        if new_cols != self.cols and self.scrollback:
            for sb_i, sr in enumerate(self.scrollback):
                if new_cols > len(sr):
                    self.scrollback[sb_i] = sr + [blank] * (new_cols - len(sr))
                elif new_cols < len(sr):
                    clipped = sr[:new_cols]
                    if clipped and clipped[-1][0] != WIDE_CONT and sr[new_cols][0] == WIDE_CONT:
                        clipped[-1] = blank
                    self.scrollback[sb_i] = clipped

        self.cols = new_cols
        self.rows = new_rows
        self.cx = min(new_cols - 1, self.cx)
        self.stable_cx = min(new_cols - 1, self.stable_cx)
        self.stable_cy = min(new_rows - 1, self.stable_cy)
        self.pending_wrap = False
        self.scroll_top = 0
        self.scroll_bottom = new_rows - 1
        self.seq += 1

    def _latch_visible_cursor(self) -> None:
        if self.cursor_visible:
            self.stable_cx = self.cx
            self.stable_cy = self.cy
            import time as _t
            self.last_cursor_visible_ts = _t.monotonic()

    def effective_cursor(self) -> tuple[int, int, bool]:
        """Return (cx, cy, visible) immune to transient <120ms `?25l` differential redraw hops!"""
        if self.cursor_visible:
            return self.cx, self.cy, True
        import time as _t
        if self.last_cursor_visible_ts > 0 and (_t.monotonic() - self.last_cursor_visible_ts) < 0.14:
            return self.stable_cx, self.stable_cy, True
        return self.cx, self.cy, False

    def feed(self, data: bytes) -> None:
        if not data:
            return
        text = self._utf8.decode(data, final=False)
        if not text:
            return
        self.feed_str(text)

    def feed_str(self, text: str) -> None:
        for ch in text:
            st = self._state
            cp = ord(ch)

            if st == "ground":
                if ch == "\x1b":
                    self._state = "esc"
                    self._buf.clear()
                elif ch == "\r":
                    self.cx = 0
                    self.pending_wrap = False
                elif ch in ("\n", "\x0b", "\x0c"):
                    self._linefeed()
                elif ch == "\b":
                    if self.pending_wrap:
                        self.pending_wrap = False
                    elif self.cx > 0:
                        self.cx -= 1
                elif ch == "\t":
                    # Standard terminal Tab (`\t`) is non-destructive cursor movement to next 8-col tab stop
                    self.pending_wrap = False
                    self.cx = min(self.cols - 1, ((self.cx // 8) + 1) * 8)
                elif cp < 32 or cp == 0x7F:
                    # Ignore BEL (\x07), SO/SI, NUL, etc.
                    continue
                else:
                    self._put_printable(ch, cp)

            elif st == "esc":
                if ch == "[":
                    self._state = "csi"
                    self._buf.clear()
                elif ch == "]":
                    self._state = "osc"
                    self._buf.clear()
                elif ch in ("P", "X", "^", "_"):
                    # DCS / SOS / PM / APC string until ST
                    self._state = "dcs"
                    self._buf.clear()
                elif ch in ("(", ")", "*", "+"):
                    self._state = "charset"
                elif ch == "7":
                    self._save_cursor()
                    self._state = "ground"
                elif ch == "8":
                    self._restore_cursor()
                    self._state = "ground"
                elif ch == "D":
                    self._linefeed()
                    self._state = "ground"
                elif ch == "E":
                    self.cx = 0
                    self.pending_wrap = False
                    self._linefeed()
                    self._state = "ground"
                elif ch == "M":
                    self._reverse_index()
                    self._state = "ground"
                elif ch == "c":
                    self._full_reset()
                    self._state = "ground"
                else:
                    self._state = "ground"

            elif st == "charset":
                # Consume single charset designator byte (e.g. ESC ( B or ESC ( 0)
                self._state = "ground"

            elif st == "csi":
                if ch == "\x1b":
                    self._state = "esc"
                    self._buf.clear()
                elif ch == "\r":
                    self.cx = 0
                    self.pending_wrap = False
                elif ch in ("\n", "\x0b", "\x0c"):
                    self._linefeed()
                elif 0x40 <= cp <= 0x7E:
                    params_raw = "".join(self._buf)
                    self._buf.clear()
                    self._state = "ground"
                    self._handle_csi(params_raw, ch)
                else:
                    if len(self._buf) < 256:
                        self._buf.append(ch)
                    else:
                        self._buf.clear()
                        self._state = "ground"

            elif st == "osc":
                if ch == "\x07":
                    osc_str = "".join(self._buf)
                    self._buf.clear()
                    self._state = "ground"
                    self._handle_osc(osc_str)
                elif ch == "\x1b":
                    self._state = "osc_esc"
                else:
                    if len(self._buf) < 2048:
                        self._buf.append(ch)

            elif st == "osc_esc":
                if ch == "\\":
                    osc_str = "".join(self._buf)
                    self._buf.clear()
                    self._state = "ground"
                    self._handle_osc(osc_str)
                else:
                    self._buf.clear()
                    self._state = "esc"
                    # Re-process `ch` in esc state if it was '[' etc.
                    if ch == "[":
                        self._state = "csi"
                    elif ch == "]":
                        self._state = "osc"
                    else:
                        self._state = "ground"

            elif st == "dcs":
                if ch == "\x07":
                    self._buf.clear()
                    self._state = "ground"
                elif ch == "\x1b":
                    self._state = "dcs_esc"

            elif st == "dcs_esc":
                if ch == "\\":
                    self._buf.clear()
                    self._state = "ground"
                else:
                    self._state = "dcs"

        self._latch_visible_cursor()
        self.seq += 1

    def _clean_wide_overlap(self, row: list[VTCell], x: int) -> None:
        if not (0 <= x < self.cols):
            return
        blank = self._erase_cell()
        cell_ch = row[x][0]
        if cell_ch == WIDE_CONT:
            row[x] = blank
            if x > 0:
                row[x - 1] = blank
        elif x + 1 < self.cols and row[x + 1][0] == WIDE_CONT:
            row[x + 1] = blank

    def _put_printable(self, ch: str, cp: int) -> None:
        # Ignore variation selectors & zero-width joiners/spaces
        if (0xFE00 <= cp <= 0xFE0F) or cp in (0x200B, 0x200C, 0x200D, 0xFEFF):
            return
        cat = unicodedata.category(ch)
        if cat in ("Mn", "Me", "Cf"):
            return

        w = char_width(ch)
        if w <= 0:
            return

        is_emoji = _is_color_emoji(cp, ch) and w == 2
        mono_sub = _EMOJI_MONO_MAP.get(cp, "•") if is_emoji else normalize_cell_glyph(ch)
        self._last_ch = ch
        self._last_cp = cp

        if self.pending_wrap:
            if self.auto_wrap:
                self.cx = 0
                self.pending_wrap = False
                self._linefeed()
            else:
                self.pending_wrap = False

        if w == 2 and self.cx == self.cols - 1:
            # Wide glyph at very last column wraps to start of next line
            row_cur = self.grid[self.cy]
            self._clean_wide_overlap(row_cur, self.cx)
            row_cur[self.cx] = self._erase_cell()
            if self.auto_wrap:
                self.cx = 0
                self._linefeed()
            else:
                return

        fg, bg, flag = self._active_style()
        row = self.grid[self.cy]

        if self.insert_mode:
            blank = self._erase_cell()
            self._clean_wide_overlap(row, self.cx)
            for _ in range(min(w, self.cols - self.cx)):
                row.pop()
                row.insert(self.cx, blank)
            self._clean_wide_overlap(row, self.cols - 1)

        if w == 2:
            if self.cx + 1 >= self.cols:
                return
            self._clean_wide_overlap(row, self.cx)
            self._clean_wide_overlap(row, self.cx + 1)
            if is_emoji:
                # 2-column emoji -> 2 single-width monospaced cells (zero Apple Color Emoji jitter!)
                row[self.cx] = (mono_sub, fg, bg, flag)
                row[self.cx + 1] = (" ", fg, bg, flag)
            else:
                # True CJK wide character
                row[self.cx] = (ch, fg, bg, flag)
                row[self.cx + 1] = (WIDE_CONT, fg, bg, flag)
            if self.cx + 2 >= self.cols:
                self.cx = self.cols - 1
                self.pending_wrap = self.auto_wrap
            else:
                self.cx += 2
        else:
            self._clean_wide_overlap(row, self.cx)
            row[self.cx] = (mono_sub, fg, bg, flag)
            if self.cx + 1 >= self.cols:
                self.cx = self.cols - 1
                self.pending_wrap = self.auto_wrap
            else:
                self.cx += 1

    def _scroll_region_up(self, top: int, bot: int, count: int = 1, save_history: bool = False) -> None:
        top = max(0, min(self.rows - 1, top))
        bot = max(top, min(self.rows - 1, bot))
        n = max(1, min(bot - top + 1, count))
        blank = self._erase_cell()
        for _ in range(n):
            popped = self.grid.pop(top)
            if save_history and not self.alt_screen and top == 0:
                self.scrollback.append(popped)
                self.total_pushed_scrollback += 1
                self.native_pushed_sb += 1
            self.grid.insert(bot, [blank for _ in range(self.cols)])

    def _scroll_region_down(self, top: int, bot: int, count: int = 1) -> None:
        top = max(0, min(self.rows - 1, top))
        bot = max(top, min(self.rows - 1, bot))
        n = max(1, min(bot - top + 1, count))
        blank = self._erase_cell()
        for _ in range(n):
            self.grid.pop(bot)
            self.grid.insert(top, [blank for _ in range(self.cols)])

    def _linefeed(self) -> None:
        self.pending_wrap = False
        if self.cy == self.scroll_bottom:
            self._scroll_region_up(self.scroll_top, self.scroll_bottom, 1, save_history=(self.scroll_top == 0))
        elif self.cy + 1 < self.rows:
            self.cy += 1

    def _reverse_index(self) -> None:
        self.pending_wrap = False
        if self.cy == self.scroll_top:
            self._scroll_region_down(self.scroll_top, self.scroll_bottom, 1)
        elif self.cy > 0:
            self.cy -= 1

    def _save_cursor(self) -> None:
        self._saved_cursor = (
            self.cx,
            self.cy,
            self.pending_wrap,
            self._fg,
            self._bg,
            self._bold,
            self._dim,
            self._reverse,
        )

    def _restore_cursor(self) -> None:
        (
            cx,
            cy,
            pw,
            self._fg,
            self._bg,
            self._bold,
            self._dim,
            self._reverse,
        ) = self._saved_cursor
        self.cx = max(0, min(self.cols - 1, cx))
        self.cy = max(0, min(self.rows - 1, cy))
        self.pending_wrap = pw

    def _full_reset(self) -> None:
        self.alt_screen = False
        self._saved_primary_grid = None
        self.scrollback.clear()
        self.native_pushed_sb = 0
        self.sb_epoch += 1
        self.grid = self._make_grid(self.cols, self.rows)
        self.cx = 0
        self.cy = 0
        self.pending_wrap = False
        self.scroll_top = 0
        self.scroll_bottom = self.rows - 1
        self._fg = ""
        self._bg = ""
        self._bold = False
        self._dim = False
        self._reverse = False
        self.auto_wrap = True
        self.insert_mode = False
        self.cursor_visible = True
        self.app_cursor_keys = False
        self.bracketed_paste = False
        self.mouse_tracking = False

    def _enter_alt_screen(self, clear: bool = True) -> None:
        if not self.alt_screen:
            self._saved_primary_grid = [r[:] for r in self.grid]
            self._saved_primary_cursor = (self.cx, self.cy, self.pending_wrap)
            self.alt_screen = True
        if clear:
            self.grid = self._make_grid(self.cols, self.rows)
            self.cx = 0
            self.cy = 0
            self.pending_wrap = False
        self.scroll_top = 0
        self.scroll_bottom = self.rows - 1

    def _leave_alt_screen(self) -> None:
        if self.alt_screen:
            if self._saved_primary_grid is not None:
                self.grid = self._saved_primary_grid
                self._saved_primary_grid = None
                # Fit saved primary grid to current cols/rows if resized during alt screen
                cur_c, cur_r = self.cols, self.rows
                self.cols = len(self.grid[0]) if self.grid else cur_c
                self.rows = len(self.grid) if self.grid else cur_r
                self.alt_screen = False
                self.resize(cur_c, cur_r)
            else:
                self.alt_screen = False
                self.grid = self._make_grid(self.cols, self.rows)
            sx, sy, spw = self._saved_primary_cursor
            self.cx = max(0, min(self.cols - 1, sx))
            self.cy = max(0, min(self.rows - 1, sy))
            self.pending_wrap = spw
            self.scroll_top = 0
            self.scroll_bottom = self.rows - 1

    def _handle_osc(self, osc: str) -> None:
        semi = osc.find(";")
        if semi == -1:
            return
        cmd = osc[:semi].strip()
        arg = osc[semi + 1 :]
        if cmd in ("0", "1", "2"):
            self.title = arg[:120]
        elif cmd == "10" and arg.strip() == "?":
            # Foreground color query (termenv / lipgloss) -> light slate `#e2e8f0`
            self._replies.append(b"\x1b]10;rgb:e2e2/e8e8/f0f0\x1b\\")
        elif cmd == "11" and arg.strip() == "?":
            # Background color query (termenv / lipgloss dark-theme check) -> dark `#131d31`
            self._replies.append(b"\x1b]11;rgb:1313/1d1d/3131\x1b\\")

    def _handle_csi(self, raw: str, final: str) -> None:
        prefix = ""
        body = raw
        if body and body[0] in ("?", ">", "=", "!"):
            prefix = body[0]
            body = body[1:]

        # Device Attributes queries
        if final == "c":
            if prefix == "":
                self._replies.append(b"\x1b[?62;22c")
            elif prefix == ">":
                self._replies.append(b"\x1b[>0;10;1c")
            return

        # DEC Private Mode Set / Reset (`CSI ? ... h` / `l`)
        if prefix == "?":
            if final in ("h", "l"):
                enable = final == "h"
                for tok in body.split(";"):
                    tok = tok.strip()
                    if not tok.isdigit():
                        continue
                    mode = int(tok)
                    if mode == 1:
                        self.app_cursor_keys = enable
                    elif mode == 7:
                        self.auto_wrap = enable
                    elif mode == 25:
                        self.cursor_visible = enable
                        if enable:
                            self._latch_visible_cursor()
                    elif mode in (47, 1047):
                        if enable:
                            self._enter_alt_screen(clear=(mode == 1047))
                        else:
                            self._leave_alt_screen()
                    elif mode == 1049:
                        if enable:
                            self._save_cursor()
                            self._enter_alt_screen(clear=True)
                        else:
                            self._leave_alt_screen()
                            self._restore_cursor()
                    elif mode in (1000, 1002, 1003):
                        self.mouse_tracking = enable
                    elif mode == 2004:
                        self.bracketed_paste = enable
            return

        if prefix:
            # Ignore DEC/Kitty private mode sequences with intermediate/prefix bytes (`CSI > ... u`, `CSI ! p`, etc.)
            if prefix == "!" and final == "p":
                # DECSTR (Soft Terminal Reset)
                self.insert_mode = False
                self.auto_wrap = True
                self.cursor_visible = True
                self.app_cursor_keys = False
                self.scroll_top = 0
                self.scroll_bottom = self.rows - 1
                self._fg = ""
                self._bg = ""
                self._bold = False
                self._dim = False
                self._reverse = False
                self.pending_wrap = False
            return

        # Extract any CSI intermediate byte(s) (`0x20..0x2F`, e.g. space in `CSI 2 q` DECSCUSR)
        inter = ""
        while body and (0x20 <= ord(body[-1]) <= 0x2F):
            inter = body[-1] + inter
            body = body[:-1]
        if inter:
            # Ignore cursor-shape (`CSI Ps SP q`) and other intermediate sequences cleanly
            return

        # Parse standard integer parameters
        parts = body.split(";") if body else []
        nums: list[int] = []
        for p in parts:
            p_head = p.split(":", 1)[0].strip()
            nums.append(int(p_head) if p_head.isdigit() else 0)
        p0 = nums[0] if nums else 0
        p1 = nums[1] if len(nums) > 1 else 0

        if final == "m":
            self._handle_sgr(parts)
            return

        if final == "A":  # CUU
            n = max(1, p0)
            low = self.scroll_top if self.cy >= self.scroll_top else 0
            self.cy = max(low, self.cy - n)
            self.pending_wrap = False
        elif final == "B":  # CUD
            n = max(1, p0)
            high = self.scroll_bottom if self.cy <= self.scroll_bottom else self.rows - 1
            self.cy = min(high, self.cy + n)
            self.pending_wrap = False
        elif final == "C":  # CUF
            self.cx = min(self.cols - 1, self.cx + max(1, p0))
            self.pending_wrap = False
        elif final in ("D",):  # CUB
            self.cx = max(0, self.cx - max(1, p0))
            self.pending_wrap = False
        elif final == "I":  # CHT (Cursor Horizontal Forward Tabulation)
            tabs = max(1, p0)
            cur = self.cx
            for _ in range(tabs):
                cur = min(self.cols - 1, ((cur // 8) + 1) * 8)
            self.cx = cur
            self.pending_wrap = False
        elif final == "Z":  # CBT (Cursor Backward Tabulation — heavily used by BubbleTea/Ink line editor!)
            tabs = max(1, p0)
            cur = self.cx
            for _ in range(tabs):
                cur = ((cur - 1) // 8) * 8 if cur > 0 else 0
            self.cx = max(0, cur)
            self.pending_wrap = False
        elif final == "b":  # REP (Repeat Preceding Graphic Character)
            if self._last_ch and self._last_cp >= 32:
                rep_n = max(1, min(self.cols * 2, p0))
                for _ in range(rep_n):
                    self._put_printable(self._last_ch, self._last_cp)
        elif final in ("h", "l"):  # SM / RM (Standard Mode Set / Reset, e.g. Mode 4 IRM Insert Mode)
            enable = final == "h"
            for n_mode in nums:
                if n_mode == 4:
                    self.insert_mode = enable
        elif final == "E":  # CNL
            high = self.scroll_bottom if self.cy <= self.scroll_bottom else self.rows - 1
            self.cy = min(high, self.cy + max(1, p0))
            self.cx = 0
            self.pending_wrap = False
        elif final == "F":  # CPL
            low = self.scroll_top if self.cy >= self.scroll_top else 0
            self.cy = max(low, self.cy - max(1, p0))
            self.cx = 0
            self.pending_wrap = False
        elif final in ("G", "`"):  # CHA
            self.cx = max(0, min(self.cols - 1, (p0 or 1) - 1))
            self.pending_wrap = False
        elif final == "d":  # VPA
            self.cy = max(0, min(self.rows - 1, (p0 or 1) - 1))
            self.pending_wrap = False
        elif final in ("H", "f"):  # CUP / HVP
            self.cy = max(0, min(self.rows - 1, (p0 or 1) - 1))
            self.cx = max(0, min(self.cols - 1, (p1 or 1) - 1))
            self.pending_wrap = False
        elif final == "J":  # ED (Erase in Display)
            blank = self._erase_cell()
            if p0 == 0:
                row = self.grid[self.cy]
                self._clean_wide_overlap(row, self.cx)
                for x in range(self.cx, self.cols):
                    row[x] = blank
                for y in range(self.cy + 1, self.rows):
                    self.grid[y] = [blank for _ in range(self.cols)]
            elif p0 == 1:
                for y in range(0, self.cy):
                    self.grid[y] = [blank for _ in range(self.cols)]
                row = self.grid[self.cy]
                self._clean_wide_overlap(row, self.cx)
                for x in range(0, self.cx + 1):
                    row[x] = blank
            elif p0 == 2:
                if not self.alt_screen:
                    # Do NOT dump duplicate BubbleTea/Ink TUI full-frame repaints (which contain horizontal
                    # prompt rules `────────` or `? for shortcuts` / `esc to cancel`) into scrollback!
                    tail_txt = "\n".join(
                        "".join(c[0] for c in r).rstrip()
                        for r in self.grid[max(0, self.rows - 10) :]
                    )
                    is_tui_repaint = (
                        "────────────" in tail_txt
                        or "? for shortcuts" in tail_txt
                        or "esc to cancel" in tail_txt
                    )
                    if not is_tui_repaint:
                        last_non_empty = -1
                        for ry in range(self.rows - 1, -1, -1):
                            if any(c[0] != " " for c in self.grid[ry]):
                                last_non_empty = ry
                                break
                        for ry in range(0, last_non_empty + 1):
                            self.scrollback.append(self.grid[ry])
                            self.total_pushed_scrollback += 1
                            self.native_pushed_sb += 1
                self.grid = [[blank for _ in range(self.cols)] for _ in range(self.rows)]
            elif p0 == 3:
                self.scrollback.clear()
                self.native_pushed_sb = 0
                self.sb_epoch += 1
        elif final == "K":  # EL (Erase in Line)
            blank = self._erase_cell()
            row = self.grid[self.cy]
            if p0 == 0:
                self._clean_wide_overlap(row, self.cx)
                for x in range(self.cx, self.cols):
                    row[x] = blank
            elif p0 == 1:
                self._clean_wide_overlap(row, self.cx)
                for x in range(0, self.cx + 1):
                    row[x] = blank
            elif p0 == 2:
                self.grid[self.cy] = [blank for _ in range(self.cols)]
        elif final == "L":  # IL (Insert Lines)
            if self.scroll_top <= self.cy <= self.scroll_bottom:
                self._scroll_region_down(self.cy, self.scroll_bottom, max(1, p0))
            self.pending_wrap = False
        elif final == "M":  # DL (Delete Lines)
            if self.scroll_top <= self.cy <= self.scroll_bottom:
                self._scroll_region_up(self.cy, self.scroll_bottom, max(1, p0), save_history=False)
            self.pending_wrap = False
        elif final == "@":  # ICH (Insert Blank Characters)
            n = max(1, min(self.cols - self.cx, p0))
            blank = self._erase_cell()
            row = self.grid[self.cy]
            self._clean_wide_overlap(row, self.cx)
            for _ in range(n):
                row.pop()
                row.insert(self.cx, blank)
            self._clean_wide_overlap(row, self.cols - 1)
            self.pending_wrap = False
        elif final == "P":  # DCH (Delete Characters)
            n = max(1, min(self.cols - self.cx, p0))
            blank = self._erase_cell()
            row = self.grid[self.cy]
            self._clean_wide_overlap(row, self.cx)
            for _ in range(n):
                row.pop(self.cx)
                row.append(blank)
            self.pending_wrap = False
        elif final == "X":  # ECH (Erase Characters)
            n = max(1, min(self.cols - self.cx, p0))
            blank = self._erase_cell()
            row = self.grid[self.cy]
            for x in range(self.cx, self.cx + n):
                self._clean_wide_overlap(row, x)
                row[x] = blank
            self.pending_wrap = False
        elif final == "S":  # SU (Scroll Up)
            self._scroll_region_up(self.scroll_top, self.scroll_bottom, max(1, p0), save_history=False)
        elif final == "T":  # SD (Scroll Down)
            self._scroll_region_down(self.scroll_top, self.scroll_bottom, max(1, p0))
        elif final == "r":  # DECSTBM (Set Top and Bottom Margins)
            top = max(0, (p0 or 1) - 1)
            bot = min(self.rows - 1, (p1 - 1) if p1 > 0 else (self.rows - 1))
            if top < bot:
                self.scroll_top = top
                self.scroll_bottom = bot
            else:
                self.scroll_top = 0
                self.scroll_bottom = self.rows - 1
            self.cx = 0
            self.cy = 0
            self.pending_wrap = False
        elif final == "s":
            self._save_cursor()
        elif final == "u":
            self._restore_cursor()
        elif final == "n":  # DSR
            if p0 == 6:
                self._replies.append(f"\x1b[{self.cy + 1};{self.cx + 1}R".encode("ascii"))
            elif p0 == 5:
                self._replies.append(b"\x1b[0n")

    def _handle_sgr(self, raw_parts: list[str]) -> None:
        if not raw_parts:
            self._fg = ""
            self._bg = ""
            self._bold = False
            self._dim = False
            self._reverse = False
            return

        i = 0
        n = len(raw_parts)
        while i < n:
            tok = raw_parts[i].strip()
            # Support colon-separated SGR subparams like `38:5:208` or `38:2::255:128:0` or `4:3`
            if ":" in tok:
                subs = [int(x) if x.isdigit() else 0 for x in tok.split(":")]
                head = subs[0]
                if head in (38, 48) and len(subs) >= 3:
                    color_hex = ""
                    if subs[1] == 5:
                        color_hex = _XTERM_256[max(0, min(255, subs[2]))]
                    elif subs[1] == 2:
                        rgb = subs[-3:] if len(subs) >= 5 else [0, 0, 0]
                        r, g, b = (max(0, min(255, c)) for c in rgb)
                        color_hex = f"#{r:02x}{g:02x}{b:02x}"
                    if color_hex:
                        if head == 38:
                            self._fg = color_hex
                        else:
                            self._bg = color_hex
                elif head == 0:
                    self._fg = ""
                    self._bg = ""
                    self._bold = False
                    self._dim = False
                    self._reverse = False
                i += 1
                continue

            code = int(tok) if tok.isdigit() else 0
            if code == 0:
                self._fg = ""
                self._bg = ""
                self._bold = False
                self._dim = False
                self._reverse = False
            elif code == 1:
                self._bold = True
                self._dim = False
            elif code == 2:
                self._dim = True
                self._bold = False
            elif code == 7:
                self._reverse = True
            elif code == 22:
                self._bold = False
                self._dim = False
            elif code == 27:
                self._reverse = False
            elif 30 <= code <= 37:
                idx = (code - 30) + (8 if self._bold else 0)
                self._fg = _ANSI_16[idx]
            elif code == 39:
                self._fg = ""
            elif 40 <= code <= 47:
                self._bg = _ANSI_16[code - 40]
            elif code == 49:
                self._bg = ""
            elif 90 <= code <= 97:
                self._fg = _ANSI_16[8 + (code - 90)]
            elif 100 <= code <= 107:
                self._bg = _ANSI_16[8 + (code - 100)]
            elif code in (38, 48):
                is_fg = code == 38
                if i + 2 < n and raw_parts[i + 1].strip() == "5":
                    c_idx = int(raw_parts[i + 2].strip()) if raw_parts[i + 2].strip().isdigit() else 0
                    hex_c = _XTERM_256[max(0, min(255, c_idx))]
                    if is_fg:
                        self._fg = hex_c
                    else:
                        self._bg = hex_c
                    i += 3
                    continue
                if i + 4 < n and raw_parts[i + 1].strip() == "2":
                    r = int(raw_parts[i + 2].strip()) if raw_parts[i + 2].strip().isdigit() else 0
                    g = int(raw_parts[i + 3].strip()) if raw_parts[i + 3].strip().isdigit() else 0
                    b = int(raw_parts[i + 4].strip()) if raw_parts[i + 4].strip().isdigit() else 0
                    r, g, b = max(0, min(255, r)), max(0, min(255, g)), max(0, min(255, b))
                    hex_c = f"#{r:02x}{g:02x}{b:02x}"
                    if is_fg:
                        self._fg = hex_c
                    else:
                        self._bg = hex_c
                    i += 5
                    continue
            i += 1

    def find_scroll_offset_for_anchors(self, anchors: list[tuple[int, str]]) -> int | None:
        """Locate the best matching `(screen_y, normalized_phrase)` in `scrollback + grid` (scanning newest first)
        and return the `scroll_offset` that keeps that line anchored at `screen_y`.
        """
        sb_len = len(self.scrollback)
        if sb_len <= 0 or not anchors:
            return None

        def _norm_row(row: list[VTCell]) -> str:
            raw = "".join(c[0] for c in row if c[0] != WIDE_CONT)
            low = raw.lower().replace("(ctrl+o to expand)", " ").replace("(ctrl+o to collapse)", " ")
            if "─── ↑ full" in low or "────────" in low or "? for shortcuts" in low:
                return ""
            words = "".join(ch if (ch.isalnum() or ch == " ") else " " for ch in low).split()
            return " ".join(words)

        combined_norms = [_norm_row(r) for r in self.scrollback] + [_norm_row(r) for r in self.grid]
        total = len(combined_norms)
        for screen_y, phrase in anchors:
            if not phrase:
                continue
            for idx in range(total - 1, -1, -1):
                cur_n = combined_norms[idx]
                if not cur_n:
                    continue
                pair_n = f"{cur_n} {combined_norms[idx + 1]}" if (idx + 1 < total and combined_norms[idx + 1]) else cur_n
                if phrase in pair_n:
                    match_i = idx if (phrase in cur_n or cur_n.startswith(phrase[:10])) else min(total - 1, idx + 1)
                    off = total - self.rows - match_i + int(screen_y)
                    return max(0, min(sb_len, off))
        return None

    def export_viewport_rle(self, scroll_offset: int = 0) -> tuple[list[RowRuns], int]:
        """Return (rle_rows, clamped_scroll_offset) for fast <0.4ms socket serialization."""
        sb_len = len(self.scrollback)
        off = 0 if self.alt_screen else max(0, min(sb_len, int(scroll_offset)))
        if off == 0:
            view_rows = self.grid
        else:
            # Slice across scrollback + grid
            sb_list = list(self.scrollback)
            combined = sb_list + self.grid
            end_idx = len(combined) - off
            start_idx = max(0, end_idx - self.rows)
            view_rows = combined[start_idx:end_idx]

        rle_out: list[RowRuns] = []
        for row in view_rows:
            runs: RowRuns = []
            cur_chars: list[str] = []
            cur_fg = ""
            cur_bg = ""
            cur_flag = -1
            for ch, fg, bg, flag in row:
                if ch == WIDE_CONT:
                    continue
                if cur_flag == -1:
                    cur_chars = [ch]
                    cur_fg, cur_bg, cur_flag = fg, bg, flag
                elif fg == cur_fg and bg == cur_bg and flag == cur_flag:
                    cur_chars.append(ch)
                else:
                    runs.append(["".join(cur_chars), cur_fg, cur_bg, cur_flag])
                    cur_chars = [ch]
                    cur_fg, cur_bg, cur_flag = fg, bg, flag
            if cur_chars:
                runs.append(["".join(cur_chars), cur_fg, cur_bg, cur_flag])
            rle_out.append(runs)
        return rle_out, off

    def render_full_ansi(self) -> bytes:
        """Serialize current live screen + cursor state to ANSI bytes (for attaching a detached Terminal window)."""
        from .ansi import RESET, hex_to_rgb

        parts: list[str] = ["\x1b[2J\x1b[H"]
        if self.bracketed_paste:
            parts.append("\x1b[?2004h")
        if self.app_cursor_keys:
            parts.append("\x1b[?1h")
        for y, row in enumerate(self.grid):
            parts.append(f"\x1b[{y + 1};1H")
            cur_fg = ""
            cur_bg = ""
            cur_flag = -1
            for ch, fg, bg, flag in row:
                if ch == WIDE_CONT:
                    continue
                if flag != cur_flag or fg != cur_fg or bg != cur_bg:
                    mod = ";1" if flag == 1 else (";2" if flag == 2 else "")
                    r1, g1, b1 = hex_to_rgb(fg)
                    r2, g2, b2 = hex_to_rgb(bg)
                    parts.append(f"\x1b[0{mod};38;2;{r1};{g1};{b1};48;2;{r2};{g2};{b2}m")
                    cur_fg, cur_bg, cur_flag = fg, bg, flag
                parts.append(ch)
            parts.append(RESET)
        parts.append(f"\x1b[{self.cy + 1};{self.cx + 1}H")
        parts.append("\x1b[?25h" if self.cursor_visible else "\x1b[?25l")
        return "".join(parts).encode("utf-8")
