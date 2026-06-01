#!/usr/bin/env python3
"""TaskLight POC — floating traffic light for QoderWork AI dialog state.

Tails ~/.qoderwork/audit/audit.jsonl and reflects pending dialogs as:
  green  — idle / AI working / AI done
  yellow — normal user-confirmation popup pending
  red    — dangerous action / dangerous popup / Stop:DETECTED_ISSUES

Run: python3 tasklight.py
Drag the lamp to reposition. Right-click to quit.
"""

import atexit
import datetime
import json
import os
import socket
import sqlite3
import subprocess
import threading
import time
import tkinter as tk
import urllib.request
from pathlib import Path

AUDIT_LOG = Path.home() / ".qoderwork" / "audit" / "audit.jsonl"
QODERWORK_DB = Path.home() / "Library/Application Support/QoderWork/data/agents.db"
QODERWORK_MCP_SOCK = "/tmp/qoderwork-mcp.sock"

# Unix socket where Claude Code hooks connect to ask for a user decision.
TASKLIGHT_SOCK = "/tmp/tasklight.sock"
CC_HOOK_SCRIPT = Path(__file__).resolve().parent / "tasklight_hook.py"
CC_SETTINGS = Path.home() / ".claude" / "settings.json"

DANGER_KEYWORDS = [
    "删除", "不可恢复", "格式化", "危险", "覆盖",
    "force", "sudo", "rm -rf", "drop ", "truncate",
]

DETECTED_RED_ACTIONS = {
    "DETECTED_FATAL",
    "DETECTED_REVERSE_SHELL",
    "DETECTED_CRED_THEFT",
    "DETECTED_EXFIL",
}

PENDING_TTL = 60 * 60  # seconds — drop pending entries older than this
DEBUG = True

# ── IntelliJ IDEA Aone Copilot native confirm dialogs (Swing DialogWrapper) ──
# These are AX-reachable top-level windows. Title -> allow-button candidates.
# Deny is "取消" for both. Buttons expose no AXPress action, so we click their
# center coordinates. (JCEF HTML diff approvals are AX-opaque and not covered.)
IDEA_CONFIRM_TITLES = {
    "命令安全确认": ["允许执行"],   # CommandSecurityConfirmDialog
    "工具执行确认": ["执行"],       # ToolExecutionConfirmDialog
}
IDEA_DENY_DESCS = ["取消"]
IDEA_PROCS = ["idea", "pycharm"]  # all JetBrains IDEs with Aone Copilot
IDEA_POLL_INTERVAL = 0.6  # seconds

# ── DingTalk Real / 悟空 (com.dingtalk.real, process DingTalkReal) ──
# Its AI-agent UI is a WebView but Electron exposes it to AX, and the confirm
# buttons DO have AXPress — so this is pure-AX two-way, no coordinate clicks.
WUKONG_PROC = "DingTalkReal"
WUKONG_ALLOW_BTNS = ["确认并继续", "允许执行", "允许", "确认"]  # AXPress targets
WUKONG_DENY_BTNS = ["跳过", "取消", "拒绝"]
# A confirm is pending iff a known confirm button or this banner is present.
WUKONG_CONFIRM_BTNS = ["确认并继续", "允许执行"]
WUKONG_BANNERS = ["悟空将在你回复后", "我需要确认"]
WUKONG_POLL_INTERVAL = 0.8  # seconds

# ── JCEF CDP (Chrome DevTools Protocol) for Aone Copilot WebView ──
CDP_PORTS = {"idea": 9224, "pycharm": 9225}
CDP_POLL_INTERVAL = 1.5  # seconds


def log(*a):
    if DEBUG:
        print("[tasklight]", *a, flush=True)


def parse_ts(s: str) -> float:
    try:
        return datetime.datetime.strptime(s, "%Y-%m-%d %H:%M:%S").timestamp()
    except Exception:
        return time.time()


def is_danger_text(text: str) -> bool:
    if not text:
        return False
    low = text.lower()
    return any(kw in text or kw.lower() in low for kw in DANGER_KEYWORDS)


CDP_COOLDOWN = 8  # seconds — suppress re-detection after user clicks


class StateMachine:
    def __init__(self):
        self.pending = {}    # tool_use_id -> {"level", "msg", "ts"}
        self.stop_red = {}   # session_id -> {"msg", "ts"}
        self.cooldowns = {}  # key -> expiry timestamp
        self.lock = threading.Lock()
        self.bridge = None   # set after HookBridge is created

    def feed(self, evt: dict):
        ev = evt.get("hook_event_name")
        action = evt.get("_action", "") or ""
        sid = evt.get("session_id", "") or ""
        tid = evt.get("tool_use_id", "") or ""
        ts = parse_ts(evt.get("_timestamp", ""))

        stale_cc = []  # perm-cc keys to release via bridge after lock

        with self.lock:
            if ev == "PreToolUse":
                tool = evt.get("tool_name", "")
                if action in DETECTED_RED_ACTIONS:
                    cmd = (evt.get("tool_input") or {}).get("command", "") or ""
                    key = tid or f"red-{ts}-{action}"
                    self.pending[key] = {
                        "level": "red",
                        "msg": f"[{action}] {cmd[:140]}",
                        "ts": ts,
                        "session_id": sid,
                        "tool_use_id": tid,
                        "options": [],
                        "kind": "detected",
                    }
                    log("RED queued:", action, cmd[:80])
                elif tool == "AskUserQuestion":
                    qs = (evt.get("tool_input") or {}).get("questions", []) or []
                    text = " | ".join((q.get("question") or "") for q in qs)
                    qmeta = [
                        {
                            "header": q.get("header", ""),
                            "options": [o.get("label", "") for o in (q.get("options") or [])],
                        }
                        for q in qs
                    ]
                    first_opts = qmeta[0]["options"] if qmeta else []
                    level = "red" if is_danger_text(text) else "yellow"
                    key = tid or f"ask-{ts}"
                    suffix = f"  [{' / '.join(first_opts)}]" if first_opts else ""
                    self.pending[key] = {
                        "level": level,
                        "msg": text[:200] + suffix,
                        "ts": ts,
                        "session_id": sid,
                        "tool_use_id": tid,
                        "options": first_opts,
                        "questions_meta": qmeta,
                        "kind": "ask",
                    }
                    log(f"{level.upper()} popup:", text[:80])

            elif ev in ("PostToolUse", "PostToolUseFailure"):
                if tid and tid in self.pending:
                    log("clear pending:", tid[:16], "->", self.pending[tid]["level"])
                    del self.pending[tid]
                # Clear perm-cc entries from the same session. PermissionRequest
                # hook input lacks tool_use_id, so match by session_id instead.
                # Within a session Claude Code runs tools sequentially, so a
                # PostToolUse means the pending permission was already resolved.
                if sid:
                    stale_cc = [k for k, v in self.pending.items()
                                if v.get("kind") == "perm-cc"
                                and v.get("session_id") == sid]
                    for k in stale_cc:
                        log("clear perm-cc via PostToolUse (session):", k[:16])
                        del self.pending[k]

            elif ev == "Stop":
                if action == "DETECTED_ISSUES":
                    self.stop_red[sid] = {
                        "msg": "Stop blocked: security issues detected",
                        "ts": ts,
                    }
                    log("RED Stop:DETECTED_ISSUES", sid[:8])
                else:
                    if sid in self.stop_red:
                        log("clear stop_red:", sid[:8])
                    self.stop_red.pop(sid, None)
                # Turn ended — clear any lingering perm-cc for this session
                if sid:
                    more = [k for k, v in self.pending.items()
                            if v.get("kind") == "perm-cc"
                            and v.get("session_id") == sid]
                    for k in more:
                        log("clear perm-cc via Stop:", k[:16])
                        del self.pending[k]
                    stale_cc.extend(more)

            elif ev == "Notification" and evt.get("notification_type") == "result":
                self.stop_red.pop(sid, None)

            elif ev == "SessionEnd":
                self.stop_red.pop(sid, None)
                if sid:
                    more = [k for k, v in self.pending.items()
                            if v.get("kind") == "perm-cc"
                            and v.get("session_id") == sid]
                    for k in more:
                        log("clear perm-cc via SessionEnd:", k[:16])
                        del self.pending[k]
                    stale_cc.extend(more)

            self._gc()

        # Signal bridge outside lock to release waiting hook threads
        if stale_cc and self.bridge:
            for k in stale_cc:
                self.bridge.respond(k, "__stale__")

    def _gc(self):
        now = time.time()
        for k in [k for k, v in self.pending.items() if now - v["ts"] > PENDING_TTL]:
            del self.pending[k]
        for k in [k for k, v in self.stop_red.items() if now - v["ts"] > PENDING_TTL]:
            del self.stop_red[k]

    def snapshot(self):
        """Return (level, items). items carry full popup metadata, red-first."""
        with self.lock:
            self._gc()

            def to_item(v, lvl):
                return {
                    "level": lvl,
                    "msg": v.get("msg", ""),
                    "session_id": v.get("session_id", ""),
                    "tool_use_id": v.get("tool_use_id", ""),
                    "options": v.get("options", []),
                    "questions_meta": v.get("questions_meta", []),
                    "kind": v.get("kind", ""),
                    "hook_key": v.get("hook_key", ""),
                    "idea_title": v.get("idea_title", ""),
                    "idea_proc": v.get("idea_proc", "idea"),
                    "cdp_port": v.get("cdp_port", 0),
                    "cdp_page_id": v.get("cdp_page_id", ""),
                    "cdp_ws_url": v.get("cdp_ws_url", ""),
                    "cdp_kind": v.get("cdp_kind", ""),
                }

            items = []
            items.extend(to_item(v, "red")
                         for v in self.pending.values() if v["level"] == "red")
            items.extend({"level": "red", "msg": v["msg"],
                          "session_id": "", "tool_use_id": "",
                          "options": [], "questions_meta": [], "kind": "stop"}
                         for v in self.stop_red.values())
            items.extend(to_item(v, "yellow")
                         for v in self.pending.values() if v["level"] == "yellow")
            if any(i["level"] == "red" for i in items):
                level = "red"
            elif items:
                level = "yellow"
            else:
                level = "green"
            return level, items


