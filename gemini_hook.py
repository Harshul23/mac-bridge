#!/usr/bin/env python3
"""Lightweight Gemini CLI lifecycle hook for mac-bridge sessions.

Strictly a no-op returning `{}` unless MAC_BRIDGE_TASK_DIR is set and valid,
so normal interactive Gemini CLI sessions remain completely unaffected.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from redaction import load_env_secrets, redact_text


def _atomic_write_json(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
            fh.write("\n")
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    os.replace(tmp, path)


def _log_hook_error(task_dir: Path, err: Exception) -> None:
    try:
        log_path = task_dir / "hook_errors.log"
        ts = datetime.now(timezone.utc).isoformat()
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(f"[{ts}] {err}\n")
    except OSError:
        pass


def _update_pinned_comment(task_dir: Path) -> None:
    """Background helper to create or patch a single pinned status comment on GitHub."""
    meta_path = task_dir / "meta.json"
    status_path = task_dir / "status.json"
    if not meta_path.is_file() or not status_path.is_file():
        return
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    status = json.loads(status_path.read_text(encoding="utf-8"))
    repo = meta.get("repo", "")
    issue_number = str(meta.get("issue_number", ""))
    if not repo or not issue_number:
        return

    state = status.get("state", "running")
    msg = status.get("message", "")
    updated = status.get("updated_at", "")
    if state == "waiting_for_approval":
        body = (
            f"**Mac Bridge Status (`#{issue_number}`):** Waiting for interactive approval in Terminal.app.\n"
            + (f"> {msg}\n" if msg else "")
            + f"\n_Updated: {updated}_"
        )
    else:
        body = f"**Mac Bridge Status (`#{issue_number}`):** Session active (`{state}`).\n\n_Updated: {updated}_"

    comment_id_file = task_dir / "status_comment_id"
    comment_id = comment_id_file.read_text(encoding="utf-8").strip() if comment_id_file.is_file() else ""

    if comment_id:
        subprocess.run(
            ["gh", "api", f"repos/{repo}/issues/comments/{comment_id}", "-X", "PATCH", "-f", f"body={body}"],
            capture_output=True, text=True, timeout=15,
        )
    else:
        res = subprocess.run(
            ["gh", "api", f"repos/{repo}/issues/{issue_number}/comments", "-f", f"body={body}", "--jq", ".id"],
            capture_output=True, text=True, timeout=15,
        )
        new_id = (res.stdout or "").strip()
        if res.returncode == 0 and new_id.isdigit():
            comment_id_file.write_text(new_id, encoding="utf-8")


def _summarize_turn(prompt_response: str, max_len: int = 300) -> str:
    collapsed = " ".join(prompt_response.split())
    if len(collapsed) <= max_len:
        return collapsed
    return collapsed[: max_len - 3].rstrip() + "..."


def main() -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--event", default="")
    parser.add_argument("--sync-comment", action="store_true")
    args, _ = parser.parse_known_args()

    task_dir_raw = os.environ.get("MAC_BRIDGE_TASK_DIR", "").strip()
    if not task_dir_raw:
        if not args.sync_comment:
            print("{}")
        return 0

    task_dir = Path(task_dir_raw)
    meta_path = task_dir / "meta.json"
    if not task_dir.is_dir() or not meta_path.is_file():
        if not args.sync_comment:
            print("{}")
        return 0

    if args.sync_comment:
        try:
            _update_pinned_comment(task_dir)
        except Exception as err:
            _log_hook_error(task_dir, err)
        return 0

    try:
        raw_stdin = sys.stdin.read()
        payload = json.loads(raw_stdin) if raw_stdin.strip() else {}
        if not isinstance(payload, dict):
            payload = {}

        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        project_dir = Path(str(meta.get("project_dir", ""))).expanduser()
        redact_env = bool(meta.get("redact_env_files", True))
        env_secrets = load_env_secrets(project_dir) if redact_env else []

        event_name = args.event or str(payload.get("hook_event_name", ""))
        now_iso = datetime.now(timezone.utc).isoformat()
        status_path = task_dir / "status.json"

        if event_name == "Notification":
            notif_type = str(payload.get("notification_type", ""))
            message = redact_text(str(payload.get("message", "")), env_secrets)
            state = "waiting_for_approval" if notif_type == "ToolPermission" else "notification"
            _atomic_write_json(status_path, {
                "state": state,
                "notification_type": notif_type,
                "message": message[:500],
                "updated_at": now_iso,
                "updated_at_epoch": time.time(),
            })
            if notif_type == "ToolPermission":
                subprocess.Popen(
                    [sys.executable, str(Path(__file__).resolve()), "--sync-comment"],
                    env=os.environ.copy(),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )

        elif event_name == "AfterAgent":
            resp = str(payload.get("prompt_response") or "").strip()
            if resp:
                summary = redact_text(_summarize_turn(resp), env_secrets)
                progress_path = task_dir / "progress.log"
                fd = os.open(progress_path, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
                with os.fdopen(fd, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"ts": now_iso, "summary": summary}) + "\n")
            _atomic_write_json(status_path, {
                "state": "running",
                "updated_at": now_iso,
                "updated_at_epoch": time.time(),
            })
    except Exception as err:
        _log_hook_error(task_dir, err)

    print("{}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
