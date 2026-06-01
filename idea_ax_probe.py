#!/usr/bin/env python3
"""AX probe for Aone Copilot confirmation dialogs (read-only).

Goal: verify whether the IDEA Swing confirm dialogs are reachable via macOS
Accessibility — specifically whether their buttons expose an AXPress action so
tasklight can drive allow/deny from outside.

This script NEVER clicks anything. It only reads the AX tree.

Usage:
  python3 idea_ax_probe.py            # poll up to 180s for a confirm dialog
  python3 idea_ax_probe.py --dump-all # dump every IDEA window right now
  python3 idea_ax_probe.py --proc idea --timeout 300

Steps to test:
  1. Run this script.
  2. In IDEA, get Aone Copilot to trigger a confirm popup
     (工具执行确认 or 命令安全确认 — e.g. ask it to run a shell command).
  3. The script dumps that window's full AX tree and exits.
  4. Paste the output back.
"""

import argparse
import subprocess
import sys
import time

# Known dialog titles (zh + en) from CopilotBundle.
DIALOG_TITLES = [
    "命令安全确认", "工具执行确认",
    "Command Safety Confirmation", "Tool Execution Confirmation",
]
# Known button labels — what we'd eventually AXPress.
BUTTON_LABELS = [
    "允许执行", "执行", "取消",
    "Allow Execution", "Execute", "Cancel",
]


def osa(script: str, timeout: float = 20.0) -> str:
    try:
        r = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True, text=True, timeout=timeout,
        )
        if r.returncode != 0:
            return f"__ERR__ {r.stderr.strip()}"
        return r.stdout.strip()
    except subprocess.TimeoutExpired:
        return "__ERR__ osascript timeout"
    except Exception as e:
        return f"__ERR__ {e}"


def list_windows(proc: str) -> str:
    """Return name|subrole for each window of the target process."""
    script = f'''
    tell application "System Events"
      if not (exists process "{proc}") then
        set p to first process whose name contains "{proc}"
      else
        set p to process "{proc}"
      end if
      set out to ""
      repeat with w in windows of p
        set nm to ""
        set sr to ""
        try
          set nm to name of w
        end try
        try
          set sr to subrole of w
        end try
        set out to out & nm & "\\t" & sr & "\\n"
      end repeat
      return out
    end tell
    '''
    return osa(script)


def dump_window_tree(proc: str, win_name: str) -> str:
    """Deep-dump one window: every element's role, name/desc/value, and the
    names of its available AX actions (so we can see if AXPress exists)."""
    script = f'''
    tell application "System Events"
      if not (exists process "{proc}") then
        set p to first process whose name contains "{proc}"
      else
        set p to process "{proc}"
      end if
      set targetWin to missing value
      repeat with w in windows of p
        try
          if name of w is "{win_name}" then
            set targetWin to w
            exit repeat
          end if
        end try
      end repeat
      if targetWin is missing value then return "__NOWIN__"
      set out to "WINDOW name=" & (name of targetWin) & "\\n"
      set elems to entire contents of targetWin
      repeat with e in elems
        set rl to ""
        set nm to ""
        set ds to ""
        set vl to ""
        set acts to ""
        try
          set rl to role of e
        end try
        try
          set nm to name of e
        end try
        try
          set ds to description of e
        end try
        try
          set vl to (value of e) as text
        end try
        try
          set actNames to name of every action of e
          set AppleScript's text item delimiters to ","
          set acts to actNames as text
          set AppleScript's text item delimiters to ""
        end try
        set out to out & rl & " | name=" & nm & " | desc=" & ds & " | value=" & vl & " | actions=" & acts & "\\n"
      end repeat
      return out
    end tell
    '''
    return osa(script, timeout=40.0)


def find_candidate(proc: str):
    """Return a window name that looks like a confirm dialog, or None."""
    listing = list_windows(proc)
    if listing.startswith("__ERR__"):
        return None, listing
    for line in listing.splitlines():
        name = line.split("\t", 1)[0].strip()
        if name in DIALOG_TITLES:
            return name, listing
    return None, listing


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--proc", default="idea",
                    help="process name fragment (default: idea)")
    ap.add_argument("--timeout", type=int, default=180,
                    help="seconds to poll for a dialog")
    ap.add_argument("--dump-all", action="store_true",
                    help="dump every current window tree and exit")
    args = ap.parse_args()

    # Sanity: can we see the process at all?
    probe = osa(f'tell application "System Events" to get name of '
                f'(first process whose name contains "{args.proc}")')
    if probe.startswith("__ERR__"):
        print("Cannot read IDEA via Accessibility.")
        print(probe)
        print("\nGrant Accessibility permission to your terminal/Claude in:")
        print("  System Settings → Privacy & Security → Accessibility")
        sys.exit(1)
    print(f"Target process: {probe}")

    if args.dump_all:
        listing = list_windows(args.proc)
        print("=== windows (name<TAB>subrole) ===")
        print(listing)
        for line in listing.splitlines():
            nm = line.split("\t", 1)[0].strip()
            if not nm:
                continue
            print(f"\n=== tree: {nm} ===")
            print(dump_window_tree(args.proc, nm))
        return

    print(f"Polling up to {args.timeout}s for a confirm dialog...")
    print("Now trigger an Aone Copilot confirm popup in IDEA.\n")
    deadline = time.time() + args.timeout
    last_listing = None
    while time.time() < deadline:
        name, listing = find_candidate(args.proc)
        if listing and listing != last_listing and not listing.startswith("__ERR__"):
            names = [l.split("\t", 1)[0].strip()
                     for l in listing.splitlines() if l.strip()]
            print(f"[{time.strftime('%H:%M:%S')}] windows: {names}")
            last_listing = listing
        if name:
            print(f"\n*** Confirm dialog detected: {name} ***\n")
            tree = dump_window_tree(args.proc, name)
            print(tree)
            print("\n--- Look for: a button whose actions=... contains AXPress ---")
            return
        time.sleep(1.2)

    print("\nTimed out without seeing a known confirm dialog title.")
    print("If a dialog WAS open, run with --dump-all so we can see how it "
          "surfaces (it may have an empty/different window name).")


if __name__ == "__main__":
    main()