class HookBridge:
    """Tracks live Claude Code hook connections waiting for user decisions."""

    def __init__(self):
        self.waiters = {}   # key -> (threading.Event, decision_holder dict)
        self.lock = threading.Lock()

    def register(self, key):
        ev = threading.Event()
        holder = {}
        with self.lock:
            self.waiters[key] = (ev, holder)
        return ev, holder

    def unregister(self, key):
        with self.lock:
            self.waiters.pop(key, None)

    def respond(self, key, behavior):
        with self.lock:
            entry = self.waiters.get(key)
        if entry is None:
            return False
        ev, holder = entry
        holder["behavior"] = behavior
        ev.set()
        return True


def _summarize_tool_input(tool_name, tool_input):
    if not isinstance(tool_input, dict):
        return str(tool_input)[:120]
    for k in ("command", "file_path", "path", "url", "query"):
        v = tool_input.get(k)
        if isinstance(v, str) and v:
            return v[:160]
    try:
        return json.dumps(tool_input, ensure_ascii=False)[:160]
    except Exception:
        return str(tool_input)[:160]


def _classify_cc_severity(tool_name, tool_input):
    """Return 'red' for sensitive Claude Code tool calls, else 'yellow'."""
    if not isinstance(tool_input, dict):
        return "yellow"
    if tool_name == "Bash":
        cmd = tool_input.get("command", "") or ""
        if is_danger_text(cmd):
            return "red"
        # narrow extra patterns specific to bash
        for p in ("rm -rf /", "rm -rf ~", ":(){:|:&};:", "mkfs.", "dd if=", "> /dev/sd"):
            if p in cmd:
                return "red"
    if tool_name in ("Write", "Edit", "MultiEdit"):
        fp = tool_input.get("file_path", "") or ""
        for p in (".ssh/", ".aws/credentials", ".env", "/etc/", "id_rsa", "id_ed25519"):
            if p in fp:
                return "red"
    return "yellow"


def _handle_hook_conn(conn, state, bridge):
    """Handle one Claude Code hook connection: read request, register pending,
    block until user clicks, then send back decision JSON."""
    try:
        conn.settimeout(180)
        buf = b""
        while b"\n" not in buf:
            chunk = conn.recv(8192)
            if not chunk:
                return
            buf += chunk
            if len(buf) > 1024 * 1024:
                log("hook conn: oversized request, dropping")
                return
        try:
            req = json.loads(buf.split(b"\n", 1)[0])
        except Exception as e:
            log("hook conn: bad json:", e)
            return

        hook_input = req.get("input") or {}
        hook_pid = req.get("pid", 0)
        sid = hook_input.get("session_id", "") or ""
        tid = hook_input.get("tool_use_id", "") or ""
        tool_name = hook_input.get("tool_name", "") or "?"
        tool_input = hook_input.get("tool_input", {}) or {}
        summary = _summarize_tool_input(tool_name, tool_input)
        level = _classify_cc_severity(tool_name, tool_input)
        key = tid or f"cc-{int(time.time() * 1000)}-{id(conn) & 0xffff:04x}"

        # A new PermissionRequest from the same session means the previous
        # one was resolved by the user in the CLI (Claude Code tools run
        # sequentially). Clear stale perm-cc entries for this session and
        # signal their hook threads to exit.
        if sid:
            with state.lock:
                stale = [k for k, v in state.pending.items()
                         if v.get("kind") == "perm-cc"
                         and v.get("session_id") == sid]
                for sk in stale:
                    log(f"clear stale perm-cc (same session): {sk[:16]}")
                    del state.pending[sk]
            for sk in stale:
                bridge.respond(sk, "__stale__")

        ev, holder = bridge.register(key)

        entry = {
            "level": level,
            "msg": f"[CC:{tool_name}] {summary}",
            "ts": time.time(),
            "session_id": sid,
            "tool_use_id": tid,
            "options": ["allow", "deny"],
            "questions_meta": [],
            "kind": "perm-cc",
            "hook_key": key,
        }
        with state.lock:
            state.pending[key] = entry
        log(f"{level.upper()} CC perm: {tool_name} {summary[:60]}")

        # Block until user clicks (TaskLight or CLI). Hook detects CLI
        # resolution via transcript growth and disconnects the socket.
        got = False
        while True:
            got = ev.wait(timeout=0.3)
            if got:
                break
            # Check socket disconnect
            try:
                conn.setblocking(False)
                peek = conn.recv(1, socket.MSG_PEEK)
                conn.setblocking(True)
                if not peek:
                    log(f"CC perm: client disconnected (key={key[:12]})")
                    break
            except BlockingIOError:
                conn.setblocking(True)
            except (ConnectionResetError, BrokenPipeError, OSError):
                log(f"CC perm: client disconnected (key={key[:12]})")
                break
            except Exception:
                log(f"CC perm: conn check error (key={key[:12]})")
                break
            # Check if hook process was killed
            if hook_pid:
                try:
                    os.kill(hook_pid, 0)
                except OSError:
                    log(f"CC perm: hook process {hook_pid} dead (key={key[:12]})")
                    break

        with state.lock:
            state.pending.pop(key, None)
        bridge.unregister(key)

        if got and "behavior" in holder:
            try:
                conn.sendall((json.dumps({"behavior": holder["behavior"]}) + "\n").encode())
                log(f"CC perm: sent {holder['behavior']} to hook (key={key[:12]})")
            except Exception as e:
                log("hook conn: send response failed:", e)
        else:
            log(f"CC perm: resolved elsewhere / timed out (key={key[:12]})")
    finally:
        try:
            conn.close()
        except Exception:
            pass


def hook_server_loop(state, bridge):
    """Listen on TASKLIGHT_SOCK for incoming Claude Code hook connections."""
    try:
        if os.path.exists(TASKLIGHT_SOCK):
            os.unlink(TASKLIGHT_SOCK)
    except Exception:
        pass
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        srv.bind(TASKLIGHT_SOCK)
        os.chmod(TASKLIGHT_SOCK, 0o600)
        srv.listen(16)
    except Exception as e:
        log(f"hook server: failed to bind {TASKLIGHT_SOCK}: {e}")
        return
    atexit.register(lambda: _try_unlink(TASKLIGHT_SOCK))
    log(f"hook server: listening on {TASKLIGHT_SOCK}")

    while True:
        try:
            conn, _ = srv.accept()
        except Exception as e:
            log("hook accept error:", e)
            time.sleep(0.5)
            continue
        threading.Thread(
            target=_handle_hook_conn,
            args=(conn, state, bridge),
            daemon=True,
        ).start()


def _try_unlink(p):
    try:
        os.unlink(p)
    except Exception:
        pass


def cc_hook_installed():
    """Check whether ~/.claude/settings.json already has our hook wired in."""
    if not CC_SETTINGS.exists():
        return False
    try:
        cfg = json.loads(CC_SETTINGS.read_text())
    except Exception:
        return False
    needle = str(CC_HOOK_SCRIPT)
    for ev in ("PermissionRequest", "PreToolUse"):
        for grp in cfg.get("hooks", {}).get(ev, []):
            for h in grp.get("hooks", []):
                if needle in (h.get("command") or ""):
                    return True
    return False


