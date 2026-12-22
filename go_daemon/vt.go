package main

import (
	"bytes"
	"fmt"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"
)

const (
	defaultFG = "#e2e8f0"
	defaultBG = "#131d31"
	wideContS = "\x00"
)

var ansi16 = [16]string{
	"#1e293b", // 0 black
	"#f87171", // 1 red
	"#34d399", // 2 green
	"#fbbf24", // 3 yellow
	"#60a5fa", // 4 blue
	"#c084fc", // 5 magenta
	"#22d3ee", // 6 cyan
	"#cbd5e1", // 7 white
	"#64748b", // 8 bright black
	"#fca5a5", // 9 bright red
	"#6ee7b7", // 10 bright green
	"#fde68a", // 11 bright yellow
	"#93c5fd", // 12 bright blue
	"#e879f9", // 13 bright magenta
	"#67e8f9", // 14 bright cyan
	"#f8fafc", // 15 bright white
}

var xterm256 [256]string

func init() {
	for i := 0; i < 16; i++ {
		xterm256[i] = ansi16[i]
	}
	levels := [6]int{0, 95, 135, 175, 215, 255}
	idx := 16
	for _, r := range levels {
		for _, g := range levels {
			for _, b := range levels {
				xterm256[idx] = fmt.Sprintf("#%02x%02x%02x", r, g, b)
				idx++
			}
		}
	}
	for i := 0; i < 24; i++ {
		v := 8 + i*10
		xterm256[idx] = fmt.Sprintf("#%02x%02x%02x", v, v, v)
		idx++
	}
}

type VTCell struct {
	Ch   string
	FG   string
	BG   string
	Flag int // 0=normal, 1=bold, 2=dim
}

func blankCell() VTCell {
	return VTCell{Ch: " ", FG: defaultFG, BG: defaultBG, Flag: 0}
}

type savedCursor struct {
	cx, cy      int
	pendingWrap bool
	fg, bg      string
	bold, dim   bool
	reverse     bool
}

type sbRun struct {
	Text string
	FG   string
	BG   string
	Flag int
}

type VTScreen struct {
	Cols                  int
	Rows                  int
	ScrollbackLimit       int
	scrollback            [][]sbRun
	sbHead                int // ring buffer head index when len == ScrollbackLimit
	TotalPushedScrollback int
	NativePushedSB        int
	SBEpoch               int
	LastClearAt           time.Time

	Grid             [][]VTCell
	savedPrimaryGrid [][]VTCell
	savedPrimaryCX   int
	savedPrimaryCY   int
	savedPrimaryPW   bool

	CX          int
	CY          int
	PendingWrap bool

	ScrollTop    int
	ScrollBottom int

	fg      string
	bg      string
	bold    bool
	dim     bool
	reverse bool

	saved savedCursor

	AltScreen        bool
	AutoWrap         bool
	InsertMode       bool
	CursorVisible    bool
	lastRune         rune
	stableCX         int
	stableCY         int
	lastCursorVisAt  time.Time
	AppCursorKeys    bool
	BracketedPaste   bool
	MouseTracking    bool
	Title            string

	utf8Tail []byte
	state    int
	escBuf   strings.Builder
	replies  bytes.Buffer
	Seq      int
}

const (
	stGround = iota
	stEsc
	stCSI
	stOSC
	stOSCEsc
	stDCS
	stDCSEsc
	stCharset
)

func NewVTScreen(cols, rows, scrollbackLimit int) *VTScreen {
	c := maxInt(10, cols)
	r := maxInt(4, rows)
	if scrollbackLimit <= 0 {
		scrollbackLimit = 12000
	}
	vt := &VTScreen{
		Cols:            c,
		Rows:            r,
		ScrollbackLimit: scrollbackLimit,
		Grid:            makeGrid(c, r),
		ScrollTop:       0,
		ScrollBottom:    r - 1,
		AutoWrap:        true,
		CursorVisible:   true,
		lastCursorVisAt: time.Now(),
		Seq:             1,
	}
	return vt
}

func makeGrid(cols, rows int) [][]VTCell {
	b := blankCell()
	g := make([][]VTCell, rows)
	for y := 0; y < rows; y++ {
		row := make([]VTCell, cols)
		for x := 0; x < cols; x++ {
			row[x] = b
		}
		g[y] = row
	}
	return g
}

func makeBlankRow(cols int, cell VTCell) []VTCell {
	row := make([]VTCell, cols)
	for x := 0; x < cols; x++ {
		row[x] = cell
	}
	return row
}

func cloneRow(r []VTCell) []VTCell {
	out := make([]VTCell, len(r))
	copy(out, r)
	return out
}

func encodeCellsToSBRuns(row []VTCell) []sbRun {
	end := len(row)
	for end > 0 {
		c := row[end-1]
		if c.Ch == " " && c.FG == defaultFG && c.BG == defaultBG && c.Flag == 0 {
			end--
		} else {
			break
		}
	}
	if end == 0 {
		return nil
	}
	var runs []sbRun
	var cur strings.Builder
	curFG, curBG, curFlag := "", "", -1
	for i := 0; i < end; i++ {
		c := row[i]
		if c.Ch == wideContS {
			continue
		}
		if curFlag == -1 {
			cur.WriteString(c.Ch)
			curFG, curBG, curFlag = c.FG, c.BG, c.Flag
		} else if c.FG == curFG && c.BG == curBG && c.Flag == curFlag {
			cur.WriteString(c.Ch)
		} else {
			runs = append(runs, sbRun{Text: cur.String(), FG: curFG, BG: curBG, Flag: curFlag})
			cur.Reset()
			cur.WriteString(c.Ch)
			curFG, curBG, curFlag = c.FG, c.BG, c.Flag
		}
	}
	if curFlag != -1 {
		runs = append(runs, sbRun{Text: cur.String(), FG: curFG, BG: curBG, Flag: curFlag})
	}
	return runs
}

func decodeSBRunsToCells(runs []sbRun, cols int) []VTCell {
	b := blankCell()
	row := make([]VTCell, 0, cols)
	for _, run := range runs {
		fg := run.FG
		if fg == "" {
			fg = defaultFG
		}
		bg := run.BG
		if bg == "" {
			bg = defaultBG
		}
		fl := run.Flag
		for _, r := range run.Text {
			if len(row) >= cols {
				break
			}
			if isZeroWidthRune(r) {
				continue
			}
			w := runeWidth(r)
			if w <= 0 {
				continue
			}
			if w == 2 {
				if len(row)+1 >= cols {
					row = append(row, b)
					break
				}
				if isColorEmoji(r) {
					sub := "•"
					if s, ok := emojiMonoMap[r]; ok {
						sub = s
					}
					row = append(row,
						VTCell{Ch: sub, FG: fg, BG: bg, Flag: fl},
						VTCell{Ch: " ", FG: fg, BG: bg, Flag: fl},
					)
				} else {
					row = append(row,
						VTCell{Ch: string(r), FG: fg, BG: bg, Flag: fl},
						VTCell{Ch: wideContS, FG: fg, BG: bg, Flag: fl},
					)
				}
			} else {
				row = append(row, VTCell{Ch: normalizeCellGlyph(r), FG: fg, BG: bg, Flag: fl})
			}
		}
	}
	for len(row) < cols {
		row = append(row, b)
	}
	if len(row) > cols {
		row = row[:cols]
	}
	return row
}

