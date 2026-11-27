import json
import os
import re
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

REPO = "Harshul23/mac-bridge-queue"
ALLOWED_AUTHOR = "Harshul23"
PORT = 8765

WORKSPACE = Path.home().joinpath("agent-workspace").resolve()
WORKSPACE.mkdir(parents=True, exist_ok=True)

# --- Antigravity build requests (BUILD: issues) ---
# Headless Antigravity CLI (`agy -p`). Install: https://antigravity.google/docs/getting-started/
AGY = Path(os.environ.get("MACBRIDGE_AGY", str(Path.home() / ".local/bin/agy")))
BUILD_ROOT = WORKSPACE / "projects"
BUILD_ROOT.mkdir(parents=True, exist_ok=True)
BUILD_TIMEOUT_MIN = 30
# Never auto-approve everything. `auto` needs the CLI terminal sandbox; accept-edits is the default.
AGY_MODE = os.environ.get("MACBRIDGE_AGY_MODE", "accept-edits")
if AGY_MODE not in ("accept-edits", "plan", "auto"):
    raise SystemExit("MACBRIDGE_AGY_MODE must be one of: accept-edits, plan, auto")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
BUILD_PREAMBLE = (
    "Work only inside the current directory and create or edit files only here. "
    "Do not push to any remote, publish anything, or use credentials. "
    "When done, end with a short summary of what you built and how to run it.\n\nProject request:\n"
)
_build_lock = threading.Lock()

# Update project paths below if yours live outside ~/Projects
OCTO_DIR = Path.home() / "Projects/Octo-CLI"
LOWKEY_DIR = Path.home() / "Projects/lowkey"

# Strict allowlist: logical action name -> exact argv array (shell=False)
ALLOWED_ACTIONS: dict[str, list[str]] = {
    # --- System & M4 Health ---
    "system_status": ["/usr/bin/pmset", "-g", "batt"],
    "thermal_state": ["/usr/bin/pmset", "-g", "therm"],
    "disk_free": ["/bin/df", "-h", "/"],
    "top_memory": ["/usr/bin/top", "-l", "1", "-o", "mem", "-n", "10", "-stats", "pid,command,mem,cpu"],

    # --- Remote Power & Screen Control ---
    "stay_awake_1h": ["/usr/bin/caffeinate", "-dimsu", "-t", "3600"],
    "lock_screen": ["/usr/bin/pmset", "displaysleepnow"],

    # --- Quick Context & Apps ---
    "read_clipboard": ["/usr/bin/pbpaste"],
    "open_workspace": ["/usr/bin/open", str(WORKSPACE)],
    "list_workspace": ["/bin/ls", "-la", str(WORKSPACE)],
    "list_projects": ["/bin/ls", "-la", str(BUILD_ROOT)],
    "agy_version": [str(AGY), "--version"],

    # --- Dev Repos (Octo-CLI & Lowkey) ---
    "git_status_octo": ["/usr/bin/git", "-C", str(OCTO_DIR), "status", "-sb"],
    "git_pull_octo": ["/usr/bin/git", "-C", str(OCTO_DIR), "pull", "--ff-only"],
    "git_status_lowkey": ["/usr/bin/git", "-C", str(LOWKEY_DIR), "status", "-sb"],
    "git_pull_lowkey": ["/usr/bin/git", "-C", str(LOWKEY_DIR), "pull", "--ff-only"],
}

# Non-blocking background actions (don't wait 1h for caffeinate to finish)
DETACHED_ACTIONS = {"stay_awake_1h"}

_lock = threading.Lock()
_in_flight: set[str] = set()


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


def safe_workspace_file(filename: str) -> Path:
    if not filename or "/" in filename or "\\" in filename or filename.startswith("."):
        raise ValueError("Flat filenames only (e.g. `notes.md`).")
    target = (WORKSPACE / filename).resolve()
    if WORKSPACE not in target.parents:
        raise ValueError("Path escapes ~/agent-workspace.")
    return target


