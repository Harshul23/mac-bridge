To run an approved command on your Mac, open a new GitHub Issue in `<your-user>/mac-bridge-queue` with the title `RUN: <action_name>` (leave the body empty).

Currently approved `<action_name>` values include: `system_status`, `thermal_state`, `disk_free`, `top_memory`, `stay_awake_1h`, `lock_screen`, `read_clipboard`, `open_workspace`, `list_workspace`, `list_projects`, `agy_version`, `agy_models`, plus `git_status_<name>` / `git_pull_<name>` for entries in `allowed_projects`.

## Install & Upgrade

```bash
curl -fsSL https://raw.githubusercontent.com/Harshul23/mac-bridge/main/install.sh | bash
```

Personal settings live in `~/.config/mac-bridge/config.json` (`repo`, `allowed_author`, `agy_bin`, `workspace`, `allowed_projects`) and are never overwritten by upgrades. Run `mac upgrade` (or `mac u`) to pull the latest engine and reload services.

To save a markdown note to my Mac's ~/agent-workspace folder, open an Issue titled NOTE: <filename.md> with the file text as the issue body.

Wait 15–20 seconds after opening an issue, then read the latest comment on that issue (posted by my Mac worker) and report the result back to me once the issue is closed. This applies to `RUN:`, `NOTE:` and `READ:`: the worker posts its result comment first and then closes the issue. `BUILD:` is different (see below): it closes on accept and posts the result later.

## Build requests (Antigravity)

To have my Mac build a project with the Antigravity CLI (`agy`), open an Issue titled `BUILD: <slug>` where `<slug>` is lowercase letters, digits and dashes (max 40 characters, for example `BUILD: todo-app`). Put the full project request in the issue body.

The worker runs `agy -p` headless in `~/agent-workspace/projects/<slug>` (accept-edits mode, terminal sandbox on, slash commands disabled, JSON output, 30 minute limit). Builds run one at a time; a second request stays open until the first finishes. Builds are not run in the Antigravity IDE window. The IDE can open the same folder afterward.

Issue flow for `BUILD:` only: the worker closes the issue first with an `Accepted` comment, then runs the build and posts the result as a NEW comment starting with `BUILD RESULT`. Closed does not mean finished; wait for the `BUILD RESULT` comment. Re-running means a new issue. If another build is running, the issue stays open and starts as soon as the running build finishes.

Other new actions: `list_projects`, `agy_version`.

Worker setup for builds: install the Antigravity CLI and sign in once interactively (`agy`, trust prompts, auth) before the first `BUILD:`. Set `MACBRIDGE_AGY` if `agy` is not at `~/.local/bin/agy`. `MACBRIDGE_AGY_MODE` can be `accept-edits` (default), `plan` or `auto`. The worker never passes `--dangerously-skip-permissions`.

Limits to know (from the Antigravity headless docs, https://antigravity.google/docs/cli/headless): in headless mode any action that needs approval it cannot get is soft-denied. The run still exits 0 and the reason goes to stderr, which the worker posts as "CLI notices". With `accept-edits`, file creation and edits in the project folder are approved but terminal commands (npm install, running tests) are NOT, so expect files only. To let commands run, either set `MACBRIDGE_AGY_MODE=auto` (sandboxed commands run automatically; needs the terminal sandbox and a personal account) or add narrow `permissions.allow` rules in `~/.gemini/antigravity-cli/settings.json`. Not enabled by this change.

### Model and browser options for `BUILD:` (optional leading lines in the issue body)

```
MODEL: gemini-4-hydrogen-low
OPEN: index.html
<project request...>
```

- `MODEL: <slug>` is passed as `agy --model <slug>` (documented flag, https://antigravity.google/docs/cli/headless). An unknown slug makes `agy` exit non-zero instead of falling back, and the result comment says which model was requested. Run `RUN: agy_models` first to see the slugs your installed `agy` offers. Without a `MODEL:` line the `agy` default model is used.
- `OPEN: <relative .html file>` opens that one generated file in the default browser after a build that finished with status SUCCESS. Only a relative `.html`/`.htm` path inside `~/agent-workspace/projects/<slug>` is accepted (no `..`, no symlinks, must exist). It is opened as a local file with `/usr/bin/open`: no web server is started and the agent still cannot run terminal commands (accept-edits mode is unchanged). Caveat: the generated page's JavaScript runs in your browser, so only use `OPEN:` for prompts you wrote.
- New read-only action: `RUN: agy_models`.
