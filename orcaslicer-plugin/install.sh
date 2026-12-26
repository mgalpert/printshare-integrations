#!/usr/bin/env bash
# Installs the PrintShare plugin into OrcaSlicer on macOS or Linux.
set -euo pipefail

PLUGIN="printshare_plugin.py"
SOURCE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$PLUGIN"

usage() {
  cat <<EOF
Usage: ./install.sh [--uninstall] [--dry-run] [--data-dir DIR]

  --uninstall      Remove the plugin and its log.
  --dry-run        Show what would happen without changing anything.
  --data-dir DIR   OrcaSlicer's data folder, if it isn't in the usual place.
EOF
}

uninstall=false
dry_run=false
data_dir=""
while [ $# -gt 0 ]; do
  case "$1" in
    --uninstall) uninstall=true ;;
    --dry-run) dry_run=true ;;
    --data-dir)
      [ $# -ge 2 ] && [ -n "$2" ] || { echo "--data-dir needs a folder." >&2; exit 2; }
      data_dir="$2"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

if [ -z "$data_dir" ]; then
  case "$(uname -s)" in
    Darwin) data_dir="$HOME/Library/Application Support/OrcaSlicer" ;;
    Linux) data_dir="${XDG_CONFIG_HOME:-$HOME/.config}/OrcaSlicer" ;;
    *) echo "This installer supports macOS and Linux. Use --data-dir to choose a folder." >&2; exit 1 ;;
  esac
fi

# OrcaSlicer keeps each plugin in a folder named after its file.
target="$data_dir/orca_plugins/$PLUGIN"
log_dir="$data_dir/orca_plugins/plugin_data/${PLUGIN%.py}"

run() {
  if $dry_run; then
    printf 'Would run:'; printf ' %q' "$@"; printf '\n'
  else
    "$@"
  fi
}

if $uninstall; then
  if [ ! -e "$target" ]; then
    echo "PrintShare is not installed in $data_dir."
    exit 0
  fi
  run rm -f "$target/$PLUGIN" "$target/.install_state.json" "$log_dir/printshare.log"
  run rm -rf "$target/__pycache__"
  if ! $dry_run; then
    # Only empty folders are removed, so files we didn't put there are kept.
    rmdir "$log_dir" 2>/dev/null || true
    rmdir "$target" 2>/dev/null || echo "Kept $target because it has other files in it."
    echo "PrintShare was removed. Restart OrcaSlicer to finish."
    echo "OrcaSlicer keeps plugin settings, including your ingest token, in $data_dir/orca_plugins/config.json."
  fi
  exit 0
fi

if [ ! -f "$SOURCE" ]; then
  echo "Can't find $PLUGIN next to this script." >&2
  exit 1
fi
if [ ! -d "$data_dir" ]; then
  echo "Can't find OrcaSlicer's data folder at $data_dir." >&2
  echo "Open OrcaSlicer once, or use --data-dir." >&2
  exit 1
fi

run mkdir -p "$target"
run cp "$SOURCE" "$target/$PLUGIN"
if ! $dry_run; then
  echo "Installed to $target"
  echo "Next: in OrcaSlicer, open File > Plugins, press Refresh, and turn on PrintShare."
fi
