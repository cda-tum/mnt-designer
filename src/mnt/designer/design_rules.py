"""Translate pyfiction's structured design-rule report into tile highlights."""

import json
from collections import defaultdict

from mnt.pyfiction.layouts import cartesian_gate_layout
from mnt.pyfiction.verification import gate_level_drv_stats, gate_level_drvs

_TILE_RULES = (
    ("Topology", "Objects outside extent", "Tile is outside the layout."),
    ("Topology", "Non adjacent connections", "Connected tiles must be adjacent."),
    ("Topology", "Missing connections", "A connection is missing."),
    ("Topology", "Wires crossing gates", "Only a wire may cross above another wire."),
    ("Clocking", "Improperly clocked tiles", "Connection does not follow the clock phases."),
    ("I/O ports", "Border I/O ports", "Place inputs and outputs on the layout border."),
)


def check_design_rules(layout: cartesian_gate_layout) -> tuple[int, int, str, list[dict[str, int | str]]]:
    """Return native counts, a plain-text summary and the affected tiles by severity."""
    stats = gate_level_drv_stats()
    warnings, errors = gate_level_drvs(layout.clone(), statistics=stats)
    report = json.loads(stats.report)
    groups = {"Topology": [], "Clocking": [], "I/O ports": []}
    by_tile = defaultdict(list)

    # A single bad connection can mark both endpoints, and several can share a tile.
    for group, rule, message in _TILE_RULES:
        tiles = report[rule]
        if not tiles:
            continue
        severity = "warning" if rule == "Border I/O ports" else "error"
        count = len(tiles)
        groups[group].append(f"{severity.title()} · {message} ({count} tile{'s' if count != 1 else ''})")
        for tile in tiles:
            by_tile[tile, severity].append(message)

    # Missing primary ports are layout-wide errors with no tile to highlight.
    counts = report["I/O counts"]
    if counts:
        for port, label in (("PIs", "input"), ("POs", "output")):
            if not counts[f"Counted {port}"]:
                groups["I/O ports"].append(f"Error · Missing primary {label}.")
            elif counts[f"Counted {port}"] != counts[f"Specified {port}"]:
                groups["I/O ports"].append(f"Error · Primary {label} count differs from the declared count.")

    lines = [f"Errors {errors} · Warnings {warnings}"]
    for group, issues in groups.items():
        lines.append(group if issues else f"{group} · Passed")
        lines.extend(f"  {issue}" for issue in issues)

    violations = []
    for (tile, severity), messages in by_tile.items():
        x, y, z = map(int, tile.strip("()").split(","))
        violations.append({"x": x, "y": y, "z": z, "severity": severity, "message": " ".join(messages)})
    return warnings, errors, "\n".join(lines), violations