def execute_issue(title: str, body: str) -> str:
    title = title.strip()

    if title.startswith("RUN:"):
        action = title.removeprefix("RUN:").strip()
        if action not in ALLOWED_ACTIONS:
            return f"Rejected action `{action}`.\nAllowed: `{', '.join(ALLOWED_ACTIONS.keys())}`"

        cmd = ALLOWED_ACTIONS[action]
        if action in DETACHED_ACTIONS:
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return f"Started background action `{action}`."

        output = run_cmd(cmd, timeout=20)
        return f"```\n{output[:3500] or '(no output)'}\n```"

    if title.startswith("NOTE:"):
        filename = title.removeprefix("NOTE:").strip()
        try:
            target = safe_workspace_file(filename)
        except ValueError as err:
            return f"Rejected: {err}"
        target.write_text((body or "")[:20000], encoding="utf-8")
        return f"Saved `{target.name}` ({target.stat().st_size} bytes) to `~/agent-workspace`."

    if title.startswith("READ:"):
        filename = title.removeprefix("READ:").strip()
        try:
            target = safe_workspace_file(filename)
        except ValueError as err:
            return f"Rejected: {err}"
        if not target.is_file():
            return f"File `{filename}` not found in `~/agent-workspace`."
        content = target.read_text(encoding="utf-8", errors="replace")[:3500]
        return f"```\n{content or '(empty file)'}\n```"

    return "Ignored: title must start with `RUN:`, `NOTE:`, `READ:`, or `BUILD:`."


def gh_comment(number: str, body: str) -> None:
    run_cmd(["gh", "issue", "comment", number, "--repo", REPO, "--body", body])


def run_build(number: str, slug: str, request: str) -> None:
    """Runs in its own thread. The issue is already closed (claimed) before this starts."""
    try:
        project = BUILD_ROOT / slug
        project.mkdir(parents=True, exist_ok=True)
        cmd = [
            str(AGY), "-p", BUILD_PREAMBLE + request,
            "--mode", AGY_MODE,
            "--sandbox",
            "--disable-slash-commands",
            "--output-format", "json",
            "--print-timeout", f"{BUILD_TIMEOUT_MIN}m",
        ]
        print(f"[#{number}] BUILD {slug} starting (mode={AGY_MODE})", flush=True)
        res = subprocess.run(
            cmd, cwd=project, shell=False, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=BUILD_TIMEOUT_MIN * 60 + 60,
        )
        status, text = "UNKNOWN", res.stdout.strip()
        try:
            env = json.loads(res.stdout)
            status = env.get("status", "UNKNOWN")
            text = (env.get("response") or env.get("error") or "").strip()
        except ValueError:
            pass
        notes = res.stderr.strip()[-800:]
        reply = (
            f"BUILD RESULT `{slug}`: status {status}, exit {res.returncode}, in `~/agent-workspace/projects/{slug}`.\n"
            f"```\n{(text or '(no response)')[-2500:]}\n```"
        )
        if notes:
            # Headless mode soft-denies actions needing approval (exit 0) and says so on stderr.
            reply += f"\nCLI notices (stderr):\n```\n{notes}\n```"
    except Exception as err:
        reply = f"BUILD RESULT `{slug}` failed: {err}"
    try:
        gh_comment(number, reply)
        print(f"[#{number}] BUILD reported.", flush=True)
    except Exception as err:
        print(f"[#{number}] BUILD finished but comment failed: {err}", flush=True)
    finally:
        _build_lock.release()
        # Start any BUILD issue that arrived while the lock was busy, now instead of in <=5 min.
        threading.Thread(target=catch_up_sweep, args=("build-done",), daemon=True).start()


