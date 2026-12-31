"""End-to-end checks for planar layouts, routing, and live progress."""

import io
from concurrent.futures import ThreadPoolExecutor
from threading import Event

from test_designer import VERILOG, authorize, post
from test_designer import client as client

from mnt.designer import app as designer

HALF_ADDER = """module top(a, b, y, z);
input a, b;
output y, z;
assign y = a & b;
assign z = a ^ b;
endmodule
"""


def test_plane_duplicate_inputs_survive_fgl_roundtrip(client):
    post(client, "/save_verilog_code", {"code": HALF_ADDER})
    result = post(client, "/apply_plane")
    assert result["duplicateInputs"] == 1
    assert not any(gate["type"] in {"bufc", "bufk"} for gate in result["gates"])
    assert post(client, "/check_equivalence")["equivalence"] in {"STRONG", "WEAK"}

    exported = client.get("/export_layout")
    assert exported.status_code == 200
    post(client, "/reset_layout", {"x": 1, "y": 1})
    imported = client.post("/import_layout", data={"file": (io.BytesIO(exported.data), "plane.fgl")})
    assert imported.get_json()["success"]
    assert client.get("/get_layout").get_json()["gates"] == result["gates"]
    verification = post(client, "/check_equivalence")
    assert verification["equivalence"] in {"STRONG", "WEAK"}
    assert verification["tiedInputs"]


def test_inspector_uses_one_layout_for_timing_preview_and_download(client):
    post(client, "/save_verilog_code", {"code": HALF_ADDER})
    result = post(client, "/apply_orthogonal")
    headers = {"X-Layout-Revision": result["revision"]}
    assert client.get("/get_layout").get_json()["revision"] == result["revision"]
    report = client.get("/layout_report", headers=headers).get_json()
    assert report["clocking"] == "2DDWAVE"
    assert report["gates"] == {"AND": 1, "XOR": 1}
    assert (report["criticalPath"], report["cyclesPerResult"]) == (10, 1)
    assert report["revision"] == result["revision"]
    preview = client.get("/export_sidb_layout?preview=1", headers=headers)
    assert preview.mimetype == "image/svg+xml"
    assert int(preview.headers["X-Cell-Count"]) > 0

    gate = next(g for g in result["gates"] if g["type"] == "and")
    post(client, "/delete_gate", {"x": gate["x"], "y": gate["y"]})
    for route in ("/layout_report", "/export_sidb_layout?format=sqd", "/export_layout"):
        assert client.get(route, headers=headers).status_code == 409
    assert client.post("/reset_layout", headers=headers, json={"x": 1, "y": 1}).status_code == 409
    unfinished = client.get("/layout_report").get_json()
    assert unfinished["errors"] and unfinished["criticalPath"] is None
    for route in ("/export_sidb_layout?preview=1", "/export_sidb_layout?format=sqd", "/export_qca_layout?format=qca"):
        assert client.get(route).status_code == 422


def test_rejected_and_unchanged_edits_preserve_the_inspected_layout(client, monkeypatch):
    post(client, "/save_verilog_code", {"code": VERILOG})
    result = post(client, "/apply_orthogonal")
    headers = {"X-Layout-Revision": result["revision"]}
    assert client.post("/create_layout", json={"x": 0, "y": 0}).status_code == 400
    monkeypatch.setattr(designer, "wiring_reduction", lambda *_args, **_kwargs: None)
    assert post(client, "/apply_wiring_reduction")["changed"] is False
    assert client.get("/export_qca_layout?format=qca", headers=headers).status_code == 200


def test_wiring_reduction_shortens_wires_and_rejects_broken_layout(client):
    post(client, "/save_verilog_code", {"code": HALF_ADDER})
    post(client, "/apply_orthogonal")
    result = post(client, "/apply_wiring_reduction")
    assert result["wiresAfter"] < result["wiresBefore"]
    assert post(client, "/check_equivalence")["equivalence"] in {"STRONG", "WEAK"}
    assert post(client, "/check_design_rules")["violations"] == []

    gate = next(g for g in result["gates"] if g["type"] == "and")
    post(client, "/delete_gate", {"x": gate["x"], "y": gate["y"]})
    broken = client.get("/get_layout").get_json()
    report = post(client, "/check_design_rules")
    assert report["errors"] > 0
    assert any(v["severity"] == "error" and "connection" in v["message"] for v in report["violations"])
    assert "design rule" in post(client, "/apply_wiring_reduction", success=False)["error"]
    assert client.get("/get_layout").get_json() == broken


