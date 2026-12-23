"""Fast read-only indexer, transcript/tool-trace parser, cache, and user state store for ags."""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import sqlite3
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from .ansi import sanitize_inline, short_session_key
from .mux import DEFAULT_WORKSPACE, LiveMuxSession, get_superseded_wrappers, list_live_sessions

AGY_DIR = Path(
    os.path.expanduser(os.environ.get("AGY_DATA_DIR", "~/.gemini/antigravity-cli"))
)
CLAUDE_DIR = Path(
    os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR", "~/.claude"))
)
CLAUDE_PROJECTS_DIR = CLAUDE_DIR / "projects"
CODEX_DIR = Path(
    os.path.expanduser(os.environ.get("CODEX_HOME", "~/.codex"))
)
_CODEX_ROLLOUT_UUID_RE = re.compile(
    r"rollout-.*?([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\.jsonl$"
)


def _codex_home_dir() -> Path:
    return Path(os.path.expanduser(os.environ.get("CODEX_HOME", str(CODEX_DIR))))


def _pi_sessions_dir() -> Path:
    s_env = os.environ.get("PI_CODING_AGENT_SESSION_DIR", "").strip()
    if s_env:
        return Path(os.path.expanduser(s_env))
    a_env = os.environ.get("PI_CODING_AGENT_DIR", "~/.pi/agent").strip()
    return Path(os.path.expanduser(a_env)) / "sessions"
DB_PATH = AGY_DIR / "conversation_summaries.db"
META_JSON_PATH = AGY_DIR / "cache" / "conversation_metadata.json"
LAST_CONVS_PATH = AGY_DIR / "cache" / "last_conversations.json"
WORKING_SET_PATH = AGY_DIR / "cache" / "agent_view_working_set.json"
HISTORY_PATH = AGY_DIR / "history.jsonl"
ANNOTATIONS_DIR = AGY_DIR / "annotations"
BRAIN_DIR = AGY_DIR / "brain"

AGS_STATE_PATH = AGY_DIR / "ags_state.json"
AGS_CACHE_PATH = AGY_DIR / "ags_cache.json"

HEAD_READ_BYTES = 8192
TAIL_READ_BYTES = 196608

_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)(?:</USER_REQUEST>|$)", re.DOTALL)
_STRIP_BLOCKS_RE = re.compile(
    r"<(ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE|EPHEMERAL_MESSAGE|CONVERSATION_SUMMARIES|task-notification|local-command-stdout|local-command-caveat|command-name|command-message|command-args)\b[^>]*>.*?(?:</\1>|$)",
    re.DOTALL | re.IGNORECASE,
)
_STAGE_STRIP_BLOCKS_RE = re.compile(
    r"<(ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE|EPHEMERAL_MESSAGE|CONVERSATION_SUMMARIES|task-notification|local-command-stdout|local-command-caveat|command-name|command-message|command-args)\b[^>]*>.*?</\1>",
    re.DOTALL | re.IGNORECASE,
)
_XML_TAG_RE = re.compile(r"</?[A-Z_]{3,}>")
_PBTXT_TITLE_RE = re.compile(r'title:\s*"((?:[^"\\]|\\.)*)"')
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_CODE_BLOCK_RE = re.compile(r"```.*?```", re.DOTALL)


@dataclass(slots=True)
class ToolTrace:
    call: str                 # e.g. "Bash(pytest -q)" or "Update(views.py)"
    sub: str = ""             # e.g. "✓ exit 0 · 23 passed" or "Read 194 lines"
    sub_kind: str = "info"    # "ok" | "err" | "info"
    diff_del: str = ""        # Optional red diff pill line, e.g. "- cooldown = 30"
    diff_add: str = ""        # Optional green diff pill line, e.g. "+ cooldown = 180"


@dataclass(slots=True)
class StageEvent:
    kind: str  # "user" | "thinking" | "tool" | "assistant" | "shell"
    text: str = ""
    tool: ToolTrace | None = None
    ts: float = 0.0


@dataclass(slots=True)
class SessionRecord:
    conversation_id: str
    title: str
    summary: str
    workspace: str
    repo_tag: str
    model_tag: str
    step_count: int
    tokens: int
    last_modified_ts: float
    first_created_ts: float
    duration_sec: float
    agy_status: str
    parent_id: str
    last_user: str
    last_assistant: str
    tool_traces: list[ToolTrace] = field(default_factory=list)
    # State & live mux fields
    disabled: bool = False
    boot_enabled: bool = False
    is_live: bool = False
    mux_backend: str = ""
    mux_name: str = ""
    mux_tty: str = ""
    mux_attached: bool = False
    # Question & prompt fields
    pending_question: str = ""
    question_options: list[str] = field(default_factory=list)
    question_kind: str = ""  # "" | "tool" | "chat" | "approval"
    sending_prompt: bool = False
    # Live @programmergrind thinking telemetry
    is_thinking: bool = False
    thinking_headline: str = ""
    thinking_snippet: str = ""
    active_turn_elapsed: float = 0.0
    # Provider & raw transcript location
    provider: str = "agy"  # "agy" | "claude" | "codex" | "pi"
    transcript_path: str = ""
    # Normalized status: "busy" (amber) | "completed" (green) | "idle" (blue, live) | "closed" (dim) | "archived" | "disabled"
    session_state: str = "idle"
    # User engagement timestamp (for fixed latest-engaged-first ordering) & 0-based sequential pin index
    last_engaged_ts: float = 0.0
    pinned_slot: int = -1
    # Archive state: True when manually killed/archived OR inactive >72h (never True while pinned!)
    is_archived: bool = False
    archive_reason: str = ""  # "" | "manual" | "72h"
    # Subagent, decision-pause & safeguarded auto-approve telemetry
    active_subagents: int = 0
    subagent_headline: str = ""
    needs_decision: bool = False
    decision_prompt: str = ""
    auto_approve: bool = False

    @property
    def short_id(self) -> str:
        return short_session_key(self.conversation_id)


def normalize_pinned_order(pinned_slots: dict[str, int]) -> dict[str, int]:
    """Normalize pinned_slots to contiguous 0..K-1 pin numbers (Pin #1 .. Pin #K) with zero gaps."""
    if not pinned_slots:
        return {}
    ordered = sorted(pinned_slots.items(), key=lambda kv: (int(kv[1]), kv[0]))
    return {cid: idx for idx, (cid, _) in enumerate(ordered)}