def print_cc_install_banner():
    if cc_hook_installed():
        log("Claude Code hook already installed.")
        return
    print(
        "\n"
        "============================================================\n"
        "  Enable Claude Code support — add this to ~/.claude/settings.json:\n"
        "\n"
        '  "hooks": {\n'
        '    "PermissionRequest": [{\n'
        '      "hooks": [{\n'
        '        "type": "command",\n'
        f'        "command": "/usr/bin/env python3 {CC_HOOK_SCRIPT}",\n'
        '        "timeout": 180\n'
        '      }]\n'
        '    }]\n'
        '  }\n'
        "\n"
        "  (Merge with any existing hooks entry. Hook is fail-open: if\n"
        "  tasklight is off, Claude Code falls back to its normal TTY prompt.)\n"
        "============================================================\n",
        flush=True,
    )


def session_to_chat_id(session_id: str):
    """Look up chat_id from QoderWork's local SQLite by session_id."""
    if not session_id or not QODERWORK_DB.exists():
        return None
    try:
        # read-only mode; do not interfere with QoderWork's writes
        with sqlite3.connect(f"file:{QODERWORK_DB}?mode=ro", uri=True, timeout=2) as db:
            row = db.execute(
                "SELECT chat_id FROM sub_chats WHERE session_id=? LIMIT 1",
                (session_id,),
            ).fetchone()
            return row[0] if row else None
    except Exception as e:
        log("db lookup failed:", e)
        return None


def mcp_call(tool_name: str, args: dict, timeout: float = 5.0):
    """One-shot MCP unix-socket call. Returns the tools/call response dict or None."""
    sock = None
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect(QODERWORK_MCP_SOCK)

        def send(req):
            sock.sendall((json.dumps(req) + "\n").encode())

        send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"protocolVersion": "2024-11-05",
                         "capabilities": {},
                         "clientInfo": {"name": "tasklight", "version": "0.1"}}})
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
              "params": {"name": tool_name, "arguments": args}})

        buf = b""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                chunk = sock.recv(8192)
                if not chunk:
                    break
                buf += chunk
                for line in buf.split(b"\n"):
                    s = line.strip()
                    if not s:
                        continue
                    try:
                        d = json.loads(s)
                        if d.get("id") == 2:
                            return d
                    except Exception:
                        pass
            except socket.timeout:
                break
        return None
    except Exception as e:
        log("mcp_call failed:", e)
        return None
    finally:
        if sock:
            try:
                sock.close()
            except Exception:
                pass


def tail_loop(state: StateMachine):
    while not AUDIT_LOG.exists():
        log("waiting for audit log:", AUDIT_LOG)
        time.sleep(2)

    # Replay everything once so we pick up popups that were already pending.
    inode = AUDIT_LOG.stat().st_ino
    pos = 0
    with open(AUDIT_LOG, "r") as f:
        replayed = 0
        for line in f:
            try:
                state.feed(json.loads(line))
                replayed += 1
            except Exception:
                pass
        pos = f.tell()
        log(f"replayed {replayed} historical events; tailing from pos={pos}")

    while True:
        try:
            stat = AUDIT_LOG.stat()
            if stat.st_ino != inode or stat.st_size < pos:
                log("log rotated/truncated; restarting tail")
                inode = stat.st_ino
                pos = 0
            with open(AUDIT_LOG, "r") as f:
                f.seek(pos)
                while True:
                    line = f.readline()
                    if not line:
                        pos = f.tell()
                        break
                    if not line.endswith("\n"):
                        # partial — back up, retry next tick
                        break
                    pos = f.tell()
                    try:
                        state.feed(json.loads(line))
                    except Exception as e:
                        log("parse fail:", e)
        except FileNotFoundError:
            time.sleep(2)
            continue
        time.sleep(0.5)


def _run_osascript(script: str, timeout: float = 8.0):
    """Run an AppleScript, return stdout str or None on error/timeout."""
    try:
        p = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True, text=True, timeout=timeout,
        )
        if p.returncode != 0:
            err = (p.stderr or "").strip()
            if err:
                log("osascript err:", err[:160])
            return None
        return p.stdout
    except subprocess.TimeoutExpired:
        log("osascript timed out")
        return None
    except Exception as e:
        log("osascript failed:", e)
        return None


# AppleScript: enumerate IDEA windows, emit one line per matching confirm
# dialog as  WIN|<title>|<all static-text + text-area values joined by ¦>
_IDEA_DETECT_TITLES = "{" + ", ".join(
    '"' + t + '"' for t in IDEA_CONFIRM_TITLES) + "}"
_IDEA_PROC_LIST = "{" + ", ".join('"' + p + '"' for p in IDEA_PROCS) + "}"
_IDEA_DETECT_SCRIPT = '''
on run
    set wanted to ''' + _IDEA_DETECT_TITLES + '''
    set procNames to ''' + _IDEA_PROC_LIST + '''
    set out to ""
    tell application "System Events"
        repeat with pname in procNames
            try
                if exists process pname then
                    set p to process pname
                    repeat with w in windows of p
                        set wn to ""
                        try
                            set wn to name of w
                        end try
                        if wn is in wanted then
                            set txt to my collectText(w, 0)
                            set out to out & "WIN|" & pname & "|" & wn & "|" & txt & linefeed
                        end if
                    end repeat
                end if
            end try
        end repeat
    end tell
    return out
end run

on collectText(e, depth)
    set s to ""
    tell application "System Events"
        set rl to ""
        try
            set rl to role of e
        end try
        if rl is "AXStaticText" or rl is "AXTextArea" or rl is "AXTextField" then
            set v to ""
            try
                set v to value of e as text
            end try
            if v is "" then
                try
                    set v to name of e as text
                end try
            end if
            if v is not "" then set s to s & v & " ¦ "
        end if
        if depth < 12 then
            try
                repeat with k in (UI elements of e)
                    set s to s & my collectText(k, depth + 1)
                end repeat
            end try
        end if
    end tell
    return s
end collectText
'''


def _idea_get_button_pos(proc_name: str, title: str, descs):
    """Get the center coordinates of the first matching button in a JetBrains
    IDE confirm dialog. Returns (cx, cy) or None."""
    desc_list = "{" + ", ".join('"' + d + '"' for d in descs) + "}"
    script = '''
on run
    set wanted to ''' + desc_list + '''
    tell application "System Events"
        if not (exists process "''' + proc_name + '''") then return "no-proc"
        set p to process "''' + proc_name + '''"
        set w to (first window of p whose name is "''' + title + '''")
        set b to my findBtn(w, wanted, 0)
        if b is missing value then return "no-btn"
        set pos to position of b
        set sz to size of b
        set cx to (item 1 of pos) + ((item 1 of sz) / 2)
        set cy to (item 2 of pos) + ((item 2 of sz) / 2)
        return ((cx as integer) as text) & "," & ((cy as integer) as text)
    end tell
end run

on findBtn(e, wanted, depth)
    tell application "System Events"
        set rl to ""
        try
            set rl to role of e
        end try
        if rl is "AXButton" then
            set ds to ""
            try
                set ds to description of e as text
            end try
            if ds is in wanted then return e
        end if
        if depth < 12 then
            try
                repeat with k in (UI elements of e)
                    set r to my findBtn(k, wanted, depth + 1)
                    if r is not missing value then return r
                end repeat
            end try
        end if
    end tell
    return missing value
end findBtn
'''
    out = _run_osascript(script, timeout=8.0)
    if out is None:
        return None
    res = out.strip()
    if "," not in res:
        log(f"IDEA get_pos [{title}] {descs} -> {res}")
        return None
    try:
        cx, cy = res.split(",", 1)
        return int(cx), int(cy)
    except Exception:
        log(f"IDEA get_pos parse error: {res}")
        return None


def _cg_click(x: int, y: int):
    """Perform a real mouse click at (x, y) using Quartz CGEvents."""
    try:
        from Quartz import (CGEventCreateMouseEvent, CGEventPost,
                            kCGEventLeftMouseDown, kCGEventLeftMouseUp,
                            kCGHIDEventTap, CGPointMake)
        point = CGPointMake(float(x), float(y))
        down = CGEventCreateMouseEvent(None, kCGEventLeftMouseDown, point, 0)
        up = CGEventCreateMouseEvent(None, kCGEventLeftMouseUp, point, 0)
        CGEventPost(kCGHIDEventTap, down)
        time.sleep(0.05)
        CGEventPost(kCGHIDEventTap, up)
        return True
    except Exception as e:
        log(f"CGEvent click failed: {e}")
        return False


