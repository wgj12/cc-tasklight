#!/usr/bin/env python3
"""TaskLight hook for Claude Code PermissionRequest (and PreToolUse).

Bridges Claude Code permission prompts to the tasklight daemon over a unix
socket. The user decides via the floating traffic light UI; this hook writes
the resulting allow/deny JSON to stdout so Claude Code skips the TTY prompt.

Fail-open behavior:
  - If the daemon is not running                → exit 0 silently → normal TTY flow
  - If anything goes wrong                      → exit 0 silently → normal TTY flow

Detection: When the user answers in the CLI instead of TaskLight, the session's
transcript JSONL file grows (tool result or next message is written). We detect
this via periodic file-size checks and exit immediately, which closes the socket
to TaskLight and lets it clear the card.
"""

import glob
import json
import os
import select
import signal
import socket
import sys

SOCK = "/tmp/tasklight.sock"
CONNECT_TIMEOUT = 0.3   # daemon not running → quick fail-open
POLL_INTERVAL = 0.3      # seconds between liveness checks


def _find_transcript(hook_input):
    """Locate the session's transcript JSONL file.

    The hook input provides transcript_path (a prefix) and session_id.
    The actual file is <dir>/<session_id>.jsonl.
    """
    tp = hook_input.get("transcript_path", "")
    sid = hook_input.get("session_id", "")
    if not tp:
        return None
    if os.path.isfile(tp):
        return tp
    if os.path.isfile(tp + ".jsonl"):
        return tp + ".jsonl"
    if sid:
        candidate = os.path.join(os.path.dirname(tp), sid + ".jsonl")
        if os.path.isfile(candidate):
            return candidate
    matches = glob.glob(tp + "*.jsonl")
    return matches[0] if matches else None


def main():
    signal.signal(signal.SIGPIPE, signal.SIG_IGN)

    try:
        hook_input = json.load(sys.stdin)
    except Exception:
        sys.exit(0)

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(CONNECT_TIMEOUT)
    try:
        sock.connect(SOCK)
    except Exception:
        sys.exit(0)

    try:
        sock.sendall((json.dumps({"input": hook_input, "pid": os.getpid()}) + "\n").encode())

        # Record the transcript file size at hook start. While a
        # PermissionRequest is pending, Claude Code is blocked and the
        # transcript stays static. Any growth means the user resolved the
        # prompt in the CLI.
        transcript = _find_transcript(hook_input)
        baseline_size = 0
        if transcript:
            try:
                baseline_size = os.path.getsize(transcript)
            except Exception:
                transcript = None

        buf = b""
        while True:
            ready, _, _ = select.select([sock], [], [], POLL_INTERVAL)
            if ready:
                try:
                    chunk = sock.recv(8192)
                except Exception:
                    sys.exit(0)
                if not chunk:
                    sys.exit(0)
                buf += chunk
                if b"\n" in buf:
                    break
                if len(buf) > 65536:
                    sys.exit(0)
            else:
                # Transcript grew → user resolved the prompt in the CLI
                if transcript:
                    try:
                        if os.path.getsize(transcript) > baseline_size + 100:
                            sys.exit(0)
                    except Exception:
                        pass

        if b"\n" not in buf:
            sys.exit(0)

        try:
            resp = json.loads(buf.split(b"\n", 1)[0])
        except Exception:
            sys.exit(0)

        behavior = resp.get("behavior")
        if behavior not in ("allow", "deny"):
            sys.exit(0)

        hook_event = hook_input.get("hook_event_name") or "PermissionRequest"
        if hook_event == "PermissionRequest":
            out = {
                "hookSpecificOutput": {
                    "hookEventName": "PermissionRequest",
                    "decision": {"behavior": behavior},
                }
            }
        else:  # PreToolUse
            out = {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": behavior,
                    "permissionDecisionReason": "via tasklight",
                }
            }
        sys.stdout.write(json.dumps(out))
    except Exception:
        sys.exit(0)
    finally:
        try:
            sock.close()
        except Exception:
            pass


if __name__ == "__main__":
    main()
