import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

CONFIG_PATH = Path.home() / ".config/mac-bridge/config.json"


def load_config() -> dict:
    if not CONFIG_PATH.is_file():
        raise SystemExit(
            f"Missing config at {CONFIG_PATH}. Run install.sh or create it with "
            "'repo' and 'allowed_author'."
        )
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except ValueError as err:
        raise SystemExit(f"Invalid JSON in {CONFIG_PATH}: {err}") from err
    for key in ("repo", "allowed_author"):
        if not isinstance(data.get(key), str) or not data[key].strip():
            raise SystemExit(f"Missing required string '{key}' in {CONFIG_PATH}.")
    return data


_cfg = load_config()
REPO: str = _cfg["repo"].strip()
ALLOWED_AUTHOR: str = _cfg["allowed_author"].strip()
PORT: int = int(os.environ.get("MACBRIDGE_PORT", _cfg.get("port", 8765)))

WORKSPACE = Path(os.environ.get("MACBRIDGE_WORKSPACE", _cfg.get("workspace", "~/agent-workspace"))).expanduser().resolve()
WORKSPACE.mkdir(parents=True, exist_ok=True)

# --- Antigravity build requests (BUILD: issues) ---
# Headless Antigravity CLI (`agy -p`). Install: https://antigravity.google/docs/getting-started/
AGY = Path(os.environ.get("MACBRIDGE_AGY", _cfg.get("agy_bin", "~/.local/bin/agy"))).expanduser()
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
MODEL_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{0,59}$")
OPEN_RE = re.compile(r"^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+){0,3}\.html?$")
OPEN_BIN = "/usr/bin/open"
_build_lock = threading.Lock()

# Optional project paths from config.json: {"name": "~/Projects/name"}
ALLOWED_PROJECTS: dict[str, str] = _cfg.get("allowed_projects") or {}
if not isinstance(ALLOWED_PROJECTS, dict):
    raise SystemExit(f"'allowed_projects' in {CONFIG_PATH} must be an object mapping name -> path.")

# Strict allowlist: logical action name -> exact argv array (shell=False)
ALLOWED_ACTIONS: dict[str, list[str]] = {
    # --- System & Mac Health ---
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
    "agy_models": [str(AGY), "models"],
}

for _proj_name, _proj_path in ALLOWED_PROJECTS.items():
    if not re.match(r"^[a-zA-Z0-9_-]+$", str(_proj_name)):
        continue
    _proj_dir = Path(str(_proj_path)).expanduser()
    ALLOWED_ACTIONS[f"git_status_{_proj_name}"] = ["/usr/bin/git", "-C", str(_proj_dir), "status", "-sb"]
    ALLOWED_ACTIONS[f"git_pull_{_proj_name}"] = ["/usr/bin/git", "-C", str(_proj_dir), "pull", "--ff-only"]

# Non-blocking background actions (don't wait 1h for caffeinate to finish)
DETACHED_ACTIONS = {"stay_awake_1h"}

# --- Terminal command requests (CMD: issues) ---
# CMD runs command *profiles* approved in the LOCAL config file (~/.config/mac-bridge/config.json,
# key "allowed_commands"). An issue can only pick a profile and supply validated arguments; it can
# never supply the executable or an arbitrary shell line. Only the Mac's owner edits the config.
CMD_NAME_RE = re.compile(r"^[a-z0-9_]{1,40}$")
CMD_PROJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
CMD_TIMEOUT_DEFAULT = 120
CMD_TIMEOUT_MAX = 900
CMD_OUTPUT_TAIL = 3500
# Executables must live in one of these directories (or resolve there via PATH).
ALLOWED_BIN_DIRS = tuple(
    d if d.endswith("/") else d + "/"
    for d in (
        "/usr/bin", "/bin", "/usr/local/bin", "/opt/homebrew/bin",
        str(Path.home() / ".local/bin"),
    )
)
# Minimal, non-interactive environment for commands. git uses ~/.gitconfig and the gh
# credential helper via HOME; prompts are disabled so a command can never hang waiting for input.
CMD_ENV = {
    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
    "HOME": str(Path.home()),
    "LANG": "en_US.UTF-8",
    "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
    "GIT_TERMINAL_PROMPT": "0",
    "GCM_INTERACTIVE": "never",
    "NONINTERACTIVE": "1",
    "CI": "1",
    "npm_config_yes": "true",
}
_cmd_lock = threading.Lock()  # one terminal command at a time

