#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Generate a Klipper power-loss recovery G-code file."""

import argparse
import ast
import configparser
import math
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

NUMBER = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)"
MOTION_RE = re.compile(r"^G(?:0|00|1|01)(?:\s|$)", re.IGNORECASE)
PARAMETER_RE = re.compile(
    rf"(?:^|\s)([A-Z])\s*({NUMBER})(?=\s|$)", re.IGNORECASE
)
TEMPERATURE_RE = re.compile(
    rf"^\s*(M104|M109|M140|M190)\s+.*?\bS\s*({NUMBER})(?:\s|$)",
    re.IGNORECASE,
)
FAN_COMMAND_RE = re.compile(r"^M(?:106|107)(?:\s|$)", re.IGNORECASE)


class RecoveryError(Exception):
    """Raised when a safe recovery file cannot be produced."""


def parse_saved_value(raw: str) -> str:
    value = raw.strip()
    try:
        parsed = ast.literal_eval(value)
    except (SyntaxError, ValueError):
        parsed = value
    if not isinstance(parsed, str):
        return str(parsed)
    while len(parsed) >= 2 and parsed[0] == parsed[-1] and parsed[0] in "\"'":
        parsed = parsed[1:-1]
    return parsed


def load_variables(path: Path) -> Dict[str, str]:
    if not path.is_file():
        raise RecoveryError(f"Saved variables file does not exist: {path}")
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str.lower
    try:
        with path.open(encoding="utf-8") as stream:
            parser.read_file(stream)
    except (OSError, configparser.Error) as exc:
        raise RecoveryError(f"Cannot read saved variables file: {exc}") from exc
    if not parser.has_section("Variables"):
        raise RecoveryError("Saved variables file has no [Variables] section")
    return {
        key.lower(): parse_saved_value(value)
        for key, value in parser.items("Variables")
    }


def parse_motion(line: str) -> Tuple[Optional[str], Dict[str, float]]:
    command = line.split(";", 1)[0].strip().upper()
    if not MOTION_RE.match(command):
        return None, {}
    parameters = {
        key.upper(): float(value) for key, value in PARAMETER_RE.findall(command)
    }
    return command, parameters


def parse_fan_command(line: str) -> Optional[str]:
    command = line.split(";", 1)[0].strip().upper()
    return command if FAN_COMMAND_RE.match(command) else None


def find_fan_restore_index(
    motions: List[Tuple[int, str, Dict[str, float]]],
    start_index: int,
    resume_layer_z: float,
    layer_count: int,
) -> int:
    boundaries = find_layer_boundaries(motions, start_index, resume_layer_z)
    if len(boundaries) >= layer_count:
        return boundaries[layer_count - 1]
    raise RecoveryError(
        "Not enough higher layer Z moves to restore the part-cooling fan"
    )


def find_layer_boundaries(
    motions: List[Tuple[int, str, Dict[str, float]]],
    start_index: int,
    resume_layer_z: float,
) -> List[int]:
    current_layer_z = resume_layer_z
    boundaries = []
    for index, _, parameters in motions:
        if index <= start_index:
            continue
        z_value = parameters.get("Z")
        if z_value is not None and z_value > current_layer_z + 0.005:
            current_layer_z = z_value
            boundaries.append(index)
    return boundaries


