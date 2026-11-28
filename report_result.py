#!/usr/bin/env python3
"""Post-exit reporter for interactive Gemini CLI sessions launched by mac-bridge."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from redaction import (
    filter_git_diff_stat,
    filter_git_status_lines,
    load_env_secrets,
    redact_text,
    truncate_comment,
)

LABEL_COLORS = {
    "bridge:queued": "fbca04",
    "bridge:running": "0e8a16",
    "bridge:done": "1d76db",
    "bridge:failed": "d93f0b",
}


def _run_gh(args: list[str], input_text: str | None = None, timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["gh", *args],
        input=input_text,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _ensure_label(repo: str, name: str) -> None:
    color = LABEL_COLORS.get(name, "ededed")
    _run_gh(["label", "create", name, "--repo", repo, "--color", color, "--force"], timeout=15)


def _format_duration(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    mins, secs = divmod(total, 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours}h {mins}m {secs}s"
    if mins:
        return f"{mins}m {secs}s"
    return f"{secs}s"


def _read_milestones(task_dir: Path, limit: int = 12) -> list[str]:
    progress_path = task_dir / "progress.log"
    if not progress_path.is_file():
        return []
    milestones: list[str] = []
    for line in progress_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
            summary = str(item.get("summary", "")).strip()
            if summary:
                milestones.append(summary)
        except ValueError:
            milestones.append(line)
    if len(milestones) > limit:
        omitted = len(milestones) - limit
        return [f"... ({omitted} earlier turn(s) omitted)"] + milestones[-limit:]
    return milestones


def _collect_git_summary(project_dir: Path) -> tuple[list[str], list[str], bool]:
    if not project_dir.is_dir():
        return [], [], False
    check = subprocess.run(
        ["git", "-C", str(project_dir), "rev-parse", "--is-inside-work-tree"],
        capture_output=True, text=True, timeout=10,
    )
    if check.returncode != 0 or check.stdout.strip() != "true":
        return [], [], False

    status_res = subprocess.run(
        ["git", "-C", str(project_dir), "status", "--short"],
        capture_output=True, text=True, timeout=15,
    )
    diff_res = subprocess.run(
        ["git", "-C", str(project_dir), "diff", "--stat"],
        capture_output=True, text=True, timeout=15,
    )
    status_lines = filter_git_status_lines(status_res.stdout or "")
    diff_lines = filter_git_diff_stat(diff_res.stdout or "")
    return status_lines, diff_lines, True


def _notify_local(title: str, message: str) -> None:
    try:
        subprocess.run(
            [
                "/usr/bin/osascript", "-e",
                f"display notification {json.dumps(message[:200])} with title {json.dumps(title)}",
            ],
            capture_output=True, timeout=10,
        )
    except Exception:
        pass


def report_task(task_dir: Path, exit_code: int) -> int:
    meta_path = task_dir / "meta.json"
    if not meta_path.is_file():
        print(f"Missing meta.json in {task_dir}", file=sys.stderr)
        return 1

    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    issue_number = str(meta["issue_number"])
    repo = str(meta["repo"])
    project_key = str(meta.get("project_key", ""))
    project_dir = Path(str(meta.get("project_dir", ""))).expanduser()
    redact_env = bool(meta.get("redact_env_files", True))
    max_chars = int(meta.get("max_comment_chars", 6000))
    started_epoch = float(meta.get("started_at_epoch", time.time()))
    lock_file = Path(str(meta.get("lock_file", ""))) if meta.get("lock_file") else None

    try:
        duration = _format_duration(time.time() - started_epoch)
        milestones = _read_milestones(task_dir)
        status_lines, diff_lines, is_git = _collect_git_summary(project_dir)

        outcome = "Completed" if exit_code == 0 else "Failed"
        target_label = "bridge:done" if exit_code == 0 else "bridge:failed"

        sections: list[str] = [
            f"### Gemini CLI Session {outcome} (`#{issue_number}`)",
            "",
            f"- **Project:** `{project_key}` (`{project_dir}`)",
            f"- **Exit Code:** `{exit_code}`",
            f"- **Duration:** `{duration}`",
        ]

        sections.append("\n#### Turn Milestones")
        if milestones:
            sections.extend(f"- {m}" for m in milestones)
        else:
            sections.append("- _(no turn milestones recorded)_")

        if is_git:
            sections.append("\n#### Git Status (`--short`)")
            if status_lines:
                sections.append("```")
                sections.extend(status_lines)
                sections.append("```")
            else:
                sections.append("_Working tree clean (sensitive files excluded)._")

            sections.append("\n#### Git Diff (`--stat`)")
            if diff_lines:
                sections.append("```")
                sections.extend(diff_lines)
                sections.append("```")
            else:
                sections.append("_No unstaged diff (sensitive files excluded)._")
        else:
            sections.append("\n#### Workspace Changes\n_Target directory is not a git repository._")

        raw_comment = "\n".join(sections)
        env_secrets = load_env_secrets(project_dir) if redact_env else []
        redacted_comment = redact_text(raw_comment, env_secrets)
        final_comment = truncate_comment(redacted_comment, max_chars)

        comment_res = _run_gh(
            ["issue", "comment", issue_number, "--repo", repo, "--body-file", "-"],
            input_text=final_comment,
            timeout=30,
        )
        if comment_res.returncode != 0:
            print(f"Failed to post comment on #{issue_number}: {comment_res.stderr}", file=sys.stderr)

        _ensure_label(repo, target_label)
        edit_res = _run_gh([
            "issue", "edit", issue_number, "--repo", repo,
            "--remove-label", "bridge:running",
            "--add-label", target_label,
        ], timeout=30)
        if edit_res.returncode != 0:
            # Fallback in case bridge:running was already removed
            _run_gh(["issue", "edit", issue_number, "--repo", repo, "--add-label", target_label], timeout=30)

        status_path = task_dir / "status.json"
        status_path.write_text(json.dumps({
            "state": "done" if exit_code == 0 else "failed",
            "exit_code": exit_code,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }, indent=2) + "\n", encoding="utf-8")

        _notify_local(
            f"Mac Bridge: #{issue_number} {outcome.lower()}",
            f"Project {project_key} exited {exit_code} in {duration}.",
        )
        return 0 if comment_res.returncode == 0 else 1
    finally:
        if lock_file:
            try:
                lock_file.unlink(missing_ok=True)
            except OSError:
                pass


def main() -> int:
    if len(sys.argv) < 2:
        print("Usage: report_result.py <task_dir> [exit_code]", file=sys.stderr)
        return 2
    task_dir = Path(sys.argv[1]).expanduser().resolve()
    exit_code = int(sys.argv[2]) if len(sys.argv) > 2 else 0
    return report_task(task_dir, exit_code)


if __name__ == "__main__":
    raise SystemExit(main())