@dataclass
class AgsState:
    disabled: set[str] = field(default_factory=set)
    archived: set[str] = field(default_factory=set)
    boot_enabled: set[str] = field(default_factory=set)
    custom_names: dict[str, str] = field(default_factory=dict)
    workspaces: dict[str, str] = field(default_factory=dict)
    seen_ts: dict[str, float] = field(default_factory=dict)
    engaged_ts: dict[str, float] = field(default_factory=dict)
    pinned_slots: dict[str, int] = field(default_factory=dict)
    boot_initialized: bool = False
    seen_initialized: bool = False
    seen_v2_initialized: bool = False
    hide_disabled: bool = False
    show_closed: bool = False
    board_cards: int = 6
    locked_font_size: int = 0
    splash_theme: str = "shuffle"
    splash_sound: bool = True
    last_splash_shown: str = ""
    anchor_cid: str = ""
    notify_mode: str = "bell"  # "bell" | "desktop" | "off"
    auto_approve: set[str] = field(default_factory=set)
    manual_order: list[str] = field(default_factory=list)
    _deleted_names: set[str] = field(default_factory=set, repr=False)
    _disk_updated_at: float = field(default=0.0, repr=False)

    def delete_custom_name(self, cid: str) -> None:
        self.custom_names.pop(cid, None)
        self._deleted_names.add(cid)

    def set_custom_name(self, cid: str, name: str) -> None:
        self._deleted_names.discard(cid)
        self.custom_names[cid] = name

    def sync_from_disk(self, path: Path = AGS_STATE_PATH) -> None:
        """Merge custom_names, workspaces, and engaged_ts written asynchronously by `pty_daemon`."""
        # Migrate any temporary `frk*` / `new*` keys whose daemon has resolved to a full UUID
        tabs_dir = AGY_DIR / "ags_tabs"
        for temp_k in [k for k in list(self.custom_names.keys()) if k.startswith(("frk", "new"))]:
            mp = tabs_dir / f"{temp_k}.json"
            if mp.is_file():
                try:
                    md = json.loads(mp.read_text(encoding="utf-8"))
                    rcid = str(md.get("cid") or "").strip()
                    if len(rcid) >= 16 and rcid != temp_k:
                        lbl = self.custom_names.pop(temp_k)
                        if rcid not in self.custom_names and rcid not in self._deleted_names:
                            self.custom_names[rcid] = lbl
                        ws_t = self.workspaces.pop(temp_k, "")
                        if ws_t and rcid not in self.workspaces:
                            self.workspaces[rcid] = ws_t
                        eng_t = self.engaged_ts.pop(temp_k, 0.0)
                        if eng_t:
                            self.engaged_ts[rcid] = max(float(eng_t), float(self.engaged_ts.get(rcid, 0.0)))
                        if self.anchor_cid == temp_k:
                            self.anchor_cid = rcid
                        if temp_k in self.auto_approve:
                            self.auto_approve.discard(temp_k)
                            self.auto_approve.add(rcid)
                        if temp_k in self.manual_order:
                            self.manual_order = [rcid if x == temp_k else x for x in self.manual_order]
                except (OSError, ValueError):
                    pass

        if not path.exists():
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        disk_updated = float(raw.get("updated_at") or 0.0)
        external_newer = disk_updated > (self._disk_updated_at + 0.0001)
        disk_names = raw.get("custom_names")
        if isinstance(disk_names, dict):
            for k, v in disk_names.items():
                ks = str(k)
                if (
                    isinstance(v, str)
                    and v.strip()
                    and (external_newer or ks not in self.custom_names)
                    and ks not in self._deleted_names
                    and not ks.startswith(("frk", "new"))
                ):
                    self.custom_names[ks] = v
        if external_newer:
            if isinstance(disk_names, dict):
                self.custom_names = {
                    str(k): str(v).strip()
                    for k, v in disk_names.items()
                    if isinstance(v, str) and str(v).strip() and str(k) not in self._deleted_names
                }
            disk_arch = raw.get("archived")
            if isinstance(disk_arch, list):
                self.archived = {str(x) for x in disk_arch if x}
            disk_dis = raw.get("disabled")
            if isinstance(disk_dis, list):
                self.disabled = {str(x) for x in disk_dis if x}
            disk_pins = raw.get("pinned_slots")
            if isinstance(disk_pins, dict):
                self.pinned_slots = normalize_pinned_order(
                    {str(k): max(0, int(v)) for k, v in disk_pins.items() if isinstance(v, (int, float))}
                )
            from .splash import ALL_VALID_SPLASH_SETTINGS, normalize_splash_theme

            disk_splash = normalize_splash_theme(str(raw.get("splash_theme") or "").strip())
            if disk_splash in ALL_VALID_SPLASH_SETTINGS:
                self.splash_theme = disk_splash
            if isinstance(raw.get("splash_sound"), bool):
                self.splash_sound = bool(raw.get("splash_sound"))
            if isinstance(raw.get("anchor_cid"), str):
                self.anchor_cid = str(raw.get("anchor_cid") or "").strip()
            disk_nm = str(raw.get("notify_mode") or "").strip()
            if disk_nm in ("bell", "desktop", "off"):
                self.notify_mode = disk_nm
            disk_aa = raw.get("auto_approve")
            if isinstance(disk_aa, list):
                self.auto_approve = {str(x) for x in disk_aa if x}
            disk_mo = raw.get("manual_order")
            if isinstance(disk_mo, list):
                self.manual_order = list(dict.fromkeys(str(x) for x in disk_mo if x))
            self._disk_updated_at = disk_updated
        disk_ws = raw.get("workspaces")
        if isinstance(disk_ws, dict):
            for k, v in disk_ws.items():
                ks = str(k)
                if isinstance(v, str) and v.strip() and ks not in self.workspaces and not ks.startswith(("frk", "new")):
                    self.workspaces[ks] = v
        disk_eng = raw.get("engaged_ts")
        if isinstance(disk_eng, dict):
            for k, v in disk_eng.items():
                if isinstance(v, (int, float)):
                    ks = str(k)
                    self.engaged_ts[ks] = max(float(self.engaged_ts.get(ks, 0.0)), float(v))

    @classmethod
    def load(cls, path: Path = AGS_STATE_PATH) -> "AgsState":
        if not path.exists():
            return cls()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            raw_seen = raw.get("seen_ts", {})
            seen_clean = (
                {str(k): float(v) for k, v in raw_seen.items() if isinstance(v, (int, float))}
                if isinstance(raw_seen, dict)
                else {}
            )
            raw_eng = raw.get("engaged_ts", {})
            eng_clean = (
                {str(k): float(v) for k, v in raw_eng.items() if isinstance(v, (int, float))}
                if isinstance(raw_eng, dict)
                else {}
            )
            raw_pins = raw.get("pinned_slots", {})
            pins_raw_clean = (
                {str(k): max(0, int(v)) for k, v in raw_pins.items() if isinstance(v, (int, float))}
                if isinstance(raw_pins, dict)
                else {}
            )
            pins_clean = normalize_pinned_order(pins_raw_clean)
            from .splash import ALL_VALID_SPLASH_SETTINGS, normalize_splash_theme

            norm_sp = normalize_splash_theme(str(raw.get("splash_theme") or "shuffle"))
            return cls(
                disabled=set(raw.get("disabled", [])),
                archived=set(raw.get("archived", [])),
                boot_enabled=set(raw.get("boot_enabled", [])),
                custom_names=dict(raw.get("custom_names", {})),
                workspaces=dict(raw.get("workspaces", {})),
                seen_ts=seen_clean,
                engaged_ts=eng_clean,
                pinned_slots=pins_clean,
                boot_initialized=bool(raw.get("boot_initialized", False)),
                seen_initialized=bool(raw.get("seen_initialized", False)),
                seen_v2_initialized=bool(raw.get("seen_v2_initialized", False)),
                hide_disabled=bool(raw.get("hide_disabled", False)),
                show_closed=bool(raw.get("show_closed", False)),
                board_cards=int(raw.get("board_cards", 6)) if int(raw.get("board_cards", 6)) in (4, 6, 9, 12) else 6,
                locked_font_size=max(0, int(raw.get("locked_font_size", 0))),
                splash_theme=norm_sp if norm_sp in ALL_VALID_SPLASH_SETTINGS else "shuffle",
                splash_sound=bool(raw.get("splash_sound", True)),
                last_splash_shown=str(raw.get("last_splash_shown") or ""),
                anchor_cid=str(raw.get("anchor_cid") or "").strip(),
                notify_mode=str(raw.get("notify_mode") or "bell")
                if str(raw.get("notify_mode") or "bell") in ("bell", "desktop", "off")
                else "bell",
                auto_approve={str(x) for x in raw.get("auto_approve", []) if x}
                if isinstance(raw.get("auto_approve"), list)
                else set(),
                manual_order=list(dict.fromkeys(str(x) for x in raw.get("manual_order", []) if x))
                if isinstance(raw.get("manual_order"), list)
                else [],
                _disk_updated_at=float(raw.get("updated_at") or 0.0),
            )
        except (OSError, ValueError, TypeError):
            return cls()

    def save(self, path: Path = AGS_STATE_PATH) -> None:
        self.sync_from_disk(path)
        self.pinned_slots = normalize_pinned_order(self.pinned_slots)
        now_save = time.time()
        payload = {
            "disabled": sorted(self.disabled),
            "archived": sorted(self.archived),
            "boot_enabled": sorted(self.boot_enabled),
            "custom_names": self.custom_names,
            "workspaces": self.workspaces,
            "seen_ts": self.seen_ts,
            "engaged_ts": self.engaged_ts,
            "pinned_slots": self.pinned_slots,
            "boot_initialized": self.boot_initialized,
            "seen_initialized": self.seen_initialized,
            "seen_v2_initialized": self.seen_v2_initialized,
            "hide_disabled": self.hide_disabled,
            "show_closed": self.show_closed,
            "board_cards": self.board_cards,
            "locked_font_size": self.locked_font_size,
            "splash_theme": self.splash_theme,
            "splash_sound": self.splash_sound,
            "last_splash_shown": self.last_splash_shown,
            "anchor_cid": self.anchor_cid,
            "notify_mode": self.notify_mode,
            "auto_approve": sorted(self.auto_approve),
            "manual_order": list(dict.fromkeys(x for x in self.manual_order if x)),
            "updated_at": now_save,
        }
        self._disk_updated_at = now_save
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(f".json.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            pass


def clean_user_text(raw: str) -> str:
    if not raw:
        return ""
    matches = _USER_REQ_RE.findall(raw)
    text = "\n".join(m for m in matches if m.strip()) if matches else raw
    text = _STRIP_BLOCKS_RE.sub(" ", text)
    text = _XML_TAG_RE.sub(" ", text)
    # Strip leading "The following is a <SYSTEM_MESSAGE>..." boilerplate if present
    if "not actually sent by the user" in text:
        idx = text.find("content=")
        if idx != -1:
            text = text[idx + 8 :]
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    joined = " ".join(lines)
    return re.sub(r"\s+", " ", joined).strip()


def clean_user_multiline(raw: str) -> str:
    """Clean XML wrappers from user input while preserving multi-line paragraphs, bullets, & indentation."""
    if not raw:
        return ""
    matches = _USER_REQ_RE.findall(raw)
    text = "\n".join(m for m in matches if m.strip()) if matches else raw
    text = _STRIP_BLOCKS_RE.sub("", text)
    text = _XML_TAG_RE.sub("", text)
    if "not actually sent by the user" in text:
        idx = text.find("content=")
        if idx != -1:
            text = text[idx + 8 :]
    out: list[str] = []
    for ln in text.splitlines():
        r = ln.rstrip()
        if not r.strip():
            if out and out[-1] != "":
                out.append("")
        else:
            out.append(r)
    while out and out[-1] == "":
        out.pop()
    return "\n".join(out).strip("\n")


def clean_assistant_text(raw: str) -> str:
    if not raw:
        return ""
    text = _CODE_BLOCK_RE.sub(" [code] ", raw)
    text = _MD_LINK_RE.sub(r"\1", text)
    text = _STRIP_BLOCKS_RE.sub(" ", text)
    cleaned_lines: list[str] = []
    for ln in text.splitlines():
        s = ln.strip()
        if not s or s.startswith(("---", "```", "|---")):
            continue
        s = re.sub(r"^#{1,6}\s+", "", s)
        s = re.sub(r"^[-*•]\s+", "", s)
        s = s.replace("**", "").replace("__", "").replace("`", "")
        if s:
            cleaned_lines.append(s)
    return re.sub(r"\s+", " ", " ".join(cleaned_lines)).strip()


def shorten_model(model: str) -> str:
    if not model:
        return "agy"
    m = model.lower().strip()
    for prefix in ("gemini-4-", "gemini-3-", "gemini-2.5-", "gemini-", "claude-"):
        if m.startswith(prefix):
            m = m[len(prefix) :]
            break
    return m[:18]


def format_tokens(n: int) -> str:
    if n <= 0:
        return "0"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def format_age(ts: float, now: float | None = None) -> str:
    if ts <= 0:
        return "—"
    now_ts = now if now is not None else time.time()
    delta = max(0, int(now_ts - ts))
    if delta < 45:
        return "now"
    if delta < 3600:
        return f"{delta // 60}m ago"
    if delta < 86400:
        h = delta // 3600
        m = (delta % 3600) // 60
        return f"{h}h {m}m" if h < 6 and m else f"{h}h ago"
    days = delta // 86400
    if days < 30:
        return f"{days}d ago"
    return f"{days // 30}mo ago"


def format_duration(seconds: float) -> str:
    if seconds <= 0:
        return "—"
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        m, rem = divmod(s, 60)
        return f"{m}m {rem}s" if m < 15 and rem else f"{m}m"
    h, rem = divmod(s, 3600)
    m = rem // 60
    if h < 48:
        return f"{h}h {m}m" if m else f"{h}h"
    return f"{h // 24}d {(h % 24)}h"


def parse_iso_ts(val: str) -> float:
    if not val or val.startswith("0001-01-01"):
        return 0.0
    try:
        s = val.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return dt.datetime.fromisoformat(s).timestamp()
    except ValueError:
        return 0.0


def _decode_arg(val: Any) -> Any:
    if isinstance(val, str):
        s = val.strip()
        if s and s[0] in ('"', "{", "["):
            try:
                return json.loads(s)
            except ValueError:
                if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
                    return s[1:-1]
    return val


def _extract_project_workspace(file_path: str) -> str | None:
    if not file_path:
        return None
    is_win_drive = len(file_path) >= 3 and file_path[1:3] in (":\\", ":/")
    if not is_win_drive and not file_path.startswith(("/Users/", "/home/")):
        return None
    norm_sl = file_path.replace("\\", "/")
    if "/.gemini/" in norm_sl or "/.codex/" in norm_sl or "/.pi/" in norm_sl or norm_sl.startswith(("/tmp/", "/private/tmp/")):
        return None
    p = Path(file_path)
    parts = p.parts
    if len(parts) >= 5 and parts[1] in ("Users", "home") and parts[3].lower() in ("developer", "documents", "code", "projects"):
        candidate = Path(*parts[:5])
        if candidate.is_dir():
            return str(candidate)
    cur = p if p.is_dir() else p.parent
    for _ in range(5):
        if (cur / ".git").exists() and cur.is_dir():
            return str(cur)
        if cur.parent == cur or str(cur) in ("/Users", "/home", "/"):
            break
        cur = cur.parent
    return None


def _summarize_generic_result(tool_name: str, step: dict[str, Any]) -> tuple[str, str]:
    status = step.get("status", "")
    if status == "RUNNING":
        return ("⟳ running in background…", "info")
    content = str(step.get("content", "") or "")
    exit_code = step.get("exit_code")

    # Strip "Created At: ...\nCompleted At: ...\n"
    body_lines = [
        ln.strip()
        for ln in content.splitlines()
        if ln.strip()
        and not ln.startswith(("Created At:", "Completed At:", "Command exited with code", "Command output:"))
    ]

    if tool_name == "read_file":
        for ln in body_lines[:2]:
            m = re.search(r"Showing lines (\d+)-(\d+) of (\d+)", ln)
            if m:
                count = int(m.group(2)) - int(m.group(1)) + 1
                return (f"Read {count} lines", "info")
            if "binary file" in ln.lower():
                return ("Read media file", "info")
        return ("Read file", "info")

    if exit_code is not None:
        snippet = body_lines[0][:44] if body_lines else ""
        # Strip ANSI escapes from command output snippet
        snippet = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", snippet).strip()
        if exit_code == 0:
            if snippet and not snippet.startswith("The tool's output was truncated"):
                return (f"✓ {snippet}", "ok")
            return ("✓ exit 0", "ok")
        err_txt = snippet or f"Command failed (exit {exit_code})"
        return (f"✗ {err_txt}", "err")

    if body_lines:
        first = body_lines[0][:44]
        if "Created file" in first or "Edited file" in first or "Updated" in first:
            return (f"✓ {first}", "ok")
        return (first, "info")
    return ("", "info")


def _format_tool_trace(
    tc: dict[str, Any], result_step: dict[str, Any] | None
) -> tuple[ToolTrace, str | None]:
    name = str(tc.get("name", "tool"))
    raw_args = tc.get("args") or {}
    args = {k: _decode_arg(v) for k, v in raw_args.items()} if isinstance(raw_args, dict) else {}

    inferred_ws: str | None = None
    for key in ("Path", "DirectoryPath", "SearchPath", "Cwd"):
        val = args.get(key)
        if isinstance(val, str):
            ws = _extract_project_workspace(val)
            if ws:
                inferred_ws = ws
                break

    sub, sub_kind = _summarize_generic_result(name, result_step) if result_step else ("", "info")

    if name == "run_command":
        cmd = str(args.get("CommandLine") or args.get("toolSummary") or "").strip()
        if cmd.startswith('"'):
            cmd = cmd[1:]
        if cmd.endswith('"'):
            cmd = cmd[:-1]
        cmd = cmd.replace("\\n", " ").replace("\\t", " ").replace('\\"', '"')
        cmd = re.sub(r"\s+", " ", cmd).strip()
        if len(cmd) > 36:
            cmd = cmd[:35] + "…"
        return ToolTrace(call=f"Bash({cmd})", sub=sub, sub_kind=sub_kind), inferred_ws

    if name in ("edit_file", "replace_file_content", "multi_replace_file_content"):
        path = str(args.get("Path") or args.get("TargetFile") or "file")
        base = os.path.basename(path.rstrip("/")) or path
        target = str(args.get("Target") or "")
        repl = str(args.get("Replacement") or "")
        edits = args.get("Edits")
        if not target and isinstance(edits, list) and edits:
            first_edit = edits[0] if isinstance(edits[0], dict) else {}
            target = str(first_edit.get("Target") or "")
            repl = str(first_edit.get("Replacement") or "")

        diff_del = ""
        diff_add = ""
        if target or repl:
            t_lines = [ln.strip() for ln in target.splitlines() if ln.strip()]
            r_lines = [ln.strip() for ln in repl.splitlines() if ln.strip()]
            r_set = set(r_lines)
            t_set = set(t_lines)
            removed = [ln for ln in t_lines if ln not in r_set]
            added = [ln for ln in r_lines if ln not in t_set]
            if removed:
                diff_del = f"- {removed[0][:38]}"
            if added:
                diff_add = f"+ {added[0][:38]}"
            sub = f"+{len(r_lines)} -{len(t_lines)} lines"
            sub_kind = "ok"
        elif result_step:
            rc_txt = str(result_step.get("content") or "")
            m_ed = re.search(r"\(\+(\d+)/-(\d+)\s+lines\)", rc_txt)
            if m_ed:
                n_add, n_del = m_ed.group(1), m_ed.group(2)
                diff_add = f"+ {n_add} additions in {base}"
                if n_del != "0":
                    diff_del = f"- {n_del} deletions in {base}"
                sub = f"+{n_add} -{n_del} lines"
                sub_kind = "ok"
        return (
            ToolTrace(
                call=f"Update({base})",
                sub=sub,
                sub_kind=sub_kind,
                diff_del=diff_del,
                diff_add=diff_add,
            ),
            inferred_ws,
        )

    if name == "write_file":
        path = str(args.get("Path") or "file")
        base = os.path.basename(path.rstrip("/")) or path
        content = str(args.get("Content") or "")
        n_lines = content.count("\n") + (1 if content else 0)
        w_sub = f"Wrote {n_lines} lines" if n_lines else (sub or "Created file")
        return ToolTrace(call=f"Write({base})", sub=w_sub, sub_kind="ok"), inferred_ws

    if name in ("read_file", "view_file"):
        path = str(args.get("Path") or args.get("AbsolutePath") or "file")
        base = os.path.basename(path.rstrip("/")) or path
        return ToolTrace(call=f"Read({base})", sub=sub, sub_kind="info"), inferred_ws

    if name in ("grep_search", "find_by_name", "list_dir"):
        q = str(args.get("Query") or args.get("Pattern") or args.get("DirectoryPath") or "")
        if q.startswith("/"):
            q = os.path.basename(q.rstrip("/")) or q
        return ToolTrace(call=f"Search({q[:30]})", sub=sub, sub_kind="info"), inferred_ws

    if name in ("invoke_subagent", "define_subagent"):
        role = str(args.get("Role") or args.get("Name") or args.get("TypeName") or "subagent")
        return ToolTrace(call=f"Agent({role[:30]})", sub=sub, sub_kind="info"), inferred_ws

    if name == "send_message":
        rec = str(args.get("Recipient") or "")[:8]
        return ToolTrace(call=f"Msg({rec})", sub="sent report", sub_kind="ok"), inferred_ws

    if name in ("search_web", "read_url_content"):
        q = str(args.get("query") or args.get("Url") or "")[:30]
        return ToolTrace(call=f"Web({q})", sub=sub, sub_kind="info"), inferred_ws

    if name == "manage_task":
        act = str(args.get("Action") or "status")
        return ToolTrace(call=f"Task({act})", sub=sub, sub_kind="info"), inferred_ws

    if name == "ask_question":
        qs = args.get("questions")
        q_txt = ""
        if isinstance(qs, list) and qs and isinstance(qs[0], dict):
            q_txt = str(qs[0].get("question") or "")[:34]
        return ToolTrace(call=f"Ask({q_txt})", sub=sub or "waiting on answer", sub_kind="info"), inferred_ws

    short_name = "".join(part.capitalize() for part in name.split("_"))
    return ToolTrace(call=f"{short_name}()", sub=sub, sub_kind=sub_kind), inferred_ws


_URL_RE = re.compile(r"https?://\S+")
_OPT_HEADING_RE = re.compile(
    r"^(?:#{1,4}\s*)?(?:[-*•]\s+|\d+[.)]\s+)?\*{0,2}"
    r"(?:(Option\s+[A-Z0-9]+|Path\s+[A-Z0-9]+|Choice\s+[A-Z0-9]+)\s*[:—\-–]\s*([^*\n]+)|"
    r"\*\*([^*]{3,58})\*\*\s*[:—\-–])",
    re.IGNORECASE,
)


def _extract_question_from_reply(raw_md: str) -> tuple[str, list[str]]:
    """Detect if an assistant reply ends with a question for the user, plus any named choices."""
    if not raw_md or "?" not in raw_md:
        return "", []
    no_code = _CODE_BLOCK_RE.sub("", raw_md)
    no_links = _MD_LINK_RE.sub(r"\1", no_code)
    paragraphs = [
        p.strip()
        for p in re.split(r"\n\s*\n", no_links)
        if p.strip() and not p.strip().startswith(("---", "|---"))
    ]
    if not paragraphs:
        return "", []

    # Check only the closing 2 paragraphs so rhetorical mid-essay headers don't trigger
    tail_paras = paragraphs[-2:]
    question_text = ""
    for para in reversed(tail_paras):
        no_urls = _URL_RE.sub("", para)
        if "?" not in no_urls:
            continue
        # Extract lines or sentences containing '?'
        q_lines: list[str] = []
        for ln in para.splitlines():
            s = ln.strip()
            if not s or s.startswith(("---", "```", "|")):
                continue
            s = re.sub(r"^#{1,6}\s+", "", s)
            s = re.sub(r"^>\s*", "", s)
            s = s.replace("**", "").replace("__", "").replace("`", "").replace("*", "")
            if "?" in _URL_RE.sub("", s):
                q_lines.append(s)
        if q_lines:
            joined = re.sub(r"\s+", " ", " ".join(q_lines)).strip()
            # Keep last question sentence(s) if paragraph was long
            if len(joined) > 230:
                sents = re.split(r"(?<=[.!])\s+", joined)
                q_sents = [sn for sn in sents if "?" in _URL_RE.sub("", sn)]
                if q_sents:
                    joined = " ".join(q_sents[-2:]).strip()
            question_text = joined[:240]
            break

    if not question_text:
        return "", []

    # Extract explicit named options (e.g., "Option 1: ...", "Option 2: ...") if present
    options: list[str] = []
    seen_opts: set[str] = set()
    for ln in no_links.splitlines():
        s = ln.strip()
        if not s:
            continue
        m = _OPT_HEADING_RE.match(s)
        if m:
            if m.group(1) and m.group(2):
                lbl = f"{m.group(1).strip()}: {m.group(2).strip()}"
            else:
                continue
            lbl = lbl.replace("**", "").replace("`", "").strip(" —-–:*")
            lbl = re.sub(r"\*\([^)]*\)\*", "", lbl).strip()
            if 4 <= len(lbl) <= 72 and lbl.lower() not in seen_opts:
                seen_opts.add(lbl.lower())
                options.append(lbl)
    if len(options) < 2 or len(options) > 5:
        options = []

    return question_text, options


def _detect_pending_question(tail_steps: list[dict[str, Any]]) -> tuple[str, list[str], str]:
    """Return (pending_question, options, kind) from steps after the last real user input."""
    if not tail_steps:
        return "", [], ""

    last_user_idx = -1
    for i, st in enumerate(tail_steps):
        if st.get("type") == "USER_INPUT":
            raw_c = str(st.get("content") or "")
            if "not actually sent by the user" not in raw_c:
                last_user_idx = i

    after_steps = tail_steps[last_user_idx + 1 :] if last_user_idx >= 0 else tail_steps
    if not after_steps:
        return "", [], ""

    # 1. Check for unanswered `ask_question` tool call
    for i in range(len(after_steps) - 1, -1, -1):
        st = after_steps[i]
        if st.get("type") != "PLANNER_RESPONSE":
            continue
        tcs = st.get("tool_calls")
        if isinstance(tcs, list):
            for tc in tcs:
                if isinstance(tc, dict) and tc.get("name") == "ask_question":
                    later_planner = any(
                        s.get("type") == "PLANNER_RESPONSE" for s in after_steps[i + 1 :]
                    )
                    if not later_planner:
                        raw_args = tc.get("args") or {}
                        args = (
                            {k: _decode_arg(v) for k, v in raw_args.items()}
                            if isinstance(raw_args, dict)
                            else {}
                        )
                        qs = args.get("questions")
                        if isinstance(qs, list) and qs and isinstance(qs[0], dict):
                            q0 = qs[0]
                            q_str = str(q0.get("question") or "").strip()
                            raw_opts = q0.get("options") or []
                            opts = [
                                str(o).strip()
                                for o in raw_opts
                                if isinstance(o, str) and str(o).strip()
                            ][:5]
                            if q_str:
                                return q_str[:240], opts, "tool"

    # 2. Check if the final step is a completed assistant turn ending with a question
    last_planner: dict[str, Any] | None = None
    for st in reversed(after_steps):
        if st.get("type") == "PLANNER_RESPONSE":
            last_planner = st
            break

    if last_planner is not None and not last_planner.get("tool_calls"):
        raw_reply = str(last_planner.get("content") or "").strip()
        if raw_reply:
            q_txt, q_opts = _extract_question_from_reply(raw_reply)
            if q_txt:
                return q_txt, q_opts, "chat"

    # 3. Check if final PLANNER_RESPONSE has tool_calls with missing GENERIC result (pending approval/input)
    if after_steps:
        tail_idx = len(after_steps) - 1
        while tail_idx >= 0 and after_steps[tail_idx].get("type") != "PLANNER_RESPONSE":
            tail_idx -= 1
        if tail_idx >= 0:
            pr = after_steps[tail_idx]
            tcs = pr.get("tool_calls")
            if isinstance(tcs, list) and tcs:
                done_results = sum(
                    1 for s in after_steps[tail_idx + 1 :] if s.get("type") == "GENERIC"
                )
                pr_ts = parse_iso_ts(str(pr.get("created_at") or ""))
                # If waiting > 4s for a tool result (and not just update_steps)
                pending_tcs = [
                    tc for tc in tcs
                    if isinstance(tc, dict) and tc.get("name") not in ("update_steps", "todo_write")
                ]
                if pending_tcs and done_results < len(tcs) and (pr_ts <= 0 or (time.time() - pr_ts) > 8.0):
                    tc0 = pending_tcs[-1]
                    tr_preview, _ = _format_tool_trace(tc0, None)
                    return f"Waiting on tool/approval: {tr_preview.call}", [], "approval"

    return "", [], ""


def _parse_json_lines(chunk: bytes, skip_first_partial: bool = False) -> list[dict[str, Any]]:
    text = chunk.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if skip_first_partial and lines:
        lines = lines[1:]
    parsed: list[dict[str, Any]] = []
    for ln in lines:
        s = ln.strip()
        if not s or not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                parsed.append(obj)
        except ValueError:
            continue
    return parsed


def _distill_thinking_telemetry(
    tail_steps: list[dict[str, Any]],
) -> tuple[str, str, bool, float]:
    """Return (thinking_headline, thinking_snippet, turn_in_flight, last_user_ts)."""
    if not tail_steps:
        return "", "", False, 0.0

    last_user_idx = -1
    last_user_ts = 0.0
    for i, st in enumerate(tail_steps):
        if st.get("type") == "USER_INPUT":
            raw_c = str(st.get("content") or "")
            if "not actually sent by the user" not in raw_c:
                last_user_idx = i
                ts = parse_iso_ts(str(st.get("created_at") or ""))
                if ts > 0:
                    last_user_ts = ts

    after = tail_steps[last_user_idx + 1 :] if last_user_idx >= 0 else tail_steps
    latest_thought = ""
    for st in reversed(tail_steps):
        if st.get("type") == "PLANNER_RESPONSE" and st.get("thinking"):
            raw_th = str(st.get("thinking") or "").strip()
            cleaned_th = clean_assistant_text(raw_th)
            if cleaned_th:
                latest_thought = cleaned_th[:220]
                break

    # Check if the current turn is actively mid-flight (no final text-only PLANNER_RESPONSE yet)
    turn_in_flight = False
    active_headline = ""
    if last_user_idx >= 0 and not after:
        turn_in_flight = True
        active_headline = "Thinking…"
    elif after:
        final_step = after[-1]
        fstype = final_step.get("type")
        if fstype == "GENERIC":
            # A tool just completed or is running; model is about to think / respond next
            turn_in_flight = True
        elif fstype == "PLANNER_RESPONSE":
            if final_step.get("tool_calls") or not str(final_step.get("content") or "").strip():
                turn_in_flight = True

        # Build punchy @programmergrind verb headline from latest tool_calls or latest thought sentence
        for st in reversed(after):
            if st.get("type") == "PLANNER_RESPONSE":
                tcs = st.get("tool_calls")
                if isinstance(tcs, list) and tcs:
                    tc = tcs[-1] if isinstance(tcs[-1], dict) else {}
                    tname = str(tc.get("name") or "")
                    raw_args = tc.get("args") or {}
                    args = (
                        {k: _decode_arg(v) for k, v in raw_args.items()}
                        if isinstance(raw_args, dict)
                        else {}
                    )
                    if tname == "run_command":
                        summ = str(args.get("toolSummary") or "").strip()
                        if summ:
                            active_headline = summ.rstrip(".") + "…"
                        else:
                            cmd = str(args.get("CommandLine") or "").strip()[:30]
                            active_headline = f"Running {cmd}…" if cmd else "Executing command…"
                    elif tname in ("edit_file", "replace_file_content", "multi_replace_file_content"):
                        base = os.path.basename(str(args.get("Path") or args.get("TargetFile") or "file"))
                        active_headline = f"Updating {base}…"
                    elif tname == "write_file":
                        base = os.path.basename(str(args.get("Path") or "file"))
                        active_headline = f"Writing {base}…"
                    elif tname in ("read_file", "view_file"):
                        base = os.path.basename(str(args.get("Path") or "file"))
                        active_headline = f"Reading {base}…"
                    elif tname == "invoke_subagent":
                        role = str(args.get("Role") or "subagent")
                        active_headline = f"Orchestrating {role}…"
                    elif tname == "search_web":
                        q = str(args.get("query") or "")[:28]
                        active_headline = f"Searching {q}…" if q else "Searching web…"
                    if active_headline:
                        break

    if not active_headline and latest_thought:
        # Take the last crisp sentence from latest_thought
        sents = [sn.strip() for sn in re.split(r"(?<=[.!?])\s+", latest_thought) if sn.strip()]
        pick = sents[-1] if sents else latest_thought
        active_headline = pick.rstrip(".!?")[:64] + "…"

    return active_headline or "Thinking…", latest_thought, turn_in_flight, last_user_ts


def parse_transcript_fast(transcript_path: Path) -> dict[str, Any]:
    """Read head (8KB) + tail (48KB) of transcript.jsonl in < 0.4ms."""
    result: dict[str, Any] = {
        "first_user": "",
        "last_user": "",
        "last_assistant": "",
        "model": "",
        "tokens": 0,
        "first_ts": 0.0,
        "last_ts": 0.0,
        "traces": [],
        "inferred_ws": "",
        "pending_question": "",
        "question_options": [],
        "question_kind": "",
        "thinking_headline": "",
        "thinking_snippet": "",
        "turn_in_flight": False,
        "last_user_ts": 0.0,
    }
    try:
        sz = transcript_path.stat().st_size
    except OSError:
        return result
    if sz <= 0:
        return result

    try:
        with transcript_path.open("rb") as fp:
            if sz <= HEAD_READ_BYTES + TAIL_READ_BYTES:
                all_steps = _parse_json_lines(fp.read(), skip_first_partial=False)
                head_steps = all_steps
                tail_steps = all_steps
            else:
                head_steps = _parse_json_lines(fp.read(HEAD_READ_BYTES), skip_first_partial=False)
                fp.seek(max(0, sz - TAIL_READ_BYTES))
                tail_steps = _parse_json_lines(fp.read(TAIL_READ_BYTES), skip_first_partial=True)
    except OSError:
        return result

    for st in head_steps:
        if result["first_ts"] <= 0:
            ts = parse_iso_ts(str(st.get("created_at") or ""))
            if ts > 0:
                result["first_ts"] = ts
        if st.get("type") == "USER_INPUT":
            cleaned = clean_user_text(str(st.get("content") or ""))
            if cleaned and not cleaned.startswith("/"):
                result["first_user"] = cleaned[:240]
                break

    traces: list[ToolTrace] = []
    ws_counts: dict[str, int] = {}
    prev_meaningful_user = result["first_user"]
    cur_turn_assistant = ""
    prev_turn_assistant = ""
    _CONT_WORDS = {"continue", "yes", "y", "ok", "okay", "go ahead", "proceed", "sure", "yep"}

    for idx, st in enumerate(tail_steps):
        ts = parse_iso_ts(str(st.get("created_at") or ""))
        if ts > 0:
            if result["first_ts"] <= 0:
                result["first_ts"] = ts
            if ts >= result["last_ts"]:
                result["last_ts"] = ts

        stype = st.get("type")
        if stype == "USER_INPUT":
            raw_u = str(st.get("content") or "")
            if "not actually sent by the user" in raw_u:
                continue
            cleaned = clean_user_text(raw_u)
            if cleaned and not cleaned.startswith("/"):
                if cur_turn_assistant:
                    prev_turn_assistant = cur_turn_assistant
                cur_turn_assistant = ""
                if cleaned.lower().strip(".! ") in _CONT_WORDS and prev_meaningful_user:
                    result["last_user"] = f"{cleaned} · ({prev_meaningful_user})"[:240]
                else:
                    result["last_user"] = cleaned[:240]
                    prev_meaningful_user = cleaned[:180]
        elif stype == "PLANNER_RESPONSE":
            model = str(st.get("model") or "")
            if model:
                result["model"] = model
            tok = (
                int(st.get("input_tokens") or 0)
                + int(st.get("cache_read_tokens") or 0)
                + int(st.get("output_tokens") or 0)
            )
            if tok > 0:
                result["tokens"] = tok

            content = str(st.get("content") or "").strip()
            if content:
                cleaned_ans = clean_assistant_text(content)
                if cleaned_ans:
                    cur_turn_assistant = cleaned_ans[:240]

            tcs = st.get("tool_calls")
            if isinstance(tcs, list) and tcs:
                # Pair tool_calls[k] with immediately following GENERIC steps
                generic_cursor = idx + 1
                for tc in tcs:
                    if not isinstance(tc, dict):
                        continue
                    tc_name = str(tc.get("name") or "")
                    res_step: dict[str, Any] | None = None
                    if generic_cursor < len(tail_steps) and tail_steps[generic_cursor].get("type") == "GENERIC":
                        res_step = tail_steps[generic_cursor]
                        generic_cursor += 1
                    if tc_name in ("update_steps", "todo_write"):
                        continue
                    trace, ws = _format_tool_trace(tc, res_step)
                    traces.append(trace)
                    if ws:
                        ws_counts[ws] = ws_counts.get(ws, 0) + 1

    if ws_counts:
        best_ws, best_cnt = max(ws_counts.items(), key=lambda kv: kv[1])
        if best_cnt >= 3:
            result["inferred_ws"] = best_ws

    q_txt, q_opts, q_kind = _detect_pending_question(tail_steps)
    th_head, th_snip, in_flight, last_u_ts = _distill_thinking_telemetry(tail_steps)

    # Never pair a stale reply from an older turn with a brand-new in-flight user prompt!
    if cur_turn_assistant:
        result["last_assistant"] = cur_turn_assistant
    elif in_flight:
        result["last_assistant"] = th_snip[:200] if th_snip else (th_head or "Working on current request…")
    elif prev_turn_assistant:
        result["last_assistant"] = prev_turn_assistant
    else:
        for st in reversed(tail_steps):
            if st.get("type") == "PLANNER_RESPONSE" and st.get("thinking"):
                thought = clean_assistant_text(str(st.get("thinking") or ""))
                if thought:
                    result["last_assistant"] = thought[:200]
                    break
    result["pending_question"] = q_txt
    result["question_options"] = q_opts
    result["question_kind"] = q_kind
    result["thinking_headline"] = th_head
    result["thinking_snippet"] = th_snip
    result["turn_in_flight"] = in_flight
    result["last_user_ts"] = last_u_ts
    result["traces"] = [asdict(t) for t in traces[-4:]]
    return result


def _distill_smart_title(
    first_prompt: str, last_prompt: str, brain_dir: Path, repo_tag: str
) -> str:
    # 1. Check brain/<cid>/*.md artifacts for clean descriptive plan/report titles
    try:
        if brain_dir.is_dir():
            md_candidates: list[tuple[float, str]] = []
            for entry in os.scandir(brain_dir):
                if entry.name.endswith(".md") and not entry.name.startswith("."):
                    stem = entry.name[:-3]
                    if stem.lower() not in ("todo", "notes", "readme", "scratch", "plan", "task"):
                        words = [w.capitalize() for w in re.split(r"[_\-\s]+", stem) if w and not w.isdigit()]
                        if 2 <= len(words) <= 7:
                            md_candidates.append((entry.stat().st_mtime, " ".join(words)))
            if md_candidates:
                md_candidates.sort(reverse=True)
                return md_candidates[0][1][:48]
    except OSError:
        pass

    # 2. Distill from first_prompt or last_prompt
    seed = first_prompt or last_prompt
    if seed:
        s = re.sub(
            r"^(hey|hi|hello|please|can you|could you|get me(?: the)?|make(?: the)?|i want to|i would like to|in this one i would like to(?: go)?|let'?s|okay so(?: for)?|this is the main instance now,?\s*)\s*",
            "",
            seed.strip(),
            flags=re.IGNORECASE,
        )
        if s.startswith(("http://", "https://")):
            parsed = urlparse(s.split()[0])
            host = parsed.netloc.replace("www.", "")
            slug = parsed.path.strip("/").split("/")[-1][:24]
            return f"{host} · {slug}" if slug else host
        clause = re.split(r"[.!?\n;:]", s)[0].strip(" ,-")
        words = clause.split()
        if words:
            short = " ".join(words[:7]).strip(" ,-")
            if len(short) > 46:
                short = short[:45].rstrip(" ,-") + "…"
            return short[0].upper() + short[1:]

    return f"{repo_tag} session" if repo_tag else "Interactive Session"


def _read_annotation_title(cid: str) -> str:
    p = ANNOTATIONS_DIR / f"{cid}.pbtxt"
    if not p.exists():
        return ""
    try:
        txt = p.read_text(encoding="utf-8", errors="ignore")
        m = _PBTXT_TITLE_RE.search(txt)
        if m:
            return m.group(1).replace('\\"', '"').strip()
    except OSError:
        pass
    return ""


def _load_cache() -> dict[str, Any]:
    if not AGS_CACHE_PATH.exists():
        return {"version": 9, "history": {}, "transcripts": {}, "claude": {}}
    try:
        data = json.loads(AGS_CACHE_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("version") == 9:
            data.setdefault("claude", {})
            return data
    except (OSError, ValueError):
        pass
    return {"version": 9, "history": {}, "transcripts": {}, "claude": {}}


def _save_cache(cache: dict[str, Any]) -> None:
    try:
        # Trim transcript cache to at most 250 entries so it stays tiny (< 250KB)
        tmap = cache.get("transcripts", {})
        if isinstance(tmap, dict) and len(tmap) > 250:
            keep = dict(list(tmap.items())[-200:])
            cache["transcripts"] = keep
        tmp = AGS_CACHE_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cache, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, AGS_CACHE_PATH)
    except OSError:
        pass


def _load_history_index(cache: dict[str, Any]) -> dict[str, dict[str, Any]]:
    if not HISTORY_PATH.exists():
        return {}
    try:
        st = HISTORY_PATH.stat()
    except OSError:
        return {}

    hist_cache = cache.get("history", {})
    if (
        isinstance(hist_cache, dict)
        and hist_cache.get("mtime_ns") == st.st_mtime_ns
        and hist_cache.get("size") == st.st_size
        and isinstance(hist_cache.get("by_cid"), dict)
    ):
        return hist_cache["by_cid"]

    by_cid: dict[str, dict[str, Any]] = {}
    try:
        with HISTORY_PATH.open("r", encoding="utf-8", errors="replace") as fp:
            for line in fp:
                if '"conversationId"' not in line:
                    continue
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                cid = d.get("conversationId")
                if not cid:
                    continue
                disp = str(d.get("display") or "").strip()
                ws = str(d.get("workspace") or "").strip()
                ts_ms = int(d.get("timestamp") or 0)
                rec = by_cid.get(cid)
                if rec is None:
                    rec = {
                        "first_prompt": "",
                        "last_prompt": "",
                        "workspace": "",
                        "first_ts": ts_ms / 1000.0 if ts_ms else 0.0,
                        "last_ts": ts_ms / 1000.0 if ts_ms else 0.0,
                    }
                    by_cid[cid] = rec
                if disp and not disp.startswith("/"):
                    cleaned = clean_user_text(disp)[:220]
                    if not rec["first_prompt"]:
                        rec["first_prompt"] = cleaned
                    rec["last_prompt"] = cleaned
                if ws and not ws.startswith(("/tmp/", "/private/tmp/")):
                    # Prefer deeper/more specific existing project directory over parent ~/developer
                    old_ws = rec["workspace"]
                    if not old_ws or len(ws) >= len(old_ws):
                        if os.path.isdir(ws):
                            rec["workspace"] = ws
                if ts_ms:
                    t_sec = ts_ms / 1000.0
                    if rec["first_ts"] <= 0 or t_sec < rec["first_ts"]:
                        rec["first_ts"] = t_sec
                    if t_sec > rec["last_ts"]:
                        rec["last_ts"] = t_sec
    except OSError:
        return {}

    cache["history"] = {
        "mtime_ns": st.st_mtime_ns,
        "size": st.st_size,
        "by_cid": by_cid,
    }
    return by_cid


def _load_reverse_last_convs() -> dict[str, str]:
    rev: dict[str, str] = {}
    if not LAST_CONVS_PATH.exists():
        return rev
    try:
        mapping = json.loads(LAST_CONVS_PATH.read_text(encoding="utf-8"))
        if isinstance(mapping, dict):
            for ws_path, cid in mapping.items():
                if not isinstance(cid, str) or not isinstance(ws_path, str):
                    continue
                if "/.claude/worktrees/" in ws_path or ws_path.startswith(("/tmp/", "/private/tmp/")):
                    continue
                if os.path.isdir(ws_path):
                    prev = rev.get(cid, "")
                    if not prev or len(ws_path) > len(prev):
                        rev[cid] = ws_path
    except (OSError, ValueError):
        pass
    return rev


def _decode_workspace_uris(raw_uris: str) -> str:
    if not raw_uris:
        return ""
    try:
        arr = json.loads(raw_uris)
        if isinstance(arr, list):
            for item in arr:
                if isinstance(item, str):
                    if item.startswith("file://"):
                        path = unquote(urlparse(item).path)
                    else:
                        path = item
                    if path:
                        return path
    except ValueError:
        pass
    return ""


def _is_ephemeral_scratch(
    step_count: int, raw_ws: str, preview: str, cid: str, state: AgsState, live: dict[str, LiveMuxSession]
) -> bool:
    if cid in state.boot_enabled or cid in state.custom_names or cid[:8] in live:
        return False
    if raw_ws.startswith(("/tmp/", "/private/tmp/")):
        return True
    if step_count <= 2 and (
        preview.startswith("Reply with the single word")
        or preview.startswith("You write a short status note about one saved work session")
    ):
        return True
    return False


def _query_Candidate_rows(
    limit: int, include_subagents: bool, must_include_ids: set[str]
) -> list[tuple[str, str, str, int, str, str, str, str, str]]:
    rows: list[tuple[str, str, str, int, str, str, str, str, str]] = []
    seen: set[str] = set()

    if DB_PATH.exists():
        try:
            conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=1.5)
            cur = conn.cursor()
            if include_subagents:
                cur.execute(
                    """
                    SELECT conversation_id, title, preview, step_count, last_modified_time,
                           workspace_uris, parent_conversation_id, agent_name, status
                    FROM conversation_summaries
                    ORDER BY last_modified_time DESC
                    LIMIT ?
                    """,
                    (limit + 30,),
                )
            else:
                cur.execute(
                    """
                    SELECT conversation_id, title, preview, step_count, last_modified_time,
                           workspace_uris, parent_conversation_id, agent_name, status
                    FROM conversation_summaries
                    WHERE parent_conversation_id = ''
                    ORDER BY last_modified_time DESC
                    LIMIT ?
                    """,
                    (limit + 30,),
                )
            for r in cur.fetchall():
                rows.append(r)
                seen.add(r[0])

            missing = [cid for cid in must_include_ids if cid not in seen]
            if missing:
                placeholders = ",".join("?" for _ in missing)
                cur.execute(
                    f"""
                    SELECT conversation_id, title, preview, step_count, last_modified_time,
                           workspace_uris, parent_conversation_id, agent_name, status
                    FROM conversation_summaries
                    WHERE conversation_id IN ({placeholders})
                    """,
                    missing,
                )
                for r in cur.fetchall():
                    rows.append(r)
                    seen.add(r[0])
            conn.close()
            return rows
        except sqlite3.Error:
            pass

    # Fallback to conversation_metadata.json if SQLite is locked/unavailable
    if META_JSON_PATH.exists():
        try:
            convs = json.loads(META_JSON_PATH.read_text(encoding="utf-8")).get("conversations", {})
            items = []
            for cid, entry in convs.items():
                s = entry.get("summary", {})
                parent = str(s.get("ParentConversationID") or "")
                if not include_subagents and parent:
                    continue
                items.append(
                    (
                        cid,
                        str(s.get("Title") or ""),
                        str(s.get("Preview") or ""),
                        int(s.get("NumSteps") or 0),
                        str(s.get("UpdatedAt") or ""),
                        json.dumps(s.get("WorkspaceURIs") or []),
                        parent,
                        str(s.get("AgentName") or ""),
                        str(s.get("Status") or ""),
                    )
                )
            items.sort(key=lambda x: x[4], reverse=True)
            return items[: limit + 20]
        except (OSError, ValueError):
            pass

    return rows


