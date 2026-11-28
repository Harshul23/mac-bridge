#!/usr/bin/env bash
set -euo pipefail

ENGINE_REPO="https://github.com/Harshul23/mac-bridge.git"
INSTALL_DIR="$HOME/mac-bridge"
CONFIG_DIR="$HOME/.config/mac-bridge"
CONFIG_FILE="$CONFIG_DIR/config.json"
AGENTS_DIR="$HOME/Library/LaunchAgents"
ZSHRC="$HOME/.zshrc"

for cmd in git gh python3; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "Error: '$cmd' is required. Please install it first." >&2
    exit 1
  fi
done

if ! gh auth status >/dev/null 2>&1; then
  echo "Error: GitHub CLI is not authenticated. Run 'gh auth login' first." >&2
  exit 1
fi

GH_USER="$(gh api user --jq .login)"
QUEUE_REPO="$GH_USER/mac-bridge-queue"
MAC_USER="$(id -un)"
PYTHON_BIN="$(command -v python3)"
GH_BIN="$(command -v gh)"
AGY_BIN="$(command -v agy 2>/dev/null || echo "$HOME/.local/bin/agy")"

# 1. Clone or fast-forward pull the engine repo
if [ -d "$INSTALL_DIR/.git" ]; then
  echo "Updating $INSTALL_DIR..."
  git -C "$INSTALL_DIR" pull --ff-only origin main
else
  echo "Cloning $ENGINE_REPO into $INSTALL_DIR..."
  git clone "$ENGINE_REPO" "$INSTALL_DIR"
fi
chmod +x "$INSTALL_DIR/mac.sh" "$INSTALL_DIR/install.sh"

# 2. Ensure gh-webhook extension and private queue repo exist
if ! gh extension list | grep -q 'cli/gh-webhook'; then
  echo "Installing gh extension cli/gh-webhook..."
  gh extension install cli/gh-webhook
fi

if ! gh repo view "$QUEUE_REPO" >/dev/null 2>&1; then
  echo "Creating private queue repo $QUEUE_REPO..."
  gh repo create "$QUEUE_REPO" --private --add-readme
fi

# 3. Create ~/.config/mac-bridge/config.json once (never overwrite)
mkdir -p "$CONFIG_DIR"
if [ ! -f "$CONFIG_FILE" ]; then
  echo "Writing $CONFIG_FILE..."
  "$PYTHON_BIN" - "$CONFIG_FILE" "$QUEUE_REPO" "$GH_USER" "$AGY_BIN" "$HOME/agent-workspace" <<'PY'
import json, sys
from pathlib import Path

out_path, repo, author, agy_bin, workspace = sys.argv[1:6]
Path(out_path).write_text(json.dumps({
    "repo": repo,
    "allowed_author": author,
    "agy_bin": agy_bin,
    "workspace": workspace,
    "allowed_projects": {},
    # CMD: profiles (see README "Terminal commands"). Existing installs: this file is
    # never overwritten, so paste this block from the README to enable CMD:.
    "allowed_commands": {
        "npm_install": {"argv": ["npm", "install"], "cwd": "builds", "project_arg": True, "timeout": 900},
        "npm_run": {"argv": ["npm", "run"], "cwd": "builds", "project_arg": True, "timeout": 600,
                    "args": {"regex": "^[A-Za-z0-9:_-]+$", "max": 2}},
        "git_clone": {"argv": ["git", "clone"], "cwd": "builds", "timeout": 600,
                      "args": {"regex": r"^(https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(\.git)?|[A-Za-z0-9][A-Za-z0-9._-]{0,79})$", "max": 2}},
        "git_status": {"argv": ["git", "status", "-sb"], "cwd": "builds", "project_arg": True},
        "git_diff": {"argv": ["git", "diff", "--stat"], "cwd": "builds", "project_arg": True},
        "git_pull": {"argv": ["git", "pull", "--ff-only"], "cwd": "builds", "project_arg": True, "timeout": 300},
        "git_switch": {"argv": ["git", "switch"], "cwd": "builds", "project_arg": True,
                       "args": {"regex": "^(-c|--create|[A-Za-z0-9][A-Za-z0-9._/-]{0,79})$", "max": 2}},
        "git_add": {"argv": ["git", "add"], "cwd": "builds", "project_arg": True,
                    "args": {"regex": "^(-A|\\.|[A-Za-z0-9][A-Za-z0-9._/-]{0,119})$", "max": 8}},
        "git_commit": {"argv": ["git", "commit", "-m"], "cwd": "builds", "project_arg": True,
                       "join_args": True,
                       "args": {"regex": r"^[\w .,;:'\"()/#&+-]{1,200}$", "max": 1}, "timeout": 120},
        # Pushes the current branch to origin only (no force, no arbitrary remote/refspec).
        "git_push": {"argv": ["git", "push", "-u", "origin", "HEAD"], "cwd": "builds", "project_arg": True, "timeout": 300},
    },
}, indent=2) + "\n", encoding="utf-8")
PY
else
  echo "Keeping existing $CONFIG_FILE."
fi

# 4. Source mac.sh from ~/.zshrc if absent
SOURCE_LINE='source "$HOME/mac-bridge/mac.sh"'
if ! grep -Fq "$SOURCE_LINE" "$ZSHRC" 2>/dev/null; then
  printf '\n%s\n' "$SOURCE_LINE" >> "$ZSHRC"
  echo "Added mac.sh to $ZSHRC."
fi

# 5. Write and load LaunchAgents
mkdir -p "$AGENTS_DIR"
WORKER_PLIST="$AGENTS_DIR/com.$MAC_USER.macbridge.worker.plist"
FORWARDER_PLIST="$AGENTS_DIR/com.$MAC_USER.macbridge.forwarder.plist"
PLIST_PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:$HOME/.local/bin"

cat > "$WORKER_PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.$MAC_USER.macbridge.worker</string>
  <key>ProgramArguments</key>
  <array>
    <string>$PYTHON_BIN</string>
    <string>$INSTALL_DIR/webhook_worker.py</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>$PLIST_PATH</string>
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>$INSTALL_DIR/worker.log</string>
  <key>StandardErrorPath</key>
  <string>$INSTALL_DIR/worker.log</string>
</dict>
</plist>
EOF

cat > "$FORWARDER_PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.$MAC_USER.macbridge.forwarder</string>
  <key>ProgramArguments</key>
  <array>
    <string>$GH_BIN</string>
    <string>webhook</string>
    <string>forward</string>
    <string>--repo=$QUEUE_REPO</string>
    <string>--events=issues</string>
    <string>--url=http://127.0.0.1:8765/webhook</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>$PLIST_PATH</string>
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>$INSTALL_DIR/forwarder.log</string>
  <key>StandardErrorPath</key>
  <string>$INSTALL_DIR/forwarder.log</string>
</dict>
</plist>
EOF

launchctl unload "$WORKER_PLIST" "$FORWARDER_PLIST" 2>/dev/null || true
launchctl load "$WORKER_PLIST" "$FORWARDER_PLIST"

# 6. Optional Desktop upgrade shortcut
if [ -d "$HOME/Desktop" ]; then
  SHORTCUT="$HOME/Desktop/Upgrade Mac Bridge.command"
  cat > "$SHORTCUT" <<'EOF'
#!/usr/bin/env bash
source "$HOME/mac-bridge/mac.sh"
mac upgrade
EOF
  chmod +x "$SHORTCUT"
fi

echo "Mac Bridge installed! Queue repo: https://github.com/$QUEUE_REPO"
echo "Run 'source ~/.zshrc && mac status' to verify."
