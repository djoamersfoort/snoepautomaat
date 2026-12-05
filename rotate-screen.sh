#!/usr/bin/env bash
# Try out screen rotations for Ubuntu Frame.
#
#   sudo ./rotate-screen.sh            interactive menu: pick a rotation, keep it or it reverts
#   sudo ./rotate-screen.sh left       set a rotation directly (normal|left|inverted|right)
#   sudo ./rotate-screen.sh cycle      show every rotation for a few seconds, then go back
#   sudo ./rotate-screen.sh show       print the current display config
#   sudo ./rotate-screen.sh reset      let Ubuntu Frame regenerate the display config
#
# Ubuntu Frame keeps its display layout in the snap option "display" and applies
# changes immediately, so no restart is needed. The choice survives reboots.
set -euo pipefail

ORIENTATIONS=(normal left inverted right)
declare -A DESCR=(
  [normal]="landscape (default)"
  [left]="portrait, rotated 90° one way"
  [inverted]="landscape, upside down (180°)"
  [right]="portrait, rotated 90° the other way"
)
REVERT_AFTER=15   # seconds to confirm a new rotation in the menu
CYCLE_DELAY=5

if [[ $EUID -ne 0 ]]; then
  exec sudo "$0" "$@"
fi

if ! snap list ubuntu-frame &>/dev/null; then
  echo "Ubuntu Frame is not installed. Run ./install.sh first." >&2
  exit 1
fi

get_config() { snap get ubuntu-frame display 2>/dev/null || true; }

load_config() {
  CONFIG="$(get_config)"
  if ! grep -q 'orientation:' <<<"$CONFIG"; then
    cat >&2 <<'EOF'
Ubuntu Frame has not written a display config yet ("snap get ubuntu-frame display"
has no orientation). Make sure Frame is running with a screen attached:
    sudo snap set ubuntu-frame daemon=true
    snap logs ubuntu-frame
then run this script again.
EOF
    exit 1
  fi
}

current() { grep -m1 -oE 'orientation:[[:space:]]*[a-z]+' <<<"$(get_config)" | awk '{print $2}'; }

apply() {  # apply <orientation>  (rotates every connected output)
  local o=$1 new
  new="$(sed -E "s/^([[:space:]]*orientation:).*/\1 $o/" <<<"$CONFIG")"
  snap set ubuntu-frame display="$new"
  CONFIG="$new"
}

valid() { [[ " ${ORIENTATIONS[*]} " == *" $1 "* ]]; }

menu() {
  load_config
  while true; do
    local cur; cur="$(current)"
    echo
    echo "Current rotation: $cur"
    local i=1
    for o in "${ORIENTATIONS[@]}"; do
      printf '  %d) %-9s %s%s\n' "$i" "$o" "${DESCR[$o]}" "$([[ $o == "$cur" ]] && echo '   <-- now')"
      i=$((i + 1))
    done
    echo "  c) cycle through all ($CYCLE_DELAY s each)"
    echo "  q) quit"
    read -rp "Choice: " choice
    case "$choice" in
      [1-4])
        local o="${ORIENTATIONS[$((choice - 1))]}"
        [[ $o == "$cur" ]] && { echo "Already $o."; continue; }
        apply "$o"
        echo "Rotated to '$o'. Look at the screen (and try touching it)."
        if read -rt "$REVERT_AFTER" -p "Keep this rotation? [y/N] (reverts in ${REVERT_AFTER}s) " keep && [[ $keep =~ ^[Yy] ]]; then
          echo "Kept '$o'."
        else
          echo
          echo "Reverting to '$cur'."
          apply "$cur"
        fi
        ;;
      c|C) cycle ;;
      q|Q|"") exit 0 ;;
      *) echo "Unknown choice." ;;
    esac
  done
}

cycle() {
  load_config
  local start; start="$(current)"
  for o in "${ORIENTATIONS[@]}"; do
    echo "Showing '$o' - ${DESCR[$o]}"
    apply "$o"
    sleep "$CYCLE_DELAY"
  done
  echo "Back to '$start'."
  apply "$start"
}

case "${1:-menu}" in
  menu)  menu ;;
  cycle) cycle ;;
  show)  get_config ;;
  reset)
    snap unset ubuntu-frame display
    snap restart ubuntu-frame
    echo "Display config reset; Frame will regenerate it."
    ;;
  *)
    if valid "$1"; then
      load_config
      apply "$1"
      echo "Rotation set to '$1'."
    else
      sed -n '2,10p' "$0"
      exit 1
    fi
    ;;
esac