def _format_claude_tool(
    tu: dict[str, Any], result_map: dict[str, tuple[str, bool]]
) -> tuple[ToolTrace, str | None, str]:
    """Convert a Claude `tool_use` block into (ToolTrace, inferred_ws, active_headline)."""
    name = str(tu.get("name") or "Tool")
    tid = str(tu.get("id") or "")
    inp = tu.get("input") if isinstance(tu.get("input"), dict) else {}

    inferred_ws: str | None = None
    for k in ("file_path", "path", "cwd"):
        val = inp.get(k)
        if isinstance(val, str):
            ws = _extract_project_workspace(val)
            if ws:
                inferred_ws = ws
                break

    sub = ""
    sub_kind = "info"
    if tid and tid in result_map:
        res_txt, is_err = result_map[tid]
        first_ln = next((ln.strip() for ln in res_txt.splitlines() if ln.strip()), "")
        first_ln = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", first_ln)[:44]
        if is_err:
            sub = f"✗ {first_ln or 'error'}"
            sub_kind = "err"
        else:
            sub = f"✓ {first_ln}" if first_ln else "✓ done"
            sub_kind = "ok"

    if name == "Bash":
        cmd = re.sub(r"\s+", " ", str(inp.get("command") or inp.get("description") or "")).strip()
        desc = str(inp.get("description") or "").strip()
        headline = (desc.rstrip(".") + "…") if desc else (f"Running {cmd[:28]}…" if cmd else "Executing command…")
        if len(cmd) > 36:
            cmd = cmd[:35] + "…"
        return ToolTrace(call=f"Bash({cmd})", sub=sub, sub_kind=sub_kind), inferred_ws, headline

    if name in ("Edit", "MultiEdit"):
        fp = str(inp.get("file_path") or "file")
        base = os.path.basename(fp.rstrip("/")) or fp
        old_s = str(inp.get("old_string") or "")
        new_s = str(inp.get("new_string") or "")
        if not old_s and isinstance(inp.get("edits"), list) and inp["edits"]:
            e0 = inp["edits"][0] if isinstance(inp["edits"][0], dict) else {}
            old_s = str(e0.get("old_string") or "")
            new_s = str(e0.get("new_string") or "")
        diff_del = ""
        diff_add = ""
        if old_s or new_s:
            ol = [ln.strip() for ln in old_s.splitlines() if ln.strip()]
            nl = [ln.strip() for ln in new_s.splitlines() if ln.strip()]
            rem = [ln for ln in ol if ln not in set(nl)]
            add = [ln for ln in nl if ln not in set(ol)]
            if rem:
                diff_del = f"- {rem[0][:38]}"
            if add:
                diff_add = f"+ {add[0][:38]}"
            sub = f"+{len(nl)} -{len(ol)} lines"
            sub_kind = "ok"
        return (
            ToolTrace(call=f"Update({base})", sub=sub, sub_kind=sub_kind, diff_del=diff_del, diff_add=diff_add),
            inferred_ws,
            f"Updating {base}…",
        )

    if name == "Write":
        fp = str(inp.get("file_path") or "file")
        base = os.path.basename(fp.rstrip("/")) or fp
        cnt = str(inp.get("content") or "")
        n_ln = cnt.count("\n") + (1 if cnt else 0)
        return ToolTrace(call=f"Write({base})", sub=f"Wrote {n_ln} lines" if n_ln else sub, sub_kind="ok"), inferred_ws, f"Writing {base}…"

    if name == "Read":
        fp = str(inp.get("file_path") or "file")
        base = os.path.basename(fp.rstrip("/")) or fp
        return ToolTrace(call=f"Read({base})", sub=sub or "Read file", sub_kind="info"), inferred_ws, f"Reading {base}…"

    if name in ("Grep", "Glob"):
        pat = str(inp.get("pattern") or "")[:30]
        return ToolTrace(call=f"Search({pat})", sub=sub, sub_kind="info"), inferred_ws, f"Searching {pat}…"

    if name in ("Task", "Agent"):
        desc = str(inp.get("description") or inp.get("subagent_type") or "subagent")[:30]
        return ToolTrace(call=f"Agent({desc})", sub=sub, sub_kind="info"), inferred_ws, f"Orchestrating {desc}…"

    return ToolTrace(call=f"{name}()", sub=sub, sub_kind=sub_kind), inferred_ws, f"Running {name}…"


def _parse_claude_jsonl_fast(jsonl_path: Path) -> dict[str, Any]:
    """Read head (12KB) + tail (64KB) of a Claude Code `.jsonl` session file in < 0.5ms."""
    res: dict[str, Any] = {
        "session_id": jsonl_path.stem,
        "custom_title": "",
        "ai_title": "",
        "cwd": "",
        "first_user": "",
        "last_user": "",
        "last_assistant": "",
        "model": "",
        "tokens": 0,
        "step_count": 0,
        "first_ts": 0.0,
        "last_ts": 0.0,
        "last_user_ts": 0.0,
        "traces": [],
        "pending_question": "",
        "question_options": [],
        "question_kind": "",
        "thinking_headline": "",
        "thinking_snippet": "",
        "turn_in_flight": False,
    }
    try:
        st = jsonl_path.stat()
    except OSError:
        return res
    if st.st_size <= 0:
        return res

    head_b = 12288
    tail_b = 196608
    try:
        with jsonl_path.open("rb") as fp:
            if st.st_size <= head_b + tail_b:
                all_rows = _parse_json_lines(fp.read(), skip_first_partial=False)
                head_rows = all_rows
                tail_rows = all_rows
            else:
                head_rows = _parse_json_lines(fp.read(head_b), skip_first_partial=False)
                fp.seek(max(0, st.st_size - tail_b))
                tail_rows = _parse_json_lines(fp.read(tail_b), skip_first_partial=True)
    except OSError:
        return res

    for row in head_rows:
        sid = row.get("sessionId")
        if isinstance(sid, str) and sid:
            res["session_id"] = sid
        if row.get("type") in ("custom-title", "agent-name"):
            ct = str(row.get("customTitle") or row.get("agentName") or "").strip()
            if ct:
                res["custom_title"] = ct
        elif row.get("type") == "ai-title":
            t = str(row.get("aiTitle") or "").strip()
            if t:
                res["ai_title"] = t
        cwd = str(row.get("cwd") or "").strip()
        if cwd and not res["cwd"] and os.path.isdir(cwd):
            res["cwd"] = cwd
        ts = parse_iso_ts(str(row.get("timestamp") or ""))
        if ts > 0 and res["first_ts"] <= 0:
            res["first_ts"] = ts
        if row.get("type") == "user" and not row.get("isMeta") and not res["first_user"]:
            mc = (row.get("message") or {}).get("content")
            if isinstance(mc, str) and mc.strip() and not mc.strip().startswith("<"):
                res["first_user"] = clean_user_text(mc)[:240]
            elif isinstance(mc, list):
                txts = [str(b.get("text") or "") for b in mc if isinstance(b, dict) and b.get("type") == "text"]
                joined = clean_user_text(" ".join(txts))
                if joined and not joined.startswith("<"):
                    res["first_user"] = joined[:240]

    # Collect tool_result map from tail_rows first
    result_map: dict[str, tuple[str, bool]] = {}
    last_prompt_fallback = ""
    for row in tail_rows:
        rt_hdr = row.get("type")
        if rt_hdr in ("custom-title", "agent-name"):
            ct = str(row.get("customTitle") or row.get("agentName") or "").strip()
            if ct:
                res["custom_title"] = ct
        elif rt_hdr == "ai-title":
            t = str(row.get("aiTitle") or "").strip()
            if t:
                res["ai_title"] = t
        elif rt_hdr == "last-prompt":
            lp = clean_user_text(str(row.get("lastPrompt") or ""))
            if lp:
                last_prompt_fallback = lp[:240]
        if rt_hdr == "user":
            mc = (row.get("message") or {}).get("content")
            if isinstance(mc, list):
                for b in mc:
                    if isinstance(b, dict) and b.get("type") == "tool_result":
                        tid = str(b.get("tool_use_id") or "")
                        rc = b.get("content")
                        if isinstance(rc, list):
                            rc_str = " ".join(str(x.get("text") or "") for x in rc if isinstance(x, dict))
                        else:
                            rc_str = str(rc or "")
                        if tid:
                            result_map[tid] = (rc_str, bool(b.get("is_error")))

    traces: list[ToolTrace] = []
    ws_counts: dict[str, int] = {}
    last_raw_reply = ""
    last_event_was_tool_or_user = False
    latest_headline = ""

    for row in tail_rows:
        rtype = row.get("type")
        ts = parse_iso_ts(str(row.get("timestamp") or ""))
        if ts > 0 and rtype in ("user", "assistant"):
            if res["first_ts"] <= 0:
                res["first_ts"] = ts
            if ts >= res["last_ts"]:
                res["last_ts"] = ts
        cwd = str(row.get("cwd") or "").strip()
        if cwd and os.path.isdir(cwd):
            res["cwd"] = cwd
        if rtype == "user" and not row.get("isMeta"):
            mc = (row.get("message") or {}).get("content")
            u_txt = ""
            if isinstance(mc, str):
                u_txt = clean_user_text(mc)
            elif isinstance(mc, list):
                has_tr = any(isinstance(b, dict) and b.get("type") == "tool_result" for b in mc)
                txts = [str(b.get("text") or "") for b in mc if isinstance(b, dict) and b.get("type") == "text"]
                if txts and not has_tr:
                    u_txt = clean_user_text(" ".join(txts))
                elif has_tr:
                    last_event_was_tool_or_user = True
            if u_txt and not u_txt.startswith(("<local-command", "<command-name", "<task-notification")):
                res["last_user"] = u_txt[:240]
                res["last_assistant"] = ""
                res["step_count"] += 1
                if ts > 0:
                    res["last_user_ts"] = ts
                last_event_was_tool_or_user = True
                last_raw_reply = ""

        elif rtype == "assistant":
            res["step_count"] += 1
            msg = row.get("message") if isinstance(row.get("message"), dict) else {}
            mdl = str(msg.get("model") or row.get("requestedModel") or "")
            if mdl:
                res["model"] = mdl
            usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
            tok = (
                int(usage.get("input_tokens") or 0)
                + int(usage.get("cache_read_input_tokens") or 0)
                + int(usage.get("cache_creation_input_tokens") or 0)
                + int(usage.get("output_tokens") or 0)
            )
            if tok > 0:
                res["tokens"] = tok

            blocks = msg.get("content") if isinstance(msg.get("content"), list) else []
            for b in blocks:
                if not isinstance(b, dict):
                    continue
                btype = b.get("type")
                if btype == "thinking":
                    th = clean_assistant_text(str(b.get("thinking") or ""))
                    if th:
                        res["thinking_snippet"] = th[:220]
                        last_event_was_tool_or_user = True
                elif btype == "tool_use":
                    tr, inf_ws, hl = _format_claude_tool(b, result_map)
                    traces.append(tr)
                    latest_headline = hl
                    last_event_was_tool_or_user = True
                    if inf_ws:
                        ws_counts[inf_ws] = ws_counts.get(inf_ws, 0) + 1
                    if b.get("name") == "AskUserQuestion":
                        inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                        qs = inp.get("questions")
                        if isinstance(qs, list) and qs and isinstance(qs[0], dict):
                            res["pending_question"] = str(qs[0].get("question") or "")[:240]
                            opts = qs[0].get("options") or []
                            res["question_options"] = [
                                str(o.get("label") if isinstance(o, dict) else o).strip()
                                for o in opts
                                if o
                            ][:5]
                            res["question_kind"] = "tool"
                elif btype == "text":
                    raw_t = str(b.get("text") or "").strip()
                    if raw_t:
                        last_raw_reply = raw_t
                        cleaned_t = clean_assistant_text(raw_t)
                        if cleaned_t:
                            res["last_assistant"] = cleaned_t[:240]
                        last_event_was_tool_or_user = False
                        res["pending_question"] = ""
                        res["question_options"] = []
                        res["question_kind"] = ""

    if ws_counts and (not res["cwd"] or res["cwd"].rstrip("/").lower() == DEFAULT_WORKSPACE.lower()):
        best_ws, best_cnt = max(ws_counts.items(), key=lambda kv: kv[1])
        if best_cnt >= 2:
            res["cwd"] = best_ws

    if not res["pending_question"] and last_raw_reply and not last_event_was_tool_or_user:
        qt, qo = _extract_question_from_reply(last_raw_reply)
        if qt:
            res["pending_question"] = qt
            res["question_options"] = qo
            res["question_kind"] = "chat"

    if not latest_headline and res["thinking_snippet"]:
        sents = [sn.strip() for sn in re.split(r"(?<=[.!?])\s+", res["thinking_snippet"]) if sn.strip()]
        latest_headline = (sents[-1] if sents else res["thinking_snippet"]).rstrip(".!?")[:60] + "…"

    if not res["last_user"] and last_prompt_fallback:
        res["last_user"] = last_prompt_fallback
    if not res["last_assistant"] and res["thinking_snippet"]:
        res["last_assistant"] = res["thinking_snippet"][:200]
    res["thinking_headline"] = latest_headline or "Thinking…"
    res["turn_in_flight"] = last_event_was_tool_or_user
    res["traces"] = [asdict(t) for t in traces[-4:]]
    if res["last_ts"] <= 0:
        res["last_ts"] = st.st_mtime
    return res