func encodeCellsToRLEAny(row []VTCell) [][4]any {
	runs := make([][4]any, 0, 8)
	var curText strings.Builder
	curFG := ""
	curBG := ""
	curFlag := -1
	for _, c := range row {
		if c.Ch == wideContS {
			continue
		}
		if curFlag == -1 {
			curText.WriteString(c.Ch)
			curFG, curBG, curFlag = c.FG, c.BG, c.Flag
		} else if c.FG == curFG && c.BG == curBG && c.Flag == curFlag {
			curText.WriteString(c.Ch)
		} else {
			runs = append(runs, [4]any{curText.String(), curFG, curBG, curFlag})
			curText.Reset()
			curText.WriteString(c.Ch)
			curFG, curBG, curFlag = c.FG, c.BG, c.Flag
		}
	}
	if curFlag != -1 {
		runs = append(runs, [4]any{curText.String(), curFG, curBG, curFlag})
	}
	return runs
}

func (vt *VTScreen) ScrollbackLen() int {
	return len(vt.scrollback)
}

func (vt *VTScreen) pushScrollback(row []VTCell) {
	enc := encodeCellsToSBRuns(row)
	if len(vt.scrollback) < vt.ScrollbackLimit {
		vt.scrollback = append(vt.scrollback, enc)
	} else {
		vt.scrollback[vt.sbHead] = enc
		vt.sbHead = (vt.sbHead + 1) % vt.ScrollbackLimit
	}
	vt.TotalPushedScrollback++
	vt.NativePushedSB++
}

func (vt *VTScreen) popScrollbackTail() ([]VTCell, bool) {
	n := len(vt.scrollback)
	if n == 0 {
		return nil, false
	}
	var last []sbRun
	if n < vt.ScrollbackLimit || vt.sbHead == 0 {
		last = vt.scrollback[n-1]
		vt.scrollback = vt.scrollback[:n-1]
	} else {
		ordered := vt.orderedScrollback()
		last = ordered[len(ordered)-1]
		vt.scrollback = ordered[:len(ordered)-1]
		vt.sbHead = 0
	}
	return decodeSBRunsToCells(last, vt.Cols), true
}

func (vt *VTScreen) clearScrollback() {
	vt.scrollback = vt.scrollback[:0]
	vt.sbHead = 0
	vt.NativePushedSB = 0
	vt.SBEpoch++
	vt.LastClearAt = time.Now()
}

// PrependRLEHistoryRows prepends (or replaces when replaceAll=true) transcript RLE rows
// (`[[text, fg, bg, flag], ...]`) in VT scrollback (capped to ScrollbackLimit).
func (vt *VTScreen) PrependRLEHistoryRows(rleRows [][][]any, replaceAll bool) int {
	if len(rleRows) == 0 {
		return len(vt.scrollback)
	}
	parsed := make([][]sbRun, 0, len(rleRows))
	for _, runs := range rleRows {
		var rowRuns []sbRun
		for _, run := range runs {
			if len(run) < 4 {
				continue
			}
			txt, _ := run[0].(string)
			if txt == "" {
				continue
			}
			fg, _ := run[1].(string)
			if fg == "" {
				fg = defaultFG
			}
			bg, _ := run[2].(string)
			if bg == "" {
				bg = defaultBG
			}
			fl := jsonInt(run[3], 0)
			rowRuns = append(rowRuns, sbRun{Text: txt, FG: fg, BG: bg, Flag: fl})
		}
		// Trim trailing pure-default whitespace run
		if n := len(rowRuns); n > 0 {
			last := &rowRuns[n-1]
			if last.FG == defaultFG && last.BG == defaultBG && last.Flag == 0 {
				trimmed := strings.TrimRight(last.Text, " ")
				if trimmed == "" {
					rowRuns = rowRuns[:n-1]
				} else {
					last.Text = trimmed
				}
			}
		}
		parsed = append(parsed, rowRuns)
	}

	var combined [][]sbRun
	if replaceAll {
		combined = parsed
	} else {
		existing := vt.orderedScrollback()
		combined = make([][]sbRun, 0, len(parsed)+len(existing))
		combined = append(combined, parsed...)
		combined = append(combined, existing...)
	}
	if len(combined) > vt.ScrollbackLimit {
		combined = combined[len(combined)-vt.ScrollbackLimit:]
	}
	vt.scrollback = combined
	vt.sbHead = 0
	vt.Seq++
	return len(vt.scrollback)
}

func (vt *VTScreen) orderedScrollback() [][]sbRun {
	n := len(vt.scrollback)
	if n == 0 {
		return nil
	}
	if vt.sbHead == 0 {
		return vt.scrollback
	}
	out := make([][]sbRun, n)
	firstPart := n - vt.sbHead
	copy(out[:firstPart], vt.scrollback[vt.sbHead:])
	copy(out[firstPart:], vt.scrollback[:vt.sbHead])
	return out
}

func (vt *VTScreen) getScrollbackAt(logicalIdx int) []sbRun {
	n := len(vt.scrollback)
	if logicalIdx < 0 || logicalIdx >= n {
		return nil
	}
	phys := (vt.sbHead + logicalIdx) % n
	return vt.scrollback[phys]
}

func (vt *VTScreen) eraseCell() VTCell {
	effBG := vt.bg
	if vt.reverse {
		effBG = vt.fg
		if effBG == "" {
			effBG = defaultFG
		}
	} else if effBG == "" {
		effBG = defaultBG
	}
	return VTCell{Ch: " ", FG: defaultFG, BG: effBG, Flag: 0}
}

func (vt *VTScreen) activeStyle() (string, string, int) {
	fg := vt.fg
	if fg == "" {
		fg = defaultFG
	}
	bg := vt.bg
	if bg == "" {
		bg = defaultBG
	}
	if vt.reverse {
		fg, bg = bg, fg
	}
	flag := 0
	if vt.bold {
		flag = 1
	} else if vt.dim {
		flag = 2
	}
	return fg, bg, flag
}

func (vt *VTScreen) PopReplies() []byte {
	if vt.replies.Len() == 0 {
		return nil
	}
	out := make([]byte, vt.replies.Len())
	copy(out, vt.replies.Bytes())
	vt.replies.Reset()
	return out
}

