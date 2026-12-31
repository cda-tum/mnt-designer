"""Changing clocks, placing gates and converting between grids."""

import io

import pytest
from test_designer import client as client
from test_designer import place, post, set_layout
from test_designer import placed as placed

from mnt.designer import app as designer


@pytest.mark.parametrize(("kind", "left_driver"), [("bufc", 1), ("bufk", 0)])
def test_hex_crossing_roundtrip(client, kind, left_driver):
    post(client, "/create_layout", {"x": 2, "y": 3, "grid": "hexagonal", "scheme": "ROW"})
    for x in (0, 1):
        place(client, "pi", x, 0)
    placed = place(client, kind, 1, 1, ("pi", 0, 0), ("pi", 1, 0))
    assert placed["routes"] == [[[left_driver - 1, -1], [-1, 1]], [[-left_driver, -1], [0, 1]]]

    # Reopen an input-only crossing, then attach both outputs in reverse order.
    saved = client.get("/export_layout").data
    restored = client.post("/import_layout", data={"file": (io.BytesIO(saved), "hex.fgl")}).get_json()
    assert next(g["routes"] for g in restored["gates"] if g["type"] == kind) == placed["routes"]
    for x in (1, 0):
        place(client, "po", x, 2, (kind, 1, 1))
    assert post(client, "/check_design_rules")["errors"] == 0
    with client.session_transaction() as session:
        layout = designer.layouts[session["session_id"]]
    wire = layout.inputs(layout.find_object((0, 2)))[0]
    assert layout.inputs(wire) == [layout.find_object((left_driver, 0))]


def test_hexagonalization_preserves_layout_with_hold_on_empty_tile(client):
    layout = designer.cartesian_gate_layout((2, 2, 2), "2DDWave")
    layout.create_po(layout.create_pi("a", (0, 0)), "y", (1, 0))
    layout.assign_synchronization_element((0, 1, 1), 2)
    session_id = set_layout(client, layout)

    result = post(client, "/apply_hexagonalization", success=False)
    assert "synchronization" in result["error"]
    assert client.get("/export_sidb_layout?format=sqd").status_code == 422
    assert client.post("/design_sidb_layout", json={}).status_code == 422
    assert designer.layouts[session_id].get_synchronization_element((0, 1, 1)) == 2


def test_reclock_preserves_circuit_and_rejects_destructive_grid_change(placed):
    before = placed.get("/get_layout").get_json()
    size = before["layoutDimensions"]
    changed = post(placed, "/create_layout", dict(size, scheme="USE"))
    assert changed["clocking"]["scheme"] == "USE"
    assert changed["gates"] == before["gates"]
    assert changed["revision"] != before["revision"]
    post(placed, "/create_layout", dict(size, grid="hexagonal"), success=False)
    post(placed, "/apply_hexagonalization", success=False)
    assert placed.get("/get_layout").get_json() == changed
    post(placed, "/create_layout", dict(size, scheme="2DDWAVE"))
    assert post(placed, "/check_design_rules")["errors"] == 0


@pytest.mark.parametrize("method", ["convert", "exact"])
def test_hexagonal_layout_roundtrip(placed, method):
    if method == "exact":
        if designer.exact is None:
            pytest.skip("Exact requires Z3")
        result = post(placed, "/apply_exact", dict(grid="hexagonal", scheme="ROW", timeout=5000))
    else:
        result = post(placed, "/apply_hexagonalization")
    assert result["clocking"]["hexagonal"] and result["clocking"]["scheme"] == "ROW"
    saved = placed.get("/export_layout").data
    post(placed, "/reset_layout", dict(x=1, y=1))
    restored = placed.post("/import_layout", data={"file": (io.BytesIO(saved), "converted.fgl")}).get_json()
    assert restored["clocking"] == result["clocking"]
    assert post(placed, "/check_design_rules")["errors"] == 0
    assert post(placed, "/check_equivalence")["equivalence"] in {"STRONG", "WEAK"}
    assert placed.get("/export_qca_layout").status_code == 422
    assert placed.get("/export_sidb_layout?preview=1").mimetype == "image/svg+xml"