def _idea_click_button(proc_name: str, title: str, descs):
    """Click the first matching button in a JetBrains IDE confirm dialog.
    Uses Quartz CGEvent for a real mouse click (Swing buttons lack AXPress)."""
    pos = _idea_get_button_pos(proc_name, title, descs)
    if pos is None:
        return False
    cx, cy = pos
    log(f"IDEA click [{proc_name}:{title}] {descs} at ({cx},{cy})")
    ok = _cg_click(cx, cy)
    log(f"  -> {'ok' if ok else 'failed'}")
    return ok


def idea_ax_loop(state: StateMachine):
    """Poll for IDEA Aone Copilot confirm dialogs and mirror them as
    kind='perm-idea' pending cards (non-blocking; the real dialog stays open
    until the user clicks here or in IDEA directly)."""
    ax_fail_count = 0
    while True:
        time.sleep(IDEA_POLL_INTERVAL)
        out = _run_osascript(_IDEA_DETECT_SCRIPT, timeout=8.0)
        if out is None:
            ax_fail_count += 1
            if ax_fail_count >= 5:
                with state.lock:
                    for key in [k for k, v in state.pending.items()
                                if v.get("kind") == "perm-idea"]:
                        log(f"clear stale IDEA perm (AX unreachable): {key}")
                        del state.pending[key]
            continue
        ax_fail_count = 0
        seen = {}
        for line in out.splitlines():
            if not line.startswith("WIN|"):
                continue
            parts = line.split("|", 3)
            if len(parts) < 4:
                continue
            proc = parts[1].strip()
            title = parts[2].strip()
            body = parts[3].replace(" ¦ ", " ").strip()
            if title not in IDEA_CONFIRM_TITLES:
                continue
            level = "red" if "高风险" in body else "yellow"
            seen[f"{proc}:{title}"] = (proc, level, body, title)

        with state.lock:
            # add/update
            for compound_key, (proc, level, body, title) in seen.items():
                key = f"idea:{compound_key}"
                existing = state.pending.get(key)
                tag = proc.upper()
                msg = f"[{tag}] {body[:200]}" if body else f"[{tag}] {title}"
                if existing is None:
                    state.pending[key] = {
                        "level": level,
                        "msg": msg,
                        "ts": time.time(),
                        "session_id": "",
                        "tool_use_id": "",
                        "options": ["allow", "deny"],
                        "questions_meta": [],
                        "kind": "perm-idea",
                        "idea_title": title,
                        "idea_proc": proc,
                    }
                    log(f"{level.upper()} {tag} perm: {title} {body[:60]}")
                else:
                    existing["level"] = level
                    existing["msg"] = msg
            # remove dialogs that have closed
            seen_keys = {f"idea:{k}" for k in seen}
            for key in [k for k, v in state.pending.items()
                        if v.get("kind") == "perm-idea"
                        and k not in seen_keys]:
                log(f"clear IDEA perm: {state.pending[key].get('idea_title')}")
                del state.pending[key]


# AppleScript: dump DingTalkReal main window as ordered tokens, one per line:
#   T|<static-text>   B|<button-name>
_WUKONG_DETECT_SCRIPT = '''
on run
    set out to ""
    tell application "System Events"
        if not (exists process "''' + WUKONG_PROC + '''") then return ""
        set p to first process whose name is "''' + WUKONG_PROC + '''"
        repeat with w in windows of p
            set out to out & my dump(w, 0)
        end repeat
    end tell
    return out
end run

on dump(e, depth)
    set s to ""
    tell application "System Events"
        set rl to ""
        try
            set rl to role of e
        end try
        if rl is "AXStaticText" then
            set v to ""
            try
                set v to value of e as text
            end try
            if v is "" then
                try
                    set v to name of e as text
                end try
            end if
            if v is not "" and v is not "missing value" then set s to s & "T|" & v & linefeed
        else if rl is "AXButton" then
            set nm to ""
            try
                set nm to name of e as text
            end try
            if nm is not "" and nm is not "missing value" then set s to s & "B|" & nm & linefeed
        end if
        if depth < 16 then
            try
                repeat with k in (UI elements of e)
                    set s to s & my dump(k, depth + 1)
                end repeat
            end try
        end if
    end tell
    return s
end dump
'''


def _wukong_press(wanted):
    """AXPress the first DingTalkReal button whose name contains any of
    <wanted>. Returns True on success."""
    want_list = "{" + ", ".join('"' + w + '"' for w in wanted) + "}"
    script = '''
on run
    set wanted to ''' + want_list + '''
    tell application "System Events"
        if not (exists process "''' + WUKONG_PROC + '''") then return "no-proc"
        set p to first process whose name is "''' + WUKONG_PROC + '''"
        repeat with w in windows of p
            set b to my findBtn(w, wanted, 0)
            if b is not missing value then
                perform action "AXPress" of b
                return "ok"
            end if
        end repeat
    end tell
    return "no-btn"
end run

on findBtn(e, wanted, depth)
    tell application "System Events"
        set rl to ""
        try
            set rl to role of e
        end try
        if rl is "AXButton" then
            set nm to ""
            try
                set nm to name of e as text
            end try
            repeat with wd in wanted
                if nm contains wd then return e
            end repeat
        end if
        if depth < 16 then
            try
                repeat with k in (UI elements of e)
                    set r to my findBtn(k, wanted, depth + 1)
                    if r is not missing value then return r
                end repeat
            end try
        end if
    end tell
    return missing value
end findBtn
'''
    out = _run_osascript(script, timeout=8.0)
    if out is None:
        return False
    res = out.strip()
    log(f"WUKONG press {wanted} -> {res}")
    return res == "ok"


def _wukong_build_msg(tokens):
    """tokens: ordered list of (kind, text) with kind in {'T','B'}.
    Return a concise prompt string for the card."""
    btn_idx = None
    for i, (k, t) in enumerate(tokens):
        if k == "B" and any(b in t for b in WUKONG_ALLOW_BTNS + WUKONG_DENY_BTNS):
            btn_idx = i
            break
    if btn_idx is None:
        btn_idx = len(tokens)
    # nearest preceding question-like static text
    q_idx = None
    for i in range(btn_idx - 1, -1, -1):
        k, t = tokens[i]
        if k == "T" and ("?" in t or "？" in t):
            q_idx = i
            break
    if q_idx is None:
        for i in range(btn_idx - 1, -1, -1):
            k, t = tokens[i]
            if k == "T" and any(m in t for m in WUKONG_BANNERS):
                q_idx = i
                break
    if q_idx is None:
        return "待确认"
    parts = [t for k, t in tokens[q_idx:btn_idx] if k == "T"]
    return " ".join(parts)[:200] or "待确认"


def wukong_ax_loop(state: StateMachine):
    """Poll for DingTalk Real / 悟空 agent confirm popups and mirror them as
    kind='perm-wukong' cards (two-way via AXPress on click)."""
    key = "wukong:main"
    while True:
        time.sleep(WUKONG_POLL_INTERVAL)
        out = _run_osascript(_WUKONG_DETECT_SCRIPT, timeout=8.0)
        if out is None:
            continue
        tokens = []
        for line in out.splitlines():
            if line.startswith("T|"):
                tokens.append(("T", line[2:]))
            elif line.startswith("B|"):
                tokens.append(("B", line[2:]))
        has_btn = any(k == "B" and any(b in t for b in WUKONG_CONFIRM_BTNS)
                      for k, t in tokens)
        has_banner = any(k == "T" and any(m in t for m in WUKONG_BANNERS)
                         for k, t in tokens)
        pending = has_btn or has_banner

        with state.lock:
            if pending:
                msg = _wukong_build_msg(tokens)
                level = "red" if is_danger_text(msg) else "yellow"
                existing = state.pending.get(key)
                full = f"[WK] {msg}"
                if existing is None:
                    state.pending[key] = {
                        "level": level,
                        "msg": full,
                        "ts": time.time(),
                        "session_id": "",
                        "tool_use_id": "",
                        "options": ["allow", "deny"],
                        "questions_meta": [],
                        "kind": "perm-wukong",
                    }
                    log(f"{level.upper()} WUKONG perm: {msg[:60]}")
                else:
                    existing["level"] = level
                    existing["msg"] = full
            else:
                if key in state.pending:
                    log("clear WUKONG perm")
                    del state.pending[key]


# ── CDP helpers ──

def _cdp_get_targets(port):
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/json/list", timeout=3
        ) as resp:
            return json.loads(resp.read())
    except Exception:
        return []


