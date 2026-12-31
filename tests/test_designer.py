"""Small end-to-end checks against the installed pyfiction bindings."""

import io
import re
import struct
import subprocess
import sys
from importlib.metadata import version
from xml.etree import ElementTree

import pytest

from mnt.designer import app as designer

VERILOG = """module top(a, b, y);
input a, b;
output y;
assign y = a & b;
endmodule
"""
EXPORTS = {
    "/export_layout": "layout.fgl",
    "/export_dot_layout": "layout.dot",
    "/export_qca_layout": "layout_qca.svg",
    "/export_sidb_layout": "layout_sidb.svg",
    "/export_mol_qca_layout": "layout_mol_qca.svg",
    "/export_qca_layout?format=qca": "layout_qca.qca",
    "/export_sidb_layout?format=sqd": "layout_sidb.sqd",
}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setitem(designer.app.config, "TESTING", True)
    for name in ("layouts", "sources"):
        monkeypatch.setattr(designer, name, {})
    with designer.app.test_client() as client:
        authorize(client)
        yield client


def authorize(client):
    response = client.get("/")
    assert response.status_code == 200
    token = re.search(r'name="csrf-token" content="([^"]+)"', response.get_data(as_text=True))[1]
    client.environ_base["HTTP_X_CSRF_TOKEN"] = token
    return token


@pytest.mark.parametrize("route", ["/reset_editor", "/reset_layout", "/import_layout", "/design_sidb_layout"])
@pytest.mark.parametrize("token", ["", "wrong", "é"])
def test_mutations_require_the_session_token(placed, route, token):
    original = placed.get("/get_layout").get_json()
    response = placed.post(route, headers={"X-CSRF-Token": token}, data={})
    assert response.status_code == 403
    assert response.get_json()["success"] is False
    assert placed.get("/get_layout").get_json() == original
    assert placed.get("/get_verilog_code").get_json()["code"] == VERILOG


def test_token_is_session_bound_and_survives_reload(client):
    token = client.environ_base["HTTP_X_CSRF_TOKEN"]
    assert authorize(client) == token
    other = designer.app.test_client()
    assert authorize(other) != token
    assert other.post("/reset_editor", headers={"X-CSRF-Token": token}).status_code == 403
    assert other.post("/reset_editor").get_json()["success"]


def test_host_and_browser_headers(client, monkeypatch):
    assert client.get("/", base_url="http://attacker.example").status_code == 400
    assert client.post("/reset_layout", base_url="http://attacker.example", json={}).status_code in {400, 403}
    monkeypatch.setitem(designer.app.config, "TRUSTED_HOSTS", ["designer.example"])
    page = client.get("/", base_url="https://designer.example")
    assert page.status_code == 200
    assert page.headers["Cache-Control"] == "no-store"
    assert page.headers["Content-Security-Policy"] == "frame-ancestors 'none'"
    assert page.headers["X-Frame-Options"] == "DENY"
    assert page.headers["X-Content-Type-Options"] == "nosniff"


def test_sparse_layout_does_not_scan_empty_tiles(monkeypatch):
    layout = designer.cartesian_gate_layout((100, 100, 1), "2DDWave")
    pi = layout.create_pi("a", (0, 0, 0))
    wire = layout.create_buf(pi, (1, 0, 0))
    gate = layout.create_not(wire, (1, 1, 0))
    layout.create_po(gate, "y", (2, 1, 0))
    gate_layer = designer._gate_layer
    visited = []

    def bounded_gate_layer(layout, x, y):
        visited.append((x, y))
        assert len(visited) <= 4, "Empty layout tiles must not be scanned"
        return gate_layer(layout, x, y)

    monkeypatch.setattr(designer, "_gate_layer", bounded_gate_layer)
    dimensions, gates = designer.get_layout_information(layout)
    assert dimensions == {"x": 100, "y": 100}
    assert visited == [(0, 0), (1, 0), (1, 1), (2, 1)]
    assert [gate["type"] for gate in gates] == ["pi", "buf", "inv", "po"]


def post(client, route, payload=None, *, success=True):
    response = client.post(route, json=payload or {})
    assert response.is_json, response.get_data(as_text=True)
    result = response.get_json()
    assert result["success"] is success, result
    return result


def test_unexpected_errors_are_logged_without_leaking(client, monkeypatch, caplog):
    detail = "sensitive implementation detail"

    class FailingStore:
        @staticmethod
        def get(_key):
            raise RuntimeError(detail)

    monkeypatch.setattr(designer, "sources", FailingStore())
    with caplog.at_level("ERROR", logger=designer.app.logger.name):
        response = client.get("/get_verilog_code")

    assert response.status_code == 500
    assert response.get_json() == {"success": False, "error": "An internal error occurred."}
    assert detail not in response.get_data(as_text=True)
    assert detail in caplog.text


@pytest.fixture
def placed(client):
    post(client, "/save_verilog_code", {"code": VERILOG})
    post(client, "/apply_orthogonal")
    return client


def test_design_workflow(placed):
    layout = placed.get("/get_layout").get_json()
    assert layout["success"]
    assert {gate["type"] for gate in layout["gates"]} >= {"pi", "and", "po"}
    assert placed.get("/get_verilog_code").get_json()["code"] == VERILOG
    assert post(placed, "/check_design_rules")["errors"] == 0
    assert post(placed, "/check_equivalence")["equivalence"] in {"STRONG", "WEAK"}
    optimized = post(
        placed,
        "/apply_optimization",
        {"timeout": 1000, "max_gate_relocations": 1, "optimize_pos_only": False, "planar_optimization": True},
    )
    assert optimized["gates"]
    assert post(placed, "/check_equivalence")["equivalence"] in {"STRONG", "WEAK"}


