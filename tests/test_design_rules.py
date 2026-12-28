from mnt.pyfiction.layouts import cartesian_gate_layout

from mnt.designer.design_rules import check_design_rules


def test_bad_connection_marks_both_ends_without_double_counting(capsys):
    layout = cartesian_gate_layout((5, 4), "2DDWave")
    source = layout.create_pi("a", (1, 1))
    layout.create_po(source, "y", (3, 1))

    warnings, errors, report, violations = check_design_rules(layout)

    assert (warnings, errors) == (2, 2)
    assert capsys.readouterr().out == ""
    assert "Topology" in report and "Clocking" in report and "I/O ports" in report
    assert len(violations) == 4
    for x in (1, 3):
        error, warning = sorted((v for v in violations if v["x"] == x), key=lambda v: v["severity"])
        assert error["severity"] == "error" and "adjacent" in error["message"] and "clock" in error["message"]
        assert warning["severity"] == "warning" and "border" in warning["message"]


def test_crossing_keeps_its_layer_and_missing_output_has_no_tile():
    layout = cartesian_gate_layout((4, 4, 2), "2DDWave")
    source = layout.create_pi("a", (0, 0))
    layout.create_buf(source, (1, 0, 1))

    warnings, errors, report, violations = check_design_rules(layout)

    assert (warnings, errors) == (0, 3)
    assert "Missing primary output" in report
    (tile,) = violations
    assert (tile["x"], tile["y"], tile["z"]) == (1, 0, 1)
    assert "connection" in tile["message"] and "cross" in tile["message"]
