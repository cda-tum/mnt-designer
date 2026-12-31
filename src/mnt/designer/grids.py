"""Clock phases, supported grid types and FGL loading shared by the editor and SiDB worker."""

from mnt.pyfiction.layouts import arrangement, cartesian_gate_layout, hexagonal_gate_layout
from mnt.pyfiction.layouts.io import fgl_parsing_error, read_fgl_layout

EXACT_SCHEMES = {
    "2DDWAVE": "2DDWave",
    "2DDWAVE3": "2DDWave (3 phases)",
    "USE": "USE",
    "RES": "RES",
    "ESR": "ESR",
    "CFE": "CFE",
    "SRS": "SRS",
    "BANCS": "BANCS",
}
# Row and column clocking on a square grid leave no second input for binary gates.
SCHEMES = {**EXACT_SCHEMES, "ROW": "ROW", "COLUMNAR": "Columnar"}


GateLayout = cartesian_gate_layout | hexagonal_gate_layout


def read_layout(filename: str) -> GateLayout:
    """Let the native FGL reader validate the topology, including legacy files."""
    try:
        return read_fgl_layout(filename)
    except fgl_parsing_error:
        return read_fgl_layout(filename, layout_type=hexagonal_gate_layout)


def is_2ddwave(layout: GateLayout) -> bool:
    """A custom map can keep the scheme name even when its signal directions change."""
    return (
        isinstance(layout, cartesian_gate_layout)
        and layout.is_regularly_clocked()
        and layout.is_clocking_scheme("2DDWAVE")
    )


def is_hex_row(layout: GateLayout) -> bool:
    return (
        isinstance(layout, hexagonal_gate_layout)
        and layout.get_arrangement() == arrangement.EVEN_ROW
        and layout.is_regularly_clocked()
        and layout.is_clocking_scheme("ROW")
        and layout.num_clocks() == 4
    )


def conversion_error(layout: GateLayout) -> str | None:
    """Native hexagonalization omits metadata even when the logic stays equivalent."""
    if layout.num_se():
        return "Conversion cannot preserve synchronization delays."
    if layout.obstructed_coordinates() or layout.obstructed_connections():
        return "Conversion cannot preserve routing restrictions."
    return None


def _repeating_clock(layout: GateLayout) -> bool:
    return layout.is_regularly_clocked() and layout.get_clocking_scheme_name() in SCHEMES


def clock_map_too_large(layout: GateLayout, width: int, height: int) -> bool:
    # A sparse FGL can specify huge dimensions. Only non-repeating maps need a phase per tile.
    return width * height > 1_000_000 and not _repeating_clock(layout)


def clock_name(layout: GateLayout) -> str:
    name = layout.get_clocking_scheme_name()
    return name if layout.is_regularly_clocked() else f"{name} (custom)"


def scheme_key(layout: GateLayout) -> str | None:
    """The native layout reports the same name for three- and four-phase 2DDWave."""
    if not _repeating_clock(layout):
        return None
    name = layout.get_clocking_scheme_name()
    if layout.num_clocks() == 3 and name != "BANCS":
        return "2DDWAVE3" if name == "2DDWAVE" else None
    return name


def clock_grid(layout: GateLayout):
    """Read one repeating period for regular Bench schemes, or all zones for custom clocking."""
    name, count = clock_name(layout), layout.num_clocks()
    width, height = layout.width(), layout.height()
    if _repeating_clock(layout):
        # BANCS alternates mirrored rows across a six-tile period.
        period = 6 if name == "BANCS" else count
        width, height = min(width, period), min(height, period)
    return {
        "name": name,
        "scheme": scheme_key(layout),
        "hexagonal": isinstance(layout, hexagonal_gate_layout),
        "count": count,
        "rows": [[layout.get_clock_number((x, y)) + 1 for x in range(width)] for y in range(height)],
    }


def settings(data: dict, schemes: dict[str, str], *, hexagonal: bool = False) -> tuple[bool, str]:
    grid = data.get("grid", "hexagonal" if hexagonal else "cartesian")
    if grid not in ("cartesian", "hexagonal"):
        raise ValueError("Choose a Cartesian or hexagonal grid.")
    scheme = data.get("scheme", "ROW" if grid == "hexagonal" else "2DDWAVE")
    if not isinstance(scheme, str) or scheme.upper() not in (("ROW",) if grid == "hexagonal" else schemes):
        raise ValueError("Choose a supported clocking scheme for this grid.")
    return grid == "hexagonal", scheme.upper()