func (vt *VTScreen) Resize(newCols, newRows int) {
	newCols = maxInt(10, newCols)
	newRows = maxInt(4, newRows)
	if newCols == vt.Cols && newRows == vt.Rows {
		return
	}

	oldCols := vt.Cols
	oldRows := vt.Rows
	b := blankCell()

	resizedRows := make([][]VTCell, len(vt.Grid))
	for i, r := range vt.Grid {
		if newCols >= len(r) {
			nr := make([]VTCell, newCols)
			copy(nr, r)
			for x := len(r); x < newCols; x++ {
				nr[x] = b
			}
			resizedRows[i] = nr
		} else {
			nr := cloneRow(r[:newCols])
			if newCols > 0 && nr[newCols-1].Ch != wideContS && newCols < len(r) && r[newCols].Ch == wideContS {
				nr[newCols-1] = b
			}
			resizedRows[i] = nr
		}
	}

	if !vt.AltScreen {
		if newRows < oldRows {
			dropTop := maxInt(0, minInt(oldRows-newRows, (vt.CY+1)-newRows))
			for i := 0; i < dropTop; i++ {
				vt.pushScrollback(resizedRows[i])
			}
			kept := make([][]VTCell, 0, newRows)
			end := minInt(len(resizedRows), dropTop+newRows)
			kept = append(kept, resizedRows[dropTop:end]...)
			for len(kept) < newRows {
				kept = append(kept, makeBlankRow(newCols, b))
			}
			vt.Grid = kept
			vt.CY = maxInt(0, minInt(newRows-1, vt.CY-dropTop))
		} else {
			need := newRows - oldRows
			pull := minInt(need, vt.ScrollbackLen())
			pulled := make([][]VTCell, pull)
			for i := pull - 1; i >= 0; i-- {
				sr, _ := vt.popScrollbackTail()
				if len(sr) < newCols {
					nr := make([]VTCell, newCols)
					copy(nr, sr)
					for x := len(sr); x < newCols; x++ {
						nr[x] = b
					}
					sr = nr
				} else {
					sr = cloneRow(sr[:newCols])
				}
				pulled[i] = sr
			}
			newGrid := make([][]VTCell, 0, newRows)
			newGrid = append(newGrid, pulled...)
			newGrid = append(newGrid, resizedRows...)
			for len(newGrid) < newRows {
				newGrid = append(newGrid, makeBlankRow(newCols, b))
			}
			vt.Grid = newGrid
			vt.CY = minInt(newRows-1, vt.CY+pull)
		}
	} else {
		if newRows < oldRows {
			vt.Grid = resizedRows[:newRows]
		} else {
			for len(resizedRows) < newRows {
				resizedRows = append(resizedRows, makeBlankRow(newCols, b))
			}
			vt.Grid = resizedRows
		}
		vt.CY = minInt(newRows-1, vt.CY)
	}

	_ = oldCols
	vt.Cols = newCols
	vt.Rows = newRows
	vt.CX = minInt(newCols-1, vt.CX)
	vt.stableCX = minInt(newCols-1, vt.stableCX)
	vt.stableCY = minInt(newRows-1, vt.stableCY)
	vt.PendingWrap = false
	vt.ScrollTop = 0
	vt.ScrollBottom = newRows - 1
	vt.Seq++
}

func (vt *VTScreen) latchVisibleCursor() {
	if vt.CursorVisible {
		vt.stableCX = vt.CX
		vt.stableCY = vt.CY
		vt.lastCursorVisAt = time.Now()
	}
}

func (vt *VTScreen) EffectiveCursor() (int, int, bool) {
	if vt.CursorVisible {
		return vt.CX, vt.CY, true
	}
	if !vt.lastCursorVisAt.IsZero() && time.Since(vt.lastCursorVisAt) < 140*time.Millisecond {
		return vt.stableCX, vt.stableCY, true
	}
	return vt.CX, vt.CY, false
}

func (vt *VTScreen) Feed(data []byte) {
	if len(data) == 0 {
		return
	}
	buf := data
	if len(vt.utf8Tail) > 0 {
		combined := make([]byte, len(vt.utf8Tail)+len(data))
		copy(combined, vt.utf8Tail)
		copy(combined[len(vt.utf8Tail):], data)
		vt.utf8Tail = vt.utf8Tail[:0]
		buf = combined
	}

	i := 0
	for i < len(buf) {
		r, sz := utf8.DecodeRune(buf[i:])
		if r == utf8.RuneError && sz == 1 {
			// Check if incomplete multi-byte UTF-8 sequence sits at the very end of chunk
			if !utf8.FullRune(buf[i:]) && (len(buf)-i) < utf8.UTFMax {
				vt.utf8Tail = append(vt.utf8Tail[:0], buf[i:]...)
				break
			}
			r = '\uFFFD'
		}
		vt.stepRune(r)
		i += sz
	}
	vt.latchVisibleCursor()
	vt.Seq++
}

func (vt *VTScreen) stepRune(r rune) {
	switch vt.state {
	case stGround:
		switch {
		case r == 0x1b:
			vt.state = stEsc
			vt.escBuf.Reset()
		case r == '\r':
			vt.CX = 0
			vt.PendingWrap = false
		case r == '\n' || r == '\v' || r == '\f':
			vt.linefeed()
		case r == '\b':
			if vt.PendingWrap {
				vt.PendingWrap = false
			} else if vt.CX > 0 {
				vt.CX--
			}
		case r == '\t':
			vt.PendingWrap = false
			vt.CX = minInt(vt.Cols-1, ((vt.CX/8)+1)*8)
		case r < 32 || r == 0x7F:
			return
		default:
			vt.putPrintable(r)
		}

	case stEsc:
		switch r {
		case '[':
			vt.state = stCSI
			vt.escBuf.Reset()
		case ']':
			vt.state = stOSC
			vt.escBuf.Reset()
		case 'P', 'X', '^', '_':
			vt.state = stDCS
			vt.escBuf.Reset()
		case '(', ')', '*', '+':
			vt.state = stCharset
		case '7':
			vt.saveCursor()
			vt.state = stGround
		case '8':
			vt.restoreCursor()
			vt.state = stGround
		case 'D':
			vt.linefeed()
			vt.state = stGround
		case 'E':
			vt.CX = 0
			vt.PendingWrap = false
			vt.linefeed()
			vt.state = stGround
		case 'M':
			vt.reverseIndex()
			vt.state = stGround
		case 'c':
			vt.fullReset()
			vt.state = stGround
		default:
			vt.state = stGround
		}

	case stCharset:
		vt.state = stGround

	case stCSI:
		switch {
		case r == 0x1b:
			vt.state = stEsc
			vt.escBuf.Reset()
		case r == '\r':
			vt.CX = 0
			vt.PendingWrap = false
		case r == '\n' || r == '\v' || r == '\f':
			vt.linefeed()
		case r >= 0x40 && r <= 0x7E:
			raw := vt.escBuf.String()
			vt.escBuf.Reset()
			vt.state = stGround
			vt.handleCSI(raw, r)
		default:
			if vt.escBuf.Len() < 256 {
				vt.escBuf.WriteRune(r)
			} else {
				vt.escBuf.Reset()
				vt.state = stGround
			}
		}

	case stOSC:
		if r == 0x07 {
			osc := vt.escBuf.String()
			vt.escBuf.Reset()
			vt.state = stGround
			vt.handleOSC(osc)
		} else if r == 0x1b {
			vt.state = stOSCEsc
		} else if vt.escBuf.Len() < 2048 {
			vt.escBuf.WriteRune(r)
		}

	case stOSCEsc:
		if r == '\\' {
			osc := vt.escBuf.String()
			vt.escBuf.Reset()
			vt.state = stGround
			vt.handleOSC(osc)
		} else {
			vt.escBuf.Reset()
			if r == '[' {
				vt.state = stCSI
			} else if r == ']' {
				vt.state = stOSC
			} else {
				vt.state = stGround
			}
		}

	case stDCS:
		if r == 0x07 {
			vt.escBuf.Reset()
			vt.state = stGround
		} else if r == 0x1b {
			vt.state = stDCSEsc
		}

	case stDCSEsc:
		if r == '\\' {
			vt.escBuf.Reset()
			vt.state = stGround
		} else {
			vt.state = stDCS
		}
	}
}

