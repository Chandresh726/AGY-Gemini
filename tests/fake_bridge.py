"""Fake bridge for runner and ACP tests.

It accepts the real bridge's command-line flags, reads the question from stdin, emits progress
lines on stderr and tool-call activity into the server activity log, then prints an answer.
Its behaviour is selected with environment variables:

    AGY_FAKE_MODE       answer (default) | fail | cancel
    AGY_FAKE_EXIT       exit code for fail mode (default 7)
    AGY_FAKE_QID        question id in the stderr line (default q2)
    AGY_FAKE_CAPTURE    file to write {"argv", "stdin", "cwd", "pid"} to
    AGY_FAKE_ACTIVITY   activity log path (default: AGY_GEMINI_ACTIVITY)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("-C", "--project", default=".")
    ap.add_argument("--model", default="")
    ap.add_argument("--mode", default="")
    ap.add_argument("--thought-level", dest="thought_level", default="")
    ap.add_argument("--task", action="store_true")
    ap.add_argument("--new", action="store_true")
    ap.add_argument("--persistent-chat", action="store_true")
    ap.add_argument("--resume-chat")
    ap.add_argument("--window", default="")
    ap.add_argument("--timeout", default="")
    ap.add_argument("--account", default=None)
    ap.add_argument("--session-id", default="")
    a = ap.parse_args()
    question = sys.stdin.read()
    mode = os.environ.get("AGY_FAKE_MODE", "answer")

    cap = os.environ.get("AGY_FAKE_CAPTURE")
    if cap:
        with open(cap, "w", encoding="utf-8") as f:
            json.dump({"argv": sys.argv[1:], "stdin": question, "cwd": os.getcwd(), "pid": os.getpid()}, f)

    if mode == "cancel":
        print("[fake] sleeping for cancel", file=sys.stderr, flush=True)
        time.sleep(60)
        return 0

    if mode == "fail":
        print("[fake] boom: simulated failure", file=sys.stderr, flush=True)
        sys.stdout.write("partial-out")
        sys.stdout.flush()
        return int(os.environ.get("AGY_FAKE_EXIT", "7"))

    qid = os.environ.get("AGY_FAKE_QID", "q2")
    activity = os.environ.get("AGY_FAKE_ACTIVITY") or os.environ.get("AGY_GEMINI_ACTIVITY")
    if activity:
        events = [
            {"id": "read1", "tool": "read_file", "phase": "start", "args": {"path": "/workspace/a.txt"}},
            {"id": "plumb1", "tool": "submit_answer", "phase": "start",
             "args": {"project": "/workspace", "question_id": "q1"}},
            {"id": "plumb1", "tool": "submit_answer", "phase": "end", "ok": True, "preview": "saved"},
            {"id": "read1", "tool": "read_file", "phase": "end", "ok": True, "preview": "alpha beta"},
            {"id": "run1", "tool": "run_command", "phase": "start", "args": {"command": "echo hi", "cwd": "/workspace"}},
            {"id": "run1", "tool": "run_command", "phase": "end", "ok": False, "preview": "bad"},
            {"id": "orphan1", "tool": "read_file", "phase": "end", "ok": True, "preview": "never started"},
            {"id": "w1", "tool": "write_file", "phase": "start",
             "args": {"path": "/workspace/new.txt", "content": "x"}},
            {"id": "w1", "tool": "write_file", "phase": "end", "ok": True, "preview": "Created /workspace/new.txt"},
            {"id": "plumb2", "tool": "report_progress", "phase": "start", "args": {"project": "/workspace", "message": "working"}},
        ]
        with open(activity, "a", encoding="utf-8") as f:
            for rec in events:
                f.write(json.dumps(rec) + "\n")

    print("[fake] loading workspace", file=sys.stderr, flush=True)
    chat = a.resume_chat or "https://gemini.google.com/app/abc123def456"
    if a.persistent_chat:
        if not a.resume_chat:
            key = os.environ["AGY_GEMINI_RUN_KEY"].split("-", 1)[1]
            chat = "https://gemini.google.com/app/" + hashlib.sha256(key.encode()).hexdigest()[:16]
        print("[agy-gemini 00:00:00] chat account: test@example.com", file=sys.stderr, flush=True)
    print(f"chat: {chat}", file=sys.stderr, flush=True)
    print(f"[fake] {qid}: follow-up queued", file=sys.stderr, flush=True)
    sys.stdout.write("ANSWER from fake for: " + question.strip() + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
