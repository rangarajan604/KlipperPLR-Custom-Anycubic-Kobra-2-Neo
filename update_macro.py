#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Migrate this project's managed RESUME_INTERRUPTED macro on updates."""

import re
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import List, Tuple


MANAGED_MARKER = "Managed by KlipperPLR-Custom-Anycubic-Kobra-2-Neo."
MACRO_HEADER = "[gcode_macro RESUME_INTERRUPTED]"
SECTION_RE = re.compile(r"^\s*\[[^\]]+\]")
SETTING_RE = re.compile(
    r"^\s*\{%[-+]?\s*set\s+([a-zA-Z_][a-zA-Z0-9_]*)\s*="
)
OLD_TIME_SETTINGS = {
    "dwell_ms": ("dwell_s", 1000.0),
    "enclosure_wait_ms": ("enclosure_wait_s", 1000.0),
}
NEW_SETTINGS: List[Tuple[str, str, str]] = [
    (
        "dwell_s",
        "60",
        "# Extra wait in seconds after both heaters reach their temporary preheat targets.",
    ),
    (
        "fan_off_layers",
        "2",
        "# Keep the part-cooling fan off for this many resumed layers.",
    ),
    (
        "enclosure_wait_s",
        "30",
        "# Wait this many seconds after X/Y homing for the enclosure to warm.",
    ),
    (
        "slow_layers",
        "2",
        "# Slow extrusion moves for the first layers, then ramp up to full speed.",
    ),
    (
        "slow_speed_percent",
        "50",
        "# First slow-layer speed as a percent of each extrusion move's G-code feed rate.",
    ),
    (
        "nozzle_preheat_margin",
        "5",
        "# Keep temporary nozzle preheat this many degrees below extruder max_temp.",
    ),
    (
        "nozzle_preheat_limit",
        "printer.configfile.settings.extruder.max_temp|float - nozzle_preheat_margin",
        "# Calculate the maximum allowed temporary nozzle preheat target.",
    ),
    (
        "bed_preheat_margin",
        "3",
        "# Keep temporary bed preheat this many degrees below heater_bed max_temp.",
    ),
    (
        "bed_preheat_limit",
        "printer.configfile.settings.heater_bed.max_temp|float - bed_preheat_margin",
        "# Calculate the maximum allowed temporary bed preheat target.",
    ),
]
REQUIRED_ARGUMENTS = (
    "fan_off_layers",
    "enclosure_wait_s",
    "slow_layers",
    "slow_speed_percent",
    "nozzle_preheat_limit",
    "bed_preheat_limit",
)


class MacroUpdateError(Exception):
    """Raised when the managed macro cannot be safely migrated."""


def migrate_legacy_time_setting(line: str) -> str:
    match = re.match(
        r"^(\s*\{%[-+]?\s*set\s+)(dwell_ms|enclosure_wait_ms)"
        r"(\s*=\s*)([-+]?(?:\d+(?:\.\d*)?|\.\d+))(\s*%}\s*)$",
        line,
    )
    if not match:
        return line
    prefix, old_name, assignment, raw_value, suffix = match.groups()
    value = float(raw_value) / OLD_TIME_SETTINGS[old_name][1]
    new_name = OLD_TIME_SETTINGS[old_name][0]
    return f"{prefix}{new_name}{assignment}{value:g}{suffix}"