func (vt *VTScreen) cleanWideOverlap(row []VTCell, x int) {
	if x < 0 || x >= vt.Cols {
		return
	}
	b := vt.eraseCell()
	if row[x].Ch == wideContS {
		row[x] = b
		if x > 0 {
			row[x-1] = b
		}
	} else if x+1 < vt.Cols && row[x+1].Ch == wideContS {
		row[x+1] = b
	}
}

func (vt *VTScreen) putPrintable(r rune) {
	if isZeroWidthRune(r) {
		return
	}
	w := runeWidth(r)
	if w <= 0 {
		return
	}

	isEmoji := isColorEmoji(r) && w == 2
	var monoSub string
	if isEmoji {
		if sub, ok := emojiMonoMap[r]; ok {
			monoSub = sub
		} else {
			monoSub = "•"
		}
	} else {
		monoSub = normalizeCellGlyph(r)
	}
	vt.lastRune = r

	if vt.PendingWrap {
		if vt.AutoWrap {
			vt.CX = 0
			vt.PendingWrap = false
			vt.linefeed()
		} else {
			vt.PendingWrap = false
		}
	}

	if w == 2 && vt.CX == vt.Cols-1 {
		rowCur := vt.Grid[vt.CY]
		vt.cleanWideOverlap(rowCur, vt.CX)
		rowCur[vt.CX] = vt.eraseCell()
		if vt.AutoWrap {
			vt.CX = 0
			vt.linefeed()
		} else {
			return
		}
	}

	fg, bg, flag := vt.activeStyle()
	row := vt.Grid[vt.CY]

	if vt.InsertMode {
		b := vt.eraseCell()
		vt.cleanWideOverlap(row, vt.CX)
		shift := minInt(w, vt.Cols-vt.CX)
		if shift > 0 {
			copy(row[vt.CX+shift:], row[vt.CX:vt.Cols-shift])
			for k := 0; k < shift; k++ {
				row[vt.CX+k] = b
			}
			vt.cleanWideOverlap(row, vt.Cols-1)
		}
	}

	if w == 2 {
		if vt.CX+1 >= vt.Cols {
			return
		}
		vt.cleanWideOverlap(row, vt.CX)
		vt.cleanWideOverlap(row, vt.CX+1)
		if isEmoji {
			row[vt.CX] = VTCell{Ch: monoSub, FG: fg, BG: bg, Flag: flag}
			row[vt.CX+1] = VTCell{Ch: " ", FG: fg, BG: bg, Flag: flag}
		} else {
			row[vt.CX] = VTCell{Ch: string(r), FG: fg, BG: bg, Flag: flag}
			row[vt.CX+1] = VTCell{Ch: wideContS, FG: fg, BG: bg, Flag: flag}
		}
		if vt.CX+2 >= vt.Cols {
			vt.CX = vt.Cols - 1
			vt.PendingWrap = vt.AutoWrap
		} else {
			vt.CX += 2
		}
	} else {
		vt.cleanWideOverlap(row, vt.CX)
		row[vt.CX] = VTCell{Ch: monoSub, FG: fg, BG: bg, Flag: flag}
		if vt.CX+1 >= vt.Cols {
			vt.CX = vt.Cols - 1
			vt.PendingWrap = vt.AutoWrap
		} else {
			vt.CX++
		}
	}
}

func (vt *VTScreen) scrollRegionUp(top, bot, count int, saveHistory bool) {
	top = maxInt(0, minInt(vt.Rows-1, top))
	bot = maxInt(top, minInt(vt.Rows-1, bot))
	n := maxInt(1, minInt(bot-top+1, count))
	b := vt.eraseCell()
	for k := 0; k < n; k++ {
		popped := vt.Grid[top]
		if saveHistory && !vt.AltScreen && top == 0 {
			vt.pushScrollback(popped)
		}
		copy(vt.Grid[top:bot], vt.Grid[top+1:bot+1])
		vt.Grid[bot] = makeBlankRow(vt.Cols, b)
	}
}

func (vt *VTScreen) scrollRegionDown(top, bot, count int) {
	top = maxInt(0, minInt(vt.Rows-1, top))
	bot = maxInt(top, minInt(vt.Rows-1, bot))
	n := maxInt(1, minInt(bot-top+1, count))
	b := vt.eraseCell()
	for k := 0; k < n; k++ {
		copy(vt.Grid[top+1:bot+1], vt.Grid[top:bot])
		vt.Grid[top] = makeBlankRow(vt.Cols, b)
	}
}

func (vt *VTScreen) linefeed() {
	vt.PendingWrap = false
	if vt.CY == vt.ScrollBottom {
		vt.scrollRegionUp(vt.ScrollTop, vt.ScrollBottom, 1, vt.ScrollTop == 0)
	} else if vt.CY+1 < vt.Rows {
		vt.CY++
	}
}

func (vt *VTScreen) reverseIndex() {
	vt.PendingWrap = false
	if vt.CY == vt.ScrollTop {
		vt.scrollRegionDown(vt.ScrollTop, vt.ScrollBottom, 1)
	} else if vt.CY > 0 {
		vt.CY--
	}
}