def scale_extrusion_speeds(
    lines: List[str],
    speed_ranges: List[Tuple[int, int, float]],
    initial_feedrate: Optional[float],
    absolute_extrusion: bool,
    initial_e: float,
) -> Dict[int, Tuple[str, Optional[str]]]:
    scaled = {}
    feedrate = initial_feedrate
    current_e = initial_e
    absolute_e = absolute_extrusion
    for start_index, end_index, speed_percent in speed_ranges:
        for index in range(start_index, end_index):
            line = lines[index]
            code, separator, comment = line.partition(";")
            command, parameters = parse_motion(code)
            if command is None:
                command_name = code.strip().upper()
                if re.match(r"^M82(?:\s|$)", command_name):
                    absolute_e = True
                elif re.match(r"^M83(?:\s|$)", command_name):
                    absolute_e = False
                elif command_name.startswith("G92"):
                    e_match = re.search(
                        rf"(?:^|\s)E\s*({NUMBER})(?=\s|$)", command_name
                    )
                    if e_match:
                        current_e = float(e_match.group(1))
                continue

            if "F" in parameters:
                feedrate = parameters["F"]
            is_extrusion_move = False
            if "E" in parameters:
                e_value = parameters["E"]
                is_extrusion_move = (
                    e_value > current_e if absolute_e else e_value > 0
                )
                current_e = e_value if absolute_e else current_e + e_value
            if not is_extrusion_move:
                continue
            if feedrate is None or feedrate <= 0:
                raise RecoveryError(
                    "Cannot slow resumed extrusion move because its feed rate is unknown"
                )

            original_feedrate = feedrate
            slow_feedrate = original_feedrate * speed_percent / 100.0
            feed_match = re.search(
                rf"(?i)(?P<prefix>(?:^|\s)F\s*)({NUMBER})(?=\s|$)", code
            )
            if feed_match:
                code = (
                    code[: feed_match.start(2)]
                    + f"{slow_feedrate:g}"
                    + code[feed_match.end(2) :]
                )
            else:
                code = code.rstrip() + f" F{slow_feedrate:g}"
            transformed = code + (separator + comment if separator else "")
            scaled[index] = (transformed, f"G1 F{original_feedrate:g}")
    return scaled


def metadata_temperature(
    lines: List[str], names: Tuple[str, ...]
) -> Optional[float]:
    keys = "|".join(re.escape(name) for name in names)
    pattern = re.compile(
        rf"^\s*;\s*(?:{keys})\s*=\s*({NUMBER})(?:\s*,.*)?\s*$",
        re.IGNORECASE,
    )
    for line in lines:
        match = pattern.match(line)
        if match:
            return float(match.group(1))
    return None


def find_normal_temperatures(
    lines: List[str], resume_index: int
) -> Tuple[float, float]:
    bed_temp = None
    nozzle_temp = None
    for line in lines[:resume_index]:
        match = TEMPERATURE_RE.match(line.split(";", 1)[0])
        if not match:
            continue
        command, raw_value = match.groups()
        if command.upper() in ("M140", "M190"):
            bed_temp = float(raw_value)
        else:
            nozzle_temp = float(raw_value)

    # Slicer metadata contains explicit normal-layer values; prefer it over
    # startup heater commands, which may contain first-layer temperatures.
    bed_temp = metadata_temperature(
        lines, ("hot_plate_temp", "bed_temperature")
    ) or bed_temp
    nozzle_temp = metadata_temperature(lines, ("nozzle_temperature",)) or nozzle_temp
    if (
        bed_temp is None
        or nozzle_temp is None
        or not math.isfinite(bed_temp)
        or not math.isfinite(nozzle_temp)
        or bed_temp <= 0
        or nozzle_temp <= 0
    ):
        raise RecoveryError(
            "Normal bed/nozzle temperatures were not found in the print G-code"
        )
    return bed_temp, nozzle_temp