def update_macro_text(text: str) -> Tuple[str, bool]:
    if MANAGED_MARKER not in text:
        raise MacroUpdateError("Config is not marked as managed by this project")

    lines = text.splitlines()
    header_indexes = [
        index for index, line in enumerate(lines)
        if line.strip().lower() == MACRO_HEADER.lower()
    ]
    if len(header_indexes) != 1:
        raise MacroUpdateError(
            "Expected exactly one [gcode_macro RESUME_INTERRUPTED] section"
        )

    start = header_indexes[0]
    end = next(
        (
            index for index in range(start + 1, len(lines))
            if SECTION_RE.match(lines[index])
        ),
        len(lines),
    )
    macro_lines = [migrate_legacy_time_setting(line) for line in lines[start:end]]
    body = macro_lines[1:]
    existing_settings = set()
    for line in body:
        match = SETTING_RE.match(line)
        if match:
            existing_settings.add(match.group(1))

    if "dwell_s" not in existing_settings:
        # If both old and new names exist, the explicit new setting wins.
        existing_settings.discard("dwell_ms")
    if "enclosure_wait_s" not in existing_settings:
        existing_settings.discard("enclosure_wait_ms")

    missing = [
        (name, value, comment)
        for name, value, comment in NEW_SETTINGS
        if name not in existing_settings
    ]
    if missing:
        insert_at = next(
            (
                index for index, line in enumerate(macro_lines[1:], start=1)
                if "{% if" in line
            ),
            len(macro_lines),
        )
        additions = []
        for name, value, comment in missing:
            additions.extend([f"  {comment}", f"  {{% set {name} = {value} %}}"])
        macro_lines[insert_at:insert_at] = additions

    command_indexes = [
        index for index, line in enumerate(macro_lines)
        if "RUN_SHELL_COMMAND CMD=POWER_LOSS_RESUME" in line
    ]
    if len(command_indexes) != 1:
        raise MacroUpdateError(
            "Expected exactly one POWER_LOSS_RESUME shell command"
        )
    command_index = command_indexes[0]
    command = macro_lines[command_index]
    params_match = re.search(r'PARAMS="((?:\\.|[^"])*)"', command)
    if not params_match:
        raise MacroUpdateError(
            "Could not safely parse the POWER_LOSS_RESUME parameters"
        )
    params = params_match.group(1)
    params = re.sub(r"\{dwell_ms\}", "{dwell_s}", params)
    params = re.sub(
        r"\{enclosure_wait_ms\}", "{enclosure_wait_s}", params
    )
    for name in REQUIRED_ARGUMENTS:
        legacy_name = next(
            (
                old for old, (new, _) in OLD_TIME_SETTINGS.items()
                if new == name
            ),
            None,
        )
        if legacy_name:
            params = re.sub(r"\{" + legacy_name + r"\}", "{" + name + "}", params)
        if not re.search(r"\{" + re.escape(name) + r"\}", params):
            params += " {" + name + "}"
    macro_lines[command_index] = (
        command[:params_match.start(1)]
        + params
        + command[params_match.end(1):]
    )

    updated_lines = lines[:start] + macro_lines + lines[end:]
    updated = "\n".join(updated_lines)
    if text.endswith(("\n", "\r")):
        updated += "\n"
    return updated, updated != text


def update_macro(path: Path) -> bool:
    if path.is_symlink() or not path.is_file():
        raise MacroUpdateError(f"Managed config is missing or unsafe: {path}")
    original_bytes = path.read_bytes()
    newline = "\r\n" if b"\r\n" in original_bytes else "\n"
    text = original_bytes.decode("utf-8").replace("\r\n", "\n")
    updated, changed = update_macro_text(text)
    if changed:
        if newline != "\n":
            updated = updated.replace("\n", newline)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        backup = path.with_name(path.name + f".backup-before-update-{stamp}")
        suffix = 1
        while backup.exists():
            backup = path.with_name(
                path.name + f".backup-before-update-{stamp}-{suffix}"
            )
            suffix += 1
        shutil.copy2(str(path), str(backup))
        path.write_bytes(updated.encode("utf-8"))
    return changed


def main() -> int:
    if len(sys.argv) != 2:
        print("Usage: update_macro.py ACTIVE_PLR_CONFIG", file=sys.stderr)
        return 2
    try:
        changed = update_macro(Path(sys.argv[1]))
    except (OSError, UnicodeError, MacroUpdateError) as exc:
        print(f"Could not update managed PLR macro: {exc}", file=sys.stderr)
        return 1
    if changed:
        print("Updated managed RESUME_INTERRUPTED settings and shell parameters.")
    else:
        print("Managed RESUME_INTERRUPTED macro is already current.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