func (vt *VTScreen) saveCursor() {
	vt.saved = savedCursor{
		cx:          vt.CX,
		cy:          vt.CY,
		pendingWrap: vt.PendingWrap,
		fg:          vt.fg,
		bg:          vt.bg,
		bold:        vt.bold,
		dim:         vt.dim,
		reverse:     vt.reverse,
	}
}

func (vt *VTScreen) restoreCursor() {
	vt.CX = maxInt(0, minInt(vt.Cols-1, vt.saved.cx))
	vt.CY = maxInt(0, minInt(vt.Rows-1, vt.saved.cy))
	vt.PendingWrap = vt.saved.pendingWrap
	vt.fg = vt.saved.fg
	vt.bg = vt.saved.bg
	vt.bold = vt.saved.bold
	vt.dim = vt.saved.dim
	vt.reverse = vt.saved.reverse
}

func (vt *VTScreen) fullReset() {
	vt.AltScreen = false
	vt.savedPrimaryGrid = nil
	vt.clearScrollback()
	vt.Grid = makeGrid(vt.Cols, vt.Rows)
	vt.CX = 0
	vt.CY = 0
	vt.PendingWrap = false
	vt.ScrollTop = 0
	vt.ScrollBottom = vt.Rows - 1
	vt.fg = ""
	vt.bg = ""
	vt.bold = false
	vt.dim = false
	vt.reverse = false
	vt.AutoWrap = true
	vt.InsertMode = false
	vt.CursorVisible = true
	vt.AppCursorKeys = false
	vt.BracketedPaste = false
	vt.MouseTracking = false
}

func (vt *VTScreen) enterAltScreen(clear bool) {
	if !vt.AltScreen {
		vt.savedPrimaryGrid = make([][]VTCell, len(vt.Grid))
		for i, r := range vt.Grid {
			vt.savedPrimaryGrid[i] = cloneRow(r)
		}
		vt.savedPrimaryCX = vt.CX
		vt.savedPrimaryCY = vt.CY
		vt.savedPrimaryPW = vt.PendingWrap
		vt.AltScreen = true
	}
	if clear {
		vt.Grid = makeGrid(vt.Cols, vt.Rows)
		vt.CX = 0
		vt.CY = 0
		vt.PendingWrap = false
	}
	vt.ScrollTop = 0
	vt.ScrollBottom = vt.Rows - 1
}

func (vt *VTScreen) leaveAltScreen() {
	if !vt.AltScreen {
		return
	}
	if vt.savedPrimaryGrid != nil {
		curC, curR := vt.Cols, vt.Rows
		vt.Grid = vt.savedPrimaryGrid
		vt.savedPrimaryGrid = nil
		if len(vt.Grid) > 0 {
			vt.Cols = len(vt.Grid[0])
			vt.Rows = len(vt.Grid)
		}
		vt.AltScreen = false
		vt.Resize(curC, curR)
	} else {
		vt.AltScreen = false
		vt.Grid = makeGrid(vt.Cols, vt.Rows)
	}
	vt.CX = maxInt(0, minInt(vt.Cols-1, vt.savedPrimaryCX))
	vt.CY = maxInt(0, minInt(vt.Rows-1, vt.savedPrimaryCY))
	vt.PendingWrap = vt.savedPrimaryPW
	vt.ScrollTop = 0
	vt.ScrollBottom = vt.Rows - 1
}

func (vt *VTScreen) handleOSC(osc string) {
	semi := strings.IndexByte(osc, ';')
	if semi < 0 {
		return
	}
	cmd := strings.TrimSpace(osc[:semi])
	arg := osc[semi+1:]
	switch cmd {
	case "0", "1", "2":
		if len(arg) > 120 {
			arg = arg[:120]
		}
		vt.Title = arg
	case "10":
		if strings.TrimSpace(arg) == "?" {
			vt.replies.WriteString("\x1b]10;rgb:e2e2/e8e8/f0f0\x1b\\")
		}
	case "11":
		if strings.TrimSpace(arg) == "?" {
			vt.replies.WriteString("\x1b]11;rgb:1313/1d1d/3131\x1b\\")
		}
	}
}

func parseDigitsOrZero(s string) int {
	s = strings.TrimSpace(s)
	if s == "" {
		return 0
	}
	for i := 0; i < len(s); i++ {
		if s[i] < '0' || s[i] > '9' {
			return 0
		}
	}
	v, err := strconv.Atoi(s)
	if err != nil {
		return 0
	}
	return v
}