def validate_options(
    bed_factor: float,
    nozzle_factor: float,
    z_lift: float,
    dwell_s: float,
    fan_off_layers: int,
    enclosure_wait_s: float,
    slow_layers: int,
    slow_speed_percent: float,
    nozzle_preheat_limit: Optional[float],
    bed_preheat_limit: Optional[float],
) -> None:
    if not math.isfinite(bed_factor) or not 1.0 <= bed_factor <= 1.10:
        raise RecoveryError("Bed preheat factor must be between 1.00 and 1.10")
    if not math.isfinite(nozzle_factor) or not 1.0 <= nozzle_factor <= 1.10:
        raise RecoveryError("Nozzle preheat factor must be between 1.00 and 1.10")
    if not math.isfinite(z_lift) or not 0 <= z_lift <= 20:
        raise RecoveryError("Z lift must be between 0 and 20 mm")
    if not math.isfinite(dwell_s) or not 0 <= dwell_s <= 60:
        raise RecoveryError("Dwell must be between 0 and 60 seconds")
    if not 0 <= fan_off_layers <= 2:
        raise RecoveryError("Part-cooling fan off layers must be 0, 1, or 2")
    if not math.isfinite(enclosure_wait_s) or not 0 <= enclosure_wait_s <= 60:
        raise RecoveryError("Enclosure wait must be between 0 and 60 seconds")
    if not 0 <= slow_layers <= 10:
        raise RecoveryError("Slow layers must be between 0 and 10")
    if not math.isfinite(slow_speed_percent) or not 1 <= slow_speed_percent <= 100:
        raise RecoveryError("Slow speed must be between 1 and 100 percent")
    if nozzle_preheat_limit is not None and (
        not math.isfinite(nozzle_preheat_limit) or nozzle_preheat_limit <= 0
    ):
        raise RecoveryError("Nozzle preheat limit must be a positive temperature")
    if bed_preheat_limit is not None and (
        not math.isfinite(bed_preheat_limit) or bed_preheat_limit <= 0
    ):
        raise RecoveryError("Bed preheat limit must be a positive temperature")


