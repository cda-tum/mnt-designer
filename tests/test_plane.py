from mnt.pyfiction.layouts.io import read_fgl_layout, write_fgl_layout
from mnt.pyfiction.networks.io import read_network
from mnt.pyfiction.verification import eq_type, equivalence_checking

from mnt.designer.plane import design_plane, input_mapping


def test_plane_input_copies_survive_fgl_and_fail_closed_after_renaming(tmp_path):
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
    assert layout.num_crossings() == 0
    assert layout.num_pis() > network.num_pis()

    path = tmp_path / "half_adder.fgl"
    write_fgl_layout(layout, str(path))
    restored = read_fgl_layout(str(path))
    assert input_mapping(network, restored) == mapping
    assert equivalence_checking(network, restored, input_mapping=mapping) == eq_type.STRONG

    independent = restored.clone()
    assert input_mapping(network, independent) == mapping
    independent.set_layout_name("ordinary layout")
    assert input_mapping(network, independent) == []
    assert equivalence_checking(network, independent) == eq_type.NO

    copy = next(i for i in range(restored.num_pis()) if restored.get_input_name(i).endswith("#P2"))
    original = restored.get_input_name(copy).removesuffix("#P2")
    for invalid in ("", original, f"{original}#P3", "other#P2"):
        restored.set_input_name(copy, invalid)
        assert input_mapping(network, restored) == []
