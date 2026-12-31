import argparse
import io
import logging
import math
import os
import re
import secrets
import struct
import subprocess
import tempfile
import threading
import uuid
import webbrowser
from collections.abc import Sequence
from dataclasses import dataclass, field
from functools import wraps
from importlib.metadata import version
from pathlib import Path

from flask import Flask, cli, jsonify, render_template, request, send_file, session
from werkzeug.exceptions import RequestEntityTooLarge

from mnt.designer import design_rules, grids, plane, sidb_design
from mnt.pyfiction.layouts import (
    arrangement,
    cartesian_gate_layout,
    hexagonal_gate_layout,
    layout_input_port,
    obstructions,
)
from mnt.pyfiction.layouts.io import fgl_parsing_error, write_dot_layout, write_fgl_layout
from mnt.pyfiction.mol_qca.io import write_mol_qca_layout_svg
from mnt.pyfiction.networks import technology_network
from mnt.pyfiction.networks.io import read_network
from mnt.pyfiction.physical_design import (
    apply_bestagon_library,
    apply_qca_one_library,
    apply_sim7_mol_library,
    gold_cost_objective,
    gold_effort_mode,
    graph_oriented_layout_design,
    hexagonalization,
    orthogonal,
    post_layout_optimization,
    route_path,
    wiring_reduction,
)
from mnt.pyfiction.physical_design.path_finding import a_star
from mnt.pyfiction.qca.io import write_qca_layout, write_qca_layout_svg
from mnt.pyfiction.sidb.io import write_sqd_layout
from mnt.pyfiction.verification import (
    count_gate_types,
    critical_path_length_and_throughput,
    eq_type,
    equivalence_checking,
    equivalence_checking_stats,
    gate_level_drvs,
)

try:
    from mnt.pyfiction.physical_design import exact
except ImportError:
    exact = None


app = Flask(__name__)
app.secret_key = os.environ.get("MNT_DESIGNER_SECRET_KEY") or secrets.token_hex(32)
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["MAX_CONTENT_LENGTH"] = 5 * 1024 * 1024  # Entire request, including multipart overhead.
app.config["TRUSTED_HOSTS"] = ["localhost", "127.0.0.1", "[::1]"] + [
    host.strip() for host in os.environ.get("MNT_DESIGNER_TRUSTED_HOSTS", "").split(",") if host.strip()
]

# DOT and both QCA SVG writers visit every tile, including empty ones.
_MAX_DRAWING_TILES = 250_000

# Layouts and networks are process-local; use a single worker for hosted instances.
layouts = {}


@dataclass(frozen=True)
class _Source:
    code: str
    network: technology_network | None
    revision: str = field(default_factory=lambda: uuid.uuid4().hex)


sources: dict[str, _Source] = {}

# The server uses one worker; run at most one native gate search at a time.
sidb_design_lock = threading.Lock()


# Only the latest native update lives here, and only while its POST is running.
_progress = {}
_layout_writers = set()
_layout_revisions = {}

_Direction = tuple[int, int]
_Route = tuple[_Direction, _Direction]


@dataclass(frozen=True)
class _Crossing:
    kind: str
    # When signals enter from opposite sides, the two turns can pair in either direction.
    routes: tuple[_Route, ...] = ()


# Preserve the pairing while neighboring tiles are disconnected or moved.
_crossings: dict[str, dict[tuple[int, int], _Crossing]] = {}
_state_lock = threading.Lock()


def _layout_conflict(session_id):
    """Check under _state_lock before starting an edit or taking a snapshot."""
    if session_id in _layout_writers:
        return jsonify(success=False, error="Wait for the current layout operation to finish."), 409
    expected = request.headers.get("X-Layout-Revision")
    if expected is not None and expected != _layout_revisions.get(session_id, "empty"):
        return jsonify(success=False, error="The layout changed in another tab. Reload the page to refresh it."), 409
    return None


def _layout_updated(**details):
    """Publish a revision only when a writer commits a change."""
    revision = uuid.uuid4().hex
    _layout_revisions[session["session_id"]] = revision
    return jsonify(success=True, revision=revision, **details)


def _with_layout_snapshot(view):
    """Read the layout and its revision together, then release the lock for expensive operations."""

    @wraps(view)
    def snapshot(**kwargs):
        session_id = session.get("session_id")
        with _state_lock:
            if conflict := _layout_conflict(session_id):
                return conflict
            layout = layouts.get(session_id)
            revision = _layout_revisions.get(session_id, "empty")
            copy = layout.clone() if layout is not None else None
            if request.endpoint == "get_layout":
                kwargs["crossings"] = _crossings.get(session_id, {}).copy()
        return view(copy, revision, **kwargs)

    return snapshot


def _edits_layout(view):
    """Keep simultaneous edits in two tabs from overwriting one another."""

    @wraps(view)
    def exclusive(**kwargs):
        session_id = session["session_id"]
        with _state_lock:
            if conflict := _layout_conflict(session_id):
                return conflict
            _layout_writers.add(session_id)
        try:
            return view(**kwargs)
        finally:
            with _state_lock:
                _layout_writers.remove(session_id)

    return exclusive


def _with_progress(view):
    @wraps(view)
    def tracked(*args):
        run_id = request.headers.get("X-Progress-ID")
        if run_id is None:
            return view(*args, on_progress=None)
        if not re.fullmatch("[0-9a-f]{32}", run_id):
            return jsonify(success=False, error="Invalid progress ID."), 400
        key = (session["session_id"], run_id)
        with _state_lock:
            if key in _progress:
                return jsonify(success=False, error="This operation is already running."), 409
            _progress[key] = {}

        def update(task, completed, total):
            # Native callbacks can run outside Flask's request thread.
            with _state_lock:
                _progress[key] = {"task": task, "completed": completed, "total": total}

        try:
            return view(*args, on_progress=update)
        finally:
            with _state_lock:
                del _progress[key]

    return tracked


@app.get("/progress/<run_id>")
def progress(run_id):
    with _state_lock:
        latest = _progress.get((session.get("session_id"), run_id), {})
    return jsonify(latest)


@app.before_request
def protect_requests():
    if request.method == "POST":
        expected = session.get("csrf_token", "")
        supplied = request.headers.get("X-CSRF-Token", "")
        if not expected or not secrets.compare_digest(supplied.encode(), expected.encode()):
            return jsonify({"success": False, "error": "Reload this page before changing the design."}), 403
    return None


@app.after_request
def security_headers(response):
    response.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    if request.endpoint != "static":
        response.headers["Cache-Control"] = "no-store"
    return response


@app.errorhandler(RequestEntityTooLarge)
def request_too_large(_error):
    return jsonify({"success": False, "error": "Request exceeds the upload size limit."}), 413


def _internal_error_response():
    app.logger.exception("Unhandled request error")
    return jsonify({"success": False, "error": "An internal error occurred."})


@app.route("/")
def index():
    # Assign a unique session ID if not already present
    if "session_id" not in session:
        session["session_id"] = str(uuid.uuid4())
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    return render_template(
        "index.html",
        sidb_timeout_seconds=sidb_design.MAX_TIMEOUT_MS // 1000,
        schemes=grids.SCHEMES,
        exact_schemes=grids.EXACT_SCHEMES,
    )


