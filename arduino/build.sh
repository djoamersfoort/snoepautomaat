#!/usr/bin/env bash
# Build the Arduino sketch into arduino/firmware/snoep_keypad.hex, which update.sh
# flashes onto the Arduino with avrdude. Run this on a computer with arduino-cli
# after changing the sketch, and commit the files in arduino/firmware/.
#
#   ./arduino/build.sh                 # Nano / Uno / Duemilanove (ATmega328P, 16 MHz)
#   FQBN=arduino:avr:uno ./arduino/build.sh
#
# Installs the AVR core and the OneWire library for arduino-cli if they are missing.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")"
FQBN="${FQBN:-arduino:avr:nano}"

if ! command -v arduino-cli >/dev/null; then
  echo "arduino-cli is not installed: https://arduino.github.io/arduino-cli/latest/installation/" >&2
  exit 1
fi
if ! arduino-cli core list | grep -q '^arduino:avr '; then
  arduino-cli core update-index
  arduino-cli core install arduino:avr
fi
if ! arduino-cli lib list | grep -q '^OneWire '; then
  arduino-cli lib install OneWire
fi

out="$(mktemp -d)"
trap 'rm -rf "$out"' EXIT
arduino-cli compile --fqbn "$FQBN" --output-dir "$out" snoep_keypad

mkdir -p firmware
cp "$out/snoep_keypad.ino.hex" firmware/snoep_keypad.hex
# Lets update.sh notice a .hex that is older than the sketch.
shasum -a 256 snoep_keypad/snoep_keypad.ino | cut -d' ' -f1 > firmware/snoep_keypad.source.sha256
echo "Built firmware/snoep_keypad.hex ($FQBN). Commit arduino/firmware/ and run update.sh on the machine."