_SUBAGENT_UUID_RE = re.compile(
    rb'\\?"conversationId\\?"\s*:\s*\\?"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\\?"'
)
_SUBAGENT_SENDER_RE = re.compile(
    rb'sender=([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})'
)


def _check_agy_active_subagents(
    parent_cid: str,
    parent_tp: Path,
    cache: dict[str, Any],
    now_ts: float,
) -> tuple[int, str, float, bool]:
    """Return `(active_subagent_count, latest_subagent_headline, max_subagent_mtime, cache_dirty)`.

    Scans `parent_tp` (mtime+size cached) for spawned subagent conversation IDs and inspects each
    child's brain transcript & presence lock so parent cards stay `BUSY` while subagents work.
    """
    dirty = False
    try:
        pst = parent_tp.stat()
    except OSError:
        return 0, "", 0.0, False
    if pst.st_size <= 0:
        return 0, "", 0.0, False

    sub_idx_cache: dict[str, Any] = cache.setdefault("subagent_links", {})
    cached_link = sub_idx_cache.get(parent_cid)
    if (
        isinstance(cached_link, dict)
        and cached_link.get("mtime_ns") == pst.st_mtime_ns
        and cached_link.get("size") == pst.st_size
    ):
        child_ids: list[str] = list(cached_link.get("children") or [])
        reported_ids: set[str] = set(cached_link.get("reported") or [])
    else:
        child_ids = []
        reported_ids = set()
        try:
            raw_b = parent_tp.read_bytes()
            if b"invoke_subagent" in raw_b or b"conversationId" in raw_b:
                seen_c: set[str] = set()
                for m_sub in _SUBAGENT_UUID_RE.finditer(raw_b):
                    scid = m_sub.group(1).decode("ascii", errors="ignore")
                    if scid and scid != parent_cid and scid not in seen_c:
                        seen_c.add(scid)
                        child_ids.append(scid)
                # Track subagents whose completion message arrived near the tail after their last write
                tail_b = raw_b[-65536:] if len(raw_b) > 65536 else raw_b
                for m_snd in _SUBAGENT_SENDER_RE.finditer(tail_b):
                    reported_ids.add(m_snd.group(1).decode("ascii", errors="ignore"))
        except OSError:
            child_ids = []
        sub_idx_cache[parent_cid] = {
            "mtime_ns": pst.st_mtime_ns,
            "size": pst.st_size,
            "children": child_ids[-16:],
            "reported": sorted(reported_ids),
        }
        dirty = True

    if not child_ids:
        return 0, "", 0.0, dirty

    t_cache: dict[str, Any] = cache.setdefault("transcripts", {})
    pres_dir = AGY_DIR / "presence"
    active_cnt = 0
    best_hl = ""
    best_mt = 0.0
    for scid in child_ids[-12:]:
        ctp = BRAIN_DIR / scid / ".system_generated" / "logs" / "transcript.jsonl"
        try:
            cst = ctp.stat()
        except OSError:
            continue
        c_mt = cst.st_mtime
        has_lock = (pres_dir / f"{scid}.lock").exists()
        age_sec = now_ts - c_mt
        if age_sec > (240.0 if has_lock else 90.0):
            continue
        # If parent transcript already received a message from `scid` AFTER `ctp` stopped changing, it's done
        if scid in reported_ids and pst.st_mtime >= c_mt - 0.2 and not has_lock:
            continue
        c_cached = t_cache.get(scid)
        if (
            isinstance(c_cached, dict)
            and c_cached.get("mtime_ns") == cst.st_mtime_ns
            and c_cached.get("size") == cst.st_size
            and isinstance(c_cached.get("data"), dict)
        ):
            c_info = c_cached["data"]
        else:
            c_info = parse_transcript_fast(ctp)
            t_cache[scid] = {
                "mtime_ns": cst.st_mtime_ns,
                "size": cst.st_size,
                "data": c_info,
            }
            dirty = True
        if bool(c_info.get("turn_in_flight")) or (has_lock and age_sec < 45.0):
            active_cnt += 1
            if c_mt >= best_mt:
                best_mt = c_mt
                best_hl = str(c_info.get("thinking_headline") or "Subagent working…")
    return active_cnt, best_hl, best_mt, dirty


def _check_claude_active_subagents(
    parent_jpath: Path,
    cid: str,
    now_ts: float,
) -> tuple[int, str, float]:
    """Inspect `~/.claude/projects/<proj>/<cid>/subagents/agent-*.jsonl` for active Task subagents."""
    sub_dir = parent_jpath.parent / cid / "subagents"
    if not sub_dir.is_dir():
        return 0, "", 0.0
    active_cnt = 0
    best_hl = ""
    best_mt = 0.0
    try:
        for entry in os.scandir(sub_dir):
            if not entry.name.endswith(".jsonl"):
                continue
            try:
                est = entry.stat()
            except OSError:
                continue
            if (now_ts - est.st_mtime) > 55.0 or est.st_size <= 80:
                continue
            s_info = _parse_claude_jsonl_fast(Path(entry.path))
            if bool(s_info.get("turn_in_flight")) or (now_ts - est.st_mtime) < 12.0:
                active_cnt += 1
                if est.st_mtime >= best_mt:
                    best_mt = est.st_mtime
                    best_hl = str(s_info.get("thinking_headline") or "Subagent working…")
    except OSError:
        return 0, "", 0.0
    return active_cnt, best_hl, best_mt


