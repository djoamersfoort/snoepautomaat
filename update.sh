#!/usr/bin/env bash
# Update the snoepautomaat software on this machine.
#
#   sudo ./update.sh            get the latest code and reinstall it
#   sudo ./update.sh --system   also upgrade Ubuntu packages and refresh the snaps
#
# Where the new code comes from:
#   - this folder is a git checkout  -> git pull
#   - otherwise                      -> copy the new folder over this one first
#                                       (scp / rsync / USB stick), then run this
#
# Products, pictures, the admin login, settings and the screen rotation are kept.
# A backup of the product data is made in /var/backups/snoep first.
set -euo pipefail

main() {
  if [[ $EUID -ne 0 ]]; then
    exec sudo "$0" "$@"
  fi
  local src system=0
  src="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  for arg in "$@"; do
    case "$arg" in
      --system) system=1 ;;
      -h|--help) sed -n '2,14p' "$0"; exit 0 ;;
      *) echo "Unknown option: $arg" >&2; exit 1 ;;
    esac
  done
  step() { printf '\n\033[1;33m==> %s\033[0m\n' "$*"; }

  if [[ -d $src/.git ]]; then
    step "Pulling latest code"
    local owner; owner="$(stat -c %U "$src")"   # don't leave root-owned files in the checkout
    runuser -u "$owner" -- git -C "$src" pull --ff-only
  else
    step "Not a git checkout: installing the code that is in $src"
  fi

  local data=/var/lib/snoep
  [[ -f /etc/default/snoep ]] && data="$(. /etc/default/snoep; echo "${SNOEP_DATA:-$data}")"
  if [[ -d $data ]]; then
    step "Backing up $data"
    install -d -m 700 /var/backups/snoep
    local file
    file="/var/backups/snoep/snoep-$(date +%Y%m%d-%H%M%S).tar.gz"
    tar -czf "$file" -C "$(dirname "$data")" "$(basename "$data")"
    echo "$file"
    # keep the 10 newest backups
    ls -1t /var/backups/snoep/snoep-*.tar.gz | tail -n +11 | xargs -r rm -f
  fi

  if [[ $system == 1 ]]; then
    step "Upgrading Ubuntu packages and snaps"
    apt-get update
    apt-get upgrade -y
    snap refresh
  fi

  exec "$src/install.sh" --update
}

# Wrapped in main so bash reads the whole script before git pull replaces it.
main "$@"
