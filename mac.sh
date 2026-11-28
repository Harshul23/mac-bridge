mac() {
  local dir="$HOME/mac-bridge"
  [ -d "$dir" ] || dir="$HOME/mcp-mac-bridge"
  local agents="$HOME/Library/LaunchAgents"
  local uid
  uid="$(id -u)"

  case "$1" in
    logs|l)   tail -f "$dir/worker.log" "$dir/forwarder.log" ;;
    reload|r)
      local plist label
      for plist in "$agents"/com.*.macbridge.*.plist; do
        [ -e "$plist" ] || continue
        label="$(basename "$plist" .plist)"
        launchctl kickstart -k "gui/$uid/$label"
      done
      echo "Mac bridge reloaded."
      ;;
    stop|off)
      local plist
      for plist in "$agents"/com.*.macbridge.*.plist; do
        [ -e "$plist" ] || continue
        launchctl unload "$plist" 2>/dev/null
      done
      echo "Mac bridge stopped."
      ;;
    start|on)
      local plist
      for plist in "$agents"/com.*.macbridge.*.plist; do
        [ -e "$plist" ] || continue
        launchctl load "$plist" 2>/dev/null
      done
      echo "Mac bridge started."
      ;;
    upgrade|u)
      git -C "$dir" fetch origin main &&
      git -C "$dir" reset --hard origin/main &&
      chmod +x "$dir/mac.sh" "$dir/install.sh" || return 1
      local plist
      for plist in "$agents"/com.*.macbridge.*.plist; do
        [ -e "$plist" ] || continue
        launchctl unload "$plist" 2>/dev/null
        launchctl load "$plist"
      done
      echo "Upgraded and reloaded services."
      ;;
    edit|e)   open -a "Visual Studio Code" "$dir" ;;
    status|s|"") launchctl list | grep macbridge || echo "Mac bridge is not running." ;;
    *)        echo "Usage: mac [status|logs|reload|start|stop|upgrade|edit]" ;;
  esac
}
