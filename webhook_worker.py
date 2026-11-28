from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from redaction import redact_text

CONFIG_PATH = Path(os.environ.get("MACBRIDGE_CONFIG", str(Path.home() / ".config/mac-bridge/config.json"))).expanduser()
STATE_DIR = Path(os.environ.get("MACBRIDGE_STATE_DIR", str(Path.home() / ".local/state/mac-bridge"))).expanduser()
LOCK_DIR = STATE_DIR / "locks"
TASKS_DIR = STATE_DIR / "tasks"
SCRIPT_DIR = Path(__file__).resolve().parent
REPORTER_SCRIPT = SCRIPT_DIR / "report_result.py"

BRIDGE_LABELS = {
    "bridge:queued": ("fbca04", "Queued for Mac Bridge"),
    "bridge:running": ("0e8a16", "Interactive Antigravity CLI session running"),
    "bridge:done": ("1d76db", "Mac Bridge session completed"),
    "bridge:failed": ("d93f0b", "Mac Bridge session failed"),
}
TERMINAL_LABELS = {"bridge:running", "bridge:done", "bridge:failed"}
MAX_PROMPT_CHARS = 20000
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_AGY_FALLBACK_CANDIDATES = (
    "~/.local/bin/agy",
    "/opt/homebrew/bin/agy",
    "/usr/local/bin/agy",
)


@dataclass
class RuntimeConfig:
    repo: str
    allowed_author: str
    port: int
    workspace: Path
    agy_bin: Path
    redact_env_files: bool
    max_comment_chars: int
    allowed_projects: dict[str, str]
    allowed_actions: dict[str, list[str]]


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def _write_private_file(path: Path, content: str, mode: int = 0o600) -> None:
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(content)
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def load_config(config_path: Path = CONFIG_PATH) -> dict:
    if not config_path.is_file():
        raise SystemExit(
            f"Missing config at {config_path}. Run install.sh or create it with "
            "'repo' and 'allowed_author'."
        )
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except ValueError as err:
        raise SystemExit(f"Invalid JSON in {config_path}: {err}") from err
    for key in ("repo", "allowed_author"):
        if not isinstance(data.get(key), str) or not data[key].strip():
            raise SystemExit(f"Missing required string '{key}' in {config_path}.")
    return data


def resolve_agy_bin(cfg: dict) -> Path:
    """Resolve agy binary from MACBRIDGE_AGY, config 'agy_bin', PATH, or standard install paths."""
    env_override = os.environ.get("MACBRIDGE_AGY", "").strip()
    if env_override:
        return Path(env_override).expanduser()

    cfg_bin = cfg.get("agy_bin")
    if isinstance(cfg_bin, str) and cfg_bin.strip():
        return Path(cfg_bin.strip()).expanduser()

    which_agy = shutil.which("agy")
    if which_agy:
        return Path(which_agy)

    for candidate in _AGY_FALLBACK_CANDIDATES:
        p = Path(candidate).expanduser()
        if p.is_file() and os.access(p, os.X_OK):
            return p

    return Path(_AGY_FALLBACK_CANDIDATES[0]).expanduser()


def validate_agy_bin(agy_bin: Path) -> Path:
    """Validate that agy_bin exists and is executable."""
    resolved = agy_bin.expanduser()
    if not resolved.is_file() or not os.access(resolved, os.X_OK):
        raise ValueError(
            f"Antigravity CLI not found or not executable at `{resolved}`. "
            "Set `agy_bin` in `~/.config/mac-bridge/config.json` or `MACBRIDGE_AGY`."
        )
    return resolved


