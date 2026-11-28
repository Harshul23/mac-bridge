To run an approved command on your Mac, open a new GitHub Issue in `<your-user>/mac-bridge-queue` with the title `RUN: <action_name>` (leave the body empty).

Currently approved `<action_name>` values include: `system_status`, `thermal_state`, `disk_free`, `top_memory`, `stay_awake_1h`, `lock_screen`, `read_clipboard`, `open_workspace`, `list_workspace`, `list_projects`, `agy_version`, `agy_models`, plus `git_status_<name>` / `git_pull_<name>` for entries in `allowed_projects`.

## Install & Upgrade

```bash
curl -fsSL https://raw.githubusercontent.com/Harshul23/mac-bridge/main/install.sh | bash
```

Personal settings live in `~/.config/mac-bridge/config.json` (`repo`, `allowed_author`, `agy_bin`, `workspace`, `allowed_projects`, `allowed_commands`) and are never overwritten by upgrades. Run `mac upgrade` (or `mac u`) to pull the latest engine and reload services.

To save a markdown note to my Mac's ~/agent-workspace folder, open an Issue titled NOTE: <filename.md> with the file text as the issue body.

Wait 15–20 seconds after opening an issue, then read the latest comment on that issue (posted by my Mac worker) and report the result back to me once the issue is closed. This applies to `RUN:`, `CMD:`, `NOTE:` and `READ:`: the worker posts its result comment first and then closes the issue. `BUILD:` is different (see below): it closes on accept and posts the result later.

## Terminal commands (`CMD:` issues)

`CMD:` runs terminal commands for project work (install dependencies, build, test, lint, and the Git steps needed to contribute). It is **not** a free-form shell: an issue can only pick a *command profile* that you approved in advance in `~/.config/mac-bridge/config.json` under `allowed_commands`, plus arguments that profile explicitly allows.

Open an Issue titled `CMD: <name> [project] [args...]` (empty body), for example:

- `CMD: npm_install ripple-core`
- `CMD: npm_run ripple-core build`
- `CMD: npm_run ripple-core test`
- `CMD: git_status ripple-core`
- `CMD: git_clone https://github.com/Harshul23/innovedam.git innovedam`
- `CMD: git_commit ripple-core add impact engine tests`

How it stays bounded:

- The executable and its fixed leading arguments come only from the local config file. Issues can never supply a shell line, and everything runs with `shell=False` (no pipes, globs, `;`, `$()`, redirection).
- Executables must live in `/usr/bin`, `/bin`, `/usr/local/bin`, `/opt/homebrew/bin` or `~/.local/bin` (bare names are resolved through the worker's PATH and checked against those directories).
- Extra arguments are validated per profile against a regex and a count limit. Shell metacharacters, flags a profile didn't allow, and path tricks like `..` are rejected.
- The working directory is confined: `workspace` (~/agent-workspace), `builds` (~/agent-workspace/projects), or a `project:<key>` path from `allowed_projects`. With `project_arg: true` the first issue argument picks one subfolder below that root; it must exist and cannot escape the root.
- One terminal command at a time; a second `CMD:` gets a polite "Busy" reply instead of overlapping in the same folder.
- Commands run non-interactively (prompts disabled, stdin closed) with a per-profile timeout (default 120s, hard cap 900s). A command that hits its timeout is killed together with its whole process group (children like npm scripts and test runners), so nothing keeps running in the background. The result comment reports the exit code and the tail of the output; a failing test run is a normal result, not a worker error.
- Common secret shapes (GitHub tokens, `token=`/`password=`-style values, AWS key IDs) are masked in output before it is posted, so a noisy build log does not leak credentials into the queue repo.
- Only the allowed author can open issues, and profiles can only be added, changed or removed by editing the config file on the Mac itself. `mac upgrade` never touches the config.

Honest limit: an approved profile still runs whatever the project's own files say (`npm install` runs dependency lifecycle scripts, `npm run <script>` runs what package.json defines, `git commit` runs the project's git hooks, `git push` publishes commits to the project's `origin` remote). The allowlist bounds *which commands and arguments* can be requested; it does not make an untrusted project safe. Only run commands in projects whose contents you trust.

The default `git_push` profile is deliberately fixed: it runs `git push -u origin HEAD` (current branch to `origin` only) and takes no extra arguments, so an issue cannot name another remote, a refspec, or any force flag.

### Enabling `CMD:` on an existing install

Upgrades never overwrite your config, so add the block yourself: edit `~/.config/mac-bridge/config.json` and add an `allowed_commands` key, then `mac reload`. A starter set covering the common project workflow:

```json
"allowed_commands": {
  "npm_install": {"argv": ["npm", "install"], "cwd": "builds", "project_arg": true, "timeout": 900},
  "npm_run":     {"argv": ["npm", "run"], "cwd": "builds", "project_arg": true, "timeout": 600,
                  "args": {"regex": "^[A-Za-z0-9:_-]+$", "max": 2}},
  "git_clone":   {"argv": ["git", "clone"], "cwd": "builds", "timeout": 600,
                  "args": {"regex": "^(https://github\\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(\\.git)?|[A-Za-z0-9][A-Za-z0-9._-]{0,79})$", "max": 2}},
  "git_status":  {"argv": ["git", "status", "-sb"], "cwd": "builds", "project_arg": true},
  "git_diff":    {"argv": ["git", "diff", "--stat"], "cwd": "builds", "project_arg": true},
  "git_pull":    {"argv": ["git", "pull", "--ff-only"], "cwd": "builds", "project_arg": true, "timeout": 300},
  "git_switch":  {"argv": ["git", "switch"], "cwd": "builds", "project_arg": true,
                  "args": {"regex": "^(-c|--create|[A-Za-z0-9][A-Za-z0-9._/-]{0,79})$", "max": 2}},
  "git_add":     {"argv": ["git", "add"], "cwd": "builds", "project_arg": true,
                  "args": {"regex": "^(-A|\\.|[A-Za-z0-9][A-Za-z0-9._/-]{0,119})$", "max": 8}},
  "git_commit":  {"argv": ["git", "commit", "-m"], "cwd": "builds", "project_arg": true, "join_args": true,
                  "args": {"regex": "^[\\w .,;:'\"()/#&+-]{1,200}$", "max": 1}, "timeout": 120},
  "git_push":    {"argv": ["git", "push", "-u", "origin", "HEAD"], "cwd": "builds", "project_arg": true, "timeout": 300}
}
```

Profile fields:

- `argv` (required): the executable plus fixed leading arguments.
- `cwd`: `workspace`, `builds` (default), or `project:<key>` from `allowed_projects`.
- `project_arg`: first issue argument is a subfolder of `cwd`; the command runs inside it.
- `join_args`: join all remaining issue words into ONE argument (for commit messages).
- `args.regex` / `args.max`: every extra argument must fully match the regex, and at most `max` are accepted. Omit `args` to forbid extra arguments.
- `timeout`: seconds, default 120, capped at 900.

Invalid profiles are skipped with a line in `worker.log`; the worker keeps running.

## Build requests (Antigravity)

To have my Mac build a project with the Antigravity CLI (`agy`), open an Issue titled `BUILD: <slug>` where `<slug>` is lowercase letters, digits and dashes (max 40 characters, for example `BUILD: todo-app`). Put the full project request in the issue body.

The worker runs `agy -p` headless in `~/agent-workspace/projects/<slug>` (accept-edits mode, terminal sandbox on, slash commands disabled, JSON output, 30 minute limit). Builds run one at a time; a second request stays open until the first finishes. Builds are not run in the Antigravity IDE window. The IDE can open the same folder afterward.

Issue flow for `BUILD:` only: the worker closes the issue first with an `Accepted` comment, then runs the build and posts the result as a NEW comment starting with `BUILD RESULT`. Closed does not mean finished; wait for the `BUILD RESULT` comment. Re-running means a new issue. If another build is running, the issue stays open and starts as soon as the running build finishes.

When a build finishes, the worker also shows a local macOS notification on the Mac itself (build slug + status), so you can see completion without anyone polling GitHub. It is local only: no network, no credentials, and a notification failure never affects the result comment.

Other new actions: `list_projects`, `agy_version`.

Worker setup for builds: install the Antigravity CLI and sign in once interactively (`agy`, trust prompts, auth) before the first `BUILD:`. Set `MACBRIDGE_AGY` if `agy` is not at `~/.local/bin/agy`. `MACBRIDGE_AGY_MODE` can be `accept-edits` (default), `plan` or `auto`. The worker never passes `--dangerously-skip-permissions`.

Limits to know (from the Antigravity headless docs, https://antigravity.google/docs/cli/headless): in headless mode any action that needs approval it cannot get is soft-denied. The run still exits 0 and the reason goes to stderr, which the worker posts as "CLI notices". With `accept-edits`, file creation and edits in the project folder are approved but terminal commands (npm install, running tests) are NOT, so expect files only. `CMD:` (above) covers those follow-up commands through explicit profiles. To let commands run inside the agent instead, either set `MACBRIDGE_AGY_MODE=auto` (sandboxed commands run automatically; needs the terminal sandbox and a personal account) or add narrow `permissions.allow` rules in `~/.gemini/antigravity-cli/settings.json`. Not enabled by this change.

### Model and browser options for `BUILD:` (optional leading lines in the issue body)

```
MODEL: gemini-4-hydrogen-low
OPEN: index.html
<project request...>
```

- `MODEL: <slug>` is passed as `agy --model <slug>` (documented flag, https://antigravity.google/docs/cli/headless). An unknown slug makes `agy` exit non-zero instead of falling back, and the result comment says which model was requested. Run `RUN: agy_models` first to see the slugs your installed `agy` offers. Without a `MODEL:` line the `agy` default model is used.
- `OPEN: <relative .html file>` opens that one generated file in the default browser after a build that finished with status SUCCESS. Only a relative `.html`/`.htm` path inside `~/agent-workspace/projects/<slug>` is accepted (no `..`, no symlinks, must exist). It is opened as a local file with `/usr/bin/open`: no web server is started and the agent still cannot run terminal commands (accept-edits mode is unchanged). Caveat: the generated page's JavaScript runs in your browser, so only use `OPEN:` for prompts you wrote.
- New read-only action: `RUN: agy_models`.
