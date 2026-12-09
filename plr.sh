#!/bin/bash
# SPDX-License-Identifier: GPL-3.0-only
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
VARIABLES_FILE="${USER_HOME:-$HOME}/printer_data/config/variables.cfg"
NOZZLE_PREHEAT_ARGS=()
if [[ -n "${11:-}" ]]; then
  NOZZLE_PREHEAT_ARGS=(--nozzle-preheat-limit "$11")
fi
BED_PREHEAT_ARGS=()
if [[ -n "${12:-}" ]]; then
  BED_PREHEAT_ARGS=(--bed-preheat-limit "$12")
fi

exec python3 "$SCRIPT_DIR/plr.py" generate \
  --variables "$VARIABLES_FILE" \
  --z "${1:?missing saved Z}" \
  --file "${2:?missing print filename}" \
  --bed-factor "${3:-1.05}" \
  --nozzle-factor "${4:-1.05}" \
  --z-lift "${5:-2}" \
  --dwell-s "${6:-60}" \
  --fan-off-layers "${7:-2}" \
  --enclosure-wait-s "${8:-30}" \
  --slow-layers "${9:-2}" \
  --slow-speed-percent "${10:-50}" \
  "${NOZZLE_PREHEAT_ARGS[@]}" \
  "${BED_PREHEAT_ARGS[@]}"