def build_allowed_actions(workspace: Path, agy_bin: Path, allowed_projects: dict[str, str]) -> dict[str, list[str]]:
    actions: dict[str, list[str]] = {
        "system_status": ["/usr/bin/pmset", "-g", "batt"],
        "thermal_state": ["/usr/bin/pmset", "-g", "therm"],
        "disk_free": ["/bin/df", "-h", "/"],
        "top_memory": ["/usr/bin/top", "-l", "1", "-o", "mem", "-n", "10", "-stats", "pid,command,mem,cpu"],
        "stay_awake_1h": ["/usr/bin/caffeinate", "-dimsu", "-t", "3600"],
        "lock_screen": ["/usr/bin/pmset", "displaysleepnow"],
        "read_clipboard": ["/usr/bin/pbpaste"],
        "open_workspace": ["/usr/bin/open", str(workspace)],
        "list_workspace": ["/bin/ls", "-la", str(workspace)],
        "agy_version": [str(agy_bin), "--version"],
    }
    for proj_name, proj_path in allowed_projects.items():
        if not re.match(r"^[a-zA-Z0-9_-]+$", str(proj_name)):
            continue
        proj_dir = Path(str(proj_path)).expanduser()
        actions[f"git_status_{proj_name}"] = ["/usr/bin/git", "-C", str(proj_dir), "status", "-sb"]
        actions[f"git_pull_{proj_name}"] = ["/usr/bin/git", "-C", str(proj_dir), "pull", "--ff-only"]
    return actions


def init_runtime(config_path: Path = CONFIG_PATH) -> RuntimeConfig:
    cfg = load_config(config_path)
    repo = cfg["repo"].strip()
    allowed_author = cfg["allowed_author"].strip()
    port = int(os.environ.get("MACBRIDGE_PORT", cfg.get("port", 8765)))
    workspace = Path(os.environ.get("MACBRIDGE_WORKSPACE", cfg.get("workspace", "~/agent-workspace"))).expanduser().resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    agy_bin = resolve_agy_bin(cfg)
    redact_env_files = bool(cfg.get("redact_env_files", True))
    max_comment_chars = int(cfg.get("max_comment_chars", 6000))

    allowed_projects = cfg.get("allowed_projects") or {}
    if not isinstance(allowed_projects, dict):
        raise SystemExit(f"'allowed_projects' in {config_path} must be an object mapping name -> path.")

    for d in (STATE_DIR, LOCK_DIR, TASKS_DIR):
        _ensure_private_dir(d)

    allowed_actions = build_allowed_actions(workspace, agy_bin, allowed_projects)
    return RuntimeConfig(
        repo=repo,
        allowed_author=allowed_author,
        port=port,
        workspace=workspace,
        agy_bin=agy_bin,
        redact_env_files=redact_env_files,
        max_comment_chars=max_comment_chars,
        allowed_projects=allowed_projects,
        allowed_actions=allowed_actions,
    )


_runtime: RuntimeConfig | None = None
DETACHED_ACTIONS = {"stay_awake_1h"}

_lock = threading.Lock()
_in_flight: set[str] = set()
_labels_ensured = False
_labels_lock = threading.Lock()


def get_runtime() -> RuntimeConfig:
    global _runtime
    if _runtime is None:
        _runtime = init_runtime()
    return _runtime


def run_cmd(args: list[str], timeout: int = 25) -> str:
    res = subprocess.run(
        args,
        shell=False,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or f"Command failed: {' '.join(args)}")
    return res.stdout.strip()


def gh_comment(number: str, body: str, repo: str | None = None, max_chars: int | None = None) -> None:
    rt = get_runtime()
    target_repo = repo or rt.repo
    limit = max_chars if max_chars is not None else rt.max_comment_chars
    res = subprocess.run(
        ["gh", "issue", "comment", number, "--repo", target_repo, "--body-file", "-"],
        input=redact_text(body)[:limit],
        shell=False,
        capture_output=True,
        text=True,
        timeout=25,
    )
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or "gh issue comment failed")


def ensure_bridge_labels(repo: str | None = None) -> None:
    global _labels_ensured
    target_repo = repo or get_runtime().repo
    with _labels_lock:
        if _labels_ensured:
            return
        for name, (color, desc) in BRIDGE_LABELS.items():
            try:
                run_cmd([
                    "gh", "label", "create", name,
                    "--repo", target_repo,
                    "--color", color,
                    "--description", desc,
                    "--force",
                ], timeout=15)
            except Exception as err:
                print(f"Warning: could not ensure label {name}: {err}", flush=True)
        _labels_ensured = True