func (vt *VTScreen) handleCSI(raw string, final rune) {
	prefix := byte(0)
	body := raw
	if len(body) > 0 && (body[0] == '?' || body[0] == '>' || body[0] == '=' || body[0] == '!') {
		prefix = body[0]
		body = body[1:]
	}

	if final == 'c' {
		if prefix == 0 {
			vt.replies.WriteString("\x1b[?62;22c")
		} else if prefix == '>' {
			vt.replies.WriteString("\x1b[>0;10;1c")
		}
		return
	}

	if prefix == '?' {
		if final == 'h' || final == 'l' {
			enable := final == 'h'
			for _, tok := range strings.Split(body, ";") {
				mode := parseDigitsOrZero(tok)
				switch mode {
				case 1:
					vt.AppCursorKeys = enable
				case 7:
					vt.AutoWrap = enable
				case 25:
					vt.CursorVisible = enable
					if enable {
						vt.latchVisibleCursor()
					}
				case 47, 1047:
					if enable {
						vt.enterAltScreen(mode == 1047)
					} else {
						vt.leaveAltScreen()
					}
				case 1049:
					if enable {
						vt.saveCursor()
						vt.enterAltScreen(true)
					} else {
						vt.leaveAltScreen()
						vt.restoreCursor()
					}
				case 1000, 1002, 1003:
					vt.MouseTracking = enable
				case 2004:
					vt.BracketedPaste = enable
				}
			}
		}
		return
	}

	if prefix != 0 {
		if prefix == '!' && final == 'p' {
			vt.InsertMode = false
			vt.AutoWrap = true
			vt.CursorVisible = true
			vt.AppCursorKeys = false
			vt.ScrollTop = 0
			vt.ScrollBottom = vt.Rows - 1
			vt.fg = ""
			vt.bg = ""
			vt.bold = false
			vt.dim = false
			vt.reverse = false
			vt.PendingWrap = false
		}
		return
	}

	hasInter := false
	for len(body) > 0 && body[len(body)-1] >= 0x20 && body[len(body)-1] <= 0x2F {
		hasInter = true
		body = body[:len(body)-1]
	}
	if hasInter {
		return
	}

	var parts []string
	if body != "" {
		parts = strings.Split(body, ";")
	}
	nums := make([]int, len(parts))
	for i, p := range parts {
		head := p
		if colon := strings.IndexByte(p, ':'); colon >= 0 {
			head = p[:colon]
		}
		nums[i] = parseDigitsOrZero(head)
	}
	p0, p1 := 0, 0
	if len(nums) > 0 {
		p0 = nums[0]
	}
	if len(nums) > 1 {
		p1 = nums[1]
	}

	if final == 'm' {
		vt.handleSGR(parts)
		return
	}

	switch final {
	case 'A': // CUU
		n := maxInt(1, p0)
		low := 0
		if vt.CY >= vt.ScrollTop {
			low = vt.ScrollTop
		}
		vt.CY = maxInt(low, vt.CY-n)
		vt.PendingWrap = false
	case 'B': // CUD
		n := maxInt(1, p0)
		high := vt.Rows - 1
		if vt.CY <= vt.ScrollBottom {
			high = vt.ScrollBottom
		}
		vt.CY = minInt(high, vt.CY+n)
		vt.PendingWrap = false
	case 'C': // CUF
		vt.CX = minInt(vt.Cols-1, vt.CX+maxInt(1, p0))
		vt.PendingWrap = false
	case 'D': // CUB
		vt.CX = maxInt(0, vt.CX-maxInt(1, p0))
		vt.PendingWrap = false
	case 'I': // CHT
		tabs := maxInt(1, p0)
		cur := vt.CX
		for k := 0; k < tabs; k++ {
			cur = minInt(vt.Cols-1, ((cur/8)+1)*8)
		}
		vt.CX = cur
		vt.PendingWrap = false
	case 'Z': // CBT (Cursor Backward Tabulation)
		tabs := maxInt(1, p0)
		cur := vt.CX
		for k := 0; k < tabs; k++ {
			if cur > 0 {
				cur = ((cur - 1) / 8) * 8
			} else {
				cur = 0
			}
		}
		vt.CX = maxInt(0, cur)
		vt.PendingWrap = false
	case 'b': // REP
		if vt.lastRune >= 32 {
			repN := maxInt(1, minInt(vt.Cols*2, p0))
			for k := 0; k < repN; k++ {
				vt.putPrintable(vt.lastRune)
			}
		}
	case 'h', 'l': // SM / RM (Mode 4 IRM Insert Mode)
		enable := final == 'h'
		for _, nm := range nums {
			if nm == 4 {
				vt.InsertMode = enable
			}
		}
	case 'E': // CNL
		high := vt.Rows - 1
		if vt.CY <= vt.ScrollBottom {
			high = vt.ScrollBottom
		}
		vt.CY = minInt(high, vt.CY+maxInt(1, p0))
		vt.CX = 0
		vt.PendingWrap = false
	case 'F': // CPL
		low := 0
		if vt.CY >= vt.ScrollTop {
			low = vt.ScrollTop
		}
		vt.CY = maxInt(low, vt.CY-maxInt(1, p0))
		vt.CX = 0
		vt.PendingWrap = false
	case 'G', '`': // CHA
		target := p0
		if target == 0 {
			target = 1
		}
		vt.CX = maxInt(0, minInt(vt.Cols-1, target-1))
		vt.PendingWrap = false
	case 'd': // VPA
		target := p0
		if target == 0 {
			target = 1
		}
		vt.CY = maxInt(0, minInt(vt.Rows-1, target-1))
		vt.PendingWrap = false
	case 'H', 'f': // CUP / HVP
		rTarget, cTarget := p0, p1
		if rTarget == 0 {
			rTarget = 1
		}
		if cTarget == 0 {
			cTarget = 1
		}
		vt.CY = maxInt(0, minInt(vt.Rows-1, rTarget-1))
		vt.CX = maxInt(0, minInt(vt.Cols-1, cTarget-1))
		vt.PendingWrap = false
	case 'J': // ED
		b := vt.eraseCell()
		switch p0 {
		case 0:
			row := vt.Grid[vt.CY]
			vt.cleanWideOverlap(row, vt.CX)
			for x := vt.CX; x < vt.Cols; x++ {
				row[x] = b
			}
			for y := vt.CY + 1; y < vt.Rows; y++ {
				vt.Grid[y] = makeBlankRow(vt.Cols, b)
			}
		case 1:
			for y := 0; y < vt.CY; y++ {
				vt.Grid[y] = makeBlankRow(vt.Cols, b)
			}
			row := vt.Grid[vt.CY]
			vt.cleanWideOverlap(row, vt.CX)
			for x := 0; x <= vt.CX; x++ {
				row[x] = b
			}
		case 2:
			if !vt.AltScreen {
				startTail := maxInt(0, vt.Rows-10)
				var sb strings.Builder
				for ry := startTail; ry < vt.Rows; ry++ {
					if ry > startTail {
						sb.WriteByte('\n')
					}
					sb.WriteString(rowPlainText(vt.Grid[ry]))
				}
				tailTxt := sb.String()
				isTUIRepaint := strings.Contains(tailTxt, "────────────") ||
					strings.Contains(tailTxt, "? for shortcuts") ||
					strings.Contains(tailTxt, "esc to cancel")
				if !isTUIRepaint {
					lastNonEmpty := -1
					for ry := vt.Rows - 1; ry >= 0; ry-- {
						for _, cell := range vt.Grid[ry] {
							if cell.Ch != " " && cell.Ch != wideContS {
								lastNonEmpty = ry
								break
							}
						}
						if lastNonEmpty >= 0 {
							break
						}
					}
					for ry := 0; ry <= lastNonEmpty; ry++ {
						vt.pushScrollback(vt.Grid[ry])
					}
				}
			}
			for y := 0; y < vt.Rows; y++ {
				vt.Grid[y] = makeBlankRow(vt.Cols, b)
			}
		case 3:
			vt.clearScrollback()
		}
	case 'K': // EL
		b := vt.eraseCell()
		row := vt.Grid[vt.CY]
		switch p0 {
		case 0:
			vt.cleanWideOverlap(row, vt.CX)
			for x := vt.CX; x < vt.Cols; x++ {
				row[x] = b
			}
		case 1:
			vt.cleanWideOverlap(row, vt.CX)
			for x := 0; x <= vt.CX; x++ {
				row[x] = b
			}
		case 2:
			vt.Grid[vt.CY] = makeBlankRow(vt.Cols, b)
		}
	case 'L': // IL
		if vt.CY >= vt.ScrollTop && vt.CY <= vt.ScrollBottom {
			vt.scrollRegionDown(vt.CY, vt.ScrollBottom, maxInt(1, p0))
		}
		vt.PendingWrap = false
	case 'M': // DL
		if vt.CY >= vt.ScrollTop && vt.CY <= vt.ScrollBottom {
			vt.scrollRegionUp(vt.CY, vt.ScrollBottom, maxInt(1, p0), false)
		}
		vt.PendingWrap = false
	case '@': // ICH
		n := maxInt(1, minInt(vt.Cols-vt.CX, p0))
		b := vt.eraseCell()
		row := vt.Grid[vt.CY]
		vt.cleanWideOverlap(row, vt.CX)
		if n > 0 {
			copy(row[vt.CX+n:], row[vt.CX:vt.Cols-n])
			for k := 0; k < n; k++ {
				row[vt.CX+k] = b
			}
			vt.cleanWideOverlap(row, vt.Cols-1)
		}
		vt.PendingWrap = false
	case 'P': // DCH
		n := maxInt(1, minInt(vt.Cols-vt.CX, p0))
		b := vt.eraseCell()
		row := vt.Grid[vt.CY]
		vt.cleanWideOverlap(row, vt.CX)
		if n > 0 {
			copy(row[vt.CX:vt.Cols-n], row[vt.CX+n:])
			for x := vt.Cols - n; x < vt.Cols; x++ {
				row[x] = b
			}
		}
		vt.PendingWrap = false
	case 'X': // ECH
		n := maxInt(1, minInt(vt.Cols-vt.CX, p0))
		b := vt.eraseCell()
		row := vt.Grid[vt.CY]
		for x := vt.CX; x < vt.CX+n; x++ {
			vt.cleanWideOverlap(row, x)
			row[x] = b
		}
		vt.PendingWrap = false
	case 'S': // SU
		vt.scrollRegionUp(vt.ScrollTop, vt.ScrollBottom, maxInt(1, p0), false)
	case 'T': // SD
		vt.scrollRegionDown(vt.ScrollTop, vt.ScrollBottom, maxInt(1, p0))
	case 'r': // DECSTBM
		tArg := p0
		if tArg == 0 {
			tArg = 1
		}
		top := maxInt(0, tArg-1)
		bot := vt.Rows - 1
		if p1 > 0 {
			bot = minInt(vt.Rows-1, p1-1)
		}
		if top < bot {
			vt.ScrollTop = top
			vt.ScrollBottom = bot
		} else {
			vt.ScrollTop = 0
			vt.ScrollBottom = vt.Rows - 1
		}
		vt.CX = 0
		vt.CY = 0
		vt.PendingWrap = false
	case 's':
		vt.saveCursor()
	case 'u':
		vt.restoreCursor()
	case 'n': // DSR
		if p0 == 6 {
			vt.replies.WriteString(fmt.Sprintf("\x1b[%d;%dR", vt.CY+1, vt.CX+1))
		} else if p0 == 5 {
			vt.replies.WriteString("\x1b[0n")
		}
	}
}

