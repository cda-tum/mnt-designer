from mnt.pyfiction.networks.io import read_network
from mnt.pyfiction.verification import eq_type, equivalence_checking

from mnt.designer.plane import design_plane, input_mapping


def test_plane_rejects_missing_marker_and_renamed_input_copies(tmp_path):
    source = tmp_path / "half_adder.v"
    source.write_text(
        """module top(a, b, sum, carry);
input a, b;
output sum, carry;
wire na, nb, first, second;
assign na = ~a;
assign nb = ~b;
assign first = a & nb;
assign second = na & b;
assign sum = first | second;
assign carry = a & b;
endmodule
""",
        encoding="utf-8",
    )
    network = read_network(str(source))
    layout, mapping = design_plane(network)
    assert mapping and input_mapping(network, layout) == mapping

    independent = layout.clone()
    independent.set_layout_name("ordinary layout")
    assert input_mapping(network, independent) == []
    assert equivalence_checking(network, independent) == eq_type.NO

    copy = next(i for i in range(layout.num_pis()) if layout.get_input_name(i).endswith("#P2"))
    original = layout.get_input_name(copy).removesuffix("#P2")
    for invalid in ("", original, f"{original}#P3", "other#P2"):
        layout.set_input_name(copy, invalid)
        assert input_mapping(network, layout) == []