def _can_crop(layout):
    if any(not layout.is_within_bounds(tile) for tile in layout.obstructed_coordinates()):
        return False
    if any(not layout.is_within_bounds(tile) for edge in layout.obstructed_connections() for tile in edge):
        return False
    # pyfiction exposes no list of overrides or holds. Its FGL writer validates
    # their bounds without walking a potentially huge grid of empty tiles.
    if not layout.is_regularly_clocked() or layout.num_se():
        with tempfile.TemporaryDirectory(prefix="mnt-designer-") as directory:
            try:
                write_fgl_layout(layout, str(Path(directory) / "crop.fgl"))
            except ValueError:
                return False
    return True


@app.post("/create_layout", defaults={"reset": False})
@app.post("/reset_layout", defaults={"reset": True})
@_edits_layout
def create_layout(reset):
    data = request.get_json(silent=True)
    try:
        width, height = int(data["x"]), int(data["y"])
        if min(width, height) < 1:
            raise ValueError
    except (ValueError, KeyError, TypeError, OverflowError):
        return jsonify(success=False, error="Layout dimensions must be positive integers."), 400
    session_id = session["session_id"]
    layout = layouts.get(session_id)
    was_hex = isinstance(layout, hexagonal_gate_layout)
    settings = grids.settings(data, grids.SCHEMES, hexagonal=was_hex and not reset)
    if settings is None:
        return jsonify(success=False, error="Choose a supported grid and clocking scheme."), 400
    hexagonal, scheme = settings

    try:
        extent = (width, height, 2)
        if layout is None or reset or was_hex != hexagonal:
            if (
                not reset
                and layout is not None
                and (not layout.is_empty() or not layout.is_regularly_clocked() or grids.conversion_error(layout))
            ):
                return jsonify(success=False, error="Hexagonalize the circuit or reset to change grid type."), 422
            candidate = (
                hexagonal_gate_layout(arrangement.EVEN_ROW, extent, scheme, "Layout")
                if hexagonal
                else cartesian_gate_layout(extent, scheme, "Layout")
            )
            return _store_layout(candidate)

        _, maximum = layout.bounding_box()
        if maximum is not None and (maximum.x >= width or maximum.y >= height):
            return jsonify(success=False, error="Layout dimensions would hide existing gates."), 400
        # A plain resize must retain custom clock overrides and unfinished crossing routes.
        change_clock = "scheme" in data and scheme != grids.scheme_key(layout)
        if not change_clock and grids.clock_map_too_large(layout, width, height):
            return jsonify(success=False, error="The custom clock map exceeds one million tiles."), 422
        resize = (width, height) != (layout.width(), layout.height())
        if not resize and not change_clock:
            return jsonify(
                success=True,
                revision=_layout_revisions.get(session_id, "empty"),
                **_canvas(layout, _crossings.get(session_id)),
            )
        candidate = layout.clone()
        if change_clock:
            candidate.replace_clocking_scheme(scheme)
        if resize:
            candidate.resize(extent)
            if (width < layout.width() or height < layout.height()) and not _can_crop(candidate):
                return jsonify(success=False, error="Cannot crop clock settings, delays or routing restrictions."), 422
        return _store_layout(candidate, crossings=_crossings.get(session_id))
    except (ValueError, OverflowError, TypeError):
        return jsonify(success=False, error="Invalid grid dimensions or clocking scheme."), 400


def _source_conflict(source):
    expected = request.headers.get("X-Source-Revision")
    if expected is not None and expected != (source.revision if source else "empty"):
        return jsonify(success=False, error="Verilog changed in another tab. Copy any edits and reload the page."), 409
    return None


def _with_source(view):
    """Use the exact network whose revision was displayed in the editor."""

    @wraps(view)
    def snapshot(*args, **kwargs):
        with _state_lock:
            source = sources.get(session["session_id"])
            if conflict := _source_conflict(source):
                return conflict
        return view(*args, network=source.network if source else None, **kwargs)

    return snapshot


def _store_source(code, network, *, return_code=False):
    session_id = session["session_id"]
    source = _Source(code, network)
    with _state_lock:
        if conflict := _source_conflict(sources.get(session_id)):
            return conflict
        sources[session_id] = source
    result = {"success": True, "sourceRevision": source.revision}
    if return_code:
        result["code"] = code
    return jsonify(result)


@app.route("/reset_editor", methods=["POST"])
def reset_editor():
    return _store_source("", None, return_code=True)


def _gate_layer(layout, x, y):
    # The editor projects both layers onto one tile. A lone upper wire is still editable.
    return 1 if layout.layers() > 1 and layout.is_empty_tile((x, y, 0)) else 0


def _opposed_ports(layout, x, y):
    """Return port directions for clocking with two opposite inputs, as in CFE."""
    if not x or not y:
        return None
    # Ask about the phases directly. Neighbor enumeration drops the east/south
    # port if a resize temporarily crops the empty tile at that end of a wire.
    horizontal = ((-1, 0), (1, 0))
    vertical = ((0, -1), (0, 1))
    for inputs, outputs in ((horizontal, vertical), (vertical, horizontal)):
        if all(layout.is_outgoing_clocked((x + dx, y + dy), (x, y)) for dx, dy in inputs) and all(
            layout.is_outgoing_clocked((x, y), (x + dx, y + dy)) for dx, dy in outputs
        ):
            return inputs, outputs
    return None


def _opposed_routes(layout, x, y, previous=()):
    """Pair the two turns by native layer. An axis alone cannot identify either wire."""
    ports = _opposed_ports(layout, x, y)
    if not ports:
        return ()
    inputs, outputs = ports
    if previous:
        # A move can reverse the local signal flow. Keep each wire on its layer.
        if previous[0][0] in inputs:
            return previous
        return tuple((target, source) for source, target in previous)

    def by_layer(directions, *, incoming):
        # If one end is missing, its partner is the remaining port.
        for z in (0, 1):
            wire = layout.find_object((x, y, z))
            ends = _input_tiles(layout, wire) if incoming else [layout.get_tile(p.object) for p in layout.sinks(wire)]
            if ends:
                if (ends[0].x - x, ends[0].y - y) != directions[z]:
                    return directions[::-1]
                break
        return directions

    return tuple(zip(by_layer(inputs, incoming=True), by_layer(outputs, incoming=False), strict=True))


def _hex_routes(y, kind, swapped=False):
    """Staggered ROW inputs and outputs face the same two column offsets."""
    left, right = -(y % 2), 1 - y % 2
    if swapped:
        left, right = right, left
    first, second = (right, left) if kind == "bufc" else (left, right)
    return (((first, -1), (left, 1)), ((second, -1), (right, 1)))


def _crossing_layer(layout, x, y, gate_type, nx, ny, *, incoming=False):
    """Find the wire serving a neighboring tile, regardless of native layer order."""
    crossing = _crossings.get(session["session_id"], {}).get((x, y))
    if isinstance(layout, hexagonal_gate_layout):
        routes = crossing.routes if crossing else _hex_routes(y, gate_type)
    else:
        routes = _opposed_routes(layout, x, y, crossing.routes if crossing else ())
    if routes:
        for z, (source, target) in enumerate(routes):
            if (source if incoming else target) == (nx - x, ny - y):
                return z
        return None

    horizontal = nx != x
    if incoming and gate_type == "bufk":
        horizontal = not horizontal
    for z in (0, 1):
        wire = layout.find_object((x, y, z))
        if wire is not None and (sinks := layout.sinks(wire)):
            return z if (layout.get_tile(sinks[0].object).x != x) == horizontal else 1 - z
    horizontal_input = horizontal == (gate_type == "bufc")
    for z in (0, 1):
        wire = layout.find_object((x, y, z))
        if wire is not None and (inputs := _input_tiles(layout, wire)):
            return z if (inputs[0].x != x) == horizontal_input else 1 - z
    # In a newly placed crossing the upper wire has a horizontal output.
    return int(horizontal)