def _cdp_evaluate(ws_url, expression, timeout=5.0):
    import asyncio
    from websockets.asyncio.client import connect as ws_connect

    async def _run():
        async with ws_connect(
            ws_url, open_timeout=timeout, close_timeout=2
        ) as ws:
            await ws.send(json.dumps({
                "id": 1,
                "method": "Runtime.evaluate",
                "params": {"expression": expression, "returnByValue": True},
            }))
            deadline = asyncio.get_event_loop().time() + timeout
            while asyncio.get_event_loop().time() < deadline:
                msg = await asyncio.wait_for(
                    ws.recv(), timeout=deadline - asyncio.get_event_loop().time()
                )
                data = json.loads(msg)
                if data.get("id") == 1:
                    result = (data.get("result") or {}).get("result") or {}
                    return result.get("value")
        return None

    try:
        return asyncio.run(_run())
    except Exception as e:
        log(f"cdp_evaluate error: {e}")
        return None


_CDP_DETECT_JS = """
(function() {
    var result = {options: [], hasSubmit: false, question: '', kind: ''};

    // 1) AskUserQuestion: dm-option-item + dm-submit-answers-btn
    var items = document.querySelectorAll('.dm-option-item');
    var visible = Array.from(items).filter(function(el) {
        return el.getBoundingClientRect().width > 0;
    });
    if (visible.length > 0) {
        result.options = visible.map(function(el) { return el.textContent.trim(); });
        var submitBtn = document.querySelector('.dm-submit-answers-btn');
        result.hasSubmit = !!(submitBtn && submitBtn.getBoundingClientRect().width > 0);
        var qEl = document.querySelector('.dm-ask-question-toggle-btn');
        result.question = qEl ? qEl.textContent.trim() : '';
        result.kind = 'ask';
        return JSON.stringify(result);
    }

    // 2) Plan execution confirm: dm-create-plan-actions buttons
    var planBtns = document.querySelectorAll('.dm-create-plan-actions button');
    var visiblePlan = Array.from(planBtns).filter(function(el) {
        return el.getBoundingClientRect().width > 0;
    });
    if (visiblePlan.length > 0) {
        result.options = visiblePlan.map(function(el) { return el.textContent.trim(); });
        result.hasSubmit = true;
        result.question = 'Plan confirmation';
        result.kind = 'plan';
        return JSON.stringify(result);
    }

    return JSON.stringify(result);
})()
"""


def _cdp_detect_ask(port):
    targets = _cdp_get_targets(port)
    results = []
    for t in targets:
        url = t.get("url", "")
        if "copilot" not in url.lower():
            continue
        ws_url = t.get("webSocketDebuggerUrl", "")
        page_id = t.get("id", "")
        if not ws_url or not page_id:
            continue
        val = _cdp_evaluate(ws_url, _CDP_DETECT_JS, timeout=4.0)
        if not val:
            continue
        try:
            info = json.loads(val)
        except Exception:
            continue
        options = info.get("options") or []
        has_submit = info.get("hasSubmit", False)
        cdp_kind = info.get("kind", "")
        if options and has_submit and cdp_kind:
            question = info.get("question", "")
            results.append((page_id, ws_url, options, question, cdp_kind))
    return results


def _cdp_click_plan_btn(ws_url, label):
    """Click a button inside .dm-create-plan-actions by text label."""
    escaped = label.replace("\\", "\\\\").replace("'", "\\'")
    js = f"""
    (function() {{
        var btns = document.querySelectorAll('.dm-create-plan-actions button');
        for (var i = 0; i < btns.length; i++) {{
            if (btns[i].textContent.trim() === '{escaped}') {{
                btns[i].click();
                return 'clicked';
            }}
        }}
        return 'not-found';
    }})()
    """
    r = _cdp_evaluate(ws_url, js, timeout=4.0)
    log(f"cdp plan click '{label}' -> {r}")
    return r == "clicked"


def _cdp_click_option(ws_url, label):
    escaped = label.replace("\\", "\\\\").replace("'", "\\'")
    click_js = f"""
    (function() {{
        var items = document.querySelectorAll('.dm-option-item');
        for (var i = 0; i < items.length; i++) {{
            if (items[i].textContent.trim() === '{escaped}') {{
                items[i].click();
                return 'clicked';
            }}
        }}
        return 'not-found';
    }})()
    """
    r = _cdp_evaluate(ws_url, click_js, timeout=4.0)
    log(f"cdp click option '{label}' -> {r}")
    if r != "clicked":
        return False
    time.sleep(0.3)
    submit_js = """
    (function() {
        var btn = document.querySelector('.dm-submit-answers-btn');
        if (btn) { btn.click(); return 'submitted'; }
        return 'no-submit-btn';
    })()
    """
    r2 = _cdp_evaluate(ws_url, submit_js, timeout=4.0)
    log(f"cdp submit -> {r2}")
    return True


def _cdp_click_other_and_fill(ws_url, text):
    """Click '其他' option, fill in the text input, then submit."""
    click_js = """
    (function() {
        var items = document.querySelectorAll('.dm-option-item');
        for (var i = 0; i < items.length; i++) {
            if (items[i].textContent.trim() === '其他') {
                items[i].click();
                return 'clicked';
            }
        }
        return 'not-found';
    })()
    """
    r = _cdp_evaluate(ws_url, click_js, timeout=4.0)
    log(f"cdp click '其他' -> {r}")
    if r != "clicked":
        return False
    time.sleep(0.4)
    escaped = text.replace("\\", "\\\\").replace("'", "\\'").replace("\n", "\\n")
    fill_js = f"""
    (function() {{
        var el = document.querySelector('textarea.dm-custom-answer-input');
        if (!el || el.getBoundingClientRect().width === 0) return 'no-input';
        var setter = Object.getOwnPropertyDescriptor(
            window.HTMLTextAreaElement.prototype, 'value'
        );
        if (setter && setter.set) {{
            setter.set.call(el, '{escaped}');
        }} else {{
            el.value = '{escaped}';
        }}
        el.dispatchEvent(new Event('input', {{bubbles: true}}));
        el.dispatchEvent(new Event('change', {{bubbles: true}}));
        return 'filled';
    }})()
    """
    r2 = _cdp_evaluate(ws_url, fill_js, timeout=4.0)
    log(f"cdp fill text -> {r2}")
    if r2 != "filled":
        return False
    time.sleep(0.3)
    submit_js = """
    (function() {
        var btn = document.querySelector('.dm-submit-answers-btn');
        if (btn) { btn.click(); return 'submitted'; }
        return 'no-submit-btn';
    })()
    """
    r3 = _cdp_evaluate(ws_url, submit_js, timeout=4.0)
    log(f"cdp submit -> {r3}")
    return True


def idea_cdp_loop(state: StateMachine):
    while True:
        time.sleep(CDP_POLL_INTERVAL)
        all_seen = set()
        for proc_name, port in CDP_PORTS.items():
            try:
                hits = _cdp_detect_ask(port)
            except Exception as e:
                log(f"cdp loop {proc_name}:{port} error: {e}")
                continue
            for page_id, ws_url, options, question, cdp_kind in hits:
                key = f"cdp:{port}:{page_id}"
                all_seen.add(key)
                tag = proc_name.upper()
                msg_text = question if question else "Plan confirmation"
                suffix = f"  [{' / '.join(options[:4])}]"
                with state.lock:
                    # Skip if recently acted on (cooldown)
                    cd = state.cooldowns.get(key, 0)
                    if cd > time.time():
                        continue
                    state.cooldowns.pop(key, None)
                    if key not in state.pending:
                        state.pending[key] = {
                            "level": "yellow",
                            "msg": f"[{tag}] {msg_text}{suffix}"[:200],
                            "ts": time.time(),
                            "session_id": "",
                            "tool_use_id": "",
                            "options": options,
                            "questions_meta": [],
                            "kind": "perm-cdp",
                            "cdp_kind": cdp_kind,
                            "cdp_port": port,
                            "cdp_page_id": page_id,
                            "cdp_ws_url": ws_url,
                            "idea_proc": proc_name,
                        }
                        log(f"YELLOW {tag} CDP: {msg_text[:60]} opts={options}")
                    else:
                        state.pending[key]["options"] = options
                        state.pending[key]["cdp_ws_url"] = ws_url
                        state.pending[key]["cdp_kind"] = cdp_kind
        with state.lock:
            for key in [k for k, v in state.pending.items()
                        if v.get("kind") == "perm-cdp" and k not in all_seen]:
                log(f"clear CDP perm: {key}")
                del state.pending[key]