# Output redaction: command results are posted to the (private) queue repo, but a build
# log can still leak a token. Mask common secret shapes before anything is posted.
_SECRET_RES = [
    re.compile(r"(gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16})"),
    re.compile(r"(?i)\b(token|password|passwd|secret|api[_-]?key|authorization)([\"']?\s*[:=]\s*[\"']?)([^\s\"']{8,})"),
]


def redact(text: str) -> str:
    text = _SECRET_RES[0].sub("***", text)
    return _SECRET_RES[1].sub(lambda m: m.group(1) + m.group(2) + "***", text)


def load_command_profiles(raw) -> dict:
    """Validate 'allowed_commands' from config.json. Bad entries are skipped with a log line,
    never fatal, so a typo in one profile can't take down the worker."""
    profiles: dict[str, dict] = {}
    if raw in (None, {}):
        return profiles
    if not isinstance(raw, dict):
        print("config: 'allowed_commands' must be an object; ignoring it.", flush=True)
        return profiles
    for name, spec in raw.items():
        name = str(name)
        if not CMD_NAME_RE.match(name) or not isinstance(spec, dict):
            print(f"config: skipping invalid command profile {name!r}.", flush=True)
            continue
        argv = spec.get("argv")
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) and a for a in argv):
            print(f"config: profile {name!r} needs a non-empty string list 'argv'; skipping.", flush=True)
            continue
        exe = argv[0]
        if "/" in exe:
            exe_path = Path(exe).expanduser()
            resolved = str(exe_path)
            if not resolved.startswith(ALLOWED_BIN_DIRS) or not exe_path.is_file():
                print(f"config: profile {name!r} executable must be an existing file under "
                      f"{ALLOWED_BIN_DIRS}; skipping.", flush=True)
                continue
        else:
            resolved = shutil.which(exe) or ""
            if not resolved or not resolved.startswith(ALLOWED_BIN_DIRS):
                print(f"config: profile {name!r} executable {exe!r} not found under "
                      f"{ALLOWED_BIN_DIRS}; skipping.", flush=True)
                continue
        args_spec = spec.get("args") or {}
        if not isinstance(args_spec, dict):
            print(f"config: profile {name!r} 'args' must be an object; skipping.", flush=True)
            continue
        arg_re = None
        if "regex" in args_spec:
            try:
                arg_re = re.compile(args_spec["regex"])
            except (re.error, TypeError):
                print(f"config: profile {name!r} has an invalid args regex; skipping.", flush=True)
                continue
        try:
            max_args = int(args_spec.get("max", 4 if arg_re is not None else 0))
            timeout = min(max(int(spec.get("timeout", CMD_TIMEOUT_DEFAULT)), 1), CMD_TIMEOUT_MAX)
        except (TypeError, ValueError):
            print(f"config: profile {name!r} has invalid timeout/args.max; skipping.", flush=True)
            continue
        profiles[name] = {
            "argv": [resolved] + argv[1:],
            "cwd": str(spec.get("cwd", "builds")),
            "project_arg": bool(spec.get("project_arg", False)),
            "join_args": bool(spec.get("join_args", False)),
            "arg_re": arg_re,
            "max_args": max_args,
            "timeout": timeout,
        }
    return profiles


CMD_PROFILES = load_command_profiles(_cfg.get("allowed_commands"))