def _valid_step(layout, sx, sy, tx, ty):
    return layout.is_adjacent_of((sx, sy), (tx, ty)) and layout.is_outgoing_clocked((sx, sy), (tx, ty))


def _source_object(layout, x, y, gate_type, target_x, target_y):
    if gate_type in ("bufc", "bufk"):
        if not layout.is_adjacent_of((x, y), (target_x, target_y)):
            return None
        z = _crossing_layer(layout, x, y, gate_type, target_x, target_y)
        if z is None:
            return None
    else:
        z = _gate_layer(layout, x, y)
    return layout.find_object((x, y, z))


def _fanout_error(layout, source):
    if source is None:
        return "Source gate not found."
    tile = layout.get_tile(source)
    if layout.is_po(source):
        limit = 0
    elif layout.is_wire(source) and tile.z == 0 and (layout.layers() == 1 or layout.is_empty_tile((tile.x, tile.y, 1))):
        limit = 2
    else:
        limit = 1
    if layout.fanout_size(source) >= limit:
        return f"Gate at {tile} cannot have more than {limit} outgoing connections."
    return None


@app.route("/place_gate", methods=["POST"])
@_edits_layout
def place_gate():
    try:
        data = request.json
        x, y = int(data["x"]), int(data["y"])
        gate_type = data["gate_type"]
        params = data["params"]
        layout = layouts.get(session["session_id"])
        if layout is None:
            return jsonify({"success": False, "error": "Layout not found."})
        if not (0 <= x < layout.width() and 0 <= y < layout.height()):
            return jsonify({"success": False, "error": "Tile is outside the layout."}), 400
        if not layout.is_empty_tile((x, y, _gate_layer(layout, x, y))):
            return jsonify({"success": False, "error": "Tile already has a gate."})

        binary = {
            "and": layout.create_and,
            "or": layout.create_or,
            "nor": layout.create_nor,
            "xor": layout.create_xor,
            "xnor": layout.create_xnor,
        }
        if gate_type == "pi":
            if params:
                return jsonify({"success": False, "error": "PI gate cannot have inputs."})
        elif gate_type in ("buf", "inv", "po"):
            if set(params) != {"first"}:
                return jsonify({"success": False, "error": f"{gate_type.upper()} gate requires exactly one input."})
        elif gate_type in binary or gate_type in ("bufc", "bufk"):
            if set(params) != {"first", "second"}:
                return jsonify({"success": False, "error": f"{gate_type.upper()} gate requires exactly two inputs."})
        else:
            return jsonify({"success": False, "error": f"Unsupported gate type: {gate_type}"})

        sources = []
        for key in ("first", "second"):
            if key not in params:
                continue
            position = params[key]["position"]
            sx, sy = int(position["x"]), int(position["y"])
            source = _source_object(layout, sx, sy, params[key]["gate_type"], x, y)
            if error := _fanout_error(layout, source):
                return jsonify({"success": False, "error": error})
            if not _valid_step(layout, sx, sy, x, y):
                return jsonify(success=False, error="Choose an adjacent input in the preceding clock phase.")
            if source in sources:
                return jsonify({"success": False, "error": "Choose two different inputs."})
            sources.append(source)

        routes = ()
        if gate_type == "pi":
            layout.create_pi("", (x, y))
        elif gate_type == "po":
            layout.create_po(sources[0], "", (x, y))
        elif gate_type == "inv":
            layout.create_not(sources[0], (x, y))
        elif gate_type == "buf":
            layout.create_buf(sources[0], (x, y))
        elif gate_type in binary:
            binary[gate_type](*sources, (x, y))
        else:
            first, second = map(layout.get_tile, sources)
            if isinstance(layout, hexagonal_gate_layout):
                # Encode the choice in the layer order even before outputs are wired.
                routes = _hex_routes(y, gate_type)
                upper_is_first = first.x - x == routes[1][0][0]
            else:
                opposed = (first.x == x) == (second.x == x)
                if opposed and (gate_type != "bufk" or not _opposed_ports(layout, x, y)):
                    return jsonify(success=False, error="Opposite inputs require a tile clocked for two turns.")
                # For opposite inputs, route the first selection to the west or north.
                upper_is_first = not opposed and (first.x != x) == (gate_type == "bufc")
            if layout.layers() == 1:
                layout.resize((layout.width(), layout.height(), 2))
            lower, upper = reversed(sources) if upper_is_first else sources
            layout.create_buf(lower, (x, y, 0))
            layout.create_buf(upper, (x, y, 1))
            if not routes:
                routes = _opposed_routes(layout, x, y)
            _crossings.setdefault(session["session_id"], {})[x, y] = _Crossing(gate_type, routes)

        return _layout_updated(
            routes=routes,
            updateFirstBufToFanout=len(sources) >= 1 and layout.fanout_size(sources[0]) == 2,
            updateSecondBufToFanout=len(sources) == 2 and layout.fanout_size(sources[1]) == 2,
        )
    except RequestEntityTooLarge:
        raise
    except Exception:
        return _internal_error_response()


@app.route("/delete_gate", methods=["POST"])
@_edits_layout
def delete_gate():
    try:
        data = request.json
        x, y = int(data["x"]), int(data["y"])
        layout = layouts.get(session["session_id"])
        if layout is None:
            return jsonify({"success": False, "error": "Layout not found."})

        found = False
        for z in reversed(range(layout.layers())):
            node = layout.find_object((x, y, z))
            if node is not None:
                layout.remove(node)
                found = True
        if not found:
            return jsonify({"success": False, "error": "Gate not found at the specified position."})
        _crossings.get(session["session_id"], {}).pop((x, y), None)
        return _layout_updated()
    except RequestEntityTooLarge:
        raise
    except Exception:
        return _internal_error_response()


def _unpaired_wires(layout):
    """Legacy FGL can place a wire on the crossing layer above an empty tile."""
    if layout.layers() > 1:
        for wire in layout.wires():
            tile = layout.get_tile(wire)
            if tile.z == 1 and layout.is_empty_tile((tile.x, tile.y)):
                yield wire, (tile.x, tile.y)


