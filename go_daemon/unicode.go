package main

import (
	"strings"
	"unicode"
)

const wideContRune = rune(0)

var emojiMonoMap = map[rune]string{
	0x23BF: "└", // dentistry symbol -> standard 1-col box-drawing └ (fixes HiraginoSans 1.67x bleed)
	0x26A0: "!", // warning sign
	0x26A1: "✦", // high voltage -> monospaced 4-point star
	0x2705: "✓", // white heavy check mark
	0x2728: "✦", // sparkles
	0x274C: "✗", // cross mark
	0x274E: "✗", // negative squared cross mark
	0x2753: "?", // black question mark ornament
	0x2754: "?", // white question mark ornament
	0x2755: "!", // white exclamation mark ornament
	0x2757: "!", // heavy exclamation mark symbol
	0x2B50: "✦", // white medium star
	0x1F4C1: "▸",
	0x1F4C2: "▸",
	0x1F4C4: "▪",
	0x1F4CE: "+",
	0x1F5C2: "▸",
}

var brailleSpinChars = [4]string{"✻", "✢", "✳", "✶"}

func shortSessionKey(cid string) string {
	s := strings.TrimSpace(cid)
	if len(s) == 36 && s[8] == '-' && s[13] == '-' && s[14] == '7' {
		return s[len(s)-8:]
	}
	if len(s) > 8 {
		return s[:8]
	}
	return s
}

func isZeroWidthRune(r rune) bool {
	if r == wideContRune || r < 32 || (r >= 0x7F && r < 0xA0) {
		return true
	}
	if (r >= 0xFE00 && r <= 0xFE0F) || r == 0x200B || r == 0x200C || r == 0x200D || r == 0xFEFF {
		return true
	}
	if unicode.Is(unicode.Mn, r) || unicode.Is(unicode.Me, r) || unicode.Is(unicode.Cf, r) {
		return true
	}
	return false
}

// isEastAsianWide matches Unicode East_Asian_Width in ("W", "F") for CJK, Fullwidth, & wide symbols.
func isEastAsianWide(r rune) bool {
	if r < 0x1100 {
		return false
	}
	switch {
	case r >= 0x1100 && r <= 0x115F, // Hangul Jamo
		r == 0x231A || r == 0x231B,
		r == 0x2329 || r == 0x232A,
		r >= 0x23E9 && r <= 0x23EC,
		r == 0x23F0 || r == 0x23F3,
		r == 0x25FD || r == 0x25FE,
		r == 0x2614 || r == 0x2615,
		r >= 0x2648 && r <= 0x2653,
		r == 0x267F || r == 0x2693 || r == 0x26A1 || r == 0x26AA || r == 0x26AB,
		r == 0x26BD || r == 0x26BE || r == 0x26C4 || r == 0x26C5 || r == 0x26CE || r == 0x26D4,
		r == 0x26EA || r == 0x26F2 || r == 0x26F3 || r == 0x26F5 || r == 0x26FA || r == 0x26FD,
		r == 0x2705 || r == 0x270A || r == 0x270B || r == 0x2728 || r == 0x274C || r == 0x274E,
		r >= 0x2753 && r <= 0x2755,
		r == 0x2757,
		r >= 0x2795 && r <= 0x2797,
		r == 0x27B0 || r == 0x27BF || r == 0x2B1B || r == 0x2B1C || r == 0x2B50 || r == 0x2B55,
		r >= 0x2E80 && r <= 0x303E, // CJK Radicals..Ideographic Symbols
		r >= 0x3041 && r <= 0x33FF, // Hiragana, Katakana, Bopomofo, Hangul Compat, CJK Compat
		r >= 0x3400 && r <= 0x4DBF, // CJK Extension A
		r >= 0x4E00 && r <= 0xA4CF, // CJK Unified Ideographs & Yi
		r >= 0xA960 && r <= 0xA97C,
		r >= 0xAC00 && r <= 0xD7A3, // Hangul Syllables
		r >= 0xF900 && r <= 0xFAFF, // CJK Compatibility Ideographs
		r >= 0xFE10 && r <= 0xFE19,
		r >= 0xFE30 && r <= 0xFE6F,
		r >= 0xFF01 && r <= 0xFF60, // Fullwidth ASCII
		r >= 0xFFE0 && r <= 0xFFE6,
		r >= 0x1F000 && r <= 0x1FAFF,
		r >= 0x20000 && r <= 0x3FFFD:
		return true
	}
	return false
}

func runeWidth(r rune) int {
	if isZeroWidthRune(r) {
		return 0
	}
	if isEastAsianWide(r) || (r >= 0x1F300 && r <= 0x1FAFF) {
		return 2
	}
	return 1
}

func isColorEmoji(r rune) bool {
	if _, ok := emojiMonoMap[r]; ok {
		return true
	}
	if r >= 0x1F000 && r <= 0x1FAFF {
		return true
	}
	if r >= 0x2300 && r <= 0x2BFF && isEastAsianWide(r) {
		return true
	}
	return false
}

func normalizeCellGlyph(r rune) string {
	if r == 0x00A0 || (r >= 0x2000 && r <= 0x200A) || r == 0x202F || r == 0x205F {
		return " "
	}
	if sub, ok := emojiMonoMap[r]; ok {
		return sub
	}
	if r >= 0x1F1E6 && r <= 0x1F1FF {
		return string('A' + (r - 0x1F1E6))
	}
	if r < 0x2190 {
		return string(r)
	}
	if r >= 0x2460 && r <= 0x2468 {
		return string('1' + (r - 0x2460))
	}
	if r >= 0x24B6 && r <= 0x24CF {
		return string('A' + (r - 0x24B6))
	}
	if r >= 0x24D0 && r <= 0x24E9 {
		return string('a' + (r - 0x24D0))
	}
	switch r {
	case 0x21BB, 0x27F2, 0x27F3:
		return "↺"
	case 0x2922:
		return "↗"
	case 0x2913:
		return "↓"
	case 0x22A2:
		return "├"
	case 0x22B6:
		return "•"
	case 0x21D2, 0x2794, 0x279C, 0x279E, 0x27A1, 0x27F6:
		return "→"
	case 0x2398, 0x29C9:
		return "▣"
	case 0x23BF:
		return "└"
	}
	if r >= 0x2801 && r <= 0x28FF {
		return brailleSpinChars[r&3]
	}
	return string(r)
}