def safe_workspace_file(filename: str, workspace: Path | None = None) -> Path:
    root = workspace or get_runtime().workspace
    if not filename or "/" in filename or "\\" in filename or filename.startswith("."):
        raise ValueError("Flat filenames only (e.g. `notes.md`).")
    target = (root / filename).resolve()
    if root not in target.parents:
        raise ValueError("Path escapes ~/agent-workspace.")
    return target


def execute_utility_issue(title: str, body: str, rt: RuntimeConfig | None = None) -> str | None:
    """Handle synchronous utility prefixes (RUN:, NOTE:, READ:, retired CMD:).
    Returns reply string if handled, or None if the issue is an interactive task."""
    rt = rt or get_runtime()
    title = title.strip()

    if title.startswith("RUN:"):
        action = title.removeprefix("RUN:").strip()
        if action not in rt.allowed_actions:
            return f"Rejected action `{action}`.\nAllowed: `{', '.join(rt.allowed_actions.keys())}`"
        cmd = rt.allowed_actions[action]
        if action == "agy_version":
            try:
                validate_agy_bin(rt.agy_bin)
            except ValueError as err:
                return f"Rejected: {err}"
        if action in DETACHED_ACTIONS:
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return f"Started background action `{action}`."
        output = redact_text(run_cmd(cmd, timeout=20))
        return f"```\n{output[:3500] or '(no output)'}\n```"

    if title.startswith("CMD:"):
        return (
            "Rejected: `CMD:` (`allowed_commands`) has been retired. "
            "Open a task issue targeting a configured `allowed_projects` entry "
            "(e.g. `TASK: <project> <request>`) to run interactively in Antigravity CLI."
        )

    if title.startswith("NOTE:"):
        filename = title.removeprefix("NOTE:").strip()
        try:
            target = safe_workspace_file(filename, rt.workspace)
        except ValueError as err:
            return f"Rejected: {err}"
        target.write_text((body or "")[:20000], encoding="utf-8")
        return f"Saved `{target.name}` ({target.stat().st_size} bytes) to `~/agent-workspace`."

    if title.startswith("READ:"):
        filename = title.removeprefix("READ:").strip()
        try:
            target = safe_workspace_file(filename, rt.workspace)
        except ValueError as err:
            return f"Rejected: {err}"
        if not target.is_file():
            return f"File `{filename}` not found in `~/agent-workspace`."
        content = redact_text(target.read_text(encoding="utf-8", errors="replace"))[:3500]
        return f"```\n{content or '(empty file)'}\n```"

    return None


def _sanitize_prompt(text: str) -> str:
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _CONTROL_CHARS_RE.sub("", cleaned)
    return cleaned.strip()


