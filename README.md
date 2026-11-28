# mac-bridge

Trigger local Mac utilities and visible, interactive **Gemini CLI** sessions on your Mac from GitHub Issues in `<your-user>/mac-bridge-queue`.

## Install & Upgrade

```bash
curl -fsSL https://raw.githubusercontent.com/Harshul23/mac-bridge/main/install.sh | bash
```

Personal settings live in `~/.config/mac-bridge/config.json` and are never overwritten by upgrades. Run `mac upgrade` (or `mac u`) to pull the latest engine and reload services.

### Configuration (`~/.config/mac-bridge/config.json`)

- `repo`: private queue repository (`<user>/mac-bridge-queue`)
- `allowed_author`: GitHub username permitted to trigger tasks
- `gemini_bin`: path to Gemini CLI (default resolved `gemini`, e.g. `/opt/homebrew/bin/gemini`)
- `approval_mode`: Gemini CLI approval mode (`default` prompts interactively for tool calls and shell commands)
- `redact_env_files`: redact values from local `.env*` files in the target project before posting comments (`true` by default)
- `max_comment_chars`: maximum character length of posted summary comments (default `6000`)
- `workspace`: local scratch directory (`~/agent-workspace`)
- `allowed_projects`: mapping of project key to local directory path (e.g. `{"octo": "~/Projects/Octo-CLI"}`)

## Interactive Gemini CLI Tasks

Open an Issue in your queue repo targeting an `allowed_projects` key using any of:

- `TASK: <project_key> <short title>` (with details in the issue body)
- `BUILD: <project_key>` (task prompt in the issue body)
- `<project_key>: <short title>` (with details in the issue body)
- Any title with `PROJECT: <project_key>` as the first line of the issue body

Workflow:
1. The worker verifies the issue author and labels (`bridge:running` / `bridge:done` / `bridge:failed`), acquires an atomic lock at `~/.local/state/mac-bridge/locks/issue-<num>.lock`, and applies `bridge:running` (removing `bridge:queued` if present).
2. Task files are staged with private permissions (`0700`/`0600`) under `~/.local/state/mac-bridge/tasks/<num>/` (`prompt.txt`, `meta.json`, `launch.sh`).
3. `launch.sh` opens visibly in a foreground `Terminal.app` window running:
   `"$GEMINI_BIN" --approval-mode "$APPROVAL_MODE" -i "$(< "$TASK_DIR/prompt.txt")"`
4. Lightweight Gemini CLI hooks (`Notification` and `AfterAgent` in `~/.gemini/settings.json`, strict no-op unless `MAC_BRIDGE_TASK_DIR` is set) record approval pauses (`status.json`) and turn milestones (`progress.log`).
5. When you exit the session (`/quit` or `Ctrl+D`), `report_result.py` posts a redacted summary (exit code, duration, turn milestones, and filtered `git status --short` / `git diff --stat`), transitions the issue label to `bridge:done` or `bridge:failed`, and removes the lock file.

## Quick Utility Issues

- `RUN: <action_name>` — runs an approved read-only/system action (`system_status`, `thermal_state`, `disk_free`, `top_memory`, `stay_awake_1h`, `lock_screen`, `read_clipboard`, `open_workspace`, `list_workspace`, `gemini_version`, plus `git_status_<name>` / `git_pull_<name>` for `allowed_projects`).
- `NOTE: <filename.md>` — saves the issue body into `~/agent-workspace/<filename.md>`.
- `READ: <filename.md>` — reads `~/agent-workspace/<filename.md>` back into a comment.
