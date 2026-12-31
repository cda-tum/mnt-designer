"""Progress from a real, isolated SiDB gate search."""

from mnt.pyfiction.layouts import cartesian_gate_layout
from mnt.pyfiction.sidb.io import read_sqd_layout

from mnt.designer import sidb_design


def test_gate_search_reports_native_counts_and_exports_layout(tmp_path):
    layout = cartesian_gate_layout((3, 3), "2DDWave")
    a = layout.create_pi("a", (0, 1))
    b = layout.create_pi("b", (1, 0))
    layout.create_po(layout.create_and(a, b, (1, 1)), "y", (2, 1))
    output = str(tmp_path / "layout.sqd")
    updates = []
    sidb_design.write_layout(
        layout,
        output,
        2,
        "AUTOMATIC_EXHAUSTIVE_GATE_DESIGNER",
        5.7,
        5.1,
        -0.31,
        2,
        on_progress=lambda *update: updates.append(update),
    )
    assert any(task and 0 <= completed <= total and total > 0 for task, completed, total in updates)
    assert read_sqd_layout(output).num_dots() > 0