def process_issue(number: str, source: str) -> None:
    with _lock:
        if number in _in_flight:
            return
        _in_flight.add(number)

    build_started = False
    build_slot = False
    try:
        # Never trust webhook payload fields: re-read the issue from GitHub.
        issue = json.loads(run_cmd([
            "gh", "issue", "view", number, "--repo", REPO,
            "--json", "state,title,body,author",
        ]))
        if issue.get("state") != "OPEN":
            return
        author = (issue.get("author") or {}).get("login", "")
        title = issue.get("title", "")
        body = issue.get("body") or ""

        reply = None
        slug = ""
        if author.lower() != ALLOWED_AUTHOR.lower():
            reply = f"Rejected: unauthorized author `{author}`."
        elif title.startswith("BUILD:"):
            slug = title.removeprefix("BUILD:").strip()
            if not SLUG_RE.match(slug):
                reply = "Rejected: title must be `BUILD: <slug>` with a lowercase slug (a-z, 0-9, dashes, max 40)."
            elif not body.strip():
                reply = "Rejected: BUILD needs the project request in the issue body."
            elif len(body) > 20000:
                reply = "Rejected: request body over 20000 characters."
            elif not AGY.is_file():
                reply = f"Rejected: Antigravity CLI not found at `{AGY}`. Set MACBRIDGE_AGY."
            elif not _build_lock.acquire(blocking=False):
                print(f"[#{number}] BUILD busy, leaving open for the next sweep.", flush=True)
                return
            else:
                build_slot = True

        if slug and reply is None:
            # BUILD only: claim first (close with "Accepted") BEFORE running, so a failed
            # comment/close can never replay a long build. If this fails, nothing runs.
            run_cmd(["gh", "issue", "close", number, "--repo", REPO,
                     "--comment", "Accepted. Result follows in a new comment starting with `BUILD RESULT`."])
            print(f"[#{number}] ({source}) -> {title}", flush=True)
            threading.Thread(target=run_build, args=(number, slug, body), daemon=True).start()
            build_started = True
            return

        if slug and reply is not None:
            # Rejected BUILD: nothing runs, so close with the reason in one step.
            run_cmd(["gh", "issue", "close", number, "--repo", REPO, "--comment", reply])
            return

        # RUN:/NOTE:/READ:/ignored: original order, comment THEN close, so callers
        # waiting for the issue to close always find the result already posted.
        if reply is None:
            print(f"[#{number}] ({source}) -> {title}", flush=True)
            reply = execute_issue(title, body)
        gh_comment(number, reply)
        run_cmd(["gh", "issue", "close", number, "--repo", REPO])
        print(f"[#{number}] Done & closed.", flush=True)
    except Exception as err:
        print(f"[#{number}] Error: {err}", flush=True)
    finally:
        if build_slot and not build_started:
            _build_lock.release()
        with _lock:
            _in_flight.discard(number)


def catch_up_sweep(reason: str) -> None:
    try:
        raw = run_cmd([
            "gh", "issue", "list",
            "--repo", REPO,
            "--state", "open",
            "--json", "number",
            "--limit", "15",
        ])
        issues = json.loads(raw or "[]")
        if issues:
            print(f"[Sweep:{reason}] Found {len(issues)} open issue(s).", flush=True)
        for issue in reversed(issues):
            process_issue(str(issue["number"]), f"sweep:{reason}")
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

        # If wall clock jumped >15s more than monotonic clock, Mac just woke from sleep
        drift = (now_wall - last_wall) - (now_mono - last_mono)
        if drift > 15:
            time.sleep(3)  # Give Wi-Fi 3 seconds to reconnect after lid open
            catch_up_sweep("wake")
            last_safety_sweep = now_mono
        elif (now_mono - last_safety_sweep) >= 300:
            # 5-minute low-overhead fallback if webhook stream silently stalled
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
        if payload.get("action") not in ("opened", "reopened"):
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
    print("Running startup catch-up sweep...", flush=True)
    catch_up_sweep("startup")

    threading.Thread(target=wake_and_safety_monitor, daemon=True).start()

    print(f"Listening for instant webhooks on http://127.0.0.1:{PORT}/webhook ...", flush=True)
    HTTPServer(("127.0.0.1", PORT), WebhookHandler).serve_forever()