def _load_claude_sessions(
    limit: int,
    st: AgsState,
    live: dict[str, LiveMuxSession],
    cache: dict[str, Any],
) -> tuple[list[SessionRecord], bool]:
    """Scan top recent `~/.claude/projects/*/*.jsonl` files with mtime caching."""
    if not CLAUDE_PROJECTS_DIR.is_dir():
        return [], False

    candidates: list[tuple[float, Path]] = []
    try:
        for proj_entry in os.scandir(CLAUDE_PROJECTS_DIR):
            if not proj_entry.is_dir():
                continue
            try:
                for f_entry in os.scandir(proj_entry.path):
                    if not f_entry.name.endswith(".jsonl") or f_entry.name.startswith("."):
                        continue
                    try:
                        fst = f_entry.stat()
                        if fst.st_size > 300:
                            candidates.append((fst.st_mtime, Path(f_entry.path)))
                    except OSError:
                        continue
            except OSError:
                continue
    except OSError:
        return [], False

    candidates.sort(key=lambda x: x[0], reverse=True)
    c_cache: dict[str, Any] = cache.setdefault("claude", {})
    dirty = False
    records: list[SessionRecord] = []
    home = os.path.expanduser("~").rstrip("/")

    # Ensure every live open Claude session (`~/.claude/sessions/*.json`) is included even if older!
    live_claude_ids = {v.full_id for v in live.values() if v.backend == "claude" and v.full_id}
    selected_paths: list[tuple[float, Path]] = []
    for mtime, jpath in candidates:
        if len(selected_paths) < max(36, limit // 2) or jpath.stem in live_claude_ids:
            selected_paths.append((mtime, jpath))

    for mtime, jpath in selected_paths:
        try:
            fst = jpath.stat()
        except OSError:
            continue
        key = str(jpath)
        cached = c_cache.get(key)
        if (
            isinstance(cached, dict)
            and cached.get("mtime_ns") == fst.st_mtime_ns
            and cached.get("size") == fst.st_size
            and isinstance(cached.get("data"), dict)
        ):
            c_info = cached["data"]
        else:
            c_info = _parse_claude_jsonl_fast(jpath)
            c_cache[key] = {
                "mtime_ns": fst.st_mtime_ns,
                "size": fst.st_size,
                "data": c_info,
            }
            dirty = True

        cid = str(c_info.get("session_id") or jpath.stem)
        first_u = str(c_info.get("first_user") or "")
        last_u = str(c_info.get("last_user") or first_u)
        last_a = str(c_info.get("last_assistant") or "")
        if not first_u and not last_u and not last_a and cid[:8] not in live:
            continue

        ws = st.workspaces.get(cid) or str(c_info.get("cwd") or "") or DEFAULT_WORKSPACE
        if not os.path.isdir(ws):
            ws = DEFAULT_WORKSPACE
        repo_tag = "~" if ws.rstrip("/") == home else (os.path.basename(ws.rstrip("/")) or "Developer")

        mux_live = live.get(cid[:8])
        is_live = mux_live is not None
        live_cname = mux_live.session_name if mux_live else ""

        title = (
            st.custom_names.get(cid, "").strip()
            or str(c_info.get("custom_title") or "").strip()
            or live_cname
            or str(c_info.get("ai_title") or "").strip()
            or _distill_smart_title(first_u, last_u, Path("/nonexistent"), repo_tag)
        )
        summary = last_a if (last_a and last_a.lower() != title.lower()) else (last_u or first_u or f"Claude session in {repo_tag}")

        parsed_last_ts = float(c_info.get("last_ts") or 0.0)
        lmt_ts = parsed_last_ts if parsed_last_ts > 0 else mtime
        first_ts = float(c_info.get("first_ts") or lmt_ts)
        if first_ts <= 0 or first_ts > lmt_ts:
            first_ts = lmt_ts
        dur = max(0.0, lmt_ts - first_ts)

        traces = [
            ToolTrace(
                call=tr.get("call", ""),
                sub=tr.get("sub", ""),
                sub_kind=tr.get("sub_kind", "info"),
                diff_del=tr.get("diff_del", ""),
                diff_add=tr.get("diff_add", ""),
            )
            for tr in c_info.get("traces", [])
            if isinstance(tr, dict) and tr.get("call")
        ]

        is_disabled = cid in st.disabled
        is_boot = (cid in st.boot_enabled) and not is_disabled

        now_ts = time.time()
        sub_cnt_c, sub_hl_c, sub_mt_c = _check_claude_active_subagents(jpath, cid, now_ts)
        if sub_mt_c > lmt_ts:
            lmt_ts = sub_mt_c
        is_thinking = bool(
            (is_live and c_info.get("turn_in_flight") and (now_ts - fst.st_mtime) < 35.0)
            or (is_live and sub_cnt_c > 0)
        )
        lu_ts = float(c_info.get("last_user_ts") or 0.0)
        engaged_ts = max(float(st.engaged_ts.get(cid, 0.0)), lu_ts if lu_ts > 0 else lmt_ts)
        turn_el = max(0.0, (now_ts if is_thinking else lmt_ts) - lu_ts) if lu_ts > 0 else dur
        c_headline = str(c_info.get("thinking_headline") or "")
        if sub_cnt_c > 0:
            sub_tag = f"[{sub_cnt_c} subagent{'s' if sub_cnt_c > 1 else ''}]"
            c_headline = f"{sub_tag} {sub_hl_c or c_headline or 'Working…'}".strip()

        records.append(
            SessionRecord(
                conversation_id=cid,
                title=title,
                summary=summary,
                workspace=ws,
                repo_tag=repo_tag,
                model_tag=shorten_model(str(c_info.get("model") or "opus")),
                step_count=max(1, int(c_info.get("step_count") or 1)),
                tokens=int(c_info.get("tokens") or 0),
                last_modified_ts=lmt_ts,
                first_created_ts=first_ts,
                duration_sec=dur,
                agy_status="RUNNING" if is_thinking else "IDLE",
                parent_id="",
                last_user=last_u or "—",
                last_assistant=last_a or ("Running tool actions…" if traces else "—"),
                tool_traces=traces,
                disabled=is_disabled,
                boot_enabled=is_boot,
                is_live=is_live,
                mux_backend=mux_live.backend if mux_live else "",
                mux_name=mux_live.mux_name if mux_live else f"claude-{cid[:8]}",
                mux_tty=mux_live.tty if mux_live else "",
                mux_attached=mux_live.attached if mux_live else False,
                pending_question=str(c_info.get("pending_question") or ""),
                question_options=list(c_info.get("question_options") or []),
                question_kind=str(c_info.get("question_kind") or ""),
                is_thinking=is_thinking,
                thinking_headline=c_headline,
                thinking_snippet=str(c_info.get("thinking_snippet") or ""),
                active_turn_elapsed=turn_el,
                provider="claude",
                transcript_path=str(jpath),
                last_engaged_ts=engaged_ts,
                pinned_slot=st.pinned_slots.get(cid, -1),
                active_subagents=sub_cnt_c,
                subagent_headline=sub_hl_c,
            )
        )

    return records, dirty


_CODEX_SYSTEM_PREFIXES = (
    "<environment_context",
    "<permissions",
    "<collaboration_mode",
    "<skills_instructions",
    "<instructions",
    "<subagent_notification",
    "<turn_aborted",
    "# agents.md instructions",
)


def _is_codex_injected_context(text: str) -> bool:
    s = (text or "").lstrip().lower()
    if not s:
        return True
    return s.startswith(_CODEX_SYSTEM_PREFIXES)


def _extract_codex_user_parts(content: Any, multiline: bool = False) -> str:
    parts_out: list[str] = []
    if isinstance(content, str):
        if not _is_codex_injected_context(content):
            parts_out.append(content)
    elif isinstance(content, list):
        for b in content:
            if isinstance(b, dict) and b.get("type") in ("input_text", "text", "Text"):
                txt = str(b.get("text") or "")
                if txt and not _is_codex_injected_context(txt):
                    parts_out.append(txt)
    if not parts_out:
        return ""
    joined = "\n".join(parts_out) if multiline else " ".join(parts_out)
    return clean_user_multiline(joined) if multiline else clean_user_text(joined)


def _summarize_codex_tool_output(raw_out: Any) -> tuple[str, str]:
    if raw_out is None:
        return "", "info"
    txt = str(raw_out)
    exit_code: int | None = None
    if txt.lstrip().startswith("{"):
        try:
            obj = json.loads(txt)
            if isinstance(obj, dict):
                md = obj.get("metadata")
                if isinstance(md, dict) and isinstance(md.get("exit_code"), int):
                    exit_code = int(md["exit_code"])
                if "output" in obj:
                    txt = str(obj.get("output") or "")
        except ValueError:
            pass
    m_ec = re.search(r"^Exit code:\s*(-?\d+)", txt, re.MULTILINE)
    if m_ec and exit_code is None:
        try:
            exit_code = int(m_ec.group(1))
        except ValueError:
            pass
    if "\nOutput:\n" in txt:
        txt = txt.split("\nOutput:\n", 1)[1]
    lines = [
        re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", ln).strip()
        for ln in txt.splitlines()
        if ln.strip() and not ln.startswith(("Chunk ID:", "Wall time:", "Process exited", "Original token count:"))
    ]
    first = lines[0][:44] if lines else ""
    if exit_code is not None:
        if exit_code == 0:
            return (f"✓ {first}" if first else "✓ exit 0", "ok")
        return (f"✗ {first or f'exit {exit_code}'}", "err")
    if first.lower().startswith(("error", "unsupported", "failed")):
        return (f"✗ {first}", "err")
    return (f"✓ {first}" if first else "", "ok" if first else "info")


def _format_codex_tool(
    pay: dict[str, Any], out_map: dict[str, Any]
) -> tuple[ToolTrace, str | None, str]:
    """Convert a Codex `response_item` tool call into `(ToolTrace, inferred_ws, active_headline)`."""
    ptype = str(pay.get("type") or "")
    call_id = str(pay.get("call_id") or pay.get("id") or "")
    sub, sub_kind = _summarize_codex_tool_output(out_map.get(call_id)) if call_id in out_map else ("", "info")

    if ptype == "local_shell_call":
        act = pay.get("action") if isinstance(pay.get("action"), dict) else {}
        cmd_raw = act.get("command")
        cmd_s = " ".join(str(x) for x in cmd_raw) if isinstance(cmd_raw, list) else str(cmd_raw or "")
        cmd_s = re.sub(r"\s+", " ", cmd_s).strip()
        disp = (cmd_s[:35] + "…") if len(cmd_s) > 36 else cmd_s
        return ToolTrace(call=f"Bash({disp})", sub=sub, sub_kind=sub_kind), None, f"Running {disp[:28]}…"

    if ptype == "web_search_call":
        act = pay.get("action") if isinstance(pay.get("action"), dict) else {}
        q = str(act.get("query") or "")[:30]
        return ToolTrace(call=f"Web({q})", sub=sub, sub_kind="info"), None, f"Searching {q or 'web'}…"

    name = str(pay.get("name") or "Tool")
    raw_args = pay.get("arguments")
    args: dict[str, Any] = {}
    if isinstance(raw_args, str) and raw_args.strip().startswith("{"):
        try:
            parsed_a = json.loads(raw_args)
            if isinstance(parsed_a, dict):
                args = parsed_a
        except ValueError:
            pass
    elif isinstance(raw_args, dict):
        args = raw_args

    inferred_ws: str | None = None
    for k in ("workdir", "cwd", "path", "file_path"):
        v = args.get(k)
        if isinstance(v, str):
            ws = _extract_project_workspace(v)
            if ws:
                inferred_ws = ws
                break

    if name in ("shell_command", "exec_command", "shell", "container.exec"):
        cmd_v = args.get("cmd") if "cmd" in args else args.get("command")
        if isinstance(cmd_v, list):
            if len(cmd_v) >= 3 and cmd_v[1] in ("-lc", "-c"):
                cmd_s = str(cmd_v[2])
            else:
                cmd_s = " ".join(str(x) for x in cmd_v)
        else:
            cmd_s = str(cmd_v or "")
        cmd_s = re.sub(r"\s+", " ", cmd_s).strip()
        disp = (cmd_s[:35] + "…") if len(cmd_s) > 36 else cmd_s
        return ToolTrace(call=f"Bash({disp})", sub=sub, sub_kind=sub_kind), inferred_ws, f"Running {disp[:28]}…"

    if name == "apply_patch":
        patch_txt = str(pay.get("input") or args.get("patch") or args.get("input") or "")
        m_fp = re.search(r"\*\*\*\s+(?:Update|Add|Delete)\s+File:\s*(\S+)", patch_txt)
        fp = m_fp.group(1) if m_fp else "patch"
        base = os.path.basename(fp.rstrip("/")) or fp
        diff_del = ""
        diff_add = ""
        n_add = 0
        n_del = 0
        for pln in patch_txt.splitlines():
            if pln.startswith("+") and not pln.startswith("+++"):
                n_add += 1
                if not diff_add and pln[1:].strip():
                    diff_add = f"+ {pln[1:].strip()[:38]}"
            elif pln.startswith("-") and not pln.startswith("---"):
                n_del += 1
                if not diff_del and pln[1:].strip():
                    diff_del = f"- {pln[1:].strip()[:38]}"
        if n_add or n_del:
            sub = f"+{n_add} -{n_del} lines"
            sub_kind = "ok"
        return (
            ToolTrace(call=f"Update({base})", sub=sub, sub_kind=sub_kind, diff_del=diff_del, diff_add=diff_add),
            inferred_ws,
            f"Patching {base}…",
        )

    if name in ("view_image", "read_file"):
        fp = str(args.get("path") or args.get("file_path") or "file")
        base = os.path.basename(fp.rstrip("/")) or fp
        return ToolTrace(call=f"Read({base})", sub=sub or "Read file", sub_kind="info"), inferred_ws, f"Reading {base}…"

    if name in ("request_user_input", "ask_user"):
        qs = args.get("questions")
        q_s = ""
        if isinstance(qs, list) and qs and isinstance(qs[0], dict):
            q_s = str(qs[0].get("question") or "")[:34]
        return ToolTrace(call=f"Ask({q_s})", sub=sub or "waiting on answer", sub_kind="info"), inferred_ws, "Waiting for input…"

    return ToolTrace(call=f"{name}()", sub=sub, sub_kind=sub_kind), inferred_ws, f"Running {name}…"


def _parse_codex_jsonl_fast(jsonl_path: Path) -> dict[str, Any]:
    """Read head (16KB) + tail (192KB) of a Codex `rollout-*.jsonl` file in <0.8ms."""
    m_ro = _CODEX_ROLLOUT_UUID_RE.search(jsonl_path.name)
    default_id = m_ro.group(1) if m_ro else jsonl_path.stem
    res: dict[str, Any] = {
        "session_id": default_id,
        "cwd": "",
        "first_user": "",
        "last_user": "",
        "last_assistant": "",
        "model": "",
        "tokens": 0,
        "step_count": 0,
        "first_ts": 0.0,
        "last_ts": 0.0,
        "last_user_ts": 0.0,
        "traces": [],
        "pending_question": "",
        "question_options": [],
        "question_kind": "",
        "thinking_headline": "",
        "thinking_snippet": "",
        "turn_in_flight": False,
    }
    try:
        st = jsonl_path.stat()
    except OSError:
        return res
    if st.st_size <= 0:
        return res

    head_b = 16384
    tail_b = 196608
    try:
        with jsonl_path.open("rb") as fp:
            if st.st_size <= head_b + tail_b:
                all_rows = _parse_json_lines(fp.read(), skip_first_partial=False)
                head_rows = all_rows
                tail_rows = all_rows
            else:
                head_rows = _parse_json_lines(fp.read(head_b), skip_first_partial=False)
                fp.seek(max(0, st.st_size - tail_b))
                tail_rows = _parse_json_lines(fp.read(tail_b), skip_first_partial=True)
    except OSError:
        return res

    for row in head_rows:
        rtype = row.get("type")
        pay = row.get("payload") if isinstance(row.get("payload"), dict) else {}
        ts = parse_iso_ts(str(row.get("timestamp") or pay.get("timestamp") or ""))
        if ts > 0 and res["first_ts"] <= 0:
            res["first_ts"] = ts
        if rtype == "session_meta":
            sid = str(pay.get("id") or pay.get("session_id") or "").strip()
            if sid:
                res["session_id"] = sid
            cwd = str(pay.get("cwd") or "").strip()
            if cwd and not res["cwd"] and os.path.isdir(cwd):
                res["cwd"] = cwd
        elif rtype == "turn_context":
            cwd = str(pay.get("cwd") or "").strip()
            if cwd and not res["cwd"] and os.path.isdir(cwd):
                res["cwd"] = cwd
            mdl = str(pay.get("model") or "").strip()
            if mdl and not res["model"]:
                res["model"] = mdl
        elif rtype == "response_item" and pay.get("type") == "message" and pay.get("role") == "user":
            if not res["first_user"]:
                u_t = _extract_codex_user_parts(pay.get("content"), multiline=False)
                if u_t:
                    res["first_user"] = u_t[:240]
        elif rtype == "event_msg" and pay.get("type") == "user_message" and not res["first_user"]:
            u_t = clean_user_text(str(pay.get("message") or ""))
            if u_t and not _is_codex_injected_context(u_t):
                res["first_user"] = u_t[:240]

    out_map: dict[str, Any] = {}
    for row in tail_rows:
        if row.get("type") == "response_item":
            pay = row.get("payload") if isinstance(row.get("payload"), dict) else {}
            if pay.get("type") in ("function_call_output", "custom_tool_call_output"):
                cid_o = str(pay.get("call_id") or "")
                if cid_o:
                    out_map[cid_o] = pay.get("output")

    traces: list[ToolTrace] = []
    last_raw_reply = ""
    in_flight = False
    latest_headline = ""

    for row in tail_rows:
        rtype = row.get("type")
        pay = row.get("payload") if isinstance(row.get("payload"), dict) else {}
        ts = parse_iso_ts(str(row.get("timestamp") or ""))
        if ts > 0:
            if res["first_ts"] <= 0:
                res["first_ts"] = ts
            if ts >= res["last_ts"]:
                res["last_ts"] = ts

        if rtype == "turn_context":
            cwd = str(pay.get("cwd") or "").strip()
            if cwd and os.path.isdir(cwd):
                res["cwd"] = cwd
            mdl = str(pay.get("model") or "").strip()
            if mdl:
                res["model"] = mdl

        elif rtype == "event_msg":
            ept = str(pay.get("type") or "")
            if ept == "thread_settings_applied":
                tset = pay.get("thread_settings") if isinstance(pay.get("thread_settings"), dict) else {}
                mdl = str(tset.get("model") or "").strip()
                if mdl:
                    res["model"] = mdl
            elif ept == "task_started":
                in_flight = True
            elif ept in ("task_complete", "turn_aborted"):
                in_flight = False
                lam = str(pay.get("last_agent_message") or "").strip()
                if lam and not res["last_assistant"]:
                    last_raw_reply = lam
                    res["last_assistant"] = clean_assistant_text(lam)[:240]
            elif ept == "token_count":
                info = pay.get("info") if isinstance(pay.get("info"), dict) else {}
                tot_u = info.get("total_token_usage") if isinstance(info.get("total_token_usage"), dict) else {}
                tok = int(tot_u.get("total_tokens") or 0)
                if tok > 0:
                    res["tokens"] = tok
            elif ept == "agent_reasoning":
                th = clean_assistant_text(str(pay.get("text") or ""))
                if th:
                    res["thinking_snippet"] = th[:220]
                    in_flight = True
            elif ept == "user_message":
                u_t = clean_user_text(str(pay.get("message") or ""))
                if u_t and not _is_codex_injected_context(u_t):
                    res["last_user"] = u_t[:240]
                    res["last_assistant"] = ""
                    res["step_count"] += 1
                    if ts > 0:
                        res["last_user_ts"] = ts
                    in_flight = True
                    last_raw_reply = ""
            elif ept == "agent_message":
                raw_m = str(pay.get("message") or "").strip()
                if raw_m:
                    last_raw_reply = raw_m
                    cleaned_m = clean_assistant_text(raw_m)
                    if cleaned_m:
                        res["last_assistant"] = cleaned_m[:240]
                    in_flight = False

        elif rtype == "response_item":
            ipt = str(pay.get("type") or "")
            if ipt == "message":
                role = str(pay.get("role") or "")
                if role == "user":
                    u_t = _extract_codex_user_parts(pay.get("content"), multiline=False)
                    if u_t:
                        res["last_user"] = u_t[:240]
                        res["last_assistant"] = ""
                        res["step_count"] += 1
                        if ts > 0:
                            res["last_user_ts"] = ts
                        in_flight = True
                        last_raw_reply = ""
                elif role == "assistant":
                    res["step_count"] += 1
                    cnt = pay.get("content")
                    txts: list[str] = []
                    if isinstance(cnt, list):
                        for b in cnt:
                            if isinstance(b, dict) and b.get("type") in ("output_text", "text", "Text"):
                                bt = str(b.get("text") or "").strip()
                                if bt:
                                    txts.append(bt)
                    elif isinstance(cnt, str) and cnt.strip():
                        txts.append(cnt.strip())
                    if txts:
                        raw_t = "\n".join(txts)
                        last_raw_reply = raw_t
                        cleaned_t = clean_assistant_text(raw_t)
                        if cleaned_t:
                            res["last_assistant"] = cleaned_t[:240]
                        in_flight = False
                        res["pending_question"] = ""
                        res["question_options"] = []
                        res["question_kind"] = ""
            elif ipt == "reasoning":
                summ = pay.get("summary")
                if isinstance(summ, list):
                    stxts = [str(s.get("text") or "") for s in summ if isinstance(s, dict) and s.get("text")]
                    th = clean_assistant_text(" ".join(stxts))
                    if th:
                        res["thinking_snippet"] = th[:220]
                        in_flight = True
            elif ipt in ("function_call", "custom_tool_call", "local_shell_call", "web_search_call"):
                if str(pay.get("name") or "") != "update_plan":
                    tr, _inf_ws, hl = _format_codex_tool(pay, out_map)
                    traces.append(tr)
                    latest_headline = hl
                    in_flight = True
                    if str(pay.get("name") or "") in ("request_user_input", "ask_user"):
                        raw_a = pay.get("arguments")
                        try:
                            ad = json.loads(raw_a) if isinstance(raw_a, str) else (raw_a or {})
                        except ValueError:
                            ad = {}
                        qs = ad.get("questions") if isinstance(ad, dict) else None
                        if isinstance(qs, list) and qs and isinstance(qs[0], dict):
                            res["pending_question"] = str(qs[0].get("question") or "")[:240]
                            opts = qs[0].get("options") or []
                            res["question_options"] = [
                                str(o.get("label") if isinstance(o, dict) else o).strip()
                                for o in opts
                                if o
                            ][:5]
                            res["question_kind"] = "tool"

    if not res["pending_question"] and last_raw_reply and not in_flight:
        qt, qo = _extract_question_from_reply(last_raw_reply)
        if qt:
            res["pending_question"] = qt
            res["question_options"] = qo
            res["question_kind"] = "chat"

    if not latest_headline and res["thinking_snippet"]:
        sents = [sn.strip() for sn in re.split(r"(?<=[.!?])\s+", res["thinking_snippet"]) if sn.strip()]
        latest_headline = (sents[-1] if sents else res["thinking_snippet"]).rstrip(".!?")[:60] + "…"

    if not res["last_assistant"] and res["thinking_snippet"]:
        res["last_assistant"] = res["thinking_snippet"][:200]
    res["thinking_headline"] = latest_headline or "Thinking…"
    res["turn_in_flight"] = in_flight
    res["traces"] = [asdict(t) for t in traces[-4:]]
    if res["last_ts"] <= 0:
        res["last_ts"] = st.st_mtime
    return res


def _load_codex_sessions(
    limit: int,
    st: AgsState,
    live: dict[str, LiveMuxSession],
    cache: dict[str, Any],
    include_ephemeral: bool = False,
) -> tuple[list[SessionRecord], bool]:
    """Scan OpenAI Codex sessions via `state_*.sqlite` (`threads`) + `sessions/**/*.jsonl` with mtime caching."""
    codex_dir = _codex_home_dir()
    if not codex_dir.is_dir():
        return [], False

    db_meta_by_id: dict[str, dict[str, Any]] = {}
    candidates: list[tuple[float, Path, str]] = []
    seen_paths: set[str] = set()
    seen_ids: set[str] = set()

    # 1. Fast O(1) SQLite index lookup (`state_*.sqlite` -> `threads` table)
    dbs = sorted(codex_dir.glob("state_*.sqlite"))
    if dbs:
        try:
            con = sqlite3.connect(f"file:{dbs[-1]}?mode=ro", uri=True, timeout=0.8)
            col_names = {r[1] for r in con.execute("PRAGMA table_info(threads)").fetchall()}
            if "id" in col_names and "rollout_path" in col_names:
                want_cols = [
                    c
                    for c in (
                        "id",
                        "rollout_path",
                        "created_at",
                        "updated_at",
                        "cwd",
                        "title",
                        "name",
                        "first_user_message",
                        "preview",
                        "tokens_used",
                        "model",
                        "archived",
                    )
                    if c in col_names
                ]
                q_sql = f"SELECT {', '.join(want_cols)} FROM threads ORDER BY updated_at DESC LIMIT ?"
                for row in con.execute(q_sql, (max(48, limit),)).fetchall():
                    d = dict(zip(want_cols, row))
                    tid = str(d.get("id") or "").strip()
                    rp = str(d.get("rollout_path") or "").strip()
                    if not tid:
                        continue
                    db_meta_by_id[tid] = d
                    if rp:
                        p_obj = Path(rp)
                        if p_obj.is_file():
                            rp_real = str(p_obj)
                            seen_paths.add(rp_real)
                            seen_ids.add(tid)
                            upd = float(d.get("updated_at") or 0.0)
                            if upd > 1e11:
                                upd /= 1000.0
                            candidates.append((upd or p_obj.stat().st_mtime, p_obj, tid))
            con.close()
        except (sqlite3.Error, OSError):
            pass

    # 2. Supplemental filesystem scan of `sessions/**/*.jsonl` & `archived_sessions/*.jsonl`
    for sub_name in ("sessions", "archived_sessions"):
        s_dir = codex_dir / sub_name
        if not s_dir.is_dir():
            continue
        try:
            for jpath in s_dir.rglob("*.jsonl"):
                jp_str = str(jpath)
                if jp_str in seen_paths:
                    continue
                m_ro = _CODEX_ROLLOUT_UUID_RE.search(jpath.name)
                cand_id = m_ro.group(1) if m_ro else jpath.stem
                if cand_id in seen_ids:
                    continue
                try:
                    fst = jpath.stat()
                    if fst.st_size > 120:
                        seen_paths.add(jp_str)
                        seen_ids.add(cand_id)
                        candidates.append((fst.st_mtime, jpath, cand_id))
                except OSError:
                    continue
        except OSError:
            continue

    if not candidates:
        return [], False

    candidates.sort(key=lambda x: x[0], reverse=True)
    cx_cache: dict[str, Any] = cache.setdefault("codex", {})
    dirty = False
    records: list[SessionRecord] = []
    home = os.path.expanduser("~").rstrip("/")
    custom_codex_home = bool(os.environ.get("CODEX_HOME"))

    live_codex_ids = {v.full_id for v in live.values() if v.full_id}
    selected: list[tuple[float, Path, str]] = []
    for mtime, jpath, cand_id in candidates:
        if len(selected) < max(36, limit // 2) or cand_id in live_codex_ids or short_session_key(cand_id) in live:
            selected.append((mtime, jpath, cand_id))

    for mtime, jpath, cand_id in selected:
        try:
            fst = jpath.stat()
        except OSError:
            continue
        key = str(jpath)
        cached = cx_cache.get(key)
        if (
            isinstance(cached, dict)
            and cached.get("mtime_ns") == fst.st_mtime_ns
            and cached.get("size") == fst.st_size
            and isinstance(cached.get("data"), dict)
        ):
            cx_info = cached["data"]
        else:
            cx_info = _parse_codex_jsonl_fast(jpath)
            cx_cache[key] = {
                "mtime_ns": fst.st_mtime_ns,
                "size": fst.st_size,
                "data": cx_info,
            }
            dirty = True

        cid = str(cx_info.get("session_id") or cand_id)
        cx_short = short_session_key(cid)
        db_row = db_meta_by_id.get(cid, {})
        raw_cwd = str(cx_info.get("cwd") or db_row.get("cwd") or "").strip()
        if (
            not include_ephemeral
            and not custom_codex_home
            and raw_cwd.startswith(("/tmp/", "/private/tmp/", "/var/folders/", "/private/var/folders/"))
            and cid not in st.custom_names
            and cid not in st.pinned_slots
            and cx_short not in live
        ):
            continue

        first_u = str(cx_info.get("first_user") or db_row.get("first_user_message") or db_row.get("preview") or "")
        last_u = str(cx_info.get("last_user") or first_u)
        last_a = str(cx_info.get("last_assistant") or "")
        if not first_u and not last_u and not last_a and cx_short not in live:
            continue

        ws = st.workspaces.get(cid) or raw_cwd or DEFAULT_WORKSPACE
        if not os.path.isdir(ws):
            ws = DEFAULT_WORKSPACE
        repo_tag = "~" if ws.rstrip("/") == home else (os.path.basename(ws.rstrip("/")) or "developer")

        mux_live = live.get(cx_short)
        is_live = mux_live is not None
        live_sname = mux_live.session_name if mux_live else ""
        db_name = str(db_row.get("name") or "").strip()
        db_title = str(db_row.get("title") or "").strip()

        title = (
            st.custom_names.get(cid, "").strip()
            or db_name
            or live_sname
            or db_title
            or _distill_smart_title(first_u, last_u, Path("/nonexistent"), repo_tag)
        )
        summary = last_a if (last_a and last_a.lower() != title.lower()) else (last_u or first_u or f"Codex session in {repo_tag}")

        parsed_last_ts = float(cx_info.get("last_ts") or 0.0)
        lmt_ts = parsed_last_ts if parsed_last_ts > 0 else mtime
        db_created = float(db_row.get("created_at") or 0.0)
        if db_created > 1e11:
            db_created /= 1000.0
        first_ts = float(cx_info.get("first_ts") or db_created or lmt_ts)
        if first_ts <= 0 or first_ts > lmt_ts:
            first_ts = lmt_ts
        dur = max(0.0, lmt_ts - first_ts)

        traces = [
            ToolTrace(
                call=tr.get("call", ""),
                sub=tr.get("sub", ""),
                sub_kind=tr.get("sub_kind", "info"),
                diff_del=tr.get("diff_del", ""),
                diff_add=tr.get("diff_add", ""),
            )
            for tr in cx_info.get("traces", [])
            if isinstance(tr, dict) and tr.get("call")
        ]

        if bool(db_row.get("archived")) or "archived_sessions" in str(jpath):
            if cid not in st.pinned_slots:
                st.archived.add(cid)

        is_disabled = cid in st.disabled
        is_boot = (cid in st.boot_enabled) and not is_disabled
        now_ts = time.time()
        is_thinking = bool(is_live and cx_info.get("turn_in_flight") and (now_ts - fst.st_mtime) < 35.0)
        lu_ts = float(cx_info.get("last_user_ts") or 0.0)
        engaged_ts = max(float(st.engaged_ts.get(cid, 0.0)), lu_ts if lu_ts > 0 else lmt_ts)
        turn_el = max(0.0, (now_ts if is_thinking else lmt_ts) - lu_ts) if lu_ts > 0 else dur
        tok_val = int(cx_info.get("tokens") or db_row.get("tokens_used") or 0)
        mdl_val = shorten_model(str(cx_info.get("model") or db_row.get("model") or "codex"))

        records.append(
            SessionRecord(
                conversation_id=cid,
                title=title,
                summary=summary,
                workspace=ws,
                repo_tag=repo_tag,
                model_tag=mdl_val,
                step_count=max(1, int(cx_info.get("step_count") or 1)),
                tokens=tok_val,
                last_modified_ts=lmt_ts,
                first_created_ts=first_ts,
                duration_sec=dur,
                agy_status="RUNNING" if is_thinking else "IDLE",
                parent_id="",
                last_user=last_u or "—",
                last_assistant=last_a or ("Running tool actions…" if traces else "—"),
                tool_traces=traces,
                disabled=is_disabled,
                boot_enabled=is_boot,
                is_live=is_live,
                mux_backend=mux_live.backend if mux_live else "",
                mux_name=mux_live.mux_name if mux_live else f"codex-{cx_short}",
                mux_tty=mux_live.tty if mux_live else "",
                mux_attached=mux_live.attached if mux_live else False,
                pending_question=str(cx_info.get("pending_question") or ""),
                question_options=list(cx_info.get("question_options") or []),
                question_kind=str(cx_info.get("question_kind") or ""),
                is_thinking=is_thinking,
                thinking_headline=str(cx_info.get("thinking_headline") or ""),
                thinking_snippet=str(cx_info.get("thinking_snippet") or ""),
                active_turn_elapsed=turn_el,
                provider="codex",
                transcript_path=str(jpath),
                last_engaged_ts=engaged_ts,
                pinned_slot=st.pinned_slots.get(cid, -1),
            )
        )

    return records, dirty


def _extract_pi_text_parts(content: Any, multiline: bool = False) -> str:
    if isinstance(content, str):
        return clean_user_multiline(content) if multiline else clean_user_text(content)
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                t = str(item.get("text") or "").strip()
                if t:
                    parts.append(t)
        joined = "\n".join(parts)
        return clean_user_multiline(joined) if multiline else clean_user_text(joined)
    return ""


def _format_pi_tool(
    block: dict[str, Any],
    res_map: dict[str, tuple[str, bool]],
) -> tuple[ToolTrace, str]:
    name = str(block.get("name") or "tool").strip()
    args = block.get("arguments") if isinstance(block.get("arguments"), dict) else {}
    call_id = str(block.get("id") or "")
    diff_del = ""
    diff_add = ""
    headline = f"Running {name}…"

    if name in ("bash", "powershell"):
        cmd_s = sanitize_inline(str(args.get("command") or ""), strip_edges=True)
        call_lbl = f"Bash({cmd_s[:56]})" if cmd_s else "Bash()"
        headline = f"Running {cmd_s[:38]}…" if cmd_s else "Running command…"
    elif name == "read":
        p_s = str(args.get("path") or "")
        bn = os.path.basename(p_s.rstrip("/\\")) or p_s[:36]
        call_lbl = f"Read({bn})"
        headline = f"Reading {bn}…"
    elif name == "edit":
        p_s = str(args.get("path") or "")
        bn = os.path.basename(p_s.rstrip("/\\")) or p_s[:36]
        call_lbl = f"Update({bn})"
        headline = f"Editing {bn}…"
        old_t = str(args.get("oldText") or "")
        new_t = str(args.get("newText") or "")
        if not old_t and isinstance(args.get("edits"), list) and args["edits"]:
            e0 = args["edits"][0] if isinstance(args["edits"][0], dict) else {}
            old_t = str(e0.get("oldText") or "")
            new_t = str(e0.get("newText") or "")
        for ln in old_t.splitlines():
            if ln.strip():
                diff_del = f"- {ln.strip()[:56]}"
                break
        for ln in new_t.splitlines():
            if ln.strip():
                diff_add = f"+ {ln.strip()[:56]}"
                break
    elif name == "write":
        p_s = str(args.get("path") or "")
        bn = os.path.basename(p_s.rstrip("/\\")) or p_s[:36]
        call_lbl = f"Write({bn})"
        headline = f"Writing {bn}…"
    elif name == "grep":
        pat = str(args.get("pattern") or "")[:40]
        call_lbl = f"Grep({pat})"
        headline = f"Searching '{pat[:28]}'…"
    elif name == "find":
        pat = str(args.get("pattern") or "")[:40]
        call_lbl = f"Find({pat})"
        headline = f"Finding {pat[:28]}…"
    elif name == "ls":
        p_s = str(args.get("path") or ".")[:36]
        call_lbl = f"Ls({p_s})"
        headline = f"Listing {p_s}…"
    else:
        first_v = ""
        for v in args.values():
            if isinstance(v, (str, int, float)) and str(v).strip():
                first_v = str(v).strip()[:40]
                break
        call_lbl = f"{name}({first_v})" if first_v else f"{name}()"

    sub = ""
    sub_kind = "info"
    if call_id and call_id in res_map:
        out_txt, is_err = res_map[call_id]
        first_ln = next((ln.strip() for ln in out_txt.splitlines() if ln.strip()), "")
        if is_err:
            sub = f"✗ {first_ln[:56] or 'tool error'}"
            sub_kind = "err"
        elif first_ln:
            sub = f"✓ {first_ln[:56]}"
            sub_kind = "ok"
        else:
            sub = "✓ completed"
            sub_kind = "ok"

    return (
        ToolTrace(
            call=call_lbl,
            sub=sub,
            sub_kind=sub_kind,
            diff_del=diff_del,
            diff_add=diff_add,
        ),
        headline,
    )


def _parse_pi_jsonl_fast(jsonl_path: Path) -> dict[str, Any]:
    stem = jsonl_path.stem
    fallback_id = stem.split("_", 1)[1].strip() if "_" in stem else stem
    info: dict[str, Any] = {
        "session_id": fallback_id,
        "parent_id": "",
        "session_name": "",
        "cwd": "",
        "model": "pi",
        "tokens": 0,
        "step_count": 0,
        "first_ts": 0.0,
        "last_ts": 0.0,
        "last_user_ts": 0.0,
        "first_user": "",
        "last_user": "",
        "last_assistant": "",
        "traces": [],
        "turn_in_flight": False,
        "thinking_headline": "",
        "thinking_snippet": "",
    }
    try:
        sz = jsonl_path.stat().st_size
        if sz <= 0:
            return info
        with jsonl_path.open("rb") as fp:
            if sz <= 393216:
                head_rows = _parse_json_lines(fp.read(), skip_first_partial=False)
                tail_rows = head_rows
            else:
                head_rows = _parse_json_lines(fp.read(HEAD_READ_BYTES), skip_first_partial=False)
                fp.seek(max(0, sz - TAIL_READ_BYTES))
                tail_rows = _parse_json_lines(fp.read(TAIL_READ_BYTES), skip_first_partial=True)
    except OSError:
        return info

    for r in head_rows:
        rt = r.get("type")
        ts = parse_iso_ts(str(r.get("timestamp") or ""))
        if ts > 0 and (info["first_ts"] <= 0 or ts < info["first_ts"]):
            info["first_ts"] = ts
        if rt == "session":
            sid = str(r.get("id") or "").strip()
            if sid:
                info["session_id"] = sid
            cwd = str(r.get("cwd") or "").strip()
            if cwd:
                info["cwd"] = cwd
            ps = str(r.get("parentSession") or "").strip()
            if ps:
                p_stem = Path(ps).stem
                info["parent_id"] = p_stem.split("_", 1)[1].strip() if "_" in p_stem else p_stem
        elif rt == "session_info":
            nm = str(r.get("name") or "").strip()
            if nm:
                info["session_name"] = nm
        elif rt == "model_change":
            mid = str(r.get("modelId") or "").strip()
            if mid:
                info["model"] = mid
        elif rt == "message" and not info["first_user"]:
            msg = r.get("message") if isinstance(r.get("message"), dict) else {}
            if msg.get("role") == "user":
                u_t = _extract_pi_text_parts(msg.get("content"), multiline=False)
                if u_t:
                    info["first_user"] = u_t

    res_map: dict[str, tuple[str, bool]] = {}
    for r in tail_rows:
        if r.get("type") == "message":
            msg = r.get("message") if isinstance(r.get("message"), dict) else {}
            if msg.get("role") == "toolResult":
                tc_id = str(msg.get("toolCallId") or "")
                if tc_id:
                    out_s = _extract_pi_text_parts(msg.get("content"), multiline=True)
                    res_map[tc_id] = (out_s, bool(msg.get("isError")))

    raw_traces: list[dict[str, str]] = []
    total_tok = 0
    steps = 0

    for r in tail_rows:
        rt = r.get("type")
        ts = parse_iso_ts(str(r.get("timestamp") or ""))
        if ts > info["last_ts"]:
            info["last_ts"] = ts
        if rt == "session_info":
            nm = str(r.get("name") or "").strip()
            if nm:
                info["session_name"] = nm
        elif rt == "model_change":
            mid = str(r.get("modelId") or "").strip()
            if mid:
                info["model"] = mid
        elif rt == "usage":
            u_obj = r.get("usage") if isinstance(r.get("usage"), dict) else {}
            total_tok += int(u_obj.get("totalTokens") or 0)
        elif rt == "message":
            msg = r.get("message") if isinstance(r.get("message"), dict) else {}
            role = str(msg.get("role") or "")
            raw_mts = msg.get("timestamp")
            m_ts = (
                float(raw_mts)
                if isinstance(raw_mts, (int, float))
                else parse_iso_ts(str(raw_mts or ""))
            )
            if m_ts > 1e11:
                m_ts /= 1000.0
            eff_ts = m_ts if m_ts > 0 else ts
            if eff_ts > info["last_ts"]:
                info["last_ts"] = eff_ts

            if role == "user":
                u_t = _extract_pi_text_parts(msg.get("content"), multiline=False)
                if u_t:
                    steps += 1
                    if not info["first_user"]:
                        info["first_user"] = u_t
                    info["last_user"] = u_t
                    info["last_user_ts"] = eff_ts
                    info["turn_in_flight"] = True
            elif role == "assistant":
                m_id = str(msg.get("model") or "").strip()
                if m_id:
                    info["model"] = m_id
                u_obj = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
                t_tok = int(
                    u_obj.get("totalTokens")
                    or (
                        int(u_obj.get("input") or 0)
                        + int(u_obj.get("output") or 0)
                        + int(u_obj.get("cacheRead") or 0)
                        + int(u_obj.get("cacheWrite") or 0)
                    )
                )
                total_tok += t_tok

                blocks = msg.get("content") if isinstance(msg.get("content"), list) else []
                for b in blocks:
                    if not isinstance(b, dict):
                        continue
                    bt = b.get("type")
                    if bt == "thinking":
                        th = clean_assistant_text(str(b.get("thinking") or ""))
                        if th:
                            info["thinking_snippet"] = th[:220]
                            first_sent = th.split(".")[0].strip()[:64]
                            if first_sent:
                                info["thinking_headline"] = first_sent
                    elif bt == "toolCall":
                        tr, hl = _format_pi_tool(b, res_map)
                        info["thinking_headline"] = hl
                        raw_traces.append(
                            {
                                "call": tr.call,
                                "sub": tr.sub,
                                "sub_kind": tr.sub_kind,
                                "diff_del": tr.diff_del,
                                "diff_add": tr.diff_add,
                            }
                        )
                    elif bt == "text":
                        txt_a = clean_assistant_text(str(b.get("text") or ""))
                        if txt_a:
                            info["last_assistant"] = txt_a

                stop_r = str(msg.get("stopReason") or "")
                info["turn_in_flight"] = stop_r == "toolUse"
            elif role == "toolResult":
                info["turn_in_flight"] = True

    info["tokens"] = total_tok
    info["step_count"] = max(1, steps)
    info["traces"] = raw_traces[-6:]
    if info["first_ts"] <= 0:
        info["first_ts"] = info["last_ts"]
    return info


def _load_pi_sessions(
    limit: int,
    st: AgsState,
    live: dict[str, LiveMuxSession],
    cache: dict[str, Any],
    include_ephemeral: bool = False,
) -> tuple[list[SessionRecord], bool]:
    pi_sdir = _pi_sessions_dir()
    if not pi_sdir.is_dir():
        return [], False

    candidates: list[tuple[float, Path, str]] = []
    seen_ids: set[str] = set()
    try:
        for jpath in pi_sdir.rglob("*.jsonl"):
            try:
                fst = jpath.stat()
            except OSError:
                continue
            if fst.st_size < 60:
                continue
            stem = jpath.stem
            cand_id = stem.split("_", 1)[1].strip() if "_" in stem else stem
            if not cand_id or cand_id in seen_ids:
                continue
            seen_ids.add(cand_id)
            candidates.append((fst.st_mtime, jpath, cand_id))
    except OSError:
        return [], False

    if not candidates:
        return [], False

    candidates.sort(key=lambda x: x[0], reverse=True)
    pi_cache: dict[str, Any] = cache.setdefault("pi", {})
    dirty = False
    records: list[SessionRecord] = []
    home = os.path.expanduser("~").rstrip("/")
    custom_pi_dir = bool(os.environ.get("PI_CODING_AGENT_SESSION_DIR") or os.environ.get("PI_CODING_AGENT_DIR"))
    live_pi_ids = {v.full_id for v in live.values() if v.full_id}

    selected: list[tuple[float, Path, str]] = []
    for mtime, jpath, cand_id in candidates:
        if len(selected) < max(36, limit // 2) or cand_id in live_pi_ids or short_session_key(cand_id) in live:
            selected.append((mtime, jpath, cand_id))

    for mtime, jpath, cand_id in selected:
        try:
            fst = jpath.stat()
        except OSError:
            continue
        key = str(jpath)
        cached = pi_cache.get(key)
        if (
            isinstance(cached, dict)
            and cached.get("mtime_ns") == fst.st_mtime_ns
            and cached.get("size") == fst.st_size
            and isinstance(cached.get("data"), dict)
        ):
            pi_info = cached["data"]
        else:
            try:
                pi_info = _parse_pi_jsonl_fast(jpath)
            except Exception:
                continue
            pi_cache[key] = {
                "mtime_ns": fst.st_mtime_ns,
                "size": fst.st_size,
                "data": pi_info,
            }
            dirty = True

        cid = str(pi_info.get("session_id") or cand_id)
        pi_short = short_session_key(cid)
        raw_cwd = str(pi_info.get("cwd") or "").strip()
        if (
            not include_ephemeral
            and not custom_pi_dir
            and raw_cwd.startswith(("/tmp/", "/private/tmp/", "/var/folders/", "/private/var/folders/"))
            and cid not in st.custom_names
            and cid not in st.pinned_slots
            and pi_short not in live
        ):
            continue

        first_u = str(pi_info.get("first_user") or "")
        last_u = str(pi_info.get("last_user") or first_u)
        last_a = str(pi_info.get("last_assistant") or "")
        s_name = str(pi_info.get("session_name") or "").strip()
        if not first_u and not last_u and not last_a and not s_name and pi_short not in live:
            continue

        ws = st.workspaces.get(cid) or raw_cwd or DEFAULT_WORKSPACE
        if not os.path.isdir(ws):
            ws = DEFAULT_WORKSPACE
        repo_tag = "~" if ws.rstrip("/") == home else (os.path.basename(ws.rstrip("/")) or "developer")

        mux_live = live.get(pi_short)
        is_live = mux_live is not None
        live_sname = mux_live.session_name if mux_live else ""

        title = (
            st.custom_names.get(cid, "").strip()
            or s_name
            or live_sname
            or _distill_smart_title(first_u, last_u, Path("/nonexistent"), repo_tag)
        )
        summary = last_a if (last_a and last_a.lower() != title.lower()) else (last_u or first_u or f"Pi session in {repo_tag}")

        parsed_last_ts = float(pi_info.get("last_ts") or 0.0)
        lmt_ts = parsed_last_ts if parsed_last_ts > 0 else mtime
        first_ts = float(pi_info.get("first_ts") or lmt_ts)
        if first_ts <= 0 or first_ts > lmt_ts:
            first_ts = lmt_ts
        dur = max(0.0, lmt_ts - first_ts)

        traces = [
            ToolTrace(
                call=tr.get("call", ""),
                sub=tr.get("sub", ""),
                sub_kind=tr.get("sub_kind", "info"),
                diff_del=tr.get("diff_del", ""),
                diff_add=tr.get("diff_add", ""),
            )
            for tr in pi_info.get("traces", [])
            if isinstance(tr, dict) and tr.get("call")
        ]

        is_disabled = cid in st.disabled
        is_boot = (cid in st.boot_enabled) and not is_disabled
        now_ts = time.time()
        is_thinking = bool(is_live and pi_info.get("turn_in_flight") and (now_ts - fst.st_mtime) < 35.0)
        lu_ts = float(pi_info.get("last_user_ts") or 0.0)
        engaged_ts = max(float(st.engaged_ts.get(cid, 0.0)), lu_ts if lu_ts > 0 else lmt_ts)
        turn_el = max(0.0, (now_ts if is_thinking else lmt_ts) - lu_ts) if lu_ts > 0 else dur
        tok_val = int(pi_info.get("tokens") or 0)
        mdl_val = shorten_model(str(pi_info.get("model") or "pi"))

        records.append(
            SessionRecord(
                conversation_id=cid,
                title=title,
                summary=summary,
                workspace=ws,
                repo_tag=repo_tag,
                model_tag=mdl_val,
                step_count=max(1, int(pi_info.get("step_count") or 1)),
                tokens=tok_val,
                last_modified_ts=lmt_ts,
                first_created_ts=first_ts,
                duration_sec=dur,
                agy_status="RUNNING" if is_thinking else "IDLE",
                parent_id=str(pi_info.get("parent_id") or ""),
                last_user=last_u or "—",
                last_assistant=last_a or ("Running tool actions…" if traces else "—"),
                tool_traces=traces,
                disabled=is_disabled,
                boot_enabled=is_boot,
                is_live=is_live,
                mux_backend=mux_live.backend if mux_live else "",
                mux_name=mux_live.mux_name if mux_live else f"pi-{pi_short}",
                mux_tty=mux_live.tty if mux_live else "",
                mux_attached=mux_live.attached if mux_live else False,
                is_thinking=is_thinking,
                thinking_headline=str(pi_info.get("thinking_headline") or ""),
                thinking_snippet=str(pi_info.get("thinking_snippet") or ""),
                active_turn_elapsed=turn_el,
                provider="pi",
                transcript_path=str(jpath),
                last_engaged_ts=engaged_ts,
                pinned_slot=st.pinned_slots.get(cid, -1),
            )
        )

    return records, dirty


def load_sessions(
    limit: int = 64,
    include_subagents: bool = False,
    include_ephemeral: bool = False,
    state: AgsState | None = None,
    live_map: dict[str, LiveMuxSession] | None = None,
) -> tuple[list[SessionRecord], AgsState]:
    """Load and enrich top recent sessions in < 80ms using mtime caching."""
    if state is not None:
        state.sync_from_disk()
        st = state
    else:
        st = AgsState.load()
    live = live_map if live_map is not None else list_live_sessions()
    superseded = get_superseded_wrappers()
    if superseded:
        migrated_any = False
        for wrap_cid, (real_cid, wrap_init_title) in superseded.items():
            if wrap_cid in st.pinned_slots:
                w_slot = st.pinned_slots.pop(wrap_cid)
                if real_cid not in st.pinned_slots:
                    st.pinned_slots[real_cid] = w_slot
                st.pinned_slots = normalize_pinned_order(st.pinned_slots)
                migrated_any = True
            w_custom = st.custom_names.pop(wrap_cid, "").strip()
            r_custom = st.custom_names.get(real_cid, "").strip()
            if w_custom and (not r_custom or r_custom == wrap_init_title):
                st.custom_names[real_cid] = w_custom
                migrated_any = True
            elif r_custom and wrap_init_title and r_custom == wrap_init_title:
                st.custom_names.pop(real_cid, None)
                migrated_any = True
            if wrap_cid not in st.archived:
                st.archived.add(wrap_cid)
                migrated_any = True
        if migrated_any:
            st.save()
    cache = _load_cache()
    cache_dirty = False

    old_hist_ref = cache.get("history", {}).get("mtime_ns")
    hist_idx = _load_history_index(cache)
    if cache.get("history", {}).get("mtime_ns") != old_hist_ref:
        cache_dirty = True

    rev_last_convs = _load_reverse_last_convs()
    live_full_ids = {v.full_id for v in live.values() if v.full_id and len(v.full_id) > 8}
    must_ids = (
        set(st.boot_enabled)
        | set(st.custom_names.keys())
        | set(st.pinned_slots.keys())
        | live_full_ids
        | ({st.anchor_cid} if st.anchor_cid else set())
    )
    raw_rows = _query_Candidate_rows(limit=limit, include_subagents=include_subagents, must_include_ids=must_ids)

    t_cache: dict[str, Any] = cache.setdefault("transcripts", {})
    sessions: list[SessionRecord] = []

    for row in raw_rows:
        cid, db_title, db_preview, step_count, lmt_str, ws_uris, parent_id, _agent, agy_status = row
        if cid in superseded:
            continue
        raw_ws = _decode_workspace_uris(ws_uris)
        clean_prev = clean_user_text(db_preview)

        if not include_ephemeral and _is_ephemeral_scratch(step_count, raw_ws, clean_prev, cid, st, live):
            continue

        # Transcript head+tail with mtime+size cache
        bdir = BRAIN_DIR / cid
        tp = bdir / ".system_generated" / "logs" / "transcript.jsonl"
        t_info: dict[str, Any]
        try:
            tp_stat = tp.stat()
            cached = t_cache.get(cid)
            if (
                isinstance(cached, dict)
                and cached.get("mtime_ns") == tp_stat.st_mtime_ns
                and cached.get("size") == tp_stat.st_size
                and isinstance(cached.get("data"), dict)
            ):
                t_info = cached["data"]
            else:
                t_info = parse_transcript_fast(tp)
                t_cache[cid] = {
                    "mtime_ns": tp_stat.st_mtime_ns,
                    "size": tp_stat.st_size,
                    "data": t_info,
                }
                cache_dirty = True
        except OSError:
            t_info = {
                "first_user": "",
                "last_user": "",
                "last_assistant": "",
                "model": "",
                "tokens": 0,
                "first_ts": 0.0,
                "last_ts": 0.0,
                "traces": [],
                "inferred_ws": "",
            }

        h_info = hist_idx.get(cid, {})

        # Resolve Workspace (priority: state -> history -> transcript inferred -> last_conversations -> db -> default)
        ws = ""
        for candidate_ws in (
            st.workspaces.get(cid, ""),
            h_info.get("workspace", ""),
            t_info.get("inferred_ws", ""),
            rev_last_convs.get(cid, ""),
            raw_ws,
            DEFAULT_WORKSPACE,
        ):
            if candidate_ws and not candidate_ws.startswith(("/tmp/", "/private/tmp/")) and os.path.isdir(candidate_ws):
                # Prefer specific subrepo over top-level default workspace directory when available
                if not ws:
                    ws = candidate_ws
                elif ws.rstrip("/").lower() == DEFAULT_WORKSPACE.lower() and len(candidate_ws) > len(ws):
                    ws = candidate_ws
        if not ws:
            ws = DEFAULT_WORKSPACE

        home = os.path.expanduser("~")
        if ws.rstrip("/") == home.rstrip("/"):
            repo_tag = "~"
        else:
            repo_tag = os.path.basename(ws.rstrip("/")) or "developer"

        # Resolve Title (custom_names -> explicit PTY session_name -> db_title -> annotation -> distilled)
        mux_live = live.get(cid[:8])
        pty_sname = (
            mux_live.session_name.strip()
            if (mux_live and mux_live.backend == "pty" and mux_live.session_name)
            else ""
        )
        first_prompt = t_info.get("first_user") or h_info.get("first_prompt") or clean_prev
        last_user = t_info.get("last_user") or h_info.get("last_prompt") or first_prompt
        last_assistant = t_info.get("last_assistant") or ""

        title = (
            st.custom_names.get(cid, "").strip()
            or pty_sname
            or db_title.strip()
            or _read_annotation_title(cid)
            or _distill_smart_title(first_prompt, last_user, bdir, repo_tag)
        )

        # Build crisp 1-2 line summary reflecting CURRENT session context (never stale week-old db_preview!)
        if last_assistant and last_assistant.lower() != title.lower():
            summary = last_assistant
        elif last_user and last_user.lower() != title.lower():
            summary = last_user
        elif clean_prev and clean_prev.lower() != title.lower() and not clean_prev.startswith("http"):
            summary = clean_prev
        elif first_prompt:
            summary = first_prompt
        else:
            summary = f"{step_count} steps in {repo_tag}"

        lmt_ts = max(
            parse_iso_ts(lmt_str),
            float(t_info.get("last_ts") or 0.0),
            float(h_info.get("last_ts") or 0.0),
        )
        first_ts = float(t_info.get("first_ts") or h_info.get("first_ts") or lmt_ts)
        if first_ts <= 0 or first_ts > lmt_ts:
            first_ts = lmt_ts
        duration_sec = max(0.0, lmt_ts - first_ts)

        traces = [
            ToolTrace(
                call=tr.get("call", ""),
                sub=tr.get("sub", ""),
                sub_kind=tr.get("sub_kind", "info"),
                diff_del=tr.get("diff_del", ""),
                diff_add=tr.get("diff_add", ""),
            )
            for tr in t_info.get("traces", [])
            if isinstance(tr, dict) and tr.get("call")
        ]

        is_disabled = cid in st.disabled
        is_boot = (cid in st.boot_enabled) and not is_disabled

        is_live = mux_live is not None
        p_question = str(t_info.get("pending_question") or "")
        p_kind = str(t_info.get("question_kind") or "")
        p_opts = list(t_info.get("question_options") or [])
        # Pending tool-approval warning only applies if that session is actually live right now
        if p_kind == "approval" and not is_live:
            p_question = ""
            p_kind = ""
            p_opts = []

        now_ts = time.time()
        sub_cnt_a, sub_hl_a, sub_mt_a, sub_dirty = _check_agy_active_subagents(cid, tp, cache, now_ts)
        if sub_dirty:
            cache_dirty = True
        if sub_mt_a > lmt_ts:
            lmt_ts = sub_mt_a
        in_flight = bool(t_info.get("turn_in_flight"))
        agy_running = ("RUNNING" in (agy_status or "")) and (is_live or (now_ts - lmt_ts) < 600.0)
        recent_activity = (now_ts - lmt_ts) < 35.0
        is_thinking = bool(
            agy_running or (is_live and in_flight and recent_activity) or (sub_cnt_a > 0 and (is_live or (now_ts - sub_mt_a) < 120.0))
        )
        last_u_ts = float(t_info.get("last_user_ts") or 0.0)
        h_last_ts = float(h_info.get("last_ts") or 0.0)
        engaged_ts = max(float(st.engaged_ts.get(cid, 0.0)), last_u_ts, h_last_ts)
        if engaged_ts <= 0:
            engaged_ts = lmt_ts
        turn_elapsed = max(0.0, (now_ts if is_thinking else lmt_ts) - last_u_ts) if last_u_ts > 0 else duration_sec
        a_headline = str(t_info.get("thinking_headline") or "")
        if sub_cnt_a > 0:
            sub_tag_a = f"[{sub_cnt_a} subagent{'s' if sub_cnt_a > 1 else ''}]"
            a_headline = f"{sub_tag_a} {sub_hl_a or a_headline or 'Working…'}".strip()

        sessions.append(
            SessionRecord(
                conversation_id=cid,
                title=title,
                summary=summary,
                workspace=ws,
                repo_tag=repo_tag,
                model_tag=shorten_model(str(t_info.get("model") or "")),
                step_count=step_count,
                tokens=int(t_info.get("tokens") or 0),
                last_modified_ts=lmt_ts,
                first_created_ts=first_ts,
                duration_sec=duration_sec,
                agy_status=agy_status,
                parent_id=parent_id,
                last_user=last_user or "—",
                last_assistant=last_assistant or ("Running tool actions…" if traces else "—"),
                tool_traces=traces,
                disabled=is_disabled,
                boot_enabled=is_boot,
                is_live=is_live,
                mux_backend=mux_live.backend if mux_live else "",
                mux_name=mux_live.mux_name if mux_live else f"agy-{cid[:8]}",
                mux_tty=mux_live.tty if mux_live else "",
                mux_attached=mux_live.attached if mux_live else False,
                pending_question=p_question,
                question_options=p_opts,
                question_kind=p_kind,
                is_thinking=is_thinking,
                thinking_headline=a_headline,
                thinking_snippet=str(t_info.get("thinking_snippet") or ""),
                active_turn_elapsed=turn_elapsed,
                provider="agy",
                transcript_path=str(tp),
                last_engaged_ts=engaged_ts,
                pinned_slot=st.pinned_slots.get(cid, -1),
                active_subagents=sub_cnt_a,
                subagent_headline=sub_hl_a,
            )
        )
        if len(sessions) >= limit:
            break

    # Merge recent Claude Code (`~/.claude/projects/*/*.jsonl`), OpenAI Codex (`~/.codex/sessions/...`), & Pi (`~/.pi/agent/sessions/...`) sessions!
    # Isolate each provider loader so a malformed transcript in one harness can NEVER crash `ags` startup!
    seen_cids = {s.conversation_id for s in sessions}
    try:
        claude_sessions, claude_dirty = _load_claude_sessions(limit=limit, st=st, live=live, cache=cache)
        if claude_dirty:
            cache_dirty = True
        for cs in claude_sessions:
            if cs.conversation_id not in seen_cids:
                sessions.append(cs)
                seen_cids.add(cs.conversation_id)
    except Exception:
        pass

    try:
        codex_sessions, codex_dirty = _load_codex_sessions(
            limit=limit, st=st, live=live, cache=cache, include_ephemeral=include_ephemeral
        )
        if codex_dirty:
            cache_dirty = True
        for cxs in codex_sessions:
            if cxs.conversation_id not in seen_cids:
                sessions.append(cxs)
                seen_cids.add(cxs.conversation_id)
    except Exception:
        pass

    try:
        pi_sessions, pi_dirty = _load_pi_sessions(
            limit=limit, st=st, live=live, cache=cache, include_ephemeral=include_ephemeral
        )
        if pi_dirty:
            cache_dirty = True
        for pis in pi_sessions:
            if pis.conversation_id not in seen_cids:
                sessions.append(pis)
                seen_cids.add(pis.conversation_id)
    except Exception:
        pass

    # Materialize any freshly forked or newly created live sessions (`agy` `/fork`, `ags new`, etc.)
    # that have not yet written a summary row into `conversation_summaries.db`!
    seen_shorts = {s.short_id for s in sessions}
    tabs_dir = AGY_DIR / "ags_tabs"
    for l_key, lm in live.items():
        eff_cid = (lm.full_id or lm.short_id or l_key).strip()
        eff_short = short_session_key(eff_cid)
        if not eff_cid or eff_cid in seen_cids or eff_short in seen_shorts:
            continue
        meta_md: dict[str, Any] = {}
        for cand_k in (eff_short, lm.short_id, l_key):
            if not cand_k:
                continue
            mp = tabs_dir / f"{cand_k}.json"
            if mp.is_file():
                try:
                    meta_md = json.loads(mp.read_text(encoding="utf-8"))
                    break
                except (OSError, ValueError):
                    pass
        if not meta_md and lm.backend not in ("pty", "agy", "codex", "pi"):
            continue

        prov_m = str(
            meta_md.get("provider")
            or (
                "claude"
                if lm.backend == "claude"
                else ("codex" if lm.backend == "codex" else ("pi" if lm.backend == "pi" else "agy"))
            )
        )
        ws_m = str(
            st.workspaces.get(eff_cid)
            or meta_md.get("workspace")
            or rev_last_convs.get(eff_cid)
            or DEFAULT_WORKSPACE
        )
        if not os.path.isdir(ws_m):
            ws_m = DEFAULT_WORKSPACE
        home = os.path.expanduser("~")
        repo_m = "~" if ws_m.rstrip("/") == home.rstrip("/") else (os.path.basename(ws_m.rstrip("/")) or "developer")
        t_live: dict[str, Any] = {}
        tp_live = BRAIN_DIR / eff_cid / ".system_generated" / "logs" / "transcript.jsonl"
        tp_mtime = 0.0
        if prov_m == "agy" and len(eff_cid) >= 16 and tp_live.is_file():
            try:
                tp_mtime = tp_live.stat().st_mtime
                t_live = parse_transcript_fast(tp_live)
            except OSError:
                t_live = {}
        started_m = float(meta_md.get("started_at") or tp_mtime or time.time())
        p_out = float(meta_md.get("last_out_ts") or 0.0)
        p_in = float(meta_md.get("last_in_ts") or 0.0)
        parent_cid_m = str(meta_md.get("parent_cid") or "").strip()

        parent_rec = (
            next(
                (
                    ps
                    for ps in sessions
                    if ps.conversation_id == parent_cid_m or (parent_cid_m and ps.short_id == short_session_key(parent_cid_m))
                ),
                None,
            )
            if parent_cid_m
            else None
        )

        last_u_m = str(t_live.get("last_user") or "")
        last_a_m = str(t_live.get("last_assistant") or "")
        model_m = shorten_model(str(t_live.get("model") or "")) if t_live.get("model") else ""
        tokens_m = int(t_live.get("tokens") or 0)
        steps_m = 1

        if not last_u_m and parent_rec is not None:
            last_u_m = parent_rec.last_user
            last_a_m = parent_rec.last_assistant
            model_m = model_m or parent_rec.model_tag
            tokens_m = tokens_m or parent_rec.tokens
            steps_m = max(1, parent_rec.step_count)
        elif not last_u_m:
            last_u_m = "New interactive terminal session"
            last_a_m = f"Ready in {repo_m} — press Enter to chat"
            model_m = model_m or prov_m

        title_m = (
            st.custom_names.get(eff_cid, "").strip()
            or str(meta_md.get("title") or "").strip()
            or lm.session_name.strip()
            or (f"{parent_rec.title} (fork)" if parent_rec else f"New {prov_m} Session ({eff_cid[:8]})")
        )
        mod_ts = max(started_m, p_out, float(t_live.get("last_ts") or 0.0))
        eng_ts = max(started_m, p_in, float(st.engaged_ts.get(eff_cid, 0.0)))

        sessions.append(
            SessionRecord(
                conversation_id=eff_cid,
                title=title_m,
                summary=last_a_m if last_a_m and last_a_m != "—" else last_u_m,
                workspace=ws_m,
                repo_tag=repo_m,
                model_tag=model_m or prov_m,
                step_count=steps_m,
                tokens=tokens_m,
                last_modified_ts=mod_ts,
                first_created_ts=started_m,
                duration_sec=max(0.0, mod_ts - started_m),
                agy_status="RUNNING",
                parent_id=parent_cid_m,
                last_user=last_u_m,
                last_assistant=last_a_m,
                disabled=eff_cid in st.disabled,
                boot_enabled=(eff_cid in st.boot_enabled) and (eff_cid not in st.disabled),
                is_live=True,
                mux_backend=lm.backend,
                mux_name=lm.mux_name,
                mux_tty=lm.tty,
                mux_attached=lm.attached,
                is_thinking=bool(meta_md.get("busy")),
                thinking_headline=str(t_live.get("thinking_headline") or ""),
                thinking_snippet=str(t_live.get("thinking_snippet") or ""),
                provider=prov_m,
                transcript_path=str(tp_live) if tp_live.is_file() else (parent_rec.transcript_path if parent_rec else ""),
                last_engaged_ts=eng_ts,
                pinned_slot=st.pinned_slots.get(eff_cid, -1),
            )
        )
        seen_cids.add(eff_cid)
        seen_shorts.add(eff_short)

    # Sort dynamically by latest chat engaged with first (with pinned chats always retained)
    sessions.sort(
        key=lambda s: (
            1 if s.conversation_id in st.pinned_slots else 0,
            s.last_engaged_ts,
            s.last_modified_ts,
        ),
        reverse=True,
    )
    if len(sessions) > limit + 16:
        sessions = sessions[: limit + 16]
    # Now sort dynamic baseline strictly by last_engaged_ts descending, then apply pin-in-place slots!
    sessions.sort(key=lambda s: (s.last_engaged_ts, s.last_modified_ts), reverse=True)

    # First-time sensible boot_enabled initialization from working set + top active sessions
    if not st.boot_initialized and sessions:
        seed_ids: list[str] = []
        if WORKING_SET_PATH.exists():
            try:
                ws_ids = json.loads(WORKING_SET_PATH.read_text(encoding="utf-8"))
                if isinstance(ws_ids, list):
                    seed_ids.extend(str(x) for x in ws_ids if isinstance(x, str))
            except (OSError, ValueError):
                pass
        session_by_id = {s.conversation_id: s for s in sessions}
        for sid in seed_ids:
            if sid in session_by_id and not session_by_id[sid].disabled:
                st.boot_enabled.add(sid)
        for s in sessions[:4]:
            if len(st.boot_enabled) >= 4:
                break
            if not s.disabled and s.step_count >= 4:
                st.boot_enabled.add(s.conversation_id)
        st.boot_initialized = True
        st.save()
        for s in sessions:
            s.boot_enabled = (s.conversation_id in st.boot_enabled) and not s.disabled

    # First-time seen_ts initialization: recent completed tasks (<=24h) start GREEN ("completed");
    # older sessions (>24h) start BLUE ("idle").
    now_init = time.time()
    state_dirty = False
    if (not st.seen_initialized or not st.seen_v2_initialized) and sessions:
        for s in sessions:
            age_s = now_init - max(float(s.last_modified_ts or 0.0), float(s.last_engaged_ts or 0.0))
            recent_finish = age_s <= IDLE_TIMEOUT_SEC and not (s.sending_prompt or s.is_thinking)
            if not recent_finish:
                st.seen_ts[s.conversation_id] = max(float(st.seen_ts.get(s.conversation_id, 0.0)), s.last_modified_ts)
        st.seen_initialized = True
        st.seen_v2_initialized = True
        state_dirty = True

    for s in sessions:
        s.pinned_slot = st.pinned_slots.get(s.conversation_id, -1)
        lm_s = live.get(s.short_id) or live.get(s.conversation_id[:8])
        s.auto_approve = (
            (s.conversation_id in st.auto_approve)
            or (s.short_id in st.auto_approve)
            or bool(lm_s and getattr(lm_s, "auto_approve", False))
        )
        pty_wait = bool(s.is_live and lm_s and getattr(lm_s, "waiting_decision", False))
        q_wait = bool(s.is_live and s.pending_question and s.question_kind in ("tool", "approval"))
        s.needs_decision = bool((pty_wait or q_wait) and not s.disabled)
        if s.needs_decision:
            det_txt = str(getattr(lm_s, "decision_text", "") or "").strip() if (pty_wait and lm_s) else ""
            s.decision_prompt = det_txt or s.pending_question or "Waiting for your decision"
            if s.active_subagents == 0 and not s.sending_prompt:
                s.is_thinking = False
        else:
            s.decision_prompt = ""

        if (s.sending_prompt or s.is_thinking) and s.conversation_id in st.seen_ts:
            seen_prev = float(st.seen_ts.get(s.conversation_id, 0.0))
            latest_act = max(float(s.last_modified_ts or 0.0), float(s.last_engaged_ts or 0.0))
            if s.sending_prompt or latest_act > seen_prev + 0.5:
                # Clear prior acknowledgement when genuine new activity starts so completion turns GREEN
                st.seen_ts.pop(s.conversation_id, None)
                state_dirty = True
        s.is_archived, s.archive_reason = compute_archive_status(s, st, now_ts=now_init)
        s.session_state = compute_session_state(s, st, now_ts=now_init)

    sessions = arrange_sessions_with_pins(sessions, st.pinned_slots, st.manual_order)

    if state_dirty:
        st.save()

    if cache_dirty:
        _save_cache(cache)

    return sessions, st


IDLE_TIMEOUT_SEC = 24 * 3600.0      # 24 hours without user engagement/activity (or opened & clicked away) -> Blue IDLE
ARCHIVE_TIMEOUT_SEC = 72 * 3600.0   # 72 hours inactive -> automatically lives in the Archive (unless pinned!)


def compute_archive_status(
    s: SessionRecord, st: AgsState, now_ts: float | None = None
) -> tuple[bool, str]:
    """Determine if `s` belongs in the Archive Vault and why ('manual' | '72h' | '').

    Rules:
      1. Pinned sessions NEVER go into the Archive — ever.
      2. If unpinned, the session immediately becomes eligible again (either via `st.archived` or >72h inactivity).
      3. Actively thinking / sending_prompt sessions stay on the main Board until finished.
      4. Manually killed/archived sessions (`s.conversation_id in st.archived` or legacy `st.disabled`) live in Archive.
      5. Any unpinned session inactive (no user prompt/engagement and no reply) for >72 hours lives in Archive.
    """
    cid = s.conversation_id
    is_pinned = (s.pinned_slot >= 0) or (cid in st.pinned_slots)
    if is_pinned:
        return False, ""
    if s.sending_prompt or s.is_thinking:
        return False, ""
    if cid in st.archived or cid in st.disabled:
        return True, "manual"

    now_val = time.time() if now_ts is None else now_ts
    last_activity = max(
        float(s.last_engaged_ts or 0.0),
        float(s.last_modified_ts or 0.0),
        float(st.engaged_ts.get(cid, 0.0)),
    )
    if last_activity > 0 and (now_val - last_activity) > ARCHIVE_TIMEOUT_SEC:
        return True, "72h"
    return False, ""


def compute_session_state(s: SessionRecord, st: AgsState, now_ts: float | None = None) -> str:
    """Return status following the 24-hour + click-away review rule:
      - 'busy'      (yellow/orange): WIP / thinking / running a turn
      - 'completed' (green)        : live session with a completed response (<24h) not yet opened-and-dismissed
      - 'idle'      (blue)         : live session not engaged/active in 24h, OR opened while green and clicked away without engaging
      - 'closed'    (muted gray)   : closed historical session (<72h)
      - 'archived'  (dim vault)    : killed & archived OR >72h inactive unpinned session
      - 'disabled'  (dim)          : legacy disabled alias
    """
    is_arch, _reason = compute_archive_status(s, st, now_ts=now_ts)
    s.is_archived = is_arch
    s.archive_reason = _reason
    if is_arch and not s.is_live:
        return "archived"
    if s.disabled:
        return "disabled"
    if s.sending_prompt or s.is_thinking:
        return "busy"
    if not s.is_live:
        return "closed"

    now_val = time.time() if now_ts is None else now_ts
    last_activity = max(float(s.last_modified_ts or 0.0), float(s.last_engaged_ts or 0.0))
    eng_ts = float(s.last_engaged_ts or 0.0)
    if last_activity <= 0 or (now_val - last_activity) > IDLE_TIMEOUT_SEC:
        return "idle"
    if eng_ts > 0 and (now_val - eng_ts) > IDLE_TIMEOUT_SEC and (now_val - float(s.last_modified_ts or 0.0)) > IDLE_TIMEOUT_SEC:
        return "idle"

    seen_at = float(st.seen_ts.get(s.conversation_id, 0.0))
    if seen_at >= last_activity - 0.5:
        return "idle"
    return "completed"


def session_sort_activity_ts(s: SessionRecord) -> float:
    """Return settled 'last active / engaged with' timestamp for smooth recency sorting.

    While a background session is actively streaming mid-turn (`is_thinking` / `sending_prompt`),
    anchors to turn-start / user-engagement timestamp so two concurrently busy chats never swap
    positions every 0.5s; once the turn completes, settles immediately to `max(last_engaged_ts, last_modified_ts)`.
    """
    eng = float(s.last_engaged_ts or 0.0)
    mod = float(s.last_modified_ts or 0.0)
    if s.is_thinking or s.sending_prompt:
        turn_start = max(0.0, mod - max(0.0, float(s.active_turn_elapsed or 0.0)))
        return max(eng, turn_start)
    return max(eng, mod)


def _apply_manual_order_to_unpinned(
    unpinned: list[SessionRecord], manual_order: list[str] | None
) -> list[SessionRecord]:
    """Honor explicit user session reordering while letting brand-new sessions appear at the top."""
    if not manual_order or len(unpinned) < 2:
        return unpinned
    rank_map = {cid: idx for idx, cid in enumerate(manual_order)}
    known = [s for s in unpinned if s.conversation_id in rank_map]
    if len(known) < 2:
        return unpinned
    fresh = [s for s in unpinned if s.conversation_id not in rank_map]
    known.sort(key=lambda s: rank_map[s.conversation_id])
    return fresh + known


def arrange_stage_queue_sessions(
    sessions: list[SessionRecord],
    anchor_cid: str = "",
    known_live_cids: set[str] | None = None,
    manual_order: list[str] | None = None,
) -> list[SessionRecord]:
    """Order Highlight View's Left Queue by pinned/manual order + last active/engaged (below `★ TOP` if starred)."""
    if not sessions:
        return []
    known_set = known_live_cids or set()
    pinned_in_stage = sorted(
        [s for s in sessions if s.pinned_slot >= 0],
        key=lambda s: (s.pinned_slot, s.conversation_id),
    )
    unpinned_in_stage = sorted(
        [s for s in sessions if s.pinned_slot < 0],
        key=lambda s: (
            1 if (s.is_live or s.sending_prompt or s.is_thinking or s.conversation_id in known_set) else 0,
            session_sort_activity_ts(s),
            float(s.first_created_ts or 0.0),
            s.conversation_id,
        ),
        reverse=True,
    )
    unpinned_in_stage = _apply_manual_order_to_unpinned(unpinned_in_stage, manual_order)
    sorted_queue = pinned_in_stage + unpinned_in_stage
    if anchor_cid and len(sorted_queue) >= 2:
        anc_short = short_session_key(anchor_cid)
        anc_idx = next(
            (
                i
                for i, s in enumerate(sorted_queue)
                if s.conversation_id == anchor_cid or s.short_id == anc_short
            ),
            -1,
        )
        if anc_idx > 0:
            anc_sess = sorted_queue.pop(anc_idx)
            sorted_queue.insert(0, anc_sess)
    return sorted_queue


def arrange_sessions_with_pins(
    sessions: list[SessionRecord],
    pinned_slots: dict[str, int],
    manual_order: list[str] | None = None,
) -> list[SessionRecord]:
    """Place pinned sessions sequentially in fixed slots Pin #1..#M on the Overview Board; sort unpinned by manual_order / last active."""
    if not sessions:
        return []
    dynamic_sorted = sorted(
        sessions,
        key=lambda s: (
            1 if s.is_live else 0,
            session_sort_activity_ts(s),
            float(s.first_created_ts or 0.0),
            s.conversation_id,
        ),
        reverse=True,
    )
    if not pinned_slots:
        for s in dynamic_sorted:
            s.pinned_slot = -1
        return _apply_manual_order_to_unpinned(dynamic_sorted, manual_order)

    pinned_list = [s for s in dynamic_sorted if s.conversation_id in pinned_slots]
    unpinned_list = [s for s in dynamic_sorted if s.conversation_id not in pinned_slots]

    pinned_list.sort(key=lambda s: (int(pinned_slots[s.conversation_id]), s.conversation_id))
    for seq_idx, s in enumerate(pinned_list):
        s.pinned_slot = seq_idx
    for s in unpinned_list:
        s.pinned_slot = -1

    unpinned_list = _apply_manual_order_to_unpinned(unpinned_list, manual_order)
    return pinned_list + unpinned_list


def build_agy_fork_seed(
    parent: SessionRecord, extra_instruction: str = "", target_provider: str = ""
) -> str:
    """Build a crisp context-preserving fork/handoff prompt across `agy`, `claude`, and `codex`."""
    eff_target = (target_provider or parent.provider or "agy").strip()
    is_cross = eff_target != parent.provider
    events = load_stage_feed(
        parent.conversation_id,
        max_events=22 if is_cross else 14,
        provider=parent.provider,
        transcript_path=parent.transcript_path,
    )
    recent_lines: list[str] = []
    take_n = 14 if is_cross else 10
    char_cap = 460 if is_cross else 360
    for ev in events[-take_n:]:
        if ev.kind == "user" and ev.text:
            recent_lines.append(f"- User: {ev.text[:char_cap]}")
        elif ev.kind == "assistant" and ev.text:
            flat = " ".join(ev.text.splitlines())[: char_cap + 60]
            recent_lines.append(f"- Assistant ({parent.provider}): {flat}")
        elif ev.kind == "tool" and ev.tool:
            sub_s = f" -> {ev.tool.sub}" if ev.tool.sub else ""
            recent_lines.append(f"- Tool: {ev.tool.call}{sub_s}")

    tp_hint = (
        f"\nParent raw transcript on disk (read if deeper history is needed): {parent.transcript_path}"
        if parent.transcript_path
        else ""
    )
    history_block = (
        "\n".join(recent_lines)
        if recent_lines
        else f"- Last prompt: {parent.last_user}\n- Last reply: {parent.last_assistant}"
    )
    task_tail = (
        f"\n\nNew direction for this fork:\n{extra_instruction.strip()}"
        if extra_instruction.strip()
        else "\n\nAcknowledge briefly in 1 sentence that this forked session is ready with the context above, then wait for my next instruction."
    )
    header_line = (
        f"Cross-provider fork handoff from {parent.provider} conversation '{parent.title}' ({parent.conversation_id}) into {eff_target} in {parent.workspace}."
        if is_cross
        else f"This is a forked branch of conversation '{parent.title}' ({parent.conversation_id}) in {parent.workspace}."
    )
    return (
        f"{header_line}{tp_hint}\n"
        f"Summary so far: {parent.summary[:420]}\n"
        f"Recent exchange context:\n{history_block}"
        f"{task_tail}"
    )


def find_session_by_query(sessions: list[SessionRecord], query: str) -> SessionRecord | None:
    q = query.strip().lower()
    if not q:
        return None
    if q.startswith("agy-"):
        q = q[4:]
    # 1. Exact ID, short_id, or prefix match
    for s in sessions:
        if s.conversation_id.lower().startswith(q) or s.short_id.lower().startswith(q):
            return s
    # 2. Exact title match
    for s in sessions:
        if s.title.lower() == q:
            return s
    # 3. Substring match on title or repo
    for s in sessions:
        if q in s.title.lower() or q in s.repo_tag.lower():
            return s
    return None


_STAGE_FEED_CACHE: dict[str, tuple[int, int, list[StageEvent]]] = {}
_CLAUDE_TRANSCRIPT_PATH_CACHE: dict[str, str] = {}
_CODEX_TRANSCRIPT_PATH_CACHE: dict[str, str] = {}
_PI_TRANSCRIPT_PATH_CACHE: dict[str, str] = {}


def get_transcript_file_sig(conversation_id: str, provider: str = "agy") -> tuple[str, int, int]:
    """Return `(transcript_path_str, st_mtime_ns, st_size)` in <10µs for live scrollback cache invalidation."""
    cid = (conversation_id or "").strip()
    if len(cid) < (8 if provider == "pi" else 12) or cid.startswith(("new", "frk")):
        return "", 0, 0
    if provider == "pi":
        cached_pi = _PI_TRANSCRIPT_PATH_CACHE.get(cid, "")
        tp_pi = Path(cached_pi) if cached_pi else None
        if tp_pi is None or not tp_pi.is_file():
            tp_pi = None
            pi_sdir = _pi_sessions_dir()
            if pi_sdir.is_dir():
                for cand_p in pi_sdir.rglob(f"*{cid}*.jsonl"):
                    tp_pi = cand_p
                    _PI_TRANSCRIPT_PATH_CACHE[cid] = str(cand_p)
                    break
        if tp_pi is None:
            return "", 0, 0
        try:
            st_pi = tp_pi.stat()
            return str(tp_pi), st_pi.st_mtime_ns, st_pi.st_size
        except OSError:
            return "", 0, 0
    if provider == "claude":
        cached_p = _CLAUDE_TRANSCRIPT_PATH_CACHE.get(cid, "")
        tp = Path(cached_p) if cached_p else None
        if tp is None or not tp.is_file():
            tp = None
            if CLAUDE_DIR.is_dir():
                for cand_p in CLAUDE_DIR.glob(f"projects/*/{cid}.jsonl"):
                    tp = cand_p
                    _CLAUDE_TRANSCRIPT_PATH_CACHE[cid] = str(cand_p)
                    break
        if tp is None:
            return "", 0, 0
        try:
            st = tp.stat()
            return str(tp), st.st_mtime_ns, st.st_size
        except OSError:
            return "", 0, 0

    if provider == "codex":
        cached_cx = _CODEX_TRANSCRIPT_PATH_CACHE.get(cid, "")
        tp_cx = Path(cached_cx) if cached_cx else None
        if tp_cx is None or not tp_cx.is_file():
            tp_cx = None
            codex_dir = _codex_home_dir()
            if codex_dir.is_dir():
                dbs = sorted(codex_dir.glob("state_*.sqlite"))
                if dbs:
                    try:
                        con = sqlite3.connect(f"file:{dbs[-1]}?mode=ro", uri=True, timeout=0.4)
                        row = con.execute("SELECT rollout_path FROM threads WHERE id = ? LIMIT 1", (cid,)).fetchone()
                        con.close()
                        if row and row[0] and Path(str(row[0])).is_file():
                            tp_cx = Path(str(row[0]))
                    except sqlite3.Error:
                        pass
                if tp_cx is None:
                    for sub_d in ("sessions", "archived_sessions"):
                        sd = codex_dir / sub_d
                        if sd.is_dir():
                            for cand_p in sd.rglob(f"*{cid}.jsonl"):
                                tp_cx = cand_p
                                break
                        if tp_cx is not None:
                            break
                if tp_cx is not None:
                    _CODEX_TRANSCRIPT_PATH_CACHE[cid] = str(tp_cx)
        if tp_cx is None:
            return "", 0, 0
        try:
            st = tp_cx.stat()
            return str(tp_cx), st.st_mtime_ns, st.st_size
        except OSError:
            return "", 0, 0

    base_logs = BRAIN_DIR / cid / ".system_generated" / "logs"
    for fname in ("transcript_full.jsonl", "transcript.jsonl"):
        tp = base_logs / fname
        try:
            st = tp.stat()
            if st.st_size > 0:
                return str(tp), st.st_mtime_ns, st.st_size
        except OSError:
            continue
    return "", 0, 0


def _format_md_link_for_stage(m: re.Match[str]) -> str:
    lbl = m.group(1).strip()
    url = m.group(2).strip()
    if url.startswith("file:///"):
        raw_p = url[len("file://") :]
        frag = ""
        if "#" in raw_p:
            raw_p, raw_frag = raw_p.split("#", 1)
            m_ln = re.match(r"^L(\d+)(?:-L?(\d+))?$", raw_frag)
            if m_ln:
                frag = f":{m_ln.group(1)}-{m_ln.group(2)}" if m_ln.group(2) else f":{m_ln.group(1)}"
        home_s = str(Path.home())
        if raw_p.startswith(home_s + "/"):
            disp_p = "~/" + raw_p[len(home_s) + 1 :]
        else:
            disp_p = raw_p
        return f"`{disp_p}{frag}`"
    return lbl


_MD_LINK_FULL_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")


def _strip_italics_outside_code(line: str) -> str:
    parts = line.split("`")
    for idx in range(0, len(parts), 2):
        parts[idx] = re.sub(r"(?<![*\w])\*([^*\n]+)\*(?![*\w])", r"\1", parts[idx])
    return "`".join(parts)


def _clean_stage_markdown(raw: str) -> str:
    """Keep multi-line structure, indentation, and markdown tables matching native `agy` terminal style."""
    if not raw:
        return ""
    text = _MD_LINK_FULL_RE.sub(_format_md_link_for_stage, raw)
    text = _STAGE_STRIP_BLOCKS_RE.sub("", text)
    out_lines: list[str] = []
    in_code = False
    for ln in text.splitlines():
        s = ln.rstrip()
        if s.strip().startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            out_lines.append("    " + s)
            continue
        st = s.strip()
        if not st or st.startswith("---"):
            if out_lines and out_lines[-1] != "":
                out_lines.append("")
            continue
        # Skip markdown table separator rows (`|---|---|`) while keeping actual `| col | col |` data rows!
        if st.startswith("|") and re.match(r"^\|[\s:|-]+\|?$", st):
            continue
        if re.match(r"^#{1,6}\s+", st):
            hdr_txt = re.sub(r"^#{1,6}\s+", "", st).replace("**", "").replace("__", "")
            hdr_txt = _strip_italics_outside_code(hdr_txt).replace("`", "")
            if out_lines and out_lines[-1] != "":
                out_lines.append("")
            out_lines.append("§HDR§ " + hdr_txt)
            continue
        lead_ws = " " * min(12, len(s) - len(s.lstrip(" ")))
        body_clean = st.replace("**", "").replace("__", "")
        body_clean = re.sub(r"^[-*]\s+", "• ", body_clean)
        body_clean = _strip_italics_outside_code(body_clean)
        out_lines.append(lead_ws + body_clean)
    while out_lines and out_lines[-1] == "":
        out_lines.pop()
    return "\n".join(out_lines)


def _load_claude_stage_feed(tp: Path, max_events: int = 180) -> list[StageEvent]:
    read_bytes = 8388608 if max_events > 50 else 393216
    try:
        sz = tp.stat().st_size
        with tp.open("rb") as fp:
            if sz <= read_bytes:
                rows = _parse_json_lines(fp.read(), skip_first_partial=False)
            else:
                fp.seek(max(0, sz - read_bytes))
                rows = _parse_json_lines(fp.read(read_bytes), skip_first_partial=True)
    except OSError:
        return []

    res_map: dict[str, tuple[str, bool]] = {}
    for row in rows:
        if row.get("type") == "user":
            mc = (row.get("message") or {}).get("content")
            if isinstance(mc, list):
                for b in mc:
                    if isinstance(b, dict) and b.get("type") == "tool_result":
                        tid = str(b.get("tool_use_id") or "")
                        rc = b.get("content")
                        rc_str = (
                            " ".join(str(x.get("text") or "") for x in rc if isinstance(x, dict))
                            if isinstance(rc, list)
                            else str(rc or "")
                        )
                        if tid:
                            res_map[tid] = (rc_str, bool(b.get("is_error")))

    events: list[StageEvent] = []
    for row in rows:
        rtype = row.get("type")
        ts = parse_iso_ts(str(row.get("timestamp") or ""))
        if rtype == "user" and not row.get("isMeta"):
            mc = (row.get("message") or {}).get("content")
            u_txt = ""
            if isinstance(mc, str):
                u_txt = clean_user_multiline(mc)
            elif isinstance(mc, list):
                has_tr = any(isinstance(b, dict) and b.get("type") == "tool_result" for b in mc)
                txts = [str(b.get("text") or "") for b in mc if isinstance(b, dict) and b.get("type") == "text"]
                if txts and not has_tr:
                    u_txt = clean_user_multiline("\n".join(txts))
            if u_txt and not u_txt.startswith(("<local-command", "<command-name")):
                events.append(StageEvent(kind="user", text=u_txt, ts=ts))
        elif rtype == "assistant":
            msg = row.get("message") if isinstance(row.get("message"), dict) else {}
            blocks = msg.get("content") if isinstance(msg.get("content"), list) else []
            for b in blocks:
                if not isinstance(b, dict):
                    continue
                bt = b.get("type")
                if bt == "thinking":
                    th = clean_assistant_text(str(b.get("thinking") or ""))
                    if th:
                        events.append(StageEvent(kind="thinking", text=th[:340], ts=ts))
                elif bt == "tool_use":
                    tr, _, _ = _format_claude_tool(b, res_map)
                    events.append(StageEvent(kind="tool", tool=tr, ts=ts))
                elif bt == "text":
                    md = _clean_stage_markdown(str(b.get("text") or ""))
                    if md:
                        events.append(StageEvent(kind="assistant", text=md, ts=ts))
    return events[-max_events:]


def _load_codex_stage_feed(tp: Path, max_events: int = 180) -> list[StageEvent]:
    read_bytes = 8388608 if max_events > 50 else 393216
    try:
        sz = tp.stat().st_size
        with tp.open("rb") as fp:
            if sz <= read_bytes:
                rows = _parse_json_lines(fp.read(), skip_first_partial=False)
            else:
                fp.seek(max(0, sz - read_bytes))
                rows = _parse_json_lines(fp.read(read_bytes), skip_first_partial=True)
    except OSError:
        return []

    out_map: dict[str, Any] = {}
    for row in rows:
        if row.get("type") == "response_item":
            pay = row.get("payload") if isinstance(row.get("payload"), dict) else {}
            if pay.get("type") in ("function_call_output", "custom_tool_call_output"):
                cid_o = str(pay.get("call_id") or "")
                if cid_o:
                    out_map[cid_o] = pay.get("output")

    events: list[StageEvent] = []
    has_response_items = any(r.get("type") == "response_item" for r in rows)

    for row in rows:
        rtype = row.get("type")
        pay = row.get("payload") if isinstance(row.get("payload"), dict) else {}
        ts = parse_iso_ts(str(row.get("timestamp") or ""))

        if rtype == "response_item":
            ipt = str(pay.get("type") or "")
            if ipt == "message":
                role = str(pay.get("role") or "")
                if role == "user":
                    u_txt = _extract_codex_user_parts(pay.get("content"), multiline=True)
                    if u_txt:
                        events.append(StageEvent(kind="user", text=u_txt, ts=ts))
                elif role == "assistant":
                    cnt = pay.get("content")
                    txts: list[str] = []
                    if isinstance(cnt, list):
                        for b in cnt:
                            if isinstance(b, dict) and b.get("type") in ("output_text", "text", "Text"):
                                bt = str(b.get("text") or "").strip()
                                if bt:
                                    txts.append(bt)
                    elif isinstance(cnt, str) and cnt.strip():
                        txts.append(cnt.strip())
                    if txts:
                        md = _clean_stage_markdown("\n".join(txts))
                        if md:
                            events.append(StageEvent(kind="assistant", text=md, ts=ts))
            elif ipt == "reasoning":
                summ = pay.get("summary")
                if isinstance(summ, list):
                    stxts = [str(s.get("text") or "") for s in summ if isinstance(s, dict) and s.get("text")]
                    th = clean_assistant_text(" ".join(stxts))
                    if th:
                        events.append(StageEvent(kind="thinking", text=th[:340], ts=ts))
            elif ipt in ("function_call", "custom_tool_call", "local_shell_call", "web_search_call"):
                if str(pay.get("name") or "") != "update_plan":
                    tr, _, _ = _format_codex_tool(pay, out_map)
                    events.append(StageEvent(kind="tool", tool=tr, ts=ts))
        elif rtype == "event_msg" and not has_response_items:
            ept = str(pay.get("type") or "")
            if ept == "user_message":
                u_txt = clean_user_multiline(str(pay.get("message") or ""))
                if u_txt and not _is_codex_injected_context(u_txt):
                    events.append(StageEvent(kind="user", text=u_txt, ts=ts))
            elif ept == "agent_reasoning":
                th = clean_assistant_text(str(pay.get("text") or ""))
                if th:
                    events.append(StageEvent(kind="thinking", text=th[:340], ts=ts))
            elif ept == "agent_message":
                md = _clean_stage_markdown(str(pay.get("message") or ""))
                if md:
                    events.append(StageEvent(kind="assistant", text=md, ts=ts))
    return events[-max_events:]


def _load_pi_stage_feed(tp: Path, max_events: int = 180) -> list[StageEvent]:
    read_bytes = 8388608 if max_events > 50 else 393216
    try:
        sz = tp.stat().st_size
        with tp.open("rb") as fp:
            if sz <= read_bytes:
                rows = _parse_json_lines(fp.read(), skip_first_partial=False)
            else:
                fp.seek(max(0, sz - read_bytes))
                rows = _parse_json_lines(fp.read(read_bytes), skip_first_partial=True)
    except OSError:
        return []

    res_map: dict[str, tuple[str, bool]] = {}
    for row in rows:
        if row.get("type") == "message":
            msg = row.get("message") if isinstance(row.get("message"), dict) else {}
            if msg.get("role") == "toolResult":
                tid = str(msg.get("toolCallId") or "")
                if tid:
                    res_map[tid] = (_extract_pi_text_parts(msg.get("content"), multiline=True), bool(msg.get("isError")))

    events: list[StageEvent] = []
    for row in rows:
        if row.get("type") != "message":
            continue
        ts = parse_iso_ts(str(row.get("timestamp") or ""))
        msg = row.get("message") if isinstance(row.get("message"), dict) else {}
        role = str(msg.get("role") or "")
        if role == "user":
            u_txt = _extract_pi_text_parts(msg.get("content"), multiline=True)
            if u_txt:
                events.append(StageEvent(kind="user", text=u_txt, ts=ts))
        elif role == "assistant":
            blocks = msg.get("content") if isinstance(msg.get("content"), list) else []
            for b in blocks:
                if not isinstance(b, dict):
                    continue
                bt = b.get("type")
                if bt == "thinking":
                    th = clean_assistant_text(str(b.get("thinking") or ""))
                    if th:
                        events.append(StageEvent(kind="thinking", text=th[:340], ts=ts))
                elif bt == "toolCall":
                    tr, _ = _format_pi_tool(b, res_map)
                    events.append(StageEvent(kind="tool", tool=tr, ts=ts))
                elif bt == "text":
                    md = _clean_stage_markdown(str(b.get("text") or ""))
                    if md:
                        events.append(StageEvent(kind="assistant", text=md, ts=ts))
    return events[-max_events:]


def load_stage_feed(
    conversation_id: str,
    max_events: int = 180,
    provider: str = "agy",
    transcript_path: str = "",
) -> list[StageEvent]:
    """Load full untruncated conversation + tool stream for Center Stage & deep terminal scrollback."""
    if not transcript_path and provider in ("claude", "codex", "pi"):
        sig_p, _, _ = get_transcript_file_sig(conversation_id, provider=provider)
        transcript_path = sig_p
    tp = Path(transcript_path) if transcript_path else (
        BRAIN_DIR / conversation_id / ".system_generated" / "logs" / "transcript.jsonl"
    )
    if provider not in ("claude", "codex", "pi") and max_events > 30:
        tp_full = tp.with_name("transcript_full.jsonl")
        if tp_full.is_file():
            tp = tp_full
    try:
        st = tp.stat()
    except OSError:
        return []
    if st.st_size <= 0:
        return []

    cache_key = f"{provider}:{conversation_id}:{max_events}:{tp.name}"
    cached = _STAGE_FEED_CACHE.get(cache_key)
    if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return cached[2]

    if provider == "claude":
        try:
            trimmed = _load_claude_stage_feed(tp, max_events=max_events)
        except Exception:
            trimmed = []
        if len(_STAGE_FEED_CACHE) > 24:
            _STAGE_FEED_CACHE.clear()
        _STAGE_FEED_CACHE[cache_key] = (st.st_mtime_ns, st.st_size, trimmed)
        return trimmed

    if provider == "codex":
        try:
            trimmed = _load_codex_stage_feed(tp, max_events=max_events)
        except Exception:
            trimmed = []
        if len(_STAGE_FEED_CACHE) > 24:
            _STAGE_FEED_CACHE.clear()
        _STAGE_FEED_CACHE[cache_key] = (st.st_mtime_ns, st.st_size, trimmed)
        return trimmed

    if provider == "pi":
        try:
            trimmed = _load_pi_stage_feed(tp, max_events=max_events)
        except Exception:
            trimmed = []
        if len(_STAGE_FEED_CACHE) > 24:
            _STAGE_FEED_CACHE.clear()
        _STAGE_FEED_CACHE[cache_key] = (st.st_mtime_ns, st.st_size, trimmed)
        return trimmed

    # Byte-prefiltered scan across up to 28 MB of transcript_full.jsonl (~22ms in C, zero <truncated> holes):
    # collect candidate raw lines first, slice to needed tail BEFORE json.loads, and skip multi-MB GENERIC blobs!
    read_bytes = 29360128 if max_events > 50 else 393216
    raw_candidates: list[tuple[bool, bytes]] = []
    try:
        with tp.open("rb") as fp:
            if st.st_size > read_bytes:
                fp.seek(max(0, st.st_size - read_bytes))
                fp.readline()  # discard partial first line
            prev_was_planner = False
            for raw_ln in fp:
                if b'"USER_INPUT"' in raw_ln or b'"PLANNER_RESPONSE"' in raw_ln:
                    raw_candidates.append((True, raw_ln))
                    prev_was_planner = b'"tool_calls"' in raw_ln
                elif prev_was_planner and b'"GENERIC"' in raw_ln:
                    raw_candidates.append((False, raw_ln if len(raw_ln) <= 8192 else b""))
    except OSError:
        return []

    keep_raw = max(120, max_events * 2)
    if len(raw_candidates) > keep_raw:
        raw_candidates = raw_candidates[-keep_raw:]

    steps: list[dict[str, Any]] = []
    for is_main, raw_ln in raw_candidates:
        if not is_main:
            if raw_ln:
                try:
                    g_obj = json.loads(raw_ln.decode("utf-8", errors="replace"))
                    if isinstance(g_obj, dict):
                        steps.append(g_obj)
                        continue
                except ValueError:
                    pass
            steps.append({"type": "GENERIC"})
            continue
        try:
            obj = json.loads(raw_ln.decode("utf-8", errors="replace"))
        except ValueError:
            continue
        if isinstance(obj, dict):
            steps.append(obj)

    events: list[StageEvent] = []
    n_steps = len(steps)
    for idx, step in enumerate(steps):
        stype = step.get("type")
        ts = parse_iso_ts(str(step.get("created_at") or ""))

        if stype == "USER_INPUT":
            raw_u = str(step.get("content") or "")
            if "not actually sent by the user" in raw_u:
                continue
            cleaned_u = clean_user_multiline(raw_u)
            if cleaned_u:
                events.append(StageEvent(kind="user", text=cleaned_u, ts=ts))

        elif stype == "PLANNER_RESPONSE":
            # Only show intermediate thinking blocks for the most recent ~30 steps so deep history stays crisp & readable
            if idx >= n_steps - 30:
                raw_th = str(step.get("thinking") or "").strip()
                if raw_th:
                    th_clean = clean_assistant_text(raw_th)
                    if th_clean:
                        events.append(StageEvent(kind="thinking", text=th_clean[:340], ts=ts))

            tcs = step.get("tool_calls")
            if isinstance(tcs, list) and tcs:
                generic_cursor = idx + 1
                for tc in tcs:
                    if not isinstance(tc, dict):
                        continue
                    tc_name = str(tc.get("name") or "")
                    res_step: dict[str, Any] | None = None
                    if generic_cursor < len(steps) and steps[generic_cursor].get("type") == "GENERIC":
                        res_step = steps[generic_cursor]
                        generic_cursor += 1
                    if tc_name in ("update_steps", "todo_write"):
                        continue
                    trace, _ = _format_tool_trace(tc, res_step)
                    events.append(StageEvent(kind="tool", tool=trace, ts=ts))

            raw_ans = str(step.get("content") or "").strip()
            if raw_ans:
                md_clean = _clean_stage_markdown(raw_ans)
                if md_clean:
                    events.append(StageEvent(kind="assistant", text=md_clean, ts=ts))

    trimmed = events[-max_events:]
    if len(_STAGE_FEED_CACHE) > 24:
        _STAGE_FEED_CACHE.clear()
    _STAGE_FEED_CACHE[cache_key] = (st.st_mtime_ns, st.st_size, trimmed)
    return trimmed
