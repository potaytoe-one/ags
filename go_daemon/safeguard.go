package main

import (
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"
)

type dangerousRule struct {
	re     *regexp.Regexp
	reason string
}

var dangerousApprovalRules = []dangerousRule{
	{
		re: regexp.MustCompile(`(?i)(?:^|[;&|()\s])rm\s+(?:-[a-z]*r[a-z]*f[a-z]*|-[a-z]*f[a-z]*r[a-z]*)\s+(?:/(?:\s|$|\*)|~(?:/|\s|$)|\$HOME(?:/|\s|$)|\.\.(?:/|\s|$))`),
		reason: "catastrophic rm -rf target",
	},
	{
		re:     regexp.MustCompile(`(?i)\bmkfs(?:\.[a-z0-9]+)?\b|\bdd\s+if=.*of=/dev/|\bdiskutil\s+erase`),
		reason: "raw disk overwrite",
	},
	{
		re:     regexp.MustCompile(`(?i)\bgit\s+reset\s+--hard\b`),
		reason: "git reset --hard",
	},
	{
		re:     regexp.MustCompile(`(?i)\bgit\s+clean\s+-[a-z]*f`),
		reason: "git clean -f",
	},
	{
		re:     regexp.MustCompile(`(?i)\b(?:DROP\s+(?:TABLE|DATABASE|SCHEMA)|TRUNCATE\s+TABLE)\b`),
		reason: "SQL DROP/TRUNCATE",
	},
	{
		re:     regexp.MustCompile(`(?i)\b(?:terraform\s+destroy|kubectl\s+delete\s+(?:ns|namespace|all))\b`),
		reason: "infra destroy",
	},
	{
		re:     regexp.MustCompile(`(?i)\b(?:curl|wget)\b[^\n|]*\|\s*(?:sudo\s+)?(?:ba)?sh\b`),
		reason: "pipe remote script to shell",
	},
	{
		re:     regexp.MustCompile(`(?i)\bsudo\s+(?:rm|dd|mkfs|chmod\s+-R\s+777\s+/)`),
		reason: "privileged destructive command",
	},
	{
		re:     regexp.MustCompile(`(?i)(?:/\.ssh/id_|id_ed25519|id_rsa|\.env\.production)`),
		reason: "sensitive key/env target",
	},
}

var (
	gitForcePushRe   = regexp.MustCompile(`(?i)\bgit\s+push\b[^\n]*\s(-f\b|--force\b)`)
	gitForceLeaseRe  = regexp.MustCompile(`(?i)--force-with-lease`)
	gitDelMainBrRe   = regexp.MustCompile(`(?i)\bgit\s+branch\s+-D\s+(?:main|master)\b`)
	ynPromptRe       = regexp.MustCompile(`(?:\[y/n\]|\[Y/n\]|\[y/N\]|\(y/n\)|\(Y/n\)|\(y/N\))`)
	approvalHeaderRe = regexp.MustCompile(`(?i)(?:Do you want to (?:proceed|run|make this edit|create|delete|execute|allow)|Allow (?:this |once|always|command|tool|Qwen4|execution|edit|write|bash)|Approve (?:this |command|tool|execution)|Permission required|Run (?:this )?command\?|Execute (?:this )?command\?|Waiting for (?:your )?approval|Destructive Command Guard|Yes,\s*and don't ask again|Yes,\s*allow)`)
	menuChoiceRe     = regexp.MustCompile(`(?i)(?:^\s*[❯›▶>]\s*(?:1\.?\s*)?(?:Yes|Allow|Proceed|Approve|Run)\b|^\s*1\.\s*(?:Yes|Allow|Proceed|Approve)\b|\bAllow once\b|\bAlways allow\b)`)
	questionUIRe     = regexp.MustCompile(`(?i)(?:Select an option|Choose an option|Use arrow keys to select|Enter to (?:confirm|select)|↑/↓ to navigate|Space to toggle|Type something\.{0,3}|Submit answers?\b|\(Recommended\))`)
	cmdExtractRe     = regexp.MustCompile(`(?i)(?:command|run|execute|allow|edit|write)\s*[:(]\s*([^\n]{3,90})`)
)

func sliceBottomApprovalBox(cleaned []string) []string {
	if len(cleaned) == 0 {
		return nil
	}
	boxStart := maxInt(0, len(cleaned)-8)
	for i := len(cleaned) - 1; i >= 0; i-- {
		if approvalHeaderRe.MatchString(cleaned[i]) && !menuChoiceRe.MatchString(cleaned[i]) {
			boxStart = maxInt(0, i-2)
			break
		}
	}
	return cleaned[boxStart:]
}