func (vt *VTScreen) handleSGR(rawParts []string) {
	if len(rawParts) == 0 {
		vt.fg = ""
		vt.bg = ""
		vt.bold = false
		vt.dim = false
		vt.reverse = false
		return
	}

	i := 0
	n := len(rawParts)
	for i < n {
		tok := strings.TrimSpace(rawParts[i])
		if strings.IndexByte(tok, ':') >= 0 {
			subStrs := strings.Split(tok, ":")
			subs := make([]int, len(subStrs))
			for si, ss := range subStrs {
				subs[si] = parseDigitsOrZero(ss)
			}
			head := subs[0]
			if (head == 38 || head == 48) && len(subs) >= 3 {
				colorHex := ""
				if subs[1] == 5 {
					colorHex = xterm256[maxInt(0, minInt(255, subs[2]))]
				} else if subs[1] == 2 && len(subs) >= 5 {
					r := maxInt(0, minInt(255, subs[len(subs)-3]))
					g := maxInt(0, minInt(255, subs[len(subs)-2]))
					b := maxInt(0, minInt(255, subs[len(subs)-1]))
					colorHex = fmt.Sprintf("#%02x%02x%02x", r, g, b)
				}
				if colorHex != "" {
					if head == 38 {
						vt.fg = colorHex
					} else {
						vt.bg = colorHex
					}
				}
			} else if head == 0 {
				vt.fg = ""
				vt.bg = ""
				vt.bold = false
				vt.dim = false
				vt.reverse = false
			}
			i++
			continue
		}

		code := parseDigitsOrZero(tok)
		switch {
		case code == 0:
			vt.fg = ""
			vt.bg = ""
			vt.bold = false
			vt.dim = false
			vt.reverse = false
		case code == 1:
			vt.bold = true
			vt.dim = false
		case code == 2:
			vt.dim = true
			vt.bold = false
		case code == 7:
			vt.reverse = true
		case code == 22:
			vt.bold = false
			vt.dim = false
		case code == 27:
			vt.reverse = false
		case code >= 30 && code <= 37:
			idx := code - 30
			if vt.bold {
				idx += 8
			}
			vt.fg = ansi16[idx]
		case code == 39:
			vt.fg = ""
		case code >= 40 && code <= 47:
			vt.bg = ansi16[code-40]
		case code == 49:
			vt.bg = ""
		case code >= 90 && code <= 97:
			vt.fg = ansi16[8+(code-90)]
		case code >= 100 && code <= 107:
			vt.bg = ansi16[8+(code-100)]
		case code == 38 || code == 48:
			isFG := code == 38
			if i+2 < n && strings.TrimSpace(rawParts[i+1]) == "5" {
				cIdx := maxInt(0, minInt(255, parseDigitsOrZero(rawParts[i+2])))
				if isFG {
					vt.fg = xterm256[cIdx]
				} else {
					vt.bg = xterm256[cIdx]
				}
				i += 3
				continue
			}
			if i+4 < n && strings.TrimSpace(rawParts[i+1]) == "2" {
				r := maxInt(0, minInt(255, parseDigitsOrZero(rawParts[i+2])))
				g := maxInt(0, minInt(255, parseDigitsOrZero(rawParts[i+3])))
				b := maxInt(0, minInt(255, parseDigitsOrZero(rawParts[i+4])))
				hexC := fmt.Sprintf("#%02x%02x%02x", r, g, b)
				if isFG {
					vt.fg = hexC
				} else {
					vt.bg = hexC
				}
				i += 5
				continue
			}
		}
		i++
	}
}

func rowPlainText(row []VTCell) string {
	var sb strings.Builder
	for _, c := range row {
		if c.Ch != wideContS && c.Ch != "" {
			sb.WriteString(c.Ch)
		}
	}
	return strings.TrimRight(sb.String(), " ")
}

func (vt *VTScreen) IsTrustPrompt() bool {
	startR := maxInt(0, vt.Rows-12)
	var sb strings.Builder
	for r := startR; r < vt.Rows; r++ {
		sb.WriteString(strings.TrimSpace(rowPlainText(vt.Grid[r])))
		sb.WriteByte('\n')
	}
	j := sb.String()
	return strings.Contains(j, "Yes, I trust this folder") && strings.Contains(j, "No, exit")
}