def parse_task_issue(
    title: str,
    body: str,
    allowed_projects: dict[str, str] | None = None,
) -> tuple[str, Path, str]:
    """Resolve (project_key, project_dir, sanitized_prompt) from issue title/body.

    Raises ValueError with a user-facing explanation if invalid.
    """
    projects = get_runtime().allowed_projects if allowed_projects is None else allowed_projects
    if not projects:
        raise ValueError("No `allowed_projects` configured in `~/.config/mac-bridge/config.json`.")

    body_project = ""
    lines = (body or "").splitlines()
    while lines:
        stripped = lines[0].strip()
        if stripped.upper().startswith("PROJECT:"):
            body_project = stripped.split(":", 1)[1].strip()
            lines.pop(0)
        elif not stripped:
            lines.pop(0)
        else:
            break
    body_prompt = "\n".join(lines).strip()

    title_clean = title.strip()
    title_project = ""
    title_task = title_clean

    upper_title = title_clean.upper()
    for prefix in ("TASK:", "AGY:", "BUILD:"):
        if upper_title.startswith(prefix):
            rest = title_clean[len(prefix):].strip()
            if not body_project and rest:
                parts = rest.split(None, 1)
                candidate = parts[0].strip("[]():")
                if candidate in projects:
                    title_project = candidate
                    title_task = parts[1].strip(" -:\t") if len(parts) > 1 else ""
                else:
                    title_task = rest
            else:
                title_task = rest
            break
    else:
        if ":" in title_clean and not body_project:
            prefix_part, remainder = title_clean.split(":", 1)
            candidate = prefix_part.strip()
            if candidate in projects:
                title_project = candidate
                title_task = remainder.strip()

    project_key = body_project or title_project
    if not project_key:
        allowed_keys = "`, `".join(projects.keys())
        raise ValueError(
            "Could not resolve target project from issue. "
            f"Use `TASK: <project> <summary>`, `<project>: <summary>`, or `PROJECT: <project>` in the body. "
            f"Configured `allowed_projects`: `{allowed_keys}`."
        )

    if project_key not in projects:
        allowed_keys = "`, `".join(projects.keys())
        raise ValueError(f"Unknown project `{project_key}`. Configured `allowed_projects`: `{allowed_keys}`.")

    project_dir = Path(str(projects[project_key])).expanduser().resolve()
    if not project_dir.is_dir():
        raise ValueError(f"Configured directory for `{project_key}` does not exist: `{project_dir}`.")

    combined = "\n\n".join(part for part in (title_task, body_prompt) if part).strip()
    prompt = _sanitize_prompt(combined)
    if not prompt:
        raise ValueError("Task prompt is empty. Provide a task description in the issue title or body.")
    if len(prompt) > MAX_PROMPT_CHARS:
        raise ValueError(f"Task prompt exceeds {MAX_PROMPT_CHARS} characters.")

    return project_key, project_dir, prompt


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _read_lock_info(lock_path: Path) -> tuple[int | None, float]:
    try:
        mtime = lock_path.stat().st_mtime
        raw = lock_path.read_text(encoding="utf-8").strip()
    except OSError:
        return None, 0.0
    if not raw:
        return None, mtime
    try:
        data = json.loads(raw)
        if isinstance(data, dict) and "pid" in data:
            return int(data["pid"]), float(data.get("timestamp", mtime))
    except (ValueError, TypeError):
        pass
    first_line = raw.splitlines()[0].strip()
    try:
        return int(first_line), mtime
    except ValueError:
        return None, mtime


def acquire_issue_lock(number: str, lock_dir: Path = LOCK_DIR) -> Path | None:
    """Atomically acquire ~/.local/state/mac-bridge/locks/issue-<num>.lock via O_CREAT | O_EXCL.

    Returns the lock Path on success, or None if a live lock already exists.
    """
    _ensure_private_dir(lock_dir)
    lock_path = lock_dir / f"issue-{number}.lock"

    for attempt in range(2):
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pid, ts = _read_lock_info(lock_path)
            if pid is not None and _is_pid_alive(pid):
                return None
            # Handle brief mid-write window right after O_CREAT
            if pid is None and (time.time() - ts) < 2.0:
                return None
            # Stale lock from dead PID -> clean up and retry once
            if attempt == 0:
                try:
                    lock_path.unlink(missing_ok=True)
                except OSError:
                    return None
                continue
            return None

        try:
            payload = json.dumps({
                "pid": os.getpid(),
                "issue_number": number,
                "timestamp": time.time(),
            }) + "\n"
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            return lock_path
        except Exception:
            lock_path.unlink(missing_ok=True)
            raise
    return None