@app.route("/connect_gates", methods=["POST"])
@_edits_layout
def connect_gates():
    try:
        data = request.json
        layout = layouts.get(session["session_id"])
        if layout is None:
            return jsonify({"success": False, "error": "Layout not found."})

        sx, sy = int(data["source_x"]), int(data["source_y"])
        tx, ty = int(data["target_x"]), int(data["target_y"])
        source_type, target_type = data["source_gate_type"], data["target_gate_type"]
        crossing = source_type in ("bufc", "bufk") or target_type in ("bufc", "bufk")
        if crossing and data["find_path"]:
            return jsonify(success=False, error="Create a connected buffer next to the crossing before routing.")
        if not data["find_path"] and not _valid_step(layout, sx, sy, tx, ty):
            return jsonify(success=False, error="Choose an adjacent tile in the next clock phase.")

        source = _source_object(layout, sx, sy, source_type, tx, ty)
        if error := _fanout_error(layout, source):
            return jsonify({"success": False, "error": error})
        if target_type in ("bufc", "bufk"):
            tz = _crossing_layer(layout, tx, ty, target_type, sx, sy, incoming=True)
            if tz is None:
                return jsonify(success=False, error="No crossing input faces the selected source.")
        else:
            tz = _gate_layer(layout, tx, ty)
        target = layout.find_object((tx, ty, tz))
        if target is None:
            return jsonify({"success": False, "error": "Target gate not found."})

        inputs = layout.inputs(target)
        if source == target or source in inputs:
            return jsonify({"success": False, "error": "Choose two distinct, unconnected gates."})
        if None not in inputs:
            return jsonify({"success": False, "error": "The target gate has no free inputs."})
        port = layout_input_port(target, inputs.index(None))
        if data["find_path"]:
            # A* sees empty ground tiles, but the editor displays both layers on one grid.
            blocked = obstructions()
            for _, tile in _unpaired_wires(layout):
                blocked.obstruct_coordinate(tile)
            path = a_star(layout, layout.get_tile(source), layout.get_tile(target), obstructions=blocked)
            if not path:
                return jsonify({"success": False, "error": "No (crossing-free) path found between the selected gates."})
            route_path(layout, path, port)
            coordinates = [(coord.x, coord.y) for coord in path]
        else:
            layout.connect(source, port)
            coordinates = [(sx, sy), (tx, ty)]

        return _layout_updated(updateBufToFanout=layout.fanout_size(source) == 2, path=coordinates)
    except RequestEntityTooLarge:
        raise
    except Exception:
        return _internal_error_response()


@app.route("/move_gate", methods=["POST"])
@_edits_layout
def move_gate():
    try:
        data = request.json
        layout = layouts.get(session["session_id"])
        if layout is None:
            return jsonify({"success": False, "error": "Layout not found."})

        sx, sy = int(data["source_x"]), int(data["source_y"])
        tx, ty = int(data["target_x"]), int(data["target_y"])
        if not (0 <= tx < layout.width() and 0 <= ty < layout.height()):
            return jsonify({"success": False, "error": "Target tile is outside the layout."}), 400
        if any(not layout.is_empty_tile((tx, ty, z)) for z in range(layout.layers())):
            return jsonify({"success": False, "error": "Target tile already has a gate."}), 400

        nodes = [layout.find_object((sx, sy, z)) for z in range(layout.layers())]
        if all(node is None for node in nodes):
            return jsonify({"success": False, "error": "Source gate not found."})
        if data["source_gate_type"] in ("bufc", "bufk") and (len(nodes) < 2 or None in nodes):
            return jsonify({"success": False, "error": "Crossing gate is incomplete."}), 400

        if data["source_gate_type"] == "bufc" and _opposed_ports(layout, tx, ty):
            return jsonify(success=False, error="This tile requires a crossing with two turns."), 400

        # Moving in the editor detaches the old wires. Native moves preserve connections.
        for z, node in enumerate(nodes):
            if node is None:
                continue
            for port in layout.sinks(node):
                layout.disconnect(port)
            for index, source in enumerate(layout.inputs(node)):
                if source is not None:
                    layout.disconnect(layout_input_port(node, index))
            layout.move_object(node, (tx, ty, z))

        routes = ()
        if data["source_gate_type"] in ("bufc", "bufk"):
            crossings = _crossings.setdefault(session["session_id"], {})
            previous = crossings.pop((sx, sy), _Crossing(data["source_gate_type"]))
            if isinstance(layout, hexagonal_gate_layout):
                # Keep the same wire on the left across row parity changes.
                swapped = bool(previous.routes) and previous.routes[0][1][0] != -(sy % 2)
                routes = _hex_routes(ty, previous.kind, swapped)
            elif previous.kind == "bufk":
                routes = _opposed_routes(layout, tx, ty, previous.routes)
            crossings[tx, ty] = _Crossing(previous.kind, routes or previous.routes)
        return _layout_updated(updateGateType=data["source_gate_type"] == "fanout", routes=routes)
    except RequestEntityTooLarge:
        raise
    except Exception:
        return _internal_error_response()


@app.route("/check_design_rules", methods=["POST"])
@_with_layout_snapshot
def check_design_rules(layout, _revision):
    try:
        if not layout:
            return jsonify({"success": False, "error": "Layout not found."})

        warnings, errors, report, violations = design_rules.check_design_rules(layout)
        return jsonify(success=True, errors=errors, warnings=warnings, report=report, violations=violations)
    except Exception:
        return _internal_error_response()


@app.route("/check_equivalence", methods=["POST"])
@_with_layout_snapshot
@_with_source
def check_equivalence(layout, _revision, network):
    try:
        session_id = session.get("session_id")
        if not session_id:
            return jsonify({"success": False, "error": "Session not found."}), 400

        if not layout:
            return jsonify({"success": False, "error": "Layout not found."}), 404

        if not network:
            return jsonify({"success": False, "error": "Network not found."}), 404

        mapping = plane.input_mapping(network, layout)
        equivalence, counter_example = check_equivalence_function(layout, network, mapping)
        with _state_lock:
            if sources[session_id].network is not network:
                return jsonify(success=False, error="Verilog changed during verification. Reload the page."), 409

        return (
            jsonify(
                {
                    "success": True,
                    "equivalence": equivalence,
                    "tiedInputs": bool(mapping),
                    "counter_example": counter_example,
                }
            ),
            200,
        )

    except Exception:
        return _internal_error_response(), 500


def check_equivalence_function(layout, network, mapping):
    stats = equivalence_checking_stats()
    eq = equivalence_checking(network, layout, stats, input_mapping=mapping)

    if eq == eq_type.STRONG:
        equivalence = "STRONG"
        counter_example = None  # No counter example needed
    elif eq == eq_type.WEAK:
        equivalence = "WEAK"
        counter_example = None  # No counter example needed
    else:
        equivalence = "NO"
        counter_example = stats.counter_example

    return equivalence, counter_example


def _send_layout_file(layout, writer, filename, mimetype, *params, **options):
    # Each request owns its files; read the result before the temporary directory is removed.
    with tempfile.TemporaryDirectory(prefix="mnt-designer-") as directory:
        path = Path(directory) / filename
        writer(layout, str(path), *params, **options)
        content = path.read_bytes()

    # Leave room for the multipart headers when uploading the downloaded layout again.
    limit = app.config["MAX_CONTENT_LENGTH"]
    too_large = False
    if writer is write_fgl_layout and limit is not None and len(content) + 1024 > limit:
        # Only strip indentation from native v2 output. The writer escapes whitespace in names.
        content = re.sub(rb">\r?\n[ \t]*<", b"><", content)
        too_large = len(content) + 1024 > limit

    response = send_file(io.BytesIO(content), as_attachment=True, mimetype=mimetype, download_name=filename)
    if too_large:
        response.headers["X-Designer-Reimport"] = "too-large"
    return response