@pytest.mark.parametrize(
    "inputs,logic,message",
    [
        ("a", "assign y = 1'b0;", "constant or unconnected output y"),
        ("a", "assign y = a & 1'b1;", "constant gate inputs"),
        ("a,b", "wire t; assign t = a & 1'b1; assign y = t | b;", "constant gate inputs"),
        ("a,b,c", "assign y = a & b;", "unused input c"),
        ("a,b,c", "assign y = (a & b) | (a & c) | (b & c);", "at most two inputs"),
    ],
)
def test_unsupported_placement_preserves_layout(placed, inputs, logic, message):
    original = placed.get("/get_layout").get_json()
    code = f"module top({inputs},y); input {inputs}; output y; {logic} endmodule"
    post(placed, "/save_verilog_code", {"code": code})
    for route in ("/apply_orthogonal", "/apply_gold", "/apply_exact", "/apply_plane"):
        assert message in post(placed, route, success=False)["error"]
        assert placed.get("/get_layout").get_json() == original


def test_exports_and_fgl_roundtrip(placed, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    original = placed.get("/get_layout").get_json()
    exports = {}
    for route, filename in EXPORTS.items():
        response = placed.get(route)
        assert response.status_code == 200
        assert filename in response.headers["Content-Disposition"]
        assert response.data
        exports[route] = response.data
        if filename.endswith(".svg"):
            assert response.mimetype == "image/svg+xml"
            assert ElementTree.fromstring(response.data).tag.endswith("svg")
    assert b"QCADCell" in exports["/export_qca_layout?format=qca"]
    assert ElementTree.fromstring(exports["/export_sidb_layout?format=sqd"]).tag == "siqad"
    assert placed.get("/export_qca_layout?format=sqd").status_code == 400
    assert not list(tmp_path.iterdir())
    post(placed, "/reset_layout", {"x": 2, "y": 2})
    imported = placed.post("/import_layout", data={"file": (io.BytesIO(exports["/export_layout"]), "example.fgl")})
    assert imported.get_json()["success"]
    assert placed.get("/get_layout").get_json() == original | {"revision": imported.get_json()["revision"]}


def test_unsupported_fgl_gate_preserves_layout(placed, tmp_path):
    original = placed.get("/get_layout").get_json()
    layout = designer.cartesian_gate_layout((3, 2), "2DDWave")
    a = layout.create_pi("a", (0, 1))
    b = layout.create_pi("b", (1, 0))
    layout.create_po(layout.create_lt(a, b, (1, 1)), "y", (2, 1))
    path = tmp_path / "lt.fgl"
    designer.write_fgl_layout(layout, str(path))

    result = placed.post("/import_layout", data={"file": (io.BytesIO(path.read_bytes()), path.name)})
    assert result.status_code == 422 and "cannot display" in result.get_json()["error"]
    assert placed.get("/get_layout").get_json() == original


def test_fgl_roundtrip_near_request_limit(client, monkeypatch):
    layout = designer.cartesian_gate_layout((20, 1), "2DDWave")
    signal = layout.create_pi("a > <  &\n", (0, 0))
    for x in range(1, 19):
        signal = layout.create_buf(signal, (x, 0))
    layout.create_po(signal, "y", (19, 0))
    with client.session_transaction() as session:
        designer.layouts[session["session_id"]] = layout
    original = client.get("/get_layout").get_json()
    size = len(client.get("/export_layout").data)

    # Raw XML would fit by itself, but a multipart request would exceed this cap.
    monkeypatch.setitem(designer.app.config, "MAX_CONTENT_LENGTH", size)
    compact = client.get("/export_layout")
    assert len(compact.data) < size and "X-Designer-Reimport" not in compact.headers
    imported = client.post("/import_layout", data={"file": (io.BytesIO(compact.data), "layout.fgl")})
    assert imported.get_json()["gates"] == original["gates"]
    assert imported.get_json()["layoutDimensions"] == original["layoutDimensions"]

    monkeypatch.setitem(designer.app.config, "MAX_CONTENT_LENGTH", len(compact.data))
    warned = client.get("/export_layout")
    assert warned.headers["X-Designer-Reimport"] == "too-large"
    assert warned.status_code == 200 and warned.data


@pytest.mark.parametrize("export_format", ["svg", "sqd"])
def test_sidb_circuit_design_exports_snapshot(placed, export_format):
    # Exercise real native AND design without repeatedly searching for routing gates.
    # Orthogonal synthesis is covered by test_design_workflow.
    layout = designer.cartesian_gate_layout((3, 3), "2DDWave")
    first = layout.create_pi("a", (0, 1, 0))
    second = layout.create_pi("b", (1, 0, 0))
    gate = layout.create_and(first, second, (1, 1, 0))
    layout.create_po(gate, "y", (2, 1, 0))
    with placed.session_transaction() as session:
        designer.layouts[session["session_id"]] = layout
    original = placed.get("/get_layout").get_json()
    settings = {"export_format": export_format}
    if export_format == "sqd":
        settings.update(
            design_mode="AUTOMATIC_EXHAUSTIVE_GATE_DESIGNER",
            number_of_canvas_sidbs=2,
            epsilon_r=5.7,
            lambda_tf=5.1,
            mu_minus=-0.31,
            base=2,
        )
    response = placed.post("/design_sidb_layout", json=settings)
    assert response.status_code == 200, response.get_json()
    assert f"layout_sidb_designed.{export_format}" in response.headers["Content-Disposition"]
    root = ElementTree.fromstring(response.data)
    assert root.tag.endswith("svg") if export_format == "svg" else root.tag == "siqad"
    assert placed.get("/get_layout").get_json() == original
    assert placed.get("/get_verilog_code").get_json()["code"] == VERILOG


@pytest.mark.parametrize("invalid_layout,message", [("clocking", "2DDWave"), ("disconnected", "design-rule")])
def test_sidb_design_rejects_layout_before_serialization(placed, tmp_path, monkeypatch, invalid_layout, message):
    if invalid_layout == "clocking":
        layout = designer.cartesian_gate_layout((4, 2), "USE")
        source = layout.create_pi("a", (3, 1, 0))
        wire = layout.create_buf(source, (2, 1, 0))
        inverter = layout.create_not(wire, (1, 1, 0))
        layout.create_po(inverter, "y", (0, 1, 0))
        path = tmp_path / "use.fgl"
        designer.sidb_design.write_fgl_layout(layout, str(path))
        response = placed.post("/import_layout", data={"file": (io.BytesIO(path.read_bytes()), "use.fgl")})
        assert response.get_json()["success"]
        assert post(placed, "/check_design_rules")["errors"] == 0
    else:
        gate = next(gate for gate in placed.get("/get_layout").get_json()["gates"] if gate["type"] == "and")
        post(placed, "/delete_gate", {"x": gate["x"], "y": gate["y"]})
        assert post(placed, "/check_design_rules")["errors"] > 0
    original = placed.get("/get_layout").get_json()

    def unexpected_work(*_args, **_kwargs):
        pytest.fail("Invalid layouts must be rejected before serialization or gate design")

    monkeypatch.setattr(designer.sidb_design, "write_fgl_layout", unexpected_work)
    monkeypatch.setattr(designer.sidb_design.subprocess, "run", unexpected_work)
    response = placed.post("/design_sidb_layout", json={})
    assert response.status_code == 422
    assert message in response.get_json()["error"]
    assert "Content-Disposition" not in response.headers
    assert not designer.sidb_design_lock.locked()
    assert placed.get("/get_layout").get_json() == original
    assert placed.get("/get_verilog_code").get_json()["code"] == VERILOG


@pytest.mark.parametrize("native_operation", ["gate_level_drvs", "write_fgl_layout"])
def test_sidb_snapshot_isolated_from_edits(placed, monkeypatch, tmp_path, native_operation):
    with placed.session_transaction() as session:
        layout = designer.layouts[session["session_id"]]
    original_name = layout.get_input_name(0)
    operation = getattr(designer.sidb_design, native_operation)

    def edit_during_operation(snapshot, *args, **kwargs):
        layout.set_input_name(0, "edited_after_start")
        return operation(snapshot, *args, **kwargs)

    monkeypatch.setattr(designer.sidb_design, native_operation, edit_during_operation)
    monkeypatch.setattr(designer.sidb_design.subprocess, "run", lambda *_args, **_kwargs: None)
    designer.sidb_design.write_layout(layout, str(tmp_path / "layout.svg"), 3, "QUICKCELL", 5.6, 5.0, -0.32, 3)
    snapshot = designer.sidb_design.read_fgl_layout(str(tmp_path / "input.fgl"))
    assert snapshot.get_input_name(0) == original_name
    assert layout.get_input_name(0) == "edited_after_start"


@pytest.mark.parametrize(
    "settings", [{}, {"epsilon_r": 6.2, "lambda_tf": 4.2, "mu_minus": -1e-7, "base": 2, "timeout": 12000}]
)
def test_sidb_physical_settings_reach_native_api(placed, monkeypatch, settings):
    received = {}

    def inspect_parameters(_layout, **params):
        received.update({name: params[name] for name in ("epsilon_r", "lambda_tf", "mu_minus", "base", "timeout")})
        expected_policy = (
            designer.sidb_design.sidb_complex_gate_design_policy.DESIGN_ON_THE_FLY
            if settings
            else designer.sidb_design.sidb_complex_gate_design_policy.USING_PREDEFINED
        )
        assert params["using_predefined_crossing_and_double_wire_if_possible"] == expected_policy
        raise ValueError("Stop after inspecting the native parameters")

    def run_worker(command, **kwargs):
        assert kwargs["timeout"] == settings.get("timeout", 55000) / 1000 + 5
        monkeypatch.setattr(sys, "argv", command[2:])
        assert designer.sidb_design.main() == 2
        raise subprocess.CalledProcessError(2, command)

    monkeypatch.setattr(designer.sidb_design, "on_the_fly_sidb_circuit_design", inspect_parameters)
    monkeypatch.setattr(designer.sidb_design.subprocess, "run", run_worker)
    assert placed.post("/design_sidb_layout", json=settings).status_code == 422
    assert received == (
        settings or {"epsilon_r": 5.6, "lambda_tf": 5.0, "mu_minus": -0.32, "base": 3, "timeout": 55000}
    )


@pytest.mark.parametrize("scope", ["circuit", "gate"])
def test_sidb_native_timeout_returns_gateway_timeout(placed, monkeypatch, scope):
    design_circuit = designer.sidb_design.on_the_fly_sidb_circuit_design

    def expire_immediately(layout, **params):
        params["timeout" if scope == "circuit" else "design_gate_timeout"] = 0
        return design_circuit(layout, **params)

    def run_worker(command, **_kwargs):
        monkeypatch.setattr(sys, "argv", command[2:])
        exit_code = designer.sidb_design.main()
        assert exit_code != 0
        raise subprocess.CalledProcessError(exit_code, command)

    monkeypatch.setattr(designer.sidb_design, "on_the_fly_sidb_circuit_design", expire_immediately)
    monkeypatch.setattr(designer.sidb_design.subprocess, "run", run_worker)
    response = placed.post("/design_sidb_layout", json={})
    assert response.status_code == 504
    assert response.get_json()["success"] is False
    assert not designer.sidb_design_lock.locked()
    assert placed.get("/export_sidb_layout").status_code == 200


def test_sidb_design_missing_layout_and_busy(placed):
    with designer.app.test_client() as other:
        assert other.post("/design_sidb_layout", json={}).status_code == 403
        authorize(other)
        assert other.post("/design_sidb_layout", json={}).status_code == 400
    with designer.sidb_design_lock:
        assert placed.post("/design_sidb_layout", json={}).status_code == 409


@pytest.mark.parametrize(
    "settings",
    [
        [],
        {"number_of_canvas_sidbs": True},
        {"number_of_canvas_sidbs": "1"},
        {"number_of_canvas_sidbs": 0},
        {"number_of_canvas_sidbs": 4},
        {"design_mode": "PRUNING_ONLY"},
        {"design_mode": []},
        {"export_format": "../layout"},
        {"epsilon_r": 0},
        {"lambda_tf": -1},
        {"lambda_tf": None},
        {"epsilon_r": True},
        {"mu_minus": "-0.32"},
        {"mu_minus": []},
        {"mu_minus": float("inf")},
        {"mu_minus": float("nan")},
        {"epsilon_r": 10**400},
        {"base": 4},
        {"base": True},
        {"base": 2.0},
        {"base": "2"},
        {"timeout": 0},
        {"timeout": -1},
        {"timeout": 55001},
        {"timeout": True},
        {"timeout": "1000"},
        {"timeout": 1.5},
        {"timeout": None},
    ],
)
def test_sidb_design_rejects_invalid_settings(placed, settings):
    response = placed.post("/design_sidb_layout", json=settings)
    assert response.status_code == 400
    assert response.get_json()["success"] is False


@pytest.mark.parametrize("exit_code,status", [(2, 422), (3, 422), (4, 504), (1, 500), (None, 504)])
def test_sidb_design_failure_releases_lock_and_preserves_layout(placed, monkeypatch, tmp_path, exit_code, status):
    original = placed.get("/get_layout").get_json()
    monkeypatch.setattr(designer.tempfile, "tempdir", str(tmp_path))

    def fail(command, **kwargs):
        assert kwargs["timeout"] == 60
        assert kwargs["check"]
        if exit_code is None:
            raise subprocess.TimeoutExpired(command, 60)
        raise subprocess.CalledProcessError(exit_code, command, stderr=b"private details")

    monkeypatch.setattr(designer.sidb_design.subprocess, "run", fail)
    response = placed.post("/design_sidb_layout", json={})
    assert response.status_code == status
    assert response.get_json()["success"] is False
    assert b"private details" not in response.data
    assert not designer.sidb_design_lock.locked()
    assert not list(tmp_path.iterdir())
    assert placed.get("/get_layout").get_json() == original
    assert placed.get("/export_sidb_layout").status_code == 200


def test_missing_layout_exports_and_session_isolation(placed):
    other = designer.app.test_client()
    authorize(other)
    for route in EXPORTS:
        response = other.get(route)
        assert response.status_code < 500
        assert response.is_json and response.get_json()["success"] is False
    assert other.get("/get_verilog_code").get_json()["success"] is False
    post(other, "/reset_layout", {"x": 2, "y": 3})
    assert other.get("/get_layout").get_json()["gates"] == []
    assert placed.get("/get_layout").get_json()["gates"]
    assert designer.app.secret_key != "your_secret_key"


@pytest.mark.parametrize(
    "route,extra_file",
    [
        ("/import_layout", False),
        ("/import_verilog_code", False),
        ("/save_verilog_code", False),
        ("/import_verilog_code", True),
    ],
)
def test_oversized_uploads_rejected_before_parsing(placed, monkeypatch, route, extra_file):
    original = placed.get("/get_layout").get_json()
    assert designer.app.config["MAX_CONTENT_LENGTH"] == 5 * 1024 * 1024
    monkeypatch.setitem(designer.app.config, "MAX_CONTENT_LENGTH", 1024)

    def unexpected_parse(*args, **kwargs):
        pytest.fail("Oversized requests must be rejected before file streams or native parsing")

    monkeypatch.setattr(designer.app.request_class, "_get_file_stream", unexpected_parse)
    monkeypatch.setattr(designer, "read_fgl_layout", unexpected_parse)
    monkeypatch.setattr(designer, "read_network", unexpected_parse)
    if route == "/save_verilog_code":
        response = placed.post(route, json={"code": "x" * 2048})
    else:
        filename = "example.fgl" if route == "/import_layout" else "example.v"
        data = {"file": (io.BytesIO(VERILOG.encode() if extra_file else b"x" * 2048), filename)}
        if extra_file:
            data["ignored"] = (io.BytesIO(b"x" * 2048), "unused.bin")
        response = placed.post(route, data=data)
    assert response.status_code == 413
    assert response.is_json
    assert response.get_json()["success"] is False
    assert response.get_json()["error"]
    assert placed.get("/get_layout").get_json() == original
    assert placed.get("/get_verilog_code").get_json()["code"] == VERILOG


def test_import_verilog_and_safe_layout_edits(client):
    imported = client.post("/import_verilog_code", data={"file": (io.BytesIO(VERILOG.encode()), "example.v")})
    assert imported.get_json()["success"] and imported.get_json()["code"] == VERILOG
    post(client, "/create_layout", {"x": 3, "y": 3})
    for x, y in ((0, 0), (2, 2)):
        post(client, "/place_gate", {"x": x, "y": y, "gate_type": "pi", "params": {}})
    original = client.get("/get_layout").get_json()
    post(client, "/create_layout", {"x": 2, "y": 2}, success=False)
    for route in ("/create_layout", "/reset_layout"):
        post(client, route, {"x": 0, "y": 3}, success=False)
    post(
        client,
        "/move_gate",
        {"source_x": 0, "source_y": 0, "source_gate_type": "pi", "target_x": 2, "target_y": 2},
        success=False,
    )
    assert client.get("/get_layout").get_json() == original
    post(
        client,
        "/move_gate",
        {"source_x": 0, "source_y": 0, "source_gate_type": "pi", "target_x": 1, "target_y": 0},
    )
    post(client, "/delete_gate", {"x": 1, "y": 0})
    assert len(client.get("/get_layout").get_json()["gates"]) == 1


@pytest.mark.parametrize("scheme", ["USE", "ESR", "RES", "2DDWave3"])
def test_canvas_clocks_follow_native_layout_after_resize(client, scheme):
    layout = designer.cartesian_gate_layout((2, 2), scheme)
    with client.session_transaction() as session:
        designer.layouts[session["session_id"]] = layout
    for width, height in ((2, 2), (9, 7)):
        resized = post(client, "/create_layout", {"x": width, "y": height})
        grid = client.get("/get_layout").get_json()["clocking"]
        assert grid == resized["clocking"]
        assert grid["count"] == layout.num_clocks()
        for y in range(height):
            row = grid["rows"][y % len(grid["rows"])]
            for x in range(width):
                assert row[x % len(row)] == layout.get_clock_number((x, y)) + 1


def test_refinement_rejects_other_clocking_without_replacing_canvas(client):
    layout = designer.cartesian_gate_layout((3, 3), "USE")
    layout.create_po(layout.create_pi("a", (0, 0)), "y", (1, 0))
    with client.session_transaction() as session:
        designer.layouts[session["session_id"]] = layout
    original = client.get("/get_layout").get_json()
    for route in ("/apply_optimization", "/apply_wiring_reduction"):
        assert "2DDWave" in post(client, route, {"timeout": 1000}, success=False)["error"]
        assert client.get("/get_layout").get_json() == original


def test_custom_clocking_with_2ddwave_name_cannot_use_2ddwave_tools(client, tmp_path):
    layout = designer.cartesian_gate_layout((3, 1), "2DDWave")
    layout.assign_clock_number((0, 0), 2)
    layout.assign_clock_number((2, 0), 0)
    wire = layout.create_buf(layout.create_pi("a", (2, 0)), (1, 0))
    layout.create_po(wire, "y", (0, 0))
    path = tmp_path / "custom.fgl"
    designer.write_fgl_layout(layout, str(path))
    with path.open("rb") as fgl:
        imported = client.post("/import_layout", data={"file": (fgl, path.name)}).get_json()
    assert imported["clocking"]["name"] == "2DDWAVE (custom)"
    assert imported["clocking"]["rows"] == [[3, 2, 1]]
    assert post(client, "/check_design_rules")["errors"] == 0
    assert client.get("/layout_report").get_json()["clocking"] == imported["clocking"]["name"]
    assert client.get("/export_qca_layout?preview=1").status_code == 200
    assert client.get("/export_sidb_layout?preview=1").status_code == 422
    assert client.post("/design_sidb_layout", json={}).status_code == 422
    for route in ("/apply_optimization", "/apply_wiring_reduction"):
        assert "2DDWave" in post(client, route, {"timeout": 1000}, success=False)["error"]


def test_resize_preserves_metadata_on_unoccupied_tiles(client):
    layout = designer.cartesian_gate_layout((5, 5, 2), "2DDWave")
    layout.assign_clock_number((3, 0), 2)
    layout.assign_synchronization_element((0, 3, 1), 2)
    layout.obstruct_coordinate((2, 2))
    with client.session_transaction() as session:
        designer.layouts[session["session_id"]] = layout
    resized = post(client, "/create_layout", {"x": 4, "y": 4})
    for width, height in ((3, 4), (4, 3)):
        post(client, "/create_layout", {"x": width, "y": height}, success=False)
    assert client.get("/get_layout").get_json()["revision"] == resized["revision"]
    assert client.get("/export_layout").status_code == 200


def test_sparse_custom_clock_resize_cannot_allocate_an_unbounded_map(client):
    layout = designer.cartesian_gate_layout((2, 2), "OPEN")
    layout.assign_clock_number((0, 1), 2)
    with client.session_transaction() as session:
        designer.layouts[session["session_id"]] = layout
    assert client.post("/create_layout", json={"x": 1001, "y": 1000}).status_code == 422
    assert client.get("/get_layout").get_json()["clocking"]["rows"][1][0] == 3


@pytest.mark.parametrize("reverse", [False, True])
def test_cfe_crossing_keeps_both_turns_after_reconnecting(client, tmp_path, reverse):
    layout = designer.cartesian_gate_layout((3, 3, 2), "CFE")
    for layer in (0, 1):
        wire = layout.create_buf(layout.create_pi(f"in{layer}", (1, 2 * layer)), (1, 1, layer))
        layout.create_po(wire, f"out{layer}", (2 * (1 - layer if reverse else layer), 1))
    path = tmp_path / "cfe.fgl"
    designer.write_fgl_layout(layout, str(path))
    with path.open("rb") as file:
        imported = client.post("/import_layout", data={"file": (file, path.name)}).get_json()

    def routes(result):
        return next(g["routes"] for g in result["gates"] if g["type"] == "bufk")

    dx = 1 if reverse else -1
    assert routes(imported) == [[[0, -1], [dx, 0]], [[0, 1], [-dx, 0]]]
    # Remove and restore both outputs in reverse order. No remaining sink can tell
    # the editor which layer should turn east when the first output is reattached.
    for x in (0, 2):
        post(client, "/move_gate", dict(source_x=x, source_y=1, source_gate_type="po", target_x=0, target_y=x))
    # The east port can temporarily lie outside the canvas while disconnected.
    post(client, "/create_layout", {"x": 2, "y": 3})
    assert routes(client.get("/get_layout").get_json()) == routes(imported)
    post(client, "/create_layout", {"x": 3, "y": 3})
    for x in (2, 0):
        post(client, "/move_gate", dict(source_x=0, source_y=x, source_gate_type="po", target_x=x, target_y=1))
        post(
            client,
            "/connect_gates",
            dict(
                source_x=1,
                source_y=1,
                source_gate_type="bufk",
                target_x=x,
                target_y=1,
                target_gate_type="po",
                find_path=False,
            ),
        )
    assert post(client, "/check_design_rules")["errors"] == 0
    restored = client.post("/import_layout", data={"file": (io.BytesIO(client.get("/export_layout").data), path.name)})
    assert restored.get_json()["gates"] == imported["gates"]


@pytest.mark.parametrize("gate_type", ["bufc", "bufk"])
def test_use_crossing_routes_west_after_import(client, gate_type):
    layout = designer.cartesian_gate_layout((3, 3, 2), "USE")
    layout.create_pi("east", (2, 1))
    layout.create_pi("north", (1, 0))
    with client.session_transaction() as session:
        designer.layouts[session["session_id"]] = layout
    params = {
        "first": {"position": {"x": 2, "y": 1}, "gate_type": "pi"},
        "second": {"position": {"x": 1, "y": 0}, "gate_type": "pi"},
    }
    post(client, "/place_gate", {"x": 1, "y": 1, "gate_type": gate_type, "params": params})
    fgl = client.get("/export_layout").data
    imported = client.post("/import_layout", data={"file": (io.BytesIO(fgl), "use.fgl")}).get_json()
    assert imported["clocking"]["name"] == "USE"
    assert next(g["type"] for g in imported["gates"] if g["x"] == g["y"] == 1) == gate_type
    source = {"first": {"position": {"x": 1, "y": 1}, "gate_type": gate_type}}
    for x, y in ((0, 1), (1, 2)):
        post(client, "/place_gate", {"x": x, "y": y, "gate_type": "po", "params": source})
    restored = designer.layouts[session["session_id"]]
    wire = restored.inputs(restored.find_object((0, 1)))[0]
    assert restored.get_name(restored.inputs(wire)[0]) == ("east" if gate_type == "bufc" else "north")
    assert post(client, "/check_design_rules")["errors"] == 0

    # A moved crossing has no connections left to infer its routing from on reload.
    post(
        client,
        "/move_gate",
        {"source_x": 1, "source_y": 1, "source_gate_type": gate_type, "target_x": 2, "target_y": 2},
    )
    gates = client.get("/get_layout").get_json()["gates"]
    assert next(g["type"] for g in gates if g["x"] == g["y"] == 2) == gate_type


@pytest.mark.parametrize("gate_type", ["bufc", "bufk"])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("consumer", ["po", "and"])
def test_partial_crossing_roundtrip_preserves_routing(client, gate_type, reverse, consumer):
    post(client, "/create_layout", {"x": 4, "y": 4})
    inputs = [(0, 1), (1, 0)]
    for x, y in inputs:
        post(client, "/place_gate", {"x": x, "y": y, "gate_type": "pi", "params": {}})
    if reverse:
        inputs.reverse()
    post(
        client,
        "/place_gate",
        {
            "x": 1,
            "y": 1,
            "gate_type": gate_type,
            "params": {
                key: {"position": {"x": x, "y": y}, "gate_type": "pi"}
                for key, (x, y) in zip(("first", "second"), inputs, strict=True)
            },
        },
    )

    def crossing_type():
        gates = client.get("/get_layout").get_json()["gates"]
        return next(gate["type"] for gate in gates if (gate["x"], gate["y"]) == (1, 1))

    def import_fgl(content):
        post(client, "/reset_layout", {"x": 1, "y": 1})
        response = client.post("/import_layout", data={"file": (io.BytesIO(content), "crossing.fgl")})
        assert response.get_json()["success"], response.get_json()
        assert crossing_type() == gate_type

    assert crossing_type() == gate_type
    assert client.get("/").status_code == 200  # Reload before either output exists.
    assert crossing_type() == gate_type

    # FGL v2 preserves placed wires even before their outputs are connected.
    import_fgl(client.get("/export_layout").data)
    for index, (x, y) in enumerate(((2, 1), (1, 2))):
        params = {"first": {"position": {"x": 1, "y": 1}, "gate_type": crossing_type()}}
        if consumer == "and":
            aux_x, aux_y = (2, 0) if index == 0 else (0, 2)
            post(client, "/place_gate", {"x": aux_x, "y": aux_y, "gate_type": "pi", "params": {}})
            params["second"] = {"position": {"x": aux_x, "y": aux_y}, "gate_type": "pi"}
            if index == 1:  # Crossing consumers must work in either input slot.
                params["first"], params["second"] = params["second"], params["first"]
        post(client, "/place_gate", {"x": x, "y": y, "gate_type": consumer, "params": params})
        assert crossing_type() == gate_type  # Also check the one-output state.
        if consumer == "and":
            post(
                client,
                "/place_gate",
                {
                    "x": 3 if index == 0 else 1,
                    "y": 1 if index == 0 else 3,
                    "gate_type": "po",
                    "params": {"first": {"position": {"x": x, "y": y}, "gate_type": "and"}},
                },
            )

    completed = client.get("/export_layout").data
    for swapped_layers in (False, True):
        content = ElementTree.fromstring(completed)
        if swapped_layers:  # Complete external FGL crossings can use the opposite layer convention.
            for element in content.findall(".//loc"):
                if (element.findtext("x"), element.findtext("y")) == ("1", "1"):
                    element.find("z").text = str(1 - int(element.findtext("z")))
        import_fgl(ElementTree.tostring(content))
        with client.session_transaction() as session:
            layout = designer.layouts[session["session_id"]]
        expected = [(0, 1), (1, 0)] if gate_type == "bufc" else [(1, 0), (0, 1)]
        for target, origin in zip(((2, 1), (1, 2)), expected, strict=True):
            wire = next(node for node in layout.inputs(layout.find_object(target)) if layout.is_wire(node))
            source = layout.get_tile(layout.inputs(wire)[0])
            assert (source.x, source.y) == origin


def test_reroute_preserves_other_input(client):
    layout = designer.cartesian_gate_layout((3, 2), "2DDWave")
    west = layout.create_pi("a", (0, 1))
    north = layout.create_pi("b", (2, 0))
    wire = layout.create_buf(west, (1, 1))
    gate = layout.create_and(wire, north, (2, 1))
    with client.session_transaction() as session:
        designer.layouts[session["session_id"]] = layout
    post(client, "/delete_gate", {"x": 1, "y": 1})
    assert layout.inputs(gate) == [None, north]
    result = post(
        client,
        "/connect_gates",
        {
            "source_x": 0,
            "source_y": 1,
            "source_gate_type": "pi",
            "target_x": 2,
            "target_y": 1,
            "target_gate_type": "and",
            "find_path": True,
        },
    )
    assert result["path"] == [[0, 1], [1, 1], [2, 1]]
    assert layout.inputs(gate) == [layout.find_object((1, 1)), north]


def test_move_crossing_preserves_native_layer_order(client):
    layout = designer.cartesian_gate_layout((4, 4, 2), "2DDWave", "Layout")
    for z in (0, 1):
        layout.create_buf(layout.create_pi("", (z, 0)), (1, 1, z))
    nodes = [layout.find_object((1, 1, z)) for z in (0, 1)]
    with client.session_transaction() as session:
        designer.layouts[session["session_id"]] = layout
    post(
        client,
        "/move_gate",
        {
            "source_x": 1,
            "source_y": 1,
            "source_gate_type": "bufc",
            "target_x": 0,
            "target_y": 0,
        },
        success=False,
    )
    assert [layout.find_object((1, 1, z)) for z in (0, 1)] == nodes
    post(client, "/move_gate", {"source_x": 1, "source_y": 1, "source_gate_type": "bufc", "target_x": 2, "target_y": 2})
    assert [layout.find_object((2, 2, z)) for z in (0, 1)] == nodes
    assert all(layout.inputs(node) == [None] for node in nodes)
    assert client.get("/get_layout").get_json()["success"]


def test_legacy_upper_only_wire_move_connect_and_delete(client):
    # Legacy FGL allows a wire on an otherwise empty crossing tile. FGL v2 rejects it.
    content = b"""<fgl>
    <layout><name>Layout</name><topology>cartesian</topology>
      <size><x>3</x><y>2</y><z>1</z></size><clocking><name>2DDWAVE</name></clocking></layout>
    <gates>
      <gate><id>0</id><type>PI</type><name>a</name><loc><x>0</x><y>0</y><z>0</z></loc></gate>
      <gate><id>1</id><type>PI</type><name>b</name><loc><x>0</x><y>1</y><z>0</z></loc></gate>
      <gate><id>2</id><type>BUF</type><loc><x>1</x><y>1</y><z>1</z></loc>
        <incoming><signal><x>0</x><y>1</y><z>0</z></signal></incoming></gate>
      <gate><id>3</id><type>PO</type><name>y</name><loc><x>2</x><y>1</y><z>0</z></loc>
        <incoming><signal><x>1</x><y>1</y><z>1</z></signal></incoming></gate>
    </gates></fgl>"""
    response = client.post("/import_layout", data={"file": (io.BytesIO(content), "upper.fgl")})
    assert response.get_json()["success"]
    original = client.get("/get_layout").get_json()
    assert original["layoutDimensions"] == {"x": 4, "y": 3}
    upper = next(gate for gate in original["gates"] if (gate["x"], gate["y"]) == (1, 1))
    assert upper["type"] == "buf" and upper["connections"] == [{"sourceX": 0, "sourceY": 1}]
    rejected = client.get("/export_layout")
    assert rejected.status_code == 422 and rejected.get_json()["can_lower_wires"]
    saved = client.get("/export_layout?lower_wires=1")
    assert saved.status_code == 200
    root = ElementTree.fromstring(saved.data)
    assert root.get("version") == "2"
    assert root.findtext("./gates/gate[type='BUF']/loc/z") == "0"
    with client.session_transaction() as session:
        layout = designer.layouts[session["session_id"]]
    wire_node = layout.find_object((1, 1, 1))
    assert wire_node is not None
    post(client, "/place_gate", {"x": 1, "y": 1, "gate_type": "pi", "params": {}}, success=False)
    assert client.get("/get_layout").get_json() == original
    post(
        client,
        "/move_gate",
        {
            "source_x": 1,
            "source_y": 1,
            "source_gate_type": "buf",
            "target_x": 1,
            "target_y": 0,
        },
    )
    assert layout.find_object((1, 0, 1)) == wire_node and layout.is_empty_tile((1, 0, 0))
    assert layout.inputs(layout.find_object((2, 1))) == [None]
    post(
        client,
        "/connect_gates",
        {
            "source_x": 0,
            "source_y": 0,
            "source_gate_type": "pi",
            "target_x": 1,
            "target_y": 0,
            "target_gate_type": "buf",
            "find_path": False,
        },
    )
    assert layout.inputs(wire_node) == [layout.find_object((0, 0))]
    post(
        client,
        "/move_gate",
        {
            "source_x": 2,
            "source_y": 1,
            "source_gate_type": "po",
            "target_x": 2,
            "target_y": 0,
        },
    )
    post(
        client,
        "/connect_gates",
        {
            "source_x": 1,
            "source_y": 0,
            "source_gate_type": "buf",
            "target_x": 2,
            "target_y": 0,
            "target_gate_type": "po",
            "find_path": False,
        },
    )
    assert layout.inputs(layout.find_object((2, 0))) == [wire_node]
    post(client, "/delete_gate", {"x": 1, "y": 0})
    assert layout.is_empty_tile((1, 0, 1)) and layout.inputs(layout.find_object((2, 0))) == [None]
    assert layout.is_pi(layout.find_object((0, 0))) and layout.is_pi(layout.find_object((0, 1)))
    assert len(client.get("/get_layout").get_json()["gates"]) == 3


@pytest.mark.parametrize("consumer,upper_key", [("buf", "first"), ("and", "first"), ("and", "second")])
def test_upper_only_wire_feeds_new_consumers(client, consumer, upper_key):
    layout = designer.cartesian_gate_layout((3, 3, 2), "2DDWave", "Layout")
    layout.create_buf(layout.create_pi("a", (0, 1)), (1, 1, 1))
    layout.create_pi("b", (2, 0))
    with client.session_transaction() as session:
        designer.layouts[session["session_id"]] = layout
    params = {upper_key: {"position": {"x": 1, "y": 1}, "gate_type": "buf"}}
    if consumer == "and":
        params["second" if upper_key == "first" else "first"] = {
            "position": {"x": 2, "y": 0},
            "gate_type": "pi",
        }
    post(client, "/place_gate", {"x": 2, "y": 1, "gate_type": consumer, "params": params})
    assert layout.find_object((1, 1, 1)) in layout.inputs(layout.find_object((2, 1)))
    original = client.get("/get_layout").get_json()
    post(
        client,
        "/place_gate",
        {
            "x": 1,
            "y": 2,
            "gate_type": "buf",
            "params": {"first": {"position": {"x": 1, "y": 1}, "gate_type": "buf"}},
        },
        success=False,
    )  # Upper routing-layer wires still cannot become fanouts.
    assert client.get("/get_layout").get_json() == original


@pytest.mark.parametrize("multithreading", [False, True])
def test_gold_forwards_search_options(placed, monkeypatch, multithreading):
    run_gold = designer.graph_oriented_layout_design
    options = {
        "seed": 0 if multithreading else 4294967295,
        "straight_inverters": True,
        "tiles_to_skip_between_pis": 1,
        "randomize_tiles_to_skip_between_pis": True,
    }

    def capture(network, **params):
        assert params["enable_multithreading"] is multithreading
        assert options.items() <= params.items()
        return run_gold(network, **params)

    monkeypatch.setattr(designer, "graph_oriented_layout_design", capture)
    result = post(
        placed,
        "/apply_gold",
        {
            "return_first": True,
            "mode": "HIGH_EFFICIENCY",
            "timeout": 1000,
            "num_vertex_expansions": 1,
            "planar": True,
            "cost": "AREA",
            "enable_multithreading": multithreading,
            **options,
        },
    )
    assert result["gates"]


def test_gold_rejects_invalid_search_options(placed):
    original = placed.get("/get_layout").get_json()
    params = {"mode": "HIGH_EFFORT", "cost": "AREA", "timeout": 1000, "num_vertex_expansions": 4}
    for invalid in (
        {"seed": True},
        {"seed": -1},
        {"seed": 2**32},
        {"straight_inverters": "false"},
        {"tiles_to_skip_between_pis": 1.5},
        {"tiles_to_skip_between_pis": 10000},
        {"randomize_tiles_to_skip_between_pis": True},
    ):
        response = placed.post("/apply_gold", json=params | invalid)
        assert response.status_code == 400
        assert placed.get("/get_layout").get_json() == original


def test_zero_relocations_is_forwarded(placed, monkeypatch):
    def capture(layout, **params):
        assert params["max_gate_relocations"] == 0

    monkeypatch.setattr(designer, "post_layout_optimization", capture)
    post(placed, "/apply_optimization", {"timeout": 1000, "max_gate_relocations": 0})


def test_exact_defaults_and_unavailable_solver(placed, monkeypatch):
    if designer.exact is not None:
        assert post(placed, "/apply_exact", {"timeout": 5000})["gates"]
        assert post(placed, "/check_equivalence")["equivalence"] in {"STRONG", "WEAK"}
        limits = {"fixed_size": True, "timeout": 5000}
        assert placed.post("/apply_exact", json=limits).status_code == 400
        for area in (6, 12):
            result = post(placed, "/apply_exact", dict(limits, upper_bound_area=area, upper_bound_x=2, upper_bound_y=4))
            assert result["layoutDimensions"] == {"x": 2, "y": min(area, 8) // 2}
        response = placed.post("/apply_exact", json=[1])
        assert response.status_code == 400
        assert "JSON object" in response.get_json()["error"]
    monkeypatch.setattr(designer, "exact", None)
    assert "Z3" in post(placed, "/apply_exact", success=False)["error"]


@pytest.mark.parametrize(
    "field,maximum",
    [
        ("upper_bound_x", 65535),
        ("upper_bound_y", 65535),
        ("upper_bound_area", 65535),
        ("num_threads", (1 << (8 * struct.calcsize("P"))) - 1),
        ("timeout", 4294967295),
    ],
)
def test_exact_requires_positive_native_range_integers(placed, monkeypatch, field, maximum):
    original = placed.get("/get_layout").get_json()

    def capture(network, **params):
        assert params[field] == maximum
        return designer.orthogonal(network)

    monkeypatch.setattr(designer, "exact", capture)
    for invalid in (0, -1, True, False, 1.5, 1.0, "1", None, maximum + 1):
        response = placed.post("/apply_exact", json={field: invalid})
        assert response.status_code == 400, (field, invalid, response.get_json())
        assert response.get_json()["success"] is False
        assert field in response.get_json()["error"]
        assert placed.get("/get_layout").get_json() == original
    assert post(placed, "/apply_exact", {field: maximum})["gates"]


def test_cli(monkeypatch, capsys):
    with pytest.raises(SystemExit) as exc:
        designer.main(["--version"])
    assert exc.value.code == 0
    assert version("mnt.designer") in capsys.readouterr().out
    calls = []
    monkeypatch.setattr(designer, "start_server", lambda **kwargs: calls.append(kwargs))
    designer.main(["--host", "127.0.0.1", "--port", "5053", "--no-browser"])
    assert calls == [{"host": "127.0.0.1", "port": 5053, "open_browser": False}]


@pytest.mark.parametrize("host,url_host", [("127.0.0.1", "127.0.0.1"), ("localhost", "localhost"), ("::1", "[::1]")])
def test_cli_browser_url_preserves_bind_host(monkeypatch, capsys, host, url_host):
    opened = []
    calls = []
    monkeypatch.setattr(designer.webbrowser, "open", opened.append)
    monkeypatch.setattr(designer.app, "run", lambda **kwargs: calls.append(kwargs))
    designer.main(["--host", host, "--port", "5053"])
    assert opened == [f"http://{url_host}:5053"]
    assert opened[0] in capsys.readouterr().out
    assert calls == [{"debug": False, "host": host, "port": 5053}]