def stage_task(
    number: str,
    project_key: str,
    project_dir: Path,
    prompt: str,
    lock_path: Path,
    *,
    tasks_dir: Path = TASKS_DIR,
    repo: str | None = None,
    agy_bin: Path | None = None,
    redact_env_files: bool | None = None,
    max_comment_chars: int | None = None,
    reporter_script: Path = REPORTER_SCRIPT,
) -> tuple[Path, Path]:
    """Stage prompt.txt (0600), meta.json (0600), and launch.sh (0700) under tasks/<num>/."""
    if repo is None or agy_bin is None or redact_env_files is None or max_comment_chars is None:
        rt = get_runtime()
        repo = rt.repo if repo is None else repo
        agy_bin = rt.agy_bin if agy_bin is None else agy_bin
        redact_env_files = rt.redact_env_files if redact_env_files is None else redact_env_files
        max_comment_chars = rt.max_comment_chars if max_comment_chars is None else max_comment_chars

    task_dir = tasks_dir / number
    _ensure_private_dir(task_dir)

    # Clear leftover per-run state files if an issue is explicitly re-run after clearing labels
    for stale in ("progress.log", "status.json", "status_comment_id", "hook_errors.log"):
        (task_dir / stale).unlink(missing_ok=True)

    prompt_path = task_dir / "prompt.txt"
    _write_private_file(prompt_path, prompt + "\n", mode=0o600)

    now_epoch = time.time()
    now_iso = datetime.now(timezone.utc).isoformat()
    meta = {
        "issue_number": number,
        "repo": repo,
        "project_key": project_key,
        "project_dir": str(project_dir),
        "started_at": now_iso,
        "started_at_epoch": now_epoch,
        "agy_bin": str(agy_bin),
        "redact_env_files": redact_env_files,
        "max_comment_chars": max_comment_chars,
        "lock_file": str(lock_path),
    }
    meta_path = task_dir / "meta.json"
    _write_private_file(meta_path, json.dumps(meta, indent=2) + "\n", mode=0o600)

    q_task_dir = shlex.quote(str(task_dir))
    q_proj_dir = shlex.quote(str(project_dir))
    q_agy = shlex.quote(str(agy_bin))
    q_lock = shlex.quote(str(lock_path))
    q_python = shlex.quote(sys.executable)
    q_reporter = shlex.quote(str(reporter_script))
    q_issue = shlex.quote(number)
    q_proj_key = shlex.quote(project_key)

    launch_script = f"""#!/usr/bin/env bash
set -u

ISSUE_NUM={q_issue}
PROJECT_KEY={q_proj_key}
TASK_DIR={q_task_dir}
PROJECT_DIR={q_proj_dir}
AGY_BIN={q_agy}
LOCK_FILE={q_lock}
PYTHON_BIN={q_python}
REPORTER_BIN={q_reporter}

# Update lock file atomically to track this interactive shell PID
"$PYTHON_BIN" -c 'import json, os, sys, time; p = sys.argv[1]; tmp = p + ".tmp"; fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600); f = os.fdopen(fd, "w"); f.write(json.dumps({{"pid": int(sys.argv[2]), "issue_number": sys.argv[3], "timestamp": time.time()}}) + "\\n"); f.close(); os.replace(tmp, p)' "$LOCK_FILE" "$$" "$ISSUE_NUM" || true

cleanup_and_report() {{
  local exit_code=$?
  trap - EXIT HUP TERM
  "$PYTHON_BIN" "$REPORTER_BIN" "$TASK_DIR" "$exit_code" || true
  rm -f "$LOCK_FILE"
}}
trap 'exit 129' HUP
trap 'exit 143' TERM
trap cleanup_and_report EXIT

cd "$PROJECT_DIR" || exit 1
echo "=== Mac Bridge Task #$ISSUE_NUM (project: $PROJECT_KEY) ==="
echo "Directory: $PROJECT_DIR"
echo ""

"$AGY_BIN" --prompt-interactive "$(< "$TASK_DIR/prompt.txt")"
"""
    launch_path = task_dir / "launch.sh"
    _write_private_file(launch_path, launch_script, mode=0o700)
    return task_dir, launch_path