@app.route("/export_layout", methods=["GET"])
@_with_layout_snapshot
def export_layout(layout, _revision):
    try:
        if not layout:
            return jsonify({"success": False, "error": "Layout not found."})

        unpaired = list(_unpaired_wires(layout))
        if unpaired:
            if request.args.get("lower_wires") != "1":
                return jsonify(
                    {
                        "success": False,
                        "error": "FGL v2 requires a wire below each crossing wire.",
                        "can_lower_wires": True,
                    }
                ), 422
            for wire, tile in unpaired:
                layout.move_object(wire, tile)
        return _send_layout_file(layout, write_fgl_layout, "layout.fgl", "application/fgl")
    except ValueError:
        return jsonify(
            {
                "success": False,
                "error": "FGL v2 requires a complete, physically valid layout. Check the design rules before exporting.",
            }
        ), 422
    except Exception:
        return _internal_error_response()


@app.route("/export_dot_layout", methods=["GET"])
@_with_layout_snapshot
def export_dot_layout(layout, _revision):
    try:
        if not layout:
            return jsonify({"success": False, "error": "Layout not found."})

        if layout.width() * layout.height() > _MAX_DRAWING_TILES:
            return jsonify(success=False, error="Grid too large for DOT. Export the gate-level FGL instead."), 422
        return _send_layout_file(layout, write_dot_layout, "layout.dot", "application/dot")

    except Exception:
        return _internal_error_response()


@app.get("/layout_report")
@_with_layout_snapshot
def layout_report(layout, revision):
    """Calculate timing on demand, leaving unfinished layouts available for inspection."""
    try:
        if layout is None or layout.is_empty():
            return jsonify(success=False, error="Place or import a circuit first."), 404
        counts = count_gate_types(layout)
        gates = {
            "AND": counts.num_and2,
            "OR": counts.num_or2,
            "NOT": counts.num_inv,
            "NAND": counts.num_nand2,
            "NOR": counts.num_nor2,
            "XOR": counts.num_xor2,
            "XNOR": counts.num_xnor2,
        }
        gates["Other"] = layout.num_gates() - sum(gates.values())
        _, errors = gate_level_drvs(layout)
        path = cycles = None
        if not errors and layout.num_pos():
            try:
                path, cycles = critical_path_length_and_throughput(layout)
            except ValueError:
                # The timing analysis also requires complete, acyclic output paths.
                pass
        return jsonify(
            success=True,
            revision=revision,
            clocking=grids.clock_name(layout),
            hexagonal=isinstance(layout, hexagonal_gate_layout),
            width=layout.width(),
            height=layout.height(),
            inputs=layout.num_pis(),
            outputs=layout.num_pos(),
            gates={name: count for name, count in gates.items() if count},
            wires=layout.num_wires(),
            fanouts=counts.num_fanout,
            crossings=layout.num_crossings(),
            criticalPath=path,
            cyclesPerResult=cycles,
            errors=errors,
        )
    except Exception:
        return _internal_error_response()


@app.get("/export_qca_layout", defaults={"technology": "qca"})
@app.get("/export_mol_qca_layout", defaults={"technology": "mol_qca"})
@app.get("/export_sidb_layout", defaults={"technology": "sidb"})
@_with_layout_snapshot
def export_cell_layout(layout, _revision, technology):
    """Use the same library for the preview and the corresponding native export."""
    file_format = request.args.get("format", "svg")
    preview = request.args.get("preview") == "1"
    output = {
        ("qca", "svg"): (write_qca_layout_svg, "layout_qca.svg"),
        ("qca", "qca"): (write_qca_layout, "layout_qca.qca"),
        ("mol_qca", "svg"): (write_mol_qca_layout_svg, "layout_mol_qca.svg"),
        ("sidb", "svg"): (sidb_design.write_svg, "layout_sidb.svg"),
        ("sidb", "sqd"): (write_sqd_layout, "layout_sidb.sqd"),
    }.get((technology, file_format))
    if output is None or (preview and file_format != "svg"):
        return jsonify(success=False, error="Unsupported file format for this technology."), 400
    writer, filename = output

    try:
        if layout is None or layout.is_empty():
            return jsonify(success=False, error="Place or import a circuit first."), 404
        if gate_level_drvs(layout)[1]:
            return jsonify(success=False, error="Resolve design rule errors before exporting cells."), 422
        options = {}
        if technology != "sidb" and isinstance(layout, hexagonal_gate_layout):
            return jsonify(success=False, error="Choose Bestagon for a hexagonal layout."), 422
        if technology == "sidb":
            if error := sidb_design.mapping_error(layout):
                return jsonify(success=False, error=error), 422
            cells = apply_bestagon_library(sidb_design.bestagon_grid(layout))
            count = cells.num_dots()
            if file_format == "svg":
                options["preview"] = preview
        else:
            if file_format == "svg":
                tiles = layout.width() * layout.height()
                if tiles > _MAX_DRAWING_TILES:
                    return jsonify(success=False, error="Grid too large for QCA SVG. Resize it or export FGL."), 422
                # Detailed QCA drawings include a clock zone for each empty tile.
                if technology == "qca" and tiles > 10_000:
                    options["simple"] = True
            cells = apply_sim7_mol_library(layout) if technology == "mol_qca" else apply_qca_one_library(layout)
            count = cells.num_cells()

        if preview and count > 10_000:
            return jsonify(
                success=False, error="Preview exceeds 10,000 cells. Use Export to save the full layout."
            ), 422
        mimetype = "image/svg+xml" if file_format == "svg" else "application/octet-stream"
        response = _send_layout_file(cells, writer, filename, mimetype, **options)
        response.headers["X-Cell-Count"] = str(count)
        return response
    except (ValueError, OverflowError):
        library = {"qca": "QCA ONE", "mol_qca": "SIM(7)", "sidb": "Bestagon"}[technology]
        return jsonify(
            success=False,
            error=f"{library} cannot map this layout. Check gate types, orientations and clocking.",
        ), 422
    except Exception:
        return _internal_error_response()