def test_progress_is_visible_only_to_its_session_while_running(client, monkeypatch):
    post(client, "/save_verilog_code", {"code": VERILOG})
    started, resume = Event(), Event()
    orthogonal = designer.orthogonal

    def blocked(network, *, on_progress):
        on_progress("routing", 2, 5)
        started.set()
        assert resume.wait(5)
        return orthogonal(network)

    monkeypatch.setattr(designer, "orthogonal", blocked)
    worker = designer.app.test_client()
    worker.set_cookie("session", client.get_cookie("session").value)
    other = designer.app.test_client()
    authorize(other)
    run_id = "0123456789abcdef" * 2
    path = f"/progress/{run_id}"
    headers = {"X-CSRF-Token": client.environ_base["HTTP_X_CSRF_TOKEN"], "X-Progress-ID": run_id}
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(worker.post, "/apply_orthogonal", json={}, headers=headers)
        try:
            assert started.wait(5)
            assert client.get(path).get_json() == {"task": "routing", "completed": 2, "total": 5}
            assert other.get(path).get_json() == {}
            assert client.post("/reset_layout", json={"x": 4, "y": 5}).status_code == 409
        finally:
            resume.set()
        assert future.result().get_json()["success"]
    assert client.get(path).get_json() == {}


def test_new_source_discards_stale_placement(client, monkeypatch):
    post(client, "/save_verilog_code", {"code": VERILOG})
    post(client, "/create_layout", {"x": 6, "y": 5})
    original = client.get("/get_layout").get_json()
    other = designer.app.test_client()
    other.set_cookie("session", client.get_cookie("session").value)
    other.environ_base["HTTP_X_CSRF_TOKEN"] = client.environ_base["HTTP_X_CSRF_TOKEN"]
    orthogonal = designer.orthogonal

    def change_source(network, **kwargs):
        post(other, "/save_verilog_code", {"code": VERILOG.replace("&", "|")})
        return orthogonal(network, **kwargs)

    monkeypatch.setattr(designer, "orthogonal", change_source)
    response = client.post("/apply_orthogonal", json={})
    assert response.status_code == 409
    assert "Verilog changed" in response.get_json()["error"]
    assert client.get("/get_layout").get_json() == original


def test_stale_tab_cannot_place_verify_or_overwrite_new_verilog(client):
    first = post(client, "/save_verilog_code", {"code": VERILOG})
    post(client, "/apply_orthogonal")
    original = client.get("/get_layout").get_json()
    stale = {"X-Source-Revision": first["sourceRevision"]}
    new_code = VERILOG.replace("&", "|")
    imported = client.post("/import_verilog_code", data={"file": (io.BytesIO(new_code.encode()), "or.v")}).get_json()
    assert imported["sourceRevision"] != first["sourceRevision"]
    for route in ("apply_orthogonal", "apply_gold", "apply_exact", "apply_plane", "check_equivalence", "reset_editor"):
        assert client.post(f"/{route}", headers=stale, json={}).status_code == 409
    assert client.post("/save_verilog_code", headers=stale, json={"code": VERILOG}).status_code == 409
    assert client.get("/get_layout").get_json() == original
    assert client.get("/get_verilog_code").get_json() == imported
    current = {"X-Source-Revision": imported["sourceRevision"]}
    assert client.post("/check_equivalence", headers=current).get_json()["equivalence"] == "NO"
    assert client.post("/apply_plane", headers=current).get_json()["success"]
    assert client.post("/check_equivalence", headers=current).get_json()["equivalence"] == "STRONG"
    assert client.post("/reset_editor", headers=current).get_json()["sourceRevision"] != imported["sourceRevision"]
    assert client.post("/apply_plane", headers=current).status_code == 409