def launch_in_terminal(launch_path: Path) -> None:
    """Open launch.sh in a foreground Terminal.app window via osascript."""
    applescript = (
        "on run argv\n"
        "  set launchPath to item 1 of argv\n"
        '  tell application "Terminal"\n'
        "    activate\n"
        '    do script "exec bash " & quoted form of launchPath\n'
        "  end tell\n"
        "end run\n"
    )
    res = subprocess.run(
        ["/usr/bin/osascript", "-", str(launch_path)],
        input=applescript,
        shell=False,
        capture_output=True,
        text=True,
        timeout=20,
    )
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or f"osascript exited with {res.returncode}")


def process_issue(
    number: str,
    source: str,
    rt: RuntimeConfig | None = None,
    *,
    lock_dir: Path = LOCK_DIR,
    tasks_dir: Path = TASKS_DIR,
) -> None:
    if not re.fullmatch(r"\d+", number):
        return
    rt = rt or get_runtime()

    with _lock:
        if number in _in_flight:
            print(f"[#{number}] ({source}) Duplicate delivery ignored; already in flight.", flush=True)
            return
        _in_flight.add(number)

    lock_path: Path | None = None
    launched = False
    label_applied = False
    try:
        # Never trust webhook payload fields: re-read authoritative state from GitHub.
        issue = json.loads(run_cmd([
            "gh", "issue", "view", number, "--repo", rt.repo,
            "--json", "state,title,body,author,labels",
        ]))
        if issue.get("state") != "OPEN":
            return

        author = (issue.get("author") or {}).get("login", "")
        title = issue.get("title", "")
        body = issue.get("body") or ""
        label_names = {
            lbl.get("name", "")
            for lbl in (issue.get("labels") or [])
            if isinstance(lbl, dict)
        }

        if author.lower() != rt.allowed_author.lower():
            gh_comment(number, f"Rejected: unauthorized author `{author}`.", repo=rt.repo, max_chars=rt.max_comment_chars)
            run_cmd(["gh", "issue", "close", number, "--repo", rt.repo])
            return

        utility_reply = execute_utility_issue(title, body, rt=rt)
        if utility_reply is not None:
            print(f"[#{number}] ({source}) -> {title}", flush=True)
            gh_comment(number, utility_reply, repo=rt.repo, max_chars=rt.max_comment_chars)
            run_cmd(["gh", "issue", "close", number, "--repo", rt.repo])
            print(f"[#{number}] Utility done & closed.", flush=True)
            return

        # Idempotency gate: skip issues already running, completed, or failed
        blocking_labels = label_names & TERMINAL_LABELS
        if blocking_labels:
            print(f"[#{number}] ({source}) Skipping: already has label(s) {sorted(blocking_labels)}.", flush=True)
            return

        # Validate project + prompt + agy binary before acquiring lock / mutating labels
        try:
            project_key, project_dir, prompt = parse_task_issue(title, body, allowed_projects=rt.allowed_projects)
            agy_bin = validate_agy_bin(rt.agy_bin)
        except ValueError as err:
            ensure_bridge_labels(repo=rt.repo)
            gh_comment(number, f"Rejected: {err}", repo=rt.repo, max_chars=rt.max_comment_chars)
            run_cmd(["gh", "issue", "edit", number, "--repo", rt.repo, "--add-label", "bridge:failed"])
            run_cmd(["gh", "issue", "close", number, "--repo", rt.repo])
            return

        # Atomic lock acquisition
        lock_path = acquire_issue_lock(number, lock_dir=lock_dir)
        if lock_path is None:
            print(f"[#{number}] ({source}) Duplicate delivery ignored; live lock exists.", flush=True)
            return

        # Immediately apply bridge:running (and remove bridge:queued if present)
        ensure_bridge_labels(repo=rt.repo)
        edit_cmd = ["gh", "issue", "edit", number, "--repo", rt.repo, "--add-label", "bridge:running"]
        if "bridge:queued" in label_names:
            edit_cmd += ["--remove-label", "bridge:queued"]
        run_cmd(edit_cmd, timeout=25)
        label_applied = True

        # Stage prompt, metadata, and self-contained launch script
        task_dir, launch_path = stage_task(
            number,
            project_key,
            project_dir,
            prompt,
            lock_path,
            tasks_dir=tasks_dir,
            repo=rt.repo,
            agy_bin=agy_bin,
            redact_env_files=rt.redact_env_files,
            max_comment_chars=rt.max_comment_chars,
        )

        print(f"[#{number}] ({source}) Launching interactive Antigravity CLI for `{project_key}` in Terminal.app", flush=True)
        launch_in_terminal(launch_path)
        launched = True

        gh_comment(
            number,
            f"Interactive Antigravity CLI session opened on Mac in `Terminal.app` for project `{project_key}` "
            f"(`{project_dir}`).\n"
            f"Staged task directory: `{task_dir}`",
            repo=rt.repo,
            max_chars=rt.max_comment_chars,
        )
        print(f"[#{number}] Terminal launched & acknowledged.", flush=True)
    except Exception as err:
        print(f"[#{number}] Error: {err}", flush=True)
        if not launched:
            if label_applied:
                try:
                    run_cmd([
                        "gh", "issue", "edit", number, "--repo", rt.repo,
                        "--remove-label", "bridge:running", "--add-label", "bridge:failed",
                    ])
                except Exception:
                    pass
                try:
                    gh_comment(
                        number,
                        f"Failed to launch interactive Antigravity CLI session: `{err}`",
                        repo=rt.repo,
                        max_chars=rt.max_comment_chars,
                    )
                except Exception:
                    pass
            if lock_path is not None:
                lock_path.unlink(missing_ok=True)
    finally:
        with _lock:
            _in_flight.discard(number)