@app.route("/design_sidb_layout", methods=["POST"])
@_with_layout_snapshot
@_with_progress
def design_sidb_layout(layout, _revision, on_progress):
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"success": False, "error": "Expected JSON gate-design settings."}), 400
    count = data.get("number_of_canvas_sidbs", 3)
    mode = data.get("design_mode", "QUICKCELL")
    export_format = data.get("export_format", "svg")
    timeout = data.get("timeout", sidb_design.MAX_TIMEOUT_MS)
    if type(count) is not int or not 1 <= count <= 3:
        return jsonify({"success": False, "error": "Choose between 1 and 3 canvas SiDBs per gate."}), 400
    if mode not in sidb_design.MODES or export_format not in ("svg", "sqd"):
        return jsonify({"success": False, "error": "Unsupported gate-design method or export format."}), 400
    if type(timeout) is not int or not 1 <= timeout <= sidb_design.MAX_TIMEOUT_MS:
        return jsonify(
            {
                "success": False,
                "error": f"Search timeout must be between 1 and {sidb_design.MAX_TIMEOUT_MS} milliseconds.",
            }
        ), 400
    epsilon_r = data.get("epsilon_r", 5.6)
    lambda_tf = data.get("lambda_tf", 5.0)
    mu_minus = data.get("mu_minus", -0.32)
    base = data.get("base", 3)
    try:
        finite_parameters = all(
            type(value) in (int, float) and math.isfinite(value) for value in (epsilon_r, lambda_tf, mu_minus)
        )
    except OverflowError:
        finite_parameters = False
    if not finite_parameters or epsilon_r <= 0 or lambda_tf <= 0:
        return jsonify(
            {
                "success": False,
                "error": "Physical parameters must be finite numbers; permittivity and screening length must be positive.",
            }
        ), 400
    if type(base) is not int or base not in (2, 3):
        return jsonify({"success": False, "error": "Choose 2 or 3 charge states."}), 400

    if layout is None or not layout.num_pis() or not layout.num_pos():
        return jsonify({"success": False, "error": "Create a connected layout with inputs and outputs first."}), 400
    if not sidb_design_lock.acquire(blocking=False):
        return jsonify(
            {"success": False, "error": "Another SiDB gate design is running. Try again when it finishes."}
        ), 409
    try:
        return _send_layout_file(
            layout,
            sidb_design.write_layout,
            f"layout_sidb_designed.{export_format}",
            "image/svg+xml" if export_format == "svg" else "application/xml",
            count,
            mode,
            epsilon_r,
            lambda_tf,
            mu_minus,
            base,
            timeout,
            on_progress=on_progress,
        )
    except sidb_design.InvalidLayoutError as error:
        return jsonify({"success": False, "error": str(error)}), 422
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as error:
        if isinstance(error, subprocess.TimeoutExpired) or error.returncode == 4:
            return jsonify(
                {
                    "success": False,
                    "error": "Gate design exceeded its time budget. Try fewer canvas SiDBs or random search.",
                }
            ), 504
        if error.returncode == 2:
            return jsonify(
                {
                    "success": False,
                    "error": "No SiDB circuit could be designed with these settings. Try another SiDB count or search method; some gate types and orientations are unsupported.",
                }
            ), 422
        if error.returncode == 3:
            return jsonify(
                {
                    "success": False,
                    "error": "The layout has design-rule errors. Check and repair the layout before designing SiDB gates.",
                }
            ), 422
        return _internal_error_response(), 500
    except Exception:
        return _internal_error_response(), 500
    finally:
        sidb_design_lock.release()


@app.route("/import_layout", methods=["POST"])
@_edits_layout
def import_layout():
    try:
        # Get the uploaded file with the key 'file'
        file = request.files.get("file")
        if not file:
            return jsonify({"success": False, "error": "No file provided."})

        with tempfile.TemporaryDirectory(prefix="mnt-designer-") as directory:
            path = Path(directory) / "layout.fgl"
            file.save(path)
            try:
                layout = grids.read_layout(str(path))
            except fgl_parsing_error:
                return jsonify(success=False, error="Select a valid Cartesian or even-row hexagonal FGL layout."), 400
            if isinstance(layout, hexagonal_gate_layout) and not grids.is_hex_row(layout):
                return jsonify(success=False, error="Hexagonal editing requires even-row ROW clocking."), 422

        if grids.clock_map_too_large(layout, layout.width(), layout.height()):
            return jsonify(success=False, error="The custom clock map exceeds one million tiles."), 422

        # Valid FGL can contain gates that the editor cannot render.
        try:
            return _store_layout(layout)
        except ValueError:
            return jsonify(success=False, error="This layout contains gates Designer cannot display."), 422

    except RequestEntityTooLarge:
        raise
    except Exception:
        return _internal_error_response()


@app.route("/get_layout", methods=["GET"])
@_with_layout_snapshot
def get_layout(layout, revision, crossings):
    try:
        if not layout:
            return jsonify({"success": False, "error": "Layout not found."})

        return jsonify(success=True, revision=revision, **_canvas(layout, crossings))
    except Exception:
        return _internal_error_response()


@app.get("/get_bounding_box")
@_with_layout_snapshot
def get_bounding_box(layout, _revision):
    maximum = layout.bounding_box()[1] if layout is not None else None
    if maximum is None:
        return jsonify(success=True, max_x=0, max_y=0)
    return jsonify(success=True, max_x=maximum.x, max_y=maximum.y)


@app.route("/get_verilog_code", methods=["GET"])
def get_verilog_code():
    try:
        # Ensure the user has a session_id
        if "session_id" not in session:
            return jsonify({"success": False, "error": "Session not found."}), 400

        session_id = session["session_id"]

        # Retrieve the Verilog code for the current session
        with _state_lock:
            source = sources.get(session_id)

        if source is None:
            return jsonify({"success": False, "error": "Verilog code not found."})

        # Return the Verilog code
        return jsonify(success=True, code=source.code, sourceRevision=source.revision)

    except Exception:
        return _internal_error_response(), 500


def _save_verilog(code, *, return_code=False):
    with tempfile.TemporaryDirectory(prefix="mnt-designer-") as directory:
        path = Path(directory) / "network.v"
        path.write_text(code, encoding="utf-8")
        try:
            network = read_network(str(path))
        except RuntimeError:
            return jsonify(success=False, error="Check the Verilog syntax and name the main module 'top'."), 400
    return _store_source(code, network, return_code=return_code)


@app.route("/save_verilog_code", methods=["POST"])
def save_verilog_code():
    try:
        data = request.json
        code = data.get("code", "")

        return _save_verilog(code)
    except RequestEntityTooLarge:
        raise
    except Exception:
        return _internal_error_response()


@app.route("/import_verilog_code", methods=["POST"])
def import_verilog_code():
    try:
        # Get the uploaded file with the key 'file'
        uploaded_file = request.files.get("file")
        if not uploaded_file:
            return jsonify({"success": False, "error": "No file provided."})

        return _save_verilog(uploaded_file.read().decode("utf-8"), return_code=True)
    except UnicodeDecodeError:
        return jsonify(success=False, error="Choose a UTF-8 encoded Verilog file."), 400
    except RequestEntityTooLarge:
        raise
    except Exception:
        return _internal_error_response()


def _canvas(layout, crossings):
    dimensions, gates = get_layout_information(layout, crossings)
    return {"layoutDimensions": dimensions, "gates": gates, "clocking": grids.clock_grid(layout)}


def _store_layout(layout, *, source=None, crossings=None, **details):
    canvas = _canvas(layout, crossings)
    session_id = session["session_id"]
    with _state_lock:
        # Each successful save/import replaces the network, even in another tab.
        if source is not None and sources[session_id].network is not source:
            return jsonify(
                success=False, error="Verilog changed during placement. Reload the page before trying again."
            ), 409
        layouts[session_id] = layout
        _crossings[session_id] = {
            (g["x"], g["y"]): _Crossing(g["type"], g.get("routes", ()))
            for g in canvas["gates"]
            if g["type"] in ("bufc", "bufk")
        }
    return _layout_updated(**canvas, **details)


def _placement_error(network, max_nodes):
    if network.size() > max_nodes:
        return f"Network size exceeds {max_nodes} nodes."
    if not network.num_pos():
        return "Placement requires at least one primary output."

    outputs = network.pos()
    for index, output in enumerate(outputs):
        if network.is_constant(output):
            return f"Cannot place constant or unconnected output {network.get_output_name(index)}."

    # pyfiction returns the output drivers directly. Check every gate, including internal ones.
    connected = set(outputs)
    for gate in network.gates():
        inputs = network.fanins(gate)
        if any(network.is_constant(source) for source in inputs):
            return "Simplify constant gate inputs before placement."
        if len(inputs) > 2:
            return "Use gates with at most two inputs for placement."
        connected.update(inputs)

    for pin in network.pis():
        if pin not in connected:
            name = network.get_name(pin) if network.has_name(pin) else str(pin)
            return f"Connect or remove unused input {name} before placement."
    return None