def build_recovery(
    source_path: Path,
    saved_z: float,
    output_path: Path,
    excluded_names: str,
    bed_factor: float,
    nozzle_factor: float,
    z_lift: float,
    dwell_s: float,
    fan_off_layers: int = 2,
    enclosure_wait_s: float = 30,
    slow_layers: int = 2,
    slow_speed_percent: float = 50,
    nozzle_preheat_limit: Optional[float] = None,
    bed_preheat_limit: Optional[float] = None,
) -> Tuple[float, float, float]:
    validate_options(
        bed_factor,
        nozzle_factor,
        z_lift,
        dwell_s,
        fan_off_layers,
        enclosure_wait_s,
        slow_layers,
        slow_speed_percent,
        nozzle_preheat_limit,
        bed_preheat_limit,
    )
    if not math.isfinite(saved_z) or saved_z <= 0:
        raise RecoveryError("Saved Z must be a positive finite number")
    if not source_path.is_file():
        raise RecoveryError(f"Original print G-code does not exist: {source_path}")

    try:
        lines = source_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        raise RecoveryError(f"Cannot read original print G-code: {exc}") from exc

    motions = []
    for index, line in enumerate(lines):
        command, parameters = parse_motion(line)
        if command is not None:
            motions.append((index, command, parameters))

    saved_matches = [
        item
        for item in motions
        if "Z" in item[2] and abs(item[2]["Z"] - saved_z) <= 0.005
    ]
    if not saved_matches:
        raise RecoveryError(
            f"No G-code move matches saved Z={saved_z:g}; refusing unsafe restart"
        )
    last_saved_index = saved_matches[-1][0]
    next_layer = next(
        (
            item
            for item in motions
            if item[0] > last_saved_index
            and item[2].get("Z", saved_z) > saved_z + 0.005
        ),
        None,
    )
    if next_layer is None:
        raise RecoveryError(f"No later layer exists after saved Z={saved_z:g}")
    resume_layer_z = next_layer[2]["Z"]
    resume_move = next(
        (
            item
            for item in motions
            if item[0] >= next_layer[0]
            and "X" in item[2]
            and "Y" in item[2]
            and "E" not in item[2]
        ),
        None,
    )
    if resume_move is None:
        raise RecoveryError("No non-extruding XY travel exists at the resume layer")
    resume_index, _, resume_parameters = resume_move
    bed_temp, nozzle_temp = find_normal_temperatures(lines, resume_index)

    object_definitions = [
        line.split(";", 1)[0].strip()
        for line in lines
        if re.match(r"^\s*EXCLUDE_OBJECT_DEFINE\s+NAME=", line, re.IGNORECASE)
    ]
    active_object = None
    start_pattern = re.compile(
        r"^\s*EXCLUDE_OBJECT_START\b.*?\bNAME=([^\s;]+)", re.IGNORECASE
    )
    end_pattern = re.compile(r"^\s*EXCLUDE_OBJECT_END\b", re.IGNORECASE)
    for line in lines[:resume_index]:
        code = line.split(";", 1)[0]
        start_match = start_pattern.match(code)
        if start_match:
            active_object = start_match.group(1)
        elif end_pattern.match(code):
            active_object = None

    extrusion_mode = "M83"
    last_e = 0.0
    feedrate = None
    fan_command = None
    for line in lines[:resume_index]:
        code = line.split(";", 1)[0].strip().upper()
        if re.match(r"^M(?:82|83)(?:\s|$)", code):
            extrusion_mode = code.split()[0]
        parsed_fan_command = parse_fan_command(line)
        if parsed_fan_command:
            fan_command = parsed_fan_command
        _, parameters = parse_motion(line)
        if "E" in parameters:
            last_e = parameters["E"]
        if "F" in parameters:
            feedrate = parameters["F"]

    fan_restore_index = None
    if fan_off_layers:
        fan_restore_index = find_fan_restore_index(
            motions, resume_index, resume_layer_z, fan_off_layers
        )
    slow_moves = {}
    if slow_layers:
        boundaries = find_layer_boundaries(
            motions, resume_index, resume_layer_z
        )
        layer_starts = [resume_index] + boundaries
        speed_ranges = []
        for layer_number in range(1, slow_layers + 2):
            layer_index = layer_number - 1
            if layer_index >= len(layer_starts):
                break
            range_start = layer_starts[layer_index]
            range_end = (
                layer_starts[layer_index + 1]
                if layer_index + 1 < len(layer_starts)
                else len(lines)
            )
            speed_percent = (
                slow_speed_percent
                if layer_number <= slow_layers
                else slow_speed_percent + (100 - slow_speed_percent) / 2
            )
            speed_ranges.append((range_start, range_end, speed_percent))
        slow_moves = scale_extrusion_speeds(
            lines,
            speed_ranges,
            feedrate,
            extrusion_mode == "M82",
            last_e,
        )

    bed_preheat_temp = bed_temp * bed_factor
    if bed_preheat_limit is not None:
        bed_preheat_temp = min(bed_preheat_temp, bed_preheat_limit)
    nozzle_preheat_temp = nozzle_temp * nozzle_factor
    if nozzle_preheat_limit is not None:
        nozzle_preheat_temp = min(nozzle_preheat_temp, nozzle_preheat_limit)

    generated = [
        "SET_GCODE_OFFSET Z=0 MOVE=0",
        f"SET_KINEMATIC_POSITION Z={saved_z:g} SET_HOMED=XYZ",
        f"M140 S{bed_preheat_temp:g}",
        f"M190 S{bed_preheat_temp:g}",
        f"M104 S{nozzle_preheat_temp:g}",
        f"M109 S{nozzle_preheat_temp:g}",
        f"G4 S{dwell_s:g}",
        f"M140 S{bed_temp:g}",
        f"M104 S{nozzle_temp:g}",
        "G91",
        f"G1 Z{z_lift:g} F600",
        "G90",
        "G28 X Y",
    ]
    if fan_off_layers:
        generated.append("M106 S0")
    generated.extend(
        [
            f"G4 S{enclosure_wait_s:g}",
            "EXCLUDE_OBJECT_DEFINE RESET=1",
        ]
    )
    generated.extend(object_definitions)
    generated.extend(
        f"EXCLUDE_OBJECT NAME={name}"
        for name in excluded_names.split()
    )
    if active_object:
        generated.append(f"EXCLUDE_OBJECT_START NAME={active_object}")
    generated.extend(
        [
            f"G1 X{resume_parameters['X']:g} Y{resume_parameters['Y']:g} F6000",
            f"G1 Z{resume_layer_z:g} F600",
            f"G92 E{0 if extrusion_mode == 'M83' else last_e:g}",
            extrusion_mode,
            "M118 PLR resume position prepared",
        ]
    )
    if fan_off_layers:
        restore_fan_command = fan_command
        for index, line in enumerate(lines[resume_index:], start=resume_index):
            current_fan_command = parse_fan_command(line)
            if index < fan_restore_index and current_fan_command:
                restore_fan_command = current_fan_command
                continue
            if index == fan_restore_index and restore_fan_command:
                generated.append(restore_fan_command)
            transformed, feed_restore = slow_moves.get(index, (line, None))
            generated.append(transformed)
            if feed_restore:
                generated.append(feed_restore)
    else:
        if fan_command:
            generated.append(fan_command)
        for index, line in enumerate(lines[resume_index:], start=resume_index):
            transformed, feed_restore = slow_moves.get(index, (line, None))
            generated.append(transformed)
            if feed_restore:
                generated.append(feed_restore)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        output_path.write_text("\n".join(generated) + "\n", encoding="utf-8")
    except OSError as exc:
        raise RecoveryError(f"Cannot write recovery G-code: {exc}") from exc
    print(
        f"Created {output_path}; saved Z={saved_z:g}, "
        f"resume Z={resume_layer_z:g}, bed={bed_temp:g}C, nozzle={nozzle_temp:g}C"
    )
    return bed_temp, nozzle_temp, resume_layer_z


