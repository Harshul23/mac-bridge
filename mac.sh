mac() {
  local dir="$HOME/mcp-mac-bridge"
  local agents="$HOME/Library/LaunchAgents"
  local uid="$(id -u)"

  case "$1" in
    logs|l)   tail -f "$dir/worker.log" "$dir/forwarder.log" ;;
    reload|r)
      launchctl kickstart -k "gui/$uid/com.harshul.macbridge.worker"
      launchctl kickstart -k "gui/$uid/com.harshul.macbridge.forwarder"
      echo "Mac bridge reloaded."
      ;;
    stop|off)
      launchctl unload "$agents/com.harshul.macbridge.worker.plist" "$agents/com.harshul.macbridge.forwarder.plist" 2>/dev/null
      echo "Mac bridge stopped."
      ;;
    start|on)
      launchctl load "$agents/com.harshul.macbridge.worker.plist" "$agents/com.harshul.macbridge.forwarder.plist" 2>/dev/null
      echo "Mac bridge started."
      ;;
    edit|e)   open -a "Visual Studio Code" "$dir" ;;
    status|s|"") launchctl list | grep macbridge || echo "Mac bridge is not running." ;;
    *)        echo "Usage: mac [status|logs|reload|start|stop|edit]" ;;
  esac
}