def catch_up_sweep(reason: str) -> None:
    try:
        rt = get_runtime()
        raw = run_cmd([
            "gh", "issue", "list",
            "--repo", rt.repo,
            "--state", "open",
            "--json", "number",
            "--limit", "15",
        ])
        issues = json.loads(raw or "[]")
        if issues:
            print(f"[Sweep:{reason}] Found {len(issues)} open issue(s).", flush=True)
        for issue in reversed(issues):
            process_issue(str(issue["number"]), f"sweep:{reason}", rt=rt)
    except Exception as err:
        print(f"[Sweep:{reason}] Failed: {err}", flush=True)


def wake_and_safety_monitor() -> None:
    last_wall = time.time()
    last_mono = time.monotonic()
    last_safety_sweep = last_mono

    while True:
        time.sleep(5)
        now_wall = time.time()
        now_mono = time.monotonic()

        drift = (now_wall - last_wall) - (now_mono - last_mono)
        if drift > 15:
            time.sleep(3)
            catch_up_sweep("wake")
            last_safety_sweep = now_mono
        elif (now_mono - last_safety_sweep) >= 300:
            catch_up_sweep("5m-fallback")
            last_safety_sweep = now_mono

        last_wall = now_wall
        last_mono = now_mono


class WebhookHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path != "/webhook":
            self.send_response(404)
            self.end_headers()
            return

        length = int(self.headers.get("Content-Length", 0))
        payload = json.loads(self.rfile.read(length) or b"{}")

        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

        if self.headers.get("X-GitHub-Event") != "issues":
            return
        action = payload.get("action")
        if action == "labeled":
            label_name = (payload.get("label") or {}).get("name")
            if label_name != "bridge:queued":
                return
        elif action not in ("opened", "reopened"):
            return

        issue = payload.get("issue", {})
        threading.Thread(
            target=process_issue,
            args=(str(issue.get("number", "")), "webhook"),
            daemon=True,
        ).start()

    def log_message(self, format, *args):
        pass


if __name__ == "__main__":
    rt = get_runtime()
    print("Running startup catch-up sweep...", flush=True)
    catch_up_sweep("startup")

    threading.Thread(target=wake_and_safety_monitor, daemon=True).start()

    print(f"Listening for instant webhooks on http://127.0.0.1:{rt.port}/webhook ...", flush=True)
    HTTPServer(("127.0.0.1", rt.port), WebhookHandler).serve_forever()