func checkDangerousApproval(lines []string) string {
	var cleaned []string
	for _, ln := range lines {
		t := strings.TrimSpace(ln)
		if t != "" {
			cleaned = append(cleaned, t)
		}
	}
	box := sliceBottomApprovalBox(cleaned)
	if len(box) == 0 {
		return ""
	}
	joined := strings.Join(box, "\n")
	for _, rule := range dangerousApprovalRules {
		if rule.re.MatchString(joined) {
			return rule.reason
		}
	}
	if gitForcePushRe.MatchString(joined) && !gitForceLeaseRe.MatchString(joined) {
		return "git push --force"
	}
	if gitDelMainBrRe.MatchString(joined) {
		return "delete main/master branch"
	}
	return ""
}

func detectVTDecisionPrompt(lines []string, provider string) (bool, string, string) {
	start := 0
	if len(lines) > 16 {
		start = len(lines) - 16
	}
	var cleaned []string
	for _, ln := range lines[start:] {
		t := strings.TrimSpace(ln)
		if t != "" {
			cleaned = append(cleaned, t)
		}
	}
	if len(cleaned) == 0 {
		return false, "", ""
	}
	joined := strings.Join(cleaned, "\n")
	if strings.Contains(joined, "Loading conversation") {
		return false, "", ""
	}
	if strings.Contains(joined, "Yes, I trust this folder") && strings.Contains(joined, "No, exit") {
		return true, "Approve workspace folder trust", "\r"
	}

	hasYN := ynPromptRe.MatchString(joined)
	hasHdr := approvalHeaderRe.MatchString(joined)
	hasMenu := false
	for _, ln := range cleaned {
		if menuChoiceRe.MatchString(ln) {
			hasMenu = true
			break
		}
	}
	hasQUI := questionUIRe.MatchString(joined)

	if !(hasYN || hasHdr || (hasMenu && (strings.Contains(joined, "Esc") || strings.Contains(strings.ToLower(joined), "cancel"))) || hasQUI) {
		return false, "", ""
	}

	tailStart := 0
	if len(cleaned) > 4 {
		tailStart = len(cleaned) - 4
	}
	hasIdleComposer := false
	if strings.Contains(joined, "? for shortcuts") {
		for _, ln := range cleaned[tailStart:] {
			if ln == ">" || ln == "❯" || ln == "›" || strings.HasPrefix(ln, "> ") || strings.HasPrefix(ln, "❯ ") || strings.HasPrefix(ln, "› ") {
				hasIdleComposer = true
				break
			}
		}
	}
	if hasIdleComposer && !(hasMenu || hasYN) {
		return false, "", ""
	}

	boxLines := sliceBottomApprovalBox(cleaned)
	boxJoined := strings.Join(boxLines, "\n")
	summary := ""
	if allMatches := cmdExtractRe.FindAllStringSubmatch(boxJoined, -1); len(allMatches) > 0 {
		lastM := allMatches[len(allMatches)-1]
		if len(lastM) >= 2 {
			summary = "Approve: " + strings.TrimRight(strings.TrimSpace(lastM[1]), "?)")
		}
	} else {
		for i := len(boxLines) - 1; i >= 0; i-- {
			ln := boxLines[i]
			if approvalHeaderRe.MatchString(ln) || ynPromptRe.MatchString(ln) || strings.Contains(ln, "?") {
				low := strings.ToLower(ln)
				if strings.Contains(low, "for shortcuts") || strings.HasPrefix(low, "^b board") || strings.HasPrefix(low, "↑/↓") {
					continue
				}
				cand := strings.TrimSpace(strings.TrimLeft(ln, "╭╰│─❯›▶*• "))
				if len(cand) >= 6 {
					summary = cand
					break
				}
			}
		}
	}
	if summary == "" {
		summary = "Waiting for your approval in " + provider
	}
	if len(summary) > 96 {
		summary = summary[:93] + "..."
	}

	if hasQUI && !(hasHdr || hasYN || hasMenu) {
		return true, summary, ""
	}
	if hasYN && !hasMenu {
		return true, summary, "y\r"
	}
	return true, summary, "\r"
}