def resolve_cmd_cwd(profile: dict, args: list[str]) -> tuple[Path, list[str]]:
    """Resolve the working directory for a command. Always confined to WORKSPACE (builds),
    a configured allowed_projects path, or one validated subfolder below them."""
    kind = profile["cwd"]
    if kind == "workspace":
        root = WORKSPACE
    elif kind in ("builds", "projects"):
        root = BUILD_ROOT
    elif kind.startswith("project:"):
        key = kind.split(":", 1)[1]
        if key not in ALLOWED_PROJECTS:
            raise ValueError(f"profile cwd references unknown allowed_projects entry `{key}`.")
        root = Path(str(ALLOWED_PROJECTS[key])).expanduser().resolve()
    else:
        raise ValueError("profile cwd must be `workspace`, `builds` or `project:<name>`.")
    if not profile["project_arg"]:
        return root, args
    if not args:
        raise ValueError("this command needs a project folder name as its first argument.")
    slug, rest = args[0], args[1:]
    if not CMD_PROJECT_RE.match(slug):
        raise ValueError("project folder must be letters, digits, `.`, `_`, `-` (no `/` or `..`).")
    target = (root / slug).resolve()
    if target != root and root not in target.parents:
        raise ValueError("project path escapes its allowed root.")
    if not target.is_dir():
        raise ValueError(f"folder `{slug}` not found under `{root}`.")
    return target, rest


def run_command_profile(name: str, args: list[str]) -> str:
    profile = CMD_PROFILES[name]
    try:
        cwd, args = resolve_cmd_cwd(profile, args)
    except ValueError as err:
        return f"Rejected: {err}"
    if profile["join_args"] and args:
        args = [" ".join(args)]
    if len(args) > profile["max_args"]:
        return f"Rejected: `{name}` takes at most {profile['max_args']} argument(s)."
    if profile["arg_re"] is not None:
        for arg in args:
            if not profile["arg_re"].fullmatch(arg):
                return f"Rejected: argument {arg!r} is not allowed for `{name}`."
    elif args:
        return f"Rejected: `{name}` takes no extra arguments."
    argv = profile["argv"] + args
    shown = redact(" ".join(argv))
    if not _cmd_lock.acquire(blocking=False):
        return "Busy: another terminal command is still running. Try again after it finishes."
    try:
        started = time.monotonic()
        # start_new_session puts the command in its own process group so a timeout
        # kills children it spawned (npm scripts, test runners), not just the top process.
        proc = subprocess.Popen(
            argv, cwd=cwd, shell=False, env=CMD_ENV, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            start_new_session=True,
        )
        timed_out = False
        try:
            out, err = proc.communicate(timeout=profile["timeout"])
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                proc.kill()
            out, err = proc.communicate()
        elapsed = int(time.monotonic() - started)
        if timed_out:
            return f"`{shown}` hit the {profile['timeout']}s limit; the process and its children were killed."
        out = (out or "").strip()
        err = (err or "").strip()
        combined = (out + ("\n" if out and err else "") + err).strip()
        tail = redact(combined[-CMD_OUTPUT_TAIL:])
        cut = "\n(output truncated, last part shown)" if len(combined) > CMD_OUTPUT_TAIL else ""
        return (
            f"`{shown}` in `{cwd}` exited **{proc.returncode}** in {elapsed}s.\n"
            f"```\n{tail or '(no output)'}\n```{cut}"
        )
    except Exception as err:
        return f"Failed to run `{name}`: {err}"
    finally:
        _cmd_lock.release()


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

    if title.startswith("CMD:"):
        parts = title.removeprefix("CMD:").strip().split()
        name = parts[0] if parts else ""
        if name not in CMD_PROFILES:
            allowed = "`, `".join(CMD_PROFILES) or "(none configured in ~/.config/mac-bridge/config.json)"
            return f"Rejected command `{name}`.\nAllowed: `{allowed}`"
        return run_command_profile(name, parts[1:])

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

    return "Ignored: title must start with `RUN:`, `CMD:`, `NOTE:`, `READ:`, or `BUILD:`."


def gh_comment(number: str, body: str) -> None:
    run_cmd(["gh", "issue", "comment", number, "--repo", REPO, "--body", body])


def parse_build_body(body: str) -> tuple[str, str, str]:
    """Optional leading directive lines: `MODEL: <slug>` and `OPEN: <relative .html file>`.
    Returns (model, open_rel, request). Raises ValueError with a user-facing reason."""
    model, open_rel = "", ""
    lines = body.strip().splitlines()
    while lines:
        line = lines[0].strip()
        if line.startswith("MODEL:"):
            model = line.removeprefix("MODEL:").strip()
            if not MODEL_RE.match(model):
                raise ValueError("MODEL must look like `gemini-4-hydrogen-low` (lowercase letters, digits, dots, dashes).")
        elif line.startswith("OPEN:"):
            open_rel = line.removeprefix("OPEN:").strip()
            if not OPEN_RE.match(open_rel) or ".." in open_rel.split("/"):
                raise ValueError("OPEN must be a relative .html/.htm path inside the project (letters, digits, . _ - and /).")
        elif not line:
            pass
        else:
            break
        lines.pop(0)
    request = "\n".join(lines).strip()
    if not request:
        raise ValueError("BUILD needs the project request in the issue body.")
    return model, open_rel, request