@app.route("/apply_orthogonal", methods=["POST"])
@_edits_layout
@_with_progress
@_with_source
def apply_orthogonal(on_progress, network):
    try:
        if not network:
            return jsonify(
                {
                    "success": False,
                    "error": "Network not found. Please save or import Verilog code first.",
                }
            )

        if error := _placement_error(network, 500):
            return jsonify(success=False, error=error)

        layout = orthogonal(network, on_progress=on_progress)

        return _store_layout(layout, source=network)
    except Exception:
        return _internal_error_response()


@app.post("/apply_plane")
@_edits_layout
@_with_progress
@_with_source
def apply_plane(on_progress, network):
    if not network:
        return jsonify(success=False, error="Save or import Verilog first.")
    try:
        if error := _placement_error(network, 150):
            return jsonify(success=False, error=error)
        layout, _ = plane.design_plane(network, on_progress=on_progress)
        return _store_layout(layout, source=network, duplicateInputs=layout.num_pis() - network.num_pis())
    except plane.PlaneError as error:
        return jsonify(success=False, error=error.user_message)
    except (ValueError, RuntimeError):
        return jsonify(success=False, error="PLANE could not route this network. Try a smaller circuit or GOLD.")
    except Exception:
        return _internal_error_response()


@app.route("/apply_gold", methods=["POST"])
@_edits_layout
@_with_progress
@_with_source
def apply_gold(on_progress, network):
    try:
        if not network:
            return jsonify(
                {
                    "success": False,
                    "error": "Network not found. Please save or import Verilog code first.",
                }
            )

        if error := _placement_error(network, 150):
            return jsonify(success=False, error=error)

        data = request.json
        if not isinstance(data, dict):
            return jsonify(success=False, error="GOLD parameters must be a JSON object."), 400
        mode = data.get("mode")
        if mode not in ("HIGH_EFFICIENCY", "HIGH_EFFORT", "HIGHEST_EFFORT"):
            return jsonify({"success": False, "error": f"Unknown mode: {mode}."})
        cost = data.get("cost")
        if cost not in ("AREA", "WIRES", "CROSSINGS", "ACP"):
            return jsonify({"success": False, "error": f"Unknown cost objective: {cost}."})

        seed = data.get("seed")
        if "seed" in data and (type(seed) is not int or not 0 <= seed <= 4294967295):
            return jsonify(success=False, error="Use an integer seed between 0 and 4294967295."), 400
        # The native limit (2**20 per gap) could exhaust the canvas on the inputs alone.
        spacing = data.get("tiles_to_skip_between_pis", 0)
        pins = network.num_pis()
        max_spacing = (10_000 - pins) // max(1, pins - 1)
        if type(spacing) is not int or not 0 <= spacing <= max_spacing:
            return jsonify(
                success=False, error=f"Choose 0 to {max_spacing} empty tiles between inputs for this network."
            ), 400
        vary_spacing = data.get("randomize_tiles_to_skip_between_pis", False)
        straight = data.get("straight_inverters", False)
        if type(vary_spacing) is not bool or type(straight) is not bool:
            return jsonify(success=False, error="Use true or false for spacing variation and straight inverters."), 400
        if vary_spacing and not spacing:
            return jsonify(success=False, error="Choose a positive input spacing before varying it."), 400

        layout = graph_oriented_layout_design(
            network,
            on_progress=on_progress,
            mode=gold_effort_mode[mode],
            cost=gold_cost_objective[cost],
            timeout=int(data["timeout"]),
            num_vertex_expansions=int(data["num_vertex_expansions"]),
            planar=bool(data.get("planar")),
            return_first=bool(data.get("return_first")),
            enable_multithreading=bool(data.get("enable_multithreading")),
            seed=seed,
            straight_inverters=straight,
            tiles_to_skip_between_pis=spacing,
            randomize_tiles_to_skip_between_pis=vary_spacing,
        )
        if layout:
            return _store_layout(layout, source=network)
        return jsonify(success=False, error="No layout found with the specified parameters.")
    except RequestEntityTooLarge:
        raise
    except Exception:
        return _internal_error_response()


@app.route("/apply_exact", methods=["POST"])
@_edits_layout
@_with_progress
@_with_source
def apply_exact(on_progress, network):
    try:
        if not network:
            return jsonify(
                {
                    "success": False,
                    "error": "Network not found. Please save or import Verilog code first.",
                }
            )

        if error := _placement_error(network, 30):
            return jsonify(success=False, error=error)

        if exact is None:
            return jsonify(
                {
                    "success": False,
                    "error": "Pyfiction was installed without Z3 enabled.",
                }
            )
        # Parameters
        data = request.json
        if not isinstance(data, dict):
            return jsonify({"success": False, "error": "Exact parameters must be a JSON object."}), 400
        # Match the native uint16_t bounds, size_t thread count, and unsigned timeout.
        limits = {
            "upper_bound_x": 65535,
            "upper_bound_y": 65535,
            "upper_bound_area": 65535,
            "num_threads": (1 << (8 * struct.calcsize("P"))) - 1,
            "timeout": 4294967295,
        }
        # Pass only supplied limits so omitted values use the solver's defaults.
        options = {name: data[name] for name in limits if name in data}
        for name, value in options.items():
            maximum = limits[name]
            if type(value) is not int or not 1 <= value <= maximum:
                return jsonify({"success": False, "error": f"{name} must be an integer between 1 and {maximum}."}), 400
        fixed_size = data.get("fixed_size", False)
        if type(fixed_size) is not bool:
            return jsonify(success=False, error="Use true or false for fixed size."), 400
        both_axes = "upper_bound_x" in options and "upper_bound_y" in options
        if fixed_size and "upper_bound_area" not in options and not both_axes:
            return jsonify(success=False, error="For a fixed size, set the area or both dimensions."), 400
        settings = grids.settings(data, grids.EXACT_SCHEMES)
        if settings is None:
            return jsonify(success=False, error="Choose a supported grid and clocking scheme."), 400
        hexagonal, scheme = settings
        if hexagonal:
            options.update(layout_type=hexagonal_gate_layout, layout_arrangement=arrangement.EVEN_ROW)
        layout = exact(
            network,
            on_progress=on_progress,
            scheme=scheme,
            fixed_size=fixed_size,
            crossings=bool(data.get("crossings", True)),
            border_io=bool(data.get("border_io", True)),
            straight_inverters=bool(data.get("straight_inverters", False)),
            desynchronize=bool(data.get("desynchronize", True)),
            minimize_wires=bool(data.get("minimize_wires", False)),
            minimize_crossings=bool(data.get("minimize_crossings", False)),
            **options,
        )
        if layout:
            return _store_layout(layout, source=network)
        return jsonify(success=False, error="No layout found with the specified parameters.")
    except RequestEntityTooLarge:
        raise
    except Exception:
        return _internal_error_response()


def _refinement_error(layout):
    if layout is None or layout.is_empty():
        return "Place or import a circuit first."
    if not grids.is_2ddwave(layout):
        return "This operation requires a Cartesian layout with 2DDWave clocking."
    _, errors = gate_level_drvs(layout)
    if errors:
        return f"Fix the {errors} design rule {'error' if errors == 1 else 'errors'} before refining this layout."
    return None