func (vt *VTScreen) HasPrompt(provider string) bool {
	if vt.IsTrustPrompt() {
		return false
	}
	for r := 0; r < vt.Rows; r++ {
		if strings.Contains(rowPlainText(vt.Grid[r]), "Loading conversation") {
			return false
		}
	}
	startR := maxInt(0, vt.Rows-12)
	var lines []string
	for r := startR; r < vt.Rows; r++ {
		t := strings.TrimSpace(rowPlainText(vt.Grid[r]))
		if t != "" {
			lines = append(lines, t)
		}
	}
	joined := strings.Join(lines, "\n")
	if provider == "agy" {
		return strings.Contains(joined, "? for shortcuts")
	}
	if strings.Contains(joined, "? for shortcuts") {
		return true
	}
	for _, ln := range lines {
		if strings.HasPrefix(ln, "❯") || strings.HasPrefix(ln, "›") {
			return true
		}
	}
	return false
}

func normalizeAnchorText(raw string) string {
	low := strings.ToLower(raw)
	low = strings.ReplaceAll(low, "(ctrl+o to expand)", " ")
	low = strings.ReplaceAll(low, "(ctrl+o to collapse)", " ")
	if strings.Contains(low, "─── ↑ full") || strings.Contains(low, "────────") || strings.Contains(low, "? for shortcuts") {
		return ""
	}
	var b strings.Builder
	b.Grow(len(low))
	inSpace := true
	for _, r := range low {
		if (r >= 'a' && r <= 'z') || (r >= '0' && r <= '9') || (r >= 0xC0 && r <= 0x024F) {
			b.WriteRune(r)
			inSpace = false
		} else if !inSpace {
			b.WriteByte(' ')
			inSpace = true
		}
	}
	return strings.TrimSpace(b.String())
}

// FindScrollOffsetForAnchors scans `scrollback + Grid` newest-first for `(screenY, phrase)` pairs
// and returns `(scrollOffset, true)` keeping the matched line anchored at `screenY`.
func (vt *VTScreen) FindScrollOffsetForAnchors(screenYs []int, phrases []string) (int, bool) {
	sbLen := vt.ScrollbackLen()
	if sbLen <= 0 || len(phrases) == 0 || len(screenYs) != len(phrases) {
		return 0, false
	}
	total := sbLen + len(vt.Grid)
	norms := make([]string, total)
	for i := 0; i < sbLen; i++ {
		runs := vt.getScrollbackAt(i)
		if len(runs) == 0 {
			continue
		}
		var sb strings.Builder
		for _, r := range runs {
			sb.WriteString(r.Text)
		}
		norms[i] = normalizeAnchorText(sb.String())
	}
	for gy, row := range vt.Grid {
		norms[sbLen+gy] = normalizeAnchorText(rowPlainText(row))
	}

	for ai, phrase := range phrases {
		if phrase == "" {
			continue
		}
		sy := screenYs[ai]
		head10 := phrase
		if len(head10) > 10 {
			head10 = head10[:10]
		}
		for idx := total - 1; idx >= 0; idx-- {
			curN := norms[idx]
			if curN == "" {
				continue
			}
			pairN := curN
			if idx+1 < total && norms[idx+1] != "" {
				pairN = curN + " " + norms[idx+1]
			}
			if strings.Contains(pairN, phrase) {
				matchIdx := idx
				if !strings.Contains(curN, phrase) && !strings.HasPrefix(curN, head10) && idx+1 < total {
					matchIdx = idx + 1
				}
				off := total - vt.Rows - matchIdx + sy
				off = maxInt(0, minInt(sbLen, off))
				return off, true
			}
		}
	}
	return 0, false
}

// ExportViewportRLE returns `[][][4]any` matching `[[text, fg, bg, flag], ...]` per row.
func (vt *VTScreen) ExportViewportRLE(scrollOffset int) ([][][4]any, int) {
	sbLen := vt.ScrollbackLen()
	off := 0
	if !vt.AltScreen && scrollOffset > 0 {
		off = minInt(sbLen, scrollOffset)
	}

	if off == 0 {
		rleOut := make([][][4]any, len(vt.Grid))
		for ri, row := range vt.Grid {
			rleOut[ri] = encodeCellsToRLEAny(row)
		}
		return rleOut, 0
	}

	total := sbLen + len(vt.Grid)
	endIdx := total - off
	startIdx := maxInt(0, endIdx-vt.Rows)
	rleOut := make([][][4]any, 0, endIdx-startIdx)
	for idx := startIdx; idx < endIdx; idx++ {
		if idx < sbLen {
			cells := decodeSBRunsToCells(vt.getScrollbackAt(idx), vt.Cols)
			rleOut = append(rleOut, encodeCellsToRLEAny(cells))
		} else {
			rleOut = append(rleOut, encodeCellsToRLEAny(vt.Grid[idx-sbLen]))
		}
	}
	return rleOut, off
}

func parseHexRGB(h string) (int, int, int) {
	s := strings.TrimPrefix(h, "#")
	if len(s) != 6 {
		return 226, 232, 240
	}
	v, err := strconv.ParseUint(s, 16, 32)
	if err != nil {
		return 226, 232, 240
	}
	return int((v >> 16) & 0xFF), int((v >> 8) & 0xFF), int(v & 0xFF)
}

func (vt *VTScreen) RenderFullANSI() []byte {
	var b bytes.Buffer
	b.Grow(vt.Cols * vt.Rows * 8)
	b.WriteString("\x1b[2J\x1b[H")
	if vt.BracketedPaste {
		b.WriteString("\x1b[?2004h")
	}
	if vt.AppCursorKeys {
		b.WriteString("\x1b[?1h")
	}
	for y, row := range vt.Grid {
		fmt.Fprintf(&b, "\x1b[%d;1H", y+1)
		curFG := ""
		curBG := ""
		curFlag := -1
		for _, c := range row {
			if c.Ch == wideContS {
				continue
			}
			if c.Flag != curFlag || c.FG != curFG || c.BG != curBG {
				mod := ""
				if c.Flag == 1 {
					mod = ";1"
				} else if c.Flag == 2 {
					mod = ";2"
				}
				r1, g1, b1 := parseHexRGB(c.FG)
				r2, g2, b2 := parseHexRGB(c.BG)
				fmt.Fprintf(&b, "\x1b[0%s;38;2;%d;%d;%d;48;2;%d;%d;%dm", mod, r1, g1, b1, r2, g2, b2)
				curFG, curBG, curFlag = c.FG, c.BG, c.Flag
			}
			b.WriteString(c.Ch)
		}
		b.WriteString("\x1b[0m")
	}
	fmt.Fprintf(&b, "\x1b[%d;%dH", vt.CY+1, vt.CX+1)
	if vt.CursorVisible {
		b.WriteString("\x1b[?25h")
	} else {
		b.WriteString("\x1b[?25l")
	}
	return b.Bytes()
}