const posixRmShim = `#!/bin/sh
if [ "${AGS_AUTO_SAFE:-0}" = "1" ]; then
  has_rf=0
  for arg in "$@"; do
    case "$arg" in
      -*r*f*|-*f*r*|--recursive) has_rf=1 ;;
    esac
  done
  for arg in "$@"; do
    case "$arg" in
      /|/*)
        case "$arg" in
          /tmp/*|/private/tmp/*|/var/folders/*) ;;
          /)
            echo "[ags Auto-Safe Guard] Blocked catastrophic 'rm /'. Disable Auto-Safe (^S) if intentional." >&2
            exit 126
            ;;
          *)
            slash_cnt=$(printf "%s" "$arg" | tr -cd '/' | wc -c | tr -d ' ')
            if [ "$has_rf" = "1" ] && [ "${slash_cnt:-0}" -le 2 ]; then
              echo "[ags Auto-Safe Guard] Blocked high-level 'rm -rf $arg'. Disable Auto-Safe (^S) if intentional." >&2
              exit 126
            fi
            ;;
        esac
        ;;
      "$HOME"|"$HOME/"|"~"|"~/"|..|../)
        if [ "$has_rf" = "1" ]; then
          echo "[ags Auto-Safe Guard] Blocked catastrophic 'rm -rf $arg'. Disable Auto-Safe (^S) if intentional." >&2
          exit 126
        fi
        ;;
    esac
  done
fi
CLEAN_PATH=$(printf "%s" "$PATH" | awk -v RS=: -v ORS=: '$0 !~ /ags_safebin$/' | sed 's/:$//')
exec env PATH="$CLEAN_PATH" rm "$@"
`

const posixGitShim = `#!/bin/sh
if [ "${AGS_AUTO_SAFE:-0}" = "1" ]; then
  sub="${1:-}"
  if [ "$sub" = "reset" ]; then
    for arg in "$@"; do
      if [ "$arg" = "--hard" ]; then
        echo "[ags Auto-Safe Guard] Blocked 'git reset --hard' under Auto-Safe. Press ^S in ags to approve manually." >&2
        exit 126
      fi
    done
  elif [ "$sub" = "clean" ]; then
    for arg in "$@"; do
      case "$arg" in
        -*f*)
          echo "[ags Auto-Safe Guard] Blocked 'git clean -f' under Auto-Safe. Press ^S in ags to approve manually." >&2
          exit 126
          ;;
      esac
    done
  elif [ "$sub" = "push" ]; then
    for arg in "$@"; do
      case "$arg" in
        --force-with-lease*) ;;
        --force|-f)
          echo "[ags Auto-Safe Guard] Blocked 'git push --force' under Auto-Safe (use --force-with-lease or press ^S)." >&2
          exit 126
          ;;
      esac
    done
  fi
fi
CLEAN_PATH=$(printf "%s" "$PATH" | awk -v RS=: -v ORS=: '$0 !~ /ags_safebin$/' | sed 's/:$//')
exec env PATH="$CLEAN_PATH" git "$@"
`

const posixDdShim = `#!/bin/sh
if [ "${AGS_AUTO_SAFE:-0}" = "1" ]; then
  for arg in "$@"; do
    case "$arg" in
      of=/dev/disk*|of=/dev/sd*|of=/dev/nvme*|of=/dev/rdisk*)
        echo "[ags Auto-Safe Guard] Blocked raw block-device 'dd $arg' under Auto-Safe." >&2
        exit 126
        ;;
    esac
  done
fi
CLEAN_PATH=$(printf "%s" "$PATH" | awk -v RS=: -v ORS=: '$0 !~ /ags_safebin$/' | sed 's/:$//')
exec env PATH="$CLEAN_PATH" dd "$@"
`

const posixSudoShim = `#!/bin/sh
if [ "${AGS_AUTO_SAFE:-0}" = "1" ]; then
  case " $* " in
    *" rm "*|*" mkfs"*|*" dd "*|*" diskutil erase"*)
      echo "[ags Auto-Safe Guard] Blocked destructive 'sudo' command under Auto-Safe. Press ^S in ags to run manually." >&2
      exit 126
      ;;
  esac
fi
CLEAN_PATH=$(printf "%s" "$PATH" | awk -v RS=: -v ORS=: '$0 !~ /ags_safebin$/' | sed 's/:$//')
exec env PATH="$CLEAN_PATH" sudo "$@"
`

func ensureAutoSafeShimDir() string {
	dir := filepath.Join(agyDataDir(), "ags_safebin")
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return ""
	}
	_ = os.Chmod(dir, 0o700)
	if runtime.GOOS != "windows" {
		shims := map[string]string{
			"rm":   posixRmShim,
			"git":  posixGitShim,
			"dd":   posixDdShim,
			"sudo": posixSudoShim,
		}
		for name, body := range shims {
			p := filepath.Join(dir, name)
			existing, err := os.ReadFile(p)
			if err != nil || string(existing) != body {
				_ = os.WriteFile(p, []byte(body), 0o700)
			}
			_ = os.Chmod(p, 0o700)
		}
	}
	return dir
}
