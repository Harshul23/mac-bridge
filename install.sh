#!/usr/bin/env bash
set -euo pipefail

ENGINE_REPO="https://github.com/Harshul23/mac-bridge.git"
INSTALL_DIR="$HOME/mac-bridge"
CONFIG_DIR="$HOME/.config/mac-bridge"
CONFIG_FILE="$CONFIG_DIR/config.json"
GEMINI_SETTINGS="$HOME/.gemini/settings.json"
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
GEMINI_BIN="$(command -v gemini 2>/dev/null || echo "/opt/homebrew/bin/gemini")"

# 1. Clone or fast-forward pull the engine repo
if [ -d "$INSTALL_DIR/.git" ]; then
  echo "Updating $INSTALL_DIR..."
  git -C "$INSTALL_DIR" pull --ff-only origin main
else
  echo "Cloning $ENGINE_REPO into $INSTALL_DIR..."
  git clone "$ENGINE_REPO" "$INSTALL_DIR"
fi
chmod +x "$INSTALL_DIR/mac.sh" "$INSTALL_DIR/install.sh" "$INSTALL_DIR/gemini_hook.py" "$INSTALL_DIR/report_result.py"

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
  "$PYTHON_BIN" - "$CONFIG_FILE" "$QUEUE_REPO" "$GH_USER" "$GEMINI_BIN" "$HOME/agent-workspace" <<'PY'
import json, sys
from pathlib import Path

out_path, repo, author, gemini_bin, workspace = sys.argv[1:6]
Path(out_path).write_text(json.dumps({
    "repo": repo,
    "allowed_author": author,
    "gemini_bin": gemini_bin,
    "approval_mode": "default",
    "redact_env_files": True,
    "max_comment_chars": 6000,
    "workspace": workspace,
    "allowed_projects": {},
}, indent=2) + "\n", encoding="utf-8")
PY
else
  echo "Keeping existing $CONFIG_FILE."
fi

# 4. Register lightweight mac-bridge hooks in ~/.gemini/settings.json (no-op unless MAC_BRIDGE_TASK_DIR is set)
mkdir -p "$(dirname "$GEMINI_SETTINGS")"
"$PYTHON_BIN" - "$GEMINI_SETTINGS" "$PYTHON_BIN" "$INSTALL_DIR/gemini_hook.py" <<'PY'
import json, sys
from pathlib import Path

settings_path = Path(sys.argv[1])
python_bin, hook_script = sys.argv[2], sys.argv[3]

if settings_path.is_file():
    try:
        data = json.loads(settings_path.read_text(encoding="utf-8"))
    except ValueError:
        data = {}
else:
    data = {}

if not isinstance(data, dict):
    data = {}

hooks = data.setdefault("hooks", {})
if not isinstance(hooks, dict):
    hooks = {}
    data["hooks"] = hooks

def ensure_hook(event: str, name: str, cmd: str, timeout: int) -> None:
    entries = hooks.setdefault(event, [])
    if not isinstance(entries, list):
        entries = []
        hooks[event] = entries
    for entry in entries:
        if isinstance(entry, dict):
            for h in entry.get("hooks", []):
                if isinstance(h, dict) and h.get("name") == name:
                    h["command"] = cmd
                    h["type"] = "command"
                    h["timeout"] = timeout
                    return
    entries.append({
        "matcher": "*",
        "hooks": [{
            "name": name,
            "type": "command",
            "command": cmd,
            "timeout": timeout,
        }],
    })

ensure_hook("Notification", "mac-bridge-notification", f"{python_bin} {hook_script} --event Notification", 5000)
ensure_hook("AfterAgent", "mac-bridge-after-agent", f"{python_bin} {hook_script} --event AfterAgent", 5000)

settings_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
PY

# 5. Source mac.sh from ~/.zshrc if absent
SOURCE_LINE='source "$HOME/mac-bridge/mac.sh"'
if ! grep -Fq "$SOURCE_LINE" "$ZSHRC" 2>/dev/null; then
  printf '\n%s\n' "$SOURCE_LINE" >> "$ZSHRC"
  echo "Added mac.sh to $ZSHRC."
fi

# 6. Write and load LaunchAgents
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

# 7. Optional Desktop upgrade shortcut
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