def _store_refinement(original, candidate, **details):
    if not _can_crop(candidate):
        return jsonify(success=False, error="The result would crop a delay or routing restriction."), 422
    if gate_level_drvs(candidate)[1] or equivalence_checking(original, candidate) == eq_type.NO:
        return jsonify(success=False, error="The result failed verification. The original layout is unchanged."), 422
    return _store_layout(candidate, **details)


@app.post("/apply_hexagonalization")
@_edits_layout
@_with_progress
def apply_hexagonalization(on_progress):
    layout = layouts.get(session["session_id"])
    if error := _refinement_error(layout):
        return jsonify(success=False, error=error), 422
    if error := grids.conversion_error(layout):
        return jsonify(success=False, error=error), 422
    try:
        candidate = hexagonalization(layout, on_progress=on_progress)
        return _store_refinement(layout, candidate)
    except (ValueError, RuntimeError, OverflowError):
        return jsonify(success=False, error="This circuit could not be hexagonalized."), 422


@app.post("/apply_wiring_reduction")
@_edits_layout
@_with_progress
def apply_wiring_reduction(on_progress):
    try:
        original = layouts.get(session["session_id"])
        if error := _refinement_error(original):
            return jsonify(success=False, error=error)

        candidate = original.clone()
        wiring_reduction(candidate, timeout=10000, on_progress=on_progress)
        before, after = original.num_wires(), candidate.num_wires()
        if after >= before:
            return jsonify(success=True, wiresBefore=before, wiresAfter=before, changed=False)
        return _store_refinement(original, candidate, wiresBefore=before, wiresAfter=after, changed=True)
    except ValueError:
        return jsonify(success=False, error="Wire reduction requires a connected 2DDWave layout with valid routes.")
    except Exception:
        return _internal_error_response()


@app.route("/apply_optimization", methods=["POST"])
@_edits_layout
@_with_progress
def apply_optimization(on_progress):
    try:
        original = layouts.get(session["session_id"])
        if error := _refinement_error(original):
            return jsonify(success=False, error=error)
        layout = original.clone()
        data = request.json
        max_gate_relocations = data.get("max_gate_relocations")
        post_layout_optimization(
            layout,
            on_progress=on_progress,
            max_gate_relocations=int(max_gate_relocations) if max_gate_relocations is not None else None,
            optimize_pos_only=bool(data.get("optimize_pos_only")),
            planar_optimization=bool(data.get("planar_optimization")),
            timeout=int(data["timeout"]),
        )

        return _store_refinement(original, layout)
    except RequestEntityTooLarge:
        raise
    except Exception:
        return _internal_error_response()


def _input_tiles(layout, node):
    return [layout.get_tile(source) for source in layout.inputs(node) if source is not None]


def _crossing_type(layout, x, y, layers, cached):
    """Recover the wire pairing from either connected layer, including imported layer orders."""
    hexagonal = isinstance(layout, hexagonal_gate_layout)
    if hexagonal and cached:
        return cached.kind, cached.routes
    for z, (wire, incoming) in enumerate(layers):
        if incoming and (sinks := layout.sinks(wire)):
            source = incoming[0]
            target = layout.get_tile(sinks[0].object)
            if hexagonal:
                # A straight diagonal crosses columns. A turn returns to the same column.
                kind = "bufc" if source.x != target.x else "bufk"
                return kind, _hex_routes(y, kind, swapped=target.x != x + z - y % 2)
            return ("bufc" if source.x == target.x or source.y == target.y else "bufk"), ()

    if cached:
        return cached.kind, ()

    # Input-only crossings encode intent in the layer assigned to each input.
    for z in (1, 0):
        if incoming := layers[z][1]:
            if hexagonal:
                kind = "bufc" if incoming[0].x != x + z - y % 2 else "bufk"
                return kind, _hex_routes(y, kind)
            straight = incoming[0].x != x if z == 1 else incoming[0].y != y
            return ("bufc" if straight else "bufk"), ()
    return "bufk", _hex_routes(y, "bufk") if hexagonal else ()


def get_layout_information(layout, crossings=None):
    dimensions = {"x": layout.width(), "y": layout.height()}
    gates = []
    objects = (*layout.pis(), *layout.gates(), *layout.wires(), *layout.pos())
    tiles = {}
    for obj in objects:
        tile = layout.get_tile(obj)
        tiles.setdefault((tile.x, tile.y), [None, None])[tile.z] = obj
    may_oppose = not isinstance(layout, hexagonal_gate_layout) and not (
        layout.is_regularly_clocked() and layout.is_clocking_scheme("2DDWAVE")
    )
    for (x, y), (lower, upper) in sorted(tiles.items()):
        node = lower if lower is not None else upper
        name = ""
        inputs = _input_tiles(layout, node)
        routes = ()
        if layout.is_pi(node) or layout.is_po(node):
            gate_type = "pi" if layout.is_pi(node) else "po"
            name = layout.get_name(node)
        elif layout.is_wire(node):
            if lower is not None and upper is not None:
                cached = crossings.get((x, y)) if crossings else None
                upper_inputs = _input_tiles(layout, upper)
                if may_oppose:
                    routes = _opposed_routes(layout, x, y, cached.routes if cached else ())
                if routes:
                    gate_type = "bufk"
                else:
                    gate_type, routes = _crossing_type(layout, x, y, ((lower, inputs), (upper, upper_inputs)), cached)
                inputs.extend(upper_inputs)
            else:
                gate_type = "fanout" if layout.fanout_size(node) == 2 else "buf"
        elif layout.is_inv(node):
            gate_type = "inv"
        elif layout.is_and(node):
            gate_type = "and"
        elif layout.is_nand(node):
            gate_type = "nand"
        elif layout.is_or(node):
            gate_type = "or"
        elif layout.is_nor(node):
            gate_type = "nor"
        elif layout.is_xor(node):
            gate_type = "xor"
        elif layout.is_xnor(node):
            gate_type = "xnor"
        else:
            raise ValueError("Unsupported gate type")

        gates.append(
            {
                "x": x,
                "y": y,
                "type": gate_type,
                "connections": [{"sourceX": tile.x, "sourceY": tile.y} for tile in inputs],
                "name": name,
                **({"routes": routes} if routes else {}),
            }
        )
    return dimensions, gates


def start_server(host: str = "127.0.0.1", port: int = 5001, open_browser: bool = True) -> None:
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    url_host = f"[{host}]" if ":" in host else host
    if host not in {"0.0.0.0", "::"} and url_host not in app.config["TRUSTED_HOSTS"]:
        app.config["TRUSTED_HOSTS"] = [*app.config["TRUSTED_HOSTS"], url_host]
    url = f"http://{url_host}:{port}"
    print(
        f"Server is hosted at: {url}.",
        "To stop it, interrupt the process (e.g., via CTRL+C). \n",
    )
    cli.show_server_banner = lambda *_args: None
    if open_browser:
        webbrowser.open(url)
    app.run(debug=False, host=host, port=port)


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Start the MNT Designer web interface.")
    parser.add_argument("--host", default="127.0.0.1", help="Address to bind to (default: 127.0.0.1).")
    parser.add_argument("--port", type=int, default=5001, help="Port to listen on (default: 5001).")
    parser.add_argument("--no-browser", action="store_true", help="Do not open a browser automatically.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {version('mnt.designer')}")
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    start_server(host=args.host, port=args.port, open_browser=not args.no_browser)


if __name__ == "__main__":
    main()