COLORS = {
    "red":    {"on": "#ff453a", "off": "#3a1010", "pulse": "#ff8077"},
    "yellow": {"on": "#ffd60a", "off": "#3a3010", "pulse": "#ffe968"},
    "green":  {"on": "#30d158", "off": "#103a18", "pulse": "#62e185"},
}
BG = "#1c1c1e"
CARD_BG = "#2c2c2e"
CARD_HOVER = "#363639"
TEXT_PRIMARY = "#f2f2f2"
TEXT_SECONDARY = "#8e8e93"
BTN_NEUTRAL = "#3a3a3c"
BTN_NEUTRAL_HOVER = "#48484a"
BTN_ALLOW = "#30a046"
BTN_ALLOW_HOVER = "#3fbb55"
BTN_DENY = "#c83b32"
BTN_DENY_HOVER = "#dc4940"

PLATFORM_COLORS = {
    "QW": "#5e9eff",       # QoderWork
    "CC": "#ce8a4c",       # Claude Code
    "IDEA": "#f97316",     # IntelliJ IDEA Aone Copilot
    "PYCHARM": "#21d789",  # PyCharm Aone Copilot
    "WK": "#9b6bff",       # DingTalk Real / 悟空
}

FONT_NORMAL = ("Helvetica Neue", 11)
FONT_BOLD = ("Helvetica Neue", 12, "bold")
FONT_BTN = ("Helvetica Neue", 10)
FONT_TAG = ("Helvetica Neue", 9, "bold")
FONT_CLOSE = ("Helvetica Neue", 14, "bold")

CHIME = {
    "yellow": "/System/Library/Sounds/Pop.aiff",
    "red": "/System/Library/Sounds/Funk.aiff",
}

# ── Card geometry ──
CARD_WIDTH = 320
CARD_RADIUS = 10
LEVEL_BAR_W = 4
LEVEL_BAR_GAP = 6
CARD_PAD_X = 12
CARD_PAD_Y = 10
WRAP_WIDTH = CARD_WIDTH - CARD_PAD_X * 2

# ── Outer panel geometry ──
PANEL_WIDTH = LEVEL_BAR_W + LEVEL_BAR_GAP + CARD_WIDTH  # cards' content width
PANEL_RADIUS = 14
PANEL_MARGIN = 6   # transparent breathing space outside the rounded panel
PANEL_PAD_X = 4    # left/right padding inside the panel before cards/header
PANEL_PAD_Y = 6    # top/bottom padding inside the panel


def _round_rect_points(x1, y1, x2, y2, r):
    """Polygon points for Canvas.create_polygon(smooth=True) — rounded rect.

    Each non-corner vertex is doubled so the smooth curve passes through it
    (i.e., the straight edges remain straight; only the corners round)."""
    return [
        x1 + r, y1, x1 + r, y1,
        x2 - r, y1, x2 - r, y1,
        x2, y1,
        x2, y1 + r, x2, y1 + r,
        x2, y2 - r, x2, y2 - r,
        x2, y2,
        x2 - r, y2, x2 - r, y2,
        x1 + r, y2, x1 + r, y2,
        x1, y2,
        x1, y2 - r, x1, y2 - r,
        x1, y1 + r, x1, y1 + r,
        x1, y1,
    ]


