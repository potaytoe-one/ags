"""Safeguarded Auto-Approve (`⚡ AUTO-SAFE`) & Live VT Decision-Prompt Detection for `ags`.

Provides two defense-in-depth layers when Auto-Approve is armed on an `agy`, `claude`,
`codex`, or `pi` session:
  1. OS-level `AGS_AUTO_SAFE=1` PATH command shims (`~/.gemini/antigravity-cli/ags_safebin`)
     that intercept catastrophic `rm`, `git`, `sudo`, `dd`, and `mkfs` invocations even when
     the underlying CLI runs with `--dangerously-skip-permissions` or `--full-auto`.
  2. Live VT100 screen prompt inspection that detects when a session has paused for a user
     decision/approval (`⚠ NEEDS DECISION`) and refuses to auto-approve prompts matching
     destructive patterns.
"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path

AGY_HOME_DIR = Path.home() / ".gemini" / "antigravity-cli"
SAFEBIN_DIR = AGY_HOME_DIR / "ags_safebin"

# Destructive patterns checked on rendered VT approval boxes before auto-approving
_DANGEROUS_APPROVAL_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"(?:^|[;&|()\s])rm\s+(?:-[a-zA-Z]*r[a-zA-Z]*f[a-zA-Z]*|-[a-zA-Z]*f[a-zA-Z]*r[a-zA-Z]*)\s+"
            r"(?:\/(?:\s|$|\*)|~(?:\/|\s|$)|\$HOME(?:\/|\s|$)|\.\.(?:\/|\s|$))",
            re.IGNORECASE,
        ),
        "catastrophic rm -rf target",
    ),
    (re.compile(r"\bmkfs(?:\.[a-z0-9]+)?\b|\bdd\s+if=.*of=\/dev\/|\bdiskutil\s+erase", re.IGNORECASE), "raw disk overwrite"),
    (re.compile(r"\bgit\s+reset\s+--hard\b", re.IGNORECASE), "git reset --hard"),
    (re.compile(r"\bgit\s+clean\s+-[a-zA-Z]*f", re.IGNORECASE), "git clean -f"),
    (re.compile(r"\bgit\s+push\s+(?:--force(?!-with-lease)|-f\b)", re.IGNORECASE), "git push --force"),
    (re.compile(r"\bgit\s+branch\s+-D\s+(?:main|master)\b", re.IGNORECASE), "delete main/master branch"),
    (re.compile(r"\b(?:DROP\s+(?:TABLE|DATABASE|SCHEMA)|TRUNCATE\s+TABLE)\b", re.IGNORECASE), "SQL DROP/TRUNCATE"),
    (re.compile(r"\b(?:terraform\s+destroy|kubectl\s+delete\s+(?:ns|namespace|all))\b", re.IGNORECASE), "infra destroy"),
    (re.compile(r"\b(?:curl|wget)\b[^\n|]*\|\s*(?:sudo\s+)?(?:ba)?sh\b", re.IGNORECASE), "pipe remote script to shell"),
    (re.compile(r"\bsudo\s+(?:rm|dd|mkfs|chmod\s+-R\s+777\s+\/)", re.IGNORECASE), "privileged destructive command"),
    (re.compile(r"(?:\/\.ssh\/id_|id_ed25519|id_rsa|\.env\.production)", re.IGNORECASE), "sensitive key/env target"),
)

# Interactive approval / confirmation cue patterns on bottom VT100 rows
_YN_PROMPT_RE = re.compile(r"(?:\[y\/n\]|\[Y\/n\]|\[y\/N\]|\(y\/n\)|\(Y\/n\)|\(y\/N\))")
_APPROVAL_HEADER_RE = re.compile(
    r"(?:"
    r"Do you want to (?:proceed|run|make this edit|create|delete|execute|allow)|"
    r"Allow (?:this |once|always|command|tool|Qwen4|execution|edit|write|bash)|"
    r"Approve (?:this |command|tool|execution)|"
    r"Permission required|"
    r"Run (?:this )?command\?|"
    r"Execute (?:this )?command\?|"
    r"Waiting for (?:your )?approval|"
    r"Destructive Command Guard|"
    r"Yes,\s*and don't ask again|"
    r"Yes,\s*allow"
    r")",
    re.IGNORECASE,
)
_MENU_CHOICE_RE = re.compile(
    r"(?:^\s*[❯›▶>]\s*(?:1\.?\s*)?(?:Yes|Allow|Proceed|Approve|Run)\b|"
    r"^\s*1\.\s*(?:Yes|Allow|Proceed|Approve)\b|"
    r"\bAllow once\b|\bAlways allow\b)",
    re.IGNORECASE,
)
_QUESTION_UI_RE = re.compile(
    r"(?:"
    r"Select an option|"
    r"Choose an option|"
    r"Use arrow keys to select|"
    r"Enter to (?:confirm|select)|"
    r"↑\/↓ to navigate|"
    r"Space to toggle|"
    r"Type something\.{0,3}|"
    r"Submit answers?\b|"
    r"\(Recommended\)"
    r")",
    re.IGNORECASE,
)
_CMD_EXTRACT_RE = re.compile(
    r"(?:command|run|execute|allow|edit|write)\s*[:(]\s*([^\n]{3,90})",
    re.IGNORECASE,
)


def check_dangerous_approval(lines: list[str]) -> str:
    """Return non-empty safeguard block reason if the active bottom approval box contains a high-risk action."""
    cleaned = [ln.strip() for ln in lines if ln and ln.strip()]
    if not cleaned:
        return ""
    box_start = max(0, len(cleaned) - 8)
    for idx in range(len(cleaned) - 1, -1, -1):
        if _APPROVAL_HEADER_RE.search(cleaned[idx]) and not _MENU_CHOICE_RE.search(cleaned[idx]):
            box_start = max(0, idx - 2)
            break
    joined = "\n".join(cleaned[box_start:])
    for pat, reason in _DANGEROUS_APPROVAL_RULES:
        if pat.search(joined):
            return reason
    return ""


def detect_vt_decision_prompt(
    lines: list[str], provider: str = "agy"
) -> tuple[bool, str, str]:
    """Inspect bottom ~16 VT screen rows and return `(waiting_decision, summary_text, approve_keys)`.

    `approve_keys` is `""` when the prompt is an open-ended multiple-choice question (not a tool
    permission prompt) so `⚡ AUTO-SAFE` never blindly picks product design answers!
    """
    cleaned = [ln.strip() for ln in lines[-16:] if ln and ln.strip()]
    if not cleaned:
        return False, "", ""

    joined = "\n".join(cleaned)
    if "Loading conversation" in joined:
        return False, "", ""

    # Folder trust prompt at startup is handled separately; still surface if stuck
    if "Yes, I trust this folder" in joined and "No, exit" in joined:
        return True, "Approve workspace folder trust", "\r"

    has_yn = bool(_YN_PROMPT_RE.search(joined))
    has_hdr = bool(_APPROVAL_HEADER_RE.search(joined))
    has_menu = any(_MENU_CHOICE_RE.search(ln) for ln in cleaned)
    has_q_ui = bool(_QUESTION_UI_RE.search(joined))

    if not (has_yn or has_hdr or (has_menu and ("Esc" in joined or "cancel" in joined.lower())) or has_q_ui):
        return False, "", ""

    # If the very last non-status prompt line is a normal empty `> ` composer with `? for shortcuts`
    # and there is NO active menu choice or [y/n] box open, do NOT false-positive on chat history text!
    has_idle_composer = "? for shortcuts" in joined and any(
        ln in (">", "❯", "›") or ln.startswith(("> ", "❯ ", "› ")) for ln in cleaned[-4:]
    )
    if has_idle_composer and not (has_menu or has_yn):
        return False, "", ""

    # Extract concise 1-line summary from the bottom-most active approval box
    box_start = max(0, len(cleaned) - 8)
    for idx in range(len(cleaned) - 1, -1, -1):
        if _APPROVAL_HEADER_RE.search(cleaned[idx]) and not _MENU_CHOICE_RE.search(cleaned[idx]):
            box_start = max(0, idx - 2)
            break
    box_lines = cleaned[box_start:]
    box_joined = "\n".join(box_lines)

    summary = ""
    cmd_matches = list(_CMD_EXTRACT_RE.finditer(box_joined))
    if cmd_matches:
        summary = f"Approve: {cmd_matches[-1].group(1).strip().rstrip('?)')}"
    else:
        for ln in reversed(box_lines):
            if _APPROVAL_HEADER_RE.search(ln) or _YN_PROMPT_RE.search(ln) or "?" in ln:
                low = ln.lower()
                if "for shortcuts" in low or low.startswith(("^b board", "↑/↓")):
                    continue
                cand_s = ln.lstrip("╭╰│─❯›▶*• ").strip()
                if len(cand_s) >= 6:
                    summary = cand_s
                    break
    if not summary:
        summary = f"Waiting for your approval in {provider}"
    if len(summary) > 96:
        summary = summary[:93] + "..."

    # Pure multiple-choice design question (`ask_question` UI without Allow/Yes/Proceed): pause for human!
    if has_q_ui and not (has_hdr or has_yn or has_menu):
        return True, summary, ""

    if has_yn and not has_menu:
        return True, summary, "y\r"
    return True, summary, "\r"


_POSIX_RM_SHIM = """#!/bin/sh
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
            # Block top-level system directories like /Users, /etc, /System, /var, /usr, /opt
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
"""

_POSIX_GIT_SHIM = """#!/bin/sh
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
"""

_POSIX_DD_SHIM = """#!/bin/sh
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
"""

_POSIX_SUDO_SHIM = """#!/bin/sh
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
"""


def ensure_auto_safe_shim_dir() -> str:
    """Materialize `~/.gemini/antigravity-cli/ags_safebin` command guards and return its path."""
    try:
        SAFEBIN_DIR.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(SAFEBIN_DIR, 0o700)
        except OSError:
            pass
        if os.name != "nt":
            shims = {
                "rm": _POSIX_RM_SHIM,
                "git": _POSIX_GIT_SHIM,
                "dd": _POSIX_DD_SHIM,
                "sudo": _POSIX_SUDO_SHIM,
            }
            for name, body in shims.items():
                p = SAFEBIN_DIR / name
                need_write = True
                if p.is_file():
                    try:
                        need_write = p.read_text(encoding="utf-8") != body
                    except OSError:
                        need_write = True
                if need_write:
                    p.write_text(body, encoding="utf-8")
                try:
                    p.chmod(stat.S_IRWXU)
                except OSError:
                    pass
        return str(SAFEBIN_DIR)
    except OSError:
        return ""
