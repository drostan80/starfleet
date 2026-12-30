#!/bin/sh
# Starfleet mpv helper: install, update or remove it, for the current user (Linux with systemd).
# The command, with your own address filled in, is in Starfleet's Settings, "mpv Helper":
#   curl -fsSL http://SERVER/ui/mpv/install.sh | sh -s -- http://SERVER [--media FOLDER]
#   curl -fsSL http://SERVER/ui/mpv/install.sh | sh -s -- --remove
# Nothing here needs root. Everything is inside main, so half a download does nothing.
set -eu

main() {
  dir="${XDG_DATA_HOME:-$HOME/.local/share}/starfleet"
  conf="${XDG_CONFIG_HOME:-$HOME/.config}"
  unit="$conf/systemd/user/mpv-helper.service"
  say() { printf '%s\n' "$*"; }
  stop() { say "Not installed: $*" >&2; exit 1; }

  if [ "${1:-}" = "--remove" ]; then
    systemctl --user disable --now mpv-helper.service 2>/dev/null || true
    rm -f "$unit" "$dir/mpv-helper.py" "$dir/mpv-unsent.json" "$conf/starfleet/mpv-helper.json"
    systemctl --user daemon-reload 2>/dev/null || true
    say "The mpv helper is removed."
    return
  fi

  server="${1:-}"; server="${server%/}"
  case "$server" in http://*|https://*) ;; *) stop "copy the whole command from Starfleet's Settings.";; esac
  shift
  for need in curl python3 mpv systemctl; do
    command -v "$need" >/dev/null 2>&1 || stop "$need is missing. Install it with your system's package manager, then run this again."
  done
  python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' || stop "Python 3.10 or newer is needed."

  mkdir -p "$dir" "$conf/systemd/user"
  new="$dir/mpv-helper.py.new"
  curl -fsS -o "$new" "$server/ui/mpv/mpv-helper.py" || stop "$server did not give the helper."
  version=$(python3 "$new" --version 2>/dev/null) || { rm -f "$new"; stop "what $server gave is not the helper."; }
  python3 "$new" --add-server "$server" "$@" || { rm -f "$new"; stop "the settings could not be written."; }
  mv "$new" "$dir/mpv-helper.py"

  cat > "$unit" <<UNIT
[Unit]
Description=Starfleet mpv helper

[Service]
ExecStart=/usr/bin/env python3 "$dir/mpv-helper.py"
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
UNIT
  systemctl --user daemon-reload
  systemctl --user enable mpv-helper.service >/dev/null 2>&1 || stop "it could not be set to start with the computer."
  systemctl --user restart mpv-helper.service

  tries=0
  until curl -fsS -m 2 -H "Origin: $server" http://127.0.0.1:19450/status >/dev/null 2>&1; do
    tries=$((tries + 1))
    [ "$tries" -lt 20 ] || stop "it does not answer. See: journalctl --user -u mpv-helper"
    sleep 0.5
  done
  say "The mpv helper $version is installed and running. It starts with the computer."
  say "Press play in Starfleet at $server"
}

main "$@"