class Lamp:
    def __init__(self, state: StateMachine, bridge: "HookBridge"):
        self.state = state
        self.bridge = bridge
        self.last_sig = None
        self.last_count = 0
        self.pulse_remaining = 0
        self.pulse_level = "green"
        self._drag = {"x": 0, "y": 0}

        self.root = tk.Tk()
        self.root.title("TaskLight")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.attributes("-alpha", 0.97)

        # macOS-only: transparent window background so the panel can be rounded.
        try:
            self.root.wm_attributes("-transparent", True)
            self.root.configure(bg="systemTransparent")
            self._transparent = True
        except tk.TclError:
            self.root.configure(bg=BG)
            self._transparent = False

        # Container canvas — draws the rounded panel bg and hosts everything
        canvas_bg = "systemTransparent" if self._transparent else BG
        self.container = tk.Canvas(self.root, bg=canvas_bg,
                                   highlightthickness=0)
        self.container.pack(fill="both", expand=True,
                            padx=PANEL_MARGIN, pady=PANEL_MARGIN)

        # ── Header (will be embedded into container later) ──
        self.header = tk.Frame(self.container, bg=BG)
        self.dot_canvas = tk.Canvas(self.header, width=22, height=22,
                                    bg=BG, highlightthickness=0)
        self.dot_id = self.dot_canvas.create_oval(
            3, 3, 19, 19, fill=COLORS["green"]["on"], outline="")
        self.dot_canvas.pack(side="left", padx=(10, 6), pady=(8, 6))

        self.count_label = tk.Label(self.header, text="", bg=BG,
                                    fg=TEXT_PRIMARY, font=FONT_BOLD)
        self.count_label.pack(side="left")

        self.close_btn = tk.Label(self.header, text="×", bg=BG,
                                  fg="#666", font=FONT_CLOSE,
                                  cursor="hand2", padx=8)
        self.close_btn.bind("<Button-1>", lambda e: self._quit())
        self.close_btn.bind("<Enter>",
                            lambda e: self.close_btn.config(fg="#ddd"))
        self.close_btn.bind("<Leave>",
                            lambda e: self.close_btn.config(fg="#666"))
        self.close_btn.pack(side="right", padx=(0, 6))

        for w in (self.header, self.dot_canvas, self.count_label):
            self._bind_drag(w)

        # ── Cards container (will be embedded into container later) ──
        self.cards_frame = tk.Frame(self.container, bg=BG)

        # Canvas item IDs for relayout
        self._panel_bg_id = None
        self._header_win_id = None
        self._cards_win_id = None

        # Position top-right; size will be set on each render.
        # _right_edge anchors the panel so it expands LEFT when cards appear.
        sw = self.root.winfo_screenwidth()
        self._right_edge = sw - 20
        self._top_y = 40
        self.root.geometry(f"+{self._right_edge - PANEL_WIDTH - PANEL_MARGIN * 2}+{self._top_y}")

        self._tick()

    # ── drag + quit ──

    def _bind_drag(self, w):
        w.bind("<Button-1>", self._on_press)
        w.bind("<B1-Motion>", self._on_drag)
        w.bind("<Button-3>", self._quit)

    def _on_press(self, e):
        self._drag = {
            "x": e.x_root - self.root.winfo_x(),
            "y": e.y_root - self.root.winfo_y(),
        }

    def _on_drag(self, e):
        new_x = e.x_root - self._drag['x']
        new_y = e.y_root - self._drag['y']
        self.root.geometry(f"+{new_x}+{new_y}")
        self._right_edge = new_x + self.root.winfo_width()

    def _quit(self, _e=None):
        self.root.destroy()

    # ── tick / pulse / chime ──

    def _tick(self):
        level, items = self.state.snapshot()
        sig = (level, tuple(
            (i["level"], i["msg"], i.get("hook_key", ""),
             i.get("tool_use_id", ""), tuple(i.get("options", [])))
            for i in items))
        if sig != self.last_sig:
            new_count = len(items)
            if new_count > self.last_count and level != "green":
                self._start_pulse(level)
                self._chime(level)
            log(f"LAMP -> {level} ({new_count} pending)")
            self.last_sig = sig
            self.last_count = new_count
            self._render(level, items)
        if self.pulse_remaining > 0:
            self._pulse_step()
        self.root.after(120, self._tick)

    def _start_pulse(self, level):
        self.pulse_remaining = 8
        self.pulse_level = level

    def _pulse_step(self):
        phase = self.pulse_remaining % 2
        c = (COLORS[self.pulse_level]["pulse"]
             if phase == 0 else COLORS[self.pulse_level]["on"])
        self.dot_canvas.itemconfig(self.dot_id, fill=c)
        self.pulse_remaining -= 1

    def _chime(self, level):
        sound = CHIME.get(level)
        if not sound:
            return
        try:
            import subprocess
            subprocess.Popen(["afplay", sound],
                             stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        except Exception:
            pass

    # ── render ──

    def _render(self, level, items):
        self.dot_canvas.itemconfig(self.dot_id, fill=COLORS[level]["on"])
        if len(items) > 1:
            self.count_label.config(text=f"×{len(items)}",
                                    fg=COLORS[level]["on"])
        else:
            self.count_label.config(text="")

        for w in self.cards_frame.winfo_children():
            w.destroy()
        for it in items:
            self._build_card(it)

        self._relayout(has_cards=bool(items))

    def _relayout(self, has_cards):
        """Size the rounded panel and embed header/cards via create_window."""
        self.header.update_idletasks()
        hh = self.header.winfo_reqheight()

        ch = 0
        if has_cards:
            self.cards_frame.update_idletasks()
            ch = self.cards_frame.winfo_reqheight()

        # When idle (no cards) shrink to the header's natural width so the lamp
        # is a compact pill instead of a full card-width bar.
        content_w = PANEL_WIDTH if has_cards else self.header.winfo_reqwidth()

        # Panel inner dimensions (the rounded rect area)
        inner_w = content_w + PANEL_PAD_X * 2
        inner_h = PANEL_PAD_Y + hh + (ch if has_cards else 0) + PANEL_PAD_Y

        # Container canvas matches panel; window adds margin around it.
        # Anchor right edge so the panel expands leftward when cards appear.
        self.container.config(width=inner_w, height=inner_h)
        win_w = inner_w + PANEL_MARGIN * 2
        win_h = inner_h + PANEL_MARGIN * 2
        x = self._right_edge - win_w
        y = self.root.winfo_y()
        self.root.geometry(f"{win_w}x{win_h}+{x}+{y}")

        # Redraw rounded panel background
        if self._panel_bg_id is not None:
            self.container.delete(self._panel_bg_id)
        self._panel_bg_id = self.container.create_polygon(
            _round_rect_points(0, 0, inner_w, inner_h, PANEL_RADIUS),
            smooth=True, fill=BG, outline="")
        self.container.tag_lower(self._panel_bg_id)

        # Embed header
        if self._header_win_id is None:
            self._header_win_id = self.container.create_window(
                PANEL_PAD_X, PANEL_PAD_Y, anchor="nw",
                window=self.header, width=content_w, height=hh)
        else:
            self.container.coords(self._header_win_id,
                                  PANEL_PAD_X, PANEL_PAD_Y)
            self.container.itemconfig(self._header_win_id,
                                      width=content_w, height=hh)

        # Embed or remove cards
        if has_cards:
            cards_y = PANEL_PAD_Y + hh
            if self._cards_win_id is None:
                self._cards_win_id = self.container.create_window(
                    PANEL_PAD_X, cards_y, anchor="nw",
                    window=self.cards_frame,
                    width=PANEL_WIDTH, height=ch)
            else:
                self.container.coords(self._cards_win_id,
                                      PANEL_PAD_X, cards_y)
                self.container.itemconfig(self._cards_win_id,
                                          width=PANEL_WIDTH, height=ch)
        else:
            if self._cards_win_id is not None:
                self.container.delete(self._cards_win_id)
                self._cards_win_id = None

    def _build_card(self, item):
        kind = item.get("kind", "")
        level = item.get("level", "yellow")
        tag = self._platform_tag(kind, item)

        wrapper_w = LEVEL_BAR_W + LEVEL_BAR_GAP + CARD_WIDTH
        wrapper = tk.Canvas(self.cards_frame, bg=BG, highlightthickness=0,
                            width=wrapper_w, height=10)

        # Content frame (child of wrapper so it gets destroyed with it)
        content = tk.Frame(wrapper, bg=CARD_BG)

        head_row = tk.Frame(content, bg=CARD_BG)
        head_row.pack(fill="x", anchor="w",
                      padx=CARD_PAD_X, pady=(CARD_PAD_Y, 0))
        tag_lbl = tk.Label(head_row, text=f" {tag} ",
                           bg=PLATFORM_COLORS.get(tag, "#555"),
                           fg="white", font=FONT_TAG, padx=4, pady=1)
        tag_lbl.pack(side="left")

        msg_lbl = tk.Label(content, text=item["msg"], bg=CARD_BG,
                           fg=TEXT_PRIMARY, font=FONT_NORMAL,
                           wraplength=WRAP_WIDTH, justify="left", anchor="w")
        msg_lbl.pack(fill="x", anchor="w",
                     padx=CARD_PAD_X, pady=(6, 8))

        btn_row = None
        info_lbl = None
        actions = self._action_buttons(item)
        vertical = kind == "perm-cdp"
        if actions:
            btn_row = tk.Frame(content, bg=CARD_BG)
            btn_row.pack(fill="x", anchor="w",
                         padx=CARD_PAD_X, pady=(0, CARD_PAD_Y))
            for label, behavior, style in actions:
                self._make_button(btn_row, label, behavior, style, item,
                                  vertical=vertical)
        else:
            info_lbl = tk.Label(content, text="informational only",
                                bg=CARD_BG, fg=TEXT_SECONDARY,
                                font=FONT_TAG, anchor="w")
            info_lbl.pack(anchor="w",
                          padx=CARD_PAD_X, pady=(0, CARD_PAD_Y))

        # Measure content to size the wrapper canvas to fit
        content.update_idletasks()
        h = content.winfo_reqheight()
        wrapper.config(height=h)

        # Slim level bar on the left (rectangular, narrow)
        wrapper.create_rectangle(0, 0, LEVEL_BAR_W, h,
                                 fill=COLORS[level]["on"], outline="")

        # Rounded card background
        card_x = LEVEL_BAR_W + LEVEL_BAR_GAP
        bg_id = wrapper.create_polygon(
            _round_rect_points(card_x, 0, card_x + CARD_WIDTH, h, CARD_RADIUS),
            smooth=True, fill=CARD_BG, outline="")

        # Embed content inside the rounded area
        wrapper.create_window(card_x, 0, anchor="nw", window=content,
                              width=CARD_WIDTH, height=h)

        # Hover: change rounded polygon fill + all inner frame bgs
        hover_widgets = [content, head_row, msg_lbl]
        if btn_row is not None:
            hover_widgets.append(btn_row)
        if info_lbl is not None:
            hover_widgets.append(info_lbl)

        def on_enter(_e):
            wrapper.itemconfig(bg_id, fill=CARD_HOVER)
            for w in hover_widgets:
                w.configure(bg=CARD_HOVER)

        def on_leave(_e):
            wrapper.itemconfig(bg_id, fill=CARD_BG)
            for w in hover_widgets:
                w.configure(bg=CARD_BG)

        for w in [wrapper] + hover_widgets:
            w.bind("<Enter>", on_enter)
            w.bind("<Leave>", on_leave)

        wrapper.pack(pady=(0, 6))

    def _platform_tag(self, kind, item=None):
        if kind == "perm-cc":
            return "CC"
        if kind in ("perm-idea", "perm-cdp"):
            proc = (item or {}).get("idea_proc", "idea")
            return proc.upper()
        if kind == "perm-wukong":
            return "WK"
        return "QW"  # ask / detected / stop all originate in QoderWork

    def _action_buttons(self, item):
        """Return list of (label, behavior, style)."""
        kind = item.get("kind", "")
        if kind in ("perm-cc", "perm-idea", "perm-wukong"):
            return [("Allow", "allow", "allow"),
                    ("Deny", "deny", "deny")]
        if kind == "perm-cdp":
            opts = item.get("options") or []
            buttons = [(opt[:40] + ("…" if len(opt) > 40 else ""),
                        opt, "neutral") for opt in opts if opt != "其他"]
            if "其他" in opts:
                buttons.append(("其他…", "__OTHER__", "neutral"))
            return buttons
        if kind == "ask":
            opts = item.get("options") or []
            return [(opt, opt, "neutral") for opt in opts]
        return []  # detected / stop have no actionable target

    def _make_button(self, parent, label, behavior, style, item,
                     vertical=False):
        bg = {"allow": BTN_ALLOW, "deny": BTN_DENY,
              "neutral": BTN_NEUTRAL}[style]
        hover = {"allow": BTN_ALLOW_HOVER, "deny": BTN_DENY_HOVER,
                 "neutral": BTN_NEUTRAL_HOVER}[style]
        fg = "white" if style in ("allow", "deny") else TEXT_PRIMARY
        btn = tk.Label(parent, text=f" {label} ", bg=bg, fg=fg,
                       font=FONT_BTN, cursor="hand2", padx=8, pady=3,
                       anchor="w", justify="left")
        if vertical:
            btn.pack(fill="x", pady=(0, 4))
        else:
            btn.pack(side="left", padx=(0, 6))
        btn.bind("<Enter>", lambda e: btn.config(bg=hover))
        btn.bind("<Leave>", lambda e: btn.config(bg=bg))
        btn.bind("<Button-1>",
                 lambda e: self._handle_action(item, behavior))

    def _pending_key_for(self, item):
        kind = item.get("kind", "")
        if kind == "perm-cc":
            return item.get("hook_key", "")
        if kind == "perm-idea":
            return f"idea:{item.get('idea_proc', 'idea')}:{item.get('idea_title', '')}"
        if kind == "perm-cdp":
            return f"cdp:{item.get('cdp_port', 0)}:{item.get('cdp_page_id', '')}"
        if kind == "perm-wukong":
            return "wukong:main"
        if kind == "ask":
            return item.get("tool_use_id", "")
        return ""

    def _handle_action(self, item, behavior):
        kind = item.get("kind")
        log(f"ACTION: kind={kind} behavior={behavior!r}")
        if behavior == "__OTHER__" and kind == "perm-cdp":
            self._show_other_input(item)
            return
        # Clear card immediately for responsive UI; set cooldown for CDP
        key = self._pending_key_for(item)
        if key:
            with self.state.lock:
                self.state.pending.pop(key, None)
                if kind == "perm-cdp":
                    self.state.cooldowns[key] = time.time() + CDP_COOLDOWN
        if kind == "perm-cc":
            hk = item.get("hook_key")
            if hk and self.bridge.respond(hk, behavior):
                log(f"  -> CC {behavior} sent (hook_key={hk[:12]})")
            else:
                log(f"  -> CC hook_key {hk[:12] if hk else '?'} "
                    f"not registered (hook likely timed out)")
        elif kind == "perm-idea":
            threading.Thread(target=self._answer_idea,
                             args=(item, behavior), daemon=True).start()
        elif kind == "perm-wukong":
            threading.Thread(target=self._answer_wukong,
                             args=(item, behavior), daemon=True).start()
        elif kind == "perm-cdp":
            threading.Thread(target=self._answer_cdp,
                             args=(item, behavior), daemon=True).start()
        elif kind == "ask":
            threading.Thread(target=self._answer_ask,
                             args=(item, behavior), daemon=True).start()

    def _show_other_input(self, item):
        """Show an inline text entry for the '其他' CDP option."""
        port = item.get("cdp_port", 0)
        page_id = item.get("cdp_page_id", "")
        key = f"cdp:{port}:{page_id}"

        input_win = tk.Toplevel(self.root)
        input_win.attributes("-topmost", True)
        input_win.configure(bg=CARD_BG)
        input_win.title("TaskLight")

        # Position near the main window
        rx = self.root.winfo_x()
        ry = self.root.winfo_y() + self.root.winfo_height() + 4
        input_win.geometry(f"360x120+{rx}+{ry}")
        input_win.resizable(False, False)

        frame = tk.Frame(input_win, bg=CARD_BG, padx=10, pady=8)
        frame.pack(fill="both", expand=True)

        lbl = tk.Label(frame, text="输入内容:", bg=CARD_BG,
                       fg=TEXT_PRIMARY, font=FONT_NORMAL)
        lbl.pack(anchor="w")

        entry = tk.Entry(frame, width=36, bg="#1c1c1e", fg=TEXT_PRIMARY,
                         insertbackground=TEXT_PRIMARY, font=FONT_NORMAL,
                         relief="flat", highlightthickness=1,
                         highlightcolor="#5e9eff", highlightbackground="#555")
        entry.pack(pady=(4, 6), fill="x")
        input_win.after(100, lambda: (input_win.focus_force(), entry.focus_set()))

        btn_row = tk.Frame(frame, bg=CARD_BG)
        btn_row.pack(fill="x")

        def submit(_e=None):
            text = entry.get().strip()
            if not text:
                return
            input_win.destroy()
            threading.Thread(
                target=self._answer_cdp_other,
                args=(item, text), daemon=True).start()

        def cancel(_e=None):
            input_win.destroy()

        submit_btn = tk.Label(btn_row, text=" 提交 ", bg=BTN_ALLOW,
                              fg="white", font=FONT_BTN, cursor="hand2",
                              padx=8, pady=3)
        submit_btn.pack(side="left", padx=(0, 6))
        submit_btn.bind("<Button-1>", submit)
        submit_btn.bind("<Enter>",
                        lambda e: submit_btn.config(bg=BTN_ALLOW_HOVER))
        submit_btn.bind("<Leave>",
                        lambda e: submit_btn.config(bg=BTN_ALLOW))

        cancel_btn = tk.Label(btn_row, text=" 取消 ", bg=BTN_NEUTRAL,
                              fg=TEXT_PRIMARY, font=FONT_BTN, cursor="hand2",
                              padx=8, pady=3)
        cancel_btn.pack(side="left")
        cancel_btn.bind("<Button-1>", cancel)
        cancel_btn.bind("<Enter>",
                        lambda e: cancel_btn.config(bg=BTN_NEUTRAL_HOVER))
        cancel_btn.bind("<Leave>",
                        lambda e: cancel_btn.config(bg=BTN_NEUTRAL))

        entry.bind("<Return>", submit)
        entry.bind("<Escape>", cancel)

    def _answer_cdp_other(self, item, text):
        """Handle '其他' option: click it, fill text, submit."""
        ws_url = item.get("cdp_ws_url", "")
        port = item.get("cdp_port", 0)
        page_id = item.get("cdp_page_id", "")
        proc = item.get("idea_proc", "idea")
        if not ws_url:
            log("  -> CDP other: no ws_url")
            return
        ok = _cdp_click_other_and_fill(ws_url, text)
        log(f"  -> {proc.upper()} CDP '其他' {'filled: ' + text[:60] if ok else 'fill failed'}")

    def _answer_idea(self, item, behavior):
        title = item.get("idea_title", "")
        proc = item.get("idea_proc", "idea")
        if not title:
            log("  -> IDEA: no window title on item")
            return
        if behavior == "allow":
            descs = IDEA_CONFIRM_TITLES.get(title, [])
        else:
            descs = IDEA_DENY_DESCS
        ok = _idea_click_button(proc, title, descs)
        log(f"  -> {proc.upper()} {behavior} {'clicked' if ok else 'click failed'} [{title}]")

    def _answer_wukong(self, item, behavior):
        wanted = WUKONG_ALLOW_BTNS if behavior == "allow" else WUKONG_DENY_BTNS
        ok = _wukong_press(wanted)
        log(f"  -> WUKONG {behavior} {'pressed' if ok else 'press failed'}")

    def _answer_cdp(self, item, chosen_label):
        ws_url = item.get("cdp_ws_url", "")
        port = item.get("cdp_port", 0)
        page_id = item.get("cdp_page_id", "")
        proc = item.get("idea_proc", "idea")
        cdp_kind = item.get("cdp_kind", "ask")
        if not ws_url:
            log("  -> CDP: no ws_url on item")
            return
        if cdp_kind == "plan":
            ok = _cdp_click_plan_btn(ws_url, chosen_label)
        else:
            ok = _cdp_click_option(ws_url, chosen_label)
        log(f"  -> {proc.upper()} CDP '{chosen_label}' {'ok' if ok else 'click failed'}")

    def _answer_ask(self, item, chosen_label):
        sid = item.get("session_id", "")
        tid = item.get("tool_use_id", "")
        chat_id = session_to_chat_id(sid)
        if not chat_id:
            log(f"  -> no chat_id resolved for session {sid[:8]}")
            return
        qmeta = item.get("questions_meta") or []
        answers = {}
        for i, q in enumerate(qmeta):
            header = q.get("header", "")
            opts = q.get("options") or []
            if not header or not opts:
                continue
            answers[header] = chosen_label if i == 0 else opts[0]
        if not answers:
            log("  -> no header/options to construct answers")
            return
        log(f"  -> qoder_respond_task chat={chat_id} answers={answers}")
        resp = mcp_call("qoder_respond_task",
                        {"chatId": chat_id, "action": "answer",
                         "answers": answers})
        if resp is None:
            log("  -> MCP call returned no response")
            return
        if "error" in resp:
            log(f"  -> MCP error: {resp['error']}")
        else:
            content = (resp.get("result") or {}).get("content") or []
            txt = content[0].get("text", "") if content else ""
            log(f"  -> MCP ok: {txt[:160]}")

    def run(self):
        self.root.mainloop()


def main():
    state = StateMachine()
    bridge = HookBridge()
    state.bridge = bridge
    print_cc_install_banner()
    threading.Thread(target=tail_loop, args=(state,), daemon=True).start()
    threading.Thread(target=hook_server_loop, args=(state, bridge), daemon=True).start()
    threading.Thread(target=idea_ax_loop, args=(state,), daemon=True).start()
    threading.Thread(target=wukong_ax_loop, args=(state,), daemon=True).start()
    threading.Thread(target=idea_cdp_loop, args=(state,), daemon=True).start()
    Lamp(state, bridge).run()


if __name__ == "__main__":
    main()