def run_generate(args: argparse.Namespace) -> None:
    variables = load_variables(args.variables)
    filepath = variables.get("filepath", "")
    filename = args.file or variables.get("last_file", "")
    saved_z = args.z
    if saved_z is None:
        try:
            saved_z = float(variables.get("power_resume_z", ""))
        except ValueError as exc:
            raise RecoveryError("Saved Z is missing or invalid") from exc
    if not filepath or not filename:
        raise RecoveryError("Saved filepath or filename is missing")
    basename = Path(filename).name
    if basename in ("", ".", ".."):
        raise RecoveryError("Saved print filename is invalid")
    output_path = args.output_dir / basename
    build_recovery(
        Path(filepath),
        saved_z,
        output_path,
        variables.get("plr_excluded_objects", ""),
        args.bed_factor,
        args.nozzle_factor,
        args.z_lift,
        args.dwell_s,
        args.fan_off_layers,
        args.enclosure_wait_s,
        args.slow_layers,
        args.slow_speed_percent,
        args.nozzle_preheat_limit,
        args.bed_preheat_limit,
    )


def run_clear(args: argparse.Namespace) -> None:
    if not args.output_dir.exists():
        print(f"No recovery directory to clear at {args.output_dir}")
        return
    removed = 0
    for target in args.output_dir.iterdir():
        if target.is_file() and target.suffix.lower() == ".gcode":
            target.unlink()
            removed += 1
    print(f"Removed {removed} generated recovery G-code file(s)")


def make_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command")
    generate = subparsers.add_parser("generate", help="generate recovery G-code")
    generate.add_argument("--variables", type=Path, required=True)
    generate.add_argument("--output-dir", type=Path, default=None)
    generate.add_argument("--z", type=float)
    generate.add_argument("--file")
    generate.add_argument("--bed-factor", type=float, default=1.05)
    generate.add_argument("--nozzle-factor", type=float, default=1.05)
    generate.add_argument("--z-lift", type=float, default=2)
    generate.add_argument("--dwell-s", type=float, default=60)
    generate.add_argument("--fan-off-layers", type=int, default=2)
    generate.add_argument("--enclosure-wait-s", type=float, default=30)
    generate.add_argument("--slow-layers", type=int, default=2)
    generate.add_argument("--slow-speed-percent", type=float, default=50)
    generate.add_argument("--nozzle-preheat-limit", type=float)
    generate.add_argument("--bed-preheat-limit", type=float)
    clear = subparsers.add_parser("clear", help="remove the saved recovery G-code")
    clear.add_argument("--variables", type=Path, required=True)
    clear.add_argument("--output-dir", type=Path, default=None)
    return parser


def main() -> int:
    parser = make_parser()
    args = parser.parse_args()
    if args.command is None:
        parser.error("a command is required")
    script_dir = Path(__file__).resolve().parent
    if args.output_dir is None:
        args.output_dir = script_dir.parent / "gcodes" / "plr_custom"
    try:
        if args.command == "generate":
            run_generate(args)
        else:
            run_clear(args)
    except (RecoveryError, OSError, ValueError) as exc:
        print(f"PLR stopped: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