def open_project_page(project: Path, rel: str) -> str:
    """Open ONE generated local HTML file in the default browser. No server, no shell."""
    root = project.resolve()
    target = (root / rel)
    # Refuse any symlink along the path, then confirm the real path stays inside the project.
    cur = root
    for part in Path(rel).parts:
        cur = cur / part
        if cur.is_symlink():
            return f"Not opened: `{rel}` passes through a symlink."
    real = target.resolve()
    if root not in real.parents:
        return f"Not opened: `{rel}` is outside the project folder."
    if not real.is_file() or real.suffix.lower() not in (".html", ".htm"):
        return f"Not opened: `{rel}` was not created as an HTML file."
    run_cmd([OPEN_BIN, str(real)], timeout=15)
    return f"Opened `{real}` in the default browser (local file, no server)."


def notify_local(title: str, message: str) -> None:
    """Best-effort macOS notification so the owner sees a result on the Mac itself
    without anyone polling GitHub. Local only: no network, no credentials."""
    try:
        subprocess.run(
            ["/usr/bin/osascript", "-e",
             f"display notification {json.dumps(message[:200])} with title {json.dumps(title)}"],
            timeout=10, capture_output=True,
        )
    except Exception as err:
        print(f"Local notification failed: {err}", flush=True)


def run_build(number: str, slug: str, request: str, model: str = "", open_rel: str = "") -> None:
    """Runs in its own thread. The issue is already closed (claimed) before this starts."""
    status = "UNKNOWN"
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
        if model:
            # Unknown models make agy exit non-zero (documented), so no silent fallback.
            cmd += ["--model", model]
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
        reply += f"\nModel: `{model or 'agy default'}`."
        if open_rel:
            if status == "SUCCESS" and res.returncode == 0:
                try:
                    reply += "\n" + open_project_page(project, open_rel)
                except Exception as err:
                    reply += f"\nNot opened: {err}"
            else:
                reply += "\nNot opened: build did not finish with SUCCESS."
        if notes:
            # Headless mode soft-denies actions needing approval (exit 0) and says so on stderr.
            reply += f"\nCLI notices (stderr):\n```\n{notes}\n```"
    except Exception as err:
        reply = f"BUILD RESULT `{slug}` failed: {err}"
    try:
        gh_comment(number, reply)
        print(f"[#{number}] BUILD reported.", flush=True)
        notify_local(
            f"Mac bridge: build {slug} finished",
            f"Status {status} - BUILD RESULT posted on issue #{number}.",
        )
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
        model = open_rel = request = ""
        if author.lower() != ALLOWED_AUTHOR.lower():
            reply = f"Rejected: unauthorized author `{author}`."
        elif title.startswith("BUILD:"):
            slug = title.removeprefix("BUILD:").strip()
            try:
                model, open_rel, request = parse_build_body(body) if SLUG_RE.match(slug) else ("", "", "")
            except ValueError as err:
                model, open_rel, request = "", "", ""
                reply = f"Rejected: {err}"
            if reply is not None:
                pass
            elif not SLUG_RE.match(slug):
                reply = "Rejected: title must be `BUILD: <slug>` with a lowercase slug (a-z, 0-9, dashes, max 40)."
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
            threading.Thread(target=run_build, args=(number, slug, request, model, open_rel), daemon=True).start()
            build_started = True
            return

        if slug and reply is not None:
            # Rejected BUILD: nothing runs, so close with the reason in one step.
            run_cmd(["gh", "issue", "close", number, "--repo", REPO, "--comment", reply])
            return

        # RUN:/CMD:/NOTE:/READ:/ignored: original order, comment THEN close, so callers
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
